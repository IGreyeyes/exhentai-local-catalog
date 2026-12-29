"""Cross-catalog browsing, sharing the same cards and reading controls as E/EX."""
import json
import math
import re
import time
from datetime import date, datetime, timedelta
import observations
import personal_library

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
UPDATED = tuple(site+"_"+field for site in ("ex","nh") for field in ("updated","from","to"))
UPDATE_MODES = {"missing":"未采集", "day":"最近 24 小时", "week":"最近 7 天",
                "stale":"超过 30 天", "custom":"自定义日期", "unmatched":"未匹配"}


def update_filters(query, now):
    """Missing means a local work without a readout, not an absent counterpart."""
    clauses, params, summary = [], [], []
    for prefix,label,key,amount,stamp in (("ex","E/EX","c.gid","f.favorite_count","f.checked_at"),
                                           ("nh","N 站","c.nid","d.favorites","d.checked_at")):
        mode, low, high = (query.get(prefix+"_"+field,[""])[0] for field in ("updated","from","to"))
        if not mode and not low and not high:
            continue
        if mode not in UPDATE_MODES or mode != "custom" and (low or high):
            raise ValueError(f"请检查{label}收藏数更新时间条件。")
        if mode == "unmatched":
            clauses.append(key+" IS NULL")
        elif mode == "missing":
            clauses.append(f"{key} IS NOT NULL AND {amount} IS NULL")
        else:
            clauses.append(f"{amount} IS NOT NULL AND {stamp}>0")
            if mode == "custom":
                if not low and not high:
                    raise ValueError(f"请至少选择{label}更新日期范围的一端。")
                try:
                    for value in (low,high):
                        if value and (not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}",value)
                                      or not 1970 <= date.fromisoformat(value).year <= 9998):
                            raise ValueError()
                    if low and high and low > high:
                        raise ValueError()
                    for value, op, days in ((low,">=",0),(high,"<",1)):
                        if value:
                            midnight = datetime.fromisoformat(value)+timedelta(days=days)
                            params.append(int(midnight.timestamp()))
                            clauses.append(stamp+op+"?")
                except (ValueError,OverflowError,OSError):
                    raise ValueError(f"请检查{label}更新日期，结束日期不能早于开始日期。") from None
            elif mode == "stale":
                clauses.append(stamp+"<?")
                params.append(now-30*86400)
            else:
                clauses.append(stamp+" BETWEEN ? AND ?")
                params.extend((now-(1 if mode=="day" else 7)*86400,now))
        text = (low or "不限")+"～"+(high or "不限") if mode == "custom" else UPDATE_MODES[mode]
        summary.append(label+" "+text)
    return clauses, params, summary


def minimum_rating(query):
    try:
        value = float(query.get("min_rating", [""])[0] or 0)
    except ValueError:
        raise ValueError("最低评分请填写 0 到 5 之间的数字。") from None
    if not 0 <= value <= 5:
        raise ValueError("最低评分须在 0 到 5 之间。")
    return value


