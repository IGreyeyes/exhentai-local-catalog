"""Additional signed feed components. Only explicitly selected fields are shared."""
from compression import zstd
from contextlib import ExitStack, closing
import itertools
import json
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time

from covers import nh_thumbnail
from nh_api import integer
from nh_catalog import normalize, prepare_tables, storage_message, title_indexes
from sync_pack import digest

LABELS = {"ex_history":"E/EX 历史", "nh_catalog":"N 站目录", "nh_counts":"N 站收藏数",
          "nh_matches":"自动匹配", "nh_history":"N 站历史"}
MAX_LINE = 256 * 1024
MAX_ROWS = 150_000_000
SNAPSHOT_TIMEOUT = 120
SNAPSHOT_READ_LIMIT = 20  # Well below the collector's 60-second local retry window.


def visible(config, name):
    return ((not name.startswith("nh_") or config.get("share_nh", False))
            and (not name.endswith("_history") or config.get("share_history", False)))


def streams(data):
    return {name:entry for name,entry in data.get("channels", {}).items()
            if name in LABELS and visible(data["config"],name)}


def packages(data, *, public=True):
    result = data["history"][:1] if public else list(data["history"])
    result.extend(data["deltas"])
    for item in (streams(data) if public else data.get("channels",{})).values():
        result.extend([item["full"],*item["deltas"]])
    return result


def source_rows(db, name, now):
    if name.endswith("_history"):
        schema = "nh" if name=="nh_history" else "main"
        # A recent window bounds the cost of bootstrapping a new subscriber.
        yield from db.execute(f"""SELECT id,stamp,amount FROM {schema}.favorite_history
            WHERE stamp>=? ORDER BY id,stamp""",(now-93*86400,))
    elif name == "nh_counts":
        yield from db.execute("""SELECT id,0,favorites,checked_at FROM nh.nh_details
            WHERE favorites IS NOT NULL AND checked_at IS NOT NULL ORDER BY id""")
    elif name == "nh_matches":
        # Do not join cx.links, cx.manual, app_settings or any reading tables.
        yield from db.execute("""SELECT gid,0,nid,proof FROM cx.pairs
            WHERE nid IS NOT NULL AND reason='自动匹配' ORDER BY gid""")
    elif name == "nh_catalog":
        yield from db.execute("""SELECT w.id,0,coalesce(d.english,w.title,''),coalesce(d.japanese,w.jp,''),
            coalesce(w.pages,0),coalesce(w.lang,''),coalesce(w.artist,''),coalesce(w.circle,''),
            coalesce(d.tags,'{}'),d.uploaded,coalesce(d.status,'archive')='unavailable',c.path
            FROM nh.works w LEFT JOIN nh.nh_details d ON d.id=w.id
            LEFT JOIN nh.nh_covers c ON c.id=w.id ORDER BY w.id""")


def _valid(name, row):
    if not isinstance(row,(list,tuple)) or len(row)<2 or not integer(row[0],1,2**53-1):
        return False
    if name.endswith("_history"):
        return integer(row[1],1,253402300799) and (len(row)==2 or len(row)==3 and integer(row[2],0))
    if not integer(row[1],0,0):
        return False
    if len(row)==2:
        return True
    if name=="nh_matches":
        return (len(row)==4 and integer(row[2],1,999999999999) and isinstance(row[3],str)
                and bool(re.fullmatch("[0-9a-f]{32}",row[3])))
    if not integer(row[0],1,999999999999):
        return False
    if name=="nh_counts":
        return len(row)==4 and integer(row[2],0) and integer(row[3],1,253402300799)
    if name!="nh_catalog" or len(row)!=12 or not all(isinstance(row[i],str) for i in (2,3,5,6,7,8)):
        return False
    if not ((row[2] or row[3]) and integer(row[4],0,10**8) and integer(row[10],0,1)
            and (row[9] is None or integer(row[9],1,253402300799))
            and (row[11] is None or nh_thumbnail(row[11]))):
        return False
    tags = json.loads(row[8])
    return isinstance(tags,dict) and all(isinstance(v,list) and
        all(isinstance(t,str) or k=="unresolved" and integer(t) for t in v) for k,v in tags.items())


