"""Additional signed feed components. Only explicitly selected fields are shared."""
from array import array
from compression import zstd
from contextlib import ExitStack, closing
import heapq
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
import sync_blocks
import daily_rank

LABELS = {"ex_history":"E/EX 历史", "nh_catalog":"N 站目录", "nh_counts":"N 站收藏数",
          "nh_matches":"自动匹配", "nh_history":"N 站历史",
          "ex_daily":"E/EX 每日结算", "nh_daily":"N 站每日结算"}
MAX_LINE = 256 * 1024
MAX_ROWS = 150_000_000
SNAPSHOT_TIMEOUT = 120
SNAPSHOT_READ_LIMIT = 20  # Well below the collector's 60-second local retry window.


def visible(config, name):
    return ((not name.startswith("nh_") or config.get("share_nh", False))
            and (not name.endswith(("_history","_daily")) or config.get("share_history", False)))


def streams(data):
    return {name:entry for name,entry in data.get("channels", {}).items()
            if name in LABELS and visible(data["config"],name)}


def packages_for_feed(feed):
    result = [feed["full"]]
    for patch in feed["deltas"]:
        result.extend(alternatives(patch))
    result.extend(j for j in feed.get("jumps", ()) if valid_jump(feed,j))
    if sync_blocks.valid(feed):
        result.extend(sync_blocks.packages(feed["blocks"]))
    return result


def packages(data, *, public=True):
    result = data["history"][:1] if public else list(data["history"])
    result.extend(data["deltas"])
    for item in (streams(data) if public else data.get("channels",{})).values():
        result.extend(packages_for_feed(item))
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
        yield from sync_blocks.catalog_rows(db)


def _valid(name, row, compact=False):
    if not isinstance(row,(list,tuple)) or len(row)<2 or not integer(row[0],1,2**53-1):
        return False
    if name.endswith("_daily"):
        return daily_rank.valid(row)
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
    if name=="nh_catalog" and compact and len(row)==3:
        return integer(row[2],1,253402300799)
    if name!="nh_catalog" or len(row)!=12 or not all(isinstance(row[i],str) for i in (2,3,5,6,7,8)):
        return False
    if not ((row[2] or row[3]) and integer(row[4],0,10**8) and integer(row[10],0,1)
            and (row[9] is None or integer(row[9],1,253402300799))
            and (row[11] is None or nh_thumbnail(row[11]))):
        return False
    tags = json.loads(row[8])
    return isinstance(tags,dict) and all(isinstance(v,list) and
        all(isinstance(t,str) or k=="unresolved" and integer(t) for t in v) for k,v in tags.items())


FIELDS = "fields-v1"
DATE_MASK = 1 << 7


def _header(name, compact, fields=False):
    return f"{'EXCH189' if fields else 'EXCH188' if compact else 'EXCH170'} {name}\n".encode()


def _valid_patch(row):
    if not isinstance(row, (tuple, list)) or len(row) < 2 or not integer(row[1], 0, 1023):
        return False
    if not row[1]:
        return _valid("nh_catalog", row)
    if len(row) != 2 + row[1].bit_count():
        return False
    # Validate supplied fields against the same rules as a complete catalog row.
    return _valid("nh_catalog", _fill_fields([row[0],0,"a","b",0,"","","","{}",None,0,None], row))


def _fill_fields(base, patch):
    values = iter(patch[2:])
    return [base[0], 0, *(next(values) if patch[1] & (1 << i) else value
                          for i, value in enumerate(base[2:]))]


def read(path, name, *, compact=False, fields=False):
    with zstd.open(path,"rb") as stream:
        if fields and name != "nh_catalog" or stream.readline(100) != _header(name, compact, fields):
            raise ValueError("分项同步包类型不匹配。")
        prior = (0,0)
        while raw := stream.readline(MAX_LINE+1):
            if len(raw)>MAX_LINE or not raw.endswith(b"\n"):
                raise ValueError("分项同步记录过长或不完整。")
            row = json.loads(raw.decode("utf-8"))
            valid = _valid_patch(row) if fields else _valid(name,row,compact)
            if not valid or (row[0] <= prior[0] if fields else tuple(row[:2])<=prior):
                raise ValueError("分项同步记录字段或顺序不正确。")
            prior = tuple(row[:2])
            yield row


