#!/usr/bin/env python3
"""strategy-management · 底池页（`paper/pool.html`）

按 **策略维度**（= 每个策略所选的宽基指数）看模拟盘表现 + 相对基线的超额。

用户要求（2026-12-03）：
> 策略追踪同样增加底池子 tab；按标的维度显示策略模拟仓表现。

基线口径（**9-30 开盘价**买入持有不动；与各模块「vs 买入持有」同一套价口径）：
    **9-30 开盘价**买入持有不动。用指数点位、不用 ETF 价 —— 因为本模块账本
    `equity.csv` 的 close 就是指数点位（科创50 = 1530.006 这种），
    shares 是「份」而非股。换 ETF 价会让「实际」与「基线」不在同一条价格线上
    （实测科创50 9-30 开盘 1576.5 / 收盘 1530.0，差 3%）。

三列核心口径：
    · 策略收益 = summary.json 的 total_return（10 万本金，与 paper 页一致）
    · 基线收益 = 现指数 ÷ 9-30 开盘 − 1
    · 超额       = 策略收益 − 基线收益

用法：
    python build_pool.py            # 生成 paper/pool.html
（`build_dashboard.py` 会把它登记成一个 Tab；`update_all.py all` 里也会顺带调用。）
"""
from __future__ import annotations

import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PAPER = ROOT / "paper"
OUT = PAPER / "pool.html"
BASE_DATE = "2026-09-30"


def _read_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:                                # noqa: BLE001
        return {}


def _rows(p: Path) -> list[dict]:
    try:
        with p.open(encoding="utf-8") as f:
            return list(csv.DictReader(f))
    except Exception:                                # noqa: BLE001
        return []


def _panel_open(sid: str, date: str) -> float | None:
    """该策略 config 指向的 panel csv 里 `index_open`（不写死市场→文件映射）"""
    cfg = _read_json(ROOT / "index-strategy" / sid / "config.json")
    rel = (cfg.get("data") or {}).get("panel")
    if not rel:
        return None
    p = (ROOT / "index-strategy" / sid / rel).resolve()
    for r in _rows(p):
        if str(r.get("date"))[:10] == date:
            try:
                return float(r["index_open"])
            except (TypeError, ValueError):
                return None
    return None


def _f(v) -> float | None:
    try:
        if v is None or v == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def monthly_tables(rows: list[dict]):
    """按月汇总：返回 (months, per_strategy, pool)。

    月收益 = 当月末权益 / 上月末权益 − 1；首个统计月起点 = 9-30 初始本金
    （与基线「9-30 开盘价买入持有」同起点）。基线用 equity.csv 的 benchmark
    （指数点位）按同法计算。缺失月份沿用上月末（收益 0）。
    """
    months = sorted({
        str(x.get("date") or "")[:7]
        for r in rows for x in (r.get("equity_rows") or [])
        if str(x.get("date") or "")[:10] > BASE_DATE
    })
    per: dict[str, dict] = {}
    for r in rows:
        me: dict[str, dict] = {}
        for x in (r.get("equity_rows") or []):
            d = str(x.get("date") or "")[:10]
            if len(d) >= 7:
                me[d[:7]] = x
        cap = r["cap"]
        prev_eq = prev_bm = cap
        series: dict[str, dict] = {}
        for m in months:
            x = me.get(m)
            if x is not None:
                eqv = _f(x.get("equity"))
                bmv = _f(x.get("benchmark"))
                eqv = prev_eq if eqv is None else eqv
                bmv = prev_bm if bmv is None else bmv
                d = str(x.get("date") or "")[:10]
            else:
                eqv, bmv, d = prev_eq, prev_bm, None
            ret = (eqv / prev_eq - 1) if prev_eq else 0.0
            base = (bmv / prev_bm - 1) if prev_bm else 0.0
            series[m] = {
                "ret": ret, "base": base, "excess": ret - base,
                "pnl": eqv - prev_eq, "base_pnl": bmv - prev_bm,
                "excess_amt": (eqv - prev_eq) - (bmv - prev_bm),
                "equity": eqv, "benchmark": bmv, "date": d,
            }
            prev_eq, prev_bm = eqv, bmv
        per[r["sid"]] = series

    pool: dict[str, dict] = {}
    for m in months:
        start_eq = sum(per[r["sid"]][m]["equity"] - per[r["sid"]][m]["pnl"] for r in rows)
        end_eq = sum(per[r["sid"]][m]["equity"] for r in rows)
        start_bm = sum(per[r["sid"]][m]["benchmark"] - per[r["sid"]][m]["base_pnl"] for r in rows)
        end_bm = sum(per[r["sid"]][m]["benchmark"] for r in rows)
        ret = (end_eq / start_eq - 1) if start_eq else 0.0
        base = (end_bm / start_bm - 1) if start_bm else 0.0
        pool[m] = {
            "ret": ret, "base": base, "excess": ret - base,
            "pnl": end_eq - start_eq, "excess_amt": (end_eq - start_eq) - (end_bm - start_bm),
            "equity": end_eq,
            "date": max((per[r["sid"]][m]["date"] or "" for r in rows), default=""),
        }
    return months, per, pool


