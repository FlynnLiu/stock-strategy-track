#!/usr/bin/env python3
"""
页面生成公用底座 —— 各模块的 gen_html.py 共用，保证视觉语言一致。

项目约定：每个模块目录结构相同（README.md + gen_html.py + index.html + 数据 json），
页面样式统一由本文件提供，模块内只写「数据 → 表格/卡片/图表」的业务逻辑。

配色约定（A 股习惯，2026-09-29 用户确认）：
- 数值 Δ：**正 = 红、负 = 绿**（`num_cls`）
- 指数涨跌：涨红跌绿（`.chg-up` / `.chg-down`）

组件清单（模块 gen_html.py 可直接 import）：
- `page` / `section` / `note` / `save`        —— 页面骨架
- `card` / `cards`                            —— 指标卡片
- `table` / `num_cell` / `pct_cell` / `plain` —— 表格与单元格
- `chart_block` / `js_var` / `tight_bounds`   —— 图表块与坐标轴
- `rate_tag` / `rate_tags` / `rate_strip`     —— 数据评级（页头）
- `horizon_block`                             —— 多周期解读卡片组
"""
import json
import math

# ══════════════════════════════════════════════════════════════════════
# 数值 / 颜色
# ══════════════════════════════════════════════════════════════════════
def num_cls(v, zero=""):
    """按正负取色类：正=红、负=绿"""
    if v is None:
        return zero or "num-zero"
    return "num-up" if v > 0 else ("num-down" if v < 0 else (zero or "num-zero"))


def num_cell(v, fmt="{:+,.0f}", cls="", bold=False):
    """带正负号的数值单元格（正红负绿）"""
    if v is None:
        return '<td class="num-zero%s">--</td>' % ((" " + cls) if cls else "")
    style = ' style="font-weight:600"' if bold else ""
    classes = (num_cls(v) + " " + cls).strip()
    return '<td class="%s"%s>%s</td>' % (classes, style, fmt.format(v))


def pct_cell(v, digits=2):
    """涨跌幅单元格（涨红跌绿，与 Δ 同规则）"""
    if v is None:
        return '<td class="num-zero">--</td>'
    return f'<td class="{num_cls(v)}">{v:+.{digits}f}%</td>'


def plain(v, fmt=None):
    return "--" if v is None else (fmt.format(v) if fmt else str(v))


