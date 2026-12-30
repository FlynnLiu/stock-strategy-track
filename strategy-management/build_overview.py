# -*- coding: utf-8 -*-
"""
build_overview.py —— 生成根目录「策略总览」overview.html
========================================================

与 `index.html`（Tab 工作台，逐个看单个策略的完整看板）互补：

| 页面 | 用途 |
| --- | --- |
| `index.html`    | **深看单个策略** —— 净值曲线、因子序列、事件明细；Tab 切换、iframe 惰性加载 |
| `overview.html` | **一屏看全部** —— 信号 / 仓位 / 信号理由 / 关键因子 / 绩效横向对比，不用点 Tab |

⚠️ 本文件**不重复实现策略发现逻辑**：`discover()` / `_sort_key()` / `EDGE_NOTES`
   全部 `from build_dashboard import ...`。改策略元信息的取数口径只改一处。

为什么要单独一页而不是给 index.html 加一屏
------------------------------------------
· index.html 每个 iframe 200KB+，且**惰性加载**（首次激活才请求）→ 无法「全部同时呈现」
· 汇总需要的是**跨策略横向对比**（谁持仓、谁刚出信号、谁的夏普最高），
  这与「单策略纵深」是两种信息形态，混在一页会互相拖累

本次新增的一列（index.html 没有的）：**「待执行」标记**
------------------------------------------------------------------
引擎口径是 `T 日收盘出信号 → T+1 开盘成交`，所以 `state.target_position`（目标）
与 `state.position`（已成交仓位）**可以合法地不相等**。
例如 2026-10-19 的中证500：`target=0`（已出 SELL）但 `position=1`（今天开盘才卖）。
只看 `position` 会误判成「还满仓」，只看 `target` 会误判成「早已空仓」。
→ 两者不等时本页显式标 **「待执行」**，并注明执行方向。

用法
----
    python build_overview.py          # 生成 overview.html
    python build_overview.py --check  # 只打印将进入表格的数据，不生成
"""

from __future__ import annotations

import argparse
import json
from datetime import date, datetime
from pathlib import Path

from build_dashboard import EDGE_NOTES, ROOT, _read_json, _sort_key, discover

