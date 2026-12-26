"""Disposable indexes. The original catalogs and personal overrides remain authoritative."""
from contextlib import closing, contextmanager
import hashlib
import json
import re
import sqlite3
import threading
import time
import zlib

from nh_catalog import match, normalize
from translations import NAMESPACE_NAMES


SCHEMA = """
    CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS editions(gid INTEGER PRIMARY KEY, en INTEGER, jp INTEGER);
    CREATE TABLE IF NOT EXISTS native(id INTEGER PRIMARY KEY, en INTEGER, jp INTEGER,
        signature BLOB, category TEXT, available INTEGER);
    CREATE TABLE IF NOT EXISTS terms(id INTEGER PRIMARY KEY, name TEXT UNIQUE);
    CREATE TABLE IF NOT EXISTS postings(id INTEGER, term INTEGER, PRIMARY KEY(id,term)) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS pairs(gid INTEGER PRIMARY KEY, nid INTEGER, reason TEXT,
        candidates TEXT, proof TEXT);
    CREATE INDEX IF NOT EXISTS pair_n ON pairs(nid);
    CREATE TABLE IF NOT EXISTS manual(gid INTEGER PRIMARY KEY, nid INTEGER);
    CREATE INDEX IF NOT EXISTS manual_n ON manual(nid);
    CREATE TABLE IF NOT EXISTS links(gid INTEGER PRIMARY KEY, nid INTEGER UNIQUE, mode TEXT NOT NULL);
    CREATE TEMP TABLE dirty(gid INTEGER PRIMARY KEY);
    CREATE TEMP TABLE affected(nid INTEGER PRIMARY KEY);
    CREATE TEMP TABLE keys(k INTEGER PRIMARY KEY);
"""
INDEXES = (
    "CREATE INDEX IF NOT EXISTS e_en ON editions(en) WHERE en IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS e_jp ON editions(jp) WHERE jp IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS n_en ON native(en) WHERE en IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS n_jp ON native(jp) WHERE jp IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS tag_postings ON postings(term,id)",
)


def title_key(title, pages):
    # Only a candidate lookup. The matcher always checks the original strings.
    return zlib.crc32(title.encode(), int(pages)) if title and pages else None


def signature(values):
    return hashlib.blake2b(json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode(),
                           digest_size=16).digest()


def tags_for(tags, language, artist, circle):
    grouped = json.loads(tags) if tags else {}
    for kind, value in (("language", language), ("artist", artist), ("group", circle)):
        if value and not grouped.get(kind):
            grouped[kind] = value.split(",")
    return sorted({kind + ":" + normalize(value) for kind, values in grouped.items()
                   if kind != "unresolved" and isinstance(values, list)
                   for value in values if isinstance(value, str) and value.strip()})


def manual_links(store):
    with store.connection() as db:
        return {int(key[8:]): int(value) for key, value in db.execute(
            "SELECT key,value FROM app_settings WHERE key GLOB 'nh_link:*'")
            if re.fullmatch(r"[1-9]\d{0,17}", key[8:]) and re.fullmatch(r"\d{1,12}", value)}


