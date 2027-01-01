"""Local N collection plans. All network I/O still goes through NHCollector."""
import json

import collection_policy
from nh_api import integer, PAGE_SIZE

HOUR = 3600
DAY = 24 * HOUR
DEFAULTS = dict(tiered=False, quick=7, daily=45, weekly=90, batch=250, limit=200,
                budget=1600, recheck=60, samples=0, hot=1000)
# On a cold start let the widest list cover the smaller windows before individual lookups.
PERIODS = dict(incremental=HOUR, weekly=7*DAY, daily=DAY, quick=3*HOUR, focus=3*HOUR,
               dates=DAY, samples=DAY, history=6*HOUR, recheck=DAY)
TASKS = dict(incremental="incremental", weekly="recent", daily="recent", quick="recent",
             focus="smart", dates="dates", samples="smart", history="history", recheck="smart")
PRIORITIES = dict(incremental=0, weekly=2, daily=2, quick=1, focus=1, dates=3, samples=3, history=3, recheck=3)
LABELS = dict(incremental="发现新作", focus="重点与动态采样", dates="自动补日期",
              history="历史轮查", recheck="复查暂不可用", samples="每日收藏历史采样")
WINDOWS = ("weekly", "daily", "quick")


def options(raw):
    if not isinstance(raw, dict) or raw.keys() - DEFAULTS.keys():
        raise ValueError("请核对分层采集选项。")
    plan = {**DEFAULTS, **raw}
    if type(plan["tiered"]) is not bool:
        raise ValueError("请选择采集方案。")
    if (not all(integer(plan[k],1,3650) for k in WINDOWS)
            or not plan["quick"] <= plan["daily"] <= plan["weekly"]):
        raise ValueError("刷新天数须为 1～3650 的整数，短期范围不能大于长期范围。")
    if not integer(plan["batch"],1,1000):
        raise ValueError("历史轮查每批须为 1～1000 页。")
    if not integer(plan["limit"],1,2000) or not integer(plan["budget"],1,100000):
        raise ValueError("每轮重点采样须为 1～2000 部，每日采样预算须为 1～100000 次。")
    if not integer(plan["recheck"],0,1000):
        raise ValueError("每日复查须为 0～1000 部，0 表示关闭。")
    if not integer(plan["samples"],0,100000) or not integer(plan["hot"],1,1000000000):
        raise ValueError("每日历史采样须为 0～100000 部，热门门槛须为 1～10 亿。")
    return plan


def due(control):
    plan = control["plan"]
    last = control.get("tiered_last", {})
    return {k: last[k]+period if k in last else 0 for k,period in PERIODS.items()
            if k not in ("recheck","samples") or plan.get(k)}


def complete(control, job, now):
    lane = job["lane"]
    # Count from the start of the run so its duration does not shift each successive sample.
    last = dict(control.get("tiered_last", {}))
    start = job.get("lane_start", now)
    # A detail batch can last several minutes. Anchor its next pass at completion
    # so late items in this batch are not perpetually just short of three hours.
    last[lane] = start if lane!="focus" and 0 <= now-start < PERIODS[lane] else now
    if lane in WINDOWS:
        for other in WINDOWS:
            if control["plan"][other] <= job["days"] and now-start < PERIODS[other]:
                last[other] = max(last.get(other,0),start)
    return dict(control, tiered_last=last)