#: 场景色（与 index.html 同一套变量，保证两页视觉一致）
CSS = """
*{box-sizing:border-box;margin:0;padding:0}
:root{
  --bg:#f5f6f8; --card:#fff; --line:#e4e7ec; --text:#1b2230; --muted:#6b7480;
  --red:#d64541; --red-soft:#fdeceb; --blue:#3b7dd8; --blue-soft:#eaf2fd;
  --amber:#d99414; --amber-soft:#fdf4e3; --green:#00a06b; --green-soft:#e8f7f1;
  --grey:#8b95a3; --grey-soft:#f0f2f5;
  --shadow:0 1px 2px rgba(16,24,40,.06),0 1px 3px rgba(16,24,40,.04);
}
body{background:var(--bg);color:var(--text);
  font:13px/1.55 -apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
  padding:0 0 28px}

/* ── 顶栏 ── */
.top{background:var(--card);border-bottom:1px solid var(--line);padding:14px 22px 12px;
  box-shadow:var(--shadow);position:sticky;top:0;z-index:20}
.title-row{display:flex;justify-content:space-between;align-items:baseline;gap:16px;flex-wrap:wrap}
h1{font-size:17px;font-weight:650;letter-spacing:.2px}
h1 .sub{color:var(--muted);font-size:12px;margin-left:10px;font-weight:400}
.hint{color:var(--muted);font-size:11.5px}
.hint a{color:var(--blue);text-decoration:none}
.hint a:hover{text-decoration:underline}

/* ── KPI ── */
.kpis{display:flex;gap:10px;flex-wrap:wrap;margin-top:12px}
.kpi{background:var(--grey-soft);border:1px solid var(--line);border-radius:8px;padding:7px 13px;min-width:96px}
.kpi .k{color:var(--muted);font-size:11px;display:block;margin-bottom:1px}
.kpi .v{font-size:15px;font-weight:650;font-variant-numeric:tabular-nums}
.kpi.warn{background:var(--amber-soft);border-color:#f0dcb0}
.kpi.warn .v{color:#8a5d00}
.kpi.act{background:var(--red-soft);border-color:#f8d4d2}
.kpi.act .v{color:var(--red)}

/* ── 工具条 ── */
.tools{display:flex;gap:8px;align-items:center;margin-top:11px;flex-wrap:wrap}
.chip{padding:4px 11px;border:1px solid var(--line);border-radius:999px;background:var(--card);
  color:var(--muted);font-size:12px;cursor:pointer;font-family:inherit;transition:all .12s}
.chip:hover{border-color:#cfd4dc;color:var(--text)}
.chip.on{background:var(--text);border-color:var(--text);color:#fff;font-weight:560}
input[type=search]{padding:5px 11px;border:1px solid var(--line);border-radius:999px;
  font-size:12px;font-family:inherit;background:var(--card);width:190px;outline:none}
input[type=search]:focus{border-color:#b9c6d8}

/* ── 表 ── */
.wrap{padding:14px 22px 0;overflow-x:auto}
table{border-collapse:separate;border-spacing:0;width:100%;background:var(--card);
  border:1px solid var(--line);border-radius:10px;box-shadow:var(--shadow);font-size:12.5px}
thead th{background:#fafbfc;border-bottom:1px solid var(--line);padding:6px 10px;
  font-weight:600;color:var(--muted);text-align:right;white-space:nowrap;font-size:11.5px}
thead tr:first-child th{border-bottom:1px solid var(--line);padding-bottom:4px;
  color:var(--text);font-size:11px;letter-spacing:.4px;text-transform:none}
thead tr:last-child th{padding-top:2px;padding-bottom:6px}
tbody td{padding:8px 10px;border-bottom:1px solid #f0f2f5;text-align:right;
  font-variant-numeric:tabular-nums;white-space:nowrap;vertical-align:middle}
tbody tr:last-child td{border-bottom:none}
tbody tr:hover td{background:#fbfcfd}
th.l,td.l{text-align:left}

/* 第一列吸顶 */
th.sticky,td.sticky{position:sticky;left:0;z-index:5;background:var(--card)}
thead th.sticky{background:#fafbfc;z-index:6}
tbody tr:hover td.sticky{background:#fbfcfd}
td.sticky{border-right:1px solid var(--line)}

/* 单元格内容 */
.uni{font-weight:620;font-size:13px}
.strat{color:var(--muted);font-size:11px;display:block;line-height:1.35;margin-top:1px}
.ver{display:inline-block;background:var(--grey-soft);color:var(--muted);border-radius:4px;
  padding:0 5px;font-size:10.5px;margin-left:5px;vertical-align:1px}

.pos{display:inline-block;padding:2px 9px;border-radius:5px;font-weight:600;font-size:12px}
.pos.full{background:var(--red-soft);color:var(--red)}
.pos.flat{background:var(--green-soft);color:#087a52}
.pos.pend{background:var(--amber-soft);color:#8a5d00}
.pendtag{display:block;font-size:10.5px;color:#8a5d00;margin-top:2px;font-weight:500}

.act{font-weight:650;font-size:12px}
.act.buy{color:var(--red)} .act.sell{color:#087a52}
.act-date{color:var(--muted);font-size:11px;display:block}
.ago{font-size:10.5px;color:var(--grey)}
.ago.now{color:var(--red);font-weight:650}

.reason{color:var(--muted);font-size:11.5px;max-width:280px;white-space:normal;line-height:1.45;text-align:left}
.facs{text-align:left;max-width:220px;white-space:normal;line-height:1.5}
.fac{display:inline-block;background:var(--blue-soft);color:#1e5aa8;border-radius:4px;
  padding:1px 6px;font-size:11px;margin:1px 3px 1px 0;font-variant-numeric:tabular-nums}
.fac b{font-weight:650}
.fac.miss{background:var(--amber-soft);color:#8a5d00}
.fac.miss b{color:#8a5d00}

.mono{font-variant-numeric:tabular-nums}
.g{color:var(--red)}   /* 涨/正 → 红（中国市场习惯） */
.r{color:var(--green)} /* 跌/负 → 绿 */
.n{color:var(--muted)}
.dd{color:#8a5d00}     /* 回撤单独用警示色：不适用涨红跌绿 */
.asof{font-size:11.5px} .asof.stale{color:#8a5d00;font-weight:650}

.lk a{color:var(--blue);text-decoration:none;font-size:11.5px}
.lk a:hover{text-decoration:underline}
.lk span{color:var(--line)}

.empty{padding:44px;text-align:center;color:var(--muted);font-size:13px}

/* ── 脚注 ── */
.foot{padding:14px 22px 0;color:var(--muted);font-size:11.5px;line-height:1.75;max-width:1180px}
.foot b{color:var(--text);font-weight:600}
.foot code{background:var(--grey-soft);padding:1px 5px;border-radius:4px;font-size:11px}
@media (max-width:820px){
  .top{padding:12px 14px 10px} .wrap{padding:12px 14px 0} .foot{padding:12px 14px 0}
  .reason,.facs{max-width:170px}
}
"""

