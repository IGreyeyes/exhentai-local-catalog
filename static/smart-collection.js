"use strict";
// Both collectors expose the same targets. Their sources offer different metadata.
window.smartCollection = function(native) {
  const $ = id => document.getElementById(id);
  const panel = $("smart-options");
  const targets = {
    missing:"仅补缺失收藏数", stale:"仅刷新过期读数", failed:"仅重试失败项",
    metadata:native?"仅补上传时间":"仅补评分人数", sample:"收藏历史采样"
  };
  const failures = {all:"全部失败类型",network:"网络或源站故障",unavailable:"作品不可用",
    ...(native?{missing:"未返回收藏数",invalid:"详情格式异常"}:{uncertain:"访问状态不确定",other:"其他失败"})};
  panel.innerHTML=`
    <div class="smart-grid">
      <label>采集目标<select id="smart-target"></select></label>
      <label data-for="stale" hidden>读数超过多少天<input id="smart-days" type="number" min="1" max="3650" step="1" value="30" required></label>
      <label data-for="failed" hidden>失败类型<select id="smart-failure"></select></label>
      <label data-for="sample" hidden>每天最多请求（次）<input id="smart-budget" type="number" min="1" max="100000" step="1" value="100" required></label>
      <label data-for="sample" hidden>热门门槛（收藏数）<input id="smart-hot" type="number" min="1" max="1000000000" step="1" value="1000" required></label>
    </div>
    <p id="smart-hint" class="field-hint"></p>
    <label class="checkbox" id="smart-direct-row" hidden><input id="smart-direct" type="checkbox">只按作品编号补查，跳过列表扫描</label>
    <a href="/trends#quality" class="smart-link">查看收藏数据质量与增长榜样本 →</a>`;
  for(const [select,choices] of [["smart-target",targets],["smart-failure",failures]]){
    for(const [key,text] of Object.entries(choices)) $(select).add(new Option(text,key));
  }
  function show(enabled,busy) {
    const target = $("smart-target").value;
    panel.hidden=!enabled;
    panel.querySelectorAll("[data-for]").forEach(label=>label.hidden=label.dataset.for!==target);
    $("smart-direct-row").hidden=!native||!["stale","missing"].includes(target);
    for(const field of panel.querySelectorAll("input,select")) {
      field.disabled=!enabled||busy||field.closest("label").hidden;
    }
    const hints = {
      missing:"只处理没有收藏读数的作品。已有 0 收藏的作品不会重采。",
      stale:"按上次有效读数的时间筛选，不含从未采集的作品。",
      failed:native?"只重试能定位到作品的失败记录。列表或标签请求失败时，请从原任务断点继续。":
        "仅重试源站和作品链接均一致的失败记录。旧记录按失败原因归类。",
      metadata:native?"建议先在上方批量回填。此处仅逐部补查仍缺的上传时间，同时保存源站返回的收藏数。":
        "仅请求没有评分人数的作品，同时保存收藏数。源站未提供评分人数时仍显示缺失。",
      sample:"近 7 天新作和热门作品优先，每天复查。普通作品每周复查，持续 30 天未变化的作品改为每月。预算按本站本地日计算，含自动重试，不含手动验证。"
    };
    $("smart-hint").textContent=(native?"":"在有效目录内采集，沿用标签黑名单。")+hints[target];
  }
  function values(){
    const target = $("smart-target").value;
    const result={target};
    if(target==="failed")result.failure=$("smart-failure").value;
    if(target==="stale")result.days=$("smart-days").valueAsNumber;
    if(target==="sample"){
      result.budget=$("smart-budget").valueAsNumber;
      result.hot=$("smart-hot").valueAsNumber;
    }
    return result;
  }
  function load(data){
    if(data) for(const [key,value] of Object.entries(data)) {
      if(["target","failure","days","budget","hot"].includes(key))$("smart-"+key).value=value;
    }
  }
  function describe(s){
    const extra={stale:" · 超过 "+s.days+" 天",failed:" · "+failures[s.failure],
      sample:" · 每天最多 "+Number(s.budget).toLocaleString("zh-CN")+" 次"};
    return targets[s.target]+(extra[s.target]||"");
  }
  return {show,values,load,describe,valid:()=>[...panel.querySelectorAll("input")].every(el=>el.reportValidity())};
};
