"""Derived edition evidence and review queues, rebuilt alongside the cross-site index."""
from contextlib import closing
from itertools import groupby
from operator import itemgetter
import json
import sqlite3

from edition_match import assess, normalize


SCHEMA = """
    CREATE TABLE IF NOT EXISTS evidence(
        gid INTEGER, nid INTEGER, grade TEXT, score INTEGER, issues TEXT,
        details TEXT, languages TEXT, artists TEXT, posted INTEGER, detected INTEGER,
        PRIMARY KEY(gid,nid)) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS evidence_n ON evidence(nid,gid);
    CREATE TABLE IF NOT EXISTS review(
        gid INTEGER PRIMARY KEY, kind TEXT, nid INTEGER, grade TEXT, score INTEGER,
        issues TEXT, languages TEXT, artists TEXT, posted INTEGER, choices INTEGER, alert INTEGER);
    CREATE INDEX IF NOT EXISTS review_queue ON review(kind,score DESC,gid DESC);
    CREATE INDEX IF NOT EXISTS review_grade ON review(kind,grade,score DESC,gid DESC);
    CREATE INDEX IF NOT EXISTS review_alert ON review(score DESC,gid DESC) WHERE alert=1;
    CREATE INDEX IF NOT EXISTS review_date ON review(kind,posted DESC,gid DESC);
    CREATE TABLE IF NOT EXISTS lost(gid INTEGER PRIMARY KEY,nid INTEGER);
    CREATE TABLE IF NOT EXISTS review_changes(gid INTEGER PRIMARY KEY, gained INTEGER, lost INTEGER, flagged INTEGER);
"""
TEMP = """
    CREATE TEMP TABLE touched(gid INTEGER PRIMARY KEY);
    CREATE TEMP TABLE previous(gid INTEGER PRIMARY KEY,nid INTEGER,alert INTEGER);
"""
LABELS = {"high":"高可信", "similar":"高度相似", "pages":"页数差异", "missing":"资料不足",
          "multi":"多版本冲突", "conflict":"版本冲突", "invalid":"关联失效"}
REASONS = {"chapter":"章节不同", "number":"编号不同", "revision":"修订版本不同", "translator":"翻译组不同",
           "title":"标题不同", "artist":"作者不同", "circle":"社团不同", "language":"语言不同",
           "pages":"页数差异", "missing":"资料不足", "multi":"多个相近版本", "duplicate":"同一编号有其他关联",
           "unavailable":"作品不可用或未收录", "lost":"原自动关联已失效", "better":"存在更匹配的版本"}
SCORES = {"high":100, "similar":80, "pages":65, "missing":50, "conflict":20, "invalid":0}


def evidence(gid, nid, title, tags, native, posted, *, detected=True, available=True):
    en, jp, pages = title
    native = native or ("", "", None, "", "", "")
    result = assess(normalize(en), normalize(jp), pages, tags, native, explain=True)
    details, issues = result["evidence"], result["issues"]
    grade = result["grade"]
    if not available:
        grade = "invalid"
        issues = ["unavailable"]
        details = [REASONS["unavailable"]]
    def names(prefix, other):
        values = {normalize(t[len(prefix):]) for t in tags if t.startswith(prefix)}
        values.update(normalize(s) for s in (other or "").split(","))
        return "|".join(sorted(values - {"", "translated", "unknown", "none", "n/a"}))
    score = SCORES[grade] + (3 if details[0]=="双标题一致" else 1 if "一致" in details[0] else 0) - len(issues)
    return (gid, nid, grade, score, ",".join(issues), json.dumps(details, ensure_ascii=False),
            names("language:",native[3]), names("artist:",native[4]), posted, int(detected))


def remember(db, old_path=None):
    """Only copy prior link identities. Never reuse old scores after a directory swap."""
    if old_path:
        if not old_path.is_file():
            return
        try:
            with closing(sqlite3.connect(old_path.as_uri()+"?mode=ro", uri=True)) as old:
                modern = old.execute("SELECT 1 FROM sqlite_master WHERE name='review'").fetchone()
                if modern:
                    db.executemany("INSERT OR IGNORE INTO lost VALUES(?,?)", old.execute("SELECT gid,nid FROM lost"))
                    query = """SELECT r.gid,l.nid,r.alert FROM review r LEFT JOIN links l USING(gid)
                               WHERE l.nid IS NOT NULL OR r.alert=1"""
                else:
                    query = "SELECT gid,nid,0 FROM links"
                db.executemany("INSERT INTO previous VALUES(?,?,?)",old.execute(query))
        except sqlite3.DatabaseError:
            # A damaged disposable index must not prevent an explicit rebuild.
            db.execute("DELETE FROM previous")
            db.execute("DELETE FROM lost")
    else:
        db.execute("""INSERT OR IGNORE INTO touched SELECT gid FROM dirty""")
        db.execute("""INSERT OR IGNORE INTO touched SELECT c.gid FROM affected a CROSS JOIN evidence c ON c.nid=a.nid""")
        db.execute("""INSERT OR IGNORE INTO touched SELECT l.gid FROM affected a CROSS JOIN links l ON l.nid=a.nid""")
        db.execute("""INSERT INTO previous SELECT t.gid,l.nid,coalesce(r.alert,0) FROM touched t
                      LEFT JOIN links l ON l.gid=t.gid LEFT JOIN review r ON r.gid=t.gid""")


