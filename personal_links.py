"""Local-only match decisions. Never include these in public subscriptions."""
import json
import sqlite3
import link_history

from cross_catalog import manual_links, rejected_links


FORMAT = "ExCatalog.links"
MAX_BYTES = 16 * 1024 * 1024


def export(store):
    data = {"format": FORMAT, "version": 1, "bindings": sorted(manual_links(store).items()),
            "rejected": sorted(rejected_links(store))}
    raw = json.dumps(data, separators=(",", ":")).encode()
    if len(raw) > MAX_BYTES:
        raise ValueError("绑定文件超过 16 MiB，请使用完整备份迁移。")
    return raw, len(data["bindings"]) + len(data["rejected"])


def _pairs(rows, *, allow_zero=False):
    if not isinstance(rows, list):
        raise ValueError("个人绑定列表格式不正确。")
    for pair in rows:
        if (not isinstance(pair, list) or len(pair) != 2
                or any(type(v) is not int for v in pair)
                or not 0 < pair[0] <= 2**53-1
                or not (0 if allow_zero else 1) <= pair[1] <= 999999999999):
            raise ValueError("个人绑定中的作品编号无效。")
        yield tuple(pair)


def _merge(store, links, rejected, action):
    current = manual_links(store)
    denied = rejected_links(store)
    owners = {n:g for g,n in current.items() if n}
    additions = {}
    for gid,nid in links:
        if current.get(gid,nid) != nid or (nid and owners.get(nid,gid) != gid):
            raise ValueError(f"E/EX #{gid} 与已有绑定或文件中的其他选择冲突，未写入任何更改。")
        if gid not in current:
            additions[gid] = nid
            current[gid] = nid
            if nid:
                owners[nid] = gid
    if any(current.get(g) == n for g,n in rejected | denied):
        raise ValueError("同一对作品既被绑定又被否决，请先核对选择。未写入任何更改。")
    with store.connection() as db:
        changes = [(g,0,None,n) for g,n in additions.items()]
        changes.extend((g,n,None,1) for g,n in rejected-denied)
        batch = link_history.record(db,action,changes)
    return {"added":len(additions), "rejected":len(rejected-denied), "batch":batch}


def apply(cross, payload):
    action = payload.get("action")
    store = cross.catalog.favorites
    if action == "import" and set(payload) == {"action","data"}:
        data = payload["data"]
        if (not isinstance(data,dict) or set(data) != {"format","version","bindings","rejected"}
                or data["format"] != FORMAT or type(data["version"]) is not int or data["version"] != 1):
            raise ValueError("请选择本程序导出的个人绑定 JSON 文件。")
        links = _pairs(data["bindings"],allow_zero=True)
        result = _merge(store,links,set(_pairs(data["rejected"])),action)
    elif action in ("reject","restore","confirm") and set(payload) == {"action","pairs"}:
        pairs = list(_pairs(payload["pairs"]))
        if (not 1<=len(pairs)<=100 or len(set(pairs))!=len(pairs)
                or action=="confirm" and len({g for g,n in pairs})!=len(pairs)):
            raise ValueError("一次请选择 1～100 部不同作品，每部只能确认一个版本。")
        if action == "restore":
            if not set(pairs) <= rejected_links(store):
                raise ValueError("否决记录已变化，请刷新后重试。")
            with store.connection() as db:
                batch = link_history.record(db,action,[(g,n,1,None) for g,n in pairs])
            result = {"restored":len(pairs),"batch":batch}
        else:
            if cross.state["busy"]:
                raise ValueError("正在更新匹配，请等索引完成后重新核对。")
            with cross.connection() as db:
                for gid,nid in pairs:
                    if not db.execute("""SELECT 1 FROM cx.pairs p, json_each(p.candidates) j
                        WHERE p.gid=? AND j.value=? AND NOT EXISTS
                        (SELECT 1 FROM cx.rejected r WHERE r.gid=p.gid AND r.nid=j.value)""",
                        (gid,nid)).fetchone():
                        raise ValueError("候选版本已变化，请刷新后重新选择。")
                    if action == "confirm" and db.execute("""SELECT 1 FROM cx.links WHERE gid=? OR nid=?
                            UNION ALL SELECT 1 FROM cx.manual WHERE gid=?""",(gid,nid,gid)).fetchone():
                        raise ValueError("所选作品已有其他匹配，请先逐部核对。未保存本批选择。")
            result = (_merge(store,pairs,set(),action) if action == "confirm"
                      else _merge(store,[],set(pairs),action))
    elif action=="wrong" and set(payload)=={"action","pairs"}:
        pairs = list(_pairs(payload["pairs"]))
        if len(pairs)!=1 or cross.state["busy"]:
            raise ValueError("请在索引就绪后选择一对当前关联。")
        gid,nid = pairs[0]
        with cross.connection() as db:
            if not db.execute("""SELECT 1 FROM cx.links WHERE gid=? AND nid=?
                    UNION ALL SELECT 1 FROM cx.manual WHERE gid=? AND nid=?
                    UNION ALL SELECT 1 FROM cx.lost WHERE gid=? AND nid=?""",(gid,nid)*3).fetchone():
                raise ValueError("关联已变化，请重新核对。")
        with store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM app_settings WHERE key=?",(f"nh_link:{gid}",)).fetchone()
            if row and row[0]!=str(nid):
                raise ValueError("个人绑定已变化，请重新核对。")
            changes = [(gid,0,nid,None)] if row else []
            changes.append((gid,nid,None,1))
            result = dict(rejected=1,batch=link_history.record(db,action,changes))
    else:
        raise ValueError("请选择有效的个人绑定操作。")
    try:
        cross.override_changed()
    except (OSError, sqlite3.Error):
        cross.request()
        result["notice"] = "个人设置已保存，索引暂未更新，请稍后重新核对。"
    if not cross.state["ready"] or cross.state["busy"]:
        result["notice"] = "个人设置已保存，待跨站索引就绪后生效。"
    return result
