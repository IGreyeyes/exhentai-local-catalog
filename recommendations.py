"""Bounded local retrieval, transparent scoring and private recommendation controls."""
from collections import Counter, defaultdict
import json
import math
import time

import dual_search
import personal_library as library
import rankings
from discovery import prepare_personal, value, vocabulary


DAY = 86400
AUTHORS = ("artist:", "group:")
BROAD = ("language:", "category:")
DEFAULTS = {"skip_watched":True, "skip_saved":True, "personalized":True}


def settings(db):
    row = db.execute("SELECT value FROM collected.app_settings WHERE key='recommendations'").fetchone()
    return {**DEFAULTS, **(json.loads(row[0]) if row else {})}


def chosen_tags(db):
    row = db.execute("SELECT value FROM collected.app_settings WHERE key='hot_tags'").fetchone()
    return json.loads(row[0]) if row else []


def feedback(cross, data):
    action = data.get("action")
    with cross.search_reader(cross.index.discovery_gate, True) as reader, cross.catalog.favorites.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if action == "reset":
            db.execute("DELETE FROM recommendation_feedback")
            db.execute("DELETE FROM app_settings WHERE key IN ('recommendations','hot_tags')")
            return dict(message="已清空推荐反馈并恢复默认选项。阅读记录、关注和收藏夹均保留。")
        if action == "tags":
            raw = data.get("tags")
            if not isinstance(raw,list) or len(raw)>12:
                raise ValueError("最多选择 12 个偏好标签。")
            tags = sorted(cross.catalog._resolve_tags(raw,native=True))
            if set(tags) & dual_search._native_terms(cross.catalog.favorites.get_tag_blacklist()):
                raise ValueError("偏好标签中含有黑名单标签，请先移除。")
            db.execute("INSERT OR REPLACE INTO app_settings VALUES('hot_tags',?)",(json.dumps(tags),))
            return dict(message=f"已保存 {len(tags)} 个偏好标签。" if tags else "已清空手动偏好，保留阅读和收藏记录。")
        if action == "settings":
            options = data.get("settings")
            if not isinstance(options,dict) or set(options) != set(DEFAULTS) or not all(type(v) is bool for v in options.values()):
                raise ValueError("请选择有效的推荐设置。")
            db.execute("INSERT OR REPLACE INTO app_settings VALUES('recommendations',?)", (json.dumps(options),))
            return dict(message="已保存推荐设置。")
        if action not in ("hide","less","undo"):
            raise ValueError("请选择有效的推荐反馈。")
        ids = library.aliases(*library.pair(reader,data.get("work")))
        if action == "undo":
            db.executemany("DELETE FROM recommendation_feedback WHERE work=?", [(i,) for i in ids])
            return dict(message="已撤销这部作品的推荐反馈。")
        db.execute("INSERT OR REPLACE INTO recommendation_feedback VALUES(?,?,?)",(ids[0],action,int(time.time())))
        return dict(message="已隐藏这部作品，并降低相似题材和作者的推荐权重。" if action=="less" else
                    "已从推荐中隐藏这部作品。")


def _features(db, keys):
    db.execute("CREATE TEMP TABLE works_in_view(work INTEGER PRIMARY KEY,gid INTEGER,nid INTEGER)")
    db.executemany("""INSERT OR IGNORE INTO works_in_view
        SELECT coalesce(l.gid,k),coalesce(l.gid,CASE WHEN k>0 THEN k END),
               coalesce(l.nid,CASE WHEN k<0 THEN -k END)
        FROM (SELECT ? AS k) LEFT JOIN cx.links l ON l.gid=k OR (l.nid=-k AND k<0)""",
        ((k,) for k in keys))
    vocabulary(db)
    tags = defaultdict(set)
    for work,tag in db.execute("SELECT work,tag FROM vocabulary"):
        tags[work].add(tag)
    db.execute("DROP TABLE vocabulary")
    return tags


