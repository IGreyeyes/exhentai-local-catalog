"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const path = "/api/server-status";
  const labels = {idle:"未开始",running:"采集中",paused:"已暂停",pausing:"正在暂停",failed:"采集失败",
    completed:"已完成",cancelled:"已结束",awaiting_next:"等待下一轮",completed_with_errors:"有失败项",unknown:"暂无法确认"};
  const num = value => value == null ? "—" : value.toLocaleString("zh-CN");
  const stamp = value => value ? new Date(typeof value === "number" ? value*1000 : value)
    .toLocaleString("zh-CN",{year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false}) : "暂无记录";
  function size(bytes) {
    if (bytes == null) return "未安装";
    const unit = Math.min(4,Math.floor(Math.log(Math.max(1,bytes))/Math.log(1024)));
    return num(Math.round(bytes/1024**unit*100)/100)+" "+["B","KiB","MiB","GiB","TiB"][unit];
  }
  const duration = seconds => seconds == null ? "暂无法估算" : seconds < 60 ? num(Math.ceil(seconds))+" 秒" :
    seconds < 3600 ? num(Math.ceil(seconds/60))+" 分钟" : seconds < 86400 ? num(Math.round(seconds/360)/10)+" 小时" :
    num(Math.round(seconds/8640)/10)+" 天";
  function node(name, text="", cls="", tone="") {
    const n=document.createElement(name);
    n.textContent=text;
    if (cls) n.className=cls;
    if (tone) n.dataset.tone=tone;
    return n;
  }
  function note(id, text="", tone="") {
    if ($(id).textContent!==text) $(id).textContent=text;
    $(id).dataset.tone=tone;
  }
  function metrics(rows, cls="m-rows") {
    const dl=node("dl","",cls);
    for (const [label,value,tone] of rows) {
      const item=node("div");
      item.append(node("dt",label),node("dd",value,"",tone));
      dl.append(item);
    }
    return dl;
  }
  function readout(parent,value,unit,badge,tone,done,total,label) {
    const line=node("div","","m-readout");
    line.append(node("strong",value),node("span",unit,"m-unit"),node("span",badge,"m-state",tone));
    parent.replaceChildren(line);
    if (total) {
      const bar=node("progress","","",tone);
      bar.setAttribute("aria-label",label);
      bar.max=total;
      bar.value=done;
      parent.append(bar);
    }
  }
  function drawTask(site,s,now) {
    const task=$(site+"-task");
    const running=s.phase==="running", unknown=s.phase==="unknown", idle=s.phase==="idle";
    const waiting=running && s.wait_until>now;
    const tone=unknown||s.phase==="failed"||s.checkpoint_unsaved?"error":
      waiting||s.phase==="paused"||s.phase==="completed_with_errors"?"warning":
      running||s.phase==="completed"?"ok":"";
    const unit = idle||unknown?"":(s.total?" / "+num(s.total):"")+" "+s.unit;
    readout(task, idle||unknown?"—":num(s.done),unit,waiting?"等待重试":labels[s.phase]||"待核对",
      tone,s.done,s.total,"已处理进度");
    task.append(metrics([
      ["采集速度",running&&s.per_hour!=null?num(s.per_hour)+" 部/时":running?"统计中":"—"],
      ["预计剩余",waiting?"等待 "+duration(s.wait_until-now):running?duration(s.eta):"—"],
      ["上次采集成功",stamp(s.last_success)],["连续失败",unknown?"—":num(s.failures)+" 次",s.failures?"warning":""]
    ],"m-metrics"));
    let msg=s.message||"暂无采集任务。";
    if (s.mode && !msg.startsWith(s.mode)) msg=s.mode+" · "+msg;
    task.append(node("p",msg,"m-reason",tone==="error"?"error":""));
    const extra=[];
    if (site==="nh"&&!unknown) {
      extra.push("待补标签 "+num(s.queued_tags)+" 个","已采作品缺日期 "+num(s.missing_dates)+" 部");
      if (s.waiting_jobs) extra.push(num(s.waiting_jobs)+" 项等待");
      if (s.date_budget) extra.push("今日日期请求 "+num(s.date_used)+" / "+num(s.date_budget)+" 次");
      if (s.scheduled) extra.push("定时采集已开启");
      if (s.tag_warning) task.append(node("p",s.tag_warning,"m-sub","warning"));
    } else {
      if (s.remaining) extra.push("待采 "+num(s.remaining)+" 部");
      if (s.cached) extra.push("含复用缓存 "+num(s.cached)+" 部");
    }
    if ((s.phase==="paused"||s.phase==="failed")&&!s.verified) extra.push("继续前请核对访问设置并验证");
    if (extra.length) task.append(node("p",extra.join(" · "),"m-sub"));
  }
  function drawStorage(s) {
    if (s.disk) {
      const used=s.disk.total-s.disk.free, pct=Math.round(used/s.disk.total*100);
      readout($("disk-usage"),size(s.disk.free),"可用 / "+size(s.disk.total),"已用 "+pct+"%",
        pct>=90?"warning":"",used,s.disk.total,"磁盘已使用空间");
    } else $("disk-usage").replaceChildren();
    const rows=Object.entries(s.sizes).map(([label,bytes])=>[label,size(bytes)]);
    if (s.backup) {
      const b=s.backup;
      rows.push(["应用备份",num(b.full)+" 份完整 · "+num(b.data)+" 份资料"],
        ["最近备份",b.last?stamp(b.last)+(b.last_full?" · 完整":" · 资料"):"未找到已完成的备份"]);
      if (b.phase==="failed"||b.phase==="running") rows.push(["本次备份",b.phase==="failed"?"备份失败":"正在备份","warning"]);
    }
    $("storage-metrics").replaceChildren(...metrics(rows).children);
    note("backup-note",s.warnings.join(" ")||"仅统计资料库主文件和应用备份清单，不含服务器升级快照。",s.warnings.length?"warning":"");
  }
  let previewWaiting=false, startingPreview=false;
  function drawPublication(p) {
    $("preview-controls").hidden=!p.available;
    $("preview-publish").disabled=p.running||previewWaiting||startingPreview;
    note("publish-current",p.message+(p.running&&p.processed?" · 已处理 "+num(p.processed)+" 条":""));
    if (!p.available) {
      $("publish-metrics").replaceChildren();
      return;
    }
    const rows=[["公共下载",p.enabled?"已开启":"已关闭"],["上次生成发布包",stamp(p.last)],
      ["下次每日发布",p.automatic?stamp(p.next_at):"自动发布已关闭"],
      ["单次定时发布",p.once_at?stamp(p.once_at):"未预约"],
      ["待发布变更",p.pending?num(Object.values(p.pending).reduce((n,v)=>n+v,0))+" 条":"尚未统计"]];
    if (p.pending) {
      for (const [label,count] of Object.entries(p.pending)) if(count) rows.push([label,num(count)+" 条"]);
      rows.push(["统计时间",stamp(p.preview_at)]);
    }
    $("publish-metrics").replaceChildren(...metrics(rows).children);
    if (previewWaiting && !p.running) {
      previewWaiting=false;
      $("preview-publish").disabled=false;
      if (p.pending) note("preview-note","统计已完成，结果以本次快照为准。","ok");
      else if(p.operation==="preview") note("preview-note",p.message,"error");
      else note("preview-note","发布状态已经变化，本次统计结果暂无法确认。","warning");
    }
  }
  let timer,version=0,token,dirty=false,saving=false,manual=false,noticeKey;
  function draw(s) {
    note("service-summary","当前服务 · ExCatalog v"+s.version+" · 已运行 "+duration(Math.max(0,s.now-s.started)));
    note("freshness",new Date(s.now*1000).toLocaleTimeString("zh-CN",{hour12:false})+" 更新 · 每 5 秒");
    note("connection-note");
    drawTask("ex",s.ex,s.now);
    window.shelf.progress(s.ex,labels[s.ex.phase]);
    drawTask("nh",s.nh,s.now);
    drawStorage(s.resources);
    drawPublication(s.publication);
    const key=JSON.stringify(s.notices);
    if (noticeKey!==key) {
      $("notices").replaceChildren(...s.notices.map(n=>node("p",stamp(n.at)+" · "+n.site+" · "+n.reason+"　"+n.message,"",
        n.state==="failed"?"error":"warning")));
      noticeKey=key;
    }
    if (!dirty&&!saving) {
      $("recover-ex").checked=s.settings.recover_ex;
      $("recover-nh").checked=s.settings.recover_nh;
      $("attempts").value=s.settings.attempts;
      $("minutes").value=s.settings.minutes;
      $("notify").checked=s.settings.notify&&s.webhook_ready;
    }
    $("policy-fields").disabled=saving;
    $("notify").disabled=!s.webhook_ready;
    note("settings-warning",s.warning);
    note("notify-hint",s.webhook_ready?"服务端已配置 HTTPS 接收地址。采集通知只发送站点、异常类别和时间。发布通知在「同步发布管理」单独开启。":
      "未配置 HTTPS 接收地址。当前只在本页显示采集和发布通知。可在服务端配置 EXCATALOG_ALERT_WEBHOOK 后重启。");
  }
  async function request(url, data) {
    const options={cache:"no-store",signal:AbortSignal.timeout(12000)};
    if (data) {
      if (!token) token=(await request("/api/status")).action_token;
      Object.assign(options,{method:"POST",headers:{"X-Catalog-Token":token,"Content-Type":"application/json"},body:JSON.stringify(data)});
    }
    const response=await fetch(url,options);
    if (response.status===403) token=null;
    const payload=await response.json();
    if (!response.ok) throw Object.assign(new Error(),{reason:payload.error||"操作失败，请稍后重试。"});
    return payload;
  }
  function later() {
    clearTimeout(timer);
    timer=setTimeout(()=>poll(),previewWaiting?1500:5000);
  }
  async function poll(force=false) {
    if (manual || saving || startingPreview) return;
    if (document.hidden && $("freshness").textContent && !force && !previewWaiting) return later();
    const current=++version;
    manual=force;
    if (force) {
      $("refresh-status").disabled=true;
      note("refresh-note","正在刷新运行状态…");
    }
    try {
      const data=await request(path);
      if (version!==current) return;
      draw(data);
      if (force) note("refresh-note","已刷新运行状态。","ok");
    } catch(error) {
      if (version!==current) return;
      note("connection-note",error.reason||"暂时无法确认运行状态，保留上次结果并自动重连。","error");
      if (force) note("refresh-note","刷新未完成，请稍后重试。","warning");
      if (previewWaiting) note("preview-note","统计结果暂无法确认，正在重新连接…","warning");
    } finally {
      if (force) {
        manual=false;
        $("refresh-status").disabled=saving||startingPreview;
        if (version!==current) note("refresh-note","已取消本次刷新，等待新操作结果。","warning");
      }
      if (version===current) later();
    }
  }
  $("policy-form").oninput=()=>{
    dirty=true;
    note("policy-note","设置已修改，尚未保存。","warning");
  };
  $("policy-form").onsubmit=async e=>{
    e.preventDefault();
    if(saving) return;
    const settings={recover_ex:$("recover-ex").checked,recover_nh:$("recover-nh").checked,
      minutes:$("minutes").valueAsNumber,attempts:$("attempts").valueAsNumber,notify:$("notify").checked};
    ++version;
    saving=true;
    $("refresh-status").disabled=true;
    $("policy-fields").disabled=true;
    note("policy-note","正在保存设置…");
    try {
      const result=await request(path,{settings});
      dirty=false;
      note("policy-note",result.message,"ok");
    } catch(error) {
      note("policy-note",error.reason||"保存结果暂无法确认，请刷新页面核对。",error.reason?"error":"warning");
    } finally {
      saving=false;
      $("refresh-status").disabled=false;
      $("policy-fields").disabled=false;
      later();
    }
  };
  $("preview-publish").onclick=async()=>{
    startingPreview=true;
    ++version;
    $("refresh-status").disabled=true;
    $("preview-publish").disabled=true;
    note("preview-note","正在启动待发布统计…");
    try {
      const result=await request(path,{action:"preview"});
      startingPreview=false;
      previewWaiting=true;
      note("preview-note","正在统计各分项变更…");
      drawPublication(result);
    } catch(error) {
      note("preview-note",error.reason||"操作结果暂无法确认，请核对发布状态。",error.reason?"error":"warning");
    } finally {
      startingPreview=false;
      $("refresh-status").disabled=saving;
      later();
    }
  };
  $("refresh-status").onclick=()=>poll(true);
  document.addEventListener("visibilitychange",()=>{if(!document.hidden)poll();});
  poll();
})();
