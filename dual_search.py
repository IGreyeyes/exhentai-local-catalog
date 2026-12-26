"""Cross-catalog browsing, sharing the same cards and reading controls as E/EX."""
import json
import math
import re
import time

from client_version import APP_VERSION
from favorites import READING_STATES
from nh_catalog import normalize


SITES = {"ex", "nh", "all", "both", "ex_only", "nh_only"}
SORT = {
    "newest": "posted DESC", "oldest": "posted ASC NULLS LAST",
    "rating": "CAST(g.rating AS REAL) DESC", "pages": "pages DESC",
    "favorites": "f.favorite_count DESC", "favorites_asc": "f.favorite_count ASC NULLS LAST",
    "favorites_per_rating": "ratio DESC", "nh_favorites": "d.favorites DESC",
    "nh_favorites_asc": "d.favorites ASC NULLS LAST",
    "ex_posted": "g.posted DESC", "nh_posted": "d.uploaded DESC",
}
RANGES = ("ex_min", "ex_max", "nh_min", "nh_max")


def minimum_rating(query):
    try:
        value = float(query.get("min_rating", [""])[0] or 0)
    except ValueError:
        raise ValueError("最低评分请填写 0 到 5 之间的数字。") from None
    if not 0 <= value <= 5:
        raise ValueError("最低评分须在 0 到 5 之间。")
    return value


def changes_scope(query):
    return (query.get("site", ["ex"])[0] != "ex" or query.get("matching", ["any"])[0] != "any"
            or any(k in query for k in RANGES) or query.get("complete",["0"])[0]!="0"
            or "site" in query and not ("tag" in query or "title" in query or minimum_rating(query)))


def uses_cross(query):
    return changes_scope(query) or query.get("sort", [""])[0] in (
        "favorites_asc", "nh_favorites", "nh_favorites_asc", "ex_posted", "nh_posted")


def labels(catalog, tags):
    result = catalog.translations.labels(tags)
    names = catalog.translations.names
    for tag, value in result.items():
        if tag.startswith("tag:"):
            candidates = {names[p + tag[3:]] for p in ("female","male","mixed","other","misc")
                          if p + tag[3:] in names}
            if not value["translated"] and len(candidates) == 1:
                value.update(translated=True, name=next(iter(candidates)))
            value["namespace_name"] = "N 站标签"
        elif tag.startswith("category:"):
            value["namespace_name"] = "作品类型"
    return result


def suggest(cross, query, hidden, site):
    catalog = cross.catalog
    base = catalog.suggest(query, hidden) if site != "nh" else {"items": []}
    if not query or not cross.state["ready"]:
        return base
    term = normalize(query)[:200]
    extra = [k for k in catalog.translations.matches(term, hidden_namespaces=hidden) if k in cross.tags]
    with cross.connection() as db:
        for pattern in (term+"%", "%:"+term+"%"):
            extra.extend(name for name, in db.execute("""SELECT name FROM cx.terms
                WHERE name LIKE ? ORDER BY name LIMIT 30""", (pattern,))
                         if name.split(":")[0] not in hidden)
    if not term.isascii():
        for tag, value in catalog.translations.names.items():
            if term in value.casefold():
                native = "tag:" + tag.partition(":")[2]
                for name in (tag, native):
                    if name in cross.tags and name.split(":")[0] not in hidden:
                        extra.append(name)
            if len(extra) >= 24:
                break
    items = list(dict.fromkeys(base["items"][:8]+extra+base["items"]))[:12]
    return {"items": items, "labels": labels(catalog, items)}


def _native_terms(names):
    # N has a generic tag namespace. For an E blacklist, also block the same
    # unqualified native tag, without guessing its gender for positive filters.
    return {name for name in names} | {"tag:"+name.split(":",1)[1] for name in names
            if name.startswith(("female:","male:","mixed:","other:","misc:"))}


def native_name(tag):
    # The two common E shortcuts (full color, anthology) are neutral tags.
    # N does not encode an E gender namespace, so never infer one here.
    if tag.startswith(("other:","misc:")):
        return "tag:"+tag.split(":",1)[1]
    return tag


def _e_filter(catalog, db, s):
    valid = tuple(tag for tag in s.tags if tag in catalog.tag_ids)
    if s.tags and (not valid or s.tag_mode == "and" and len(valid) != len(s.tags)):
        return "0", ()
    return catalog.build_filter(db, valid, s.title, s.include_inactive, s.categories,
                                (), s.tag_mode)


