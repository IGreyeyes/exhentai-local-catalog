"use strict";
(() => {
  const $=id=>document.getElementById(id);
  const {get,create,fmt,date,href}=window.catalogTrends;
  const page=location.pathname.split("/")[1];
  const title={ranking:"热门排行",matches:"跨站匹配",trends:"收藏数趋势"}[page];
  $("page-title").textContent=title;document.title=title+" · ExCatalog";
  $((page==="trends"?"trend":page)+"-view").hidden=false;
  const params=new URLSearchParams(location.search);
  function link(text,url,external=false){
    const a=create("a","",text);
    a.href=url;
    if(external){a.target="_blank";a.rel="noopener noreferrer"}
    return a;
  }
  function note(el,message,bad=false){
    el.textContent=message;
    el.classList.toggle("error",bad);
  }
  function failure(el,e){
    if(e.name==="AbortError")return;
    note(el,e.message,true);
    if(e.message.includes("索引")||e.message.includes("目录"))el.append(" ",link("查看跨站匹配","/matches"));
  }
  async function post(url,body){
    let result,r;
    try{
      const status=await get("/api/status");
      r=await fetch(url,{method:"POST",headers:{"Content-Type":"application/json","X-Catalog-Token":status.action_token},
        body:JSON.stringify(body),signal:AbortSignal.timeout(25000)});
      result=await r.json();
    }catch{throw Error("连接中断，操作结果暂时无法确认，请刷新后核对。")}
    if(!r.ok)throw Error(result.error||"保存失败，请重试。");
    return result;
  }
  function list(target,data){
    const recent=data.board==="recent";
    const head=create("div","rank-line rank-head");
    const heading={popular:"收藏数",new:"收藏数",combined:"综合热度",growth:"净增长",recent:"读数时间"};
    for(const label of [recent?"":"排名","作品 · 点击标题查看趋势","E/EX 收藏","N 站收藏",heading[data.board]]){
      head.append(create("span","",label));
    }
    const rows=data.items.map(item=>{
      const {rank}=item;
      const row=create("article","rank-line");
      const name=create("div","rank-title");
      if(item.cover_path){
        const img=create("img","rank-cover");
        img.loading="lazy";img.alt="";img.src=item.cover_path;
        name.append(img);
      }
      const meta=create("div","rank-meta"),ids=create("div","rank-links");
      const work=link(item.title||item.title_jpn||"查看作品",href(item));
      work.title=work.textContent;
      if(item.gallery_path)ids.append(link("E/EX #"+item.gid+" ↗","https://exhentai.org"+item.gallery_path,true));
      if(item.nid)ids.append(link("N #"+item.nid+" ↗","https://nhentai.net/g/"+item.nid+"/",true));
      if(item.filecount)ids.append(create("span","",fmt(item.filecount)+" 页"));
      meta.append(work,ids);name.append(meta);
      const score=create("strong","rank-score");
      if(recent)score.textContent=date(rank.stamp,true);
      else if(data.board==="combined"){
        score.textContent=rank.score.toFixed(2);
        score.title="E/EX 百分位 "+rank.ex_pct.toFixed(2)+" · N 站百分位 "+rank.nh_pct.toFixed(2);
      }else if(data.board==="growth"){
        score.textContent="+"+fmt(rank.score);
        score.title=date(rank.start)+" 至 "+date(rank.end)+" · 起始 "+fmt(rank.baseline);
      }else score.textContent=fmt(rank.score);
      row.append(create("span","rank-number"+(!recent&&rank.position<=3?" top":""),
        recent?"·":String(rank.position).padStart(2,"0")),name,create("span","rank-ex",fmt(item.favorite_count)),
        create("span","rank-nh",fmt(item.nh_favorites)),score);
      return row;
    });
    target.replaceChildren(head,...rows);
  }
  let rankRequest;
  async function loadBoard(refresh=false){
    const recent=page==="trends";
    const board=recent?"recent":document.querySelector(".rank-tabs [aria-pressed=true]").dataset.board;
    const site=recent?$("recent-site").value:$("rank-site").value;
    const days=$("rank-days").value,limit=recent?"10":$("rank-limit").value;
    const target=$(recent?"recent-readings":"rank-list");
    const status=recent?target:$("rank-note");
    if(!recent){
      const pick=document.querySelector(".rank-tabs [aria-pressed=true]");
      $("rank-site-wrap").hidden=$("rank-days-wrap").hidden=!["growth","new"].includes(board);
      $("board-title").textContent=pick.textContent;
      $("rank-method").textContent={
        popular:"按本地最新收藏数排序。仅计入可用且有读数的作品。",
        combined:"按两站各自的收藏百分位取平均。只计入已确认匹配、两边都有读数的作品。同一收藏数的百分位相同。",
        growth:"按两次实测的收藏数净增排序。需相隔满所选周期，24 小时榜允许 6 小时采样误差，7 天和 30 天榜允许 1 天。只显示正增长。",
        new:"按所选站点的上传时间筛选新作，再按收藏数排序。未取得上传时间的作品暂不参与。"
      }[board];
      history.replaceState(null,"","/ranking?"+new URLSearchParams({board,site,days,limit}));
    }
    rankRequest?.abort();
    const request=rankRequest=new AbortController();
    target.replaceChildren();
    note(status,"正在计算全库排名…");
    try{
      const data=await get("/api/ranking?"+new URLSearchParams({board,site,days,limit,...(refresh===true?{refresh:1}:{})}),request.signal);
      if(request.signal.aborted)return;
      if(data.items.length){
        list(target,data);
        if(!recent)note(status,"已列出 "+fmt(data.items.length)+" 部 · "+date(data.now)+" 计算");
      }else{
        note(status,data.accumulating?"数据积累中。这个周期还没有两次可比较的读数。":
          board==="growth"?"该周期没有正增长的作品。":"没有符合条件的作品。请检查目录、采集或订阅进度。");
        status.append(" ",link("查看数据覆盖率","/matches"));
      }
    }catch(e){failure(status,e)}
  }

  if(page==="ranking"){
    const choices=document.querySelectorAll(".rank-tabs button");
    function select(b){
      for(const item of choices)item.setAttribute("aria-pressed",String(item===b));
      if(b.dataset.site)$("rank-site").value=b.dataset.site;
      loadBoard();
    }
    for(const b of choices)b.onclick=()=>select(b);
    for(const key of ["site","days","limit"]){
      const input=$("rank-"+key);
      if([...input.options].some(o=>o.value===params.get(key)))input.value=params.get(key);
      input.onchange=loadBoard;
    }
    $("refresh-ranking").onclick=()=>loadBoard(true);
    select([...choices].find(b=>b.dataset.board===params.get("board")&&(!b.dataset.site||b.dataset.site===$("rank-site").value))||choices[0]);
  }
  if(page==="trends"){
    let controller;
    async function loadTrend(){
      const key=$("trend-site").value,query=new URLSearchParams({[key]:$("trend-id").value.trim(),days:$("trend-days").value});
      controller?.abort();
      const request=controller=new AbortController();
      note($("trend-note"),"正在读取收藏数历史…");
      $("chart-card").hidden=true;
      try{
        const data=await get("/api/trend?"+query,request.signal);
        if(request.signal.aborted)return;
        $("trend-title").textContent=data.title;
        $("chart-card").hidden=false;
        window.catalogTrends.render($("chart"),data);
        note($("trend-note"),"已读取 "+fmt(data.ex.length+data.nh.length)+" 条记录。横轴为采集时间，纵轴为收藏数，未采集的时刻没有读数。");
        history.replaceState(null,"","/trends?"+query);
      }catch(e){failure($("trend-note"),e)}
    }
    $("trend-form").onsubmit=e=>{e.preventDefault();loadTrend()};
    $("trend-days").onchange=()=>{if($("trend-id").value)$("trend-form").requestSubmit()};
    $("recent-site").onchange=loadBoard;
    const key=params.has("nid")?"nid":"gid";
    $("trend-site").value=key;
    $("recent-site").value=key==="nid"?"nh":"ex";
    if(["1","7","30","90","365"].includes(params.get("days")))$("trend-days").value=params.get("days");
    if(params.get(key)){$("trend-id").value=params.get(key);loadTrend()}
    loadBoard();
  }

  if(page!=="matches")return;
  let pageNo=1,revision=0,timer,wasBusy=false,indexAction=false,loaded=false;
  function renderIndex(state){
    const bar=$("index-bar");
    $("update-index").textContent=state.resumable?"继续建索引":"更新匹配";
    $("update-index").disabled=$("rebuild-index").disabled=state.busy||!state.nh_total;
    $("stop-index").hidden=!state.busy;$("stop-index").disabled=state.phase==="cancelling";
    bar.hidden=!state.busy;
    if(state.total){bar.max=state.total;bar.value=state.done}else bar.removeAttribute("value");
    const counters=[["双站收录",state.matched],["N 站匹配率",state.nh&&state.ready?(100*state.matched/state.nh).toFixed(1)+"%":null],
      ["自动匹配",state.automatic],["手动绑定",state.manual],["待确认",state.pending]];
    $("index-metrics").replaceChildren(...counters.map(([k,v])=>{
      const box=create("div");box.append(create("span","",k),create("strong","",fmt(v)));return box;
    }));
    const progress=state.busy&&state.total?" "+fmt(state.done)+" / "+fmt(state.total):"";
    note($("index-live"),state.message+progress+(state.ready&&!state.busy?" · 上次核对 "+date(state.updated):""),state.phase==="error");
    if(!state.nh_total)$("index-live").append(" ",link("准备 N 站目录","/nh-collector")," · ",link("在线同步","/maintenance#cloud-sync-section"));
    if(state.ready&&(!loaded||wasBusy&&!state.busy))loadMatches(1);
    if(indexAction&&!state.busy){
      note($("index-note"),state.phase==="done"?"已完成本次核对。":state.message,state.phase==="error");
      indexAction=false;
    }
    wasBusy=state.busy;
  }
  let indexRevision=0;
  async function poll(){
    clearTimeout(timer);
    const seq=++indexRevision;
    try{
      const state=await get("/api/cross/status");
      if(seq===indexRevision)renderIndex(state);
    }catch(e){if(seq===indexRevision)note($("index-live"),"索引状态暂时无法确认，正在重试。",true)}
    finally{if(seq===indexRevision)timer=setTimeout(poll,wasBusy?1200:10000)}
  }
  async function update(action){
    if(action==="rebuild"&&!confirm("重新核对两个目录中的全部标题和版本？原有手动绑定和阅读状态将保留。")){
      note($("index-note"),"已取消重建，原索引保留。");return;
    }
    ++indexRevision;clearTimeout(timer);
    note($("index-note"),action==="cancel"?"正在取消…":"正在提交更新请求…");
    try{
      await post("/api/cross/index",{action});
      indexAction=true;
      note($("index-note"),action==="cancel"?"已请求取消，等待任务结束。":"已启动，正在核对版本…");
    }catch(e){failure($("index-note"),e)}
    poll();
  }
  $("update-index").onclick=()=>update("update");
  $("rebuild-index").onclick=()=>update("rebuild");
  $("stop-index").onclick=()=>update("cancel");
  const selection=new Map(),decisionNote=$("decision-note");
  let saving=false;
  function showCount(){
    $("confirm-selection").textContent="确认所选（"+selection.size+"）";
    $("confirm-selection").disabled=$("clear-selection").disabled=saving||!selection.size;
  }
  function selectPair(box,gid,nid,check){
    if(check.checked){
      for(const other of box.querySelectorAll(".pick-version"))other.checked=other===check;
      selection.set(gid,nid);
    }else selection.delete(gid);
    showCount();
  }
  function clearSelection(){
    selection.clear();
    for(const el of document.querySelectorAll(".pick-version"))el.checked=false;
    showCount();
  }
  $("clear-selection").onclick=()=>{clearSelection();note(decisionNote,"已取消本页选择。")};
  async function decisions(message,operation){
    if(saving)return;
    saving=true;showCount();note(decisionNote,message);
    $("match-items").inert=true;
    for(const id of ["export-decisions","import-decisions"])$(id).disabled=true;
    try{await operation()}catch(e){failure(decisionNote,e)}
    finally{
      saving=false;showCount();$("match-items").inert=false;
      for(const id of ["export-decisions","import-decisions"])$(id).disabled=false;
    }
  }
  async function commit(data,message){
    const result=await post("/api/cross/decisions",data);
    note(decisionNote,message(result)+(result.notice?" "+result.notice:""));
    await loadMatches(pageNo);
    poll();
  }
  $("confirm-selection").onclick=()=>{
    const pairs=[...selection];
    if(!pairs.length)return;
    if(!confirm("确认这 "+pairs.length+" 对为同一版本？绑定后显示较新的阅读状态，并合计点开次数。")){
      note(decisionNote,"已取消批量确认，所选版本仍保留。");return;
    }
    decisions("正在核对并保存所选版本…",()=>commit({action:"confirm",pairs},
      result=>"已确认 "+result.added+" 对作品。解除绑定后可分别查看原有阅读记录。"));
  };
  $("export-decisions").onclick=()=>decisions("正在导出个人绑定…",async()=>{
    const status=await get("/api/status");
    const result=await window.catalogSaveAttachment("/api/cross/export","personal.ehlinks.json",status.action_token);
    note(decisionNote,result.cancelled?"已取消导出。":"已导出 "+fmt(Number(result.record_count))+" 条个人选择。"+window.catalogExportLocation());
  });
  const file=$("decision-file");
  $("import-decisions").onclick=()=>{file.value="";note(decisionNote,"请选择个人绑定 JSON 文件。");file.click()};
  file.oncancel=()=>note(decisionNote,"已取消导入。");
  file.onchange=()=>decisions("正在检查个人绑定文件…",async()=>{
    const source=file.files[0];
    if(!source){note(decisionNote,"已取消导入。");return}
    if(source.size>16*1024*1024)throw Error("文件超过 16 MiB，请使用完整备份迁移。");
    let data;
    try{data=JSON.parse(await source.text())}catch{throw Error("无法读取文件，请使用导出的个人绑定 JSON。")}
    if(data?.format!=="ExCatalog.links"||!Array.isArray(data.bindings)||!Array.isArray(data.rejected))
      throw Error("请选择本程序导出的个人绑定 JSON 文件。");
    if(!confirm("合并 "+fmt(data.bindings.length)+" 条绑定或仅搜索设置、"+fmt(data.rejected.length)+" 条否决记录？遇到冲突会取消整批导入。")){
      note(decisionNote,"已取消导入，个人选择未改变。");return;
    }
    note(decisionNote,"正在核对冲突并导入…");
    await commit({action:"import",data},r=>"导入完成，新增 "+r.added+" 条绑定或仅搜索设置、"+r.rejected+" 条否决。重复项已跳过。");
  });
  function matchRow(item){
    const box=create("article","match-row"),head=create("div","match-head"),info=create("div","edition-info");
    const label=create("span","match-status",item.reason||"未匹配");
    head.append(create("strong","","E/EX #"+item.gid),label);
    info.append(head,create("h3","",item.title||item.title_jpn),
      create("p","", [item.title_jpn!==item.title&&item.title_jpn,fmt(item.filecount)+" 页",...item.tags].filter(Boolean).join(" · ")));
    const candidates=create("div","versions");
    const controls=create("form","binding-controls"),input=create("input");
    input.inputMode="numeric";input.placeholder="输入 N 站编号";input.setAttribute("aria-label","输入 N 站编号");
    input.required=true;input.pattern="[1-9][0-9]{0,11}";
    const feedback=create("p","result-note");feedback.setAttribute("role","status");
    async function change(id){
      const buttons=box.querySelectorAll("button,input");
      buttons.forEach(el=>el.disabled=true);
      note(feedback,"正在保存匹配选择…");
      try{
        const result=await post("/api/nh/bind",{gid:item.gid,id});
        label.textContent=result.id===0?"已设为仅搜索":result.id?"手动绑定 #"+result.id:"已恢复自动";
        for(const b of candidates.querySelectorAll("button"))b.setAttribute("aria-pressed",String(Number(b.value)===result.id));
        if(selection.has(item.gid)){
          selection.delete(item.gid);showCount();
        }
        for(const el of box.querySelectorAll(".pick-label,.reject-version"))el.remove();
        input.value="";
        note(feedback,result.notice||(result.id===0?"已取消直达，作品不再合并。":result.id?"已保存 N 站编号 "+result.id+"。":"已移除个人设置，恢复自动匹配。"));
        poll();
      }catch(e){failure(feedback,e)}
      finally{buttons.forEach(el=>el.disabled=false)}
    }
    for(const other of item.candidates){
      const row=create("div","candidate"),data=create("div");
      data.append(link("N #"+other.id+" · "+(other.title||other.jp)+" ↗","https://nhentai.net/g/"+other.id+"/",true),
        create("p","",[fmt(other.pages)+" 页",other.lang,other.artist,other.circle,"收藏 "+fmt(other.favorites)].filter(Boolean).join(" · ")));
      const proof=create("p","proof");
      const confidence=create("span","confidence",other.confidence==="需核对"?"需核对":"可信度"+other.confidence);
      if(other.confidence==="高")confidence.classList.add("high");
      proof.append(confidence,other.evidence.join(" · "));data.append(proof);
      const actions=create("div","candidate-actions");
      if(!other.rejected){
        if(!item.nid&&item.override==null){
          const label=create("label","pick-label"),check=create("input","pick-version");
          check.type="checkbox";check.setAttribute("aria-label","勾选 E/EX "+item.gid+" 与 N "+other.id);
          check.onchange=()=>selectPair(box,item.gid,other.id,check);
          label.append(check,"勾选");actions.append(label);
        }
        const pick=create("button","button secondary","确认版本");
        pick.type="button";pick.value=other.id;
        pick.setAttribute("aria-pressed",String(item.nid===other.id));
        pick.onclick=()=>change(other.id);actions.append(pick);
      }
      if(other.rejected||item.override==null){
        const undo=other.rejected,reject=create("button","quiet-button reject-version",undo?"撤销否决":"否决");
        reject.type="button";
        reject.onclick=()=>{
          if(!undo&&item.nid===other.id&&!confirm("否决这对匹配并恢复各自的阅读记录？")){
            note(feedback,"已取消否决。");return;
          }
          decisions(undo?"正在恢复候选…":"正在保存否决记录…",()=>commit({
            action:undo?"restore":"reject",pairs:[[item.gid,other.id]]
          },()=>(undo?"已撤销否决":"已否决")+" · E/EX #"+item.gid+" 与 N #"+other.id+"。"));
        };
        actions.append(reject);
      }
      row.append(data,actions);candidates.append(row);
    }
    const bind=create("button","button secondary","绑定");
    controls.onsubmit=e=>{e.preventDefault();change(Number(input.value))};
    controls.append(input,bind);
    for(const [id,title] of [[0,"仅搜索"],[null,"恢复自动"]]){
      const button=create("button","quiet-button",title);button.type="button";button.onclick=()=>change(id);
      controls.append(button);
    }
    box.append(info,candidates,controls,feedback);return box;
  }
  async function loadMatches(n){
    const seq=++revision;
    loaded=true;
    const query=new URLSearchParams({kind:$("match-kind").value,q:$("match-q").value.trim(),page:n,limit:20});
    note($("match-note"),"正在读取候选作品…");
    $("match-pages").hidden=true;
    try{
      const data=await get("/api/cross/matches?"+query);
      if(seq!==revision)return;
      clearSelection();pageNo=data.page;
      $("match-items").replaceChildren(...data.items.map(matchRow));
      note($("match-note"),data.total?"共 "+fmt(data.total)+" 部作品":"当前筛选没有作品。可选「全部 E/EX 作品」按编号手动绑定。");
      $("match-pages").hidden=data.pages<=1;
      $("match-page").textContent=pageNo+" / "+data.pages;
      $("match-prev").disabled=pageNo<=1;$("match-next").disabled=pageNo>=data.pages;
    }catch(e){if(seq===revision)failure($("match-note"),e)}
  }
  $("match-kind").onchange=()=>loadMatches(1);
  $("match-form").onsubmit=e=>{e.preventDefault();loadMatches(1)};
  $("match-prev").onclick=()=>loadMatches(pageNo-1);
  $("match-next").onclick=()=>loadMatches(pageNo+1);
  if(params.has("gid")){$("match-kind").value="all";$("match-q").value=params.get("gid")}
  poll();
})();
