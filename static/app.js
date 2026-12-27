"use strict";
const $ = id => document.getElementById(id);
const number = value => Number(value).toLocaleString("zh-CN");
let tags = [], excludeTags = [], blacklistTags = [], suggestions = [], activeSuggestion = -1, suggestionTimer, suggestionRequest, suggestionKind = "include";
let searchRequest, responseData, submittedFilters;
let folderScope="";
const selection=window.libraryTools.selection($("search-selection"),()=>{
  if(folderScope&&responseData)search(responseData.page,false,false);
});
document.addEventListener("catalog:folders-changed",()=>{
  if(folderScope&&responseData)search(responseData.page,false,false);
});
let catalogActionToken = "", blacklistBusy = false;
let excludeSet = "";
const bulk = window.tagExclusions;
const searchViews=["minimal","compact","extended","thumbnails"];
let searchView="thumbnails";
const formCategory=window.galleryCards.categoryFilter($("category"),"作品分类");
const searchCategory=window.galleryCards.categoryFilter($("search-category"));
const tagLabels = new Map();
const dualFields = ["ex_min","ex_max","nh_min","nh_max","matching",
  "ex_updated","ex_from","ex_to","nh_updated","nh_from","nh_to"];
function dateVisibility() {
  let any = false;
  for(const key of ["ex","nh"]){
    const custom = $(key+"_updated").value==="custom";
    $(key+"_dates").hidden=!custom;
    for (const suffix of ["_from","_to"]) $(key+suffix).disabled=!custom;
    any ||= custom;
  }
  $("read-date-note").hidden=!any;
}
function dateError() {
  for (const [key,label] of [["ex","E/EX"],["nh","N 站"]]) {
    if ($(key+"_updated").value!=="custom") continue;
    const a=$(key+"_from").value,b=$(key+"_to").value;
    if(!a&&!b) return label+" 请至少选一个日期。";
    if(a&&b&&a>b) return label+" 结束日期不能早于开始日期。";
  }
  return "";
}
for(const key of ["ex","nh"]) $(key+"_updated").oninput=dateVisibility;
const site = () => $("search-form").elements.site.value;
const chooseSite = value => {
  const input = [...$("search-form").elements.site].find(el => el.value === value);
  (input || $("search-form").elements.site[0]).checked = true;
  siteNote();
};
const changesScope = params => params.has("folder") || params.has("complete") || params.has("site") || dualFields.some(k=>params.has(k));
const crossFilter = params => changesScope(params) ||
  ["nh_favorites","nh_favorites_asc","nh_posted","ex_posted","favorites_asc"].includes(params.get("sort"));
let indexInfo = {};
document.addEventListener("catalog:binding",dashboard);
function overviewUnavailable() {
  $("index-state").textContent = "暂时无法读取匹配状态 · 查看详情";
  for (const key of ["ex","nh"]) $(key+"-coverage").textContent = "统计暂不可用，仍可进入采集管理。";
  $("pair-summary").textContent = "无法确认，请刷新后重试。";
}
function siteNote() {
  const hint = $("site-note");
  const active = site() !== "ex";
  hint.hidden = !active;
  hint.replaceChildren();
  if (!active) return;
  if (!indexInfo.ready) {
    const link = element("a","",indexInfo.nh_total ? "查看索引进度" : "准备 N 站目录");
    link.href = indexInfo.nh_total ? "/matches" : "/nh-collector";
    hint.append(indexInfo.nh_total ? "跨站索引正在准备中。 " : "本机尚无可检索的 N 站目录。 ",link);
  } else hint.textContent = ({
    all:"可靠匹配的同一版本合并展示，其余作品分别保留。",
    both:"仅显示自动确认或手动绑定的同一版本。",
    nh:"使用 N 站原标题、标签和封面。未匹配的作品也能标记阅读状态。",
    ex_only:"尚未找到对应的 N 站版本，不代表 N 站没有收录。",
    nh_only:"尚未找到对应的 E/EX 版本，不代表 E/EX 没有收录。"
  })[site()];
}
function readDual(params) {
  folderScope=params.get("folder")||"";
  $("folder-scope").hidden=!folderScope;
  $("folder-scope").querySelector("strong").textContent=folderScope?"收藏夹范围 · #"+folderScope:"";
  chooseSite(params.get("site") || "ex");
  $("complete-only").checked=params.get("complete")==="1";
  for (const k of dualFields) $(k).value = params.get(k) || (k==="matching" ? "any" : "");
  dateVisibility();
}
async function dashboard() {
  try {
    const r = await fetch("/api/cross/status");
    if (!r.ok) throw Error();
    const s = indexInfo = await r.json();
    $("index-state").textContent = s.busy ? "正在建索引 · 查看进度" :
      s.ready ? "已匹配 " + number(s.matched) + " 部 ↗" : "查看跨站匹配 ↗";
    for (const key of ["ex","nh"]) {
      const total = s[key+"_total"], known = s[key+"_known"], updated = s[key+"_updated"];
      $(key+"-size").textContent = total ? number(total)+" 部" : "尚未安装";
      const pct = total ? Math.min(100,100*known/total) : 0;
      $(key+"-coverage").textContent = total ? "已知收藏数 "+number(known)+" 部 · "+pct.toFixed(1)+"%" : "可从历史目录、采集或订阅开始";
      $(key+"-meter").value = pct;
      $(key+"-last").textContent = updated ? "最近读数 "+date(updated) : "进入采集管理";
    }
    $("matched-size").textContent = s.ready ? number(s.matched)+" 部" : s.busy ? "正在核对" : "尚未就绪";
    $("pair-summary").textContent = s.ready ? "自动 "+number(s.automatic)+" · 手动 "+number(s.manual)+" · 待确认 "+number(s.pending) : s.message;
    $("pair-meter").value = s.nh ? 100*s.matched/s.nh : 0;
    $("pair-last").textContent = s.nh ? "N 站匹配率 "+(100*s.matched/s.nh).toFixed(1)+"%" : "管理跨站对应关系";
    siteNote();
    if (s.busy || s.nh_total && s.phase==="idle") setTimeout(dashboard,2500);
  } catch { overviewUnavailable(); }
}
$("site-filter").addEventListener("change",()=>{
  siteNote(); hideSuggestions(); suggestions=[]; renderTags();
  window.collectorUI?.invalidatePreview();
  if (submittedFilters || tags.length || $("title-input").value || $("tag-input").value || $("minimum").value) search(1,true);
});