def _n_filter(s):
    from app import like_literal
    clauses, params = [], []
    if not s.include_inactive:
        clauses.append("n.available=1")
    if s.title:
        clauses.append("(w.title LIKE ? ESCAPE '\\' OR w.jp LIKE ? ESCAPE '\\')")
        params.extend(["%"+like_literal(normalize(s.title))+"%"]*2)
    if s.categories:
        clauses.append("n.category IN (SELECT value FROM json_each(?))")
        params.append(json.dumps([normalize(c) for c in s.categories]))
    if s.tags:
        part = "w.id IN (SELECT id FROM cx.postings WHERE term IN (SELECT id FROM cx.terms WHERE name=?))"
        clauses.append("("+(" OR " if s.tag_mode == "or" else " AND ").join([part]*len(s.tags))+")")
        params.extend(native_name(tag) for tag in s.tags)
    return " AND ".join(clauses) or "1", tuple(params)


def _candidates(catalog, db, s, site):
    queries, args = [], []
    # Search each site's own title and taxonomy. A matched pair may qualify
    # through either version. With no text/tag filter, avoid a global DISTINCT.
    filtered = bool(s.tags or s.title or s.categories)
    if site not in ("nh", "nh_only"):
        where, values = _e_filter(catalog, db, s)
        join = "JOIN" if site == "both" else "LEFT JOIN"
        if site == "ex_only":
            where += " AND l.nid IS NULL"
        queries.append(f"""SELECT g.gid,l.nid,l.mode FROM gallery g {join} cx.links l ON l.gid=g.gid
            WHERE {where}""")
        args.extend(values)
    if site in ("nh","nh_only","all") or site == "both" and filtered:
        where, values = _n_filter(s)
        if site == "nh_only" or site == "all" and not filtered:
            where += " AND l.gid IS NULL"
        join = "JOIN" if site == "both" else "LEFT JOIN"
        queries.append(f"""SELECT l.gid,w.id,l.mode FROM nh.works w JOIN cx.native n ON n.id=w.id
            {join} cx.links l ON l.nid=w.id WHERE {where}""")
        args.extend(values)
    return (" UNION " if filtered else " UNION ALL ").join(queries), args


def _where(catalog, s, query, mode):
    clauses, params = [], []
    if s.minimum_rating:
        clauses.append("CAST(g.rating AS REAL)>=?")
        params.append(s.minimum_rating)
    if mode in ("manual","auto"):
        clauses.append("c.mode=?")
        params.append(mode)
    elif mode == "pending":
        clauses.append("""c.mode IS NULL AND (c.gid IN (SELECT gid FROM cx.pending)
            OR c.nid IN (SELECT j.value FROM cx.pending p, json_each(p.candidates) j
                WHERE NOT EXISTS(SELECT 1 FROM cx.rejected r WHERE r.gid=p.gid AND r.nid=j.value)))""")
    elif mode != "any":
        raise ValueError("请选择有效的匹配状态。")
    if s.excluded_tags:
        e_ids = [catalog.tag_ids[tag] for tag in s.excluded_tags if tag in catalog.tag_ids]
        if e_ids:
            clauses.append("""NOT EXISTS (SELECT 1 FROM gid_tid WHERE gid=c.gid AND +tid IN
                (SELECT value FROM json_each(?)))""")
            params.append(json.dumps(e_ids))
        clauses.append("""NOT EXISTS(SELECT 1 FROM json_each((SELECT terms FROM cx.native WHERE id=c.nid))
            WHERE value IN (SELECT id FROM cx.terms WHERE name IN (SELECT value FROM json_each(?))))""")
        params.append(json.dumps(sorted(_native_terms(s.excluded_tags)), ensure_ascii=False))
    for group, column in (("ex","f.favorite_count"), ("nh","d.favorites")):
        bounds = []
        for suffix, operator in (("_min",">="),("_max","<=")):
            value = query.get(group+suffix, [""])[0]
            if value != "":
                if not re.fullmatch(r"[0-9]{1,18}", value):
                    raise ValueError("收藏数范围请填写非负整数。")
                clauses.append(column+operator+"?")
                params.append(int(value))
                bounds.append(int(value))
        if len(bounds)==2 and bounds[1] < bounds[0]:
            raise ValueError("收藏数上限不能小于下限。")
    return " AND ".join(clauses) or "1", params


