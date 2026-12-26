"""Read-only match review, time series and rankings from observed favorites."""
import json
import math
import time

import dual_search
from edition_match import assess
from nh_catalog import normalize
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


def matches(cross, query):
    from app import like_literal
    kind = value(query,"kind","pending")
    q = value(query,"q").strip()
    if len(q)>200:
        raise ValueError("关键词最多 200 个字符。")
    filters = {
        "pending":"1", "rejected":"1",
        "auto":"l.mode='auto'", "manual":"m.nid>0", "blocked":"m.nid=0",
        "all":"1",
    }
    if kind not in filters:
        raise ValueError("请选择匹配类型。")
    args = []
    where = filters[kind]
    if q:
        if q.isascii() and q.isdigit():
            where += " AND g.gid=?"
            args.append(identifier(q))
        else:
            where += " AND (g.title LIKE ? ESCAPE '\\' OR g.title_jpn LIKE ? ESCAPE '\\')"
            args = ["%"+like_literal(q)+"%"]*2
    with cross.connection() as db:
        start = {"pending":"cx.pending","rejected":"(SELECT DISTINCT gid FROM cx.rejected)",
                 "manual":"cx.manual","blocked":"cx.manual",
                 "auto":"cx.links"}.get(kind)
        base = (f"{start} x JOIN gallery g ON g.gid=x.gid" if start else "gallery g")
        tail = f""" FROM {base}
          LEFT JOIN cx.pairs p ON p.gid=g.gid
          LEFT JOIN cx.manual m ON m.gid=g.gid
          LEFT JOIN cx.links l ON l.gid=g.gid WHERE {where}"""
        total = db.execute("SELECT count(*)"+tail,args).fetchone()[0]
        info = page_info(query,total)
        rows = db.execute("""SELECT g.gid,g.title,g.title_jpn,g.filecount,p.candidates,p.reason,
            l.nid,l.mode,m.nid AS override"""+tail+" ORDER BY g.gid DESC LIMIT ? OFFSET ?",
            (*args,info["limit"],(info["page"]-1)*info["limit"])).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            ids = json.loads(item.pop("candidates") or "[]")
            denied = {r[0] for r in db.execute("SELECT nid FROM cx.rejected WHERE gid=?",(item["gid"],))}
            ids = sorted(denied) if kind=="rejected" else [nid for nid in ids if nid not in denied]
            if kind!="rejected" and item["override"] and item["override"] not in ids:
                ids.insert(0,item["override"])
            item["tags"] = [t for t, in db.execute("""SELECT t.name FROM gid_tid gt JOIN tag t ON t.id=gt.tid
                WHERE gt.gid=? AND (t.name LIKE 'language:%' OR t.name LIKE 'artist:%' OR t.name LIKE 'group:%')""",
                (item["gid"],))]
            item["candidates"] = []
            for nid in ids:
                other = dual_search.native_info(db,nid)
                if not other:
                    if nid in denied:
                        item["candidates"].append(dict(id=nid,title="当前目录未收录",rejected=True,
                                                       confidence="待核对",evidence=[]))
                    continue
                native = db.execute("SELECT title,jp,pages,lang,artist,circle FROM nh.works WHERE id=?",
                                    (nid,)).fetchone()
                other.update(assess(normalize(item["title"]),normalize(item["title_jpn"]),item["filecount"],
                                    item["tags"],native,explain=True),rejected=nid in denied)
                item["candidates"].append(other)
            if kind=="rejected":
                item["reason"] = "已否决的候选"
            elif item["override"] is not None:
                item["reason"] = ("已设为仅搜索" if not item["override"] else
                                  "手动绑定" if item["nid"] else "手动编号未收录或有重复绑定")
            elif denied and not ids:
                item["reason"] = "候选已否决"
            elif item["reason"]=="自动匹配" and not item["nid"]:
                item["reason"] = "同一 N 站编号有其他关联，请核对版本"
            items.append(item)
    return dict(**info, items=items)


def trend(cross, query, now=None):
    now = int(time.time()) if now is None else now
    days = int(value(query,"days","30"))
    if days not in (1,7,30,90,365):
        raise ValueError("请选择有效的趋势周期。")
    by_n = bool(value(query,"nid"))
    key = identifier(value(query,"nid" if by_n else "gid"))
    ready = cross.state["ready"]
    with cross.connection(empty=not by_n) as db:
        if by_n:
            row = db.execute("""SELECT l.gid,w.id,coalesce(d.english,w.title,d.japanese,w.jp)
                FROM nh.works w LEFT JOIN cx.links l ON l.nid=w.id
                LEFT JOIN nh.nh_details d ON d.id=w.id WHERE w.id=?""",(key,)).fetchone()
        else:
            row = db.execute("""SELECT g.gid,l.nid,coalesce(g.title,g.title_jpn)
                FROM gallery g LEFT JOIN cx.links l ON l.gid=g.gid WHERE g.gid=?""",(key,)).fetchone()
        if not row:
            raise ValueError("本地目录未找到这个编号，请核对站点和编号。")
        gid, nid, title = row
        return dict(gid=gid, nid=nid, title=title, days=days, now=now,
                    ex=history(db,"collected",gid,days,now),
                    nh=history(db,"nh",nid,days,now) if ready else [])