# ══════════════════════════════════════════════════════════════════════
# 页面骨架
# ══════════════════════════════════════════════════════════════════════
CSS = """
  :root {
    /* ── 背景 / 容器（浅色主题，2026-10-15 由深色切换）── */
    --bg: #f6f8fb;            /* 页面底：极浅冷灰，比纯白柔和、不刺眼 */
    --card-bg: #ffffff;       /* 卡片 / 表格底 */
    --card-border: #e3e8ef;   /* 容器边框 */
    --thead-bg: #f1f5f9;      /* 表头底（原深色 #0f3460） */
    /* ── 文字（三级，全部保证白底可读）── */
    --text: #1f2937;          /* 主文字 */
    --text-secondary: #5b6b7f;/* 次要文字 */
    --text-dim: #8b98a9;      /* 更弱（注释 / 脚注） */
    /* ── 强调色 ── */
    --accent: #b87514;        /* 琥珀：浅底需加深，原 #e8b04b 在白底上几乎不可见 */
    /* ── 语义色（A 股约定：涨红跌绿，切换主题不改语义）── */
    --red: #d92b2b; --green: #12864a; --blue: #2563eb; --purple: #7c3aed;
    /* ── 图表（canvas 用，JS 侧经 chart_theme_js() 读取同一组值）── */
    --chart-axis: #6b7a8d;              /* 轴刻度文字 */
    --chart-grid: rgba(31,41,55,0.09);  /* 网格线（原 rgba(255,255,255,0.05)，白底不可见） */
    --chart-legend: #3f5165;            /* 图例文字 */
    --chart-idx: #94a3b8;               /* 对照指数线（灰虚线） */
    --chart-ref-red: rgba(217,43,43,0.55);
    --chart-ref-mid: rgba(107,122,141,0.45);
    --chart-ref-green: rgba(18,134,74,0.55);
    --chart-tip-bg: rgba(255,255,255,0.97);
    --chart-tip-title: #1f2937;         /* 提示框标题 */
    --chart-tip-body: #374151;          /* 提示框正文 */
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, 'PingFang SC', 'Microsoft YaHei', sans-serif;
    background: var(--bg); color: var(--text); padding: 14px 16px 40px;
  }
  .container { max-width: 1320px; margin: 0 auto; }
  .header { margin-bottom: 16px; }
  .header h1 { font-size: 19px; font-weight: 600; }
  .header .sub { font-size: 12px; color: var(--text-secondary); margin-top: 4px; line-height: 1.7; }
  .header .sub b { color: var(--accent); font-weight: 600; }

  .section-title {
    font-size: 14px; font-weight: 600; color: var(--text);
    margin: 22px 0 10px; padding-left: 9px; border-left: 3px solid var(--accent);
  }

  .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 10px; }
  .card {
    background: var(--card-bg); border: 1px solid var(--card-border);
    border-radius: 10px; padding: 11px 13px;
  }
  .card .label { font-size: 11.5px; color: var(--text-secondary); margin-bottom: 5px; }
  .card .value { font-size: 19px; font-weight: 600; }
  .card .note { font-size: 11px; color: var(--text-dim); margin-top: 4px; line-height: 1.5; }

  .table-wrap { overflow-x: auto; border-radius: 10px; border: 1px solid var(--card-border); }
  table { width: 100%; border-collapse: collapse; background: var(--card-bg); font-size: 12.5px; }
  thead { background: var(--thead-bg); }
  th { padding: 8px 8px; text-align: center; font-weight: 600; color: var(--text-secondary); font-size: 11.5px; white-space: nowrap; }
  td { padding: 7px 8px; border-bottom: 1px solid rgba(31,41,55,0.07); text-align: center; white-space: nowrap; }
  td.lft, th.lft { text-align: left; }
  tbody tr:hover { background: rgba(31,41,55,0.035); }
  td.dt { position: sticky; left: 0; background: var(--card-bg); z-index: 2; }

  .num-up { color: var(--red); font-weight: 600; }
  .num-down { color: var(--green); font-weight: 600; }
  .num-zero { color: #94a3b8; }
  .chg-up { color: var(--red); }
  .chg-down { color: var(--green); }
  .lv { color: var(--text-secondary); }

  .chart-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(420px, 1fr)); gap: 12px; }
  /* 单列堆叠：**宽屏也一行一张**（用于需要横向铺满、细节多的图；用法 class="chart-grid stack"）。
     ⚠️ 不覆盖 .chart-grid 本身 —— 其他模块仍按 auto-fit 自适应并排。 */
  .chart-grid.stack { grid-template-columns: 1fr; }
  .chart-card { background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 10px; padding: 12px; }
  .chart-title { font-size: 12.5px; color: var(--text-secondary); margin-bottom: 8px; }

  .note-box {
    background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 10px;
    padding: 12px 15px; font-size: 12px; line-height: 1.9; color: var(--text-secondary);
    margin-top: 14px;
  }
  .note-box strong { color: var(--text); }
  .note-box code { background: rgba(31,41,55,0.06); padding: 1px 5px; border-radius: 3px; font-size: 11.5px; }
  .tag {
    display: inline-block; font-size: 10.5px; padding: 1px 6px; border-radius: 3px;
    border: 1px solid currentColor; margin-left: 4px;
  }
  .tag-a { color: #12864a; }
  .tag-b { color: #b87514; }
  .tag-c { color: #94a3b8; }
  .footer { margin-top: 22px; text-align: center; font-size: 11px; color: var(--text-dim); }

  /* 数据评级条（页头下方） */
  .rate-strip {
    background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 10px;
    padding: 9px 13px; font-size: 11.5px; line-height: 1.8; color: var(--text-secondary);
    margin-bottom: 12px;
  }
  .rate-strip b { color: var(--text); }
  .rate-strip .sep { color: var(--text-dim); margin: 0 6px; }

  /* 多周期解读卡片（horizon_block） */
  .hgrid { display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 10px; }
  .hcard {
    background: var(--card-bg); border: 1px solid var(--card-border);
    border-radius: 10px; padding: 11px 13px;
  }
  .hcard .hhead {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    margin-bottom: 9px;
  }
  .hcard .hp { font-size: 13px; font-weight: 600; color: var(--text); }
  .hcard .hp span { font-size: 10.5px; font-weight: 400; color: var(--text-dim); margin-left: 5px; }
  .hbadge {
    font-size: 11px; font-weight: 600; padding: 1px 7px; border-radius: 4px;
    border: 1px solid currentColor; white-space: nowrap;
  }
  .hbadge.num-up { color: var(--red); }
  .hbadge.num-down { color: var(--green); }
  .hbadge.num-zero { color: #94a3b8; }
  .hrows { display: grid; grid-template-columns: auto 1fr; gap: 3px 10px; font-size: 11.5px; }
  .hrows .k { color: var(--text-secondary); white-space: nowrap; }
  .hrows .v { text-align: right; white-space: nowrap; }
  .htake {
    font-size: 11px; color: var(--text-dim); line-height: 1.7; margin-top: 9px;
    padding-top: 8px; border-top: 1px dashed rgba(31,41,55,0.12);
  }
  .htake b { color: var(--text-secondary); }
  @media (max-width: 860px) {
    .chart-grid { grid-template-columns: 1fr; }
    body { padding: 10px; }
  }
"""