def estimate(plan, total, pages, interval, counts, tracked):
    per_day = {"incremental":48}
    for lane in WINDOWS:
        n = counts[lane]
        per_day[lane] = min(pages, n//PAGE_SIZE+1) * DAY/PERIODS[lane]
    per_day["history"] = min(plan["batch"],pages)*4
    per_day["focus"] = min(plan["limit"]*8+plan["samples"],plan["budget"])
    per_day["recheck"] = min(plan["recheck"],counts["unavailable"])
    per_day["dates"] = counts["dates"]
    per_day = {k:round(v,2) for k,v in per_day.items()}
    return dict(counts=counts, tracked=tracked, total=total, pages=pages, daily=per_day,
                seconds=round(sum(per_day.values())*interval), interval=interval,
                sweep_days=round(((pages+plan["batch"]-1)//plan["batch"])/4,2))


def preview(db, plan, control, total, interval, now):
    pages = control.get("list_pages") or (total+PAGE_SIZE-1)//PAGE_SIZE
    counts = {lane:db.execute("""SELECT count(*) FROM nh_details WHERE uploaded BETWEEN ? AND ?
                    AND status!='unavailable'""",(now-plan[lane]*DAY,now)).fetchone()[0] for lane in WINDOWS}
    counts["dates"] = db.execute("""SELECT count(*) FROM nh_details
                    WHERE uploaded IS NULL AND status='active'""").fetchone()[0]
    if control.get("date_budget"):
        counts["dates"] = min(counts["dates"],control["date_budget"])
    counts["unavailable"] = db.execute("""SELECT count(*) FROM nh_details
        WHERE status='unavailable' AND coalesce(updated_at,0)<=?""",(now-30*DAY,)).fetchone()[0]
    return estimate(plan,total,pages,interval,counts,len(tracking(db)))


def tracking(db):
    row = db.execute("SELECT value FROM nh_state WHERE key='tracking'").fetchone()
    return set(json.loads(row[0])) if row else set()


def selection(job, used):
    now = job["as_of"]
    if job["lane"] == "recheck":
        return ("""SELECT id FROM nh_details WHERE status='unavailable' AND coalesce(updated_at,0)<=?
                   ORDER BY coalesce(updated_at,0),id LIMIT ?""", (now-30*DAY,job["cap"]))
    limit = min(job["cap"], max(0,job["criteria"]["budget"]-used))
    if job["lane"]=="samples":
        sql,args = collection_policy.nh_candidates(job["criteria"],now)
        return sql+" LIMIT ?", (*args,limit)
    # Compare each current measurement to the closest older one at least 3 hours away.
    # Never turn an absent baseline into a zero. Fresh list measurements need no detail call.
    return ("""WITH tracked AS (
         SELECT value AS id FROM json_each((SELECT value FROM nh_state WHERE key='tracking'))),
      leaders AS (
         SELECT id FROM nh_details WHERE favorites IS NOT NULL AND status!='unavailable'
         ORDER BY favorites DESC,id DESC LIMIT 100),
      accelerating AS (
         SELECT d.id, (d.favorites-h.amount)*3600.0/(d.checked_at-h.stamp)
              -(h.amount-b.amount)*3600.0/(h.stamp-b.stamp) AS acceleration
         FROM nh_details d
         JOIN favorite_history h ON h.id=d.id AND h.stamp=(
           SELECT max(t.stamp) FROM favorite_history t WHERE t.id=d.id
           AND t.stamp BETWEEN d.checked_at-32400 AND d.checked_at-21600)
         JOIN favorite_history b ON b.id=d.id AND b.stamp=(
           SELECT max(t.stamp) FROM favorite_history t WHERE t.id=d.id
           AND t.stamp BETWEEN h.stamp-32400 AND h.stamp-21600)
         WHERE d.checked_at BETWEEN :now-86400 AND :fresh AND d.favorites>h.amount
           AND d.status!='unavailable' AND acceleration>0
         ORDER BY acceleration DESC,d.id DESC LIMIT 100),
      rising AS (
         SELECT d.id, (d.favorites-h.amount)*3600.0/(d.checked_at-h.stamp) AS speed
         FROM nh_details d JOIN favorite_history h ON h.id=d.id AND h.stamp=(
           SELECT max(b.stamp) FROM favorite_history b WHERE b.id=d.id
           AND b.stamp BETWEEN d.checked_at-172800 AND d.checked_at-10800)
         WHERE d.checked_at BETWEEN :recent AND :fresh AND d.favorites>h.amount
           AND d.status!='unavailable'),
      pool(id,tier,hours,speed) AS (
         SELECT id,0,3,0 FROM tracked UNION ALL SELECT id,1,3,0 FROM leaders
         UNION ALL SELECT id,1,3,acceleration FROM accelerating
         UNION ALL SELECT id,CASE WHEN speed>=10 THEN 1 WHEN speed>=2 THEN 2 ELSE 3 END,
            CASE WHEN speed>=10 THEN 3 WHEN speed>=2 THEN 6 ELSE 24 END,speed FROM rising)
      SELECT p.id FROM pool p JOIN works w ON w.id=p.id LEFT JOIN nh_details d ON d.id=p.id
       WHERE d.status IS NOT 'unavailable' AND coalesce(d.checked_at,0)<=:now-p.hours*3600
       GROUP BY p.id ORDER BY min(tier),coalesce(d.checked_at,0),max(speed) DESC,p.id DESC LIMIT :cap""",
        dict(now=now,recent=now-3*DAY,fresh=now-3*HOUR,cap=limit))


def needed(job, row):
    if job["lane"]=="recheck":
        return row["status"]=="unavailable" and (row["updated_at"] or 0)<=job["as_of"]-30*DAY
    gap = DAY if job["lane"]=="samples" else 3*HOUR
    return row["status"]!="unavailable" and (row["checked_at"] or 0)<=job["as_of"]-gap


def summary(db, collector, nid=None):
    tracked = tracking(db)
    plan = collector.control.get("plan",DEFAULTS)
    active = bool(plan["tiered"] and collector.scheduled and not collector.sample_timer)
    next_at = due(collector.control)["focus"] if active else None
    data = dict(active=active, next_at=next_at, total=len(tracked), limit=plan["limit"],
                remaining=max(0,plan["budget"]-collector._used()))
    if nid:
        return dict(data, tracked=nid in tracked)
    rows = db.execute("""SELECT w.id,coalesce(d.english,w.title,d.japanese,w.jp) AS title,
              d.favorites,d.checked_at,d.status FROM json_each(?) t JOIN works w ON w.id=t.value
              LEFT JOIN nh_details d ON d.id=w.id ORDER BY w.id DESC""",(json.dumps(sorted(tracked)),))
    return dict(data,items=[dict(r) for r in rows])