def collect() -> list[dict]:
    out: list[dict] = []
    for d in sorted(PAPER.iterdir()):
        if not d.is_dir() or d.name.startswith("_"):
            continue
        sm = _read_json(d / "summary.json")
        if not sm:
            continue
        sid = sm.get("strategy") or d.name
        cfg = _read_json(ROOT / "index-strategy" / sid / "config.json")
        uni = (cfg.get("universe") or {})
        eq = _rows(d / "equity.csv")
        last = eq[-1] if eq else {}
        try:
            close = float(last.get("close") or 0)
        except (TypeError, ValueError):
            close = 0.0
        p0 = _panel_open(sid, BASE_DATE)
        ret = float(sm.get("total_return") or 0)
        base = (close / p0 - 1) if (p0 and close) else None
        cap = float(sm.get("initial_capital") or 100000)
        out.append({
            "sid": sid,
            "name": uni.get("name") or sid,
            "symbol": uni.get("symbol") or "",
            "strategy_name": sm.get("name") or sid,
            "cap": cap,
            "equity": float(sm.get("equity") or cap),
            "ret": ret,
            "base": base,
            "excess": (ret - base) if base is not None else None,
            "p0": p0,
            "close": close or None,
            "pos": float(sm.get("current_position") or 0),
            "target": float(sm.get("target_position") or 0),
            "mdd": float(sm.get("max_drawdown") or 0),
            "n_trades": int(sm.get("n_trades") or 0),
            "as_of": sm.get("as_of") or "",
            "signal_as_of": sm.get("signal_as_of") or "",
            "equity_rows": eq,
        })
    out.sort(key=lambda r: -(r["excess"] if r["excess"] is not None else -9e18))
    return out


