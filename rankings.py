"""Local favorite rankings, with filters applied before the global top-1000 cut."""
import time
import sqlite3
import threading

import daily_rank
import dual_search
import heat
from daily_rank import DAY, HOUR, MAX_RANK

ACTIVE = "g.removed=0 AND g.replaced=0 AND g.expunged=0"
ROLLING = ("live","surge","growth","revival","rate","both_growth")
BOARDS = ("popular","combined","new","recent","potential","daily", *ROLLING)


def value(query, name, default=""):
    return query.get(name,[default])[0]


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



def growth(site, days, now):
    return rolling(site,"growth",days,now,0)


def rolling(site, board, days, now, minimum, *, previous=False):
    schema, key = ("nh","nid") if site=="nh" else ("collected","gid")
    history = schema+".favorite_history"
    window = 6*HOUR if board in ("live","surge") else days*DAY
    tolerance = heat.tolerance(window)
    params = [now-tolerance,now]
    if previous:
        # Use a bounded time scan even if the current row has since changed.
        active = ("JOIN cx.native n ON n.id=r.id AND n.available=1 "
                  "JOIN nh.nh_details d ON d.id=r.id LEFT JOIN cx.links l ON l.nid=r.id"
                  if site=="nh" else
                  f"JOIN gallery g ON g.gid=r.id AND {ACTIVE} LEFT JOIN cx.links l ON l.gid=r.id")
        columns = ("l.gid,r.id AS nid,d.uploaded" if site=="nh" else "r.id AS gid,l.nid,g.posted")
        latest = f"""SELECT {columns} AS posted,r.stamp,r.amount FROM (
              SELECT id,max(stamp) AS stamp,amount FROM {history} WHERE stamp BETWEEN ? AND ? GROUP BY id
              ) r {active}"""
    else:
        latest = _single(site)+" AND stamp BETWEEN ? AND ?"
    if board=="revival":
        latest = "SELECT * FROM ("+latest+") WHERE posted>0 AND posted<?"
        params.append(now-90*DAY)
    sql = f"""WITH latest AS ({latest})
        SELECT a.*,a.stamp AS end,h.stamp AS start,h.amount AS baseline,
            a.amount-h.amount AS gain,(a.amount-h.amount)*3600.0/(a.stamp-h.stamp) AS speed
        FROM latest a JOIN {history} h ON h.id=a.{key}
        AND h.stamp=(SELECT max(b.stamp) FROM {history} b WHERE b.id=a.{key}
            AND b.stamp BETWEEN a.stamp-? AND a.stamp-?)"""
    params.extend((window+tolerance,window))
    if board=="surge":
        sql = f"""SELECT z.*,z.speed-z.prior_speed AS score FROM (
            SELECT q.*,b.stamp AS prior_start,b.amount AS prior_count,
            (q.baseline-b.amount)*3600.0/(q.start-b.stamp) AS prior_speed FROM ({sql}) q
            JOIN {history} b ON b.id=q.{key} AND b.stamp=(SELECT max(c.stamp) FROM {history} c
              WHERE c.id=q.{key} AND c.stamp BETWEEN q.start-? AND q.start-?)) z"""
        params.extend((window+tolerance,window))
    elif board=="rate":
        sql = "SELECT *,gain*100.0/baseline AS score FROM ("+sql+") WHERE baseline>=?"
        params.append(minimum)
    else:
        sql = "SELECT *,gain AS score FROM ("+sql+")"
    return sql, tuple(params)


