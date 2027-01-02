"use strict";
// node tests/visual_nh_links.cjs [path to extracted ExCatalog.exe]
const {spawn}=require("node:child_process"),path=require("node:path"),assert=require("node:assert/strict");
const {chromium}=require(require.resolve("playwright",{paths:[__dirname,path.resolve(path.dirname(process.execPath),"..")]}));
const {createInterface}=require("node:readline");
const {once}=require("node:events");
const exe=process.argv[2];
const server=spawn("python",["-B","-X","utf8","-u",path.join(__dirname,"visual_nh_server.py"),...(exe?[path.resolve(exe)]:[])],
  {windowsHide:true,stdio:["pipe","pipe","inherit"]});
const complete=once(server,"exit");
let browser,page;
async function run(){
  const base=await new Promise((resolve,reject)=>{
    const timer=setTimeout(()=>reject(Error("timeout")),28000);
    createInterface({input:server.stdout}).on("line",line=>{if(line.startsWith("http://127.0.0.1:")){clearTimeout(timer);resolve(line)}});
    server.once("exit",()=>{clearTimeout(timer);reject(Error("server exit"))});
  });
  browser=await chromium.launch({headless:true,channel:"chrome"});
  page=await browser.newPage({viewport:{width:1330,height:875}});
  page.setDefaultTimeout(8500);
  const errors=[];
  page.on("pageerror",e=>errors.push(e.message));
  await page.context().route("**/*",r=>r.request().url().startsWith(base+"/")?r.continue():r.abort());
  const find=s=>page.locator(s).first();
  const title=id=>find('.saved-card[data-gid="'+id+'"] .saved-title');
  const url=async id=>new URL(await title(id).getAttribute("href"));
  const load=async path=>{
    await page.goto(base+path);
    await title(1).waitFor();
  };
  async function choose(id,value){
    await page.selectOption("#"+id,value);
    await page.waitForFunction(()=>!document.getElementById("link-target").disabled);
    assert.match(await find(".nh-panel .nh-feedback").innerText(),/已保存/);
  }
  const search="/?tag=language%3Achinese";
  await load(search);
  assert.equal((await url(1)).host,"exhentai.org");
  await choose("link-target","e-hentai.org");
  assert.equal((await url(1)).host,"e-hentai.org");
  await choose("link-target","nhentai.net");
  if(!exe){
    assert(await find("#nh-mode").isHidden());
    assert.equal((await url(1)).searchParams.get("q"),"Harbor 01 language:chinese");
    await find(".nh-panel a").click();
    await page.waitForSelector("#nh-update:enabled");
    await find("#nh-update").click();
    await find("#nh-cancel:visible").click();
    await page.waitForFunction(()=>document.getElementById("nh-result").textContent.includes("已取消"));
    await find("#nh-update").click();
    await find("#nh-apply:visible").waitFor();
    assert.match(await find("#nh-result").innerText(),/需下载 2 个文件/);
    assert(await find("#nh-summary").isHidden());
    await find("#nh-apply").click();
    await page.waitForFunction(()=>document.getElementById("nh-result").textContent.includes("已更新"));
    await page.waitForTimeout(3150);
    assert.match(await find("#nh-result").innerText(),/已更新/);
    assert.equal(await find("#nh-total").innerText(),"3");
    await page.goBack();
    await title(1).waitFor();
  }
  assert.equal((await url(1)).href,"https://nhentai.net/g/71/");
  assert.equal((await url(2)).searchParams.get("q"),"Harbor 02 & More language:chinese");
  await choose("nh-mode","search");
  assert.equal((await url(1)).pathname,"/search/");
  await load("/records");
  assert.equal((await url(1)).pathname,"/search/");
  const opened=async()=>page.evaluate(async()=>(await (await fetch("/api/records")).json()).items.find(i=>i.gid===1).opened_count);
  // Observe the real click handler without navigating to any public gallery.
  await page.evaluate(()=>document.addEventListener("click",e=>{if(e.target.closest(".saved-title"))e.preventDefault()},true));
  await title(1).click();
  assert.equal(await opened(),0);
  await choose("nh-mode","auto");
  assert.equal((await url(1)).pathname,"/g/71/");
  const saved=page.waitForResponse(r=>r.url().endsWith("/opened"));
  await title(1).click();
  assert.ok((await saved).ok());
  assert.equal(await opened(),1);
  await find('.saved-card[data-gid="2"] .book-mark').click();
  const modal=find("dialog[open] .nh-binding");
  await modal.waitFor();
  const input=modal.locator("input");
  await input.fill("https://invalid.example/g/3/");
  await modal.getByText("绑定",{exact:true}).click();
  assert.match(await modal.locator(".nh-feedback").innerText(),/请输入/);
  await input.fill("https://nhentai.net/g/123/");
  await modal.getByText("绑定",{exact:true}).click();
  await modal.getByText("已保存绑定。").waitFor();
  assert.equal((await url(2)).pathname,"/g/123/");
  assert.equal(await find("dialog[open] .saved-title").getAttribute("href"),"https://nhentai.net/g/123/");
  await page.keyboard.press("Escape");
  await load(search);
  assert.equal((await url(2)).pathname,"/g/123/");
  for(const w of [1280,760,390,320]){
    await page.setViewportSize({width:w,height:820});
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),"overflow at "+w);
  }
  await find('.saved-card[data-gid="1"] .book-mark').click();
  await modal.waitFor();
  assert(await page.evaluate(()=>{const d=document.querySelector("dialog[open]");return d.scrollWidth<=d.clientWidth+1}),"drawer overflow");
  await modal.getByText("仅搜索",{exact:true}).click();
  await modal.getByText(/已取消直达/).waitFor();
  assert.equal((await url(1)).pathname,"/search/");
  await modal.getByText("恢复自动",{exact:true}).click();
  await modal.getByText(/已恢复自动/).waitFor();
  assert.equal((await url(1)).pathname,"/g/71/");
  await page.keyboard.press("Escape");
  await page.setViewportSize({width:1280,height:850});
  for(const mode of ["compact","extended","minimal","thumbnails"]){
    await page.locator('.shelf-switch button[value="'+mode+'"]').click();
    await page.waitForSelector(".saved-list.view-"+mode+" .saved-title");
    assert.equal((await url(2)).pathname,"/g/123/");
  }
  await choose("link-target","exhentai.org");
  assert.equal((await url(2)).hostname,"exhentai.org");
  await page.locator(".nav-nh-collector").click();
  await page.waitForSelector("#kind:enabled");
  assert.equal(await find(".nav-nh-collector").getAttribute("aria-current"),"page");
  assert.equal(await find("#total").innerText(),"3");
  assert.equal(await find("#schedule").getAttribute("aria-pressed"),"false");
  await find("#interval").fill("1");
  await find("#batch").fill("2");
  await find("#settings button[type=submit]").click();
  await page.waitForFunction(()=>document.querySelector("#settings-note").textContent.includes("已保存"));
  if(!exe){
    await find("#start").click();
    await find("#pause").click();
    await page.waitForSelector("#resume:visible");
    assert.equal(await find("#phase").innerText(),"已暂停");
    await find("#end").click();
    await find("#end-no").click();
    assert.match(await find("#task-note").innerText(),/断点保留/);
    await find("#resume").click();
    await page.waitForSelector('#phase[data-phase="completed"]');
    assert.equal(await find("#known").innerText(),"5");
    assert.equal(await find("#unknown").innerText(),"1");
    assert.equal(await find("#coverage").innerText(),"83.3%");
    assert.match(await find("#settings-note").innerText(),/已保存/);
    assert.equal(await page.locator("#recent tbody tr").count(),5);
    assert((await page.locator("#recent tbody td:last-child").allTextContents()).includes("0"));
    await page.screenshot({path:"build/v1.6.0-nh-collector.png",fullPage:true});
    await find("#key").fill("test-denied");
    await find("#settings button[type=submit]").click();
    await find("#clear-key").waitFor();
    await find("#start").click();
    await page.waitForSelector('#phase[data-phase="failed"]');
    assert.match(await find("#job-message").innerText(),/拒绝访问/);
    await find("#clear-key").click();
    await find("#resume").click();
    await page.waitForSelector('#phase[data-phase="completed"]');
    await find("#schedule").click();
    await page.waitForSelector('#schedule[aria-pressed="true"]');
    await page.waitForFunction(()=>document.querySelector("#job-name").textContent.includes("定时"));
    await find("#schedule").click();
    await page.waitForSelector('#schedule[aria-pressed="false"]');
    await page.waitForSelector('#phase[data-phase="completed"]');
    await page.getByRole("button",{name:"深色模式"}).click();
  }
  for (const w of [1280,1024,912,800,760,560,390,320]){
    await page.setViewportSize({width:w,height:820});
    const fits=await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1 &&
      [...document.querySelectorAll("main section")].every(x=>x.scrollWidth<=x.clientWidth+1));
    assert(fits,"collector overflow at "+w);
    if(!exe&&w===390){
      await page.evaluate(()=>window.scrollTo(0,0));
      await page.waitForFunction(()=>scrollY===0);
      await page.screenshot({path:"build/v1.6.0-nh-collector-mobile.png",fullPage:true});
    }
  }
  assert.deepEqual(errors,[]);
  console.log("PASS",exe?"ZIP":"source + simulated archive/API","search, records, views, bindings, clicks, N collector, 320-1280");
}
run().catch(async e=>{
  console.error(e);process.exitCode=1;
  if(page&&!page.isClosed()){
    console.error(await page.locator(".nh-panel,#nh-result,.nh-binding,.nh-tag").allTextContents());
    await page.screenshot({path:"build/v1.6.0-nh-issue.png"});
  }
}).finally(async()=>{
  if(browser)await browser.close();
  server.stdin.end("stop\n");
  const [code]=await complete;
  if(code!==0)process.exitCode=1;
});