JS = r"""
const D = window.__DATA__;
const rows = D.items;
let filter = 'all', q = '';

// 是否被 index.html 用 iframe 嵌着（嵌着时点行 = 切父页 Tab，而不是新开窗口）
const EMBEDDED = (function(){
  try{ return window.parent && window.parent !== window; }catch(e){ return false; }
})();

function openBoard(key, href){
  if(EMBEDDED){
    try{ window.parent.postMessage({type:'wb:open', key:key}, '*'); return; }catch(e){}
  }
  window.open(href, '_blank');
}

// 嵌在工作台里时，隐藏「→ 逐个策略看板」这个回跳链接（它就在外层）
if(EMBEDDED){
  const back = document.querySelector('.hint a[href="index.html"]');
  if(back) back.style.display = 'none';
  document.body.classList.add('embedded');
}

function ago(d){
  if(!d || d === '—') return {t:'—', n:9999};
  const t = Date.parse(d + 'T00:00:00');
  if(isNaN(t)) return {t:'—', n:9999};
  const n = Math.round((Date.parse(D.today + 'T00:00:00') - t) / 86400000);
  return {t: n === 0 ? '当日' : (n > 0 ? n + ' 天前' : '—'), n: n};
}

function match(r){
  if(q){
    const s = (r.universe + ' ' + r.name + ' ' + r.key).toLowerCase();
    if(s.indexOf(q.toLowerCase()) < 0) return false;
  }
  if(filter === 'full')  return r.target === 1;
  if(filter === 'flat')  return r.target === 0;
  if(filter === 'pend')  return r.pending;
  if(filter === 'today') return r.fresh;
  if(filter === 'stale') return !r.asof_ok;
  return true;
}

function cellFact(f){
  // 缺数优先：None/NaN 要显式写出来，不能留空白（否则会被读成「没有这条腿」）
  const v = f.v;
  if(v === null || v === undefined || (typeof v === 'number' && isNaN(v)))
    return '<span class="fac miss" title="' + (f.why || '当日无数据') + '">'
         + f.label + ' <b>缺数</b></span>';
  let s;
  if(Math.abs(v) >= 1e8) s = (v/1e8).toFixed(1) + '亿';
  else if(Math.abs(v) >= 1e4) s = (v/1e4).toFixed(0) + '万';
  else if(Math.abs(v) < 10 && !Number.isInteger(v)) s = v.toFixed(3);
  else s = v.toFixed(2);
  return '<span class="fac">' + f.label + ' <b>' + s + '</b></span>';
}

function render(){
  const tb = document.getElementById('tbody');
  const list = rows.filter(match);
  if(!list.length){
    tb.innerHTML = '<tr><td colspan="15"><div class="empty">没有符合条件的策略</div></td></tr>';
    document.getElementById('cnt').textContent = '0 / ' + rows.length;
    return;
  }
  tb.innerHTML = list.map(r => {
    const a = ago(r.event && r.event.date);
    const pcls = r.pending ? 'pend' : (r.target === 1 ? 'full' : 'flat');
    const ptag = r.pending
      ? '<span class="pos ' + pcls + '">' + r.plabel + '</span>'
        + '<span class="pendtag">待执行 · ' + r.pend_note + '</span>'
      : '<span class="pos ' + pcls + '">' + r.plabel + '</span>';
    const actHtml = r.event
      ? '<span class="act ' + (r.event.action === 'BUY' ? 'buy' : 'sell') + '">' + r.event.action + '</span>'
        + '<span class="act-date">' + r.event.date + '</span>'
        + '<span class="ago' + (a.n === 0 ? ' now' : '') + '">' + a.t + '</span>'
      : '<span class="n">—</span>';
    const sgn = v => v > 0 ? 'g' : (v < 0 ? 'r' : 'n');
    const pct = (v, cls) => v === null || v === undefined || isNaN(v)
      ? '<span class="n">—</span>'
      : '<span class="' + (cls || sgn(v)) + '">' + (v*100).toFixed(2) + '%</span>';
    const num = (v, d, cls) => v === null || v === undefined || isNaN(v)
      ? '<span class="n">—</span>' : '<span class="' + (cls || '') + '">' + v.toFixed(d) + '</span>';

    return '<tr data-key="' + r.key + '">'
      + '<td class="l sticky"><span class="uni">' + r.universe + '</span>'
        + '<span class="strat">' + r.short + '</span></td>'
      + '<td class="l">' + ptag + '</td>'
      + '<td>' + actHtml + '</td>'
      + '<td class="l"><div class="reason">' + (r.reason || '<span class="n">—</span>') + '</div></td>'
      + '<td class="l"><div class="facs">' + (r.factors.length
          ? r.factors.map(f => cellFact(f)).join('') : '<span class="n">—</span>') + '</div></td>'
      + '<td class="asof' + (r.asof_ok ? '' : ' stale') + '">' + r.asof + '</td>'
      + '<td>' + pct(r.ann) + '</td>'
      + '<td>' + pct(r.excess) + '</td>'
      + '<td>' + num(r.sharpe, 3) + '</td>'
      + '<td>' + pct(r.mdd, 'dd') + '</td>'
      + '<td>' + num(r.calmar, 2) + '</td>'
      + '<td>' + pct(r.hold, 'n') + '</td>'
      + '<td>' + (r.turn == null ? '<span class="n">—</span>' : r.turn) + '</td>'
      + '<td>' + num(r.nav, 4) + '</td>'
      + '<td class="lk">' + r.links.map(l =>
          l.inner
            ? '<a href="' + l.href + '" data-inner="1" data-key="' + r.key + '">' + l.label + '</a>'
            : '<a href="' + l.href + '" target="_blank">' + l.label + '</a>').join('<span> · </span>') + '</td>'
      + '</tr>';
  }).join('');
  document.getElementById('cnt').textContent = list.length + ' / ' + rows.length;
}

document.querySelectorAll('.chip').forEach(c => c.addEventListener('click', () => {
  document.querySelectorAll('.chip').forEach(x => x.classList.remove('on'));
  c.classList.add('on');
  filter = c.dataset.f;
  render();
}));
document.getElementById('q').addEventListener('input', e => { q = e.target.value.trim(); render(); });

// 点整行跳看板（体检/追踪等外链除外）
document.getElementById('tbody').addEventListener('click', e => {
  const a = e.target.closest('a');
  if(a){
    // 「看板」这条在嵌入时切父页 Tab，其它（体检/追踪 .md）仍新开窗口
    if(a.dataset.inner && a.dataset.key){
      e.preventDefault();
      openBoard(a.dataset.key, a.getAttribute('href'));
    }
    return;
  }
  const tr = e.target.closest('tr[data-key]');
  if(!tr) return;
  const r = rows.find(x => x.key === tr.dataset.key);
  if(r) openBoard(r.key, r.href);
});

render();
"""


