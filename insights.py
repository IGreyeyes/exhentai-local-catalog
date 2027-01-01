"""Read-only match review, time series and rankings from observed favorites."""
import math
import time

import daily_rank
import heat
from rankings import ranking, growth as _growth
from match_review import matches
from observations import history

DAY = 86400
ACTIVE = "g.removed=0 AND g.replaced=0 AND g.expunged=0"


def value(query, key, default=""):
    return query.get(key, [default])[0]


def identifier(raw):
    if not raw.isascii() or not raw.isdigit() or not 0 < int(raw) <= 2**53-1:
        raise ValueError("请输入有效的作品编号。")
    return int(raw)


def page_info(query, total):
    limit = min(100,max(1,int(value(query,"limit","30"))))
    pages = max(1,math.ceil(total/limit))
    page = min(pages,max(1,int(value(query,"page","1"))))
    return dict(page=page,pages=pages,limit=limit,total=total)


def quality(cross):
    state = cross.status()
    with cross.catalog.connection() as db:
        count, stamp = db.execute("""SELECT count(*),max(f.checked_at)
            FROM collected.favorites f NOT INDEXED JOIN gallery g ON g.gid=f.gid""").fetchone()
    n = cross.index.status()
    return {**state,"ex_total":cross.catalog.info.get("gallery_count",0),"ex_known":count,
            "ex_updated":stamp,"nh_total":n.get("total",0),"nh_known":n.get("known",0),
            "nh_updated":n.get("checked_at")}


def _series(db, by_n, key, days, now):
    if by_n:
        row = db.execute("""SELECT l.gid,w.id,coalesce(nullif(d.english,''),w.title,d.japanese,w.jp),
                    g.posted,d.uploaded
                FROM nh.works w LEFT JOIN cx.links l ON l.nid=w.id LEFT JOIN gallery g ON g.gid=l.gid
                LEFT JOIN nh.nh_details d ON d.id=w.id WHERE w.id=?""",(key,)).fetchone()
    else:
        row = db.execute("""SELECT g.gid,l.nid,coalesce(g.title,g.title_jpn),g.posted,d.uploaded
                FROM gallery g LEFT JOIN cx.links l ON l.gid=g.gid
                LEFT JOIN nh.nh_details d ON d.id=l.nid WHERE g.gid=?""",(key,)).fetchone()
    if not row:
        raise ValueError(("N 站" if by_n else "E/EX")+f" 本地目录未找到编号 {key}，请核对后重试。")
    gid,nid,title,posted,uploaded = row
    data = dict(gid=gid,nid=nid,title=title,days=days,now=now,primary="nh" if by_n else "ex",
                ex=[],nh=[],metrics={},ranks={})
    for site,schema,item,published in (("ex","collected",gid,posted),("nh","nh",nid,uploaded)):
        if not item:
            continue
        data[site] = history(db,schema,item,days,now)
        data["metrics"][site] = heat.points(db,schema,item,published,now,days)
        data["ranks"][site] = daily_rank.history(db,site,item,days,now)
    return data


def trend(cross, query, now=None):
    now = int(time.time()) if now is None else now
    days = int(value(query,"days","30"))
    if days not in (1,7,30,90,365):
        raise ValueError("请选择有效的趋势周期。")
    by_n = bool(value(query,"nid"))
    key = identifier(value(query,"nid" if by_n else "gid"))
    choices = [(by_n,key)]
    if len(query.get("compare",[]))>4:
        raise ValueError("一次最多对比 5 部作品。")
    for other in query.get("compare",[]):
        source,_,num = other.partition(":")
        if source not in ("ex","nh"):
            raise ValueError("请选择对比作品的站点。")
        choices.append((source=="nh",identifier(num)))
    with cross.search_reader(cross.index.rank_gate,not any(n for n,_ in choices)) as db:
        results = [_series(db,n,i,days,now) for n,i in choices]
        if len({(w["gid"],w["nid"]) for w in results})!=len(results):
            raise ValueError("同一作品或已配对版本只需添加一次。")
        return dict(results[0],comparisons=results[1:])


def reading_quality(cross, now=None, site_filter="all"):
    """On-demand, same snapshot and baseline windows as the growth ranking."""
    now = int(time.time()) if now is None else now
    report = {"at":now, "nh_pending":False}
    if site_filter not in ("all","ex","nh"):
        raise ValueError("请选择要统计的站点。")
    for site in ("ex","nh"):
        if site_filter not in ("all",site):
            continue
        gate = cross.index.native_quality_gate if site=="nh" else cross.index.quality_gate
        with cross.search_reader(gate, True) as db:
            ready = cross.state["ready"]
            report["nh_pending"] = bool(not ready and cross.index.info.get("total"))
            if site=="nh" and not ready:
                continue
            if site == "ex":
                source = (("cx.editions g" if ready else "gallery g") + """
                    LEFT JOIN collected.favorites f ON f.gid=g.gid
                    LEFT JOIN collected.rating_counts rc ON rc.gid=g.gid""")
                condition = "1" if ready else ACTIVE
                amount, stamp, detail = "f.favorite_count", "f.checked_at", "rc.rating_count"
                issues = "collected.collection_failures"
            else:
                source = "cx.native n LEFT JOIN nh.nh_details d ON d.id=n.id"
                condition = "n.available=1"
                amount, stamp, detail = "d.favorites", "d.checked_at", "d.uploaded"
                issues = """(SELECT id FROM nh.nh_issues UNION SELECT id FROM nh.nh_details
                              WHERE status='unavailable')"""
            data = dict(db.execute(f"""SELECT count(*) AS total, count({amount}) AS known,
                count(*) FILTER(WHERE {amount}=0) AS zero, count(*) FILTER(WHERE {detail} IS NULL) AS gaps,
                count(*) FILTER(WHERE {amount} IS NOT NULL AND {stamp} BETWEEN ? AND ?) AS day,
                count(*) FILTER(WHERE {amount} IS NOT NULL AND {stamp} BETWEEN ? AND ?) AS week,
                count(*) FILTER(WHERE {amount} IS NOT NULL AND {stamp}>0 AND {stamp}<?) AS stale,
                max({stamp}) FILTER(WHERE {amount} IS NOT NULL) AS latest
                FROM {source} WHERE {condition}""",(now-DAY,now,now-7*DAY,now,now-30*DAY)).fetchone())
            data["missing"] = data["total"]-data["known"]
            data["issues"] = db.execute("SELECT count(*) FROM "+issues).fetchone()[0]
            data["growth"] = {}
            for days in (1,7,30):
                sql, params = _growth(site,days,now)
                data["growth"][str(days)] = dict(db.execute(
                    "SELECT count(*) AS comparable, count(*) FILTER(WHERE score>0) AS positive FROM ("+sql+")",
                    params).fetchone())
            report[site] = data
    return report
