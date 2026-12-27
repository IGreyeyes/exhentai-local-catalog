"""Private saved filters and recent searches, stored with catalog preferences."""
import hashlib
import json
import re
import time
from urllib.parse import parse_qs, urlencode

from dual_search import RANGES, SITES, SORT, UPDATED, update_filters
from discovery_alerts import drop_filter


FIELDS = {"site","tag","tag_mode","title","sort","category","min_rating","include_inactive","folder",
          "use_blacklist","matching","complete","exclude_tag","exclude_set",*RANGES,*UPDATED}
SOURCES = {"ex":"E/EX","nh":"N 站","all":"双站全部","both":"双站均收录",
           "ex_only":"E/EX 未匹配","nh_only":"N 站未匹配"}
RECENT_LIMIT = 15


def _filters(catalog, raw):
    if not isinstance(raw,str):
        raise ValueError("请选择有效的搜索条件。")
    query = parse_qs(raw)
    if not set(query) <= FIELDS:
        raise ValueError("含有无法保存的搜索选项。")
    site,sort = query.get("site",["ex"])[0],query.get("sort",["newest"])[0]
    if site not in SITES or sort not in SORT:
        raise ValueError("请检查作品来源及排序方式。")
    s = catalog.selection(query,allow_empty=True,native=True)
    query.pop("exclude_set",None)
    query["exclude_tag"] = list(s.explicit_excluded_tags)
    query["tag"] = list(s.tags)
    summary = [SOURCES[site],s.title,*s.tags[:3],*s.categories[:2]]
    if "folder" in query:
        from personal_library import folder_scope
        with catalog.cross.connection(empty=True,temp=True) as db:
            summary.insert(0,"收藏夹 · "+folder_scope(db,query["folder"][0]))
    summary.extend(update_filters(query,int(time.time()))[2])
    if s.minimum_rating:
        label = "评分" if site == "ex" else "E/EX 评分"
        summary.append(f"{label} ≥ {s.minimum_rating:g}")
    if s.explicit_excluded_tags:
        summary.append(f"排除 {len(s.explicit_excluded_tags):,} 项")
    if query.get("complete")==["1"]:
        summary.append("资料完整")
    for key,label in (("ex","E"),("nh","N")):
        low,high = (query.get(key+k,[""])[0] for k in ("_min","_max"))
        if low or high:
            if any(v and not re.fullmatch("[0-9]{1,18}",v) for v in (low,high)) or low and high and int(low)>int(high):
                raise ValueError("请检查两站收藏数范围。")
            summary.append(f"{label} 收藏 {low or '0'}～{high or '不限'}")
    return query, " · ".join(filter(None,summary))


def _apply(catalog, value):
    query = json.loads(value)
    excluded = query.pop("exclude_tag",[])
    # Only short values travel in the URL. Rebuild an expired temporary set
    # from the actual tags, including those selected across many pages.
    if excluded:
        group = catalog.edit_exclusions({"add":excluded})
        if group["key"]:
            query["exclude_set"] = [group["key"]]
        else:
            query["exclude_tag"] = group["tags"]
    if not query.get("tag") and not query.get("title"):
        query.setdefault("site",["ex"])
    return urlencode(query,doseq=True)


def manage(catalog, payload):
    action = payload.get("action")
    # This connection watches data_version for changes by other connections.
    # Saving a history item here does not evict the pages we just prefetched.
    with catalog.cross.preferences() as db:
        row = db.execute("SELECT value FROM app_settings WHERE key='search_library'").fetchone()
        book = json.loads(row[0]) if row else {"enabled":True,"recent":[],"saved":[]}
        if action == "list" or action == "remember" and not book["enabled"]:
            return book
        if action in ("save","remember"):
            saved = action == "save"
            name = payload.get("name","")
            if not isinstance(name,str) or saved and not 1 <= len(name.strip()) <= 36:
                raise ValueError("请为方案填写 1～36 个字符的名称。")
            query,summary = _filters(catalog,payload.get("query"))
            value = json.dumps(query,ensure_ascii=False,sort_keys=True,separators=(",",":"))
            key = ("s" if saved else "r") + hashlib.sha256(value.encode()).hexdigest()
            items = book["saved" if saved else "recent"]
            if saved and any(r["id"]==key or r["name"]==name.strip() for r in items):
                raise ValueError("方案名称或筛选条件已收藏。请更换名称，或先移除原方案。")
            items[:] = [r for r in items if r["id"] != key]
            items.insert(0,dict(id=key,name=name.strip() if saved else "",summary=summary,
                                sort=query.get("sort",["newest"])[0],time=int(time.time())))
            db.execute("INSERT OR REPLACE INTO app_settings VALUES(?,?)", ("search:"+key,value))
            if not saved and len(items)>RECENT_LIMIT:
                db.execute("DELETE FROM app_settings WHERE key=?",("search:"+items.pop()["id"],))
        elif action in ("apply","remove"):
            key = payload.get("id")
            items = next((items for items in (book["saved"],book["recent"])
                          if any(row["id"]==key for row in items)),None)
            if items is None:
                raise ValueError("这组条件已删除，请重新打开列表。")
            if action == "apply":
                row = db.execute("SELECT value FROM app_settings WHERE key=?", ("search:"+key,)).fetchone()
                if not row:
                    raise ValueError("未找到筛选条件，请重新保存。")
                return {"query":_apply(catalog,row[0])}
            items[:] = [r for r in items if r["id"]!=key]
            drop_filter(db, key)
            db.execute("DELETE FROM app_settings WHERE key=?", ("search:"+key,))
        elif action == "clear":
            db.execute("DELETE FROM app_settings WHERE key GLOB 'search:r*'")
            book["recent"] = []
        elif action == "history" and type(payload.get("enabled")) is bool:
            book["enabled"] = payload["enabled"]
        else:
            raise ValueError("请选择有效的筛选方案操作。")
        db.execute("INSERT OR REPLACE INTO app_settings VALUES('search_library',?)",
                   (json.dumps(book,ensure_ascii=False),))
        return book