def write(path, name, rows, progress, *, compact=False, fields=False):
    total = 0
    with zstd.open(path,"wb",level=5) as stream:
        stream.write(_header(name, compact, fields))
        for row in rows:
            row = tuple(row)
            valid = _valid_patch(row) if fields else _valid(name,row,compact)
            if not valid:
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


def delta(before, after, date_ids=None, field_stream=None):
    def emit(row, previous=None):
        if field_stream is not None:
            patch = row
            if previous and previous[0] == row[0]:
                changed = [i for i in range(10) if previous[i+2] != row[i+2]]
                if len(changed) < 10:
                    patch = [row[0], sum(1 << i for i in changed), *(row[i+2] for i in changed)]
            field_stream.write(json.dumps(patch, ensure_ascii=False, separators=(",",":")).encode()+b"\n")
        return row

    old = next(before,None)
    for row in after:
        while old and old[:2]<row[:2]:
            yield emit(old[:2])
            old = next(before,None)
        if old != row:
            if (date_ids is not None and old and len(row)==len(old)==12 and old[9] is None
                    and row[9] is not None and old[:9]==row[:9] and old[10:]==row[10:]):
                date_ids.append(row[0])
            yield emit(row, old)
        if old and old[:2]==row[:2]:
            old = next(before,None)
    while old:
        yield emit(old[:2])
        old = next(before,None)


def _compact_rows(path, date_ids):
    # IDs and the ordinary delta are already sorted. Other changes stay full rows.
    ids = iter(date_ids)
    current = next(ids, None)
    for row in read(path, "nh_catalog"):
        if row[0] == current:
            yield row[0], 0, row[9]
            current = next(ids, None)
        else:
            yield row


def alternatives(delta):
    yield delta
    if delta.get("channel") == "nh_catalog" and delta["base"] > 0:
        for key, encoding in (("compact","dates-v1"), ("fields",FIELDS)):
            small = delta.get(key)
            if (isinstance(small, dict) and small.get("encoding") == encoding
                    and isinstance(small.get("sha256"),str) and re.fullmatch("[0-9a-f]{64}",small["sha256"])
                    and integer(small.get("bytes"), 1, delta["bytes"]-1)
                    and all(small.get(k) == delta[k] for k in ("channel","base","version","records"))):
                yield small


def preferred(delta):
    return min(alternatives(delta), key=lambda d: d["bytes"])


def _changes(owner, name, previous, target, old, version, preview, stack):
    """Generate backward-compatible alternatives during one sorted comparison."""
    def temporary(suffix):
        p = owner.root / (name + "." + suffix + ".tmp")
        stack.callback(p.unlink, missing_ok=True)
        return p

    if digest(previous) != old["full"]["sha256"]:
        raise ValueError("旧分项同步包校验未通过。")
    change = temporary("delta")
    catalog = name == "nh_catalog" and not preview
    date_ids = array("Q") if catalog else None
    common = dict(version=version, base=version-1, channel=name)
    with ExitStack() as outputs:
        fields = None
        if catalog:
            sparse = temporary("fields")
            fields = outputs.enter_context(zstd.open(sparse, "wb", level=5))
            fields.write(_header(name, False, True))
        rows = delta(read(previous,name), read(target,name), date_ids, fields)
        diff = dict(write(change, name, rows, owner._progress), **common)
    if preview:
        return diff
    if date_ids:
        compact = temporary("compact")
        small = write(compact, name, _compact_rows(change, date_ids), owner._progress, compact=True)
        if small["bytes"] < diff["bytes"]:
            diff["compact"] = dict(small, **common, encoding="dates-v1")
            compact.replace(owner.root/small["sha256"])
    if catalog and len(date_ids) < diff["records"] and sparse.stat().st_size < preferred(diff)["bytes"]:
        diff["fields"] = dict(**common, bytes=sparse.stat().st_size, records=diff["records"],
                              sha256=digest(sparse), encoding=FIELDS)
        sparse.replace(owner.root/diff["fields"]["sha256"])
    change.replace(owner.root/diff["sha256"])
    return diff


