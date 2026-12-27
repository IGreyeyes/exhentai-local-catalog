"""Read the indexed review queues without recalculating editions on every page."""
import json

import dual_search
from review_index import LABELS, REASONS


def filters(query):
    from app import like_literal
    from insights import identifier, value
    kind, sort = value(query, "kind", "pending"), value(query, "sort", "score")
    field = value(query, "field", "auto")
    grade, issue = value(query, "grade"), value(query, "issue")
    q = value(query, "q").strip()
    if (field not in ("auto","gid","nid","title") or grade and grade not in LABELS
            or issue and issue not in REASONS or len(q)>200):
        raise ValueError("请检查审核条件，关键词最多 200 个字符。")
    base = "cx.review r"
    clauses, args = [], []
    gid = "r.gid"
    if kind in ("pending","manual","auto","blocked"):
        clauses.append("r.kind=?")
        args.append(kind)
    elif kind == "alerts":
        clauses.append("r.alert=1")
    elif kind in ("gained","lost","flagged"):
        clauses.append(f"r.gid IN (SELECT gid FROM cx.review_changes WHERE {kind}=1)")
    elif kind=="matched":
        clauses.append("r.gid IN (SELECT gid FROM cx.links)")
    elif kind=="rejected":
        clauses.append("r.gid IN (SELECT gid FROM cx.rejected)")
    elif kind=="all":
        gid = "g.gid"
        base = "gallery g LEFT JOIN cx.review r ON r.gid=g.gid"
    else:
        raise ValueError("请选择匹配类型。")
    if (kind=="all" and field=="gid" and q and value(query,"detail")=="1"
            and sort=="score" and not value(query,"language") and not value(query,"artist")):
        # A removed E/EX work may still have a personal decision to review.
        base = "(SELECT gid FROM gallery WHERE gid=? UNION SELECT gid FROM cx.review WHERE gid=?) g LEFT JOIN cx.review r ON r.gid=g.gid"
        args.extend([identifier(q)]*2)
    if grade:
        clauses.append("r.grade=?")
        args.append(grade)
    if issue:
        clauses.append("instr(','||r.issues||',',?)>0")
        args.append(","+issue+",")
    for key,column in (("language","languages"),("artist","artists")):
        raw = value(query,key).strip().casefold()
        if raw:
            if len(raw)>100:
                raise ValueError("语言和作者分别最多 100 个字符。")
            if kind=="all":
                clauses.append(f"""(instr(r.{column},?)>0 OR EXISTS(
                    SELECT 1 FROM gid_tid gt JOIN tag t ON t.id=gt.tid
                    WHERE gt.gid=g.gid AND t.name LIKE ? ESCAPE '\\'))""")
                args.extend([raw, key+":%"+like_literal(raw)+"%"])
            else:
                clauses.append(f"instr(r.{column},?)>0")
                args.append(raw)
    if q:
        if field in ("gid","nid") or (field=="auto" and q.isascii() and q.isdigit()):
            num = identifier(q)
            if field=="nid":
                clauses.append(gid+" IN (SELECT gid FROM cx.evidence WHERE nid=?)")
                args.append(num)
            elif field=="auto":
                clauses.append(gid+" IN (SELECT ? UNION SELECT gid FROM cx.evidence WHERE nid=?)")
                args.extend((num,num))
            else:
                clauses.append(gid+"=?")
                args.append(num)
        else:
            if kind!="all":
                base += " JOIN gallery g ON g.gid=r.gid"
            clauses.append("(g.title LIKE ? ESCAPE '\\' OR g.title_jpn LIKE ? ESCAPE '\\')")
            args.extend(["%"+like_literal(q)+"%"]*2)
    orders = {"score":"r.score DESC", "risks":"r.score ASC",
              "posted":"g.posted DESC" if kind=="all" else "r.posted DESC",
              "ex_favorites":"f.favorite_count DESC", "nh_favorites":"d.favorites DESC",
              "id":""}
    if sort not in orders:
        raise ValueError("请选择有效的审核排序。")
    order = orders[sort] if kind!="all" or sort!="score" else ""
    extra = ""
    if sort=="ex_favorites":
        extra = " LEFT JOIN collected.favorites f ON f.gid="+gid
    if sort=="nh_favorites":
        extra = " LEFT JOIN nh.nh_details d ON d.id=r.nid"
    where = " WHERE "+" AND ".join(clauses) if clauses else ""
    return gid," FROM "+base,extra,where,tuple(args)," ORDER BY "+(order+"," if order else "")+gid+" DESC"