def scored(site, board, now, days, hours, minimum, previous=False):
    if board=="combined":
        return _combined(),()
    if board=="both_growth":
        ex,x = rolling("ex","growth",days,now,0,previous=previous)
        nh,y = rolling("nh","growth",days,now,0,previous=previous)
        return f"""WITH e AS (SELECT *,100.0*cume_dist() OVER(ORDER BY gain) AS pct FROM ({ex}) WHERE gain>0),
                         n AS (SELECT *,100.0*cume_dist() OVER(ORDER BY gain) AS pct FROM ({nh}) WHERE gain>0)
               SELECT e.gid,n.nid,e.gain AS ex_gain,n.gain AS nh_gain,e.pct AS ex_pct,n.pct AS nh_pct,
                   min(e.pct,n.pct) AS score,min(e.stamp,n.stamp) AS stamp,e.posted
               FROM e JOIN n ON n.gid=e.gid AND n.nid=e.nid""",(*x,*y)
    if board in ROLLING:
        return rolling(site,board,days,now,minimum,previous=previous)
    if board=="daily":
        link = ("l.gid,s.work AS nid FROM collected.rank_entries s JOIN nh.works w ON w.id=s.work "
                "LEFT JOIN cx.links l ON l.nid=s.work" if site=="nh" else
                "s.work AS gid,l.nid FROM collected.rank_entries s JOIN gallery g ON g.gid=s.work "
                "LEFT JOIN cx.links l ON l.gid=s.work")
        return f"""SELECT s.position AS absolute,s.amount,s.stamp,s.start,s.baseline,
            s.amount-s.baseline AS score,{link} WHERE s.site=? AND s.cutoff=?""",(site,now)
    base = _single(site)
    if board=="potential":
        schema,key = ("nh","nid") if site=="nh" else ("collected","gid")
        window = hours*HOUR
        return f"""SELECT a.gid,a.nid,a.posted,h.amount AS score,h.stamp,h.amount
            FROM ({base} AND posted BETWEEN ? AND ?) a
            JOIN {schema}.favorite_history h ON h.id=a.{key} AND h.stamp=(
              SELECT min(t.stamp) FROM {schema}.favorite_history t WHERE t.id=a.{key}
              AND t.stamp BETWEEN a.posted+? AND min(?,a.posted+?))""", (
                  now-7*DAY,now-window,window,now,window+min(6*HOUR,window//4))
    if board=="new":
        return "SELECT *,amount AS score FROM ("+base+") WHERE posted BETWEEN ? AND ?",(now-days*DAY,now)
    return "SELECT *,amount AS score FROM ("+base+")",()


def number(query, key, default, low, high):
    raw = value(query,key) or str(default)
    if not raw.isascii() or not raw.isdigit() or len(raw)>12 or not low<=int(raw)<=high:
        raise ValueError("请核对页码、页数、发布时间和收藏门槛。")
    return int(raw)


def filters(cross, site, query, now):
    tags = list(query.get("tag",[]))
    for name,prefix in (("language","language:"),("author","artist:")):
        raw = value(query,name).strip().lower()
        if raw:
            tags.append(raw if ":" in raw else prefix+raw)
    catalog = cross.catalog
    selection = catalog.selection({"tag":tags,"use_blacklist":[value(query,"use_blacklist","1")]},
                                  allow_empty=True,native=True)
    where, params = dual_search._where(catalog,selection,{},"any",now)
    # Check both linked editions, including E namespace equivalents in the N blacklist.
    for tag in selection.tags:
        where += """ AND (EXISTS (SELECT 1 FROM gid_tid t WHERE t.gid=c.gid AND t.tid=?)
                     OR EXISTS (SELECT 1 FROM cx.postings p WHERE p.id=c.nid
                     AND p.term=(SELECT id FROM cx.terms WHERE name=?)))"""
        params.extend((catalog.tag_ids.get(tag),dual_search.native_name(tag)))
    low = number(query,"min_pages",0,0,100000000)
    high = number(query,"max_pages",100000000,1,100000000)
    if low>high:
        raise ValueError("最少页数不能大于最多页数。")
    within = number(query,"within",0,0,36500)
    category = value(query,"category").strip().lower()
    if len(category)>60:
        raise ValueError("分类名称过长。")
    if low or high!=100000000 or within or category:
        if site=="nh":
            where += """ AND EXISTS(SELECT 1 FROM nh.works w JOIN nh.nh_details d ON d.id=w.id
                JOIN cx.native n ON n.id=w.id WHERE w.id=c.nid"""
            pages,posted,kind = "w.pages","d.uploaded","n.category"
        else:
            where += " AND EXISTS(SELECT 1 FROM gallery g WHERE g.gid=c.gid"
            pages,posted,kind = "g.filecount","g.posted","g.category"
        if low or high!=100000000:
            where += f" AND {pages} BETWEEN ? AND ?"
            params.extend((low,high))
        if within:
            where += f" AND {posted} BETWEEN ? AND ?"
            params.extend((now-within*DAY,now))
        if category:
            where += f" AND lower({kind})=?"
            params.append(category)
        where += ")"
    return where,tuple(params)

def query_rows(db, spec, now, condition, *, previous=False):
    site,board,days,hours,minimum = spec
    raw,args = scored(site,board,now,days,hours,minimum,previous)
    where,values = condition
    source = f"SELECT * FROM ({raw}) c WHERE {where}"
    params = (*args,*values)
    order = "score DESC,"+("nid DESC" if site=="nh" else "gid DESC")
    if board=="recent":
        order = "stamp DESC,"+("nid DESC" if site=="nh" else "gid DESC")
    if board=="daily":
        order = "absolute"
    # Keep the expensive percentile and baseline queries single pass. Cumulative
    # and recent have ordered indexes and do not need a window over the whole catalog.
    if board in ("popular","recent","new"):
        records = db.execute(source+" ORDER BY "+order+" LIMIT ?",(*params,MAX_RANK if board!="recent" else 100)).fetchall()
        if board=="recent":
            return records,len(records),records[0]["stamp"] if records else None
        count,latest = db.execute("SELECT count(*),max(stamp) FROM ("+source+")",params).fetchone()
        return records,count,latest
    if board=="combined":
        source = """SELECT c.*,min(f.checked_at,d.checked_at) AS stamp FROM ("""+source+""") c
          JOIN collected.favorites f ON f.gid=c.gid JOIN nh.nh_details d ON d.id=c.nid"""
    # Sort all eligible rows before excluding non-positive gains, so "no growth"
    # and "no comparable readings" remain distinguishable.
    includes = "gain>0 AND score>0" if board=="surge" else "score>0" if board in ROLLING else "1"
    rows = db.execute(f"""SELECT *,count(*) OVER() AS participants,max(stamp) OVER() AS latest_at,
        ({includes}) AS eligible FROM ({source}) ORDER BY eligible DESC,{order} LIMIT ?""",
        (*params,MAX_RANK)).fetchall()
    if not rows:
        return [],0,None
    return [r for r in rows if r["eligible"]],rows[0]["participants"],rows[0]["latest_at"]


def _daily_date(cross, site, query, now):
    raw = value(query,"date")
    if not raw:
        with cross.index.rank_gate, cross.catalog.favorites.connection() as db:
            latest = db.execute("""SELECT max(cutoff) FROM rank_days
                WHERE site=? AND origin='subscription' AND cutoff<=?""",(site,now)).fetchone()[0]
            if latest:
                return latest
    return daily_rank.parse_date(raw,now)


def rank_key(row, site):
    return row["nid" if site=="nh" else "gid"]


def _previous(db, cross, spec, now, condition, rows):
    site,board,days,hours,minimum = spec
    if not rows or board=="recent":
        return {},None
    if board=="daily":
        end = now-DAY
        ranks = dict(db.execute("""SELECT work,position FROM collected.rank_entries
              WHERE site=? AND cutoff=?""",(site,end)))
        return ranks,end if ranks else None
    if board in ROLLING or board=="potential":
        before = now-(6*HOUR if board in ("live","surge","potential") else DAY)
        old,_,_ = query_rows(db,spec,before,condition,previous=True)
        return {rank_key(r,site):i for i,r in enumerate(old,1)},before if old else None
    # For lifetime/new rankings there is no historic full catalog. Only compare
    # two distinct observations of this same view, not an unrelated daily board.
    key = spec,condition
    old = cross.rank_views.get(key)
    if len(cross.rank_views)>=16 and key not in cross.rank_views:
        del cross.rank_views[next(iter(cross.rank_views))]
    new = {rank_key(r,site):i for i,r in enumerate(rows,1)}
    cross.rank_views[key] = (new,now)
    return old if old and old[1]<now else ({},None)


def ranking(cross, query, now=None, *, precompute=False):
    explicit_now = now
    now = int(time.time()) if now is None else now
    board = value(query,"board","popular")
    site = value(query,"site","ex")
    days = number(query,"days",7,1,30)
    hours = number(query,"hours",24,1,72)
    minimum = number(query,"minimum",1000,1,10**10)
    if board not in BOARDS or site not in ("ex","nh") or days not in (1,7,30) or hours not in (6,24,72):
        raise ValueError("请选择榜单、站点和统计周期。")
    if board in ("both_growth","combined"):
        site = "ex"
    if board=="daily":
        days = 1
    refresh = value(query,"refresh")=="1"
    top = number(query,"top",1000,1,MAX_RANK)
    limit = min(100,number(query,"limit",30,1,MAX_RANK))
    page = number(query,"page",1,1,MAX_RANK)
    native = site=="nh"
    spec = (site,board,days,hours,minimum)
    dates = []
    day_info = None
    if board=="daily":
        now = _daily_date(cross,site,query,now)
        daily_rank.ensure(cross,site,now,refresh)
        if not value(query,"date"):
            with cross.index.rank_gate, cross.catalog.favorites.connection() as db:
                local = db.execute("SELECT origin FROM rank_days WHERE site=? AND cutoff=?",(site,now)).fetchone()
            if local and local[0]=="local":
                daily_rank.ensure(cross,site,now-DAY)
    with cross.search_reader(cross.index.rank_gate,not native and board not in ("combined","both_growth")) as db:
        condition = filters(cross,site,query,now)
        key = (cross.version(),spec,condition,now if board=="daily" else explicit_now)
        cached = cross.rank_cache.get(key)
        if not refresh and cached and time.monotonic()-cached[0]<60:
            _,rows,now,count,latest,previous,comparison = cached
        else:
            rows,count,latest = query_rows(db,spec,now,condition)
            previous,comparison = _previous(db,cross,spec,now,condition,rows)
            if len(cross.rank_cache)>=16 and key not in cross.rank_cache:
                cross.rank_cache.pop(next(iter(cross.rank_cache),None),None)
            cross.rank_cache[key] = (time.monotonic(),rows,now,count,latest,previous,comparison)
        if precompute:
            return
        if board=="daily":
            row = db.execute("SELECT * FROM collected.rank_days WHERE site=? AND cutoff=?",(site,now)).fetchone()
            if row:
                day_info = dict(row)
                count,latest = row["comparable"],row["latest"]
            dates = [daily_rank.date(r[0]) for r in db.execute("""SELECT cutoff FROM collected.rank_days
                     WHERE site=? AND positive>0 ORDER BY cutoff DESC LIMIT 365""",(site,))]
        total = min(top,len(rows))
        pages = max(1,(total+limit-1)//limit)
        page = min(pages,page)
        offset = (page-1)*limit
        items = []
        for pos,row in enumerate(rows[offset:min(total,offset+limit)],offset+1):
            item = dual_search.card(db,row["gid"],row["nid"],prefer_n=native)
            position = row["absolute"] if board=="daily" else pos
            work = rank_key(row,site)
            prior = previous.get(work)
            rank = dict(row)
            rank.update(position=position,prior=prior,movement=prior-position if prior else None,
                        debut=bool(comparison and prior is None))
            rank["metrics"] = heat.summary(db,"nh" if native else "collected",work,now)
            if board=="daily":
                # Both displayed totals belong to the selected day, never today.
                for schema,ident,field in (("nh",row["nid"],"nh_favorites"),
                                           ("collected",row["gid"],"favorite_count")):
                    sample = heat.observed(db,schema,ident,now)
                    if schema==("nh" if native else "collected"):
                        sample = (row["stamp"],row["amount"])
                    item[field] = sample[1] if sample else None
                    if schema=="nh" and item.get("native"):
                        item["native"].update(favorites=item[field],checked_at=sample[0] if sample else None)
                    if (schema=="collected" and ident) or (schema=="nh" and not row["gid"]):
                        item["favorite_checked_at"] = sample[0] if sample else None
                # The rating ledger stores only the current rating count.
                for field in ("favorite_rating","favorite_rating_ratio","rating_count","rating_checked_at"):
                    item.pop(field,None)
                rank["metrics"].update(latest=row["stamp"],amount=row["amount"],day=row["score"],
                    rate=row["score"]*100/row["baseline"] if row["baseline"] else None)
            item["rank"] = rank
            items.append(item)
        return dict(board=board,site=site,days=days,hours=hours,minimum=minimum,now=now,items=items,
                    tolerance=heat.tolerance(6*HOUR if board in ("live","surge") else days*DAY),
                    accumulating=not count and board in (*ROLLING,"daily","potential"),
                    date=daily_rank.date(now) if day_info else "",dates=dates,settlement=day_info,
                    participants=count,latest=latest,comparison=comparison,top=top,limit=limit,
                    total=total,pages=pages,page=page,
                    tag_labels=dual_search.labels(cross.catalog,[t for i in items for t in i["tags"]]))


class BoardWorker:
    """A local daily close plus a short-lived warm cache on active N collectors."""
    def __init__(self,cross):
        self.cross = cross
        self.thread = None
        self.closed = False
        self.next_check = time.monotonic()+60
        self.settled = {}

    def tick(self, active):
        if self.closed or time.monotonic()<self.next_check or self.thread and self.thread.is_alive():
            return
        self.next_check = time.monotonic()+60
        end = daily_rank.cutoff(time.time())
        sites = ("ex","nh") if self.cross.state["ready"] else ("ex",)
        due = [site for site in sites if self.settled.get(site)!=end]
        warm = active and "nh" in sites and not self.cross.index.state["busy"]
        if not due and not warm:
            return
        def run():
            for site in due:
                if self.closed:
                    return
                try:
                    daily_rank.ensure(self.cross,site,end)
                    self.settled[site] = end
                except (ValueError,sqlite3.Error,OSError):
                    # Retry next minute. The page can also build or refresh the day interactively.
                    continue
            if warm:
                for board in ("live","surge"):
                    if self.closed:
                        return
                    try:
                        ranking(self.cross,dict(board=[board],site=["nh"]),precompute=True)
                    except (ValueError,sqlite3.Error,OSError):
                        return
        self.thread = threading.Thread(target=run,daemon=True,name="rankings")
        self.thread.start()

    def close(self):
        self.closed = True
        if self.thread:
            self.thread.join()
