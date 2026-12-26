"use strict";
window.tagSuggestions = (() => {
  let showPrefix = true, hidden = new Set(), saveQueue = Promise.resolve(), token = "";

  function url(query) {
    const params = new URLSearchParams({q:query});
    hidden.forEach(key => params.append("hide_namespace", key));
    return "/api/tags?" + params;
  }

  function option(tag, label) {
    const item = document.createElement("li");
    item.setAttribute("role", "option");
    item.setAttribute("aria-selected", "false");
    const name = document.createElement("span");
    name.className = "suggestion-name";
    const original = showPrefix ? tag : tag.slice(tag.indexOf(":") + 1);
    name.textContent = original;
    item.append(name);
    if (label?.translated) {
      name.textContent = showPrefix ? label.namespace_name + "：" + label.name : label.name;
      const english = document.createElement("small");
      english.className = "suggestion-original";
      english.textContent = original;
      item.append(english);
    }
    if (!showPrefix) item.title = tag;
    return item;
  }

  function checkbox(parent, text, value) {
    const label = document.createElement("label"), input = document.createElement("input");
    input.type = "checkbox";
    input.value = value;
    label.append(input, text);
    parent.append(label);
    return input;
  }

  function setup(status, preferences) {
    token = status.action_token;
    const namespaces = Object.entries(status.tag_namespaces || {});
    if (!namespaces.length) return;
    showPrefix = preferences.tag_suggestions?.show_prefix !== false;
    hidden = new Set(preferences.tag_suggestions?.hidden_namespaces);
    const panels = [];

    function render(message, failed = false) {
      for (const {toggle, prefix, all, options, feedback} of panels) {
        const count = namespaces.length - hidden.size;
        toggle.textContent = "标签候选 · " + (!count ? "已关闭" : hidden.size ? count + " 类" : "全部类别");
        toggle.classList.toggle("filtered", hidden.size > 0);
        // Keep preferences independent of the surrounding search form's reset.
        prefix.defaultChecked = prefix.checked = showPrefix;
        all.defaultChecked = all.checked = !hidden.size;
        all.indeterminate = count > 0 && hidden.size > 0;
        for (const input of options) input.defaultChecked = input.checked = !hidden.has(input.value);
        feedback.textContent = message;
        feedback.classList.toggle("error", failed);
      }
    }

    function save() {
      render("正在保存…");
      const body = JSON.stringify({tag_suggestions:{show_prefix:showPrefix, hidden_namespaces:[...hidden]}});
      const pending = saveQueue = saveQueue.then(async () => {
        try {
          const response = await fetch("/api/preferences", {
            method:"POST", keepalive:true, body,
            headers:{"Content-Type":"application/json", "X-Catalog-Token":status.action_token}
          });
          const data = await response.json();
          if (pending !== saveQueue) return;
          if (!response.ok) render("本页已应用，保存失败。" + (data.error || "请重试。"), true);
          else render("已保存");
        } catch {
          if (pending === saveQueue) render("本页已应用，保存结果暂无法确认。", true);
        }
      });
    }

    for (const bar of document.querySelectorAll(".tag-options")) {
      const inputs = bar.dataset.inputs.split(" ").map(id => document.getElementById(id));
      let active = inputs[0];
      for (const input of inputs) input.addEventListener("focus", () => { active = input; });
      const toggle = document.createElement("button"), group = document.createElement("div");
      toggle.type = "button";
      group.className = "tag-namespaces";
      group.id = active.id + "-namespaces";
      group.hidden = true;
      toggle.setAttribute("aria-controls", group.id);
      toggle.setAttribute("aria-expanded", "false");
      toggle.onclick = () => {
        group.hidden = !group.hidden;
        toggle.setAttribute("aria-expanded", String(!group.hidden));
      };
      bar.append(toggle);
      const prefix = checkbox(bar, "显示前缀", "prefix");
      const feedback = document.createElement("span");
      feedback.setAttribute("role", "status");
      bar.append(feedback, group);
      const all = checkbox(group, "全选", "all");
      const options = namespaces.map(([key, name]) => checkbox(group, name, key));
      panels.push({toggle, prefix, all, options, feedback});
      bar.oninput = event => event.stopPropagation();
      bar.onchange = event => {
        event.stopPropagation();
        showPrefix = prefix.checked;
        if (event.target === all) options.forEach(input => { input.checked = all.checked; });
        hidden = new Set(options.filter(input => !input.checked).map(input => input.value));
        save();
        active.dispatchEvent(new Event("suggestionschange"));
      };
      bar.hidden = false;
    }
    render("");
  }
  function connectBrowser(from, filters) {
    document.addEventListener("click", async event => {
      const link = event.target.closest("a.tag-browser-link");
      if (!link) return;
      const params = filters();
      params.set("from", from);
      if (link.hasAttribute("data-exclude") || params.has("exclude_set")) params.set("operation", "exclude_tag");
      if (window.tagExclusions.needsPacking(params)) {
        event.preventDefault();
        if (link.getAttribute("aria-busy") === "true") return;
        link.setAttribute("aria-busy", "true");
        const status = link.nextElementSibling?.classList.contains("tag-browser-status")
          ? link.nextElementSibling : document.createElement("span");
        status.className = "tag-browser-status";
        status.setAttribute("role", "status");
        link.after(status);
        status.textContent = "正在整理排除标签…";
        try {
          await window.tagExclusions.pack(params, token);
          status.remove();
          location.assign("/tags?" + params);
        } catch (error) {
          status.classList.add("error");
          status.textContent = error instanceof TypeError ? "连接失败，已保留原选择。" : error.message;
        } finally {
          link.removeAttribute("aria-busy");
        }
        return;
      }
      link.href = "/tags?" + params;
    });
  }
  return {setup, url, option, connectBrowser};
})();
