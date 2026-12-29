"""Durable N tag lookup queue. Lists, tag names and readings have separate lifetimes."""
import json

BATCH = 100
FIELDS = ("language", "artist", "group")


def install(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='nh_tag_queue'").fetchone():
        return
    # Keep the full ordered list only for works still waiting for names. Older
    # collectors retained just the unresolved ids, so merge those with known names.
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE nh_tag_queue(tag_id INTEGER PRIMARY KEY, retry_at INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE nh_tag_pending(id INTEGER NOT NULL, tag_id INTEGER NOT NULL,
            position INTEGER NOT NULL, PRIMARY KEY(id,tag_id)) WITHOUT ROWID""")
        db.execute("CREATE INDEX nh_waiting_tag ON nh_tag_pending(tag_id)")
        db.execute("""INSERT OR IGNORE INTO nh_tag_pending
            SELECT d.id,j.value,-1 FROM nh_details d, json_each(d.tags,'$.unresolved') j
            WHERE d.updated_at IS NOT NULL AND d.tags LIKE '%"unresolved"%'
            AND json_valid(d.tags) AND j.type='integer' AND j.value>0""")
        db.execute("INSERT OR IGNORE INTO nh_tag_queue SELECT tag_id,0 FROM nh_tag_pending")


def names(db, ids):
    return {tag: (kind, name) for tag, kind, name in db.execute(
        "SELECT id,kind,name FROM nh_tags WHERE id IN (SELECT value FROM json_each(?))",
        (json.dumps(list(ids)),))}


def describe(ids, cache, old_tags, previous, *, legacy=False):
    """Avoid removing any searchable metadata while even one name is missing."""
    grouped = {}
    missing = []
    for tag in ids:
        if tag in cache:
            kind, name = cache[tag]
            grouped.setdefault(kind, []).append(name)
        else:
            missing.append(tag)
    if missing or legacy or not ids:
        for kind, values in (json.loads(old_tags) if old_tags else {}).items():
            if kind != "unresolved":
                grouped[kind] = list(dict.fromkeys([*values, *grouped.get(kind, ())]))
        if missing:
            grouped["unresolved"] = missing
        elif not ids and old_tags:
            return old_tags, previous, missing
    values = tuple(", ".join(grouped.get(kind, ())) or fallback for kind, fallback in zip(FIELDS, previous))
    return json.dumps(grouped, ensure_ascii=False, separators=(",", ":")), values, missing


def enqueue(db, works):
    """Replace previous assignments for re-observed works inside the page transaction."""
    if not works:
        return
    ids = json.dumps([nid for nid, _, _ in works])
    old = [r[0] for r in db.execute("""SELECT DISTINCT tag_id FROM nh_tag_pending
        WHERE id IN (SELECT value FROM json_each(?))""", (ids,))]
    db.execute("DELETE FROM nh_tag_pending WHERE id IN (SELECT value FROM json_each(?))", (ids,))
    db.executemany("INSERT INTO nh_tag_pending VALUES(?,?,?)",
                   ((nid, tag, i) for nid, tags, missing in works if missing for i, tag in enumerate(tags)))
    db.executemany("INSERT OR IGNORE INTO nh_tag_queue VALUES(?,0)",
                   ((tag,) for tag in {tag for _, _, missing in works for tag in missing}))
    if old:
        db.execute("""DELETE FROM nh_tag_queue WHERE tag_id IN (SELECT value FROM json_each(?))
            AND NOT EXISTS(SELECT 1 FROM nh_tag_pending p WHERE p.tag_id=nh_tag_queue.tag_id)""",
                   (json.dumps(old),))


def resolve(db, requested, found, retry_at):
    """Commit names, reindexable fields and queue removal together. Do not touch readings."""
    db.executemany("INSERT OR REPLACE INTO nh_tags VALUES(?,?,?)",
                   ((tag, kind, name) for tag, (kind, name) in found.items()))
    db.executemany("UPDATE nh_tag_queue SET retry_at=? WHERE tag_id=?",
                   ((retry_at, tag) for tag in set(requested)-found.keys()))
    if not found:
        return
    db.executemany("DELETE FROM nh_tag_queue WHERE tag_id=?", ((tag,) for tag in found))
    ids = [r[0] for r in db.execute("""SELECT DISTINCT id FROM nh_tag_pending
        WHERE tag_id IN (SELECT value FROM json_each(?))""", (json.dumps(list(found)),))]
    for offset in range(0, len(ids), 200):
        batch = json.dumps(ids[offset:offset+200])
        pending, cache, legacy = {}, {}, set()
        for nid, tag, pos, kind, name in db.execute("""SELECT p.id,p.tag_id,p.position,t.kind,t.name
            FROM nh_tag_pending p LEFT JOIN nh_tags t ON t.id=p.tag_id
            WHERE p.id IN (SELECT value FROM json_each(?)) ORDER BY p.id,p.position""", (batch,)):
            pending.setdefault(nid, []).append(tag)
            if kind:
                cache[tag] = (kind, name)
            if pos < 0:
                legacy.add(nid)
        complete = []
        for nid, raw, lang, artist, circle in db.execute("""SELECT w.id,d.tags,w.lang,w.artist,w.circle
            FROM works w JOIN nh_details d ON d.id=w.id WHERE w.id IN (SELECT value FROM json_each(?))""",
                                                       (batch,)).fetchall():
            previous = (lang, artist, circle)
            tags, values, missing = describe(pending[nid], cache, raw, previous, legacy=nid in legacy)
            if values != previous:
                db.execute("UPDATE works SET lang=?,artist=?,circle=? WHERE id=?", (*values, nid))
            if tags != raw:
                db.execute("UPDATE nh_details SET tags=? WHERE id=?", (tags, nid))
            if not missing:
                complete.append((nid,))
        db.executemany("DELETE FROM nh_tag_pending WHERE id=?", complete)