def _tag_hits(catalog,db,s,site):
    """Union both qualifying catalogs using only signed work keys."""
    db.execute("CREATE TEMP TABLE hits(work INTEGER PRIMARY KEY)")
    if not s.tags:
        db.execute("INSERT INTO hits SELECT gid FROM cx.editions")
        db.execute("""INSERT INTO hits SELECT -id FROM cx.native WHERE available=1
            AND id NOT IN (SELECT nid FROM cx.links)""")
    else:
        ids = [catalog.tag_ids[t] for t in s.tags if t in catalog.tag_ids] if site=="all" else []
        if ids and (len(ids)==len(s.tags) or s.tag_mode=="or"):
            if s.tag_mode=="and" and len(ids)>1:
                ids.sort(key=lambda tid:db.execute("SELECT count(*) FROM gid_tid WHERE tid=?",(tid,)).fetchone()[0])
            sql, values = _postings("gid_tid","tid","gid",ids,s.tag_mode)
            db.execute(f"""INSERT OR IGNORE INTO hits SELECT p.gid FROM gid_tid p
                CROSS JOIN cx.editions e ON e.gid=p.gid WHERE {sql}""",values)
        names = set(map(native_name,s.tags))
        terms = [r[0] for r in db.execute("SELECT id FROM cx.terms WHERE name IN (SELECT value FROM json_each(?))",
                                         (json.dumps(sorted(names)),))]
        if terms and (len(terms)==len(names) or s.tag_mode=="or"):
            sql, values = _postings("cx.postings","term","id",terms,s.tag_mode)
            if site=="nh_only":
                sql += " AND l.gid IS NULL"
            db.execute(f"""INSERT OR IGNORE INTO hits SELECT coalesce(l.gid,-p.id) FROM cx.postings p
                CROSS JOIN cx.native n ON n.id=p.id LEFT JOIN cx.links l ON l.nid=p.id
                WHERE n.available=1 AND {sql}""",values)
    if s.excluded_tags:
        # Subtract the union of both sites' exclusions after merging matches.
        ids = [catalog.tag_ids[t] for t in s.excluded_tags if t in catalog.tag_ids]
        if ids:
            db.execute("""DELETE FROM hits WHERE work IN (SELECT gid FROM gid_tid
                WHERE tid IN (SELECT value FROM json_each(?)))""", (json.dumps(ids),))
        names = sorted(_native_terms(s.excluded_tags))
        db.execute("""DELETE FROM hits WHERE work IN (SELECT coalesce(l.gid,-p.id)
            FROM cx.postings p LEFT JOIN cx.links l ON l.nid=p.id
            WHERE p.term IN (SELECT id FROM cx.terms WHERE name IN (SELECT value FROM json_each(?))))""",
            (json.dumps(names,ensure_ascii=False),))


def _postings(table,term,key,ids,mode):
    if mode=="or":
        return "p."+term+" IN ("+",".join("?" for _ in ids)+")",ids
    probe = f" AND EXISTS (SELECT 1 FROM {table} t WHERE t.{term}=? AND t.{key}=p.{key})"
    return f"p.{term}=?"+probe*(len(ids)-1),ids


def _hit_keys():
    return """SELECT CASE WHEN h.work>0 THEN h.work END,
        CASE WHEN h.work<0 THEN -h.work ELSE l.nid END,l.mode
        FROM hits h LEFT JOIN cx.links l ON l.gid=h.work"""


def _unknown_counts(db, sort, tagged, offset, size):
    # Null counts form a separate, deterministic tail: E keys descending,
    # followed by native-only keys descending. Avoid a deep global OFFSET sort.
    by_n = sort.startswith("nh_")
    source = "hits h" if tagged else "cx.editions h"
    key = "h.work" if tagged else "h.gid"
    missing = ("NOT EXISTS (SELECT 1 FROM nh.nh_details d WHERE d.id=l.nid AND d.favorites IS NOT NULL)"
               if by_n else f"NOT EXISTS (SELECT 1 FROM collected.favorites f WHERE f.gid={key})")
    e_sql = f"""SELECT {key} AS gid,l.nid AS nid FROM {source}
        LEFT JOIN cx.links l ON l.gid={key} WHERE {key}>0 AND {missing}"""
    if tagged:
        n_sql = "SELECT NULL AS gid,-h.work AS nid FROM hits h WHERE h.work<0"
        nid = "-h.work"
    else:
        n_sql = """SELECT NULL AS gid,n.id AS nid FROM cx.native n WHERE n.available=1
            AND n.id NOT IN (SELECT nid FROM cx.links)"""
        nid = "n.id"
    if by_n:
        n_sql += f" AND NOT EXISTS(SELECT 1 FROM nh.nh_details d WHERE d.id={nid} AND d.favorites IS NOT NULL)"
    # An explicit compound ORDER BY would force SQLite to sort both branches.
    rows = db.execute(e_sql+f" ORDER BY {key} DESC LIMIT ? OFFSET ?",(size,offset)).fetchall()
    if len(rows)<size:
        passed = db.execute("SELECT count(*) FROM ("+e_sql+")").fetchone()[0] if offset and not rows else offset
        order = "h.work ASC" if tagged else "n.id DESC"
        rows.extend(db.execute(n_sql+" ORDER BY "+order+" LIMIT ? OFFSET ?",(size-len(rows),max(0,offset-passed))))
    return rows


