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
  const signed=(v,suffix="")=>v==null?"—":(v>0?"+":"")+fmt(Math.round(v*100)/100)+suffix;
  const label={ex:"E/EX",nh:"N 站"};
  const selected=new Map();
  function button(text,action,cls="button secondary"){
    const b=create("button",cls,text);b.type="button";b.onclick=action;return b;
  }
  function compareURL(items){
    const [first,...rest]=items;
    const search=new URLSearchParams({[first.site==="nh"?"nid":"gid"]:first.id,days:"7"});
    for(const item of rest)search.append("compare",item.site+":"+item.id);
    return "/trends?"+search;
  }
  function renderSelection(message){
    $("compare-bar").hidden=!selected.size&&!message;
    $("open-compare").disabled=selected.size<2;
    $("compare-label").textContent=message||"已选 "+selected.size+" / 5 · "+
      [...selected.values()].map(x=>label[x.site]+" #"+x.id).join("、");
    for(const b of document.querySelectorAll(".choose-work")){
      const chosen=selected.has(b.dataset.work);
      b.textContent=chosen?"移出对比":"加入对比";
      b.setAttribute("aria-pressed",String(chosen));
    }
  }
  function metric(text,value){
    const small=create("span","rank-stat");
    small.append(text+" ",create("b","",value));
    return small;
  }
  function list(target,data){
    const board=data.board,recent=board==="recent",n=data.site==="nh";
    const head=create("div","rank-line rank-head");
    const heading={popular:"收藏数",new:"收藏数",combined:"综合热度",growth:"净增长",recent:"读数时间",
      live:"6 小时净增",surge:"增速提升 / 时",potential:data.hours+" 小时收藏",daily:"结算净增",
      revival:"净增长",rate:"增长率",both_growth:"同涨热度"};
    for(const text of [recent?"":"排名",recent?"作品 · 点击标题查看趋势":"作品 / 近期增长","E/EX 收藏","N 站收藏",heading[board]]){
      head.append(create("span","",text));
    }
    const rows=data.items.map(item=>{
      const {rank}=item,primary=n?item.nid:item.gid,site=data.site;
      const row=create("article","rank-line"+(recent?"":" heat-row"));
      const name=create("div","rank-title");
      if(item.cover_path){
        const img=create("img","rank-cover");
        img.loading="lazy";img.alt="";img.src=item.cover_path;name.append(img);
      }
      const meta=create("div","rank-meta"),ids=create("div","rank-links");
      const work=link(item.title||item.title_jpn||"查看作品","/trends?"+(n?"nid=":"gid=")+primary);
      work.title=work.textContent;
      if(item.gallery_path)ids.append(link("E/EX #"+item.gid+" ↗","https://exhentai.org"+item.gallery_path,true));
      if(item.nid)ids.append(link("N #"+item.nid+" ↗","https://nhentai.net/g/"+item.nid+"/",true));
      if(item.filecount)ids.append(create("span","",fmt(item.filecount)+" 页"));
      meta.append(work,ids);name.append(meta);
      const position=create("div","rank-position");
      position.append(create("span","rank-number"+(!recent&&rank.position<=3?" top":""),
        recent?"·":String(rank.position).padStart(2,"0")));
      const score=create("strong","rank-score");
      score.dataset.label=heading[board];
      if(recent)score.textContent=date(rank.stamp,true);
      else if(["combined","both_growth"].includes(board)){
        score.textContent=rank.score.toFixed(2);
        score.title="E/EX 百分位 "+rank.ex_pct.toFixed(2)+" · N 站百分位 "+rank.nh_pct.toFixed(2);
      }else if(board==="surge"){
        score.textContent=signed(rank.score);
        score.title="前段 "+signed(rank.prior_speed)+" / 时 · 本段 "+signed(rank.speed)+" / 时";
      }else if(board==="rate")score.textContent=signed(rank.score,"%");
      else if(["growth","live","revival","daily"].includes(board)){
        score.textContent=signed(rank.score);
        score.title=date(rank.start)+" 至 "+date(rank.end||rank.stamp)+" · 起始 "+fmt(rank.baseline);
      }else score.textContent=fmt(rank.score);
      if(!recent){
        const delta=rank.movement;
        const move=rank.debut?"新上榜":delta==null?"":delta>0?"↑"+delta:delta<0?"↓"+(-delta):"持平";
        position.append(create("small",rank.debut||delta>0?"up":delta<0?"down":"",move));
        const key=String(item.gid);
        const choose=button("加入对比",()=>{
          if(selected.has(key))selected.delete(key);
          else if(selected.size===5){renderSelection("已选满 5 部，请先移出一部。");return}
          else selected.set(key,{id:primary,site});
          renderSelection();
        },"text-button choose-work");
        choose.dataset.work=key;
        ids.append(choose);
        const stats=create("div","rank-metrics");
        const m=rank.metrics;
        if(board==="both_growth"){
          stats.append(metric("E/EX",signed(rank.ex_gain)),metric("N 站",signed(rank.nh_gain)));
        }else if(board==="surge"){
          stats.append(metric("前段/时",signed(rank.prior_speed)),metric("本段/时",signed(rank.speed)));
        }else if(board==="potential"||board==="daily"){
          stats.append(metric("采样",date(rank.stamp,true)));
        }
        stats.append(metric(board==="daily"?"当日":"今日",signed(m.today)),metric("7 天",signed(m.week)),metric("24 小时增长率",signed(m.rate,"%")));
        if(m.latest)stats.title=label[site]+" · 最近采样 "+date(m.latest)+" · 24 小时净增 "+signed(m.day);
        if(m.spark.length>=2)stats.append(window.catalogTrends.spark(m.spark));
        meta.append(stats);
      }
      row.append(position,name,create("span","rank-ex",fmt(item.favorite_count)),create("span","rank-nh",fmt(item.nh_favorites)),score);
      return row;
    });
    target.replaceChildren(head,...rows);
    if(!recent)renderSelection();
  }

  const help={
    popular:"按可用作品的最新收藏数排序。点击作品标题查看趋势，勾选不同页的作品也可一起对比。",
    combined:"按两站各自的收藏百分位取平均，仅展示已匹配且都有读数的作品。增长指标以 E/EX 为准。",
    growth:"比较相隔满所选周期的两次读数，只列净增长为正的作品。日榜容差 6 小时，周榜和月榜容差 1 天。",
    new:"在所选站点的发布窗口内，按最新收藏数排序。没有上传时间的作品暂不参与。",
    live:"按最近 6 小时的净增长排序。末次读数需在 3 小时内，两次采样相隔 6～9 小时。",
    surge:"比较相邻两个 6～9 小时区间的每小时净增。只展示本段收藏增加、增速也提高的作品。",
    potential:"近 7 天新作达到所选时长后的首个实测收藏数。允许延后四分之一周期，最多 6 小时。未到时间和缺测的作品暂不排位。",
    daily:"每天北京时间 04:00 按 24 小时实测净增结算。可回看已同步或有本地样本的日期。筛选在结算前 1000 名内进行，保留原名次。",
    revival:"发布超过 90 天的作品按所选周期内的正增长排序。",
    rate:"以周期起点的收藏数为基数，只比较达到门槛且净增为正的作品。",
    both_growth:"两站都在增长的已匹配作品。取两站正增长百分位中较低的一项，优先呈现两边都靠前的作品。"
  };
  let rankRequest,rankPage=1,applied=new URLSearchParams();
  const filter=$("rank-filter-form");
  function pageNav(target,data){
    target.replaceChildren();
    if(data.pages<=1)return;
    const jump=p=>{rankPage=p;loadBoard();$("board-title").scrollIntoView({block:"center"})};
    const prev=button("上一页",()=>jump(data.page-1)),next=button("下一页",()=>jump(data.page+1));
    prev.disabled=data.page<=1;next.disabled=data.page>=data.pages;
    const input=create("select");input.setAttribute("aria-label","跳到指定页");
    for(let i=1;i<=data.pages;i++)input.add(new Option("第 "+i+" / "+data.pages+" 页",i,false,i===data.page));
    input.onchange=()=>jump(Number(input.value));target.append(prev,input,next);
  }
  function summarize(data){
    const day=data.settlement,info=$("rank-summary");
    const source=day?({local:"本地结算",subscription:"订阅结算",publisher:"发布端结算"}[day.origin]):"计算时间";
    info.replaceChildren(metric(day?"可比样本":"参与排名",fmt(data.participants)+" 部"),
      metric("最近采样",data.latest?date(data.latest,true):"—"),metric(source,day?data.date:date(data.now,true)));
    if(data.comparison)info.append(metric("名次对比",date(data.comparison,true)));
    if(day){
      $("rank-date").value=data.date;
      $("rank-date-list").replaceChildren(...data.dates.map(d=>new Option(d,d)));
    }
    pageNav($("rank-pages"),data);pageNav($("rank-bottom"),data);
  }
  async function loadBoard(refresh=false){
    const recent=page==="trends",pick=document.querySelector("#ranking-view .rank-tabs [aria-pressed=true]");
    const board=recent?"recent":pick.dataset.board;
    const site=recent?$("recent-site").value:$("rank-site").value;
    const q=new URLSearchParams({board,site,limit:recent?10:$("rank-limit").value});
    const target=$(recent?"recent-readings":"rank-list"),status=recent?target:$("rank-note");
    if(!recent){
      $("rank-site-wrap").hidden=!!pick.dataset.site||["combined","both_growth"].includes(board);
      $("rank-days-wrap").hidden=!["growth","new","revival","rate","both_growth"].includes(board);
      $("rank-hours-wrap").hidden=board!=="potential";
      $("rank-minimum-wrap").hidden=board!=="rate";
      $("rank-date-wrap").hidden=$("latest-day").hidden=board!=="daily";
      $("backfill-panel").hidden=board!=="daily"&&$("backfill-stop").hidden;
      $("board-title").textContent=pick.textContent;
      $("rank-method").textContent=help[board];
      if(board==="rate"&&!$("rank-minimum").reportValidity())return;
      for(const key of ["days","hours","minimum","date"]){
        const input=$("rank-"+key);
        if(!$("rank-"+key+"-wrap").hidden&&input.value)q.set(key,input.value);
      }
      q.set("top",$("rank-top").value);q.set("page",rankPage);
      for(const [key,v] of applied)q.append(key,v);
      history.replaceState(null,"","/ranking?"+q);
      for(const id of ["rank-pages","rank-bottom","rank-summary"])$(id).replaceChildren();
      $("cancel-ranking").hidden=false;
    }
    rankRequest?.abort();
    const request=rankRequest=new AbortController();
    target.replaceChildren();
    note(status,"正在计算全库排名…");
    try{
      if(refresh===true)q.set("refresh","1");
      const data=await get("/api/ranking?"+q,request.signal);
      if(request.signal.aborted)return;
      if(!recent){summarize(data);rankPage=data.page}
      if(data.items.length){
        list(target,data);
        if(!recent)note(status,"已列出 "+fmt(data.total)+" 部 · 本页 "+fmt(data.items.length)+" 部"+
          (data.board==="daily"?" · 北京时间 04:00 结算":"")+" · 缺少可比读数显示 —");
      }else{
        note(status,data.accumulating?"数据积累中。当前范围没有足够的实测读数，试试每日结算或放宽筛选。":
          data.participants&&["growth","live","surge","rate","revival"].includes(board)?"当前周期没有符合条件的正增长作品。":"没有符合条件的作品。请核对筛选、目录与采样进度。");
        status.append(" ",link("查看读数覆盖率","/trends#quality"));
      }
    }catch(e){failure(status,e)}
    finally{if(rankRequest===request)$("cancel-ranking").hidden=true}
  }

  if(page==="ranking"){
    const choices=[...document.querySelectorAll("#ranking-view .rank-tabs button")];
    const reload=()=>{rankPage=1;loadBoard()};
    function select(b,initial=false){
      for(const item of choices)item.setAttribute("aria-pressed",String(item===b));
      if(b.dataset.site)$("rank-site").value=b.dataset.site;
      if(!initial)rankPage=1;
      loadBoard();
    }
    function apply(){
      applied=new URLSearchParams();
      for(const [k,v] of new FormData(filter))if(k!=="use_blacklist"&&v.trim())applied.set(k,v.trim());
      if(!filter.elements.use_blacklist.checked)applied.set("use_blacklist","0");
      $("filter-count").textContent=(applied.size?" · "+applied.size+" 项":"")+" · 黑名单"+(filter.elements.use_blacklist.checked?"已启用":"已关闭");
      note($("filter-note"),"");
    }
    for(const b of choices)b.onclick=()=>select(b);
    for(const key of ["site","days","hours","top","limit","minimum","date"]){
      const input=$("rank-"+key);
      if(params.has(key)&&(!input.options||[...input.options].some(o=>o.value===params.get(key))))input.value=params.get(key);
      input.onchange=()=>{if(key==="site")$("rank-date").value="";reload()};
    }
    $("latest-day").onclick=()=>{$("rank-date").value="";reload()};
    const calculate=$("backfill-start"),stop=$("backfill-stop"),range=$("backfill-count");
    let stopping=false;
    stop.onclick=()=>{
      stopping=true;stop.disabled=true;
      note($("backfill-note"),"正在完成当前一天，随后停止补算…");
    };
    calculate.onclick=async()=>{
      const site=$("rank-site").value,count=Number(range.value),status=$("backfill-note");
      let complete=0,positive=0,reused=0;
      const report=()=>label[site]+" 共处理 "+complete+" 天，"+positive+" 天有作品上榜，保留 "+reused+" 份已发布或订阅的快照。";
      calculate.disabled=range.disabled=true;stop.disabled=stopping=false;stop.hidden=false;
      note(status,"正在准备补算…");
      try{
        const token=(await get("/api/status")).action_token;
        for(let offset=0;offset<count&&!stopping;offset++){
          note(status,"正在补算 "+label[site]+" · "+(offset+1)+" / "+count+" 天…");
          const response=await fetch("/api/ranking/backfill",{method:"POST",signal:AbortSignal.timeout(60000),
            headers:{"Content-Type":"application/json","X-Catalog-Token":token},body:JSON.stringify({site,offset})});
          const data=await response.json();
          if(!response.ok){note(status,"补算失败。"+(data.error||"请重试。")+report(),true);return}
          if(data.positive)positive++;
          if(data.origin!=="local")reused++;
          complete++;
        }
        note(status,(stopping?"已停止补算，已完成的日期保留。":"补算完成。")+report());
        if(document.querySelector('[data-board="daily"][aria-pressed="true"]')&&site===$("rank-site").value)reload();
      }catch(e){
        note(status,"连接中断，最近一天的结果暂时无法确认，可重新补算。"+report(),true);
      }finally{
        calculate.disabled=range.disabled=false;stop.hidden=true;
      }
    };
    $("cancel-ranking").onclick=()=>{
      rankRequest?.abort();$("cancel-ranking").hidden=true;note($("rank-note"),"已取消本次查询。");
    };
    for(const el of filter.elements){
      if(!el.name)continue;
      if(el.type==="checkbox")el.checked=params.get(el.name)!=="0";
      else if(params.has(el.name))el.value=params.get(el.name);
    }
    filter.oninput=()=>note($("filter-note"),"筛选已修改，点击「应用筛选」后更新。");
    for(const field of [filter.elements.tag,filter.elements.author]){
      let pending,timer;
      field.addEventListener("input",()=>{
        clearTimeout(timer);pending?.abort();
        const list=field.list,term=field.value.trim();
        list.replaceChildren();
        if(!term)return;
        const request=pending=new AbortController();
        timer=setTimeout(async()=>{
          try{
            const d=await get("/api/tags?site=all&q="+encodeURIComponent(term),request.signal);
            if(!request.signal.aborted)list.replaceChildren(...d.items.filter(t=>field.name==="tag"||/^(artist|group):/.test(t))
              .map(t=>new Option(d.labels?.[t]?.name||t,t)));
          }catch(e){if(!request.signal.aborted)note($("filter-note"),"标签建议暂不可用，可输入完整标签后筛选。",true)}
        },240);
      });
    }
    filter.onsubmit=e=>{e.preventDefault();apply();reload()};
    $("clear-rank").onclick=()=>{filter.reset();apply();reload()};
    $("refresh-ranking").onclick=()=>loadBoard(true);
    $("open-compare").onclick=()=>location.assign(compareURL([...selected.values()]));
    $("clear-compare").onclick=()=>{selected.clear();renderSelection();note($("rank-note"),"已清空对比选择。")};
    apply();
    $("rank-filters").open=!!applied.size;
    rankPage=Math.max(1,Number(params.get("page"))||1);
    const initial=choices.find(b=>b.dataset.board===params.get("board")&&(!b.dataset.site||b.dataset.site===$("rank-site").value));
    select(initial||choices.find(b=>b.dataset.site===$("rank-site").value),true);
  }
  if(page==="trends"){
    let qualityRequest;
    function qualityCard(site, data){
      const ex=site==="ex",card=create("article","quality-card "+site);
      const heading=create("h3","",ex?"E/EX":"N 站");
      const pct=data.total?data.known/data.total*100:0;
      const bar=create("progress");
      bar.max=100;bar.value=pct;bar.setAttribute("aria-label",heading.textContent+" 收藏读数覆盖率");
      heading.append(create("strong","",data.total?pct.toFixed(1)+"%":"—"));
      card.append(heading,bar,create("p","insight-help","已采集 "+fmt(data.known)+" / "+fmt(data.total)+" 部"));
      const stats=create("dl");
      for(const [label,key,filter] of [["未采集","missing","missing"],["零收藏","zero"],["最近 24 小时","day","day"],
        ["最近 7 天","week","week"],["超过 30 天","stale","stale"],[ex?"缺评分人数":"缺上传时间","gaps"],["失败记录（含不可用）","issues"]]){
        const dd=create("dd");
        const scope="/?site="+site+"&use_blacklist=0&"+site+"_";
        dd.append(filter?link(fmt(data[key]),scope+"updated="+filter):
          key==="zero"?link(fmt(data[key]),scope+"max=0"):fmt(data[key]));
        stats.append(create("dt","",label),dd);
      }
      card.append(stats,create("h4","","增长榜 · 可比较 / 正增长"));
      const growth=create("div","quality-growth");
      for (const days of [1,7,30]){
        const counts=data.growth[days];
        const item=link(days===1?"24 小时":days+" 天","/ranking?board=growth&site="+site+"&days="+days);
        item.append(create("strong","",fmt(counts.comparable)+" / "+fmt(counts.positive)));
        growth.append(item);
      }
      card.append(growth,link(ex?"管理 E/EX 采集 →":"管理 N 站采集 →",ex?"/#collector-panel":"/nh-collector"));
      return card;
    }

    async function quality(site){
      if(qualityRequest)return;
      const request=qualityRequest=new AbortController();
      const sites=site?[site]:["ex","nh"];
      const controls=["quality-refresh","quality-nh","quality-ex"].map($);
      controls.forEach(b=>b.disabled=true);$("quality-cancel").hidden=false;
      const status=$("quality-note"),messages={};
      function progress(bad=false){note(status,sites.map(k=>label[k]+" "+messages[k]).join(" · "),bad)}
      for(const k of sites)messages[k]="正在统计…";
      progress();
      let failed=false;
      await Promise.all(sites.map(async k=>{
        try{
          const data=await get("/api/reading-quality?site="+k,request.signal);
          if(request.signal.aborted)return;
          const host=$("quality-data"),old=host.querySelector("."+k);
          if(data[k]){
            const card=qualityCard(k,data[k]);
            if(old)old.replaceWith(card);
            else if(k==="ex")host.prepend(card);
            else host.append(card);
            messages[k]=date(data.at,true)+" 已统计";
          }else{
            old?.remove();
            messages[k]=data.nh_pending?"索引准备中":"尚未安装目录";
          }
        }catch(e){
          if(!request.signal.aborted){failed=true;messages[k]=e.message+" 请重试。"}
        }
        progress(failed);
      }));
      if(request.signal.aborted)note(status,"已取消未完成的统计，已显示的结果保留。");
      else progress(failed);
      qualityRequest=null;$("quality-cancel").hidden=true;controls.forEach(b=>b.disabled=false);
    }
    $("quality-refresh").onclick=()=>quality();
    $("quality-nh").onclick=()=>quality("nh");
    $("quality-ex").onclick=()=>quality("ex");
    $("quality-cancel").onclick=()=>qualityRequest?.abort();
    if(location.hash==="#quality")quality();
    let controller,shown,mode="total";
    const comparisons=$("compare-inputs"),form=$("trend-form");
    function addWork(site="nh",id=""){
      if(comparisons.childElementCount>=4)return;
      const box=create("div","insight-actions");
      const source=create("select"),input=create("input");
      source.add(new Option("N 站","nh"));source.add(new Option("E/EX","ex"));source.value=site;
      source.setAttribute("aria-label","对比作品站点");
      input.value=id;input.inputMode="numeric";input.pattern="[1-9][0-9]{0,14}";input.required=true;
      input.placeholder="对比作品编号";input.setAttribute("aria-label","对比作品编号");
      input.setAttribute("form","trend-form");
      box.append(source,input,button("移除",()=>{
        box.remove();$("add-work").disabled=false;
        if(shown&&form.checkValidity())form.requestSubmit();
        else note($("trend-note"),"已移除对比项，输入编号后查看趋势。");
      },"text-button"));
      comparisons.append(box);$("add-work").disabled=comparisons.childElementCount>=4;
      if(!id){input.focus();note($("trend-note"),"填写对比编号后，点击「查看趋势」。")}
    }
    $("add-work").onclick=()=>addWork($("trend-site").value==="nid"?"nh":"ex");
    function draw(){
      if(!shown)return;
      const site=$("chart-site").value;
      for(const b of $("chart-modes").children)b.setAttribute("aria-pressed",String(b.dataset.view===mode));
      $("chart-method").textContent={
        total:"按实测时间绘制，间隔超过 36 小时用虚线连接。"+(shown.days>30?
          "超过 30 天按日、超过 90 天按周取首末值、极值和里程碑。原始读数可在下方展开。":"未采样的时刻不补值。"),
        delta:"按北京时间，取相邻两天最后一次实测的差值，含当日截至最新采样的变化。间隔超过 30 小时不画柱。",
        hour:"相邻两次有效采样的净增除以实际间隔小时数，间隔超过 36 小时断开。",
        day:"按相邻两次采样计算每 24 小时的平均净增。间隔超过 36 小时断开。",
        rank:"每日结算榜前 1000 名，名次越高越靠上。当天没有快照或未入榜时断开。"
      }[mode];
      window.catalogTrends.render($("chart"),shown,false,mode,site);
    }
    $("chart-site").onchange=draw;
    for(const b of $("chart-modes").children)b.onclick=()=>{mode=b.dataset.view;draw()};
    function duration(seconds){
      if(seconds==null)return "—";
      if(seconds<3600)return Math.ceil(seconds/60)+" 分钟";
      return seconds<86400?(seconds/3600).toFixed(1)+" 小时":(seconds/86400).toFixed(1)+" 天";
    }
    function tracking(target,id,signal){
      const box=create("div","track-control"),status=create("span","insight-help");
      status.setAttribute("role","status");
      const control=button("重点追踪",()=>save(!tracked));control.disabled=true;
      let tracked=false,token;
      const state=(data,success="")=>{
        tracked=data.tracked;
        control.textContent=tracked?"取消追踪":"重点追踪";control.disabled=false;
        const next=(!data.active?"分层定时未开启":!data.remaining?"今日采样预算已用完":
          tracked?"预计下次检查 "+(data.next_at*1000>Date.now()?date(data.next_at,true):"已到期，等待队列"):"开启追踪后优先按预算采样");
        note(status,success+next+"。");
        status.append(" ",link("管理采集","/nh-collector#schedule-title"));
      };
      async function save(enabled){
        control.disabled=true;note(status,"正在保存…");
        try{
          if(!token)token=(await get("/api/status",signal)).action_token;
          const r=await fetch("/api/nh/collector",{method:"POST",headers:{"Content-Type":"application/json","X-Catalog-Token":token},
            body:JSON.stringify({action:"track",nid:id,enabled}),signal:AbortSignal.any([signal,AbortSignal.timeout(15000)])});
          const result=await r.json();
          if(!r.ok){note(status,result.error||"保存失败。",true);return}
          state(result,enabled?"已加入重点追踪。":"已取消重点追踪。");
        }catch(e){if(!signal.aborted)note(status,"连接中断，结果暂无法确认，请重新查看趋势。",true)}
        finally{control.disabled=false}
      }
      box.append(control,status);target.append(box);
      note(status,"正在读取追踪状态…");
      get("/api/nh/tracking?nid="+id,signal).then(d=>state(d)).catch(e=>failure(status,e));
    }
    function details(work,site,signal){
      const stats=work.metrics[site],id=site==="nh"?work.nid:work.gid;
      const panel=create("section","trend-panel "+site),head=create("h3","",label[site]+" #"+id);
      const grid=create("dl","trend-numbers");
      const add=(title,value,hint)=>{
        const tile=create("div"),term=create("dt","",title),detail=create("dd","",value);
        if(hint)detail.title=hint;
        tile.append(term,detail);grid.append(tile);
      };
      const time=stamp=>stamp?date(stamp,true):"—";
      panel.append(head);
      if(shown.comparisons.length)panel.append(create("p","insight-help",work.title));
      add("最近采样",time(stats.latest),stats.latest&&date(stats.latest));
      add("最高单日净增",signed(stats.peak?.count),time(stats.peak?.at));
      for(const [period,caption] of [[1,"首日"],[7,"首周"],[30,"首月"]]){
        const point=stats.first[period];add(caption+"收藏",fmt(point?.count),time(point?.at));
      }
      for(const n of [1000,5000,10000]){
        const p=stats.thresholds[n];add("首见 ≥ "+fmt(n),duration(p?.seconds),time(p?.at));
      }
      panel.append(grid);
      const speed=create("div","speed-list");
      for(const hours of [6,24,168,720]){
        const v=stats.speeds[hours];
        if(!v)continue;
        const m=create("div");
        m.append(create("b","",hours<48?hours+" 小时":hours/24+" 天"),create("span","",signed(v.speed)+" / 时"),
          create("span","","较上期 "+signed(v.acceleration)+" / 时"));
        m.title=date(v.start)+" 至 "+date(v.end);speed.append(m);
      }
      if(speed.childElementCount)panel.append(speed);
      if(site==="nh")tracking(panel,id,signal);
      return panel;
    }
    async function loadTrend(){
      const key=$("trend-site").value,query=new URLSearchParams({[key]:$("trend-id").value.trim(),days:$("trend-days").value});
      for(const box of comparisons.children)query.append("compare",box.querySelector("select").value+":"+box.querySelector("input").value.trim());
      controller?.abort();
      const request=controller=new AbortController();
      note($("trend-note"),"正在读取历史和结算排名…");
      $("chart-card").hidden=true;
      try{
        const data=await get("/api/trend?"+query,request.signal);
        if(request.signal.aborted)return;
        shown=data;
        const works=[data,...data.comparisons];
        $("trend-title").textContent=works.length>1?works.length+" 部作品对比":data.title;
        $("chart-card").hidden=false;
        $("chart-site").value=works.length>1?"primary":"both";
        draw();
        const panels=works.flatMap(w=>Object.keys(w.metrics).map(site=>details(w,site,request.signal)));
        $("trend-facts").replaceChildren(...panels,create("p","insight-help facts-note",
          "里程碑使用已有全部历史。首日、首周和首月取截止前最近的有效读数。达标用时按首次观测计算，实际可能更早。无数据或采样缺口过大显示 —。"));
        const n=works.reduce((s,w)=>s+w.ex.length+w.nh.length,0);
        note($("trend-note"),"已读取 "+fmt(n)+" 条区间读数。"+(works.length>1?"每部作品默认展示所选站点，可切换双站对比。":""));
        history.replaceState(null,"","/trends?"+query);
      }catch(e){failure($("trend-note"),e)}
    }
    form.onsubmit=e=>{e.preventDefault();loadTrend()};
    $("trend-days").onchange=()=>{if($("trend-id").value)form.requestSubmit()};
    $("recent-site").onchange=()=>loadBoard();
    const key=params.has("nid")?"nid":"gid";
    $("trend-site").value=key;
    $("recent-site").value=key==="nid"?"nh":"ex";
    if(["1","7","30","90","365"].includes(params.get("days")))$("trend-days").value=params.get("days");
    for(const item of params.getAll("compare"))addWork(...item.split(":"));
    if(params.get(key)){$("trend-id").value=params.get(key);loadTrend()}
    loadBoard();
  }
})();
