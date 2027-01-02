#!/usr/bin/env python3
"""
basis 页面生成 —— 股指期货基差 / 年化贴水率 + 股指期权 PCR（对冲盘 · 量化拥挤度）。

单独更新本模块（不依赖其他模块）：
    python get-data/fetch_basis.py     # ① 取数 → basis/history.json（中金所期货 + 期权 CSV）
    python basis/gen_html.py           # ② 重建 → basis/index.html
  对话命令词：**更新基差**（等价于上面两步；也可用 `python update.py basis`）

解读要点：
    年化贴水率越负 = 对冲成本越高 = 中性策略拥挤 / 看空需求强；收敛甚至转正 = 需求缓解。
    配合 index-futures 的分会员持仓一起看，才能区分「方向性看空」与「中性策略扩容」。

⚠️ 核心口径（务必理解，否则会把噪声读成信号）：
    年化 = 基差率 × 365 / 剩余日历天数 —— 分母趋近 0 时年化被急剧放大。
    临近交割时基差本身收敛到 0 附近，但「小基差 ÷ 极小天数」会算出 |年化| 数十甚至上百 %
    （实测：剩 1 天时基差率 −0.39% → 年化 −143%），**那是对冲成本无关的数学噪声**。
    故本页对所有年化统计与作图统一剔除「剩余日历天数 < MIN_DAYS(5)」的样本，
    并在图中以缺口表示（`spanGaps:false`）——缺口 = 交割周，该段年化无解释力。

页面结构：
    ① 页头数据评级条（可信度 A / 准确率 B —— 行情原始、年化为推算且经交割周过滤）
    ② 卡片：四品种年化贴水率（含区间分位）
    ③ 多周期解读（短 1–5 / 中 5–20 / 长 20–60 / 超长 60–250 交易日 + 综合判断）
    ④ 主表：四品种基差与年化（最新日）
    ⑤ 年化贴水率走势：**只画沪深300（IF）** + 沪深300 指数，并标注当前历史分位
    ⑥ 股指期权 PCR 走势：**只画沪深300（IO）** + 沪深300 指数，并标注当前历史分位
    ⑦ 口径与边界

走势图的标注口径（⑤⑥ 共用，2026-10-09 起）：
    主折线外另画两类水平线 —— **当前值线**（琥珀色虚线）与**分位参考线**（p20/p50/p80），
    把「当前值在历史分布中的位置」从文字变成看得见的位置；图上方另有一行徽章写明
    当前值 / 分位 / 参考线数值（**纯 DOM**，不依赖 canvas 绘制，故为保底）。
    ⚠️ 图上分位 = **全历史日值**分位（`pct_rank`）；「多周期解读」用的是**滚动窗口**分位 —— 口径不同。
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "get-data"))

from page_kit import (cards, chart_block, chart_theme_js, horizon_block,  # noqa: E402
                      js_var, note, num_cell, page, pct_rank, plain,
                      rate_strip, rate_tags, roll_pctile, save, section,
                      table, tight_bounds, wmean)

DATA = Path(__file__).resolve().parent / "history.json"
OUT = Path(__file__).resolve().parent / "index.html"
ORDER = ["IF", "IH", "IC", "IM"]
# 图表配色统一走 `page_kit.chart_theme_js()` 注入的 window.TH（读 CSS 变量）→ JS 里只写 TH.xxx；
# 数据语义色（主折线 #993C1D 等）保留字面量。**改主题只需改 page_kit 的 CSS :root**。

# 数据评级（对应 PROJECT.md「数据源可信度分级」，写进页头标题）
RATE = [("可信度", "A"), ("准确率", "B")]
RATE_DESC = [
    "期货/期权行情与持仓来自中金所官方每日 CSV（可直接从 cffex.com.cn 原始文件复算），"
    "现货指数来自腾讯日K，全部为原始观测值",
    "基差 = 期货 − 现货（原始值相减）；但「年化贴水率」= 基差率 × 365 / 剩余天数属「推算」，"
    "且临近交割时该式会被急剧放大（分母趋近 0）→ 本页统一剔除剩余 <5 天样本",
]

# 多周期解读：窗口长度 = 该档上限交易日数（实际取可用长度，不足时如实标注）
HORIZONS = [
    (5, "短期", "1–5 个交易日", "捕捉对冲成本的脉冲；单周样本少、噪声大，只作提示"),
    (20, "中期", "5–20 个交易日", "约 1 个月，<b>对冲成本趋势确认的主力窗口</b>"),
    (60, "长期", "20–60 个交易日", "约一个季度，看中性策略是否在系统性扩容"),
    (250, "超长期", "60–250 个交易日", "约一年，定「拥挤度」的水位与周期位置"),
]

MAIN_VAR = "IC"      # 主指标：中证500 年化贴水（量化中性对冲盘最厚、贴水最深，最常被引用）
MIN_DAYS = 5         # 年化贴水率仅在此剩余天数之上才有解释力（见文件头「核心口径」）
FLAT = 0.5           # 「贴水加深 / 收窄」的阈值（pct，用于窗口对比）
MIN_WINDOWS = 20     # 滚动窗口分位所需的最少「可用窗口数」——
                     # ⚠️ `page_kit.roll_pctile()` 只要求 ≥3，但那对**窗口 ≈ 全序列长度**的情形太宽松：
                     # 超长期 250 日窗口配 254 天数据只有 5 个窗口、且相邻窗共享 249 天
                     # → 等于 1 个独立样本，实测会算出「100% 历史最浅档」这种**假分位**。
                     # 故在 basis 内加此守卫（不改共用函数，避免影响其他模块）。

# ── 股指期权隐含波动率（认沽隐波）+「股价 × PCR × 认沽隐波」八格矩阵 ──
# IV 由 `get-data/fetch_basis.py` 用 Black-76 从「今结算」反解（标的 = 同到期月期货结算价），
# 已用中金所**官方 Delta** 交叉校验（反算 Delta 平均绝对误差 0.0015）。
IV_VAR = "IO"        # 认沽隐波取 IO（沪深300 股指期权）—— 与 PCR 图同标的，可同图叠读
IV_RISE = 0.25       # 认沽隐波**日变化 > +0.25pt** 记为「升」，否则「降/平」
                     # （阈值与前次实证检验所用口径一致，便于与 README 边界第 9 条对照）

# 两张 ETF 期权图的隐波（QVIX）「升」阈值 —— 按**各自日变化 σ 的 0.156 倍**归一：
# IO 的 0.25pt ÷ 其日变化 σ(1.605) = 0.156，即「显著上升」在三张图上是同一分位基准
# （实测 Δ>0.25 在 IO 上占 37% 交易日）。QVIX 量级更大（33 / 40），直接套 0.25 会判出 43~44%「升」。
# 实测 σ：创业板 3.30 → 0.50（占 36%）；科创50 4.15 → 0.65（占 37%）。
QVIX_RISE = {"CYB": 0.50, "KCB": 0.65}

# ⚠️ 这是**用户给定的矩阵**，照录实现；其预测效力**未经通过**（详见页面脚注与 README 边界第 9 条）。
# 键 = (股价, PCR, 认沽隐波)，值 = (主导解读, 判断)
MATRIX = {
    ("涨", "走高", "降/平"): ("机构卖沽，看不跌", "看多"),
    ("涨", "走高", "升"):    ("买方买沽防回调", "看空 / 谨慎"),
    ("跌", "走高", "降/平"): ("机构卖沽承接", "看多 / 支撑"),
    ("跌", "走高", "升"):    ("买方恐慌买沽", "看空"),
    ("涨", "走低", "降/平"): ("机构卖购 / 不卖沽，看不涨", "看空 / 谨慎"),
    ("涨", "走低", "升"):    ("矛盾：涨中 PCR 走低、认沽隐波反而升 → 防回调＋上方压制", "偏空 / 谨慎"),
    ("跌", "走低", "降/平"): ("机构卖购 / 撤沽，趋势偏空", "看空"),
    ("跌", "走低", "升"):    ("矛盾：PCR 走低、认沽隐波却升 → 恐慌与仓位减少并存", "偏空 / 高波动谨慎"),
}
# 八格回测统计（2026-10-10 实测，253 个交易日；供 tooltip 与脚注引用，**不是**打包数据时的再计算）
MATRIX_TEST = {
    "n": 253, "note": "矩阵判断在看多/看空两组的 1/3/5/20 日胜率上均未通过检验（详见 README 边界第 9 条）",
}

# ══════════════════════════════════════════════════════════════════════
# 走势图 JS（普通字符串 + @@占位@@ 替换 —— 避免 f-string 里大量 {{ }} 转义出错）
# ⚠️ 结构：**第 1 个 <script> 只做定义**（数据 + 公共函数，不 new Chart），
#    后两个 <script> 各自 new 一个图。这是项目约定：**同一 <script> 内连续 new Chart 两次时，
#    第二个会静默失败**（浏览器只报跨域 Script error，而单独重放同段 JS 却成功）。
# ══════════════════════════════════════════════════════════════════════
_JS_COMMON = r"""
// ⚠️ 所有颜色一律走 window.TH（由 page_kit.chart_theme_js() 从 CSS 变量读回）——
//    **不要在 canvas 里写颜色字面量**：CSS 覆盖不到 canvas，换主题时最难发现的就是
//    「白底上的白字」。TH 缺失时 chart_theme_js() 内有硬编码回退，不会变全黑。
var AXIS = { ticks:{ color:TH.axis, font:{size:10}, autoSkip:true, maxTicksLimit:10 },
             grid:{ color:TH.grid } };