def reconcile(db, manual, *, all_rows=False):
    """Resolve both directions. Never pick an arbitrary winner in a many-to-one match."""
    before = dict(db.execute("SELECT gid,nid FROM manual"))
    if before != manual:
        changed = {gid for gid in before.keys() | manual.keys() if before.get(gid) != manual.get(gid)}
        db.executemany("INSERT OR IGNORE INTO affected VALUES(?)",
                       ((m[g],) for g in changed for m in (manual, before) if m.get(g)))
        db.executemany("INSERT OR IGNORE INTO affected SELECT nid FROM pairs WHERE gid=? AND nid IS NOT NULL",
                       ((gid,) for gid in changed))
        db.execute("DELETE FROM manual")
        db.executemany("INSERT INTO manual VALUES(?,?)", manual.items())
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
        GROUP BY p.nid HAVING COUNT(*)=1""")


def _stats(db):
    total, auto = db.execute("SELECT count(*),count(*) FILTER(WHERE mode='auto') FROM links").fetchone()
    pending = db.execute("""SELECT count(*) FROM pairs p WHERE NOT EXISTS
        (SELECT 1 FROM links l WHERE l.gid=p.gid) AND NOT EXISTS
        (SELECT 1 FROM manual m WHERE m.gid=p.gid)""").fetchone()[0]
    return dict(matched=total, automatic=auto, manual=total-auto, pending=pending,
                ex=db.execute("SELECT count(*) FROM editions").fetchone()[0],
                nh=db.execute("SELECT count(*) FROM native").fetchone()[0])


class IndexCancelled(Exception):
    pass


class CrossIndex:
    def __init__(self, catalog, index):
        self.catalog, self.index = catalog, index
        self.path = index.path.with_name("cross-index.sqlite3")
        self.cancel = threading.Event()
        self.lock = threading.RLock()
        self.thread = None
        self.monitor = None
        self.last_page = None
        self.revision = 0
        self.closed = False
        self.requested = False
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
                if meta.get("e") == self._stamp() and meta.get("n") == self._generation():
                    self._ready(db, meta)
        except (sqlite3.Error, OSError, ValueError, KeyError):
            self.state["message"] = "需要重新核对跨站索引。"

    def request(self):
        self.requested = True

    def replaced(self):
        self.state.update(ready=False, phase="idle", message="目录已切换，正在等待核对新版本。")
        self.request()

    def tick(self):
        if self.requested and not self.closed and not self.state["busy"] and not self.index.state["busy"] and not self.index.syncing:
            if not self.index.info.get("total"):
                return
            try:
                self.start()
            except ValueError:
                pass

    def status(self):
        with self.lock:
            return dict(self.state)

    def start(self, *, rebuild=False):
        with self.lock, self.index.lock:
            if self.closed or self.state["busy"] or self.index.state["busy"] or self.index.syncing:
                raise ValueError("跨站索引、目录更新或同步正在运行，请稍后再试。")
            if not self.index.info.get("total"):
                raise ValueError("请先下载、同步或采集 N 站目录。")
            self.cancel.clear()
            self.requested = False
            self.index.indexing = True
            self.state.update(busy=True, phase="running", message="正在检查目录变化…", done=0, total=0)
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
        self.stop()
        if self.thread:
            self.thread.join()
        self.release_reader()

    def release_reader(self):
        if self.monitor:
            self.monitor.close()
            self.monitor = None
        self.last_page = None

    def version(self):
        # Keep only a read-only watcher on the personal database. data_version
        # covers its WAL as well as writes by the collector and subscription.
        if self.monitor is None:
            path = self.catalog.favorites.path
            self.monitor = sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,check_same_thread=False)
        edited = self.monitor.execute("PRAGMA data_version").fetchone()[0]
        return self.revision, edited, self.index.revision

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
        self.revision += 1
        self.orders = None
        self.tags = {r[0] for r in db.execute("SELECT name FROM terms")}
        namespaces = {tag.partition(":")[0] for tag in self.tags}
        names = {**NAMESPACE_NAMES,"tag":"N 站标签","category":"作品类型"}
        self.namespaces = {key:names.get(key,key) for key in sorted(namespaces)}
        self.state.update(**json.loads(meta["stats"]), ready=True, updated=int(meta["updated"]),
                          message="索引已就绪。", phase="done", done=0, total=0)

    def _run(self, rebuild):
        try:
            with closing(sqlite3.connect(self.path, timeout=20)) as db, db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA cache_size=-65536")
                db.executescript(SCHEMA)
                db.set_progress_handler(lambda: int(self.cancel.is_set()), 10000)
                count = self._update(db, rebuild)
                with self.lock:
                    self._progress("正在保存匹配关系…")
                    reconcile(db, manual_links(self.catalog.favorites), all_rows=rebuild or not self.state["ready"])
                    summary = json.dumps(_stats(db))
                    db.execute("INSERT OR REPLACE INTO meta VALUES('stats',?)", (summary,))
                    db.execute("INSERT OR REPLACE INTO meta VALUES('updated',?)", (str(int(time.time())),))
                    db.commit()
                    self._ready(db, dict(db.execute("SELECT key,value FROM meta")))
                    self.state.update(rechecked=count, message=f"索引已更新，本次核对 {count:,} 部候选作品。")
        except (IndexCancelled, sqlite3.Error, OSError, ValueError, TypeError, KeyError):
            cancelled = self.cancel.is_set()
            self.state.update(phase="cancelled" if cancelled else "error",
                              message="已取消，保留上次完整索引。" if cancelled else
                              "索引更新未完成，请检查目录、磁盘空间和写入权限后重试。")
        finally:
            self.state["busy"] = False
            self.index.indexing = False

    def _update(self, db, rebuild):
        meta = dict(db.execute("SELECT key,value FROM meta"))
        stamp, generation = self._stamp(), self._generation()
        full_n = rebuild or meta.get("n") != generation
        full_e = rebuild or meta.get("e") != stamp
        db.execute("BEGIN")
        if rebuild:
            for table in ("editions", "native", "terms", "postings", "pairs"):
                db.execute("DELETE FROM " + table)
        with closing(sqlite3.connect(self.index.path.as_uri()+"?mode=ro", uri=True, timeout=20)) as n, \
             closing(sqlite3.connect(self.catalog.path.as_uri()+"?mode=ro", uri=True)) as e:
            # E is immutable until maintenance swaps the file. Keep its page
            # cache across edition probes instead of reopening a snapshot per row.
            e.execute("BEGIN")
            cursor = n.execute("SELECT coalesce(max(seq),0) FROM nh_dirty").fetchone()[0]
            if cursor < int(meta.get("seq",0)):
                full_n = True
            self._native(db, n, full_n, int(meta.get("seq", 0)), cursor)
            if full_e:
                self._editions(db, e)
            for sql in INDEXES:
                self._progress("正在整理标题与标签索引…")
                db.execute(sql)
            if full_e:
                # The read-only E catalog was replaced. Compare its edition details
                # only for rows with possible counterparts, including tag changes.
                for column in ("en", "jp"):
                    db.execute(f"""INSERT OR IGNORE INTO dirty SELECT e.gid FROM native n
                        CROSS JOIN editions e ON e.{column}=n.{column} WHERE n.{column} IS NOT NULL""")
                db.execute("INSERT OR IGNORE INTO dirty SELECT gid FROM pairs")
            else:
                for column in ("en", "jp"):
                    db.execute(f"""INSERT OR IGNORE INTO dirty SELECT gid FROM editions
                        WHERE {column} IN (SELECT k FROM keys)""")
            count = self._compare(db, e, n)
        db.executemany("INSERT OR REPLACE INTO meta VALUES(?,?)",
                       (("e", stamp), ("n", generation), ("seq", str(cursor))))
        return count

    def _native(self, db, n, full, seq, end):
        if not full and end <= seq:
            return
        terms = dict(db.execute("SELECT name,id FROM terms"))
        if full:
            db.execute("CREATE TEMP TABLE seen(id INTEGER PRIMARY KEY)")
        last, done = 0, 0
        while True:
            # Finish each small read before computing tag indexes. A multi-minute
            # read transaction here would stall the API collector on Windows.
            source = ("works w" if full else
                      "nh_dirty z LEFT JOIN works w ON w.id=z.id")
            condition = "w.id>?" if full else "z.seq>? AND z.seq<=?"
            order = "w.id" if full else "z.seq"
            id_col = "w.id" if full else "z.id"
            rows = n.execute(f"""SELECT {order},{id_col},w.title,w.jp,w.pages,w.lang,w.artist,w.circle,
                      d.tags,d.status FROM {source} LEFT JOIN nh_details d ON d.id=w.id
                      WHERE {condition} ORDER BY {order} LIMIT 1500""",
                      (last,) if full else (max(seq,last),end)).fetchall()
            if not rows:
                break
            last = rows[-1][0]
            done += len(rows)
            self._progress("正在索引 N 站作品与标签…", done, self.index.info["total"] if full else 0)
            if full:
                db.executemany("INSERT INTO seen VALUES(?)", ((r[1],) for r in rows))
            postings = []
            for _, nid, en, jp, pages, lang, artist, circle, raw, status in rows:
                previous = db.execute("SELECT en,jp,signature FROM native WHERE id=?", (nid,)).fetchone()
                sig = signature((en,jp,pages,lang,artist,circle,raw,status == "unavailable"))
                if previous and previous[2] == sig:
                    continue
                db.execute("INSERT OR IGNORE INTO affected VALUES(?)", (nid,))
                if previous:
                    self._keys(db, previous[:2])
                    db.execute("DELETE FROM postings WHERE id=?", (nid,))
                if en is None and jp is None:
                    db.execute("DELETE FROM native WHERE id=?", (nid,))
                    continue
                keys = (title_key(en,pages),title_key(jp,pages))
                self._keys(db, keys)
                labels = tags_for(raw,lang,artist,circle)
                category = next((s[9:] for s in labels if s.startswith("category:")), "")
                db.execute("INSERT OR REPLACE INTO native VALUES(?,?,?,?,?,?)",
                           (nid, *keys, sig, category, int(status != "unavailable")))
                for tag in labels:
                    if tag not in terms:
                        terms[tag] = db.execute("INSERT INTO terms(name) VALUES(?)", (tag,)).lastrowid
                    postings.append((nid, terms[tag]))
            db.executemany("INSERT INTO postings VALUES(?,?)", postings)
        if full:
            for column in ("en","jp"):
                db.execute(f"""INSERT OR IGNORE INTO keys SELECT {column} FROM native
                    WHERE {column} IS NOT NULL AND id NOT IN (SELECT id FROM seen)""")
            db.execute("DELETE FROM postings WHERE id IN (SELECT id FROM native WHERE id NOT IN (SELECT id FROM seen))")
            db.execute("DELETE FROM native WHERE id NOT IN (SELECT id FROM seen)")

    @staticmethod
    def _keys(db, keys):
        db.executemany("INSERT OR IGNORE INTO keys VALUES(?)", ((k,) for k in keys if k is not None))

    def _editions(self, db, e):
        db.execute("DELETE FROM editions")
        cursor = e.execute("""SELECT gid,title,title_jpn,filecount FROM gallery
            WHERE removed=0 AND replaced=0 AND expunged=0 ORDER BY gid""")
        done = 0
        while rows := cursor.fetchmany(3000):
            done += len(rows)
            self._progress("正在索引 E/EX 标题与页数…", done, self.catalog.info.get("gallery_count", 0))
            db.executemany("INSERT INTO editions VALUES(?,?,?)", (
                (gid, title_key(normalize(en),pages),title_key(normalize(jp),pages)) for gid,en,jp,pages in rows))

    def _compare(self, db, e, n):
        total = db.execute("SELECT count(*) FROM dirty").fetchone()[0]
        checked = 0
        for step, (gid,) in enumerate(db.execute("SELECT gid FROM dirty")):
            if step % 200 == 0:
                self._progress("正在核对语言、作者和版本…", step, total)
                n.commit()
                n.execute("BEGIN")
            old = db.execute("SELECT nid,proof FROM pairs WHERE gid=?", (gid,)).fetchone()
            row = e.execute("""SELECT title,title_jpn,filecount FROM gallery
                WHERE gid=? AND removed=0 AND replaced=0 AND expunged=0""", (gid,)).fetchone()
            result = {}
            if row:
                tags = [t for t, in e.execute("""SELECT t.name FROM gid_tid gt JOIN tag t ON t.id=gt.tid
                    WHERE gt.gid=? AND (t.name LIKE 'artist:%' OR t.name LIKE 'group:%'
                    OR t.name LIKE 'language:%') ORDER BY t.name""", (gid,))]
                pool = db.execute("""SELECT id,hex(signature) FROM native WHERE en=?
                    UNION SELECT id,hex(signature) FROM native WHERE jp=? ORDER BY 1 LIMIT 52""",
                    (title_key(normalize(row[0]),row[2]),title_key(normalize(row[1]),row[2]))).fetchall()
                proof = signature((row,tags,pool)).hex()
                if old and old[1] == proof:
                    continue
                if pool:
                    checked += 1
                    item = dict(title=row[0],title_jpn=row[1],filecount=row[2],tags=tags)
                    proposal = n.execute("SELECT nid FROM feed_pairs WHERE gid=? AND proof=?", (gid,proof)).fetchone()
                    if proposal and len(pool)==1 and pool[0][0]==proposal[0]:
                        result = dict(id=proposal[0],reason="自动匹配",candidates=[proposal[0]])
                    else:
                        result = match(item,n,with_status=True,candidates=True)
            if old:
                if old[0]:
                    db.execute("INSERT OR IGNORE INTO affected VALUES(?)", (old[0],))
                db.execute("DELETE FROM pairs WHERE gid=?", (gid,))
            if result.get("candidates"):
                db.execute("INSERT INTO pairs VALUES(?,?,?,?,?)", (gid, result.get("id"), result["reason"],
                           json.dumps(result["candidates"]), proof))
                if result.get("id"):
                    db.execute("INSERT OR IGNORE INTO affected VALUES(?)", (result["id"],))
        return checked

    def override_changed(self):
        with self.lock:
            if not self.state["ready"] or self.state["busy"]:
                self.request()
                return
            with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
                db.execute("CREATE TEMP TABLE affected(nid INTEGER PRIMARY KEY)")
                reconcile(db, manual_links(self.catalog.favorites))
                self.state.update(**_stats(db))
                self.revision += 1

    @contextmanager
    def connection(self, *, empty=False, temp=False):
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
                    CREATE TABLE cx.terms(id INTEGER PRIMARY KEY,name);
                    CREATE TABLE cx.postings(id,term);
                    CREATE TABLE nh.nh_details(id INTEGER PRIMARY KEY,favorites,uploaded);
                """)
            if not temp:
                db.execute("PRAGMA query_only=ON")
            deadline = time.monotonic()+30
            db.set_progress_handler(lambda: int(time.monotonic()>deadline), 20000)
            db.execute("BEGIN")
            yield db
