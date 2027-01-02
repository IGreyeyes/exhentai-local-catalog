"use strict";
(() => {
  let state=null,token="",actionBusy=false,pollBusy=false,settingsDirty=false;
  let preview=null,previewRevision=0,initialStatus=true,errorRowsKey="";
  let proxyTimer=null,proxySaving=null,savedProxy=null;
  let statusReceivedAt=0;
  let verificationStartedAt=null,verificationUnconfirmed=false;
  const verificationWaitSeconds=120;
  const ui=id=>document.getElementById(id);
  function acceptState(data){
    if(!state)restoreSettings(data);
    window.collectorPerformance?.update(data, token);
    ui("diagnostic-warning").hidden=!data.diagnostic_warning;
    ui("diagnostic-warning").textContent=data.diagnostic_warning||"";
    state=data;statusReceivedAt=performance.now();render();
  }
  ui("collector-interval").onchange=()=>{
    settingsDirty=true;invalidatePreview();render();
  };
  const labels={running:"采集中",paused:"已暂停",awaiting_next:"本轮已结束 · 等待继续",completed:"采集完成",completed_with_errors:"已处理完 · 有失败项",cancelled:"任务已结束",preparing:"正在准备"};
  function feedback(text,error=false){ui("collector-feedback").textContent=text;ui("collector-feedback").classList.toggle("error",error);}
  function renderVerificationElapsed(){
    const elapsed=ui("collector-verification-elapsed");
    elapsed.hidden=verificationStartedAt===null;
    if(!elapsed.hidden)elapsed.textContent=`已等待 ${Math.floor((performance.now()-verificationStartedAt)/1000)} 秒`;
  }
  function scheduleFeedback(text,error=false){ui("collector-auto-pause-feedback").textContent=text;ui("collector-auto-pause-feedback").classList.toggle("error",error);}
  function savedScheduleFeedback(data){scheduleFeedback(data.auto_pause_enabled?`定时休息设置已保存：每连续采集 ${data.auto_pause_work_minutes} 分钟，休息 ${data.auto_pause_rest_minutes} 分钟后自动继续。`:"定时休息已关闭并保存，采集沿用原有节奏。");}
  function rateLimitFeedback(text,error=false){
    const box=ui("collector-auto-resume-rate-limit-feedback");
    box.textContent=text;
    box.classList.toggle("error",error);
  }
  function savedRateLimitFeedback(data){
    rateLimitFeedback(data.auto_resume_rate_limit?"已开启并保存限流后自动继续。":"已关闭并保存限流后自动继续。遇到限流后需手动续采。");
  }
  function automaticRecoveryActive(){
    return state?.job?.state==="running"&&["waiting","checking"].includes(state.rate_limit_recovery?.phase);
  }
  function renderSchedule(){
    const schedule=state?.schedule,box=ui("collector-schedule-status");
    box.hidden=!schedule||state?.job?.state!=="running"||automaticRecoveryActive();
    if(box.hidden)return;
    const elapsed=(performance.now()-statusReceivedAt)/1000,remaining=Math.max(0,Math.ceil(schedule.remaining_seconds-elapsed));
    const resting=schedule.phase==="resting",minutes=Math.floor(remaining/60),seconds=String(remaining%60).padStart(2,"0");
    box.classList.toggle("resting",resting);
    box.textContent=elapsed>10?"采集状态暂无法确认，正在重新连接；恢复连接后将核对休息和采集状态。":resting?(remaining?`定时休息中 · ${minutes}:${seconds} 后自动继续当前队列。可点击「暂停本轮」取消自动继续。`:"休息时间已到，正在确认采集状态…"):(remaining?`定时休息已启用 · 再采集 ${minutes}:${seconds} 后休息 ${schedule.rest_minutes} 分钟 · 已完成 ${schedule.completed_rests} 次休息。`:"连续采集时间已到，等待当前请求结束后休息…");
  }
  function renderRateLimitRecovery(){
    const recovery=state?.rate_limit_recovery;
    const box=ui("collector-rate-limit-status");
    box.hidden=!recovery;
    if(box.hidden)return;
    const active=automaticRecoveryActive();
    box.classList.toggle("resting",active||recovery.phase==="stopped");
    let message=recovery.message||"",countdown="";
    const elapsed=(performance.now()-statusReceivedAt)/1000;
    if(active){
      const attempt=`第 ${recovery.attempt} / ${recovery.max_attempts} 次`;
      if(elapsed>10)message="自动续采状态暂无法确认，正在重新连接。";
      else if(recovery.phase==="checking")message=`${attempt}恢复验证中，正在请求 1 条。可点「暂停本轮」取消自动续采。`;
      else{
        const remaining=Math.max(0,Math.ceil(recovery.remaining_seconds==null?recovery.retry_at-Date.now()/1000:recovery.remaining_seconds-elapsed));
        message=`源站限流，正在等待${attempt}恢复验证。可点「暂停本轮」取消自动续采。`;
        const hours=Math.floor(remaining/3600),minutes=Math.floor(remaining%3600/60),seconds=remaining%60;
        countdown=remaining?`剩余 ${hours?`${hours} 小时 `:""}${minutes} 分 ${seconds} 秒。`:"等待时间已到，正在确认是否开始验证…";
      }
    }
    const messageBox=ui("collector-rate-limit-message");
    if(messageBox.textContent!==message)messageBox.textContent=message;
    ui("collector-rate-limit-countdown").textContent=countdown;
  }
  function credentialFeedback(text,error=false){
    ui("credential-feedback").hidden=false;
    ui("credential-feedback").textContent=text;
    ui("credential-feedback").classList.toggle("error",error);
    feedback(text,error);
  }
  function proxyFeedback(text,error=false){
    ui("collector-proxy-status").textContent=text;
    ui("collector-proxy-status").classList.toggle("error",error);
  }
  async function saveProxy(){
    clearTimeout(proxyTimer);
    if(!token||actionBusy)return;
    if(proxySaving){await proxySaving;return saveProxy();}
    const value=ui("collector-proxy").value.trim();
    if(value===savedProxy){proxyFeedback(value?"采集代理已保存，下次打开会恢复；应用本次设置后生效。":"未设置采集代理，默认使用「网络代理」设置。");return;}
    if(!ui("collector-proxy").validity.valid){proxyFeedback("代理地址尚未保存，请填写完整的 HTTP 地址。",true);return;}
    proxyFeedback("正在保存采集代理…");
    proxySaving=(async()=>{
      try{
        const response=await fetch("/api/collector/proxy",{method:"POST",headers:{"Content-Type":"application/json","X-Catalog-Token":token},body:JSON.stringify({proxy:value}),keepalive:true});
        const data=await response.json();if(!response.ok)throw new Error(data.error||"代理保存失败，请重试。");
        savedProxy=data.proxy;
        if(ui("collector-proxy").value.trim()===value)proxyFeedback(value?"采集代理已保存，下次打开会恢复；应用本次设置后生效。":"已保存清空状态，默认使用「网络代理」设置。");
      }catch(error){proxyFeedback(error.message==="Failed to fetch"?"采集代理未保存，请检查本地服务后重试。":error.message,true);}
    })();
    await proxySaving;proxySaving=null;
    if(ui("collector-proxy").value.trim()!==value)return saveProxy();
  }
  function refreshDays(){return Number(ui("collector-refresh").value==="custom"?ui("collector-custom-days").value:ui("collector-refresh").value);}
  function batchSize(){return Number(ui("collector-batch-size").value==="custom"?ui("collector-custom-batch-size").value:ui("collector-batch-size").value);}
  function requestInterval(){return Number(ui("collector-interval").value==="custom"?ui("collector-custom-interval").value:ui("collector-interval").value);}
  function pauseMinutes(id,key,fallback){const value=Number(ui(id).value);return !ui("collector-auto-pause").checked&&(!Number.isFinite(value)||value<0.1||value>1440)?state?.[key]??fallback:value;}
  function libraryMode(){return ui("collector-mode").value==="rating_full";}
  const smart=window.smartCollection(false);
  function smartMode(){return ui("collector-mode").value==="smart";}
  function recentMode(){return ui("collector-mode").value==="recent";}
  function recentDays(){return ui("collector-recent").value==="custom"?ui("collector-recent-days").valueAsNumber:Number(ui("collector-recent").value);}
  function collectionQuery(){return libraryMode()||recentMode()||smartMode()?"":submittedFilters?.toString()||"";}
  function savedTask(){return Boolean(state?.job&&["paused","awaiting_next","completed_with_errors"].includes(state.job.state));}
  function queryScope(query){
    return JSON.stringify({tags:[...(query.tag||[])].sort(),excluded:query.exclude_set?.[0]||[...(query.exclude_tag||[])].sort(),
      rating:Number(query.min_rating?.[0]||0),mode:query.tag_mode?.[0]||"and",title:query.title?.[0]||"",categories:[...(query.category||[])].filter(Boolean).sort(),inactive:query.include_inactive?.[0]||"0"});
  }
  function matchesSavedTask(){
    if(state?.job?.state==="paused" && state.job.collection_mode!==ui("collector-mode").value)return false;
    if(smartMode()){
      const saved=state?.job?.selection?.smart;
      return !!saved && Object.entries(smart.values()).every(([key,value])=>saved[key]===value);
    }
    if(libraryMode())return state?.job?.collection_mode==="rating_full";
    if(recentMode())return state?.job?.collection_mode==="recent"&&Number(state.job.query.recent_days[0])===recentDays();
    if(["library","recent"].includes(state?.job?.query?.scope?.[0]))return false;
    if(!submittedFilters||!responseData||!state?.job)return false;
    return queryScope(state.job.query||{})===queryScope({tag:responseData.tags,exclude_set:[responseData.exclude_scope],exclude_tag:[...new Set([...(responseData.exclude_tags||[]),...(responseData.blacklist_tags||[])])],
      min_rating:[submittedFilters.get("min_rating")||""],tag_mode:[responseData.tag_mode||"and"],title:[submittedFilters.get("title")||""],category:responseData.categories,include_inactive:[responseData.include_inactive?"1":"0"]});
  }
  function searchOperation(){
    if(matchesSavedTask()){
      if(state.job.state==="paused")return "resume";
      if(state.job.state==="awaiting_next")return "next_round";
    }
    return "start";
  }
  function scopeTerms(query){
    const terms=[];
    if(query.scope?.[0]==="library")terms.push("整个作品目录");
    if(query.scope?.[0]==="recent"){
      const until=Number(query.until[0]),days=Number(query.recent_days[0]);
      const stamp=seconds=>new Date(seconds*1000).toLocaleString("zh-CN",{hour12:false});
      terms.push(`近 ${days} 天发布 · ${stamp(until-days*86400)} 至 ${stamp(until)}`);
    }
    if(query.tag?.length)terms.push(query.tag.map(tagName).join(query.tag_mode?.[0]==="or"?" 或 ":" 且 "));
    if(query.exclude_set?.[0])terms.push(window.tagExclusions.label(query.exclude_set[0]));
    (query.exclude_tag||[]).forEach(tag=>terms.push("排除："+tagName(tag)));
    if(query.min_rating?.[0])terms.push("评分 ≥ "+query.min_rating[0]);
    if(query.title?.[0])terms.push("标题："+query.title[0]);
    return terms;
  }
  function failureURL(value){
    try{const url=new URL(value);return url.protocol==="https:"&&["exhentai.org","e-hentai.org"].includes(url.hostname)&&!url.username&&!url.password&&!url.port&&/^\/g\/[1-9]\d*\/[0-9a-fA-F]{10}\/$/.test(url.pathname)?url.href:null;}catch(error){return null;}
  }
  function renderErrors(job){
    const entries=job.recent_errors||[];
    ui("collector-job-errors").hidden=!job.failed;
    ui("collector-errors-summary").textContent=`失败作品 ${number(job.failed)} 条 · 展开查看最近 ${number(entries.length)} 条及访问链接`;
    ui("collector-errors-more").href="/records?"+new URLSearchParams({collection:"failed",job_id:String(job.id),sort:"recorded_desc"});
    const key=JSON.stringify([job.id,entries]);
    if(key===errorRowsKey)return;
    errorRowsKey=key;
    ui("collector-error-list").replaceChildren(...entries.map(item=>{
      const row=document.createElement("li"),heading=document.createElement("strong"),reason=document.createElement("p");
      heading.textContent=`作品 ID ${item.gid} · 第 ${item.round_no||1} 轮 · ${item.failure_reused?"沿用历史失败，未重新请求 · 原记录":""}尝试 ${item.attempts||1} 次`;
      reason.textContent=item.error;
      row.append(heading,reason);
      const url=failureURL(item.source_url);
      if(url){const link=document.createElement("a");link.href=url;link.target="_blank";link.rel="noopener noreferrer";link.textContent=url;row.append(link);}
      return row;
    }));
  }
  function showJob(){
    if(!state?.job)return;
    ui("collector-panel").open=true;
    ui("collector-job").scrollIntoView({block:"start",behavior:matchMedia("(prefers-reduced-motion: reduce)").matches?"auto":"smooth"});
  }
  function scopeKey(){
    if(smartMode())return "smart:"+JSON.stringify(smart.values());
    if(libraryMode())return "rating_full";
    if(recentMode())return "recent:"+recentDays();
    if(!submittedFilters)return "";
    return JSON.stringify({tags:submittedFilters.getAll("tag").sort(),rating:submittedFilters.get("min_rating")||"",mode:submittedFilters.get("tag_mode")||"and",excluded:submittedFilters.get("exclude_set")||submittedFilters.getAll("exclude_tag").sort(),blacklist:submittedFilters.get("use_blacklist")||"1",title:submittedFilters.get("title")||"",categories:submittedFilters.getAll("category").sort(),inactive:submittedFilters.get("include_inactive")||"0"});
  }
  function invalidatePreview(){preview=null;previewRevision++;ui("collector-estimate").hidden=true;}
  function duration(seconds){
    if(seconds<=0)return "无需抓取";
    if(seconds<60)return `约 ${Math.ceil(seconds)} 秒`;
    const minutes=Math.ceil(seconds/60),days=Math.floor(minutes/1440),hours=Math.floor(minutes%1440/60),rest=minutes%60;
    return "约 "+(days?`${days} 天 ${hours} 小时`:hours?`${hours} 小时 ${rest} 分钟`:`${minutes} 分钟`);
  }
  function renderPreview(data,key,queryText){
    preview={...data,scopeKey:key,queryText};
    ui("collector-estimate").hidden=false;
    const operation={start:"新建采集",next_batch:"追加下一批",next_round:"继续下一轮",resume:"继续任务",retry:"重试失败项"}[data.operation];
    const terms=scopeTerms(data.query);
    ui("estimate-scope").textContent=`${operation} · ${terms.join(" + ")} · ${data.host}`;
    ui("estimate-total").textContent=number(data.total)+" 条";
    const newTask=["start","next_batch"].includes(data.operation),batched=data.collection_mode==="batch",rounds=data.collection_mode==="rounds";
    ui("estimate-total-label").textContent=newTask?"全范围匹配":"当前队列范围";
    ui("estimate-pending-label").textContent=rounds?"本轮需要抓取":batched?"本批需要抓取":"需要抓取";
    ui("estimate-pending").textContent=number(data.pending)+" 条";
    ui("estimate-skipped").textContent=number(data.skipped)+" 条";
    ui("estimate-failures-row").hidden=data.collection_mode!=="rating_full";
    ui("estimate-failures").textContent=number(data.reused_failures||0)+" 条";
    ui("estimate-duration").textContent=duration(data.estimated_seconds);
    ui("estimate-detail").textContent=`其中首次采集 ${number(data.never_seen)} 条、过期刷新 ${number(data.refresh_count)} 条。`+(data.skip_existing?"本次跳过所有已成功采集的作品，缓存天数不生效。":`本次复用 ${data.refresh_days} 天内的缓存。`)+(batched&&newTask?`另有 ${number(data.deferred)} 条需要处理，但未纳入本批，留待后续。`:"");
    ui("estimate-detail").textContent+=data.collection_mode==="rating_full"?"全库队列按数据库平均评分从高到低排列，同分时作品 ID 较大的优先；无评分作品排在后面，持续处理到队列完成。":data.rating_priority?"队列按平均评分从高到低排列；持续失败项延后。":data.collection_mode==="full"?"队列使用作品 ID 顺序。":"队列使用年份均衡顺序。";
    if(data.collection_mode==="recent")ui("estimate-detail").textContent=`首次采集 ${number(data.never_seen)} 条，更新已有记录 ${number(data.refresh_count)} 条。按发布时间从新到旧刷新，已有缓存也会重新请求。`;
    ui("estimate-skip-label").textContent=data.smart?"按条件跳过":"按缓存规则跳过";
    ui("sample-repeat").hidden=!(data.operation==="start"&&data.smart?.target==="sample"&&data.pending);
    ui("smart-repeat").checked=false;
    if(data.smart){
      ui("estimate-pending-label").textContent="预计请求";
      ui("estimate-pending").textContent=number(data.pending)+" 次";
      ui("estimate-detail").textContent=smart.describe(data.smart)+"。首次采集 "+number(data.never_seen)+
        " 条，更新已有记录 "+number(data.refresh_count)+" 条。"+(data.smart.target==="sample"
        ?"今日已用 "+number(data.sample_used)+" 次，暂缓 "+number(data.deferred)+" 条。重试也会占用预算。"
        :"缺少评分人数的作品优先。");
    }
    if(data.auto_pause_enabled)ui("estimate-detail").textContent+=`定时休息：每采集 ${data.auto_pause_work_minutes} 分钟，休息 ${data.auto_pause_rest_minutes} 分钟。预计耗时已计入${data.estimated_rest_seconds?duration(data.estimated_rest_seconds):" 0 分钟"}休息，实际以请求耗时为准；当前轮次或队列结束后停止。`;
    if(data.collection_mode==="rating_full")ui("estimate-detail").textContent+=data.operation==="retry"||data.retry_previous_failures?"本次会重新请求符合范围及缓存规则的失败项；每条失败项在本轮处理一次，临时网络错误最多尝试 3 次。":`本次沿用 ${number(data.reused_failures||0)} 条同一源站、同一作品链接的失败记录，不访问这些作品；失败时间与尝试次数保留。`;
    if(rounds)ui("estimate-detail").textContent+=newTask?`将保存 ${number(data.queue_total)} 条待抓取作品，分为 ${number(data.round_count)} 轮，每轮最多 ${number(data.batch_size)} 条。本次只执行第 1 轮，后续由你手动继续。`:`本次处理第 ${number(data.round_number)} / ${number(data.round_count)} 轮；另有 ${number(data.deferred)} 条留在后续轮次。`;
    ui("estimate-coverage").textContent=(data.scope_known!=null?`全范围 ${number(data.scope_total)} 条，预估时已有收藏数 ${number(data.scope_known)} 条。`:`这是原任务的剩余队列；原搜索范围共 ${number(data.scope_total)} 条。`)+(batched?"覆盖完成前，分批结果不能代表完整收藏榜。":"最新覆盖情况可在刷新搜索结果后查看。");
    ui("estimate-years").hidden=!data.year_breakdown?.length;
    ui("estimate-year-list").replaceChildren(...(data.year_breakdown||[]).map(item=>{const label=document.createElement("span");label.textContent=`${item.year||"年份未知"} · ${number(item.count)} 条`;return label;}));
    const basis=data.estimate_basis==="measured"?`网页读取平均约 ${data.response_seconds.toFixed(2)} 秒，来自最近 ${data.response_samples} 条成功请求。`:"尚无网页耗时测量，暂按每条读取 2 秒估算；验证成功后可重新预估。";
    ui("estimate-basis").textContent=data.pending?`请求间隔 ${data.interval} 秒，间隔耗时约 ${duration(data.interval_seconds).replace(/^约 /,"")}。${basis}估计未包含重试、限流和暂停，实际可能更久。`:"全部符合跳过条件，确认后不会向源站发起抓取请求。";
    ui("collector-confirm").textContent=data.pending===0?"确认跳过，无需抓取":data.operation==="next_round"?`确认抓取第 ${data.round_number} 轮`:data.operation==="next_batch"?"确认采集下一批":data.operation==="start"?(rounds?"保存计划并开始第 1 轮":batched?"确认采集本批":"确认开始全量采集"):data.operation==="resume"?"确认继续采集":"确认重试";
    if(data.operation==="start"&&data.collection_mode==="rating_full"&&data.pending)ui("collector-confirm").textContent="确认按评分全库采集";
    if(data.operation==="start"&&data.collection_mode==="recent")ui("collector-confirm").textContent="确认刷新近 "+data.query.recent_days[0]+" 天";
    if(data.smart&&data.operation==="start"){
      ui("collector-confirm").textContent=data.pending?"确认智能采集":"无需采集";
      if(!data.pending)ui("estimate-basis").textContent=data.deferred?"今日采样预算已用完，不会发送请求。":"没有符合条件的作品，不会发送请求。";
    }
    if(data.estimate_only)ui("collector-confirm").textContent="仅供预估，请先继续或结束原任务";
    ui("collector-estimate").scrollIntoView({block:"nearest",behavior:"smooth"});
  }
  function updateControls(){
    const job=state?.job;
    const searching=ui("results").getAttribute("aria-busy")==="true";
    const crossQuery=submittedFilters&&changesScope(submittedFilters);
    const hasSearch=Boolean(responseData?.total&&submittedFilters&&!searching&&!crossQuery);
    const fullLibrary=libraryMode(),recent=recentMode(),intelligent=smartMode(),hasScope=fullLibrary||recent||intelligent||hasSearch;
    const busy=!state||!token||actionBusy||verificationUnconfirmed||Boolean(state?.busy)||Boolean(window.catalogMaintenanceActive)||Boolean(window.catalogStopped);
    const cooling=Boolean(state?.cooldown_until>Date.now()/1000),autoRecovering=automaticRecoveryActive();
    for(const control of ui("collector-settings").elements)control.disabled=busy;
    smart.show(intelligent,busy);
    ui("sample-schedule").hidden=!state?.next_sample&&!state?.sample_notice;
    ui("sample-schedule-note").textContent=(state?.sample_notice||"")+(state?.next_sample
      ?" 下次 "+new Date(state.next_sample*1000).toLocaleString("zh-CN"):"");
    ui("stop-sample").hidden=!state?.next_sample;
    ui("stop-sample").disabled=actionBusy||Boolean(window.catalogStopped);
    const customInterval=ui("collector-interval").value==="custom";
    ui("custom-interval-control").hidden=!customInterval;
    ui("collector-custom-interval").disabled=busy||!customInterval;
    ui("collector-custom-interval").required=customInterval;
    const autoPause=ui("collector-auto-pause").checked;
    ["collector-work-minutes","collector-rest-minutes"].forEach(id=>{ui(id).disabled=busy||!autoPause;ui(id).required=autoPause;});
    ui("credential-import").disabled=busy;
    ui("credential-export").disabled=busy||settingsDirty||!state?.has_credentials;
    const skip=ui("collector-skip-existing").checked,custom=ui("collector-refresh").value==="custom";
    const customRecent=recent&&ui("collector-recent").value==="custom";
    ui("recent-days-control").hidden=!recent;
    ui("collector-recent").disabled=busy||!recent;
    ui("custom-recent-control").hidden=!customRecent;
    ui("collector-recent-days").disabled=busy||!customRecent;
    ui("collector-recent-days").required=customRecent;
    for(const id of ["collector-refresh","collector-skip-existing","collector-batch-size","collector-rating-priority"])ui(id).closest("label").hidden=recent||intelligent;
    ui("collector-rating-hint").hidden=recent||intelligent;
    ui("collector-skip-existing").disabled=busy||recent;
    ui("collector-refresh").disabled=busy||skip||recent;
    ui("custom-refresh").hidden=!custom||recent;
    ui("collector-custom-days").disabled=busy||skip||!custom||recent;
    ui("collector-custom-days").required=custom&&!skip&&!recent;
    const mode=ui("collector-mode").value,batchMode=["rounds","batch"].includes(mode),roundMode=mode==="rounds",customBatch=ui("collector-batch-size").value==="custom";
    if(fullLibrary)ui("collector-rating-priority").checked=true;
    ui("collector-rating-priority").disabled=busy||fullLibrary||recent;
    const ratingTask=!intelligent&&(fullLibrary||job?.collection_mode==="rating_full");
    ui("collector-failure-policy").hidden=!ratingTask;
    ui("collector-retry-previous-failures").disabled=busy||!ratingTask;
    ui("collector-failure-hint").textContent=(settingsDirty?"设置已修改，请点击「应用本次设置」。":"选择会在应用设置后保存，下次打开会恢复。")+(ui("collector-retry-previous-failures").checked?"已选择重新采集：新建或继续评分全库任务时，将符合范围及缓存规则的历史失败项纳入请求。":"已选择跳过：新建或继续评分全库任务时，沿用同一源站、同一作品链接的失败记录，不重新请求；如需单独再试，可点击「重试失败项」。");
    const ratingPriority=ui("collector-rating-priority").checked;
    ui("collector-batch-size").disabled=busy||!batchMode;
    ui("custom-batch-control").hidden=!batchMode||!customBatch;
    ui("collector-custom-batch-size").disabled=busy||!batchMode||!customBatch;
    ui("collector-custom-batch-size").required=batchMode&&customBatch;
    ui("collector-round-hint").hidden=!roundMode;
    ui("collector-rating-hint").textContent=ratingPriority?"开启后，待抓取候选按数据库平均评分降序；评分相同时作品 ID 较新的优先。持续失败项仍会延后。":"关闭时，分批模式按年份均衡挑选，并在各年份内优先高评分作品；全量模式沿用作品 ID 顺序。";
    ui("collector-batch-hint").textContent=roundMode?"确认时保存全部待抓取作品及其顺序，按设定数量分轮。每轮结束自动停止；修改此处的数量仅影响新计划，已保存计划继续使用原来的每轮数量。":batchMode?(ratingPriority?"从全历史匹配记录中直接选择评分最高的本批候选，不再平均分配年份。分批结果仍不代表完整收藏榜。":"从全历史匹配记录中按发布年份轮流挑选，年份内评分高的优先；先补未记录、未尝试的作品。分批排名不代表完整收藏榜。"):(ratingPriority?"全量采集所有待处理作品，并按平均评分从高到低排列队列。":"全量采集所有符合缓存规则的待处理作品；数量较大时可能需要较长时间。");
    if(fullLibrary){
      ui("collector-rating-hint").textContent="此模式固定按数据库平均评分降序，同分时作品 ID 较大的优先，无评分作品排在后面。源站访问验证仍采用随机取样。";
      ui("collector-batch-hint").textContent="无需先搜索，采集整个作品目录；搜索标签、标题、作品分类及临时排除条件不限制范围。沿用已保存的标签黑名单，排除已移除、已隐藏和旧版本作品，按缓存规则跳过已有数据，连续处理到队列完成，可随时暂停。";
    }
    ui("collector-policy-hint").textContent=skip?"只补缺失的收藏数；已成功采集的作品即使过期也跳过，缓存天数此时不生效。失败或未知项仍可抓取。":"超过缓存天数后，再次创建任务时才会刷新；不会自动重新抓取。";
    if(ratingTask&&skip)ui("collector-policy-hint").textContent="只补缺失的收藏数；已有收藏数即使过期也跳过。历史失败项是否再次请求，由上方开关决定。";
    ui("collector-batch-hint").hidden=ui("collector-policy-hint").hidden=recent||intelligent;
    if(intelligent){
      for(const id of ["collector-skip-existing","collector-refresh","collector-custom-days","collector-rating-priority"])ui(id).disabled=true;
      ui("custom-refresh").hidden=true;
    }
    const invalidDays=customRecent&&!ui("collector-recent-days").validity.valid;
    ui("collector-recent-hint").textContent=invalidDays?"请填写 1～3650 之间的整数天数。":
      "从新到旧刷新收藏数和可获取的评分人数，已有缓存也会重新请求。沿用标签黑名单，排除已移除、已隐藏和旧版本作品。新作未收录时请先更新本地目录。";
    ui("collector-verify").disabled=busy||cooling||settingsDirty||!state?.configured||(!hasScope&&!savedTask());
    ui("collector-reverify").hidden=!(state?.verification_unavailable||state?.verification_deferred||(ratingTask&&job?.failed));
    ui("collector-reverify").disabled=ui("collector-verify").disabled;
    ui("collector-verify").textContent=savedTask()?"验证原任务的源站访问":"随机验证源站访问";
    ui("collector-recover").hidden=!cooling||autoRecovering;
    const probeWait=Math.max(0,Math.ceil((state?.cooldown_probe_after||0)-Date.now()/1000));
    ui("collector-recover").disabled=busy||settingsDirty||!state?.configured||(!hasScope&&!savedTask())||probeWait>0;
    ui("collector-recover").textContent=probeWait?`恢复验证请等 ${probeWait} 秒`:"浏览器已恢复，单次验证";
    if(cooling)ui("collector-reverify").disabled=ui("collector-recover").disabled;
    ui("collector-cooldown-note").hidden=!cooling||autoRecovering;
    ui("collector-cooldown-note").textContent=cooling?`保护冷却剩余约 ${Math.ceil((state.cooldown_until-Date.now()/1000)/60)} 分钟。若浏览器已能打开同一作品，请核对客户端 Cookie、代理并应用设置，再点击“浏览器已恢复，单次验证”。每分钟最多请求 1 条，成功后解除冷却，继续采集仍需重新预估和确认。`:"";
    const issue=state?.verification_issue;
    ui("collector-access-issue").hidden=!issue;
    ui("collector-access-issue-note").textContent=issue?`待确认访问异常 ${number(state.verification_deferred)} 条。本次确认的是作品 ID ${issue.gid}。再次验证会随机换其他候选；${issue.in_queue===false?"这是已有记录的访问样本，确认仅保存失败记录，原队列和已有收藏数保留。":"这条仍在采集队列中，确认后会记录失败并跳过。"}仅在浏览器也无法打开此链接时点击确认，以后可单独重试。`:"";
    const issueURL=issue&&failureURL(issue.url);
    ui("collector-access-issue-link").hidden=!issueURL;
    if(issueURL){ui("collector-access-issue-link").href=issueURL;ui("collector-access-issue-link").textContent=issueURL;}
    ui("collector-skip-unavailable").disabled=busy||cooling||settingsDirty||!state?.configured||!issue;
    const operation=searchOperation(),continuing=operation!=="start";
    ui("collector-start").textContent=operation==="resume"?"继续采集":operation==="next_round"?"继续下一轮":"开始采集";
    if(fullLibrary&&operation==="start")ui("collector-start").textContent="开始评分全库采集";
    if(intelligent&&operation==="start")ui("collector-start").textContent="预估智能采集";
    if(recent&&operation==="start")ui("collector-start").textContent="预估近期刷新";
    if(!continuing&&job?.state==="paused")ui("collector-start").textContent="预估新任务";
    ui("collector-start").disabled=busy||settingsDirty||!state?.configured||!hasScope||(!continuing&&["running","preparing","awaiting_next"].includes(job?.state));
    ui("collector-pause").disabled=actionBusy||job?.state!=="running";
    ui("collector-resume").disabled=busy||settingsDirty||!state?.configured||job?.state!=="paused";
    ui("collector-retry").disabled=busy||settingsDirty||!state?.configured||!job?.failed||!["paused","awaiting_next","completed_with_errors"].includes(job?.state);
    ui("collector-next-round").hidden=job?.collection_mode!=="rounds"||job?.state!=="awaiting_next";
    ui("collector-next-round").disabled=busy||settingsDirty||!state?.configured;
    if(job?.round_progress)ui("collector-next-round").textContent=`继续第 ${number(job.round_progress.current+1)} 轮 · ${number(Math.min(job.round_progress.remaining,job.selection.batch_size))} 条`;
    ui("collector-pause").hidden=job?.state!=="running";
    ui("collector-resume").hidden=job?.state!=="paused";
    ui("collector-retry").hidden=!job?.failed;
    ui("collector-next-batch").hidden=job?.collection_mode!=="batch";
    ui("collector-next-batch").disabled=busy||settingsDirty||!state?.configured||state?.collection_mode!=="batch"||!["completed","completed_with_errors","cancelled"].includes(job?.state);
    ui("collector-cancel").disabled=actionBusy||!["running","paused","awaiting_next"].includes(job?.state);
    ui("collector-refresh-results").disabled=actionBusy||!hasSearch;
    if(preview&&(settingsDirty||preview.expires_at<=Date.now()/1000||(preview.operation==="start"&&preview.scopeKey!==scopeKey())))invalidatePreview();
    const needsVerification=Boolean(preview?.pending&&!state?.verified);
    ui("collector-confirm").disabled=busy||!preview||preview.estimate_only||Boolean(preview?.smart&&!preview.pending&&preview.operation==="start")||settingsDirty||needsVerification||Boolean(preview?.pending&&cooling);
    ui("estimate-verification").hidden=!needsVerification&&!cooling;
    ui("estimate-verification").textContent=needsVerification?`请先点击“${ui("collector-verify").textContent}”，验证成功后重新预估，再确认采集。`:cooling?"源站冷却时间尚未结束，可先查看预估。":"";
    if(fullLibrary){
      ui("collection-scope").textContent="新计划范围：整个作品目录，按平均评分从高到低连续采集；无需搜索，不受搜索条件限制。沿用已保存的标签黑名单，排除已移除、已隐藏和旧版本作品，按缓存规则跳过已有数据。开始前会显示准确数量与耗时预估。";
      if(continuing)ui("collection-scope").textContent="已找到保存的评分全库任务。应用并验证源站设置后，可直接继续原队列，无需搜索；评分顺序与进度继续保留。";
      else if(["paused","awaiting_next"].includes(job?.state))ui("collection-scope").textContent+="另有未结束任务，请在进度区继续或结束原任务后再新建。";
    }else if(intelligent){
      ui("collection-scope").textContent=continuing?"将继续原智能采集任务，保留原条件和进度。":
        "按本地有效目录和已保存的标签黑名单选择作品，不受当前搜索范围限制。先应用设置并预估，确认后才会批量请求。";
    }else if(recent){
      const range=invalidDays?"所选天数内":"近 "+recentDays()+" 天";
      ui("collection-scope").textContent=continuing?"继续原任务将沿用预估时的发布时间范围和已保存队列。":
        "将刷新本地目录中"+range+"发布的作品。范围以预估时间为准，每天按 24 小时计算。确认后开始采集。"+
        (["paused","awaiting_next"].includes(job?.state)?"请先继续或结束进度区的原任务。":"");
    }else if(hasSearch){
      const names=(responseData.tags||[]).map(tagName).join(responseData.tag_mode==="or"?" 或 ":" 且 ");
      const title=submittedFilters.get("title");
      ui("collection-scope").textContent=`新计划候选范围：最近一次搜索的全部 ${number(responseData.total)} 条匹配记录${names?" · "+names:""}${title?" · 标题："+title:""}${submittedFilters.has("min_rating")?" · 评分 ≥ "+submittedFilters.get("min_rating"):""}。`+(batchMode?`${roundMode?"每轮":"每批"}最多抓取 ${number(batchSize())} 条。`:"全量模式处理所有待采集作品。")+"修改筛选条件后，请先重新搜索。";
      if(continuing)ui("collection-scope").textContent="本次搜索与保存的任务范围相同，可在这里直接"+(operation==="resume"?"继续采集":"继续下一轮")+"。将沿用原任务的队列、顺序和轮次，预估并确认后开始。";
      else if(["paused","awaiting_next"].includes(job?.state))ui("collection-scope").textContent+="另有范围不同的未结束任务，请在进度区继续或结束原任务后再新建。";
    }else if(crossQuery && !savedTask()){
      ui("collection-scope").textContent="当前为全库浏览或跨站筛选。新建任务请选择 E/EX，清除收藏数、匹配和资料完整筛选后按标签、标题或最低评分搜索。也可直接选择评分全库采集。";
    }else ui("collection-scope").textContent=savedTask()?"已找到保存的采集任务。应用并验证源站设置后，可直接继续，无需重新搜索；继续时沿用原队列和轮次。":"按搜索结果建立采集计划，或在采集策略中直接选择「刷新近 X 天」「评分全库采集」。";
  }
  function render(){
    if(!state)return;
    const job=state.job,autoRecovering=automaticRecoveryActive();
    let jobLabel=job?(labels[job.state]||job.state):"";
    if(autoRecovering)jobLabel="限流后等待恢复";
    else if(job?.state==="running"&&state.schedule?.phase==="resting")jobLabel="定时休息中";
    else if(job?.collection_mode==="batch"&&job.state==="completed")jobLabel="本批完成";
    else if(job?.collection_mode==="batch"&&job.state==="completed_with_errors")jobLabel="本批完成 · 有失败项";
    ui("collector-config-state").textContent=settingsDirty?"设置已修改，请先应用":state.verified?`已验证 · ${state.host}`:state.configured?"设置已应用，请验证后开始采集":"尚未配置";
    const sameHost=ui("collector-host").value===state.host;
    const loaded=state.has_credentials&&sameHost;
    ui("credential-state").textContent=loaded?`登录信息已载入 · ${state.host} · ${state.verified?"源站访问已验证":"待验证源站访问"}`:state.has_credentials?"源站已更改，请填写对应登录信息并应用设置":state.configured?"当前未使用登录信息 · E-Hentai 可尝试直接验证":"尚未载入登录信息，可填写 Cookie 或导入加密登录文件";
    ui("credential-state").classList.toggle("loaded",Boolean(loaded));
    ["cookie-member","cookie-hash","cookie-igneous"].forEach(id=>ui(id).placeholder=loaded?"登录信息已载入，留空沿用":id==="cookie-igneous"?"ExHentai 需要填写":"Cookie 的 Value");
    ui("collector-summary").textContent=job?jobLabel:"按轮逐步补充收藏数";
    window.shelf?.progress(job,jobLabel);
    ui("sidebar-collector").textContent=job?jobLabel:"采集工具已就绪";
    ui("collector-job").hidden=!job;
    ui("collector-view-progress").hidden=!job;
    if(initialStatus){
      if(savedTask()||["running","preparing"].includes(job?.state))ui("collector-panel").open=true;
      if(job?.state==="running")showJob();
      initialStatus=false;
    }
    if(job){
      ui("collector-job").dataset.state=job.state;
      ui("collector-job-state").textContent=jobLabel;
      const terms=scopeTerms(job.query||{});
      const jobCategories=(job.query?.category||[]).filter(Boolean);
      if(jobCategories.length) terms.push("分类："+window.galleryCards.categoryNames(jobCategories));
      ui("collector-job-scope").textContent=`原任务范围：${terms.join(" + ")||"全部作品"} · ${job.host}`;
      const selection=job.selection||{},batched=job.collection_mode==="batch",rounds=job.collection_mode==="rounds",plan=job.round_progress;
      const ordering=selection.rating_priority?"评分从高到低":"年份均衡";
      ui("collector-job-selection").textContent=batched?`分批采集 · ${ordering} · 本批 ${number(job.total)} 条 · 全范围 ${number(selection.scope_total)} 条 · 建立本批时已有收藏数 ${number(selection.scope_known)} 条，另有 ${number(selection.deferred)} 条待后续。`:`全量采集 · ${selection.rating_priority?"评分从高到低":"作品 ID 顺序"} · 进度包含已复用的缓存。`;
      if(job.collection_mode==="rating_full")ui("collector-job-selection").textContent=`评分全库采集 · 平均评分从高到低 · 建立计划时全范围 ${number(selection.scope_total)} 条 · 连续处理到队列完成，进度包含已复用的缓存。`;
      if(job.collection_mode==="smart")ui("collector-job-selection").textContent=smart.describe(selection.smart)+" · 保留原任务范围和顺序";
      if(job.collection_mode==="recent")ui("collector-job-selection").textContent=`刷新近 ${job.query.recent_days[0]} 天 · 按发布时间从新到旧 · 共 ${number(job.total)} 条 · 续采沿用原队列`;
      ui("collector-round-plan").hidden=!rounds;
      ui("collector-active-heading").hidden=false;
      ui("collector-save-note").hidden=(!rounds&&!["rating_full","recent","smart"].includes(job.collection_mode))||["completed","cancelled"].includes(job.state);
      ui("collector-save-note").textContent=autoRecovering?"原队列、轮次和剩余数量均已保存。":!state.configured?"已恢复上次进度。先在下方应用源站设置或导入登录文件，再验证原任务的源站访问，即可继续；无需重新搜索。":!state.verified?"请在下方验证原任务的源站访问，验证成功后预估并继续。原队列、轮次和剩余数量均已保存。":"关闭服务后仍保留队列、轮次和剩余数量。重新打开后，应用并验证源站访问即可接着抓取。";
      if(job.collection_mode==="rating_full")ui("collector-save-note").textContent+=" 暂停后继续保留原队列；结束后新建会重新建立队列。历史失败项按「重新采集之前的失败项」开关处理，默认沿用失败记录。";
      const active=rounds?plan.active:job,done=job.cached+job.succeeded+job.failed;
      ui("collector-progress").max=Math.max(1,active.total);
      ui("collector-progress").value=active.total?active.cached+active.succeeded+active.failed:(job.state==="completed"?1:0);
      const handled=active.cached+active.succeeded+active.failed;
      ui("collector-active-title").textContent=rounds?"本轮进度":batched?"本批进度":"整体进度";
      const percent=active.total?Math.floor(handled*100/active.total):(job.state==="completed"?100:0);
      ui("collector-active-percent").textContent=number(handled)+" / "+number(active.total)+"  ·  "+percent+"%";
      const runRate=ui("ex-run-rate");
      runRate.hidden=job.session_requests==null;
      runRate.textContent=window.shelf?.rate(job,job.session_requests)||"";
      const byRating=job.collection_mode==="rating_full", reused=job.reused_failures||0;
      const counts=[[rounds?"本轮总量":batched?"本批总量":"计划总量",active.total],["复用缓存",active.cached],
        ["成功",active.succeeded], [byRating?"本次失败":"失败",byRating?active.failed-reused:active.failed]];
      if(byRating)counts.push(["沿用失败记录",reused,"（未请求）"]);
      counts.push(["待处理",active.pending]);
      ui("collector-job-counts").replaceChildren(...counts.map(([name,value,extra])=>{
        const cell=document.createElement("div"),key=document.createElement("dt"),count=document.createElement("dd");
        key.textContent=name+" ";count.textContent=number(value);
        if(extra){
          const suffix=document.createElement("small");
          suffix.textContent=extra;count.append(suffix);
        }
        cell.append(key,count);return cell;
      }));
      if(rounds){
        ui("collector-job-state").textContent=job.state==="awaiting_next"?`第 ${plan.current} 轮已结束 · 等待继续`:jobLabel;
        ui("collector-job-selection").textContent=`分轮抓取 · ${ordering} · 每轮 ${number(selection.batch_size)} 条 · 搜索匹配 ${number(selection.scope_total)} 条，建立计划时跳过 ${number(selection.scope_skipped)} 条缓存。累计成功 ${number(job.succeeded)} 条、复用缓存 ${number(job.cached)} 条、失败 ${number(job.failed)} 条。`;
        ui("round-plan-total").textContent=number(job.total);
        ui("round-plan-done").textContent=number(done);
        ui("round-plan-remaining").textContent=number(job.pending);
        ui("round-plan-rounds").textContent=`${number(plan.completed)} / ${number(plan.total)}`;
        ui("collector-total-progress").max=Math.max(1,job.total);
        ui("collector-total-progress").value=job.total?done:1;
        ui("collector-active-title").textContent=plan.total?`第 ${number(plan.current)} / ${number(plan.total)} 轮`:"无需抓取";
        const shown=[...new Set([1,plan.current-1,plan.current,plan.current+1,plan.current+2,plan.total])].filter(value=>value>0&&value<=plan.total).sort((a,b)=>a-b),nodes=[];
        shown.forEach((value,index)=>{
          if(index&&value-shown[index-1]>1){const gap=document.createElement("span");gap.className="round-gap";gap.textContent="…";nodes.push(gap);}
          const item=document.createElement("span"),handled=value<plan.current||(value===plan.current&&active.pending===0);
          item.className="round-milestone"+(handled?" handled":value===plan.current?" current":"");
          item.textContent=`${handled?"✓ ":""}第 ${number(value)} 轮`;
          item.title=value===plan.current?(active.failed?"本轮已处理，有失败项可重试":labels[job.state]):handled?"已处理；失败项可单独重试":"等待手动继续";
          if(value===plan.current)item.setAttribute("aria-current","step");
          nodes.push(item);
        });
        ui("round-milestones").replaceChildren(...nodes);
      }
      const cooling=!autoRecovering&&state.cooldown_until>Date.now()/1000?` 冷却剩余约 ${Math.ceil((state.cooldown_until-Date.now()/1000)/60)} 分钟。`:"";
      const jobMessage=job.message===state.rate_limit_recovery?.message?"":job.message;
      const retry = Math.ceil((state.network_retry_at || 0)-Date.now()/1000);
      ui("collector-job-message").textContent=jobMessage+cooling+(retry>0?" 约 "+number(retry)+" 秒后重试。":"");
      renderErrors(job);
    }
    renderSchedule();renderRateLimitRecovery();updateControls();
  }
  async function refresh(){
    if(pollBusy||actionBusy||window.catalogStopped||window.catalogMaintenanceActive)return;
    pollBusy=true;
    const checkingUnconfirmed=verificationUnconfirmed;
    const controller=new AbortController();
    const deadline=setTimeout(()=>controller.abort(),state?8000:20000);
    try{
      if(!token){
        const status=await fetch("/api/status",{signal:controller.signal});
        if(!status.ok)throw new Error();
        token=(await status.json()).action_token||"";
        if(!token)throw new Error();
      }
      const response=await fetch("/api/collector",{signal:controller.signal});
      if(!response.ok)throw new Error();
      const data=await response.json();
      if(!actionBusy){
        if(checkingUnconfirmed)verificationUnconfirmed=false;
        acceptState(data);
      }
    }
    catch(error){
      if(!state){
        const notice=ui("collector-settings-loading");
        notice.textContent="暂时无法读取已保存的采集设置，正在重连。载入前不能提交设置或导入登录文件。";
        notice.classList.add("error");
      }
    }
    finally{clearTimeout(deadline);pollBusy=false;}
  }
  async function requestAction(path,payload){
    const controller=path==="verify"?new AbortController():null;
    let deadline,response;
    if(controller){
      verificationStartedAt=performance.now();
      renderVerificationElapsed();
      deadline=setTimeout(()=>controller.abort(),verificationWaitSeconds*1000);
    }
    try{
      response=await fetch(`/api/collector/${path}`,{
        method:"POST",headers:{"Content-Type":"application/json","X-Catalog-Token":token},
        body:JSON.stringify(payload),signal:controller?.signal,
      });
      const data=await response.json();
      if(!response.ok)throw new Error(data.error||"操作失败");
      return data;
    }catch(error){
      if(controller){
        let cause="";
        if(controller.signal.aborted)cause=`网页已等待 ${verificationWaitSeconds} 秒，仍未收到验证结果。`;
        else if(!response&&error instanceof TypeError)cause="连接中断，网页未收到验证结果。";
        else if(response&&error instanceof SyntaxError)cause=`网页收到异常响应（HTTP ${response.status}）。`;
        if(cause){
          verificationUnconfirmed=true;
          throw new Error(`${cause}验证结果暂无法确认。请等采集状态刷新后再决定是否重试。`);
        }
      }
      throw error;
    }finally{
      if(controller){
        clearTimeout(deadline);
        verificationStartedAt=null;
        renderVerificationElapsed();
      }
    }
  }
  async function action(path,payload={}){
    if(actionBusy)return;
    if(path==="settings"){await saveProxy();if(actionBusy)return;}
    let focusProgress=false;
    invalidatePreview();
    const revision=previewRevision,key=scopeKey();
    actionBusy=true;updateControls();feedback(path==="preview"?"正在统计待抓取数量和预计耗时，不访问源站…":path==="verify"?(payload.recover_cooldown?"正在单次验证客户端访问，成功后解除冷却…":"正在随机取样并验证源站访问，请稍候…"):"正在处理…");
    if(path==="settings"){
      scheduleFeedback("正在应用并保存定时休息设置…");
      rateLimitFeedback("正在保存限流后自动继续设置…");
    }
    try{
      if(path==="settings"){clearTimeout(proxyTimer);if(proxySaving)await proxySaving;}
      const data=await requestAction(path,payload);
      if(path==="preview"){
        if(revision===previewRevision&&key===scopeKey()){renderPreview(data,key,payload.query||"");feedback("预估已生成，确认后才会进行批量抓取。");}
        else feedback("搜索或设置已变化，请重新预估。",true);
      }else if(path==="verify")feedback(data.no_request?data.message:`${data.unavailable?.length?`已跳过 ${number(data.unavailable.length)} 条不可访问作品，失败记录已保留。\n${data.unavailable.map(item=>`作品 ID ${item.gid}：${item.error}`).join("\n")}\n`:""}${data.cooldown_cleared?"冷却已解除，原任务保持暂停。":""}随机验证成功：ID ${data.gid} 的收藏数为 ${number(data.favorite_count)}。${data.verification_only?"本条仅用于访问验证，已有收藏数、来源和采集时间未改写。":"本条读取结果已保存。"}现在请预估耗时，再确认采集。`);
      else feedback({settings:"设置已应用。可先预估耗时，再确认采集。",start:data.job?.state==="completed"?data.job.message:"计划已保存，本轮已开始采集，可随时暂停。",next_round:"下一轮已开始。本轮结束后会再次自动停止。",next_batch:data.job?.state==="completed"?data.job.message:"下一批已开始采集，沿用上一批的搜索条件。",pause:"已请求暂停，正在发出的请求会等待结束。",resume:"已按预估继续采集。",retry:"已按预估重试失败项。",cancel:"任务已结束，已采集的收藏数保留。"}[path]||"操作完成。");
      if(path==="settings") {settingsDirty=false;savedProxy=data.proxy;proxyFeedback("采集代理已保存，下次打开会恢复。");["cookie-member","cookie-hash","cookie-igneous"].forEach(id=>ui(id).value="");credentialFeedback(data.has_credentials?"登录信息已应用，输入框留空即可沿用；请验证源站访问。":"设置已应用，当前未使用登录信息。");}
      if(path==="skip_unavailable")feedback(data.message);
      if(path!=="preview"&&path!=="verify"){
        acceptState(data);
        focusProgress=["start","next_round","next_batch","resume","retry"].includes(path);
      }
      if(path==="stop_sample")feedback(data.sample_notice);
      if(path==="settings"&&smartMode())feedback("已应用「"+smart.describe(data.smart)+"」，可预估请求量。");
      else if(path==="settings"&&recentMode())feedback(`已应用近 ${data.recent_days} 天的刷新范围。源站验证后可预估并确认采集。`);
      else if(path==="settings"&&(libraryMode()||data.job?.collection_mode==="rating_full"))feedback(`设置已应用并保存。评分全库采集已${data.retry_previous_failures?"开启重新采集之前的失败项":"关闭失败项重采，将沿用历史失败记录"}；可先预估，再确认采集。`);
      if(path==="settings"){
        savedScheduleFeedback(data);
        savedRateLimitFeedback(data);
      }
      if(path==="start"&&data.job?.collection_mode==="rating_full")feedback(data.job.pending?`评分全库计划已保存，正在按平均评分连续采集，可随时暂停。已沿用 ${number(data.job.reused_failures||0)} 条失败记录，未重新请求。`:data.job.message);
      if(path==="resume"&&data.job?.collection_mode==="rating_full")feedback(`已按预估继续评分全库采集。${data.retry_previous_failures?"历史失败项已纳入本次队列。":`已沿用 ${number(data.job.reused_failures||0)} 条失败记录，未重新请求。`}`);
      if(path==="start"&&data.job?.collection_mode==="recent")feedback(data.job.pending?`已启动近 ${data.job.query.recent_days[0]} 天的刷新任务，共 ${number(data.job.total)} 条。可在上方查看进度。`:data.job.message);
      if(path==="verify"&&submittedFilters&&!libraryMode()&&!recentMode()&&!smartMode()) await search(responseData?.page||1,false,false);
    }catch(error){
      const message=error.message==="Failed to fetch"?"连接中断，操作结果暂无法确认；请恢复连接后核对状态，再决定是否重试。":error.message;
      feedback(message,true);
      if(path==="settings"){
        scheduleFeedback(message,true);
        rateLimitFeedback(message,true);
      }
    }
    finally{actionBusy=false;updateControls();await refresh();if(focusProgress)showJob();}
  }
  function settingsPayload(includeCredentials=false){
    const values={interval:requestInterval(),refresh_days:refreshDays()||state?.refresh_days||7,skip_existing:ui("collector-skip-existing").checked,collection_mode:ui("collector-mode").value,batch_size:libraryMode()?1000:batchSize(),rating_priority:libraryMode()||ui("collector-rating-priority").checked,retry_previous_failures:ui("collector-retry-previous-failures").checked,auto_pause_enabled:ui("collector-auto-pause").checked,auto_pause_work_minutes:pauseMinutes("collector-work-minutes","auto_pause_work_minutes",60),auto_pause_rest_minutes:pauseMinutes("collector-rest-minutes","auto_pause_rest_minutes",10)};
    if(recentMode()){
      values.recent_days=recentDays();
      values.batch_size=1000;
      values.rating_priority=false;
      values.refresh_days=state?.refresh_days||7;
    }
    if(smartMode()){
      values.smart=smart.values();
      values.batch_size=1000;values.rating_priority=false;values.refresh_days=state?.refresh_days||7;
    }
    values.auto_resume_rate_limit=ui("collector-auto-resume-rate-limit").checked;
    if(includeCredentials)Object.assign(values,{host:ui("collector-host").value,proxy:ui("collector-proxy").value,ipb_member_id:ui("cookie-member").value,ipb_pass_hash:ui("cookie-hash").value,igneous:ui("cookie-igneous").value});
    return values;
  }
  async function exportCredentials(){
    if(actionBusy)return;
    actionBusy=true;updateControls();feedback("正在生成仅限当前 Windows 用户使用的加密登录文件…");
    try{
      const result=await window.catalogSaveAttachment("/api/credentials/export","exhentai-login.ehcred",token);
      feedback(result.cancelled?"已取消导出。":"加密登录文件已导出。"+window.catalogExportLocation()+"它只能由这台电脑上的当前 Windows 用户解密。");
    }catch(error){feedback(error.message==="Failed to fetch"?"无法连接本地服务，登录文件没有导出。":error.message,true);}
    finally{actionBusy=false;updateControls();}
  }
  async function importCredentials(file){
    if(actionBusy||!file)return;
    if(file.size<1||file.size>32768){credentialFeedback("请选择有效的 .ehcred 登录文件。",true);ui("credential-file").value="";return;}
    clearTimeout(proxyTimer);
    actionBusy=true;updateControls();ui("credential-import").textContent="正在导入…";credentialFeedback("正在解密并载入登录信息…");
    try{
      if(proxySaving)await proxySaving;
      const bytes=new Uint8Array(await file.arrayBuffer());
      let binary="";for(let offset=0;offset<bytes.length;offset+=8192)binary+=String.fromCharCode(...bytes.subarray(offset,offset+8192));
      const response=await fetch("/api/credentials/import",{method:"POST",headers:{"Content-Type":"application/json","X-Catalog-Token":token},body:JSON.stringify({file:btoa(binary),settings:settingsPayload(false)})});
      const data=await response.json();if(!response.ok)throw new Error(data.error||"登录文件导入失败。");
      settingsDirty=false;savedProxy=data.proxy;ui("collector-host").value=data.host;ui("collector-proxy").value=data.proxy;
      proxyFeedback("登录文件中的采集代理已保存，下次打开会恢复。");
      ["cookie-member","cookie-hash","cookie-igneous"].forEach(id=>ui(id).value="");
      invalidatePreview();acceptState(data);savedScheduleFeedback(data);savedRateLimitFeedback(data);credentialFeedback("导入成功：登录信息已载入，输入框留空即可沿用。请先验证源站访问，再点击“开始采集”。");
    }catch(error){credentialFeedback(error.message==="Failed to fetch"?"无法连接本地服务，登录文件没有导入。":error.message,true);}
    finally{ui("credential-file").value="";ui("credential-import").textContent="导入加密登录文件";actionBusy=false;await refresh();updateControls();}
  }
  ui("collector-settings").onsubmit=event=>{
    event.preventDefault();
    if(!state||!token)return;
    action("settings",settingsPayload(true));
  };
  ui("credential-export").onclick=exportCredentials;
  ui("credential-import").onclick=()=>ui("credential-file").click();
  ui("credential-file").onchange=event=>importCredentials(event.target.files?.[0]);
  ui("credential-file").addEventListener("cancel",()=>credentialFeedback("已取消导入，当前登录状态保留。"));
  ui("collector-proxy").addEventListener("input",()=>{clearTimeout(proxyTimer);proxyFeedback("代理地址已修改，正在等待保存…");proxyTimer=setTimeout(saveProxy,450);});
  ui("collector-proxy").addEventListener("change",saveProxy);
  ui("collector-proxy").addEventListener("blur",saveProxy);
  document.addEventListener("visibilitychange",()=>{if(document.hidden)saveProxy();});
  addEventListener("pagehide",saveProxy);
  ui("collector-verify").onclick=()=>action("verify",savedTask()?{use_job:true}:{query:collectionQuery()});
  ui("collector-recover").onclick=()=>action("verify",{...(savedTask()?{use_job:true}:{query:collectionQuery()}),recover_cooldown:true});
  ui("collector-reverify").onclick=()=>action("verify",{...(savedTask()?{use_job:true}:{query:collectionQuery()}),retry_unavailable:true,recover_cooldown:Boolean(state?.cooldown_until>Date.now()/1000)});
  ui("collector-skip-unavailable").onclick=()=>{if(state?.verification_issue)action("skip_unavailable",{issue_id:state.verification_issue.id});};
  ui("collector-start").onclick=()=>action("preview",{query:collectionQuery(),operation:searchOperation()});
  ["pause","cancel"].forEach(name=>ui(`collector-${name}`).onclick=()=>action(name));
  ["resume","retry"].forEach(name=>ui(`collector-${name}`).onclick=()=>action("preview",{operation:name}));
  ui("collector-next-batch").onclick=()=>action("preview",{operation:"next_batch"});
  ui("collector-next-round").onclick=()=>action("preview",{operation:"next_round"});
  const journal=ui("collector-diagnostics"), filter=ui("diagnostic-category");
  const events=ui("diagnostic-events"), note=ui("diagnostic-status"), copy=ui("diagnostic-copy");
  const newer=ui("diagnostic-newer"), older=ui("diagnostic-older"), reload=ui("diagnostic-refresh");
  let cursors=[""], rows=[], category="";
  const stamp=seconds=>new Date(seconds*1000).toLocaleString("zh-CN",{hour12:false});
  function journalFeedback(message,error=false){
    note.textContent=message;
    note.classList.toggle("error",error);
  }
  function journalBusy(busy){
    for(const control of [filter,newer,older,reload])control.disabled=busy;
    copy.disabled=busy||!rows.length;
  }
  function eventLines(row){
    const details=[];
    if(row.job)details.push("任务 #"+row.job);
    if(row.attempt)details.push('第 '+row.attempt+' 次');
    if(row.reason)details.push(row.reason);
    if(row.status)details.push("HTTP "+row.status);
    if(row.proxied!=null)details.push(row.proxied?"经代理":"直连");
    if(row.elapsed!=null)details.push(row.elapsed+" 毫秒");
    if(row.until)details.push("预计到 "+stamp(row.until));
    return [stamp(row.at),row.category,row.title,details.join(" · ")];
  }
  function eventItem(row){
    const item=document.createElement("li");
    item.dataset.category=row.category;
    eventLines(row).forEach((text,i)=>{
      const part=document.createElement(["time","span","strong","small"][i]);
      part.textContent=text;
      item.append(part);
    });
    return item;
  }
  async function readEvents(next=[""]){
    if(reload.disabled)return;
    journalBusy(true);
    journalFeedback("正在读取采集日志…");
    const controller=new AbortController(), timer=setTimeout(()=>controller.abort(),10000);
    try{
      const params=new URLSearchParams({category:filter.value,before:next.at(-1)});
      const response=await fetch("/api/collector/diagnostics?"+params,{signal:controller.signal,cache:"no-store"});
      const data=await response.json();
      if(!response.ok||!Array.isArray(data.events))throw new Error(data.error||"日志响应异常。");
      events.replaceChildren(...data.events.map(eventItem));
      events.scrollTop=0;
      rows=data.events;cursors=next;category=filter.value;
      newer.hidden=next.length===1;
      older.hidden=!data.more;
      const result=rows.length?'已读取第 '+next.length+' 页，共 '+rows.length+' 条。':
        (next.length>1?"更早的记录已清理，请刷新。":category?"该分类暂无记录。":"暂无记录。验证访问或开始采集后，事件会显示在这里。");
      journalFeedback(result+(data.warning||""),!!data.warning);
    }catch(error){
      filter.value=category;
      const reason=error.name==="AbortError"?"读取超时。":error instanceof TypeError?"无法连接服务。":error.message;
      journalFeedback("读取失败，"+reason+(rows.length?" 仍显示上次结果。":""),true);
    }finally{clearTimeout(timer);journalBusy(false);}
  }
  journal.ontoggle=()=>{if(journal.open)readEvents();};
  filter.onchange=reload.onclick=()=>readEvents();
  newer.onclick=()=>readEvents(cursors.slice(0,-1));
  older.onclick=()=>readEvents([...cursors,String(rows.at(-1).id)]);
  copy.onclick=async()=>{
    journalBusy(true);journalFeedback("正在复制…");
    try{
      await navigator.clipboard.writeText(rows.map(row=>eventLines(row).join("  ")).join("\n"));
      journalFeedback("已复制当前页 "+rows.length+" 条日志。");
    }catch(error){
      journalFeedback(error.name==="AbortError"?"已取消复制。":"复制失败，请检查剪贴板权限或手动选择日志文本。",true);
    }finally{journalBusy(false);}
  };
  ui("collector-view-progress").onclick=showJob;
  ui("stop-sample").onclick=()=>action("stop_sample");
  ui("collector-confirm").onclick=()=>{
    if(!preview)return;
    const data={query:preview.queryText,preview_id:preview.preview_id};
    if(!ui("sample-repeat").hidden)data.repeat=ui("smart-repeat").checked;
    action(preview.operation,data);
  };
  ui("collector-dismiss").onclick=()=>{invalidatePreview();feedback("已取消本次预估，未开始抓取。");updateControls();};
  ui("collector-settings").addEventListener("input",()=>{settingsDirty=true;invalidatePreview();render();});
  ["collector-auto-pause","collector-work-minutes","collector-rest-minutes"].forEach(id=>ui(id).addEventListener("input",()=>scheduleFeedback("定时休息设置已修改，尚未生效；请点击「应用本次设置」。")));
  ui("collector-auto-resume-rate-limit").addEventListener("input",()=>rateLimitFeedback("设置已修改，请点击「应用本次设置」保存。"));
  ui("search-form").addEventListener("input",()=>{invalidatePreview();updateControls();});
  ui("collector-refresh-results").onclick=()=>search(responseData?.page||1,false,false);
  window.collectorUI={updateControls,refresh,invalidatePreview};
  if(location.hash==="#collector-panel")ui("collector-panel").open=true;
  // A slow initial request may be overtaken by a poll. Restore on the first
  // usable response, and never overwrite edits on later refreshes.
  function restoreSettings(data){
    savedProxy=data.proxy_error?null:(data.saved_proxy??data.proxy);
    if(data.proxy_error)proxyFeedback(data.proxy_error,true);
    else if(savedProxy)proxyFeedback("已恢复上次保存的采集代理；应用本次设置后生效。");
    const days=data.recent_days||7;
    ui("collector-recent").value=[1,7,30].includes(days)?String(days):"custom";
    ui("collector-recent-days").value=[1,7,30].includes(days)?14:days;
    ui("collector-auto-resume-rate-limit").checked=Boolean(data.auto_resume_rate_limit);
    rateLimitFeedback(data.auto_resume_rate_limit?"已恢复上次保存的设置。遇到限流会等待并自动尝试恢复。":"限流后自动继续当前关闭。修改后点击「应用本次设置」保存。");
    smart.load(data.smart);
    ui("collector-host").value=data.configured?data.host:(data.job?.host||data.host);
    ui("collector-proxy").value=savedProxy??data.proxy;
    ui("collector-interval").value=[0.5,1,1.5,2,2.5,3].includes(data.interval)?String(data.interval):"custom";
    ui("collector-custom-interval").value=data.interval;
    ui("collector-refresh").value=[1,7,30].includes(data.refresh_days)?String(data.refresh_days):"custom";
    ui("collector-custom-days").value=data.refresh_days;
    ui("collector-skip-existing").checked=Boolean(data.skip_existing);
    ui("collector-retry-previous-failures").checked=Boolean(data.retry_previous_failures);
    ui("collector-auto-pause").checked=Boolean(data.auto_pause_enabled);
    ui("collector-work-minutes").value=data.auto_pause_work_minutes??60;
    ui("collector-rest-minutes").value=data.auto_pause_rest_minutes??10;
    scheduleFeedback(data.auto_pause_enabled?`已恢复定时休息：每采集 ${data.auto_pause_work_minutes} 分钟，休息 ${data.auto_pause_rest_minutes} 分钟。`:"定时休息当前关闭；修改后点击「应用本次设置」保存。");
    ui("collector-mode").value=data.collection_mode||"rounds";
    ui("collector-batch-size").value=[100,300,1000,3000,5000].includes(data.batch_size)?String(data.batch_size):"custom";
    ui("collector-custom-batch-size").value=data.batch_size||1000;
    ui("collector-rating-priority").checked=Boolean(data.rating_priority);
    settingsDirty=Boolean(data.configured&&savedProxy!==null&&savedProxy!==data.proxy);
    ui("collector-settings-loading").hidden=true;
    ui("collector-settings").inert=false;
  }
  refresh();
  setInterval(()=>{if(!document.hidden)refresh();},3000);
  setInterval(()=>{if(!document.hidden){renderSchedule();renderRateLimitRecovery();renderVerificationElapsed();}},1000);
})();