def _all_coverage(db, tagged, now):
    from app import FAVORITE_RATING_RATIO
    if tagged:
        total = db.execute("SELECT count(*) FROM hits").fetchone()[0]
        e_join = "JOIN hits h ON h.work=f.gid"
        n_join = "LEFT JOIN cx.links l ON l.nid=d.id JOIN hits h ON h.work=coalesce(l.gid,-d.id)"
    else:
        total = db.execute("""SELECT (SELECT count(*) FROM cx.editions) +
            (SELECT count(*) FROM cx.native WHERE available=1 AND id NOT IN (SELECT nid FROM cx.links))""").fetchone()[0]
        e_join = "JOIN cx.editions e ON e.gid=f.gid"
        n_join = """JOIN cx.native n ON n.id=d.id AND
                  (n.available=1 OR EXISTS (SELECT 1 FROM cx.links l WHERE l.nid=d.id))"""
    known, fresh, ratios = db.execute(f"""SELECT count(*),count(*) FILTER(WHERE f.checked_at>=?),
        count({FAVORITE_RATING_RATIO}) FROM collected.favorites f NOT INDEXED {e_join}
        LEFT JOIN collected.rating_counts rc ON rc.gid=f.gid""", (now-7*86400,)).fetchone()
    nh_known = db.execute(f"""SELECT count(*) FROM nh.nh_details d NOT INDEXED {n_join}
        WHERE d.favorites IS NOT NULL""").fetchone()[0]
    return total, known, nh_known, fresh, ratios


def _ordered_counts(db,sort,tagged,offset,size,where,params):
    # Scan the site-specific count index. SQLite only sorts a single group of
    # equal counts at a time, preserving the global gid/nid tie breakers.
    if sort.startswith("nh_"):
        join = ("CROSS JOIN hits h ON h.work=coalesce(l.gid,-d.id)" if tagged else
                "CROSS JOIN cx.native n ON n.id=d.id AND (n.available=1 OR l.gid IS NOT NULL)")
        sql = f"""SELECT l.gid,d.id FROM nh.nh_details d INDEXED BY nh_favorites
            LEFT JOIN cx.links l ON l.nid=d.id {join} WHERE d.favorites IS NOT NULL AND {where}
            ORDER BY {SORT[sort]}, l.gid DESC,d.id DESC"""
    else:
        join = "hits h ON h.work=f.gid" if tagged else "cx.editions e ON e.gid=f.gid"
        sql = f"""SELECT f.gid,l.nid FROM collected.favorites f INDEXED BY favorites_count_gid
            CROSS JOIN {join} LEFT JOIN cx.links l ON l.gid=f.gid WHERE {where}
            ORDER BY {SORT[sort]}, f.gid DESC"""
    return db.execute(sql+" LIMIT ? OFFSET ?", (*params,size,offset)).fetchall()


def _complete(db, catalog, site):
    """Check available metadata, never initiate cover downloads while searching."""
    from covers import normalize_cover_url, CoverUnavailable
    def valid(url):
        try:
            return bool(normalize_cover_url(url))
        except (CoverUnavailable, ValueError):
            return False
    db.create_function("has_thumb",1,valid,deterministic=True)
    ex = ("f.favorite_count IS NOT NULL AND g.posted>0 AND has_thumb(g.thumb)"
          if catalog.has_thumb else "0")
    nh = """d.favorites IS NOT NULL AND d.uploaded>0 AND EXISTS
        (SELECT 1 FROM nh.nh_covers t WHERE t.id=c.nid AND length(t.path)>0)"""
    if site in ("ex","ex_only"):
        return ex
    if site in ("nh","nh_only"):
        return nh
    return f"(c.gid IS NULL OR ({ex})) AND (c.nid IS NULL OR ({nh}))"


