"""Optional N index shared by the GitHub archive importer and the API collector."""
from contextlib import closing, contextmanager
import csv
from datetime import UTC, datetime
import errno
import hashlib
import io
import json
from pathlib import Path
import re
import secrets
import sqlite3
import threading
from urllib.error import HTTPError
from urllib.request import Request

from edition_match import evaluate, normalize
from favorites import collection_error_details
from network_settings import network_urlopen
import observations
import link_history
import nh_tags


REPOSITORY = "van-geaux/nh-metadata-archive"
TREE = f"https://api.github.com/repos/{REPOSITORY}/git/trees/main?recursive=1"
DIRECTORY = f"https://github.com/{REPOSITORY}/tree/main/by_month"
RAW = f"https://raw.githubusercontent.com/{REPOSITORY}"
MONTH = r"by_month/(\d{4}-(?:0[1-9]|1[012]))\.csv"
FIELDS = ("ID", "EN_TITLE", "JP_TITLE", "PAGES", "LANGUAGE", "ARTIST", "GROUP_NAME")
TARGETS = ("source", "exhentai.org", "e-hentai.org", "nhentai.net")
MODES = ("auto", "search")
ARCHIVE_VERSION = 3


def storage_message(error):
    """Use fixed labels only. Exception text can contain paths or source data."""
    _, label, advice = collection_error_details(error)
    if label:
        return "N 站" + advice
    code = getattr(error, "sqlite_errorcode", 0) & 0xff
    if isinstance(error, OSError) and error.errno == errno.ENOSPC:
        return "N 站资料库所在磁盘空间不足，请释放空间后继续。"
    if (isinstance(error, PermissionError) or getattr(error, "errno", None) == errno.EROFS
            or code == sqlite3.SQLITE_PERM):
        return "N 站资料库无法写入，请检查目录和文件的写入权限。"
    if code == sqlite3.SQLITE_CANTOPEN:
        return "无法打开 N 站资料库，请检查文件位置和访问权限。"
    return "N 站资料库读写失败，请保留现有文件并检查目录状态。"


def prepare_tables(db):
    """Keep the original eight-column works index usable by existing installations."""
    db.executescript("""
        CREATE TABLE IF NOT EXISTS works(id INTEGER PRIMARY KEY, title TEXT, jp TEXT, pages INTEGER,
            lang TEXT, artist TEXT, circle TEXT, month TEXT);
        CREATE TABLE IF NOT EXISTS imports(month TEXT PRIMARY KEY, blob TEXT, revision TEXT);
        CREATE TABLE IF NOT EXISTS info(revision TEXT, total INTEGER, last TEXT);
        CREATE INDEX IF NOT EXISTS by_month ON works(month);
        CREATE TABLE IF NOT EXISTS nh_details(
            id INTEGER PRIMARY KEY, english TEXT, japanese TEXT, tags TEXT, uploaded INTEGER,
            favorites INTEGER, checked_at INTEGER, updated_at INTEGER, status TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS nh_checked ON nh_details(checked_at) WHERE checked_at IS NOT NULL;
        CREATE INDEX IF NOT EXISTS nh_missing_date ON nh_details(id)
            WHERE uploaded IS NULL AND status='active';
        CREATE TABLE IF NOT EXISTS nh_tags(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS nh_state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS nh_smart_queue(position INTEGER PRIMARY KEY, id INTEGER UNIQUE);
        CREATE TABLE IF NOT EXISTS nh_waiting_items(ticket TEXT, position INTEGER, id INTEGER,
            PRIMARY KEY(ticket,position)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS nh_issues(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, stamp INTEGER NOT NULL);
        CREATE TRIGGER IF NOT EXISTS clear_nh_issue AFTER UPDATE OF checked_at ON nh_details
            WHEN NEW.checked_at IS NOT NULL AND NEW.checked_at IS NOT OLD.checked_at
            BEGIN DELETE FROM nh_issues WHERE id=NEW.id; END;
        CREATE INDEX IF NOT EXISTS nh_favorites ON nh_details(favorites DESC,id DESC)
            WHERE favorites IS NOT NULL;
        CREATE INDEX IF NOT EXISTS nh_uploaded ON nh_details(uploaded DESC,id DESC);
        CREATE TABLE IF NOT EXISTS nh_covers(id INTEGER PRIMARY KEY, path TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS feed_pairs(gid INTEGER PRIMARY KEY,nid INTEGER,proof TEXT);
        CREATE TABLE IF NOT EXISTS feed_only(id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS nh_generation(key INTEGER PRIMARY KEY, value TEXT NOT NULL);
        INSERT OR IGNORE INTO nh_generation VALUES(1,hex(randomblob(16)));
        CREATE TABLE IF NOT EXISTS nh_dirty(seq INTEGER PRIMARY KEY AUTOINCREMENT, id INTEGER UNIQUE);
        CREATE TRIGGER IF NOT EXISTS changed_work AFTER INSERT ON works BEGIN
            INSERT INTO nh_dirty(id) VALUES(NEW.id) ON CONFLICT(id) DO UPDATE SET seq=excluded.seq;
        END;
        CREATE TRIGGER IF NOT EXISTS edited_work AFTER UPDATE ON works BEGIN
            INSERT INTO nh_dirty(id) VALUES(NEW.id) ON CONFLICT(id) DO UPDATE SET seq=excluded.seq;
        END;
        CREATE TRIGGER IF NOT EXISTS removed_work AFTER DELETE ON works BEGIN
            INSERT INTO nh_dirty(id) VALUES(OLD.id) ON CONFLICT(id) DO UPDATE SET seq=excluded.seq;
        END;
        CREATE TRIGGER IF NOT EXISTS changed_detail AFTER UPDATE OF tags,status ON nh_details
            WHEN OLD.tags IS NOT NEW.tags OR (OLD.status='unavailable')<>(NEW.status='unavailable') BEGIN
            INSERT INTO nh_dirty(id) VALUES(NEW.id) ON CONFLICT(id) DO UPDATE SET seq=excluded.seq;
        END;
        CREATE TRIGGER IF NOT EXISTS inserted_detail AFTER INSERT ON nh_details BEGIN
            INSERT INTO nh_dirty(id) VALUES(NEW.id) ON CONFLICT(id) DO UPDATE SET seq=excluded.seq;
        END;
    """)
    observations.install(db, nh=True)
    nh_tags.install(db)


