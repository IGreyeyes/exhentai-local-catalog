"""Local author/group pages and summaries of actual, deduplicated reading records."""
import json
import time

import discovery_alerts as alerts
import dual_search
import personal_library as library


def value(query, key, default=""):
    return query.get(key,[default])[0]


def prepare_personal(db):
    dual_search.prepare_marks(db)
    db.execute("""CREATE TEMP TABLE live_folders AS SELECT CAST(coalesce(l.gid,m.work) AS INTEGER) AS work,
        max(m.added) AS added FROM collected.folder_works m
        LEFT JOIN cx.links l ON m.work<0 AND l.nid=-m.work GROUP BY 1""")
    db.execute("CREATE UNIQUE INDEX live_folders_work ON live_folders(work)")


def vocabulary(db):
    """Collect exact tags for the bounded work set. A tag shared by both editions counts once."""
    db.execute("CREATE TEMP TABLE vocabulary(work INTEGER, tag TEXT, PRIMARY KEY(work,tag)) WITHOUT ROWID")
    db.execute("""INSERT OR IGNORE INTO vocabulary
        SELECT w.work,t.name FROM works_in_view w CROSS JOIN gid_tid p ON p.gid=w.gid
        JOIN tag t ON t.id=p.tid""")
    db.execute("""INSERT OR IGNORE INTO vocabulary
        SELECT w.work,t.name FROM works_in_view w CROSS JOIN cx.native n ON n.id=w.nid
        CROSS JOIN json_each(n.terms) p CROSS JOIN cx.terms t ON t.id=p.value""")


def cards(cross, data):
    items = data["items"]
    data.update(tag_labels=dual_search.labels(cross.catalog,[t for i in items for t in i["tags"]]),
                collector_identity=cross.catalog.favorites.collector_identity(),
                ready=cross.state["ready"], pending=not cross.state["ready"] and bool(cross.index.info.get("total")))
    return data


