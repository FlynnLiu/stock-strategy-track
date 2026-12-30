# -*- coding: utf-8 -*-
"""
core/report.py —— 配置驱动的自包含 HTML 看板
============================================

设计取舍
--------
**不依赖任何 CDN 或前端框架**：数据以 JSON 内联，图表用原生 JS 直接绘 SVG。
好处是 `file://` 直开即可用、离线可看、无第三方失效风险。

页面由 config.json 的 `report` 段驱动：

    "report": {
      "cards":  [{"label":..., "from":"state.nav", "fmt":"num4", "note":"...", "tone":"sign"}],
      "charts": [{"id":"c1", "title":..., "type":"nav|lines", "height":310,
                  "series":[{"col":..., "label":..., "color":..., "w":2.2, "seg":true}],
                  "hlines":[{"v":0.7, "color":..., "label":...}],
                  "bands":"position", "tooltip_extra":[{"col":..., "label":...}],
                  "pctFromStart": true, "pctDp": 2,
                  "zoom": true, "minSpan": 12, "segCol": "position"}],
      "notes_html": "<b>1. ...</b><br>..."
    }

cards 在 Python 端直接格式化好（支持 `{metrics.累计收益:pct2}` 占位符），
charts 交给 JS 渲染，因此新增图表只需改配置。

`pctFromStart`（图表级，默认 false）
------------------------------------
置 true 后，**hover tooltip 里每条曲线会额外显示「累计收益」** ——
即该点数值相对**回测起点**的涨跌幅，例如
`策略净值: 1.9978 (+99.78%)`（正红负绿，符合 A 股习惯）。

- **基准 = `backtest.initial_capital`**（默认 1.0），因此**曲线最右端的百分比
  恰好等于看板「累计收益」卡**（`nav_last = cap × ∏(1+r)`，故 `nav/cap − 1 ≡ 累计收益`）。
  Python 端会自动注入 `pctBase`，无需手工写。
- 若要在非净值图上使用，可显式给 `"pctBase": <数值>`；未给且无法从 backtest 推断时，
  退回「该曲线首个有效值」作基准。
- `pctDp` 控制小数位，默认 2。
- **净值类图表建议开启**；`yMin`/`yMax` 固定在 0~1 的「分位」类图表开启无意义。

`"seg": true`（**series 级**，默认 false）—— 波段收益
------------------------------------------------------
给某条曲线开这个开关后，tooltip 会额外显示 **「波段收益」= 该点净值相对
「最近一次由空仓转为持仓时的前一日净值」的涨跌幅**，并附上**基准日**：

    2025-09-30
    ■ 策略净值: 1.9978 (+99.78%) ⟡ 波段 +12.30% 自 2025-08-14 起
    ■ 基准（买入持有）: 1.3210 (+32.10%)

- **起点判定列**由图表级 `segCol` 指定，默认取 `bands`（通常就是 `position`）。
  某日 `position > 0` 且前一日 `≤ 0` → 该日即波段首日。
- 基准 = `nav[波段首日 − 1]`，**显示的日期就是基准那天**，因此 tooltip 上的
  `波段收益` 与该日净值**逐位自洽**（悬停到那天即可复核）；基准日为第 0 天时改用
  `pctBase`（= 初始资金）并显示「自 回测起点」。
- 因执行 `lag=1`，`position` 比事件表晚一天启动，故基准日**恰好等于事件表里的
  买入（BUY）日期、净值也与该行一致**，便于两处对照。
- 空仓日（`position ≤ 0`）**不显示**波段收益。
- 与 `pctFromStart` 相互独立：可只开其一。
- 一般只给**策略净值**曲线开；基准（买入持有）全程持仓，波段 ≡ 累计，无意义。

`zoom`（图表级，**默认 true**）—— 底部日期轴 + 缩放
-----------------------------------------------------
每张图下方多一条**缩略日期轴**（全区间曲线 + 持仓底色 + 可拖拽选窗），并支持：

| 操作 | 效果 |
| --- | --- |
| 底部日期轴上滚轮 | 以光标为中心缩放 |
| 主图区滚轮 | 同上（**需先点击图表激活**，避免误拦页面滚动） |
| 底部轴拖拽选窗 / 拖两端手柄 | 平移 / 调整窗口 |
| 主图区拖拽 | 平移窗口 |
| 双击图内任意处 / 「重置缩放」按钮 | 回到全区间 |

- 缩放后 **y 轴按可见区间自动重算**（`yMin`/`yMax` 显式给定时不重算，
  如「分位」图固定 0~1）；x 轴日期刻度随窗口自适应（窗口 < 110 日时显示为 `MM-DD`）。
- `"zoom": false` 可关掉某张图的日期轴；`minSpan` 控制最小可见天数（默认 12）。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pandas as pd

from .engine import RunResult
from .spec import StrategySpec

# ==========================================================================
# 样式（保持与首版一致的浅色主题）
# ==========================================================================
CSS = """
*{box-sizing:border-box;margin:0;padding:0}
:root{
  --bg:#f5f6f8; --card:#ffffff; --line:#e4e7ec; --text:#1b2230; --muted:#6b7480;
  --red:#d64541; --red-soft:#fdeceb; --blue:#3b7dd8; --blue-soft:#eaf2fd;
  --amber:#d99414; --amber-soft:#fdf4e3; --green:#00a06b; --grey:#8b95a3;
  --shadow:0 1px 2px rgba(16,24,40,.06),0 1px 3px rgba(16,24,40,.04);
}
body{background:var(--bg);color:var(--text);font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;padding:24px 20px 60px}
.wrap{max-width:1240px;margin:0 auto}
h1{font-size:21px;font-weight:650;letter-spacing:.2px}
.sub{color:var(--muted);font-size:12.5px;margin-top:4px}
.head{display:flex;justify-content:space-between;align-items:flex-end;gap:16px;flex-wrap:wrap;margin-bottom:18px}
.badge{display:inline-flex;align-items:center;gap:6px;padding:5px 12px;border-radius:999px;font-size:12.5px;font-weight:600}
.badge.long{background:var(--red-soft);color:var(--red);border:1px solid #f6cdca}
.badge.flat{background:var(--blue-soft);color:var(--blue);border:1px solid #cfe1f8}
.badge.warn{background:var(--amber-soft);color:var(--amber);border:1px solid #f2e0b8}
.grid{display:grid;gap:12px}
.cards{grid-template-columns:repeat(auto-fit,minmax(150px,1fr));margin-bottom:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:13px 15px;box-shadow:var(--shadow)}
.card .k{color:var(--muted);font-size:11.5px;letter-spacing:.3px}
.card .v{font-size:20px;font-weight:660;margin-top:3px;font-variant-numeric:tabular-nums}
.card .n{color:var(--muted);font-size:11px;margin-top:2px}
.v.pos{color:var(--red)} .v.neg{color:var(--green)}
.panel{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px 16px 10px;box-shadow:var(--shadow);margin-bottom:16px}
.panel h2{font-size:14px;font-weight:640;margin-bottom:2px}
.panel .desc{color:var(--muted);font-size:11.5px;margin-bottom:10px}
.legend{display:flex;gap:16px;flex-wrap:wrap;font-size:12px;color:var(--muted);margin:6px 0 8px}
.legend i{display:inline-block;width:14px;height:3px;border-radius:2px;vertical-align:middle;margin-right:5px}
.legend i.sq{width:11px;height:11px;border-radius:2px}
svg{display:block;width:100%;overflow:visible}
.tip{position:fixed;pointer-events:none;background:rgba(27,34,48,.94);color:#fff;font-size:12px;
     padding:8px 10px;border-radius:6px;line-height:1.55;opacity:0;transition:opacity .1s;z-index:99;white-space:nowrap;
     font-variant-numeric:tabular-nums}
.tip b{font-weight:600}
table{width:100%;border-collapse:collapse;font-size:12.5px}
th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line);white-space:nowrap}
th{color:var(--muted);font-weight:600;font-size:11.5px;background:#fafbfc;position:sticky;top:0}
tbody tr:hover{background:#fafbfc}
.tag{padding:1.5px 7px;border-radius:4px;font-size:11px;font-weight:600}
.tag.entry{background:var(--red-soft);color:var(--red)}
.tag.exit{background:#e6f7f0;color:var(--green)}
.tag.conflict{background:var(--amber-soft);color:var(--amber)}
.tag.other{background:#eef0f3;color:#5b6572}
.scroll{max-height:420px;overflow:auto;border:1px solid var(--line);border-radius:8px}
.note{font-size:12.5px;color:var(--muted);line-height:1.85}
.note b{color:var(--text)}
.filters{display:flex;gap:8px;margin-bottom:10px;flex-wrap:wrap}
.filters button{border:1px solid var(--line);background:#fff;border-radius:6px;padding:4px 11px;font-size:12px;cursor:pointer;color:var(--muted)}
.filters button.on{background:var(--text);border-color:var(--text);color:#fff}
code{background:#f0f2f5;padding:1px 5px;border-radius:4px;font-size:12px}
.chartbox{position:relative}
.chartbox svg{user-select:none}
.axrow{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;
       font-size:11.5px;color:var(--muted);margin:3px 2px 0}
.axrow b{color:#5b6572;font-weight:600}
.axrow .axr{display:flex;align-items:center;gap:10px}
.axrow .axwin{font-variant-numeric:tabular-nums;color:#5b6572}
.axrow button{border:1px solid var(--line);background:#fff;border-radius:6px;padding:2px 9px;
       font-size:11.5px;color:var(--muted);cursor:pointer;font-family:inherit}
.axrow button:hover{background:#f7f8fa;color:var(--text)}
"""

# ==========================================================================
# 绘图 JS（通用渲染器：读 window.__DATA__.charts 配置）
# ==========================================================================
JS = r"""const D = window.__DATA__;
const NS='http://www.w3.org/2000/svg';
const tip=document.getElementById('tip');
function el(t,a){const e=document.createElementNS(NS,t);for(const k in (a||{}))e.setAttribute(k,a[k]);return e;}
function fmt(x,n){return (x===null||x===undefined||Number.isNaN(x))?'—':Number(x).toFixed(n===undefined?3:n);}
// tooltip 底色深，正红负绿（A 股习惯）
const SGN=p=>p>=0?'#ff9a94':'#57d9ac';
let CID=0;

// o: {n, labels, height, yMin, yMax, yAuto, yFmt, bands, bandColor, hlines,
//     series[{data,label,color,w,op,base,fmt,seg}], segStart, pctBase, pctDp,
//     zoom, minSpan, tipExtra(i)}
function mkLine(o){
  const W=1120,H=o.height||300,m={t:14,r:16,b:26,l:56};
  const iw=W-m.l-m.r, ih=H-m.t-m.b, n=o.n, PD=(o.pctDp===undefined?2:o.pctDp);
  const AXH=o.zoom?62:0, MINW=Math.max(2,Math.min(n,o.minSpan||12));
  const box=document.createElement('div');box.className='chartbox';
  const svg=el('svg',{viewBox:'0 0 '+W+' '+H,preserveAspectRatio:'none',style:'height:'+H+'px'});
  box.appendChild(svg);
  const cid='ck'+(CID++);
  const xf=i=>m.l+(n>1?i/(n-1):0)*iw;                       // 全区间 → x
  const onv=p=>p!=null&&!Number.isNaN(p)&&p>0;

  // 持仓区间（全区间，[起, 止] 闭区间）
  const runs=[];
  if(o.bands){let s=-1;
    for(let i=0;i<n;i++){const b=onv(o.bands[i]);
      if(b&&s<0)s=i;
      if((!b||i===n-1)&&s>=0){runs.push([s,b?i:i-1]);s=-1;}}}

  let v0=0,v1=Math.max(0,n-1),Y=[0,1],axis=null,info=null,drag=null,armed=false;
  const xv=i=>m.l+(v1>v0?(i-v0)/(v1-v0)*iw:iw/2);           // 可见窗口 → x
  const ys=v=>m.t+ih-((v-Y[0])/((Y[1]-Y[0])||1))*ih;
  const vx=px=>v0+(px-m.l)/iw*(v1-v0);                      // 可见窗口反解（浮点索引）
  function calcY(){
    if(!o.yAuto)return [o.yMin,o.yMax];
    let lo=Infinity,hi=-Infinity;
    (o.series||[]).forEach(s=>{for(let i=v0;i<=v1;i++){const v=s.data[i];
      if(v!=null&&!Number.isNaN(v)){if(v<lo)lo=v;if(v>hi)hi=v;}}});
    (o.hlines||[]).forEach(h=>{if(h.v<lo)lo=h.v;if(h.v>hi)hi=h.v;});
    if(!isFinite(lo)||!isFinite(hi)){lo=0;hi=1;}
    if(hi<=lo)hi=lo+1;
    const pad=(hi-lo)*0.08;
    return [lo-pad,hi+pad];
  }

  let vline=null,dots=[];
  function hide(){tip.style.opacity=0;
    if(vline)vline.setAttribute('opacity',0);
    dots.forEach(d=>d.setAttribute('opacity',0));}
  function show(i,cx,cy){
    let html='<b>'+o.labels[i]+'</b>';
    (o.series||[]).forEach((s,k)=>{
      const v=s.data[i], bad=(v==null||Number.isNaN(v));
      if(dots[k]){dots[k].setAttribute('cx',xv(i));dots[k].setAttribute('cy',bad?0:ys(v));
        dots[k].setAttribute('opacity',bad?0:1);}
      html+='<br><span style="color:'+s.color+'">■</span> '+s.label+': '+(s.fmt?s.fmt(v):v);
      // 累计收益（相对回测起点，与「累计收益」卡同口径）
      if(s.base!=null&&!bad){
        const p=(v/s.base-1)*100;
        html+=' <span style="color:'+SGN(p)+'">('+(p>=0?'+':'')+p.toFixed(PD)+'%)</span>';
      }
      // 波段收益（自最近一次买入起算）
      if(s.seg&&o.segStart&&!bad){
        const st=o.segStart[i];
        if(st>=0){
          const b=(st>0?s.data[st-1]:o.pctBase);
          if(b!=null&&!Number.isNaN(b)&&b!==0){
            const g=(v/b-1)*100;
            html+=' <span style="color:'+SGN(g)+'">⟡ 波段 '+(g>=0?'+':'')+g.toFixed(PD)+'%</span>'
                 +'<span style="color:#9aa3af"> 自 '+(st>0?o.labels[st-1]+' 起':'回测起点')+'</span>';
          }
        }
      }
    });
    if(o.tipExtra)html+=o.tipExtra(i);
    tip.innerHTML=html;tip.style.opacity=1;
    const tw=tip.offsetWidth||200;
    tip.style.left=Math.max(6,Math.min(cx+14,window.innerWidth-tw-12))+'px';
    tip.style.top=Math.max(6,cy-10)+'px';
  }

  function draw(){
    while(svg.firstChild)svg.removeChild(svg.firstChild);
    Y=calcY();
    const cid2=cid;
    const defs=el('defs'),cp=el('clipPath',{id:cid2});
    cp.appendChild(el('rect',{x:m.l,y:m.t-2,width:iw,height:ih+4}));
    defs.appendChild(cp);svg.appendChild(defs);
    // 持仓底色
    const gb=el('g',{'clip-path':'url(#'+cid2+')'});
    runs.forEach(r=>{
      if(r[1]<v0||r[0]>v1)return;
      const a=Math.max(r[0],v0), b=Math.min(r[1]+1,v1+1);
      gb.appendChild(el('rect',{x:xv(a),y:m.t,width:Math.max(1,xv(b)-xv(a)),height:ih,
        fill:o.bandColor||'rgba(214,69,65,.055)'}));
    });
    svg.appendChild(gb);
    // 网格 + y 轴
    const tk=o.yTicks||5;
    for(let i=0;i<=tk;i++){const v=Y[0]+(Y[1]-Y[0])*i/tk,y=ys(v);
      svg.appendChild(el('line',{x1:m.l,x2:W-m.r,y1:y,y2:y,stroke:'#eef1f4','stroke-width':1}));
      const t=el('text',{x:m.l-8,y:y+4,'text-anchor':'end',fill:'#9aa3af','font-size':11});
      t.textContent=o.yFmt?o.yFmt(v):v.toFixed(2);svg.appendChild(t);}
    // 阈值线
    (o.hlines||[]).forEach(h=>{const y=ys(h.v);
      if(y<m.t-1||y>m.t+ih+1)return;
      svg.appendChild(el('line',{x1:m.l,x2:W-m.r,y1:y,y2:y,stroke:h.color,
        'stroke-width':1.2,'stroke-dasharray':'5 4',opacity:.85}));
      const t=el('text',{x:W-m.r-4,y:y-5,'text-anchor':'end',fill:h.color,'font-size':11,'font-weight':600});
      t.textContent=h.label;svg.appendChild(t);});
    // x 轴日期（随可见窗口自适应）
    const span=v1-v0, want=Math.max(2,Math.min(8,Math.round(iw/130)));
    const stp=Math.max(1,Math.round(span/Math.max(1,want-1)));
    for(let i=v0;i<=v1;i+=stp){
      const t=el('text',{x:xv(i),y:H-8,'text-anchor':'middle',fill:'#9aa3af','font-size':11});
      t.textContent=(span<110?o.labels[i].slice(5):o.labels[i].slice(2));svg.appendChild(t);}
    // 曲线（窗口两侧各多画 1 点，避免边缘断头）
    const gs=el('g',{'clip-path':'url(#'+cid2+')'});
    const a=Math.max(0,v0-1),b=Math.min(n-1,v1+1);
    (o.series||[]).forEach(s=>{let d='';
      for(let i=a;i<=b;i++){const v=s.data[i];
        if(v==null||Number.isNaN(v))continue;
        d+=(d===''?'M':'L')+xv(i).toFixed(2)+' '+ys(v).toFixed(2)+' ';}
      gs.appendChild(el('path',{d:d,fill:'none',stroke:s.color,'stroke-width':(s.w||1.8),
        'stroke-linejoin':'round','stroke-linecap':'round',opacity:s.op||1}));});
    svg.appendChild(gs);
    // 交互层
    vline=el('line',{x1:0,x2:0,y1:m.t,y2:m.t+ih,stroke:'#98a2b3','stroke-width':1,
      'stroke-dasharray':'3 3',opacity:0});
    dots=(o.series||[]).map(s=>el('circle',{r:3.2,fill:s.color,stroke:'#fff','stroke-width':1.4,opacity:0}));
    dots.forEach(d=>svg.appendChild(d));svg.appendChild(vline);
  }

  function drawAxis(){
    if(!axis)return;
    while(axis.firstChild)axis.removeChild(axis.firstChild);
    const ty=5, hh=Math.max(10,AXH-20);
    axis.appendChild(el('rect',{x:m.l,y:ty,width:iw,height:hh,fill:'#f4f6f8',rx:3}));
    const s0=(o.series||[])[0];
    if(s0){let lo=Infinity,hi=-Infinity;
      for(let i=0;i<n;i++){const v=s0.data[i];
        if(v!=null&&!Number.isNaN(v)){if(v<lo)lo=v;if(v>hi)hi=v;}}
      if(!isFinite(lo)){lo=0;hi=1;}
      if(hi<=lo)hi=lo+1;
      let d='';
      for(let i=0;i<n;i++){const v=s0.data[i];if(v==null||Number.isNaN(v))continue;
        d+=(d===''?'M':'L')+xf(i).toFixed(2)+' '+(ty+hh-3-(v-lo)/(hi-lo)*(hh-8)).toFixed(2)+' ';}
      axis.appendChild(el('path',{d:d,fill:'none',stroke:'#c3cad4','stroke-width':1}));}
    runs.forEach(r=>{axis.appendChild(el('rect',{x:xf(r[0]),y:ty,width:Math.max(1,xf(r[1]+1)-xf(r[0])),
      height:hh,fill:'rgba(214,69,65,.10)'}));});
    const x0=xf(v0),x1=xf(v1);
    axis.appendChild(el('rect',{x:x0,y:ty,width:Math.max(3,x1-x0),height:hh,
      fill:'rgba(59,125,216,.14)',stroke:'#3b7dd8','stroke-width':1,rx:3}));
    [x0,x1].forEach(x=>{axis.appendChild(el('rect',{x:x-3.5,y:ty-1,width:7,height:hh+2,
      fill:'#3b7dd8',rx:3.5,style:'cursor:ew-resize'}));});
    const st=Math.max(1,Math.floor(n/6));
    for(let i=0;i<n;i+=st){
      const t=el('text',{x:xf(i),y:AXH-2,'text-anchor':'middle',fill:'#9aa3af','font-size':10.5});
      t.textContent=o.labels[i].slice(2);axis.appendChild(t);}
  }

  function setWindow(a,b){
    let s=Math.round(Math.min(a,b)),e=Math.round(Math.max(a,b));
    if(e-s+1<MINW){const mid=(s+e)/2;s=Math.round(mid-MINW/2);e=s+MINW-1;}
    if(s<0){e+=-s;s=0;}
    if(e>n-1){s-=e-(n-1);e=n-1;}
    if(s<0)s=0;
    v0=s;v1=Math.max(s,Math.min(n-1,e));
    draw();drawAxis();
    if(info)info.textContent=o.labels[v0]+' ~ '+o.labels[v1]+'　·　'+(v1-v0+1)+'/'+n+' 个交易日';
  }
  function zoomAt(k,f){
    const w=Math.max(1,v1-v0), nw=Math.max(MINW-1,Math.min(n-1,w*f));
    const r=(k-v0)/w;
    setWindow(k-r*nw,k-r*nw+nw);
  }
  function wheelZoom(ev,elem){
    // 主图需先点一下才接管滚轮，避免误拦页面滚动；底部日期轴始终接管
    if(elem===svg&&!armed)return;
    ev.preventDefault();armed=true;
    const r=elem.getBoundingClientRect();
    const px=(ev.clientX-r.left)/r.width*W;
    const k=elem===svg?Math.max(v0,Math.min(v1,vx(px)))
                      :Math.max(0,Math.min(n-1,((px-m.l)/iw)*(n-1)));
    zoomAt(k,ev.deltaY>0?1.15:1/1.15);
  }

  // ---- 主图：hover 十字线 + 拖拽平移 + 滚轮缩放 ----
  svg.addEventListener('mousemove',ev=>{
    if(drag)return;
    const r=svg.getBoundingClientRect();
    const px=(ev.clientX-r.left)/r.width*W, py=(ev.clientY-r.top)/r.height*H;
    if(py<m.t||py>m.t+ih){hide();return;}
    // 左右留白区也吸附到首/末根 bar（否则最末一根在整数像素下点不到）
    let i=Math.round(vx(px));i=Math.max(v0,Math.min(v1,i));
    if(vline){vline.setAttribute('x1',xv(i));vline.setAttribute('x2',xv(i));vline.setAttribute('opacity',.8);}
    show(i,ev.clientX,ev.clientY);
  });
  svg.addEventListener('mouseleave',hide);
  svg.addEventListener('mousedown',ev=>{
    const r=svg.getBoundingClientRect();
    const py=(ev.clientY-r.top)/r.height*H;
    if(py<m.t||py>m.t+ih)return;
    ev.preventDefault();armed=true;hide();
    const px=(ev.clientX-r.left)/r.width*W;
    const st={px0:px,v0:v0},vs=Math.max(1,v1-v0);
    const mv=e=>{const q=(e.clientX-r.left)/r.width*W;
      const d=-((q-st.px0)/iw)*vs;setWindow(st.v0+d,st.v0+d+vs);};
    const up=()=>{window.removeEventListener('mousemove',mv);window.removeEventListener('mouseup',up);};
    window.addEventListener('mousemove',mv);window.addEventListener('mouseup',up);
  });
  svg.addEventListener('dblclick',()=>setWindow(0,n-1));
  svg.addEventListener('wheel',ev=>wheelZoom(ev,svg),{passive:false});

  // ---- 底部日期轴（缩略图 + 选窗） ----
  if(AXH){
    axis=el('svg',{viewBox:'0 0 '+W+' '+AXH,preserveAspectRatio:'none',style:'height:'+AXH+'px'});
    box.appendChild(axis);
    const row=document.createElement('div');row.className='axrow';
    const hint=document.createElement('span');
    hint.innerHTML='底部日期轴：<b>滚轮</b>缩放 · <b>拖拽</b>平移 · 拖两端手柄调窗口 · 双击重置';
    const right=document.createElement('span');right.className='axr';
    info=document.createElement('span');info.className='axwin';
    const rb=document.createElement('button');rb.textContent='重置缩放';
    rb.addEventListener('click',()=>setWindow(0,n-1));
    right.appendChild(info);right.appendChild(rb);
    row.appendChild(hint);row.appendChild(right);box.appendChild(row);

    axis.addEventListener('wheel',ev=>wheelZoom(ev,axis),{passive:false});
    axis.addEventListener('dblclick',()=>setWindow(0,n-1));
    axis.addEventListener('mousedown',ev=>{
      ev.preventDefault();armed=true;hide();
      const r=axis.getBoundingClientRect();
      const px=(ev.clientX-r.left)/r.width*W;
      const x0=xf(v0),x1=xf(v1);
      let mode='pan';
      if(Math.abs(px-x0)<=8)mode='L';
      else if(Math.abs(px-x1)<=8)mode='R';
      else if(px<x0||px>x1){
        const half=(v1-v0)/2;
        const k=Math.max(0,Math.min(n-1,((px-m.l)/iw)*(n-1)));
        setWindow(k-half,k+half);mode='pan';
      }
      drag={mode:mode,px0:px,v0:v0,v1:v1};
      const mv=e=>{
        if(!drag)return;
        const q=(e.clientX-r.left)/r.width*W;
        const d=((q-drag.px0)/iw)*(n-1);
        if(drag.mode==='pan')setWindow(drag.v0+d,drag.v1+d);
        else if(drag.mode==='L')setWindow(Math.min(drag.v0+d,drag.v1-MINW+1),drag.v1);
        else setWindow(drag.v0,Math.max(drag.v1+d,drag.v0+MINW-1));
      };
      const up=()=>{drag=null;window.removeEventListener('mousemove',mv);window.removeEventListener('mouseup',up);};
      window.addEventListener('mousemove',mv);window.addEventListener('mouseup',up);
    });
  }
  setWindow(0,n-1);
  return box;
}

const S=D.series,n=S.length,labels=S.map(r=>r.date);
function pick(col){return S.map(r=>(r[col]===undefined?null:r[col]));}

// ---- 图表 ----
(D.charts||[]).forEach(function(cfg){
  const host=document.getElementById(cfg.id); if(!host)return;
  const pd=(cfg.pctDp===undefined?2:cfg.pctDp);
  const series=(cfg.series||[]).map(function(s){
    var data=pick(s.col),base=null;
    if(cfg.pctFromStart){
      // 优先用显式/注入的基准（净值图 = initial_capital，使最右端 ≡ 看板「累计收益」卡）
      if(typeof cfg.pctBase==='number'){base=cfg.pctBase;}
      else{for(var j=0;j<data.length;j++){var u=data[j];
        if(u!=null&&!Number.isNaN(u)&&u!==0){base=u;break;}}}
    }
    return {
      name:s.label,label:s.label,data:data,color:s.color,w:s.w,op:s.op,seg:!!s.seg,
      base:base,pctDp:pd,
      fmt:s.fmt==='pct'?function(v){return v==null?'—':(v*100).toFixed(2)+'%';}
         :(s.dp!==undefined?function(v){return fmt(v,s.dp);}:function(v){return fmt(v,4);})
    };});
  // 波段起点：自最近一次「由空仓转为持仓」起算（空仓日为 -1 → 不显示）
  var segCol=cfg.segCol||cfg.bands||null,segStart=null;
  if(segCol){
    var pp=pick(segCol);segStart=[];var cur=-1;
    for(var i=0;i<n;i++){
      var onp=(pp[i]!=null&&!Number.isNaN(pp[i])&&pp[i]>0);
      if(!onp)cur=-1; else if(i===0||!(pp[i-1]>0))cur=i;
      segStart.push(cur);
    }
  }
  var yMin=cfg.yMin,yMax=cfg.yMax,yAuto=false;
  if(yMin===undefined||yMax===undefined){yAuto=true;yMin=0;yMax=1;}
  host.appendChild(mkLine({
    n:n,labels:labels,height:cfg.height||300,yMin:yMin,yMax:yMax,yAuto:yAuto,
    zoom:cfg.zoom!==false,minSpan:cfg.minSpan,
    yFmt:cfg.yFmt==='pct'?function(v){return (v*100).toFixed(0)+'%';}:function(v){return v.toFixed(2);},
    bands:cfg.bands?pick(cfg.bands):null,
    bandColor:cfg.bandColor,
    hlines:cfg.hlines,series:series,pctDp:pd,
    pctBase:(typeof cfg.pctBase==='number'?cfg.pctBase:null),
    segStart:segStart,
    tipExtra:(cfg.tooltip_extra?function(i){
      var h='';cfg.tooltip_extra.forEach(function(t){
        h+='<br><span style="color:#8b95a3">▮</span> '+t.label+': '+fmt(S[i][t.col],t.dp===undefined?2:t.dp);});
      return h;}:null)
  }));
});

// ---- 指标卡 ----
(D.cards||[]).forEach(function(c){
  const e=document.getElementById(c.dom); if(!e)return;
  e.textContent=c.text; if(c.tone)e.className='v '+c.tone;
});

// ---- 事件表 ----
const T=D.events;
function render(f){
  const body=document.getElementById('tbody');
  body.innerHTML=T.filter(function(r){return f==='ALL'||r.action===f;}).map(function(r){
    return '<tr><td>'+r.date+'</td><td><span class="tag '+r.tone+'">'+r.badge+'</span></td>'+
      '<td style="white-space:normal;max-width:560px">'+r.reason+'</td>'+
      '<td style="text-align:right">'+r.price+'</td>'+
      '<td style="text-align:right">'+r.nav+'</td></tr>';}).join('');
  const n2=T.filter(function(r){return f==='ALL'||r.action===f;}).length;
  document.getElementById('cnt').textContent=n2;
}
document.querySelectorAll('.filters button').forEach(function(b){
  b.addEventListener('click',function(){
    document.querySelectorAll('.filters button').forEach(function(x){x.classList.remove('on');});
    b.classList.add('on');render(b.dataset.f);});});
render('ALL');
"""


# ==========================================================================
# 数值格式化
# ==========================================================================
def _fmt_value(v, kind: str) -> str:
    if v is None:
        return "—"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if f != f:
        return "—"
    if kind == "pct1":
        return f"{f * 100:.1f}%"
    if kind == "pct2":
        return f"{f * 100:.2f}%"
    if kind == "num2":
        return f"{f:.2f}"
    if kind == "num3":
        return f"{f:.3f}"
    if kind == "num4":
        return f"{f:.4f}"
    if kind == "int":
        return f"{int(round(f))}"
    return str(v)


def _resolve(path: str, ctx: dict):
    cur = ctx
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _render_placeholder(text: str, ctx: dict) -> str:
    """把 `{metrics.累计收益:pct2}` 这类占位符替换为实际值。"""
    if not text:
        return ""
    out, i = [], 0
    while i < len(text):
        if text[i] == "{":
            j = text.find("}", i)
            if j == -1:
                out.append(text[i:])
                break
            token = text[i + 1 : j]
            path, _, kind = token.partition(":")
            val = _resolve(path.strip(), ctx)
            out.append(_fmt_value(val, kind.strip() or "raw") if val is not None else "—")
            i = j + 1
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


# ==========================================================================
# 默认 report 配置
# ==========================================================================
def default_report(spec: StrategySpec) -> dict:
    """未提供 report 段时的通用兜底：净值图 + 分位图 + 事件表。"""
    cards = [
        {"label": "策略净值", "from": "state.nav", "fmt": "num4", "note": "起点 1.0000"},
        {"label": "累计收益", "from": "metrics.累计收益", "fmt": "pct2", "tone": "sign"},
        {"label": "年化收益", "from": "metrics.年化收益", "fmt": "pct2", "tone": "sign"},
        {"label": "最大回撤", "from": "metrics.最大回撤", "fmt": "pct2", "tone": "neg"},
        {"label": "夏普比率", "from": "metrics.夏普比率", "fmt": "num2"},
    ]
    used = []
    for r in spec.rules:
        for c in r.conditions:
            if c.factor not in used:
                used.append(c.factor)
    charts = [{
        "id": "c1", "title": "净值走势", "type": "nav", "height": 310,
        "bands": "position",
        "pctFromStart": True,
        "series": [
            {"col": "nav", "label": "策略净值", "color": "#d64541", "w": 2.2, "dp": 4, "seg": True},
            {"col": "nav_bench", "label": "基准（买入持有）", "color": "#8b95a3", "w": 1.5, "dp": 4},
        ],
    }]
    return {"cards": cards, "charts": charts, "notes_html": ""}


# ==========================================================================
# 生成
# ==========================================================================
def _action_tone(action: str, spec: StrategySpec) -> tuple[str, str]:
    """动作 → (CSS 类, 展示文案)。"""
    labels = {r.key.upper(): r.label for r in spec.rules}
    labels["CONFLICT_FLAT"] = "冲突清仓"
    labels["CONFLICT_HOLD"] = "冲突维持"
    labels["MAXHOLD_FLAT"] = "到期平仓"
    badge = labels.get(action, action)
    entry = spec.entry_rule
    if action == (entry.key.upper() if entry else None):
        tone = "entry"
    elif action in ("CONFLICT_FLAT", "CONFLICT_HOLD"):
        tone = "conflict"
    elif action == "MAXHOLD_FLAT":
        tone = "other"
    else:
        tone = "exit"
    return tone, badge


def build_html(result: RunResult, out_path: str | Path | None = None,
               notes_file: str | Path | None = None) -> Path:
    spec = result.spec
    bt = result.bt
    ev = result.events
    state = result.state()
    m, mb = result.metrics, result.metrics_bench

    cfg = dict(default_report(spec))
    cfg.update(spec.report or {})
    if not cfg.get("charts"):
        cfg["charts"] = default_report(spec)["charts"]

    # 上下文：供卡片/备注里的占位符取值
    ctx = {"state": state, "metrics": m, "bench": mb, "spec": {"name": spec.name,
                                                              "start": spec.backtest.start}}

    # ---- 卡片 ----
    card_html = []
    js_cards = []
    for i, c in enumerate(cfg.get("cards", [])):
        dom = f"m{i}"
        val = _resolve(str(c.get("from", "")), ctx)
        text = _fmt_value(val, c.get("fmt", "raw"))
        tone = c.get("tone", "")
        if tone == "sign":
            tone = "pos" if (val is not None and float(val) > 0) else "neg"
        note = _render_placeholder(c.get("note", ""), ctx)
        cls = f"v {tone}".strip()
        card_html.append(
            f'<div class="card"><div class="k">{c.get("label", "")}</div>'
            f'<div class="{cls}" id="{dom}">{text}</div>'
            f'<div class="n">{note}</div></div>'
        )
        js_cards.append({"dom": dom, "text": text, "tone": tone or None})

    # ---- 图表 ----
    chart_html, js_charts = [], []
    for ch in cfg.get("charts", []):
        legend = "".join(
            f'<span><i style="background:{s.get("color", "#888")}"></i>{s.get("label", s.get("col"))}</span>'
            for s in ch.get("series", [])
        )
        if ch.get("bands"):
            legend += ('<span><i class="sq" style="background:rgba(214,69,65,.25)"></i>'
                       f'持仓区间（{ch["bands"]}）</span>')
        chart_html.append(
            f'<div class="panel"><h2>{ch.get("title", "")}</h2>'
            f'<div class="desc">{ch.get("desc", "")}</div>'
            f'<div class="legend">{legend}</div>'
            f'<div id="{ch["id"]}"></div></div>'
        )
        js_ch = {k: v for k, v in ch.items() if k != "desc" and k != "title"}
        # 开启「区间百分比收益」时注入基准：用回测初始资金，使曲线最右端 ≡ 看板「累计收益」卡。
        # ⚠️ 不能用曲线首个有效值 —— bt 首行 = cap×(1+r₀)，会与累计收益差一个首日收益率。
        if js_ch.get("pctFromStart") and js_ch.get("pctBase") is None:
            js_ch["pctBase"] = float(spec.backtest.initial_capital or 1.0)
        js_charts.append(js_ch)

    # ---- 事件表 ----
    # ⚠️ 展示用**时间倒序**（最新在前）：事件往往几十上百条，
    #    正序时最关心的「最近发生了什么」要滚到表格底部才能看到。
    #    筛选按钮的生成仍用**正序**（按各动作首次出现的先后），避免按钮次序随最新事件漂移。
    ev_rows = []
    price_col = spec.execution.close_col
    for _, r in ev.iterrows():
        tone, badge = _action_tone(str(r["action"]), spec)
        ev_rows.append({
            "date": str(r["date"]),
            "action": str(r["action"]),
            "tone": tone,
            "badge": badge,
            "reason": str(r["reason"]),
            "price": _fmt_value(r.get(price_col), "num2"),
            "nav": _fmt_value(r.get("nav"), "num4"),
        })

    # 筛选按钮：按实际出现过的动作生成（用正序）
    seen, order = set(), []
    for r in ev_rows:
        if r["action"] not in seen:
            seen.add(r["action"])
            order.append(r)
    btn_html = '<button class="on" data-f="ALL">全部</button>' + "".join(
        f'<button data-f="{r["action"]}">{r["badge"]}</button>' for r in order
    )

    # 表格数据翻转为倒序
    ev_rows = list(reversed(ev_rows))

    # ---- 系列数据（回测区间） ----
    factor_cols = [f.name for f in spec.factors]
    base_cols = ["date", "nav", "nav_bench", "position", price_col, spec.execution.open_col, "index_ret"]
    want = list(dict.fromkeys(base_cols + factor_cols))
    series = []
    for _, r in bt.iterrows():
        rec = {}
        for c in want:
            if c not in bt.columns:
                continue
            v = r[c]
            if c == "date":
                rec[c] = str(v)
            elif c == "position":
                rec[c] = None if pd.isna(v) else float(v)
            else:
                try:
                    fv = float(v)
                    rec[c] = None if fv != fv else round(fv, 6)
                except (TypeError, ValueError):
                    rec[c] = None
        series.append(rec)

    # ---- 徽标 ----
    last_row = bt.iloc[-1] if len(bt) else None
    n_trig = 0
    if last_row is not None:
        n_trig = sum(1 for r in spec.rules if bool(last_row.get(f"sig_{r.key}", False)))
    conflict = n_trig > 1
    pos = state.get("target_position")
    label = state.get("target_position_label")
    if conflict:
        badge_cls = "warn"
        badge_text = f"最新交易日 {n_trig} 个条件同时成立 · 按 {spec.conflict.mode} 处置"
    elif pos is not None and float(pos) > 0:
        badge_cls = "long"
        badge_text = f"当前建议：{label or '持有'}"
    else:
        badge_cls, badge_text = "flat", "当前建议：空仓观望"

    payload = json.dumps(
        {"series": series, "charts": js_charts, "cards": js_cards, "events": ev_rows},
        ensure_ascii=False, separators=(",", ":"),
    ).replace("</", "<\\/")

    notes = cfg.get("notes_html", "") or ""
    # 长文案建议单独放文件，避免在 JSON 里大量转义：config 里写 "notes_file": "notes.html"
    nf = cfg.get("notes_file")
    if nf:
        cand = Path(nf)
        if not cand.is_absolute() and out_path:
            cand = Path(out_path).parent / nf
        if cand.exists():
            notes = cand.read_text(encoding="utf-8")

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{spec.name} · 信号看板</title>
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
  <div class="head">
    <div>
      <h1>{spec.name}</h1>
      <div class="sub">{cfg.get('subtitle', '')}　·　回测区间：{spec.backtest.start} ~ {state['as_of']}　·　
        数据截止：{state['data_last_date']}　·　生成于 {datetime.now().strftime('%Y-%m-%d %H:%M')}</div>
    </div>
    <div><span class="badge {badge_cls}">{badge_text}</span></div>
  </div>

  <div class="grid cards">
    {''.join(card_html)}
  </div>

  {''.join(chart_html)}

  <div class="panel">
    <h2>信号事件明细（共 <span id="cnt">0</span> 次）</h2>
    <div class="desc">仓位变化点，按时间<b>倒序</b>（最新在前）。最近一次：<span id="reason" style="color:#d64541"></span></div>
    <div class="filters">{btn_html}</div>
    <div class="scroll">
      <table>
        <thead><tr><th>日期</th><th>动作</th><th>触发原因</th>
          <th style="text-align:right">标的</th><th style="text-align:right">事件后净值</th></tr></thead>
        <tbody id="tbody"></tbody>
      </table>
    </div>
  </div>

  {f'<div class="panel"><h2>口径说明</h2><div class="note">{notes}</div></div>' if notes else ''}
</div>
<div class="tip" id="tip"></div>
<script>window.__DATA__={payload};</script>
<script>{JS}</script>
<script>
(function(){{
  var e=document.getElementById('reason');
  // events 已按时间倒序，最近一次即第一个
  if(e&&window.__DATA__.events.length){{
    var l=window.__DATA__.events[0];
    e.textContent=l.date+' · '+l.reason;
  }}
}})();
</script>
</body>
</html>
"""
    p = Path(out_path) if out_path else Path("index.html")
    p.write_text(html, encoding="utf-8")
    return p