def title_indexes(db):
    db.execute("CREATE INDEX IF NOT EXISTS by_title ON works(title,pages)")
    db.execute("CREATE INDEX IF NOT EXISTS by_jp ON works(jp,pages)")


class Cancelled(Exception):
    pass


def match(item, db, *, with_status=False, candidates=False):
    """Only choose a unique, well-supported edition. Never substitute IDs between sites."""
    title, jp = normalize(item.get("title")), normalize(item.get("title_jpn"))
    pages = item.get("filecount")
    if not (title or jp) or not pages:
        return {"reason": "缺少标题或页数"}
    tags = item.get("tags", [])
    active = """AND NOT EXISTS (SELECT 1 FROM nh_details d
        WHERE d.id=works.id AND d.status='unavailable')""" if with_status else ""
    rows = db.execute("""SELECT id, title, jp, lang, artist, circle FROM works
        WHERE ((title=? AND title<>'') OR (jp=? AND jp<>'')) AND pages=? """ + active + " LIMIT 51",
        (title, jp, pages)).fetchall()
    if not rows:
        return {"reason": "标题和页数未匹配"}
    if len(rows) > 50:
        return {"reason": "同名候选过多"}
    pool = [(nid,(en,original,pages,lang,artist,circle))
            for nid,en,original,lang,artist,circle in rows]
    nid,reason,ids = evaluate((item.get("title"),item.get("title_jpn"),pages),tags,pool)
    result = {"candidates":ids} if candidates else {}
    if reason=="自动匹配":
        result["id"] = nid
    return {**result,"reason":reason}


def preferences(store, values=None):
    with store.connection() as db:
        if values is None:
            row = db.execute("SELECT value FROM app_settings WHERE key='title_links'").fetchone()
            try:
                values = json.loads(row[0]) if row else {}
            except ValueError:
                values = {}
            if not isinstance(values, dict) or values.get("site") not in TARGETS or values.get("mode") not in MODES:
                return {"site": "source", "mode": "auto"}
        else:
            if set(values) != {"site", "mode"} or values["site"] not in TARGETS or values["mode"] not in MODES:
                raise ValueError("请选择有效的站点和跳转方式。")
            db.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES('title_links',?)", (json.dumps(values),))
    return values


def bind(catalog, payload):
    gid, nid = payload.get("gid"), payload.get("id")
    if set(payload) != {"gid", "id"} or type(gid) is not int or not 0 < gid < 2**63:
        raise ValueError("请选择有效的本地作品。")
    if nid is not None and (type(nid) is not int or not 0 <= nid <= 999999999999):
        raise ValueError("N 站编号无效。")
    with catalog.connection() as db:
        exists = db.execute("SELECT 1 FROM gallery WHERE gid=?", (gid,)).fetchone()
    with catalog.favorites.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if not exists and (nid is not None or not db.execute(
                "SELECT 1 FROM app_settings WHERE key=?",(f"nh_link:{gid}",)).fetchone()):
            raise ValueError("本地目录没有这部作品。")
        batch = link_history.bind(db,gid,nid)
    return {"gid":gid, "id":nid, "batch":batch}