def _page_query(cross, db, s, site, mode, sort, query, page, limit, count_only):
    from app import FAVORITE_RATING_RATIO
    from dataclasses import replace
    start = time.monotonic()
    now = int(time.time())
    catalog = cross.catalog
    native = site in ("nh","nh_only")
    complete = query.get("complete",["0"])[0]
    if complete not in ("0","1"):
        raise ValueError("资料完整筛选值无效。")
    key = (cross.version(),site,mode,sort,limit,s,tuple(query.get(k,[""])[0] for k in RANGES),complete)
    cache = cross.search_cache.get(key)
    if cache and start-cache[1] < 90:
        _,snapshot,coverage,window = cache
        total = coverage[0]
        if count_only:
            return {"total":total}
        page = min(page,max(1,math.ceil(total/limit)))
        if page in window:
            cross.last_page = cache
            return coverage, page, window[page]
    else:
        snapshot,coverage,window = start,None,{}
    plain = not s.title and not s.include_inactive and not s.categories
    materialize = plain and bool((site=="all" and (s.tags or s.excluded_tags)) or (native and s.tags))
    where, params = _where(catalog,replace(s,excluded_tags=()) if materialize else s,query,mode)
    if complete=="1":
        where += " AND " + _complete(db,catalog,site)
    by_count = sort in ("favorites","favorites_asc","nh_favorites","nh_favorites_asc")
    indexed = plain and (site=="all" or materialize)
    fast = indexed and where=="1"
    # A count range on the sorted site also excludes all unknown counts.
    other = ("ex_min","ex_max") if sort.startswith("nh_") else ("nh_min","nh_max")
    bounded = (indexed and mode=="any" and not s.minimum_rating and complete=="0"
               and bool(params) and not any(query.get(k,[""])[0] for k in other))
    if materialize:
        _tag_hits(catalog,db,s,site)
        candidates,values = _hit_keys(),()
    else:
        candidates,values = _candidates(catalog,db,s,site)
    args = (*values,*params)
    sql = f"WITH candidates(gid,nid,mode) AS ({candidates}) "
    needs_e = s.minimum_rating or complete=="1" or sort in ("newest","oldest","rating","pages","ex_posted")
    gallery = "LEFT JOIN gallery g ON g.gid=c.gid" if needs_e else ""
    tail = f""" FROM candidates c {gallery}
          LEFT JOIN collected.favorites f ON f.gid=c.gid
          LEFT JOIN collected.rating_counts rc ON rc.gid=c.gid
          LEFT JOIN nh.nh_details d ON d.id=c.nid WHERE {where}"""
    if count_only:
        if fast and materialize:
            return {"total":db.execute("SELECT count(*) FROM hits").fetchone()[0]}
        return {"total":db.execute(sql+"SELECT count(*)"+tail,args).fetchone()[0]}
    if coverage is None:
        if fast and (not materialize or db.execute("SELECT count(*) FROM hits").fetchone()[0]>50000):
            coverage = _all_coverage(db,materialize,now)
        else:
            coverage = tuple(db.execute(sql+f"""SELECT count(*),count(f.favorite_count),
                count(d.favorites),count(*) FILTER(WHERE f.checked_at>=?),count({FAVORITE_RATING_RATIO})"""+tail,
                (*values,now-7*86400,*params)).fetchone())
    total, known, nk, _, _ = coverage
    pages = max(1,math.ceil(total/limit))
    page = min(page,pages)
    first,last = max(1,page-4),min(pages,page+6)
    offset, size = (first-1)*limit, (last-first+1)*limit
    if (fast or bounded) and by_count and (not materialize or total>5000):
        ranked = nk if sort.startswith("nh_") else known
        take = max(0,min(ranked-offset,size))
        rows = _ordered_counts(db,sort,materialize,offset,take,where,params) if take else []
        if len(rows)<size and offset+len(rows)<total:
            rows.extend(_unknown_counts(db,sort,materialize,max(0,offset-ranked),size-len(rows)))
    elif fast and materialize and not native and sort in ("newest","oldest"):
        # Only look up the native upload date when E has no publication date.
        rows = db.execute(f"""SELECT g.gid,CASE WHEN h.work<0 THEN -h.work END AS nid,
                coalesce(g.posted,(SELECT uploaded FROM nh.nh_details WHERE id=
                    CASE WHEN h.work<0 THEN -h.work ELSE (SELECT nid FROM cx.links WHERE gid=h.work) END)) AS posted
            FROM hits h LEFT JOIN gallery g ON g.gid=h.work ORDER BY {SORT[sort]},g.gid DESC,nid DESC
            LIMIT ? OFFSET ?""",(size,offset)).fetchall()
    else:
        posted = "d.uploaded" if native or not needs_e else "coalesce(g.posted,d.uploaded)"
        page_count = "NULL"
        if sort == "pages":
            n_pages = "(SELECT pages FROM nh.works WHERE id=c.nid)"
            page_count = n_pages if native else f"coalesce(g.filecount,{n_pages})"
        rows = db.execute(sql+f"""SELECT c.gid,c.nid,{posted} AS posted,{page_count} AS pages,
            {FAVORITE_RATING_RATIO} AS ratio"""+tail+
            f" ORDER BY {SORT[sort]},c.gid DESC,c.nid DESC LIMIT ? OFFSET ?", (*args,size,offset)).fetchall()
    ids = [(r[0],r[1]) for r in rows]
    for p in range(first,last+1):
        window[p] = ids[(p-first)*limit:(p-first+1)*limit]
    window = {p:w for p,w in window.items() if abs(p-page)<=12}
    if len(cross.search_cache)>=6 and key not in cross.search_cache:
        del cross.search_cache[next(iter(cross.search_cache))]
    cross.last_page = cross.search_cache[key] = (key,snapshot,coverage,window)
    return coverage, page, window[page]


