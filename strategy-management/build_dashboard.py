# -*- coding: utf-8 -*-
"""
build_dashboard.py —— 生成根目录聚合看板 index.html
====================================================

把 **index-strategy/ 下各正式策略** 的自包含看板用 iframe 聚合到一个页面，Tab 切换。

⚠️ 设计边界：**本页只汇总「正式策略」**。
策略探针（`probe/`）是研究阶段的产物，不进本页；需要看探针结果请直接打开
`probe/<market>/index.html`（各市场探针报告见 `probe/<market>/REPORT.md`）。

为什么要生成器而不是手写死 HTML
--------------------------------
· 自动发现看板：新增策略后重跑一次即可，不用手改索引
· 自动抽取元信息：从 `data/metrics.json` / `config.json` 取标题级指标
· 顶部汇总条由真实数据生成，不会与各看板不一致

技术取舍
--------
· **惰性加载**：每个看板 200KB+（内联数据 + JS），一次性全加载会明显卡顿。
  因此 iframe 的 `src` 只在对应 Tab **首次被激活**时设置。
· **hash 路由**：`#panic-basis-a1000` 可直接定位到某策略看板，便于分享。
· **不读 iframe 内部**：`file://` 下 `contentDocument` 恒为 null（安全限制），
  因此页面内的交互只能靠各自打开子页面验证；本页只负责容器与导航。

用法
----
    python build_dashboard.py            # 生成根目录 index.html
    python build_dashboard.py --check    # 只列出发现的看板，不生成
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent


# ==========================================================================
# 发现看板
# ==========================================================================
def _read_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _title_of(html: Path) -> str:
    """从 html 的 <title> 提取标题。"""
    try:
        t = html.read_text(encoding="utf-8", errors="replace")
        i = t.find("<title>")
        j = t.find("</title>", i)
        if i >= 0 and j > i:
            return t[i + 7 : j].strip()
    except Exception:  # noqa: BLE001
        pass
    return html.parent.name


def _fmt_pct(v, n=2):
    if v is None:
        return "—"
    try:
        return f"{float(v) * 100:.{n}f}%"
    except (TypeError, ValueError):
        return "—"


def discover() -> list[dict]:
    """扫描 index-strategy/ 下的正式策略看板，返回元信息列表。"""
    items: list[dict] = []

    for d in sorted((ROOT / "index-strategy").glob("*/")):
        # ⚠️ 下划线开头 = 归档/保留目录（如 `_retired/`），**不算正式策略**
        if d.name.startswith("_"):
            continue
        html = d / "index.html"
        if not html.exists():
            continue
        meta = _read_json(d / "data" / "metrics.json")
        cfg = _read_json(d / "config.json")
        st = meta.get("strategy", {})
        bt = meta.get("backtest", {})
        items.append({
            "key": d.name,
            "name": cfg.get("name") or meta.get("name") or d.name,
            "title": _title_of(html),
            "href": f"index-strategy/{d.name}/index.html",
            "universe": (cfg.get("universe") or {}).get("name", "—"),
            "version": cfg.get("version", "—"),
            "start": bt.get("start", cfg.get("backtest", {}).get("start", "—")),
            "end": bt.get("end", "—"),
            "main": {
                "累计收益": st.get("累计收益"),
                "年化收益": st.get("年化收益"),
                "最大回撤": st.get("最大回撤"),
                "夏普比率": st.get("夏普比率"),
            },
            "bench": meta.get("benchmark_buyhold", {}),
            "extra": {"持仓占比": st.get("持仓天数占比"), "换手": st.get("换手次数")},
            "links": [
                {"label": "体检报告", "href": f"index-strategy/{d.name}/VALIDATION.md",
                 "exists": (d / "VALIDATION.md").exists()},
                {"label": "追踪日志", "href": f"index-strategy/{d.name}/TRACKING.md",
                 "exists": (d / "TRACKING.md").exists()},
                {"label": "配置", "href": f"index-strategy/{d.name}/config.json",
                 "exists": (d / "config.json").exists()},
            ],
            "note": _edge_note(d.name),
        })

    return items


#: Tab 展示顺序（按标的市值/风格：大盘 → 小盘/成长）。
#: 不在表内的策略按目录名字母序追加在末尾 —— 新增策略无需改这里也能出现。
TAB_ORDER = [
    "panic-rsi-sse50",             # 上证50
    "panic-ivr-turnover-hs300",    # 沪深300
    "panic-volume-csi500",         # 中证500
    "panic-volume-a1000",          # 中证1000 · 放量择时（v2.0.0，2026-11-23 重探后回归）
    "panic-vol-revert-kc50",       # 科创50
    "panic-vol-turn-cyb",          # 创业板指
]


def _sort_key(key: str):
    try:
        return (0, TAB_ORDER.index(key))
    except ValueError:
        return (1, key)


#: 各策略的适用边界（与各自 VALIDATION.md / README 保持一致，写在这里便于首页一眼看到）
EDGE_NOTES = {
    "panic-volume-a1000": "仅适用中小盘（沪深300 超额 −1.42%，八市场里唯一失效）；"
                          "执行延迟敏感（lag2 塌陷），须 T+1 内调仓；⑦DSR 委托段口径未过（见体检报告）；"
                          "v2.0.0 = 2026-11-23 重探后回归（规则未变，区间外 2056 天）",
    "panic-rsi-sse50": "仅适用大盘股；极端单边牛市会大幅跑输（2020 沪深300 超额 −27pp）",
    "panic-ivr-turnover-hs300": "执行延迟敏感（须 T+1~T+2 调仓）；换手率用 ETF 口径代理；2025 年无超额",
    "panic-volume-csi500": "仅适用中小盘（上证50 超额 −1.31%）；2025 大牛市无超额；换手率用 ETF 口径代理",
    "panic-vol-revert-kc50": "量能 OR 动量；跨市场 7/8（仅上证50 失效）；持仓升至 43.8%，合并回撤 −21.1% 偏大；15bp 起夏普优势消失",
    "panic-vol-turn-cyb": "仅适用中盘成长（跨市场 7/8 超额为正，中证2000 例外）；"
                          "v2.2.0 加价格兜底（连续2日低于MA60 达15% 即卖），回撤 −27.1%→−20.6%、"
                          "持仓反降至 41.6%；但该腿市场特异、不可外推（科创50 −0.168、中证1000 −0.119 夏普）；"
                          "⑦DSR 0.9466 未过（差 0.0034）；lag3 保留 81%",
}


def _edge_note(key: str) -> str:
    return EDGE_NOTES.get(key, "")


# ==========================================================================
# 生成
# ==========================================================================
CSS = """
*{box-sizing:border-box;margin:0;padding:0}
:root{
  --bg:#f5f6f8; --card:#fff; --line:#e4e7ec; --text:#1b2230; --muted:#6b7480;
  --red:#d64541; --red-soft:#fdeceb; --blue:#3b7dd8; --blue-soft:#eaf2fd;
  --amber:#d99414; --amber-soft:#fdf4e3; --green:#00a06b; --grey:#8b95a3;
  --shadow:0 1px 2px rgba(16,24,40,.06),0 1px 3px rgba(16,24,40,.04);
}
html,body{height:100%}
body{background:var(--bg);color:var(--text);
  font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
  display:flex;flex-direction:column;overflow:hidden}

