"use strict";
const path=require('path'),fs=require('fs'),os=require('os'),readline=require('readline');
const {spawn}=require('child_process');
const {chromium}=require(require.resolve('playwright',{paths:[path.resolve(path.dirname(process.execPath),'..')]}));
const assert=(condition,message)=>{if(!condition)throw new Error(message);};
const project=path.resolve(__dirname,'..'),fixture=fs.mkdtempSync(path.join(project,'logs/excatalog-filters-'));
let server,browser,base;
async function start(){
  server=spawn(path.join(project,'.venv-desktop/Scripts/python.exe'),['-X','utf8','-u',path.join(__dirname,'visual_filters_server.py'),fixture],{windowsHide:true});
  let stderr='';server.stderr.on('data',chunk=>{stderr+=String(chunk);});
  base=await new Promise((resolve,reject)=>{
    const timer=setTimeout(()=>reject(new Error('Fixture timeout: '+stderr)),15000);
    readline.createInterface({input:server.stdout}).on('line',line=>{if(line.startsWith('http://')){clearTimeout(timer);resolve(line);}});
    server.once('exit',code=>{clearTimeout(timer);reject(new Error('Fixture exited '+code+' '+stderr));});
  });
}
async function stop(){if(server&&server.exitCode===null){server.kill();await new Promise(resolve=>server.once('exit',resolve));}}
async function checked(page,id){return page.locator(id+' .category-options input:checked').evaluateAll(nodes=>nodes.map(node=>node.value).sort());}
async function checkTagLayout(page){
  const toggle='button[aria-controls="tag-input-namespaces"]';
  const bounds=()=>page.evaluate(()=>{
    const rect=selector=>document.querySelector(selector).getBoundingClientRect();
    const button=rect('button[aria-controls="tag-input-namespaces"]'), choices=rect('#tag-input-namespaces');
    return {x:button.left,y:button.top,controlsEnd:Math.max(button.bottom,rect('.finder').bottom,rect('.quick-tags').bottom),
      top:choices.top,bottom:choices.bottom,height:choices.height,panelEnd:rect('.search-panel').bottom};
  });
  await page.waitForSelector(toggle);
  const closed=await bounds();
  await page.click(toggle);
  const open=await bounds();
  assert(open.x===closed.x&&open.y===closed.y,'Opening category choices moved the toggle');
  assert(open.height>0&&open.top>=open.controlsEnd&&open.bottom<=open.panelEnd,'Category choices overlap the search controls or results');
  await page.click(toggle);
  const restored=await bounds();
  assert(!restored.height&&restored.panelEnd===closed.panelEnd,'Collapsing category choices left extra space');
}
async function tagOptions(page){
  const prefix='input[value="prefix"]',artist='.tag-namespaces input[value="artist"]';
  const saved=panel=>panel.locator('[role="status"]').filter({hasText:'已保存'}).waitFor();
  async function suggestions(list,withArtist,withPrefix){
    const names=withArtist?['艺术家：晴空','角色：星辰','character:big moon']:['角色：星辰','character:big moon'];
    const originals=withArtist?['artist:big sky','character:big star']:['character:big star'];
    const expected=values=>values.map(value=>withPrefix?value:value.split(/[:：]/).pop()).sort();
    await page.waitForFunction(({list,names,originals})=>{
      const box=document.querySelector(list);
      const matches=(selector,values)=>JSON.stringify([...box.querySelectorAll(selector)].map(n=>n.textContent).sort())===JSON.stringify(values);
      return !box.hidden&&matches('.suggestion-name',names)&&matches('.suggestion-original',originals);
    },{list,names:expected(names),originals:expected(originals)},{timeout:5000});
  }
  await page.goto(base+'/records');
  const records=page.locator('.tag-options');
  await records.locator('button').click();
  assert(await records.locator(prefix).isChecked()&&await records.locator(artist).isChecked(),'Expected all suggestions and prefixes by default');
  await page.locator('#record-tag').fill('big');
  await suggestions('#record-suggestions',true,true);
  await records.locator(prefix).uncheck();
  await saved(records);
  await suggestions('#record-suggestions',true,false);
  await records.locator(artist).uncheck();
  await saved(records);
  await suggestions('#record-suggestions',false,false);
  await page.screenshot({path:path.join(project,'logs/filters-tag-options.png')});
  await page.locator('#record-suggestions .suggestion-name').filter({hasText:'星辰'}).click();
  assert(await page.locator('#record-chips .tag-original').textContent()==='character:big star','Selected record tag lost its namespace');
  await page.locator('#record-exclude-tag').fill('big');
  await suggestions('#record-exclude-suggestions',false,false);
  await page.setViewportSize({width:390,height:844});
  await page.screenshot({path:path.join(project,'logs/filters-tag-options-mobile.png')});
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'Tag options overflow');
  const all=records.locator('.tag-namespaces input[value="all"]');
  await all.check();
  await suggestions('#record-exclude-suggestions',true,false);
  await all.uncheck();
  await saved(records);
  assert(await page.locator('#record-exclude-suggestions').isHidden(),'All categories off should close suggestions');
  assert(await page.locator('#record-chips .tag-original').textContent()==='character:big star','Category changes removed selected tag');
  await all.check();
  await records.locator(artist).uncheck();
  await saved(records);
  await suggestions('#record-exclude-suggestions',false,false);
  await page.setViewportSize({width:1280,height:1000});
  await page.goto(base+'/?tag=language%3Aenglish');
  await page.waitForSelector('#results .saved-card');
  await checkTagLayout(page);
  await page.setViewportSize({width:1440,height:1000});
  await checkTagLayout(page);
  await page.locator('#reset-filters').click();
  const search=page.locator('.search-panel > .tag-options');
  await search.locator('button').click();
  assert(!await search.locator(prefix).isChecked()&&!await search.locator(artist).isChecked(),'Search lost saved records settings');
  await page.locator('#tag-input').fill('big');
  await suggestions('#suggestions',false,false);
  await page.locator('#suggestions .suggestion-name').filter({hasText:'big moon'}).click();
  assert(await page.locator('#selected-tags .tag-chip').getAttribute('title')==='character:big moon','Untranslated tag lost its namespace');
  await page.locator('#open-filter').click();
  const advanced=page.locator('#filter-dialog .tag-options');
  await page.locator('#exclude-tag-input').fill('big');
  await suggestions('#exclude-suggestions',false,false);
  await advanced.locator(prefix).check();
  await saved(advanced);
  await suggestions('#exclude-suggestions',false,true);
  await page.locator('#cancel-filter').click();
  await page.reload();
  await search.locator('button').click();
  assert(await search.locator(prefix).isChecked()&&!await search.locator(artist).isChecked(),'Reload lost independent prefix and category settings');
  await page.locator('#reset-filters').click();
  assert(!await search.locator(artist).isChecked(),'Search reset cleared category preferences');
  await search.locator(artist).check();
  await saved(search);
  await page.route('**/api/preferences',route=>route.fulfill({status:400,json:{error:'测试失败'}}),{times:1});
  await search.locator(prefix).uncheck();
  await search.locator('[role="status"].error').filter({hasText:'测试失败'}).waitFor({timeout:3000});
  await page.route('**/api/preferences',route=>route.abort(),{times:1});
  await search.locator(prefix).check();
  await search.locator('[role="status"].error').filter({hasText:'暂无法确认'}).waitFor({timeout:3000});
  await page.locator('#tag-input').fill('big');
  await suggestions('#suggestions',true,true);
  await page.keyboard.press('ArrowDown');
  await page.keyboard.press('Enter');
  assert(await page.locator('#selected-tags .tag-chip').getAttribute('title')==='artist:big sky','Keyboard selection lost canonical tag');
}
async function choose(page,id,value,api){
  const values=(Array.isArray(value)?value:value?[value]:[]).slice().sort();
  const pending=page.waitForResponse(response=>response.url().includes(api)&&JSON.stringify(new URL(response.url()).searchParams.getAll('category').sort())===JSON.stringify(values));
  const root=page.locator(id);
  if(!await root.locator('details').getAttribute('open').then(value=>value!==null))await root.locator('summary').click();
  if(!values.length)await root.locator('.category-all input').check();
  else{
    for(const input of await root.locator('.category-options input').all()){
      const wanted=values.includes(await input.inputValue());
      if(await input.isChecked()&&!wanted)await input.uncheck();
    }
    for(const input of await root.locator('.category-options input').all())if(values.includes(await input.inputValue()))await input.check();
  }
  const response=await pending,data=await response.json();assert(response.ok(),'Filter API failed');
  await page.waitForFunction(()=>!document.querySelector('#results[aria-busy="true"],#records-list[aria-busy="true"]'));
  await root.locator('summary').click();
  return data;
}
(async()=>{
  await start();browser=await chromium.launch({headless:true,channel:'chrome'});
  const page=await browser.newPage({viewport:{width:1440,height:1000}}),errors=[];
  page.on('pageerror',error=>errors.push(error.message));
  await page.route('**/*',route=>{
    const url=new URL(route.request().url());
    return url.hostname==='127.0.0.1'&&!url.pathname.startsWith('/api/cover/')?route.continue():route.abort();
  });
  await tagOptions(page);
  assert(errors.length===0,'Browser errors: '+errors.join('; '));
  console.log('PASS: tag suggestion prefixes, categories, canonical selection and persistence in all four tag fields.');
  if(process.argv.includes('--tag-options'))return;
  await page.goto(base+'/?tag=language%3Aenglish&sort=newest');
  await page.waitForSelector('#results .saved-card');
  let data=await choose(page,'#search-category','Manga','/api/search?');
  assert(data.total===60&&data.page===1&&data.items.every(item=>item.category==='Manga'),'Search did not filter all matches');
  assert(JSON.stringify(await checked(page,'#category'))==='["Manga"]','Top category is out of sync');
  await page.locator('#next').click();
  await page.waitForFunction(()=>new URL(location.href).searchParams.get('page')==='2');
  assert(JSON.stringify(await checked(page,'#search-category'))==='["Manga"]','Paging lost type');
  data=await choose(page,'#search-category',['Manga','Artist CG'],'/api/search?');
  assert(data.total===67&&data.page===1,'Changing type did not reset search pagination');
  await page.goBack();
  await page.waitForFunction(()=>document.querySelector('#search-category input[value="Manga"]').checked&&document.querySelector('#page-input').value==='2');
  data=await choose(page,'#search-category',['Manga','Artist CG'],'/api/search?');
  assert(data.total===67&&data.items.every(item=>['Manga','Artist CG'].includes(item.category)),'Search multi-select did not union types');
  assert(JSON.stringify(await checked(page,'#category'))==='["Artist CG","Manga"]','Top multi-select lost a type');
  await page.reload();
  await page.waitForFunction(()=>document.querySelector('#search-category input[value="Manga"]').checked&&document.querySelector('#search-category input[value="Artist CG"]').checked&&!document.querySelector('#results').getAttribute('aria-busy').includes('true'));
  data=await choose(page,'#search-category','Cosplay','/api/search?');assert(data.total===0,'Empty type returned works');
  data=await choose(page,'#search-category','','/api/search?');assert(data.total===97,'All types did not restore search matches');
  await page.locator('#collector-panel').evaluate(node=>{node.open=true;});
  await page.waitForFunction(()=>!document.querySelector('#collector-interval').disabled);
  assert(JSON.stringify(await page.locator('#collector-interval option').evaluateAll(nodes=>nodes.map(node=>node.value)))==='["0.5","1","1.5","2","2.5","3","custom"]','Unexpected interval options');
  await page.locator('#collector-interval').selectOption('1.5');
  await page.locator('#collector-save').click();
  await page.waitForFunction(()=>document.querySelector('#collector-feedback').textContent.startsWith('设置已应用'));
  await page.reload();
  await page.waitForFunction(()=>document.querySelector('#collector-interval').value==='1.5');
  await page.goto(base+'/records?tag=language%3Aenglish&sort=favorites_desc');
  await page.waitForSelector('#records-list .saved-card');
  data=await choose(page,'#record-category','Manga','/api/records?');
  assert(data.total===60&&data.items.every(item=>item.category==='Manga'),'Records type is not combined with tag');
  await page.locator('#records-next').click();
  await page.waitForFunction(()=>new URL(location.href).searchParams.get('page')==='2');
  await page.locator('#select-record-page').check();
  data=await choose(page,'#record-category','Artist CG','/api/records?');
  assert(data.total===6&&data.page===1,'Record type did not filter before pagination');
  assert((await page.locator('#selected-record-count').textContent()).includes('0'),'Changing type kept hidden selections');
  await page.reload();
  await page.waitForFunction(()=>document.querySelector('#record-category input[value="Artist CG"]').checked&&document.querySelector('#records-list').getAttribute('aria-busy')==='false');
  data=await choose(page,'#record-category',['Manga','Artist CG'],'/api/records?');
  assert(data.total===66&&data.items.every(item=>['Manga','Artist CG'].includes(item.category)),'Record multi-select did not union types');
  await page.locator('#records-next').click();
  await page.waitForFunction(()=>new URL(location.href).searchParams.get('page')==='2');
  assert(new URL(page.url()).searchParams.getAll('category').length===2,'Pagination lost selected types');
  await page.locator('#record-view').selectOption('compact');
  assert(JSON.stringify(await checked(page,'#record-category'))==='["Artist CG","Manga"]','View change lost type');
  await page.locator('#records-heading').scrollIntoViewIfNeeded();
  await page.locator('#record-category summary').click();
  await page.screenshot({path:path.join(project,'logs/filters-records-desktop.png')});
  await page.setViewportSize({width:760,height:950});
  await page.locator('#record-category').scrollIntoViewIfNeeded();
  await page.screenshot({path:path.join(project,'logs/filters-records-narrow.png')});
  await page.locator('#record-category summary').focus();
  await page.keyboard.press('Escape');
  assert(!await page.locator('#record-category details').getAttribute('open'),'Escape did not close type picker');
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'Records controls overflow');
  await page.locator('#clear-record-filters').click();
  await page.waitForFunction(()=>document.querySelector('#record-category .category-all input').checked&&document.querySelector('#records-list').getAttribute('aria-busy')==='false');
  assert(!new URL(page.url()).searchParams.has('category'),'Clear filters kept type in URL');
  await stop();await start();
  await page.goto(base+'/?tag=language%3Aenglish&category=Artist+CG&category=Manga#collector-panel');
  await page.waitForFunction(()=>document.querySelector('#collector-interval').value==='1.5'&&!document.querySelector('#collector-start').disabled);
  await page.locator('#collector-verify').click();
  await page.waitForFunction(()=>document.querySelector('#collector-feedback').textContent.includes('随机验证成功'));
  await page.locator('#collector-start').click();
  await page.waitForFunction(()=>!document.querySelector('#collector-confirm').disabled);
  assert((await page.locator('#estimate-total').textContent()).includes('67'),'Preview omitted a selected type');
  await page.locator('#collector-confirm').click();
  await page.waitForFunction(()=>document.querySelector('#collector-feedback').textContent.includes('计划已保存'));
  await page.waitForFunction(()=>document.querySelector('#collector-job-state').textContent.includes('完成'),null,{timeout:15000});
  const savedJob=(await (await page.request.get(base+'/api/collector')).json()).job;
  assert(JSON.stringify(savedJob.query.category)==='["Artist CG","Manga"]','Saved task lost a selected type');
  const scope=await page.locator('#collector-job-scope').textContent();
  assert(scope.includes('漫画')&&scope.includes('画师 CG'),'Saved task summary omitted a selected type');
  assert(await page.locator('#collector-interval').inputValue()==='1.5','Completion reset interval');
  assert(!(await page.locator('#collector-config-state').textContent()).includes('已修改'),'Completion marked settings dirty');
  await page.locator('#results-heading').scrollIntoViewIfNeeded();
  await page.locator('#search-category summary').click();
  await page.screenshot({path:path.join(project,'logs/filters-search-narrow.png')});
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'Search controls overflow');
  assert(errors.length===0,'Browser errors: '+errors.join('; '));
  console.log('PASS: search and records checkbox multi-select/tag filtering, pagination, URL history, reset, view changes, interval save/reload/restart/completion, and narrow layouts.');
})().catch(error=>{console.error(error);process.exitCode=1;}).finally(async()=>{
  if(browser)await browser.close();await stop();
  assert(path.resolve(fixture).startsWith(path.join(project,'logs/excatalog-filters-')),'Unexpected fixture cleanup path');
  fs.rmSync(fixture,{recursive:true,force:true,maxRetries:20,retryDelay:100});
});