# ══════════════════════════════════════════════════════════════════════
# 数据评级（全项目统一口径，对应 PROJECT.md「数据源可信度分级」）
# ══════════════════════════════════════════════════════════════════════
LEVELS = {
    "A": ("tag-a", "官方 / 交易所原始口径，可独立复算"),
    "B": ("tag-b", "官方但滞后或需二次加工"),
    "C": ("tag-c", "第三方加工 / 估算 / 推断，须交叉验证"),
    "D": ("tag-c", "口径不明，不进系统"),
}


def rate_tag(label, level, desc=""):
    """单个评级标签：rate_tag('可信度', 'A')；desc 可覆盖该维度的解释文案"""
    cls, default_desc = LEVELS.get(level, LEVELS["C"])
    tip = f"{label}：{level} 级 —— {desc or default_desc}"
    return f'<span class="tag {cls}" title="{tip}">{label} {level}</span>'


def rate_tags(pairs, descs=None):
    """pairs = [('可信度', 'A'), ('准确率', 'A')]；descs 与之等长的解释文案列表"""
    descs = descs or [""] * len(pairs)
    return "".join(rate_tag(lab, lv, ds) for (lab, lv), ds in zip(pairs, descs))


def rate_strip(html):
    """页头下方的评级说明条"""
    return f'<div class="rate-strip">{html}</div>'


def page(title, subtitle, body, chart_js=False, badge=""):
    """生成完整页面。chart_js=True 时引入 Chart.js（CDN）。
    ⚠️ CDN 必须放在正文**之前**——否则模块内联的 <script> 执行时 `Chart` 还未定义。
    badge：附加在 <h1> 标题后的评级标签（如 rate_tags(...) 的产物）；不影响 <title>。"""
    cdn = ('<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/'
           'chart.umd.js"></script>\n') if chart_js else ""
    h1 = f"{title}{badge}" if badge else title
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title}</title>
<style>{CSS}</style>
</head>
<body>
{cdn}<div class="container">
<div class="header">
  <h1>{h1}</h1>
  <div class="sub">{subtitle}</div>