def _patch_rows(owner, meta):
    name = meta["channel"]
    kind = meta.get("encoding")
    for row in read(owner.root/meta["sha256"], name, compact=kind=="dates-v1", fields=kind==FIELDS):
        if kind == "dates-v1" and len(row) == 3:
            row[1] = DATE_MASK
        yield row


def _compose(rows):
    # Keep the first supplied upload time, just like the client's coalesce().
    values = {}
    date = None
    whole = False
    for row in rows:
        if not row[1]:
            values = dict(enumerate(row[2:]))
            whole = True
        else:
            fields = (i for i in range(10) if row[1] & (1 << i))
            values.update(zip(fields, row[2:], strict=True))
        if date is None:
            date = values.get(7)
    if not values:
        return [row[0], 0]
    if date is not None:
        values[7] = date
    return [row[0], 0 if whole else sum(1 << i for i in values), *(values[i] for i in sorted(values))]


class _OrderedWithdrawal(Exception):
    """A withdrawal after an edit must preserve the prior record and its ownership."""


def _combined(owner, name, parts):
    # heapq.merge is stable, so equal IDs arrive in release order, at most one per input.
    rows = heapq.merge(*(_patch_rows(owner, m) for m in parts), key=lambda r:r[0])
    for _, group in itertools.groupby(rows, key=lambda r:r[0]):
        changes = list(group)
        if name == "nh_matches" or len(changes)==1:
            yield changes[-1]
        elif len(changes[-1]) == 2:
            # Replacing both steps by a tombstone could drop a newly added work.
            raise _OrderedWithdrawal
        else:
            yield _compose(changes)


def valid_jump(feed, jump):
    full = feed["full"]
    name = full.get("channel")
    return (name in ("nh_catalog", "nh_matches") and isinstance(jump, dict)
            and jump.get("channel") == name and jump.get("encoding") == (FIELDS if name=="nh_catalog" else None)
            and isinstance(jump.get("sha256"),str) and re.fullmatch("[0-9a-f]{64}",jump["sha256"])
            and integer(jump.get("base")) and integer(jump.get("version"), jump["base"]+2, full["version"])
            and integer(jump.get("records"), 0, MAX_ROWS) and integer(jump.get("bytes"), 1, 1024**3)
            and bool(feed["deltas"]) and jump["base"] >= feed["deltas"][0]["base"])