/* ── 顶栏 ── */
.top{background:var(--card);border-bottom:1px solid var(--line);padding:12px 20px 0;box-shadow:var(--shadow);z-index:10}
.title-row{display:flex;justify-content:space-between;align-items:baseline;gap:16px;flex-wrap:wrap}
h1{font-size:17px;font-weight:650;letter-spacing:.2px}
.sub{color:var(--muted);font-size:12px;margin-left:10px;font-weight:400}
.hint{color:var(--muted);font-size:11.5px}

/* ── Tab ── */
.tabs{display:flex;gap:4px;margin-top:10px;overflow-x:auto;scrollbar-width:none}
.tabs::-webkit-scrollbar{display:none}
.tab{position:relative;display:flex;align-items:center;gap:8px;padding:8px 15px 9px;
  border:1px solid transparent;border-bottom:none;border-radius:8px 8px 0 0;
  background:transparent;color:var(--muted);font-size:13px;cursor:pointer;white-space:nowrap;
  transition:background .12s,color .12s;font-family:inherit}
.tab:hover{background:#f1f3f5;color:var(--text)}
.tab.on{background:var(--bg);border-color:var(--line);color:var(--text);font-weight:620}
.tab.on::after{content:'';position:absolute;left:0;right:0;bottom:-1px;height:2px;background:var(--bg)}
.tab .dot{width:7px;height:7px;border-radius:50%;flex:none}

/* ── 信息条 ── */
.strip{display:flex;align-items:center;gap:20px;flex-wrap:wrap;
  padding:9px 20px;background:var(--card);border-bottom:1px solid var(--line);font-size:12.5px}
.strip .k{color:var(--muted);font-size:11.5px}
.strip .v{font-variant-numeric:tabular-nums;font-weight:600}
.strip .pos{color:var(--red)} .strip .neg{color:var(--green)}
.strip .sep{width:1px;height:20px;background:var(--line)}
.strip .edge{display:inline-flex;align-items:center;gap:6px;padding:3px 10px;border-radius:6px;
  background:var(--amber-soft);color:#8a5d00;font-size:11.5px;font-weight:500}
.strip .edge::before{content:'⚠';font-size:12px}
.spacer{flex:1}
.links{display:flex;gap:6px}
.links a{color:var(--blue);text-decoration:none;font-size:11.5px;padding:3px 9px;
  border:1px solid #cfe1f8;border-radius:6px;background:var(--blue-soft)}
.links a:hover{background:#dceafb}

/* ── 内容区 ── */
.body{flex:1;position:relative;padding:12px 20px 16px;min-height:0}
.frame-wrap{position:absolute;inset:12px 20px 16px;border:1px solid var(--line);
  border-radius:10px;overflow:hidden;background:var(--card);box-shadow:var(--shadow)}
iframe{width:100%;height:100%;border:0;display:block}
.loading,.missing{position:absolute;inset:0;display:flex;flex-direction:column;
  align-items:center;justify-content:center;gap:10px;color:var(--muted);font-size:13px}
.spin{width:22px;height:22px;border:2.5px solid var(--line);border-top-color:var(--red);
  border-radius:50%;animation:sp .7s linear infinite}
@keyframes sp{to{transform:rotate(360deg)}}
.missing code{background:#f0f2f5;padding:2px 7px;border-radius:4px;font-size:12px}
.missing a{color:var(--blue);text-decoration:none}
@media (max-width:720px){
  .strip{gap:12px;padding:8px 14px}
  .frame-wrap{inset:10px 12px 12px}
  .body{padding:10px 12px 12px}
}
"""

JS = r"""
const D = window.__DATA__;
const items = D.items;
const wrap = document.getElementById('frameWrap');
let current = null;
const loaded = {};          // key -> iframe 元素（惰性创建后常驻）

function ensureFrame(it){
  if(!loaded[it.key]){
    const f = document.createElement('iframe');
    f.title = it.name;
    f.setAttribute('loading','lazy');
    // 先插入 loading 占位，再设 src
    const ld = document.createElement('div');
    ld.className = 'loading';
    ld.innerHTML = '<div class="spin"></div><div>正在加载看板…</div>';
    wrap.appendChild(ld);
    f.addEventListener('load', function(){ ld.remove(); }, {once:true});
    f.src = it.href;                       // 首次激活才真正请求
    f.style.display = 'none';
    wrap.appendChild(f);
    loaded[it.key] = f;
  }
  return loaded[it.key];
}

function activate(key, push){
  const it = items.find(x => x.key === key);
  if(!it) return;
  if(current && current !== key && loaded[current]) loaded[current].style.display = 'none';
  Object.keys(loaded).forEach(k => {
    if(k !== key) loaded[k].style.display = 'none';
    const ld = wrap.querySelector('.loading');
    if(ld && k !== key) ld.remove();
  });
  const f = ensureFrame(it);
  f.style.display = 'block';
  current = key;

  document.querySelectorAll('.tab').forEach(t =>
    t.classList.toggle('on', t.dataset.key === key));

  // 信息条
  const s = document.getElementById('strip');
  s.innerHTML = it.strip;
  s.style.display = 'flex';

  if(push && location.hash.slice(1) !== key) location.hash = key;
}

document.querySelectorAll('.tab').forEach(t =>
  t.addEventListener('click', () => activate(t.dataset.key, true)));

// 「总览」iframe 里点某一行 → 切到该策略的 Tab（而不是新开窗口）
// ⚠️ file:// 下父页面读不到 iframe 的 contentDocument（安全限制），
//    所以只能由子页面 postMessage 上来，不要尝试反向 DOM 访问。
window.addEventListener('message', function(e){
  const d = e.data;
  if(d && d.type === 'wb:open' && d.key && items.some(x => x.key === d.key)){
    activate(d.key, true);
  }
});

window.addEventListener('hashchange', () => {
  const k = location.hash.slice(1);
  if(k && k !== current) activate(k, false);
});

// 初始：hash 优先，否则第一个
const init = location.hash.slice(1);
activate(items.some(x => x.key === init) ? init : items[0].key, false);
"""


def _strip_html(it: dict) -> str:
    m, b = it["main"], it["bench"]

    def cls(v):
        try:
            return "pos" if float(v) > 0 else "neg"
        except (TypeError, ValueError):
            return ""

    def num(v, n=2):
        if v is None:
            return "—"
        try:
            return f"{float(v):.{n}f}"
        except (TypeError, ValueError):
            return "—"

    parts = [
        f'<span><span class="k">标的</span> <span class="v">{it["universe"]}</span></span>',
        '<span class="sep"></span>',
        f'<span><span class="k">年化</span> <span class="v {cls(m.get("年化收益"))}">'
        f'{_fmt_pct(m.get("年化收益"))}</span></span>',
        f'<span><span class="k">累计</span> <span class="v {cls(m.get("累计收益"))}">'
        f'{_fmt_pct(m.get("累计收益"))}</span></span>',
        f'<span><span class="k">最大回撤</span> <span class="v neg">'
        f'{_fmt_pct(m.get("最大回撤"))}</span></span>',
        f'<span><span class="k">夏普</span> <span class="v">'
        f'{num(m.get("夏普比率"))}</span></span>',
        f'<span><span class="k">基准年化</span> <span class="v">'
        f'{_fmt_pct(b.get("年化收益"))}</span></span>',
    ]
    if it.get("start") and it["start"] != "—":
        parts += ['<span class="sep"></span>',
                  f'<span><span class="k">区间</span> <span class="v">'
                  f'{it["start"]} ~ {it.get("end") or "至今"}</span></span>']
    if it.get("note"):
        parts.append(f'<span class="edge">{it["note"]}</span>')
    if it.get("version") and it["version"] != "—":
        parts.append(f'<span class="k">v{str(it["version"]).lstrip("v")}</span>')

    links = "".join(
        f'<a href="{l["href"]}" target="_blank">{l["label"]}</a>'
        for l in it.get("links", []) if l.get("exists")
    )
    if links:
        parts.append(f'<span class="spacer"></span><span class="links">{links}</span>')
    return "".join(parts)


OVERVIEW_KEY = "__overview__"
PAPER_KEY = "__paper__"


def _is_missing(v) -> bool:
    if v is None:
        return True
    try:
        return float(v) != float(v)          # NaN
    except (TypeError, ValueError):
        return False


def _overview_item(items: list[dict]) -> dict:
    """构造「总览」Tab 的元信息。

    `overview.html` 是独立生成的页面（`build_overview.py`），这里只是把它当成
    一个 iframe 目标接进 Tab 栏 —— 复用同一套惰性加载 / hash 路由 / 信息条。

    ⚠️ **不要把总览塞进 `discover()`**：`build_overview.py` 会 `import discover`
    来取策略清单，若 discover 自己返回一条「总览」，两边会互相递归。
    所以只在 `build()` 里注入。
    """
    hold = flat = pend = miss = fresh = 0
    dates = []

    for it in items:
        d = ROOT / "index-strategy" / it["key"]
        st = _read_json(d / "data" / "state.json")
        cfg = _read_json(d / "config.json")

        asof = st.get("as_of")
        if asof:
            dates.append(str(asof))

        t, p = st.get("target_position"), st.get("position")
        if t is not None:
            if float(t) > 0:
                hold += 1
            else:
                flat += 1
            # T 日收盘出信号 → T+1 开盘成交 → 目标与已成交仓位可以不相等
            if p is not None and abs(float(t) - float(p)) > 1e-9:
                pend += 1

        ev = st.get("last_event") or {}
        if ev.get("date") and asof and str(ev["date"]) == str(asof):
            fresh += 1

        # 因子缺数：规则里用到的因子在当天为 None/NaN
        used = []
        for r in (cfg.get("signals") or {}).get("rules") or []:
            for c in r.get("conditions") or []:
                f = c.get("factor")
                if f and f not in used:
                    used.append(f)
        if any(f in st and _is_missing(st.get(f)) for f in used):
            miss += 1

    latest = max(dates) if dates else "—"
    parts = [
        '<span><span class="k">数据日</span> <span class="v">' f'{latest}</span></span>',
        '<span class="sep"></span>',
        f'<span><span class="k">正式策略</span> <span class="v">{len(items)}</span></span>',
        '<span class="sep"></span>',
        f'<span><span class="k">持仓 / 空仓</span> <span class="v">{hold} / {flat}</span></span>',
    ]
    if fresh:
        parts.append(f'<span><span class="k">当日新信号</span> <span class="v pos">{fresh}</span></span>')
    else:
        parts.append('<span><span class="k">当日新信号</span> <span class="v">无</span></span>')
    if pend:
        parts.append(f'<span><span class="k">待执行</span> <span class="v">{pend}</span></span>')
    if miss:
        parts.append(f'<span><span class="k">因子缺数</span> <span class="v">{miss}</span></span>')
    parts.append('<span class="edge">点任意行 → 切到该策略完整看板</span>')

    return {
        "key": OVERVIEW_KEY,
        "name": "策略总览 · 信号与绩效一屏",
        "universe": "总览",
        "dot": "#3b7dd8",
        "href": "overview.html",
        "strip": "".join(parts),
        "main": {},
        "bench": {},
        "links": [],
    }


def _paper_item() -> dict | None:
    """构造「模拟盘」Tab（`paper.html`，由 `paper_sync.py` 生成）。

    与总览同构：只是把一个独立页面接进 Tab 栏。**不读它的内部 DOM**
    （`file://` 下 iframe 的 `contentDocument` 恒为 null），只从 `paper/*/summary.json` 取数字。
    ⚠️ 同样只能在 `build()` 里注入，不能进 `discover()`。
    """
    if not (ROOT / "paper" / "paper.html").exists():
        return None

    rows = []
    base = None
    for f in sorted((ROOT / "paper").glob("*/summary.json")):
        s = _read_json(f)
        if s:
            rows.append(s)
            base = base or s.get("base_date")
    if not rows:
        return None

    tot = sum(float(r.get("equity") or 0) for r in rows)
    cap = sum(float(r.get("initial_capital") or 0) for r in rows)
    ret = tot / cap - 1 if cap else 0.0
    hold = sum(1 for r in rows if (r.get("current_position") or 0) > 0)
    pend = sum(1 for r in rows if r.get("pending"))
    asof = max((str(r.get("as_of")) for r in rows), default="—")

    cls = "pos" if ret > 0 else ("neg" if ret < 0 else "")
    parts = [
        f'<span><span class="k">数据日</span> <span class="v">{asof}</span></span>',
        '<span class="sep"></span>',
        f'<span><span class="k">账户</span> <span class="v">{len(rows)} 户 · 每户 '
        f'{float(rows[0].get("initial_capital") or 0):,.0f}</span></span>',
        '<span class="sep"></span>',
        f'<span><span class="k">合计权益</span> <span class="v">{tot:,.0f}</span></span>',
        '<span class="sep"></span>',
        f'<span><span class="k">合计收益</span> <span class="v {cls}">{ret*100:+.2f}%</span></span>',
        '<span class="sep"></span>',
        f'<span><span class="k">持仓 / 空仓</span> <span class="v">{hold} / {len(rows)-hold}</span></span>',
    ]
    if pend:
        parts.append(f'<span><span class="k">待执行</span> <span class="v">{pend}</span></span>')
    parts.append(f'<span class="edge">基准日 {base or "—"} 收盘 · T+1 开盘成交 · 0bp</span>')

    return {
        "key": PAPER_KEY,
        "name": "模拟盘 · 10-01 起逐日跟单（每户 10 万）",
        "universe": "模拟盘",
        "dot": "#d99414",
        "href": "paper/paper.html",
        "strip": "".join(parts),
        "main": {},
        "bench": {},
        "links": [],
    }


POOL_KEY = "__pool__"


def _pool_item() -> dict | None:
    """底池 Tab（`paper/pool.html`，由 `build_pool.py` 生成）。

    2026-12-03 用户要求「策略追踪增加底池子 tab；按标的维度显示策略模拟仓表现」。
    与「模拟盘」同构：独立页面 + iframe 内嵌，数字从 summary.json 现算（不读 DOM）。
    """
    html = ROOT / "paper" / "pool.html"
    if not html.exists():
        try:
            import build_pool
            build_pool.build()
        except Exception:                            # noqa: BLE001
            return None
    if not html.exists():
        return None
    try:
        import build_pool as BP
        rows = BP.collect()
    except Exception:                                # noqa: BLE001
        rows = []
    if not rows:
        return None
    cap = sum(r["cap"] for r in rows)
    eq = sum(r["equity"] for r in rows)
    ret = (eq / cap - 1) if cap else 0.0
    base_sum = sum((r["base"] or 0) * r["cap"] for r in rows)
    exc = (eq - cap - base_sum) / cap if cap else 0.0
    cls = "pos" if ret > 0 else ("neg" if ret < 0 else "")
    ec = "pos" if exc > 0 else ("neg" if exc < 0 else "")
    parts = [
        f'<span><span class="k">策略</span> <span class="v">{len(rows)} 条</span></span>',
        '<span class="sep"></span>',
        f'<span><span class="k">合计收益</span> <span class="v {cls}">{ret*100:+.2f}%</span></span>',
        '<span class="sep"></span>',
        f'<span><span class="k">基线收益</span> <span class="v">{(base_sum/cap*100 if cap else 0):+.2f}%</span></span>',
        '<span class="sep"></span>',
        f'<span><span class="k">超额</span> <span class="v {ec}">{exc*100:+.2f}%</span></span>',
        '<span class="edge">基线 = 09-30 开盘价买入持有（指数点位）· 每户 10 万</span>',
    ]
    return {"key": POOL_KEY, "name": "底池 · 按策略看模拟盘表现",
            "universe": "底池", "dot": "#3f9c6b",
            "href": "paper/pool.html", "strip": "".join(parts),
            "main": {}, "bench": {}, "links": []}


def build() -> Path:
    items = discover()
    if not items:
        raise SystemExit("未发现任何策略看板（检查 index-strategy/ 下是否有 index.html）")
    items.sort(key=lambda it: _sort_key(it["key"]))

    for it in items:
        it["strip"] = _strip_html(it)

    # ★ 把 overview.html（一屏总览）也做成一个 Tab，用 iframe 内嵌 —— 与各策略看板同构。
    #   放在最前面并作为默认 Tab：打开工作台先看全局，再按需切到单个策略深看。
    ov = _overview_item(items)
    items = [ov] + items

    # ★ 模拟盘（paper.html）同样作为一个 Tab：放在总览之后、各策略之前。
    pp = _paper_item()
    if pp:
        items = [items[0], pp] + items[1:]

    # ★ 底池（pool.html）：按标的（策略所选指数）看模拟盘 + 基线超额。放在模拟盘之后。
    pl = _pool_item()
    if pl:
        head = items[:2] if pp else items[:1]
        items = head + [pl] + items[len(head):]

    # ---- Tab 栏 ----
    tabs = []
    for it in items:
        dot = it.get("dot") or "#d64541"
        tabs.append(
            f'<button class="tab" data-key="{it["key"]}" title="{it["name"]}">'
            f'<span class="dot" style="background:{dot}"></span>'
            f'{it["universe"]}</button>'
        )

    payload = json.dumps({"items": items}, ensure_ascii=False, separators=(",", ":"))
    payload = payload.replace("</", "<\\/")

    n_strat = len(items)

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>正式策略工作台</title>
<style>{CSS}</style>
</head>
<body>
  <div class="top">
    <div class="title-row">
      <div>
        <h1>正式策略工作台
          <span class="sub">{n_strat} 个正式策略　·　探针（研究阶段）见 <code>probe/</code></span>
        </h1>
      </div>
      <div class="hint">生成于 {datetime.now().strftime('%Y-%m-%d %H:%M')}　·　
        <a href="overview.html" style="color:var(--blue);text-decoration:none;font-weight:600">⇄ 一屏总览（信号 / 绩效）</a>　·　
        由 <code>build_dashboard.py</code> 自动汇总</div>
    </div>
    <div class="tabs">{''.join(tabs)}</div>
  </div>

  <div class="strip" id="strip"></div>

  <div class="body">
    <div class="frame-wrap" id="frameWrap"></div>
  </div>

<script>window.__DATA__={payload};</script>
<script>{JS}</script>
</body>
</html>
"""
    out = ROOT / "index.html"
    out.write_text(html, encoding="utf-8")
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只列出发现的看板")
    args = ap.parse_args()

    found = discover()
    found.sort(key=lambda it: _sort_key(it["key"]))
    print(f"发现 {len(found)} 个正式策略看板：")
    for it in found:
        print(f"  {it['key']:28s} {it['universe']:8s} {it['href']}")
        print(f"      {it['name']}")
    if not args.check:
        p = build()
        print(f"\n已生成: {p}")