</div>
{body}
<div class="footer">fund-track · 数据源见本模块 README · 复盘参考，不构成投资建议</div>
</div>
</body>
</html>
"""


def card(label, value, note="", cls=""):
    v = f'<div class="value {cls}">{value}</div>'
    n = f'<div class="note">{note}</div>' if note else ""
    return f'<div class="card"><div class="label">{label}</div>{v}{n}</div>'


def cards(items):
    return '<div class="cards">' + "".join(card(*i) for i in items) + "</div>"


def section(title):
    return f'<div class="section-title">{title}</div>'


def table(headers, rows, left_cols=()):
    """headers: list[str]（可用 '<br>'）；rows: list[list[str]]；
    left_cols: 需要左对齐的列索引集合。

    ⚠️ 单元格既可以是**纯文本**，也可以是 `num_cell()` / `pct_cell()` 返回的**完整 `<td>` 字符串**
    ——后者直接采用、不再包一层，否则会产生**嵌套 `<td>`**（表头 10 列 vs 行内 13 个 td，
    页面表现为列错位）。"""
    def th_of(i, h):
        cls = ' class="lft"' if i in left_cols else ""
        return "<th%s>%s</th>" % (cls, h)

    def td_of(i, c):
        if isinstance(c, str) and c.lstrip().startswith("<td"):
            return c                                   # 已是完整单元格 → 原样使用
        cls = ' class="lft"' if i in left_cols else ""
        return "<td%s>%s</td>" % (cls, c)

    th = "".join(th_of(i, h) for i, h in enumerate(headers))
    trs = ["<tr>%s</tr>" % "".join(td_of(i, c) for i, c in enumerate(r)) for r in rows]
    return ('<div class="table-wrap"><table><thead><tr>%s</tr></thead>'
            '<tbody>%s</tbody></table></div>' % (th, "".join(trs)))


def note(html):
    return f'<div class="note-box">{html}</div>'


def chart_block(canvas_id, title, height=280, aria=""):
    return (f'<div class="chart-card"><div class="chart-title">{title}</div>'
            f'<div style="position:relative;width:100%;height:{height}px;">'
            f'<canvas id="{canvas_id}" role="img" aria-label="{aria or title}">{aria or title}</canvas>'
            f'</div></div>')


def horizon_block(items):
    """多周期解读卡片组（短 / 中 / 长 / 超长期）。

    items = [{
        "period": "短期", "range": "1–5 个交易日",
        "verdict": "去杠杆", "cls": "num-down",
        "rows": [("累计净买入", "-275.5 亿", "num-down"), ...],   # (标签, 值, 颜色类)
        "take": "一句话解读",
    }]
    跨模块可复用：任何「按时间窗口拆解同一指标」的模块都能用。
    """
    out = []
    for it in items:
        rows = "".join('<div class="k">%s</div><div class="v %s">%s</div>' % (k, c, v)
                       for k, v, c in it["rows"])
        out.append(
            '<div class="hcard">'
            '<div class="hhead"><div class="hp">%s<span>%s</span></div>'
            '<div class="hbadge %s">%s</div></div>'
            '<div class="hrows">%s</div>'
            '<div class="htake">%s</div></div>'
            % (it["period"], it["range"], it.get("cls", "num-zero"),
               it["verdict"], rows, it["take"]))
    return '<div class="hgrid">' + "".join(out) + "</div>"


def js_var(name, obj):
    return f"var {name} = {json.dumps(obj, ensure_ascii=False)};"


def chart_theme_js():
    """图表配色注入片段 —— 让 **canvas 里的颜色与 CSS 同源**（主题单一真相源）。

    为什么不在各模块 JS 里各写一遍颜色：换主题时 canvas 的颜色改不到（Chart.js 的颜色是
    JS 字面量，CSS 覆盖不了）→ 深色改浅色时最容易漏掉的就是「白底上看不见的轴文字」。
    这里在页面里把 CSS `:root` 的变量读回成 `window.TH`，各图表的 JS 只管引用 `TH.*`。

    用法：在正文的数据 `<script>` 里、**在其他 JS 之前**插入本片段，
    随后即可用 `TH.axis` / `TH.grid` / `TH.legend` / `TH.accent` / `TH.refRed` …。

    ⚠️ 必须在 `<style>` 之后执行（本函数的片段由各模块插在正文 script 里，天然满足）。
    ⚠️ 读不到变量时回退到硬编码值 —— 即使 CSS 变量被改坏，图表也不会变成全黑。
    """
    return """