function rememberLabels(labels = {}) {
  Object.entries(labels).forEach(([key, value]) => tagLabels.set(key, value));
}
function tagName(tag) {
  const label = tagLabels.get(tag);
  return label?.translated ? `${label.namespace_name}：${label.name}` : tag;
}
async function loadLabels(values) {
  const needed = [...new Set(values)].filter(tag => !tagLabels.has(tag)).slice(0,24);
  if (!needed.length) return;
  const query = new URLSearchParams();
  needed.forEach(tag => query.append("tag", tag));
  try {
    const response = await fetch(`/api/tag-labels?${query}`);
    if (!response.ok) return;
    rememberLabels((await response.json()).labels);
    renderTags();
  } catch (error) { /* English tags remain usable without translations. */ }
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}
function date(timestamp) {
  if (!timestamp) return "日期未知";
  return new Intl.DateTimeFormat("zh-CN", {timeZone:"Asia/Hong_Kong",year:"numeric",month:"2-digit",day:"2-digit"}).format(new Date(timestamp * 1000)).replaceAll("/", "-");
}
function message(text = "") {
  $("message").textContent = text;
  $("message").hidden = !text;
}
function tagUI(kind) {
  return kind === "exclude"
    ? {input:"exclude-tag-input", list:"exclude-suggestions", field:"exclude-tag-field", values:excludeTags, opposite:tags}
    : {input:"tag-input", list:"suggestions", field:"tag-field", values:tags, opposite:excludeTags};
}
function hideSuggestions(kind) {
  for(const value of kind ? [kind] : ["include","exclude"]){
    const config = tagUI(value);
    $(config.list).hidden = true;
    $(config.input).setAttribute("aria-expanded", "false");
    $(config.input).removeAttribute("aria-activedescendant");
  }
  activeSuggestion = -1;
}
function chips(values, removeTag, blacklist = false) {
  return values.map(tag => {
    const chip = element("span", `tag-chip${blacklist ? " blacklist-chip" : ""}`);
    chip.append(element("span", "", tagName(tag)));
    chip.title=tag;
    const remove = element("button", "", "×");
    remove.type = "button";
    remove.setAttribute("aria-label", `移除标签 ${tagName(tag)} ${tag}`);
    remove.onclick = () => removeTag(tag);
    chip.append(remove);
    return chip;
  });
}
function renderQueryInfo() {
  const extra = [$("title-input").value && "标题："+$("title-input").value,
    excludeSet && bulk.label(excludeSet),
    ...(excludeTags.length > 12 ? ["排除 " + number(excludeTags.length) + " 个标签"] : excludeTags.map(t=>"排除："+tagName(t))),
    ...["ex","nh"].map(prefix=>{
      const low = $(prefix+"_min").value, high = $(prefix+"_max").value;
      return (low || high) && (prefix==="ex"?"E/EX":"N 站")+" 收藏 "+(low||"0")+"–"+(high||"不限");
    }),
    ...["ex","nh"].map(key=>{
      const mode=$(key+"_updated");
      if(!mode.value)return "";
      if(mode.value==="unmatched")return mode.selectedOptions[0].textContent;
      return (key==="ex"?"E/EX":"N 站")+" "+(mode.value==="custom"
        ? ($(key+"_from").value||"不限")+"～"+($(key+"_to").value||"不限")
        : mode.selectedOptions[0].textContent);
    }),
    $("matching").value!=="any" && $("matching").selectedOptions[0]?.textContent,
    $("include-inactive").checked && "含历史版本",!$("use-tag-blacklist").checked && "未应用黑名单"].filter(Boolean);
  $("open-filter").classList.toggle("active",!!extra.length);
  const input=$("minimum"), rating=Number(input.value);
  if (!input.validity.valid) extra.unshift("最低评分请填 0 至 5，最多两位小数。");
  else if (rating && site()==="nh_only") extra.unshift("N 站未匹配作品没有 E/EX 评分，清空最低评分后可查看。");
  else if (rating!==Number(submittedFilters?.get("min_rating")||0)) {
    extra.unshift(rating ? `E/EX 平均评分 ≥ ${rating} 分，隐藏无评分作品。点击「搜索」应用。` : "点击「搜索」取消评分限制。");
  }
  $("query-info").classList.toggle("error",!input.validity.valid);
  $("query-info").textContent=extra.join(" · ");
  $("query-info").hidden=!extra.length;
}
$("minimum").oninput=renderQueryInfo;
function renderTags() {
  document.querySelectorAll("[data-example]").forEach(b=>b.setAttribute("aria-pressed",String(tags.includes(b.dataset.example))));
  renderQueryInfo();
  $("selected-tags").replaceChildren(...chips(tags, tag => {
    tags = tags.filter(value => value !== tag); renderTags(); window.collectorUI?.invalidatePreview();
  }));
  $("selected-exclude-tags").replaceChildren(...chips(excludeTags, tag => {
    excludeTags = excludeTags.filter(value => value !== tag); renderTags(); window.collectorUI?.invalidatePreview();
  }));
  if (excludeSet) $("selected-exclude-tags").prepend(bulk.chip(excludeSet, () => {
    excludeSet = ""; renderTags(); window.collectorUI?.invalidatePreview();
  }));
  $("blacklist-tags").replaceChildren(...(blacklistTags.length
    ? chips(blacklistTags, tag => updateBlacklist(blacklistTags.filter(value => value !== tag)), true)
    : [element("span", "blacklist-empty", "黑名单为空")]));
  $("save-excluded-blacklist").disabled = blacklistBusy || (!excludeTags.length && !excludeSet) || !catalogActionToken;
}
function addTag(value, kind = "include") {
  const config = tagUI(kind);
  value = value.trim().toLowerCase().replace(/\$$/, "");
  if (!value) return;
  if (config.opposite.includes(value)) { message(`同一个标签不能同时包含和排除：${tagName(value)}。`); return; }
  if (kind === "include" && config.values.length >= 12 && !config.values.includes(value)) { message("最多同时包含 12 个标签。"); return; }
  if (!config.values.includes(value)) config.values.push(value);
  window.collectorUI?.invalidatePreview();
  $(config.input).value = "";
  clearTimeout(suggestionTimer);
  suggestionRequest?.abort();
  hideSuggestions(kind);
  renderTags();
  loadLabels([value]);
  $(config.input).focus();
}
async function suggest(kind) {
  const config = tagUI(kind);
  if(suggestionKind!==kind)hideSuggestions(suggestionKind);
  suggestionKind = kind;
  suggestionRequest?.abort();
  const query = $(config.input).value.trim();
  if (!query) { hideSuggestions(kind); return; }
  const request = new AbortController();
  suggestionRequest = request;
  try {
    const response = await fetch(window.tagSuggestions.url(query)+"&site="+site(), {signal:request.signal});
    if (!response.ok) throw new Error("标签建议读取失败");
    const data = await response.json();
    if (request.signal.aborted || query !== $(config.input).value.trim()) return;
    rememberLabels(data.labels);
    renderTags();
    suggestions = data.items.filter(tag => !config.values.includes(tag));
    activeSuggestion = -1;
    $(config.list).replaceChildren(...suggestions.map((tag, index) => {
      const item = window.tagSuggestions.option(tag, tagLabels.get(tag));
      item.id = `${kind}-suggestion-${index}`;
      item.onpointerdown = event => { event.preventDefault(); addTag(tag, kind); };
      return item;
    }));
    $(config.list).hidden = !suggestions.length;
    $(config.input).setAttribute("aria-expanded", String(Boolean(suggestions.length)));
  } catch (error) {
    if (!request.signal.aborted) {
      hideSuggestions(kind);
      message("标签建议读取失败，请重试或输入完整标签。");
    }
  }
}
function configureTagInput(kind) {
  const config = tagUI(kind);
  const input = $(config.input);
  input.oninput = () => {
    clearTimeout(suggestionTimer);
    suggestionRequest?.abort();
    hideSuggestions();
    suggestionTimer = setTimeout(() => suggest(kind), 180);
  };
  input.addEventListener("suggestionschange", () => {
    clearTimeout(suggestionTimer);
    hideSuggestions();
    suggestions = [];
    suggest(kind);
  });
  input.onfocus = () => { if ($(config.list).hidden && input.value.trim()) input.oninput(); };
  $(config.input).onkeydown = event => {
    const open = suggestionKind === kind && !$(config.list).hidden && suggestions.length;
    if ((event.key === "ArrowDown" || event.key === "ArrowUp") && open) {
      event.preventDefault();
      activeSuggestion = (activeSuggestion + (event.key === "ArrowDown" ? 1 : -1) + suggestions.length) % suggestions.length;
      [...$(config.list).children].forEach((item, index) => item.setAttribute("aria-selected", String(index === activeSuggestion)));
      $(config.input).setAttribute("aria-activedescendant", `${kind}-suggestion-${activeSuggestion}`);
      $(config.list).children[activeSuggestion].scrollIntoView({block:"nearest"});
    } else if (event.key === "Enter" && !event.isComposing && $(config.input).value.trim()) {
      if(kind==="include" && !(open && activeSuggestion>=0))return;
      event.preventDefault();
      addTag(open && activeSuggestion >= 0 ? suggestions[activeSuggestion] : $(config.input).value, kind);
    } else if (event.key === "Escape") hideSuggestions(kind);
  };
}
configureTagInput("include");configureTagInput("exclude");
document.addEventListener("pointerdown", event => {
  if (!$("tag-field").contains(event.target) && !$("exclude-tag-field").contains(event.target)) hideSuggestions();
});
document.querySelectorAll("[data-example]").forEach(button => button.onclick = () => addTag(button.dataset.example));

