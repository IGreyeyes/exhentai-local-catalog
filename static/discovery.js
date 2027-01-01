"use strict";
(() => {
  const $=id=>document.getElementById(id);
  const {create,button,link,note,status,request,get,post}=window.libraryTools;
  const {fmt,date}=window.catalogTrends;
  const page=location.pathname.split("/")[1];
  const title={recommendations:"为你推荐",folders:"我的收藏夹",following:"我的关注",
    alerts:"新作提醒",creator:"创作主页",statistics:"阅读统计"}[page];
  const body=$("discover-body"),actions=$("discover-actions"),feedback=$("discover-feedback");
  const view=$("discover-view"),progress=$("discover-load"),list=$("discover-list");
  const heading=$("discover-title"),subtitle=$("discover-subtitle");
  const pick=window.libraryTools.selection($("discover-select"),()=>{if(page==="creator")load()});
  const creatorURL=tag=>"/creator?tag="+encodeURIComponent(tag);
  const kind=tag=>tag.startsWith("artist:")?"作者":"社团";
  const plain=tag=>tag.slice(tag.indexOf(":")+1);
  const words=(t,labels)=>labels?.[t]?.translated?labels[t].name:plain(t);
  const short=stamp=>stamp?new Date(stamp*1000).toLocaleDateString("zh-CN"):"未知";
  const row=(...children)=>{const r=create("div","discovery-row");r.append(...children);return r};
  let query=new URLSearchParams(location.search),last,session,loading,writing=false,setup=false;
  let watchTimer,manualCheck=false;
  document.title=title+" · ExCatalog";
  $("page-title").textContent=heading.textContent=title;

  function change(values,keep=false){
    if(writing)return;
    if(!keep){query.delete("page");pick.reset()}
    for(const [k,v] of Object.entries(values))v?query.set(k,v):query.delete(k);
    history.pushState(null,"",location.pathname+(query.size?"?"+query:""));
    load(keep);
  }
  function choice(name,options,current,onchange){
    const select=create("select");
    select.setAttribute("aria-label",name);
    for(const [key,label] of Object.entries(options))select.add(new Option(label,key));
    select.value=current;
    select.onchange=()=>onchange(select.value);
    return select;
  }
  function check(text,flag,handler){
    const label=create("label","discovery-check"),box=create("input");
    box.type="checkbox";box.checked=flag;
    box.onchange=()=>handler(box);
    label.append(box,text);return label;
  }
  function empty(message,text,url){
    const box=create("div","discover-empty");
    box.append(create("p","",message));
    if(url)box.append(link(text,url,"button secondary"));
    return box;
  }
  function numbers(entries){
    const list=create("dl","discover-summary");
    for(const [name,value,hint] of entries){
      const block=create("div");
      block.append(create("dt","",name),create("dd","",typeof value==="number"?fmt(value):value??"—"));
      if(hint)block.append(create("small","",hint));
      list.append(block);
    }
    return list;
  }
  function chart(name,values,href,labels,scale){
    const box=create("section","discover-chart");
    box.append(create("h3","",name));
    const max=scale||Math.max(...Object.values(values),1);
    const names=labels?Object.keys(values).map(k=>words(k,labels)):[];
    for(const [key,n] of Object.entries(values)){
      let label=labels?words(key,labels):key;
      if(names.indexOf(label)!==names.lastIndexOf(label))label+=" · "+labels[key].namespace_name;
      const line=create("div","chart-line"),bar=create("progress");
      bar.max=max;bar.value=n;bar.setAttribute("aria-label",label+" "+fmt(n)+" 部");
      const text=href?link(label,href(key)):create("span","",label);
      text.title=labels?key:label;
      line.append(text,bar,create("b","",fmt(n)));box.append(line);
    }
    if(!Object.keys(values).length)box.append(create("p","discovery-hint","暂无可统计记录"));
    return box;
  }
  async function mutate(section,data,pending,options={}){
    if(writing)return;
    writing=true;view.inert=actions.inert=true;
    note(feedback,pending);
    try{
      const result=await post(section,data);
      note(feedback,result.message);
      if(options.undo){
        feedback.append(" ",button("撤销",()=>mutate("feedback",{action:"undo",work:options.undo},
          "正在撤销推荐反馈…"),"discovery-text"));
      }
      if(options.refresh!==false)await load();
      if(section==="alerts")document.dispatchEvent(new Event("catalog:alerts"));
      return result;
    }catch(e){note(feedback,e.message,true)}
    finally{writing=false;view.inert=actions.inert=false}
  }
  function card(item,data,labels){
    const target=$("link-target").value==="e-hentai.org"?"e-hentai.org":"exhentai.org";
    item.source_url=item.gallery_path?"https://"+target+item.gallery_path:null;
    item.checked_at=item.favorite_checked_at;
    item.source=item.favorite_source;
    const el=window.galleryCards.render(item,{
      view:"thumbnails",tags:[],labels,collectorIdentity:data.collector_identity,
      selected:pick.selected,onSelect:pick.onSelect,tagHint:"按此标签搜索",
      onTag:t=>location.assign("/?"+new URLSearchParams({site:data.ready?"all":"ex",tag:t})),
      onState:async ([gid],state)=>{
        const result=await post("/api/search/mark",{gid,state});
        item.reading_state=result.state;
        document.dispatchEvent(new Event("catalog:alerts"));
        return result;
      }
    });
    const extra=create("div","discover-card-info");
    if(item.reasons){
      for(const text of item.reasons)extra.append(create("span","reason",text));
      if(item.heat){
        const signal=item.heat;
        extra.append(link(date(signal.at,true)+" · 查看收藏趋势 →",
          "/trends?"+(signal.site==="nh"?"nid="+item.nid:"gid="+item.gid),"discovery-text"));
      }
      extra.append(row(button("不感兴趣",()=>hide(item,"hide"),"discovery-text"),
        button("减少同类",()=>hide(item,"less"),"discovery-text")));
    }else if(item.alerts){
      const hits=item.alerts;
      const badge=hits.some(h=>h.is_new)?"新发布":hits.some(h=>h.published)?"旧作新达标":"新收录 · 日期未知";
      extra.append(create("b","alert-label",badge),create("span","",short(hits[0].created)+" 发现"));
      for(const h of hits){
        extra.append(h.kind==="creator"?link("关注的"+kind(h.ref)+" · "+h.name,creatorURL(h.ref)):
          create("span","reason","方案 · "+h.name));
      }
      if(item.unread)extra.append(button("标为已查看",()=>mutate("alerts",{action:"read",work:item.gid},"正在保存查看状态…"),"discovery-text"));
      else extra.append(create("span","","已查看"));
    }else{
      extra.append(create("span","",short(item.posted)+" · "+({watched:"看过",ignored:"不看",planned:"待看",reading:"在看"}[item.reading_state]||"未读")));
      const langs=item.tags.filter(t=>t.startsWith("language:")).map(t=>words(t,data.tag_labels));
      if(langs.length)extra.append(create("span","",langs.join(" / ")));
    }
    el.append(extra);
    return el;
  }
  function hide(item,action){
    mutate("feedback",{action,work:item.gid},"正在保存推荐反馈…",{undo:item.gid});
  }
  function showWorks(data){
    $("discover-results").hidden=false;
    const labels=new Map(Object.entries(data.tag_labels));
    const cards=create("div","saved-list view-thumbnails");
    cards.append(...data.items.map(item=>card(item,data,labels)));
    const messages={alerts:"这一组暂时没有提醒。",creator:"暂无符合当前筛选的作品。",
      recommendations:data.seed?"没有找到共同作者、社团或题材的其他可推荐作品。":data.mode!=="mix"&&!data.hot_candidates?
        "暂无可比的正增长样本。可先同步收藏历史或开启分层采集。":"暂无符合条件的推荐，可以调整已读选项或查看综合搜索。"};
    list.replaceChildren(data.items.length?cards:empty(messages[page],"浏览全部作品","/?site="+(session.cross.ready?"all":"ex")));
    pick.update(data.items);
    $("discover-count").textContent=fmt(data.total)+" 部 · 第 "+data.page+" / "+data.pages+" 页"+
      (data.pending?" · 匹配索引准备中，当前仅显示 E/EX":"");
    $("discover-list-title").textContent=({alerts:"提醒列表",creator:"作品目录",recommendations:data.seed?"相似作品":data.mode==="mix"?"推荐作品":"热门推荐"})[page];
    const nav=$("discover-pages");
    nav.hidden=data.pages<2;nav.replaceChildren();
    const prev=button("上一页",()=>change({page:data.page-1},true));
    const next=button("下一页",()=>change({page:data.page+1},true));
    prev.disabled=data.page<=1;next.disabled=data.page>=data.pages;
    nav.append(prev,create("span","",data.page+" / "+data.pages),next);
  }
  function recommendations(data){
    const similar=!!data.seed;
    const hot=data.mode!=="mix";
    heading.textContent=similar?"相似作品":hot?(data.settings.personalized?"个性化热门":"热门发现"):title;
    subtitle.textContent=similar?"与《"+data.title+"》有共同作者、社团或题材的其他作品。":
      !data.settings.personalized?"个性化已关闭。按本地热度、增长和发布时间探索作品。":
      data.personalized?"依据 "+fmt(data.samples)+" 部近期阅读或收藏作品、"+fmt(data.following)+" 个关注对象和 "+fmt(data.preferred.length)+" 个手动偏好标签推荐。":
      "先从本地热门和近期作品逛起。关注作者、加入收藏夹或标记阅读状态后，推荐会随之调整。";
    const toggle=(key,label)=>check(label,data.settings[key],async box=>{
      const result=await mutate("feedback",{action:"settings",settings:{...data.settings,[key]:box.checked}},"正在保存推荐设置…");
      if(!result)box.checked=!box.checked;
    });
    if(similar)actions.append(link("返回为你推荐","/recommendations","button secondary"));
    else{
      const nav=create("nav","rank-tabs hot-modes");
      nav.setAttribute("aria-label","推荐范围");
      for(const [key,title] of [["mix","综合推荐"],["hot","个性化热门"],["surge","正在飙升"],["daily","结算精选"]]){
        const b=button(title,()=>change({mode:key}),"");
        b.setAttribute("aria-pressed",String(data.mode===key));
        nav.append(b);
      }
      body.append(nav);
      if(hot){
        const info=create("p","discovery-hint");
        info.append("找到 "+fmt(data.hot_candidates)+" 部有热度变化的候选 · ",
          link("查看热门排行","/ranking?board="+(data.mode==="hot"?"live":data.mode)+"&site="+(data.ready?"nh":"ex")));
        body.append(info);
      }
      actions.append(toggle("personalized","个性化推荐"));
      if(data.settings.personalized){
        const tags=create("form","discovery-row hot-preferences"),field=create("input");
        field.placeholder="偏好标签，用逗号分隔，如 artist:studio";
        field.maxLength=2400;field.setAttribute("aria-label","偏好标签");field.value=data.preferred.join(", ");
        const save=button("保存偏好标签");save.type="submit";
        tags.onsubmit=e=>{
          e.preventDefault();
          const tags=field.value.split(/[,，]/).map(t=>t.trim()).filter(Boolean);
          mutate("feedback",{action:"tags",tags},"正在保存偏好标签…");
        };
        tags.append(field,save);
        body.append(tags,create("p","discovery-hint","可选填最多 12 个完整标签。留空保存可清除手动偏好。"));
      }
    }
    actions.append(toggle("skip_watched","排除看过"),toggle("skip_saved","排除已收藏"));
    const how=create("details","discover-details");
    how.append(create("summary","","推荐依据与反馈"),
      create("p","discovery-hint","仅在本地处理。综合评分按标签偏好 30%、作者和社团 25%、阅读与收藏习惯 20%、热度和增长各 10%、近期新作 5% 计算。最多展示 240 部。"),
      create("p","discovery-hint","热门推荐从两站的 6 小时热榜、飙升榜、24 小时增长榜和最近 48 小时内的最新有效结算榜中选取。综合评分占 70%，热榜名次和增长量最高占 30%。同一作品取表现最强的一项，双站收藏数不相加。"),
      create("p","discovery-hint","默认跳过看过、已收藏、不看、黑名单和已隐藏的作品。「减少同类」还会降低相似题材和作者的权重。缺少可比读数时不计算增长。"),
      button("重置推荐偏好",()=>{
        if(!confirm("清空偏好标签、不感兴趣、减少同类的反馈，恢复默认推荐选项？保留阅读记录、关注和收藏夹。")){
          note(feedback,"已取消重置。");return;
        }
        mutate("feedback",{action:"reset"},"正在重置推荐偏好…");
      }));
    if(data.hidden)how.querySelector("summary").append(" · 已隐藏 "+fmt(data.hidden)+" 条");
    body.append(how);
  }

  function watch(ref,active){
    return button(active?"关闭提醒":"开启提醒",()=>mutate("alerts",{action:"watch",ref,enabled:!active},
      "正在更新新作提醒…"));
  }
  function follow(ref,active){
    return button(active?"取消关注":"关注"+kind(ref),()=>{
      if(active&&!confirm("取消关注「"+plain(ref)+"」并移除此关注的提醒？")){
        note(feedback,"已取消操作，仍保留关注。");return;
      }
      mutate("alerts",{action:active?"unfollow":"follow",ref},active?"正在取消关注…":"正在保存关注…");
    },active?"button secondary":"button primary");
  }
  function watchRow(rule,summary=""){
    const card=create("article","watch-entry");
    const author=rule.kind==="creator",meta=create("div","watch-meta");
    const label=author?kind(rule.ref):"方案";
    meta.append(create("small","",label),
      author?link(rule.name,creatorURL(rule.ref)):create("strong","",rule.name));
    const state=rule.error||(!rule.enabled?"提醒已关闭":rule.checked?"上次检查 "+date(rule.checked):"等待建立基准…");
    meta.append(create("p",rule.error?"error":"",state));
    if(summary)meta.append(create("p","",summary));
    const controls=row(watch(rule.ref,!!rule.enabled));
    if(author)controls.append(follow(rule.ref,true));
    else controls.append(button("应用方案",async()=>{
      note(feedback,"正在打开筛选方案…");
      try{
        const data=await post("/api/search/library",{action:"apply",id:rule.ref});
        location.assign("/?"+data.query);
      }catch(e){note(feedback,e.message,true)}
    }));
    card.append(meta,controls);
    return card;
  }
  function waitingForRules(data){
    return data.status?.busy||data.rules?.some(r=>r.enabled&&!r.checked&&!r.error);
  }
  function followProgress(data){
    clearTimeout(watchTimer);
    if(!data.status)return;
    if(!waitingForRules(data)&&!manualCheck)return;
    const info=status();
    body.prepend(info);
    async function poll(){
      try{
        const state=await get("status");
        if(!info.isConnected)return;
        if(state.busy){
          note(info,state.message+" · "+state.done+" / "+state.total);
          watchTimer=setTimeout(poll,800);return;
        }
        if(manualCheck){
          note(feedback,state.message,!!state.errors);manualCheck=false;
        }
        document.dispatchEvent(new Event("catalog:alerts"));
        await load();
      }catch(e){
        note(info,"暂时无法确认提醒进度。"+e.message,true);
        info.append(" ",button("重新查看",poll,"discovery-text"));
      }
    }
    note(info,data.status.message||"正在准备提醒…");
    watchTimer=setTimeout(poll,500);
  }
  function following(data){
    const watches=data.rules.filter(r=>r.kind==="creator");
    subtitle.textContent="已关注 "+fmt(watches.length)+" 个作者或社团。关注后自动为新作建立提醒。";
    actions.append(link("查看新作提醒","/alerts?mode=creator","button secondary"));
    const form=create("form","discovery-row creator-search");
    const input=create("input"),submit=button("查找");
    input.type="search";input.placeholder="搜索作者或社团名称";input.maxLength=180;
    input.setAttribute("aria-label",input.placeholder);input.required=true;
    const type=choice("查找类型",{artist:"作者",group:"社团"},"artist",()=>{});
    const found=create("div","creator-hits"),result=status();
    submit.type="submit";form.append(type,input,submit);
    form.onsubmit=async e=>{
      e.preventDefault();
      const prefix=type.value+":",term=input.value.trim();
      if(!term){note(result,"请输入作者或社团名称。",true);return}
      submit.disabled=true;found.replaceChildren();
      note(result,"正在查找本地标签…");
      try{
        const q=term.startsWith(prefix)?term:prefix+term;
        const hits=await request("/api/tags?"+new URLSearchParams({q,site:"all"}));
        const links=hits.items.filter(t=>t.startsWith(prefix));
        note(result,links.length?"选择名称查看主页和关注选项。":"未找到匹配的标签，请换用其他名称。");
        for(const t of links)found.append(link(words(t,hits.labels),creatorURL(t),"author-jump"));
      }catch(e){note(result,e.message,true)}
      finally{submit.disabled=false}
    };
    body.append(form,result,found);
    const group=create("div","watch-list");
    for(const r of watches)group.append(watchRow(r));
    body.append(watches.length?group:empty("暂无关注。可以在这里查找，或从作品详情进入作者和社团主页。","去综合搜索","/"));
    followProgress(data);
  }
  function creator(data){
    const tag=data.tag,s=data.summary;
    heading.textContent=words(tag,data.labels);
    subtitle.textContent=kind(tag)+" · "+plain(tag)+"　"+short(s.first)+" 至 "+short(s.latest);
    actions.append(follow(tag,!!data.follow));
    if(data.follow)actions.append(watch(tag,!!data.follow.enabled));
    actions.append(link("我的关注","/following","button secondary"));
    if(data.follow?.error)body.append(create("p","discovery-note error",data.follow.error));
    else if(data.follow?.enabled&&!data.follow.checked){
      const info=status();body.append(info);
      note(info,"正在建立新作提醒基准…");
      async function checkFollow(){
        if(!info.isConnected)return;
        try{
          const state=await get("rules");
          const rule=state.rules.find(r=>r.ref===tag);
          if(!rule?.enabled)note(info,"提醒已关闭。");
          else if(rule.error)note(info,rule.error,true);
          else if(rule.checked)note(info,"提醒基准已建立，后续新作会显示在新作提醒中。");
          else watchTimer=setTimeout(checkFollow,1600);
        }catch{note(info,"暂时无法确认基准进度，请在新作提醒查看。",true)}
      }
      watchTimer=setTimeout(checkFollow,900);
    }
    body.append(numbers([
      ["收录作品",s.total,"双站合并 "+fmt(s.paired)+" 部"],
      ["E/EX · N 站",fmt(s.ex)+" / "+fmt(s.nh),"分别统计收录数量"],
      ["E/EX 平均评分",s.rating??"—",fmt(s.rated)+" 部有评分"],
      ["看过 · 未读",fmt(s.watched)+" / "+fmt(s.unread),"在看 "+s.reading+" · 不看 "+s.ignored],
      ["已收藏",s.saved,"多个收藏夹去重"]
    ]));
    const detail=create("details","discover-details");
    const charts=create("div","chart-grid");
    detail.append(create("summary","","收藏数分布与语言版本"));
    for(const site of ["ex","nh"]){
      const [a,b,c,d,n]=s.distribution[site];
      charts.append(chart((site==="ex"?"E/EX":"N 站")+" · "+fmt(n)+" 部有读数",
        {"0–99":a,"100–999":b,"1,000–9,999":c,"10,000 以上":d},null,null,n||1));
    }
    charts.append(chart("语言与翻译标记",data.languages,t=>"/creator?"+new URLSearchParams({tag,language:t}),data.labels));
    detail.append(charts);
    const form=create("form","discovery-row creator-controls");
    const langs={"":"全部语言"};
    for(const [t,n] of Object.entries(data.languages))langs[t]=words(t,data.labels)+" · "+fmt(n);
    form.append(choice("作品范围",{all:"全部作品",ex:"E/EX 收录",nh:"N 站收录",both:"双站收录",
      watched:"看过",unread:"未读",reading:"在看",saved:"已收藏",ignored:"不看"},query.get("mode")||"all",mode=>change({mode})),
      choice("语言与版本",langs,query.get("language")||"",language=>change({language})),
      choice("作品排序",{newest:"最新发布",oldest:"最早发布",favorites:"E/EX 收藏最高",nh_favorites:"N 站收藏最高",rating:"评分最高"},
        query.get("sort")||"newest",sort=>change({sort})));
    const input=create("input"),search=button("查找");
    input.type="search";input.placeholder="标题、章节或翻译版本";input.maxLength=200;
    input.setAttribute("aria-label",input.placeholder);
    input.value=query.get("q")||"";search.type="submit";
    form.append(input,search,check("使用黑名单",query.get("use_blacklist")!=="0",b=>change({use_blacklist:b.checked?"":"0"})));
    form.onsubmit=e=>{e.preventDefault();change({q:input.value.trim()})};
    body.append(detail,form);
  }
  function alerts(data,book,expanded){
    subtitle.textContent="未查看 "+fmt(data.unread)+" 部。目录、采集或同步更新后在本机检查，同一作品的多条提醒合并展示。";
    const start=button("立即检查",async()=>{
      const result=await mutate("alerts",{action:"check"},"正在启动检查…",{refresh:false});
      if(result){manualCheck=true;await load()}
    },"button primary");
    start.disabled=data.status.busy||!data.rules.some(r=>r.enabled);
    const mark=button("全部标为已查看",()=>mutate("alerts",{action:"read_all"},"正在更新全部提醒…"));
    mark.disabled=!data.unread;actions.append(start,mark);
    const detail=create("details","discover-details alert-rules");
    detail.open=expanded??!data.rules.some(r=>r.enabled);
    detail.append(create("summary","","管理提醒 · "+fmt(data.rules.filter(r=>r.enabled).length)+" 项已开启"),
      create("p","discovery-hint","开启时只记录基准，随后每部作品每项只提醒一次。按最早已知发布日期区分新发布和旧作，日期缺失单列。黑名单、看过和不看的作品会跳过。"));
    for(const saved of book.saved){
      const rule=data.rules.find(r=>r.ref===saved.id)||{name:saved.name,kind:"filter",ref:saved.id};
      detail.append(watchRow(rule,saved.summary));
    }
    if(!book.saved.length)detail.append(create("p","discovery-hint","还没有筛选方案。先到综合搜索保存一组条件。"));
    for(const r of data.rules.filter(r=>r.kind==="creator"))detail.append(watchRow(r));
    detail.append(row(link("保存筛选方案","/","discovery-text"),link("查找作者与社团","/following","discovery-text")));
    const modes={all:"全部",unread:"未查看",new:"新发布",qualified:"旧作新达标",creator:"来自关注",unknown:"日期未知"};
    const tabs=create("div","discovery-row discover-tabs");
    for(const [mode,label] of Object.entries(modes)){
      const b=button(label,()=>change({mode}),"");
      b.setAttribute("aria-pressed",String(mode===(query.get("mode")||"all")));tabs.append(b);
    }
    body.append(detail,tabs);
    if(data.status.errors)detail.open=true;
    followProgress(data);
  }

  function folders(data){
    subtitle.textContent="同一作品可放入多个收藏夹。打开收藏夹后可以继续筛选、跨页选择和移动作品。";
    const upload=create("input");
    const preview=create("section","discover-details");
    preview.hidden=true;
    upload.type="file";upload.accept=".json";upload.hidden=true;
    upload.oncancel=()=>note(feedback,"已取消选择文件。");
    upload.onchange=async()=>{
      const file=upload.files[0];
      upload.value="";
      preview.hidden=true;preview.replaceChildren();
      if(!file){note(feedback,"已取消导入。");return}
      note(feedback,"正在读取收藏夹文件…");
      try{
        if(file.size>32*1024*1024)throw Error("文件超过 32 MiB，请改用完整备份恢复。");
        const archive=JSON.parse((await file.text()).replace(/^\uFEFF/,""));
        if(archive?.format!=="ExCatalog.folders.v1"||!Array.isArray(archive.folders))throw Error("请选择导出的收藏夹 JSON 文件。");
        const names=new Set(data.folders.map(f=>f.name));
        const same=archive.folders.filter(f=>names.has(f?.name)).length;
        const cancel=button("取消导入",()=>{
          preview.hidden=true;preview.replaceChildren();note(feedback,"已取消导入。");
        });
        const apply=button("确认合并",()=>mutate("folders",{action:"import",archive},"正在合并收藏夹…"),"button primary");
        preview.append(create("strong","","导入预览 · "+file.name),create("p","discovery-hint",
          "共 "+archive.folders.length+" 个收藏夹，其中 "+same+" 个同名收藏夹会合并去重。已有内容保留。"),
          row(apply,cancel));
        preview.hidden=false;note(feedback,"已读取文件，确认合并后才会写入。");
      }catch(e){note(feedback,e instanceof SyntaxError?"文件内容不是有效的 JSON。":e.message,true)}
    };
    const exportButton=button("导出收藏夹",async()=>{
      exportButton.disabled=true;note(feedback,"正在准备个人收藏夹文件…");
      try{
        const result=await window.catalogSaveAttachment("/api/discovery/export","personal.ehfolders.json",session.action_token);
        note(feedback,result.cancelled?"已取消导出。":
          (window.catalogDesktop?"已保存":"已向浏览器提交下载")+" "+fmt(Number(result.record_count))+" 个收藏夹。"+window.catalogExportLocation());
      }catch(e){note(feedback,e instanceof TypeError?"暂时无法确认文件是否已保存，请核对保存位置。":e.message,true)}
      finally{exportButton.disabled=false}
    });
    actions.append(button("导入收藏夹",()=>upload.click()),exportButton,upload);
    const form=create("form","discovery-row create-folder"),name=create("input"),save=button("新建收藏夹",null,"button primary");
    let editing=null;
    name.maxLength=48;name.placeholder="收藏夹名称";name.required=true;
    name.setAttribute("aria-label",name.placeholder);
    save.type="submit";
    const cancel=button("取消重命名",()=>{
      editing=null;name.value="";cancel.hidden=true;
      save.textContent="新建收藏夹";note(feedback,"已取消重命名。");
    });
    cancel.hidden=true;
    form.append(name,save,cancel);
    form.onsubmit=e=>{
      e.preventDefault();
      mutate("folders",{action:editing?"rename":"create",id:editing,name:name.value.trim()},"正在保存收藏夹…");
    };
    body.append(preview,form);
    const grid=create("div","folder-grid");
    data.folders.forEach((folder,i)=>{
      const box=create("article","folder-box"),id=folder.id;
      const open=link("","/?"+new URLSearchParams({site:data.ready?"all":"ex",folder:id}),"folder-open");
      open.append(create("strong","",folder.name),create("span","",fmt(folder.total)+" 部作品"));
      const rename=button("重命名",()=>{
        name.value=folder.name;editing=id;
        save.textContent="保存名称";cancel.hidden=false;name.focus();name.select();
        note(feedback,"正在重命名「"+folder.name+"」。");
      },"discovery-text");
      const order=(action,text,disabled)=>{
        const b=button(text,()=>mutate("folders",{action,id},"正在保存排序…"),"discovery-text");
        b.disabled=disabled;return b;
      };
      const del=button("删除",()=>{
        if(!confirm("删除「"+folder.name+"」及其中 "+fmt(folder.total)+" 部作品的收藏关系？其他收藏夹、作品目录和阅读记录会保留。")){
          note(feedback,"已取消删除。");return;
        }
        mutate("folders",{action:"delete",id},"正在删除收藏夹…");
      },"discovery-text danger");
      box.append(open,row(rename,order("up","上移",i===0),order("down","下移",i===data.folders.length-1),del));grid.append(box);
    });
    body.append(data.folders.length?grid:empty("还没有收藏夹。新建后可在综合搜索或作品详情中加入作品。","去综合搜索","/"),
      create("p","discovery-hint","导出文件只含收藏夹名称、顺序和站点编号。未安装的目录或被筛选的作品会保留原编号。关注、提醒和推荐反馈请通过资料库备份保存。"));
  }
  function statistics(data){
    const s=data.summary;
    subtitle.textContent="按本机阅读记录统计。同一版本的双站记录合并，点开和标记看过分别计算。";
    actions.append(link("查看已记录","/records","button secondary"));
    body.append(numbers([
      ["标记看过",data.states.watched||0,"近 30 天标记 "+fmt(s.finished)+" 部"],
      ["点开过",s.opened,"累计点开 "+fmt(s.opens)+" 次"],
      ["近 7 天点开",s.week,"近 30 天 "+fmt(s.month)+" 部"],
      ["收藏作品",s.saved,"多个收藏夹去重"],
      ["关注",s.following,"作者和社团"]
    ]));
    const charts=create("div","chart-grid");
    const states={planned:"待看",reading:"在看",watched:"看过",ignored:"不看"};
    charts.append(chart("阅读状态",Object.fromEntries(Object.entries(states).map(([k,v])=>[v,data.states[k]||0])),
      label=>"/records?state="+Object.keys(states).find(k=>states[k]===label)));
    const url=t=>"/?"+new URLSearchParams({site:session.cross.ready?"all":"ex",tag:t});
    charts.append(chart("常读作者和社团",data.tops.authors,creatorURL,data.labels),
      chart("常见标签",data.tops.tags,url,data.labels),chart("语言与翻译标记",data.tops.languages,url,data.labels));
    body.append(charts,create("p","discovery-hint","偏好统计来自有标签的 "+fmt(s.samples)+" 部点开、在看、看过或收藏的作品，排除「不看」。一部作品的同一标签只计一次。点开次数取自「已记录」中的作品直达记录，不能代表实际阅读时长。"));
  }

  async function load(scroll=false){
    loading?.abort();
    clearTimeout(watchTimer);
    const current=loading=new AbortController();
    const expanded=body.querySelector(".alert-rules")?.open;
    note(progress,"正在读取"+title+"…");
    view.setAttribute("aria-busy","true");
    try{
      if(!setup){
        const [config,prefs]=await Promise.all([request("/api/status"),request("/api/preferences")]);
        if(current.signal.aborted)return;
        session=config;
        window.libraryTools.setToken(config.action_token);
        window.nhLinks.setup(config.nh_catalog,prefs.title_links,config.action_token,
          ()=>last?.items&&showWorks(last),()=>load());
        setup=true;
      }
      const [data,book]=await Promise.all([get(page==="following"?"rules":page,query,current.signal),
        page==="alerts"?post("/api/search/library",{action:"list"}):null]);
      if(current.signal.aborted)return;
      actions.replaceChildren();body.replaceChildren();
      last=data;
      ({recommendations,creator,alerts,folders,following,statistics})[page](data,book,expanded);
      if(data.items)showWorks(data);
      view.hidden=false;
      note(progress,"");
      if(scroll)$("discover-list-title").scrollIntoView({block:"start"});
    }catch(e){
      if(current.signal.aborted)return;
      note(progress,"读取失败。"+e.message,true);
      progress.append(" ",button("重试",()=>load(),"discovery-text"));
      if(page==="creator")progress.append(" ",link("我的关注","/following"));
    }finally{
      if(current===loading)view.removeAttribute("aria-busy");
    }
  }
  addEventListener("popstate",()=>{query=new URLSearchParams(location.search);pick.reset();load()});
  document.addEventListener("catalog:folders-changed",()=>{if(page==="creator"||page==="folders")load()});
  load();
})();