def _shortcuts(owner, feed, old):
    name = feed["full"]["channel"]
    if name not in ("nh_catalog", "nh_matches"):
        return
    # Keep a short rolling window. Older clients still have all 30 single steps.
    version = feed["full"]["version"]
    jumps = [m for m in (old or {}).get("jumps", ()) if version-3 < m["version"] < version and valid_jump(feed,m)]
    feed["jumps"] = jumps
    for steps in (2, 3):
        if len(feed["deltas"]) < steps:
            continue
        owner.message = f"正在合并{LABELS[name]} #{version-steps} → #{version}…"
        parts = [preferred(d) for d in feed["deltas"][-steps:]]
        path = owner.root/(name+".jump.tmp")
        try:
            meta = write(path, name, _combined(owner,name,parts), owner._progress, fields=name=="nh_catalog")
            if meta["bytes"] >= min(feed["full"]["bytes"], sum(p["bytes"] for p in parts)):
                continue
            meta.update(channel=name, version=version, base=version-steps)
            if name=="nh_catalog":
                meta["encoding"] = FIELDS
            path.replace(owner.root/meta["sha256"])
            jumps.append(meta)
        except _OrderedWithdrawal:
            continue
        finally:
            path.unlink(missing_ok=True)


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
            owner.wait_for_index()
            sources = (("nh", _nh_snapshot(owner, stack)), ("cx", owner.cross.path))
        # Close the attachments before removing the snapshot, including on Windows.
        db = stack.enter_context(owner.store().connection())
        for key, path in sources:
            db.execute(f"ATTACH DATABASE ? AS {key}", (path.as_uri()+"?mode=ro",))
        catalog = bool(config.get("share_history") and owner.cross)
        if catalog:
            db.execute("ATTACH DATABASE ? AS catalog", (owner.cross.catalog.path.as_uri()+"?mode=ro",))
        now = int(time.time())
        for name, label in LABELS.items():
            if not visible(config,name):
                continue
            owner._progress(0)
            owner.message = f"正在整理{label}…"
            old = channels.get(name)
            target = owner.root/(name+".tmp")
            try:
                rows = (daily_rank.public_rows(db,name[:2],now,preview=preview,catalog=catalog)
                        if name.endswith("_daily") else source_rows(db,name,now))
                full = write(target,name,rows,owner._progress)
                same = old and full["sha256"]==old["full"]["sha256"]
                if same and (preview or name!="nh_catalog" or sync_blocks.valid(old)):
                    continue
                if name=="nh_catalog" and not full["records"]:
                    raise ValueError("没有可分发的 N 站目录。")
                if same:
                    # First publication after an upgrade may only add reusable columns.
                    feed = dict(old)
                else:
                    version = old["full"]["version"]+1 if old else 1
                    full.update(version=version,base=0,time=now,channel=name)
                    deltas = []
                    if old:
                        previous = owner.root/old["full"]["sha256"]
                        diff = _changes(owner, name, previous, target, old, version, preview, stack)
                        deltas = [*old["deltas"],diff][-30:]
                    details[name] = dict(records=(diff if old else full)["records"],bytes=full["bytes"])
                    if preview:
                        continue
                    target.replace(owner.root/full["sha256"])
                    feed = dict(full=full,deltas=deltas)
                if name == "nh_catalog":
                    owner.message = "正在按编号生成 N 站目录分块和独立日期包…"
                    feed["blocks"] = sync_blocks.build(db,owner.root,feed["full"],owner._progress)
                _shortcuts(owner,feed,old)
                channels[name] = feed
            finally:
                target.unlink(missing_ok=True)
    return channels,details


def attach(db, path):
    if not path.is_file():
        with closing(sqlite3.connect(path)) as n, n:
            prepare_tables(n)
            title_indexes(n)
            n.execute("INSERT INTO info VALUES('',0,'')")
    db.execute("ATTACH DATABASE ? AS nh",(path.as_uri(),))


class MissingBase(ValueError):
    """A field patch cannot recreate a work that has disappeared locally."""


def _expand(db, rows):
    ids = [r[0] for r in rows if r[1]]
    if not ids:
        return rows
    local = {r[0]: r for r in sync_blocks.catalog_rows(
        db, "WHERE w.id IN (SELECT value FROM json_each(?))", (json.dumps(ids),))}
    result = []
    for r in rows:
        if not r[1]:
            result.append(r)
            continue
        if r[0] not in local:
            raise MissingBase("N 站目录缺少增量对应的作品，请重新同步以获取完整目录。")
        if r[1] == DATE_MASK and r[2] is not None:
            result.append([r[0],0,r[2]])
            continue
        row = _fill_fields(local[r[0]], r)
        if not _valid("nh_catalog", row):
            raise MissingBase("N 站字段与本地资料不匹配，请重新同步以获取完整目录。")
        result.append(row)
    return result


