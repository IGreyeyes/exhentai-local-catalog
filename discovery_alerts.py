"""Saved searches and creator watches. All processing is local and runs outside search gates."""
from dataclasses import replace
import json
import sqlite3
import threading
import time
import zlib

import dual_search
import observations
from personal_library import creator_tag, positive_id, work_id


def _forget(db, rule):
    db.execute("DELETE FROM discovery_events WHERE rule=?", (rule,))
    db.execute("DELETE FROM discovery_seen WHERE rule=?", (rule,))
    db.execute("DELETE FROM discovery_rules WHERE id=?", (rule,))


def drop_filter(db, ref):
    row = db.execute("SELECT id FROM discovery_rules WHERE kind='filter' AND ref=?", (ref,)).fetchone()
    if row:
        _forget(db, row[0])


def manage(cross, data, now=None):
    now = int(time.time()) if now is None else now
    action, ref = data.get("action"), data.get("ref")
    with cross.catalog.favorites.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if action == "read_all":
            total = db.execute("UPDATE discovery_events SET opened=1 WHERE opened=0").rowcount
            return dict(message=f"已标记 {total:,} 条提醒为已查看。")
        if not isinstance(ref, str):
            raise ValueError("请先选择关注对象或筛选方案。")
        rule = db.execute("SELECT * FROM discovery_rules WHERE ref=?", (ref,)).fetchone()
        if action == "unfollow":
            if not rule or rule["kind"] != "creator":
                raise ValueError("关注列表已变化，请刷新后重试。")
            _forget(db, rule["id"])
            return dict(message="已取消关注并移除此关注的提醒。")
        if action == "follow":
            creator_tag(ref)
            if ref not in cross.catalog.tag_ids and ref not in cross.tags:
                raise ValueError("本地目录未找到该作者或社团。")
            if rule:
                raise ValueError("已关注，请刷新关注列表。")
            db.execute("""INSERT INTO discovery_rules(kind,ref,name,enabled,started)
                VALUES('creator',?,?,1,?)""", (ref,ref.split(":",1)[1],now))
            return dict(message="已关注并开启新作提醒。首次检查只记录现有作品。")
        if action != "watch" or type(data.get("enabled")) is not bool:
            raise ValueError("请选择有效的提醒操作。")
        enabled = data["enabled"]
        if not rule:
            saved = db.execute("SELECT value FROM app_settings WHERE key='search_library'").fetchone()
            entry = next((e for e in json.loads(saved[0])["saved"] if e["id"] == ref), None) if saved else None
            if not entry or not enabled:
                raise ValueError("方案或提醒已移除，请重新选择。")
            db.execute("""INSERT INTO discovery_rules(kind,ref,name,enabled,started)
                VALUES('filter',?,?,1,?)""", (ref,entry["name"],now))
        elif bool(rule["enabled"]) == enabled:
            raise ValueError("提醒状态已经变化，请刷新后重试。")
        else:
            db.execute("DELETE FROM discovery_seen WHERE rule=?", (rule["id"],))
            db.execute("""UPDATE discovery_rules SET enabled=?,started=?,checked=NULL,revision=revision+1,
                signature=NULL,error=NULL WHERE id=?""", (enabled,now,rule["id"]))
    return dict(message="已开启提醒。首次检查只建立基准，现有作品不会发送提醒。" if enabled else
                "已关闭提醒，已有消息保留。重新开启时会重新建立基准。")


def rules(db):
    return [dict(row) for row in db.execute("""SELECT id,kind,ref,name,enabled,started,checked,error
        FROM collected.discovery_rules ORDER BY id DESC""")]


def _query(db, rule, ready):
    if rule["kind"] == "creator":
        return {"tag":[rule["ref"]], "site":["all" if ready else "ex"]}
    row = db.execute("SELECT value FROM collected.app_settings WHERE key=?", ("search:"+rule["ref"],)).fetchone()
    if not row:
        raise ValueError("筛选方案已移除。")
    query = json.loads(row[0])
    if not ready and (query.get("site", ["ex"])[0] != "ex" or any(k.startswith("nh_") for k in query)):
        raise ValueError("此方案需要 N 站目录和匹配索引。")
    return query


