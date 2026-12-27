"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const target = $("link-target");
  const make = (tag, cls, value) => {
    const n = document.createElement(tag);
    n.className = cls;
    if (value) n.textContent = value;
    return n;
  };
  let token, catalog = {}, mode, info, notice, directory, timer, refreshPage;
  const recentEdits=new Map();
  let lastFeedback;

  async function refreshChoices(gid,message,batch){
    if(batch)recentEdits.set(gid,batch);else recentEdits.delete(gid);
    const y=window.scrollY;
    const drawer=document.querySelector(".side-drawer[open]");
    if(drawer?.dataset.refreshOnClose)drawer.dataset.refreshOnClose="manual";
    drawer?.close();
    await refreshPage?.();
    document.dispatchEvent(new Event("catalog:binding"));
    const card=document.querySelector('.saved-card[data-gid="'+gid+'"]');
    const tile=card?.classList.contains("book-tile");
    const anchor=card?.querySelector(tile?".saved-cover":".saved-content")||notice;
    const text=message||"个人匹配选择已保存。";
    lastFeedback?.remove();
    lastFeedback=make("div",tile?"review-saved":"nh-feedback",tile&&!text.includes("跳过")?text.split("。")[0]:text);
    lastFeedback.setAttribute("role","status");
    lastFeedback.title=text;
    anchor.append(lastFeedback);
    window.scrollTo(0,y);
  }

  async function post(action, body = {}) {
    let r, result;
    try {
      r = await fetch("/api/nh/" + action, {
        method:"POST", headers:{"Content-Type":"application/json","X-Catalog-Token":token},
        body:JSON.stringify(body), signal:AbortSignal.timeout(action==="thumbnail"?28000:15000)
      });
      result = await r.json();
    } catch {
      throw Error("连接中断，操作结果暂无法确认，请刷新页面核对。");
    }
    if (!r.ok) throw Error(result.error || "操作失败，请重试。");
    return result;
  }

  function setupMaintenance(status, actionToken) {
    token = actionToken;
    const update = $("nh-update"), cancel = $("nh-cancel"), progress = $("nh-progress");
    const summary = $("nh-summary"), result = $("nh-result");
    let timer, serial = 0;
    function display(state) {
      summary.textContent = state.available
        ? "本地共 " + state.total.toLocaleString("zh-CN") + " 条 · " + (state.last ? "历史文件至 " + state.last : "尚未导入历史文件") + " · 已有收藏数 " + state.known.toLocaleString("zh-CN") + " 条"
        : "未安装可用目录 · 选择 N 站后点击标题将打开搜索结果";
      update.disabled = state.busy || state.collecting;
      update.textContent = state.busy ? "正在处理…" : state.available ? "检查并更新 N 站目录" : "下载 N 站目录";
      cancel.hidden = !state.busy;
      cancel.disabled = state.phase === "cancelling";
      progress.hidden = !state.busy;
      if (state.months) { progress.max = state.months; progress.value = state.done; }
      else progress.removeAttribute("value");
      result.textContent = state.collecting ? "正在采集 N 站数据，暂停后可更新历史目录。" : (state.busy && state.months ? state.done + " / " + state.months + " 个月 · " : "") + state.message;
      result.classList.toggle("error", state.phase === "failed");
      if (state.busy || state.collecting) timer = setTimeout(() => run("status"), state.busy ? 900 : 3000);
    }
    async function run(action) {
      const key = ++serial;
      clearTimeout(timer);
      if (action !== "status") {
        update.disabled = cancel.disabled = true;
        result.classList.remove("error");
        result.textContent = action === "update" ? "正在启动目录更新…" : "正在请求取消…";
      }
      try {
        const state = action === "status"
          ? await fetch("/api/nh/status", {signal:AbortSignal.timeout(8000)}).then(async r => {
              if (!r.ok) throw Error();
              return r.json();
            })
          : await post(action);
        if (key === serial) display(state);
      } catch (error) {
        if (key !== serial) return;
        result.classList.add("error");
        result.textContent = action === "status" ? "暂时无法确认下载结果，正在重新连接…" : error.message;
        if (action === "status") timer = setTimeout(() => run("status"), 3000);
        else {
          update.disabled = false;
          cancel.disabled = false;
          if (!cancel.hidden) timer = setTimeout(() => run("status"), 1500);
        }
      }
    }
    update.onclick = () => run("update");
    cancel.onclick = () => run("cancel");
    display(status);
    if (location.hash === "#nh-directory") requestAnimationFrame(() => window.catalogWorkspace?.reveal($("nh-directory"),{scroll:true}));
  }

  function searchURL(item) {
    const base = (item.title || item.title_jpn || "").normalize("NFKC").trim();
    if (!base) return null;
    // Keep chapter numbers and subtitles. Remove event, circle and translation credits.
    const title = base.replace(/^\s*\((?:C\d{2,3}|COMIC1[^)]*)\)\s*/i, "")
      .replace(/\[[^\]]*\]/g, " ").replace(/[|｜].*$/, "").replace(/\s+/g, " ").trim() || base;
    const langs = item.tags.filter(t => /^language:(chinese|english|japanese)$/.test(t));
    const q = title.slice(0, 240) + (langs.length === 1 ? " " + langs[0] : "");
    return "https://nhentai.net/search/?" + new URLSearchParams({q});
  }

  async function checkDirectory() {
    clearTimeout(timer);
    if (target.value !== "nhentai.net") return;
    if (document.hidden || document.querySelector("dialog[open]")) {
      if (catalog.busy || catalog.collecting) timer = setTimeout(checkDirectory, 2500);
      return;
    }
    try {
      const r = await fetch("/api/nh/status", {signal:AbortSignal.timeout(8000)});
      if (!r.ok) throw Error();
      const state = await r.json();
      const changed = state.revision !== catalog.revision || state.available !== catalog.available ||
        (!state.collecting && (state.total !== catalog.total || catalog.collecting));
      updatePanel(state);
      if (changed) refreshPage();
    } catch {
      if (catalog.busy || catalog.collecting) timer = setTimeout(checkDirectory, 4000);
    }
  }

  function updatePanel(state) {
    if (!mode) return;
    clearTimeout(timer);
    catalog = state || {};
    const active = target.value === "nhentai.net";
    if (active && catalog.busy) timer = setTimeout(checkDirectory, 2500);
    else if (active && catalog.collecting) timer = setTimeout(checkDirectory, 15000);
    mode.parentElement.hidden = !active || !catalog.available;
    directory.hidden = !active;
    info.textContent = !active ? "" : !catalog.available
      ? (catalog.busy ? "正在下载目录，暂时按标题搜索。" : "没有可用目录，点击标题将搜索 N 站。")
      : mode.value === "search" ? "点击标题始终搜索 N 站。" : "有可靠匹配时直达，其余按标题搜索。点封面或书签可核对绑定。";
    directory.textContent = catalog.available || catalog.busy ? "管理 N 站目录" : "下载 N 站目录";
  }

  function setup(state, settings, actionToken, redraw, reload) {
    if (!target) return;
    token = actionToken;
    refreshPage = reload;
    target.disabled = false;
    const wrap = make("label", "nh-mode", "N 站跳转方式");
    mode = make("select", "");
    mode.id = "nh-mode";
    mode.title = "N 站跳转方式";
    mode.append(new Option("优先直达","auto"), new Option("始终搜索","search"));
    wrap.append(mode);
    target.parentElement.after(wrap);
    const panel = make("div", "nh-panel");
    notice = make("span", "nh-feedback");
    notice.setAttribute("role", "status");
    info = make("span", "");
    directory = make("a", "");
    directory.href = "/maintenance#nh-directory";
    panel.append(info, directory, notice);
    target.closest(".results-heading").after(panel);
    const choose = values => {
      target.value = values.site === "source" && $("search-view") ? "exhentai.org" : values.site;
      mode.value = values.mode;
    };
    let saved = settings || {site:target.value, mode:"auto"};
    choose(saved);
    updatePanel(state);
    target.onchange = mode.onchange = async () => {
      const values = {site:target.value, mode:mode.value};
      target.disabled = mode.disabled = true;
      notice.textContent = "正在保存打开方式…";
      notice.classList.remove("error");
      updatePanel(catalog);
      redraw();
      try {
        saved = await post("preferences", values);
        notice.textContent = "已保存 · " + target.selectedOptions[0].textContent +
          (values.site === "nhentai.net" && catalog.available ? " · " + mode.selectedOptions[0].textContent : "");
      } catch (error) {
        choose(saved);
        updatePanel(catalog);
        redraw();
        notice.textContent = error.message;
        notice.classList.add("error");
      } finally { target.disabled = mode.disabled = false; }
    };
    window.addEventListener("pageshow", e => { if (e.persisted) location.reload(); });
    document.addEventListener("visibilitychange", () => { if (!document.hidden) checkDirectory(); });
  }

  function destination(item, source) {
    if(item.gid<0 && item.nid){
      if(target?.value==="nhentai.net" && mode?.value==="search"){
        return {href:searchURL(item),label:"N 站 · 搜索",hint:"始终搜索",searchOnly:true};
      }
      return {href:"https://nhentai.net/g/"+item.nid+"/",label:"N 站 · 直达",hint:"N 站编号 "+item.nid};
    }
    if (!target || target.value !== "nhentai.net") {
      if (source && ["e-hentai.org","exhentai.org"].includes(target?.value)) {
        const url = new URL(source);
        url.hostname = target.value;
        source = url.href;
      }
      return {href:source};
    }
    const search = searchURL(item);
    const entry = item.nh || {};
    const direct = catalog.available && mode?.value === "auto" && (entry.override ?? entry.id);
    if (direct && Number.isSafeInteger(direct) && direct > 0) {
      return {href:"https://nhentai.net/g/"+direct+"/", label:entry.override ? "N 站 · 已绑定" : "N 站 · 直达", search,
        hint:(entry.override ? "手动绑定" : "自动匹配")+" · N 站编号 "+direct};
    }
    const reason = !catalog.available ? "未下载目录" : mode?.value === "search" ? "始终搜索" :
      entry.override === 0 ? "已停用此作品的直达" : entry.reason || "暂时无法匹配";
    return {href:search, search, label:search ? "N 站 · 搜索" : "缺少标题", hint:reason, searchOnly:true};
  }

  function decorate(card, item, dest, detail) {
    if(detail&&catalog.available&&item.gid<0&&item.nid&&window.matchReview){
      const area=make("div","single-cover"),progress=make("span","nh-feedback");
      progress.setAttribute("role","status");
      const find=window.matchReview.button("查看 E/EX 候选",async()=>{
        find.disabled=true;progress.textContent="正在查找两站关联…";progress.classList.remove("error");
        try{
          const matches=await window.catalogTrends.get("/api/cross/matches?kind=all&field=nid&q="+item.nid+"&limit=1");
          if(!matches.total)progress.textContent="本地暂无 E/EX 候选。";
          else if(matches.total===1){
            progress.textContent="已找到 1 部 E/EX 作品。";
            const gid=matches.items[0].gid;
            window.matchReview.open(gid,{nid:item.nid,previousBatch:recentEdits.get(gid),
              onChange:(text,batch)=>refreshChoices(gid,text,batch)});
          }else{
            const link=make("a","","查看 "+matches.total+" 部 E/EX 候选");
            link.href="/matches?nid="+item.nid;progress.replaceChildren(link);
          }
        }catch(e){progress.classList.add("error");progress.textContent=e.message}
        finally{find.disabled=false}
      });
      area.append(find,progress);card.querySelector(".saved-content").append(area);
    }
    if(detail && item.nid && item.native && (!item.native.has_cover || item.display_site!=="nh")){
      const area=make("div","single-cover"),btn=make("button","button secondary",
        item.native.has_cover?"查看 N 站封面":"获取这部作品的 N 站封面");
      const result=make("span","nh-feedback");
      btn.type="button";result.setAttribute("role","status");
      const nid=item.nid;
      btn.onclick=async()=>{
        btn.disabled=true;
        result.classList.remove("error");
        result.textContent="正在读取 N 站缩略图…";
        try{
          if(!item.native.has_cover)await post("thumbnail",{id:nid});
          item.native.has_cover=true;
          const url="/api/nh/cover/"+nid;
          const image=new Image();
          image.src=url;
          await image.decode();
          const reply=await fetch(url+"/status",{cache:"no-store",signal:AbortSignal.timeout(8000)});
          if(!reply.ok)throw Error("封面结果暂时无法确认，请稍后重试。");
          const status=await reply.json();
          if(status.status!=="ok")throw Error(status.blocked?"图片服务器要求等待，请稍后重试。":"图片下载失败，请检查网络代理后重试。");
          if(!area.isConnected)return;
          const cover=area.closest(".detail-intro")?.querySelector(".saved-cover");
          cover?.querySelector("img")?.replaceWith(image);
          cover?.querySelector(".cover-test-link")?.remove();
          if(item.display_site==="nh"){
            item.cover_path=url;
            for(const img of document.querySelectorAll('.saved-card[data-gid="'+item.gid+'"] .saved-cover img')){
              img.dataset.coverPath=url;img.src=url;
            }
          }
          result.textContent="N 站封面已载入。";
          btn.hidden=true;
        }catch(e){
          result.textContent=e instanceof TypeError||e.name==="TimeoutError"?"连接中断，结果暂时无法确认。":
            e.name==="EncodingError"?"缩略图无法显示，请检查网络后重试。":e.message;
          result.classList.add("error");
        }finally{btn.disabled=false}
      };
      area.append(btn,result);card.querySelector(".saved-content").append(area);
    }
    if (detail && item.gid>0 && catalog.available && item.nh && !dest.search) {
      dest={...dest,search:searchURL(item)};
    }
    if (!dest.label && !dest.search) return;
    const tag = make("span", "nh-tag", dest.label);
    tag.title = dest.hint;
    tag.classList.toggle("direct", !dest.searchOnly);
    if(dest.label && item.gid>0) (card.querySelector(".book-metrics") || card.querySelector(".saved-card-head")).append(tag);
    if (!detail || !catalog.available || !item.nh || !dest.search) return;
    const box = make("div", "nh-binding");
    const note = make("span", "nh-match");
    const search = make("a", "", "在 N 站搜索 ↗");
    search.href = dest.search;
    search.target = "_blank";
    search.rel = "noopener noreferrer";
    const input = make("input", "");
    input.type = "text";
    input.placeholder = "N 站编号或作品链接";
    input.setAttribute("aria-label",input.placeholder);
    input.maxLength = 180;
    const save = make("button","button secondary","绑定");
    const block = make("button","button secondary","仅搜索");
    const reset = make("button","button secondary","恢复自动");
    const status = make("div", "nh-feedback");
    status.setAttribute("role","status");
    const entry = item.nh;
    function show() {
      const nid = entry.override ?? entry.id;
      note.textContent = entry.override === 0 ? "此作品仅搜索" : nid ?
        (entry.override ? "已绑定" : "自动匹配")+" · N 站编号 "+nid : entry.reason;
      block.hidden = entry.override === 0;
      reset.hidden = entry.override == null;
      input.value = "";
      if (mode.value === "search") note.textContent += " · 当前始终搜索";
    }
    async function change(id) {
      const controls = [input,save,block,reset];
      controls.forEach(el=>el.disabled=true);
      status.classList.remove("error");
      status.textContent = "正在保存…";
      try {
        const saved = await post("bind", {gid:item.gid,id});
        if(saved.batch)recentEdits.set(item.gid,saved.batch);
        if(saved.summary){
          delete entry.id;delete entry.override;
          Object.assign(entry,saved.summary.nh);
          Object.assign(item,{native:saved.summary.native,nid:saved.summary.nid,
            reading_state:saved.summary.reading_state,nh_favorites:saved.summary.favorites,
            match_mode:saved.summary.match_mode});
          box.dispatchEvent(new CustomEvent("catalog:edition-changed",{bubbles:true}));
        }else if (id === null) delete entry.override;
        else entry.override = id;
        show();
        // Keep the open drawer and the original list card in sync without losing the current selection.
        const next = destination(item,item.source_url);
        for (const el of document.querySelectorAll('[data-nh-gid="'+item.gid+'"]')) {
          if(next.href) el.href = next.href;
          el.title = el.textContent + (next.hint ? " · " + next.hint : "");
          const badge = el.closest(".saved-card,.detail-intro")?.querySelector(".nh-tag");
          if (badge) {
            badge.textContent = next.label;
            badge.title = next.hint;
            badge.classList.toggle("direct",!next.searchOnly);
          }
        }
        const dialog=box.closest("dialog");
        const refresh=()=>{
          refreshPage?.();
          document.dispatchEvent(new Event("catalog:binding"));
        };
        if(dialog?.open){
          if(!dialog.dataset.refreshOnClose){
            dialog.dataset.refreshOnClose="1";
            dialog.addEventListener("close",()=>{
              const manual=dialog.dataset.refreshOnClose==="manual";
              delete dialog.dataset.refreshOnClose;
              if(!manual)refresh();
            },{once:true});
          }
          const trend=dialog.querySelector(".inline-trend");
          if(trend)window.catalogTrends.inline(trend,item);
          if(saved.summary){
            const count=dialog.querySelector(".saved-count"),current=count?.querySelector(".native-value");
            if(saved.summary.nid){
              const reading=current||make("span","native-value");
              reading.textContent="N 站收藏 "+(saved.summary.favorites?.toLocaleString()??"—");
              reading.title="N 站 #"+saved.summary.nid;
              if(!current)count?.append(reading);
            }else current?.remove();
            const direct=dialog.querySelector('.saved-footer-actions a[href^="https://nhentai.net/g/"]');
            if(direct)direct.remove();
            dialog.querySelector(".single-cover")?.remove();
          }
        }else refresh();
        status.textContent = saved.notice || (id === null ? "已恢复自动匹配。" : id ? "已保存绑定。" : "已取消直达，此作品将按标题搜索。");
      } catch (e) {
        status.textContent = e.message;
        status.classList.add("error");
      } finally { controls.forEach(el=>el.disabled=false); }
    }
    save.onclick = () => {
      const match = input.value.trim().match(/^(?:https:\/\/nhentai\.net\/g\/([1-9]\d{0,11})\/?|([1-9]\d{0,11}))$/i);
      if (!match) {
        status.textContent = "请输入正整数编号或完整的 N 站作品链接。";
        status.classList.add("error");
        return;
      }
      change(Number(match[1] || match[2]));
    };
    block.onclick = () => change(0);
    reset.onclick = () => change(null);
    const review=window.matchReview.button("对比与纠错",()=>{
      window.matchReview.open(item.gid,{nid:item.nid,previousBatch:recentEdits.get(item.gid),
        onChange:(text,batch)=>refreshChoices(item.gid,text,batch)});
    });
    const all=make("a","","审核中心");
    all.href="/matches?gid="+item.gid;
    box.append(note, search, review, all, input, save, block, reset, status);
    show();
    card.querySelector(".saved-content").append(box);
  }
  window.nhLinks = {setup, setupMaintenance, updatePanel, destination, decorate};
})();