def _catalog(db, rows, summary):
    dates = [(r[2],r[0]) for r in rows if len(r)==3]
    if dates:
        # A compact row only fills an empty time on a previously synced work.
        summary["repaired"] += db.executemany("""UPDATE nh.nh_details SET uploaded=?
            WHERE id=? AND uploaded IS NULL""", dates).rowcount
        rows = [r for r in rows if len(r)!=3]
        if not rows:
            return
    # Resolve the old local state once per batch. A live API observation owns
    # the metadata, even when the incoming snapshot has a different title.
    db.execute("DELETE FROM nh_incoming")
    db.executemany("""INSERT INTO nh_incoming VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        ((r[0],r[2],r[3],normalize(r[2]),normalize(r[3]),*r[4:10],"unavailable" if r[10] else "synced")
         for r in rows if len(r)>2))
    added, updated, repaired = db.execute("""SELECT count(*) FILTER (WHERE w.id IS NULL),
            count(*) FILTER (WHERE w.id IS NOT NULL AND d.updated_at IS NULL AND
              (w.title,w.jp,w.pages,w.lang,w.artist,w.circle,d.english,d.japanese,d.tags,d.status) IS NOT
              (i.title,i.jp,i.pages,i.lang,i.artist,i.circle,i.english,i.japanese,i.tags,i.status)),
            count(*) FILTER (WHERE w.id IS NOT NULL AND d.uploaded IS NULL AND i.uploaded IS NOT NULL)
        FROM nh_incoming i LEFT JOIN nh.works w ON w.id=i.id LEFT JOIN nh.nh_details d ON d.id=i.id""").fetchone()
    summary["added"] += added
    summary["updated"] += updated
    summary["repaired"] += repaired
    summary["withdrawn"] += db.executemany("""UPDATE nh.nh_details SET status='unavailable'
        WHERE id=? AND id IN (SELECT id FROM nh.feed_only) AND updated_at IS NULL AND status!='unavailable'""",
        ((r[0],) for r in rows if len(r)==2)).rowcount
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
        tags=excluded.tags,uploaded=coalesce(uploaded,excluded.uploaded),status=excluded.status
        WHERE updated_at IS NULL AND (english,japanese,tags,uploaded,status) IS NOT
            (excluded.english,excluded.japanese,excluded.tags,coalesce(uploaded,excluded.uploaded),excluded.status)""")
    db.execute("""UPDATE nh.nh_details AS d SET uploaded=i.uploaded FROM nh_incoming i
        WHERE d.id=i.id AND i.uploaded IS NOT NULL AND d.uploaded IS NULL AND d.updated_at IS NOT NULL""")
    # Only a subscription-owned cover can be replaced. Locally observed paths win.
    summary["covers"] += db.executemany("""INSERT INTO nh.nh_covers VALUES(?,?) ON CONFLICT(id) DO UPDATE SET
        path=excluded.path WHERE path IS NOT excluded.path AND id IN (SELECT id FROM nh.feed_only)
        AND EXISTS(SELECT 1 FROM nh.nh_details d WHERE d.id=excluded.id AND d.updated_at IS NULL)""",
        ((r[0],nh_thumbnail(r[11])) for r in rows if len(r)>2 and r[11])).rowcount


def _batch(db, name, rows, summary):
    if name.endswith("_daily"):
        for row in rows:
            if len(row)>2:
                daily_rank.save(db,name[:2],row,"subscription")
                summary["daily"] = summary.get("daily",0)+1
    elif name=="nh_catalog":
        _catalog(db,rows,summary)
    elif name=="nh_matches":
        db.executemany("DELETE FROM nh.feed_pairs WHERE gid=?", ((r[0],) for r in rows if len(r)==2))
        db.executemany("INSERT OR REPLACE INTO nh.feed_pairs VALUES(?,?,?)",
                       ((r[0],r[2],r[3]) for r in rows if len(r)>2))
    elif name=="nh_counts":
        summary["counts"] += db.executemany("""UPDATE nh.nh_details SET favorites=?,checked_at=?
            WHERE id=? AND (checked_at IS NULL OR checked_at<?)""",
            ((r[2],r[3],r[0],r[3]) for r in rows if len(r)>2)).rowcount
    else:
        table = "nh" if name=="nh_history" else "main"
        # Falling outside the 93-day distribution window never deletes local history.
        summary["history"] += db.executemany(f"INSERT OR IGNORE INTO {table}.favorite_history VALUES(?,?,?)",
                       (row for row in rows if len(row)>2)).rowcount