# ==========================================================================
# 取数：在 discover() 的基础上补 state.json / 信号 / 因子快照
# ==========================================================================
def _short_name(cfg: dict, key: str, dup: bool) -> str:
    """策略短名。同标的多个策略时去掉公共前缀，只留区分部分。"""
    name = cfg.get("name") or key
    # 形如「中证1000 · 放量择时策略」→ 取「·」后的部分
    tail = name.split("·")[-1].strip() if "·" in name else name
    tail = tail.replace("择时策略", "").strip()
    return tail or name


def _key_factors(cfg: dict, state: dict, limit: int = 3) -> list[dict]:
    """挑出「规则里真正用到的因子」，按 state_factors 的 label 展示。

    为什么不直接把 state_factors 全列出来：那是看板的调试快照（含合约代码、
    剩余天数这类运维字段），汇总页要的是「这条信号靠什么触发」。

    ⚠️ 值为 None/NaN 的因子**必须保留**并标「缺数」，不能过滤掉：
    某个腿当天没数据 = 该腿按「不触发」处理，这是**信息**，不是缺陷。
    当天多个策略的 ETF 换手率同时缺数，往往说明新源缺该字段（东财被拒 → 新浪无换手率）。
    """
    used: list[str] = []
    for r in (cfg.get("signals") or {}).get("rules") or []:
        for c in r.get("conditions") or []:
            f = c.get("factor")
            if f and f not in used:
                used.append(f)

    labels = {sf.get("key"): sf.get("label") or sf.get("key")
              for sf in (cfg.get("tracking") or {}).get("state_factors") or []}

    def miss_reason(f: str) -> str:
        if "margin" in f or "short_ratio" in f:
            return "两融披露滞后（通常 1~2 个交易日）"
        if "etf_turnover" in f or "turnover" in f:
            return "当日 ETF 换手率缺字段（东财被拒回退新浪时无此列）"
        return "当日无数据"

    out = []
    # 先放规则因子（保持 rules 顺序），再补同族的分位因子
    for f in used:
        if f in state:
            out.append({"label": labels.get(f, f), "v": state.get(f),
                        "why": miss_reason(f)})
    if len(out) < limit:
        for sf in (cfg.get("tracking") or {}).get("state_factors") or []:
            k = sf.get("key")
            if k in state and k not in used and k != "index_close":
                out.append({"label": sf.get("label") or k, "v": state.get(k),
                            "why": miss_reason(k)})
            if len(out) >= limit:
                break
    return out[:limit]


