"use strict";
// node tests/visual_tag_exclusions.cjs — generated local library, no external requests.
const fs=require("node:fs"),path=require("node:path"),os=require("node:os");
const {spawn}=require("node:child_process");
const {once}=require("node:events");
const {createInterface}=require("node:readline");
const assert=require("node:assert/strict");
const {chromium}=require(require.resolve("playwright",{paths:[__dirname,path.resolve(path.dirname(process.execPath),"..")]}));
const fixture=fs.mkdtempSync(path.join(os.tmpdir(),"excatalog-exclusions-"));
const server=spawn("python",["-B","-X","utf8","-u",path.join(__dirname,"visual_collector_server.py"),fixture,"exclusions"],
  {windowsHide:true,env:{...process.env,EH_CATALOG_DATA_ROOT:fixture,EXCATALOG_NO_BACKGROUND_SYNC:"1"},stdio:["ignore","pipe","inherit"]});
let browser,page;
async function main(){
  const endpoint=await new Promise((resolve,reject)=>{
    const lines=createInterface({input:server.stdout});
    const timer=setTimeout(()=>reject(Error("Fixture startup timed out")),20000);
    lines.on("line",line=>{if(line.startsWith("http://127.0.0.1:")){clearTimeout(timer);resolve(line);}});
    server.once("exit",()=>{clearTimeout(timer);reject(Error("Fixture exited"));});
  });
  browser=await chromium.launch({headless:true,channel:"chrome"});
  page=await browser.newPage({viewport:{width:1340,height:860}});
  page.setDefaultTimeout(8000);
  const errors=[];
  page.on("pageerror",e=>errors.push(e.message));
  await page.route("**/*",route=>route.request().url().startsWith(endpoint+"/")?route.continue():route.abort());
  const click=selector=>page.locator(selector).click();
  const waitText=(id,value)=>page.waitForFunction(([id,value])=>document.getElementById(id)?.textContent.includes(value),[id,value]);
  const waitTags=async value=>{
    await waitText("tag-selected-count","已选 "+value+" 项");
    await page.waitForSelector('#tag-list[aria-busy="false"]');
    await page.waitForSelector("#tag-apply:enabled");
  };
  const item=value=>'.tag-entry[value="'+value+'"]';
  await page.goto(endpoint+"/records?collection=success&sort=favorites_desc");
  await waitText("record-summary","86 条");
  await click(".recorded-filters .tag-browser-link");
  await waitText("tag-status","189,925");
  assert(await page.locator("#tag-select-all").isHidden());
  await click('.tag-operation [value="exclude_tag"]');
  for(let i=0;i<13;i++)await page.locator(".tag-entry").nth(i).click();
  await waitTags("13");
  await click("#tag-next");
  await waitText("tag-position","2 /");
  await page.locator(".tag-entry").first().click();
  await waitTags("14");
  await click("#tag-clear");
  await page.locator("#tag-query").fill("no such matching label");
  await waitText("tag-status","共 0 个");
  assert(await page.isDisabled("#tag-select-all"));
  await click("#tag-reset");
  await waitText("tag-status","189,925");
  await page.route("**/api/tags/exclusions",route=>route.fulfill({status:503,json:{error:"模拟读取失败"}}),{times:1});
  await click("#tag-select-all");
  await waitText("tag-feedback","模拟读取失败");
  await waitTags("0");
  await click("#tag-select-all");
  await waitTags("189,925");
  for(const width of [1340,990,760,390,320]){
    await page.setViewportSize({width,height:860});
    const metrics=await page.evaluate(()=>({
      overflow:document.documentElement.scrollWidth-document.documentElement.clientWidth,
      height:document.querySelector(".tag-tray").offsetHeight,
      chips:document.querySelectorAll("#tag-selected button").length
    }));
    console.log(width,metrics);
    assert(metrics.overflow<=1&&metrics.chips===1);
    if(process.env.TAG_TEST_OUTPUT)await page.screenshot({path:path.join(process.env.TAG_TEST_OUTPUT,"tags-"+width+".png")});
  }
  await page.setViewportSize({width:1340,height:860});
  await click(item("language:english"));
  await waitTags("189,924");
  await click("#tag-next");
  await waitText("tag-position","2 /");
  assert.equal(await page.locator('.tag-entry[data-kind="exclude_tag"]').count(),60);
  await click("#tag-apply");
  await waitText("record-filter-feedback","已屏蔽 189,924 个标签 · 筛选出 83 条记录");
  assert(page.url().length<500&&page.url().includes("collection=success"));
  await click("#records-next");
  await waitText("record-summary","第 2 页");
  await page.reload();
  await waitText("record-filter-feedback","已屏蔽 189,924 个标签 · 筛选出 83 条记录");
  await click(".recorded-filters .tag-browser-link");
  await waitTags("189,924");
  await click(item("artist:atlas 000000"));
  await waitTags("189,923");
  await click("#tag-cancel");
  await waitText("record-filter-feedback","已屏蔽 189,924 个标签 · 筛选出 83 条记录");
  await click("#clear-record-filters");
  await waitText("record-filter-feedback","筛选出 86 条记录");
  console.log("PASS across pages, large selection, retry, records, reload, cancel and clear");
  await page.goto(endpoint+"/?tag=language:english");
  await waitText("results-summary","共 86 条");
  await click("#open-filter");
  await click("#filter-dialog .tag-browser-link");
  await waitTags("1");
  await click("#tag-select-all");
  await waitTags("189,925");
  await waitText("tag-feedback","跳过已包含的 1 项");
  assert.equal(await page.getAttribute(item("language:english"),"data-kind"),"tag");
  await click("#tag-apply");
  await waitText("results-summary","排除 189,924 个标签");
  await waitText("results-summary","共 83 条");
  await click("#open-filter");
  await waitText("preview-total","匹配 83 部");
  await click("#save-excluded-blacklist");
  await waitText("blacklist-status","最多保存 200 项");
  await click("#cancel-filter");
  await click("#next");
  await waitText("page-range","41");
  await page.reload();
  await waitText("results-summary","排除 189,924 个标签");
  await click(".search-panel>.tag-options .tag-browser-link");
  await waitTags("189,925");
  await click("#tag-clear");
  await click('#tag-groups [value="artist"]');
  await click('.tag-order [value="az"]');
  await click('#tag-letters [value="A"]');
  await page.fill("#tag-query","atlas 0000");
  await waitText("tag-status","共 100 个");
  await click("#tag-select-all");
  await waitTags("100");
  await click("#tag-apply");
  await waitText("query-info","排除 100 个标签");
  await page.fill("#tag-input","language:english");
  await click("#search-button");
  await waitText("results-summary","共 84 条");
  assert.deepEqual(errors,[]);
  console.log("PASS included exception, search/preview, blacklist guard, scoped select all and return");
}
main().catch(async error=>{
  console.error(error);
  if(page)console.error(await page.locator("body").innerText().then(text=>text.slice(-550)).catch(()=>""));
  process.exitCode=1;
}).finally(async()=>{
  if(browser)await browser.close();
  if(server.exitCode===null){const done=once(server,"exit");server.kill();await done;}
  if(path.dirname(fixture)===os.tmpdir()&&path.basename(fixture).startsWith("excatalog-exclusions-"))
    fs.rmSync(fixture,{recursive:true,force:true,maxRetries:5,retryDelay:150});
});
