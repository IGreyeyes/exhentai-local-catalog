"use strict";
(() => {
  const button = document.getElementById("cover-retry");
  const feedback = document.getElementById("cover-retry-feedback");
  if (!button || !feedback) return;
  async function request(path, options = {}) {
    const response = await fetch(path, {...options, cache: "no-store", signal: AbortSignal.timeout(15000)});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "封面重试未完成，请稍后再试。");
    return result;
  }
  button.addEventListener("click", async () => {
    if (button.disabled || window.catalogStopped) return;
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    feedback.hidden = false;
    feedback.classList.remove("error");
    feedback.textContent = "正在准备重新加载封面…";
    try {
      const status = await request("/api/status");
      const result = await request("/api/covers/retry", {method: "POST",
        headers: {"Content-Type": "application/json", "X-Catalog-Token": status.action_token}, body: "{}"});
      const images=[...document.querySelectorAll('.saved-cover img[data-cover-path][data-cover-state="failed"]')]
        .filter(image=>{const rect=image.getBoundingClientRect();return rect.height&&rect.bottom>=-320&&rect.top<=innerHeight+320});
      const waiting=result.waiting?" "+result.waiting+" 张封面仍需等待服务器冷却结束。":"";
      if(!images.length){
        feedback.textContent="已解除 "+result.cleared+" 条失败等待。当前没有需要重载的可见封面。"+waiting;
        return;
      }
      feedback.textContent="正在重试 "+images.length+" 张封面…"+waiting;
      const states=await Promise.all(images.map(image=>new Promise(resolve=>{
        const finish=()=>{
          clearTimeout(timer);
          image.removeEventListener("load",finish);image.removeEventListener("error",finish);
          resolve(image.dataset.coverState);
        };
        const timer=setTimeout(finish,20000);
        image.addEventListener("load",finish);image.addEventListener("error",finish);
        window.galleryCards.loadCover(image,true);
      })));
      const ok=states.filter(s=>s==="ok").length,failed=states.filter(s=>s==="failed").length;
      feedback.textContent="已恢复 "+ok+" 张封面。"+(failed?" 仍有 "+failed+" 张未取得，请检查图片连接。":"")
        +(ok+failed<states.length?" 部分请求耗时较长，结果暂时无法确认。":"")+waiting;
    } catch (error) {
      feedback.classList.add("error");
      feedback.textContent = error.message === "Failed to fetch" || error.name === "TimeoutError"
        ? "连接中断，重试结果暂时无法确认。已有封面保留。" : error.message;
    } finally {
      button.removeAttribute("aria-busy");
      setTimeout(() => { button.disabled = Boolean(window.catalogStopped); }, 5000);
    }
  });
})();