def _profile(db, options, seed, preferred=()):
    authors, topics, habits, negative = (Counter() for _ in range(4))
    followed = set()
    if options["personalized"] and not seed:
        followed = {r[0] for r in db.execute("SELECT ref FROM collected.discovery_rules WHERE kind='creator'")}
        authors.update({t:8 for t in followed})
    signals = {}
    if seed:
        signals[seed] = 1
    elif options["personalized"]:
        # Count each edition once. Explicit saves outweigh a simple open.
        rows = db.execute("""WITH chosen(work,stamp,weight) AS (
            SELECT gid,max(coalesce(last_opened_at,0),coalesce(state_updated_at,0)),
                CASE state WHEN 'watched' THEN 3 WHEN 'reading' THEN 2 WHEN 'planned' THEN 1 ELSE 0 END
                + min(opened_count,4)*0.25 FROM live_marks WHERE state!='ignored'
            UNION ALL SELECT work,added,4 FROM live_folders WHERE work NOT IN
                (SELECT gid FROM live_marks WHERE state='ignored'))
            SELECT work,sum(weight) FROM chosen WHERE weight>0 GROUP BY work
            ORDER BY max(stamp) DESC,work DESC LIMIT 400""")
        signals = dict(rows)
    down = {r[0] for r in db.execute("""SELECT coalesce(l.gid,f.work) FROM collected.recommendation_feedback f
        LEFT JOIN cx.links l ON f.work<0 AND l.nid=-f.work WHERE action='less'
        ORDER BY changed DESC LIMIT 200""")}
    tagged = _features(db, set(signals) | down)
    for work in sorted(tagged):
        tags = tagged[work]
        for tag in sorted(tags):
            if work in down and not tag.startswith(BROAD):
                negative[tag] += 1
            elif work in signals:
                target = authors if tag.startswith(AUTHORS) else habits if tag.startswith(BROAD) else topics
                target[tag] += signals[work]
    for work,category,pages in db.execute("""SELECT w.work, g.category, g.filecount FROM works_in_view w
            JOIN gallery g ON g.gid=w.gid"""):
        if work in signals and work not in down:
            if category:
                habits["category:"+category.lower()] += signals[work]
            if pages:
                habits[_length(pages)] += signals[work]
    for tag in preferred:
        target = authors if tag.startswith(AUTHORS) else habits if tag.startswith(BROAD) else topics
        target[tag] += max(8,max(target.values(),default=0))
    db.execute("DROP TABLE works_in_view")
    return authors,topics,habits,negative,followed,len(signals)


def _length(pages):
    return "pages:"+("short" if pages<=24 else "medium" if pages<=60 else "long")


def _retrieve(cross, db, profile, seed):
    # Indexed posting lists supply relevant works even when they are years old.
    authors,topics,habits = profile[:3]
    pool = set()
    for dist,limit,per_tag in ((authors,16,90),(topics,14,70),(habits,3,45)):
        for tag,_ in dist.most_common(limit):
            if tag.startswith("pages:"):
                continue
            if tid := cross.catalog.tag_ids.get(tag):
                pool.update(r[0] for r in db.execute(
                    "SELECT gid FROM gid_tid WHERE tid=? ORDER BY gid DESC LIMIT ?",(tid,per_tag)))
            if cross.state["ready"]:
                pool.update(-r[0] for r in db.execute("""SELECT id FROM cx.postings WHERE
                    term=(SELECT id FROM cx.terms WHERE name=?) ORDER BY id DESC LIMIT ?""",(tag,per_tag)))
    if not seed:
        for sql in ("SELECT gid FROM gallery WHERE "+dual_search.ACTIVE.replace("g.","")+" ORDER BY posted DESC,gid DESC",
                    "SELECT gid FROM collected.favorites ORDER BY favorite_count DESC,gid DESC",
                    "SELECT gid FROM collected.favorites ORDER BY checked_at DESC,gid DESC"):
            pool.update(r[0] for r in db.execute(sql+" LIMIT 320"))
        if cross.state["ready"]:
            for order in ("ORDER BY uploaded DESC,id DESC",
                          "WHERE favorites IS NOT NULL ORDER BY favorites DESC,id DESC",
                          "WHERE checked_at IS NOT NULL ORDER BY checked_at DESC", "ORDER BY id DESC"):
                pool.update(-r[0] for r in db.execute("SELECT id FROM nh.nh_details "+order+" LIMIT 240"))
    return pool


def _growth(db, schema, key, amount, checked, now):
    if amount is None or not checked or not now-DAY <= checked <= now:
        return 0
    row = db.execute(f"""SELECT amount FROM {schema}.favorite_history
        WHERE id=? AND stamp BETWEEN ? AND ? ORDER BY stamp DESC LIMIT 1""",
        (key,checked-8*DAY,checked-7*DAY)).fetchone()
    return max(0,amount-row[0]) if row else 0