def _is_missing(v) -> bool:
    if v is None:
        return True
    try:
        return float(v) != float(v)          # NaN
    except (TypeError, ValueError):
        return False


def collect() -> list[dict]:
    items = discover()
    items.sort(key=lambda it: _sort_key(it["key"]))

    # 同标的有多个策略时，短名才需要区分
    from collections import Counter
    dup = Counter(it["universe"] for it in items)

    rows = []
    for it in items:
        d = ROOT / "index-strategy" / it["key"]
        cfg = _read_json(d / "config.json")
        state = _read_json(d / "data" / "state.json")
        met = _read_json(d / "data" / "metrics.json")

        st = met.get("strategy") or {}
        bench = met.get("benchmark_buyhold") or {}
        bt = met.get("backtest") or {}

        ann = st.get("年化收益")
        bann = bench.get("年化收益")
        excess = (ann - bann) if (ann is not None and bann is not None) else None

        target = state.get("target_position")
        held = state.get("position")
        # 引擎口径 T+1：目标与已成交仓位可以合法地不等
        pending = (target is not None and held is not None
                   and abs(float(target) - float(held)) > 1e-9)
        if pending:
            pend_note = ("已出信号，下一交易日开盘成交" if target is not None and target > held
                         else "已出信号，下一交易日开盘离场")

        ev = state.get("last_event") or {}
        asof = state.get("as_of") or bt.get("end") or "—"
        factors = _key_factors(cfg, state)

        rows.append({
            "key": it["key"],
            "name": it["name"],
            "short": _short_name(cfg, it["key"], dup[it["universe"]] > 1),
            "universe": it["universe"],
            "version": it.get("version", "—"),
            "href": it["href"],
            "as_of": asof,
            "asof_ok": True,          # 稍后统一校正
            "target": target,
            "held": held,
            "plabel": state.get("target_position_label") or "—",
            "pending": pending,
            "pend_note": pend_note if pending else "",
            "event": ev or None,
            "reason": ev.get("reason") or "",
            "fresh": False,           # 稍后统一校正
            "factors": factors,
            "has_miss": any(_is_missing(f["v"]) for f in factors),
            "ann": ann,
            "excess": excess,
            "sharpe": st.get("夏普比率"),
            "mdd": st.get("最大回撤"),
            "calmar": st.get("卡玛比率"),
            "hold": st.get("持仓天数占比"),
            "turn": st.get("换手次数"),
            "nav": state.get("nav"),
            "start": bt.get("start"),
            "end": bt.get("end"),
            "note": EDGE_NOTES.get(it["key"], ""),
            "links": [
                {"label": "看板", "href": it["href"], "inner": True},
                {"label": "体检", "href": f"index-strategy/{it['key']}/VALIDATION.md"},
                {"label": "追踪", "href": f"index-strategy/{it['key']}/TRACKING.md"},
            ],
        })

    # ---- 统一校正「数据日是否落后」与「是否当日新信号」 ----
    dates = [r["as_of"] for r in rows if r["as_of"] and r["as_of"] != "—"]
    latest = max(dates) if dates else "—"
    for r in rows:
        r["asof_ok"] = (r["as_of"] == latest)
        ev_d = (r["event"] or {}).get("date")
        r["fresh"] = bool(ev_d and ev_d == r["as_of"])
    return rows, latest