CSS = """
*{margin:0;padding:0;box-sizing:border-box}
body{background:#f6f8fb;color:#1f2937;font-size:12.5px;line-height:1.5;
  font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif;
  padding:12px 14px 30px}
:root{--panel:#fff;--line:#e3e8ef;--sec:#5b6b7f;--muted:#97a3b4;--blue:#185FA5;
  --red:#d64541;--green:#12864a}
.up{color:var(--red)}.dn{color:var(--green)}.muted{color:var(--muted)}
.box{background:var(--panel);border:1px solid var(--line);border-radius:10px;
  padding:11px 14px;margin-bottom:10px}
h2{font-size:14px;font-weight:700;margin-bottom:3px}
.sub{font-size:11px;color:var(--muted);margin-bottom:9px}
.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:9px;margin-bottom:10px}
.kpi{background:#fbfcfe;border:1px solid var(--line);border-radius:8px;padding:8px 11px}
.kl{font-size:10.5px;color:var(--muted)}
.kv{font-size:17px;font-weight:700;margin-top:2px;font-variant-numeric:tabular-nums}
.kv.up{color:var(--red)}.kv.dn{color:var(--green)}
.kn{font-size:10px;color:var(--muted);margin-top:1px}
table{width:100%;border-collapse:collapse;font-size:12px;font-variant-numeric:tabular-nums}
th{text-align:left;font-weight:600;color:var(--sec);padding:6px 7px;font-size:10.5px;
  border-bottom:1px solid var(--line);background:#fbfcfe;white-space:nowrap}
th.num,td.num{text-align:right}
td{padding:5px 7px;border-bottom:1px solid #f2f5f9}
tr:last-child td{border-bottom:none}
tr.tot td{border-top:2px solid var(--line);font-weight:700;background:#fcfdff}
.nm{font-weight:600;white-space:nowrap}
.cd{font-size:10px;color:var(--muted);margin-left:5px}
.tag{display:inline-block;font-size:10px;line-height:1.6;padding:0 6px;border-radius:4px;
  border:1px solid transparent}
.tag.red{background:#fdeceb;color:#a8342f;border-color:#f6d5d2}
.tag.gray{background:#f4f6f9;color:#7b8798;border-color:#e6eaf0}
.tag.blue{background:#eef4fd;color:#1c4f88;border-color:#d6e4f8}
.note{font-size:10.5px;color:var(--muted);line-height:1.8;margin-top:9px;
  padding-top:8px;border-top:1px dashed var(--line)}
.note b{color:var(--sec)}
h3{font-size:12.5px;font-weight:700;margin:14px 0 6px;color:#1f2937}
.scroll{overflow-x:auto}
table.monthly{min-width:700px}
table.matrix{min-width:840px}
td.mo{font-weight:600;white-space:nowrap}
.mo .star{color:var(--muted);font-weight:400;margin-left:2px}
td.amt{white-space:nowrap}
@media (max-width:1000px){.kpis{grid-template-columns:1fr}}
"""


def _pct(v, d=2):
    return "—" if v is None else f"{v*100:+.{d}f}%"


def _cls(v):
    if v is None:
        return ""
    return "up" if v > 0 else ("dn" if v < 0 else "")