def read(path, name):
    with zstd.open(path,"rb") as stream:
        if stream.readline(100) != f"EXCH170 {name}\n".encode():
            raise ValueError("分项同步包类型不匹配。")
        prior = (0,0)
        while raw := stream.readline(MAX_LINE+1):
            if len(raw)>MAX_LINE or not raw.endswith(b"\n"):
                raise ValueError("分项同步记录过长或不完整。")
            row = json.loads(raw.decode("utf-8"))
            if not _valid(name,row) or tuple(row[:2])<=prior:
                raise ValueError("分项同步记录字段或顺序不正确。")
            prior = tuple(row[:2])
            yield row


def write(path, name, rows, progress):
    total = 0
    with zstd.open(path,"wb",level=5) as stream:
        stream.write(f"EXCH170 {name}\n".encode())
        for row in rows:
            row = tuple(row)
            if not _valid(name,row):
                raise ValueError(f"{LABELS[name]}含无效记录，已停止发布。")
            raw = json.dumps(row,ensure_ascii=False,separators=(",",":")).encode()+b"\n"
            if len(raw)>MAX_LINE:
                raise ValueError("单条元数据超出大小限制。")
            stream.write(raw)
            total += 1
            if total % 2048 == 0:
                progress(total)
    progress(total)
    return dict(bytes=path.stat().st_size, records=total, sha256=digest(path))


def delta(before, after):
    old = next(before,None)
    for row in after:
        while old and old[:2]<row[:2]:
            yield old[:2]
            old = next(before,None)
        if old != row:
            yield row
        if old and old[:2]==row[:2]:
            old = next(before,None)
    while old:
        yield old[:2]
        old = next(before,None)


def _nh_snapshot(owner, stack):
    """Make one private copy for all N channels, outside the download directory."""
    source = owner.cross.index.path
    owner._progress(0)
    owner.message = "正在创建 N 站发布快照…"
    deadline = time.monotonic() + SNAPSHOT_TIMEOUT
    copied = restarts = 0

    def progress(status, remaining, total):
        nonlocal copied, restarts, deadline
        owner._progress(0)
        if status == sqlite3.SQLITE_DONE:
            return
        if time.monotonic() >= deadline:
            raise ValueError("N 站发布快照超时，原发布版本保留。请稍后重试。")
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            owner.message = "N 站资料库正忙，正在重试创建发布快照…"
        elif status == sqlite3.SQLITE_OK and total:
            # A commit on another connection restarts SQLite's incremental copy.
            # If writes outpace the disk, pin a read view just for the remaining
            # copy, never for validation, compression or delta generation.
            if total - remaining <= copied:
                restarts += 1
                if restarts == 2:
                    deadline = min(deadline, time.monotonic() + SNAPSHOT_READ_LIMIT)
                    live.execute("BEGIN")
                    live.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
            copied = total - remaining
            owner.message = f"正在创建 N 站发布快照（{copied*100//total}%）…"
            if live.in_transaction:
                owner.message += "资料库持续更新，采集写入可能短暂等待。"

    try:
        # Keep the same working margin as a library backup for ongoing writes.
        free = shutil.disk_usage(source.parent).free
        required = source.stat().st_size + 100*1024**2
        if free < required:
            raise ValueError(f"创建 N 站发布快照的磁盘空间不足，预计需要 {required/1024**2:,.1f} MiB，"
                             f"剩余 {free/1024**2:,.1f} MiB。请释放空间后重试。")
        folder = stack.enter_context(tempfile.TemporaryDirectory(dir=source.parent, prefix=".nh-publish-"))
        snapshot = Path(folder) / "snapshot.sqlite3"
        # Normally release the source lock between steps. Always close the
        # source before attaching the finished copy to the packing connection.
        with (closing(sqlite3.connect(source.as_uri()+"?mode=ro", uri=True, timeout=0.2)) as live,
              closing(sqlite3.connect(snapshot)) as copy):
            live.backup(copy, pages=512, progress=progress, sleep=0.05)
        return snapshot
    except (OSError, sqlite3.Error) as error:
        raise ValueError("创建 N 站发布快照失败。" + storage_message(error)) from None


