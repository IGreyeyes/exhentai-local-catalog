"use strict";
(() => {
  const {create,fmt,date,get}=window.catalogTrends;
  function button(text,action,cls="button secondary"){
    const b=create("button",cls,text);
    b.type="button";b.onclick=action;
    return b;
  }
  function note(el,text,bad=false){
    el.textContent=text;
    el.classList.toggle("error",bad);
  }
  async function post(path,body){
    const token=(await get("/api/status",AbortSignal.timeout(10000))).action_token;
    let response,result;
    try{
      response=await fetch("/api/"+path,{method:"POST",headers:{"Content-Type":"application/json","X-Catalog-Token":token},
        body:JSON.stringify(body),signal:AbortSignal.timeout(60000)});
      result=await response.json();
    }catch{throw Error("连接中断，操作结果暂时无法确认，请刷新后核对。")}
    if(!response.ok)throw Error(result.error||"保存失败，请稍后重试。");
    return result;
  }
  async function waitBatch(state,progress){
    while(state.busy){
      progress?.(state);
      await new Promise(resolve=>setTimeout(resolve,350));
      let next;
      try{next=await get("/api/cross/batch",AbortSignal.timeout(8000))}
      catch{throw Error("连接中断，批次结果暂时无法确认，请在操作历史中核对。")}
      if(next.job!==state.job)throw Error("当前批次已变更，请在操作历史中核对上一批结果。");
      state=next;
    }
    return state;
  }
  const languages={chinese:"中文",japanese:"日语",english:"英语",korean:"韩语",translated:"已翻译"};
  function names(values,translate=false){
    return values.filter(Boolean).map(s=>s.trim()).filter(s=>!translate||s!=="translated")
      .map(s=>translate?(languages[s.toLowerCase()]||s):s).join("、");
  }
  function exNames(item,key){
    return names(item.tags.filter(t=>t.startsWith(key+":")).map(t=>t.slice(key.length+1)),key==="language");
  }
  function nhNames(item,key){
    return names((item[key]||"").split(","),key==="lang");
  }
  function highlighted(value,other){
    const el=create("span");
    if(!value){el.className="review-unknown";el.textContent="未收录";return el}
    if(!other||value===other){el.textContent=value;return el}
    const a=Array.from(value),b=Array.from(other);
    let start=0,end=0;
    while(start<Math.min(a.length,b.length)&&a[start].toLowerCase()===b[start].toLowerCase())start++;
    while(end<Math.min(a.length,b.length)-start&&a[a.length-end-1].toLowerCase()===b[b.length-end-1].toLowerCase())end++;
    el.append(a.slice(0,start).join(""),create("mark","",a.slice(start,a.length-end).join("")),a.slice(a.length-end).join(""));
    return el;
  }
  function cover(item,nh=false){
    const box=create("div","proof-cover"),result=create("small");
    result.setAttribute("role","status");
    if(nh?item.status==="unavailable":!item.active){
      box.append(create("small","","作品不可用"));return box;
    }
    const missing=nh&&!item.has_cover;
    const load=button(missing?"获取 N 站封面":"查看封面",async()=>{
      load.disabled=true;note(result,"正在载入…");
      try{
        if(nh&&!item.has_cover){
          await post("nh/thumbnail",{id:item.id});
          item.has_cover=true;
        }
        const path=nh?"/api/nh/cover/"+item.id:"/api/cover/"+item.gid;
        const image=new Image();
        image.alt=nh?"N 站封面":"E/EX 封面";
        image.src=path+"?fallback=local";
        await image.decode();
        const status=await get(path+"/status",AbortSignal.timeout(10000));
        if(status.status!=="ok")throw Error(status.blocked?"封面服务要求等待，请稍后重试。":"封面暂未取得，请检查网络或代理。");
        if(!box.isConnected)return;
        box.replaceChildren(image,result);
        note(result,"封面已载入");
      }catch(e){
        note(result,e.name==="EncodingError"?"封面无法载入，请检查来源或代理。":e.name==="TimeoutError"?"封面状态暂时无法确认。":e.message,true);
        load.textContent="重试封面";load.disabled=false;
      }
    });
    box.append(load,result);return box;
  }
  function comparison(item,other){
    const grid=create("div","edition-grid");
    const row=(key,left,right,issue="")=>{
      const a=create("div","edition-cell"),b=create("div","edition-cell");
      a.append(left||create("span","review-unknown","未收录"));
      b.append(right||create("span","review-unknown","未收录"));
      const label=create("div","edition-key",key);
      if(issue){label.append(create("small","",issue));label.classList.add("diff")}
      grid.append(a,label,b);
    };
    const ex=create("strong","edition-source","E/EX #"+item.gid);
    const nh=create("a","edition-source native","N 站 #"+other.id+" ↗");
    nh.href="https://nhentai.net/g/"+other.id+"/";nh.target="_blank";nh.rel="noopener noreferrer";
    row("作品",ex,nh);
    row("封面",cover(item),cover(other,true));
    for(const [label,l,r] of [["标题",item.title,other.title],["原题",item.title_jpn,other.jp]]){
      if(l||r)row(label,highlighted(l,r),highlighted(r,l));
    }
    const diff=Math.abs(item.filecount-other.pages);
    row("页数",item.filecount?fmt(item.filecount)+" 页":"",other.pages?fmt(other.pages)+" 页":"",
      item.filecount&&other.pages&&diff?"差 "+fmt(diff)+" 页":"");
    for(const [label,left,right,code] of [["语言","language","lang","language"],["作者","artist","artist","artist"],["社团","group","circle","circle"]]){
      row(label,exNames(item,left),nhNames(other,right),other.issues.includes(code)?"不同":"");
    }
    row("发布",item.posted?date(item.posted):"",other.uploaded?date(other.uploaded):"");
    row("收藏数",fmt(item.favorite_count),fmt(other.favorites));
    row("采集",item.checked_at?date(item.checked_at):"",other.checked_at?date(other.checked_at):"");
    return grid;
  }
  function open(gid,{nid,onChange,onBrowse,next,previousBatch}={}){
    const dialog=create("dialog","review-dialog");
    dialog.setAttribute("aria-label","双站版本对比");
    const header=create("header","review-heading"),body=create("div","review-body"),actions=create("div","review-buttons");
    const live=create("div","review-status"),feedback=create("div","review-status"),foot=create("footer");
    for(const el of [live,feedback]) el.setAttribute("role","status");
    let item,selected=nid,busy=false,changed=false,lastBatch=previousBatch,serial=0;
    const close=button("关闭",()=>dialog.close(),"review-close");
    header.append(create("h2","","双站版本对比"),close);
    foot.append(feedback,actions);
    dialog.append(header,live,body,foot);
    document.body.append(dialog);
    dialog.oncancel=e=>{if(busy)e.preventDefault()};
    dialog.onclose=()=>{dialog.remove();if(changed)onChange?.(feedback.textContent,lastBatch);else onBrowse?.()};
    function lock(saving){
      busy=saving;close.disabled=saving;body.inert=saving;actions.inert=saving;
    }
    async function load(){
      const seq=++serial;
      note(live,"正在读取候选版本…");
      try{
        const data=await get("/api/cross/matches?kind=all&field=gid&q="+gid+"&detail=1",AbortSignal.timeout(16000));
        if(!dialog.open||seq!==serial)return;
        item=data.items[0];
        if(!item)throw Error("E/EX 目录没有收录这个编号。");
        note(live,"");render();body.scrollTop=0;
      }catch(e){
        if(!dialog.open||seq!==serial)return;
        note(live,e.name==="TimeoutError"?"读取超时，请重试。":e.message,true);
        body.replaceChildren(button("重新读取",load));actions.replaceChildren();
      }
    }
    async function save(path,payload,text,ask){
      if(busy)return;
      if(ask&&!confirm(ask)){note(feedback,"已取消，原选择保留。");return}
      lock(true);note(feedback,"正在保存个人选择…");
      try{
        const result=await post(path,payload);
        changed=true;lastBatch=result.batch||lastBatch;
        note(feedback,text+(result.notice?" "+result.notice:""));
        await load();
      }catch(e){note(feedback,e.message,true)}
      finally{lock(false)}
    }
    async function undo(){
      if(!lastBatch||busy)return;
      lock(true);note(feedback,"正在撤销刚才的修改…");
      try{
        const state=await waitBatch(await post("cross/batch",{undo:lastBatch}));
        if(state.changed){changed=true;lastBatch=null}
        note(feedback,state.message,state.phase!=="done"||state.conflicts>0);
        await load();
      }catch(e){note(feedback,e.message,true)}
      finally{lock(false)}
    }
    function render(){
      body.replaceChildren();actions.replaceChildren();
      const list=item.candidates;
      const other=list.find(c=>c.id===selected)||list[0];
      selected=other?.id;
      const line=create("div","proof-head");
      const tag=create("span","proof-grade "+(item.grade||""),item.label);
      line.append(tag);
      if(item.reason!==item.label&&item.reason!=="待确认"&&item.kind!=="pending")line.append(create("span","",item.reason));
      if(list.length){
        const pick=create("select");
        pick.setAttribute("aria-label","切换候选版本");
        list.forEach((c,i)=>pick.append(new Option((i+1)+"/"+list.length+" · N #"+c.id+" · "+
          (c.rejected?"已否决":c.id===item.nid?"当前关联":c.label),c.id)));
        pick.value=String(selected);
        pick.onchange=()=>{selected=Number(pick.value);render();body.querySelector("select")?.focus()};
        line.append(pick);
      }
      body.append(line);
      const bind=(id,text,ask)=>save("nh/bind",{gid,id},text,ask);
      const decide=(action,text,ask)=>save("cross/decisions",{action,pairs:[[gid,selected]]},text,ask);
      if(other){
        const warnings=[...new Set([...item.warnings.filter(w=>["同一编号有其他关联","原自动关联已失效","存在更匹配的版本"].includes(w)),
          ...(item.issues.includes("multi")?["多个候选的资料接近，请核对封面和版本后再选择。"]:[]),
          ...(other.owner?["N 站编号已关联 E/EX #"+other.owner]:[])])];
        if(warnings.length)body.append(create("p","proof-warning",warnings.join(" · ")));
        body.append(create("p","proof-summary","本对依据 · "+other.label+" · "+other.evidence.join(" · ")),comparison(item,other));
        if(other.rejected){
          actions.append(button("撤销否决",()=>decide("restore","已恢复候选 N #"+selected+"。")));
        }else if(item.nid===selected||item.override===selected||item.former===selected&&!other.detected){
          if(item.mode==="auto"&&item.nid===selected&&item.active&&other.status!=="unavailable")
            actions.append(button("确认保留",()=>bind(selected,"已将这对作品保存为手动绑定。"),"button primary"));
          actions.append(button("标记匹配错误",()=>decide("wrong","已否决原关联，保留两站各自的阅读记录。",
            "解除并否决 E/EX #"+gid+" 和 N #"+selected+" 的关联？可在操作历史中撤销。")));
        }else{
          if(other.status!=="unavailable"&&item.active){
            const warn=other.owner||item.nid||item.override!=null||item.grade==="multi"||!["high","similar"].includes(other.grade);
            actions.append(button("确认匹配",()=>bind(selected,"已绑定 E/EX #"+gid+" 与 N #"+selected+"。",
              warn?"确认把 E/EX #"+gid+" 绑定到 N #"+selected+"？请先核对版本，原选择会保存在操作历史中。":""),"button primary"));
          }
          if(other.detected)actions.append(button("否决此版本",()=>decide("reject","已否决 N #"+selected+"。")));
        }
      }else{
        body.append(create("h3","",item.title||item.title_jpn),create("p","proof-summary","暂无候选。可输入 N 站编号手动绑定。"));
      }
      const form=create("form","proof-manual"),input=create("input");
      input.placeholder="N 站编号";input.inputMode="numeric";input.required=true;
      input.setAttribute("aria-label","手动输入 N 站编号");input.pattern="[1-9][0-9]{0,11}";
      const manual=button("手动绑定",null);manual.type="submit";
      form.onsubmit=e=>{e.preventDefault();const id=Number(input.value);
        bind(id,"已保存绑定 N #"+id+"。","确认绑定到 N #"+id+"？原选择可在操作历史中恢复。")};
      form.append(input,manual);
      if(item.override!==null)form.append(button("恢复自动",()=>bind(null,"已恢复自动匹配。")));
      body.append(form);
      if(item.override!==0)actions.append(button("仅搜索",()=>bind(0,"已设为仅搜索，停止合并此作品。",item.nid?"停止合并此作品并仅按标题搜索？":"")));
      if(lastBatch)actions.append(button("撤销刚才的修改",undo,"review-link"));
      if(next)actions.append(button("下一部 →",async()=>{
        if(busy)return;
        lock(true);
        try{
          const following=await next(gid);
          if(!following){note(live,"已经到达本队列末尾。");return}
          gid=following;selected=null;await load();
        }catch(e){note(live,e.message,true)}
        finally{lock(false)}
      },"button secondary review-next"));
    }
    dialog.showModal();
    load();
  }
  window.matchReview={open,post,waitBatch,button,note,exNames,nhNames};
})();
