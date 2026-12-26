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


def changes_scope(query):
    return (query.get("site", ["ex"])[0] != "ex" or query.get("matching", ["any"])[0] != "any"
            or any(k in query for k in RANGES) or "site" in query and not ("tag" in query or "title" in query))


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
        clauses.append("""c.mode IS NULL AND ((c.gid IN (SELECT gid FROM cx.pairs)
            AND c.gid NOT IN (SELECT gid FROM cx.manual)) OR c.nid IN (
            SELECT j.value FROM cx.pairs p, json_each(p.candidates) j
            WHERE p.gid NOT IN (SELECT gid FROM cx.links) AND p.gid NOT IN (SELECT gid FROM cx.manual)))""")
    elif mode != "any":
        raise ValueError("请选择有效的匹配状态。")
    if s.excluded_tags:
        e_ids = [catalog.tag_ids[tag] for tag in s.excluded_tags if tag in catalog.tag_ids]
        if e_ids:
            clauses.append("""NOT EXISTS (SELECT 1 FROM gid_tid WHERE gid=c.gid AND +tid IN
                (SELECT value FROM json_each(?)))""")
            params.append(json.dumps(e_ids))
        clauses.append("""NOT EXISTS(SELECT 1 FROM cx.postings WHERE id=c.nid AND +term IN
            (SELECT id FROM cx.terms WHERE name IN (SELECT value FROM json_each(?))))""")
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


def search(cross, query, *, count_only=False):
    from app import FAVORITE_RATING_RATIO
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
    with cross.connection(empty=allow_empty) as db:
        candidates, values = _candidates(catalog, db, s, site)
        where, params = _where(catalog, s, query, mode)
        args = (*values, *params)
        sql = f"""WITH candidates(gid,nid,mode) AS ({candidates}) """
        needs_e = s.minimum_rating or sort in ("newest","oldest","rating","pages","ex_posted")
        gallery = "LEFT JOIN gallery g ON g.gid=c.gid" if needs_e else ""
        tail = f""" FROM candidates c {gallery}
          LEFT JOIN collected.favorites f ON f.gid=c.gid
          LEFT JOIN collected.rating_counts rc ON rc.gid=c.gid
          LEFT JOIN nh.nh_details d ON d.id=c.nid
          WHERE {where}"""
        now = int(time.time())
        if count_only:
            return {"total": db.execute(sql+"SELECT count(*)"+tail,args).fetchone()[0]}
        key = (cross.version(), site, mode, sort, limit, s, tuple(query.get(k,[""])[0] for k in RANGES))
        cache = cross.last_page
        if cache and cache[0]==key and start-cache[1]<60:
            _,snapshot,coverage,window = cache
        else:
            snapshot, window = start, {}
            coverage = tuple(db.execute(sql+f"""SELECT count(*), count(f.favorite_count),
                count(d.favorites),count(*) FILTER(WHERE f.checked_at>=?),count({FAVORITE_RATING_RATIO})"""+tail,
                (*values,now-7*86400,*params)).fetchone())
        total, known, nk, fresh, ratios = coverage
        pages = max(1, math.ceil(total/limit))
        page = min(page,pages)
        posted = "d.uploaded" if native or not needs_e else "coalesce(g.posted,d.uploaded)"
        page_count = "NULL"
        if sort == "pages":
            n_pages = "(SELECT pages FROM nh.works WHERE id=c.nid)"
            page_count = n_pages if native else f"coalesce(g.filecount,{n_pages})"
        if page not in window:
            # Cache identifiers, never covers or personal card data. A click on
            # the adjacent page costs only the joins for the visible works.
            offset = (page-1)*limit
            rows = db.execute(sql+f"""SELECT c.gid,c.nid,{posted} AS posted,{page_count} AS pages,
                 {FAVORITE_RATING_RATIO} AS ratio"""+tail+
                 f" ORDER BY {SORT[sort]}, c.gid DESC, c.nid DESC LIMIT ? OFFSET ?",
                 (*args,limit*2,offset)).fetchall()
            ids = [(r[0],r[1]) for r in rows]
            window = {page:ids[:limit],page+1:ids[limit:]}
        cross.last_page = (key,snapshot,coverage,window)
        items = [card(db,gid,nid,prefer_n=native) for gid,nid in window[page]]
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
    return {**dict(row), "tags":[r[0] for r in db.execute("""SELECT name FROM cx.postings p
        JOIN cx.terms t ON t.id=p.term WHERE p.id=? ORDER BY name""", (nid,))]}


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
    now = int(time.time())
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
            if opened:
                result["state"] = previous
                result["first_opened_at"] = min([r["first_opened_at"] for r in old if r["first_opened_at"]]+[now])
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
