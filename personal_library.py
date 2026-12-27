"""Private folders and discovery settings. Only the personal SQLite file owns these rows."""
import json
import time


FORMAT = "ExCatalog.folders.v1"
MAX_IMPORT = 32 * 1024 * 1024


def install(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS folders(
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, position INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS folder_works(
            folder INTEGER NOT NULL, work INTEGER NOT NULL, added INTEGER NOT NULL,
            PRIMARY KEY(folder,work)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS folders_by_work ON folder_works(work);
        CREATE TABLE IF NOT EXISTS recommendation_feedback(
            work INTEGER PRIMARY KEY, action TEXT NOT NULL, changed INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS discovery_rules(
            id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, ref TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL, enabled INTEGER NOT NULL, started INTEGER NOT NULL, checked INTEGER,
            signature TEXT, error TEXT, revision INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS discovery_seen(
            rule INTEGER NOT NULL, block INTEGER NOT NULL, bits BLOB NOT NULL,
            PRIMARY KEY(rule,block)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS discovery_events(
            rule INTEGER NOT NULL, work INTEGER NOT NULL, published INTEGER, is_new INTEGER NOT NULL, created INTEGER NOT NULL,
            opened INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(rule,work)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS discovery_unread ON discovery_events(opened,created);
        INSERT OR IGNORE INTO search_changes VALUES('folders',0);
    """)


def positive_id(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("请选择有效的编号。")
    return value


def work_id(value):
    if type(value) is not int or not value or not -999999999999 <= value < 2**63:
        raise ValueError("作品编号无效，请刷新后重试。")
    return value


def creator_tag(tag):
    if not isinstance(tag, str) or not tag.startswith(("artist:", "group:")) or not tag.partition(":")[2].strip() or len(tag) > 200:
        raise ValueError("请选择作者或社团标签。")
    return tag


def pair(db, work):
    """Resolve an original signed ID using only a confirmed link."""
    work_id(work)
    if work > 0:
        row = db.execute("""SELECT g.gid,l.nid FROM gallery g
            LEFT JOIN cx.links l USING(gid) WHERE g.gid=?""", (work,)).fetchone()
    else:
        row = db.execute("""SELECT l.gid,n.id FROM cx.native n
            LEFT JOIN cx.links l ON l.nid=n.id WHERE n.id=?""", (-work,)).fetchone()
    if row is None:
        raise ValueError("作品已不在当前目录中，请检查目录和跨站索引。")
    return tuple(row)


def aliases(gid, nid):
    return tuple(x for x in (gid, -nid if nid else None) if x)


def folder_scope(db, raw):
    """A detached native work reappears under its original key, without rewriting the folder."""
    if not str(raw).isascii() or not str(raw).isdecimal():
        raise ValueError("收藏夹编号无效。")
    key = positive_id(int(raw))
    row = db.execute("SELECT name FROM collected.folders WHERE id=?", (key,)).fetchone()
    if not row:
        raise ValueError("此收藏夹已删除，请重新选择。")
    db.execute("CREATE TEMP TABLE folder_scope(work INTEGER PRIMARY KEY, nid INTEGER UNIQUE)")
    db.execute("""INSERT OR IGNORE INTO folder_scope
        SELECT coalesce(l.gid,f.work),coalesce(l.nid,CASE WHEN f.work<0 THEN -f.work END)
        FROM collected.folder_works f LEFT JOIN cx.links l
        ON (f.work<0 AND l.nid=-f.work) OR l.gid=f.work WHERE f.folder=?""", (key,))
    # Without this estimate SQLite may scan millions of favorite counts before a small folder.
    db.execute("ANALYZE temp.folder_scope")
    return row[0]


def folders(db, work=None):
    selected = set()
    if work is not None:
        ids = aliases(*pair(db, work))
        selected = {r[0] for r in db.execute("SELECT folder FROM collected.folder_works WHERE work IN (?,?)",
                                            (ids[0], ids[-1]))}
    rows = db.execute("""SELECT f.id,f.name,count(DISTINCT coalesce(l.gid,m.work)) AS total
        FROM collected.folders f LEFT JOIN collected.folder_works m ON f.id=m.folder
        LEFT JOIN cx.links l ON m.work<0 AND l.nid=-m.work
        GROUP BY f.id ORDER BY f.position,f.id""")
    return [dict(**r, selected=r["id"] in selected) for r in rows]


def _name(raw):
    if not isinstance(raw, str) or not 1 <= len(raw.strip()) <= 48 or any(ord(c) < 32 for c in raw):
        raise ValueError("请填写 1～48 个字符的收藏夹名称。")
    return raw.strip()


def _create(db, name):
    return db.execute("""INSERT INTO folders(name,position)
        SELECT ?,coalesce(max(position),0)+1 FROM folders""", (name,)).lastrowid


def _require(db, key):
    row = db.execute("SELECT * FROM folders WHERE id=?", (positive_id(key),)).fetchone()
    if not row:
        raise ValueError("收藏夹已删除，请刷新后重新选择。")
    return row


def _edit(db, data):
    action, key = data.get("action"), data.get("id")
    if action in ("create", "rename"):
        name = _name(data.get("name"))
        if db.execute("SELECT 1 FROM folders WHERE name=?", (name,)).fetchone():
            raise ValueError("已有同名收藏夹，请更换名称。")
        if action == "create":
            return dict(id=_create(db, name), message="已创建收藏夹「"+name+"」。")
        _require(db, key)
        db.execute("UPDATE folders SET name=? WHERE id=?", (name, key))
        return dict(id=key, message="已重命名为「"+name+"」。")
    row = _require(db, key)
    if action == "delete":
        db.execute("DELETE FROM folder_works WHERE folder=?", (key,))
        db.execute("DELETE FROM folders WHERE id=?", (key,))
        return dict(message="已删除收藏夹，其他收藏夹和阅读状态均已保留。")
    if action in ("up", "down"):
        op, order = ("<","DESC") if action == "up" else (">","ASC")
        other = db.execute(f"SELECT id,position FROM folders WHERE position{op}? ORDER BY position {order} LIMIT 1",
                           (row["position"],)).fetchone()
        if not other:
            raise ValueError("已经在最前或最后，请刷新列表。")
        db.executemany("UPDATE folders SET position=? WHERE id=?",
                       [(row["position"], other["id"]), (other["position"], key)])
        return dict(id=key, message="已保存收藏夹顺序。")
    raise ValueError("请选择有效的收藏夹操作。")


def _assign(db, data, groups, now):
    action = data["action"]
    destinations = data.get("folders", [])
    if not isinstance(destinations, list) or (action in ("add","move") and not destinations):
        raise ValueError("请至少选择一个目标收藏夹。")
    targets = {positive_id(k) for k in destinations}
    for key in targets:
        _require(db, key)
    source = data.get("id")
    if action in ("move", "remove"):
        _require(db, source)
        if source in targets or (action == "remove" and targets):
            raise ValueError("请另选目标收藏夹。")
    changed = 0
    for ids in groups:
        existing = {r[0] for r in db.execute("SELECT folder FROM folder_works WHERE work IN (?,?)",
                                            (ids[0],ids[-1]))}
        if action in ("remove", "move") and source not in existing:
            raise ValueError("所选作品已移出原收藏夹，本次未更改，请刷新后重新选择。")
        remove = (existing - targets if action == "assign" else
                  {source} if action in ("remove", "move") else set())
        if remove or targets - existing:
            changed += 1
        db.executemany("DELETE FROM folder_works WHERE folder=? AND work IN (?,?)",
                       [(key,ids[0],ids[-1]) for key in remove])
        # A work saved while matched keeps both original IDs if the match is later undone.
        db.executemany("INSERT INTO folder_works VALUES(?,?,?)",
                       ((key,work,now) for key in targets-existing for work in ids))
    verb = {"add":"加入收藏夹", "assign":"更新收藏", "move":"移动", "remove":"移出收藏夹"}[action]
    message = f"已{verb} {changed:,} 部。" if changed else "所选作品的收藏关系没有变化。"
    if 0 < changed < len(groups):
        message += f"另有 {len(groups)-changed:,} 部已在目标收藏夹。"
    return dict(updated=changed, total=len(groups), message=message)


def export_folders(store):
    with store.connection() as db:
        db.execute("BEGIN")
        items = [dict(name=name, works=[r[0] for r in db.execute(
            "SELECT work FROM folder_works WHERE folder=? ORDER BY added,work", (key,))])
            for key,name in db.execute("SELECT id,name FROM folders ORDER BY position,id")]
    body = json.dumps(dict(format=FORMAT, folders=items), ensure_ascii=False, separators=(",",":")).encode()
    if len(body) > MAX_IMPORT:
        raise ValueError("文件超过 32 MiB，请使用包含个人资料的完整备份。")
    return body, len(items)


def _import(db, data, now):
    archive = data.get("archive")
    if (not isinstance(archive, dict) or archive.get("format") != FORMAT
            or not isinstance(archive.get("folders"), list) or set(archive) != {"format", "folders"}):
        raise ValueError("请选择 ExCatalog 导出的收藏夹文件。")
    names = dict(db.execute("SELECT name,id FROM folders"))
    created = inserted = 0
    for entry in archive["folders"]:
        if not isinstance(entry, dict) or set(entry) != {"name","works"} or not isinstance(entry["works"], list):
            raise ValueError("收藏夹文件内容不完整。")
        name = _name(entry["name"])
        if name not in names:
            names[name] = _create(db, name)
            created += 1
        inserted += db.executemany("INSERT OR IGNORE INTO folder_works VALUES(?,?,?)",
                                   ((names[name], work_id(k), now) for k in entry["works"])).rowcount
    return dict(created=created, inserted=inserted,
                message=f"已合并收藏夹。新增 {created:,} 个收藏夹、{inserted:,} 条站点编号，已有记录均保留。")


def change(cross, data):
    action = data.get("action")
    now = int(time.time())
    with cross.search_reader(cross.index.discovery_gate, True) as reader:
        if action in ("add", "move", "remove", "assign"):
            ids = data.get("works")
            if not isinstance(ids, list) or not 1 <= len(ids) <= 10000 or action == "assign" and len(ids) != 1:
                raise ValueError("请一次选择 1～10,000 部作品，单部编辑请只选一部。")
            groups = list(dict.fromkeys(aliases(*pair(reader, key)) for key in ids))
        with cross.catalog.favorites.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if action in ("add", "move", "remove", "assign"):
                result = _assign(db, data, groups, now)
            elif action == "import":
                result = _import(db, data, now)
            else:
                result = _edit(db, data)
            db.execute("UPDATE search_changes SET revision=revision+1 WHERE name='folders'")
    return result