def build() -> Path:
    rows = collect()
    if not rows:
        OUT.write_text("<html><body>无策略摘要（先跑 paper_sync.py）</body></html>",
                       encoding="utf-8")
        return OUT

    cap = sum(r["cap"] for r in rows)
    eq = sum(r["equity"] for r in rows)
    ret = (eq / cap - 1) if cap else 0.0
    base_sum = sum((r["base"] or 0) * r["cap"] for r in rows)
    base_ret = (base_sum / cap) if cap else 0.0
    excess_amt = (eq - cap) - base_sum
    excess_ret = (excess_amt / cap) if cap else 0.0
    hold = sum(1 for r in rows if r["pos"] > 0)
    miss = [r["name"] for r in rows if r["base"] is None]

    kpi = f"""<div class="kpis">
  <div class="kpi"><div class="kl">合计权益</div>
    <div class="kv">{eq:,.0f}</div>
    <div class="kn">本金 {cap:,.0f} · {len(rows)} 条策略</div></div>
  <div class="kpi"><div class="kl">策略收益</div>
    <div class="kv {_cls(ret)}">{_pct(ret)}</div>
    <div class="kn">金额 {eq-cap:+,.0f}</div></div>
  <div class="kpi"><div class="kl">基线（{BASE_DATE} 开盘买入持有）</div>
    <div class="kv {_cls(base_ret)}">{_pct(base_ret)}</div>
    <div class="kn">金额 {base_sum:+,.0f}（按指数点位）</div></div>
  <div class="kpi"><div class="kl">超额</div>
    <div class="kv {_cls(excess_ret)}">{_pct(excess_ret)}</div>
    <div class="kn">金额 {excess_amt:+,.0f} · 持仓 {hold}/{len(rows)}</div></div>
</div>"""

    body = ""
    for r in rows:
        ptag = ('<span class="tag red">满仓</span>' if r["pos"] >= 0.99
                else ('<span class="tag gray">空仓</span>' if not r["pos"]
                      else f'<span class="tag blue">{r["pos"]*100:.0f}%</span>'))
        body += f'''<tr>
  <td class="nm">{r["name"]}<span class="cd">{r["symbol"]}</span></td>
  <td class="muted">{r["strategy_name"]}</td>
  <td>{ptag}</td>
  <td class="num {_cls(r["ret"])}">{_pct(r["ret"])}</td>
  <td class="num">{f'{r["p0"]:,.2f}' if r["p0"] else "—"}</td>
  <td class="num">{f'{r["close"]:,.2f}' if r["close"] else "—"}</td>
  <td class="num {_cls(r["base"])}">{_pct(r["base"])}</td>
  <td class="num {_cls(r["excess"])}">{_pct(r["excess"])}</td>
  <td class="num {_cls(r["mdd"])}">{_pct(r["mdd"])}</td>
  <td class="num">{r["n_trades"]}</td>
  <td class="num muted">{r["as_of"][5:] or "—"}</td>
</tr>'''

    tot = f'''<tr class="tot">
  <td>合计</td><td></td><td></td>
  <td class="num {_cls(ret)}">{_pct(ret)}</td><td></td><td></td>
  <td class="num {_cls(base_ret)}">{_pct(base_ret)}</td>
  <td class="num {_cls(excess_ret)}">{_pct(excess_ret)}</td>
  <td></td><td class="num">{sum(r["n_trades"] for r in rows)}</td><td></td>
</tr>'''

    warn = (f'<div class="note">⚠ 缺基线价：{"、".join(miss)}</div>' if miss else "")

    # ---- 按月汇总（底池合计 + 各策略月度收益） ----
    months, per, pool = monthly_tables(rows)
    monthly_box = ""
    if months:
        last_m = months[-1]
        last_d = pool[last_m].get("date") or ""
        mrows = ""
        for idx, m in enumerate(months):
            pm = pool[m]
            star = '<span class="star">*</span>' if idx == len(months) - 1 else ""
            mrows += f'''<tr>
  <td class="mo">{m}{star}</td>
  <td class="num {_cls(pm["ret"])}">{_pct(pm["ret"])}</td>
  <td class="num {_cls(pm["base"])}">{_pct(pm["base"])}</td>
  <td class="num {_cls(pm["excess"])}">{_pct(pm["excess"])}</td>
  <td class="num amt {_cls(pm["pnl"])}">{pm["pnl"]:+,.0f}</td>
  <td class="num amt {_cls(pm["excess_amt"])}">{pm["excess_amt"]:+,.0f}</td>
  <td class="num">{pm["equity"]:,.0f}</td>
</tr>'''
        mtot = f'''<tr class="tot">
  <td>累计（复利）</td>
  <td class="num {_cls(ret)}">{_pct(ret)}</td>
  <td class="num {_cls(base_ret)}">{_pct(base_ret)}</td>
  <td class="num {_cls(excess_ret)}">{_pct(excess_ret)}</td>
  <td class="num amt">{eq-cap:+,.0f}</td>
  <td class="num amt">{excess_amt:+,.0f}</td>
  <td class="num">{eq:,.0f}</td>
</tr>'''

        head_cells = "".join(f'<th class="num">{r["name"]}</th>' for r in rows)
        mtx_rows = ""
        for idx, m in enumerate(months):
            star = '<span class="star">*</span>' if idx == len(months) - 1 else ""
            pm = pool[m]
            cells = "".join(
                f'<td class="num {_cls(per[r["sid"]][m]["ret"])}">{_pct(per[r["sid"]][m]["ret"])}</td>'
                for r in rows
            )
            mtx_rows += f'''<tr>
  <td class="mo">{m}{star}</td>{cells}
  <td class="num {_cls(pm["ret"])}"><b>{_pct(pm["ret"])}</b></td>
  <td class="num {_cls(pm["base"])}">{_pct(pm["base"])}</td>
  <td class="num {_cls(pm["excess"])}">{_pct(pm["excess"])}</td>
</tr>'''
        mtx_tot = f'''<tr class="tot">
  <td>累计（复利）</td>''' + "".join(
            f'<td class="num {_cls(r["ret"])}">{_pct(r["ret"])}</td>' for r in rows
        ) + f'''
  <td class="num {_cls(ret)}">{_pct(ret)}</td>
  <td class="num {_cls(base_ret)}">{_pct(base_ret)}</td>
  <td class="num {_cls(excess_ret)}">{_pct(excess_ret)}</td>
</tr>'''

        monthly_box = f'''<div class="box">
  <h2>按月收益汇总</h2>
  <div class="sub">月收益 = 当月末权益 / 上月末权益 − 1；首个统计月起点 = {BASE_DATE} 初始本金，
    与基线「{BASE_DATE} 开盘价买入持有」同起点；底池月度合计按 6 户权益加总计算（权益加权）</div>
  <div class="scroll"><table class="monthly">
    <thead><tr><th>月份</th>
      <th class="num">策略收益</th><th class="num">基线收益</th><th class="num">超额</th>
      <th class="num">策略盈亏（元）</th><th class="num">超额金额（元）</th>
      <th class="num">月末合计权益</th></tr></thead>
    <tbody>{mrows}{mtot}</tbody>
  </table></div>
  <h3>各策略月度收益</h3>
  <div class="scroll"><table class="matrix">
    <thead><tr><th>月份</th>{head_cells}
      <th class="num">底池合计</th><th class="num">基线</th><th class="num">超额</th></tr></thead>
    <tbody>{mtx_rows}{mtx_tot}</tbody>
  </table></div>
  <div class="note">
    · <b>带 * 为最新月份（月内至今，截至 {last_d[5:] or "最新数据日"}）</b>，未满整月；此前月份为完整自然月。<br>
    · 月收益与累计收益是复利关系：各月 (1+月收益) 连乘 − 1 ≈ 累计收益；
      「累计（复利）」行直接取期末权益 ÷ 初始本金 − 1，与上方合计口径一致。<br>
    · 基线月收益用 <code>equity.csv</code> 的 <code>benchmark</code>（指数点位，9-30 开盘 = 100,000）按同法计算；
      超额 = 策略月收益 − 基线月收益，超额金额 = 策略盈亏 − 基线盈亏。
  </div>
</div>'''

    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>底池 · 按策略看模拟盘</title><style>{CSS}</style></head><body>