def search(cross, query, *, count_only=False):
    start = time.monotonic()
    catalog = cross.catalog
    site = query.get("site",["ex"])[0]
    mode = query.get("matching",["any"])[0]
    sort = query.get("sort",["newest"])[0]
    if site not in SITES or sort not in SORT:
        raise ValueError("请选择有效的来源和排序方式。")
    s = catalog.selection(query, allow_empty=True, native=True)
    limit = min(100,max(1,int(query.get("limit",["40"])[0])))
    page = max(1,int(query.get("page",["1"])[0]))
    native = site in ("nh","nh_only")
    allow_empty = site == "ex" and mode == "any" and not sort.startswith("nh_") and not any(
        k in query for k in ("nh_min", "nh_max"))
    with cross.connection(empty=allow_empty, temp=True) as db:
        result = _page_query(cross, db, s, site, mode, sort, query, page, limit, count_only)
        if count_only:
            return result
        coverage, page, ids = result
        total, known, nk, fresh, ratios = coverage
        pages = max(1,math.ceil(total/limit))
        items = [card(db,gid,nid,prefer_n=native) for gid,nid in ids]
    details = catalog._filter_info(s,query,items)
    details["tag_labels"] = labels(catalog,details["tag_labels"])
    return dict(items=items, total=total, pages=pages, page=page, limit=limit, site=site, sort=sort,
                tags=list(s.tags), categories=list(s.categories), blacklist_tags=list(s.blacklist_tags),
                use_blacklist=s.use_blacklist, tag_mode=s.tag_mode, include_inactive=s.include_inactive,
                elapsed_ms=round((time.monotonic()-start)*1000), has_favorites=True,
                collector_identity=catalog.favorites.collector_identity(),
                favorite_coverage=dict(known=known,nh_known=nk,total=total,fresh=fresh,fresh_days=7,
                                       complete=known==total and total>0),
                favorite_rating_ratio_coverage=dict(known=ratios,total=total), **details)


def native_info(db, nid):
    row = db.execute("""SELECT w.id,coalesce(nullif(d.english,''),w.title) AS title,
        coalesce(nullif(d.japanese,''),w.jp) AS jp,w.pages,w.artist,w.circle,w.lang,
        d.uploaded,d.favorites,d.checked_at,d.status,n.category,c.path IS NOT NULL AS has_cover
        FROM nh.works w LEFT JOIN nh.nh_details d ON d.id=w.id
        LEFT JOIN cx.native n ON n.id=w.id LEFT JOIN nh.nh_covers c ON c.id=w.id WHERE w.id=?""",
        (nid,)).fetchone()
    if not row:
        return None
    return {**dict(row), "tags":[r[0] for r in db.execute("""SELECT t.name FROM json_each((SELECT terms FROM cx.native WHERE id=?)) p
        JOIN cx.terms t ON t.id=p.value ORDER BY t.name""", (nid,))]}