def _withdraw(db, summary, low=1, high=sync_blocks.MAX_ID):
    # A snapshot can withdraw only unobserved subscription works in its own range.
    summary["withdrawn"] += db.execute("""UPDATE nh.nh_details SET status='unavailable' WHERE updated_at IS NULL
        AND status!='unavailable' AND id BETWEEN ? AND ? AND id IN (SELECT id FROM nh.feed_only)
        AND id NOT IN (SELECT id FROM received_ids)""", (low, high)).rowcount


def _apply_blocks(db, files, blocks, progress, summary):
    low, done = 1, 0
    for block in blocks["ranges"]:
        high = block["end"]
        changed = {n for n in range(len(sync_blocks.COLUMNS)) if (high,n) in files}
        # Different ID sets affect every group. A reused group proves equal membership.
        replace = len(changed) == len(sync_blocks.COLUMNS)
        if replace:
            db.execute("DELETE FROM received_ids")
        rows = sync_blocks.read_range(db, files, block, low, lambda n:progress(done+n))
        for batch in itertools.batched(rows,1000):
            if not all(_valid("nh_catalog",r,compact=True) for r in batch):
                raise ValueError("N 站分块含有无效的作品资料。")
            _catalog(db,batch,summary)
            if replace:
                db.execute("INSERT INTO received_ids SELECT id FROM nh_incoming")
        if replace:
            _withdraw(db, summary, low, high)
        done += block["records"]
        low = high + 1
    progress(done)
    return done


def apply(db, files, versions, progress, summary=None, *, blocks=None):
    if summary is None:
        summary = {}
    summary.update(added=0,updated=0,repaired=0,withdrawn=0,counts=0,history=0,covers=0)
    if blocks:
        paths = {(m["end"],m["column"]):path for path,m in files if m.get("encoding")==sync_blocks.ENCODING}
        files = [(path,m) for path,m in files if m.get("encoding")!=sync_blocks.ENCODING]
        files.insert(0,(paths, dict(channel="nh_catalog",version=blocks["version"],base=0,
                                    records=sum(b["records"] for b in blocks["ranges"]),encoding=sync_blocks.ENCODING)))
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
        if meta.get("encoding") == sync_blocks.ENCODING:
            done += _apply_blocks(db,path,blocks,lambda n:progress(name,start+n,total),summary)
            db.execute("DROP TABLE received_ids")
            versions[name] = meta["version"]
            continue
        compact = meta.get("encoding") == "dates-v1"
        fields = meta.get("encoding") == FIELDS
        if (compact or fields) and (name != "nh_catalog" or not meta["base"]):
            raise ValueError("精简增量缺少对应的目录版本。")
        for batch in itertools.batched(read(path,name,compact=compact,fields=fields),1000):
            if done-start+len(batch)>meta["records"]:
                raise ValueError("同步记录超出清单范围。")
            progress(name,done,total)
            if fields:
                batch = _expand(db, batch)
            _batch(db,name,batch,summary)
            if snapshot:
                db.execute("INSERT INTO received_ids SELECT id FROM nh_incoming")
            done += len(batch)
        if snapshot:
            _withdraw(db, summary)
            db.execute("DROP TABLE received_ids")
        if done-start != meta["records"]:
            raise ValueError("分项同步记录数与清单不一致。")
        versions[name] = meta["version"]
    if n_changed:
        db.execute("UPDATE nh.info SET total=(SELECT count(*) FROM nh.works)")
    return n_changed