var TH = (function () {
  var cs = getComputedStyle(document.documentElement);
  function g(n, fb) { var v = (cs.getPropertyValue(n) || '').trim(); return v || fb; }
  return {
    axis:  g('--chart-axis',  '#6b7a8d'),      /* 轴刻度文字 */
    grid:  g('--chart-grid',  'rgba(31,41,55,0.09)'),
    legend:g('--chart-legend','#3f5165'),      /* 图例文字 */
    idx:   g('--chart-idx',   '#94a3b8'),      /* 对照指数线 */
    accent:g('--accent',      '#b87514'),      /* 当前值线 / 强调 */
    red:   g('--red',         '#d92b2b'),
    green: g('--green',       '#12864a'),
    blue:  g('--blue',        '#2563eb'),
    refRed:   g('--chart-ref-red',   'rgba(217,43,43,0.55)'),
    refMid:   g('--chart-ref-mid',   'rgba(107,122,141,0.45)'),
    refGreen: g('--chart-ref-green', 'rgba(18,134,74,0.55)'),
    tipBg:    g('--chart-tip-bg',    'rgba(255,255,255,0.97)'),
    tipTitle: g('--chart-tip-title', '#1f2937'),
    tipBody:  g('--chart-tip-body',  '#374151')
  };
})();
"""


def tight_bounds(values, step=1, pad=0.08):
    """折线图 Y 轴的「紧贴数据区间」上下界 —— **项目约定**（见下）。

    ⚠️ 约定：**看变化的折线图一律紧贴数据区间缩放（不从 0 起）**。轴从 0 起时，
    水位型指标（余额、指数点位）的波动会被压成一条水平带（实例：margin 的
    沪深300 只占约 14% 图高）。缩放后振幅可达约 86%，但**代价是视觉波动被放大**
    → 图表标题里必须标注「非从 0 起」，**绝对水位另用卡片展示**。

    values 里 None 会被跳过；留白 = 值域 × pad，再向外取整到 step 的整数倍。
    返回 (lo, hi)，直接写进 Chart.js 的 `scales.<axis>.min / max`（并设 `beginAtZero:false`）。

    ⚠️ step 可以小于 1（如 PCR 用 0.05）——故**不能把结果强转 int**
    （`int(0.45)` 会把 0.45~1.40 的 PCR 轴压成 0~1，等于从 0 起、白缩放）。整数倍结果仍返回 int。
    """
    s = [v for v in values if v is not None]
    if not s:
        return 0, step
    lo, hi = min(s), max(s)
    rng = (hi - lo) or max(abs(hi) * 0.02, 1)

    def snap(x, fn):
        v = fn(x / step) * step
        return int(v) if abs(v - round(v)) < 1e-9 else round(v, 6)

    return snap(lo - rng * pad, math.floor), snap(hi + rng * pad, math.ceil)


def save(path, html):
    with open(path, "w") as f:
        f.write(html)


# ══════════════════════════════════════════════════════════════════════
# 通用统计工具（多周期解读 / 历史分位）—— **口径统一，各模块勿再各自实现**
#   2026-09-29 整理：此前 margin/basis/northbound/turnover/index-futures 各自
#   写了一份「窗口均值」与「滚动分位」，保护条件还不一致（有的 `len(rolls)<3 → None`、
#   有的没判断）→ 统一收到此处。唯一的行为差异：**窗口数 <3 一律返回 None**，
#   宁可显示 `--` 也不要给一个基于 1~2 个窗口的「假分位」。
# ══════════════════════════════════════════════════════════════════════
def wmean(vals, window, end=None):
    """最近 window 个样本的均值（跳过 None）；end 指定右端下标（用于取「上一个等长窗口」）"""
    seg = vals if end is None else vals[:end]
    s = [v for v in seg[-window:] if v is not None]
    return sum(s) / len(s) if s else None


def pct_rank(series, v):
    """v 在 series 中的分位（0–100，跳过 None）—— 用于**绝对水位**指标（余额 / 存量 / 占比本身）"""
    s = [x for x in series if x is not None]
    if not s or v is None:
        return None
    return round(sum(1 for x in s if x <= v) / len(s) * 100)


def roll_pctile(vals, window, cur=None, mode="mean", min_windows=3):
    """cur 在「全部等长滚动窗口统计量」中的分位（0–100；自建口径，非官方字段）。

    mode="mean"：窗口统计量取**均值** —— 用于水位型序列（余额、成交额、占比）
    mode="sum" ：窗口统计量取**累计** —— 用于变化量序列（净买入、净空Δ）
    cur=None 时取最后一个窗口的值（最常见用法）。

    ⚠️ **窗口按原始序列的位置连续切**（窗口 = 连续 window 个「交易日」，窗内的 None 跳过），
    不是「先删 None 再切」—— 后者会让窗口跨越更长的时间、与多周期解读的语义不符
    （2026-09-29 统一时实测：两种切法会让 basis 的分位漂移 1~3 个百分点）。
    ⚠️ 可用窗口数 < min_windows（默认 3）→ 返回 None（样本太少的分位没有意义）。
    ⚠️ 分位的**方向**由消费方自己解释：贴水越低越拥挤、成交额越高越活跃、净空越高越偏空。
    """
    if len(vals) < window:
        return None

    def agg(seg):
        s = [v for v in seg if v is not None]
        if not s:
            return None
        return (sum(s) / len(s)) if mode == "mean" else sum(s)

    rolls = [agg(vals[i:i + window]) for i in range(len(vals) - window + 1)]
    rolls = [r for r in rolls if r is not None]
    if len(rolls) < min_windows:
        return None
    if cur is None:
        cur = rolls[-1]
    return round(sum(1 for r in rolls if r <= cur) / len(rolls) * 100)
