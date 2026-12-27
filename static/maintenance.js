"use strict";
(() => {
  const ui=id=>document.getElementById(id);
  const number=value=>Number(value||0).toLocaleString("zh-CN");
  const date=value=>value?new Date(value*1000).toLocaleDateString("zh-CN",{timeZone:"Asia/Hong_Kong"}):"—";
  const size=bytes=>Number(bytes)>=1024**3?`${(bytes/1024**3).toFixed(2)} GiB`:`${(Number(bytes||0)/1024**2).toFixed(1)} MiB`;
  const element=(tag,className,text="")=>{const node=document.createElement(tag);node.className=className;node.textContent=text;return node;};
  let state=null,token="",busy=false,polling=false,preparedId="",restoreId="",backupsKey="",directoryLoaded=false;
  let favoritesTaskId="",favoritesFileKey="",favoritesPreparedId="";
  let favoritesLocalMessage=null,favoritesRequest=null,favoritesConnectionError="";
  let identityLoadedKey="",identityChecked=null,identityLocalMessage=null,identityEditing=false;
  let catalogRequest=null,catalogLocalError="",catalogConnectionError="",catalogUnconfirmed=false,actionRevision=0;
  let onlinePending=false,onlineError="",onlineUnknownId=null;
  let ratingChecked=null,ratingLocal="",ratingIssue=false,ratingLastId="";
  const indexSize=bytes=>bytes>0&&bytes<1024**2?number(Math.ceil(bytes/1024))+" KiB":size(bytes);
  function ratingNote(text,bad=false){
    ui("rating-note").textContent=text;
    ui("rating-note").classList.toggle("error",bad);
  }
  function renderRating(working){
    const task=state?.kind==="rating-build"?state:null;
    const running=Boolean(task?.busy);
    if(task&&ratingLastId!==task.id){
      ratingLastId=task.id;
      ratingLocal="";
    }
    ui("rating-check").disabled=working;
    ui("rating-build").hidden=running||!ratingChecked||ratingChecked.present||task?.result?.present&&!ratingLocal;
    ui("rating-build").disabled=working;
    ui("rating-cancel").hidden=!running;
    ui("rating-cancel").disabled=busy||!token||task?.phase==="cancelling"||task?.step>=4;
    ui("rating-progress").hidden=!running;
    if(running){
      if(task.step)ui("rating-progress").value=task.step;else ui("rating-progress").removeAttribute("value");
      const sec=Math.max(0,Math.floor((Date.now()-Date.parse(task.started_at))/1000));
      const stage=task.step?"第 "+task.step+" / 4 步 · ":"";
      ratingNote(catalogConnectionError||ratingLocal||stage+task.message+" 已用 "+sec+" 秒。",!!catalogConnectionError||ratingIssue);
    }else if(ratingLocal)ratingNote(ratingLocal,ratingIssue);
    else if(task){
      const added=task.result?.added;
      ratingNote(task.message+(added?" 目录新增 "+indexSize(added)+"。":""),
        ["failed","interrupted"].includes(task.phase));
    }
  }
  ui("rating-check").onclick=async()=>{
    if(busy)return;
    actionRevision++;
    ratingChecked=null;
    ratingLocal="正在检查本地目录和磁盘空间…";ratingIssue=false;
    busy=true;controls();
    try{
      const response=await fetch("/api/maintenance/rating-check",{method:"POST",
        headers:{"Content-Type":"application/json","X-Catalog-Token":token},body:"{}",signal:AbortSignal.timeout(30000)});
      const data=await response.json();
      if(!response.ok)throw Error(data.error||"检查索引失败，请稍后重试。");
      ratingChecked=data;
      ratingLocal=data.present?"检查完成，平均评分索引已就绪。":
        "目录中缺少评分索引。共 "+number(data.total)+" 部，预计新增约 "+indexSize(data.estimate)+
        "，可用 "+size(data.free)+"。排序和事务日志另需临时空间。";
    }catch(e){
      ratingIssue=true;
      ratingLocal=e.name==="TimeoutError"||e instanceof TypeError||e instanceof SyntaxError
        ?"暂时无法确认索引状态，请检查服务后重试。":e.message;
    }finally{busy=false;controls()}
  };
  ui("rating-build").onclick=()=>action("rating-build");
  ui("rating-cancel").onclick=()=>action("rating-cancel",{id:state?.id});
  const identityApiAvailable=()=>Boolean(state?.collector_identity?.collector_id&&typeof state?.collector_identity_initialized==="boolean");
  function identityMessage(text,error=false){identityLocalMessage={text,error};ui("collector-identity-feedback").textContent=text;ui("collector-identity-feedback").classList.toggle("error",error);}
  function identityMatches(){return Boolean(identityChecked&&identityChecked.current_id===state?.collector_identity?.collector_id&&identityChecked.key===fileKey(ui("collector-identity-file").files[0]));}
  function invalidateIdentity(){identityChecked=null;ui("collector-identity-confirm").checked=false;ui("collector-identity-preview").hidden=true;controls();}
  function favoritesTask(){return state?.kind?.startsWith("favorites-")?state:[...(state?.recent_tasks||[])].reverse().find(item=>item.kind?.startsWith("favorites-"));}
  function renderFavoritesFeedback({text,status="info",title="操作提示"}){
    const panel=ui("favorites-operation"),running=status==="running";
    panel.dataset.state=status;
    for(const value of ["running","success","error","warning"])panel.classList.toggle(value,status===value);
    panel.setAttribute("aria-busy",String(running));
    ui("favorites-phase").textContent=title;ui("favorites-progress").hidden=!running;
    ui("favorites-feedback").textContent=text;ui("favorites-feedback").classList.toggle("error",status==="error");
    ui("favorites-connection-error").hidden=!favoritesConnectionError;ui("favorites-connection-error").textContent=favoritesConnectionError;
  }
  function favoritesMessage(text,status="info",title="操作提示"){favoritesLocalMessage={text,status,title};renderFavoritesFeedback(favoritesLocalMessage);}
  function shareTime(value){
    const parts=Object.fromEntries(new Intl.DateTimeFormat("zh-CN",{timeZone:"Asia/Hong_Kong",year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",second:"2-digit",hourCycle:"h23"}).formatToParts(new Date(typeof value==="number"?value*1000:value)).map(part=>[part.type,part.value]));
    return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}:${parts.second}`;
  }
  function clearShareInfo(){
    ui("favorites-share-generated").hidden=true;ui("favorites-share-placeholder").hidden=false;
    ui("favorites-share-title").value="";ui("favorites-share-body").value="";
    ui("favorites-share-copy-status").textContent="复制后按下方步骤发帖，并附上本次导出文件的 ZIP。";
  }
  function renderShareInfo(info, archive){
    if(!info)return false;
    const shareDate=shareTime(info.exported_at).slice(0,10);
    const failures=Number(info.failure_count||0);
    const range=info.record_count?`${shareTime(info.oldest_checked_at)} ～ ${shareTime(info.newest_checked_at)}（UTC+8，北京时间 / 香港时间）`:"无成功收藏数记录";
    const failedRange=failures?`${shareTime(info.oldest_failed_at)} ～ ${shareTime(info.newest_failed_at)}（UTC+8，北京时间 / 香港时间）`:"无失败记录";
    ui("favorites-share-title").value=`收藏数分享｜${failures?`成功 ${number(info.record_count)} 条 + 失败 ${number(failures)} 条`:`${number(info.record_count)} 条`}｜${shareDate}`;
    const attachment=archive?"请直接上传本次导出的收藏数 ZIP。接收方使用 v1.2.14 或更高版本检查并合并 ZIP。":"请将本次导出的 .ehfavorites.json 文件压缩为 ZIP 后上传。接收方解压后使用 v1.2.8 或更高版本检查并合并 JSON。";
    ui("favorites-share-body").value=`- 记录数量：${number(info.record_count)} 条成功收藏数\n- 抓取失败记录：${number(failures)} 条\n- 原抓取时间范围：${range}\n- 失败时间范围：${failedRange}\n- 导出时的客户端版本：v${info.client_version}\n- 分享日期：${shareDate}\n- 补充说明：（选填，发布前补充）\n\n${attachment}`;
    ui("favorites-share-generated").hidden=false;ui("favorites-share-placeholder").hidden=true;
    ui("favorites-share-guide").open=true;
    if(!info.record_count)ui("favorites-share-copy-status").textContent=failures?`本次包含 ${number(failures)} 条失败记录，没有成功收藏数；失败时间和通用失败类型可一同迁移。`:"本次导出为 0 条，无原抓取时间范围。可先采集或合并收藏数，再导出分享。";
    return true;
  }
  async function copyShareInfo(id,label){
    const field=ui(id),feedback=ui("favorites-share-copy-status");
    try{await navigator.clipboard.writeText(field.value);feedback.textContent=`${label}已复制。切换到 GitHub 对应输入框，按 Ctrl+V 粘贴。`;}
    catch(error){
      field.focus();field.select();
      let copied=false;try{copied=document.execCommand("copy");}catch(error){}
      feedback.textContent=copied?`${label}已复制。切换到 GitHub 对应输入框，按 Ctrl+V 粘贴。`:`自动复制未完成，已选中${label}。请按 Ctrl+C 复制，再到 GitHub 按 Ctrl+V 粘贴。`;
    }
  }
  const selectedFavoritesFile=()=>ui("favorites-file").files[0];
  const fileKey=file=>file?`${file.name}:${file.size}:${file.lastModified}`:"";
  function favoritesMatches(){
    const ready=state?.prepared_favorites,file=selectedFavoritesFile();
    return Boolean(ready&&(file?(fileKey(file)===favoritesFileKey&&ready.task_id===favoritesTaskId):!favoritesTaskId));
  }
  function message(text,error=false){ui("maintenance-status").textContent=text;ui("maintenance-status").classList.toggle("error",error);}
  function controls(){
    const working=Boolean(busy||catalogUnconfirmed||favoritesRequest?.awaiting||state?.busy||window.catalogStopped||!token||!state);
    renderRating(working);
    for(const id of ["catalog-run","catalog-auto","catalog-backup"])ui(id).disabled=working||!state?.online_catalog;
    ui("catalog-run").textContent=onlinePending||state?.busy&&state.kind==="catalog-online"?"正在更新…":"立即更新";
    ["maintenance-backup","backup-full","maintenance-prepare","archive-sha256","maintenance-stop","maintenance-stop-request","backup-directory","backup-save-directory","backup-default-directory","backup-automatic","backup-browse","restore-browse","restore-directory","restore-full","maintenance-check-restore"].forEach(id=>ui(id).disabled=working);
    ui("maintenance-apply").disabled=working||!state?.prepared||(state.prepared.older&&!ui("allow-older-import").checked);
    ui("maintenance-apply-no-backup").disabled=ui("maintenance-apply").disabled;
    const catalogTask=catalogRequest||(state?.busy&&["prepare","apply"].includes(state.kind)?state:null);
    ui("maintenance-prepare").textContent=catalogTask?.kind==="prepare"?"正在检查并准备…":"检查并准备新版目录";
    ui("maintenance-apply").textContent=catalogTask?.kind==="apply"&&catalogTask.create_backup!==false?"正在备份并应用…":"备份旧版并应用更新";
    ui("maintenance-apply-no-backup").textContent=catalogTask?.kind==="apply"&&catalogTask.create_backup===false?"正在直接应用…":"不备份直接应用更新";
    const restore=state?.prepared_restore;
    const matches=restore&&ui("restore-directory").value.trim()===restore.source&&ui("restore-full").checked===restore.include_catalog;
    ui("restore-confirm").disabled=working||!matches;
    ui("maintenance-restore").disabled=working||!matches||!ui("restore-confirm").checked;
    document.querySelectorAll(".backup-row button").forEach(button=>button.disabled=working);
    const translationTask=state?.kind?.startsWith("translations-")&&state.busy;
    ui("translation-check").disabled=working;
    ui("translation-update").disabled=working;
    ui("translation-check").textContent=translationTask&&state.kind==="translations-check"?"正在检查…":"检查更新";
    ui("translation-update").textContent=translationTask&&state.kind==="translations-update"?"正在更新…":state?.translations?.local?.available?"更新到最新版":"安装中文词库";
    ["favorites-export","favorites-file"].forEach(id=>ui(id).disabled=working);
    ui("favorites-check").disabled=working||!selectedFavoritesFile();
    ui("favorites-confirm").disabled=working||!favoritesMatches();
    ui("favorites-import").disabled=working||!favoritesMatches()||!ui("favorites-confirm").checked;
    const favoritesKind=favoritesRequest?.kind||(state?.busy&&state.kind?.startsWith("favorites-")?state.kind:"");
    ui("favorites-check").textContent=favoritesKind==="favorites-prepare"?"正在检查记录文件…":"检查收藏数文件";
    ui("favorites-import").textContent=favoritesKind==="favorites-import"?"正在备份并合并记录…":"备份当前资料并合并记录";
    const identitySupported=identityApiAvailable(),initialized=Boolean(state?.collector_identity_initialized);
    ["collector-name","collector-identity-generate","collector-name-edit","collector-name-save","collector-name-cancel","collector-identity-export","collector-identity-file"].forEach(id=>ui(id).disabled=working||!identitySupported);
    ui("collector-name").readOnly=initialized&&!identityEditing;
    ui("collector-identity-generate").hidden=initialized;
    ui("collector-name-edit").hidden=!initialized||identityEditing;
    ui("collector-name-save").hidden=!initialized||!identityEditing;
    ui("collector-name-cancel").hidden=!initialized||!identityEditing;
    ui("collector-identity-check").disabled=working||!identitySupported||!ui("collector-identity-file").files[0];
    ui("collector-identity-confirm").disabled=working||!identityMatches();
    ui("collector-identity-import").disabled=working||!identityMatches()||!ui("collector-identity-confirm").checked;
  }
  function renderIdentity(){
    const identity=state.collector_identity||{},key=JSON.stringify(identity);
    ui("collector-id").textContent=identity.collector_id||"需要重启本地服务后读取";
    if(key!==identityLoadedKey){identityLoadedKey=key;identityEditing=false;ui("collector-name").value=identity.collector_name||"";}
    const matches=identityMatches();ui("collector-identity-preview").hidden=!matches;
    if(identityChecked&&!matches){identityChecked=null;ui("collector-identity-confirm").checked=false;}
    if(matches){ui("collector-identity-new-id").textContent=identityChecked.identity.collector_id;ui("collector-identity-new-name").textContent=`昵称：${identityChecked.identity.collector_name||"匿名采集者"}`;}
    const task=state.kind==="collector-identity-import"?state:[...(state.recent_tasks||[])].reverse().find(item=>item.kind==="collector-identity-import");
    if(!identityApiAvailable()){ui("collector-identity-feedback").textContent="当前后台尚未加载新版采集身份功能。请停止服务后重新打开「启动搜索.cmd」，再按 Ctrl+F5 刷新页面。";ui("collector-identity-feedback").classList.add("error");}
    else if(identityLocalMessage){ui("collector-identity-feedback").textContent=identityLocalMessage.text;ui("collector-identity-feedback").classList.toggle("error",identityLocalMessage.error);}
    else if(task){ui("collector-identity-feedback").textContent=task.message;ui("collector-identity-feedback").classList.toggle("error",task.phase==="failed"||task.phase==="interrupted");}
    else{ui("collector-identity-feedback").textContent=state.collector_identity_initialized?"昵称已保存。修改昵称不会更换 ID，停止服务后重新打开仍会保留。":"采集者 ID 已自动生成，填写昵称后点击「生成昵称」。旧记录仍显示为采集者未知，新采集自动记录我的 ID。";ui("collector-identity-feedback").classList.remove("error");}
  }
  function renderFavorites(){
    const ready=state.prepared_favorites,matches=favoritesMatches();
    ui("favorites-preview").hidden=!matches;
    if(matches){
      if(favoritesPreparedId!==ready.id){favoritesPreparedId=ready.id;ui("favorites-confirm").checked=false;}
      const summary=ready.summary;
      ui("favorites-file-name").textContent=selectedFavoritesFile()?.name||"上次已校验的收藏数文件";
      for(const [id,key] of [["favorites-total","total"],["favorites-added","added"],["favorites-updated","updated"],["favorites-kept","kept"]])ui(id).textContent=number(summary[key]);
      const failures=summary.failures||{};
      for(const [id,key] of [["favorites-failed-total","total"],["favorites-failed-added","added"],["favorites-failed-updated","updated"],["favorites-failed-kept","kept"]])ui(id).textContent=number(failures[key]);
      ui("favorites-preview-detail").textContent=`采集者：我的记录 ${number(summary.own_records)} 条，他人的记录 ${number(summary.other_records)} 条，未知采集者 ${number(summary.unknown_records)} 条。保留现有：${number(summary.kept_older_or_equal_time)} 条记录采集时间相同或更旧。失败记录跳过：${number(failures.kept_newer_success)} 条已有同时或较新的成功结果，${number(failures.kept_newer_or_equal_failure)} 条已有同时或较新的失败记录。${summary.missing_catalog?`其中 ${number(summary.missing_catalog)} 个作品在当前目录暂缺，成功和失败记录仍按作品 ID 保存，可在「已记录」查看；以后更新目录会自动匹配标题和标签。`:""} 正式合并会按当时数据重新判断，以最终结果为准。`;
    }
    const task=favoritesTask();
    if(favoritesLocalMessage)renderFavoritesFeedback(favoritesLocalMessage);
    else if(task){
      const running=task.busy,failed=task.phase==="failed"||task.phase==="interrupted",success=task.phase==="completed",merge=task.kind==="favorites-import";
      const title=running?(merge?"正在合并记录":"正在检查记录文件"):task.phase==="interrupted"?"上次操作已中断":failed?(merge?"合并失败":"文件检查失败"):success?(merge?"合并成功":"文件检查成功，等待确认合并"):"操作状态待确认";
      renderFavoritesFeedback({text:task.message,status:running?"running":failed?"error":success?"success":"warning",title});
    }else renderFavoritesFeedback({text:"导出不会访问源站。合并前自动轻量备份，并暂停当前采集；进度和阅读标记保留。",title:"等待操作"});
  }
  function renderTranslations(){
    const translations=state.translations||{},local=translations.local||{},latest=translations.latest;
    const labels={unchecked:"尚未检查更新",not_installed:"尚未安装中文词库",up_to_date:"已是官方最新版本",update_available:"发现新版词库",unknown:"需要核对词库版本"};
    const task=state.kind?.startsWith("translations-")?state:[...(state.recent_tasks||[])].reverse().find(item=>item.kind?.startsWith("translations-"));
    const running=task?.busy,failed=task?.phase==="failed"||task?.phase==="interrupted";
    ui("translation-state").textContent=running?(task.kind==="translations-check"?"正在检查官方版本…":"正在更新中文词库…"):failed?(task.phase==="interrupted"?"上次词库操作被中断":task.kind==="translations-check"?"检查更新失败":"词库更新失败"):labels[translations.state]||labels.unchecked;
    ui("translation-state").className=`translation-badge ${failed?"failed":running?"working":translations.state||"unchecked"}`;
    ui("translation-local-version").textContent=local.available?(local.release_tag||local.revision?.slice(0,8)||"版本未记录"):"未安装";
    ui("translation-entry-count").textContent=local.available?number(local.entry_count):"—";
    const formatted=value=>{if(!value)return "—";const when=new Date(value);return Number.isNaN(when.getTime())?value:when.toLocaleString("zh-CN",{timeZone:"Asia/Hong_Kong"});};
    ui("translation-local-date").textContent=formatted(local.updated_at||local.downloaded_at);
    ui("translation-latest-version").textContent=latest?.tag||"尚未检查";
    ui("translation-checked-at").textContent=translations.checked_at?formatted(translations.checked_at):"尚未检查";
    ui("translation-feedback").textContent=task?.message||(local.error||"点击「检查更新」查询官方版本；检查本身不会安装词库。");
    ui("translation-feedback").classList.toggle("error",Boolean(failed||local.error));
  }
  function renderOnlineCatalog(){
    ui("catalog-online").hidden=!state.online_catalog;
    if(!state.online_catalog)return;
    ui("catalog-download-title").textContent="从已上传的压缩包导入";
    const settings=state.settings||{};
    ui("catalog-auto").checked=!!settings.catalog_auto;
    ui("catalog-backup").checked=!!settings.catalog_backup;
    const due=settings.catalog_due;
    const schedule=!settings.catalog_auto?"自动更新已关闭":due*1000<=Date.now()?"等待执行本次自动检查":"下次检查 "+shareTime(due);
    ui("catalog-schedule").textContent=schedule+"。新包校验通过后替换旧压缩包。切换目录会暂停采集，需手动继续。";
    const task=onlinePending?null:state.kind==="catalog-online"?state:[...(state.catalog_tasks||[])].reverse().find(t=>t.kind==="catalog-online");
    if(onlineUnknownId!==null&&task&&task.id!==onlineUnknownId){onlineError="";onlineUnknownId=null;}
    const total=task?.download_size||0,bytes=task?.downloaded||0;
    const done=task?.phase==="completed",same=!!task?.result?.same_archive;
    const download=ui("catalog-download-progress"),apply=ui("catalog-update-progress");
    download.max=total||1;
    download.value=bytes;
    if(onlinePending||task?.busy&&!total)download.removeAttribute("value");
    const format=n=>n<1024**2?number(n)+" B":size(n);
    ui("catalog-bytes").textContent=task?.reused?"已复用本地文件":total?format(bytes)+" / "+format(total)+" · "+Math.floor(bytes*100/total)+"%":onlinePending||task?.busy?"检查中":"未下载";
    const step=task?.update_step||0;
    apply.value=done&&!same?8:Math.max(0,step-1);
    ui("catalog-steps").textContent=same?"无需更新":done?"已完成":step?"第 "+step+" / 8 步":task&&!task.busy?"未更新":"等待更新";
    const result=ui("catalog-online-result");
    result.textContent=onlinePending?"正在提交在线更新请求…":task?
      (task.automatic?"自动":"手动")+" · "+shareTime(task.started_at)+" · "+task.message:
      "来源为 GitHub 上的 URenko/e-hentai-db nightly。";
    result.classList.toggle("error",["failed","interrupted"].includes(task?.phase));
    const error=ui("catalog-online-error");
    error.textContent=onlineError||state.catalog_schedule_error||catalogConnectionError;
    error.hidden=!error.textContent;
  }
  function renderCatalog(){
    if(!state)return;
    renderOnlineCatalog();
    const counts=state.backup_summary||{total:(state.backups||[]).length};
    const countText=`当前目录共有 ${number(counts.total)} 份成功备份${counts.full!==undefined?`（完整 ${number(counts.full)} 份，轻量 ${number(counts.data)} 份）`:""}。列表显示最近 10 份，未完成的备份不计入。`;
    ui("backup-count").textContent=countText;ui("catalog-backup-count").textContent=countText;
    ui("catalog-backup-path").textContent=state.backup_directory||"—";
    const info=state.catalog_info||{};
    ui("catalog-current").textContent=info.gallery_count!==undefined?`当前已生效目录：${number(info.gallery_count)} 条作品，${number(info.tag_count)} 个标签，最新作品发布日期 ${date(info.latest_posted)}。`:"";
    const tasks=state.catalog_tasks||state.recent_tasks||[];
    const task=catalogRequest||(["prepare","apply"].includes(state.kind)?state:[...tasks].reverse().find(item=>["prepare","apply"].includes(item.kind)));
    const running=Boolean(task?.busy),failed=Boolean(catalogLocalError||task?.phase==="failed"||task?.phase==="interrupted");
    const label=catalogLocalError?"操作未提交":running?(task.kind==="prepare"?"正在检查并准备新版目录":"正在应用作品目录更新"):task?.phase==="interrupted"?"上次目录操作被中断":failed?"目录操作未完成":task?.kind==="apply"?"作品目录更新完成":task?.result?.same_archive?"当前压缩包已应用":state.prepared?"新版已准备好，等待确认应用":"检查与应用是两个步骤";
    ui("catalog-phase").textContent=label;
    ui("catalog-feedback").classList.toggle("running",running);ui("catalog-feedback").classList.toggle("error",failed);
    ui("catalog-feedback").setAttribute("aria-busy",String(running));ui("catalog-progress").hidden=!running;
    ui("catalog-message").textContent=catalogLocalError||task?.message||"检查只准备新版目录；确认应用后才会切换。";
    if(running&&task.started_at){
      const seconds=Math.max(0,Math.floor((Date.now()-new Date(task.started_at).getTime())/1000));
      ui("catalog-elapsed").textContent=`已用时 ${Math.floor(seconds/60)} 分 ${seconds%60} 秒`;
    }else ui("catalog-elapsed").textContent=task?.updated_at?new Date(task.updated_at).toLocaleString("zh-CN",{timeZone:"Asia/Hong_Kong"}):"";
    ui("catalog-connection-error").hidden=!catalogConnectionError;ui("catalog-connection-error").textContent=catalogConnectionError;
    const backup=task?.backup||task?.result?.backup;
    ui("catalog-task-backup").hidden=task?.kind!=="apply";
    ui("catalog-task-backup").textContent=backup?`本次旧版完整备份已保存：${backup.path}`:task?.create_backup===false?"本次选择不备份，不会生成新的备份文件夹。":running?"本次旧版完整备份尚未完成，以完成后的路径提示为准。":"本次未生成成功备份。";
    const last=[...tasks].reverse().find(item=>item.kind==="apply"||item.kind==="catalog-online"&&item.result?.new);
    ui("catalog-last-result").hidden=!last;
    if(last){
      const saved=last.backup||last.result?.backup,success=last.phase==="completed";
      ui("catalog-last-result").classList.toggle("error",!success);
      ui("catalog-last-title").textContent=`最近一次应用${success?"已完成":"未完成"} · ${new Date(last.updated_at).toLocaleString("zh-CN",{timeZone:"Asia/Hong_Kong"})}`;
      ui("catalog-last-message").textContent=success?`已生效：${number(last.result.new.gallery_count)} 条作品，${number(last.result.new.tag_count)} 个标签，最新作品发布日期 ${date(last.result.new.latest_posted)}。`:last.message;
      ui("catalog-last-backup").textContent=saved?`旧版完整备份保存于：${saved.path}`:last.create_backup===false?"该次应用未创建备份。":"该次应用没有成功完成备份。";
      ui("catalog-view").hidden=!success;
    }
  }
  function render(){
    if(!state)return;
    renderIdentity();
    renderTranslations();
    renderFavorites();
    renderCatalog();
    ui("backup-path").textContent=state.backup_directory;
    if(!directoryLoaded){ui("backup-directory").value=state.backup_directory;directoryLoaded=true;}
    ui("archive-path").textContent=state.archive_path;
    ui("archive-state").textContent=state.archive_exists?"已发现本地压缩包，准备时会校验文件完整性。":"尚未发现 e-hentai.db.zstd，请先下载并放入项目文件夹。";
    ui("backup-catalog-size").textContent=`（约 ${size(state.catalog_size)}）`;
    ui("backup-automatic").checked=Boolean(state.settings.backup_on_completion);
    const covers=state.cover_cache||{};
    if(state.nh_cover_cache){
      const n=state.nh_cover_cache;
      ui("nh-cache-info").textContent="N 站独立缓存 · 已保存 "+number(n.cached)+" 张 · "+size(n.size_bytes)+" · 失败 "+number(n.failed)+" 张";
    }
    ui("cover-cache-count").textContent=number(covers.cached);ui("cover-cache-size").textContent=size(covers.size_bytes);ui("cover-cache-failed").textContent=number(covers.failed);ui("cover-cache-path").textContent=covers.directory||"—";
    const nextKey=JSON.stringify(state.backups);
    if(backupsKey!==nextKey){
      backupsKey=nextKey;
      const rows=(state.backups||[]).map(backup=>{
        const row=element("div","backup-row");
        const title=element("strong","",backup.include_catalog?"完整备份":"收藏资料与词库备份");
        const detail=element("span","",`${new Date(backup.created_at).toLocaleString("zh-CN",{timeZone:"Asia/Hong_Kong"})} · ${size(backup.size_bytes)} · ${backup.reason}`);
        const path=element("code","",backup.path);
        const button=element("button","button secondary","导入这份");button.type="button";
        button.onclick=()=>{ui("restore-directory").value=backup.path;ui("restore-full").checked=false;invalidateRestore();window.catalogWorkspace?.reveal("restore-section",{updateURL:true});ui("restore-section").scrollIntoView({block:"start",behavior:"smooth"});ui("restore-directory").focus({preventScroll:true});};
        row.append(title,detail,path,button);return row;
      });
      ui("backup-list").replaceChildren(...(rows.length?rows:[element("p","backup-empty","这个位置还没有备份，点击「立即备份」保存第一份。") ]));
    }
    const candidate=state.prepared;
    ui("prepared-import").hidden=!candidate;
    if(candidate){
      if(preparedId!==candidate.id){preparedId=candidate.id;ui("allow-older-import").checked=false;}
      ui("import-old-count").textContent=number(candidate.old.gallery_count);ui("import-new-count").textContent=number(candidate.new.gallery_count);
      ui("import-old-tags").textContent=number(candidate.old.tag_count);ui("import-new-tags").textContent=number(candidate.new.tag_count);
      ui("import-old-date").textContent=date(candidate.old.latest_posted);ui("import-new-date").textContent=date(candidate.new.latest_posted);
      const warnings=[];if(candidate.older)warnings.push("候选目录的最新作品日期比当前目录旧，请核对下载文件。");if(candidate.fewer_records)warnings.push("候选目录的作品记录数较少，请确认这是你要使用的快照。");
      ui("import-warning").textContent=warnings.join(" ");ui("import-warning").hidden=!warnings.length;ui("allow-older-label").hidden=!candidate.older;
    }
    const restore=state.prepared_restore;
    if(restore&&restoreId!==restore.id){
      restoreId=restore.id;ui("restore-directory").value=restore.source;ui("restore-full").checked=restore.include_catalog;ui("restore-confirm").checked=false;
    }
    const matches=restore&&ui("restore-directory").value.trim()===restore.source&&ui("restore-full").checked===restore.include_catalog;
    ui("prepared-restore").hidden=!matches;
    if(restore){
      ui("restore-source").textContent=restore.source;
      ui("restore-favorites").textContent=number(restore.summary.favorites);ui("restore-reading").textContent=number(restore.summary.reading_states);ui("restore-jobs").textContent=number(restore.summary.jobs);
      ui("restore-scope").textContent=restore.include_catalog
        ?"将恢复收藏资料、采集进度、备份内词库和作品目录。"+(restore.summary.nh_total!=null
          ?"同时恢复 N 站目录（"+number(restore.summary.nh_total)+" 部）和任务进度。请先停止 N 站任务和定时采集。"
          :"此备份不含 N 站目录，本机 N 站数据将保留。")
        :"将恢复收藏资料、采集进度和备份内词库。继续使用当前作品目录和 N 站数据。";
    }
    const merged=state.kind==="favorites-import"&&state.phase==="completed";
    message(merged?"收藏数合并已完成":state.message,state.phase==="failed"||state.phase==="interrupted");
    controls();
  }
  ui("cover-repair").onclick=async()=>{
    const button=ui("cover-repair"),note=ui("cover-repair-feedback");
    button.disabled=true;
    note.textContent="正在核对两站封面缓存…";note.classList.remove("error");
    try{
      const r=await fetch("/api/covers/repair",{method:"POST",headers:{"Content-Type":"application/json",
        "X-Catalog-Token":token},body:"{}",signal:AbortSignal.timeout(120000)});
      const result=await r.json();
      if(!r.ok)throw Error(result.error||"整理失败，请检查读写权限。");
      note.textContent="整理完成，清除 E/EX "+number(result.ex)+" 条、N 站 "+number(result.nh)+" 条失效记录。图片文件已保留。";
      await refresh();
    }catch(e){
      note.textContent=e.name==="Error"?e.message:"连接中断，整理结果暂时无法确认，请刷新核对。";note.classList.add("error");
    }finally{button.disabled=false}
  };
  async function refresh(){
    if(polling||busy||window.catalogStopped)return;
    polling=true;
    const revision=actionRevision;
    try{
      const response=await fetch("/api/maintenance",{signal:AbortSignal.timeout(15000)});if(!response.ok)throw new Error("无法读取维护信息，请重启服务后刷新。");
      const updated=await response.json();if(revision!==actionRevision||busy)return;
      state=updated;catalogConnectionError="";favoritesConnectionError="";if(catalogUnconfirmed)catalogLocalError="";catalogUnconfirmed=false;
      if(favoritesRequest?.awaiting){
        const request=favoritesRequest,task=[state,...(state.recent_tasks||[])].find(item=>item.kind===request.kind&&!request.knownIds.has(item.id));
        favoritesRequest=null;
        if(task){
          favoritesLocalMessage=null;
          if(request.kind==="favorites-prepare"){favoritesTaskId=task.id;favoritesFileKey=request.fileKey;}
        }else{
          favoritesTaskId="";favoritesFileKey="";ui("favorites-confirm").checked=false;
          favoritesMessage("已恢复连接，但尚未确认本次操作结果。请先核对记录，并重新检查文件后再合并。","warning","结果待核对");
        }
      }
      render();
      ui("connection").replaceChildren(element("i",""),document.createTextNode(state.busy?" 维护任务进行中":" 本地服务已连接"));
    }catch(error){if(revision!==actionRevision||busy)return;catalogConnectionError="暂时无法读取最新进度，将自动重试。操作可能仍在后台运行，请勿重复应用；重新连接后会显示最终结果。";if(favoritesTask()?.busy||favoritesRequest?.awaiting){favoritesConnectionError="暂时无法读取最新结果，将自动重试。操作可能仍在后台运行，请勿重复合并；重新连接后会显示最终结果。";renderFavorites();}renderCatalog();message(error.message==="Failed to fetch"?"无法连接本地服务，请先双击「启动搜索.cmd」再刷新。":error.message,true);ui("connection").textContent="本地服务未连接";}
    finally{polling=false;}
  }
  async function action(name,payload={}){
    if(busy)return false;
    actionRevision++;
    const rating=name==="rating-build"||name==="rating-cancel";
    if(rating){ratingIssue=false;ratingLocal=name==="rating-build"?"正在提交补建任务…":"正在请求取消…"}
    const catalogAction=["prepare","apply"].includes(name);
    const onlineAction=name==="catalog-online",catalogSettings=name==="catalog-settings";
    const settingFeedback=ui("catalog-setting-result");
    if(onlineAction){onlinePending=true;onlineError="";onlineUnknownId=null;renderOnlineCatalog();}
    if(catalogSettings){settingFeedback.hidden=false;settingFeedback.classList.remove("error");settingFeedback.textContent="正在保存目录设置…";}
    const favoritesAction=name.startsWith("favorites-"),prepareFavorites=name==="favorites-prepare";
    if(favoritesAction){
      favoritesRequest={kind:name,fileKey:prepareFavorites?fileKey(payload):"",knownIds:new Set([state?.id,...(state?.recent_tasks||[]).map(task=>task.id)])};favoritesConnectionError="";
      favoritesMessage(prepareFavorites?"正在上传并检查收藏数与失败记录文件…":"正在提交合并请求，随后会暂停采集、备份并合并记录…","running",prepareFavorites?"正在检查记录文件":"正在合并记录");
    }
    if(catalogAction){catalogLocalError="";catalogConnectionError="";catalogRequest={kind:name,busy:true,create_backup:payload.create_backup!==false,started_at:new Date().toISOString(),message:name==="prepare"?"正在提交检查请求，完成后仍需确认应用。":payload.create_backup===false?"正在提交直接应用请求，本次不创建备份…":"正在提交应用请求，先完整备份旧版再切换…"};renderCatalog();}
    busy=true;controls();message(name==="stop"?"正在暂停采集并等待当前请求结束，请稍候…":"正在提交维护操作…");
    try{
      const timeout=prepareFavorites?15000+Math.ceil(payload.size/1024**2)*5000:15000;
      const response=await fetch(`/api/maintenance/${name}`,{method:"POST",headers:{"Content-Type":prepareFavorites?"application/octet-stream":"application/json","X-Catalog-Token":token},body:prepareFavorites?payload:JSON.stringify(payload),...(catalogAction||favoritesAction||catalogSettings||onlineAction?{signal:AbortSignal.timeout(timeout)}:{})});
      const result=await response.json();if(!response.ok){const error=new Error(result.error||"操作失败");error.rejected=true;throw error;}
      if(rating)ratingLocal="";
      if(favoritesAction){if(prepareFavorites){favoritesTaskId=result.requested_id;favoritesFileKey=fileKey(payload);}favoritesLocalMessage=null;favoritesRequest=null;}
      if(name==="stop"){
        window.catalogStopped=true;ui("connection").textContent="本地服务正在退出";
        message(window.catalogDesktop?"服务已停止，采集进度已保存。请关闭窗口，重新打开应用即可继续使用。":"服务已停止，采集进度已保存。再次使用时，请双击「启动搜索.cmd」，然后刷新本页。");
        document.querySelectorAll("button,input,select").forEach(control=>control.disabled=true);ui("maintenance-stop-confirm").hidden=true;
      }else{
        if(catalogSettings)settingFeedback.textContent="目录更新设置已保存。";
        onlinePending=false;
        catalogRequest=null;state={...result,cover_cache:result.cover_cache||state?.cover_cache};render();
        if(name==="settings"){
          ui("backup-directory").value=state.backup_directory;
          message("备份设置已保存。当前备份位置："+state.backup_directory);
        }
      }
      return true;
    }catch(error){
      if(rating){
        ratingIssue=true;
        ratingLocal=error.rejected?error.message:"暂时无法确认操作结果，请核对后台进度或重新检查索引。";
      }
      if(catalogSettings){
        settingFeedback.textContent=error.rejected?error.message:"暂时无法确认设置是否保存，正在重新读取。";
        settingFeedback.classList.add("error");renderOnlineCatalog();
      }
      if(onlineAction){
        onlinePending=false;
        onlineError=error.rejected?error.message:"暂时无法确认在线更新是否启动，请先核对后台进度。";
        if(!error.rejected)onlineUnknownId=[...(state.catalog_tasks||[])].reverse().find(t=>t.kind==="catalog-online")?.id||"";
        renderOnlineCatalog();
      }
      if(favoritesAction){
        if(error.rejected){favoritesRequest=null;favoritesMessage(error.message,"error",prepareFavorites?"文件检查失败":"合并失败");}
        else{favoritesRequest.awaiting=true;favoritesMessage("未能确认请求结果，操作可能仍在后台运行。正在重新读取状态，请勿重复合并。","warning","结果待确认");}
      }
      if(catalogAction){catalogRequest=null;catalogUnconfirmed=!error.rejected;catalogLocalError=catalogUnconfirmed?"未能确认请求结果，将自动读取后台状态。请勿重复应用。":error.message;renderCatalog();}
      message(error.message==="Failed to fetch"?"无法连接本地服务，请先双击启动搜索。":error.message,true);return false;
    }
    finally{busy=false;catalogRequest=null;if(!window.catalogStopped)controls();}
  }
  function invalidateRestore(){ui("restore-confirm").checked=false;ui("prepared-restore").hidden=true;controls();}
  async function chooseDirectory(purpose){
    if(busy)return;
    const input=ui(purpose==="backup"?"backup-directory":"restore-directory");
    busy=true;controls();message("请在打开的文件夹选择窗口中完成选择…");
    try{
      const response=await fetch("/api/maintenance/pick-directory",{method:"POST",headers:{"Content-Type":"application/json","X-Catalog-Token":token},body:JSON.stringify({purpose,initial:input.value.trim()})});
      const result=await response.json();if(!response.ok)throw new Error(result.error||"无法选择文件夹");
      if(result.path){input.value=result.path.replaceAll("/","\\");if(purpose==="restore")invalidateRestore();message(purpose==="backup"?"已选择文件夹。点击「保存位置」或「立即备份」使用这个位置。":"已选择备份文件夹，点击「检查备份」继续。");}
      else message("已取消文件夹选择。");
    }catch(error){message(error.message,true);}
    finally{busy=false;controls();}
  }
  ui("backup-browse").onclick=()=>chooseDirectory("backup");
  ui("restore-browse").onclick=()=>chooseDirectory("restore");
  ui("backup-save-directory").onclick=()=>action("settings",{backup_directory:ui("backup-directory").value.trim()});
  ui("backup-default-directory").onclick=()=>action("settings",{backup_directory:""});
  ui("maintenance-backup").onclick=async()=>{
    if(ui("backup-directory").value.trim()!==state?.backup_directory&&!await action("settings",{backup_directory:ui("backup-directory").value.trim()}))return;
    action("backup",{include_catalog:ui("backup-full").checked});
  };
  ui("backup-automatic").onchange=()=>action("settings",{backup_on_completion:ui("backup-automatic").checked});
  ui("restore-directory").oninput=invalidateRestore;ui("restore-full").onchange=invalidateRestore;ui("restore-confirm").onchange=controls;
  ui("maintenance-check-restore").onclick=()=>{ui("restore-confirm").checked=false;action("prepare-restore",{path:ui("restore-directory").value.trim(),include_catalog:ui("restore-full").checked});};
  ui("maintenance-restore").onclick=()=>{if(state?.prepared_restore&&ui("restore-confirm").checked)action("restore",{prepared_id:state.prepared_restore.id});};
  ui("maintenance-prepare").onclick=()=>action("prepare",{sha256:ui("archive-sha256").value.trim()});
  ui("catalog-run").onclick=()=>action("catalog-online");
  ui("catalog-auto").onchange=()=>action("catalog-settings",{catalog_auto:ui("catalog-auto").checked});
  ui("catalog-backup").onchange=()=>action("catalog-settings",{catalog_backup:ui("catalog-backup").checked});
  ui("translation-check").onclick=()=>action("translations-check");
  ui("translation-update").onclick=()=>action("translations-update");
  ui("favorites-file").onchange=()=>{
    favoritesTaskId="";favoritesFileKey="";ui("favorites-confirm").checked=false;ui("favorites-preview").hidden=true;
    favoritesMessage(selectedFavoritesFile()?"已选择文件，点击「检查收藏数文件」预览合并结果。":"请选择本程序导出的收藏数文件。");controls();
  };
  ui("favorites-confirm").onchange=controls;
  async function downloadAttachment(path,fallback){
    return window.catalogSaveAttachment(path,fallback,token);
  }
  ui("collector-identity-generate").onclick=async()=>{if(await action("collector-identity-create",{collector_name:ui("collector-name").value.trim()})){identityEditing=false;controls();identityMessage("昵称已保存，采集者 ID 保持不变。停止服务后重新打开仍会保留。");}};
  ui("collector-name-edit").onclick=()=>{identityEditing=true;controls();ui("collector-name").focus();};
  ui("collector-name-cancel").onclick=()=>{identityEditing=false;ui("collector-name").value=state?.collector_identity?.collector_name||"";controls();};
  ui("collector-name-save").onclick=async()=>{if(await action("collector-name",{collector_name:ui("collector-name").value.trim()})){identityEditing=false;controls();identityMessage("昵称已修改，采集者 ID 保持不变。");}};
  ui("collector-identity-export").onclick=async()=>{
    if(busy)return;busy=true;controls();
    try{const result=await downloadAttachment("/api/maintenance/collector-identity-export","collector-identity.ehcollector.json");identityMessage(result.cancelled?"已取消导出。":"采集身份已导出。"+window.catalogExportLocation()+"换电脑时使用这个文件迁移自己的 ID。");}
    catch(error){identityMessage(error.message,true);}finally{busy=false;controls();}
  };
  ui("collector-identity-file").onchange=()=>{invalidateIdentity();identityMessage("点击「检查采集身份」核对 ID 和昵称，再确认迁移。");};
  ui("collector-identity-confirm").onchange=controls;
  ui("collector-identity-check").onclick=async()=>{
    const file=ui("collector-identity-file").files[0];if(busy||!file)return;
    if(file.size===0||file.size>16*1024){identityMessage("请选择非空且不超过 16 KiB 的采集身份文件。",true);return;}
    busy=true;invalidateIdentity();identityMessage("正在检查采集身份…");
    try{
      const encoded=btoa(String.fromCharCode(...new Uint8Array(await file.arrayBuffer())));
      const response=await fetch("/api/maintenance/collector-identity-check",{method:"POST",headers:{"Content-Type":"application/json","X-Catalog-Token":token},body:JSON.stringify({file:encoded})});
      const result=await response.json();if(!response.ok)throw new Error(result.error||"采集身份检查失败");
      identityChecked={...result,file:encoded,key:fileKey(file)};renderIdentity();identityMessage("身份已校验，请核对上方 ID 和昵称，确认后迁移。");
    }catch(error){identityMessage(error.message,true);}finally{busy=false;controls();}
  };
  ui("collector-identity-import").onclick=()=>{if(identityMatches()&&ui("collector-identity-confirm").checked){identityLocalMessage=null;action("collector-identity-import",{file:identityChecked.file,expected_id:identityChecked.current_id});}};
  ui("favorites-export").onclick=async()=>{
    if(busy)return;busy=true;clearShareInfo();controls();favoritesMessage("正在生成收藏数与失败记录文件…","running","正在导出记录");
    try{
      const result=await downloadAttachment("/api/maintenance/favorites-export","favorites.ehfavorites.json");
      if(result.cancelled)favoritesMessage("已取消导出，本次未生成分享信息。","info","导出已取消");
      else{
        const archive=result.filename?.toLowerCase().endsWith(".zip");
        const ready=renderShareInfo(result.share_info,archive);
        favoritesMessage(`已导出 ${number(result.record_count)} 条成功收藏数和 ${number(result.share_info?.failure_count)} 条失败记录。${window.catalogExportLocation()}${archive?"此 ZIP 可在新版直接检查并合并。":""}文件保留原始抓取与失败时间，成功记录保留原采集者。${ready?"下方已生成分享标题和正文，可复制到 GitHub。":"当前后台未提供分享信息，请重启应用后重新导出。"}`,"success","导出成功");
      }
    }catch(error){favoritesMessage(error.message==="Failed to fetch"?"无法连接本地服务，收藏数未导出。":error.message,"error","导出失败");}
    finally{busy=false;controls();}
  };
  ui("favorites-share-copy-title").onclick=()=>copyShareInfo("favorites-share-title","标题");
  ui("favorites-share-copy-body").onclick=()=>copyShareInfo("favorites-share-body","正文");
  ui("favorites-check").onclick=async()=>{
    const file=selectedFavoritesFile();if(busy||!file)return;
    if(file.size===0||file.size>128*1024**2){favoritesMessage("请选择非空且不超过 128 MiB 的收藏数文件。","error","文件检查失败");return;}
    ui("favorites-confirm").checked=false;favoritesTaskId="";favoritesFileKey="";ui("favorites-preview").hidden=true;
    await action("favorites-prepare",file);
  };
  ui("favorites-import").onclick=()=>{if(favoritesMatches()&&ui("favorites-confirm").checked){favoritesLocalMessage=null;action("favorites-import",{prepared_id:state.prepared_favorites.id});}};
  ui("allow-older-import").onchange=controls;
  ui("maintenance-apply").onclick=()=>{if(state?.prepared)action("apply",{prepared_id:state.prepared.id,allow_older:ui("allow-older-import").checked});};
  ui("maintenance-apply-no-backup").onclick=()=>{
    if(!state?.prepared||ui("maintenance-apply-no-backup").disabled)return;
    if(!confirm("本次不创建旧版备份。更新成功后，无法使用本次操作恢复旧版目录；切换失败仍会尝试回退。收藏数、阅读状态和任务进度会保留。确定直接应用更新吗？"))return;
    action("apply",{prepared_id:state.prepared.id,allow_older:ui("allow-older-import").checked,create_backup:false});
  };
  function showStop(){ui("maintenance-stop-confirm").hidden=false;ui("maintenance-stop-confirm").scrollIntoView({block:"nearest",behavior:"smooth"});}
  ui("maintenance-stop-request").onclick=showStop;
  ui("maintenance-stop-cancel").onclick=()=>ui("maintenance-stop-confirm").hidden=true;
  ui("maintenance-stop").onclick=()=>action("stop");
  if(location.hash==="#stop")showStop();
  controls();
  (async()=>{try{const response=await fetch("/api/status");if(!response.ok)throw new Error();const data=await response.json();token=data.action_token||"";window.nhLinks.setupMaintenance(data.nh_catalog,token);await refresh();}catch(error){message("维护工具未连接，请重启服务后刷新。",true);}})();
  setInterval(refresh,3000);
  setInterval(()=>{if(state?.kind==="rating-build"&&state.busy)renderRating(true)},1000);
  setInterval(()=>{if(catalogRequest||state?.busy&&["prepare","apply"].includes(state.kind))renderCatalog();},1000);
})();