// 图例 / 提示框只留主折线与对照指数：参考线 label 以「·」开头、「当前值线」以「当前」开头
function inLegend(t) { return t.indexOf('·') !== 0 && t.indexOf('当前') !== 0; }
// 提示框用**浅色底深字**（Chart.js 默认黑底白字，在浅色页面上会格外割裂）
var TIP_STYLE = { backgroundColor:TH.tipBg, titleColor:TH.tipTitle, bodyColor:TH.tipBody,
                  borderColor:'#e3e8ef', borderWidth:1, padding:8, boxPadding:4 };
var LEG = { legend:{ labels:{ color:TH.legend, font:{size:11}, boxWidth:12,
                             filter:function (it) { return inLegend(it.text); } } },
            tooltip: Object.assign({ mode:'index', intersect:false,
                      filter:function (it) { return inLegend(it.dataset.label); },
                      callbacks:{ label:function (c) {
                        var y = c.parsed.y;
                        if (c.dataset.yAxisID === 'y1') return c.dataset.label+': '+
                          (y==null?'--':y.toLocaleString(undefined,
                            {minimumFractionDigits:2,maximumFractionDigits:2}));
                        return c.dataset.label+': '+(y==null?'--':y); } } }, TIP_STYLE) };
// 提示框尾部：按「股价 × PCR × 隐波」八格矩阵追加解读。
// ⚠️ 三张图各有自己的单元格数组，故用**工厂函数**接收 cells（不同图不能共用同一个闭包）。
function makeTipMatrix(cells) {
  return function (items) {
    var i = items && items.length ? items[0].dataIndex : -1;
    var c = (cells && cells.length) ? cells[i] : null;
    if (!c) return [];
    return [ '',
             '矩阵输入：股价' + c[0] + '｜PCR' + c[1] + '｜隐波' + c[2] + '（均为日变化）',
             '机制解读：' + c[3],
             '矩阵判断：' + c[4] ];
  };
}
// 由共享 LEG 派生一个带 afterBody 的 plugins 配置（不能复用同一对象后改属性，否则会污染别的图）
function legWith(afterBodyFn) {
  var t = Object.assign({}, LEG.tooltip,
            { callbacks: Object.assign({}, LEG.tooltip.callbacks, { afterBody: afterBodyFn }) });
  return { legend: LEG.legend, tooltip: t };
}
// 对照指数线（灰虚线，右轴）—— 每张图传自己的变量与名称
function idxDs(name, data) {
  return { type:'line', label:name, data:data, borderColor:TH.idx, backgroundColor:TH.idx,
           borderWidth:1.3, borderDash:[5,4], pointRadius:0, tension:0.2,
           yAxisID:'y1', order:1, spanGaps:true };
}
function idxAxis(name, lo, hi) {
  return { position:'right', min:lo, max:hi, beginAtZero:false,
           ticks:{ color:TH.axis, font:{size:10}, maxTicksLimit:7,
                   callback:function(v){ return v.toLocaleString(); } },
           grid:{ drawOnChartArea:false },
           title:{ display:true, text:name+'（区间缩放）', color:TH.axis, font:{size:10} } };
}
// 隐波轴（第二根左轴：PCR 与隐波量纲不同，必须各自成轴，共用一根会把某条压成直线）
function volAxis(name, lo, hi) {
  return { position:'left', min:lo, max:hi, beginAtZero:false,
           ticks:{ color:TH.blue, font:{size:10}, maxTicksLimit:7,
                   callback:function(v){ return v+'%'; } },
           grid:{ drawOnChartArea:false },
           title:{ display:true, text:name, color:TH.blue, font:{size:10} } };
}
var HS_DS = idxDs('沪深300', HS300);            // 年化图的对照线（期权图各有自己的 idxDs）
function fillVal(v) { return C_LABELS.map(function () { return v; }); }
function refDs(label, val, color) {
  return { label:'· '+label, data:fillVal(val), borderColor:color, backgroundColor:color,
           borderWidth:1, borderDash:[4,4], pointRadius:0, tension:0, order:8, spanGaps:true };
}
function CUR_DS(val) {
  return { label:'当前', data:fillVal(val), borderColor:TH.accent, backgroundColor:TH.accent,
           borderWidth:1.3, borderDash:[7,4], pointRadius:0, tension:0, order:7, spanGaps:true };
}
// 隐波轴的当前值线（蓝色，与 PCR 的琥珀色当前线区分）
function CUR_DS_IV(val) {
  return { label:'当前（隐波）', data:fillVal(val), borderColor:TH.blue, backgroundColor:TH.blue,
           borderWidth:1.3, borderDash:[7,4], pointRadius:0, tension:0,
           yAxisID:'y2', order:7, spanGaps:true };
}
// 在当前值处画一块文字标注（当前值 + 历史分位）
// ⚠️ 全包 try/catch：标注失败绝不能影响折线本身（canvas 绘制失败会中断整张图）
function curTag(id, val, text, axis) {
  return { id:id, afterDatasetsDraw:function (c) {
    try {
      var sc = c.scales[axis || 'y'];
      if (!sc || val === null || val === undefined) return;
      var y = sc.getPixelForValue(val), a = c.chartArea;
      if (y < a.top || y > a.bottom) return;
      var ctx = c.ctx; ctx.save();
      ctx.font = '600 11px -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif';
      var w = ctx.measureText(text).width + 14, h = 17;
      var x = a.left + 8, ty = Math.max(a.top + 2, Math.min(y - h - 5, a.bottom - h - 2));
      ctx.fillStyle = TH.tipBg; ctx.strokeStyle = TH.accent; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.rect(x, ty, w, h); ctx.fill(); ctx.stroke();
      ctx.fillStyle = TH.accent; ctx.textBaseline = 'middle';
      ctx.fillText(text, x + 7, ty + h / 2 + 0.5);
      ctx.restore();
    } catch (e) {}
  } };
}
"""

# ── 期权情绪图（三张共用模板）──
# 沪深300（IO 股指期权）、创业板（159915 ETF 期权）、科创50（588000 ETF 期权）**结构完全相同**：
#   主折线 = PCR ｜ 第二左轴 = 隐波 ｜ 右轴 = 对照指数；各配「当前值线 + p20/p50/p80 参考线 + 矩阵 tooltip」。
# 故用**同一模板 + 占位符**生成三份，改样式只改这一处（勿复制三份代码）。
# 变量名约定：{KEY}_PCR / {KEY}_VOL / {KEY}_IDX / {KEY}_PCUR / {KEY}_VCUR / {KEY}_PREF / {KEY}_VREF
#             / {KEY}_PLO / {KEY}_PHI / {KEY}_VLO / {KEY}_VHI / {KEY}_ILO / {KEY}_IHI / {KEY}_MC
_JS_OPT = r"""
window.addEventListener('load', function () {
  var el = document.getElementById('@@ID@@');
  if (!el) return;
  new Chart(el, { type:'line',
    plugins:[ curTag('@@KEY@@TagP', @@KEY@@_PCUR, @@TAG@@),
              curTag('@@KEY@@TagV', @@KEY@@_VCUR, @@TAG_IV@@, 'y2') ],
    data:{ labels:C_LABELS, datasets:[
      { label:'@@PCRLABEL@@', data:@@KEY@@_PCR, borderColor:'#993C1D', backgroundColor:'#993C1D',
        borderWidth:1.8, pointRadius:0, tension:0.25, spanGaps:true, order:2 },
      { label:'@@VOLLABEL@@', data:@@KEY@@_VOL, borderColor:TH.blue, backgroundColor:TH.blue,
        borderWidth:1.6, pointRadius:0, tension:0.25, yAxisID:'y2', order:3, spanGaps:true },
      idxDs('@@IDXNAME@@', @@KEY@@_IDX),
      CUR_DS(@@KEY@@_PCUR), CUR_DS_IV(@@KEY@@_VCUR),
      refDs('PCR p20（偏低）', @@KEY@@_PREF[0], TH.refGreen),
      refDs('PCR p50（中位）', @@KEY@@_PREF[1], TH.refMid),
      refDs('PCR p80（偏高）', @@KEY@@_PREF[2], TH.refRed),
      Object.assign(refDs('隐波 p20（平稳）', @@KEY@@_VREF[0], 'rgba(18,134,74,0.42)'), {yAxisID:'y2'}),
      Object.assign(refDs('隐波 p50（中位）', @@KEY@@_VREF[1], 'rgba(107,122,141,0.34)'), {yAxisID:'y2'}),
      Object.assign(refDs('隐波 p80（恐慌）', @@KEY@@_VREF[2], 'rgba(217,43,43,0.42)'), {yAxisID:'y2'})
    ]},
    options:{ responsive:true, maintainAspectRatio:false, interaction:{mode:'index',intersect:false},
      plugins:legWith(@@TIPFN@@), scales:{ x:AXIS,
        y:{ position:'left', min:@@KEY@@_PLO, max:@@KEY@@_PHI, beginAtZero:false,
            ticks:{ color:TH.axis, font:{size:11}, maxTicksLimit:8 },
            grid:{ color:TH.grid },
            title:{ display:true, text:'PCR（认沽/认购，持仓口径）', color:TH.axis, font:{size:10} } },
        y2:volAxis('@@VOLTITLE@@', @@KEY@@_VLO, @@KEY@@_VHI),
        y1:idxAxis('@@IDXNAME@@', @@KEY@@_ILO, @@KEY@@_IHI) } } });
});
"""

_JS_ANN = r"""
window.addEventListener('load', function () {
  var el = document.getElementById('chart-ann');
  if (!el) return;
  new Chart(el, { type:'line',
    plugins:[ curTag('annTag', A_CUR, @@TAG@@) ],
    data:{ labels:C_LABELS, datasets:[
      { label:'IF（沪深300）年化贴水率', data:IF_V, borderColor:'#993C1D', backgroundColor:'#993C1D',
        borderWidth:1.8, pointRadius:0, tension:0.25, spanGaps:false, order:2 },
      HS_DS, CUR_DS(A_CUR),
      refDs('p20（偏深）', A_REF[0], TH.refRed),
      refDs('p50（中位）', A_REF[1], TH.refMid),
      refDs('p80（偏浅）', A_REF[2], TH.refGreen)
    ]},
    options:{ responsive:true, maintainAspectRatio:false, interaction:{mode:'index',intersect:false},
      plugins:LEG, scales:{ x:AXIS,
        y:{ position:'left', min:A_LO, max:A_HI, beginAtZero:false,
            ticks:{ color:TH.axis, font:{size:11}, maxTicksLimit:8,
                    callback:function(v){ return v+'%'; } },
            grid:{ color:TH.grid },
            title:{ display:true, text:'年化贴水率(%)', color:TH.axis, font:{size:10} } },
        y1:idxAxis('沪深300', H_LO, H_HI) } } });
});
"""


# ══════════════════════════════════════════════════════════════════════
# 数据加载与派生
# ══════════════════════════════════════════════════════════════════════
def load_data() -> dict:
    if not DATA.exists():
        sys.exit(f"❌ 缺少 {DATA}\n   请先取数：python get-data/fetch_basis.py")
    try:
        d = json.load(open(DATA))
    except json.JSONDecodeError as e:
        sys.exit(f"❌ {DATA} 不是合法 JSON（{e}）\n   请重跑：python get-data/fetch_basis.py")
    if not d.get("daily"):
        sys.exit(f"❌ {DATA} 的 daily 为空\n   请先取数：python get-data/fetch_basis.py")
    return d


def ann_valid(daily: list, var: str) -> list:
    """年化贴水率序列 —— **交割周样本置 None**（剩余 < MIN_DAYS 时年化会被放大成噪声）"""
    out = []
    for x in daily:
        v = x["varieties"].get(var)
        if not v or v.get("ann_pct") is None or (v.get("days_left") or 0) < MIN_DAYS:
            out.append(None)
        else:
            out.append(v["ann_pct"])
    return out


def hs300_series(daily: list) -> list:
    """沪深300 收盘 = IF 的现货标的（同源、同一字段，无需另取数）"""
    return [x["varieties"].get("IF", {}).get("spot") for x in daily]


def pcr_series(daily: list, ov: str) -> list:
    return [x["pcr"].get(ov, {}).get("pcr_oi") for x in daily]


def iv_series(daily: list, var: str, key: str) -> list:
    """某品种的 IV 指标序列（单位 %）。缺失 → None（**不插值**：宁缺勿假）

    key ∈ {atm_iv, put25_iv, call25_iv, rr, put_skew}；`rr` = 认沽25Δ − 认购25Δ（skew）。
    数据由 `get-data/fetch_basis.py` 反解后写入 `daily[i]["iv"][var]`。
    """
    return [((x.get("iv") or {}).get(var) or {}).get(key) for x in daily]


def etf_opt_series(daily: list, key: str, field: str) -> list:
    """创业板 / 科创50 的 **ETF 期权**情绪序列（缺失 → None，**不插值**）

    key ∈ {CYB, KCB}；field ∈ {pcr_oi（持仓 PCR）, qvix（隐波指数 %）, index_close（对照指数）}。
    数据由 `get-data/fetch_basis.py` 的 `etf_opt_stats()` / `qvix_series()` 写入
    `daily[i]["etf_opt"][key]`。
    """
    return [((x.get("etf_opt") or {}).get(key) or {}).get(field) for x in daily]


def matrix_series(pcr: list, vol: list, spots: list, rise: float) -> list:
    """逐日套用「股价 × PCR × 隐波」八格矩阵 → [[股价, PCR, 隐波, 解读, 判断], ...]

    ⚠️ 三个输入都用**日变化**（与前次实证检验同口径）：
      股价 = 对照标的日收益的符号（≥0 → 涨）；PCR = Δ 的符号；
      隐波 = Δ > `rise` 记为「升」，否则「降/平」（`rise` 按品种给，见 `QVIX_RISE`）。
    首日 / 任一分量为 None → 该日输出 None（tooltip 显示不适用）。

    ⚠️ 三张图给的是**各自的** PCR / 隐波 / 对照指数（沪深300 用 IO+25Δ隐波+沪深300 现货；
      创业板/科创50 用 ETF 期权 PCR + QVIX + 对应指数）—— 矩阵语义相同，输入各自独立。
    """
    out = []
    for i in range(len(pcr)):
        if i == 0:
            out.append(None)
            continue
        pr, pr0 = pcr[i], pcr[i - 1]
        vo, vo0 = vol[i], vol[i - 1]
        sp, sp0 = spots[i], spots[i - 1]
        if None in (pr, pr0, vo, vo0, sp, sp0):
            out.append(None)
            continue
        price = "涨" if sp >= sp0 else "跌"
        pcr_d = "走高" if pr > pr0 else "走低"
        vol_d = "升" if (vo - vo0) > rise else "降/平"
        desc, judge = MATRIX[(price, pcr_d, vol_d)]
        out.append([price, pcr_d, vol_d, desc, judge])
    return out


def quantile(vals: list, q: float):
    """序列的 q 分位**数值**（q 取 0~1，跳过 None）—— 与 `pct_rank` 同一口径（按 `<=` 计数），
    用于在图上画「分位参考线」，把分位从文字变成**看得见的位置**。"""
    s = sorted(v for v in vals if v is not None)
    if not s:
        return None
    return s[min(len(s) - 1, int(q * len(s)))]


def pcr_word(rank):
    """PCR 分位措辞（⚠️ 方向与年化贴水**相反**：PCR 越高 = 认沽持仓相对越多 = 保健/看跌需求越重）"""
    if rank is None:
        return "无分位"
    return ("历史最高档（看跌/保险需求最重）" if rank >= 80 else "偏高" if rank >= 60 else
            "中位" if rank > 40 else "偏低" if rank > 20 else "历史最低档（看跌需求最轻）")


def iv_word(rank):
    """认沽隐波的分位措辞 —— ⚠️ 方向与 PCR **同向**（隐波越高 = 保险越贵 = 避险需求越重），
    与年化贴水的「越低越拥挤」**相反**。别套用 `crowd_word()`。"""
    if rank is None:
        return "无分位"
    return ("历史最高档（避险情绪最重）" if rank >= 80 else "偏高（避险需求重）" if rank >= 60 else
            "中位" if rank > 40 else "偏低（情绪平稳）" if rank > 20 else "历史最低档（情绪最平静）")


def rank_badge(cur, rank, unit, word, qs: dict, digits=2, hint="", signed=None, color="#b87514"):
    """图表标题上方的一行徽章：**当前值 + 历史分位 + 分位参考线数值**。

    用**纯内联样式**（不新增 CSS class）—— basis 走 `page_kit.page()`，它的样式表是全模块共用的，
    不宜为本页单独加 class。这行是**图上看不见文字时的保底**（分位信息不依赖 canvas 绘制）。

    `signed`：是否给数值加正负号。
      · `None`（默认）= 自动：**有单位的用带符号**（年化贴水有正有负，符号是信息）、无单位的比值不加；
      · `False` = 强制不加 —— 用于**恒为正的水位型指标**（如认沽隐波 %），
        给它加 `+` 会读成「涨了 +16.99%」，是错误暗示。
    `color`：徽章主色（默认琥珀 `#b87514` —— 浅色主题下的强调色；隐波行传蓝 `#2563eb`）。
    """
    if cur is None:
        return ""
    u = unit or ""
    sg = bool(u) if signed is None else signed

    def fv(x):
        return (f"{x:+.{digits}f}" if sg else f"{x:.{digits}f}") + u

    cur_txt = fv(cur)
    ref = "　".join(f"{k} {fv(v)}" if v is not None else f"{k} --"
                    for k, v in qs.items())
    # 由主色推半透明底/描边（原先用硬编码字典，新增颜色就得改两处 → 改为直接解析 hex）
    h = color.lstrip("#")
    rgb = (",".join(str(int(h[i:i + 2], 16)) for i in (0, 2, 4))
           if len(h) == 6 else "184,117,20")
    return (
        '<div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;'
        'margin:1px 0 7px;line-height:1.5">'
        f'<span style="font-size:16px;font-weight:700;color:{color}">当前 {cur_txt}</span>'
        f'<span style="background:rgba({rgb},.13);border:1px solid rgba({rgb},.45);'
        f'border-radius:999px;padding:1px 10px;color:{color};font-weight:600">'
        f'历史 {rank}% 分位 · {word}</span>'
        f'<span style="color:#8b98a9">分位参考线（历史值）：{ref}</span>'
        + (f'<span style="color:#8b98a9">{hint}</span>' if hint else "")
        + "</div>")


# 窗口均值 / 分位统一由 page_kit 提供（wmean / pct_rank / roll_pctile），勿在本模块重复实现。
# 分位的**方向**由消费方自己解释：本模块年化为负 → **分位越低 = 贴水越深 = 对冲越拥挤**。


def wcount(vals: list, w: int, end: int = None) -> int:
    """窗口内**有效样本数**（跳过 None）—— 判断该档窗口是否够长（本模块特有）"""
    seg = vals if end is None else vals[:end]
    return sum(1 for v in seg[-w:] if v is not None)


def crowd_word(rank):
    """拥挤度措辞（分位越低 = 贴水越深 = 越拥挤）"""
    if rank is None:
        return "无分位"
    return ("历史最深档" if rank <= 20 else "偏深" if rank <= 40 else
            "中位" if rank < 60 else "偏浅" if rank < 80 else "历史最浅档")


# ══════════════════════════════════════════════════════════════════════
# 多周期解读
# ══════════════════════════════════════════════════════════════════════
def take_text(delta, rank, hs, period):
    """一句话解读：先看「贴水方向 × 指数方向」的组合，再给拥挤度水位"""
    if delta is None or hs is None:
        head = ("本档<b>没有可比的上一等长窗口</b>（序列长度尚不足两倍窗口），只给水位、不出方向"
                if delta is None else "指数对照数据不足，暂不出方向判断")
    elif delta < -FLAT and hs < 0:
        head = "贴水加深、指数同期下跌 —— 对冲需求随下跌上升（避险 / 中性加仓），" \
               "属<b>正常防御反应</b>，需与 index-futures 的持仓方向合看"
    elif delta < -FLAT:
        head = "指数在涨而贴水仍在加深 —— 更像<b>中性策略扩容</b>（买现货 + 空期货），" \
               "<b>不能直接读作方向性看空</b>"
    elif delta > FLAT and hs > 0:
        head = "指数涨、贴水收窄 —— 多头替代与对冲需求同步缓解，风险偏好回暖"
    elif delta > FLAT:
        head = "指数跌、贴水反而收窄 —— 对冲盘未跟随恐慌，可能有资金在用期货替代现货承接"
    else:
        head = "贴水基本持平 —— 对冲成本未见方向性变化"
    if rank is not None:
        head += f"。当前对冲成本处于历史 <b>{rank}%</b> 分位（<b>{crowd_word(rank)}</b>）"
    return head + "。"


def horizon_items(daily: list):
    """短 / 中 / 长 / 超长期四档解读（全部由数据算出）。

    每档取该档上限与**可用长度**的较小值；窗口内有效样本（剔交割周后）过少则如实标注。
    """
    iv = ann_valid(daily, MAIN_VAR)
    iif = ann_valid(daily, "IF")
    iim = ann_valid(daily, "IM")
    spot = hs300_series(daily)
    pcr = pcr_series(daily, "IO")
    n = len(daily)
    items = []
    for w, period, rng, hint in HORIZONS:
        use = min(w, n)
        need = max(3, use // 5)                       # 窗口内至少需要的有效样本数
        cnt = wcount(iv, use)
        if cnt < need:
            items.append(dict(period=period, range=rng, verdict="样本不足", cls="num-zero",
                              rank=None,
                              rows=[("需要", f"≥{need} 个有效样本", ""),
                                    ("已有", f"{cnt} 个（已剔交割周）", "")],
                              take=f"⏳ <b>样本不足</b>：本档需 ≥{need} 个有效样本，"
                                   f"当前仅 {cnt} 个。继续每日更新即可自动填充。"))
            continue

        cur = wmean(iv, use)
        # ⚠️ 「较上一窗口」必须要求**上一窗口也是完整的**（即 n − use ≥ use）。
        #    否则当 use ≈ n 时 `end = n − use` 会落到序列最前面、`wmean` 再从那里往前取 window 个
        #    （越界即收口）→ 实际只拿到残段的极少数点。实测：超长期 250 日窗口配 254 天数据时
        #    prev 退化成**序列最前面 1 个有效点的均值（−16.52%）**，报出「较上一窗口 +6.48 pct」——
        #    语义完全错误。故此处显式要求满窗。
        prev = wmean(iv, use, end=n - use) if (n - use) >= use else None
        delta = (cur - prev) if (cur is not None and prev is not None) else None

        # ⚠️ **分位需要足够多的「可用滚动窗口」**：roll_pctile 只看「可用窗口数 ≥ 3」，
        #    但当窗口长度 ≈ 全序列长度时（超长期 250 日 vs 254 日）只有 5 个窗口、且**相邻窗共享 249 天**
        #    → 本质是 1 个独立样本，算出的分位（实测曾出现「100% 历史最浅档」）是**假分位**、会严重误导。
        #    故在此加守卫：可用窗口数 < MIN_WINDOWS 时**不给分位**，卡片如实写「样本不足」。
        n_win = n - use + 1
        rank = roll_pctile(iv, use, cur) if n_win >= MIN_WINDOWS else None

        # 沪深300 同期涨跌（容错：窗口起点越界时退到序列起点）
        i0 = max(0, n - 1 - use)
        hs = ((spot[-1] / spot[i0] - 1) * 100) if spot[-1] and spot[i0] else None

        if delta is None:
            # ⚠️ 不要写成「贴水平稳」—— 那是**有对比且相等**的意思；这里其实是**没有可比的上一窗口**
            #    （超长期窗口 250 日、序列刚过 250 天时就是这种情形）→ 必须如实标为「无法比较」。
            verdict, cls = "无法比较", "num-zero"
        elif delta < -FLAT:
            verdict, cls = "贴水加深", "num-down"      # 更负 → 绿（按正负上色）
        elif delta > FLAT:
            verdict, cls = "贴水收窄", "num-up"
        else:
            verdict, cls = "贴水平稳", "num-zero"

        rows = [
            (f"{MAIN_VAR} 年化均值", f"{cur:+.2f}%" if cur is not None else "--", cls),
            ("IF / IM 年化均值",
             f"{wmean(iif, use):+.2f}% / {wmean(iim, use):+.2f}%"
             if wmean(iif, use) is not None else "--", ""),
            ("拥挤度分位",
             f"{rank}%（{crowd_word(rank)}）" if rank is not None
             else f"--（可用窗口仅 {n_win} 个 &lt; {MIN_WINDOWS}，不给分位）", ""),
            ("较上一窗口",
             f"{delta:+.2f} pct" if delta is not None else "--", cls),
            ("沪深300 同期",
             f"{hs:+.2f}%" if hs is not None else "--",
             "chg-up" if (hs or 0) > 0 else ("chg-down" if (hs or 0) < 0 else "num-zero")),
            ("PCR(IO) 均值", f"{wmean(pcr, use):.3f}" if wmean(pcr, use) is not None else "--", ""),
            ("区间", f"{daily[i0]['date']} ~ {daily[-1]['date']}（{use} 日）", ""),
        ]
        items.append(dict(period=period, range=rng, verdict=verdict, cls=cls, rank=rank, rows=rows,
                          take=f"{take_text(delta, rank, hs, period)}<br>"
                               f"💡 <b>本档用于</b>：{hint}"))
    return items


def summary_line(items):
    """综合判断：各可比档方向是否一致 / 长短是否背离

    ⚠️ 纳入判断的只有**真正有方向比较**的档（贴水加深 / 收窄 / 平稳）；
    「无法比较」（超长期在序列刚过 250 天时没有可比的上一窗口）与「样本不足」都不参与，
    文案里的周期数**动态取自实际参与档数**，不能写死「四个」。
    """
    ok = [x for x in items if x["verdict"] in ("贴水加深", "贴水收窄", "贴水平稳")]
    if len(ok) < 2:
        return "⏳ 可用窗口不足，暂不出综合判断 —— 持续每日更新后再看。"
    vs = [x["verdict"] for x in ok]
    n_ok, n_all = len(ok), len(items)
    tail = "" if n_ok == n_all else f"（另有 {n_all - n_ok} 档没有可比的上一窗口，未纳入判断）"
    if len(set(vs)) == 1:
        if vs[0] == "贴水平稳":
            return (f"可比的 {n_ok} 个周期对冲成本都<b>基本持平</b> —— "
                    f"当前既无拥挤加剧、也无明显缓解{tail}。")
        return (f"可比的 {n_ok} 个周期<b>完全同向</b>（{vs[0]}）：对冲成本的变化从短期贯穿到一年维度，"
                f"信号置信度最高"
                + ("，通常对应中性策略系统性扩容或系统性退潮。"
                   if vs[0] == "贴水加深" else "，通常对应对冲需求趋势性缓解。")
                + tail)
    if ok[0]["verdict"] != ok[-1]["verdict"]:
        return (f"<b>长短背离</b>：短期 {ok[0]['verdict']}、{ok[-1]['period']} {ok[-1]['verdict']}。"
                f"短期贴水变化受交割周期与事件驱动、噪声大；长窗口才反映拥挤度的真实水位 —— "
                f"<b>结论以长窗口定基调、用中期（20 日）确认方向</b>。"
                f"⚠️ 别用单周数据推翻季度结论。{tail}")
    return ("周期之间分化（" + "｜".join(f"{x['period']}{x['verdict']}" for x in ok)
            + "）：以中期（20 日）为主、长窗口定基调。" + tail)


# ══════════════════════════════════════════════════════════════════════
# 页面区块
# ══════════════════════════════════════════════════════════════════════
def block_rating(d):
    m = d.get("meta", {})
    rng = m.get("range") or ["", ""]
    return rate_strip(
        "📋 <b>数据评级</b>　" + rate_tags(RATE, RATE_DESC)
        + f"<br>· <b>数据源</b>：中金所每日行情 CSV（期货 + 期权）+ 腾讯日K（现货指数）；"
          f"<b>抓取 {m.get('built', '未知')}</b>｜区间 <b>{rng[0]} ~ {rng[1]}</b>"
          f"（{len(d['daily'])} 个交易日）"
        + f"<br>· <b>准确性边界</b>：到期日按「合约月第三个周五」推算（法定节假日顺延未处理，"
          f"误差 &lt;2 天）→ 年化有轻微偏差；<b>临近交割（剩余 &lt;{MIN_DAYS} 天）的年化率"
          f"被分母放大成噪声，本页已统一剔除</b>。")


def block_cards(daily):
    last = daily[-1]
    iv = {v: ann_valid(daily, v) for v in ORDER}
    items = []
    for v in ORDER:
        cur = last["varieties"].get(v)
        if not cur:
            continue
        ann = cur["ann_pct"]
        if ann is None or (cur.get("days_left") or 0) < MIN_DAYS:
            items.append((f"{v} · {cur['spot_name']} 年化", "--",
                          f"交割周不计（剩 {cur['days_left']} 天）｜基差 {cur['basis']:+.2f}"))
            continue
        pr = pct_rank(iv[v], ann)
        items.append((f"{v} · {cur['spot_name']} 年化", f"{ann:+.2f}%",
                      f"基差 {cur['basis']:+.2f}｜剩 {cur['days_left']} 天"
                      + (f"｜区间分位 {pr}%" if pr is not None else "")))
    return cards(items)


def block_horizon(items):
    out = section("🧭 多周期解读（短 / 中 / 长 / 超长期）")
    out += horizon_block(items)
    out += note(
        "🧭 <strong>怎么用这四档</strong>：同一份贴水数据，<strong>换窗口读出的结论可能完全不同</strong>——"
        "先分档、再下结论。<strong>短期（1–5 日）受交割周期与事件驱动、噪声最大</strong>，只作提示；"
        "<strong>中期（5–20 日）是对冲成本趋势确认的主力窗口</strong>；长期（20–60 日）看中性策略是否成趋势；"
        "超长期（60–250 日）定拥挤度的水位。<br>"
        f"📐 <strong>主指标 = {MAIN_VAR} 年化贴水</strong>（中证500）—— 量化中性对冲盘在中小盘上最厚、"
        "贴水最深，是「对冲成本」最常被引用的代理；同档另给 IF / IM 作对照（IC 与 IM 分化的方向，"
        "反映对冲需求在大小盘之间的迁移）。<br>"
        "⚠️ <strong>年化的交割周畸变（本页统一剔除）</strong>：年化 = 基差率 × 365 / 剩余天数，"
        "分母趋近 0 时被急剧放大 —— 实测剩 1 天时基差率仅 −0.39%，年化却算出 −143%。"
        f"那是<strong>与对冲成本无关的数学噪声</strong>，故所有统计与作图均只用"
        f"<strong>剩余 ≥ {MIN_DAYS} 天</strong>的样本（图上表现为交割周的小缺口）。<br>"
        "🌸 <strong>看长期 / 超长期档要注意分红季</strong>：6–7 月是沪深300 成分股的集中分红期，"
        "期货不含分红权 → 该时段贴水被系统性推深（本区间最深点即在 6 月与 7 月）。"
        "因此<strong>覆盖 6–7 月的窗口，其均值天然含季节性成分</strong>，"
        "横向比较不同窗口或不同年份时应把这个因素算进去。<br>"
        "📍 <strong>分位方向别读反</strong>：年化为负，<strong>分位越低 = 贴水越深 = 对冲越拥挤</strong>"
        "（20% 分位意味着比历史上 80% 的时间都更贵）。<br>"
        f"⚠️ <strong>本页综合判断</strong>：{summary_line(items)}")
    return out


def block_table(daily):
    last = daily[-1]
    heads = ["品种", "现货标的", "近月合约", "到期日", "剩余<br>天数", "现货", "期货",
             "基差", "基差率<br>(%)", "年化<br>(%)", "区间<br>分位", "持仓量", "持仓变化", "成交量"]
    trs = []
    for v in ORDER:
        cur = last["varieties"].get(v)
        if not cur:
            continue
        ok_ann = cur["ann_pct"] is not None and (cur.get("days_left") or 0) >= MIN_DAYS
        # ⚠️ **分位必须与年化同源**：年化被交割周剔除时（上格显示 `--`），**绝不能用那个噪声值去算分位**。
        #    实测（2026-10-12，剩 4 天）交割周年化被分母压到近 0（IF −1.23% / IM +10.57%），
        #    而历史正常年化都是负的（−5% ~ −40%）→ 近 0 被排到**历史高位**，
        #    算出 IF 88% / IH 57% / IC 94% / IM 99% 的「偏浅档」**假分位**，与拥挤度毫无关系。
        pr = pct_rank(ann_valid(daily, v), cur["ann_pct"]) if ok_ann else None
        trs.append([
            f"<b>{v}</b>", cur["spot_name"], cur["near"], cur["expiry"], cur["days_left"],
            plain(cur["spot"], "{:,.2f}"), plain(cur["fut_close"], "{:,.1f}"),
            num_cell(cur["basis"], "{:+,.2f}", bold=True),
            num_cell(cur["basis_pct"], "{:+.3f}"),
            (num_cell(cur["ann_pct"], "{:+.2f}", bold=True) if ok_ann
             else f'<td class="num-zero" title="剩余 {cur["days_left"]} 天 < {MIN_DAYS}'
                  f'天，年化会被分母放大成噪声，故不计">--</td>'),
            f'<span class="lv">{pr}%</span>' if pr is not None else "--",
            plain(cur["oi"], "{:,.0f}"),
            num_cell(cur["oi_chg"], "{:+,.0f}"),
            plain(cur["volume"], "{:,.0f}"),
        ])
    out = section(f"四品种基差与年化贴水（{last['date']}）")
    out += table(heads, trs, left_cols={1})
    out += note(
        "💡 <strong>基差 = 期货收盘 − 现货指数收盘</strong>（同一天、近月合约）；"
        "<strong>年化 = 基差率 × 365 / 剩余日历天数</strong>"
        "（到期日取合约月第三个周五，节假日顺延未处理，误差 &lt;2 天）。"
        "年化为<strong>负</strong>即贴水 —— 绝对值越大，对冲成本越高。<br>"
        "🔍 <strong>怎么读</strong>：贴水<strong>加深</strong> = 对冲/做空需求变强（也可能是中性策略扩容，"
        "属「卖出期货 + 买入现货」，<strong>不等同于方向性看空</strong>）；"
        "贴水<strong>收敛/转升水</strong> = 对冲需求缓解、多头替代意愿上升。"
        "「区间分位」是当日年化在本区间内的百分位，用于判断是否处于极端拥挤。"
        "<br>⚠️ <strong>交割周（剩余 &lt;5 天）基差率会自然收敛到 0 附近</strong> —— "
        "期货价向现货收敛是<strong>定价机制</strong>使然，"
        "<strong>不能读作「贴水收窄、对冲需求消失」</strong>。"
        "所以在这种情形下本表<strong>同时隐藏「年化」与它的「区间分位」</strong>"
        "（用噪声年化算出的分位会假性偏高，实测曾出现 IF 88% / IM 99% 的「偏浅档」假信号）。")
    return out


def _qvix_auto_note(meta):
    """QVIX 停更 → 自算 ATM 隐波接续的说明（无自算则返回空串，页面不留废话）

    ⚠️ 这段是**必须**的：曲线接得上不代表口径相同。不写清楚，
       读者会把「单月平值隐波 × 校准系数」当成官方 QVIX，进而在跨品种/跨期比较时出错。
    """
    qm = (meta or {}).get("qvix") or {}
    if not qm.get("src_last") or not qm.get("factors"):
        return ""
    d = qm.get("diag") or {}
    rows = []
    for k, nm in (("CYB", "创业板"), ("KCB", "科创50")):
        x = d.get(k) or {}
        if not x.get("applied"):
            continue
        # ⚠️ ratio 可能为 None（重叠不足、沿用上次系数时）→ 不能直接 :.3f（2026-12-24 崩过）
        if x.get("ratio") is None:
            rows.append(
                f"<strong>{nm}</strong> ×{x['applied']:.3f}"
                f"（本次重叠期不足，沿用上次系数）")
            continue
        rows.append(
            f"<strong>{nm}</strong> ×{x['applied']:.3f}"
            f"（近 {x.get('near', '—')} 日比值中位数 {x['ratio']:.3f}"
            + (f"，全期 {x['ratio_all']:.3f}" if x.get("ratio_all") else "")
            + f"，日变化 corr {x.get('corr')}）")
    return ("<br>🔧 <strong>QVIX 源站已停更，"
            f"{qm['src_last']} 之后的数据是<b>自算 ATM 隐波</b></strong>："
            "上游 <code>1.optbbs.com</code> 的日度 CSV 自 2026-11-19 起整行清空"
            "（更早还有 <code>#VALUE!</code> 坏值），交易所日统计只给成交量/持仓、<strong>不给结算价</strong>，"
            "官方也不开放历史接口 → <strong>只能自算</strong>。"
            "口径 = <strong>当月合约、平值单点</strong>（取 |K/S−1| 最小的行权价，call/put 各反解一次取平均），"
            "Black-Scholes（标的 = ETF 收盘价、r = 1.5%、q = 0、<strong>用收盘价而非结算价</strong>）。"
            "<strong>它与 QVIX（全期限、全行权价加权）不是同一指标</strong>"
            "（同日实测：科创50 QVIX 75.5 vs ATM 52.6，差 43%），"
            "故按<strong>接缝处近 6 日</strong>的「QVIX ÷ ATM」比值中位数缩放水平："
            + ("；".join(rows) if rows else "（本次未校准）")
            + "。<br>📌 <strong>为什么用近 6 日而不是全期</strong>：该比值本身在漂移"
            "（科创50 从 10 月的 ≈1.0 升到 11 月的 ≈1.4 —— QVIX 含尾部与远月，行情转急时比平值飙得快），"
            "用全期中位数会在接缝处造出一个假台阶。<strong>相关系数低于 0.2 时不缩放</strong>"
            "（说明连方向都对不上，硬缩只会制造「看起来连续」的假象）。"
            "<br>⚠️ <strong>怎么用</strong>：接续段看<strong>趋势与拐点</strong>是可靠的"
            "（11-27 科创50 大涨，自算隐波 69 → 104，方向与幅度都合理）；"
            "<strong>但不要拿它的绝对值去和 QVIX 历史水位比分位</strong> —— 校准只保证接缝处连续，"
            "不保证全段口径一致。")


def block_charts(daily, meta=None):
    """⑤⑥ 两张走势图 —— **每张只画沪深300 口径的单一品种**，并把「当前值所处的历史分位」标出来。

    年化贴水率 → **IF**（沪深300 期货，其现货标的即沪深300）；
    PCR → **IO**（沪深300 股指期权，`fut='IF'`）。
    图上除主折线外有两类水平线：
      · **当前值线**（琥珀色虚线）—— 最新读数落在哪；
      · **分位参考线**（p20 / p50 / p80，三条虚线）—— 把历史分布画成三条刻度，
        于是「当前值处在历史什么位置」是**看得见的**，不必只靠文字。
    ⚠️ 口径：图上分位 = **全历史日值**的分位（`pct_rank`）；页面「多周期解读」用的是
    **滚动窗口**分位（当前窗口均值在全部等长窗口中排第几）。两者不同，已在图中注明、勿混用。
    """
    labels = [x["date"][5:] for x in daily]
    spots = hs300_series(daily)
    ifs = ann_valid(daily, "IF")          # 沪深300 期货 = 年化贴水口径
    io = pcr_series(daily, "IO")          # 沪深300 股指期权 = PCR 口径
    ivp = iv_series(daily, IV_VAR, "put25_iv")   # 认沽 25Δ 隐波（%）—— 与 PCR 同标的、同图叠读

    def pack(vals, step, pad, floor0=False):
        """→ (当前值, 当前值所在下标, 历史分位, 三个分位参考值, 轴下界, 轴上界)

        ⚠️ 「当前值」= **最近一个非空值**。年化序列在交割周被置 None（年化是噪声），
        所以进入交割周时它可能**不是最新交易日**的值 —— 调用方务必用返回的**下标**
        在图上/徽章上注明实际日期，否则读者会以为那是最新读数。
        `floor0=True` → 轴下界 clamp 到 0：**隐波与 PCR 不可能为负**，
        不 clamp 时 `tight_bounds` 的留白会把下界推到 −10 这种无意义刻度（项目约定）。
        """
        s = [v for v in vals if v is not None]
        cur_i = next((i for i in range(len(vals) - 1, -1, -1) if vals[i] is not None), None)
        cur = vals[cur_i] if cur_i is not None else None
        qs = {"p20": quantile(s, .20), "p50": quantile(s, .50), "p80": quantile(s, .80)}
        lo, hi = tight_bounds(s, step=step, pad=pad)
        if floor0:
            lo = max(0, lo)
        return cur, cur_i, pct_rank(vals, cur), qs, lo, hi

    a_cur, a_i, a_rank, a_q, a_lo, a_hi = pack(ifs, 5, 0.06)
    h_lo, h_hi = tight_bounds(spots, step=20)

    # 年化「当前值」是否落在最新交易日？（交割周年化被剔除 → 会回退到更早的有效交易日）
    last = daily[-1]
    a_lag = "" if (a_i is None or a_i == len(daily) - 1) else (
        f'　⚠️ 最新交易日 {last["date"]} 的合约仅剩 {last["varieties"]["IF"]["days_left"]} 天'
        f'（交割周年化属纯噪声、已剔除）→ <b>「当前值」取自 {daily[a_i]["date"]}</b>，'
        f'下方「当前值线」也画在该日读数处')

    out = section("年化贴水率走势（沪深300 / IF，%，越负 = 对冲越拥挤）")
    out += ('<div class="chart-grid">' + chart_block(
        "chart-ann",
        rank_badge(a_cur, a_rank, "%", crowd_word(a_rank), a_q, 2,
                   "分位越低 = 贴水越深 = 越拥挤")
        + f'<span style="display:block;margin-top:3px">'
          f'<b>IF（沪深300）年化贴水率</b>（左轴 {a_lo}% ~ {a_hi}%）'
          f'｜沪深300 指数（右轴 {h_lo:,} ~ {h_hi:,}）'
          f'　⚠️ 两轴按区间缩放、<b>非从 0 起</b>；纵轴被 6–7 月分红季极值拉伸；'
          f'交割周（剩余 &lt;5 天）年化已剔除，图中缺口即交割周'
          f'{a_lag}</span>',
        340, "IF（沪深300）年化贴水率与沪深300 指数走势对比图") + "</div>")
    out += note(
        "🎯 <strong>怎么读这张图</strong>：① <strong>主折线</strong> = IF（沪深300）年化贴水率，"
        "越负 = 对冲成本越高 = 越拥挤；"
        "② <strong>琥珀色虚线</strong> = 当前值，一眼看到最新读数落在哪；"
        "③ <strong>三条彩色虚线</strong> = 历史的 <strong>p20 / p50 / p80</strong> 分位值，"
        "于是「当前值在历史分布里的位置」是<strong>看得见</strong>的 —— "
        "当前值贴近 <span style='color:#d92b2b'>p20</span> 线即处于历史<strong>偏深（拥挤）</strong>一侧、"
        "贴近 <span style='color:#12864a'>p80</span> 线则<strong>偏浅（缓和）</strong>一侧。"
        "<br>⚠️ <strong>两处「分位」口径不同，别混用</strong>：本图的分位是<strong>全历史日值</strong>的分位"
        "（当日读数在全部交易日中排第几）；页面上方「多周期解读」用的是<strong>滚动窗口</strong>分位"
        "（当前窗口均值在历史上所有等长窗口中排第几）。"
        "<br>📈 <strong>叠沪深300 的用法</strong>：把贴水放进价格环境里读——"
        "<strong>指数在跌而贴水加深</strong> = 对冲需求随下跌上升（防御性）；"
        "<strong>指数在涨而贴水仍加深</strong> = 更像中性策略扩容，不等于看空；"
        "<strong>指数跌而贴水收窄</strong> = 对冲盘未跟随恐慌，或有资金用期货替代现货承接。"
        "<br>🌸 <strong>6–7 月的深贴水含「分红季」季节性，别全读成拥挤</strong>："
        "沪深300 成分股分红集中在 6–7 月，而<strong>股指期货价格不含分红权</strong> → "
        "这段时间贴水会被<strong>系统性推深</strong>。实测本区间最深点正是 "
        "<strong>IF 2026-06-09 −44.25%</strong>（基差率 −1.2% 左右，"
        "而平日仅约 −0.24%），与沪深300 分红「集中在这两个月、年化 2–3%」的量级相符 → "
        "这部分<strong>属分红季节性，不是对冲拥挤度上升</strong>。"
        "（这也解释了纵轴为何被拉到 −50% 以下：留白要容纳分红季极值；"
        "分红季那段的 p20 参考线会被拉到很低，属正常。）"
        "如需精确归因，需结合成分股分红日历进一步拆分。<br>"
        "🔍 <strong>灰色缺口</strong>：每年 12 次交割、每次约 4 个交易日的年化不计入（见下方口径说明）。")

    # ══════ 三张期权情绪图：沪深300（IO 股指期权）· 创业板 · 科创50（ETF 期权）══════
    # 三者**结构完全相同**（PCR 左轴① + 隐波左轴② + 对照指数右轴），故走同一个 `_JS_OPT` 模板，
    # 差异只在数据源、阈值与口径标注。增删品种只改下面这个 `opt_cfgs` 列表。
    # ⚠️ 创业板 / 科创50 **只有 ETF 期权**（中金所没有它们的股指期权）→ 与 IO 可比性有限，
    #    页面须明确标注（详见图下 note）。
    etf = {k: {f: etf_opt_series(daily, k, f) for f in ("pcr_oi", "qvix", "index_close")}
           for k in ("CYB", "KCB")}
    if_spots = [x["varieties"].get("IF", {}).get("spot") for x in daily]   # 沪深300 现货

    opt_cfgs = [
        dict(key="IO", cid="chart-pcr", name="沪深300", no="①", src="中金所 IO 股指期权",
             pcr=io, vol=ivp, idx=spots, idx_name="沪深300", rise=IV_RISE, mspot=if_spots,
             pcr_label="IO（沪深300）PCR", vol_label="认沽隐波 25Δ（IO，%）",
             vol_row="认沽 25Δ 隐波", vol_title="认沽隐波 25Δ(%)", vol_step=1),
        dict(key="CYB", cid="chart-cyb", name="创业板", no="②", src="深交所 159915 创业板ETF期权",
             pcr=etf["CYB"]["pcr_oi"], vol=etf["CYB"]["qvix"], idx=etf["CYB"]["index_close"],
             idx_name="创业板指", rise=QVIX_RISE["CYB"], mspot=etf["CYB"]["index_close"],
             pcr_label="创业板ETF期权 PCR", vol_label="QVIX（创业板，%）",
             vol_row="QVIX 隐波指数", vol_title="QVIX(%)", vol_step=2),
        dict(key="KCB", cid="chart-kcb", name="科创50", no="③", src="上交所 588000 科创50ETF期权",
             pcr=etf["KCB"]["pcr_oi"], vol=etf["KCB"]["qvix"], idx=etf["KCB"]["index_close"],
             idx_name="科创50", rise=QVIX_RISE["KCB"], mspot=etf["KCB"]["index_close"],
             pcr_label="科创50ETF期权 PCR", vol_label="QVIX（科创50，%）",
             vol_row="QVIX 隐波指数", vol_title="QVIX(%)", vol_step=2),
    ]

    for c in opt_cfgs:                       # 打包：轴范围、当前值、分位、矩阵单元格
        pc, vc = (pack(c["pcr"], 0.05, 0.10, floor0=True),
                  pack(c["vol"], c["vol_step"], 0.08, floor0=True))
        iv_lo, iv_hi = tight_bounds([v for v in c["idx"] if v is not None], step=10)
        c.update(p_cur=pc[0], p_i=pc[1], p_rank=pc[2], p_q=pc[3], p_lo=pc[4], p_hi=pc[5],
                 v_cur=vc[0], v_i=vc[1], v_rank=vc[2], v_q=vc[3], v_lo=vc[4], v_hi=vc[5],
                 i_lo=iv_lo, i_hi=iv_hi,
                 m_cells=matrix_series(c["pcr"], c["vol"], c["mspot"], c["rise"]))

    # ⚠️ **「当前值」可能不是最新交易日** —— 三张图的**数据源发布节奏不同**，必须逐条标注日期：
    #    · IO（中金所结算价反解）＝ **T+0**，当天就有；
    #    · ETF 期权 PCR（交易所日统计）＝ 当日**盘后较晚**发布；
    #    · QVIX ＝ **T+1**（实测：10-15 16:31 时最新仅到 10-14）。
    #    若不标日期，三张图并排写着「当前」，读者会以为都是同一天 —— 这是**会读错的**。
    def _lag(cur_i, label):
        if cur_i is None or cur_i >= len(daily) - 1:
            return ""
        # ⚠️ 自算段的 QVIX 缺日**不能写成「该源尚未披露」**（2026-12-17 改）：11-18 之后 QVIX 已是
        #    我方按期权日K 自算的，缺日的原因可能是「期权日K 当天取不到」（push2his 断连）而不是源没发。
        #    2026-12-17 实测：官网/源本来就停更，卡片却写「该源尚未披露」→ 把「我们取数失败」说成了「源没发」。
        #    📌 措辞必须区分「源未发布」与「我方未取到」—— 两者结论不同（前者等，后者重跑）。
        miss = [x["date"] for x in daily[cur_i + 1:]]
        _span = f"{miss[0]}~{miss[-1]}" if len(miss) > 1 else miss[0]
        if label == "QVIX 隐波指数" and (((meta or {}).get("qvix") or {}).get("src_last")):
            why = f"自算缺 {len(miss)} 日（{_span}：期权日K 未发布或取数失败）"
        else:
            why = f"{daily[-1]['date']} 该源尚未披露"
        return (f'　<span style="color:#b87514">⚠️ {label}：{why}'
                f' → 当前值取自 <b>{daily[cur_i]["date"]}</b></span>')

    # 自算段标记：QVIX 源站停更后，缺失日改用自算 ATM 隐波（已校准）。
    # ⚠️ **必须逐图标注**，否则读者会把整条蓝线都当成官方 QVIX。
    qm = (meta or {}).get("qvix") or {}
    qvix_src_last = qm.get("src_last")
    qvix_fac = qm.get("factors") or {}

    def _auto_tag(key):
        if not qvix_src_last or not qvix_fac.get(key):
            return ""
        return (f'　<span style="color:#0f766e">🔧 <b>{qvix_src_last} 之后为自算 ATM 隐波</b>'
                f'（已按近 6 日比值 ×{qvix_fac[key]:.3f} 校准到 QVIX 水平，见下方口径）</span>')

    out += section("期权情绪走势（三品种：沪深300 股指期权 · 创业板 / 科创50 ETF 期权）")
    _cards = []
    for c in opt_cfgs:
        badge = rank_badge(c["p_cur"], c["p_rank"], "", pcr_word(c["p_rank"]), c["p_q"], 3,
                           "分位越高 = 认沽持仓相对越多 = 看跌/保险需求越重")
        if c["v_cur"] is not None:
            badge += rank_badge(c["v_cur"], c["v_rank"], "%", iv_word(c["v_rank"]), c["v_q"], 2,
                                "分位越高 = 保险越贵 = 避险需求越重（与 PCR 同向，不是反向）",
                                signed=False, color="#2563eb")
        _cards.append(chart_block(
            c["cid"],
            badge + f'<span style="display:block;margin-top:3px">'
            f'<b>{c["no"]} {c["name"]}</b>（{c["src"]}）　PCR（左轴 {c["p_lo"]} ~ {c["p_hi"]}）'
            f'　｜　{c["vol_row"]}（左轴② {c["v_lo"]}% ~ {c["v_hi"]}%，'
            f'<span style="color:#2563eb">蓝线</span>）'
            f'　｜　{c["idx_name"]}（右轴 {c["i_lo"]:,} ~ {c["i_hi"]:,}）'
            f'　⚠️ 三轴均按区间缩放、<b>非从 0 起</b>；<b>鼠标悬停</b>看当日三变量 + 矩阵解读'
            + _lag(c["p_i"], "PCR") + _lag(c["v_i"], c["vol_row"])
            + _auto_tag(c["key"])
            + '</span>',
            380, f'{c["name"]} 期权 PCR、隐波与{c["idx_name"]}三轴走势对比图'))
    # ⚠️ 用 `chart-grid stack`（单列堆叠）：三个品种**宽屏也各占一行** —— 三张图各有三根轴
    #    + 六条参考线，并排时横向空间不够、刻度与标注会挤在一起。
    out += '<div class="chart-grid stack">' + "".join(_cards) + "</div>"
    out += note(
        "🎯 <strong>三张图怎么读</strong>（结构完全一致）：① <strong>深红折线</strong> = 该品种的 "
        "<strong>PCR 持仓量比</strong>（认沽持仓 ÷ 认购持仓，<strong>仓位</strong>维度）；"
        "② <strong>蓝色折线</strong> = <strong>隐波</strong>（<strong>价格</strong>维度 —— 愿意为保险付多少钱）；"
        "③ 灰色虚线 = 对照指数；④ 琥珀/蓝色虚线 = 两者当前值；⑤ 六条淡色参考线 = 各自历史的 p20 / p50 / p80。"
        "<br>💡 <strong>为什么两个指标要放一起</strong>：PCR 是<strong>数量</strong>指标，"
        "可被结构性产品发行、做市商库存、合约移仓机械地改变；<strong>隐波才是真金白银的投票</strong>。"
        "两者同时抬高，比单看 PCR 更能说明避险需求真实升温。"
        "<br>🖱️ <strong>悬停鼠标 → tooltip 会按「股价 × PCR × 隐波」八格矩阵给出「机制解读 + 判断」</strong>"
        "（三者均取<strong>日变化</strong>；隐波「升」的门槛按各品种日波动 σ 的同一比例设定）。"
        "<br>⚠️ <strong>那套矩阵的判断请只当「机制假说」看，不要当信号用</strong>："
        "本模块用 <strong>253 个交易日</strong>实测过它 —— 「看多」组与「看空」组的胜率在 "
        "<strong>1 / 3 / 5 / 20 个交易日四个尺度上都没有指向预测方向</strong>"
        "（1 日 41% vs 57%、3 日 46% vs 52%、5 日 51% vs 49%、20 日 43% vs 46%）；"
        "短尺度上真正起作用的是「当日涨跌的次日反转」；单看「隐波升降」本身毫无区分度。"
        "唯一站得住的是<strong>「股价涨 + 隐波升 → 谨慎」</strong>这一条"
        "（四个尺度胜率 34%/34%/26%/32%，基准 51%/49%/50%/45%）。"
        "完整实测见 <code>basis/README.md</code> 的「已知误差与边界」第 7~9 条。"
        "<br>🔬 <strong>隐波口径 —— 三张图并不相同，务必注意</strong>："
        "<strong>① 沪深300</strong> 用的是 <strong>认沽 25Δ 隐含波动率</strong>：中金所 CSV 不提供 IV，"
        "只给「今结算」与<strong>官方 Delta</strong>，本模块用 <strong>Black-76</strong>"
        "（标的取<strong>同到期月期货结算价</strong>）从结算价反解，并以官方 Delta 交叉校验"
        "（实测反算 Delta 与官方值<strong>平均绝对误差 0.0015</strong> → 口径一致）；"
        "取腿 = 到期月取 <strong>DTE 最接近 30 天</strong>、按官方 Delta 选 <strong>|Δ|≈0.25</strong> 的认沽腿。"
        "<br><strong>②③ 创业板 / 科创50</strong> 用的是 <strong>QVIX 期权波动率指数</strong> —— "
        "官方编制的<strong>全行权价、全期限权综合隐波</strong>，"
        "<strong>它不分认沽/认购，也不是 25Δ</strong>，只是同样反映「保险贵不贵」。"
        "之所以不用 25Δ：这两个品种<strong>只有 ETF 期权</strong>（无官方 Delta 字段，无法像 IO 那样校准），"
        "而 QVIX 是官方编制、质量可靠且可取全历史。"
        + _qvix_auto_note(meta) +
        "<br>⚠️ <strong>ETF 期权 ≠ 股指期权（可比性有限）</strong>：创业板 / 科创50 在中金所"
        "<strong>没有</strong>股指期权，只能用沪深交易所的 <strong>ETF 期权</strong>作情绪代理。"
        "三点差异：① 标的 = <strong>ETF 份额</strong>（含跟踪误差、折溢价、分红）而非指数本身；"
        "② 交割 = <strong>实物交割</strong>（IO 为现金交割）；③ 参与者结构不同（ETF 期权散户占比更高）。"
        "→ <strong>三张图各自纵向看趋势可比，横向比绝对值不可比</strong>。"
        "<br>⏱️ <strong>三张图的数据源发布节奏不同，「当前」不一定同一天</strong>（图上已逐条标注实际日期）："
        "<strong>① 沪深300 的隐波与 PCR 是 T+0</strong>（中金所当日结算价反解 / 当日持仓）；"
        "<strong>② ETF 期权 PCR</strong>（交易所每日统计）当日<strong>盘后较晚</strong>发布；"
        + ("<strong>③ 隐波 = 自算 ATM</strong>（标的价与期权收盘价当日即有，不再依赖停更的 QVIX）。"
           if qvix_src_last else
           "<strong>③ QVIX 是 T+1</strong>（实测：交易当日 16:31 时最新仍只到前一交易日）。")
        + "→ 所以当天跑完更新后，② 的「当前值」可能回退到<strong>前一交易日</strong>，"
        "图上与徽章都会写明「取自 M-D」—— <strong>看到那个日期就说明这是上一交易日的读数</strong>，别误当最新。"
        "<br>💡 <strong>PCR 口径</strong> = 未平仓认沽 ÷ 未平仓认购（三张图统一按<strong>持仓</strong>口径，"
        "自算避免两市接口列口径不一；中金所侧原为 IO 的 <code>put_oi/call_oi</code>）。"
        "<br>📌 <strong>标的与基差的对应关系</strong>：本模块上图的基差画的是 <strong>IF（沪深300 期货）</strong>，"
        "与 ① 的 IO 同标的；② ③ 的期权与上图的基差<strong>并非同一标的</strong>，"
        "两者刻意分列、不混读（<strong>IC 中证500 在中金所没有对应股指期权</strong>）。")

    # 第 1 个 <script>：只放数据与公共函数（**不 new Chart** —— 见 _JS_COMMON 上方约定）
    # ⚠️ chart_theme_js() 必须**最先**：它定义的 window.TH 是全部 canvas 颜色的来源
    out += "<script>\n"
    out += chart_theme_js() + "\n"
    out += js_var("C_LABELS", labels) + "\n"
    out += js_var("IF_V", ifs) + "\n"
    out += js_var("HS300", spots) + "\n"
    out += js_var("A_CUR", a_cur) + "\n"
    out += js_var("A_REF", [a_q["p20"], a_q["p50"], a_q["p80"]]) + "\n"
    for c in opt_cfgs:                       # 三张期权图的数据（变量前缀 = 品种 key）
        k = c["key"]
        out += js_var(f"{k}_PCR", c["pcr"]) + "\n"
        out += js_var(f"{k}_VOL", c["vol"]) + "\n"
        out += js_var(f"{k}_IDX", c["idx"]) + "\n"
        out += js_var(f"{k}_PCUR", c["p_cur"]) + "\n"
        out += js_var(f"{k}_VCUR", c["v_cur"]) + "\n"
        out += js_var(f"{k}_PREF", [c["p_q"]["p20"], c["p_q"]["p50"], c["p_q"]["p80"]]) + "\n"
        out += js_var(f"{k}_VREF", [c["v_q"]["p20"], c["v_q"]["p50"], c["v_q"]["p80"]]) + "\n"
        out += js_var(f"{k}_MC", c["m_cells"]) + "\n"
        out += (f"var {k}_PLO = {c['p_lo']}, {k}_PHI = {c['p_hi']}, "
                f"{k}_VLO = {c['v_lo']}, {k}_VHI = {c['v_hi']}, "
                f"{k}_ILO = {c['i_lo']}, {k}_IHI = {c['i_hi']};\n")
    out += f"var A_LO = {a_lo}, A_HI = {a_hi}, H_LO = {h_lo}, H_HI = {h_hi};\n"
    out += _JS_COMMON
    out += "</script>\n"

    # 其余 <script>：**各 new 一个图**（同一 <script> 内连 new 两次第二个会静默失败，见上方约定）
    # ⚠️ 年化的当前值可能**不是最新交易日**（交割周被剔除）→ 把日期写进图上标注，避免误读
    a_at = "" if (a_i is None or a_i == len(daily) - 1) else f"取自 {daily[a_i]['date'][5:]}"
    tag_a = json.dumps("当前 " + (f"{a_cur:+.2f}%" if a_cur is not None else "--")
                       + (f"　{a_at}" if a_at else "")
                       + (f"　历史 {a_rank}% 分位" if a_rank is not None else ""),
                       ensure_ascii=False)
    out += "<script>" + _JS_ANN.replace("@@TAG@@", tag_a) + "</script>\n"

    for c in opt_cfgs:
        k = c["key"]
        # 同 _lag()：当前值不是最新交易日时，把实际日期写进 canvas 标注（避免三张图混淆）
        p_at = ("" if (c["p_i"] is None or c["p_i"] >= len(daily) - 1)
                else f"　取自 {daily[c['p_i']]['date'][5:]}")
        v_at = ("" if (c["v_i"] is None or c["v_i"] >= len(daily) - 1)
                else f"　取自 {daily[c['v_i']]['date'][5:]}")
        tag_p = json.dumps("当前 " + (f"{c['p_cur']:.3f}" if c["p_cur"] is not None else "--")
                           + p_at
                           + (f"　历史 {c['p_rank']}% 分位" if c["p_rank"] is not None else ""),
                           ensure_ascii=False)
        tag_v = json.dumps(f"{c['vol_row']} 当前 "
                           + (f"{c['v_cur']:.2f}%" if c["v_cur"] is not None else "--")
                           + v_at
                           + (f"　历史 {c['v_rank']}% 分位" if c["v_rank"] is not None else ""),
                           ensure_ascii=False)
        js = (_JS_OPT
              .replace("@@ID@@", c["cid"])
              .replace("@@KEY@@", k)
              .replace("@@PCRLABEL@@", c["pcr_label"])
              .replace("@@VOLLABEL@@", c["vol_label"])
              .replace("@@VOLTITLE@@", c["vol_title"])
              .replace("@@IDXNAME@@", c["idx_name"])
              .replace("@@TIPFN@@", f"makeTipMatrix({k}_MC)")
              .replace("@@TAG_IV@@", tag_v)
              .replace("@@TAG@@", tag_p))
        out += "<script>" + js + "</script>\n"
    return out


def block_notes(d, daily):
    m = d.get("meta", {})
    rng = m.get("range") or ["", ""]
    n_skip = sum(1 for x in daily
                 if x["varieties"].get("IC", {}).get("ann_pct") is not None
                 and (x["varieties"]["IC"].get("days_left") or 0) < MIN_DAYS)
    return note(
        f"⚠️ <strong>年化贴水率的交割周畸变（本页最重要的口径）</strong>："
        f"年化 = 基差率 × 365 / 剩余日历天数。临近交割时基差本身收敛到 0 附近，"
        f"但「小基差 ÷ 极小天数」会把年化放大到数十甚至上百 %——"
        f"实测 <strong>剩 1 天时基差率仅 −0.39%，年化却算出 −143%</strong>，"
        f"那是<strong>与对冲成本无关的数学噪声</strong>。故本页所有年化统计与作图"
        f"<strong>统一剔除剩余 &lt;{MIN_DAYS} 天的样本</strong>"
        f"（本区间共剔除 {n_skip} 个交易日，图上表现为交割周的小缺口）。"
        f"读单日年化时请先看「剩余天数」。<br>"
        "🌸 <strong>另一处季节性：分红</strong>——沪深300 成分股分红集中在 6–7 月，"
        "而期货价格<strong>不含分红权</strong>，故这两个月的贴水被<strong>系统性推深</strong>"
        "（本区间最深点 IF 2026-06-09 −44.25% / IH 2026-07-09 −47.20%，基差率约 −1.2%，"
        "平日仅 −0.24%）。这部分<strong>不是对冲拥挤度上升</strong>，"
        "横向比较窗口时需留意是否覆盖分红季。<br>"
        "📉 <strong>贴水不是越深越空</strong>：贴水变化同时混着三类需求 ——"
        "① 中性策略对冲（买现货 + 空期货，<strong>不方向性看空</strong>）；"
        "② 真正的方向性做空；③ 多头替代（用期货替代现货建仓，会<strong>推升</strong>基差）。"
        "要区分它们，必须与 index-futures 的<strong>分会员持仓方向</strong>合看。<br>"
        "🧮 <strong>分位是自建口径</strong>：把「历史全部等长滚动窗口的年化均值」排序，"
        "看当前值排第几百分位；<strong>年化为负，分位越低 = 贴水越深 = 越拥挤</strong>"
        "（20% 分位意味着比历史上 80% 的时间都更贵）。窗口长到与全序列同量级时样本不足 → 显示 <code>--</code>。<br>"
        "📐 <strong>沪深300 的来源</strong>：直接复用 <code>varieties.IF.spot</code>（IF 的现货标的即沪深300），"
        "与基差同源、同一天、同一字段，不额外取数。<br>"
        f"🔗 <strong>单独更新本模块</strong>（对话命令词「更新基差」）："
        f"<code>python get-data/fetch_basis.py</code> → <code>python basis/gen_html.py</code>"
        f"（区间 {rng[0]} ~ {rng[1]}，共 {len(daily)} 个交易日）<br>"
        "🔗 <strong>与 index-futures 的关系</strong>：本页反映<strong>对冲成本 / 拥挤度</strong>（价格维度），"
        "index-futures 反映<strong>持仓方向</strong>（持仓维度）。两者同源于中金所，"
        "合看才能区分「方向性看空」与「中性策略扩容（买现货 + 空期货）」。")


# ══════════════════════════════════════════════════════════════════════
# 装配
# ══════════════════════════════════════════════════════════════════════
def main():
    d = load_data()
    daily = d["daily"]
    last = daily[-1]
    items = horizon_items(daily)

    body = (block_horizon(items)
            + block_table(daily)
            + block_charts(daily, d.get("meta", {}))
            + block_notes(d, daily))

    html = page(
        "📐 股指期货基差 · 期权 PCR（对冲盘 / 量化拥挤度）",
        f"四品种年化贴水率与股指期权 PCR · <b>截至 {last['date']}</b> · "
        f"数据源：中金所每日行情（期货 + 期权）+ 腾讯指数 · "
        f"回溯 {len(daily)} 个交易日 · 年化已剔交割周",
        block_rating(d) + block_cards(daily) + body, chart_js=True,
        badge=rate_tags(RATE, RATE_DESC))
    save(OUT, html)

    print(f"✅ 生成 {OUT}｜{len(daily)} 个交易日（{daily[0]['date']} ~ {last['date']}）"
          f"｜多周期解读 {len(items)} 档")
    for x in items:
        print(f"   · {x['period']}（{x['range']}）{x['verdict']}："
              + "｜".join(f"{k}={v}" for k, v, _ in x["rows"][:3]))


if __name__ == "__main__":
    main()
