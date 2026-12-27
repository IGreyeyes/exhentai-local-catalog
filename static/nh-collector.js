"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const fmt = n => n.toLocaleString("zh-CN");
  const stamp = n => new Date(n * 1000).toLocaleString("zh-CN", {
    month:"numeric", day:"numeric", hour:"2-digit", minute:"2-digit", hour12:false
  });
  const labels = Object.fromEntries([...$("kind").options].map(x => [x.value, x.text]));
  const phases = {running:"采集中", pausing:"正在暂停", paused:"已暂停", failed:"采集失败",
                  completed:"已完成", cancelled:"已结束"};
  const endpoint = "/api/nh/collector";
  let state, token, timer, revision = 0, pending = false, dirty = false, recentKey;
  let windowsDirty = false;
  const windowName = days => "刷新近 " + days + " 天";
  function note(id, message="", tone="") {
    const el = $(id);
    if (el.textContent !== message) el.textContent = message;
    el.dataset.tone = tone;
  }
  function meter(el, value, max) {
    if (max) {
      el.max = max;
      el.value = Math.min(max, value);
    } else el.removeAttribute("value");
  }
  function showHint() {
    if (!state) return;
    const kind = $("kind").value;
    const total = state.catalog.total || 0;
    const custom = kind === "recent";
    const days = $("recent-days");
    $("recent-range").hidden = !custom;
    days.disabled = !custom || $("kind").disabled;
    const valid = !custom || days.validity.valid;
    const hints = {
      incremental:"从最新一页往前检查，连续两页没有新作品后停止。同步保存本次读到的收藏数。",
      history:"从第一页到末页逐页补齐作品和收藏数，每页最多 100 部。全量任务可能耗时较长，可随时暂停。",
      week:"从最新一页开始刷新收藏数，遇到 7 天前的作品时处理完当前页后停止。",
      month:"从最新一页开始刷新收藏数，遇到 30 天前的作品时处理完当前页后停止。",
      recent:valid ? "从最新一页开始，" + windowName(days.valueAsNumber) + "的作品和收藏数。处理完跨过时间范围的整页后停止。"
        : "请填写 1～3650 之间的整数天数。",
      dates:"还需核对 " + fmt(state.catalog.missing_dates || 0) + " 部作品。每部单独请求一次详情，已知日期会跳过。"
    };
    $("kind-hint").textContent = !total && kind !== "history"
      ? "首次使用请先导入历史目录，也可选择「历史补全」从头建库。" : hints[kind];
    $("kind-hint").dataset.tone = valid ? "" : "error";
    $("start").disabled = !valid || pending || state.busy || state.catalog.busy || !!state.error ||
      (!total && kind !== "history") || (kind === "dates" && !state.catalog.missing_dates);
  }
  function archive(c) {
    const summary = c.last ? "历史文件至 " + c.last : "尚未导入历史目录";
    $("archive-summary").textContent = c.total
      ? summary + " · 使用 N 站 API 单独采集，不改变 E/EX 记录。"
      : "建议先从 GitHub 导入月度目录，为目录和索引预留数 GB 空间。仅采集作品信息和收藏数。";
    $("archive-label").textContent = c.busy ? "正在导入…" : c.last ? "更新历史目录" : "导入历史目录";
    $("archive").disabled = pending || c.busy || state.busy;
    $("cancel-archive").hidden = !c.busy;
    $("cancel-archive").disabled = pending || c.phase === "cancelling";
    $("archive-progress").hidden = !c.busy;
    if (c.busy) meter($("archive-progress"), c.done, c.months);
    const total = c.total || 0, known = c.known || 0, pct = total ? known/total*100 : 0;
    $("total").textContent = fmt(total);
    $("known").textContent = fmt(known);
    $("unknown").textContent = fmt(total-known);
    $("coverage").textContent = !total ? "—" : known === total ? "100%" :
      pct > 0 && pct < 0.1 ? "<0.1%" : Math.min(99.9,pct).toFixed(1)+"%";
    $("coverage-bar").value = pct;
    $("last-checked").textContent = c.checked_at ? "更新于 " + stamp(c.checked_at) : "";
  }
  function renderJob(s) {
    const job = s.job;
    const paused = ["paused","failed"].includes(job?.phase);
    const waiting = job?.db_wait_seconds != null;
    const phase = waiting ? "waiting" : job?.phase || "idle";
    $("phase").textContent = waiting ? (job.phase === "pausing" ? "等待保存状态" : "等待资料库")
      : job ? phases[job.phase] : "未开始";
    $("phase").dataset.phase = phase;
    $("new-task").hidden = s.busy || paused;
    $("kind").disabled = pending || s.busy || s.catalog.busy;
    showHint();
    $("job").hidden = !job;
    if (!job) return;
    const extra=[];
    if(job.duplicates)extra.push("跳过跨页重复 "+fmt(job.duplicates)+" 部");
    if(job.reused)extra.push("复用列表 "+fmt(job.reused)+" 次");
    if(s.busy&&job.remaining!=null)extra.push((job.batch?"本批":"")+"剩余 "+fmt(job.remaining)+(job.kind==="dates"?" 部":" 页"));
    $("nh-run-rate").textContent = [window.shelf.rate(job,job.requests),...extra].join(" · ");
    const dates = job.kind === "dates";
    const page = dates ? job.completed : job.next_page - 1;
    const title = job.days ? windowName(job.days) : labels[job.kind];
    $("job-name").textContent = (s.busy || paused ? "" : "上次任务 · ") + title + (job.automatic ? " · 定时" : "");
    $("page-count").textContent = (job.pages ? fmt(page) + " / " + fmt(job.pages) : fmt(page)) +
      (dates ? " 部" : job.kind === "history" ? " 页" : " 页（全站）");
    const progress = $("progress");
    progress.hidden = !s.busy && !paused;
    meter(progress, job.batch ? job.completed : page, job.batch || job.pages);
    const numbers = dates ? [["已处理",job.scanned],["暂不可用",job.unavailable]]
      : [["已读取",job.scanned],["新增作品",job.added],["读到收藏数",job.observed]];
    $("job-stats").replaceChildren(...numbers.map(([title,n])=>{
      const label=document.createElement("span"), number=document.createElement("strong");
      number.textContent=fmt(n);
      label.append(title,number);
      return label;
    }));
    const wait = Math.ceil(s.wait_until - Date.now()/1000);
    const suffix = wait > 0 && !waiting ? " 还需等待 " + fmt(wait) + " 秒。" : "";
    const msg = $("job-message");
    if (msg.textContent !== job.message + suffix) msg.textContent = job.message + suffix;
    msg.dataset.phase = job.checkpoint_unsaved ? "failed" : phase;
    note("db-recovery",job.recovery,"ok");
    $("pause").hidden = !s.busy;
    $("pause").disabled = pending || job.phase === "pausing";
    if (!paused) $("end-confirm").hidden = true;
    $("resume").hidden = $("end").hidden = !paused || !$("end-confirm").hidden;
    $("end-yes").disabled = $("end-no").disabled = pending;
    $("resume").disabled = $("end").disabled = pending || s.catalog.busy;
  }
  function render(s) {
    state = s;
    note("connection", s.error, "error");
    archive(s.catalog);
    renderJob(s);
    $("schedule").setAttribute("aria-pressed", String(s.scheduled));
    $("schedule").textContent = s.scheduled ? "关闭定时采集" : "开启定时采集";
    $("schedule").disabled = pending || (!s.scheduled && (windowsDirty || !s.catalog.total || s.catalog.busy || s.busy ||
      ["paused","failed"].includes(s.job?.phase) || !!s.error));
    if (!windowsDirty) {
      $("daily-days").value = s.windows.week;
      $("weekly-days").value = s.windows.month;
    }
    const locked = pending || s.busy || s.catalog.busy || s.verifying || s.catalog.syncing || !!s.error;
    $("daily-days").disabled = $("weekly-days").disabled = locked;
    $("save-windows").disabled = locked || !windowsDirty;
    $("batch-label").textContent = "每 6 小时 · " + fmt(s.batch) + " 页";
    const [kind,due] = Object.entries(s.due).sort((a,b)=>a[1]-b[1])[0];
    $("next-run").textContent = s.scheduled ? (s.busy ? "当前任务结束后将检查其他到期任务。" :
      "下次" + (s.windows[kind] ? windowName(s.windows[kind]) : labels[kind]) + (due*1000 <= Date.now() ? "即将开始。" : "将于 " + stamp(due) + " 开始。")) +
      "历史补全从第 " + fmt(s.history_page) + " 页继续。" :
      "默认关闭。开启后按顺序执行到期任务，暂停或重启服务后需重新开启。";
    if (!dirty) {
      $("interval").value = s.interval;
      $("batch").value = s.batch;
    }
    $("options").disabled = pending || s.busy || s.catalog.busy || !!s.error || s.verifying || s.catalog.syncing;
    if (s.verification?.message && !$("verify-note").textContent) {
      note("verify-note",s.verification.message,s.verification.ok?"ok":"error");
    }
    $("key-status").textContent = s.has_key ? "已载入，留空沿用" : "";
    $("key").placeholder = s.has_key ? "留空沿用当前密钥" : "可留空尝试匿名访问";
    $("clear-key").hidden = !s.has_key;
    const key = JSON.stringify([s.recent,s.recent_error]);
    if (key !== recentKey) {
      recentKey = key;
      $("recent").hidden = !s.recent.length;
      $("recent-empty").hidden = !!s.recent.length;
      $("recent-empty").textContent = s.recent_error || "采集后，这里会显示最近写入的作品和收藏数。";
      const body = $("recent").tBodies[0];
      body.replaceChildren();
      for (const item of s.recent) {
        const tr = body.insertRow();
        tr.insertCell().textContent = item.id;
        const title = tr.insertCell();
        title.textContent = title.title = item.title;
        tr.insertCell().textContent = fmt(item.favorites);
      }
    }
  }

  let archiveResult, previousSchedule;
  function refresh(s) {
    render(s);
    const c = s.catalog;
    const key = [c.phase,c.message,c.done,c.months].join("/");
    if (archiveResult !== key) {
      const pre = c.busy && c.months ? c.done+" / "+c.months+" 个月 · " : "";
      note("archive-note",pre+c.message,c.phase==="failed"?"error":c.phase==="success"?"ok":"");
      archiveResult = key;
    }
    if (previousSchedule && !s.scheduled) {
      note("schedule-note",s.job?.phase==="failed" ? "采集失败，定时采集已关闭。" : "定时采集已关闭。");
    }
    previousSchedule = s.scheduled;
  }
  function later() {
    clearTimeout(timer);
    timer = setTimeout(poll, state?.busy || state?.catalog.busy ? 1000 : 5000);
  }
  async function get(url) {
    const r = await fetch(url,{signal:AbortSignal.timeout(10000)});
    if (!r.ok) throw Error();
    return r.json();
  }
  async function poll() {
    if (pending) return;
    const version = ++revision;
    try {
      if (!token) token = (await get("/api/status")).action_token;
      const next = await get(endpoint);
      if (version === revision) refresh(next);
    } catch {
      if (version === revision) note("connection","暂时无法确认采集状态，正在重新连接…","unknown");
    } finally {
      if (version === revision) later();
    }
  }
  async function send(area, working, data, url=endpoint) {
    if (pending) return;
    if (dirty && (["start","resume","verify"].includes(data.action) || data.enabled)) {
      note(area,"访问设置有改动，请先保存设置。","unknown");
      return;
    }
    clearTimeout(timer);
    ++revision;
    pending = true;
    render(state);
    note(area,working);
    let result, response;
    try {
      response = await fetch(url, {method:"POST", signal:AbortSignal.timeout(data.action==="verify"?28000:15000),
        headers:{"Content-Type":"application/json","X-Catalog-Token":token}, body:JSON.stringify(data)});
      result = await response.json();
    } catch {
      note(area,"连接中断，操作结果暂无法确认，请核对当前状态。","unknown");
    } finally {
      pending = false;
    }
    if (result && !response.ok) {
      if (response.status===403) token = null;
      note(area,result.error || "操作失败，请稍后重试。","error");
      render(state);
    } else if (result) {
      if (url === endpoint) {
        if (data.action === "verify") {
          const v = result.verification;
          note(area,v?.message || "结果暂时无法确认，请重新验证。",v?.ok?"ok":"error");
        } else if (data.action === "configure") {
          if (data.clear_key || data.key) note("verify-note");
          dirty = false;
          $("key").value = "";
          note(area, data.clear_key ? "已清除密钥并保存设置。" : "访问设置已保存。" +
            (result.has_key ? "密钥仅在本次服务中有效。" : "将尝试匿名访问。"),"ok");
        } else if (data.action === "windows") {
          windowsDirty = false;
          note(area,"已保存。每天" + windowName(result.windows.week) + "，每周" + windowName(result.windows.month) + "。","ok");
        } else if (data.action === "schedule") {
          note(area,result.scheduled ? "定时采集已开启。" : "已关闭定时采集。"+(result.busy?"当前任务仍将继续。":""),"ok");
          previousSchedule = result.scheduled;
        } else note(area);
        refresh(result);
      } else {
        archiveResult = null;
        refresh({...state,catalog:result});
      }
    } else render(state);
    later();
  }
  $("archive").onclick = () => send("archive-note","正在启动历史目录导入…",{},"/api/nh/update");
  $("cancel-archive").onclick = () => send("archive-note","正在请求取消…",{},"/api/nh/cancel");
  $("kind").onchange = showHint;
  $("recent-days").oninput = showHint;
  $("start").onclick = () => {
    const data = {action:"start",kind:$("kind").value};
    if (data.kind === "recent") data.days = $("recent-days").valueAsNumber;
    send("task-note","正在启动采集…",data);
  };
  $("windows").oninput = () => {
    windowsDirty = true;
    note("windows-note",$("windows").checkValidity() ? "刷新范围已修改，请保存。" : "请填写 1～3650 之间的整数天数。","unknown");
    render(state);
  };
  $("windows").onsubmit = e => {
    e.preventDefault();
    send("windows-note","正在保存刷新范围…",{action:"windows",daily:$("daily-days").valueAsNumber,weekly:$("weekly-days").valueAsNumber});
  };
  $("pause").onclick = () => send("task-note","正在请求暂停…",{action:"pause"});
  $("resume").onclick = () => send("task-note","正在从断点继续…",{action:"resume"});
  $("end").onclick = () => {
    $("end-confirm").hidden = false;
    note("task-note");
    renderJob(state);
    $("end-no").focus();
  };
  $("end-no").onclick = () => {
    $("end-confirm").hidden = true;
    renderJob(state);
    note("task-note","已取消结束操作，断点保留。");
    $("resume").focus();
  };
  $("end-yes").onclick = () => send("task-note","正在结束任务…",{action:"end"});
  $("schedule").onclick = () => send("schedule-note","正在更新定时采集…",{action:"schedule",enabled:!state.scheduled});
  $("settings").oninput = () => {
    dirty = true;
    note("settings-note","有未保存的更改。");
  };
  function save(clear) {
    if (!$("settings").reportValidity()) return;
    send("settings-note","正在保存访问设置…",{action:"configure",interval:$("interval").valueAsNumber,
      batch:$("batch").valueAsNumber, key:clear?"":$("key").value.trim(), clear_key:clear});
  }
  $("settings").onsubmit = e => { e.preventDefault(); save(false); };
  $("verify-access").onclick = () => send("verify-note","正在验证作品列表权限…",{action:"verify"});
  $("clear-key").onclick = () => save(true);
  document.addEventListener("visibilitychange",()=>{if (!document.hidden) poll()});
  poll();
})();