def publish(owner, preview=False):
    channels = dict(owner.data.get("channels",{}))
    config = owner.data["config"]
    if not config.get("share_nh") and not config.get("share_history"):
        return channels, {}
    details = {}
    with ExitStack() as stack:
        sources = ()
        if config.get("share_nh"):
            if not owner.cross or not owner.cross.state["ready"] or owner.cross.state["busy"] or owner.cross.requested:
                raise ValueError("请等待跨站索引就绪后再发布 N 站数据。")
            sources = (("nh", _nh_snapshot(owner, stack)), ("cx", owner.cross.path))
        # Close the attachments before removing the snapshot, including on Windows.
        db = stack.enter_context(owner.store().connection())
        for key, path in sources:
            db.execute(f"ATTACH DATABASE ? AS {key}", (path.as_uri()+"?mode=ro",))
        now = int(time.time())
        for name, label in LABELS.items():
            if not visible(config,name):
                continue
            owner._progress(0)
            owner.message = f"正在整理{label}…"
            old = channels.get(name)
            target = owner.root/(name+".tmp")
            change = owner.root/(name+".delta.tmp")
            try:
                full = write(target,name,source_rows(db,name,now),owner._progress)
                if old and full["sha256"]==old["full"]["sha256"]:
                    continue
                if name=="nh_catalog" and not full["records"]:
                    raise ValueError("没有可分发的 N 站目录。")
                version = old["full"]["version"]+1 if old else 1
                full.update(version=version,base=0,time=now,channel=name)
                deltas = []
                if old:
                    previous = owner.root/old["full"]["sha256"]
                    if digest(previous)!=old["full"]["sha256"]:
                        raise ValueError("旧分项同步包校验未通过。")
                    diff = write(change,name,delta(read(previous,name),read(target,name)),owner._progress)
                    diff.update(version=version,base=version-1,channel=name)
                    deltas = [*old["deltas"],diff][-30:]
                details[name] = dict(records=(diff if old else full)["records"],bytes=full["bytes"])
                if not preview:
                    target.replace(owner.root/full["sha256"])
                    if old:
                        change.replace(owner.root/diff["sha256"])
                    channels[name] = dict(full=full,deltas=deltas)
            finally:
                target.unlink(missing_ok=True)
                change.unlink(missing_ok=True)
    return channels,details


def attach(db, path):
    if not path.is_file():
        with closing(sqlite3.connect(path)) as n, n:
            prepare_tables(n)
            title_indexes(n)
            n.execute("INSERT INTO info VALUES('',0,'')")
    db.execute("ATTACH DATABASE ? AS nh",(path.as_uri(),))


