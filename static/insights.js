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
    async function quality(){
      if(qualityRequest)return;
      const request=qualityRequest=new AbortController();
      $("quality-refresh").disabled=true;
      $("quality-cancel").hidden=false;
      note($("quality-note"),"正在统计两站收藏读数和增长样本…");
      try{
        const data=await get("/api/reading-quality",request.signal);
        if(request.signal.aborted)return;
        const cards=[qualityCard("ex",data.ex)];
        if(data.nh)cards.push(qualityCard("nh",data.nh));
        $("quality-data").replaceChildren(...cards);
        $("quality-refresh").textContent="刷新统计";
        note($("quality-note"),date(data.at)+" 统计完成。0 收藏计入已采集，失败记录按全库统计。"+
          "点击带颜色的数字可查看相应作品。增长榜只展示正增长。"+
          (data.nh?"":data.nh_pending?" N 站索引尚未就绪，请稍后刷新。":" 尚未安装 N 站目录。"));
      }catch(err){
        note($("quality-note"),(request.signal.aborted?"已取消统计。":err.message+" 请重试。")+
          ($("quality-data").childElementCount?"已保留上次结果。":""),!request.signal.aborted);
      }finally{
        qualityRequest=null;$("quality-cancel").hidden=true;$("quality-refresh").disabled=false;
      }
    }
    $("quality-refresh").onclick=quality;
    $("quality-cancel").onclick=()=>qualityRequest?.abort();
    if(location.hash==="#quality")quality();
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

})();