def _single(site):
    if site == "nh":
        return """SELECT l.gid,d.id AS nid,d.favorites AS amount,d.checked_at AS stamp,d.uploaded AS posted
          FROM nh.nh_details d JOIN cx.native n ON n.id=d.id LEFT JOIN cx.links l ON l.nid=d.id
          WHERE n.available=1 AND d.favorites IS NOT NULL"""
    return f"""SELECT f.gid,l.nid,f.favorite_count AS amount,f.checked_at AS stamp,g.posted
        FROM collected.favorites f JOIN gallery g ON g.gid=f.gid LEFT JOIN cx.links l ON l.gid=f.gid
        WHERE {ACTIVE}"""


def _combined():
    # Cumulative ranks are computed among ALL active works with measurements
    # on each site, not just the intersection and never a single result page.
    return f"""WITH ex_counts AS (
          SELECT f.favorite_count AS amount,count(*) AS n FROM collected.favorites f
          JOIN gallery g ON g.gid=f.gid WHERE {ACTIVE} GROUP BY f.favorite_count),
        nh_counts AS (
          SELECT d.favorites AS amount,count(*) AS n FROM nh.nh_details d JOIN cx.native n ON n.id=d.id
          WHERE n.available=1 AND d.favorites IS NOT NULL GROUP BY d.favorites),
        ex_pct AS (SELECT amount,100.0*sum(n) OVER (ORDER BY amount)/sum(n) OVER () AS pct FROM ex_counts),
        nh_pct AS (SELECT amount,100.0*sum(n) OVER (ORDER BY amount)/sum(n) OVER () AS pct FROM nh_counts)
        SELECT l.gid,l.nid,(x.pct+y.pct)/2 AS score,x.pct AS ex_pct,y.pct AS nh_pct
          FROM cx.links l JOIN collected.favorites f ON f.gid=l.gid JOIN nh.nh_details d ON d.id=l.nid
          JOIN cx.native n ON n.id=l.nid JOIN ex_pct x ON x.amount=f.favorite_count
          JOIN nh_pct y ON y.amount=d.favorites WHERE n.available=1"""


def ranking(cross, query, now=None):
    explicit_now = now
    now = int(time.time()) if now is None else now
    board = value(query,"board","popular")
    site = value(query,"site","ex")
    days = int(value(query,"days","7"))
    if board not in ("popular","combined","growth","new","recent") or site not in ("ex","nh") or days not in (1,7,30):
        raise ValueError("请选择榜单、站点和统计周期。")
    native = site == "nh" and board != "combined"
    base = _single(site)
    params = ()
    order = "score DESC,gid DESC,nid DESC"
    window = days*DAY
    tolerance = min(DAY,window//4)
    with cross.connection(empty=not native and board!="combined") as db:
        if board == "combined":
            sql = _combined()
        elif board == "growth":
            table, col = ("nh","nid") if native else ("collected","gid")
            sql = f"""WITH latest AS ({base} AND stamp BETWEEN ? AND ?)
                SELECT a.gid,a.nid,a.amount-h.amount AS score,h.amount AS baseline,
                    h.stamp AS start,a.stamp AS end
                FROM latest a JOIN {table}.favorite_history h ON h.id=a.{col}
                AND h.stamp=(SELECT max(b.stamp) FROM {table}.favorite_history b
                    WHERE b.id=a.{col} AND b.stamp BETWEEN a.stamp-? AND a.stamp-?)"""
            params = (now-tolerance,now,window+tolerance,window)
        else:
            sql = "SELECT *,amount AS score FROM ("+base+")"
            if board == "new":
                sql += " WHERE posted BETWEEN ? AND ?"
                params = (now-window,now)
            if board == "recent":
                order = "stamp DESC,gid DESC,nid DESC"
        limit = min(100,max(1,int(value(query,"limit","30"))))
        # A bounded list keeps the percentile sort and daily growth calculation
        # single-pass. The order is global even when only the first 100 are shown.
        key = (cross.version(),board,site,days,explicit_now)
        cached = cross.rank_cache.get(key)
        if cached and value(query,"refresh")!="1" and time.monotonic()-cached[0]<60:
            rows = cached[1]
            snapshot = cached[2]
        else:
            rows = db.execute("SELECT * FROM ("+sql+") ORDER BY "+order+" LIMIT 100",params).fetchall()
            snapshot = now
            if len(cross.rank_cache)>=12 and key not in cross.rank_cache:
                del cross.rank_cache[next(iter(cross.rank_cache))]
            cross.rank_cache[key] = (time.monotonic(),rows,snapshot)
        rows = rows[:limit]
        items = []
        for r in rows:
            if board == "growth" and r["score"] <= 0:
                continue
            item = dual_search.card(db,r["gid"],r["nid"],prefer_n=native)
            item["rank"] = {**dict(r),"position":len(items)+1}
            items.append(item)
        return dict(board=board, site=site, days=days, now=snapshot, items=items, tolerance=tolerance,
                    accumulating=board=="growth" and not rows, limit=limit,
                    tag_labels=dual_search.labels(cross.catalog,[t for i in items for t in i["tags"]]))