def enrich(db, item, *, nid=None, prefer_n=False):
    gid = item["gid"]
    link = db.execute("""SELECT l.nid,l.mode,m.nid,p.reason,p.candidates,p.nid FROM (SELECT ? gid) g
            LEFT JOIN cx.links l USING(gid) LEFT JOIN cx.manual m USING(gid)
            LEFT JOIN cx.pairs p USING(gid)""", (gid,)).fetchone()
    mapped, mode, manual, reason, candidates, automatic = link
    if gid > 0:
        nid = mapped
        entry = {"reason": reason or "尚未匹配到相同版本"}
        if manual is not None:
            entry["override"] = manual
            if automatic:
                entry["id"] = automatic
        if mapped:
            entry.update(id=automatic or mapped, reason="手动绑定" if mode=="manual" else "自动匹配")
        elif reason == "自动匹配":
            entry["reason"] = "关联存在冲突，需手动确认"
        if not mapped and candidates and db.execute(
                "SELECT 1 FROM cx.dismissed WHERE gid=?", (gid,)).fetchone():
            candidates = None
            entry["reason"] = "候选已否决"
        item["nh"] = entry
    elif not nid:
        nid = -gid
    info = native_info(db, nid) if nid else None
    item["match_mode"] = mode or ("pending" if candidates and manual is None else "unmatched")
    item["nid"] = nid
    item["native"] = info
    item["nh_favorites"] = info["favorites"] if info else None
    if nid and gid > 0:
        mark = effective(db,gid,nid)
        if mark:
            item["reading_state"] = mark["state"]
    if info and (prefer_n or gid < 0):
        item.update(display_site="nh", title=info["title"], title_jpn=info["jp"], filecount=info["pages"],
                    category=(info["category"] or "N 站").capitalize(), posted=info["uploaded"],
                    tags=info["tags"], metadata_available=True,
                    cover_path=f"/api/nh/cover/{nid}?v={APP_VERSION}" if info["has_cover"] else None)
        if gid < 0:
            item.update(favorite_checked_at=info["checked_at"],favorite_source="nhentai.net")
    return item


def card(db, gid, nid=None, *, prefer_n=False):
    from app import describe_favorite_rating, FAVORITE_RATING_RATIO
    if gid:
        row = db.execute(f"""SELECT g.gid,g.token,g.title,g.title_jpn,g.category,g.posted,g.filecount,
            g.rating,g.removed,g.replaced,g.expunged,f.favorite_count,f.checked_at AS favorite_checked_at,
            f.source AS favorite_source,f.collector_id,f.collector_name,rc.rating_count,
            rc.checked_at AS rating_checked_at,{FAVORITE_RATING_RATIO} AS favorite_rating_ratio
            FROM gallery g LEFT JOIN collected.favorites f ON f.gid=g.gid
            LEFT JOIN collected.rating_counts rc ON rc.gid=g.gid WHERE g.gid=?""", (gid,)).fetchone()
        item = dict(row)
        token = str(item.pop("token"))
        item["gallery_path"] = f"/g/{gid}/{token}/" if re.fullmatch("[0-9a-fA-F]{10}",token) else None
        item["cover_path"] = f"/api/cover/{gid}?v={APP_VERSION}"
        item["tags"] = [t for t, in db.execute("""SELECT t.name FROM gid_tid gt JOIN tag t ON t.id=gt.tid
            WHERE gt.gid=? ORDER BY t.name""",(gid,))]
    else:
        # The signed key is internal to the personal reading ledger. It is
        # never used as a remote ID or inserted into an E collector queue.
        item = dict(gid=-nid, rating_count=None, favorite_count=None, favorite_checked_at=None,
                    favorite_source=None, rating=None, gallery_path=None, favorite_rating_ratio=None)
    item["favorite_rating"] = describe_favorite_rating(item)
    item["metadata_available"] = True
    mark = effective(db, item["gid"],nid)
    item["reading_state"] = mark["state"] if mark else "none"
    return enrich(db,item,nid=nid,prefer_n=prefer_n)


def effective(db, gid, nid):
    return db.execute("""SELECT * FROM collected.record_status WHERE gid IN (?,?)
        ORDER BY state_updated_at DESC,gid DESC LIMIT 1""",(gid,-nid if nid else None)).fetchone()


def mapping(cross, gids):
    if not isinstance(gids, list) or not 1 <= len(gids) <= 1000 or any(
            type(g) is not int or not g or not -999999999999 <= g < 2**63 for g in gids):
        raise ValueError("请提供有效的作品编号。")
    with cross.connection() as db:
        result = {}
        for gid in dict.fromkeys(gids):
            if gid < 0:
                row = db.execute("""SELECT l.gid FROM nh.works w LEFT JOIN cx.links l ON l.nid=w.id
                    WHERE w.id=?""", (-gid,)).fetchone()
                if not row:
                    raise ValueError("N 站作品已不在目录中，请刷新后再试。")
                if row[0]:
                    raise ValueError("跨站关系已更新，请刷新后再标记这部作品。")
                result[gid] = None
            else:
                link = db.execute("SELECT nid FROM cx.links WHERE gid=?", (gid,)).fetchone()
                result[gid] = -link[0] if link else None
        return result


