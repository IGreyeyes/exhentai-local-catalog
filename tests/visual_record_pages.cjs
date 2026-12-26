"use strict";
// node tests/visual_record_pages.cjs — isolated local list, mock collector, no source requests.
const fs=require("node:fs"),path=require("node:path"),os=require("node:os");
const {spawn}=require("node:child_process");
const {once}=require("node:events");
const {createInterface}=require("node:readline");
const assert=require("node:assert/strict");
const {chromium}=require(require.resolve("playwright",{paths:[__dirname,path.resolve(path.dirname(process.execPath),"..")]}));
const fixture=fs.mkdtempSync(path.join(os.tmpdir(),"excatalog-page-test-"));
const server=spawn("python",["-B","-X","utf8","-u",path.join(__dirname,"visual_collector_server.py"),fixture,"record-pages"],
  {windowsHide:true,env:{...process.env,EH_CATALOG_DATA_ROOT:fixture,EXCATALOG_NO_BACKGROUND_SYNC:"1"},stdio:["ignore","pipe","inherit"]});
let browser;
async function main(){
  const endpoint=await new Promise((resolve,reject)=>{
    const lines=createInterface({input:server.stdout});
    const timer=setTimeout(()=>reject(Error("Fixture startup timed out")),15000);
    lines.on("line",line=>{if(line.startsWith("http://127.0.0.1:")){clearTimeout(timer);resolve(line);}});
    server.once("exit",()=>{clearTimeout(timer);reject(Error("Fixture exited"));});
  });
  browser=await chromium.launch({headless:true,channel:"chrome"});
  const page=await browser.newPage();
  const errors=[];
  page.on("pageerror",e=>errors.push(e.message));
  await page.route("**/*",route=>route.request().url().startsWith(endpoint+"/")?route.continue():route.abort());
  const waitPage=number=>page.waitForFunction(n=>document.querySelector('#records-list[aria-busy="false"] .saved-card')&&
    document.getElementById("records-page").value===String(n),number);
  const tile=id=>page.locator('.book-tile[data-gid="'+id+'"]');
  await page.goto(endpoint+"/records");
  await waitPage(1);
  for(const width of [1510,390,320]){
    await page.setViewportSize({width,height:900});
    const button=tile(86).locator(".title-toggle");
    await button.waitFor({state:"visible"});
    await tile(86).scrollIntoViewIfNeeded();
    const stats=await page.evaluate(()=>{
      const cards=[...document.querySelectorAll(".book-tile")];
      const title=cards[0].querySelector(".saved-title");
      const lines=title.clientHeight/parseFloat(getComputedStyle(title).lineHeight);
      const overlaps=cards.some(card=>{
        const rect=cls=>card.querySelector(cls).getBoundingClientRect();
        const t=rect(".saved-title");
        return t.right>rect(".book-mark").left+1||t.bottom>rect(".book-metrics").top+1||card.scrollWidth>card.clientWidth+1;
      });
      return {lines,overlaps,overflow:document.documentElement.scrollWidth-document.documentElement.clientWidth};
    });
    assert(Math.abs(stats.lines-3)<0.1&&stats.overflow<=1&&!stats.overlaps,JSON.stringify({width,stats}));
    assert(await tile(84).locator(".title-toggle").isHidden());
    if(process.env.RECORD_TEST_OUTPUT)await page.screenshot({path:path.join(process.env.RECORD_TEST_OUTPUT,"titles-"+width+".png")});
    await button.click();
    assert.equal(await button.getAttribute("aria-expanded"),"true");
    assert(await tile(86).locator(".saved-title").evaluate(t=>t.scrollHeight<=t.clientHeight+1));
    assert(await tile(86).locator(".saved-title").getAttribute("href"));
    assert.equal(page.url().split("?")[0],endpoint+"/records");
    await button.press("Enter");
    assert.equal(await button.getAttribute("aria-expanded"),"false");
    await tile(83).locator(".title-toggle").click();
    assert(await tile(83).locator(".saved-title").evaluate(t=>t.scrollWidth<=t.clientWidth+1&&t.scrollHeight<=t.clientHeight+1));
    await tile(83).locator(".title-toggle").click();
    console.log("width",width,stats);
  }
  await page.setViewportSize({width:1440,height:900});
  await tile(86).locator(".record-select").check();
  await tile(86).locator(".book-mark").click();
  await page.locator('.side-drawer[open] .detail-intro .saved-title').waitFor();
  await page.keyboard.press("Escape");
  let respond;
  const pending=new Promise(resolve=>{respond=resolve;});
  await page.route("**/api/records?*",async route=>{
    await pending;
    await route.fulfill({status:503,json:{error:"模拟读取失败"}});
  },{times:1});
  await page.locator("#records-next").click();
  await page.locator("#records-range").filter({hasText:"正在读取第 2 页"}).waitFor();
  assert(await page.locator("#records-next").isDisabled());
  assert(await tile(86).isVisible());
  respond();
  await page.locator("#records-range.page-error").filter({hasText:"模拟读取失败"}).waitFor();
  await waitPage(1);
  assert(await tile(86).locator(".record-select").isChecked());
  await page.locator("#records-next").click();
  await waitPage(2);
  assert.equal(await page.locator(".book-tile").first().getAttribute("data-gid"),"46");
  assert((await page.locator("#record-summary").textContent()).includes("第 2 页"));
  await page.locator("#records-page").fill("99");
  await page.locator("#records-jump").click();
  await waitPage(3);
  assert.equal(await page.locator(".book-tile").count(),6);
  assert(await page.locator("#records-next").isDisabled());
  await page.locator("#records-previous").click();await waitPage(2);
  await page.locator("#records-previous").click();await waitPage(1);
  assert(await tile(86).locator(".record-select").isChecked());
  await page.goto(endpoint+"/?title=Studio");
  await tile(86).locator(".title-toggle").click({timeout:7000});
  assert(await tile(86).locator(".saved-title").evaluate(t=>t.scrollHeight<=t.clientHeight+1));
  assert.deepEqual(errors,[]);
  console.log("PASS thumbnails, detail, search, failure/retry, pagination, selection");
}
main().catch(error=>{console.error(error);process.exitCode=1;}).finally(async()=>{
  if(browser)await browser.close();
  if(server.exitCode===null){const done=once(server,"exit");server.kill();await done;}
  fs.rmSync(fixture,{recursive:true,force:true,maxRetries:5,retryDelay:150});
});
