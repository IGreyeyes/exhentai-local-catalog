"use strict";
// Small selections stay in the URL. A large one travels as a single immutable
// catalog reference, with any newly typed tags alongside it until submission.
window.tagExclusions = (() => {
  const size = key => Number(key?.split(".")[0]) || 0;
  const label = key => "排除 " + size(key).toLocaleString("zh-CN") + " 个标签";

  async function edit(payload, token, signal) {
    const response = await fetch("/api/tags/exclusions", {
      method:"POST", headers:{"Content-Type":"application/json", "X-Catalog-Token":token},
      body:JSON.stringify(payload), signal
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "排除标签未更新，请重试。");
    return data;
  }

  function needsPacking(params) {
    const tags = params.getAll("exclude_tag");
    return tags.length > 24 || (tags.length && (params.has("exclude_set") || params.toString().length > 8000));
  }

  async function pack(params, token, signal) {
    if (!needsPacking(params)) return;
    const data = await edit({base:params.get("exclude_set") || "", add:params.getAll("exclude_tag")}, token, signal);
    params.delete("exclude_tag");
    params.delete("exclude_set");
    if (data.key) params.set("exclude_set", data.key);
    for (const tag of data.tags) params.append("exclude_tag", tag);
  }

  function chip(key, remove) {
    const node = document.createElement("span");
    node.className = "tag-chip";
    node.title = "在「全部标签」中点选单个标签可调整排除范围";
    const clear = document.createElement("button");
    clear.type = "button";
    clear.textContent = "×";
    clear.setAttribute("aria-label", "移除这组排除标签");
    clear.onclick = remove;
    node.append(label(key), clear);
    return node;
  }
  return {size, label, edit, needsPacking, pack, chip};
})();