def _matches(catalog, db, query, now):
    """Use the same predicates as the paged search, without building or paging through cards."""
    site = query.get("site", ["ex"])[0]
    selection = catalog.selection({**query, "use_blacklist":["0"]}, allow_empty=True, native=True)
    # A temporary choice to search without the blacklist does not opt in to private alerts.
    excluded = set(selection.excluded_tags).union(catalog.favorites.get_tag_blacklist())
    selection = replace(selection, excluded_tags=tuple(sorted(excluded)))
    if "folder" in query:
        from personal_library import folder_scope
        folder_scope(db, query["folder"][0])
    candidates, values = dual_search._candidates(catalog, db, selection, site, folder="folder" in query)
    where, params = dual_search._where(catalog, selection, query, query.get("matching",["any"])[0], now)
    if query.get("complete") == ["1"]:
        where += " AND " + dual_search._complete(db, catalog, site)
    sql = f"""WITH candidates(gid,nid,mode) AS ({candidates})
        SELECT c.gid,c.nid,g.posted,d.uploaded FROM candidates c
        LEFT JOIN gallery g ON g.gid=c.gid
        LEFT JOIN nh.nh_details d ON d.id=c.nid """
    if "f." in where:
        sql += " LEFT JOIN collected.favorites f ON f.gid=c.gid "
    return db.execute(sql + " WHERE " + where, (*values,*params))


class Seen:
    """Signed IDs in sparse 32K blocks. A broad watch needs no per-gallery rows or giant IN list."""
    def __init__(self, db, rule):
        self.blocks = {i:bytearray(zlib.decompress(blob)) for i,blob in db.execute(
            "SELECT block,bits FROM collected.discovery_seen WHERE rule=?", (rule,))}
        self.changed = set()

    def add(self, work):
        index, bit = divmod(work, 32768)
        buf = self.blocks.get(index)
        if buf is None:
            self.blocks[index] = buf = bytearray(4096)
        byte, flag = bit >> 3, 1 << (bit & 7)
        if buf[byte] & flag:
            return False
        buf[byte] |= flag
        self.changed.add(index)
        return True

    def write(self, db, rule):
        db.executemany("INSERT OR REPLACE INTO discovery_seen VALUES(?,?,?)",
                       ((rule,i,zlib.compress(self.blocks[i],1)) for i in self.changed))


