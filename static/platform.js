"use strict";
(() => {
  const desktop = () => Boolean(window.pywebview?.api?.save_attachment);
  window.catalogSaveAttachment = async (endpoint, filename, token) => {
    if (desktop()) {
      const result = await window.pywebview.api.save_attachment(endpoint);
      if (result.error) throw new Error(result.error);
      return result;
    }
    const response = await fetch(endpoint, {method: "POST", headers: {"Content-Type": "application/json", "X-Catalog-Token": token}, body: "{}"});
    if (!response.ok) {
      const result = await response.json();
      throw new Error(result.error || "文件导出失败。");
    }
    const blob = await response.blob(), url = URL.createObjectURL(blob), link = document.createElement("a");
    link.href = url;
    const downloadName = response.headers.get("Content-Disposition")?.match(/filename="([^"]+)"/)?.[1] || filename;
    link.download = downloadName;
    document.body.append(link);link.click();link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    return {cancelled: false, filename: downloadName, record_count: response.headers.get("X-Favorite-Record-Count"), share_info: JSON.parse(response.headers.get("X-Favorite-Share-Info") || "null")};
  };
  window.catalogExportLocation = () => desktop() ? "文件已保存到你选择的位置。" : "请在浏览器下载列表查看。";
  window.addEventListener("pywebviewready", () => {
    window.catalogDesktop = true;
    const confirmation = document.querySelector("#maintenance-stop-confirm p");
    if (confirmation) confirmation.textContent = "当前采集会暂停，已抓取的数据会保留。再次使用时，重新打开应用。登录信息只存在内存中，下次可重新填写或导入加密登录文件。";
    for (const button of document.querySelectorAll("#maintenance-stop-request, #maintenance-stop")) {
      button.textContent = button.id === "maintenance-stop" ? "确认停止服务" : "停止服务";
    }
    initializeClientUpdates();
  });

  async function initializeClientUpdates() {
    const api=window.pywebview.api;
    if(!api.client_info||document.getElementById("client-update-dialog"))return;
    const make=(tag,className,text)=>{const element=document.createElement(tag);element.className=className||"";if(text!==undefined)element.textContent=text;return element;};
    const renderNotes=text=>window.catalogReleaseNotes.render(notes,text);
    const controls=make("div","client-update-controls"),version=make("span","client-version"),check=make("button","button secondary","检查客户端更新"),update=make("button","button secondary","更新客户端");
    const cancelStartup=make("button","button secondary","取消自动检查");
    cancelStartup.id="client-cancel-startup";cancelStartup.hidden=true;
    check.id="client-check-update";check.disabled=true;update.id="client-download-update";update.disabled=true;
    controls.append(version,check,cancelStartup,update);(document.querySelector(".topbar-actions")||document.querySelector("main")).append(controls);
    const dialog=make("dialog","client-update-dialog");dialog.id="client-update-dialog";
    const header=make("div","client-update-header"),icon=make("span","client-update-icon","✓"),heading=make("div","client-update-heading"),eyebrow=make("p","client-update-eyebrow","客户端更新");
    const title=make("h2"),body=make("div","client-update-body"),notes=make("div","client-release-notes"),message=make("p","client-update-message"),progress=make("progress"),actions=make("div","client-update-actions"),close=make("button","button secondary","关闭"),install=make("button","button primary","下载并更新");
    const manual=make("a","button secondary","打开发布页手动下载");manual.id="client-manual-download";manual.target="_blank";manual.rel="noopener noreferrer";manual.hidden=true;
    const retry=make("button","button secondary","重新检查");retry.id="client-retry-check";retry.hidden=true;
    const transfer=make("p","client-update-transfer");transfer.id="client-update-transfer";transfer.hidden=true;
    function showTransfer(state){
      const parts=[];
      if(state?.connection)parts.push(state.connection);
      if(state?.total){
        const mib=bytes=>(bytes/1048576).toFixed(2);
        parts.push(`已下载 ${mib(state.downloaded)} / ${mib(state.total)} MiB`);
      }
      transfer.textContent=parts.join(" · ");
      transfer.hidden=!parts.length;
    }
    title.id="client-update-title";message.id="client-update-message";dialog.setAttribute("aria-labelledby",title.id);dialog.setAttribute("aria-describedby",message.id);icon.setAttribute("aria-hidden","true");
    message.setAttribute("role","status");
    progress.max=100;progress.hidden=true;install.hidden=true;install.id="client-install-update";close.id="client-notes-read";
    heading.append(eyebrow,title);header.append(icon,heading);body.append(notes,message,transfer,manual,progress);actions.append(retry,close,install);dialog.append(header,body,actions);document.body.append(dialog);
    let info=null,release=null,currentNotes=false,active=null,phase="idle",poll=null,startupPending=false,startupTimer=null,startupPolling=false,navigating=false;
    const guideLocation=()=>location.pathname==="/maintenance"&&new URLSearchParams(location.search).get("upload-guide")==="1";
    const guideVisible=()=>{const card=document.getElementById("cloud-upload-guide");return card&&!card.hidden;};
    function visitGuide(url){
      if(url!=="/maintenance?upload-guide=1#cloud-sync-section"||guideLocation())return false;
      navigating=true;dialog.close();location.assign(url);return true;
    }
    const show=()=>{if(!dialog.open)dialog.showModal();};
    const offerManualDownload=()=>{const url=release?.release_url||info?.releases_url;manual.hidden=!url;if(url)manual.href=url;};
    const result=async promise=>{const value=await promise;if(value.error)throw new Error(value.error);return value;};
    function buttons(){
      check.disabled=!!active||startupPending||phase==="ready";
      cancelStartup.hidden=!startupPending||!!active;
      update.hidden=!cancelStartup.hidden;
      retry.disabled=!!active;
      update.disabled=!!active||!release?.available||!info?.can_install;
      install.hidden=!!active||!release?.available||!info?.can_install||currentNotes;
      update.textContent=phase==="ready"?"安装客户端更新":"更新客户端";
      install.textContent=phase==="ready"?"安装并重新打开":"下载并更新";
      close.disabled=!!active?.cancelling||active?.kind==="installing";
      if(active)close.textContent=active.cancelling?"正在取消…":active.kind==="checking"?"取消检查":active.kind==="installing"?"正在安装…":"取消更新";
      close.classList.toggle("primary",currentNotes);close.classList.toggle("secondary",!currentNotes);
    }
    async function pollStartupCheck(){
      if(!api.startup_client_update_status||startupPolling)return;
      startupPolling=true;clearTimeout(startupTimer);
      try{
        const state=await result(api.startup_client_update_status());startupPending=state.phase==="checking";buttons();
        if(startupPending){check.title="正在自动检查客户端更新…";startupTimer=setTimeout(pollStartupCheck,750);return;}
        if(state.phase==="failed"){check.title="启动检查未完成，可点击此按钮重试。";return;}
        check.title="手动检查客户端更新";
        if(active||phase!=="idle")return;
        if(state.release?.available&&!release){release=state.release;buttons();}
        if(state.phase==="completed"&&state.release?.available&&!currentNotes&&!dialog.open&&!navigating&&!guideVisible()){
          const notification=await result(api.take_startup_update_prompt());
          if(notification.prompt&&!active&&!dialog.open&&phase==="idle"){release=notification.release;message.classList.remove("error");showRelease();}
        }
      }catch(error){startupPending=false;check.title="启动检查未完成，可点击此按钮重试。";buttons();}
      finally{startupPolling=false;}
    }
    dialog.addEventListener("cancel",event=>{
      if(currentNotes||active)event.preventDefault();
      if(active)cancelUpdate();
    });
    dialog.addEventListener("close",()=>{currentNotes=false;if(!navigating)pollStartupCheck();});
    addEventListener("catalog-upload-guide-done",pollStartupCheck);
    function showRelease(){manual.hidden=true;retry.hidden=true;currentNotes=false;message.classList.remove("error");icon.textContent=release.available?"↑":"✓";close.textContent=release.available?"稍后更新":"关闭";title.textContent=release.available?`发现新版 v${release.latest_version}`:`当前版本 v${info.version}`;renderNotes(release.notes);message.textContent=release.available?(info.can_install?"是否现在更新？更新将保留本地资料；安装时安全退出，并自动重新打开客户端。":"当前正在运行源码，请用 GitHub Desktop 更新源码或从 Releases 下载完整客户端。"):"当前客户端已是最新发布版本，或比最新发布版本更新。";if(release.history_message)message.textContent+=" "+release.history_message;if(release.check_message)message.textContent+=" "+release.check_message;showTransfer(phase==="ready"?null:release);show();buttons();}
    function fail(error){message.textContent=error.message||String(error);message.classList.add("error");offerManualDownload();show();}
    close.onclick=async()=>{
      if(active){cancelUpdate();return;}
      if(currentNotes){try{const value=await result(api.acknowledge_client_notes());info.show_notes=false;window.dispatchEvent(new Event("catalog-client-notes-read"));if(visitGuide(value.upload_guide_url))return;}catch(error){fail(error);return;}}
      dialog.close();
    };
    // Each action owns its poll. Ignore replies from a previous poll after cancel or retry.
    function track(kind,started,cancelling=false,queryOnly=false){
      clearTimeout(poll);
      const task={kind,started,cancelling};
      active=task;
      showTransfer(null);
      manual.hidden=retry.hidden=true;currentNotes=false;renderNotes("");
      icon.textContent="↻";message.classList.remove("error");
      title.textContent=cancelling?"正在取消":kind==="checking"?"正在检查客户端更新":kind==="installing"?"正在安装更新":"正在下载客户端更新";
      message.textContent=cancelling?"正在停止本次操作…":kind==="checking"?"正在连接 GitHub Releases…":kind==="installing"?"正在保存采集进度、退出并安装更新，请稍候…":"正在连接下载服务器…";
      progress.hidden=false;progress.removeAttribute("value");buttons();show();
      async function refresh(request,query=false){
        let state;
        try{
          state=await result(request);
        }catch(error){
          if(active!==task)return;
          if(query||cancelling){
            active=null;progress.hidden=true;close.textContent="关闭";icon.textContent="!";
            title.textContent="暂时无法确认更新状态";
            showTransfer(null);
            message.textContent="未能确认操作结果，请重新获取状态或关闭客户端。"+error.message;
            message.classList.add("error");retry.hidden=false;retry.textContent="重新获取状态";
            retry.onclick=()=>track(kind,api.client_update_status(),false,true);
            buttons();return;
          }
          state={phase:"error",message:error.message};
        }
        if(active!==task)return;
        if(state.message)message.textContent=state.message;
        showTransfer(state);
        if(state.phase==="cancelling"){task.cancelling=true;buttons();}
        if(state.phase==="downloading"){
          if(state.percent>0)progress.value=state.percent;
          else progress.removeAttribute("value");
        }
        if(["checking","downloading","cancelling","installing"].includes(state.phase)||state.installing){
          poll=setTimeout(()=>refresh(api.client_update_status(),true),state.phase==="cancelling"?120:450);
          return;
        }
        active=null;progress.hidden=true;close.textContent="关闭";phase=state.phase;
        if(kind==="checking")startupPending=false;
        if(phase==="checked"){
          release=state.release;showRelease();return;
        }
        if(phase==="ready"){
          icon.textContent="✓";title.textContent="新版已准备好";
        }else if(phase==="cancelled"){
          icon.textContent="×";title.textContent=kind==="checking"?"已取消检查":"已取消更新";
        }else{
          icon.textContent="!";
          title.textContent=kind==="checking"?"暂时无法检查客户端更新":kind==="installing"?"安装未开始":"下载更新失败";
          if(kind==="installing")phase="ready";
          const limited=/rate limit exceeded|HTTP(?: Error)? (?:403|429)/i.test(state.message||"");
          fail(new Error(limited?"GitHub 更新接口已达到当前网络的访问限额。请稍后重新检查，或打开本项目发布页手动下载完整客户端包。":state.message||"未能完成更新，请重试。"));
        }
        if(kind==="checking"){
          retry.hidden=false;retry.textContent="重新检查";retry.onclick=check.onclick;
        }
        buttons();
      }
      refresh(started,queryOnly);
    }
    function cancelUpdate(){
      if(!active||active.cancelling||active.kind==="installing")return;
      // Wait only for the local start acknowledgement, never for the network request.
      track(active.kind,active.started.then(()=>api.cancel_client_update()),true);
    }
    check.onclick=()=>{release=null;track("checking",api.check_client_update());};
    const performUpdate=()=>phase==="ready"?track("installing",api.install_client_update()):track("downloading",api.prepare_client_update());
    install.onclick=performUpdate;update.onclick=()=>{showRelease();if(phase==="ready")message.textContent="新版已校验通过，可以安装并重新打开。";};
    try{
      info=await result(api.client_info());version.textContent=`v${info.version}`;
      if(info.pending_update&&!info.show_notes){
        const pending=info.pending_update;
        release=pending.release;
        if(pending.phase==="ready"){phase="ready";buttons();}
        else track(pending.phase==="installing"?"installing":release?"downloading":"checking",Promise.resolve(pending),pending.phase==="cancelling");
        return;
      }
      startupPending=!!api.start_client_update_check;buttons();
      if(!info.show_notes&&visitGuide(info.upload_guide_url))return;
      if(info.show_notes){currentNotes=true;title.textContent=`已更新到 v${info.version}`;renderNotes(info.notes);message.textContent=info.upload_guide_url?"读完公告后点击下方按钮，自动前往「资料库维护」最上方查看上传新功能。":"点击「已读」后，本版本的说明不再自动弹出。";close.textContent=info.upload_guide_url?"已读，查看上传功能":"已读";buttons();show();}
      if(api.start_client_update_check){
        const startup=api.start_client_update_check();
        cancelStartup.onclick=()=>track("checking",startup.then(()=>api.cancel_client_update()),true);
        try{await result(startup);await pollStartupCheck();}
        catch(error){startupPending=false;check.title="启动检查未完成，可点击此按钮重试。";buttons();}
      }
    }catch(error){title.textContent="客户端更新";fail(error);}
  }
})();