def _item(db, gid, kind):
    row = db.execute("""SELECT x.gid,g.title,g.title_jpn,g.filecount,g.posted,
        g.removed=0 AND g.replaced=0 AND g.expunged=0 AS active,
        f.favorite_count,f.checked_at,l.nid,l.mode,m.nid AS override,r.kind,r.grade,r.issues,
        r.alert,r.choices,r.nid AS preferred,p.reason,b.nid AS former
        FROM (SELECT ? gid) x LEFT JOIN gallery g USING(gid)
        LEFT JOIN collected.favorites f USING(gid) LEFT JOIN cx.review r USING(gid)
        LEFT JOIN cx.pairs p USING(gid) LEFT JOIN cx.lost b USING(gid)
        LEFT JOIN cx.links l USING(gid) LEFT JOIN cx.manual m USING(gid)""",(gid,)).fetchone()
    item = dict(row)
    item["tags"] = [t for t, in db.execute("""SELECT t.name FROM gid_tid gt JOIN tag t ON t.id=gt.tid
        WHERE gt.gid=? AND (t.name LIKE 'language:%' OR t.name LIKE 'artist:%' OR t.name LIKE 'group:%')
        ORDER BY t.name""",(gid,))]
    item["issues"] = list(filter(None,(item["issues"] or "").split(",")))
    item["warnings"] = [REASONS[i] for i in item["issues"]]
    item["label"] = LABELS.get(item["grade"],"无候选")
    item["candidates"] = []
    for nid,grade,issues,details,score,detected,rejected,owner in db.execute("""
        SELECT c.nid,c.grade,c.issues,c.details,c.score,c.detected,r.nid IS NOT NULL,
               (SELECT l.gid FROM cx.links l WHERE l.nid=c.nid AND l.gid<>c.gid)
        FROM cx.evidence c LEFT JOIN cx.rejected r ON r.gid=c.gid AND r.nid=c.nid
        WHERE c.gid=? ORDER BY c.nid=? DESC,c.score DESC,c.nid""",(gid,item["preferred"])):
        if (kind=="rejected") != bool(rejected) and kind!="detail":
            continue
        other = dual_search.native_info(db,nid) or dict(id=nid,title="当前目录未收录",status="unavailable")
        confidence = "高" if grade=="high" else "低" if grade in ("conflict","invalid") else "需核对"
        other.update(grade=grade,label=LABELS[grade],score=score,confidence=confidence,evidence=json.loads(details),
                     issues=list(filter(None,issues.split(","))),detected=bool(detected),owner=owner,rejected=bool(rejected))
        item["candidates"].append(other)
    if kind=="rejected":
        item["reason"] = "已否决的候选"
    elif item["override"] is not None:
        item["reason"] = ("已设为仅搜索" if not item["override"] else
                          "手动绑定" if item["nid"] else "手动编号未收录或有重复绑定")
    elif item["kind"]=="dismissed":
        item["reason"] = "候选已否决"
    elif item["former"]:
        item["reason"] = "原自动关联失效"
    elif item["grade"]=="multi":
        item["reason"] = "需逐部指定版本"
    elif item["mode"]=="auto":
        item["reason"] = "自动匹配"
    else:
        item["reason"] = "待确认" if item["kind"]=="pending" else item["label"]
    return item


def matches(cross,query):
    from insights import page_info, value
    kind = value(query,"kind","pending")
    gid,base,extra,where,args,order = filters(query)
    stamp = cross.version() if extra else ()
    with cross.search_reader(cross.index.review_gate,False) as db:
        view = db.execute("SELECT value FROM cx.meta WHERE key='view_id'").fetchone()[0]
        key = (view,base,where,args)
        counts = cross.review_cache
        if key not in counts:
            if len(counts)>128:
                counts.clear()
            counts[key] = db.execute("SELECT count(*)"+base+where,args).fetchone()[0]
        info = page_info(query,counts[key])
        limit,offset = info["limit"],(info["page"]-1)*info["limit"]
        # Keep a small window of adjacent IDs. Display data and changing readings
        # are read fresh even on a cached page.
        window_key = (key,order,stamp,limit)
        saved = counts.get(window_key)
        if saved and saved[0]<=offset and offset<saved[0]+len(saved[1]):
            start, ids = saved
        else:
            start = max(0,offset-limit)
            ids = [r[0] for r in db.execute("SELECT "+gid+base+extra+where+order+" LIMIT ? OFFSET ?",
                                            (*args,limit*5,start))]
            counts[window_key]=(start,ids)
        detail = "detail" if value(query,"detail")=="1" else kind
        items = [_item(db,g,detail) for g in ids[offset-start:offset-start+limit]]
        return dict(**info,items=items,view_id=view)
