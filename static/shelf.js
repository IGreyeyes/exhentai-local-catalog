"use strict";
(() => {
  const byId=id=>document.getElementById(id);
  const root=document.documentElement;
  const make=(tag,cls="",text="")=>{
    const el=document.createElement(tag);
    el.className=cls;el.textContent=text;return el;
  };
  // WebView2 can defer load indefinitely for external SVG <use> in a hidden window.
  fetch("/icons.svg").then(r=>r.text()).then(xml=>{
    const sprite=new DOMParser().parseFromString(xml,"image/svg+xml").documentElement;
    if(sprite.localName!=="svg")throw Error();
    sprite.setAttribute("width","0");sprite.setAttribute("height","0");
    sprite.setAttribute("aria-hidden","true");sprite.classList.add("shelf-symbols");
    document.body.prepend(document.importNode(sprite,true));
  }).catch(()=>{document.querySelector(".topbar").append(make("small","","工具图标未加载，请刷新。"))});
  function icon(name){
    const ns="http://www.w3.org/2000/svg";
    const svg=document.createElementNS(ns,"svg"),use=document.createElementNS(ns,"use");
    svg.setAttribute("class","glyph "+name);
    svg.setAttribute("viewBox","0 0 24 24");svg.setAttribute("aria-hidden","true");
    use.setAttribute("href","#i-"+name);svg.append(use);return svg;
  }
  function tool(name,label,click){
    const b=make("button","icon-tool");
    b.type="button";b.title=label;b.setAttribute("aria-label",label);
    b.append(icon(name));b.onclick=click;return b;
  }
  function drawer(title){
    const panel=make("dialog","side-drawer");
    const bar=make("div","drawer-header"),body=make("div","drawer-body");
    panel.setAttribute("aria-label",title);
    bar.append(make("h2","",title),tool("x","关闭",()=>panel.close()));
    panel.append(bar,body);document.body.append(panel);
    panel.addEventListener("click",e=>{if(e.target===panel&&e.clientX<panel.getBoundingClientRect().left)panel.close()});
    return {panel,bar,body};
  }

  const sidebar=document.querySelector(".sidebar"),topbar=document.querySelector(".topbar");
  const railTitle=sidebar.querySelector(".brand");
  railTitle.innerHTML='<svg viewBox="0 0 36 36" width="34" height="34" aria-hidden="true"><path fill="currentColor" d="M3 6.8C3 4.7 4.7 3 6.8 3H32l-4.8 7.4H11.3v4h14.1l-4.2 6.5h-9.9v4.6H31L26.2 33H6.8C4.7 33 3 31.3 3 29.2Z"/><path fill="currentColor" opacity=".53" d="M29.7 14.4 34 14.4 29.8 20.9 25.5 20.9Z"/></svg><strong>ExCatalog</strong>';
  const links=[...sidebar.querySelectorAll(".nav-item")];
  const glyphs=["search","library-big","cloud-download","database","globe","history","circle-help"];
  links.forEach((a,i)=>a.querySelector("span")?.replaceWith(icon(glyphs[i])));
  function pageLink(href,glyph,label,cls=""){
    const link=make("a","nav-item "+cls,label);
    link.href=href;
    link.prepend(icon(glyph));
    if(location.pathname.replace(/\/$/,"")===href){
      link.classList.add("selected");link.setAttribute("aria-current","page");
    }
    return link;
  }
  const browse=make("a","nav-item tag-browser-link","全部标签");
  browse.href="/tags";browse.prepend(icon("tags"));
  if(document.body.classList.contains("tags-page")){
    browse.classList.add("selected");browse.setAttribute("aria-current","page");
    browse.href=location.href;
  }
  links[0].after(browse);
  const alerts=pageLink("/alerts","bell","新作提醒");
  const unread=make("small");
  alerts.append(unread);
  links[0].after(pageLink("/recommendations","sparkles","为你推荐"),alerts,
    pageLink("/following","users","我的关注"),pageLink("/folders","folder","我的收藏夹"));
  async function refreshUnread(){
    if(document.hidden||window.catalogStopped)return;
    try{
      const response=await fetch("/api/discovery/unread");
      if(!response.ok)throw Error();
      const data=await response.json();
      unread.textContent=data.unread?data.unread.toLocaleString():"";
      unread.title=data.unread+" 部未查看";
    }catch{unread.textContent="·";unread.title="暂时无法确认未查看数量"}
  }
  document.addEventListener("catalog:alerts",refreshUnread);
  document.addEventListener("visibilitychange",refreshUnread);
  refreshUnread();setInterval(refreshUnread,60000);
  const nCollector=make("a","nav-item nav-nh-collector","N 站采集");
  nCollector.href="/nh-collector";
  nCollector.prepend(icon("layers"));
  if(document.body.classList.contains("nh-collector-page")){
    nCollector.classList.add("selected");
    nCollector.setAttribute("aria-current","page");
  }
  links[2].after(nCollector);
  sidebar.querySelector(".nav-caption").textContent="作品浏览";
  links[1].after(pageLink("/ranking","chart-no-axes-column","热门排行"),
    pageLink("/trends","trending-up","收藏数趋势"));
  nCollector.after(pageLink("/server-status","monitor","服务器运行状态"),
    pageLink("/matches","folder-sync","跨站匹配"),
    pageLink("/maintenance#cloud-sync-section","cloud","在线同步","nav-sync"));
  const stateNames={planned:"待看",reading:"在看",watched:"看过",ignored:"不看"};
  const stateIcons={planned:"bookmark",reading:"book-open",watched:"heart",ignored:"circle-slash"};
  const reading=make("div","rail-states");
  reading.append(make("div","nav-caption","个人中心"),pageLink("/statistics","chart-no-axes-column","阅读统计"));
  const stateLinks={};
  for(const [key,name] of Object.entries(stateNames)){
    const link=make("a","nav-item",name);
    link.href="/records?state="+key;link.prepend(icon(stateIcons[key]));
    link.append(make("small"));reading.append(link);stateLinks[key]=link;
  }
  const recordsLink=sidebar.querySelector('a[href="/records"]');
  recordsLink?.append(make("small"));
  const maintenance=sidebar.querySelector('a[href="/maintenance"]');
  links[2].before(reading,make("div","nav-caption tools-caption","数据管理"));
  links[4].before(make("div","nav-caption tools-caption","系统与帮助"));
  maintenance.href="/maintenance#backup-section";
  if(document.body.classList.contains("maintenance-page")){
    const sync=sidebar.querySelector(".nav-sync");
    function selectedTool(){
      const online=location.hash==="#cloud-sync-section" || !location.hash;
      sync.classList.toggle("selected",online);
      if(online){
        sync.setAttribute("aria-current","page");
        maintenance.classList.remove("selected");maintenance.removeAttribute("aria-current");
      }else {
        sync.removeAttribute("aria-current");
        const active=location.hash!=="#network-section"&&!document.querySelector("#network-section:not([hidden])");
        maintenance.classList.toggle("selected",active);
        if(active)maintenance.setAttribute("aria-current","page");else maintenance.removeAttribute("aria-current");
      }
    }
    selectedTool();
    addEventListener("hashchange",selectedTool);
    addEventListener("popstate",selectedTool);
    document.addEventListener("click",e=>{
      if(e.target.closest('a[href*="#"],a[href="/maintenance"]'))queueMicrotask(selectedTool);
    });
  }
  sidebar.querySelector(".nav-caption-secondary")?.remove();
  const railStatus=make("a","rail-status");
  railStatus.href="/#collector-panel";
  sidebar.append(railStatus);
  function counts(summary){
    for(const [key,link] of Object.entries(stateLinks)){
      link.lastChild.textContent=summary.states[key].toLocaleString();
    }
    recordsLink.lastChild.textContent=summary.total.toLocaleString();
    const selected=byId("record-state")?.value;
    if(selected){
      for(const [key,link] of Object.entries({...stateLinks,all:recordsLink})){
        const active=key===(stateLinks[selected]?selected:"all");
        link.classList.toggle("selected",active);
        if(active)link.setAttribute("aria-current","page");else link.removeAttribute("aria-current");
      }
    }
  }
  function progress(job,label){
    const line=make("div","rail-line");
    line.append(icon("cloud-download"),"E/EX 采集",make("small","",job?label:"空闲"));
    railStatus.replaceChildren(line);
    if(job?.total){
      const meter=make("progress"),summary=make("div","rail-line");
      meter.max=job.total;meter.value=job.done??(job.cached+job.succeeded+job.failed);
      meter.setAttribute("aria-label","采集进度");
      summary.append(meter.value.toLocaleString()+" / "+meter.max.toLocaleString(),make("span","",Math.floor(meter.position*100)+"%"));
      railStatus.append(meter,summary);
    }
  }
  progress(null);
  const mobile=matchMedia("(max-width:760px)");
  const veil=make("div","nav-veil");document.body.append(veil);
  function hideNav(){document.body.classList.remove("show-nav")}
  veil.onclick=hideNav;
  sidebar.addEventListener("click",hideNav);
  topbar.prepend(tool("panel-left","切换导航",()=>document.body.classList.toggle(mobile.matches?"show-nav":"hide-nav")));
  document.querySelectorAll("[data-symbol]").forEach(n=>n.append(icon(n.dataset.symbol)));
  const tools=make("div","shelf-tools");
  const theme=tool("moon","深色模式",()=>{prefs.dark=!prefs.dark;applyPrefs(true)});
  const settings=drawer("显示设置");
  const prefResult=make("p","pref-result");
  prefResult.setAttribute("role","status");
  const sizes=make("div","shelf-switch");
  const prefs={size:1,dark:false,pages:true,quick:true};
  try{Object.assign(prefs,JSON.parse(localStorage.getItem("catalog-display")))}catch{}
  function applyPrefs(save=false){
    root.classList.toggle("dark",prefs.dark);
    root.classList.toggle("hide-pages",!prefs.pages);
    root.classList.toggle("hide-quick",!prefs.quick);
    root.dataset.size=prefs.size;
    theme.replaceChildren(icon(prefs.dark?"sun":"moon"));
    theme.title=prefs.dark?"浅色模式":"深色模式";theme.setAttribute("aria-label",theme.title);
    [...sizes.children].forEach((b,i)=>b.setAttribute("aria-pressed",String(i===prefs.size)));
    if(!save)return;
    try{localStorage.setItem("catalog-display",JSON.stringify(prefs));prefResult.textContent="显示设置已保存"}
    catch{prefResult.textContent="仅本页生效，无法保存到浏览器。";theme.title=prefResult.textContent}
  }
  for(const [i,name] of ["小","标准","大"].entries()){
    const b=make("button","",name);
    b.onclick=()=>{prefs.size=i;applyPrefs(true)};sizes.append(b);
  }
  settings.body.append(make("h3","","封面大小"),sizes);
  for(const [key,title] of [["pages","显示封面页数"],["quick","显示常用标签"]]){
    const label=make("label","display-option",title),input=make("input");
    input.type="checkbox";input.checked=prefs[key];
    input.onchange=()=>{prefs[key]=input.checked;applyPrefs(true)};
    label.append(input);settings.body.append(label);
  }
  settings.body.append(prefResult);
  tools.append(theme,tool("settings","显示设置",()=>settings.panel.showModal()));
  topbar.append(tools);applyPrefs();

  const collector=byId("collector-panel");
  let savedY=0;
  function route(){
    if(!collector)return;
    hideNav();
    const active=location.hash==="#collector-panel";
    const switching=active!==document.body.classList.contains("collecting-page");
    if(switching&&active)savedY=scrollY;
    document.body.classList.toggle("collecting-page",active);
    topbar.querySelector("strong").textContent=active?"E/EX 采集":"综合搜索";
    for(const a of links.slice(0,3)){
      const current=active?a.classList.contains("nav-collector"):a.getAttribute("href")==="/";
      a.classList.toggle("selected",current);
      if(current)a.setAttribute("aria-current","page");else a.removeAttribute("aria-current");
    }
    if(active)collector.open=true;
    if(switching)scrollTo(0,active?0:savedY);
  }
  if(collector){
    const searchLink=sidebar.querySelector('a.nav-item[href="/"]');
    function switchTo(active){
      hideNav();
      if(active===document.body.classList.contains("collecting-page"))return;
      history.pushState(null,"",location.pathname+location.search+(active?"#collector-panel":""));
      route();
    }
    for(const a of [searchLink,...document.querySelectorAll('a[href="#collector-panel"], a[href="/#collector-panel"]')]){
      a.addEventListener("click",e=>{
        if(e.defaultPrevented||e.button!==0||e.ctrlKey||e.metaKey||e.shiftKey||e.altKey)return;
        e.preventDefault();switchTo(a!==searchLink);
      });
    }
    collector.querySelector("summary").onclick=e=>e.preventDefault();
    addEventListener("hashchange",route);
    addEventListener("popstate",route);route();
  }else if(!document.body.classList.contains("monitor-page")){
    async function poll(){
      if(!document.hidden&&!window.catalogStopped){
        try{
          const r=await fetch("/api/collector");
          if(!r.ok)throw Error();
          const {job}=await r.json();
          progress(job,({paused:"已暂停",running:"采集中",completed:"已完成",failed:"失败",stopped:"已结束"})[job?.state]||"查看任务");
        }catch{railStatus.textContent="采集进度暂不可用"}
      }
      setTimeout(poll,15000);
    }
    poll();
  }

  const view=byId("search-view")||byId("record-view"),feedback=make("span","view-feedback");
  feedback.setAttribute("role","status");
  function viewFeedback(text){feedback.textContent=text}
  if(view){
    const switcher=make("div","shelf-switch");
    const sync=()=>[...switcher.children].forEach(b=>{
      b.setAttribute("aria-pressed",String(b.value===view.value));b.disabled=view.disabled;
    });
    for(const [mode,name] of [["thumbnails","layout-grid"],["extended","panels-top-left"],["compact","list"],["minimal","rows-3"]]){
      const b=tool(name,[...view.options].find(o=>o.value===mode).textContent,()=>{
        if(view.value===mode)return;
        view.value=mode;viewFeedback("正在保存…");view.dispatchEvent(new Event("change"));sync();
      });
      b.value=mode;switcher.append(b);
    }
    new MutationObserver(sync).observe(view,{attributes:true,attributeFilter:["disabled"]});
    const label=view.closest("label");label.hidden=true;label.after(switcher,feedback);sync();
  }
  const cards=new WeakMap();
  const details=drawer("作品详情");
  const counter=make("span","detail-index");
  let activeCard;
  const previous=tool("chevron-left","上一部",()=>move(-1));
  const next=tool("chevron-right","下一部",()=>move(1));
  details.bar.lastChild.before(counter,previous,next);
  function move(direction){
    const target=direction<0?activeCard.previousElementSibling:activeCard.nextElementSibling;
    if(cards.has(target))show(target);
  }
  document.addEventListener("keydown",e=>{
    if(e.key==="Escape")hideNav();
    if(!details.panel.open||document.querySelector(".review-dialog[open],.folder-dialog[open]")||e.altKey||e.ctrlKey||e.metaKey)return;
    if(e.key==="ArrowLeft")move(-1);
    if(e.key==="ArrowRight")move(1);
  });
  function mark(card,item,busy=false){
    const b=card.querySelector(".book-mark");
    if(!b)return;
    b.disabled=busy;b.dataset.state=item.reading_state;
    b.title="阅读状态："+(stateNames[item.reading_state]||"未分类");
    b.setAttribute("aria-label",b.title);
    b.replaceChildren(icon(stateIcons[item.reading_state]||"bookmark"));
  }
  function show(card){
    const {item,options}=cards.get(card);
    activeCard=card;
    const siblings=[...card.parentElement.children];
    counter.textContent=(siblings.indexOf(card)+1)+" / "+siblings.length;
    previous.disabled=!card.previousElementSibling;next.disabled=!card.nextElementSibling;
    const works=window.galleryCards.render(item,{...options,detail:true,view:"extended",recordControls:false,onSelect:null,
      onTag:t=>{details.panel.close();options.onTag(t)}});
    const states=make("div","detail-states"),status=make("p","reading-result");
    status.setAttribute("role","status");
    function update(){
      for(const button of states.children)button.setAttribute("aria-pressed",String(button.value===item.reading_state));
      status.textContent=stateNames[item.reading_state]?"已标记为「"+stateNames[item.reading_state]+"」":"未分类";
    }
    for(const [state,name] of Object.entries(stateNames)){
      const button=tool(stateIcons[state],name,async()=>{
        const value=state===item.reading_state?"none":state;
        for(const b of states.children)b.disabled=true;
        status.textContent="正在保存阅读状态…";
        try{
          const result=await options.onState([item.gid],value);
          if(!result||result.error)throw new Error(result?.error||"状态暂无法确认，请刷新后核对。");
          item.reading_state=result.state;
          update();mark(card,item);
          if(value==="none")status.textContent="已取消阅读标记";
        }catch(err){status.textContent=err instanceof TypeError?"连接中断，保存结果暂无法确认。":err.message}
        finally{for(const b of states.children)b.disabled=false}
      });
      button.value=state;button.append(name);states.append(button);
    }
    update();
    const head=works.querySelector(".saved-card-head");
    head.querySelector(".saved-id")?.before(make("span","",item.collection_status==="marked"?"仅阅读标记":""));
    const intro=make("div","detail-intro");
    const cover=works.querySelector(".saved-cover"),info=works.querySelector(".saved-content");
    const tags=works.querySelector(".saved-tag-section");
    const count=works.querySelector(".saved-count");
    const footer=works.querySelector(".saved-card-footer");
    intro.append(cover,info);
    details.body.replaceChildren(intro,count,make("h3","","阅读状态"),states,status,tags,footer);
    if(item.metadata_available)window.libraryTools?.detail(status,item);
    const stamps=make("div","reading-stamps");
    count.after(stamps);
    const paired=make("p","paired-reading","当前合并显示最新标记和两站点开次数。解绑后分别显示原记录，合并期间的操作保留在 E/EX。");
    states.after(paired);
    function readings(){
      stamps.replaceChildren();
      for(const [site,time,available] of [["E/EX",item.favorite_checked_at??item.checked_at,item.gid>0],["N 站",item.native?.checked_at,item.nid]]){
        if(!available)continue;
        const stamp=make("div");
        stamp.append(make("span","",site+" 收藏数采集时间"),make("strong","",time?new Date(time*1000).toLocaleString("zh-CN",{hour12:false}):"暂无读数"));
        stamps.append(stamp);
      }
      paired.hidden=!(item.gid>0&&item.nid);
    }
    readings();
    intro.addEventListener("catalog:edition-changed",()=>{readings();update();mark(card,item)});
    if(window.catalogTrends && item.metadata_available){
      const pane=make("section","inline-trend");
      tags.before(pane);
      window.catalogTrends.inline(pane,item);
    }
    if(!details.panel.open)details.panel.showModal();
    details.panel.scrollTop=0;
  }
  const titleObserver=new ResizeObserver(entries=>{
    for(const {target:title} of entries){
      if(!title.isConnected){titleObserver.unobserve(title);continue;}
      const toggle=title.parentElement?.querySelector(".title-toggle");
      if(!toggle)continue;
      toggle.hidden=!title.classList.contains("expanded")&&title.scrollHeight<=title.clientHeight+1;
    }
  });
  function decorate(card,item,options){
    cards.set(card,{item,options});
    const cover=card.querySelector(".saved-cover");
    if(cover){
      const img=cover.querySelector("img");
      const opener=tool("book-open","查看作品详情",()=>show(card));
      opener.replaceChildren(img);opener.className="cover-opener";
      cover.prepend(opener);
    }
    const b=tool("bookmark","阅读状态",()=>show(card));b.classList.add("book-mark");
    if(options.view!=="thumbnails"){
      card.querySelector(".saved-card-head").append(b);
      mark(card,item);return;
    }
    card.classList.add("book-tile");
    const title=card.querySelector(".saved-title");
    const pick=card.querySelector(".record-select");
    const help=card.querySelector('a[href*="catalog-section"]');
    if(item.filecount!=null){
      const pages=make("span","page-count",item.filecount+"P");
      pages.prepend(icon("layers"));cover.append(pages);
    }
    if(pick)cover.append(pick);
    if(item.collection_status==="failed"||!item.metadata_available||item.removed||item.replaced||item.expunged){
      cover.append(make("span","book-warning",!item.metadata_available?"缺少目录":item.collection_status==="failed"?"抓取失败":item.replaced?"旧版本":"已移除 / 隐藏"));
    }
    const metrics=make("div","book-metrics"),ratio=item.favorite_rating;
    function figure(glyph,value,tip){
      const m=make("span","",value);
      m.title=tip;m.setAttribute("aria-label",tip);m.prepend(icon(glyph));metrics.append(m);
    }
    figure("star",item.rating==null?"未知":Number(item.rating).toFixed(2),"平均评分");
    figure("heart",item.favorite_count?.toLocaleString()??"未知","已记录收藏数");
    figure("trending-up",ratio?.state==="rated"?Number(ratio.value).toFixed(1):"未知",card.querySelector(".saved-ratio").title);
    const indicator=metrics.lastChild, rating=card.querySelector(".saved-ratio");
    indicator.setAttribute("aria-label",rating.textContent);
    indicator.title=rating.textContent+" · "+rating.title;
    if(item.match_mode || item.nid){
      const counts=make("div","station-counts");
      if(item.gid>0) counts.append(make("b","ex-count","E/EX "+(item.favorite_count?.toLocaleString()??"—")));
      if(item.nid) counts.append(make("b","nh-count","N "+(item.nh_favorites?.toLocaleString()??"—")));
      metrics.children[1].remove();
      if(item.gid<0)metrics.replaceChildren();
      for(const el of counts.children){
        const stamp=el.classList.contains("ex-count")?(item.favorite_checked_at??item.checked_at):item.native?.checked_at;
        el.title=stamp?"采集于 "+new Date(stamp*1000).toLocaleString("zh-CN",{hour12:false}):"暂无收藏数读数";
      }
      metrics.prepend(counts);
      if(item.gid<0)metrics.append(make("span","native-id","N #"+item.nid));
      const label=item.gid<0?"N 站":item.nid?(item.match_mode==="manual"?"手动绑定":"双站"):item.match_mode==="pending"?"待确认":"E/EX";
      cover.append(make("span","station-badge "+(item.nid?"paired":""),label));
    }
    const toggle=tool("chevron-down","展开完整标题",()=>{
      const expanded=title.classList.toggle("expanded");
      toggle.setAttribute("aria-expanded",String(expanded));
      toggle.title=expanded?"收起标题":"展开完整标题";
      toggle.setAttribute("aria-label",toggle.title);
      if(!expanded&&title.scrollHeight<=title.clientHeight+1)toggle.hidden=true;
    });
    toggle.classList.add("title-toggle");toggle.hidden=true;
    toggle.setAttribute("aria-expanded","false");
    title.id="book-title-"+item.gid;
    toggle.setAttribute("aria-controls",title.id);
    card.replaceChildren(cover,title,b,toggle,metrics);
    titleObserver.observe(title);
    if(help)card.append(help);
    mark(card,item,options.recordBusy);
  }
  function rate(job,requests){
    const n=job?.per_hour;
    const eta=job?.eta;
    const remaining=eta==null?"":eta<60?"约 "+eta+" 秒":eta<3600?"约 "+Math.ceil(eta/60)+" 分钟":
      "约 "+Math.floor(eta/3600)+" 小时 "+Math.ceil(eta%3600/60)+" 分钟";
    return ["本次请求 "+Number(requests||0).toLocaleString()+" 次",n?n.toLocaleString()+" 部/小时":"速度统计中",remaining && "剩余 "+remaining].filter(Boolean).join(" · ");
  }
  window.shelf={decorate,mark,progress,counts,viewFeedback,rate};
})();