# ==========================================================================
# 生成
# ==========================================================================
def _kpis(rows: list[dict], latest: str) -> str:
    n = len(rows)
    full = sum(1 for r in rows if r["target"] and float(r["target"]) > 0)
    flat = sum(1 for r in rows if r["target"] is not None and abs(float(r["target"])) < 1e-9)
    fresh = [r for r in rows if r["fresh"]]
    pend = [r for r in rows if r["pending"]]
    stale = [r for r in rows if not r["asof_ok"]]

    out = [
        f'<div class="kpi"><span class="k">数据日</span><span class="v">{latest}</span></div>',
        f'<div class="kpi"><span class="k">正式策略</span><span class="v">{n}</span></div>',
        f'<div class="kpi"><span class="k">持仓 / 空仓</span><span class="v">{full} / {flat}</span></div>',
    ]
    if fresh:
        names = "、".join(r["universe"] for r in fresh)
        out.append(f'<div class="kpi act"><span class="k">当日新信号</span>'
                   f'<span class="v">{len(fresh)}</span></div>')
        out.append(f'<div class="kpi act"><span class="k">新信号</span>'
                   f'<span class="v" style="font-size:12px;font-weight:600">{names}</span></div>')
    else:
        out.append('<div class="kpi"><span class="k">当日新信号</span><span class="v">无</span></div>')
    if pend:
        out.append(f'<div class="kpi warn"><span class="k">待执行</span>'
                   f'<span class="v">{len(pend)}</span></div>')
    miss = [r for r in rows if r["has_miss"]]
    if miss:
        out.append(f'<div class="kpi warn"><span class="k">因子缺数</span>'
                   f'<span class="v">{len(miss)}</span></div>')
    if stale:
        out.append(f'<div class="kpi warn"><span class="k">数据日落后</span>'
                   f'<span class="v">{len(stale)}</span></div>')
    return "".join(out)