def creator(cross, db, query):
    tag = library.creator_tag(value(query,"tag"))
    catalog = cross.catalog
    if tag not in catalog.tag_ids and tag not in cross.tags:
        raise ValueError("当前目录没有此作者或社团。可在「我的关注」管理已保存的关注。")
    filtering = value(query,"use_blacklist","1") != "0"
    site = "all" if cross.state["ready"] else "ex"
    selection = catalog.selection({"tag":[tag],"use_blacklist":["0"]},native=True)
    candidates, values = dual_search._candidates(catalog, db, selection, site)
    blocked = catalog.selection({}, allow_empty=True, native=True, apply_blacklist=filtering)
    where, params = dual_search._where(catalog, blocked, {}, "any")
    prepare_personal(db)
    db.execute(f"""CREATE TEMP TABLE works_in_view AS
        WITH c(gid,nid,mode) AS ({candidates})
        SELECT coalesce(c.gid,-c.nid) AS work,c.gid,c.nid,coalesce(g.posted,d.uploaded) AS posted,
            CAST(g.rating AS REAL) AS rating,f.favorite_count AS ex,d.favorites AS nh,
            coalesce(m.state,'none') AS state, s.work IS NOT NULL AS saved
        FROM c LEFT JOIN gallery g ON g.gid=c.gid LEFT JOIN nh.nh_details d ON d.id=c.nid
        LEFT JOIN collected.favorites f ON f.gid=c.gid
        LEFT JOIN live_marks m ON m.gid=coalesce(c.gid,-c.nid)
        LEFT JOIN live_folders s ON s.work=coalesce(c.gid,-c.nid)
        WHERE {where}""", (*values,*params))
    summary = dict(db.execute("""SELECT count(*) AS total,count(gid) AS ex,count(nid) AS nh,
        count(*) FILTER(WHERE gid IS NOT NULL AND nid IS NOT NULL) AS paired,
        round(avg(rating) FILTER(WHERE rating>0),2) AS rating,count(*) FILTER(WHERE rating>0) AS rated,
        min(posted) FILTER(WHERE posted>0) AS first,max(posted) AS latest,
        count(*) FILTER(WHERE state='watched') AS watched,
        count(*) FILTER(WHERE state='reading') AS reading,
        count(*) FILTER(WHERE state='ignored') AS ignored,
        count(*) FILTER(WHERE state IN ('none','planned')) AS unread,
        count(*) FILTER(WHERE saved) AS saved FROM works_in_view""").fetchone())
    summary["distribution"] = {}
    for field in ("ex","nh"):
        summary["distribution"][field] = list(db.execute(f"""SELECT count(*) FILTER(WHERE {field}<100),
            count(*) FILTER(WHERE {field} BETWEEN 100 AND 999),
            count(*) FILTER(WHERE {field} BETWEEN 1000 AND 9999),
            count(*) FILTER(WHERE {field}>=10000),count({field}) FROM works_in_view""").fetchone())
    vocabulary(db)
    languages = dict(db.execute("""SELECT tag,count(*) FROM vocabulary WHERE tag GLOB 'language:*'
                                GROUP BY tag ORDER BY count(*) DESC,tag"""))
    sort = value(query,"sort","newest")
    orders = {"newest":"posted DESC","oldest":"posted ASC NULLS LAST","favorites":"ex DESC",
              "nh_favorites":"nh DESC","rating":"rating DESC"}
    filters = {"all":"1","ex":"gid IS NOT NULL","nh":"nid IS NOT NULL",
               "both":"gid IS NOT NULL AND nid IS NOT NULL","watched":"state='watched'",
               "unread":"state IN ('none','planned')","reading":"state='reading'",
               "saved":"saved=1","ignored":"state='ignored'"}
    mode = value(query,"mode","all")
    if sort not in orders or mode not in filters:
        raise ValueError("请选择有效的作品范围和排序。")
    where, args = filters[mode], []
    if language := value(query,"language"):
        where += " AND work IN (SELECT work FROM vocabulary WHERE tag=?)"
        args.append(language)
    if text := value(query,"q").strip():
        where += """ AND (EXISTS(SELECT 1 FROM gallery g WHERE g.gid=w.gid AND
            instr(lower(coalesce(g.title,'')||' '||coalesce(g.title_jpn,'')),lower(?)))"""
        args.append(text)
        if cross.state["ready"]:
            where += """ OR EXISTS(SELECT 1 FROM nh.works n WHERE n.id=w.nid AND
                instr(lower(coalesce(n.title,'')||' '||coalesce(n.jp,'')),lower(?)))"""
            args.append(text)
        where += ")"
    sql = " FROM works_in_view w WHERE " + where
    total = db.execute("SELECT count(*)" + sql, args).fetchone()[0]
    pages = max(1,(total+23)//24)
    page = min(pages,max(1,int(value(query,"page","1"))))
    rows = db.execute("SELECT gid,nid" + sql + f" ORDER BY {orders[sort]},work DESC LIMIT 24 OFFSET ?",
                      (*args,(page-1)*24))
    items = [dual_search.card(db,gid,nid,prefer_n=mode=="nh") for gid,nid in rows]
    watched = db.execute("SELECT enabled,checked,error FROM collected.discovery_rules WHERE ref=?",(tag,)).fetchone()
    return dict(tag=tag, summary=summary, total=total, page=page, pages=pages, items=items, languages=languages,
                labels=dual_search.labels(catalog,[tag,*languages]), follow=dict(watched) if watched else None)


def statistics(cross, db, now=None):
    now = int(time.time()) if now is None else now
    prepare_personal(db)
    states = dict(db.execute("SELECT state,count(*) FROM live_marks WHERE state!='none' GROUP BY state"))
    summary = dict(db.execute("""SELECT coalesce(sum(opened_count),0) AS opens,
        count(*) FILTER(WHERE opened_count>0) AS opened,
        count(*) FILTER(WHERE last_opened_at BETWEEN ? AND ?) AS week,
        count(*) FILTER(WHERE last_opened_at BETWEEN ? AND ?) AS month,
        count(*) FILTER(WHERE state='watched' AND state_updated_at BETWEEN ? AND ?) AS finished,
        min(first_opened_at) AS first,max(last_opened_at) AS latest FROM live_marks""",
        (now-7*86400,now,now-30*86400,now,now-30*86400,now)).fetchone())
    summary["saved"] = db.execute("SELECT count(*) FROM live_folders").fetchone()[0]
    summary["following"] = db.execute("SELECT count(*) FROM collected.discovery_rules WHERE kind='creator'").fetchone()[0]
    db.execute("""CREATE TEMP TABLE works_in_view AS WITH selected(work) AS (
            SELECT gid FROM live_marks WHERE state IN ('reading','watched') OR opened_count>0 AND state!='ignored'
            UNION SELECT work FROM live_folders WHERE work NOT IN (SELECT gid FROM live_marks WHERE state='ignored'))
        SELECT work, CASE WHEN work>0 THEN work END AS gid,
            CASE WHEN work<0 THEN -work ELSE l.nid END AS nid FROM selected s LEFT JOIN cx.links l ON l.gid=s.work""")
    vocabulary(db)
    summary["samples"] = db.execute("SELECT count(DISTINCT work) FROM vocabulary").fetchone()[0]
    tops = {}
    for kind,where in (("authors","tag GLOB 'artist:*' OR tag GLOB 'group:*'"),
                       ("languages","tag GLOB 'language:*'"), ("tags","tag NOT GLOB 'artist:*' AND tag NOT GLOB 'group:*' AND tag NOT GLOB 'language:*' AND tag NOT GLOB 'category:*'")):
        tops[kind] = dict(db.execute(f"""SELECT tag,count(*) FROM vocabulary WHERE {where}
            GROUP BY tag ORDER BY count(*) DESC,tag LIMIT 12"""))
    return dict(summary=summary, states=states, tops=tops,
                labels=dual_search.labels(cross.catalog,[tag for group in tops.values() for tag in group]))


def read(cross, section, query):
    with cross.search_reader(cross.index.discovery_gate, True) as db:
        if section == "folders":
            work = int(value(query,"work")) if "work" in query else None
            return dict(folders=library.folders(db, work), ready=cross.state["ready"])
        if section == "rules":
            return dict(rules=alerts.rules(db))
        if section == "unread":
            if not db.execute("SELECT 1 FROM collected.discovery_events WHERE opened=0 LIMIT 1").fetchone():
                return dict(unread=0)
            return dict(unread=alerts.feed(cross,db,query,count_only=True))
        if section == "statistics":
            return statistics(cross,db)
        if section == "creator":
            result = creator(cross,db,query)
        elif section == "alerts":
            result = alerts.feed(cross,db,query)
        elif section == "recommendations":
            import recommendations
            result = recommendations.recommend(cross,db,query)
        else:
            raise ValueError("未知的个人资料页面。")
        return cards(cross,result)
