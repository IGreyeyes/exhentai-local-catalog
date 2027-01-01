"""Disposable indexes. The original catalogs and personal overrides remain authoritative."""
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
import hashlib
import json
import re
import sqlite3
import threading
import time
from functools import lru_cache
from itertools import groupby
from operator import itemgetter

from edition_match import evaluate, lookup_key, review_key
from nh_catalog import normalize
from translations import NAMESPACE_NAMES
import review_index


INDEX_VERSION = "3"
BATCH = 10000
cancel_query = ContextVar("cancel_query", default=None)


def query_progress():
    """Keep the SQL deadline and stop obsolete HTTP work on the same connection."""
    deadline = time.monotonic() + 30
    cancelled = cancel_query.get()
    check_at = 0

    def stop():
        nonlocal check_at
        now = time.monotonic()
        if now > deadline:
            return True
        if cancelled is not None and now >= check_at:
            check_at = now + .025
            return cancelled()
        return False

    return stop

SCHEMA = """
    CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS editions(gid INTEGER PRIMARY KEY, en INTEGER, jp INTEGER, pages INTEGER,
        exact_en INTEGER, exact_jp INTEGER);
    CREATE TABLE IF NOT EXISTS native(id INTEGER PRIMARY KEY, en INTEGER, jp INTEGER,
        signature BLOB, category TEXT, available INTEGER, terms TEXT, pages INTEGER,
        exact_en INTEGER, exact_jp INTEGER);
    CREATE INDEX IF NOT EXISTS unavailable_native ON native(id) WHERE available=0;
    CREATE TABLE IF NOT EXISTS terms(id INTEGER PRIMARY KEY, name TEXT UNIQUE);
    CREATE TABLE IF NOT EXISTS postings(id INTEGER, term INTEGER, PRIMARY KEY(term,id)) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS pairs(gid INTEGER PRIMARY KEY, nid INTEGER, reason TEXT,
        candidates TEXT, proof TEXT);
    CREATE INDEX IF NOT EXISTS pair_n ON pairs(nid);
    CREATE TABLE IF NOT EXISTS manual(gid INTEGER PRIMARY KEY, nid INTEGER);
    CREATE INDEX IF NOT EXISTS manual_n ON manual(nid);
    CREATE TABLE IF NOT EXISTS links(gid INTEGER PRIMARY KEY, nid INTEGER UNIQUE, mode TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS rejected(gid INTEGER, nid INTEGER, PRIMARY KEY(gid,nid)) WITHOUT ROWID;
    CREATE VIEW IF NOT EXISTS dismissed AS
        SELECT DISTINCT r.gid FROM rejected r JOIN pairs p ON p.gid=r.gid WHERE NOT EXISTS (
            SELECT 1 FROM json_each(p.candidates) j WHERE NOT EXISTS (
                SELECT 1 FROM rejected x WHERE x.gid=r.gid AND x.nid=j.value));
    CREATE VIEW IF NOT EXISTS pending AS SELECT p.* FROM pairs p
        WHERE p.gid NOT IN (SELECT gid FROM links)
          AND p.gid NOT IN (SELECT gid FROM manual)
          AND p.gid NOT IN (SELECT gid FROM dismissed);
    CREATE TEMP TABLE dirty(gid INTEGER PRIMARY KEY);
    CREATE TEMP TABLE affected(nid INTEGER PRIMARY KEY);
    CREATE TEMP TABLE keys(k INTEGER PRIMARY KEY);
""" + review_index.SCHEMA + review_index.TEMP
INDEXES = (
    "CREATE INDEX IF NOT EXISTS e_en ON editions(en,exact_en) WHERE en IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS e_jp ON editions(jp,exact_jp) WHERE jp IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS n_en ON native(en,exact_en) WHERE en IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS n_jp ON native(jp,exact_jp) WHERE jp IS NOT NULL",
)


def signature(values):
    return hashlib.blake2b(repr(values).encode(), digest_size=16).digest()


def tags_for(tags, language, artist, circle):
    grouped = json.loads(tags) if tags else {}
    for kind, value in (("language", language), ("artist", artist), ("group", circle)):
        if value and not grouped.get(kind):
            grouped[kind] = value.split(",")
    return sorted({kind + ":" + normalize(value) for kind, values in grouped.items()
                   if kind != "unresolved" and isinstance(values, list)
                   for value in values if isinstance(value, str) and value.strip()})


@lru_cache(maxsize=4096)
def _tag_tuple(raw):
    return tuple(sorted(json.loads(raw)))