def build() -> Path:
    rows, latest = collect()
    if not rows:
        raise SystemExit("未发现任何正式策略（检查 index-strategy/ 下是否有 index.html）")

    today = date.today().isoformat()
    payload = json.dumps({"items": rows, "today": today, "latest": latest},
                         ensure_ascii=False, separators=(",", ":"))
    payload = payload.replace("</", "<\\/")

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>策略总览 · 信号与绩效一屏</title>
<style>{CSS}</style>
</head>
<body>
  <div class="top">
    <div class="title-row">
      <div>
        <h1>策略总览
          <span class="sub">信号 · 仓位 · 因子 · 绩效　一屏横向对比</span>
        </h1>
      </div>
      <div class="hint">
        生成于 {datetime.now().strftime('%Y-%m-%d %H:%M')}　·　
        <a href="index.html">→ 逐个策略看板（工作台）</a>
      </div>
    </div>
    <div class="kpis">{_kpis(rows, latest)}</div>
    <div class="tools">
      <button class="chip on" data-f="all">全部 <span id="cnt"></span></button>
      <button class="chip" data-f="full">持仓</button>
      <button class="chip" data-f="flat">空仓</button>
      <button class="chip" data-f="today">当日新信号</button>
      <button class="chip" data-f="pend">待执行</button>
      <button class="chip" data-f="stale">数据日落后</button>
      <input type="search" id="q" placeholder="搜索标的 / 策略名…">
    </div>
  </div>

  <div class="wrap">
    <table>
      <thead>
        <tr>
          <th class="l sticky" rowspan="2">标的 / 策略</th>
          <th colspan="5" style="text-align:center;border-left:1px solid var(--line)">信　号</th>
          <th colspan="7" style="text-align:center;border-left:1px solid var(--line)">绩　效（回测区间内）</th>
          <th rowspan="2" style="border-left:1px solid var(--line)">净值</th>
          <th class="l" rowspan="2">链接</th>
        </tr>
        <tr>
          <th style="border-left:1px solid var(--line)">目标仓位</th>
          <th>最近信号</th>
          <th class="l">信号理由</th>
          <th class="l">关键因子</th>
          <th>数据日</th>
          <th style="border-left:1px solid var(--line)">年化</th>
          <th>超额</th>
          <th>夏普</th>
          <th>最大回撤</th>
          <th>卡玛</th>
          <th>持仓</th>
          <th>换手</th>
        </tr>
      </thead>
      <tbody id="tbody"></tbody>
    </table>
  </div>

  <div class="foot">
    <b>怎么读这张表</b><br>
    · <b>目标仓位 vs 待执行</b>：引擎口径是 <code>T 日收盘出信号 → T+1 开盘成交</code>，
      所以「目标仓位」与「已成交仓位」可以合法地不相等。两者不等时标 <b>待执行</b>
      —— 此时<b>决策已定、交易未落</b>，别读成「还满仓 / 已经空仓」。<br>
    · <b>关键因子</b>：只列该策略<b>规则里真正用到的</b>因子当前值（不是调试快照）。
      分位类因子取值 0~1，与配置里的阈值直接可比。<br>
    · <b>绩效</b>：均为各自 <b>回测区间内</b>的毛收益（<code>cost_bps=0</code>，项目标准口径）。
      各策略区间不同，<b>横比绩效前先看「数据日」是否同一天</b>；成本敏感性见各自
      <code>VALIDATION.md</code> 第 ⑧ 项。<br>
    · <b>颜色</b>：涨/正 → 红、跌/负 → 绿（中国市场习惯）；<b>最大回撤单独用琥珀色</b>
      （回撤不是「跌」，不该用绿色）。<br>
    · 点整行 → 打开该策略完整看板；<b>信号理由</b>来自 <code>data/state.json</code> 的
      <code>last_event.reason</code>，与看板事件明细同源。
  </div>

<script>window.__DATA__={payload};</script>
<script>{JS}</script>
</body>
</html>
"""
    out = ROOT / "overview.html"
    out.write_text(html, encoding="utf-8")
    return out


def _fmt_fac(f: dict) -> str:
    """终端里的因子格式（与页面 cellFact 保持一致）。"""
    v = f["v"]
    if _is_missing(v):
        return f"{f['label']}=缺数"
    try:
        v = float(v)
    except (TypeError, ValueError):
        return f"{f['label']}={v}"
    if abs(v) >= 1e8:
        return f"{f['label']}={v/1e8:.1f}亿"
    if abs(v) >= 1e4:
        return f"{f['label']}={v/1e4:.0f}万"
    if abs(v) < 10 and not float(v).is_integer():
        return f"{f['label']}={v:.3f}"
    return f"{f['label']}={v:.2f}"


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只打印将进入表格的数据")
    args = ap.parse_args()

    rows, latest = collect()
    print(f"数据日 {latest}　共 {len(rows)} 个正式策略\n")
    hdr = f"{'标的':10s} {'策略':22s} {'仓位':8s} {'最近信号':19s} {'数据日':11s} {'年化':>8s} {'夏普':>6s}"
    print(hdr)
    print("-" * len(hdr))
    for r in rows:
        ev = r["event"] or {}
        evs = f"{ev.get('date','—')} {ev.get('action','')}"
        flag = " ★当日" if r["fresh"] else (" ⚠待执行" if r["pending"] else "")
        if not r["asof_ok"]:
            flag += " ⚠数据日落后"
        if r["has_miss"]:
            flag += " ⚠因子缺数"
        ann = f"{r['ann']*100:.2f}%" if r["ann"] is not None else "—"
        sh = f"{r['sharpe']:.3f}" if r["sharpe"] is not None else "—"
        print(f"{r['universe']:10s} {r['short'][:20]:22s} {r['plabel']:8s} {evs:19s} "
              f"{r['as_of']:11s} {ann:>8s} {sh:>6s}{flag}")
        print("           因子: " + "  ".join(_fmt_fac(f) for f in r["factors"]))
    if not args.check:
        p = build()
        print(f"\n已生成: {p}")