def mark(cross, gids, state, *, search=False, opened=False):
    """A matched edition uses its positive key. A detached N record survives re-linking."""
    if not opened and (not isinstance(state,str) or state not in READING_STATES):
        raise ValueError("请选择有效的阅读状态。")
    ids = mapping(cross,gids)
    # Retain subsecond ordering when two previously independent marks are joined.
    now = int(time.time()) if opened else time.time()
    changes = {s:0 for s in READING_STATES}
    rows = []
    with cross.catalog.favorites.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("ATTACH DATABASE ? AS catalog", (cross.catalog.path.as_uri()+"?mode=ro",))
        for key, other in ids.items():
            old = db.execute("""SELECT * FROM record_status WHERE gid IN (?,?)
                ORDER BY state_updated_at DESC,gid DESC""",(key,other)).fetchall()
            previous = old[0]["state"] if old else "none"
            if search:
                if key > 0 and not db.execute("SELECT 1 FROM catalog.gallery WHERE gid=?", (key,)).fetchone():
                    raise ValueError("作品已不在目录中，请重新搜索。")
            elif previous == "none" and not db.execute("""SELECT 1 FROM favorites WHERE gid=?
                UNION ALL SELECT 1 FROM collection_failures WHERE gid=?""",(key,key)).fetchone():
                raise ValueError("作品没有记录，请刷新后再试。")
            if opened:
                db.execute("""INSERT INTO record_status(gid,opened_count,first_opened_at,last_opened_at)
                    VALUES(?,1,?,?) ON CONFLICT(gid) DO UPDATE SET opened_count=opened_count+1,
                    first_opened_at=coalesce(first_opened_at,excluded.first_opened_at),
                    last_opened_at=excluded.last_opened_at""",(key,now,now))
            else:
                changes[previous] -= 1
                changes[state] += 1
                db.execute("""INSERT INTO record_status(gid,state,state_updated_at) VALUES(?,?,?)
                    ON CONFLICT(gid) DO UPDATE SET state=excluded.state,state_updated_at=excluded.state_updated_at""",
                    (key,state,now))
            result = dict(db.execute("SELECT * FROM record_status WHERE gid=?",(key,)).fetchone())
            result["opened_count"] = sum(row["opened_count"] for row in old)+int(opened)
            first = [r["first_opened_at"] for r in old if r["first_opened_at"] is not None]
            last = [r["last_opened_at"] for r in old if r["last_opened_at"] is not None]
            result["first_opened_at"] = min(first + ([now] if opened else []),default=None)
            result["last_opened_at"] = max(last + ([now] if opened else []),default=None)
            if opened:
                result["state"] = previous
                result["state_updated_at"] = old[0]["state_updated_at"] if old else None
                return result
            rows.append(result)
    return dict(updated=len(rows), state=state, items=rows, state_changes=changes)

def prepare_marks(db):
    # Fold a former standalone N mark into its confirmed edition at read time.
    # Detaching the pair restores both histories without copying or deleting either.
    db.execute("""CREATE TEMP TABLE live_marks AS WITH mapped AS (
        SELECT coalesce(l.gid,r.gid) AS work,r.* FROM collected.record_status r
        LEFT JOIN cx.links l ON r.gid<0 AND l.nid=-r.gid
    ), ordered AS (
        SELECT work, state, state_updated_at,
            row_number() OVER (PARTITION BY work ORDER BY state_updated_at DESC,gid DESC) AS pos,
            sum(opened_count) OVER (PARTITION BY work) AS opened_count,
            min(first_opened_at) OVER (PARTITION BY work) AS first_opened_at,
            max(last_opened_at) OVER (PARTITION BY work) AS last_opened_at
        FROM mapped
    ) SELECT work AS gid,state,opened_count,first_opened_at,last_opened_at,state_updated_at
      FROM ordered WHERE pos=1""")
    db.execute("CREATE UNIQUE INDEX live_gid ON live_marks(gid)")


def record_filter(catalog, db, s):
    from dataclasses import replace
    selection = replace(s,include_inactive=True)
    ex, args = _e_filter(catalog,db,selection)
    nh, n_args = _n_filter(selection)
    where = f"""(({ex} AND f.gid>0) OR EXISTS (SELECT 1 FROM nh.works w
                 JOIN cx.native n ON n.id=w.id WHERE w.id=coalesce(l.nid,-f.gid) AND {nh}))"""
    exclude, values = _where(catalog,s,{},"any")
    exclude = exclude.replace("c.gid","f.gid").replace("c.nid","coalesce(l.nid,-f.gid)")
    return f"{where} AND {exclude}", (*args,*n_args,*values)