def manual_links(store):
    with store.connection() as db:
        return {int(key[8:]): int(value) for key, value in db.execute(
            "SELECT key,value FROM app_settings WHERE key GLOB 'nh_link:*'")
            if re.fullmatch(r"[1-9]\d{0,17}", key[8:]) and re.fullmatch(r"\d{1,12}", value)}


def rejected_links(store):
    with store.connection() as db:
        return {(int(gid), int(nid)) for key, in db.execute(
            "SELECT key FROM app_settings WHERE key GLOB 'nh_reject:*'")
            for gid, nid in re.findall(r"^nh_reject:([1-9]\d{0,17}):([1-9]\d{0,11})$", key)}


def reconcile(db, manual, rejected, *, all_rows=False, old_path=None):
    """Resolve both directions. Never pick an arbitrary winner in a many-to-one match."""
    old = set(db.execute("SELECT gid,nid FROM rejected"))
    if old != rejected:
        db.executemany("INSERT OR IGNORE INTO touched VALUES(?)", ((g,) for g, _ in old ^ rejected))
        db.executemany("INSERT OR IGNORE INTO affected VALUES(?)", ((n,) for _, n in old ^ rejected))
        db.executemany("DELETE FROM rejected WHERE gid=? AND nid=?", old-rejected)
        db.executemany("INSERT INTO rejected VALUES(?,?)", rejected-old)
    before = dict(db.execute("SELECT gid,nid FROM manual"))
    if before != manual:
        changed = {gid for gid in before.keys() | manual.keys() if before.get(gid) != manual.get(gid)}
        db.executemany("INSERT OR IGNORE INTO touched VALUES(?)", ((g,) for g in changed))
        db.executemany("INSERT OR IGNORE INTO affected VALUES(?)",
                       ((m[g],) for g in changed for m in (manual, before) if m.get(g)))
        db.executemany("INSERT OR IGNORE INTO affected SELECT nid FROM pairs WHERE gid=? AND nid IS NOT NULL",
                       ((gid,) for gid in changed))
        db.executemany("DELETE FROM manual WHERE gid=?", ((g,) for g in changed if g not in manual))
        db.executemany("INSERT OR REPLACE INTO manual VALUES(?,?)", ((g,manual[g]) for g in changed if g in manual))
    review_index.remember(db, old_path if all_rows else None)
    if all_rows:
        db.execute("DELETE FROM links")
    else:
        db.execute("DELETE FROM links WHERE nid IN (SELECT nid FROM affected)")
    scope = "" if all_rows else "AND m.nid IN (SELECT nid FROM affected)"
    db.execute(f"""INSERT INTO links
        SELECT min(m.gid),m.nid,'manual' FROM manual m JOIN editions e ON e.gid=m.gid
        JOIN native n ON n.id=m.nid WHERE m.nid>0 {scope}
        GROUP BY m.nid HAVING COUNT(*)=1""")
    scope = "" if all_rows else "AND p.nid IN (SELECT nid FROM affected)"
    db.execute(f"""INSERT INTO links
        SELECT min(p.gid),p.nid,'auto' FROM pairs p
        WHERE p.nid IS NOT NULL {scope}
        AND NOT EXISTS(SELECT 1 FROM manual m WHERE m.gid=p.gid)
        AND NOT EXISTS(SELECT 1 FROM manual m WHERE m.nid=p.nid)
        AND NOT EXISTS(SELECT 1 FROM rejected r WHERE r.gid=p.gid AND r.nid=p.nid)
        GROUP BY p.nid HAVING COUNT(*)=1 AND min(p.reason)='自动匹配'""")
    if all_rows or old != rejected or before != manual or db.execute("SELECT 1 FROM affected LIMIT 1").fetchone():
        db.execute("INSERT OR REPLACE INTO meta VALUES('view_id',hex(randomblob(12)))")


def _stats(db, sizes=None):
    total = db.execute("SELECT count(*) FROM links").fetchone()[0]
    manual = db.execute("SELECT count(*) FROM manual m CROSS JOIN links l ON l.gid=m.gid").fetchone()[0]
    auto = total - manual
    pending = db.execute("""SELECT (SELECT count(*) FROM pairs) - ?
        - (SELECT count(*) FROM manual m CROSS JOIN pairs p ON p.gid=m.gid)
        - (SELECT count(*) FROM dismissed WHERE gid NOT IN (SELECT gid FROM manual))""", (auto,)).fetchone()[0]
    if sizes is None:
        sizes = (db.execute("SELECT count(*) FROM editions").fetchone()[0],
                 db.execute("SELECT count(*) FROM native").fetchone()[0])
    return dict(matched=total, automatic=auto, manual=manual, pending=pending, ex=sizes[0], nh=sizes[1],
                **review_index.statistics(db))