def _affinity(counter, tags):
    if not counter:
        return 0
    return min(1, sum(counter[tag] for tag in tags) / max(counter.values()))


def _score(row, tags, profile, growth, now, similar, names):
    authors,topics,habits,negative,followed,_ = profile
    author_hits = sorted(tags & authors.keys(), key=lambda t:(t not in followed,-authors[t],t))
    tag_hits = sorted(tags & topics.keys(), key=lambda t:(-topics[t],t))
    if similar and not (author_hits or tag_hits):
        return None
    reasons = []
    if author_hits:
        tag = author_hits[0]
        who = "作者" if tag.startswith("artist:") else "社团"
        prefix = "你关注的" if tag in followed else "同一" if similar else "常读或收藏的"
        reasons.append(prefix + who + " · "+names[tag])
    if tag_hits:
        shared = list(dict.fromkeys(names[t] for t in tag_hits))[:2]
        reasons.append(("共同标签" if similar else "偏好标签")+" · "+"、".join(shared))
    features = set(tags)
    if row["category"]:
        features.add("category:"+row["category"].lower())
    if row["pages"]:
        features.add(_length(row["pages"]))
    habit = _affinity(habits, features)
    heat = max(row["ex"] or 0, row["nh"] or 0)
    recent = bool(row["posted"] and now-30*DAY <= row["posted"] <= now)
    increase = max(growth)
    if increase:
        reasons.append(("E/EX" if increase == growth[0] else "N 站")+f" 约 7 天收藏增长 +{increase:,}")
    if recent:
        reasons.append("近 30 天发布")
    if habit and not (tag_hits or author_hits):
        reasons.append("符合常用语言、类型或篇幅")
    if heat and len(reasons)<2:
        reasons.append(("E/EX" if heat == row["ex"] else "N 站")+f" 收藏 {heat:,}")
    if not reasons:
        reasons.append("探索本地目录")
    # Never sum incomparable site counts. Unknown history contributes no growth.
    score = (30*_affinity(topics,tags) + 25*_affinity(authors,tags) + 20*habit
             + 10*min(1,math.log1p(heat)/math.log(10001))
             + 10*min(1,math.log1p(increase)/math.log(1001)) + 5*recent)
    if negative:
        score -= min(60,20*sum(negative[t] for t in tags))
    return score,reasons[:3]


def _hot_pool(db, ready, now, mode):
    """Source rising works even when they are neither recent nor all-time leaders."""
    signals = {}
    def offer(work, priority, reason, site, gain, stamp):
        if priority>signals.get(work,{}).get("priority",-1):
            signals[work] = dict(priority=priority,reason=reason,site=site,gain=gain,at=stamp)
    for site in (("ex","nh") if ready else ("ex",)):
        label = "N 站" if site=="nh" else "E/EX"
        if mode!="surge":
            for row in db.execute("""SELECT r.work,r.position,r.amount-r.baseline,r.cutoff,l.gid
                FROM collected.rank_entries r LEFT JOIN cx.links l ON ?='nh' AND l.nid=r.work
                WHERE r.site=? AND r.cutoff=(SELECT max(cutoff) FROM collected.rank_days
                    WHERE site=? AND cutoff BETWEEN ? AND ? AND positive>0)
                ORDER BY r.position LIMIT 1000""",(site,site,site,now-2*DAY,now)):
                key = (row[4] or -row[0]) if site=="nh" else row[0]
                offer(key,20-10*(row[1]-1)/1000,f"{label} 结算第 {row[1]} · +{row[2]:,}",site,row[2],row[3])
        if mode=="daily":
            continue
        for board in (("surge",) if mode=="surge" else ("surge","live","growth")):
            sql,args = rankings.rolling(site,board,1,now,0)
            rows = db.execute("SELECT * FROM ("+sql+") WHERE score>0 AND gain>0 ORDER BY score DESC,gid DESC,nid DESC LIMIT 500",args)
            for index,item in enumerate(rows):
                key = item["gid"] or -item["nid"]
                gain = item["gain"]
                if board=="surge":
                    reason = f"{label} 近 6 小时 +{gain:,} · 增速提升 {item['score']:.2f}/时"
                else:
                    reason = f"{label} 近 {6 if board=='live' else 24} 小时 +{gain:,}"
                priority = {"surge":25,"live":22,"growth":18}[board]*(1-index/1000)
                offer(key,priority,reason,site,gain,item["stamp"])
    return signals


