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
  const HOUR=3600,DAY=86400;
  const palette=["var(--accent)","var(--n-color)","var(--positive)","var(--gold)","#966bdb","#d17835","#5b8d36","#c34d93","#457ad3","#8c7962"];
  const captions={total:"收藏数",delta:"每日净增",hour:"每小时增速",day:"日均增速",rank:"结算排名"};
  const pretty=(v,mode)=>v==null?"—":(mode==="rank"?"第 ":"")+
    (mode!=="total"&&mode!=="rank"&&v>0?"+":"")+fmt(Math.round(v*100)/100)+(mode==="rank"?" 名":"");
  function spark(pairs){
    const root=svg("svg",{viewBox:"0 0 78 24",class:"spark",role:"img","aria-label":"近 7 天实测收藏数"});
    const amounts=pairs.map(p=>p[1]),min=Math.min(...amounts),max=Math.max(...amounts);
    const first=pairs[0][0],span=pairs.at(-1)[0]-first;
    root.append(svg("title",{},"近 7 天 "+fmt(amounts[0])+" → "+fmt(amounts.at(-1))));
    let last;
    for(const [at,v] of pairs){
      const p={cx:2+74*(at-first)/Math.max(span,1),cy:min===max?12:21-18*(v-min)/(max-min),at};
      if(last)root.append(svg("line",{x1:last.cx,y1:last.cy,x2:p.cx,y2:p.cy,"stroke-dasharray":at-last.at>36*HOUR?"3 3":"none"}));
      last=p;
    }
    root.append(svg("circle",{cx:last.cx,cy:last.cy,r:2}));return root;
  }
  function values(work,site,mode){
    if(mode==="total")return work[site];
    if(mode==="rank")return work.ranks[site]||[];
    if(mode==="delta")return work.metrics[site].daily;
    const series=work[site],result=[];
    for(let i=1;i<series.length;i++){
      const p=series[i],prev=series[i-1],seconds=p.at-prev.at;
      if(seconds<=0||seconds>36*HOUR)continue;
      result.push({at:p.at,start:prev.at,count:(p.count-prev.count)*(mode==="day"?DAY:HOUR)/seconds});
    }
    return result;
  }
  // Aggregate only the chart. Keep raw measurements in the table and the database.
  function longView(series,now,metrics){
    if(!series.length||series[0].at>=now-30*DAY)return series;
    const marks=new Set([...Object.values(metrics.first),...Object.values(metrics.thresholds),metrics.peak]
      .filter(Boolean).map(p=>p.at));
    const keep=new Set(),groups=new Map();
    for(const [i,p] of series.entries()){
      const age=now-p.at;
      if(age<=30*DAY||marks.has(p.at))keep.add(p);
      if(i&&p.at-series[i-1].at>36*HOUR){keep.add(series[i-1]);keep.add(p)}
      if(age<=30*DAY)continue;
      const day=Math.floor((p.at+8*HOUR)/DAY);
      const bucket=age<=90*DAY?"d"+day:"w"+Math.floor((day+3)/7);
      if(!groups.has(bucket))groups.set(bucket,{first:p,high:p,low:p});
      const g=groups.get(bucket);
      if(p.count<g.low.count)g.low=p;
      if(p.count>g.high.count)g.high=p;
      g.last=p;
    }
    for(const group of groups.values())for(const p of Object.values(group))keep.add(p);
    return series.flatMap((p,i)=>keep.has(p)?[{...p,gap:i>0&&p.at-series[i-1].at>36*HOUR}]:[]);
  }
  // Preserve genuine gaps even when a dense high-frequency history is drawn at small widths.
  function thin(series,size){
    if(series.length<=size*3)return series;
    const result=[];
    for(let i=0;i<series.length;){
      const from=i;
      i+=Math.max(1,Math.ceil(series.length/size));
      const block=series.slice(from,i);
      let high=block[0],low=high;
      for(const p of block){if(p.count>high.count)high=p;if(p.count<low.count)low=p}
      const kept=new Set([block[0],high,low,block.at(-1)]);
      for(let n=1;n<block.length;n++){
        if(block[n].at-block[n-1].at>36*HOUR){kept.add(block[n]);kept.add(block[n-1])}
      }
      result.push(...[...kept].sort((a,b)=>a.at-b.at));
    }
    return result;
  }
  function tableFor(points,mode){
    const details=create("details","history-table");
    const isCount=mode==="total";
    details.append(create("summary","","查看 "+fmt(points.length)+(isCount?" 条实际读数":" 条指标记录")));
    details.ontoggle=()=>{
      if(!details.open||details.querySelector("table"))return;
      const table=create("table"),header=table.createTHead().insertRow();
      for(const label of ["时间","站点与编号",captions[mode]])header.append(create("th","",label));
      const body=table.createTBody();let at=points.length;
      const more=create("button","text-button","再显示 200 条");
      function add(){
        const until=Math.max(0,at-200);
        while(at>until){
          const p=points[--at],row=body.insertRow();
          for(const cell of [date(p.at),p.label,pretty(p.count,mode)])row.insertCell().textContent=cell;
        }
        more.hidden=at===0;
      }
      more.onclick=add;details.append(table,more);add();
    };
    return details;
  }

  function render(target,data,mini=false,mode="total",scope="both"){
    target._chartObserver?.disconnect();
    const works=[data,...(data.comparisons||[])],entries=[];
    const legend=create("div","trend-legend"),points=[];
    for(const work of works){
      for(const [site,name,id] of [["ex","E/EX",work.gid],["nh","N 站",work.nid]]){
        if(!id||scope==="primary"&&work.primary!==site||!["both","primary",site].includes(scope))continue;
        const series=values(work,site,mode),label=name+" #"+id;
        const color=works.length===1?palette[site==="ex"?0:1]:palette[entries.length];
        const entry={site,label,series:mode==="total"?longView(series,work.now,work.metrics[site]):series,color};
        entries.push(entry);
        const row=create("div","series "+site),last=series.at(-1);
        row.style.setProperty("--series",color);
        row.append(create("span","",label),create("strong","",pretty(last?.count,mode)));
        if(works.length>1){
          const title=create("span","legend-title",work.title);title.title=work.title;row.append(title);
        }
        if(mode==="total"&&series.length>=2){
          const delta=last.count-series[0].count;
          row.append(create("span",delta>0?"gain":"","区间 "+pretty(delta,"delta")));
        }else if(!series.length||series.length===1&&mode==="total"){
          row.append(create("span","",last?"仅 1 次读数":"暂无样本"));
        }
        legend.append(row);
        for(const p of series)points.push({...p,label,site});
      }
    }
    target.replaceChildren(legend);
    points.sort((a,b)=>a.at-b.at);
    const rank=mode==="rank",bars=mode==="delta";
    if(!points.length||mode==="total"&&entries.every(e=>e.series.length<2)){
      target.append(create("p","accumulating",!entries.length?"所选站点没有对应版本，请切换站点。":
        mode==="total"?"数据积累中。同一站点至少有两次读数后显示走势。":
        rank?"暂无结算排名。每日结算或同步后，入榜日期会出现在这里。":
        "当前区间缺少可比较的相邻读数，换一个时间范围试试。"));
    }else{
      const frame=create("div","trend-frame"),tips=create("small","trend-tip");
      const draw=()=>{
        const width=Math.max(180,frame.clientWidth),height=mini?162:Math.max(230,Math.min(width*.42,338));
        const root=svg("svg",{viewBox:"0 0 "+width+" "+height,role:"img","aria-label":"按实测时间展示"+captions[mode]});
        const left=width<330?46:60,right=width-14,top=16,bottom=height-35;
        let high=-Infinity,low=Infinity;
        for(const p of points){high=Math.max(high,p.count);low=Math.min(low,p.count)}
        if(rank)low=1;
        else if(mode!=="total"){low=Math.min(0,low);high=Math.max(0,high)}
        const unit=["day","hour"].includes(mode) ? .01 : 1;
        const step=Math.max(unit,Math.ceil((high-low)/(4*unit))*unit);
        high=low+4*step;
        const natural=bars||rank;
        const dayOf=t=>Math.floor((t+8*HOUR)/DAY)*DAY-8*HOUR;
        const axisTime=t=>natural?dayOf(t):t;
        const first=axisTime(points[0].at),end=axisTime(points.at(-1).at);
        const group=bars?Math.max(1,Math.min(65,(right-left)/(1+(end-first)/DAY)*.75)):0;
        const x=t=>end===first?(left+right)/2:left+group/2+(right-left-group)*(axisTime(t)-first)/(end-first);
        const y=v=>top+(bottom-top)*(rank?v-low:high-v)/(high-low);
        const axis=v=>Math.abs(v)>=10000?Number((v/10000).toFixed(2))+"万":fmt(Math.round(v*100)/100);
        for(let i=0;i<=4;i++){
          const count=low+i*step,at=y(count);
          root.append(svg("line",{x1:left,y1:at,x2:right,y2:at,class:"grid-line"}),
            svg("text",{x:left-7,y:at+4,"text-anchor":"end"},axis(count)));
        }
        if(low<0&&high>=0)root.append(svg("line",{x1:left,y1:y(0),x2:right,y2:y(0),stroke:"var(--quiet)"}));
        const tickCount=end===first?0:Math.min(width>540?4:1,
          end-first<DAY?4:Math.floor((end-first)/DAY));
        for(let i=0;i<=tickCount;i++){
          const span=(end-first)*i/Math.max(1,tickCount);
          const t=first+(natural?Math.round(span/DAY)*DAY:span);
          const stamp=natural?new Date(t*1000).toLocaleDateString("zh-CN",
            {month:"numeric",day:"numeric",timeZone:"Asia/Shanghai"}):date(t,true);
          root.append(svg("text",{x:x(t),y:bottom+22,"text-anchor":!tickCount?"middle":i===0?"start":i===tickCount?"end":"middle"},
            natural||tickCount===0?stamp:end-first<DAY?stamp.split(" ").at(-1):stamp.split(" ")[0]));
        }
        const detail=p=>p.label+" · "+(p.start?date(p.start,true)+" → ":"")+date(p.at)+" · "+captions[mode]+" "+pretty(p.count,mode);
        for(const [idx,{site,label,series,color}] of entries.entries()){
          const groupNode=svg("g",{"class":site});groupNode.style.setProperty("--series",color);root.append(groupNode);
          const samples=bars||series[0]?.gap!=null?series:thin(series,Math.max(80,Math.round(width/3)));
          if(!bars){
            let path="",last;
            for(const p of samples){
              const gap=last&&(p.gap??(p.at-last.at>(rank?DAY:36*HOUR)));
              if(gap&&mode==="total"){
                groupNode.append(svg("line",{x1:x(last.at),y1:y(last.count),x2:x(p.at),y2:y(p.count),stroke:color,"stroke-dasharray":"4 5","stroke-opacity":.65}));
              }
              path+=(last&&!gap?"L":"M")+x(p.at)+" "+y(p.count)+" ";
              last=p;
            }
            const line=svg("path",{d:path,class:"plot "+site});
            line.style.setProperty("--series",color);groupNode.append(line);
          }
          for(const p of samples){
            const barWidth=group/entries.length;
            const node=bars?svg("rect",{x:x(p.at)-group/2+idx*barWidth,y:Math.min(y(0),y(p.count))-.5,
              width:Math.max(.4,barWidth*.87),height:Math.max(1,Math.abs(y(p.count)-y(0))),fill:color,rx:Math.min(2,barWidth*.2),class:"increment"}):
              svg("circle",{cx:x(p.at),cy:y(p.count),r:series.length>100?2:3.6,class:"sample "+site});
            node.style.setProperty("--series",color);
            const text=detail({...p,label});
            if(samples.length<=20||p===samples.at(-1))node.setAttribute("tabindex","0");
            node.append(svg("title",{},text));node.setAttribute("aria-label",text);
            node.onpointerenter=node.onfocus=()=>{tips.textContent=text};
            groupNode.append(node);
          }
        }
        frame.replaceChildren(root);tips.textContent=detail(points.at(-1));
      };
      target.append(frame,tips);draw();
      const resize=target._chartObserver=new ResizeObserver(()=>{
        if(frame.isConnected)draw();else resize.disconnect();
      });
      resize.observe(frame);
    }
    if(!mini&&points.length)target.append(tableFor(points,mode));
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
  window.catalogTrends={inline,render,spark,get,href,fmt,date,create};
})();