class IndexCancelled(Exception):
    pass


class CrossIndex:
    def __init__(self, catalog, index):
        from match_batch import ReviewBatch
        self.catalog, self.index = catalog, index
        self.batch = ReviewBatch(self)
        self.path = index.path.with_name("cross-index.sqlite3")
        self.stage = self.path.with_name("cross-index.build.sqlite3")
        self.cancel = threading.Event()
        self.lock = threading.RLock()
        self.thread = None
        self.monitor = None
        self.last_page = None
        self.search_cache = {}
        self.cache_lock = threading.Lock()
        self.rank_cache = {}
        self.rank_views = {}
        self.review_cache = {}
        self.revision = 0
        self.view_id = None
        self.closed = False
        self.requested = False
        self.overrides_pending = False
        self.state = dict(phase="idle", busy=False, ready=False, message="尚未安装 N 站目录。")
        index.on_change = self.request
        index.on_replace = self.replaced
        self.reload(catalog)

    def _stamp(self):
        stat = self.catalog.path.stat()
        return f"{stat.st_mtime_ns}:{stat.st_size}"

    def _generation(self):
        with closing(sqlite3.connect(self.index.path.as_uri()+"?mode=ro", uri=True)) as db:
            return db.execute("SELECT value FROM nh_generation WHERE key=1").fetchone()[0]

    def reload(self, catalog):
        self.release_reader()
        self.batch.plan = None
        self.view_id = None
        self.catalog = catalog
        self.tags = set()
        self.namespaces = {}
        self.orders = None
        self.tag_names = {}
        self.state = dict(phase="idle", busy=False, ready=False, message="尚未安装 N 站目录。")
        self.requested = bool(self.index.info.get("total"))
        if not self.requested:
            return
        self.state["message"] = "正在等待建立跨站索引。"
        if not self.path.exists():
            return
        try:
            with closing(sqlite3.connect(self.path)) as db:
                meta = dict(db.execute("SELECT key,value FROM meta"))
                if (meta.get("format") == INDEX_VERSION and meta.get("e") == self._stamp()
                        and meta.get("n") == self._generation()):
                    self._ready(db, meta)
        except (sqlite3.Error, OSError, ValueError, KeyError):
            self.state["message"] = "需要重新核对跨站索引。"

    def request(self):
        self.requested = True

    def replaced(self):
        self.state.update(ready=False, phase="idle", message="目录已切换，正在等待核对新版本。")
        self.request()

    def tick(self):
        # A publisher and the service loop can tick together after a catalog merge.
        # Wait for start() to finish publishing a joinable worker before returning.
        with self.lock:
            if (not self.requested or self.closed or self.state["busy"] or self.index.state["busy"]
                    or self.index.syncing or not self.index.info.get("total")):
                return
            try:
                self.start()
            except ValueError:
                pass

    def status(self):
        with self.lock:
            return dict(self.state, view_id=self.view_id)

    def start(self, *, rebuild=False):
        with self.lock, self.index.lock:
            if self.batch.state["busy"]:
                raise ValueError("正在批量审核，完成后可更新索引。")
            if self.closed or self.state["busy"] or self.index.state["busy"] or self.index.syncing:
                raise ValueError("跨站索引、目录更新或同步正在运行，请稍后再试。")
            if not self.index.info.get("total"):
                raise ValueError("请先下载、同步或采集 N 站目录。")
            self.cancel.clear()
            self.requested = False
            self.index.indexing = True
            self.state.update(busy=True, phase="running", message="正在检查目录变化…",
                              done=0, total=0, resumed=False, resumable=False)
            self.thread = threading.Thread(target=self._run, args=(rebuild,), daemon=True, name="cross-index")
            self.thread.start()
            return self.status()

    def stop(self):
        with self.lock:
            if self.state["busy"]:
                self.cancel.set()
                self.requested = False
                self.state.update(phase="cancelling", message="正在取消索引更新…")
            return self.status()

    def close(self):
        self.closed = True
        self.batch.close()
        self.stop()
        if self.thread:
            self.thread.join()
        with self.index.pause_searches():
            self.release_reader()

    def release_reader(self):
        # SQLite data_version values from two different monitors are unrelated.
        self.revision += 1
        if self.monitor:
            self.monitor.close()
            self.monitor = None
        self.last_page = None
        self.search_cache.clear()
        self.review_cache.clear()
        self.rank_cache.clear()
        self.rank_views.clear()

    def _monitor(self):
        if self.monitor is None:
            path = self.catalog.favorites.path
            self.monitor = sqlite3.connect(path.as_uri()+"?mode=rw",uri=True,check_same_thread=False)
        return self.monitor

    @contextmanager
    def preferences(self):
        with self.lock, self._monitor() as db:
            yield db

    def version(self):
        # data_version covers the WAL and other writers, including collection,
        # marks and subscriptions. Search history alone has no effect on results.
        with self.lock:
            edited = self._monitor().execute("PRAGMA data_version").fetchone()[0]
        def stamp(path):
            try:
                return path.stat().st_mtime_ns
            except FileNotFoundError:
                return 0
        native = self.index.path
        return (self.revision, edited, self.index.revision, stamp(native),
                stamp(native.with_name(native.name + "-wal")))

    def _progress(self, message, done=0, total=0):
        if self.cancel.is_set():
            raise IndexCancelled()
        self.state.update(message=message, done=done, total=total)

    def tag_orders(self):
        if self.orders is None:
            from dual_search import labels
            with self.connection() as db:
                rows = [(name, name.partition(":")[0], name.partition(":")[2].casefold(), count)
                        for name,count in db.execute("""SELECT t.name,totals.n FROM
                        (SELECT term,count(*) AS n FROM cx.postings GROUP BY term) totals
                        JOIN cx.terms t ON t.id=totals.term""")]
            self.tag_names = {k:v["name"] for k,v in labels(self.catalog,(r[0] for r in rows)).items()}
            rows.sort(key=lambda row:(row[2],row[0]))
            self.orders = {"az": rows, "popular": sorted(rows,key=lambda row:-row[3])}
        return self.orders

    def _ready(self, db, meta):
        view_id = meta.get("view_id","")
        if self.state["ready"] and self.view_id == view_id:
            self.state.update(updated=int(meta["updated"]), phase="done", done=0, total=0,
                              rechecked=int(meta.get("rechecked",0)))
            return
        self.view_id = view_id
        self.revision += 1
        with self.cache_lock:
            self.search_cache.clear()
        self.rank_cache.clear()
        self.last_page = None
        self.orders = None
        self.tags = {r[0] for r in db.execute("SELECT name FROM terms")}
        namespaces = {tag.partition(":")[0] for tag in self.tags}
        names = {**NAMESPACE_NAMES,"tag":"N 站标签","category":"作品类型"}
        self.namespaces = {key:names.get(key,key) for key in sorted(namespaces)}
        self.state.update(**json.loads(meta["stats"]), ready=True, updated=int(meta["updated"]),
                          message="索引已就绪。", phase="done", done=0, total=0,
                          rechecked=int(meta.get("rechecked",0)))

    @staticmethod
    def _save(db, **values):
        db.executemany("INSERT OR REPLACE INTO meta VALUES(?,?)",
                       ((k, str(v)) for k, v in values.items()))
        db.commit()

    def _run(self, rebuild):
        building = rebuild or not self.state["ready"] or self.stage.is_file()
        try:
            if rebuild:
                self.stage.unlink(missing_ok=True)
            stamp, generation = self._stamp(), self._generation()
            if not building:
                with closing(sqlite3.connect(self.path)) as current:
                    live = dict(current.execute("SELECT key,value FROM meta"))
                building = live.get("e") != stamp or live.get("n") != generation
            target = self.stage if building else self.path
            if building and self.stage.exists():
                try:
                    with closing(sqlite3.connect(self.stage)) as db:
                        saved = dict(db.execute("SELECT key,value FROM meta"))
                    resume = (saved.get("format") == INDEX_VERSION and saved.get("e") == stamp
                              and saved.get("n") == generation)
                except sqlite3.Error:
                    resume = False
                if resume:
                    self.state.update(resumed=True, message="正在从已保存的进度继续…")
                else:
                    self.stage.unlink()
            with closing(sqlite3.connect(target.as_uri(), uri=True, timeout=20)) as db, db:
                db.execute("PRAGMA cache_size=-65536")
                db.execute("PRAGMA temp_store=MEMORY")
                db.execute("PRAGMA synchronous=NORMAL")
                db.executescript(SCHEMA)
                db.set_progress_handler(lambda: int(self.cancel.is_set()), 10000)
                count, sizes = self._update(db, building, stamp, generation)
                self._progress("正在保存匹配关系…")
                store = self.catalog.favorites
                with self.lock:
                    self.overrides_pending = False
                reconcile(db, manual_links(store), rejected_links(store), all_rows=building, old_path=self.path)
                self._progress("正在整理审核队列和失效关联…")
                review_index.refresh(db, self, building=building)
                self._progress("正在核对索引统计…")
                self._save(db, stats=json.dumps(_stats(db, sizes)), updated=int(time.time()), rechecked=count)
                meta = dict(db.execute("SELECT key,value FROM meta"))
            with (self.index.pause_searches() if building else nullcontext()), self.lock:
                # A choice saved while computing the statistics belongs in the
                # index we publish now, even before the next background tick.
                if self.overrides_pending:
                    stats = json.loads(meta["stats"])
                    meta["stats"] = json.dumps(self._apply_overrides(target, (stats["ex"], stats["nh"])))
                    with closing(sqlite3.connect(target)) as applied:
                        meta.update(applied.execute("SELECT key,value FROM meta WHERE key='view_id'"))
                    self.overrides_pending = False
                if building:
                    self._progress("正在启用已完成的索引…")
                    if stamp != self._stamp() or generation != self._generation():
                        self.request()
                        raise ValueError("目录已更换")
                    # The old database remains usable until the new one commits.
                    self.stage.replace(self.path)
                with closing(sqlite3.connect(self.path)) as db:
                    self._ready(db, meta)
                prefix = "已续建索引" if self.state["resumed"] else "索引已更新"
                self.state.update(rechecked=count, message=f"{prefix}，本次核对 {count:,} 部候选作品。")
        except (IndexCancelled, sqlite3.Error, OSError, ValueError, TypeError, KeyError):
            cancelled = self.cancel.is_set()
            resumable = building and self.stage.is_file()
            message = ("已取消，保留上次完整索引。" if cancelled else
                       "索引更新未完成，请检查目录、磁盘空间和写入权限后重试。")
            if resumable:
                message += " 已保留进度，继续时将核对目录并从断点恢复。"
            self.state.update(phase="cancelled" if cancelled else "error",
                              message=message, resumable=resumable)
        finally:
            self.state["busy"] = False
            self.index.indexing = False

    def _update(self, db, building, stamp, generation):
        with closing(sqlite3.connect(self.index.path.as_uri()+"?mode=ro", uri=True, timeout=20)) as n, \
             closing(sqlite3.connect(self.catalog.path.as_uri()+"?mode=ro", uri=True)) as e:
            meta = dict(db.execute("SELECT key,value FROM meta"))
            cursor = n.execute("SELECT coalesce(max(seq),0) FROM nh_dirty").fetchone()[0]
            if not meta:
                self._save(db, format=INDEX_VERSION, e=stamp, n=generation, seq=cursor)
            seq = int(meta.get("seq", cursor))
            if cursor < seq or (not building and (meta["e"] != stamp or meta["n"] != generation)):
                self.state["ready"] = False
                self.request()
                if building:
                    self._save(db, format="stale")
                raise ValueError("需要重新建立索引")
            db.execute("BEGIN")
            delta = 0
            if not building or not meta.get("native_done"):
                delta = self._native(db, n, building, seq, cursor, meta)
            if building:
                if not meta.get("editions_done"):
                    self._editions(db, e, meta)
                for sql in INDEXES:
                    self._progress("正在整理标题索引…")
                    db.execute(sql)
                    db.commit()
            else:
                for column in ("en","jp"):
                    db.execute(f"""INSERT OR IGNORE INTO dirty SELECT gid FROM editions
                        WHERE {column} IN (SELECT k FROM keys)""")
            count = self._compare(db, n, building, int(meta.get("compared",0)) if building else 0)
            if not building:
                db.execute("INSERT OR REPLACE INTO meta VALUES('seq',?)", (str(cursor),))
            elif n.execute("SELECT coalesce(max(seq),0) FROM nh_dirty").fetchone()[0] > seq:
                # The collector may have advanced while a full build was paused.
                self.request()
        return count, None if building else (self.state["ex"],self.state["nh"] + delta)

    def _native(self, db, n, building, seq, end, meta):
        if not building and end <= seq:
            return 0
        delta = 0
        terms = dict(db.execute("SELECT name,id FROM terms"))

        @lru_cache(maxsize=2048)
        def term_list(raw, lang, artist, circle):
            ids, category = [], ""
            for tag in tags_for(raw, lang, artist, circle):
                if tag not in terms:
                    terms[tag] = db.execute("INSERT INTO terms(name) VALUES(?)", (tag,)).lastrowid
                ids.append(str(terms[tag]))
                if tag.startswith("category:"):
                    category = tag[9:]
            return "[" + ",".join(ids) + "]", category

        last = int(meta.get("last_n",0)) if building else seq
        done = int(meta.get("done_n",0)) if building else 0
        source = "works w" if building else "nh_dirty z LEFT JOIN works w ON w.id=z.id"
        order, key = ("w.id", "w.id") if building else ("z.seq", "z.id")
        condition = "w.id>?" if building else "z.seq>? AND z.seq<=?"
        while True:
            rows = n.execute(f"""SELECT {order},{key},w.title,w.jp,w.pages,w.lang,w.artist,w.circle,
                      d.tags,d.status FROM {source} LEFT JOIN nh_details d ON d.id=w.id
                      WHERE {condition} ORDER BY {order} LIMIT ?""",
                      (last,BATCH) if building else (last,end,BATCH)).fetchall()
            if not rows:
                break
            self._progress("正在索引 N 站作品与标签…", done, self.index.info["total"] if building else 0)
            batch = []
            for _, nid, en, jp, pages, lang, artist, circle, raw, status in rows:
                sig = signature((en,jp,pages,lang,artist,circle,raw,status == "unavailable"))
                keys = (review_key(en),review_key(jp))
                if not building:
                    previous = db.execute("SELECT en,jp,signature,terms FROM native WHERE id=?", (nid,)).fetchone()
                    if previous and previous[2] == sig:
                        continue
                    db.execute("INSERT OR IGNORE INTO affected VALUES(?)", (nid,))
                    if previous:
                        self._keys(db, previous[:2])
                        db.execute("DELETE FROM postings WHERE id=? AND term IN (SELECT value FROM json_each(?))",
                                   (nid, previous[3]))
                    if en is None and jp is None:
                        delta -= int(bool(previous))
                        db.execute("DELETE FROM native WHERE id=?", (nid,))
                        continue
                    delta += int(not previous)
                    self._keys(db, keys)
                ids, category = term_list(raw,lang,artist,circle)
                batch.append((nid, *keys, sig, category, int(status != "unavailable"), ids, pages,
                              lookup_key(en,pages),lookup_key(jp,pages)))
            db.executemany("INSERT OR REPLACE INTO native VALUES(?,?,?,?,?,?,?,?,?,?)", batch)
            if building:
                db.execute("""INSERT INTO postings SELECT n.id,j.value
                    FROM native n,json_each(n.terms) j WHERE n.id>?""", (last,))
            else:
                db.executemany("INSERT INTO postings SELECT ?,value FROM json_each(?)",
                               ((row[0],row[6]) for row in batch))
            last = rows[-1][0]
            done += len(rows)
            if building:
                self._save(db, last_n=last, done_n=done)
        if building:
            self._save(db, native_done=1)
        return delta

    @staticmethod
    def _keys(db, keys):
        db.executemany("INSERT OR IGNORE INTO keys VALUES(?)", ((k,) for k in keys if k is not None))

    def _editions(self, db, e, meta):
        cursor = e.execute("""SELECT gid,title,title_jpn,filecount FROM gallery
            WHERE removed=0 AND replaced=0 AND expunged=0 AND gid>? ORDER BY gid""",
            (int(meta.get("last_e",0)),))
        done = int(meta.get("done_e",0))
        while rows := cursor.fetchmany(BATCH):
            self._progress("正在索引 E/EX 标题与页数…", done, self.catalog.info.get("gallery_count", 0))
            titles = ((gid,normalize(en),normalize(jp),pages) for gid,en,jp,pages in rows)
            db.executemany("INSERT INTO editions VALUES(?,?,?,?,?,?)", (
                (gid,review_key(en),review_key(jp),pages,lookup_key(en,pages),lookup_key(jp,pages))
                for gid,en,jp,pages in titles))
            done += len(rows)
            self._save(db, last_e=rows[-1][0], done_e=done)
        self._save(db, editions_done=1)

    def _compare(self, db, n, building, resume):
        """Fetch complete candidate batches instead of issuing queries per title."""
        self._progress("正在查找相近版本…")
        db.execute("ATTACH DATABASE ? AS src_e", (self.catalog.path.as_uri()+"?mode=ro",))
        db.execute("CREATE TEMP TABLE pool(gid INTEGER,nid INTEGER,PRIMARY KEY(gid,nid)) WITHOUT ROWID")
        source = "editions e" if building else "dirty d CROSS JOIN editions e ON e.gid=d.gid"
        for col in ("en", "jp"):
            # Keep the original, chapter- and page-specific lookup for crowded
            # series. The broader review key must not suppress an exact match.
            if building:
                db.execute(f"""CREATE TEMP TABLE crowded_{col}(k INTEGER PRIMARY KEY)""")
                db.execute(f"""INSERT INTO crowded_{col}
                    SELECT {col} FROM native WHERE {col} IS NOT NULL GROUP BY {col} HAVING count(*)>50""")
                db.execute(f"""INSERT OR IGNORE INTO pool
                    SELECT e.gid,n.id FROM native n CROSS JOIN editions e ON e.{col}=n.{col}
                    WHERE n.{col} IS NOT NULL AND n.available AND e.gid>?
                    AND (abs(e.pages-n.pages)<=1 OR NOT coalesce(e.pages,0) OR NOT coalesce(n.pages,0))
                    AND n.{col} NOT IN (SELECT k FROM crowded_{col})""", (resume,))
                db.execute(f"""INSERT OR IGNORE INTO pool
                    SELECT e.gid,n.id FROM crowded_{col} a CROSS JOIN native n ON n.{col}=a.k
                    CROSS JOIN editions e ON e.{col}=a.k AND e.exact_{col}=n.exact_{col}
                    WHERE n.available AND e.gid>? AND NOT EXISTS(
                        SELECT 1 FROM native WHERE {col}=a.k AND exact_{col}=n.exact_{col} LIMIT 1 OFFSET 50)""",
                    (resume,))
            else:
                for narrow in (False,True):
                    match = (f"n.exact_{col}=e.exact_{col}" if narrow else
                             "(abs(e.pages-n.pages)<=1 OR NOT coalesce(e.pages,0) OR NOT coalesce(n.pages,0))")
                    cap = f" AND exact_{col}=e.exact_{col}" if narrow else ""
                    db.execute(f"""INSERT OR IGNORE INTO pool
                        SELECT e.gid,n.id FROM {source} CROSS JOIN native n ON n.{col}=e.{col} AND {match}
                        WHERE n.available AND e.{col} IS NOT NULL
                        AND NOT EXISTS(SELECT 1 FROM native WHERE {col}=e.{col}{cap} LIMIT 1 OFFSET 50)""")
        if not building:
            db.execute("""INSERT OR IGNORE INTO affected
                SELECT nid FROM pairs WHERE gid IN (SELECT gid FROM dirty) AND nid IS NOT NULL""")
            db.execute("DELETE FROM pairs WHERE gid IN (SELECT gid FROM dirty)")
            db.execute("DELETE FROM evidence WHERE gid IN (SELECT gid FROM dirty)")
        # An attached N database would stay read-locked through the entire index
        # transaction, including reconciliation and statistics. Finish each N
        # query on its own connection before doing CPU work or writing the index.
        use_feed = n.execute("SELECT 1 FROM feed_pairs LIMIT 1").fetchone() is not None
        total = db.execute("SELECT count(DISTINCT gid) FROM pool").fetchone()[0]
        done = 0
        last = resume
        while done < total:
            self._progress("正在核对语言、作者和版本…", done, total)
            rows = db.execute("""WITH chunk AS (SELECT DISTINCT gid FROM pool
                    WHERE gid>? ORDER BY gid LIMIT ?)
                SELECT c.gid,g.title,g.title_jpn,g.filecount,
                    (SELECT json_group_array(t.name) FROM src_e.gid_tid gt JOIN src_e.tag t ON t.id=gt.tid
                     WHERE gt.gid=c.gid AND (t.name LIKE 'artist:%' OR t.name LIKE 'group:%'
                        OR t.name LIKE 'language:%')) AS tags,
                    p.nid,n.signature,g.posted
                FROM chunk c CROSS JOIN src_e.gallery g ON g.gid=c.gid
                CROSS JOIN pool p ON p.gid=c.gid CROSS JOIN native n ON n.id=p.nid
                ORDER BY c.gid,p.nid""", (last, BATCH)).fetchall()
            if not rows:
                break
            native = {row[0]:row[1:] for row in n.execute(
                """SELECT id,title,jp,pages,lang,artist,circle FROM works
                   WHERE id IN (SELECT value FROM json_each(?))""",
                (json.dumps(list({r[5] for r in rows})),))}
            batch, evidence = [], []
            feed = {gid:(nid,proof) for gid,nid,proof in n.execute(
                "SELECT gid,nid,proof FROM feed_pairs WHERE gid IN (SELECT value FROM json_each(?))",
                (json.dumps(list({r[0] for r in rows})),))} if use_feed else {}
            for gid, group in groupby(rows, key=itemgetter(0)):
                candidates = list(group)
                row = candidates[0]
                title = row[1:4]
                tags = _tag_tuple(row[4])
                pool = [(r[5],native[r[5]]) for r in candidates if r[5] in native]
                proof = signature((INDEX_VERSION,title,tags,[(r[5],r[6]) for r in candidates])).hex()
                if len(pool)==len(candidates)==1 and feed.get(gid)==(row[5],proof):
                    nid,reason,ids = row[5],"自动匹配",[row[5]]
                else:
                    nid,reason,ids = evaluate(title,tags,pool)
                if ids:
                    batch.append((gid, nid, reason, json.dumps(ids), proof))
                    evidence.extend(review_index.evidence(gid,i,title,tags,native[i],row[7]) for i in ids)
                done += 1
            db.executemany("INSERT INTO pairs VALUES(?,?,?,?,?)", batch)
            db.executemany("INSERT INTO evidence VALUES(?,?,?,?,?,?,?,?,?,?)", evidence)
            last = rows[-1][0]
            if building:
                self._save(db, compared=last)
            else:
                db.executemany("INSERT OR IGNORE INTO affected VALUES(?)",
                               ((r[1],) for r in batch if r[1]))
        return done

    def override_changed(self):
        with self.lock:
            self.batch.plan = None
            if self.state["busy"] and self.state["phase"] != "done":
                self.overrides_pending = True
                self.request()
                return
            if not self.state["ready"]:
                self.request()
                return
            self.state.update(self._apply_overrides(self.path, (self.state["ex"], self.state["nh"])))
            self.revision += 1

    def _apply_overrides(self, path, sizes):
        with closing(sqlite3.connect(path, timeout=10)) as db, db:
            db.executescript(review_index.TEMP + """
                CREATE TEMP TABLE affected(nid INTEGER PRIMARY KEY);
                CREATE TEMP TABLE dirty(gid INTEGER PRIMARY KEY);
            """)
            reconcile(db, manual_links(self.catalog.favorites), rejected_links(self.catalog.favorites))
            review_index.refresh(db, self, track=False)
            summary = _stats(db, sizes)
            db.execute("INSERT OR REPLACE INTO meta VALUES('stats',?)", (json.dumps(summary),))
            current = db.execute("SELECT value FROM meta WHERE key='view_id'").fetchone()[0]
        if path == self.path and not self.state["busy"]:
            self.view_id = current
        return summary

    @contextmanager
    def connection(self, *, empty=False, temp=False):
        with self.lock, self._reader(empty, temp) as db:
            yield db

    @contextmanager
    def search_reader(self, gate, empty):
        # Search connections only write to TEMP. File swaps wait for the
        # relevant gate, so there is no need to hold the index management lock.
        with gate, self._reader(empty, True) as db:
            yield db

    @contextmanager
    def _reader(self, empty, temp):
        ready = self.state["ready"]
        if not ready and not empty:
            raise ValueError(self.state["message"] + " 请在「跨站匹配」查看进度。")
        with closing(sqlite3.connect(self.catalog.path.as_uri()+"?mode=ro", uri=True, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            for schema, path in (("collected",self.catalog.favorites.path),("nh",self.index.path),("cx",self.path)):
                uri = path.as_uri()+"?mode=ro" if ready or schema == "collected" else ":memory:"
                db.execute(f"ATTACH DATABASE ? AS {schema}", (uri,))
            if not ready:
                db.executescript("""
                    CREATE TABLE cx.links(gid INTEGER PRIMARY KEY,nid INTEGER UNIQUE,mode);
                    CREATE TABLE cx.manual(gid INTEGER PRIMARY KEY,nid);
                    CREATE TABLE cx.pairs(gid INTEGER PRIMARY KEY,nid,reason,candidates);
                    CREATE TABLE cx.pending(gid INTEGER PRIMARY KEY,candidates);
                    CREATE TABLE cx.rejected(gid,nid);
                    CREATE TABLE cx.dismissed(gid);
                    CREATE TABLE cx.native(id INTEGER PRIMARY KEY,available,category,terms,pages);
                    CREATE TABLE nh.nh_covers(id INTEGER PRIMARY KEY,path);
                    CREATE TABLE cx.terms(id INTEGER PRIMARY KEY,name);
                    CREATE TABLE cx.postings(id,term);
                    CREATE TABLE nh.nh_details(id INTEGER PRIMARY KEY,favorites,uploaded,checked_at);
                """)
            db.execute("PRAGMA temp_store=MEMORY")
            if not temp:
                db.execute("PRAGMA query_only=ON")
            db.set_progress_handler(query_progress(), 10000)
            db.execute("BEGIN")
            yield db