def read_manifest(fetch, sizes=None):
    try:
        data = json.loads(fetch(TREE, 5 << 20))
        revision = data["sha"]
        if data.get("truncated"):
            raise ValueError("目录清单不完整。")
        months = {}
        for item in data["tree"]:
            match = re.fullmatch(MONTH, item["path"])
            if not match or item["type"] != "blob":
                continue
            months[match[1]] = item["sha"]
            size = item.get("size")
            if sizes is not None and type(size) is int and size > 0:
                sizes[match[1]] = size
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, HTTPError):
            exc.close()
        if sizes is not None:
            sizes.clear()
        # Public GitHub API quotas can be exhausted even when normal downloads work.
        source = fetch(DIRECTORY, 6 << 20).decode()
        ref = re.search(r'"currentOid"\s*:\s*"([a-f0-9]{40})"', source)
        revision = ref[1] if ref else ""
        months = dict.fromkeys(re.findall(r'"path"\s*:\s*"' + MONTH + '"', source), "")
    if not re.fullmatch("[a-f0-9]{40}", revision) or not months:
        raise ValueError("GitHub 月份清单不可用，请稍后重试。")
    return revision, dict(sorted(months.items()))


def upload_time(value):
    """The archive exports UPLOAD_DATE in UTC. FORMATTED_DATE can be UTC+7."""
    value = value.strip()
    if re.fullmatch(r"[0-9]{1,12}", value):
        stamp = int(value)
    elif re.fullmatch(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)?", value):
        try:
            moment = datetime.fromisoformat(value)
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=UTC)
            stamp = int((moment - datetime(1970, 1, 1, tzinfo=UTC)).total_seconds())
        except (ValueError, OverflowError):
            return None
    else:
        return None
    return stamp if 0 < stamp <= 253402300799 else None


def archive_rows(data, month, check):
    reader = csv.DictReader(io.TextIOWrapper(io.BytesIO(data), encoding="utf-8-sig", newline=""))
    if not set(FIELDS).issubset(reader.fieldnames or ()):
        raise ValueError(f"{month} 月度文件字段不完整。")
    count = 0
    for row in reader:
        if count % 500 == 0:
            check()
        if None in row or None in row.values() or not re.fullmatch(r"[1-9]\d{0,11}", row["ID"]) or not row["PAGES"].isdigit():
            raise ValueError(f"{month} 第 {reader.line_num} 行格式异常。")
        count += 1
        yield int(row["ID"]), row, upload_time(row.get("UPLOAD_DATE", ""))
    if not count:
        raise ValueError(f"{month} 月度文件没有作品。")


def csv_rows(data, month, check):
    for nid, row, uploaded in archive_rows(data, month, check):
        work = (nid, normalize(row["EN_TITLE"]), normalize(row["JP_TITLE"]),
                int(row["PAGES"]), row["LANGUAGE"], row["ARTIST"], row["GROUP_NAME"], month)
        tags = {kind: [s.strip() for s in row.get(field, "").split(",") if s.strip()]
                for kind, field in (("language", "LANGUAGE"), ("artist", "ARTIST"), ("group", "GROUP_NAME"),
                                    ("parody", "PARODY"), ("character", "CHARACTER"), ("category", "CATEGORY"),
                                    ("tag", "TAGS")) if row.get(field)}
        yield work, (nid, row["EN_TITLE"], row["JP_TITLE"],
                     json.dumps(tags, ensure_ascii=False, separators=(",", ":")), uploaded)


def metadata(path):
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        db.execute("SELECT id,title,jp,pages,lang,artist,circle,month FROM works LIMIT 0")
        revision, count, last = db.execute("SELECT revision,total,last FROM info").fetchone()
        result = {"available": True, "revision": revision, "total": count, "last": last,
                  "extended": db.execute("PRAGMA user_version").fetchone()[0] >= ARCHIVE_VERSION,
                  "known": 0, "checked_at": None, "missing_dates": 0, "queued_tags": 0, "has_details": False}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='nh_tag_queue'").fetchone():
            result["queued_tags"] = db.execute("SELECT count(*) FROM nh_tag_queue").fetchone()[0]
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nh_details'").fetchone():
            result["has_details"] = True
            result["known"] = db.execute("SELECT count(*) FROM nh_details WHERE favorites IS NOT NULL").fetchone()[0]
            result["checked_at"] = db.execute("""SELECT max(checked_at) FROM nh_details
                WHERE checked_at IS NOT NULL AND favorites IS NOT NULL""").fetchone()[0]
            result["missing_dates"] = db.execute(
                "SELECT count(*) FROM nh_details WHERE uploaded IS NULL AND status='active'").fetchone()[0]
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='nh_state'").fetchone():
            # These are the actual N library's last successful merges, even after a restore.
            row = db.execute("""SELECT json_extract(value,'$.nh_catalog.time'),json_extract(value,'$.nh_counts.time')
                FROM nh_state WHERE key='subscription' AND json_valid(value)""").fetchone()
            if row:
                result.update(catalog_synced_at=row[0], counts_synced_at=row[1])
        return result