def _catalog(db, rows):
    # Resolve the old local state once per batch. A live API observation owns
    # the metadata, even when the incoming snapshot has a different title.
    db.execute("DELETE FROM nh_incoming")
    db.executemany("""INSERT INTO nh_incoming VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        ((r[0],r[2],r[3],normalize(r[2]),normalize(r[3]),*r[4:10],"unavailable" if r[10] else "synced")
         for r in rows if len(r)>2))
    db.executemany("""UPDATE nh.nh_details SET status='unavailable'
        WHERE id=? AND id IN (SELECT id FROM nh.feed_only) AND updated_at IS NULL""",
        ((r[0],) for r in rows if len(r)==2))
    db.execute("""INSERT OR IGNORE INTO nh.feed_only
        SELECT i.id FROM nh_incoming i WHERE NOT EXISTS(SELECT 1 FROM nh.works w WHERE w.id=i.id)""")
    db.execute("""INSERT INTO nh.works SELECT i.id,i.title,i.jp,i.pages,i.lang,i.artist,i.circle,''
        FROM nh_incoming i LEFT JOIN nh.nh_details d ON d.id=i.id WHERE d.updated_at IS NULL
        ON CONFLICT(id) DO UPDATE SET title=excluded.title,jp=excluded.jp,pages=excluded.pages,
        lang=excluded.lang,artist=excluded.artist,circle=excluded.circle WHERE
        (title,jp,pages,lang,artist,circle) IS NOT
        (excluded.title,excluded.jp,excluded.pages,excluded.lang,excluded.artist,excluded.circle)""")
    db.execute("""INSERT INTO nh.nh_details(id,english,japanese,tags,uploaded,status)
        SELECT id,english,japanese,tags,uploaded,status FROM nh_incoming WHERE 1
        ON CONFLICT(id) DO UPDATE SET english=excluded.english,japanese=excluded.japanese,
        tags=excluded.tags,uploaded=coalesce(excluded.uploaded,uploaded),status=excluded.status
        WHERE updated_at IS NULL AND (english,japanese,tags,uploaded,status) IS NOT
            (excluded.english,excluded.japanese,excluded.tags,coalesce(excluded.uploaded,uploaded),excluded.status)""")
    db.execute("""UPDATE nh.nh_details AS d SET uploaded=i.uploaded FROM nh_incoming i
        WHERE d.id=i.id AND i.uploaded IS NOT NULL AND d.uploaded IS NULL AND d.updated_at IS NOT NULL""")
    db.executemany("INSERT OR IGNORE INTO nh.nh_covers VALUES(?,?)",
                   ((r[0],nh_thumbnail(r[11])) for r in rows if len(r)>2 and r[11]))


def _batch(db, name, rows):
    if name=="nh_catalog":
        _catalog(db,rows)
    elif name=="nh_matches":
        db.executemany("DELETE FROM nh.feed_pairs WHERE gid=?", ((r[0],) for r in rows if len(r)==2))
        db.executemany("INSERT OR REPLACE INTO nh.feed_pairs VALUES(?,?,?)",
                       ((r[0],r[2],r[3]) for r in rows if len(r)>2))
    elif name=="nh_counts":
        db.executemany("""UPDATE nh.nh_details SET favorites=?,checked_at=?
            WHERE id=? AND (checked_at IS NULL OR checked_at<?)""",
            ((r[2],r[3],r[0],r[3]) for r in rows if len(r)>2))
    else:
        table = "nh" if name=="nh_history" else "main"
        # Falling outside the 93-day distribution window never deletes local history.
        db.executemany(f"INSERT OR IGNORE INTO {table}.favorite_history VALUES(?,?,?)",
                       (row for row in rows if len(row)>2))


def apply(db, files, versions, progress):
    total = sum(m["records"] for _,m in files)
    done = 0
    n_changed = False
    for path,meta in files:
        name = meta["channel"]
        if name.startswith("nh_"):
            n_changed = True
        if name=="nh_matches" and meta["base"]==0:
            db.execute("DELETE FROM nh.feed_pairs")
        snapshot = name=="nh_catalog" and meta["base"]==0
        if name=="nh_catalog":
            db.execute("""CREATE TEMP TABLE IF NOT EXISTS nh_incoming(id INTEGER PRIMARY KEY,
                english,japanese,title,jp,pages,lang,artist,circle,tags,uploaded,status)""")
        if snapshot:
            db.execute("CREATE TEMP TABLE received_ids(id INTEGER PRIMARY KEY)")
        start = done
        for batch in itertools.batched(read(path,name),1000):
            if done-start+len(batch)>meta["records"]:
                raise ValueError("同步记录超出清单范围。")
            progress(name,done,total)
            _batch(db,name,batch)
            if snapshot:
                db.execute("INSERT INTO received_ids SELECT id FROM nh_incoming")
            done += len(batch)
        if snapshot:
            # Withdraw only missing feed-owned works. Marking every work as
            # unavailable and back again needlessly invalidates the whole index.
            db.execute("""UPDATE nh.nh_details SET status='unavailable' WHERE updated_at IS NULL
                AND status!='unavailable' AND id IN (SELECT id FROM nh.feed_only)
                AND id NOT IN (SELECT id FROM received_ids)""")
            db.execute("DROP TABLE received_ids")
        if done-start != meta["records"]:
            raise ValueError("分项同步记录数与清单不一致。")
        versions[name] = meta["version"]
    if n_changed:
        db.execute("UPDATE nh.info SET total=(SELECT count(*) FROM nh.works)")
    return n_changed
