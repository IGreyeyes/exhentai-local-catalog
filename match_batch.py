"""Preview an immutable selection, then journal small, independently undoable commits."""
from collections import Counter
import json
import secrets
import sqlite3
import threading
import time

import link_history
import match_review
from edition_match import review_key
from personal_links import _pairs


CHUNK = 500


def selection(db, data):
    action = data.get("operation")
    if action not in ("confirm","reject") or set(data) - {"operation","view_id","pairs","filters","exclude"}:
        raise ValueError("请选择批量确认或否决。")
    pairs = list(_pairs(data.get("pairs",[])))
    explicit = dict(pairs)
    exclude = data.get("exclude",[])
    if (len(explicit)!=len(pairs) or not isinstance(exclude,list)
            or any(type(v) is not int or not 0<v<=2**53-1 for v in exclude)):
        raise ValueError("每部作品只能选择一个版本，请核对编号。")
    ignored = set(exclude)
    query = data.get("filters")
    if query is not None:
        if (not isinstance(query,dict) or query.get("kind")!="pending" or
                any(not isinstance(v,str) for v in query.values())):
            raise ValueError("按条件全选仅适用于待确认队列。")
        gid,base,_,where,args,_ = match_review.filters({k:[v] for k,v in query.items()})
        rows = db.execute(f"""SELECT {gid},r.nid,r.choices,r.grade"""+base+where,args)
    else:
        rows = ()
    chosen, skipped = [], Counter()
    for gid,nid,count,grade in rows:
        if gid in ignored or gid in explicit:
            continue
        if count!=1 or grade=="multi":
            skipped["需逐部指定版本"]+=1
        elif action=="confirm" and grade not in ("high","similar"):
            skipped["资料不足或存在差异"]+=1
        else:
            chosen.append((gid,nid))
    if explicit:
        # Validate every supplied pair in one set operation, including a selection
        # carried from another page. Never replace an existing manual decision.
        db.execute("CREATE TEMP TABLE selected(gid INTEGER PRIMARY KEY,nid INTEGER)")
        db.executemany("INSERT INTO selected VALUES(?,?)",pairs)
        bad = db.execute("""SELECT s.gid FROM selected s
            LEFT JOIN cx.review r ON r.gid=s.gid
            LEFT JOIN cx.evidence e ON e.gid=s.gid AND e.nid=s.nid
            LEFT JOIN cx.rejected d ON d.gid=s.gid AND d.nid=s.nid
            WHERE r.kind IS NOT 'pending' OR e.detected IS NOT 1 OR d.gid IS NOT NULL LIMIT 1""").fetchone()
        if bad:
            raise ValueError(f"E/EX #{bad[0]} 的候选已变化，请刷新后重新选择。")
        chosen.extend(pairs)
    if chosen:
        # A reverse collision can exist across pages or between explicit and
        # condition-selected rows. Neither direction gets an arbitrary winner.
        if action=="confirm":
            used = Counter(n for _,n in chosen)
            occupied = {r[0] for r in db.execute("""WITH candidates(nid) AS (SELECT value FROM json_each(?))
                SELECT nid FROM cx.links WHERE nid IN candidates UNION
                SELECT nid FROM cx.manual WHERE nid IN candidates""",(json.dumps(list(used)),))}
            valid = [(g,n) for g,n in chosen if used[n]==1 and n not in occupied]
            if len(valid)<len(chosen):
                skipped["N 站编号重复或已关联"]+=len(chosen)-len(valid)
            chosen = valid
    return chosen,dict(skipped)


def check_metadata(db, chosen):
    """A collector may commit new contenders between the preview and the next index tick."""
    seq = int(db.execute("SELECT value FROM cx.meta WHERE key='seq'").fetchone()[0])
    changes = db.execute("""SELECT d.id,w.title,w.jp FROM nh.nh_dirty d
        LEFT JOIN nh.works w ON w.id=d.id WHERE d.seq>?""",(seq,))
    rows = changes.fetchmany(1000)
    if not rows:
        return
    ids = {n for _,n in chosen}
    titles = set()
    for left,right in db.execute("""SELECT en,jp FROM cx.editions
            WHERE gid IN (SELECT value FROM json_each(?))""",(json.dumps([g for g,_ in chosen]),)):
        titles.update((left,right))
    titles.discard(None)
    while rows:
        if any(n in ids or review_key(en) in titles or review_key(jp) in titles for n,en,jp in rows):
            raise ValueError("所选作品或相近版本的资料已变化，请先更新匹配后重新预览。")
        rows = changes.fetchmany(1000)