async function updateBlacklist(values, clearTemporary = false) {
  if (blacklistBusy || !catalogActionToken) return;
  blacklistBusy = true;renderTags();
  $("blacklist-status").classList.remove("error");
  $("blacklist-status").textContent = "正在保存黑名单…";
  try {
    const response = await fetch("/api/preferences", {method:"POST",headers:{"Content-Type":"application/json","X-Catalog-Token":catalogActionToken},body:JSON.stringify({tag_blacklist:values,exclude_set:clearTemporary ? excludeSet : ""})});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "黑名单保存失败。");
    rememberLabels(data.tag_labels);blacklistTags=[...data.tag_blacklist];
    if(clearTemporary){excludeTags=[];excludeSet="";}
    $("blacklist-status").textContent = `已保存 ${number(blacklistTags.length)} 个黑名单标签，今后的搜索会默认排除。`;
    renderTags();window.collectorUI?.invalidatePreview();
    if(submittedFilters)await search(1,true);
  } catch(error) {
    $("blacklist-status").textContent=error.message==="Failed to fetch"?"无法连接本地服务，黑名单没有保存。":error.message;
    $("blacklist-status").classList.add("error");
  } finally {blacklistBusy=false;renderTags();}
}
$("save-excluded-blacklist").onclick=()=>updateBlacklist([...new Set([...blacklistTags,...excludeTags])],true);
$("use-tag-blacklist").onchange=()=>{window.collectorUI?.invalidatePreview();};

