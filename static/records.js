"use strict";
(() => {
  const $=id=>document.getElementById(id);
  const recordCategory=window.galleryCards.categoryFilter($("record-category"));
  const number=value=>Number(value||0).toLocaleString("zh-CN");
  const views=["minimal","compact","extended","thumbnails"];
  let view="thumbnails",legacyView=null,viewSaveQueue=Promise.resolve(),viewSaveRevision=0;
  try{
    const saved=localStorage.getItem("records-view");
    if(saved==="minimal-tags"){view="minimal";legacyView=view;localStorage.setItem("records-view",view);}
    else if(views.includes(saved)){view=saved;legacyView=view;}
  }catch(failure){ /* Storage can be disabled. */ }
  const labels=new Map();
  let request,current=null,applied=new URLSearchParams(),loading=false,actionToken="",actionBusy=false;
  let collection="all",jobFilter="";
  const selected=new Set();
  const pendingStates=new Set(),recordWrites=new Set();

  function node(tag,className,text){const result=document.createElement(tag);if(className)result.className=className;if(text!==undefined)result.textContent=text;return result;}
  const dateParts=window.galleryCards.dateParts;
  function remember(data={}){Object.entries(data).forEach(([key,value])=>labels.set(key,value));}
  function tagName(tag){const translated=labels.get(tag);return translated?.translated?`${translated.namespace_name}：${translated.name}`:tag;}
  function error(text=""){$("records-error").textContent=text;$("records-error").hidden=!text;}
  function busy(value){
    loading=value;$("records-list").setAttribute("aria-busy",String(value));
    $("records-list").inert=value;$("records-page").disabled=value;
    $("filter-records").disabled=value;$("refresh-records").disabled=value;
    $("records-previous").disabled=value||!current||current.page<=1;
    $("records-next").disabled=value||!current||current.page>=current.pages;
    $("records-jump").disabled=value||!current;
    $("select-record-page").disabled=value||!current;
    $("apply-bulk-state").disabled=value||actionBusy||!selected.size;
  }
  function filterFeedback(message,failed=false){
    const feedback=$("record-filter-feedback");
    feedback.hidden=!message;feedback.textContent=message;feedback.classList.toggle("error",failed);
  }
  function tagField(prefix,key,caption){
    const box=$(prefix+"-tag-box"),input=$(prefix+"-tag"),chips=$(prefix+"-chips"),list=$(prefix+"-suggestions");
    const exclude=key==="exclude_tag";
    let values=[],group="",suggestions=[],index=-1,timer,controller;
    function close(){
      clearTimeout(timer);controller?.abort();index=-1;list.hidden=true;
      input.setAttribute("aria-expanded","false");input.removeAttribute("aria-activedescendant");
    }
    function render(){
      chips.replaceChildren(...values.map(tag=>{
        const chip=node("span","tag-chip");chip.append(node("span","",tagName(tag)));
        if(labels.get(tag)?.translated)chip.append(node("small","tag-original",tag));
        const remove=node("button","","×");remove.type="button";remove.setAttribute("aria-label",`移除${caption} ${tagName(tag)} ${tag}`);
        remove.onclick=()=>{values=values.filter(value=>value!==tag);render();filterFeedback("标签已调整，待筛选。");};
        chip.append(remove);return chip;
      }));
      if(group)chips.prepend(window.tagExclusions.chip(group,()=>{
        group="";render();filterFeedback("已移除这组屏蔽标签，待筛选。");
      }));
    }
    function add(value){
      value=value.trim().toLowerCase().replace(/\$$/,"");
      if(!value)return true;
      if(!values.includes(value)){
        if(!exclude&&values.length>=12){filterFeedback(`${caption}最多可选 12 个。`,true);return false;}
        values.push(value);render();
      }
      input.value="";close();filterFeedback("标签已选择，待筛选。");return true;
    }
    async function suggest(){
      const q=input.value.trim();if(!q)return;
      const active=new AbortController();controller=active;
      try{
        const response=await fetch(window.tagSuggestions.url(q)+"&site=all",{signal:active.signal});
        const data=await response.json();if(active.signal.aborted||q!==input.value.trim())return;
        if(!response.ok)throw new Error(data.error||"标签建议读取失败");
        remember(data.labels);suggestions=data.items.filter(tag=>!values.includes(tag));
        list.replaceChildren(...suggestions.map((tag,i)=>{
          const option=window.tagSuggestions.option(tag,labels.get(tag));option.id=prefix+"-option-"+i;
          option.onpointerdown=event=>{event.preventDefault();add(tag);input.focus();};return option;
        }));
        list.hidden=!suggestions.length;input.setAttribute("aria-expanded",String(!list.hidden));
      }catch(failure){
        if(!active.signal.aborted)filterFeedback("标签建议读取失败，请重试或输入完整标签。",true);
      }
    }
    input.oninput=()=>{close();timer=setTimeout(suggest,180);};
    input.addEventListener("suggestionschange",()=>{close();suggest();});
    input.onfocus=()=>{if(list.hidden&&input.value.trim())input.oninput();};
    input.onblur=close;
    input.onkeydown=event=>{
      if(event.isComposing)return;
      if(!list.hidden&&(event.key==="ArrowDown"||event.key==="ArrowUp")){
        event.preventDefault();const step=event.key==="ArrowDown"?1:-1;
        index=index<0?(step===1?0:suggestions.length-1):(index+step+suggestions.length)%suggestions.length;
        [...list.children].forEach((option,i)=>option.setAttribute("aria-selected",String(i===index)));
        input.setAttribute("aria-activedescendant",list.children[index].id);list.children[index].scrollIntoView({block:"nearest"});
      }else if(event.key==="Enter"&&input.value.trim()){
        event.preventDefault();add(index>=0?suggestions[index]:input.value);
      }else if(event.key==="Escape")close();
    };
    document.addEventListener("pointerdown",event=>{if(!box.contains(event.target))close();});
    return {
      add,close,commit:()=>add(input.value),
      write(params){
        if(group)params.set("exclude_set",group);
        values.forEach(tag=>params.append(key,tag));
      },
      reset(params){
        close();values=params.getAll(key);
        if(exclude)group=params.get("exclude_set")||"";
        else values=values.slice(0,12);
        render();
      },
      sync(params,canonical,original){
        const sent=original.getAll(key);
        const unchanged=(!exclude||group===(original.get("exclude_set")||""))&&values.length===sent.length&&values.every((tag,i)=>tag===sent[i]);
        if(unchanged){
          values=[...canonical];
          if(exclude)group=params.get("exclude_set")||"";
          render();
        }
        params.delete(key);canonical.forEach(tag=>params.append(key,tag));
        return unchanged;
      }
    };
  }
  const included=tagField("record","tag","标签"),excluded=tagField("record-exclude","exclude_tag","屏蔽标签");
  const tagFields=[included,excluded];

  function filters(){
    const params=new URLSearchParams();
    const minimum=Number($("record-minimum").value);
    if(minimum)params.set("min_rating",String(minimum));
    params.set("tag_mode",$("record-tag-mode").value);
    const text=$("record-query").value.trim();if(text)params.set("q",text);
    params.set("sort",$("record-sort").value);params.set("age",$("record-age").value);
    params.set("state",$("record-state").value);params.set("opened",$("record-opened").value);
    params.set("collection",collection);if(jobFilter)params.set("job_id",jobFilter);
    if($("record-source").value)params.set("source",$("record-source").value);
    recordCategory.write(params);
    tagFields.forEach(field=>field.write(params));
    return params;
  }
  window.tagSuggestions.connectBrowser("records", () => {
    const params=filters();
    for(const [id,key] of [["record-tag","tag"],["record-exclude-tag","exclude_tag"]]){
      const value=$(id).value.trim();
      if(value)params.append(key,value);
    }
    return params;
  });
  async function post(path,payload){
    const response=await fetch(`/api/records/${path}`,{method:"POST",headers:{"Content-Type":"application/json","X-Catalog-Token":actionToken},body:JSON.stringify(payload),keepalive:path==="view"});
    const data=await response.json();if(!response.ok)throw new Error(data.error||"操作失败");return data;
  }
  async function writeRecord(path,payload){
    const write=post(path,payload);recordWrites.add(write);
    try{return await write;}finally{recordWrites.delete(write);}
  }
  function updateCards(){
    const items=new Map((current?.items||[]).map(item=>[String(item.gid),item]));
    $("records-list").querySelectorAll(".saved-card").forEach(card=>{
      const item=items.get(card.dataset.gid);if(!item)return;
      window.galleryCards.updateRecord(card,item,pendingStates.has(item.gid));
      card.classList.toggle("selected",selected.has(item.gid));
      const checkbox=card.querySelector(".record-select");if(checkbox)checkbox.checked=selected.has(item.gid);
    });
    renderBulk();
  }
  function savedFeedback(message){
    const deferred=applied.get("state")!=="all"||applied.get("opened")!=="all"||applied.get("sort")==="state_updated_desc";
    $("record-action-feedback").textContent=message+(deferred?" 当前列表保留位置，刷新记录后更新筛选和排序。":"");
  }
  async function markOpened(item){
    const snapshot=current;
    try{
      const saved=await writeRecord("opened",{gid:item.gid});
      if(current!==snapshot||loading)return;
      if(saved.opened_count>=item.opened_count){
        if(!item.opened_count)current.summary.opened++;
        for(const key of ["opened_count","first_opened_at","last_opened_at"])item[key]=saved[key];
        updateCards();renderOverview();savedFeedback("已保存点开记录。");
      }
    }catch(failure){error(`源站页面已经打开，但“已点开”记录保存失败：${failure.message}`);}
  }
  async function setState(gids,state,bulk=false){
    if(loading||gids.some(gid=>pendingStates.has(gid)))return;
    const snapshot=current,focused=document.activeElement;
    gids.forEach(gid=>pendingStates.add(gid));actionBusy=true;updateCards();error();
    try{
      const saved=await writeRecord("state",{gids,state});
      if(bulk)gids.forEach(gid=>selected.delete(gid));
      if(current!==snapshot||loading)return;
      const items=new Map(saved.items.map(item=>[item.gid,item]));
      for(const item of current.items){
        const updated=items.get(item.gid);if(!updated)continue;
        item.reading_state=updated.state;item.state_updated_at=updated.state_updated_at;
      }
      for(const [value,change] of Object.entries(saved.state_changes))current.summary.states[value]+=change;
      renderOverview();savedFeedback(`已保存 ${number(saved.updated)} 条阅读状态。`);
      if (current.items.some(i=>i.collection_status==="marked"&&i.reading_state==="none")) await load(current.page,false);
      return saved;
    }catch(failure){error(failure.message);return {error:failure.message};}
    finally{
      gids.forEach(gid=>pendingStates.delete(gid));actionBusy=pendingStates.size>0;updateCards();
      if(focused?.isConnected&&document.activeElement===document.body)focused.focus({preventScroll:true});
    }
  }
  function recordCard(item){
    return window.galleryCards.render(item,{
      view,tags:current.tags,labels,collectorIdentity:current.collector_identity,selected,recordControls:true,recordBusy:pendingStates.has(item.gid),
      tagHint:"在已记录作品中筛选此标签",
      onTag:tag=>{if(included.add(tag))load(1,true);$("record-filter-title").scrollIntoView({block:"start",behavior:"smooth"});},
      onSelect:(item,checked)=>{checked?selected.add(item.gid):selected.delete(item.gid);updateCards();},
      onOpen:markOpened,onState:setState,
    });
  }
  function renderOverview(){
    const {summary}=current;
    window.shelf?.counts(summary);
    const overview=[{value:"all",label:"全部记录",count:summary.total},{value:"none",label:"未分类",count:summary.states.none},{value:"planned",label:"待看",count:summary.states.planned},{value:"reading",label:"在看",count:summary.states.reading},{value:"watched",label:"看过",count:summary.states.watched},{value:"ignored",label:"不看",count:summary.states.ignored},{opened:"yes",label:"已点开",count:summary.opened},{opened:"no",label:"从未点开",count:summary.total-summary.opened}];
    $("record-state-overview").replaceChildren(...overview.map(item=>{const active=item.opened?$("record-opened").value===item.opened:item.value==="all"?$("record-state").value==="all"&&$("record-opened").value==="all":$("record-state").value===item.value;const button=node("button",`state-summary-button${active?" active":""}`);button.type="button";button.append(node("span","",item.label),node("strong","",number(item.count)));button.onclick=()=>{if(item.opened)$("record-opened").value=item.opened;else if(item.value==="all"){$("record-state").value="all";$("record-opened").value="all";}else $("record-state").value=item.value;load();};return button;}));
  }
  function render(){
    window.nhLinks.updatePanel(current.nh_catalog);
    const {summary}=current,latest=dateParts(summary.last_recorded_at||summary.last_checked_at);
    $("saved-total").textContent=number(summary.total);$("nav-count").textContent=number(summary.total);$("saved-recent").textContent=number(summary.recent_7_days);
    $("saved-latest").textContent=latest.date;$("saved-latest-time").textContent=latest.time;
    $("saved-failed").textContent=number(summary.failed);
    $("record-catalog-notice").hidden=!summary.missing_metadata;
    $("record-catalog-count").textContent=`全部记录中有 ${number(summary.missing_metadata)} 条缺少目录信息`;
    const collectionChoices=[{value:"all",label:"全部记录",count:summary.total},{value:"success",label:"采集成功",count:summary.successful??summary.total},{value:"failed",label:"抓取失败",count:summary.failed||0}];
    $("record-collection-tabs").replaceChildren(...collectionChoices.map(item=>{
      const button=node("button",`record-collection-button${item.value===collection?" active":""}${item.value==="failed"?" failed":""}`);button.type="button";button.dataset.collection=item.value;button.setAttribute("aria-pressed",String(item.value===collection));
      button.append(node("span","",item.label),node("strong","",number(item.count)));
      button.onclick=()=>{collection=item.value;selected.clear();if(collection!=="failed")jobFilter="";if(collection==="failed")$("record-sort").value="recorded_desc";load();};return button;
    }));
    $("record-job-filter").hidden=!jobFilter;
    $("record-job-label").textContent=jobFilter?`只查看采集任务 #${jobFilter} 的失败作品`:"";
    $("records-connection").replaceChildren(node("i"),document.createTextNode("本地记录已读取"));
    const elapsed=current.elapsed_ms<100?`${current.elapsed_ms} 毫秒`:`${(current.elapsed_ms/1000).toFixed(2)} 秒`;
    $("record-summary").textContent=`第 ${number(current.page)} 页 · 筛选出 ${number(current.total)} 条 · 全部已记录 ${number(summary.total)} 条 · ${elapsed}`;
    if(applied.has("min_rating"))$("record-summary").textContent+=" · E/EX 平均评分 ≥ "+applied.get("min_rating")+" 分";
    renderOverview();
    renderBulk();
    if(!current.total){
      const empty=node("div","empty-state");empty.append(node("div","empty-icon","✓"));
      if(!summary.total){
        empty.append(node("h3","","还没有已记录的作品"),node("p","","在综合搜索里标记阅读状态，或采集 E/EX 收藏数后，即可在这里查看。"));
        const link=node("a","button primary records-empty-link","前往综合搜索");link.href="/";empty.append(link);
      }else{
        const hint=applied.has("min_rating")?"试着降低或清空最低评分。没有 E/EX 平均评分的作品会被隐藏。":"可以调整采集状态、标签、关键词、来源或时间范围。";
        empty.append(node("h3","",collection==="failed"&&!summary.failed?"当前没有抓取失败的作品":"没有符合当前筛选的记录"),node("p","",collection==="failed"&&!summary.failed?"失败作品会在这里保留；重试成功后自动移出失败列表。":hint));
        const clear=node("button","button secondary records-empty-link","查看全部记录");clear.onclick=clearFilters;empty.append(clear);
      }
      $("records-list").replaceChildren(empty);$("records-pagination").hidden=true;
    }else{
      const list=node("div",`saved-list view-${view}`);list.append(...current.items.map(recordCard));$("records-list").replaceChildren(list);
      $("records-pagination").hidden=false;$("records-range").textContent=`显示 ${number((current.page-1)*current.limit+1)}–${number((current.page-1)*current.limit+current.items.length)} / ${number(current.total)} 条`;
      $("records-page").value=current.page;$("records-page").max=current.pages;$("records-pages").textContent=`/ ${number(current.pages)} 页`;
    }
  }
  function renderBulk(){
    $("record-bulk").hidden=!current?.total;
    $("selected-record-count").textContent=`已选 ${number(selected.size)} 条`;
    const pageIds=(current?.items||[]).map(item=>item.gid),selectedOnPage=pageIds.filter(gid=>selected.has(gid)).length;
    $("select-record-page").checked=Boolean(pageIds.length&&selectedOnPage===pageIds.length);
    $("select-record-page").indeterminate=selectedOnPage>0&&selectedOnPage<pageIds.length;
    $("apply-bulk-state").disabled=loading||actionBusy||!selected.size;
    folderButton.disabled=loading||actionBusy||!selected.size;
  }
  function rememberPosition(){history.replaceState({...history.state,recordY:scrollY},"",location.href)}
  if("scrollRestoration" in history)history.scrollRestoration="manual";
  addEventListener("pagehide",rememberPosition);
  async function load(page=1,fresh=true,updateHistory=true,paging=false){
    if(updateHistory)rememberPosition();
    document.dispatchEvent(new Event("catalog:filters-changed"));
    if(fresh){
      if(!$("record-minimum").reportValidity())return;
      if(!tagFields.every(field=>field.commit()))return;
      const next=filters();
      if(next.toString()!==applied.toString())selected.clear();
      applied=next;
    }
    request?.abort();const active=new AbortController();request=active;
    const original=new URLSearchParams(applied);
    const params=new URLSearchParams(original);params.set("page",String(Math.max(1,Number(page)||1)));
    error();tagFields.forEach(field=>field.close());busy(true);
    $("records-range").classList.remove("page-error");
    if(paging){
      $("records-range").textContent=`正在读取第 ${number(params.get("page"))} 页…`;
    }else{
      $("record-bulk").hidden=true;$("records-pagination").hidden=true;
      filterFeedback("正在筛选记录…");
      $("records-list").replaceChildren(node("div","loading","正在读取已保存的作品…"));
    }
    try{
      await Promise.allSettled([...recordWrites]);if(active.signal.aborted)return;
      await window.tagExclusions.pack(params,actionToken,active.signal);
      if(active.signal.aborted)return;
      const response=await fetch(`/api/records?${params}`,{signal:active.signal});const data=await response.json();
      if(!response.ok)throw new Error(data.error||"记录读取失败，请重试。");if(active.signal.aborted)return;
      remember(data.tag_labels);
      const sameIncluded=included.sync(params,data.tags,original),sameExcluded=excluded.sync(params,data.exclude_tags,original);
      params.set("page",String(data.page));
      applied=new URLSearchParams(params);applied.delete("page");
      current=data;render();
      const blocked=data.exclude_count;
      const detail=(applied.has("min_rating")?`E/EX 平均评分 ≥ ${applied.get("min_rating")} 分 · `:"")+
        (blocked?`已屏蔽 ${number(blocked)} 个标签 · `:"");
      const missing=blocked&&data.summary.missing_metadata?"。缺少目录信息的记录无法按标签屏蔽。":"";
      filterFeedback(sameIncluded&&sameExcluded?`${detail}筛选出 ${number(data.total)} 条记录${missing}`:"标签已调整，待筛选。");
      $("record-action-feedback").textContent="";
      const url="/records?"+params;
      if(updateHistory&&location.pathname+location.search!==url)history.pushState(null,"",url);
      if(paging)$("records-heading").scrollIntoView({block:"start"});
    }catch(failure){
      if(failure.name==="AbortError")return;
      if(paging){
        $("records-page").value=current.page;
        const reason=failure.message==="Failed to fetch"?"本地服务连接中断，暂时无法读取新页":failure.message;
        $("records-range").textContent=`翻页未完成，仍显示第 ${number(current.page)} 页。${reason}`;
        $("records-range").classList.add("page-error");
        return;
      }
      current=null;$("records-list").replaceChildren();$("record-summary").textContent="本次读取未完成";
      $("record-bulk").hidden=true;
      filterFeedback(failure.message==="Failed to fetch"?"本地服务连接中断，筛选结果暂无法确认，请重试。":`筛选未完成：${failure.message}`,true);
    }finally{if(request===active)busy(false);}
  }
  function clearFilters(){collection="all";jobFilter="";selected.clear();$("records-form").reset();recordCategory.set([]);tagFields.forEach(field=>field.reset(new URLSearchParams()));load(1,true);}
  $("records-range").setAttribute("role","status");
  function pageTo(value){if(current&&!loading)load(value,false,true,true);}
  function restore(){
    $("records-form").reset();
    const params=new URLSearchParams(location.search);tagFields.forEach(field=>field.reset(params));
    $("record-tag-mode").value=params.get("tag_mode")==="or"?"or":"and";
    collection=["all","success","failed"].includes(params.get("collection"))?params.get("collection"):"all";jobFilter=params.get("job_id")||"";
    $("record-query").value=params.get("q")||"";
    $("record-minimum").value=params.get("min_rating")||"";
    recordCategory.set(params.getAll("category"));
    selected.clear();
    for(const [id,key,fallback] of [["record-sort","sort",collection==="failed"?"recorded_desc":"favorites_desc"],["record-source","source",""],["record-age","age","all"],["record-state","state","all"],["record-opened","opened","all"]]){$(id).value=params.get(key)||fallback;if(!$(id).value&&fallback)$(id).value=fallback;}
    const y=history.state?.recordY;
    load(Number(params.get("page"))||1,true,false).then(()=>{
      if(current&&y!=null)requestAnimationFrame(()=>requestAnimationFrame(()=>scrollTo({top:y,behavior:"instant"})));
    });
  }
  $("records-form").onsubmit=event=>{event.preventDefault();load();};
  $("record-minimum").oninput=event=>{
    const input=event.target;
    if(!input.validity.valid)filterFeedback("最低评分请填 0 至 5，最多两位小数。",true);
    else filterFeedback((Number(input.value)?"按 E/EX 平均评分筛选，隐藏无评分作品。":"不限评分。")+"点击「筛选记录」应用。");
  };
  recordCategory.onchange=()=>{
    recordCategory.write(applied);
    selected.clear();load(1,false);
  };
  $("clear-record-filters").onclick=clearFilters;
  $("clear-record-job").onclick=()=>{jobFilter="";load();};
  $("refresh-records").onclick=()=>load(current?.page||1,false,false);
  $("records-previous").onclick=()=>pageTo(current.page-1);$("records-next").onclick=()=>pageTo(current.page+1);
  $("records-jump").onclick=()=>pageTo($("records-page").value);
  $("records-page").onkeydown=event=>{if(event.key==="Enter"){event.preventDefault();pageTo(event.target.value);}};
  $("select-record-page").onchange=event=>{for(const item of current?.items||[]){event.target.checked?selected.add(item.gid):selected.delete(item.gid);}updateCards();};
  $("clear-record-selection").onclick=()=>{selected.clear();updateCards();};
  const folderButton=window.libraryTools.button("加入收藏夹",()=>{
    window.libraryTools.pick([...selected],"add",$("record-action-feedback"),()=>{selected.clear();updateCards()});
  });
  $("clear-record-selection").before(folderButton);
  $("apply-bulk-state").onclick=()=>setState([...selected],$("bulk-record-state").value,true);
  $("record-view").value=view;
  $("record-view").disabled=true;
  $("record-view").onchange=()=>{
    const chosen=$("record-view").value,revision=++viewSaveRevision;view=chosen;
    try{localStorage.setItem("records-view",view);}catch(failure){}
    if(current&&!loading)render();$("record-view").disabled=true;
    viewSaveQueue=viewSaveQueue.then(()=>post("view",{view:chosen})).then(()=>{
      error();window.shelf?.viewFeedback("已保存显示方式");
    }).catch(failure=>{window.shelf?.viewFeedback("未能确认保存");error(`显示方式已切换，但尚未保存到本地资料库：${failure.message}。请重新选择后再退出。`)}).finally(()=>{if(revision===viewSaveRevision)$("record-view").disabled=false;});
  };
  window.addEventListener("popstate",restore);
  (async()=>{
    try{
      const [response,preferencesResponse]=await Promise.all([fetch("/api/status"),fetch("/api/preferences")]);
      const status=await response.json(),preferences=await preferencesResponse.json();
      if(!response.ok||!preferencesResponse.ok)throw new Error(status.error||preferences.error||"无法读取服务状态");
      window.galleryCards.renderRatingGuide(status.favorite_rating_system);
      actionToken=status.action_token||"";
      window.nhLinks.setup(status.nh_catalog,preferences.title_links,actionToken,
        ()=>{if(current)render();},()=>current&&!loading&&load(current.page,false,false));
      window.tagSuggestions.setup(status,preferences);
      if(views.includes(preferences.records_view))view=preferences.records_view;
      else if(legacyView)await post("view",{view:legacyView});
      $("record-view").value=view;$("record-view").disabled=false;
      try{localStorage.setItem("records-view",view);}catch(failure){}
      restore();
    }
    catch(failure){$("records-connection").textContent="本地服务未连接";error("无法连接本地服务，请双击“启动搜索.cmd”后刷新页面。");busy(false);}
  })();
})();