class NHIndex:
    def __init__(self, directory, network):
        self.path = Path(directory).resolve() / "nh-catalog.sqlite3"
        self.network = network
        self.lock = threading.RLock()
        # A preview, a foreground search and a coverage scan may run together.
        # Only replacing files needs to wait for all three readers on Windows.
        self.search_gate = threading.RLock()
        self.preview_gate = threading.RLock()
        self.coverage_gate = threading.RLock()
        self.quality_gate = threading.RLock()
        self.native_quality_gate = threading.RLock()
        self.rank_gate = threading.RLock()
        self.review_gate = threading.RLock()
        self.discovery_gate = threading.RLock()
        self.alert_gate = threading.RLock()
        self.cancel = threading.Event()
        self.pending_archive = None
        self.thread = None
        self.closed = False
        self.revision = 0
        self.collecting = False
        self.verifying = False
        self.syncing = False
        self.indexing = False
        self.on_change = lambda: None
        self.on_replace = lambda: None
        self.state = {"busy": False, "phase": "idle", "message": "", "done": 0, "months": 0}
        self.refresh()

    @contextmanager
    def pause_searches(self):
        with (self.search_gate, self.preview_gate, self.coverage_gate, self.quality_gate,
              self.native_quality_gate, self.review_gate, self.discovery_gate, self.alert_gate, self.rank_gate):
            yield

    def refresh(self):
        self.revision += 1
        self.info = {"available": False}
        if self.path.is_file():
            try:
                self.info = metadata(self.path)
                with closing(sqlite3.connect(self.path)) as db:
                    if db.execute("""SELECT count(*) FROM sqlite_master
                            WHERE name IN ('inserted_detail','nh_smart_queue','search_changes','nh_tag_queue','nh_waiting_items','observed_at')""").fetchone()[0] < 6:
                        prepare_tables(db)
                        title_indexes(db)
                        db.commit()
                        self.info = metadata(self.path)
            except (OSError, sqlite3.Error) as exc:
                self.state.update(phase="failed", message=storage_message(exc))
            except TypeError:
                self.state.update(phase="failed", message="N 站目录信息不完整，请保留原文件并核对备份。")

    def status(self):
        with self.lock:
            if self.pending_archive and self.pending_archive[3] != self.revision:
                self.pending_archive = None
                self.state.update(phase="changed", message="检查后本地资料已变化，请重新检查历史目录。")
            return {**self.info, **self.state, "collecting": self.collecting, "syncing": self.syncing,
                    "indexing": self.indexing, "verifying": self.verifying,
                    "archive_plan": self.pending_archive[0] if self.pending_archive else None,
                    "available": bool(self.info.get("total"))}

    def resolve(self, items, store):
        with self.lock:
            if not self.info.get("total") or not items:
                return
            try:
                with closing(sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True)) as db, store.connection() as saved:
                    for item in items:
                        link = match(item, db, with_status=self.info["has_details"])
                        row = saved.execute("SELECT value FROM app_settings WHERE key=?", (f"nh_link:{item['gid']}",)).fetchone()
                        if row and re.fullmatch(r"\d{1,12}", row[0]):
                            link["override"] = int(row[0])
                        if link.get("id") and saved.execute("SELECT 1 FROM app_settings WHERE key=?",
                                (f"nh_reject:{item['gid']}:{link['id']}",)).fetchone():
                            link.pop("id")
                            link["reason"] = "已否决此版本"
                        item["nh"] = link
            except sqlite3.Error:
                for item in items:
                    item.pop("nh", None)
                self.refresh()

    def start(self, *, dates_only=False, check_only=False, plan_id=None):
        with self.lock:
            if self.closed or self.state["busy"]:
                raise ValueError("服务正在关闭或已有 N 站目录任务运行。")
            if self.indexing:
                raise ValueError("跨站索引正在更新，请稍后再试或先取消索引任务。")
            if self.collecting or self.verifying or self.syncing:
                raise ValueError("请先暂停 N 站采集，等当前请求结束后再更新历史目录。")
            if dates_only and not self.info.get("total"):
                raise ValueError("请先准备 N 站目录。")
            checked = None
            if plan_id is not None:
                if not self.pending_archive or plan_id != self.pending_archive[0]["id"]:
                    raise ValueError("历史目录检查结果已失效，请重新检查。")
                _, revision, months, local_revision = self.pending_archive
                if local_revision != self.revision:
                    self.pending_archive = None
                    raise ValueError("检查后本地资料已变化，请重新检查历史目录。")
                checked = (revision, months)
            self.pending_archive = None
            self.cancel.clear()
            self.state.update(busy=True, phase="running", operation_id=secrets.token_hex(8),
                              message="正在核对本地缺失日期…" if dates_only
                              else "正在准备历史目录…" if checked else "正在读取 GitHub 月份清单…",
                              done=0, months=0, check_only=check_only, dates_only=dates_only,
                              repaired=0, remaining_dates=None)
            self.thread = threading.Thread(target=self._run, args=(checked,), name="nh-catalog", daemon=True)
            self.thread.start()
            return self.status()

    def stop(self, plan_id=None):
        with self.lock:
            if plan_id is not None:
                if self.state["busy"] or not self.pending_archive or plan_id != self.pending_archive[0]["id"]:
                    raise ValueError("历史目录检查结果已变化，请核对当前状态。")
                self.pending_archive = None
                self.state.update(phase="cancelled", message="已取消，未下载月度文件。")
            elif self.state["busy"]:
                self.cancel.set()
                self.state.update(phase="cancelling", message="正在取消，等待当前请求结束…")
            return self.status()

    def close(self):
        with self.lock:
            self.closed = True
            self.stop()
        if self.thread:
            self.thread.join(timeout=2)

    def _check(self):
        if self.cancel.is_set():
            raise Cancelled()

    def _progress(self, message, **progress):
        with self.lock:
            self._check()
            self.state.update(message=message, **progress)

    def _fetch(self, url, limit):
        request = Request(url, headers={"User-Agent":"ExCatalog-NH-Index", "Accept-Encoding":"identity"})
        for attempt in range(3):
            self._check()
            try:
                with network_urlopen(request, timeout=18, network=self.network) as response:
                    size = int(response.headers.get("Content-Length", 0))
                    data = bytearray()
                    while chunk := response.read(256 * 1024):
                        self._check()
                        data.extend(chunk)
                        if len(data) > limit:
                            raise ValueError("目录文件超出大小限制。")
                    if size and size != len(data):
                        raise OSError("incomplete")
                    return data
            except OSError as exc:
                if isinstance(exc, HTTPError):
                    exc.close()
                if attempt == 2 or isinstance(exc, HTTPError) and exc.code < 500:
                    raise
                self.cancel.wait(1+attempt)

    def _month(self, revision, month, blob):
        data = self._fetch(f"{RAW}/{revision}/by_month/{month}.csv", 96 << 20)
        digest = hashlib.sha1(f"blob {len(data)}\0".encode(), usedforsecurity=False)
        digest.update(data)
        if blob and blob != digest.hexdigest():
            raise ValueError(f"{month} 月度文件校验未通过。")
        return data, digest.hexdigest()

    def _repair_dates(self):
        # Do not replace the catalog, change its source revision, or touch the collector cursor.
        with closing(sqlite3.connect(self.path)) as db:
            # Track exact missing IDs. Equal counts need not mean the same works.
            db.execute("""CREATE TEMP TABLE gaps AS SELECT w.id,coalesce(w.month,'') AS month
                FROM works w LEFT JOIN nh_details d ON d.id=w.id WHERE d.uploaded IS NULL
                AND d.status IS NOT 'unavailable'""")
            db.execute("CREATE UNIQUE INDEX gaps_id ON gaps(id)")
            gaps = dict(db.execute("SELECT month,count(*) FROM gaps GROUP BY month"))
            remaining = sum(gaps.values())
            with db:
                db.execute("""CREATE TABLE IF NOT EXISTS nh_date_repair(
                    month TEXT PRIMARY KEY, source TEXT NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS nh_date_gaps(
                    id INTEGER PRIMARY KEY, month TEXT NOT NULL)""")
                new = {r[0] for r in db.execute("""SELECT DISTINCT g.month FROM gaps g
                    LEFT JOIN nh_date_gaps d ON d.id=g.id WHERE g.month IS NOT d.month""")}
                if "" in new:
                    db.execute("DELETE FROM nh_date_repair")
                else:
                    db.executemany("DELETE FROM nh_date_repair WHERE month=?", ((m,) for m in new))
                db.execute("DELETE FROM nh_date_gaps WHERE id NOT IN (SELECT id FROM gaps)")
                db.execute("""INSERT OR REPLACE INTO nh_date_gaps SELECT g.* FROM gaps g
                    LEFT JOIN nh_date_gaps d ON d.id=g.id WHERE g.month IS NOT d.month""")
            self._progress("正在读取 GitHub 月份清单…", remaining_dates=remaining)
            if not remaining:
                return "有效作品的上传时间均已齐全，无需下载。"
            revision, months = read_manifest(self._fetch)
            # API-only and subscription records may have no month. Search all files in that case.
            if "" not in gaps:
                months = {m: sha for m, sha in months.items() if m in gaps}
            saved = dict(db.execute("SELECT month,source FROM nh_date_repair"))
            repaired = skipped = 0
            for step, (month, blob) in enumerate(months.items(), 1):
                self._progress(f"正在按编号回填 {month}，已补 {repaired:,} 部…",
                               months=len(months), done=step-1)
                if saved.get(month) == (blob or revision):
                    skipped += 1
                    self._progress(f"{month} 文件和缺口均无新增，已跳过下载。", done=step)
                    continue
                data, _ = self._month(revision, month, blob)
                dates = []
                for nid, row, stamp in archive_rows(data, month, self._check):
                    if "UPLOAD_DATE" not in row:
                        raise ValueError(f"{month} 月度文件缺少上传时间字段，请稍后重试。")
                    if stamp:
                        dates.append((stamp, nid))
                self._check()
                with db:
                    # Old eight-column archives do not necessarily have a corresponding details row.
                    changed = db.executemany("""INSERT INTO nh_details(id,english,japanese,uploaded,status)
                        SELECT w.id,w.title,w.jp,?,'archive' FROM works w
                        LEFT JOIN nh_details d ON d.id=w.id
                        WHERE w.id=? AND d.uploaded IS NULL AND d.status IS NOT 'unavailable'
                        ON CONFLICT(id) DO UPDATE SET uploaded=excluded.uploaded""", dates).rowcount
                    if changed:
                        db.executemany("DELETE FROM nh_date_gaps WHERE id=?", ((nid,) for _, nid in dates))
                    db.execute("INSERT OR REPLACE INTO nh_date_repair VALUES(?,?)", (month, blob or revision))
                    self._check()
                repaired += changed
                remaining -= changed
                with self.lock:
                    self.state.update(done=step, repaired=repaired, remaining_dates=remaining)
                if not remaining:
                    break
            with db:
                if not remaining and db.execute("PRAGMA user_version").fetchone()[0] == 2:
                    db.execute(f"PRAGMA user_version={ARCHIVE_VERSION}")
            return (f"已按编号回填 {repaired:,} 部，保留已有日期。"
                    + (f"跳过 {skipped} 个已核验月份。" if skipped else "")
                    + (f"仍缺 {remaining:,} 部，可用「智能补缺与采样」预估逐部补查。" if remaining
                       else "有效作品的上传时间均已齐全。"))

    def _build(self, revision, months, stage):
        self._progress("正在准备 N 站目录…", months=len(months))
        with closing(sqlite3.connect(stage.as_uri(), timeout=5, uri=True)) as db:
            prepare_tables(db)
            if self.info["available"]:
                db.execute("ATTACH DATABASE ? AS old", (self.path.as_uri()+"?mode=ro",))
            # A partial file from the old importer lacks original titles, tags and dates.
            if db.execute("PRAGMA user_version").fetchone()[0] < ARCHIVE_VERSION or db.execute(
                    "SELECT 1 FROM info LIMIT 1").fetchone():
                with db:
                    for table in ("works", "imports", "info", "nh_details", "nh_tags", "nh_state",
                                  "nh_covers", "favorite_history", "nh_dirty", "feed_pairs", "feed_only",
                                  "nh_smart_queue", "nh_waiting_items", "nh_issues", "nh_tag_queue", "nh_tag_pending"):
                        db.execute("DELETE FROM " + table)
                    db.execute(f"PRAGMA user_version={ARCHIVE_VERSION}")
            cached = {m:(b,r) for m,b,r in db.execute("SELECT * FROM imports")}
            def remove_month(month):
                db.execute("DELETE FROM nh_details WHERE id IN (SELECT id FROM works WHERE month=?)", (month,))
                db.execute("DELETE FROM works WHERE month=?", (month,))
                db.execute("DELETE FROM imports WHERE month=?", (month,))
            with db:
                for month in cached.keys() - months.keys():
                    remove_month(month)
            for step, (month, blob) in enumerate(months.items()):
                self._progress(f"正在处理 {month} 的作品…", done=step)
                if month in cached and (cached[month][1] == revision or blob and cached[month][0] == blob):
                    continue
                reuse = self.info.get("extended") and blob and db.execute(
                    "SELECT 1 FROM old.imports WHERE month=? AND blob=?", (month, blob)).fetchone()
                if not reuse:
                    data, blob = self._month(revision, month, blob)
                with db:
                    if month in cached:
                        remove_month(month)
                    if reuse:
                        db.execute("INSERT INTO works SELECT * FROM old.works WHERE month=?", (month,))
                        db.execute("""INSERT INTO nh_details SELECT d.* FROM old.works w
                            JOIN old.nh_details d ON d.id=w.id WHERE w.month=?""", (month,))
                    else:
                        rows = list(csv_rows(data, month, self._check))
                        db.executemany("INSERT INTO works VALUES(?,?,?,?,?,?,?,?)", (w for w, _ in rows))
                        db.executemany("""INSERT INTO nh_details(id,english,japanese,tags,uploaded,status)
                            VALUES(?,?,?,?,?,'archive')""", (d for _, d in rows))
                    db.execute("INSERT OR REPLACE INTO imports VALUES(?,?,?)", (month,blob,revision))
            self._progress("正在建立标题索引并检查目录…", done=len(months))
            db.set_progress_handler(lambda: int(self.cancel.is_set()), 20000)
            with db:
                if self.info.get("has_details"):
                    db.execute("""UPDATE nh_details AS a SET uploaded=d.uploaded FROM old.nh_details d
                        WHERE a.id=d.id AND d.status='archive' AND d.uploaded IS NOT NULL
                        AND d.uploaded IS NOT a.uploaded""")
                    # The archive can be months behind the API. Keep every live observation,
                    # even for a changed or removed CSV month, and fill any missing dates.
                    db.execute("""INSERT OR REPLACE INTO works
                        SELECT w.id,w.title,w.jp,w.pages,w.lang,w.artist,w.circle,coalesce(a.month,'')
                        FROM old.nh_details d JOIN old.works w ON w.id=d.id
                        LEFT JOIN works a ON a.id=d.id WHERE d.status<>'archive'""")
                    db.execute("""INSERT OR REPLACE INTO nh_details
                        SELECT d.id,d.english,d.japanese,d.tags,coalesce(d.uploaded,a.uploaded),
                               d.favorites,d.checked_at,d.updated_at,d.status
                        FROM old.nh_details d LEFT JOIN nh_details a ON a.id=d.id
                        WHERE d.status<>'archive'""")
                    db.execute("INSERT INTO nh_tags SELECT * FROM old.nh_tags")
                    if db.execute("SELECT 1 FROM old.sqlite_master WHERE name='nh_tag_queue'").fetchone():
                        db.execute("INSERT INTO nh_tag_pending SELECT * FROM old.nh_tag_pending WHERE id IN (SELECT id FROM works)")
                        db.execute("INSERT INTO nh_tag_queue SELECT * FROM old.nh_tag_queue WHERE tag_id IN (SELECT tag_id FROM nh_tag_pending)")
                    db.execute("INSERT INTO nh_state SELECT * FROM old.nh_state")
                    if db.execute("SELECT 1 FROM old.sqlite_master WHERE name='nh_date_gaps'").fetchone():
                        db.execute("CREATE TABLE IF NOT EXISTS nh_date_gaps(id INTEGER PRIMARY KEY, month TEXT NOT NULL)")
                        db.execute("CREATE TABLE IF NOT EXISTS nh_date_repair(month TEXT PRIMARY KEY, source TEXT NOT NULL)")
                        for table in ("nh_date_gaps","nh_date_repair"):
                            db.execute("DELETE FROM " + table)
                            db.execute(f"INSERT INTO {table} SELECT * FROM old.{table}")
                    if db.execute("SELECT 1 FROM old.sqlite_master WHERE name='nh_waiting_items'").fetchone():
                        db.execute("INSERT INTO nh_waiting_items SELECT * FROM old.nh_waiting_items")
                    if db.execute("SELECT 1 FROM old.sqlite_master WHERE name='nh_smart_queue'").fetchone():
                        db.execute("INSERT INTO nh_smart_queue SELECT * FROM old.nh_smart_queue")
                        db.execute("""INSERT INTO nh_issues SELECT * FROM old.nh_issues
                            WHERE id IN (SELECT id FROM works)""")
                    if db.execute("SELECT 1 FROM old.sqlite_master WHERE name='favorite_history'").fetchone():
                        db.execute("INSERT OR REPLACE INTO favorite_history SELECT * FROM old.favorite_history")
                        db.execute("INSERT OR REPLACE INTO nh_covers SELECT * FROM old.nh_covers")
                        db.execute("INSERT OR REPLACE INTO feed_pairs SELECT * FROM old.feed_pairs")
                        db.execute("INSERT OR REPLACE INTO feed_only SELECT * FROM old.feed_only")
                title_indexes(db)
                db.execute("DELETE FROM nh_dirty")
                db.execute("UPDATE nh_generation SET value=hex(randomblob(16))")
                total = db.execute("SELECT count(*) FROM works").fetchone()[0]
                db.execute("DELETE FROM info")
                db.execute("INSERT INTO info VALUES(?,?,?)", (revision,total,max(months)))
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("新目录未通过完整性检查。")

    def _plan_archive(self):
        if not self.info["available"] and self.path.is_file():
            raise ValueError("目录信息无法读取，为保留现有资料，请先核对文件和备份。")
        sizes = {}
        revision, months = read_manifest(self._fetch, sizes)
        self._check()
        old, cached = {}, {}
        if self.info["available"]:
            with closing(sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True)) as db:
                old = dict(db.execute("SELECT month,blob FROM imports"))
        extended = self.info.get("extended", False)
        same = revision == self.info.get("revision")
        added = [m for m in months if m not in old]
        changed = [m for m, blob in months.items() if m in old and not same and (not blob or blob != old[m])]
        removed = sorted(old.keys() - months.keys())
        if extended and (same or not (added or changed or removed)):
            return "GitHub 历史文件没有变化，无需下载。"
        stage = self.path.with_suffix(".partial")
        if stage.is_file() and not stage.is_symlink():
            with closing(sqlite3.connect(stage.as_uri()+"?mode=ro", uri=True)) as db:
                if db.execute("PRAGMA user_version").fetchone()[0] >= ARCHIVE_VERSION and not db.execute(
                        "SELECT 1 FROM info LIMIT 1").fetchone():
                    cached = {m:(b,r) for m,b,r in db.execute("SELECT * FROM imports")}
        needed = []
        for month, blob in months.items():
            if month in cached and (cached[month][1] == revision or blob and cached[month][0] == blob):
                continue
            if not (extended and blob and old.get(month) == blob):
                needed.append(month)
        size = sum(sizes[m] for m in needed) if all(m in sizes for m in needed) else None
        kind = "import" if not old else "update" if extended else "rebuild"
        plan = dict(id=secrets.token_hex(12), kind=kind, latest=max(months), added=added, changed=changed,
                    removed=removed, download_count=len(needed), download_size=size, total=len(months))
        if kind == "rebuild":
            reason = ("公开历史文件没有变化，" if same else "") + "本地历史目录格式较旧，可按需重建。"
        elif kind == "import":
            reason = f"可导入截至 {max(months)} 的公开历史文件。"
        else:
            reason = f"新增 {len(added)} 个月，变更 {len(changed)} 个月，移除 {len(removed)} 个月。"
        if size is None:
            estimate = "大小暂不可用"
        else:
            estimate = f"约 {size/1024**2:,.1f} MiB" if size >= 1024**2 else f"{size:,} 字节"
        with self.lock:
            self._check()
            self.pending_archive = (plan, revision, months, self.revision)
        return reason + (f"需下载 {len(needed)} 个文件（{estimate}）。" if needed else "可复用本地文件，无需下载。")

    def _update_archive(self, checked=None):
        revision, months = checked or read_manifest(self._fetch)
        self._check()
        if revision == self.info.get("revision") and self.info.get("extended"):
            return "N 站历史目录已是当前公开版本。"
        stage = self.path.with_suffix(".partial")
        if stage.is_symlink():
            raise ValueError("目录暂存文件不能是符号链接。")
        self._build(revision, months, stage)
        info = metadata(stage)
        with self.pause_searches(), self.lock:
            self._check()
            stage.replace(self.path)
            self.info = info
            self.revision += 1
            self.on_replace()
        return "已更新 N 站历史目录。跨站索引将在后台更新。"

    def _run(self, checked=None):
        dates_only = self.state["dates_only"]
        check_only = self.state["check_only"]
        try:
            if dates_only:
                message = self._repair_dates()
            elif check_only:
                message = self._plan_archive()
            else:
                message = self._update_archive(checked)
            phase = "success"
        except Exception as exc:
            phase = "failed"
            if self.cancel.is_set() or isinstance(exc, Cancelled):
                phase, message = "cancelled", "已取消回填。" if dates_only else "已取消。下次可复用已完成的月份。"
                if check_only:
                    message = "已取消检查，未下载月度文件。"
            elif isinstance(exc, HTTPError):
                message = f"GitHub 返回 HTTP {exc.code}，请稍后重试。"
            elif isinstance(exc, (ValueError, csv.Error)) and not isinstance(exc, UnicodeError):
                message = str(exc) if str(exc).startswith(("目录","GitHub","新目录","无法解密")) or re.match(r"^\d{4}-\d\d ", str(exc)) else "月度目录格式异常，请稍后重试。"
            elif isinstance(exc, (sqlite3.Error, PermissionError)) or getattr(exc, "errno", None) == errno.ENOSPC:
                message = storage_message(exc)
            else:
                message = ("无法读取 GitHub 月份清单，请检查网络与代理，未下载月度文件。" if check_only
                           else "N 站目录下载失败，请检查 GitHub 连接、代理和本地磁盘后重试。")
        if dates_only:
            if phase != "success":
                if self.state["repaired"]:
                    message += f" 已回填 {self.state['repaired']:,} 部，下次可复用已完成的月份。"
                else:
                    message += " 本次未写入新的日期。"
            if self.state["repaired"]:
                try:
                    info = metadata(self.path)
                    with self.lock:
                        self.info = info
                        self.revision += 1
                except (sqlite3.Error, OSError) as exc:
                    phase, message = "failed", message + "缺口统计暂无法确认。" + storage_message(exc)
        with self.lock:
            self.state.update(busy=False, phase=phase, message=message)
        if (phase == "success" and not check_only) or self.state["repaired"]:
            self.on_change()