function typedTag(raw){
  if(raw.includes(":"))return raw;
  if(suggestionKind==="include")return suggestions.find(tag=>tagLabels.get(tag)?.name===raw);
  return "";
}
function filters() {
  const params = new URLSearchParams();
  if(folderScope)params.set("folder",folderScope);
  const minimum=Number($("minimum").value);
  if(site()!=="ex" || (!minimum && !tags.length && !$("title-input").value.trim() && !$("tag-input").value.trim())) params.set("site",site());
  for(const key of dualFields) if(!$(key).disabled && $(key).value && $(key).value!=="any") params.set(key,$(key).value);
  tags.forEach(tag => params.append("tag", tag));
  params.set("tag_mode", $("tag-mode").value);
  if (excludeSet) params.set("exclude_set", excludeSet);
  excludeTags.forEach(tag => params.append("exclude_tag", tag));
  if(!$("use-tag-blacklist").checked)params.set("use_blacklist","0");
  const title = $("title-input").value.trim();
  if (title) params.set("title", title);
  params.set("sort", $("sort").value);
  formCategory.write(params);
  if(minimum)params.set("min_rating",String(minimum));
  if ($("include-inactive").checked) params.set("include_inactive", "1");
  if ($("complete-only").checked) params.set("complete", "1");
  return params;
}
window.tagSuggestions.connectBrowser("search", () => {
  const params = filters();
  const raw = $("tag-input").value.trim();
  if (raw) {
    const match = typedTag(raw);
    if (match) params.append("tag", match);
    else params.set("title", raw);
  }
  const exclude = $("exclude-tag-input").value.trim();
  if (exclude) params.append("exclude_tag", exclude);
  return params;
});
function setBusy(busy) {
  $("search-button").disabled = busy||Boolean(window.catalogMaintenanceActive)||Boolean(window.catalogStopped);
  $("results").setAttribute("aria-busy", String(busy));
  $("previous").disabled = busy || !responseData || responseData.page <= 1;
  $("next").disabled = busy || !responseData || responseData.page >= responseData.pages;
  $("jump-page").disabled = busy;
  window.collectorUI?.updateControls();
}
async function search(page = 1, fresh = true, updateHistory = true) {
  if(window.catalogStopped){message("服务已停止，请双击启动搜索后刷新页面。");return;}
  if(window.catalogMaintenanceActive){message("正在切换作品目录，请维护完成后再搜索。");return;}
  if (fresh) {
    if (!$("minimum").reportValidity()) return;
    const raw=$("tag-input").value.trim();
    if(raw){
      const match=typedTag(raw);
      if(match){
        addTag(match||raw);
        if($("tag-input").value.trim())return;
      }else{
        $("title-input").value=raw;
        $("tag-input").value="";
      }
    }
    if ($("exclude-tag-input").value.trim()) addTag($("exclude-tag-input").value,"exclude");
    if($("exclude-tag-input").value.trim())return;
    searchCategory.set(formCategory.selected());
    submittedFilters = filters();
    renderTags();
  }
  if (!submittedFilters) return;
  if(fresh)selection.reset(true);
  resetStream();
  $("search-browse").hidden=true;
  if(updateHistory)rememberPosition();
  searchRequest?.abort();
  const request = new AbortController();
  searchRequest = request;
  const params = new URLSearchParams(submittedFilters);
  params.set("page", String(page));
  message(); hideSuggestions(); setBusy(true);
  $("filter-feedback").hidden=true;
  $("start-dashboard").hidden=true;
  $("favorite-coverage").hidden=true;
  $("pagination").hidden = true;
  $("results-heading").textContent="搜索结果";
  $("results-summary").textContent = "正在检索全部匹配记录…";
  $("results").replaceChildren(element("div", "loading", "正在查询本地资料库，请稍候…"));
  try {
    await catalogReady;
    if (request.signal.aborted) return;
    await bulk.pack(params, catalogActionToken, request.signal);
    if (request.signal.aborted) return;
    const response = await fetch(`/api/search?${params}`, {
      signal:request.signal, headers:{"X-Search-View":"page"}
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "搜索失败，请重试。");
    if (request.signal.aborted) return;
    rememberLabels(data.tag_labels);
    const searchedTags = submittedFilters.getAll("tag");
    if (tags.length === searchedTags.length && tags.every((tag,index) => tag === searchedTags[index])) {
      tags = [...data.tags];
    }
    const searchedExcluded = submittedFilters.getAll("exclude_tag");
    if (excludeSet === (submittedFilters.get("exclude_set") || "") && excludeTags.length === searchedExcluded.length && excludeTags.every((tag,index) => tag === searchedExcluded[index])) {
      excludeTags = [...data.exclude_tags];
      excludeSet = params.get("exclude_set") || "";
    }
    renderTags();
    params.delete("tag");
    params.delete("exclude_tag");
    data.tags.forEach(tag => params.append("tag", tag));
    data.exclude_tags.forEach(tag => params.append("exclude_tag", tag));
    submittedFilters = new URLSearchParams(params);
    submittedFilters.delete("page");
    responseData = data;
    firstLoaded=data.page;
    if(data.folder_name)$("folder-scope").querySelector("strong").textContent="仅搜索「"+data.folder_name+"」";
    renderResults();
    if (data.coverage_pending) loadCoverage(data, request);
    params.set("page", String(data.page));
    if (updateHistory) pushSearch(params);
    saveSearchSession();
    if (updateHistory && (fresh || data.page===1)) rememberSearch(submittedFilters);
  } catch (error) {
    if (request.signal.aborted || error.name === "AbortError") return;
    responseData = null;
    $("results").replaceChildren();
    $("favorite-coverage").hidden=true;
    $("results-summary").textContent = "本次查询未完成";
    message(error.message === "Failed to fetch" ? "本地服务连接已中断，请重新双击启动搜索。" : error.message);
  } finally { if (searchRequest === request) setBusy(false); }
}
async function loadCoverage(data, request) {
  if (request.signal.aborted || responseData !== data) return;
  data.coverage_error = "";
  renderCoverage(data);
  try {
    const headers = data.read_at ? {"X-Search-Time":String(data.read_at)} : {};
    const r = await fetch("/api/search/coverage?"+submittedFilters, {signal:request.signal,headers});
    const stats = await r.json();
    if (request.signal.aborted || responseData !== data) return;
    if (r.status === 503) throw Error("统计超时或资料库正忙，请稍后重试。");
    if (!r.ok) throw Error(stats.error || "未收到统计结果。");
    if (stats.coverage_stale || stats.total !== data.total || (data.read_version && data.read_version!==stats.read_version)) {
      data.coverage_stale = true;
      throw Error("采集数据或匹配关系已变化，请刷新当前列表。");
    }
    if (!stats.favorite_coverage || !stats.favorite_rating_ratio_coverage) throw Error("未收到完整统计。");
    data.favorite_coverage = stats.favorite_coverage;
    data.favorite_rating_ratio_coverage = stats.favorite_rating_ratio_coverage;
    data.coverage_pending = false;
  } catch (error) {
    if (request.signal.aborted) return;
    data.coverage_error = error.message === "Failed to fetch" || error instanceof SyntaxError
      ? "连接中断，暂时无法确认统计结果。" : error.message;
  }
  if (!request.signal.aborted && responseData === data) renderCoverage(data);
}
function renderCoverage(data) {
  const note = $("favorite-coverage");
  const coverage=data.favorite_coverage;
  note.hidden = !(coverage || data.coverage_pending);
  if (data.coverage_error) {
    const retry = element("button","button secondary small",data.coverage_stale?"刷新列表":"重试统计");
    retry.type="button";
    retry.onclick=()=>data.coverage_stale?search(data.page,false,false):loadCoverage(data,searchRequest);
    note.replaceChildren("收藏数统计未完成。"+data.coverage_error+" ",retry);
  } else if (data.coverage_pending) {
    note.textContent="正在统计收藏数覆盖率，可以继续浏览或翻页。";
  }
  if (coverage?.nh_known!=null) {
    note.textContent =
      "已知收藏数 · E/EX "+number(coverage.known)+" 部 · N 站 "+number(coverage.nh_known)+" 部。未知值排在最后，收藏数 0 参与排序。";
  } else if (coverage) {
    note.textContent=`收藏数已获取 ${number(coverage.known)} / ${number(coverage.total)} 条 · 最近 ${coverage.fresh_days} 天采集 ${number(coverage.fresh)} 条。`+(coverage.complete?"已覆盖本次搜索的全部匹配记录。":"收藏排名仅覆盖已采集部分，未知值排在最后。");
    note.textContent+=` 收藏/评分可评级 ${number(data.favorite_rating_ratio_coverage.known)} / ${number(data.total)} 条（至少 20 人评分）。`;
  }
}
function renderResults() {
  document.dispatchEvent(new Event("catalog:filters-changed"));
  const data = responseData;
  if (!data) return;
  window.nhLinks.updatePanel(data.nh_catalog);
  renderCoverage(data);
  window.collectorUI?.updateControls();
  $("search-browse").hidden=!data.total&&!folderScope;
  $("search-browse").querySelector(".browse-mode").hidden=!data.total;
  const excludedCount=data.exclude_count;
  $("results-summary").textContent = `共 ${number(data.total)} 条匹配记录 · ${(data.elapsed_ms/1000).toFixed(2)} 秒 · ${data.include_inactive ? "包含历史及不可见记录" : "已排除移除、隐藏及旧版本"}${excludedCount?` · 排除 ${number(excludedCount)} 个标签`:""}`;
  if(submittedFilters?.has("complete"))$("results-summary").textContent+=" · 仅资料完整";
  const minimum=submittedFilters.get("min_rating");
  if(minimum)$("results-summary").textContent+=" · E/EX 平均评分 ≥ "+minimum+" 分";
  if (!data.total) {
    selection.update([],folderScope);
    const empty = element("div", "empty-state");
    empty.append(element("h3", "", "没有找到符合条件的作品"), element("p", "", minimum
      ? "试着降低或清空最低评分后再搜索。没有 E/EX 平均评分的作品不会出现在筛选结果中。"
      : "试着调整标签匹配方式、移除标题关键词，或包含历史记录后重新搜索。"));
    $("results").replaceChildren(empty);
    $("pagination").hidden = true;
    return;
  }
  const list=element("div",`saved-list view-${searchView}`);
  for(const item of data.items)list.append(searchCard(item,data));
  $("results").replaceChildren(list);
  refreshRange();
  setBusy(false);
}
function searchCard(item,data){
    const card=window.galleryCards.render({
      ...item,metadata_available:true,checked_at:item.favorite_checked_at,source:item.favorite_source,
      source_url:item.gallery_path?`https://${$("link-target").value==="e-hentai.org"?"e-hentai.org":"exhentai.org"}${item.gallery_path}`:null,
    },{
      view:searchView,tags:data.tags,labels:tagLabels,collectorIdentity:data.collector_identity,
      selected:selection.selected,onSelect:selection.onSelect,
      onState:async ([gid],state)=>{
        const response=await fetch("/api/search/mark",{method:"POST",headers:{"Content-Type":"application/json","X-Catalog-Token":catalogActionToken},body:JSON.stringify({gid,state})});
        const result=await response.json();
        if(!response.ok)throw new Error(result.error||"保存失败");
        item.reading_state=result.state;
        return result;
      },
      tagHint:"点击添加搜索标签",
      onTag:tag=>{addTag(tag);$("search-title").scrollIntoView({block:"start",behavior:"smooth"});},
    });
    card.classList.add("search-card");
    return card;
}
function refreshRange(){
  const data=responseData;
  selection.update(data.items,folderScope);
  $("pagination").hidden = false;
  $("page-range").textContent = `显示 ${number((firstLoaded-1)*data.limit+1)}–${number((firstLoaded-1)*data.limit+data.items.length)} / ${number(data.total)} 条`;
  $("page-input").value = data.page;
  $("page-input").max = data.pages;
  $("page-total").textContent = `/ ${number(data.pages)} 页`;
  streamState();
}
// Keep five pages of cards live. Selection keys survive window shifts; old requests never append to new queries.
const streamSwitch=$("auto-scroll"),more=$("more-results"),moreText=more.querySelector("span"),moreButton=more.querySelector("button");
let firstLoaded=1,streamRequest=null,streamError=false;
function restoreStreamSwitch(){
  try{streamSwitch.checked=localStorage.getItem("catalog-continuous")==="1"}catch{}
}
restoreStreamSwitch();
// Browser history can restore the original checkbox state after the scripts run.
window.addEventListener("pageshow",()=>requestAnimationFrame(()=>{
  const before=streamSwitch.checked;
  restoreStreamSwitch();
  if(responseData&&before!==streamSwitch.checked)streamState();
}));
const streamObserver=new IntersectionObserver(entries=>{
  if(entries.some(e=>e.isIntersecting)&&!streamError&&!document.body.classList.contains("collecting-page"))loadMore();
},{rootMargin:"0px 0px 350px"});
function resetStream(){
  streamRequest?.abort();streamRequest=null;streamError=false;
  document.documentElement.classList.remove("continuous-browse");
  streamObserver.disconnect();
  more.hidden=true;$("earlier-page").hidden=true;
}
function streamState(){
  const data=responseData;
  streamObserver.disconnect();
  more.hidden=!streamSwitch.checked||!data?.total;
  document.documentElement.classList.toggle("continuous-browse",!more.hidden);
  $("earlier-page").hidden=more.hidden||firstLoaded<=1;
  if(more.hidden)return;
  const end=data.page>=data.pages;
  moreButton.hidden=end;moreButton.disabled=!!streamRequest;
  moreButton.textContent="加载下一页";moreButton.onclick=loadMore;
  moreText.textContent=end?"已到最后一页":streamRequest?"正在加载下一页…":"已加载第 "+firstLoaded+"–"+data.page+" 页";
  if(!end&&!streamRequest&&!streamError)streamObserver.observe(more);
}
async function loadMore(){
  const data=responseData;
  if(streamRequest||more.hidden||!data||data.page>=data.pages||!streamSwitch.checked)return;
  const request=streamRequest=new AbortController(),next=data.page+1;
  streamError=false;streamState();
  try{
    const query=new URLSearchParams(submittedFilters);
    query.set("page",String(next));
    const r=await fetch("/api/search?"+query,{headers:{"X-Search-View":"page"},signal:request.signal});
    const result=await r.json();
    if(request.signal.aborted||data!==responseData)return;
    if(!r.ok)throw Error(result.error||"查询失败，请重试。");
    const existing=new Set(data.items.map(item=>item.gid));
    if(result.page!==next||result.total!==data.total||result.items.some(i=>existing.has(i.gid))){
      streamError=true;
      moreText.textContent="目录或排序已变化，已保留当前列表。";
      moreButton.textContent="刷新这一页";moreButton.disabled=false;
      moreButton.onclick=()=>goPage(data.page);
      return;
    }
    rememberLabels(result.tag_labels);
    const list=$("results").querySelector(".saved-list");
    const anchor=[...list.children].find(c=>c.getBoundingClientRect().bottom>80);
    const top=anchor?.getBoundingClientRect().top;
    const added=result.items.map(item=>searchCard(item,data));
    list.append(...added);
    data.items.push(...result.items);data.page=next;
    if(data.page-firstLoaded>=5){
      // Anchor a surviving visible card even when a responsive row does not divide the page size.
      data.items.splice(0,data.limit);firstLoaded++;
      for(let i=0;i<data.limit;i++)list.firstElementChild.remove();
    }
    const url="/?"+query;
    history.replaceState(history.state,"",url+location.hash);currentQuery=location.search;
    refreshRange();saveSearchSession();setBusy(false);
    if(anchor?.isConnected)scrollBy({top:anchor.getBoundingClientRect().top-top,behavior:"instant"});
  }catch(error){
    if(request.signal.aborted||data!==responseData)return;
    streamError=true;
    moreText.textContent="下一页未载入，已保留当前列表。"+(error instanceof TypeError?"请检查本地服务。":error.message);
    moreButton.textContent="重试加载";moreButton.disabled=false;
  }finally{
    if(streamRequest===request){
      streamRequest=null;
      if(!streamError)streamState();
    }
  }
}
streamSwitch.onchange=()=>{
  resetStream();
  const text=streamSwitch.checked?"已开启连续滚动，保留最近 5 页。":"已切回分页浏览。";
  try{localStorage.setItem("catalog-continuous",streamSwitch.checked?"1":"0");$("scroll-note").textContent=text}
  catch{$("scroll-note").textContent=text+" 仅本页生效，浏览器未能保存。"}
  if(!streamSwitch.checked&&responseData?.page>firstLoaded)goPage(responseData.page);
  else streamState();
};
$("folder-scope").querySelector("button").onclick=()=>{
  folderScope="";$("folder-scope").hidden=true;search();
};
$("earlier-page").onclick=()=>goPage(firstLoaded-1);
moreButton.onclick=loadMore;
function goPage(page) { search(Math.max(1,Number(page)||1),false); $("results-heading").scrollIntoView({block:"start"}); }
$("search-form").onsubmit = event => { event.preventDefault(); search(); };
$("previous").onclick = () => goPage(responseData.page-1);
$("next").onclick = () => goPage(responseData.page+1);
$("jump-page").onclick = () => goPage($("page-input").value);
$("page-input").onkeydown = event => { if(event.key === "Enter") { event.preventDefault(); goPage(event.target.value); } };
formCategory.onchange=values=>{if(!filterDialog.open)searchCategory.set(values);previewCount();window.collectorUI?.invalidatePreview();};
searchCategory.onchange=values=>{
  formCategory.set(values);
  window.collectorUI?.invalidatePreview();
  if(!submittedFilters)return;
  searchCategory.write(submittedFilters);
  search(1,false);
};
$("search-view").onchange=async()=>{
  searchView=$("search-view").value;if(responseData)renderResults();$("search-view").disabled=true;
  try{
    const response=await fetch("/api/search/view",{method:"POST",headers:{"Content-Type":"application/json","X-Catalog-Token":catalogActionToken},body:JSON.stringify({view:searchView})});
    const result=await response.json();if(!response.ok)throw new Error(result.error||"保存失败");
    window.shelf?.viewFeedback("已保存显示方式");
  }catch(error){window.shelf?.viewFeedback("未能确认保存");message(`显示方式已切换，但尚未保存到本地资料库：${error.message}。请重新选择后再退出。`);}
  finally{$("search-view").disabled=false;}
};
function resetForm() {
  resetStream();selection.reset();$("search-browse").hidden=true;
  searchRequest?.abort(); suggestionRequest?.abort(); clearTimeout(suggestionTimer);
  searchRequest = null; tags=[];excludeTags=[];excludeSet=""; responseData=null; submittedFilters=null;
  for(const field of $("search-advanced").querySelectorAll("input,select")){
    if(field.type==="checkbox")field.checked=field.defaultChecked;
    else field.value=field.defaultValue||"";
  }
  $("search-form").reset();$("sort").value="newest";formCategory.set([]);searchCategory.set([]);renderTags();hideSuggestions();message();
  $("results").replaceChildren();
  $("results-heading").textContent="资料库概况";
  $("start-dashboard").hidden=false; readDual(new URLSearchParams());
  $("results-summary").textContent="";
  $("filter-feedback").hidden=true;
  $("pagination").hidden=true;setBusy(false);
  $("favorite-coverage").hidden=true;
}
const filterLibrary=$("filter-library");
let writingHistory=Promise.resolve(), libraryBusy=false;
function libraryNote(text,bad=false,el=$("library-note")){
  el.textContent=text;el.hidden=!text;el.classList.toggle("error",bad);
}
async function libraryRequest(payload) {
  let res,data;
  try{
    res=await fetch("/api/search/library",{method:"POST",headers:{"Content-Type":"application/json",
      "X-Catalog-Token":catalogActionToken},body:JSON.stringify(payload),signal:AbortSignal.timeout(20000)});
    data=await res.json();
  }catch{throw Error("连接中断，暂时无法确认结果。请重新打开列表核对。")}
  if(!res.ok)throw Error(data.error||"未能更新筛选方案。");
  return data;
}
function rememberSearch(params){
  const query=params.toString();
  writingHistory=writingHistory.then(()=>libraryRequest({action:"remember",query}))
    .catch(e=>libraryNote("最近搜索未能确认保存。"+e.message,true,$("library-feedback")));
}
function showLibrary(book){
  $("remember-recent").checked=book.enabled;
  $("clear-recent").hidden=!book.recent.length;
  for(const kind of ["saved","recent"]){
    const list=$(kind+"-filters");
    list.replaceChildren();
    if(!book[kind].length)list.append(element("p","",kind==="saved"?"尚未收藏方案。输入名称即可保存当前筛选和排序。":"暂无最近搜索。"));
    for(const entry of book[kind]){
      const row=element("div","filter-entry"),run=element("button","apply-preset");
      const sort=[...$("sort").options].find(opt=>opt.value===entry.sort)?.textContent||"";
      run.type="button";
      if(entry.name)run.append(element("strong","",entry.name));
      run.append(element("span","",entry.summary),element("small","",sort+" · "+new Date(entry.time*1000).toLocaleString("zh-CN")));
      run.onclick=()=>libraryAction({action:"apply",id:entry.id});
      const remove=element("button","delete-preset","移除");
      remove.type="button";remove.setAttribute("aria-label","移除 "+(entry.name||entry.summary));
      remove.onclick=()=>{
        if(kind==="saved"&&!confirm("移除方案「"+entry.name+"」？")){libraryNote("已取消移除。");return}
        libraryAction({action:"remove",id:entry.id},"已移除。");
      };
      row.append(run);
      if(kind==="saved"){
        const active=book.watches?.includes(entry.id);
        const watch=window.libraryTools.button(active?"关闭提醒":"开启提醒",async()=>{
          if(libraryBusy)return;
          libraryBusy=true;filterLibrary.setAttribute("aria-busy","true");
          libraryNote("正在更新新作提醒…");
          try{
            const result=await window.libraryTools.post("alerts",{action:"watch",ref:entry.id,enabled:!active});
            const ids=new Set(book.watches);
            if(active)ids.delete(entry.id);else ids.add(entry.id);
            book.watches=[...ids];showLibrary(book);libraryNote(result.message);
            $("library-note").append(" ",window.libraryTools.link("查看新作提醒","/alerts"));
          }catch(e){libraryNote(e.message,true)}
          finally{libraryBusy=false;filterLibrary.removeAttribute("aria-busy")}
        },"discovery-text watch-preset");
        watch.setAttribute("aria-pressed",String(Boolean(active)));
        row.append(watch);
      }
      row.append(remove);list.append(row);
    }
  }
}
async function libraryAction(payload,success="选择一项即可按原条件和排序重新搜索。"){
  if(libraryBusy)return;
  libraryBusy=true;filterLibrary.setAttribute("aria-busy","true");
  libraryNote(({list:"正在读取…",apply:"正在应用筛选…",remove:"正在移除…",clear:"正在清空…"})[payload.action]||"正在保存…");
  const historySwitch=$("remember-recent");
  historySwitch.disabled=true;
  try{
    await writingHistory;
    if(payload.action==="save"){
      if(!$("minimum").validity.valid)throw Error("最低评分请填 0 至 5，最多两位小数。请修正后再保存。");
      const params=filters(),raw=$("tag-input").value.trim(),exclude=$("exclude-tag-input").value.trim();
      if(raw){
        const tag=typedTag(raw);
        if(tag)params.append("tag",tag);else params.set("title",raw);
      }
      if(exclude)params.append("exclude_tag",exclude);
      await bulk.pack(params,catalogActionToken);
      payload.query=params.toString();
    }
    const result=await libraryRequest(payload);
    if(payload.action==="apply"){
      filterLibrary.close();
      rememberPosition();
      pushSearch(result.query);
      libraryNote("正在按所选条件检索…",false,$("library-feedback"));
      await restoreURL();
      libraryNote(responseData?"已应用所选条件和排序。":"本次检索未完成，请检查上方提示。",!responseData,$("library-feedback"));
      if(responseData)rememberSearch(submittedFilters);
    }else{
      showLibrary(result);
      if(payload.action==="save")$("preset-name").value="";
      libraryNote(success);
    }
  }catch(error){
    if(payload.action==="history")historySwitch.checked=!payload.enabled;
    libraryNote(error.message,true);
  }finally{
    historySwitch.disabled=false;libraryBusy=false;filterLibrary.removeAttribute("aria-busy");
  }
}
$("open-library").onclick=()=>{filterLibrary.showModal();libraryAction({action:"list"})};
$("close-library").onclick=()=>filterLibrary.close();
$("save-filter-form").onsubmit=e=>{
  e.preventDefault();libraryAction({action:"save",name:$("preset-name").value.trim()},"已收藏当前筛选和排序。");
};
$("remember-recent").onchange=e=>libraryAction({action:"history",enabled:e.target.checked},
  e.target.checked?"已开启最近搜索。":"已停止记录新搜索，已有条目保留。");
$("clear-recent").onclick=()=>{
  if(confirm("清空最近搜索？收藏的方案会保留。"))libraryAction({action:"clear"},"已清空最近搜索。");
  else libraryNote("已取消清空。");
};
function streamAnchor(){
  if(!responseData||!streamSwitch.checked||responseData.page<=firstLoaded||location.hash)return null;
  const cards=[...$("results").querySelectorAll(".search-card")];
  const i=cards.findIndex(c=>c.getBoundingClientRect().bottom>80);
  if(i<0)return null;
  return {id:cards[i].dataset.gid,top:cards[i].getBoundingClientRect().top,
    page:firstLoaded+Math.floor(i/responseData.limit)};
}
function rememberPosition(){
  history.replaceState({...history.state,catalogY:scrollY,streamAnchor:streamAnchor()},"",location.href);
}
let currentQuery=location.search;
function pushSearch(query){
  const url=query ? "/?"+query : "/";
  // A search may finish after the user has switched to collection.
  if(location.hash==="#collector-panel")history.replaceState(history.state,"",url+location.hash);
  else history.pushState(null,"",url);
  currentQuery=location.search;
}
if("scrollRestoration" in history)history.scrollRestoration="manual";
addEventListener("pagehide",rememberPosition);
const searchSessionKey = "catalog-search-session-v1";
function readSearchSession() {
  try { return JSON.parse(sessionStorage.getItem(searchSessionKey)) || null; }
  catch (error) { return null; }
}
function saveSearchSession() {
  const query = submittedFilters && responseData ? new URLSearchParams(submittedFilters) : null;
  if (query) query.set("page", String(responseData.page));
  const draft = {
    tags, excludeTags, excludeSet, categories:formCategory.selected(),
    title:$("title-input").value, tagInput:$("tag-input").value, excludeInput:$("exclude-tag-input").value,
    minimum:$("minimum").value,tagMode:$("tag-mode").value, sort:$("sort").value, inactive:$("include-inactive").checked,
    blacklist:$("use-tag-blacklist").checked, dual:filters().toString(),
  };
  try { sessionStorage.setItem(searchSessionKey, JSON.stringify({query:query?.toString()||"", draft, scroll:scrollY,streamAnchor:streamAnchor()})); }
  catch (error) { /* Searching remains available when session storage is disabled. */ }
}
function restoreSearchDraft(draft) {
  if (!draft || !Array.isArray(draft.tags) || !Array.isArray(draft.excludeTags)) return;
  tags=draft.tags.slice(0,12);excludeTags=draft.excludeTags;excludeSet=draft.excludeSet || "";
  formCategory.set(draft.categories||[]);
  readDual(new URLSearchParams(draft.dual||""));
  for (const [id,key] of [["minimum","minimum"],["title-input","title"],["tag-input","tagInput"],["exclude-tag-input","excludeInput"],["tag-mode","tagMode"],["sort","sort"]]) {
    if (typeof draft[key] === "string") $(id).value=draft[key];
  }
  $("include-inactive").checked=Boolean(draft.inactive);$("use-tag-blacklist").checked=draft.blacklist!==false;
  renderTags();loadLabels([...tags,...excludeTags]);
  document.dispatchEvent(new Event("catalog:filters-changed"));
}
function searchQueryKey(query) {
  return JSON.stringify([...new URLSearchParams(query)].sort((a,b)=>a[0].localeCompare(b[0])||a[1].localeCompare(b[1])));
}
addEventListener("pagehide", saveSearchSession);
document.addEventListener("visibilitychange",()=>{if(document.hidden)saveSearchSession();});
$("tag-mode").onchange=()=>{window.collectorUI?.invalidatePreview();window.collectorUI?.updateControls();};
$("reset-filters").onclick = () => {rememberPosition();resetForm();libraryNote("",false,$("library-feedback"));pushSearch("");saveSearchSession();};
async function restoreURL(restoreSaved = false) {
  const targetY=history.state?.catalogY;
  const saved = restoreSaved ? readSearchSession() : null;
  if (!location.search && saved?.query) history.replaceState(null,"",`/?${saved.query}${location.hash}`);
  currentQuery=location.search;
  const useSaved = saved && searchQueryKey(currentQuery) === searchQueryKey(saved.query);
  resetForm();
  const params=new URLSearchParams(currentQuery);
  readDual(params);
  tags=params.getAll("tag").slice(0,12);excludeTags=params.getAll("exclude_tag");excludeSet=params.get("exclude_set") || "";renderTags();
  loadLabels([...tags,...excludeTags]);
  $("minimum").value=params.get("min_rating")||"";
  $("title-input").value=params.get("title")||"";
  $("tag-mode").value=params.get("tag_mode")==="or"?"or":"and";
  $("sort").value=params.get("sort")||"newest";
  if(!$("sort").value) $("sort").value="newest";
  formCategory.set(params.getAll("category"));
  searchCategory.set(formCategory.selected());
  $("include-inactive").checked=params.get("include_inactive")==="1";
  $("use-tag-blacklist").checked=params.get("use_blacklist")!=="0";
  renderTags();
  document.dispatchEvent(new Event("catalog:filters-changed"));
  // Capture the submitted query first, then restore unsent edits before any I/O
  // completes. Late results must never write an old draft over a live dialog.
  const hasQuery=tags.length||$("title-input").value||params.has("min_rating")||crossFilter(params);
  const anchor=history.state?.streamAnchor||(useSaved&&saved.streamAnchor);
  const pending=hasQuery && search(anchor?.page||Number(params.get("page"))||1,true,false);
  const request=searchRequest;
  if(useSaved)restoreSearchDraft(saved.draft);
  if(pending)await pending;
  if(request!==searchRequest)return;
  if(anchor&&responseData){
    restoreStreamSwitch();streamState();
    if(streamSwitch.checked&&Number(params.get("page"))>responseData.page)await loadMore();
  }
  const y=targetY??(useSaved?saved.scroll:null);
  if(y!=null&&!location.hash)requestAnimationFrame(()=>requestAnimationFrame(()=>{
    if(request!==searchRequest)return;
    const card=anchor&&[...$("results").querySelectorAll(".search-card")].find(c=>c.dataset.gid===anchor.id);
    if(card)scrollBy({top:card.getBoundingClientRect().top-anchor.top,behavior:"instant"});
    else scrollTo({top:Number(y)||0,behavior:"instant"});
  }));
}
window.addEventListener("popstate",()=>{
  if(filterDialog.open)closeFilters(true);
  filterLibrary.close();
  // A collector-only history change should preserve the live search draft.
  if(location.search!==currentQuery)restoreURL();
});
$("sort").onchange=()=>{
  if(submittedFilters){
    submittedFilters.set("sort",$("sort").value);
    search(1,false);
  }
};
let previousDraft,previewRequest,previewTimer;
const filterDialog=$("filter-dialog");
function cancelPreview(){
  clearTimeout(previewTimer);
  previewRequest?.abort();
}
function previewCount(){
  if(!filterDialog.open)return;
  cancelPreview();
  if (dateError()) { $("preview-total").textContent=dateError(); return; }
  const params=filters();
  if($("exclude-tag-input").value.trim())params.append("exclude_tag",$("exclude-tag-input").value.trim());
  const raw=$("tag-input").value.trim();
  if(raw){
    const match=typedTag(raw);
    if(match)params.append("tag",match);else params.set("title",raw);
  }
  const output=$("preview-total");
  if(!params.has("title")&&!params.has("tag")&&!params.has("min_rating")&&!crossFilter(params)){output.textContent="请先选择标签、输入标题或设置最低评分";return}
  output.textContent="正在统计…";
  previewTimer=setTimeout(async()=>{
    const request=previewRequest=new AbortController();
    try{
      await catalogReady;
      if(request.signal.aborted)return;
      await bulk.pack(params,catalogActionToken,request.signal);
      const r=await fetch("/api/search/count?"+params,{signal:request.signal});
      const data=await r.json();
      if(!request.signal.aborted)output.textContent=r.ok?"匹配 "+number(data.total)+" 部":data.error;
    }catch(err){if(!request.signal.aborted)output.textContent="匹配数量暂时无法确认"}
  },400);
}
function closeFilters(cancel){
  if(cancel&&previousDraft){
    excludeTags=previousDraft.exclude;
    excludeSet=previousDraft.excludeSet;
    formCategory.set(previousDraft.types);
    previousDraft.fields.forEach(([input,value])=>{if(input.type==="checkbox")input.checked=value;else input.value=value});
    dateVisibility();
    renderTags();
    $("filter-feedback").hidden=false;
  }
  cancelPreview();previousDraft=null;
  filterDialog.close();
}
$("open-filter").onclick=()=>{
  if(!$("minimum").reportValidity())return;
  $("filter-feedback").hidden=true;
  previousDraft={exclude:[...excludeTags],excludeSet,types:formCategory.selected(),
    fields:[...filterDialog.querySelectorAll("input[id],select")].map(i=>[i,i.type==="checkbox"?i.checked:i.value])};
  filterDialog.showModal();previewCount();
};
filterDialog.oncancel=e=>{e.preventDefault();closeFilters(true)};
// A native search field otherwise consumes Escape and only clears its text.
$("title-input").onkeydown=e=>{
  if(e.key==="Escape"&&!e.isComposing){e.preventDefault();closeFilters(true)}
};
filterDialog.onclick=e=>{if(e.target===filterDialog&&e.clientX<filterDialog.getBoundingClientRect().left)closeFilters(true)};
$("close-filter").onclick=$("cancel-filter").onclick=()=>closeFilters(true);
$("apply-filter").onclick=()=>$("search-form").requestSubmit();
filterDialog.addEventListener("input",previewCount);
new MutationObserver(previewCount).observe($("selected-exclude-tags"),{childList:true});
$("search-form").addEventListener("submit",event=>{
  const error=dateError();
  if(error){
    event.preventDefault();event.stopImmediatePropagation();
    if(filterDialog.open)$("preview-total").textContent=error;else message(error);
    return;
  }
  if(filterDialog.open)closeFilters(false);
},true);
async function start() {
  try {
    const [response,preferencesResponse]=await Promise.all([fetch("/api/status"),fetch("/api/preferences")]);
    if(!response.ok||!preferencesResponse.ok) throw new Error("连接失败");
    const data=await response.json(),preferences=await preferencesResponse.json();
    window.galleryCards.renderRatingGuide(data.favorite_rating_system);
    catalogActionToken=data.action_token||"";
    window.libraryTools.setToken(catalogActionToken);
    // Directory sizes are already known; only coverage needs the slower scan.
    indexInfo={...data.cross,nh_total:data.nh_catalog?.total||0};
    $("ex-size").textContent=number(data.gallery_count)+" 部";
    if(indexInfo.nh_total)$("nh-size").textContent=number(indexInfo.nh_total)+" 部";
    siteNote();
    dashboard();
    window.nhLinks.setup(data.nh_catalog,preferences.title_links,catalogActionToken,renderResults,
      ()=>responseData&&search(responseData.page,false,false));
    window.tagSuggestions.setup(data,preferences);
    if(searchViews.includes(preferences.search_view))searchView=preferences.search_view;
    $("search-view").value=searchView;$("search-view").disabled=false;
    rememberLabels(preferences.tag_labels);blacklistTags=[...preferences.tag_blacklist];renderTags();
    $("gallery-count").textContent=number(data.gallery_count);
    $("tag-count").textContent=number(data.tag_count);
    $("latest-date").textContent=date(data.latest_posted);
    const translation=data.translations;
    $("translation-status").textContent=translation?.available
      ? `中文词库已加载 · 本地 ${number(translation.matched_tag_count)} 个标签有译文；未翻译项显示原文。`
      : "中文词库未加载，当前使用英文标签。";
    $("connection").replaceChildren(element("i"),document.createTextNode("本地资料库已就绪"));
  } catch(error) {
    $("connection").textContent="本地服务未连接";
    overviewUnavailable();message("无法读取数据库信息，请重新启动搜索服务。");
  }
}
const catalogReady=start();
restoreURL(true);