def recommend(cross, db, query, now=None):
    now = int(time.time()) if now is None else now
    options = settings(db)
    mode = value(query,"mode","mix")
    if mode not in ("mix","hot","surge","daily"):
        raise ValueError("请选择有效的推荐范围。")
    seed, title = None, ""
    if "work" in query:
        mode = "mix"
        gid,nid = library.pair(db,int(value(query,"work")))
        seed = gid or -nid
        source = dual_search.card(db,gid,nid)
        title = source["title"] or source["title_jpn"] or str(seed)
    prepare_personal(db)
    saved_tags = chosen_tags(db)
    preferred = saved_tags if options["personalized"] and not seed else []
    profile = _profile(db,options,seed,preferred)
    labels = dual_search.labels(cross.catalog, [*profile[0],*profile[1]])
    names = {t:v["name"] if v["translated"] else t.partition(":")[2] for t,v in labels.items()}
    heat = _hot_pool(db,cross.state["ready"],now,mode) if mode!="mix" else {}
    pool = set(heat) if mode!="mix" else _retrieve(cross,db,profile,seed)
    features = _features(db,pool)
    hidden = {r[0] for r in db.execute("SELECT work FROM collected.recommendation_feedback")}
    blacklist = set(cross.catalog.favorites.get_tag_blacklist())
    blocked_n = dual_search._native_terms(blacklist)
    rows = db.execute(f"""SELECT w.*,coalesce(g.category,n.category) AS category,coalesce(g.filecount,n.pages) AS pages,
        coalesce(g.posted,d.uploaded) AS posted, f.favorite_count AS ex,d.favorites AS nh,
        f.checked_at AS ex_at,d.checked_at AS nh_at,m.state,s.work AS saved
        FROM works_in_view w LEFT JOIN gallery g ON g.gid=w.gid
        LEFT JOIN collected.favorites f ON f.gid=w.gid LEFT JOIN nh.nh_details d ON d.id=w.nid
        LEFT JOIN cx.native n ON n.id=w.nid LEFT JOIN live_marks m ON m.gid=w.work
        LEFT JOIN live_folders s ON s.work=w.work
        WHERE (w.gid IS NULL OR ({dual_search.ACTIVE}))
          AND (w.nid IS NULL OR n.available=1)""")
    ranked = []
    for row in rows:
        key,gid,nid = row["work"],row["gid"],row["nid"]
        if key == seed or key in hidden or nid and -nid in hidden:
            continue
        if row["state"] == "ignored" or options["skip_watched"] and row["state"] == "watched":
            continue
        if options["skip_saved"] and row["saved"] is not None:
            continue
        tags = features[key]
        if tags & blocked_n:
            continue
        growth = (_growth(db,"collected",gid,row["ex"],row["ex_at"],now),
                  _growth(db,"nh",nid,row["nh"],row["nh_at"],now))
        result = _score(row,tags,profile,growth,now,bool(seed),names)
        if result:
            score,reasons = result
            matches = sorted(tags.intersection(preferred))
            if matches:
                reasons.insert(0,"手动偏好 · "+"、".join(t.partition(":")[2] for t in matches[:2]))
            if key in heat:
                score = score*.7+heat[key]["priority"]+5*min(1,math.log1p(heat[key]["gain"])/math.log(1001))
                reasons.insert(0,heat[key]["reason"])
            reasons = list(dict.fromkeys(reasons))[:3]
            ranked.append((score, row["posted"] or 0, key, gid, nid, reasons))
    ranked.sort(reverse=True)
    ranked = ranked[:240]
    total = len(ranked)
    pages = max(1,(total+23)//24)
    page = min(pages,max(1,int(value(query,"page","1"))))
    items = []
    for score,_,_,gid,nid,reasons in ranked[(page-1)*24:page*24]:
        item = dual_search.card(db,gid,nid)
        item.update(reasons=reasons)
        if key in heat:
            item["heat"] = heat[key]
        items.append(item)
    return dict(items=items, settings=options, total=total, page=page, pages=pages,
                seed=seed, title=title, samples=profile[-1], following=len(profile[-2]),
                hidden=len(hidden),personalized=bool(profile[-1] or profile[-2] or preferred),
                mode=mode,preferred=saved_tags,hot_candidates=len(heat))
