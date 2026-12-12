(() => {
  const ui = id => document.getElementById(id);
  const text = (id, value) => { ui(id).textContent = value; };
  const num = value => value.toLocaleString("zh-CN");
  const bytes = n => n >= 1048576 ? (n / 1048576).toFixed(2)+" MiB" : Math.ceil(n/1024)+" KiB";
  const stamp = n => new Date(n*1000).toLocaleString("zh-CN",{timeZone:"Asia/Hong_Kong",hour12:false});
  let admin=false, initialized=false, saving=false, token="", generation=0, busy=false;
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
  function renderClient(s) {
    const form=ui("sync-options"), local=s.local, remote=s.remote;
    if (!initialized) fill(form,s);
    text("sync-version",remote ? "公共数据 #"+remote.version+" · "+num(remote.successes)+" 条成功 · "+num(remote.failures)+" 条失败" :
      s.endpoint ? "公共收藏数" : "未设置订阅地址");
    text("sync-size",remote ? stamp(remote.time)+(remote.size ? " · "+(remote.delta?"增量包 ":"完整包 ")+bytes(remote.size) : "") : "");
    ui("sync-notice").hidden=!remote?.notice;
    text("sync-notice",remote?.notice||"");
    text("cloud-sync-last",local.time ? "上次同步 #"+local.version+" · "+stamp(local.time)+" · 新增 "+num(local.added)+
      " · 更新 "+num(local.updated)+" · 补充失败记录 "+num(local.failed)+" · 跳过 "+num(local.skipped) : "尚未完成同步");
    const paused=s.phase==="paused", canStop=s.running && s.phase!=="committing";
    ui("sync-meter").hidden=!(s.running || paused || s.phase==="done");
    const bar=ui("sync-bar"), merge=s.phase==="merge";
    const measured=s.total>0 && (merge || ["download","waiting","done"].includes(s.phase) || paused);
    const percent=measured ? Math.floor(s.done*100/s.total) : 0;
    if (measured) { bar.max=s.total; bar.value=s.done; } else bar.removeAttribute("value");
    text("sync-step",s.message);
    text("sync-percent",measured ? percent+"%" : "");
    let detail="";
    if (merge) detail=num(s.done)+" / "+num(s.total)+" 条";
    else if (measured && s.phase!=="done") {
      detail=bytes(s.done)+" / "+bytes(s.total);
      if (s.speed && !paused) detail+=" · "+bytes(s.speed)+"/s · 预计剩余 "+Math.ceil((s.total-s.done)/s.speed)+" 秒";
    }
    text("cloud-sync-progress",detail);
    ui("cloud-sync-message").hidden=!ui("sync-meter").hidden || !s.message;
    text("cloud-sync-message",s.message);
    for (const el of form.elements) el.disabled=s.running;
    ui("sync-pause").hidden=!canStop || !["download","waiting"].includes(s.phase);
    ui("sync-cancel").hidden=!canStop;
    ui("sync-check").disabled=ui("cloud-sync-now").disabled=s.running || !s.endpoint;
    text("cloud-sync-now",paused?"继续同步":"立即同步");
  }
  function renderAdmin(s) {
    const current=s.history[0], u=s.usage, c=s.config;
    if (!initialized) fill(ui("publish-options"), c);
    text("publish-version",(c.enabled?"开放下载":"已关闭下载")+" · "+(current?"#"+current.version+" · "+num(current.successes)+" 条成功 · "+num(current.failures)+" 条失败":"尚未发布"));
    text("publish-bandwidth",u.active+" / "+c.slots+" 个下载 · "+(u.speed*8/1e6).toFixed(2)+" / "+c.mbps+" Mbps");
    text("publish-traffic","今日 "+u.hits+" 次请求 · "+bytes(u.day)+" · 本月 "+(u.month/1e9).toFixed(2)+" / "+c.budget+" GB"+
      (u.month>=c.warn*1e9?" · 已达到流量预警线":""));
    text("publish-message",s.message+(s.running?" "+num(s.processed)+" 条":""));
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
      row.textContent="#"+item.version+" · "+stamp(item.time)+" · "+({publish:"手动",auto:"自动",rollback:"回退"})[item.mode]+" · "+bytes(item.bytes);
      if (item!==current) {
        const b=document.createElement("button");
        b.className="button secondary";
        b.textContent="回退";
        b.disabled=s.running;
        b.onclick=()=>confirm("重新发布第 "+item.version+" 版并暂停自动发布？不会修改服务器资料库。")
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
      ui("sync-error").hidden=false;
      text("sync-error","无法核对当前状态："+error.message);
    } finally { setTimeout(poll,busy?400:2000); }
  }
  async function action(name,payload={}) {
    if (saving) return;
    generation++;
    saving=true;
    text("sync-action","正在提交…");
    try {
      const s=await api((admin?"publish/":"cloud-sync/")+name,payload);
      render(s);
      text("sync-action",name==="settings"?(admin?"发布设置已保存。":"同步设置已保存。"):"");
    } catch(error) {
      text("sync-action",error.confirmed?error.message:"操作结果暂无法确认，请核对状态。");
    } finally { saving=false; }
  }
  for (const form of [ui("publish-options"),ui("sync-options")]) form.onsubmit=e=>{
    e.preventDefault();
    const data=readForm(form);
    if (!admin && data.automatic && !data.check) return text("sync-action","自动下载需要开启自动检查。");
    action("settings",data);
  };
  for (const [id,name] of Object.entries({"sync-check":"check","cloud-sync-now":"now","sync-pause":"pause","sync-cancel":"cancel",
    "publish-now":"publish","publish-preview-button":"preview"})) ui(id).onclick=()=>action(name);
  poll();
})();