def changes_scope(query):
    return ("folder" in query or query.get("site", ["ex"])[0] != "ex" or query.get("matching", ["any"])[0] != "any"
            or any(k in query for k in (*RANGES,*UPDATED)) or query.get("complete",["0"])[0]!="0"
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


def _e_filter(catalog, db, s, *, probe=False):
    valid = tuple(tag for tag in s.tags if tag in catalog.tag_ids)
    if s.tags and (not valid or s.tag_mode == "and" and len(valid) != len(s.tags)):
        return "0", ()
    return catalog.build_filter(db, valid, s.title, s.include_inactive, s.categories,
                                (), s.tag_mode, probe=probe)


def _n_filter(s, *, probe=False):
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
        if probe:
            part = "EXISTS(SELECT 1 FROM cx.postings p WHERE p.id=w.id AND p.term=(SELECT id FROM cx.terms WHERE name=?))"
        clauses.append("("+(" OR " if s.tag_mode == "or" else " AND ").join([part]*len(s.tags))+")")
        params.extend(native_name(tag) for tag in s.tags)
    return " AND ".join(clauses) or "1", tuple(params)


def _candidates(catalog, db, s, site, *, folder=False):
    queries, args = [], []
    # Search each site's own title and taxonomy. A matched pair may qualify
    # through either version. With no text/tag filter, avoid a global DISTINCT.
    filtered = bool(s.tags or s.title or s.categories)
    if site not in ("nh", "nh_only"):
        where, values = _e_filter(catalog, db, s, probe=folder)
        source = "folder_scope fs CROSS JOIN gallery g ON g.gid=fs.work" if folder else "gallery g"
        join = "JOIN" if site == "both" else "LEFT JOIN"
        if site == "ex_only":
            where += " AND l.nid IS NULL"
        queries.append(f"""SELECT g.gid,l.nid,l.mode FROM {source} {join} cx.links l ON l.gid=g.gid
            WHERE {where}""")
        args.extend(values)
    if site in ("nh","nh_only","all") or site == "both" and filtered:
        where, values = _n_filter(s, probe=folder)
        source = "folder_scope fs CROSS JOIN nh.works w ON w.id=fs.nid" if folder else "nh.works w"
        if site == "nh_only" or site == "all" and not filtered:
            where += " AND l.gid IS NULL"
        join = "JOIN" if site == "both" else "LEFT JOIN"
        queries.append(f"""SELECT l.gid,w.id,l.mode FROM {source} JOIN cx.native n ON n.id=w.id
            {join} cx.links l ON l.nid=w.id WHERE {where}""")
        args.extend(values)
    return (" UNION " if filtered else " UNION ALL ").join(queries), args


def _where(catalog, s, query, mode, now=None):
    clauses, params, _ = update_filters(query, int(time.time()) if now is None else now)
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
            sql, values = _postings(db,"gid_tid","tid","gid",ids,s.tag_mode)
            db.execute(f"""INSERT OR IGNORE INTO hits SELECT p.gid FROM gid_tid p
                CROSS JOIN cx.editions e ON e.gid=p.gid WHERE {sql}""",values)
        names = set(map(native_name,s.tags))
        terms = [r[0] for r in db.execute("SELECT id FROM cx.terms WHERE name IN (SELECT value FROM json_each(?))",
                                         (json.dumps(sorted(names)),))]
        if terms and (len(terms)==len(names) or s.tag_mode=="or"):
            sql, values = _postings(db,"cx.postings","term","id",terms,s.tag_mode)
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


def _postings(db,table,term,key,ids,mode):
    if mode=="or":
        return "p."+term+" IN ("+",".join("?" for _ in ids)+")",ids
    if len(ids)>1:
        # Probe the other terms only for works in the smallest postings list.
        count = f"SELECT count(*) FROM {table} WHERE {term}=?"
        ids.sort(key=lambda tid:db.execute(count,(tid,)).fetchone()[0])
    probe = f" AND EXISTS (SELECT 1 FROM {table} t WHERE t.{term}=? AND t.{key}=p.{key})"
    return f"p.{term}=?"+probe*(len(ids)-1),ids


def edition_tag_count(db, tid):
    return db.execute("""SELECT count(DISTINCT t.gid) FROM gid_tid t
        CROSS JOIN cx.editions e ON e.gid=t.gid WHERE t.tid=?""", (tid,)).fetchone()[0]


def _single_tag_count(db, catalog, tag, site):
    # Count the two postings lists directly. For a combined query an N
    # edition contributes only if its linked E edition didn't already match.
    tid = catalog.tag_ids.get(tag) if site == "all" else None
    total = edition_tag_count(db,tid) if tid is not None else 0
    where = """p.term=(SELECT id FROM cx.terms WHERE name=?)
        AND p.id NOT IN (SELECT id FROM cx.native WHERE available=0)"""
    join = ""
    args = [native_name(tag)]
    if site == "nh_only":
        where += " AND p.id NOT IN (SELECT nid FROM cx.links)"
    if tid is not None:
        join = "LEFT JOIN cx.links l ON l.nid=p.id"
        where += " AND (l.gid IS NULL OR NOT EXISTS(SELECT 1 FROM gid_tid t WHERE t.tid=? AND t.gid=l.gid))"
        args.append(tid)
    return total + db.execute(f"SELECT count(*) FROM cx.postings p {join} WHERE {where}",args).fetchone()[0]


def _hit_keys():
    return """SELECT CASE WHEN h.work>0 THEN h.work END,
        CASE WHEN h.work<0 THEN -h.work ELSE l.nid END,l.mode
        FROM hits h LEFT JOIN cx.links l ON l.gid=h.work"""


def _reading_ids(site, query, where):
    """Search the smaller active-ID tables, only joining a site when needed."""
    ex, nh = (query.get(k+"_updated",[""])[0] for k in ("ex","nh"))
    need_e, need_n = ex not in ("","unmatched"), nh not in ("","unmatched")
    if site == "both" or need_e and need_n or site == "ex" and need_n or site == "nh" and need_e:
        base = "SELECT l.gid,l.nid FROM cx.links l"
        if site == "nh":
            base += " WHERE "+AVAILABLE_LINK
        if site in ("ex_only","nh_only"):
            base += " WHERE 0"
    elif site == "ex_only" or site in ("ex","all") and not need_n:
        base = "SELECT e.gid,NULL nid FROM cx.editions e"
        if site=="ex_only" or nh=="unmatched":
            base += " WHERE e.gid NOT IN (SELECT gid FROM cx.links)"
    else:
        base = "SELECT l.gid,n.id nid FROM cx.native n LEFT JOIN cx.links l ON l.nid=n.id"
        if site=="nh_only" or ex=="unmatched":
            base += " WHERE n.available=1 AND l.gid IS NULL"
        elif site=="all":
            base += " WHERE n.available=1 OR l.gid IS NOT NULL"
        else:
            base += " WHERE n.available=1"
    joins = []
    if ex == "missing":
        where = where.replace("f.favorite_count IS NULL","c.gid NOT IN (SELECT gid FROM collected.favorites)")
    elif need_e:
        joins.append("JOIN collected.favorites f ON f.gid=c.gid")
    if need_n:
        joins.append(("LEFT " if nh=="missing" else "")+"JOIN nh.nh_details d ON d.id=c.nid")
    return "SELECT coalesce(c.gid,-c.nid) FROM ("+base+") c "+" ".join(joins)+" WHERE "+where


def _excluded_keys(db, catalog, tags, site):
    """With no positive filters, keep only the blocked part of the catalog."""
    db.execute("CREATE TEMP TABLE hits(work INTEGER PRIMARY KEY)")
    ids = [catalog.tag_ids[tag] for tag in tags if tag in catalog.tag_ids]
    if ids and site != "nh_only":
        condition = {"nh":"l.gid IS NOT NULL AND "+AVAILABLE_LINK,
                     "both":"l.gid IS NOT NULL","ex_only":"l.gid IS NULL"}.get(site,"1")
        db.execute(f"""INSERT OR IGNORE INTO hits SELECT p.gid FROM gid_tid p
            CROSS JOIN cx.editions e ON e.gid=p.gid LEFT JOIN cx.links l ON l.gid=p.gid
            WHERE p.tid IN (SELECT value FROM json_each(?)) AND {condition}""", (json.dumps(ids),))
    if site != "ex_only":
        join, condition = _native_scope(site)
        db.execute(f"""INSERT OR IGNORE INTO hits SELECT coalesce(l.gid,-d.id) FROM cx.postings d {join}
            WHERE d.term IN (SELECT id FROM cx.terms WHERE name IN (SELECT value FROM json_each(?)))
            AND {condition}""", (json.dumps(sorted(_native_terms(tags)),ensure_ascii=False),))


def _hit_coverage(db, now):
    from app import FAVORITE_RATING_RATIO
    total = db.execute("SELECT count(*) FROM hits").fetchone()[0]
    known, fresh, ratios = db.execute(f"""SELECT count(*),count(*) FILTER(WHERE f.checked_at>=?),
        count({FAVORITE_RATING_RATIO}) FROM hits h CROSS JOIN collected.favorites f ON f.gid=h.work
        LEFT JOIN collected.rating_counts rc ON rc.gid=f.gid""", (now-7*86400,)).fetchone()
    nh_known = db.execute("""SELECT count(*) FROM nh.nh_details d
        LEFT JOIN cx.links l ON l.nid=d.id CROSS JOIN hits h ON h.work=coalesce(l.gid,-d.id)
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


ACTIVE = "g.removed=0 AND g.replaced=0 AND g.expunged=0"
AVAILABLE_LINK = "l.nid NOT IN (SELECT id FROM cx.native WHERE available=0)"
BROWSE_SORTS = {"newest", "oldest", "ex_posted", "nh_posted", "rating",
                "favorites", "favorites_asc", "nh_favorites", "nh_favorites_asc"}


def _browse_total(cross, db, site):
    if not cross.state["ready"]:
        return cross.catalog.count(ACTIVE, ())
    # The counts and the links must belong to the same committed index, even
    # while a new batch of matches is being published.
    stats = json.loads(db.execute("SELECT value FROM cx.meta WHERE key='stats'").fetchone()[0])
    if site == "ex":
        return stats["ex"]
    if site == "both":
        return stats["matched"]
    if site == "ex_only":
        return stats["ex"] - stats["matched"]
    hidden = db.execute("""SELECT count(*), count(l.gid) FROM cx.native n
        LEFT JOIN cx.links l ON l.nid=n.id WHERE n.available=0""").fetchone()
    visible = stats["nh"] - hidden[0]
    if site == "nh":
        return visible
    # A manually linked unavailable N edition still belongs to the E result.
    unmatched = visible - (stats["matched"] - hidden[1])
    return unmatched + (stats["ex"] if site == "all" else 0)


def _browse_coverage(db, site, ready, total, now):
    """Count observations from their owning tables, without sorting any works."""
    from app import FAVORITE_RATING_RATIO
    known = fresh = ratios = nk = 0
    if site != "nh_only":
        if site in ("both", "nh"):
            source = "cx.links l CROSS JOIN collected.favorites f ON f.gid=l.gid"
            condition = AVAILABLE_LINK if site == "nh" else "1"
        else:
            source = "collected.favorites f NOT INDEXED"
            source += (" CROSS JOIN cx.editions e ON e.gid=f.gid" if ready else
                       " CROSS JOIN gallery g ON g.gid=f.gid AND " + ACTIVE)
            condition = ("NOT EXISTS(SELECT 1 FROM cx.links l WHERE l.gid=f.gid)"
                         if site == "ex_only" else "1")
        known, fresh, ratios = db.execute(f"""SELECT count(f.favorite_count),
            count(*) FILTER(WHERE f.checked_at>=?),count({FAVORITE_RATING_RATIO})
            FROM {source} LEFT JOIN collected.rating_counts rc ON rc.gid=f.gid
            WHERE {condition}""", (now-7*86400,)).fetchone()
    if ready and site != "ex_only":
        join, condition = _native_scope(site)
        nk = db.execute(f"""SELECT count(*) FROM nh.nh_details d {join}
            WHERE d.favorites IS NOT NULL AND {condition}""").fetchone()[0]
    return total, known, nk, fresh, ratios


def _native_scope(site):
    join = "LEFT JOIN cx.links l ON l.nid=d.id"
    if site in ("ex", "both"):
        return join, "l.gid IS NOT NULL"
    join = "CROSS JOIN cx.native n ON n.id=d.id " + join
    if site == "all":
        return join, "(n.available=1 OR l.gid IS NOT NULL)"
    return join, "n.available=1" + (" AND l.gid IS NULL" if site == "nh_only" else "")


def _browse_streams(site, sort, ready):
    """Sorted non-null keys. A combined date search merges two index scans."""
    native = site in ("nh", "nh_only")
    publication = sort in ("newest", "oldest")
    streams = []
    if site != "nh_only" and not sort.startswith("nh_") and not (publication and native):
        if sort.startswith("favorites"):
            value = "f.favorite_count"
            source = "collected.favorites f INDEXED BY favorites_count_gid"
            if ready:
                source += " CROSS JOIN cx.editions g ON g.gid=f.gid"
            else:
                source += " CROSS JOIN gallery g ON g.gid=f.gid AND " + ACTIVE
            key, where = "f.gid", "f.favorite_count IS NOT NULL"
        else:
            value = "CAST(g.rating AS REAL)" if sort == "rating" else "g.posted"
            source, key = "gallery g", "g.gid"
            where = ACTIVE + (" AND g.rating IS NOT NULL" if sort == "rating" else " AND g.posted IS NOT NULL")
        nid = "NULL"
        if site in ("nh", "both"):
            source += f" JOIN cx.links l ON l.gid={key}"
            nid = "l.nid"
            if native:
                where += " AND " + AVAILABLE_LINK
        elif site == "ex_only":
            where += f" AND NOT EXISTS(SELECT 1 FROM cx.links l WHERE l.gid={key})"
        # E IDs are unique. The card looks up its N edition after pagination.
        streams.append(f"SELECT {key} gid,{nid} nid,{value} value FROM {source} WHERE {where}")
        if publication and ready and site != "ex_only":
            # E dates take precedence even when the linked N date is newer.
            streams.append(f"""SELECT g.gid gid,l.nid nid,d.uploaded value FROM gallery g
                CROSS JOIN cx.links l ON l.gid=g.gid CROSS JOIN nh.nh_details d ON d.id=l.nid
                WHERE {ACTIVE} AND g.posted IS NULL AND d.uploaded IS NOT NULL""")
    if ready and site != "ex_only" and (sort.startswith("nh_") or publication and (native or site=="all")):
        join, condition = _native_scope("nh_only" if publication and site=="all" else site)
        value = "d.favorites" if sort.startswith("nh_favorites") else "d.uploaded"
        streams.append(f"""SELECT l.gid gid,d.id nid,{value} value FROM nh.nh_details d {join}
            WHERE {value} IS NOT NULL AND {condition}""")
    return streams


def _missing_streams(site, sort, ready):
    """Unknown values follow known zeroes, in descending E then N ID order."""
    native = site in ("nh", "nh_only")
    publication = sort in ("newest", "oldest")
    date_n = "(SELECT uploaded FROM nh.nh_details WHERE id=l.nid)"
    if sort.startswith("nh_favorites"):
        missing = "(SELECT favorites FROM nh.nh_details WHERE id=l.nid) IS NULL"
    elif sort.startswith("favorites"):
        missing = "NOT EXISTS(SELECT 1 FROM collected.favorites WHERE gid=g.gid)"
    elif sort == "nh_posted" or publication and native:
        missing = date_n + " IS NULL"
    elif sort == "rating":
        missing = "g.rating IS NULL"
    else:
        missing = "g.posted IS NULL" + (" AND " + date_n + " IS NULL" if publication else "")
    if site != "nh_only":
        if site in ("nh","both"):
            source = "cx.links l CROSS JOIN gallery g ON g.gid=l.gid"
            condition = AVAILABLE_LINK if native else "1"
            gid = "l.gid"
        else:
            use_index = ready and not ("g.rating" in missing or "g.posted" in missing)
            source = ("cx.editions" if use_index else "gallery") + " g LEFT JOIN cx.links l ON l.gid=g.gid"
            condition = "1" if use_index else ACTIVE
            if site == "ex_only":
                condition += " AND l.gid IS NULL"
            gid = "g.gid"
        yield f"SELECT {gid} gid,l.nid nid,NULL value FROM {source} WHERE {condition} AND {missing}", gid
    if native or site == "all":
        condition = "n.available=1 AND n.id NOT IN (SELECT nid FROM cx.links)"
        if sort.startswith("nh_") or publication:
            column = "favorites" if sort.startswith("nh_favorites") else "uploaded"
            condition += f" AND (SELECT {column} FROM nh.nh_details WHERE id=n.id) IS NULL"
        yield f"SELECT NULL gid,n.id nid,NULL value FROM cx.native n WHERE {condition}", "n.id"


def _browse_window(db, site, sort, ready, offset, size, total, previous=None, following=None, membership=""):
    """Seek from the adjacent window or from the nearer end of the result."""
    size = min(size, total-offset)
    if not size:
        return []
    remaining = total-offset-size
    reverse = not previous and (bool(following) or remaining < offset//2)
    anchor = previous[-1] if previous else following[0] if following else None
    offset = 0 if anchor else remaining if reverse else offset
    id_order, id_op = ("ASC", ">") if reverse else ("DESC", "<")
    ascending = (sort == "oldest" or sort.endswith("_asc")) != reverse
    value_order, value_op = ("ASC", ">") if ascending else ("DESC", "<")

    def restrict(source):
        if not membership:
            return source
        return f"""SELECT * FROM ({source}) k WHERE {membership}
            (SELECT 1 FROM hits WHERE work=coalesce(k.gid,-k.nid))"""

    # A window can cross from known values to E and then N unknowns. Each
    # segment is already ordered, so deep pages never sort the entire tail.
    segments = []
    streams = [restrict(q) for q in _browse_streams(site,sort,ready)]
    if streams and (not anchor or anchor[2] is not None or reverse):
        args = ()
        if anchor and anchor[2] is not None:
            gid,nid,value = anchor
            seek = f"""WHERE value {value_op}= ? AND (value {value_op} ? OR
                (coalesce(gid,0),coalesce(nid,0)) {id_op} (?,?))"""
            streams = [f"SELECT * FROM ({s}) {seek}" for s in streams]
            args = (value,value,gid or 0,nid or 0)*len(streams)
        segments.append((" UNION ALL ".join(streams), f"3 {value_order},1 {id_order},2 {id_order}",args))
    if not anchor or anchor[2] is None or not reverse:
        for source,key in _missing_streams(site,sort,ready):
            args = ()
            if anchor and anchor[2] is None:
                is_n = key == "n.id"
                cursor = anchor[1] if is_n else anchor[0]
                if is_n == (anchor[0] is None):
                    source += f" AND {key} {id_op} ?"
                    args = (cursor,)
                elif is_n == reverse:
                    continue
            column = 2 if key == "n.id" else 1
            segments.append((restrict(source),f"{column} {id_order}",args))
    if reverse:
        segments.reverse()
    if offset > 10000 and ready:
        # Avoid repeatedly evicting the same mapping pages on random ID probes.
        db.execute("PRAGMA cx.cache_size=-98304")
    rows = []
    for source,order,args in segments:
        extra = db.execute(source+f" ORDER BY {order} LIMIT ? OFFSET ?",
                           (*args,size-len(rows),offset)).fetchall()
        rows.extend(extra)
        if len(rows)==size:
            break
        if offset and not extra:
            offset -= db.execute("SELECT count(*) FROM ("+source+")",args).fetchone()[0]
        else:
            offset = 0
    if reverse:
        rows.reverse()
    return rows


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


def _order_version(cross, versions, query, sort, complete, now):
    # Windows contain only IDs. Counts and reading states are read on each card.
    deps = ["links","works"]
    if sort in ("newest","oldest","nh_posted") or complete=="1":
        deps.append("uploaded")
    if complete=="1":
        deps.append("covers")
    if sort=="favorites_per_rating":
        deps.append("ratings")
    relative = False
    for site, field, orders in (("ex","favorites",("favorites","favorites_asc","favorites_per_rating")),
                                ("nh","native",("nh_favorites","nh_favorites_asc"))):
        mode = query.get(site+"_updated",[""])[0]
        relative |= mode in ("day","week","stale")
        if (sort in orders or complete=="1" or mode not in ("","unmatched")
                or site+"_min" in query or site+"_max" in query):
            deps.append(field)
    return cross.revision, tuple(versions.get(k) for k in deps), now if relative else None


def _page_query(cross, db, s, site, mode, sort, query, page, limit, count_only, part,
                versions, read_version, now):
    from app import FAVORITE_RATING_RATIO
    from dataclasses import replace
    start = time.monotonic()
    catalog = cross.catalog
    native = site in ("nh","nh_only")
    complete = query.get("complete",["0"])[0]
    if complete not in ("0","1"):
        raise ValueError("资料完整筛选值无效。")
    has_time = any(k in query for k in UPDATED)
    order_version = _order_version(cross,versions,query,sort,complete,now)
    folder = (query["folder"][0], versions["folders"]) if "folder" in query else None
    key = (order_version,site,mode,sort,limit,s,tuple(query.get(k,[""])[0] for k in (*RANGES,*UPDATED)),complete,folder)
    cache = cross.search_cache.get(key)
    if cache and start-cache[1] < 90:
        _,snapshot,coverage,window,stats_version = cache
        total = coverage[0]
        if stats_version != read_version and total:
            coverage = (total,None,None,None,None)
        if count_only:
            return {"total":total}
        page = min(page,max(1,math.ceil(total/limit)))
        if part == "coverage" and coverage[1] is not None:
            return coverage, page, []
        if part != "coverage" and page in window and (part == "page" or coverage[1] is not None):
            cross.last_page = (key,snapshot,coverage,window,read_version)
            return coverage, page, window[page]
    else:
        snapshot,coverage,window = start,None,{}
    plain = not folder and not s.title and not s.include_inactive and not s.categories
    ready = cross.state["ready"]
    negative = (plain and ready and not s.tags and bool(s.excluded_tags) and mode=="any"
                and not has_time and not s.minimum_rating and complete=="0" and sort in BROWSE_SORTS
                and not any(query.get(k,[""])[0] for k in RANGES))
    materialize = plain and bool((site=="all" and (s.tags or s.excluded_tags)) or (native and s.tags))
    where, params = _where(catalog,replace(s,excluded_tags=()) if materialize or negative else s,query,mode,now)
    reading = (plain and ready and has_time and not s.tags and not s.excluded_tags and mode=="any"
               and not s.minimum_rating and complete=="0" and not any(k in query for k in RANGES))
    if reading:
        # A missing counterpart alone is an existing browse scope, including
        # its fast counts and the reverse seek used for the final page.
        if where=="c.nid IS NULL" and site in ("all","ex","ex_only"):
            site,where,reading = "ex_only","1",False
        elif where=="c.gid IS NULL" and site in ("all","nh","nh_only"):
            site,where,reading = "nh_only","1",False
            native = True
        else:
            sql = _reading_ids(site,query,where)
            if count_only:
                return {"total":db.execute("SELECT count(*) FROM ("+sql+")",params).fetchone()[0]}
            db.execute("CREATE TEMP TABLE hits(work INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO hits "+sql,params)
            materialize,where,params = True,"1",[]
    if complete=="1":
        where += " AND " + _complete(db,catalog,site)
    by_count = sort in ("favorites","favorites_asc","nh_favorites","nh_favorites_asc")
    indexed = plain and (site=="all" or materialize)
    fast = indexed and where=="1"
    browse = plain and not materialize and not s.tags and not s.excluded_tags and where=="1"
    if browse and count_only:
        return {"total": _browse_total(cross, db, site)}
    if count_only and fast and materialize and len(s.tags)==1 and not s.excluded_tags:
        return {"total": _single_tag_count(db,catalog,s.tags[0],site)}
    # A count range on the sorted site also excludes all unknown counts.
    other = ("ex_min","ex_max") if sort.startswith("nh_") else ("nh_min","nh_max")
    bounded = (indexed and mode=="any" and not has_time and not s.minimum_rating and complete=="0"
               and bool(params) and not any(query.get(k,[""])[0] for k in other))
    if negative:
        _excluded_keys(db,catalog,s.excluded_tags,site)
        candidates,values = _hit_keys(),()
    elif materialize:
        if not reading:
            _tag_hits(catalog,db,s,site)
        candidates,values = _hit_keys(),()
    else:
        candidates,values = _candidates(catalog,db,s,site,folder=bool(folder))
    args = (*values,*params)
    def select(columns, order=""):
        # All expressions are generated here. Filter values stay in bound
        # parameters. A preview must not probe the tables used only for sorting.
        clauses = [f"WITH candidates(gid,nid,mode) AS ({candidates}) SELECT {columns} FROM candidates c"]
        expressions = f"{columns} {where} {order}"
        for alias, table, lookup in (
            ("g", "gallery", "g.gid=c.gid"), ("f", "collected.favorites", "f.gid=c.gid"),
            ("rc", "collected.rating_counts", "rc.gid=c.gid"), ("d", "nh.nh_details", "d.id=c.nid"),
        ):
            if alias+"." in expressions:
                clauses.append(f"LEFT JOIN {table} {alias} ON {lookup}")
        clauses.append("WHERE " + where)
        if order:
            clauses.append(f"ORDER BY {order},c.gid DESC,c.nid DESC LIMIT ? OFFSET ?")
        return " ".join(clauses)

    def count():
        if negative:
            return _browse_total(cross, db, site) - db.execute("SELECT count(*) FROM hits").fetchone()[0]
        if browse:
            return _browse_total(cross, db, site)
        if fast and materialize:
            return db.execute("SELECT count(*) FROM hits").fetchone()[0]
        return db.execute(select("count(*)"),args).fetchone()[0]

    if count_only:
        return {"total":count()}
    if part == "page" and coverage is None:
        total = count()
        coverage = (total,None,None,None,None) if total else (0,0,0,0,0)
    elif part != "page" and (coverage is None or coverage[1] is None):
        if browse:
            coverage = _browse_coverage(db,site,ready,coverage[0] if coverage else count(),now)
        elif not negative and fast and materialize and db.execute("SELECT count(*) FROM hits").fetchone()[0]>50000:
            coverage = _hit_coverage(db,now)
        else:
            totals = select(f"""count(*),count(f.favorite_count),count(d.favorites),
                count(*) FILTER(WHERE f.checked_at>=?),count({FAVORITE_RATING_RATIO})""")
            coverage = tuple(db.execute(totals,(*values,now-7*86400,*params)).fetchone())
            if negative:
                full = _browse_coverage(db,site,ready,_browse_total(cross,db,site),now)
                coverage = tuple(a-b for a,b in zip(full,coverage))
    if part == "coverage" or page in window:
        with cross.cache_lock:
            # Paging can advance while coverage is being computed. Keep its window.
            latest = cross.search_cache.get(key)
            if latest and latest[1] == snapshot and latest[2][0] == coverage[0]:
                cross.search_cache[key] = (key,snapshot,coverage,latest[3],read_version)
            if part != "coverage":
                cross.last_page = (key,snapshot,coverage,window,read_version)
        return coverage, page, [] if part == "coverage" else window[page]
    total = coverage[0]
    pages = max(1,math.ceil(total/limit))
    page = min(page,pages)
    first,last = max(1,page-4),min(pages,page+6)
    # Extend a pre-read window without fetching the overlap a second time.
    if page not in window:
        while first < page and first in window:
            first += 1
        while last > page and last in window:
            last -= 1
    offset, size = (first-1)*limit, (last-first+1)*limit
    broad = fast and materialize and total > 5000 and (sort!="rating" or catalog.rating_index)
    seek = (browse or negative or broad) and sort in BROWSE_SORTS
    if seek:
        membership = "NOT EXISTS" if negative else "EXISTS" if broad else ""
        rows = _browse_window(db,site,sort,ready,offset,size,total,window.get(first-1),window.get(last+1),membership)
    elif bounded and by_count and (not materialize or total>5000):
        rows = _ordered_counts(db,sort,materialize,offset,size,where,params)
    elif fast and materialize and not native and sort in ("newest","oldest"):
        # Only look up the native upload date when E has no publication date.
        rows = db.execute(f"""SELECT g.gid,CASE WHEN h.work<0 THEN -h.work END AS nid,
                coalesce(g.posted,(SELECT uploaded FROM nh.nh_details WHERE id=
                    CASE WHEN h.work<0 THEN -h.work ELSE (SELECT nid FROM cx.links WHERE gid=h.work) END)) AS posted
            FROM hits h LEFT JOIN gallery g ON g.gid=h.work ORDER BY {SORT[sort]},g.gid DESC,nid DESC
            LIMIT ? OFFSET ?""",(size,offset)).fetchall()
    else:
        posted = "NULL"
        if sort in ("newest", "oldest"):
            posted = "d.uploaded" if native else "coalesce(g.posted,d.uploaded)"
        page_count = "NULL"
        if sort == "pages":
            n_pages = "(SELECT pages FROM nh.works WHERE id=c.nid)" if ready else "NULL"
            page_count = n_pages if native else f"coalesce(g.filecount,{n_pages})"
        ratio = FAVORITE_RATING_RATIO if sort=="favorites_per_rating" else "NULL"
        columns = f"c.gid,c.nid,{posted} AS posted,{page_count} AS pages,{ratio} AS ratio"
        rows = db.execute(select(columns,SORT[sort]),(*args,size,offset)).fetchall()
    ids = [tuple(r) if seek else (r[0],r[1]) for r in rows]
    window = {p:w for p,w in window.items() if abs(p-page)<=12}
    for p in range(first,last+1):
        window[p] = ids[(p-first)*limit:(p-first+1)*limit]
    with cross.cache_lock:
        latest = cross.search_cache.get(key)
        if latest and latest[1] == snapshot and latest[4] == read_version and coverage[1] is None:
            coverage = latest[2]
        if len(cross.search_cache)>=6 and key not in cross.search_cache:
            del cross.search_cache[next(iter(cross.search_cache))]
        cross.last_page = cross.search_cache[key] = (key,snapshot,coverage,window,read_version)
    return coverage, page, window[page]


def search(cross, query, *, count_only=False, part="full"):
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
        k in query for k in ("nh_min", "nh_max", "nh_updated","nh_from","nh_to"))
    gate = (cross.index.preview_gate if count_only else cross.index.coverage_gate if part=="coverage"
            else cross.index.search_gate)
    with cross.search_reader(gate,allow_empty) as db:
        now = int(query["_read_at"][0]) if "_read_at" in query else int(time.time())
        versions = observations.versions(db,cross.state["ready"])
        folder_name = personal_library.folder_scope(db,query["folder"][0]) if "folder" in query else None
        if folder_name is None:
            versions.pop("folders",None)
        read_version = observations.snapshot((cross.revision, sorted(versions.items()), s))
        result = _page_query(cross, db, s, site, mode, sort, query, page, limit, count_only, part,
                             versions, read_version, now)
        if count_only:
            return result
        coverage, page, ids = result
        total, known, nk, fresh, ratios = coverage
        stats = {"coverage_pending":True} if known is None else dict(
            favorite_coverage=dict(known=known,nh_known=nk,total=total,fresh=fresh,fresh_days=7,
                                   complete=known==total and total>0),
            favorite_rating_ratio_coverage=dict(known=ratios,total=total))
        stats.update(read_version=read_version, read_at=now)
        if part == "coverage":
            return dict(total=total, **stats)
        pages = max(1,math.ceil(total/limit))
        items = [card(db,row[0],row[1],prefer_n=native) for row in ids]
    details = catalog._filter_info(s,query,items)
    details["tag_labels"] = labels(catalog,details["tag_labels"])
    return dict(items=items, total=total, pages=pages, page=page, limit=limit, site=site, sort=sort,
                tags=list(s.tags), categories=list(s.categories), blacklist_tags=list(s.blacklist_tags),
                use_blacklist=s.use_blacklist, tag_mode=s.tag_mode, include_inactive=s.include_inactive,
                elapsed_ms=round((time.monotonic()-start)*1000), has_favorites=True,
                collector_identity=catalog.favorites.collector_identity(),
                **stats, **details, **({"folder_name":folder_name} if folder_name else {}))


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
    link = db.execute("""SELECT l.nid,l.mode,m.nid,p.reason,p.candidates,p.nid,s.value FROM (SELECT ? gid) g
            LEFT JOIN cx.links l USING(gid) LEFT JOIN cx.manual m USING(gid)
            LEFT JOIN cx.pairs p USING(gid)
            LEFT JOIN collected.app_settings s ON s.key='nh_link:'||g.gid""", (gid,)).fetchone()
    mapped, mode, manual, reason, candidates, automatic, saved = link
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
        # A background refresh may still expose the previous link snapshot. Use
        # the saved choice for navigation now, keeping counts and marks on that
        # snapshot until the index publishes both sides of the relationship.
        choice = int(saved) if saved and re.fullmatch(r"\d{1,12}", saved) else None
        if choice != manual:
            entry = {"reason": "选择已保存，正在等待跨站索引更新"}
            if choice is not None:
                entry["override"] = choice
                if automatic:
                    entry["id"] = automatic
            elif automatic and reason == "自动匹配" and not db.execute("""
                    SELECT 1 FROM cx.pairs WHERE nid=? AND gid<>?
                    UNION ALL SELECT 1 FROM collected.app_settings
                        WHERE key GLOB 'nh_link:*' AND value=?
                    UNION ALL SELECT 1 FROM collected.app_settings WHERE key=? LIMIT 1""",
                    (automatic, gid, str(automatic), f"nh_reject:{gid}:{automatic}")).fetchone():
                entry.update(id=automatic, reason="自动匹配")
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
    ) SELECT CAST(work AS INTEGER) AS gid,state,opened_count,first_opened_at,last_opened_at,state_updated_at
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