def _supplement(db, cross, building):
    """Manual, rejected and previously linked IDs need evidence even outside title buckets."""
    scope = "" if building else " WHERE gid IN (SELECT gid FROM touched)"
    db.execute("DELETE FROM evidence WHERE detected=0" + ("" if building else " AND gid IN (SELECT gid FROM touched)"))
    ids = db.execute(f"""SELECT gid,nid FROM (
         SELECT gid,nid FROM manual{scope} UNION SELECT gid,nid FROM rejected{scope}
         UNION SELECT gid,nid FROM lost{scope}) x WHERE nid>0
         AND NOT EXISTS(SELECT 1 FROM evidence c WHERE c.gid=x.gid AND c.nid=x.nid)""")
    with closing(sqlite3.connect(cross.index.path.as_uri()+"?mode=ro",uri=True)) as n, \
            closing(sqlite3.connect(cross.catalog.path.as_uri()+"?mode=ro",uri=True)) as e:
        while chunk := ids.fetchmany(500):
            gids, nids = zip(*chunk)
            ex = {g: (row[:3],row[3],json.loads(row[4]),row[5]) for g,*row in e.execute("""
                SELECT g.gid,title,title_jpn,filecount,posted,
                (SELECT json_group_array(t.name) FROM gid_tid gt JOIN tag t ON t.id=gt.tid
                 WHERE gt.gid=g.gid AND (t.name LIKE 'artist:%' OR t.name LIKE 'language:%' OR t.name LIKE 'group:%')),
                removed=0 AND replaced=0 AND expunged=0 FROM gallery g
                WHERE gid IN (SELECT value FROM json_each(?))""",(json.dumps(gids),))}
            nh = {i:(row[:6],row[6]) for i,*row in n.execute("""SELECT w.id,title,jp,pages,lang,artist,circle,
                d.status IS NOT 'unavailable' FROM works w LEFT JOIN nh_details d ON w.id=d.id
                WHERE w.id IN (SELECT value FROM json_each(?))""",(json.dumps(nids),))}
            rows = []
            for gid,nid in chunk:
                title,posted,tags,active = ex.get(gid,(("", "", None),None,[],False))
                native,available = nh.get(nid,(None,False))
                rows.append(evidence(gid,nid,title,tags,native,posted,detected=False,available=active and available))
            db.executemany("INSERT INTO evidence VALUES(?,?,?,?,?,?,?,?,?,?)",rows)


def _group(gid, rows):
    # Rows are ordered by current binding, confidence and stable site identifier.
    top = rows[0]
    _,nid,grade,score,_,_,_,posted,_,mode,override,former,_,_ = top
    kind = ("blocked" if override == 0 else "manual" if override else mode or
            ("pending" if any(r[8] and not r[12] for r in rows) else "lost" if former else "dismissed"))
    visible = [r for r in rows if not r[12] and (r[8] or r[1] in (override, former))]
    if visible:
        top = visible[0]
        nid,grade,score = top[1:4]
    choices = sum(bool(r[8]) for r in visible)
    issues = set(filter(None,top[4].split(",")))
    if former and override is None:
        issues.add("lost")
    if sum(r[2] not in ("conflict","invalid") for r in visible)>1:
        issues.add("multi")
    if top[13]:
        issues.add("duplicate")
    if mode and any(r[3]>score and r[2] in ("high","similar") for r in visible):
        issues.add("better")
    if "multi" in issues or "duplicate" in issues:
        if grade != "invalid":
            grade = "multi"
            score = min(45,score)
    # Disagreeing translations in the unselected alternatives are normal.
    alert = bool(kind in ("manual","auto","lost") and (issues or not mode)
                 or kind=="pending" and "lost" in issues)
    fields = visible or rows
    return (gid, kind, nid, grade, score, ",".join(sorted(issues)),
            "|".join(dict.fromkeys(r[5] for r in fields)), "|".join(dict.fromkeys(r[6] for r in fields)),
            posted, choices, int(alert))


