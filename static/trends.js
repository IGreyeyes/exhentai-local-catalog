"use strict";
(() => {
  const create=(type,cls,label)=>{
    const el=document.createElement(type);
    if(cls)el.className=cls;
    if(label!=null)el.textContent=label;
    return el;
  };
  const fmt=n=>n==null?"—":n.toLocaleString("zh-CN");
  const date=(n,short=false)=>new Date(n*1000).toLocaleString("zh-CN",short?
    {month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",hour12:false}:
    {year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false});
  const href=item=>item.gid>0?"/trends?gid="+item.gid:"/trends?nid="+item.nid;
  async function get(url,signal){
    let r,result;
    try{
      r=await fetch(url,{signal});
      result=await r.json();
    }catch(e){
      if(e.name==="AbortError")throw e;
      throw Error("连接中断，暂时无法读取数据。请检查本地服务。");
    }
    if(!r.ok)throw Error(result.error||"数据读取失败，请重试。");
    return result;
  }
  function svg(type,props,label){
    const el=document.createElementNS("http://www.w3.org/2000/svg",type);
    for(const [k,v] of Object.entries(props))el.setAttribute(k,v);
    if(label!=null)el.textContent=label;
    return el;
  }
  function render(target,data,mini=false){
    const entries=[["ex","E/EX",data.gid],["nh","N 站",data.nid]].filter(([, ,id])=>id);
    const legend=create("div","trend-legend");
    const points=[];
    for(const [site,label,id] of entries){
      const values=data[site],row=create("div","series "+site);
      const last=values.at(-1);
      row.append(create("span","",""+label+" · #"+id),create("strong","",fmt(last?.count)));
      if(values.length>=2){
        const delta=last.count-values[0].count;
        row.append(create("span",delta>0?"gain":"", "区间 "+(delta>0?"+":"")+fmt(delta)));
      }else row.append(create("span","",last?"仅 1 次读数":"暂无读数"));
      legend.append(row);
      for(const point of values)points.push({...point,label,site});
    }
    target.replaceChildren(legend);
    points.sort((a,b)=>a.at-b.at);
    if(entries.some(([site])=>data[site].length>=2)){
      const frame=create("div","trend-frame"),tips=create("small","trend-tip");
      const draw=()=>{
        const width=Math.max(210,frame.clientWidth),height=mini?162:Math.max(210,Math.min(width*.42,320));
        const root=svg("svg",{viewBox:"0 0 "+width+" "+height,role:"img","aria-label":"按采集时间展示收藏数变化"});
        const left=50,right=width-14,top=13,bottom=height-33;
        let high=0,low=Infinity;
        for(const p of points){high=Math.max(high,p.count);low=Math.min(low,p.count)}
        const span=Math.max(2,high-low);
        const step=Math.max(1,Math.ceil(span/4));
        low=Math.max(0,low-Math.floor((4*step-span)/2));
        high=low+4*step;
        const first=points[0].at,end=points.at(-1).at;
        const x=t=>left+(right-left)*(t-first)/Math.max(1,end-first);
        const y=v=>top+(bottom-top)*(high-v)/(high-low);
        for(let i=0;i<=4;i++){
          const count=low+i*step,at=y(count);
          root.append(svg("line",{x1:left,y1:at,x2:right,y2:at,"class":"grid-line"}),
            svg("text",{x:left-8,y:at+4,"text-anchor":"end"},count>=100000?(count/10000).toFixed(1)+"万":fmt(count)));
        }
        const show=p=>{tips.textContent=p.label+" · "+date(p.at)+" · "+fmt(p.count)+" 次收藏"};
        const tickCount=width>540?4:1;
        for(let i=0;i<=tickCount;i++){
          const t=first+(end-first)*i/tickCount;
          const label=date(t,true);
          root.append(svg("text",{x:x(t),y:bottom+22,"text-anchor":i===0?"start":i===tickCount?"end":"middle"},
            end-first<86400?label.split(" ").at(-1):label.split(" ")[0]));
        }
        for(const [site,label] of entries){
          const values=data[site];
          const line=svg("polyline",{points:values.map(p=>x(p.at)+","+y(p.count)).join(" "),class:"plot "+site});
          root.append(line);
          for(const p of values){
            const dot=svg("circle",{cx:x(p.at),cy:y(p.count),r:values.length>100?2:3.6,
              class:"sample "+site,tabindex:values.length<18?"0":"-1"});
            dot.append(svg("title",{},label+" · "+date(p.at)+" · "+fmt(p.count)));
            dot.addEventListener("pointerenter",()=>show({...p,label}));
            dot.addEventListener("focus",()=>show({...p,label}));
            root.append(dot);
          }
        }
        frame.replaceChildren(root);
        show(points.at(-1));
      };
      target.append(frame,tips);
      draw();
      const resize=new ResizeObserver(()=>{
        if(frame.isConnected)draw();else resize.disconnect();
      });
      resize.observe(frame);
    }else{
      target.append(create("p","accumulating","数据积累中。同一站点至少有两次读数后显示走势。"));
    }
    if(!mini && points.length){
      const details=create("details","history-table");
      const table=create("table");
      details.append(create("summary","","查看 "+fmt(points.length)+" 条实际读数"));
      const header=table.createTHead().insertRow();
      for(const label of ["采集时间","站点","收藏数"])header.append(create("th","",label));
      const body=table.createTBody();
      for(const p of [...points].reverse()){
        const row=body.insertRow();
        for(const cell of [date(p.at),p.label,fmt(p.count)])row.insertCell().textContent=cell;
      }
      details.append(table);target.append(details);
    }
  }
  async function inline(target,item){
    const line=create("div","trend-heading"),open=create("a","","完整趋势 ↗");
    open.href=href(item);
    const area=create("div","","正在读取收藏趋势…");
    line.append(create("h3","","近 30 天收藏趋势"),open);
    target.replaceChildren(line,area);
    try{
      const data=await get("/api/trend"+open.search);
      if(target.isConnected)render(area,data,true);
    }catch(e){area.textContent=e.message}
  }
  window.catalogTrends={inline,render,get,href,fmt,date,create};
})();
