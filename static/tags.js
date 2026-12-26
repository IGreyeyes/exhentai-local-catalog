"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const number = n => n.toLocaleString("zh-CN");
  const original = new URLSearchParams(location.search);
  const from = original.get("from");
  const exclude = "exclude_tag";
  const initialOperation = original.get("operation") === exclude ? exclude : "tag";
  original.delete("operation");
  const records = from === "records";
  const destination = records ? "/records" : "/";
  original.delete("from");
  const saved = history.state || {};
  const source=$("tag-site");
  source.value=saved.tagSite || (["nh","nh_only"].includes(original.get("site"))?"nh":"ex");
  const selected = new Map(saved.selection || [...original].filter(([key]) =>
    key === "tag" || key === "exclude_tag").map(([key, tag]) => [tag, key]));
  const names = new Map(saved.names || []);
  const query = $("tag-query"), list = $("tag-list"), match = $("tag-match");
  let sort = saved.sort || "popular", namespace = saved.namespace || "", initial = saved.initial || "";
  let operation = saved.operation || initialOperation, page = saved.page || 1;
  const bulk = window.tagExclusions, selectAll = $("tag-select-all");
  let group = saved.group ?? original.get("exclude_set") ?? "";
  let total = 0, editing = null, token = "";
  let groupedOnPage = new Set();
  let request, timer, namespaces;
  query.value = saved.query || "";
  match.value = (saved.match || original.get("tag_mode")) === "or" ? "or" : "and";

  function remember() {
    history.replaceState({tagSite:source.value,sort, namespace, initial, operation, page, query:query.value,
      selection:[...selected], group, match:match.value,
      names:[...selected.keys()].filter(tag => names.has(tag)).map(tag => [tag, names.get(tag)])}, "");
  }
  function element(tag, cls, text) {
    const node = document.createElement(tag);
    node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function button(label, value) {
    const node = element("button", "", label);
    node.type = "button";
    node.value = value;
    return node;
  }
  function highlight(selector, value) {
    for (const b of document.querySelectorAll(selector + " button")) {
      b.setAttribute("aria-pressed", String(b.value === value));
    }
  }
  function feedback(text, error = false) {
    $("tag-feedback").textContent = text;
    $("tag-feedback").classList.toggle("error", error);
  }
  function showChosen(b) {
    const kind = selected.get(b.value) || (groupedOnPage.has(b.value) ? exclude : "");
    b.setAttribute("aria-pressed", String(!!kind));
    if (kind) b.dataset.kind = kind;
    else delete b.dataset.kind;
    b.setAttribute("aria-label", (kind ? (kind === "tag" ? "已包含 " : "已排除 ") : "") + b.title);
  }
  function renderSelection() {
    const count = selected.size + bulk.size(group);
    $("tag-selected-count").textContent = "已选 " + number(count) + " 项";
    $("tag-clear").hidden = !count;
    selectAll.hidden = operation !== exclude;
    selectAll.disabled = !total || !!editing;
    selectAll.textContent = editing ? "处理中…" : total ? "全选 " + number(total) + " 项" : "全选";
    selectAll.title = "排除当前筛选结果的所有页，保留已包含的标签";
    $("tag-selected").replaceChildren(...Array.from(selected, ([tag, kind]) => {
      const prefix = kind === "tag" ? "包含 " : "排除 ";
      const text = names.get(tag) || tag;
      const chip = button("", tag);
      chip.append(element("span", "chip-prefix", prefix), element("span", "chip-name", text), " ×");
      chip.title = tag;
      chip.setAttribute("aria-label", "移除" + prefix + text);
      chip.dataset.kind = kind;
      return chip;
    }));
    if (group) {
      const chip = button(bulk.label(group) + " ×", "");
      chip.dataset.kind = exclude;
      chip.title = "移除整组排除标签，或在上方点选单个标签取消排除";
      chip.setAttribute("aria-label", "移除这组排除标签");
      $("tag-selected").prepend(chip);
    }
    for (const b of list.children) showChosen(b);
    const canSearch = [...selected.values()].includes("tag") || original.has("title");
    $("tag-apply").textContent = records ? "筛选记录" : !canSearch && count ? "带回搜索" : "搜索作品";
    $("tag-apply").disabled = !!editing || (!records && !count && !original.has("title") &&
      !original.has("tag") && !original.has(exclude) && !original.has("exclude_set"));
  }
  function values(kind) {
    return [...selected].filter(([, value]) => value === kind).map(([tag]) => tag);
  }
  function criteria() {
    return {sort, namespace, initial, q:query.value.trim(),tag_site:source.value};
  }
  async function editGroup(change, include = "") {
    if (editing) return;
    const active = editing = new AbortController();
    const locked = document.querySelectorAll(".tag-directory,.tag-selection,.tag-operation,#tag-match");
    for (const area of locked) area.inert = true;
    renderSelection();
    feedback(change.all ? "正在全选所有页的匹配标签…" : "正在调整排除标签…");
    try {
      if (!token) {
        const response = await fetch("/api/status", {signal:active.signal});
        if (!response.ok) throw new Error("无法读取服务状态，请重试。");
        token = (await response.json()).action_token;
      }
      const visible = Array.from(list.children, item => item.value);
      const data = await bulk.edit({base:group, original:original.get("exclude_set"),
        add:values(exclude), visible, ...change}, token, active.signal);
      if (active.signal.aborted) return;
      for (const tag of values(exclude)) selected.delete(tag);
      for (const tag of change.add || []) selected.delete(tag);
      if (include) selected.set(include, "tag");
      group = data.key;
      groupedOnPage = new Set(group ? data.checked : []);
      for (const tag of data.tags) selected.set(tag, exclude);
      remember();
      const skipped = data.skipped ? "，跳过已包含的 " + number(data.skipped) + " 项" : "";
      feedback((change.all ? "已全选匹配标签" + skipped : "已调整选择") + "，共排除 " + number(data.count) + " 项。");
      return true;
    } catch (error) {
      if (!active.signal.aborted) {
        token = "";
        feedback(error instanceof TypeError ? "无法连接本地服务，原选择已保留，请重试。" : error.message, true);
      }
    } finally {
      for (const area of locked) area.inert = false;
      editing = null;
      renderSelection();
    }
  }
  function choose(tag, kind) {
    if (editing) return;
    if (!tag) {
      group = "";
      groupedOnPage.clear();
      remember();
      renderSelection();
      feedback("已移除这组排除标签");
      if (!list.children.length) load(page);
      return;
    }
    const previous = selected.get(tag) || (groupedOnPage.has(tag) ? exclude : "");
    if (kind === "tag" && previous !== kind && values(kind).length >= 12) {
      feedback("最多同时包含 12 个标签，请先移除一项。", true);
      return;
    }
    if (groupedOnPage.has(tag)) {
      editGroup({remove:[tag]}, kind === "tag" ? tag : "");
      return;
    }
    if (kind === exclude && previous !== kind && values(exclude).length >= 24) {
      editGroup({add:[...values(exclude), tag]});
      return;
    }
    if (previous === kind || !kind) {
      selected.delete(tag);
      feedback("已移除「" + (names.get(tag) || tag) + "」");
    } else {
      const action = kind === "tag" ? "包含" : "排除";
      selected.delete(tag);
      selected.set(tag, kind);
      feedback((previous ? "已改为" : "已") + action + "「" + (names.get(tag) || tag) + "」");
    }
    remember();
    renderSelection();
    if (selected.has(tag)) {
      const tray = $("tag-selected");
      tray.scrollTop = tray.scrollHeight;
      tray.scrollLeft = tray.scrollWidth;
    }
  }
  function entry({tag, name, namespace, count}) {
    const english = tag.slice(tag.indexOf(":") + 1);
    const group = namespaces[namespace];
    const item = button("", tag);
    item.className = "tag-entry";
    item.dataset.namespace = namespace;
    item.title = (name ? group + "：" + name + " · " : "") + tag + " · " + number(count) + " 部";
    const text = element("span", "entry-text");
    text.append(element("span", "entry-name", sort === "az" ? english : name || english),
      element("span", "entry-meta", group + (name ? " · " + (sort === "az" ? name : english) : "")));
    item.append(text, element("span", "entry-count", number(count)));
    if (name) names.set(tag, group + "：" + name);
    return item;
  }
  function renderPages(data) {
    $("tag-pages").hidden = $("tag-step").hidden = data.pages <= 1;
    $("tag-prev").disabled = page === 1;
    $("tag-next").disabled = page === data.pages;
    $("tag-position").textContent = number(page) + " / " + number(data.pages);
    $("tag-page").max = data.pages;
    $("tag-page").value = page;
    const buttons = [];
    let last = 0;
    for (const n of new Set([1, page - 2, page - 1, page, page + 1, page + 2, data.pages])) {
      if (n < 1 || n > data.pages) continue;
      if (last && n > last + 1) buttons.push(element("span", "", "…"));
      const b = button(number(n), n);
      if (n === page) b.setAttribute("aria-current", "page");
      buttons.push(b);
      last = n;
    }
    $("tag-numbers").replaceChildren(...buttons);
  }
  async function load(target = 1, scroll = false) {
    clearTimeout(timer);
    request?.abort();
    const active = request = new AbortController();
    const params = new URLSearchParams({...criteria(), page:target});
    if (group) params.set("exclude_set", group);
    total = 0;
    selectAll.disabled = true;
    highlight(".tag-order", sort);
    highlight("#tag-groups", namespace);
    highlight("#tag-letters", initial);
    $("tag-letters").hidden = sort !== "az";
    $("tag-empty").hidden = $("tag-pages").hidden = $("tag-step").hidden = true;
    $("tag-status").textContent = namespaces ? "正在查找标签…" : "正在统计全库标签…";
    list.setAttribute("aria-busy", "true");
    list.inert = true;
    if (scroll) window.scrollTo(0, 0);
    try {
      const response = await fetch("/api/tags/browse?" + params, {signal:active.signal});
      const data = await response.json();
      if (active.signal.aborted) return;
      if (!response.ok) throw new Error(data.error || "标签列表读取失败。");
      if (JSON.stringify(namespaces) !== JSON.stringify(data.namespaces)) {
        namespaces = data.namespaces;
        $("tag-groups").replaceChildren(button("全部类别", ""),
          ...Object.entries(namespaces).map(([key, label]) => button(label, key)));
        highlight("#tag-groups", namespace);
      }
      page = data.page;
      total = data.total;
      groupedOnPage = new Set(data.items.filter(item => group && item.excluded).map(item => item.tag));
      renderPages(data);
      list.replaceChildren(...data.items.map(entry));
      remember();
      renderSelection();
      $("tag-status").textContent = "共 " + number(data.total) + " 个标签";
      if (!data.total) {
        $("tag-empty").hidden = false;
        $("tag-reason").textContent = "没有匹配的标签，试试其他关键词或类别。";
        $("tag-retry").textContent = "重置筛选";
        $("tag-retry").onclick = reset;
      }
    } catch (error) {
      if (active.signal.aborted) return;
      list.replaceChildren();
      $("tag-status").textContent = "标签加载失败";
      $("tag-empty").hidden = false;
      $("tag-reason").textContent = error instanceof TypeError ? "无法连接本地服务，请检查服务后重试。" : error.message;
      $("tag-retry").textContent = "重新加载";
      $("tag-retry").onclick = () => load(target);
    } finally {
      if (!active.signal.aborted) {
        list.setAttribute("aria-busy", "false");
        list.inert = false;
      }
    }
  }
  function reset() {
    sort = "popular";
    namespace = initial = query.value = "";
    load(1, true);
  }
  function onButton(selector, action) {
    document.querySelector(selector).onclick = event => {
      const target = event.target.closest("button");
      if (target) action(target.value);
    };
  }
  const otherInitial = button("#", "#");
  otherInitial.title = "数字、符号和其他文字开头";
  $("tag-letters").append(button("全部", ""), ...[..."ABCDEFGHIJKLMNOPQRSTUVWXYZ"].map(c => button(c, c)), otherInitial);
  onButton(".tag-order", value => { sort = value; initial = ""; load(); });
  onButton("#tag-groups", value => { namespace = value; load(); });
  onButton("#tag-letters", value => { initial = value; load(); });
  onButton("#tag-numbers", value => load(Number(value), true));
  onButton("#tag-list", tag => choose(tag, operation));
  onButton("#tag-selected", tag => choose(tag, null));
  onButton(".tag-operation", value => {
    operation = value;
    highlight(".tag-operation", operation);
    renderSelection();
    feedback(operation === "tag" ? "点击标签可包含，再点一次取消。" : "全选覆盖所有匹配页，跳过已包含项。再点单个标签可取消排除。");
    remember();
  });
  match.onchange = () => { remember(); feedback("已选" + match.selectedOptions[0].textContent); };
  query.oninput = () => {
    request?.abort();
    total = 0;
    selectAll.disabled = true;
    clearTimeout(timer);
    timer = setTimeout(() => load(), 180);
  };
  query.onkeydown = event => { if (event.key === "Enter" && !event.isComposing) load(); };
  source.onchange=()=>{
    namespace=initial="";namespaces=null;
    $("tag-groups").replaceChildren();
    load();feedback("已切换到 "+source.selectedOptions[0].textContent+"，已选标签保留。");
  };
  $("tag-reset").onclick = reset;
  selectAll.onclick = () => editGroup({all:criteria(), keep:values("tag")});
  $("tag-prev").onclick = () => load(page - 1, true);
  $("tag-next").onclick = () => load(page + 1, true);
  $("tag-jump").onsubmit = event => { event.preventDefault(); load($("tag-page").valueAsNumber, true); };
  $("tag-clear").onclick = () => {
    selected.clear();
    group = "";
    groupedOnPage.clear();
    remember();
    renderSelection();
    feedback("已清空所选标签");
    if (!list.children.length) load(page);
  };
  $("tag-cancel").onclick = () => {
    editing?.abort();
    request?.abort();
    feedback("已取消本次选择，正在返回…");
    if (from && history.length > 1) history.back();
    else location.assign(destination + "?" + original);
  };
  $("tag-apply").onclick = async () => {
    const params = new URLSearchParams(original);
    if(!records && source.value==="nh" && (!params.has("site")||params.get("site")==="ex"))params.set("site","nh");
    params.delete("page");
    params.delete("tag");
    params.delete("exclude_tag");
    params.delete("exclude_set");
    if (group) params.set("exclude_set", group);
    params.set("tag_mode", match.value);
    for (const [tag, kind] of selected) params.append(kind, tag);
    if (params.getAll("tag").length > 12) {
      feedback("最多同时包含 12 个标签，请先移除多出的标签。", true);
      return;
    }
    if (bulk.needsPacking(params)) {
      if (!await editGroup({})) return;
      params.delete("exclude_set");
      params.delete("exclude_tag");
      if (group) params.set("exclude_set", group);
      for (const tag of values(exclude)) params.append(exclude, tag);
    }
    feedback(records ? "正在返回已记录…" : "正在返回综合搜索…");
    location.assign(destination + "?" + params);
  };
  highlight(".tag-operation", operation);
  renderSelection();
  load(page);
})();