def _check(cross, rule, now, force, cancelled):
    catalog = cross.catalog
    with cross.search_reader(cross.index.alert_gate, True) as db:
        ready = cross.state["ready"]
        if not ready and cross.index.info.get("total"):
            raise ValueError("正在等待跨站匹配索引。")
        query = _query(db, rule, ready)
        versions = observations.versions(db, ready)
        # A count-only write cannot affect a creator or title watch. In particular,
        # do not rescan millions of unfiltered works after each sampling job.
        versions.pop("ratings", None)
        if query.get("complete") != ["1"]:
            versions.pop("covers", None)
            for site,field in (("ex","favorites"),("nh","native")):
                if not any(site+"_"+k in query for k in ("min","max","updated")):
                    versions.pop(field, None)
        if "folder" not in query:
            versions.pop("folders", None)
        relative = any(query.get(k+"_updated",[""])[0] in ("day","week","stale") for k in ("ex","nh"))
        signature = observations.snapshot((cross._stamp(), sorted(versions.items()),
            sorted(catalog.favorites.get_tag_blacklist()), now//3600 if relative else None))
        if not force and signature == rule["signature"] and not rule["error"]:
            return 0
        # Large baselines run on their own read connection and can be interrupted for shutdown.
        db.set_progress_handler(cancelled.is_set, 10000)
        seen = Seen(db, rule["id"])
        baseline = rule["checked"] is None
        events = []
        for gid,nid,posted,uploaded in _matches(catalog, db, query, now):
            first = seen.add(gid) if gid else True
            if nid:
                first = seen.add(-nid) and first
            if first and not baseline:
                mark = dual_search.effective(db, gid, nid)
                if mark and mark["state"] in ("ignored","watched"):
                    continue
                # An old edition mirrored on a second site is not a new publication.
                stamp = min((t for t in (posted,uploaded) if t and t>0), default=None)
                events.append((rule["id"], gid or -nid, stamp, int(bool(stamp and stamp > rule["started"])), now))
    # A restored snapshot can still use the rollback journal. Release the read transaction before committing.
    if cancelled.is_set():
        return 0
    with catalog.favorites.connection() as out:
        out.execute("BEGIN IMMEDIATE")
        # An off/on cycle while scanning invalidates the complete snapshot, including its baseline.
        changed = out.execute("""UPDATE discovery_rules SET checked=?,signature=?,error=NULL
            WHERE id=? AND enabled=1 AND revision=? AND checked IS ?""",
            (now,signature,rule["id"],rule["revision"],rule["checked"])).rowcount
        if not changed:
            return 0
        seen.write(out, rule["id"])
        return out.executemany("""INSERT OR IGNORE INTO discovery_events(rule,work,published,is_new,created)
                                  VALUES(?,?,?,?,?)""", events).rowcount


def feed(cross, db, query, *, count_only=False):
    """Collapse rule hits and former native IDs at read time, including late cross-site matches."""
    selection = cross.catalog.selection({}, allow_empty=True, native=True)
    where, params = dual_search._where(cross.catalog, selection, {}, "any")
    db.execute("""CREATE TEMP TABLE notices AS WITH originals AS (
        SELECT coalesce(l.gid,e.work) AS work,e.rule,e.published,e.is_new,e.created,e.opened
        FROM collected.discovery_events e LEFT JOIN cx.links l ON e.work<0 AND l.nid=-e.work
    ), c AS (
        SELECT o.*, CASE WHEN work>0 THEN work END AS gid,
               CASE WHEN work<0 THEN -work ELSE l.nid END AS nid
        FROM originals o LEFT JOIN cx.links l ON l.gid=o.work
    )
    SELECT c.*,r.name,r.kind,r.ref FROM c JOIN collected.discovery_rules r ON c.rule=r.id
    WHERE (EXISTS(SELECT 1 FROM gallery WHERE gid=c.gid) OR
           (c.gid IS NULL AND EXISTS(SELECT 1 FROM cx.native WHERE id=c.nid AND available=1)))
      AND coalesce((SELECT state FROM collected.record_status WHERE gid IN (c.gid,-c.nid)
        ORDER BY state_updated_at DESC,gid DESC LIMIT 1),'none') NOT IN ('watched','ignored')
      AND """ + where, params)
    unread = db.execute("SELECT count(DISTINCT work) FROM notices WHERE opened=0").fetchone()[0]
    if count_only:
        return unread
    mode = query.get("mode", ["all"])[0]
    filters = {"all":"1", "unread":"opened=0", "new":"is_new=1", "creator":"kind='creator'",
               "qualified":"published IS NOT NULL AND is_new=0", "unknown":"published IS NULL"}
    if mode not in filters:
        raise ValueError("请选择有效的提醒类型。")
    where = filters[mode]
    page = max(1, int(query.get("page",["1"])[0]))
    total = db.execute(f"SELECT count(DISTINCT work) FROM notices WHERE {where}").fetchone()[0]
    pages = max(1, (total+23)//24)
    page = min(page,pages)
    db.execute("CREATE INDEX notice_work ON notices(work)")
    items = []
    for row in db.execute(f"""SELECT work,gid,nid,max(created) AS stamp FROM notices WHERE {where}
            GROUP BY work ORDER BY stamp DESC,work DESC LIMIT 24 OFFSET ?""", ((page-1)*24,)):
        item = dual_search.card(db,row["gid"],row["nid"])
        matches = [dict(r) for r in db.execute("""SELECT name,ref,kind,created,published,is_new,opened
            FROM notices WHERE work=? ORDER BY created DESC,rule""", (row["work"],))]
        item.update(alerts=matches, unread=any(not m["opened"] for m in matches))
        items.append(item)
    return dict(items=items, total=total, pages=pages, page=page, unread=unread, rules=rules(db))


def mark_open(cross, work):
    work_id(work)
    with cross.search_reader(cross.index.discovery_gate, True) as db:
        from personal_library import pair, aliases
        ids = aliases(*pair(db, work))
        with cross.catalog.favorites.connection() as out:
            n = out.execute("UPDATE discovery_events SET opened=1 WHERE opened=0 AND work IN (?,?)",
                            (ids[0], ids[-1])).rowcount
    return dict(message="已标为查看，作品阅读状态保持不变。" if n else "这部作品的提醒已经查看。")


class AlertWorker:
    """Debounce data revisions, including changes made while this process was stopped."""
    def __init__(self, cross):
        self.cross = cross
        self.cancel = threading.Event()
        self.lock = threading.Lock()
        self.thread = None
        self.due = 0
        self.active = True
        self.state = dict(busy=False, message="", added=0, errors=0, done=0, total=0)

    def close(self):
        self.cancel.set()
        if self.thread:
            self.thread.join()

    def wake(self):
        with self.lock:
            self.active = True
            self.due = 0

    def tick(self, *, force=False):
        with self.lock:
            if self.cancel.is_set():
                raise ValueError("服务正在停止。")
            if self.thread and self.thread.is_alive():
                if force:
                    raise ValueError("已有提醒检查正在进行。")
                return
            if not force and (not self.active or time.monotonic() < self.due):
                return
            self.due = time.monotonic() + 15
            self.thread = threading.Thread(target=self.run, args=(force,), name="local-alerts", daemon=True)
            self.state = dict(busy=True, message="正在检查提醒…", added=0, errors=0, done=0, total=0)
            self.thread.start()
            return dict(self.state)

    def run(self, force=False, now=None):
        now = int(time.time()) if now is None else now
        errors = added = 0
        try:
            with self.cross.index.alert_gate, self.cross.catalog.favorites.connection() as db:
                catalog = self.cross.catalog
                entries = db.execute("SELECT * FROM discovery_rules WHERE enabled=1 ORDER BY id").fetchall()
                with self.lock:
                    # A save between the SELECT and this check schedules a fresh pass.
                    if not entries and self.due:
                        self.active = False
            self.state.update(total=len(entries))
            for index,rule in enumerate(entries):
                if self.cancel.is_set():
                    return
                self.state.update(message=("正在检查 " if rule["checked"] else "正在建立基准 ")+rule["name"])
                try:
                    with self.cross.index.alert_gate:
                        if catalog is not self.cross.catalog:
                            return
                        added += _check(self.cross, rule, now, force, self.cancel)
                except (ValueError, sqlite3.Error, OSError) as exc:
                    if self.cancel.is_set():
                        return
                    errors += 1
                    error = str(exc) if isinstance(exc,ValueError) else "资料库忙或读写失败，请稍后重新检查。"
                    with self.cross.index.alert_gate, self.cross.catalog.favorites.connection() as db:
                        if catalog is self.cross.catalog:
                            db.execute("""UPDATE discovery_rules SET error=? WHERE id=? AND enabled=1 AND revision=?
                                AND (error IS NULL OR error!=?)""", (error,rule["id"],rule["revision"],error))
                self.state.update(done=index+1)
            message = f"已检查 {len(entries):,} 项，新增 {added:,} 条提醒。"
            if errors:
                message += f"其中 {errors} 项未完成，请查看下方原因。"
            self.state.update(message=message, added=added, errors=errors)
        except (OSError, sqlite3.Error):
            self.state.update(message="暂时无法读取提醒，请检查资料库后重试。", errors=1)
        finally:
            self.state.update(busy=False)
        return dict(self.state)
