"""Local-only journal of personal match changes in the same transaction as the edits."""
from itertools import groupby
from operator import itemgetter
import time


def setting(gid, denied):
    return f"nh_reject:{gid}:{denied}" if denied else f"nh_link:{gid}"


def write(db, changes):
    db.executemany("DELETE FROM app_settings WHERE key=?",
                   ((setting(g,d),) for g,d,_,v in changes if v is None))
    db.executemany("INSERT OR REPLACE INTO app_settings(key,value) VALUES(?,?)",
                   ((setting(g,d),str(v)) for g,d,_,v in changes if v is not None))


def begin(db, action, planned):
    return db.execute("INSERT INTO link_batches(action,stamp,planned,state) VALUES(?,?,?,'partial')",
                      (action,int(time.time()),planned)).lastrowid


def record(db, action, changes, *, batch=None):
    """rejected_id=0 denotes a binding, including the explicit search-only value 0."""
    if not changes:
        return None
    one = batch is None
    if one:
        batch = begin(db,action,len(changes))
    write(db,changes)
    db.executemany("INSERT INTO link_edits(batch,gid,rejected_id,prior,value) VALUES(?,?,?,?,?)",
                   ((batch,*row) for row in changes))
    db.execute("UPDATE link_batches SET applied=applied+?,state=? WHERE id=?",
               (len(changes),"done" if one else "partial",batch))
    return batch


def bind(db,gid,nid):
    key = setting(gid,0)
    if nid and db.execute("""SELECT 1 FROM app_settings
            WHERE key GLOB 'nh_link:*' AND key<>? AND value=?""", (key,str(nid))).fetchone():
        raise ValueError("该编号已手动绑定到另一部作品，请先在跨站匹配中解除原绑定。")
    row = db.execute("SELECT value FROM app_settings WHERE key=?",(key,)).fetchone()
    before = int(row[0]) if row else None
    changes = [(gid,0,before,nid)] if before!=nid else []
    if nid and db.execute("SELECT 1 FROM app_settings WHERE key=?",(setting(gid,nid),)).fetchone():
        changes.append((gid,nid,1,None))
    return record(db,"reset" if nid is None else "block" if nid==0 else "bind",changes)


def history(store, query):
    def number(key,default):
        raw = query.get(key,[str(default)])[0]
        if not raw.isascii() or not raw.isdigit() or len(raw)>16:
            raise ValueError("请核对历史记录编号和页码。")
        return int(raw)
    page = max(1,number("page",1))
    batch = number("batch",0)
    with store.connection() as db:
        db.execute("BEGIN")
        if batch:
            total = db.execute("SELECT count(*) FROM link_edits WHERE batch=?",(batch,)).fetchone()[0]
            sql = """SELECT gid,rejected_id,prior,value,undone FROM link_edits
                     WHERE batch=? ORDER BY gid,rejected_id"""
            args = (batch,)
        else:
            total = db.execute("SELECT count(*) FROM link_batches WHERE applied>0").fetchone()[0]
            sql = """SELECT b.*,(SELECT count(*) FROM link_edits e WHERE e.batch=b.id AND e.undone=0) AS remaining
                     FROM link_batches b WHERE applied>0 ORDER BY id DESC"""
            args = ()
        pages = max(1,(total+19)//20)
        page = min(page,pages)
        rows = db.execute(sql+" LIMIT 20 OFFSET ?", (*args,(page-1)*20)).fetchall()
        return dict(page=page,pages=pages,total=total,batch=batch,items=[dict(r) for r in rows])


def undo_chunk(db,batch,gids):
    """Restore a whole work or skip it. A later binding or denial always wins."""
    import json
    rows = db.execute("""SELECT gid,rejected_id,prior,value FROM link_edits WHERE batch=? AND undone=0
        AND gid IN (SELECT value FROM json_each(?)) ORDER BY gid,rejected_id""",(batch,json.dumps(gids))).fetchall()
    edits, accepted, skipped = [], [], []
    for gid,group in groupby(rows,key=itemgetter(0)):
        records = list(group)
        conflict = db.execute("SELECT 1 FROM link_edits WHERE gid=? AND batch>? AND undone=0 LIMIT 1",
                              (gid,batch)).fetchone()
        for _,denied,before,after in records:
            now = db.execute("SELECT value FROM app_settings WHERE key=?",(setting(gid,denied),)).fetchone()
            if (now[0] if now else None) != (str(after) if after is not None else None):
                conflict = True
            if not denied and before and db.execute("""SELECT 1 FROM app_settings WHERE key GLOB 'nh_link:*'
                    AND value=? AND key<>?""",(str(before),setting(gid,0))).fetchone():
                conflict = True
        if conflict:
            skipped.append(gid)
        else:
            accepted.append(gid)
            edits.extend((g,d,v,p) for g,d,p,v in records)
    write(db,edits)
    db.executemany("UPDATE link_edits SET undone=1 WHERE batch=? AND gid=?", ((batch,g) for g in accepted))
    return len(accepted),skipped