def refresh(db, cross, *, building=False, track=True):
    """Re-evaluate only changed groups and reverse owners. No collector read lock during scoring."""
    if not building:
        db.execute("INSERT OR IGNORE INTO touched SELECT c.gid FROM affected a CROSS JOIN evidence c ON c.nid=a.nid")
        db.execute("INSERT OR IGNORE INTO touched SELECT l.gid FROM affected a CROSS JOIN links l ON l.nid=a.nid")
        if not db.execute("SELECT 1 FROM touched LIMIT 1").fetchone():
            return
    if track:
        db.execute("""INSERT OR REPLACE INTO lost SELECT p.gid,p.nid FROM previous p
          WHERE p.nid IS NOT NULL AND NOT EXISTS (SELECT 1 FROM links l WHERE l.gid=p.gid AND l.nid=p.nid)
          AND NOT EXISTS (SELECT 1 FROM manual m WHERE m.gid=p.gid)
          AND NOT EXISTS (SELECT 1 FROM rejected r WHERE r.gid=p.gid AND r.nid=p.nid)""")
    db.execute("""DELETE FROM lost WHERE EXISTS(SELECT 1 FROM links l WHERE l.gid=lost.gid AND l.nid=lost.nid)
        OR EXISTS(SELECT 1 FROM manual m WHERE m.gid=lost.gid)
        OR EXISTS(SELECT 1 FROM rejected r WHERE r.gid=lost.gid AND r.nid=lost.nid)""")
    _supplement(db,cross,building)
    scope = "" if building else " WHERE gid IN (SELECT gid FROM touched)"
    db.execute("DELETE FROM review"+scope)
    base = "evidence e" if building else "touched t CROSS JOIN evidence e ON e.gid=t.gid"
    rows = db.execute(f"""SELECT e.gid,e.nid,e.grade,e.score,e.issues,e.languages,e.artists,e.posted,e.detected,
            l.mode,m.nid,b.nid,r.nid IS NOT NULL,
            (EXISTS(SELECT 1 FROM links a WHERE a.nid=e.nid AND a.gid<>e.gid)
             OR EXISTS(SELECT 1 FROM manual x WHERE x.nid=e.nid AND x.gid<>e.gid)
             OR EXISTS(SELECT 1 FROM pairs p WHERE p.nid=e.nid AND p.gid<>e.gid
                AND NOT EXISTS(SELECT 1 FROM manual f WHERE f.gid=p.gid)
                AND NOT EXISTS(SELECT 1 FROM rejected v WHERE v.gid=p.gid AND v.nid=p.nid)))
        FROM {base} LEFT JOIN links l ON l.gid=e.gid LEFT JOIN manual m ON m.gid=e.gid
        LEFT JOIN lost b ON b.gid=e.gid LEFT JOIN rejected r ON r.gid=e.gid AND r.nid=e.nid
        ORDER BY e.gid, coalesce(e.nid=coalesce(m.nid,l.nid),0) DESC, e.score DESC, e.nid""")
    db.executemany("INSERT INTO review VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   (_group(gid,list(group)) for gid,group in groupby(rows,key=itemgetter(0))))
    db.execute(f"""INSERT OR IGNORE INTO review(gid,kind,choices,score,alert,issues)
        SELECT gid,'blocked',0,0,0,'' FROM manual WHERE nid=0
        {'' if building else 'AND gid IN (SELECT gid FROM touched)'}""")
    if track:
        db.execute("DELETE FROM review_changes")
        db.execute(f"""INSERT INTO review_changes
          SELECT gid, gained, vanished, flagged FROM (
            SELECT r.gid, l.nid IS NOT NULL AND p.nid IS NOT l.nid AS gained,
                p.nid IS NOT NULL AND l.nid IS NOT p.nid AS vanished,
                r.alert=1 AND coalesce(p.alert,0)=0 AS flagged
            FROM review r LEFT JOIN links l ON l.gid=r.gid LEFT JOIN previous p ON p.gid=r.gid
            {'' if building else 'WHERE r.gid IN (SELECT gid FROM touched)'})
          WHERE gained OR vanished OR flagged""")
    db.execute("INSERT OR REPLACE INTO meta VALUES('view_id',hex(randomblob(12)))")


def statistics(db):
    grades = dict(db.execute("SELECT grade,count(*) FROM review WHERE kind='pending' GROUP BY grade"))
    counts = dict(db.execute("SELECT kind,count(*) FROM review GROUP BY kind"))
    change = db.execute("""SELECT coalesce(sum(gained),0),coalesce(sum(lost),0),coalesce(sum(flagged),0)
                           FROM review_changes""").fetchone()
    return dict(grades=grades, queues=counts,
                alerts=db.execute("SELECT count(*) FROM review WHERE alert=1").fetchone()[0],
                changes=dict(zip(("gained","lost","flagged"), change)))
