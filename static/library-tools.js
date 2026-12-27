"use strict";
// Shared by search, records, the work drawer and all discovery pages.
(() => {
  const create=(tag,cls="",text="")=>{
    const el=document.createElement(tag);
    el.className=cls;el.textContent=text;
    return el;
  };
  function button(text,click,cls="button secondary"){
    const b=create("button",cls,text);
    b.type="button";b.onclick=click;return b;
  }
  function link(text,href,cls=""){
    const a=create("a",cls,text);a.href=href;return a;
  }
  function note(node,text,bad=false){
    node.textContent=text;
    node.classList.toggle("error",bad);
    node.hidden=!text;
  }
  function status(){
    const el=create("p","discovery-note");
    el.setAttribute("role","status");
    return el;
  }
  let token;
  async function request(url,options={}){
    let response,data;
    try{
      response=await fetch(url,{signal:AbortSignal.timeout(60000),...options});
      data=await response.json();
    }catch(error){
      if(error.name==="AbortError")throw error;
      throw Error(options.method?"连接中断，暂时无法确认操作结果，请刷新后核对。":"本地服务连接中断，请稍后重试。");
    }
    if(!response.ok)throw Error(data.error||"请求未完成，请重试。");
    return data;
  }
  function get(section,params={},signal){
    return request("/api/discovery/"+section+"?"+new URLSearchParams(params),signal?{signal}:{});
  }
  async function post(section,data){
    if(!token)token=(await request("/api/status")).action_token;
    return request(section.startsWith("/")?section:"/api/discovery/"+section,{
      method:"POST",headers:{"Content-Type":"application/json","X-Catalog-Token":token},
      body:JSON.stringify(data)
    });
  }

  function pick(works,action,feedback,done,source){
    const single=action==="assign",move=action==="move";
    const dialog=create("dialog","folder-dialog");
    const title=single?"编辑收藏夹":move?"移动到收藏夹":"加入收藏夹";
    dialog.setAttribute("aria-label",title);
    const list=create("div","folder-picker"),result=status(),form=create("form","discovery-row");
    const name=create("input");
    name.placeholder="新收藏夹名称";name.maxLength=48;name.required=true;
    name.setAttribute("aria-label",name.placeholder);
    const add=button("新建并选中");add.type="submit";form.append(name,add);
    const close=button("取消",()=>dialog.close());
    const save=button(single?"保存收藏":move?"确认移动":"确认加入",async()=>{
      const folders=[...list.querySelectorAll("input:checked")].map(i=>Number(i.value));
      if(!single&&!folders.length){note(result,"请先选择目标收藏夹。",true);return}
      busy(true);note(result,"正在保存 "+works.length.toLocaleString()+" 部作品…");
      try{
        const data=await post("folders",{action,works,folders,id:source});
        dialog.close("ok");
        note(feedback,data.message);
        done?.(data);
      }catch(e){note(result,e.message,true)}
      finally{busy(false)}
    },"button primary");
    function busy(flag){
      dialog.setAttribute("aria-busy",String(flag));
      for(const el of dialog.querySelectorAll("button,input"))el.disabled=flag;
    }
    function option(id,text,selected){
      const label=create("label","folder-option"),box=create("input");
      box.type="checkbox";box.value=id;box.checked=selected;
      label.append(box,create("span","",text));list.append(label);
      return box;
    }
    const actions=create("div","discovery-row picker-actions");actions.append(close,save);
    dialog.append(create("h2","",title),create("p","discovery-hint",single?
      "可选多个收藏夹。取消勾选会从对应收藏夹移出。":"已选 "+works.length.toLocaleString()+" 部 · 可选多个目标收藏夹"),list,form,result,actions);
    let created=0;
    form.onsubmit=async e=>{
      e.preventDefault();busy(true);note(result,"正在新建收藏夹…");
      try{
        const title=name.value.trim();
        const data=await post("folders",{action:"create",name:title});
        name.value="";created++;
        list.querySelector("p")?.remove();
        option(data.id,title,true).scrollIntoView({block:"nearest"});
        note(result,data.message+" 已选中，确认后才会加入作品。");
      }catch(e){note(result,e.message,true)}
      finally{busy(false)}
    };
    dialog.oncancel=e=>{if(close.disabled)e.preventDefault()};
    dialog.onclose=()=>{
      if(dialog.returnValue!=="ok"){
        note(feedback,created?"已取消作品操作。保留刚新建的 "+created+" 个收藏夹。":"已取消收藏夹操作。");
        if(created)document.dispatchEvent(new Event("catalog:folders-changed"));
      }
      dialog.remove();
    };
    document.body.append(dialog);dialog.showModal();
    note(result,"正在读取收藏夹…");save.disabled=add.disabled=name.disabled=true;
    get("folders",single?{work:works[0]}:{}).then(data=>{
      if(!dialog.open)return;
      for(const f of data.folders){
        if(f.id!==source)option(f.id,f.name+" · "+f.total.toLocaleString()+" 部",f.selected);
      }
      if(!list.children.length)list.append(create("p","discovery-hint","请先新建一个收藏夹。"));
      note(result,"");
      save.disabled=add.disabled=name.disabled=false;
    }).catch(e=>note(result,e.message,true));
  }

  function detail(container,item){
    const bar=create("div","discovery-row detail-library"),feedback=status();
    const manage=button("编辑收藏夹",()=>pick([item.gid],"assign",feedback,
      ()=>document.dispatchEvent(new Event("catalog:folders-changed"))));
    bar.append(manage,link("相似作品","/recommendations?work="+item.gid,"button secondary"));
    const creators=new Set([...(item.tags||[]),...(item.native?.tags||[])].filter(t=>/^(artist|group):/.test(t)));
    for(const tag of creators){
      bar.append(link((tag.startsWith("artist:")?"作者":"社团")+" · "+tag.split(":").slice(1).join(":"),
        "/creator?tag="+encodeURIComponent(tag),"author-jump"));
    }
    container.after(bar,feedback);
  }

  function selection(host,refresh){
    const selected=new Set(),toolbar=create("div","discovery-row work-selection");
    const page=create("input"),label=create("label","discovery-check"),total=create("strong");
    const result=status();
    let keys=[],source;
    page.type="checkbox";label.append(page,"选择本页");
    const add=button("加入收藏夹",()=>pick([...selected],"add",result,complete));
    const move=button("移动到…",()=>pick([...selected],"move",result,complete,source));
    const remove=button("移出收藏夹",async()=>{
      if(!confirm("从此收藏夹移出已选的 "+selected.size.toLocaleString()+" 部作品？其他收藏夹和阅读状态会保留。")){
        note(result,"已取消移出。");return;
      }
      remove.disabled=move.disabled=add.disabled=true;
      note(result,"正在移出…");
      try{
        const data=await post("folders",{action:"remove",works:[...selected],id:source});
        note(result,data.message);complete();
      }catch(e){note(result,e.message,true)}
      finally{sync()}
    });
    const clear=button("取消选择",()=>{reset();note(result,"已取消选择。")},"discovery-text");
    toolbar.append(label,total,add,move,remove,clear);
    host.append(toolbar,result);
    function sync(){
      const count=keys.filter(id=>selected.has(id)).length;
      page.indeterminate=count>0&&count<keys.length;
      page.checked=!!count&&count===keys.length;
      page.disabled=!keys.length;
      total.textContent="已选 "+selected.size.toLocaleString()+" 部";
      move.hidden=remove.hidden=!source;
      add.disabled=move.disabled=remove.disabled=!selected.size;
      clear.hidden=!selected.size;
      for(const card of document.querySelectorAll(".saved-card[data-gid]")){
        const box=card.querySelector(".record-select");
        if(!box)continue;
        box.checked=selected.has(Number(card.dataset.gid));
        card.classList.toggle("selected",box.checked);
      }
    }
    function reset(clearFeedback=false){selected.clear();sync();if(clearFeedback)note(result,"")}
    function complete(){
      reset();
      refresh?.();
    }
    page.onchange=()=>{
      for(const key of keys)page.checked?selected.add(key):selected.delete(key);
      sync();
    };
    const onSelect=(item,flag)=>{
      flag?selected.add(item.gid):selected.delete(item.gid);sync();
    };
    function update(items,id){
      source=id?Number(id):undefined;
      keys=items.map(item=>item.gid);
      toolbar.hidden=!keys.length&&!selected.size;
      sync();
    }
    return {selected,onSelect,reset,update};
  }
  window.libraryTools={create,button,link,note,status,request,get,post,pick,selection,detail,
    setToken:value=>{token=value}};
})();
