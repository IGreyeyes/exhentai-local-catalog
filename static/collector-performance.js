"use strict";
(() => {
  const ui=name=>document.getElementById("perf-"+name);
  const panel=document.getElementById("collector-performance");
  const range=ui("range"), series=ui("series"), chart=ui("chart"), cursor=ui("cursor");
  let token="", snapshot=null, busy=false, saving=false, edited=false;
  let hours=24, end=0, chosen="", points=[], inspected=null, lastCheck=0, lastPhase="";
  const num=value=>value==null?"—":Number(value).toLocaleString("zh-CN",{maximumFractionDigits:1});
  const ms=value=>value==null?"—":num(value)+" ms";
  const site=host=>host==="exhentai.org"?"EX":"E";
  const profile=(host,interval)=>site(host)+" · "+interval+" 秒";
  const key=r=>profile(r.host,r.interval);
  const pad=v=>String(v).padStart(2,"0");
  function stamp(at,seconds=false,year=false){
    const d=new Date(at*1000);
    return (year?d.getFullYear()+"/":"")+pad(d.getMonth()+1)+"/"+pad(d.getDate())+" "+pad(d.getHours())+":"+pad(d.getMinutes())+(seconds?":"+pad(d.getSeconds()):"");
  }
  function duration(value){
    const s=Math.round(value/1000);
    return s<60?s+" 秒":s<3600?Math.floor(s/60)+" 分 "+s%60+" 秒":Math.floor(s/3600)+" 时 "+Math.floor(s%3600/60)+" 分";
  }
  function feedback(id,message,error=false){
    ui(id).textContent=message;
    ui(id).classList.toggle("error",error);
  }
  const outcomes={saved:"成功",limited:"明确限流",network:"网络异常",server:"源站 5xx",unavailable:"作品不可用",other:"其他失败"};
  const phases={collecting:"采集中",idle:"采集未运行",resting:"定时休息",cooldown:"限流冷却",guard:"保护暂停"};
  function setGuard(guard){
    ui("guard-value").textContent="当前生效 · "+num(guard.threshold_ms)+" 毫秒 · 自动暂停"+(guard.enabled?"已开启":"已关闭");
    if(!edited&&!saving){
      ui("enabled").checked=guard.enabled;
      if(ui("threshold").valueAsNumber!==guard.threshold_ms)ui("threshold").value=guard.threshold_ms;
    }
    for(const item of ui("guard").elements)item.disabled=saving||!token||Boolean(window.catalogStopped);
  }
  function live(state){
    const {last,guard,phase,streak,block_saved,last_median_ms}=state;
    setGuard(guard);
    const summary=ui("summary");
    const warnings=[];
    if(state.warning)warnings.push(state.warning);
    if(streak)warnings.push("响应偏慢 · 连续 "+streak+" 组达到阈值，最近一组中位数 "+ms(last_median_ms)+"。仅凭响应时间无法确认限流。");
    ui("warning").hidden=!warnings.length;
    ui("warning").textContent=warnings.join(" ");
    summary.textContent=streak?"响应偏慢 · 连续 "+streak+" 组":last?
      phases[phase]+" · 最近一次"+outcomes[last.outcome]+" "+ms(last.ms):"响应耗时、速度与档位对比";
    const info=[phases[phase]];
    if(last)info.push("最近一次 "+stamp(last.at_ms/1000,true)+"."+String(last.at_ms%1000).padStart(3,"0")+
      " "+(last.retry?"重试":"")+outcomes[last.outcome]+(last.status?" HTTP "+last.status:"")+" · "+ms(last.ms));
    if(phase==="collecting")info.push("本组 "+block_saved+"/100 条"+(last_median_ms!=null?" · 上组中位数 "+ms(last_median_ms):""));
    ui("last").textContent=info.join("　");
  }
  function table(id,headers,rows){
    const container=ui(id);
    container.replaceChildren();
    if(!rows.length)return;
    const t=document.createElement("table"), head=t.createTHead().insertRow(), body=t.createTBody();
    for(const title of headers){
      const th=document.createElement("th");th.scope="col";th.textContent=title;head.append(th);
    }
    for(const row of rows){
      const tr=body.insertRow();
      row.forEach((value,i)=>{
        const td=tr.insertCell();
        td.dataset.label=headers[i];
        td.textContent=Array.isArray(value)?value[0]:value;
        if(Array.isArray(value))td.className=value[1];
      });
    }
    container.append(t);
  }
  const counts=r=>num(r.saved)+" / "+num(r.requests);
  const focus=r=>[num(r.per_hour),"perf-focus"];
  const alert=n=>[num(n),n?"perf-bad":""];
  const errors=r=>[num(r.network)+" / "+num(r.server),r.network+r.server?"perf-bad":""];
  const ratio=r=>r.requests?(r.failures/r.requests*100).toFixed(2)+"%":"—";
  function recent(data){
    ui("profile").textContent=data.profile?profile(...data.profile):"等待首次正式采集";
    table("live",["最近","成功 / 请求","平均响应","中位数","P95","成功/小时","网络 / 5xx","限流","作品 / 其他失败","重试"],
      data.windows.map(r=>[r.minutes===360?"6 小时":r.minutes+" 分钟",counts(r),ms(r.mean_ms),ms(r.median_ms),ms(r.p95_ms),focus(r),errors(r),
        alert(r.limited),num(r.unavailable)+" / "+num(r.other),num(r.retries)]));
    const five=data.windows[0],messages=[];
    if(five.limited)messages.push("最近 5 分钟内出现 "+five.limited+" 次明确限流。请按源站的冷却要求等待。");
    if(five.network||five.server)messages.push("最近 5 分钟发生 "+five.network+" 次网络异常、"+five.server+" 次源站 5xx。可在采集诊断日志核对具体原因。");
    if(!data.profile)messages.push("开始或继续采集后将自动统计。手动验证不会计入性能样本。");
    ui("health").hidden=!messages.length;ui("health").textContent=messages.join(" ");
    ui("reference").hidden=!data.reference.length;
    table("reference-rows",["档位","首组起点","末组终点","完整组数","每百条中位耗时"],
      data.reference.map(r=>[key(r),stamp(r.start,true,true),stamp(r.end,true,true),num(r.blocks),num(r.median_seconds)+" 秒"]));
  }
  function eventText(e){
    const text={start:"开始或继续采集",idle:"采集段结束",slow:"响应偏慢",sustained:"连续 3 组响应偏慢",
      normal:"本组响应恢复到阈值内",limited:"源站明确限流",resting:"定时休息",cooldown:"限流冷却",guard:"降速保护已暂停"};
    let detail="";
    if(["slow","sustained","normal"].includes(e.kind))detail=" · 百条中位数 "+ms(e.value);
    if(e.kind==="guard")detail=" · 阈值 "+ms(e.value);
    if(e.kind==="limited"&&e.value)detail=" · HTTP "+e.value;
    if(["resting","cooldown"].includes(e.kind)&&e.value)detail=" · 预计至 "+stamp(e.value,true);
    return (text[e.kind]||"采集状态变化")+detail;
  }
  function history(data){
    ui("period").textContent=stamp(data.start,false,true)+" 至 "+stamp(Math.min(data.end,data.now))+" · 本机时间 · 每 "+num(data.step/60)+" 分钟一点";
    table("comparison",["源站与间隔","活跃时长","成功 / 请求","平均响应","成功/小时","失败率","网络 / 5xx","限流","作品 / 其他失败","重试","重试等待"],
      data.comparison.map(r=>[key(r),duration(r.active_ms),counts(r),ms(r.mean_ms),focus(r),ratio(r),errors(r),
        alert(r.limited),num(r.unavailable)+" / "+num(r.other),num(r.retries),duration(r.retry_wait_ms)]));
    ui("event-panel").hidden=!data.events.length;
    ui("event-summary").textContent="采集与异常时间线 · "+(data.events.length===200?"最近 ":"")+data.events.length+" 条";
    ui("events").replaceChildren(...data.events.map(e=>{
      const li=document.createElement("li"), when=document.createElement("time");
      when.textContent=stamp(e.at,true);
      if(["slow","sustained","guard","limited"].includes(e.kind))li.className="perf-bad";
      li.append(when,key(e)+"　"+eventText(e));
      return li;
    }));
    const options=data.comparison.map(key);
    const active=data.profile?profile(...data.profile):"";
    if(!options.includes(chosen))chosen="";
    series.replaceChildren(...options.map(name=>new Option(name,name)));
    series.value=chosen||(options.includes(active)?active:options[0]);
    series.hidden=options.length<2;
    plot();
  }
  function svg(name,attrs,text){
    const el=document.createElementNS("http://www.w3.org/2000/svg",name);
    for(const [k,v] of Object.entries(attrs))el.setAttribute(k,v);
    if(text!==undefined)el.textContent=text;
    chart.append(el);return el;
  }
  function inspect(index){
    const r=points[index], d=snapshot;
    if(!d||!r)return;
    const cross=chart.querySelector(".perf-cross");
    if(cross){
      const x=52+(chart.clientWidth-64)*(index+.5)/points.length;
      cross.setAttribute("x1",x);cross.setAttribute("x2",x);
    }
    const to=Math.min(d.now,d.end,r.at+d.step);
    const line=[stamp(r.at),stamp(to).slice(6),series.value];
    if(r.requests){
      line.push("成功 / 请求 "+counts(r),"平均响应 "+ms(r.mean_ms),"实际 "+(r.active_ms/r.requests/1000).toFixed(2)+" 秒/次",
        num(r.per_hour)+" 条/小时","重试 "+r.retries+" 次",
        "网络 "+r.network+" 次","5xx "+r.server+" 次","限流 "+r.limited+" 次","作品及其他失败 "+(r.unavailable+r.other)+" 次");
    }else line.push(r.active_ms?"等待中，无请求完成":"无请求记录");
    cursor.value=index;
    const message=line[0]+" – "+line.slice(1).join(" · ");
    ui("inspect").textContent=message;cursor.setAttribute("aria-valuetext",message);
  }
  function plot(){
    const d=snapshot;
    if(!d||!panel.open)return;
    const rows=d.chart.filter(r=>key(r)===series.value);
    ui("plot").hidden=!rows.length;ui("empty").hidden=!!rows.length;
    ui("empty").textContent=rows.length?"":"这个时段没有性能记录。可切换时长或查看前一段。";
    if(!rows.length)return;
    const count=Math.ceil((d.end-d.start)/d.step);
    points=Array.from({length:count},(_,i)=>({at:d.start+i*d.step}));
    rows.forEach(r=>{points[Math.floor((r.at-d.start)/d.step)]=r;});
    cursor.max=count-1;
    chart.replaceChildren();
    const width=chart.clientWidth, height=chart.clientHeight;
    if(width<100)return;
    const left=52, right=width-12, bottom=height-24, h=(bottom-36)/2;
    const x=i=>left+(i+.5)*(right-left)/count;
    const labels=width<480?2:width<760?3:5;
    for(let i=0;i<labels;i++){
      const ratio=i/(labels-1),pos=left+(right-left)*ratio;
      const time=stamp(Math.min(d.now,d.start+(d.end-d.start)*ratio));
      svg("text",{x:pos,y:height-4,"text-anchor":i===0?"start":i===labels-1?"end":"middle"},
        hours<=6?time.slice(6):hours>168?time.slice(0,5):time);
    }
    for(const event of d.markers){
      if(key(event)===series.value){
        const pos=left+(event.at-d.start)/(d.end-d.start)*(right-left);
        svg("line",{class:event.kind==="limited"?"perf-alert":"perf-slow",x1:pos,x2:pos,y1:8,y2:bottom});
      }
    }
    ["mean_ms","per_hour"].forEach((field,idx)=>{
      const top=10+idx*(h+26), y0=top+h;
      const max=Math.max(1,...rows.map(r=>r[field]||0));
      const step=10**Math.max(0,Math.floor(Math.log10(max))-1);
      const scale=Math.ceil(max/step)*step;
      for(const fraction of [0,.5,1]){
        const y=y0-fraction*h;
        svg("line",{class:"perf-grid",x1:left,x2:right,y1:y,y2:y});
        const v=scale*fraction;
        svg("text",{x:left-7,y:y+4,"text-anchor":"end"},v>=100000?num(v/10000)+"万":num(v));
      }
      let path="",gap=true;
      points.forEach((r,i)=>{
        if(r[field]==null){gap=true;return;}
        path+=(gap?"M":"L")+x(i)+" "+(y0-h*r[field]/scale)+(gap?"l0 0":"");
        gap=false;
      });
      svg("path",{class:"perf-path "+(idx?"perf-rate":"perf-avg"),d:path});
    });
    svg("line",{class:"perf-cross",y1:5,y2:bottom});
    const pos=inspected==null?-1:Math.floor((inspected-d.start)/d.step);
    inspect(pos>=0&&pos<count?pos:Math.floor((rows.at(-1).at-d.start)/d.step));
  }
  function pointFromPointer(event){
    const ratio=(event.clientX-chart.getBoundingClientRect().left-52)/(chart.clientWidth-64);
    const index=Math.max(0,Math.min(points.length-1,Math.floor(ratio*points.length)));
    inspected=points[index]?.at;inspect(index);
  }
  chart.addEventListener("pointermove",pointFromPointer);
  chart.addEventListener("pointerdown",pointFromPointer);
  cursor.addEventListener("input",()=>{inspected=points[cursor.valueAsNumber].at;inspect(cursor.valueAsNumber);});
  const resize=new ResizeObserver(()=>{if(snapshot&&panel.open)plot();});
  resize.observe(chart);
  series.addEventListener("change",()=>{chosen=series.value;inspected=null;plot();
    feedback("range-feedback","曲线已切换至 "+chosen+"。");});
  function buttons(){
    ui("refresh").disabled=busy;range.disabled=busy;series.disabled=busy;
    ui("prev").disabled=busy||!snapshot||snapshot.start<=snapshot.earliest;
    ui("next").disabled=ui("now").disabled=busy||!end;
  }
  async function load(action="",period=hours,until=end){
    if(busy||!panel.open)return;
    busy=true;buttons();lastCheck=Date.now();
    const manual=!!action, id=action==="range"?"range-feedback":"feedback";
    if(manual)feedback(id,"正在读取性能记录…");
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),12000);
    try{
      const response=await fetch("/api/collector/performance?"+new URLSearchParams({hours:period,end:until}),
        {signal:controller.signal,cache:"no-store"});
      const data=await response.json();
      if(!response.ok||!Array.isArray(data.windows)||!Array.isArray(data.chart)||!Array.isArray(data.markers))throw new Error(data.error||"性能记录响应异常。");
      if(period!==hours||until!==end)inspected=null;
      snapshot=data;hours=period;end=until;
      if(!saving)live(data);
      recent(data);history(data);
      ui("updated").textContent=stamp(data.now,true)+" 更新";
      feedback("connection","");
      if(manual)feedback(id,action==="range"?"已显示所选时段，近期表现仍按当前时间统计。":
        data.warning||"性能统计已刷新。",!!data.warning);
    }catch(error){
      const reason=error.name==="AbortError"?"读取超时。":error instanceof TypeError||error instanceof SyntaxError?"连接中断或响应异常。":error.message;
      const text="读取失败，"+reason+(snapshot?" 仍显示上次统计。":"");
      if(manual)feedback(id,text,true);
      else feedback("connection",text,true);
      range.value=hours;
    }finally{clearTimeout(timer);busy=false;buttons();}
  }
  ui("refresh").onclick=()=>load("refresh");
  range.onchange=()=>load("range",Number(range.value),end);
  ui("prev").onclick=()=>load("range",hours,snapshot.start);
  ui("next").onclick=()=>load("range",hours,end+hours*3600>=snapshot.latest?0:end+hours*3600);
  ui("now").onclick=()=>load("range",hours,0);
  panel.ontoggle=()=>{if(panel.open)load(snapshot?"":"refresh");};
  setInterval(()=>{
    if(panel.open&&panel.getClientRects().length&&!document.hidden&&!window.catalogStopped&&Date.now()-lastCheck>=15000)load();
  },3000);
  ui("guard").addEventListener("input",()=>{
    edited=true;
    feedback("guard-feedback","降速设置已修改，尚未生效。");
  });
  ui("guard").addEventListener("invalid",()=>feedback("guard-feedback","请填写 100～60,000 毫秒的整数。",true),true);
  ui("guard").onsubmit=async event=>{
    event.preventDefault();
    if(saving||!token)return;
    const settings={enabled:ui("enabled").checked,threshold_ms:ui("threshold").valueAsNumber};
    saving=true;
    for(const item of ui("guard").elements)item.disabled=true;
    feedback("guard-feedback","正在保存降速设置…");
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),12000);
    try{
      const response=await fetch("/api/collector/performance",{method:"POST",signal:controller.signal,
        headers:{"Content-Type":"application/json","X-Catalog-Token":token},body:JSON.stringify(settings)});
      const data=await response.json();
      if(!response.ok&&response.status<500)throw new Error(data.error||"降速设置保存失败。");
      if(!response.ok||data.guard?.enabled!==settings.enabled||data.guard?.threshold_ms!==settings.threshold_ms)throw new TypeError();
      edited=false;setGuard(data.guard);
      feedback("guard-feedback","设置已保存 · 阈值 "+num(settings.threshold_ms)+" 毫秒，"+(settings.enabled?"持续降速时自动暂停。":"仅提醒，不自动暂停。"));
    }catch(error){
      const uncertain=error.name==="AbortError"||error instanceof TypeError||error instanceof SyntaxError;
      feedback("guard-feedback",uncertain?"保存结果暂无法确认，请恢复连接后核对「当前生效」再决定是否重试。":error.message,true);
    }finally{
      clearTimeout(timer);saving=false;
      for(const item of ui("guard").elements)item.disabled=Boolean(window.catalogStopped);
    }
  };
  window.collectorPerformance={update(state,actionToken){
    token=actionToken;
    if(!state.performance)return;
    live(state.performance);
    const phase=state.performance.phase;
    if(panel.open&&panel.getClientRects().length&&!document.hidden&&phase!==lastPhase)load();
    lastPhase=phase;
  }};
})();
