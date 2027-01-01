"""Time-aligned comparisons. All gains use real (including zero) endpoints."""
from bisect import bisect_right
from datetime import datetime

from daily_rank import DAY, HOUR, ZONE


def tolerance(window):
    return 3*HOUR if window==6*HOUR else min(DAY,window//4)


def change(db, schema, key, end, window):
    if not key or not end:
        return None
    stamp,amount = end
    row = db.execute(f"""SELECT stamp,amount FROM {schema}.favorite_history
        WHERE id=? AND stamp BETWEEN ? AND ? ORDER BY stamp DESC LIMIT 1""",
        (key,stamp-window-tolerance(window),stamp-window)).fetchone()
    if not row:
        return None
    start,base = row
    gain = amount-base
    return dict(start=start,baseline=base,end=stamp,amount=amount,gain=gain,
                speed=gain*HOUR/(stamp-start),rate=gain*100/base if base else None)


def observed(db,schema,key,end):
    if key:
        return db.execute(f"""SELECT stamp,amount FROM {schema}.favorite_history WHERE id=? AND stamp<=?
                                ORDER BY stamp DESC LIMIT 1""",(key,end)).fetchone()


def summary(db, schema, key, now):
    last = observed(db,schema,key,now)
    if not last:
        return dict(latest=None,amount=None,day=None,week=None,rate=None,today=None,spark=[])
    stamp,amount = last
    day = change(db,schema,key,last,DAY) if now-stamp<=6*HOUR else None
    week = change(db,schema,key,last,7*DAY) if now-stamp<=DAY else None
    midnight = int(datetime.fromtimestamp(now,ZONE).replace(hour=0,minute=0,second=0,microsecond=0).timestamp())
    first = observed(db,schema,key,midnight) if stamp>=midnight else None
    today = amount-first[1] if first and midnight-first[0]<=3*HOUR and stamp>first[0] else None
    spark = [list(r) for r in db.execute(f"""SELECT max(stamp),amount FROM {schema}.favorite_history
        WHERE id=? AND stamp BETWEEN ? AND ? GROUP BY stamp/10800 ORDER BY 1""",(key,now-7*DAY,now))]
    return dict(latest=stamp,amount=amount,day=day["gain"] if day else None,
                week=week["gain"] if week else None,rate=day["rate"] if day else None,
                today=today,spark=spark)


def points(db, schema, key, posted, now, days):
    """Daily closes and milestones use the original timestamps, independent of display range."""
    rows = db.execute(f"SELECT stamp,amount FROM {schema}.favorite_history WHERE id=? AND stamp<=? ORDER BY stamp",
                      (key,now)).fetchall()
    if not rows:
        return dict(latest=None,amount=None,daily=[],peak=None,first={},thresholds={},speeds={})
    times = [r[0] for r in rows]
    thresholds, closes = {}, {}
    for stamp,amount in rows:
        closes[(stamp+8*HOUR)//DAY] = (stamp,amount)
        if posted and stamp>=posted:
            for target in (1000,5000,10000):
                if target not in thresholds and amount>=target:
                    thresholds[target] = dict(at=stamp,seconds=stamp-posted)
    first = {}
    if posted:
        for period in (1,7,30):
            target = posted+period*DAY
            i = bisect_right(times,target)-1
            if target<=now and i>=0 and target-times[i]<=tolerance(period*DAY):
                first[period] = dict(at=times[i],count=rows[i][1])
    daily = []
    for d,(stamp,amount) in closes.items():
        if d-1 not in closes:
            continue
        start,base = closes[d-1]
        if stamp-start>DAY+6*HOUR:
            continue
        gain = amount-base
        daily.append(dict(at=stamp,count=gain,start=start,hour=gain*HOUR/(stamp-start),day=gain*DAY/(stamp-start)))
    speeds = {}
    for period in (6,24,168,720):
        current = change(db,schema,key,rows[-1],period*HOUR)
        if not current:
            continue
        before = change(db,schema,key,(current["start"],current["baseline"]),period*HOUR)
        speeds[period] = dict(**current,previous=before["speed"] if before else None,
                              acceleration=current["speed"]-before["speed"] if before else None)
    return dict(latest=times[-1],amount=rows[-1][1],first=first,thresholds=thresholds,
                daily=[p for p in daily if p["at"]>=now-days*DAY],
                peak=max((p for p in daily if p["count"]>0),key=lambda p:p["count"],default=None),
                speeds=speeds)
