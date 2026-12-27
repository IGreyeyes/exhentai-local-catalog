"use strict";
(() => {
  if(location.pathname.split("/")[1]!=="matches")return;
  const $=id=>document.getElementById(id);
  const {get,create,fmt,date}=window.catalogTrends;
  const {button,note,post,waitBatch,exNames,nhNames}=window.matchReview;
  const setting="excatalog.review.v1";
  const fields=["kind","field","q","issue","language","artist","sort"];
  const labels={high:"高可信",similar:"高度相似",multi:"多版本冲突",missing:"资料不足",pages:"页数差异",conflict:"版本冲突",invalid:"关联失效"};
  const menu=document.querySelector(".review-menu");
  const feedback=$("decision-note"),preview=$("preview-review"),historyBox=$("history-review");
  const selection=new Map(),excluded=new Set();
  let all=false,grade="",page=1,state={},data,applied,loading,initial=true,restoreY=0;
  let polling=0,timer,indexAction=false,saving=false,batch,plan,posting=false;
  const kind=()=>$("match-kind").value;
  function filters(){
    const query={grade};
    for(const key of fields)query[key]=$("match-"+key).value.trim();
    query.language=({中文:"chinese",日语:"japanese",英语:"english",韩语:"korean"})[query.language]||query.language;
    return query;
  }
  function restore(){
    let last;
    try{last=JSON.parse(localStorage.getItem(setting))}catch{}
    if(last?.filters){
      for(const key of fields){
        const target=$("match-"+key);
        if(typeof last.filters[key]==="string"&&(!target.options||[...target.options].some(o=>o.value===last.filters[key])))target.value=last.filters[key];
      }
      grade=Object.hasOwn(labels,last.filters.grade)?last.filters.grade:"";
      page=Number.isSafeInteger(last.page)?Math.max(1,last.page):1;
      restoreY=Number(last.scroll)||0;
    }
    const params=new URLSearchParams(location.search);
    for(const key of ["gid","nid"])if(params.has(key)){
      reset();$("match-kind").value="all";$("match-field").value=key;
      $("match-q").value=params.get(key);
    }
  }
  function remember(){
    if(!applied||!data)return;
    try{localStorage.setItem(setting,JSON.stringify({filters:applied,page,scroll:window.scrollY}))}catch{}
  }
  function reset(){
    $("match-form").reset();grade="";page=1;restoreY=0;
  }
  function fail(el,e){
    if(e.name!=="AbortError")note(el,e.name==="TimeoutError"?"读取超时，请重试。":e.message,true);
  }
  function renderGrades(){
    const counts=kind()==="pending"?state.grades:null;
    const chips=[];
    for(const [id,title] of Object.entries({"":"全部分组",...labels})){
      if(id==="invalid"&&kind()==="pending")continue;
      const chip=button(title,()=>{grade=id;search()},"grade-chip "+id);
      chip.setAttribute("aria-pressed",String(id===grade));
      if(counts&&id)chip.append(create("span","",fmt(counts[id]||0)));
      chips.push(chip);
    }
    $("grade-strip").replaceChildren(...chips);
  }
  function queue(key){
    reset();$("match-kind").value=key;search();
  }
  function renderMetrics(){
    const values=[["pending","待确认",state.pending],["alerts","需复查",state.alerts],["matched","已匹配",state.matched],
      ["auto","自动匹配",state.automatic],["manual","手动绑定",state.queues?.manual??state.manual]];
    $("index-metrics").replaceChildren(...values.map(([key,title,n])=>{
      const b=button("",()=>queue(key),"queue-metric "+key);
      b.setAttribute("aria-pressed",String(key===kind()));
      b.append(create("span","",title),create("strong","",fmt(state.ready?n:null)));
      return b;
    }));
    const coverage=$("index-coverage");coverage.replaceChildren();
    if(state.ready){
      for(const [label,total] of [["E/EX",state.ex],["N 站",state.nh]]){
        const rate=total?100*state.matched/total:0;
        const b=button("",()=>queue("matched"),"coverage-meter");
        const bar=create("progress");bar.max=100;bar.value=rate;
        bar.setAttribute("aria-label",label+" 匹配率");
        b.append(create("span","",label+" 匹配率"),bar,create("b","",rate.toFixed(1)+"%"));
        b.title=fmt(state.matched)+" / "+fmt(total)+" 部，查看已匹配";
        coverage.append(b);
      }
    }
    $("index-changes").replaceChildren();
    if(state.ready&&state.changes){
      $("index-changes").append("上次复核");
      for(const [key,label] of [["gained","新增"],["lost","失效"],["flagged","新增复查"]]){
        $("index-changes").append(button(label+" "+fmt(state.changes[key]),()=>queue(key),"review-link"));
      }
    }
    renderGrades();
  }
  function renderIndex(s){
    const before=state;state=s;
    const bar=$("index-bar");
    $("update-index").textContent=s.resumable?"继续建索引":"更新匹配";
    $("update-index").disabled=$("rebuild-index").disabled=s.busy||!s.nh_total||!!batch;
    $("stop-index").hidden=!s.busy;$("stop-index").disabled=s.phase==="cancelling";
    bar.hidden=!s.busy;
    if(s.total){bar.max=s.total;bar.value=s.done}else bar.removeAttribute("value");
    const progress=s.busy&&s.total?" "+fmt(s.done)+" / "+fmt(s.total):"";
    const done=s.ready&&!s.busy&&s.phase==="done";
    note($("index-live"),done?"上次更新 "+date(s.updated)+" · 本次核对 "+fmt(s.rechecked??0)+" 部":s.message+progress,s.phase==="error");
    if(!s.nh_total){
      for(const [label,url] of [["准备 N 站目录","/nh-collector"],["在线同步","/maintenance#cloud-sync-section"]]){
        const a=create("a","",label);a.href=url;$("index-live").append(" ",a);
      }
    }
    if(s.view_id!==before.view_id||s.ready!==before.ready||!before.phase)renderMetrics();
    if(s.ready&&initial&&!loading)load(page);
    else if(s.ready&&!s.busy&&!saving&&!loading&&data&&s.view_id!==data.view_id&&!document.querySelector("dialog[open]")){
      if(all||selection.size)note($("match-note"),"索引已有变化。请重新查找并核对所选版本，再提交批量操作。",true);
      else load(page);
    }
    if(indexAction&&!s.busy){note($("index-note"),s.message,s.phase==="error");indexAction=false}
    if(!s.ready&&!s.busy&&!s.nh_total){
      $("match-items").replaceChildren();$("review-bulk").hidden=true;
      note($("match-note"),"准备 N 站目录后即可审核匹配。");
    }
  }
  async function poll(){
    clearTimeout(timer);
    const seq=++polling;
    try{
      const s=await get("/api/cross/review",AbortSignal.timeout(10000));
      if(seq===polling)renderIndex(s);
    }catch{
      if(seq===polling)note($("index-live"),"索引状态暂时无法确认，正在重试。",true);
    }finally{if(seq===polling)timer=setTimeout(poll,state.busy?1100:10000)}
  }
  async function update(action){
    menu.open=false;
    if(action==="rebuild"&&!confirm("重建两站标题和审核索引？原有手动绑定、否决和阅读状态将保留。")){
      note($("index-note"),"已取消重建，原索引保留。");return;
    }
    ++polling;clearTimeout(timer);
    note($("index-note"),action==="cancel"?"正在请求取消…":"正在提交索引更新…");
    try{
      await post("cross/index",{action});
      indexAction=true;
      note($("index-note"),action==="cancel"?"已请求取消，正在等待本次更新结束。":"已启动，正在核对版本…");
    }catch(e){fail($("index-note"),e)}
    poll();
  }
  $("update-index").onclick=()=>update("update");
  $("rebuild-index").onclick=()=>update("rebuild");
  $("stop-index").onclick=()=>update("cancel");
  document.addEventListener("click",event=>{if(!menu.contains(event.target))menu.open=false});
  function choice(item){
    if(selection.has(item.gid))return selection.get(item.gid);
    if(all&&!excluded.has(item.gid)&&item.choices===1&&item.grade!=="multi")return item.preferred;
    return null;
  }
  function refreshSelection(){
    const n=all?Math.max(0,(data?.total||0)-excluded.size):selection.size;
    $("selection-count").textContent=all?"已选范围 "+fmt(n)+" 部 · 以预览为准":"已选 "+fmt(n)+" 部";
    $("clear-selection").disabled=saving||!(all||selection.size);
    $("confirm-selection").disabled=$("reject-selection").disabled=saving||!n;
    $("select-page").disabled=$("select-all").disabled=saving||!data?.total;
    for(const box of $("match-items").querySelectorAll(".pick-version")){
      const row=data.items.find(i=>i.gid===Number(box.dataset.gid));
      box.checked=!!row&&choice(row)===Number(box.value);
      box.closest(".review-row").classList.toggle("selected",!!row&&!!choice(row));
    }
  }
  function clear(){
    selection.clear();excluded.clear();all=false;refreshSelection();
  }
  $("clear-selection").onclick=()=>{clear();note(feedback,"已取消全部选择。")};
  $("select-page").onclick=()=>{
    let count=0;
    for(const i of data.items){
      if(i.choices===1&&["high","similar"].includes(i.grade)){
        selection.set(i.gid,i.preferred);excluded.delete(i.gid);count++;
      }
    }
    refreshSelection();
    note(feedback,"本页选中 "+fmt(count)+" 部唯一的高可信或高度相似候选。其余请核对后逐部勾选。");
  };
  $("select-all").onclick=()=>{
    all=true;excluded.clear();refreshSelection();
    note(feedback,"已选中当前条件下的全部 "+fmt(data.total)+" 部。未指定版本的多候选作品会跳过。批量确认只自动选取唯一的高可信或高度相似候选，逐部勾选的版本会另行计入。");
  };
  function choose(gid,nid,checked){
    if(checked){selection.set(gid,nid);excluded.delete(gid)}
    else{selection.delete(gid);if(all)excluded.add(gid)}
    refreshSelection();
  }
  async function operate(text,work){
    if(saving)return;
    saving=true;refreshSelection();
    $("match-items").inert=$("review-bulk").inert=$("match-form").inert=true;
    for(const key of ["export-decisions","import-decisions","show-history"])$(key).disabled=true;
    note(feedback,text);
    if(feedback.getBoundingClientRect().top<65||feedback.getBoundingClientRect().top>innerHeight-60)
      $("review-list-start").scrollIntoView({block:"start"});
    try{await work()}catch(e){fail(feedback,e)}
    finally{
      saving=false;refreshSelection();
      $("match-items").inert=$("review-bulk").inert=$("match-form").inert=false;
      for(const key of ["export-decisions","import-decisions","show-history"])$(key).disabled=false;
    }
  }
  async function reload(){
    clear();await load(page);await poll();
  }
  function result(message,batchId,bad=false){
    note(feedback,message,bad);
    if(batchId)feedback.append(" ",button("撤销这次操作",()=>undo(batchId),"review-link"));
  }
  function batchProgress(s){
    batch=s;$("batch-state").hidden=false;
    $("batch-bar").max=s.total;$("batch-bar").value=s.done;
    note($("batch-live"),s.message+" "+fmt(s.done)+" / "+fmt(s.total));
    $("batch-cancel").disabled=s.phase!=="running";
  }
  async function monitor(s){
    try{
      const done=await waitBatch(s,batchProgress);
      result(done.message,done.operation!=="undo"&&done.changed?done.batch:null,done.conflicts||done.phase!=="done");
      await reload();
    }finally{batch=null;$("batch-state").hidden=true;poll()}
  }
  $("batch-cancel").onclick=async()=>{
    if(!batch)return;
    $("batch-cancel").disabled=true;
    note(feedback,"正在请求取消，已提交的部分将保留。");
    try{await post("cross/batch",{cancel:batch.job})}
    catch(e){fail(feedback,e)}
  };
  function showPreview(operation){
    operate("正在核对两站编号和已有关联…",async()=>{
      if(!data||!data.view_id)throw Error("请先读取待确认列表。");
      const payload={operation,view_id:data.view_id,pairs:[...selection]};
      if(all){payload.filters=applied;payload.exclude=[...excluded]}
      plan=await post("cross/preview",payload);
      const verb=operation==="confirm"?"确认匹配":"否决候选";
      $("preview-title").textContent=verb+" · "+fmt(plan.total)+" 部";
      const body=$("preview-body");
      body.replaceChildren(create("p","",operation==="confirm"?"确认后合并显示两站阅读状态和点开次数。原始阅读记录会保留。":"只否决所选版本，其他候选仍可继续审核。"));
      for(const [reason,n] of Object.entries(plan.skipped))body.append(create("p","proof-warning","跳过 "+fmt(n)+" 部 · "+reason));
      if(plan.total){
        body.append(create("h3","",plan.total>8?"本批前 8 对作品":"本批选择"));
        for(const [g,n] of plan.sample)body.append(create("div","preview-pair","E/EX #"+g+"     →     N #"+n));
        body.append(create("p","proof-summary","执行时可以取消，已保存的部分可从操作历史撤销。"));
      }else body.append(create("p","proof-summary","没有可执行的选择。请逐部指定版本或调整筛选条件。"));
      $("apply-preview").disabled=!plan.total;
      $("apply-preview").textContent=verb+"（"+fmt(plan.total)+"）";
      note(feedback,"预览完成，等待确认。");preview.showModal();
    });
  }
  $("confirm-selection").onclick=()=>showPreview("confirm");
  $("reject-selection").onclick=()=>showPreview("reject");
  $("dismiss-preview").onclick=()=>preview.close();
  preview.onclose=()=>{if(!posting)note(feedback,"已取消批量操作，选择仍保留。");posting=false};
  $("apply-preview").onclick=()=>{
    if(!plan?.preview_id||saving)return;
    posting=true;preview.close();
    operate("正在提交已预览的选择…",async()=>monitor(await post("cross/batch",{preview_id:plan.preview_id})));
  };

  function showRow(item){
    const row=create("article","review-row");
    row.dataset.gid=item.gid;
    const header=create("header","review-row-head");
    header.append(create("span","proof-grade "+(item.grade||""),item.label));
    if(item.reason&&item.reason!==item.label&&item.reason!=="待确认"&&item.kind!=="pending")header.append(create("span","",item.reason));
    if(item.candidates.length>1)header.append(create("span","",fmt(item.candidates.length)+" 个候选"));
    const warnings=item.warnings.filter(w=>![item.reason,item.label,"多个相近版本"].includes(w));
    if(warnings.length)header.append(create("span","row-reason",warnings.join(" · ")));
    const versions=create("div","review-versions");
    const open=nid=>{
      const position=data.items.findIndex(i=>i.gid===item.gid);
      const seen=new Set(data.items.slice(0,position+1).map(i=>i.gid));
      let remaining=data.items.slice(position+1).map(i=>i.gid);
      let cursor=page;
      window.matchReview.open(item.gid,{
        nid,onBrowse:()=>{if(cursor!==data.page)load(cursor,false,true)},onChange:(message,id)=>operate("正在刷新匹配…",async()=>{result(message||"个人选择已保存。",id);await reload()}),
        next:async()=>{
          while(!remaining.length){
            // Completed decisions can pull rows from the next page into this one.
            const params=new URLSearchParams({...applied,page:cursor,limit:20});
            const following=await get("/api/cross/matches?"+params);
            if(following.page<cursor)return null;
            remaining=following.items.map(i=>i.gid).filter(id=>!seen.has(id));
            if(!remaining.length){
              if(cursor>=following.pages)return null;
              cursor++;
            }
          }
          const id=remaining.shift();
          seen.add(id);
          page=cursor;
          return id;
        }
      });
    };
    header.append(button("对比与纠错",()=>open(applied.kind==="rejected"?item.candidates[0]?.id:item.preferred),"review-compare"));
    const ex=create("div","review-work");
    const eLine=create("div","review-id","E/EX #"+item.gid);
    eLine.append(create("span","","收藏 "+fmt(item.favorite_count)));
    ex.append(eLine,create("h3","",item.title||item.title_jpn||"目录未收录"),
      create("p","",[item.filecount?fmt(item.filecount)+" 页":"缺少页数",exNames(item,"language"),exNames(item,"artist"),
        item.posted?date(item.posted,true):""].filter(Boolean).join(" · ")));
    const choices=create("div","review-options");
    for(const n of item.candidates){
      const option=create("div","review-choice"),work=create("div","review-work");
      const meta=create("div","review-id native");
      const link=create("a","","N #"+n.id+" ↗");link.href="https://nhentai.net/g/"+n.id+"/";
      link.target="_blank";link.rel="noopener noreferrer";
      meta.append(link,create("span","","收藏 "+fmt(n.favorites)));
      work.append(meta,button(n.title||n.jp||"当前目录未收录",()=>open(n.id),"review-name"),
        create("p","",[n.pages?fmt(n.pages)+" 页":"缺少页数",nhNames(n,"lang"),nhNames(n,"artist"),n.label].filter(Boolean).join(" · ")));
      const clicks=create("div","review-picks");
      if(item.kind==="pending"&&n.detected&&!n.rejected){
        const label=create("label","pick-label"),box=create("input","pick-version");
        box.type="checkbox";box.value=n.id;box.dataset.gid=item.gid;
        box.setAttribute("aria-label","勾选 E/EX "+item.gid+" 与 N "+n.id);
        box.onchange=()=>choose(item.gid,n.id,box.checked);
        label.append(box,"勾选");clicks.append(label);
      }
      if(n.rejected){
        clicks.append(button("撤销否决",()=>operate("正在恢复候选…",async()=>{
          const saved=await post("cross/decisions",{action:"restore",pairs:[[item.gid,n.id]]});
          result("已撤销 E/EX #"+item.gid+" 与 N #"+n.id+" 的否决。"+(saved.notice||""),saved.batch);
          await reload();
        }),"review-link"));
      }else if(item.nid===n.id)clicks.append(create("span","active-link","当前关联"));
      else clicks.append(button("核对",()=>open(n.id),"review-link"));
      option.append(work,clicks);choices.append(option);
    }
    if(!item.candidates.length)choices.append(create("span","review-unknown","暂无候选，可在对比窗口输入 N 站编号。"));
    versions.append(ex,choices);row.append(header,versions);
    return row;
  }
  function search(){
    if(saving)return;
    if(selection.size||all){clear();note(feedback,"已按新条件查找，原选择已清除。")}
    if(grade==="invalid"&&kind()==="pending")grade="";
    renderMetrics();load(1,true);
  }
  async function load(n,newFilters=false,scroll=false){
    loading?.abort();
    const request=loading=new AbortController();
    const query=newFilters||!applied?filters():applied;
    note($("match-note"),"正在读取候选作品…");
    $("match-items").setAttribute("aria-busy","true");
    $("match-items").inert=$("review-bulk").inert=true;
    $("match-pages").hidden=$("review-jump").hidden=true;
    try{
      const fresh=await get("/api/cross/matches?"+new URLSearchParams({...query,page:n,limit:20}),request.signal);
      if(request.signal.aborted)return;
      if(data&&data.view_id!==fresh.view_id&&(selection.size||all)){
        clear();note(feedback,"索引已变化，原选择已清除，请核对新候选后重新选择。",true);
      }
      data=fresh;page=data.page;applied=query;
      $("match-items").replaceChildren(...data.items.map(showRow));
      $("review-bulk").hidden=query.kind!=="pending"||!data.total;
      refreshSelection();
      note($("match-note"),data.total?"共 "+fmt(data.total)+" 部 · 每页 20 部"+
        (query.sort==="nh_favorites"?" · 按首选候选的收藏数排序":""):"没有符合条件的作品。可选择「全部 E/EX 作品」手动查找。");
      $("match-pages").hidden=$("review-jump").hidden=data.pages<=1;
      $("match-page").textContent=fmt(page)+" / "+fmt(data.pages);
      $("review-page").value=page;$("review-page").max=data.pages;$("review-pages").textContent="/ "+fmt(data.pages);
      $("match-prev").disabled=$("prev-bottom").disabled=page<=1;
      $("match-next").disabled=$("next-bottom").disabled=page>=data.pages;
      if(initial&&restoreY&&!newFilters)window.scrollTo(0,restoreY);
      else if(scroll)$("review-list-start").scrollIntoView({block:"start"});
      initial=false;remember();
    }catch(e){
      if(request.signal.aborted)return;
      fail($("match-note"),e);
      $("match-note").append(" ",button("重试",()=>load(n,newFilters,scroll),"review-link"));
      if(newFilters){data=null;$("match-items").replaceChildren();$("review-bulk").hidden=true}
    }finally{
      if(loading===request){
        loading=null;$("match-items").removeAttribute("aria-busy");
        $("match-items").inert=$("review-bulk").inert=saving;
      }
    }
  }
  $("match-kind").onchange=$("match-sort").onchange=$("match-issue").onchange=search;
  $("match-form").onsubmit=e=>{e.preventDefault();search()};
  $("reset-review").onclick=()=>{reset();search();note(feedback,"已重置审核条件。")};
  $("prev-bottom").onclick=$("match-prev").onclick=()=>load(page-1,false,true);
  $("next-bottom").onclick=$("match-next").onclick=()=>load(page+1,false,true);
  $("review-jump").onsubmit=e=>{e.preventDefault();load(Number($("review-page").value),false,true)};
  window.addEventListener("pagehide",remember);
  document.addEventListener("visibilitychange",()=>{if(document.hidden)remember()});
  const verbs={confirm:"确认匹配",reject:"否决候选",restore:"撤销否决",bind:"手动绑定",wrong:"标记错误",reset:"恢复自动",block:"仅搜索",import:"导入个人选择"};
  let historyPage=1,historySerial=0;
  function undo(id){
    if(!confirm("撤销第 "+id+" 批尚未恢复的选择？有后续修改或编号占用的作品会跳过。")){
      note(historyBox.open?$("history-result"):feedback,"已取消撤销，个人选择未改变。");return;
    }
    if(historyBox.open)historyBox.close();
    operate("正在撤销第 "+id+" 批选择…",async()=>monitor(await post("cross/batch",{undo:id})));
  }
  function describe(change,v){
    if(change.rejected_id)return v?"已否决":"未否决";
    return v===null?"自动":v?"N #"+v:"仅搜索";
  }
  async function showHistory(id=0,n=1){
    const seq=++historySerial;
    if(!historyBox.open){note($("history-result"),"");historyBox.showModal()}
    const list=$("history-items"),nav=$("history-pages");
    $("history-title").textContent=id?"第 "+id+" 批 · 变更明细":"操作历史";
    note($("history-note"),"正在读取本地记录…");
    list.replaceChildren();nav.replaceChildren();
    if(id)nav.append(button("返回历史",()=>showHistory(0,historyPage),"review-link"));
    else historyPage=n;
    try{
      const summary=await get("/api/cross/history?"+new URLSearchParams({batch:id,page:n}));
      if(seq!==historySerial)return;
      note($("history-note"),!summary.total?"暂无匹配操作记录。":id?"共 "+fmt(summary.total)+" 项修改，按作品编号排列。":"仅在本机保存。撤销时会跳过有后续改动或编号已被其他作品占用的记录。");
      for(const entry of summary.items){
        const row=create("div","history-item"),label=create("div");
        if(id){
          label.append(create("strong","","E/EX #"+entry.gid+(entry.rejected_id?" · N #"+entry.rejected_id:"")),
            create("p","",describe(entry,entry.prior)+" → "+describe(entry,entry.value)));
          row.append(label,create("span","",entry.undone?"已撤销":"已保存"));
        }else{
          const state=entry.state==="cancelled"?" · 已取消剩余部分":entry.state==="partial"?" · 仅记录已提交部分":"";
          label.append(create("strong","","第 "+entry.id+" 批 · "+verbs[entry.action]),
            create("p","",date(entry.stamp)+" · "+fmt(entry.applied)+" 项修改"+state));
          row.append(label,button("查看作品",()=>showHistory(entry.id),"review-link"));
          if(entry.remaining)row.append(button(entry.applied===entry.remaining?"撤销本批":"撤销剩余 "+fmt(entry.remaining)+" 项",()=>undo(entry.id)));
          else row.append(create("span","active-link","已撤销"));
        }
        list.append(row);
      }
      if(summary.pages>1){
        const prev=button("上一页",()=>showHistory(id,n-1)),next=button("下一页",()=>showHistory(id,n+1));
        prev.disabled=n<=1;next.disabled=n>=summary.pages;
        nav.append(prev,fmt(n)+" / "+fmt(summary.pages),next);
      }
      list.parentElement.scrollTop=0;
    }catch(e){fail($("history-note"),e)}
  }
  $("show-history").onclick=()=>showHistory();
  $("close-history").onclick=()=>historyBox.close();
  $("export-decisions").onclick=()=>{
    menu.open=false;
    operate("正在导出个人选择…",async()=>{
      const status=await get("/api/status");
      const exported=await window.catalogSaveAttachment("/api/cross/export","personal.ehlinks.json",status.action_token);
      note(feedback,exported.cancelled?"已取消导出。":"已导出 "+fmt(Number(exported.record_count))+" 条个人选择。"+window.catalogExportLocation());
    });
  };
  const file=$("decision-file");
  $("import-decisions").onclick=()=>{menu.open=false;file.value="";note(feedback,"请选择个人绑定 JSON 文件。");file.click()};
  file.oncancel=()=>note(feedback,"已取消导入。");
  file.onchange=()=>operate("正在检查个人绑定文件…",async()=>{
    const source=file.files[0];
    if(!source){note(feedback,"已取消导入。");return}
    if(source.size>16*1024*1024)throw Error("文件超过 16 MiB，请使用完整备份迁移。");
    let imported;
    try{imported=JSON.parse(await source.text())}catch{throw Error("无法读取文件，请使用导出的个人绑定 JSON。")}
    if(imported?.format!=="ExCatalog.links"||!Array.isArray(imported.bindings)||!Array.isArray(imported.rejected))
      throw Error("请选择本程序导出的个人绑定 JSON 文件。");
    if(!confirm("合并 "+fmt(imported.bindings.length)+" 条绑定或仅搜索设置、"+fmt(imported.rejected.length)+" 条否决记录？遇到冲突会取消整批导入。")){
      note(feedback,"已取消导入，个人选择未改变。");return;
    }
    note(feedback,"正在核对冲突并导入…");
    const saved=await post("cross/decisions",{action:"import",data:imported});
    result("导入完成，新增 "+saved.added+" 条绑定或仅搜索设置、"+saved.rejected+" 条否决。重复项已跳过。"+(saved.notice||""),saved.batch);
    await reload();
  });
  restore();renderGrades();$("review-bulk").hidden=true;
  poll();
  get("/api/cross/batch").then(s=>{
    if(s.busy)operate("正在恢复批次进度…",()=>monitor(s));
  }).catch(()=>note(feedback,"暂时无法确认批次进度，可在操作历史中核对。",true));
})();