class ReviewBatch:
    def __init__(self,cross):
        self.cross = cross
        self.plan = None
        self.thread = None
        self.cancel = threading.Event()
        self.state = dict(busy=False,phase="idle",message="")

    def status(self):
        return dict(self.state)

    def preview(self,data):
        cross = self.cross
        self.plan = None
        if self.state["busy"] or cross.state["busy"]:
            raise ValueError("审核或索引正在更新，请稍后重新预览。")
        with cross.search_reader(cross.index.review_gate,False) as db:
            view = db.execute("SELECT value FROM cx.meta WHERE key='view_id'").fetchone()[0]
            if data.get("view_id")!=view:
                raise ValueError("匹配已变化，请刷新列表后重新预览。")
            chosen,skipped = selection(db,data)
            if chosen:
                check_metadata(db,chosen)
        token = secrets.token_urlsafe(20)
        if chosen:
            self.plan = (token,time.monotonic()+600,view,data["operation"],chosen)
        return dict(preview_id=token if chosen else None, total=len(chosen), skipped=skipped,
                    explicit=len(data.get("pairs",[])),sample=chosen[:8])

    def start(self,data):
        cross = self.cross
        with cross.lock, cross.index.lock:
            if (self.state["busy"] or cross.closed or cross.state["busy"]
                    or cross.index.state["busy"] or cross.index.syncing):
                raise ValueError("请等待索引、目录或当前批次完成。")
            if set(data)=={"preview_id"}:
                if not self.plan or data["preview_id"]!=self.plan[0] or self.plan[1]<time.monotonic():
                    raise ValueError("预览已失效，请重新预览。")
                _,_,view,action,rows = self.plan
                if not cross.state["ready"] or view!=cross.view_id:
                    raise ValueError("匹配已变化，未保存本批操作。请重新预览。")
                with cross.connection() as db:
                    check_metadata(db,rows)
                batch = None
            elif set(data)=={"undo"} and type(data["undo"]) is int and 0<data["undo"]<2**63:
                action,batch = "undo",data["undo"]
                with cross.catalog.favorites.connection() as db:
                    rows = [r[0] for r in db.execute("""SELECT DISTINCT gid FROM link_edits
                         WHERE batch=? AND undone=0 ORDER BY gid""",(batch,))]
                if not rows:
                    raise ValueError("本批没有可撤销的选择。")
            else:
                raise ValueError("请选择预览结果或要撤销的批次。")
            self.plan = None
            self.cancel.clear()
            self.state = dict(busy=True,phase="running",operation=action,job=secrets.token_hex(12),
                              batch=batch,total=len(rows),done=0,changed=0,conflicts=0,examples=[],
                              message="正在撤销个人选择…" if action=="undo" else "正在分批保存个人选择…")
            cross.index.indexing = True
            self.thread = threading.Thread(target=self._run,args=(action,rows,batch),daemon=True,name="match-review")
            self.thread.start()
            return self.status()

    def stop(self,job):
        if self.state["busy"]:
            if job!=self.state["job"]:
                raise ValueError("批次已更换，当前任务未取消。")
            if self.state["phase"]=="applying":
                return self.status()
            self.cancel.set()
            self.state.update(phase="cancelling",message="正在取消，已提交的部分可以在历史中撤销。")
        return self.status()

    def close(self):
        self.cancel.set()
        if self.thread:
            self.thread.join()

    def _run(self,action,rows,batch):
        store = self.cross.catalog.favorites
        state = self.state
        failed = False
        try:
            for start in range(0,len(rows),CHUNK):
                if self.cancel.is_set():
                    break
                chunk = rows[start:start+CHUNK]
                with store.connection() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if action=="undo":
                        count,skipped = link_history.undo_chunk(db,batch,chunk)
                    else:
                        if not batch:
                            batch = link_history.begin(db,action,len(rows))
                        changes = [(g,0,None,n) if action=="confirm" else (g,n,None,1) for g,n in chunk]
                        link_history.record(db,action,changes,batch=batch)
                        count,skipped = len(chunk),[]
                state.update(batch=batch,done=start+len(chunk),changed=state["changed"]+count,
                             conflicts=state["conflicts"]+len(skipped),examples=(state["examples"]+skipped)[:5])
            if batch and action!="undo":
                with store.connection() as db:
                    db.execute("UPDATE link_batches SET state=? WHERE id=?",
                               ("done" if state["done"]==len(rows) else "cancelled",batch))
        except (sqlite3.Error,OSError,ValueError):
            failed = True
        finally:
            partial = state["done"]<len(rows)
            phase = "error" if failed else "cancelled" if partial else "done"
            text = ("写入失败，请检查资料库占用、权限和磁盘空间。" if failed else
                    "已取消。" if partial else "")
            verb = {"undo":"撤销","confirm":"确认","reject":"否决"}[action]
            text += f"已{verb} {state['changed']:,} 部，共选中 {len(rows):,} 部。"
            if state["conflicts"]:
                text += f" {state['conflicts']:,} 部存在后续改动或编号占用，已跳过。示例 #"+"、#".join(map(str,state["examples"]))+"。"
            if state["changed"]:
                state.update(phase="applying",message="正在刷新关联及审核队列…")
                try:
                    self.cross.override_changed()
                    if not self.cross.state["ready"]:
                        text += " 索引就绪后生效。"
                except (sqlite3.Error,OSError,ValueError):
                    self.cross.request()
                    text += " 个人选择已保存，索引刷新结果暂时无法确认，请更新匹配后核对。"
                    phase = "warning"
            if action!="undo" and state["changed"]:
                text += " 可在操作历史中撤销。"
            with self.cross.lock:
                self.cross.index.indexing = False
                state.update(busy=False,phase=phase,message=text)
