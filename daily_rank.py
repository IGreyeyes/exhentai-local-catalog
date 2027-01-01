"""Immutable 04:00 UTC+8 growth snapshots from actual observations."""
from datetime import datetime, timedelta, timezone

from nh_api import integer

HOUR = 3600
DAY = 24 * HOUR
ZONE = timezone(timedelta(hours=8))
MAX_RANK = 1000
SITES = ("ex", "nh")


def install(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS rank_days(
            site TEXT, cutoff INTEGER, comparable INTEGER, positive INTEGER, latest INTEGER,
            origin TEXT NOT NULL, PRIMARY KEY(site,cutoff)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS rank_entries(
            site TEXT, cutoff INTEGER, position INTEGER, work INTEGER, stamp INTEGER,
            amount INTEGER, start INTEGER, baseline INTEGER,
            PRIMARY KEY(site,cutoff,position)) WITHOUT ROWID;
        CREATE UNIQUE INDEX IF NOT EXISTS rank_by_work ON rank_entries(site,work,cutoff);
    """)


def cutoff(now):
    return (int(now)+4*HOUR)//DAY*DAY-4*HOUR


def date(stamp):
    return datetime.fromtimestamp(stamp, ZONE).strftime("%Y-%m-%d")


def parse_date(raw, now):
    if not raw:
        return cutoff(now)
    try:
        target = int(datetime.strptime(raw,"%Y-%m-%d").replace(hour=4,tzinfo=ZONE).timestamp())
    except (ValueError, OSError, OverflowError):
        raise ValueError("请选择有效的结算日期。") from None
    if target <= 0 or target > cutoff(now) or date(target)!=raw:
        raise ValueError("请选择已经过北京时间 04:00 的结算日期。")
    return target


def build(db, site, end, *, publishing=False, catalog=True):
    schema = "nh" if site=="nh" else "main" if publishing else "collected"
    history = schema+".favorite_history"
    if site=="nh":
        active = "JOIN nh.nh_details d ON d.id=a.id AND d.status!='unavailable'"
    elif catalog:
        active = "JOIN gallery g ON g.gid=a.id AND g.removed=0 AND g.replaced=0 AND g.expunged=0"
    else:
        active = ""
    # Only read the six hours before the cutoff. Using today's current count here
    # would leak later measurements into an earlier day.
    sql = f"""WITH recent AS (
                SELECT id,max(stamp) AS stamp FROM {history} WHERE stamp BETWEEN ? AND ? GROUP BY id),
              scored AS (
                SELECT a.id,a.stamp,a.amount,h.stamp AS start,h.amount AS baseline,
                       a.amount-h.amount AS gain
                FROM recent r JOIN {history} a ON a.id=r.id AND a.stamp=r.stamp {active}
                JOIN {history} h ON h.id=a.id AND h.stamp=(
                    SELECT max(b.stamp) FROM {history} b WHERE b.id=a.id AND
                    b.stamp BETWEEN a.stamp-108000 AND a.stamp-86400))
              SELECT id,stamp,amount,start,baseline,count(*) OVER (),
                count(*) FILTER (WHERE gain>0) OVER (),max(stamp) OVER ()
              FROM scored ORDER BY gain DESC,id DESC LIMIT {MAX_RANK}"""
    rows = db.execute(sql,(end-6*HOUR,end)).fetchall()
    comparable, positive, latest = rows[0][5:] if rows else (0,0,None)
    return [end,0,comparable,positive,latest,[list(r[:5]) for r in rows[:positive]]]


def valid(row):
    if (not integer(row[0],1,253402300799) or row[0]!=cutoff(row[0]) or not integer(row[1],0,0)):
        return False
    if len(row)==2:
        return True
    if len(row)!=6:
        return False
    end,_,count,positive,latest,items = row
    if (not integer(count,0) or not integer(positive,0,count)
            or not (integer(latest,end-6*HOUR,end) if count else latest is None)
            or not isinstance(items,list) or len(items)!=min(positive,MAX_RANK)):
        return False
    seen = set()
    previous = None
    for item in items:
        if not isinstance(item,list) or len(item)!=5:
            return False
        key,stamp,amount,start,baseline = item
        if (not integer(key,1,2**53-1) or key in seen or not integer(stamp,end-6*HOUR,latest)
                or not integer(start,max(1,stamp-30*HOUR),stamp-DAY)
                or not integer(amount,1) or not integer(baseline,0,amount-1)):
            return False
        order = (amount-baseline,key)
        if previous and order >= previous:
            return False
        previous = order
        seen.add(key)
    return True


def save(db, site, row, origin="local"):
    end,_,count,positive,latest,items = row
    if origin=="local":
        # Do not overwrite an authoritative subscribed or published day on a local refresh.
        changed = db.execute("""INSERT INTO rank_days VALUES(?,?,?,?,?,?)
            ON CONFLICT(site,cutoff) DO UPDATE SET comparable=excluded.comparable,
            positive=excluded.positive,latest=excluded.latest
            WHERE origin='local' AND excluded.comparable>=comparable""",
            (site,end,count,positive,latest,origin)).rowcount
        if not changed:
            return
    else:
        db.execute("INSERT OR REPLACE INTO rank_days VALUES(?,?,?,?,?,?)",(site,end,count,positive,latest,origin))
    db.execute("DELETE FROM rank_entries WHERE site=? AND cutoff=?",(site,end))
    db.executemany("INSERT INTO rank_entries VALUES(?,?,?,?,?,?,?,?)",
                   ((site,end,pos,*item) for pos,item in enumerate(items,1)))


def public_rows(db, site, now, *, preview, catalog):
    end = cutoff(now)
    # Only publish days calculated by this publisher. User filters, local-only
    # snapshots, manual cross-site links and subscribed rankings never enter the feed.
    for prior,count,positive,latest in db.execute("""SELECT cutoff,comparable,positive,latest
            FROM rank_days WHERE site=? AND origin='publisher' AND cutoff BETWEEN ? AND ? ORDER BY cutoff""",
            (site,end-92*DAY,end)):
        items = [list(r) for r in db.execute("""SELECT work,stamp,amount,start,baseline FROM rank_entries
            WHERE site=? AND cutoff=? ORDER BY position""",(site,prior))]
        yield [prior,0,count,positive,latest,items]
        if prior==end:
            return
    row = build(db,site,end,publishing=True,catalog=catalog)
    if not preview:
        save(db,site,row,"publisher")
        db.commit()
    yield row


def ensure(cross, site, end, refresh=False):
    """Prepare one local day. Close the read view before committing its small snapshot."""
    with cross.index.rank_gate:
        with cross.search_reader(cross.index.rank_gate,site=="ex") as db:
            existing = db.execute("SELECT origin,positive FROM collected.rank_days WHERE site=? AND cutoff=?",
                                  (site,end)).fetchone()
            if existing and (not refresh or existing[0]!="local"):
                return dict(date=date(end),origin=existing[0],positive=existing[1],saved=False)
            row = build(db,site,end)
        with cross.catalog.favorites.connection() as db:
            save(db,site,row)
            result = db.execute("SELECT origin,positive FROM rank_days WHERE site=? AND cutoff=?",
                                (site,end)).fetchone()
        return dict(date=date(end),origin=result[0],positive=result[1],saved=result[0]=="local")


def backfill(cross, payload, now):
    site,offset = payload.get("site"),payload.get("offset")
    if set(payload)!={"site","offset"} or site not in SITES or not integer(offset,0,364):
        raise ValueError("请选择有效的站点和补算范围。")
    return ensure(cross,site,cutoff(now)-offset*DAY,refresh=True)


def history(db,site,key,days,now):
    rows = db.execute("""SELECT cutoff,position FROM collected.rank_entries
                    WHERE site=? AND work=? AND cutoff BETWEEN ? AND ? ORDER BY cutoff""",
                    (site,key,now-days*DAY,now))
    return [dict(at=stamp,count=rank) for stamp,rank in rows]
