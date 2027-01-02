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
  let planDirty = false;
  const fields = ["quick","daily","weekly","limit","budget","batch","recheck","samples","hot"];
  const planValues = () => $("plan-mode").value!=="tiered"?{...state.plan,tiered:false}:
    {tiered:true,...Object.fromEntries(fields.map(k=>[k,$("plan-"+k).valueAsNumber]))};
  function renderPlan(s,locked){
    if(!planDirty){
      $("plan-mode").value=s.plan.tiered?"tiered":"classic";
      for(const k of fields)$("plan-"+k).value=s.plan[k];
    }
    const tiered=$("plan-mode").value==="tiered";
    const disabled=locked||s.scheduled||!s.catalog.total;
    $("plan-form").hidden=!!s.sample_timer;
    $("tiered-options").hidden=$("estimate-plan").hidden=!tiered;
    $("plan-mode").disabled=disabled||windowsDirty;
    for(const k of fields)$("plan-"+k).disabled=disabled||!tiered;
    $("save-plan").disabled=disabled||!planDirty;
    $("estimate-plan").disabled=disabled||dirty;
    $("classic-help").hidden=$("windows").hidden=!!s.sample_timer||tiered;
    $("plan-live").textContent="今日采样 "+fmt(s.sample_used)+" / "+fmt(s.plan.budget)+" 次 · 日期补缺 "+fmt(s.date_used)+
      (s.date_budget?" / "+fmt(s.date_budget):"")+" 次。"+(s.scheduled?"关闭定时采集后可调整方案。":"");
  }
  const planNames={quick:"短期刷新",daily:"每日刷新",weekly:"每周刷新",incremental:"增量更新",
    dates:"自动补日期",history:"历史轮查",focus:"重点采样",recheck:"低频复查",samples:"历史采样"};
  const smart=window.smartCollection(true);
  let preview;
  function discardPreview(message="") {
    if (preview) note("task-note",message);
    preview=null;
    $("smart-preview").hidden=true;
    $("smart-repeat").checked=false;
  }
  function showPreview(plan) {
    preview=plan;
    $("smart-title").textContent=smart.describe(plan.criteria)+" · "+(plan.method==="list"?"按列表分页":"按作品编号");
    const sample=plan.criteria.target==="sample";
    const duration=plan.estimated_seconds;
    const eta=duration<60 ? duration+" 秒" : duration<3600 ? Math.ceil(duration/60)+" 分钟" : (duration/3600).toFixed(1)+" 小时";
    const rows=[["本地目录",fmt(plan.total)+" 部"],["符合条件 / 跳过",fmt(plan.eligible)+" / "+fmt(plan.skipped)+" 部"],
      ["列表扫描",plan.list_requests==null?"此目标需读取详情":fmt(plan.list_requests)+" 次"],
      ["逐部补查",fmt(plan.detail_requests)+" 次"],
      ["预计请求 / 耗时",fmt(plan.requests)+" 次 · 约 "+eta]];
    if (sample) rows.push(["今日已用 / 本次暂缓",fmt(plan.sample_used)+" 次 / "+fmt(plan.deferred)+" 部"]);
    $("smart-estimate").replaceChildren(...rows.map(([text,value])=>{
      const box=document.createElement("div"),label=document.createElement("dt"),n=document.createElement("dd");
      label.textContent=text;n.textContent=value;box.append(label,n);return box;
    }));
    $("smart-basis").textContent="按已保存间隔 "+plan.interval+" 秒、单次响应约 2 秒估算，不含限流和重试。"+
      (plan.method==="list"?"页数参考上次列表或本地目录，实际以源站为准。只更新选中的作品，缺漏可再按编号补查。":"");
    $("sample-repeat").hidden=!sample;
    $("smart-repeat").checked=false;
    $("smart-preview").hidden=false;
    note("task-note",plan.pending?(mayQueue(state)?"预估完成，确认后加入队列。":"预估完成，确认后开始。"):plan.deferred?"今日采样预算已用完。":"没有符合条件的作品，无需请求。","ok");
  }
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
  const ranks=["高","普通","低","后台"];
  const mayQueue=s=>s.busy||["paused","failed"].includes(s.job?.phase);
  const rank=()=>$("priority").value===""?null:Number($("priority").value);
  function renderQueue(s) {
    const waiting=s.queue||[], list=$("queue-list");
    $("queue-count").textContent=fmt(waiting.length)+" 项等待";
    $("budget-hint").textContent="日期补缺今日已用 "+fmt(s.date_used)+" 次"+(s.date_budget?"，上限 "+fmt(s.date_budget)+" 次":"")+
      "。补齐上传时间和智能补日期共用上限，含重试，按服务所在地零点重置。0 表示不限。";
    $("queue-state").textContent=s.verify_queue?"请先验证访问，再手动继续队列。":
      !s.busy&&(s.job?.deferred||waiting.some(j=>j.deferred))&&s.queue_armed?"日期补缺额度次日恢复后自动继续。":
      s.busy?"当前为"+ranks[s.job.priority]+"优先级，完成后自动衔接。":
      waiting.length?"队列已暂停，点击「继续采集」后按优先级执行。":"暂无排队任务。";
    $("last-finished").textContent=s.last_finished?"上次完成 · "+stamp(s.last_finished.at)+"　"+s.last_finished.message:"";
    const key=JSON.stringify([waiting,pending,s.catalog.busy,s.verifying,s.catalog.syncing]);
    if(list.dataset.key===key)return;
    list.dataset.key=key;
    list.replaceChildren();
    for(const task of waiting){
      const row=document.createElement("div"), title=document.createElement("span");
      const select=document.createElement("select"), remove=document.createElement("button");
      row.className="n-waiting-row";
      title.textContent=task.label+(task.deferred?" · 等待次日额度":task.completed?" · 已保存 "+fmt(task.completed)+" 步":" · 等待中");
      ranks.forEach((name,i)=>select.add(new Option(name,i)));
      select.value=task.priority;
      select.setAttribute("aria-label",task.label+"优先级");
      select.onchange=()=>send("queue-note","正在保存优先级…",{action:"queue",ticket:task.ticket,priority:Number(select.value)});
      remove.textContent="移除";
      remove.className="button secondary";
      remove.setAttribute("aria-label","移除"+task.label);
      remove.onclick=()=>{
        if(!confirm("移除「"+task.label+"」并放弃该断点？已入库的数据会保留。"))return note("queue-note","已取消移除，队列保持不变。");
        send("queue-note","正在移除排队任务…",{action:"queue",ticket:task.ticket,priority:null});
      };
      remove.disabled=select.disabled=pending||s.catalog.busy||s.verifying||s.catalog.syncing;
      row.append(title,select,remove);list.append(row);
    }
  }
  function showHint() {
    if (!state) return;
    const kind = $("kind").value;
    const total = state.catalog.total || 0;
    const custom = kind === "recent";
    const intelligent = kind==="smart";
    smart.show(intelligent, pending||$("kind").disabled);
    $("start-label").textContent=intelligent?"预估请求量":mayQueue(state)?"加入队列":"开始采集";
    $("priority-field").hidden=!mayQueue(state);
    $("priority").disabled=pending;
    $("sample-repeat").hidden=mayQueue(state)||preview?.criteria.target!=="sample";
    const days = $("recent-days");
    $("recent-range").hidden = !custom;
    days.disabled = !custom || $("kind").disabled;
    const valid = !custom || days.validity.valid;
    const hints = {
      smart:state.busy?"请先暂停队列再预估，当前断点会保留。":state.scheduled?"请先关闭定时采集，再预估新任务。":"预估只检查本地。列表和逐部补查均可用时，自动选择预计请求较少的方式。",
      incremental:"从最新一页往前检查，连续两页没有新作品后停止。同步保存本次读到的收藏数。",
      history:"每页最多 100 部，先保存作品和收藏数，待补标签跨页合并。全量任务可能耗时较长，可随时暂停。",
      tags:"只查询排队的标签名称，每批最多 100 个编号。沿用请求间隔，不重复读取作品列表。",
      week:"从最新一页开始刷新收藏数，遇到 7 天前的作品时处理完当前页后停止。",
      month:"从最新一页开始刷新收藏数，遇到 30 天前的作品时处理完当前页后停止。",
      recent:valid ? "从最新一页开始，" + windowName(days.valueAsNumber) + "的作品和收藏数。处理完跨过时间范围的整页后停止。"
        : "请填写 1～3650 之间的整数天数。",
      dates:"已采作品还缺 " + fmt(state.catalog.missing_dates || 0) + " 个上传时间。每部单独请求一次详情，建议先在上方批量回填。"
    };
    $("kind-hint").textContent = !total && kind !== "history"
      ? "首次使用请先导入历史目录，也可选择「历史补全」从头建库。" : hints[kind];
    $("kind-hint").dataset.tone = valid ? "" : "error";
    $("start").disabled = !valid || pending || state.job?.phase==="pausing" || (state.busy && intelligent) || state.catalog.busy || state.verifying || state.catalog.syncing || !!state.error ||
      (intelligent && state.scheduled) || !!state.sample_timer ||
      (!total && kind !== "history") || (kind === "dates" && !state.catalog.missing_dates) ||
      (kind === "tags" && !state.catalog.queued_tags);
    $("smart-confirm").disabled=$("start").disabled||!preview||(!preview.pending&&!$("smart-repeat").checked);
    $("smart-repeat").disabled=$("smart-cancel").disabled=pending;
    $("smart-confirm").textContent=preview&&!preview.pending?
      (preview.criteria.target==="sample"?"确认开启每日采样":"无需采集"):mayQueue(state)?"确认加入队列":"确认开始采集";
  }
  function archive(c) {
    const summary = c.last ? "GitHub 历史文件至 " + c.last : "尚未导入 GitHub 历史目录";
    $("archive-summary").textContent = c.total
      ? summary + " · 历史目录不更新收藏数，日常可使用在线同步或采集。"
      : "可先在线同步，或检查 GitHub 公开月度目录后导入。请为目录和索引预留数 GB 空间。";
    $("archive-label").textContent = c.busy && !c.dates_only ? (c.check_only?"正在检查…":"正在导入…") : "检查历史目录";
    $("archive").disabled = pending || c.busy || state.busy || state.verifying || c.syncing;
    const plan=c.archive_plan;
    $("apply-archive").hidden=!plan||c.busy;
    $("apply-archive").disabled=$("archive").disabled;
    $("archive-plan").hidden=!plan||c.busy;
    if(plan){
      $("apply-archive").textContent={import:"确认导入",rebuild:"确认重建",update:"确认更新"}[plan.kind];
      $("archive-plan").textContent=(plan.added.length&&plan.kind==="update"?"新增月份 "+plan.added.join("、")+"。":"")+
        "保留已同步和采集的数据及断点。确认后开始处理，完成后更新跨站索引。";
    }
    $("repair-dates").disabled = $("archive").disabled || !c.total;
    $("repair-dates").textContent = c.busy && c.dates_only ? "正在回填…" : "批量回填上传时间";
    $("date-hint").hidden = !c.total;
    $("date-hint").textContent = (c.missing_dates ? "已采作品中有 " + fmt(c.missing_dates) +
      " 部缺少上传时间。" : "") + "批量回填从 GitHub 月度目录补全本地作品，只填空值，保留采集断点，不逐部请求详情。";
    $("cancel-archive").hidden = !c.busy && !plan;
    $("cancel-archive").textContent = plan ? "暂不处理" : c.dates_only ? "取消回填" : c.check_only ? "取消检查" : "取消导入";
    $("cancel-archive").disabled = pending || c.phase === "cancelling";
    $("archive-progress").hidden = !c.busy;
    $("archive-progress").setAttribute("aria-label", c.dates_only ? "上传时间回填进度" : "历史目录导入进度");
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
    $("new-task").hidden = !mayQueue(s)&&s.queue.some(j=>!j.deferred);
    $("kind").disabled = pending || s.catalog.busy;
    renderQueue(s);
    showHint();
    $("job").hidden = !job;
    const queued = s.catalog.queued_tags || 0;
    $("tag-queue").textContent = "待补标签 " + fmt(queued) + " 个" +
      (queued ? " · 旧标签保留，按编号跨页去重" : " · 已缓存的名称会复用");
    $("retry-tags").hidden = !queued || paused || s.busy;
    $("retry-tags").disabled = pending || s.catalog.busy || s.catalog.syncing || s.verifying || !!s.error || !!s.sample_timer;
    note("tag-warning",job?.tag_warning || "", "unknown");
    if (!job) return;
    const extra=[];
    if(job.duplicates)extra.push("跳过跨页重复 "+fmt(job.duplicates)+" 部");
    if(job.reused)extra.push("复用列表 "+fmt(job.reused)+" 次");
    const targeted = job.kind==="smart";
    const tags = job.kind === "tags";
    const dates = job.kind === "dates"||targeted&&job.method==="detail";
    if(s.busy&&job.remaining!=null)extra.push((job.batch?"本批":"")+"剩余 "+fmt(job.remaining)+(job.final_tags?" 个标签":dates?" 部":" 页"));
    if(targeted&&job.criteria.target==="sample")extra.push("今日已用 "+fmt(s.sample_used)+" 次");
    $("nh-run-rate").textContent = [tags ? "本次请求 "+fmt(job.requests)+" 次" : window.shelf.rate(job,job.requests),...extra].join(" · ");
    const page = tags ? job.scanned : dates ? job.completed : job.next_page - 1;
    const title = job.lane?job.label:targeted?smart.describe(job.criteria)+(dates?" · 按编号":" · 列表"):job.days ? windowName(job.days) : labels[job.kind];
    $("job-name").textContent = (s.busy || paused ? "" : "上次任务 · ") + title + (job.automatic ? " · 定时" : "");
    const total=tags||targeted&&dates?job.planned:job.pages;
    $("page-count").textContent = (total ? fmt(page) + " / " + fmt(total) : fmt(page)) +
      (tags ? " 个标签" : dates ? " 部" : job.kind === "history" ? " 页" : " 页（全站）");
    const progress = $("progress");
    progress.hidden = !s.busy && !paused;
    meter(progress, job.batch ? job.completed : page, job.batch || total);
    const numbers = targeted ? [["计划",job.planned],["已核对",job.scanned],["读到收藏数",job.observed],["未补齐",job.unresolved]]
      : tags ? [["已查询",job.scanned],["已补齐",job.tags_resolved||0]]
      : dates ? [["已处理",job.scanned],["暂不可用",job.unavailable]]
      : [["已读取",job.scanned],["新增作品",job.added],["读到收藏数",job.observed]];
    $("job-stats").replaceChildren(...numbers.map(([title,n])=>{
      const label=document.createElement("span"), number=document.createElement("strong");
      number.textContent=fmt(n);
      label.append(title,number);
      return label;
    }));
    const counts = job.request_counts || {};
    $("request-counts").textContent = counts.list == null ? "旧版任务未分项统计请求" :
      "请求次数 · 列表 " + fmt(counts.list) + "　标签 " + fmt(counts.tags) + "　详情 " + fmt(counts.detail) +
      "　其中重试 " + fmt(counts.retries) + (job.unclassified ? "　升级前未分类 " + fmt(job.unclassified) : "");
    const wait = Math.ceil(s.wait_until - Date.now()/1000);
    const suffix = wait > 0 && !waiting ? " 还需等待 " + fmt(wait) + " 秒。" : "";
    const msg = $("job-message");
    if (msg.textContent !== job.message + suffix) msg.textContent = job.message + suffix;
    msg.dataset.phase = job.checkpoint_unsaved ? "failed" : phase;
    if(job.deferred&&!s.queue_armed) msg.textContent="今日日期补缺请求已达上限。队列已暂停，额度恢复后请手动继续。";
    if(!s.busy&&$("task-note").textContent==="已请求暂停，正在保存当前断点…")
      note("task-note",job.checkpoint_unsaved?"已停止请求，本次断点未能保存。":paused?"已暂停，断点已保存。":"任务已经结束，请核对进度。",job.checkpoint_unsaved?"error":"ok");
    if (job.phase === "failed" && !job.checkpoint_unsaved) {
      note("db-recovery", job.final_tags ? "断点已保存，继续时只补排队标签。" : dates ? "断点已保存，可继续原任务。" :
        "断点已保存，下次从第 " + fmt(job.next_page) + " 页继续。");
    } else {
      note("db-recovery", job.recovery, "ok");
    }
    $("pause").hidden = !s.busy&&!(s.queue_armed&&(s.job?.deferred||s.queue.some(j=>j.deferred)));
    $("pause").disabled = pending || job.phase === "pausing";
    if (!paused) $("end-confirm").hidden = true;
    $("end").hidden = !paused || !$("end-confirm").hidden;
    $("resume").hidden = (!paused && (s.busy || !s.queue.length)) || !$("end-confirm").hidden;
    $("end-yes").disabled = $("end-no").disabled = pending;
    $("end").disabled = pending || s.catalog.busy;
    $("resume").disabled = $("end").disabled || s.verify_queue || ((job.deferred||!paused)&&!s.queue.some(j=>!j.deferred));
  }
  function render(s) {
    state = s;
    note("connection", s.error, "error");
    note("n-log-warning",s.diagnostic_warning,"error");
    archive(s.catalog);
    renderJob(s);
    $("schedule").setAttribute("aria-pressed", String(s.scheduled));
    $("schedule").textContent = s.sample_timer ? "关闭每日采样" : s.scheduled ? "关闭定时采集" : "开启定时采集";
    $("schedule").disabled = pending || (!s.scheduled && (windowsDirty || planDirty || !s.catalog.total || s.catalog.busy || s.busy || s.queue.length ||
      ["paused","failed"].includes(s.job?.phase) || !!s.error));
    if (!windowsDirty) {
      $("daily-days").value = s.windows.week;
      $("weekly-days").value = s.windows.month;
    }
    const locked = pending || s.busy || s.catalog.busy || s.verifying || s.catalog.syncing || !!s.error;
    renderPlan(s,locked);
    $("daily-days").disabled = $("weekly-days").disabled = locked;
    $("save-windows").disabled = locked || !windowsDirty;
    $("batch-label").textContent = "每 6 小时 · " + fmt(s.batch) + " 页";
    const [kind,due] = Object.entries(s.due).filter(([k])=>k!=="dates"||s.catalog.missing_dates&&
      (!s.date_budget||s.date_used<s.date_budget)).filter(([k])=>!["focus","samples"].includes(k)||s.sample_used<s.plan.budget).sort((a,b)=>a[1]-b[1])[0];
    $("next-run").textContent = s.sample_timer ? "仅执行每日采样 · "+fmt(s.sample_used)+" / "+fmt(s.sample_timer.budget)+" 次 · 下次 "+stamp(s.next_sample) :
      s.scheduled ? (s.busy ? "当前任务结束后将检查其他到期任务。" :
      "下次" + (s.plan.tiered ? planNames[kind] : s.windows[kind] ? windowName(s.windows[kind]) : labels[kind]) + (due*1000 <= Date.now() ? "即将开始。" : "将于 " + stamp(due) + " 开始。")) +
      "历史补全从第 " + fmt(s.history_page) + " 页继续。" :
      "默认关闭。开启后按顺序执行到期任务，暂停或重启服务后需重新开启。";
    if (!dirty) {
      $("interval").value = s.interval;
      $("batch").value = s.batch;
      $("date-budget").value = s.date_budget;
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
    if (dirty && (["start","resume","verify","preview","confirm","enqueue"].includes(data.action) || data.enabled)) {
      note(area,"访问设置有改动，请先保存设置。","unknown");
      return;
    }
    clearTimeout(timer);
    discardPreview();
    ++revision;
    pending = true;
    render(state);
    note(area,working);
    let result, response;
    try {
      response = await fetch(url, {method:"POST", signal:AbortSignal.timeout(data.action==="preview"?60000:data.action==="verify"?28000:15000),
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
        if(data.action==="estimate"){
          const d=result.daily;
          $("plan-estimate").hidden=false;
          $("plan-estimate").textContent="按本地日期估算，列表按每页 100 部、每小时增量 2 页计算。每天约 "+
            fmt(Math.ceil(d.incremental+d.quick+d.daily+d.weekly+d.history))+" 页，两项采样合计最多 "+fmt(d.focus)+
            " 次，待补日期 "+fmt(d.dates)+" 部，符合复查条件 "+fmt(d.recheck)+" 部。按 "+result.interval+
            " 秒间隔约需 "+(result.seconds/3600).toFixed(1)+" 小时，轮查一遍约 "+fmt(result.sweep_days)+
            " 天。未计入标签、边界补查、重试和等待。";
          note(area,result.seconds>86400?"预估超过一天，请缩小窗口或降低预算。":"已预估，没有发送源站请求。",result.seconds>86400?"unknown":"ok");
          render(state);later();return;
        } else if(data.action==="plan"){
          planDirty=false;
          note(area,"已保存"+(result.plan.tiered?"分层刷新与采样":"常规定时")+"方案。请单独开启定时采集。","ok");
        } else if(data.action==="preview"){
          showPreview(result);
          render(state);
          later();
          return;
        } else if(data.action==="queue"){
          note(area,data.priority===null?"已移除任务，其他断点保留。":"已将任务调整为"+ranks[data.priority]+"优先级。","ok");
        } else if(data.action==="enqueue"||data.enqueue){
          note(area,"已加入队列。"+(result.busy?"当前进度保存后按优先级执行。":"继续采集后按优先级执行。"),"ok");
        } else if(data.action==="confirm"){
          note(area,"智能采集任务已确认。","ok");
          if(result.sample_timer)note("schedule-note","已开启每日采样。","ok");
          previousSchedule=result.scheduled;
        } else if (data.action === "verify") {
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
        } else if(data.action==="pause") note(area,result.busy?"已请求暂停，正在保存当前断点…":"已暂停队列，不会自动续采。",result.busy?"":"ok");
        else if(data.action==="end") note(area,"已结束当前任务。已入库数据和其余排队任务已保留。","ok");
        else if(data.action==="resume"||data.action==="start") note(area,"采集任务已启动。","ok");
        else note(area);
        refresh(result);
      } else {
        archiveResult = null;
        refresh({...state,catalog:result});
      }
    } else render(state);
    later();
  }
  $("archive").onclick = () => send("archive-note","正在读取 GitHub 月份清单…",{},"/api/nh/check");
  $("apply-archive").onclick = () => send("archive-note","正在启动历史目录更新…",{plan_id:state.catalog.archive_plan?.id},"/api/nh/update");
  $("repair-dates").onclick = () => send("archive-note","正在启动上传时间回填…",{},"/api/nh/repair-dates");
  $("retry-tags").onclick = () => send("task-note","正在读取待补标签队列…",{action:"start",kind:"tags"});
  $("cancel-archive").onclick = () => send("archive-note","正在请求取消…",{plan_id:state.catalog.archive_plan?.id},"/api/nh/cancel");
  $("kind").onchange = ()=>{discardPreview("已切换任务，原预估已取消。");showHint()};
  $("smart-options").oninput=()=>{discardPreview("条件已修改，请重新预估。");showHint()};
  $("smart-repeat").onchange=showHint;
  $("smart-cancel").onclick=()=>discardPreview("已取消采集，未向源站发送请求。");
  $("smart-confirm").onclick=()=>{
    if(preview)send("task-note","正在确认并保存智能采集队列…",
      {action:"confirm",preview_id:preview.preview_id,repeat:!mayQueue(state)&&$("smart-repeat").checked,
       enqueue:mayQueue(state),priority:rank()});
  };
  $("recent-days").oninput = showHint;
  $("start").onclick = () => {
    const data = {action:"start",kind:$("kind").value};
    if(data.kind==="smart"){
      if(smart.valid())send("task-note","正在分析本地资料缺口…",
        {action:"preview",criteria:smart.values(),direct:!$("smart-direct").disabled&&$("smart-direct").checked});
      return;
    }
    if (data.kind === "recent") data.days = $("recent-days").valueAsNumber;
    if(mayQueue(state))return send("task-note","正在保存排队任务…",{...data,action:"enqueue",priority:rank()});
    send("task-note","正在启动采集…",data);
  };
  $("plan-form").oninput=()=>{
    planDirty=true;$("plan-estimate").hidden=true;
    note("plan-note","方案已修改，保存后生效。","unknown");render(state);
  };
  $("plan-form").onsubmit=e=>{
    e.preventDefault();send("plan-note","正在保存采集方案…",{action:"plan",options:planValues()});
  };
  $("estimate-plan").onclick=()=>{
    if($("plan-form").reportValidity())send("plan-note","正在按本地目录估算…",{action:"estimate",options:planValues()});
  };
  async function tracking(nid,enabled){
    const controls=[...document.querySelectorAll("#tracking-form button,#tracking-items button,#load-tracking")];
    controls.forEach(b=>b.disabled=true);
    note("tracking-note",nid?"正在保存追踪列表…":"正在读取追踪列表…");
    let saved=false;
    try{
      if(nid){
        if(!token)token=(await get("/api/status")).action_token;
        const response=await fetch(endpoint,{method:"POST",signal:AbortSignal.timeout(15000),
          headers:{"Content-Type":"application/json","X-Catalog-Token":token},body:JSON.stringify({action:"track",nid,enabled})});
        const data=await response.json();
        if(!response.ok){note("tracking-note",data.error,"error");return}
        saved=true;
        if(enabled)$("tracking-id").value="";
      }
      const r=await fetch("/api/nh/tracking",{signal:AbortSignal.timeout(10000)}),data=await r.json();
      if(!r.ok){note("tracking-note",(saved?"已保存，列表暂无法更新。":"")+data.error,"error");return}
      $("tracking-items").replaceChildren(...data.items.map(item=>{
        const row=document.createElement("div"),a=document.createElement("a"),button=document.createElement("button");
        a.href="/trends?nid="+item.id;a.textContent="#"+item.id+" · "+(item.title||"查看趋势")+
          (item.status==="unavailable"?"（暂不可用）":"");
        button.textContent="取消追踪";button.onclick=()=>tracking(item.id,false);
        row.append(a,button);return row;
      }));
      note("tracking-note",(nid?enabled?"已加入追踪。":"已取消追踪。":"已读取。")+"共 "+fmt(data.total)+" 部。"+
        (data.active?"今日采样剩余 "+fmt(data.remaining)+" 次。":"当前未开启分层采集。"),"ok");
    }catch{
      note("tracking-note",saved?"追踪已保存，暂时无法刷新列表。":nid?"连接中断，结果暂无法确认，请重新查看列表。":"无法读取列表，请重试。",nid?"unknown":"error");
    }finally{controls.forEach(b=>b.disabled=false)}
  }
  $("load-tracking").onclick=()=>tracking();
  $("tracking-form").onsubmit=e=>{e.preventDefault();tracking(Number($("tracking-id").value),true)};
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
    discardPreview("访问设置已修改，请保存后重新预估。");
    note("settings-note","有未保存的更改。");
  };
  function save(clear) {
    if (!$("settings").reportValidity()) return;
    send("settings-note","正在保存访问设置…",{action:"configure",interval:$("interval").valueAsNumber,
      batch:$("batch").valueAsNumber, date_budget:$("date-budget").valueAsNumber, key:clear?"":$("key").value.trim(), clear_key:clear});
  }
  $("settings").onsubmit = e => { e.preventDefault(); save(false); };
  $("verify-access").onclick = () => send("verify-note","正在验证作品列表权限…",{action:"verify"});
  $("clear-key").onclick = () => save(true);
  let before="";
  async function logs(more=false){
    $("n-log-panel").hidden=false;
    const buttons=["n-log-refresh","n-log-type","n-log-more"];
    for(const id of buttons)$(id).disabled=true;
    note("n-log-result","正在读取本地日志…");
    try{
      const params=new URLSearchParams({category:$("n-log-type").value,before:more?before:""});
      const result=await get("/api/nh/diagnostics?"+params);
      if(!more)$("n-log-items").replaceChildren();
      for(const event of result.events){
        const item=document.createElement("li"),title=document.createElement("b"),info=document.createElement("small");
        title.textContent=event.category+" · "+event.title;
        info.textContent=[stamp(event.at),event.reason,event.status?"HTTP "+event.status:"",
          event.elapsed==null?"":"等待 "+(event.elapsed/1000).toFixed(2)+" 秒",
          event.attempt?"尝试 "+event.attempt+" 次":"",event.until?"至 "+stamp(event.until):""].filter(Boolean).join(" · ");
        item.append(title,info);$("n-log-items").append(item);before=String(event.id);
      }
      $("n-log-refresh").textContent="刷新日志";
      $("n-log-more").hidden=!result.more;
      const count=$("n-log-items").childElementCount;
      note("n-log-result",count?"已显示 "+fmt(count)+" 条记录。":"暂无此类记录。","ok");
    }catch{
      if(!more){$("n-log-items").replaceChildren();$("n-log-more").hidden=true}
      note("n-log-result","未能读取日志，请检查本地服务和日志目录权限后重试。","error");
    }finally{for(const id of buttons)$(id).disabled=false}
  }
  $("n-log-refresh").onclick=$("n-log-type").onchange=()=>logs();
  $("n-log-more").onclick=()=>logs(true);
  document.addEventListener("visibilitychange",()=>{if (!document.hidden) poll()});
  poll();
})();