<div class="box">
  <h2>底池 · 按策略看模拟盘表现</h2>
  <div class="sub">基线 = {BASE_DATE} <b>开盘价</b>买入持有不动（用<b>指数点位</b>，与账本同口径）；
    每户本金 {rows[0]["cap"]:,.0f}；超额 = 策略收益 − 基线收益</div>
  {kpi}
  <table>
    <thead><tr><th>标的（指数）</th><th>策略</th><th>仓位</th>
      <th class="num">策略收益</th><th class="num">{BASE_DATE[5:]} 开盘</th>
      <th class="num">现指数</th><th class="num">基线收益</th>
      <th class="num">超额</th><th class="num">最大回撤</th>
      <th class="num">成交</th><th class="num">数据日</th></tr></thead>
    <tbody>{body}{tot}</tbody>
  </table>
  <div class="note">
    · <b>为什么基线用指数而不是 ETF</b>：本模块账本的 close 就是指数点位
      （如科创50 = 1530.006），shares 是「份」不是股。换 ETF 价会让实际与基线
      不在同一条价格线上（科创50 {BASE_DATE} 开盘 1576.5 / 收盘 1530.0，差 3%）。<br>
    · <b>为什么基线用开盘价</b>：策略在 9-30 收盘后出信号、T+1 开盘成交，
      所以「同一时点能买入」的对照就是 9-30 开盘价买入持有。<br>
    · <b>超额为负</b>说明该策略在这段时间不如「什么都不做」；
      持仓比例低时（空仓期）在上涨行情里必然跑输，这是择时策略的固有代价。
  </div>
  {warn}
</div>
{monthly_box}
</body></html>"""
    OUT.write_text(html, encoding="utf-8")
    return OUT


if __name__ == "__main__":
    p = build()
    print(f"OK  {p.relative_to(ROOT)}  ({p.stat().st_size/1024:.1f} KB)")
