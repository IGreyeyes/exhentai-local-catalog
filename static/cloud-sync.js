(() => {
  const ui = id => document.getElementById(id);
  const text = (id, value) => { ui(id).textContent = value; };
  const num = value => value.toLocaleString("zh-CN");
  const bytes = n => n>=2**30?(n/2**30).toFixed(2)+" GiB":n>=2**20?(n/2**20).toFixed(2)+" MiB":
    n>=1024?(n/1024).toFixed(1)+" KiB":n+" B";
  const eta=n=>n<60?n+" 秒":n<3600?Math.ceil(n/60)+" 分钟":Math.floor(n/3600)+" 小时 "+Math.floor(n%3600/60)+" 分钟";
  const stamp = n => new Date(n*1000).toLocaleString("zh-CN",{timeZone:"Asia/Hong_Kong",hour12:false});
  let admin=false, initialized=false, saving=false, token="", generation=0, busy=false;
  const clientForm=ui("sync-options");
  let clientState=null;
  function readForm(form) {
    return Object.fromEntries(Array.from(form.querySelectorAll("[name]"), el => [
      el.name, el.type==="checkbox" ? el.checked : el.type==="number" ? el.valueAsNumber : el.value.trim()
    ]));
  }
  function fill(form, values) {
    for (const el of form.querySelectorAll("[name]")) {
      if (el.type==="checkbox") el.checked=values[el.name];
      else el.value=values[el.name];
    }
  }
  function selectSource(official) {
    ui("sync-official").setAttribute("aria-pressed",String(official));
    ui("sync-custom").setAttribute("aria-pressed",String(!official));
    ui("sync-custom-address").hidden=official;
  }
  function clientOptions() {
    const data=readForm(clientForm);
    if (ui("sync-custom-address").hidden) data.endpoint="";
    return data;
  }
  function modified() {
    return ui("sync-custom-address").hidden!==clientState.official ||
      Object.entries(clientOptions()).some(([key,value])=>value!==clientState[key]);
  }
  function clientControls() {
    const dirty=modified(), blocked=clientState.running || saving;
    ui("sync-unsaved").hidden=!dirty;
    for (const el of clientForm.elements) el.disabled=blocked;
    ui("cloud-sync-endpoint").disabled=blocked || ui("sync-custom-address").hidden;
    const off=!clientState.ex_enabled&&!clientState.nh_enabled;
    ui("sync-check").disabled=ui("cloud-sync-now").disabled=blocked || dirty || off;
    ui("sync-pause").disabled=ui("sync-cancel").disabled=saving;
    ui("sync-resume-later").disabled=saving||dirty;
    if(clientState.phase==="limited")ui("sync-check").disabled=true;
  }
  function editing() {
    text("sync-action","");
    clientControls();
  }
  clientForm.oninput=editing;
  ui("sync-official").onclick=()=>{selectSource(true);editing();};
  ui("sync-custom").onclick=()=>{selectSource(false);editing();ui("cloud-sync-endpoint").focus();};
  const partNames={ex:"E/EX 收藏数",ex_history:"E/EX 历史",nh_catalog:"N 站目录",nh_counts:"N 站收藏数",nh_matches:"自动匹配",nh_history:"N 站历史",ex_daily:"E/EX 每日结算",nh_daily:"N 站每日结算"};
  const downloadModes={mixed:"混合同步",full:"完整包",delta:"增量同步",blocks:"分块同步",current:"已是最新"};
  const reasons={first:"首次同步",reset:"本地目录与同步进度不一致",source:"订阅来源已变更",
    failures:"补同步此前未勾选的失败记录",gap:"缺少可衔接的增量包"};
  function transferLabel(part){
    if(part.mode==="current")return "已是最新";
    if(part.mode==="blocks")return part.parts?(part.dates_only?"仅补日期":"按分块同步")+" · "+part.parts+" 个文件":"已核对一致";
    if(part.mode==="full")return "完整包";
    const kind=part.fields?"字段增量":part.compact?"日期精简增量":"增量包";
    return (part.merged?"跨版本合并 · ":"")+kind;
  }
  function components(area,parts,local,preview){
    const box=ui(area),rows=[];
    for(const [key,name] of Object.entries(partNames)){
      const part=parts?.[key],saved=local?.[key];
      if(!part&&!saved&&!preview?.[key]) continue;
      const row=document.createElement("div"),label=document.createElement("strong"),value=document.createElement("span");
      label.textContent=name;
      const next=preview?.[key];
      value.textContent=[saved?.version?"本地 #"+saved.version:"",part?"发布 #"+part.version+" · "+num(part.records)+" 条":"",
        part?.bytes?bytes(part.bytes):"",
        next?"待发布 "+num(next.records)+" 条 · 完整包 "+bytes(next.bytes):""].filter(Boolean).join(" · ");
      row.append(label,value);
      if(part?.mode){
        const kind=document.createElement("span");
        kind.className="sync-method";
        kind.textContent=transferLabel(part)+(part.size?" "+bytes(part.size):"");
        row.append(kind);
        const reason=part.mode==="full"?fullReason(part):part.mode!=="current"&&part.saved?
          "较完整包少 "+bytes(part.saved):"";
        if(reason){
          const note=document.createElement("span");
          note.className="sync-why";note.textContent=reason;
          row.append(note);
        }
      }
      rows.push(row);
    }
    box.replaceChildren(...rows);box.hidden=!rows.length;
  }
  function fullReason(part){
    if(part.alternative==null)return reasons[part.reason];
    const diff=part.alternative-part.remaining;
    if(diff===0)return "两种方式剩余下载量相同";
    return "增量需下载 "+bytes(part.alternative)+"，"+(part.reason==="cached"?"续传":"")+"完整包少 "+bytes(diff);
  }
  function renderClient(s) {
    const {local,remote}=s;
    const official=s.official ?? !s.endpoint;
    const current={ex_enabled:true,nh_enabled:false,...s,official,endpoint:official?"":s.endpoint};
    // A status poll must never discard a draft or silently change its source.
    if (!clientState || saving || !modified()) {
      selectSource(official);
      fill(clientForm,current);
    }
    clientState=current;
    const source=!current.ex_enabled&&!current.nh_enabled?"两站订阅均已关闭":official?"官方订阅":"自定义订阅";
    components("feed-parts",{ex:remote?.ex,...remote?.channels},{ex:current.ex_enabled&&local?.version?local:null,...s.components});
    const catalog=remote?.channels?.nh_catalog;
    text("sync-version",source+(remote && current.ex_enabled ? " · E/EX #"+remote.version+" · "+num(remote.successes)+" 条成功 · "+num(remote.failures)+" 条失败" : "")+
      (catalog?" · N 站目录 #"+catalog.version:""));
    text("sync-size",remote ? stamp(remote.latest_time||remote.time)+(remote.size ? " · "+(downloadModes[remote.download_mode]||"同步")+" "+bytes(remote.size) : "") :
      official && s.official_cached ? "已缓存官方订阅配置" : "");
    const space=remote?.size&&remote.space;
    const remaining=remote?.size?Math.max(0,remote.size-(s.cache_bytes||0)):0;
    const estimate=space?"还需下载 "+bytes(remaining)+(remote.saved?" · 较各项完整包少 "+bytes(remote.saved):"")+
      " · 预计需空间 "+bytes(space.required)+" · 可用 "+bytes(space.free)+(space.enough?"":"（空间不足）"):"";
    const notice=[estimate,s.cache_fallback && official ? "官方配置暂时无法更新，沿用本地缓存。" : "",remote?.notice].filter(Boolean).join(" ");
    ui("sync-notice").hidden=!notice;
    text("sync-notice",notice);
    text("cloud-sync-last",!current.ex_enabled?(s.components?.nh_catalog?"N 站目录已同步 · "+stamp(s.components.nh_catalog.time):"尚未同步 N 站目录"):local.time ? "E/EX 上次同步 #"+local.version+" · "+stamp(local.time)+" · 新增 "+num(local.added)+
      " · 更新 "+num(local.updated)+" · 补充失败记录 "+num(local.failed)+" · 跳过 "+num(local.skipped) : "尚未完成同步");
    const x=s.summary;
    ui("sync-summary-last").hidden=!x?.time;
    if(x?.time)text("sync-summary-last","上次合并 "+stamp(x.time)+(x.mode?" · "+downloadModes[x.mode]+" "+bytes(x.size):"")+
      (x.saved?" · 较完整包少 "+bytes(x.saved):"")+" · E/EX 收藏新增 "+num(x.ex_added)+"、更新 "+num(x.ex_updated)+
      " 条 · N 站作品新增 "+num(x.added)+"、资料更新 "+num(x.updated)+(x.covers?"、封面地址写入 "+num(x.covers):"")+"、日期修复 "+num(x.repaired)+"、撤回 "+num(x.withdrawn)+
      " 条 · N 站收藏写入 "+num(x.counts)+" 条 · 双站历史新增 "+num(x.history)+" 条"+
      (x.daily?" · 已合并 "+num(x.daily)+" 份每日结算榜":""));
    const limited=s.phase==="limited", paused=s.phase==="paused"||limited;
    const info=[];
    if(s.component&&["error","limited","paused","waiting","download","verify"].includes(s.phase))
      info.push(s.component+(s.parts?" ("+s.part+"/"+s.parts+")":"")+(s.component_size?" · 本包 "+bytes(s.component_done)+" / "+bytes(s.component_size):""));
    if(s.cache_bytes)info.push("已缓存 "+bytes(s.cache_bytes));
    if(s.retry_at)info.push("预计恢复 "+new Date(s.retry_at*1000).toLocaleString("zh-CN",{hour12:false})+"（本机时间）");
    if(s.cleaned)info.push("已清理 "+num(s.cleaned)+" 个过期断点");
    if(s.clean_errors)info.push(num(s.clean_errors)+" 个断点未能清理，请检查缓存目录权限");
    ui("sync-cache-info").hidden=!info.length;
    text("sync-cache-info",info.join(" · "));
    const canStop=s.running && s.phase!=="committing";
    ui("sync-meter").hidden=!(s.running || paused || s.phase==="done");
    const bar=ui("sync-bar"), merge=s.phase==="merge";
    const measured=s.total>0 && (merge || ["download","waiting","done"].includes(s.phase) || paused);
    const progress=!merge&&s.phase!=="done"?Math.max(s.done,s.cache_bytes||0):s.done;
    const percent=measured ? Math.floor(progress*100/s.total) : 0;
    if (measured) { bar.max=s.total; bar.value=progress; } else bar.removeAttribute("value");
    text("sync-step",s.message);
    text("sync-percent",measured ? percent+"%" : "");
    let detail="";
    if (merge) detail=num(s.done)+" / "+num(s.total)+" 条";
    else if (measured && s.phase!=="done") {
      detail=bytes(progress)+" / "+bytes(s.total);
      if (s.speed && !paused) detail+=" · "+bytes(s.speed)+"/s · 预计剩余 "+eta(Math.ceil((s.total-progress)/s.speed));
    }
    text("cloud-sync-progress",detail);
    ui("cloud-sync-message").hidden=!ui("sync-meter").hidden || !s.message || s.phase==="idle";
    text("cloud-sync-message",s.message);
    ui("sync-resume-later").hidden=!s.resumable||s.running||limited;
    ui("sync-pause").hidden=!limited&&(!canStop || !["download","waiting"].includes(s.phase));
    text("sync-pause",limited?"暂停自动续传":"暂停");
    ui("sync-cancel").hidden=!canStop&&!s.resumable;
    clientControls();
    text("cloud-sync-now",limited?"现在重试":paused||s.resumable?"继续同步":"立即同步");
  }
  const modes={publish:"手动",auto:"每日",once:"单次",rollback:"回退"};
  function renderRuns(runs) {
    const list=ui("publish-runs"), key=JSON.stringify(runs);
    if (list.dataset.key===key) return;
    list.dataset.key=key;
    list.replaceChildren();
    if (!runs.length) list.textContent="还没有发布记录。";
    for (const item of runs) {
      const row=document.createElement("details"), summary=document.createElement("summary");
      if (!item.ok) row.className="failed";
      summary.textContent=stamp(item.time)+" · "+modes[item.mode]+" · "+(item.ok?"通过":"失败")+" · "+item.seconds+
        " 秒 · "+num(item.records)+" 条 · 完整 "+bytes(item.bytes)+" / 增量 "+bytes(item.delta_bytes);
      row.append(summary,document.createTextNode(item.message+(item.ok?" 签名、摘要和版本连续性已核对。":"")));
      for (const [id,p] of Object.entries(item.parts)) {
        const el=document.createElement("div");
        el.textContent=(partNames[id]||"E/EX 收藏数")+" · "+num(p.records)+" 条 · 完整 "+bytes(p.bytes)+" / 增量 "+bytes(p.delta_bytes)+
          (p.compact_bytes?" / 日期精简 "+bytes(p.compact_bytes):"")+(p.fields_bytes?" / 字段增量 "+bytes(p.fields_bytes):"")+
          (p.jumps?" · 合并包 "+p.jumps+" 份":"")+(p.blocks?" · 目录分块 "+p.blocks+" 段":"");
        row.append(el);
      }
      list.append(row);
    }
  }
  function renderAdmin(s) {
    const current=s.history[0], u=s.usage, c=s.config;
    if (!initialized) fill(ui("publish-options"), c);
    components("public-parts",s.channels,null,s.preview?.channels);
    renderRuns(s.runs);
    const result=ui("once-result");
    if(result.dataset.due&&!s.once_at&&s.runs.length){
      const last=s.runs.find(r=>r.mode==="once"||r.mode==="rollback"&&r.ok);
      if(last&&last.time>=Number(result.dataset.due)){
        result.textContent=last.mode==="rollback"?"回退后已取消单次计划。":
          (last.ok?"单次计划已完成。":"单次发布失败。")+last.message;
        delete result.dataset.due;
      }
    }
    ui("once-clear").hidden=!s.once_at;
    for (const id of ["once-five","once-thirty","once-set","once-clear"]) ui(id).disabled=s.running;
    text("once-state",(s.once_at?"已预约 "+stamp(s.once_at):"暂无单次计划")+
      (c.automatic?" · 每日 "+c.at:" · 每日计划关闭")+
      (s.auto_retry>Date.now()/1000?" · 每日任务将在 "+stamp(s.auto_retry)+" 重试":"")+
      (s.schedule_message?" · "+s.schedule_message:""));
    text("publish-hook",(s.webhook_ready?"已配置 HTTPS 通知地址。":"外发需要服务端配置 EXCATALOG_ALERT_WEBHOOK。")+
      "每日计划开启后，超时提醒每天最多一次。通知结果可在「服务器运行状态」查看。");
    text("publish-version",(c.enabled?"开放下载":"已关闭下载")+" · "+(current?"#"+current.version+" · "+num(current.successes)+" 条成功 · "+num(current.failures)+" 条失败":"尚未发布"));
    text("publish-bandwidth",u.active+" / "+c.slots+" 个下载 · "+(u.speed*8/1e6).toFixed(2)+" / "+c.mbps+" Mbps");
    text("publish-traffic","今日 "+u.hits+" 次请求 · "+bytes(u.day)+" · 本月 "+(u.month/1e9).toFixed(2)+" / "+c.budget+" GB"+
      (u.month>=c.warn*1e9?" · 已达到流量预警线":""));
    text("publish-message",s.message+(s.running && s.processed?" "+num(s.processed)+" 条":""));
    text("publish-key",s.public_key);
    text("publish-preview",s.preview?"待发布：成功 "+num(s.preview.successes)+" · 失败 "+num(s.preview.failures)+" · 撤回 "+num(s.preview.removed):"");
    ui("publish-now").disabled=ui("publish-preview-button").disabled=s.running;
    const history=ui("publish-history");
    const key=s.history.map(item=>item.version).join(",")+s.running;
    if (key===history.dataset.key) return;
    history.dataset.key=key;
    history.replaceChildren();
    for (const item of s.history) {
      const row=document.createElement("div");
      row.className="sync-summary";
      row.textContent="#"+item.version+" · "+stamp(item.time)+" · "+modes[item.mode]+" · "+bytes(item.bytes);
      if (item!==current) {
        const b=document.createElement("button");
        b.className="button secondary";
        b.textContent="回退";
        b.disabled=s.running;
        b.onclick=()=>confirm("重新发布第 "+item.version+" 版并暂停自动发布、清除单次预约？不会修改服务器资料库。")
          ? action("rollback",{version:item.version}) : text("sync-action","已取消回退。");
        row.append(b);
      }
      history.append(row);
    }
  }
  async function api(path, payload) {
    const response=await fetch("/api/"+path,payload ? {method:"POST",headers:{"Content-Type":"application/json","X-Catalog-Token":token},body:JSON.stringify(payload)} : {});
    const value=await response.json();
    if (!response.ok) throw Object.assign(new Error(value.error||"请求失败。"),{confirmed:true});
    return value;
  }
  function render(s) {
    busy=s.running;
    ui("sync-error").hidden=true;
    if (admin) renderAdmin(s); else renderClient(s);
    if (!initialized) text("sync-action","");
    initialized=true;
  }
  async function poll() {
    const seq=generation;
    try {
      if (!token) token=(await api("status")).action_token;
      let s=await api(admin?"publish":"cloud-sync");
      if (s.publish_error) throw new Error(s.publish_error);
      if (s.admin) { admin=true; s=await api("publish"); }
      if (seq!==generation || saving) return;
      ui("subscribe-view").hidden=admin;
      ui("publish-view").hidden=!admin;
      text("cloud-sync-title",admin?"同步发布管理":"在线同步");
      render(s);
    } catch(error) {
      if (seq!==generation || saving) return;
      ui("sync-error").hidden=false;
      text("sync-error","无法核对当前状态："+error.message);
    } finally { setTimeout(poll,busy?400:2000); }
  }
  async function schedule(when) {
    if (saving) return;
    if (when==="") return text("once-result","请先选择北京时间。");
    if (when!==null && !ui("once-clear").hidden && !confirm("替换已有的单次发布计划？"))
      return text("once-result","已取消更改，原计划保留。");
    saving=true;
    generation++;
    text("once-result","正在保存单次计划…");
    try {
      const s=await api("publish/schedule",{when});
      render(s);
      ui("once-result").dataset.due=s.once_at||"";
      text("once-result",s.once_at?"已安排在 "+stamp(s.once_at)+"（北京时间）发布。":"已取消单次计划。");
    } catch(error) {
      text("once-result",error.confirmed?error.message:"预约结果暂无法确认，请核对计划。");
    } finally { saving=false; }
  }
  ui("once-five").onclick=()=>schedule(5);
  ui("once-thirty").onclick=()=>schedule(30);
  ui("once-set").onclick=()=>schedule(ui("once-time").value);
  ui("once-clear").onclick=()=>schedule(null);
  async function action(name,payload={}) {
    if (saving) return;
    if (name==="settings" && admin && payload.share_nh && !confirm("确认已核实再分发权限，并允许公开下载 N 站元数据和自动匹配？")){
      text("sync-action","已取消，未保存发布设置。");return;
    }
    if (!admin && (name==="now" || name==="check") && modified()) return clientControls();
    if (!admin && name==="settings" && clientState.phase==="limited" &&
        !confirm("保存设置将取消本次续传预约，保留已下载的进度。继续保存？"))
      return text("sync-action","已取消保存，原续传预约保留。");
    generation++;
    saving=true;
    if (!admin) clientControls();
    text("sync-action","正在提交…");
    try {
      const s=await api((admin?"publish/":"cloud-sync/")+name,payload);
      render(s);
      text("sync-action",name==="settings"?(admin?"发布设置已保存。":!clientState.ex_enabled&&!clientState.nh_enabled?
        "两站订阅已关闭，资料和同步进度已保留。":clientState.official?"已保存，使用官方订阅。":"已保存，使用自定义订阅。"):"");
    } catch(error) {
      text("sync-action",error.confirmed?error.message:"操作结果暂无法确认，请核对状态。");
    } finally {
      saving=false;
      if (!admin) clientControls();
    }
  }
  for (const form of [ui("publish-options"),ui("sync-options")]) form.onsubmit=e=>{
    e.preventDefault();
    const data=admin?readForm(form):clientOptions();
    if (!admin && !ui("sync-custom-address").hidden && !data.endpoint) {
      ui("cloud-sync-endpoint").focus();
      return text("sync-action","请填写自定义订阅地址，或选择官方订阅。");
    }
    if (!admin && (data.ex_enabled||data.nh_enabled) && data.automatic && !data.check) return text("sync-action","自动下载需要开启自动检查。");
    action("settings",data);
  };
  for (const [id,name] of Object.entries({"sync-check":"check","cloud-sync-now":"now","sync-pause":"pause","sync-cancel":"cancel",
    "sync-resume-later":"resume_later","publish-now":"publish","publish-preview-button":"preview"})) ui(id).onclick=()=>action(name);
  poll();
})();
