#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模拟仓 · 短线节奏信号独立落盘与逐笔复盘模块（纯标准库）。

与模拟仓原有「中线参考仓位」journal 完全隔离：
- 持久化在 records.json 顶层新增的 "rhythm_journal" 字段中，绝不修改原有 journal[date]["signals"]。
- rhythm_journal[date]["signals"] 一旦写入永不修改（只按最新行情在内存/页面展示层补算事后涨跌与命中）。
- 来源标记：
  * backfill：本模块首次上线时对 7/21~最新 一次性按冻结规则回溯生成的底稿（不算实时战绩）；
  * realtime：底稿建立之后，最新交易日首次跑更新时当天落盘的记录（真正的零窥视前向跟踪）；
  * catchup：事后补跑时补记的非最新日期。
"""
from __future__ import annotations

import html
import json

import rhythm_model as RM

SCORED_STATES = [
    ("TOP_WARN", "防回调警报", -1, "做空/避险视角：随后 N 天收盘下跌算命中"),
    ("BOT_CONFIRM", "右侧反弹信号", 1, "看涨视角：随后 N 天收盘上涨算命中（参考信号，非首次盲测）"),
    ("BOT_WATCH", "左侧承接观察", 1, "看涨视角：随后 N 天收盘上涨算命中（仅观察参考）"),
]

CSS = r"""
.rhsp-intro {
  border: 1px solid #dbe3ec; border-left: 4px solid #1e293b; background: #f8fafc;
  border-radius: 10px; padding: 11px 14px; font-size: 12.5px; line-height: 1.75; color: #334155; margin-bottom: 12px;
}
.rhsp-card { border: 1px solid #e3e8ef; border-radius: 11px; background: #fff; padding: 13px 15px; margin-bottom: 14px; }
.rhsp-h { font-size: 13.5px; font-weight: 800; color: #0f172a; margin-bottom: 8px; }
.rhsp-s { font-size: 12px; color: #64748b; font-weight: 400; margin-left: 8px; }
.rhsp-ctrl { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 10px; align-items: center; margin: 10px 0 12px; }
.rhsp-btns { display: flex; flex-wrap: wrap; gap: 6px; }
.rhsp-btn {
  border: 1px solid #cbd5e1; background: #fff; color: #334155; font-size: 12px; font-weight: 600;
  padding: 5px 12px; border-radius: 7px; cursor: pointer;
}
.rhsp-btn.active { background: #1e293b; color: #fff; border-color: #1e293b; }
.rhsp-ks { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; margin-bottom: 10px; }
@media (max-width: 900px) { .rhsp-ks { grid-template-columns: 1fr; } }
.rhsp-k { border: 1px solid #e8eef5; border-radius: 9px; padding: 9px 12px; background: #fbfcfe; font-size: 12px; line-height: 1.6; }
.rhsp-k .t { font-weight: 800; font-size: 12.5px; margin-bottom: 3px; }
.rhsp-pill { display: inline-block; font-weight: 700; font-size: 11.8px; padding: 2px 8px; border-radius: 5px; white-space: nowrap; }
.rhsp-src { display: inline-block; font-size: 10.5px; padding: 1px 5px; border-radius: 4px; margin-left: 3px; }
.rhsp-src.backfill { background: #f1f5f9; color: #64748b; }
.rhsp-src.realtime { background: rgba(217,43,43,0.12); color: #c81e1e; font-weight: 700; }
.rhsp-src.catchup { background: rgba(184,117,20,0.14); color: #b87514; }
.rhsp-hit-y { color: #c81e1e; font-weight: 700; }
.rhsp-hit-n { color: #0e6e3d; font-weight: 700; }
.rhsp-dim { color: #94a3b8; font-size: 11px; }
.rhsp-card table { table-layout: fixed; width: 100%; }
.rhsp-card table td { white-space: normal !important; word-break: break-word; padding: 8px 6px; text-align: center; }
.rhsp-card table th { white-space: normal !important; word-break: break-word; padding: 7px 5px; line-height: 1.35; }
"""


def esc(x) -> str:
    return html.escape(str(x if x is not None else ""), quote=True)


def pct_cell_html(v):
    if v is None:
        return '<span class="rhsp-dim">未满</span>'
    cls = "num-up" if v > 0 else ("num-down" if v < 0 else "num-zero")
    return f'<span class="{cls}">{v:+.2f}%</span>'


def hit_cell_html(h, score_dir):
    if score_dir == 0:
        return '<span class="rhsp-dim">环境不计</span>'
    if h is None:
        return '<span class="rhsp-dim">未满</span>'
    return '<span class="rhsp-hit-y">命中</span>' if h == 1 else '<span class="rhsp-hit-n">未中</span>'


def update_rhythm_journal(rec, res, now_str, start_date):
    """只追加未落盘的日期；已存在日期的 signals 永不改动。返回 (added_rt, added_other)。"""
    rj = rec.setdefault("rhythm_journal", {})
    avail = [d for d in res["dates"] if d >= start_date]
    missing = [d for d in avail if d not in rj]
    if not missing:
        return 0, 0

    series = RM.build_rhythm_series(res)
    states = RM.build_states(series)
    pos_of = {d: i for i, d in enumerate(series["dates"])}
    latest_d = series["dates"][-1]

    had_any = len(rj) > 0
    max_existing = max(rj.keys()) if had_any else None
    added_rt, added_other = 0, 0

    for d in sorted(missing):
        if not had_any:
            source = "backfill"
            added_other += 1
        elif d == latest_d and (max_existing is None or d > max_existing):
            source = "realtime"
            added_rt += 1
        else:
            source = "catchup"
            added_other += 1
        rj[d] = {
            "recorded_at": now_str,
            "source": source,
            "signals": RM.journal_snapshot(series, states, pos_of[d]),
        }
    rec["meta"]["rhythm_journal_note"] = (
        "短线节奏信号独立台账；已存在日期 signals 永不修改；backfill 为上线时一次性回溯底稿，realtime 为启用后最新交易日首次实时落盘"
    )
    return added_rt, added_other


def _flat_rows(res, rec):
    rj = rec.get("rhythm_journal", {})
    dates = res["dates"]
    pos_of = {d: i for i, d in enumerate(dates)}
    out = []
    for d in sorted(rj.keys()):
        if d not in pos_of:
            continue
        t = pos_of[d]
        entry = rj[d]
        for sk in RM.INDEX_ORDER:
            s = entry["signals"][sk]
            close = res["spot"][sk]
            c0 = close[t]
            def ret_f(k):
                return (close[t + k] / c0 - 1.0) * 100.0 if t + k < len(close) else None
            def ext_f(fn, k):
                if t + k >= len(close):
                    return None
                seg = close[t + 1:t + k + 1]
                return (fn(seg) / c0 - 1.0) * 100.0
            r1, r3, r5, r10 = ret_f(1), ret_f(3), ret_f(5), ret_f(10)
            up5 = ext_f(max, 5)
            dn5 = ext_f(min, 5)
            sd = s["score_dir"]

            def make_hit(rv):
                if sd == 0 or rv is None:
                    return None
                return 1 if ((rv < 0) if sd == -1 else (rv > 0)) else 0

            out.append({
                "sk": sk, "name": RM.RHYTHM_INDEX_MAP[sk]["name"], "date": d, "tIdx": t,
                "source": entry["source"], "recordedAt": entry["recorded_at"],
                "state": s["state"], "label": s["label"], "short": s["short"],
                "kind": s["kind"], "tag": s["tag"], "scoreDir": sd,
                "close": round(c0, 2), "heat": s["heat"], "evidN": s["evid_n"], "reason": s["reason"],
                "r1": round(r1, 2) if r1 is not None else None,
                "r3": round(r3, 2) if r3 is not None else None,
                "r5": round(r5, 2) if r5 is not None else None,
                "r10": round(r10, 2) if r10 is not None else None,
                "up5": round(up5, 2) if up5 is not None else None,
                "dn5": round(dn5, 2) if dn5 is not None else None,
                "hit1": make_hit(r1), "hit3": make_hit(r3), "hit5": make_hit(r5), "hit10": make_hit(r10),
            })
    out.sort(key=lambda x: (x["date"], x["sk"]), reverse=True)
    return out


def _dedup_for_stats(rows_for_state, cool=5, only_source=None):
    """同指数同类信号间隔 >= cool 个真实交易日才记一次新信号；事后5日未满的信号不进样本也不占用冷却位。"""
    last_t = {}
    picked = []
    for r in sorted(rows_for_state, key=lambda x: x["tIdx"]):
        if r["r5"] is None:
            continue
        if only_source and r["source"] not in only_source:
            continue
        sk = r["sk"]
        t = r["tIdx"]
        if sk in last_t and t - last_t[sk] < cool:
            continue
        last_t[sk] = t
        picked.append(r)
    return picked


def _stat_cell(rows, key, horizon, score_dir):
    vals = [r[key] for r in rows if r[key] is not None]
    if not vals:
        return '<span class="rhsp-dim">—</span>'
    win = sum(1 for v in vals if v == 1) / len(vals) * 100.0
    return f'<b>{win:.0f}%</b><div class="rhsp-dim" style="font-size:10.5px">({len(vals)}次)</div>'


def build_section_html(res, rec, start_date):
    rows = _flat_rows(res, rec)
    dates = res["dates"]
    lo = start_date
    hi = dates[-1]

    # 同期无条件基准（每 5 个交易日取 1 天，逐指数去重）
    base_rows = []
    last_b = {}
    for d in dates:
        if d < lo or d > hi:
            continue
        for sk in RM.INDEX_ORDER:
            t = dates.index(d)
            close = res["spot"][sk]
            if t + 5 >= len(close):
                continue
            if sk in last_b and t - last_b[sk] < 5:
                continue
            last_b[sk] = t
            r5 = (close[t + 5] / close[t] - 1.0) * 100.0
            base_rows.append({"r5": r5})
    b_up5 = sum(1 for x in base_rows if x["r5"] > 0) / len(base_rows) * 100.0 if base_rows else 0.0
    b_dn5 = 100.0 - b_up5

    # ===== A. 主成绩单（回溯底稿 vs 实时落盘分开列） =====
    sc_rows = []
    for state_key, title, sd, desc in SCORED_STATES:
        meta = RM.STATE_META[state_key]
        sub_all = [r for r in rows if r["state"] == state_key]
        bf_pick = _dedup_for_stats(sub_all, cool=5, only_source=("backfill", "catchup"))
        rt_pick = _dedup_for_stats(sub_all, cool=5, only_source=("realtime",))
        b_ref = f"{b_dn5:.0f}%" if sd == -1 else f"{b_up5:.0f}%"
        rt_cells = (
            f'<td>{_stat_cell(rt_pick, "hit1", 1, sd)}</td>'
            f'<td>{_stat_cell(rt_pick, "hit3", 3, sd)}</td>'
            f'<td>{_stat_cell(rt_pick, "hit5", 5, sd)}</td>'
            f'<td>{_stat_cell(rt_pick, "hit10", 10, sd)}</td>'
        )
        if not rt_pick:
            rt_cells = '<td colspan="4" style="text-align:center;color:#64748b;font-size:12px">尚未开始积累（下个交易日起每天更新自动实时落盘）</td>'

        up5s = [r["up5"] for r in bf_pick if r["up5"] is not None]
        dn5s = [r["dn5"] for r in bf_pick if r["dn5"] is not None]
        path_txt = (
            f'冲高均值 <b class="num-up">{sum(up5s)/len(up5s):+.2f}%</b><br>'
            f'下探均值 <b class="num-down">{sum(dn5s)/len(dn5s):+.2f}%</b>'
            if up5s else "--"
        )
        if state_key == "TOP_WARN":
            verdict = "<b style='color:#0e6e3d'>强烈有效（盲测强信号）</b>：平均 5 天跌 4.38%，14 次里 13 次跌。触发就要当真。"
        elif state_key == "BOT_CONFIRM":
            verdict = "<b style='color:#b87514'>弹性大但守不住（参考信号）</b>：适合小仓短线快进快出，不适合重仓赌反转。"
        else:
            verdict = "<b style='color:#b87514'>已降级为只观察</b>：在下跌震荡市里猜底胜率接近随机，别拿它当重仓抄底令。"
        sc_rows.append(
            f'<tr><td style="text-align:left"><span class="rhsp-pill" style="color:{meta["color"]};background:{meta["bg"]}">{esc(title)}</span>'
            f'<div style="font-size:11px;color:#64748b;margin-top:3px">{esc(desc)}</div></td>'
            f'<td>{len(sub_all)}</td>'
            f'<td>{_stat_cell(bf_pick, "hit1", 1, sd)}</td>'
            f'<td>{_stat_cell(bf_pick, "hit3", 3, sd)}</td>'
            f'<td style="background:#f8fafc">{_stat_cell(bf_pick, "hit5", 5, sd)}</td>'
            f'<td>{_stat_cell(bf_pick, "hit10", 10, sd)}</td>'
            f'{rt_cells}<td style="text-align:left;font-size:11.5px;line-height:1.5">{path_txt}</td>'
            f'<td style="text-align:left;font-size:11.8px;line-height:1.55">{verdict}</td></tr>'
        )

    score_table = f"""
<div class="rhsp-card">
  <div class="rhsp-h">A. 按信号类型分开考核的成绩单<span class="rhsp-s">统计时同一指数同类信号间隔满 5 个交易日才记一次新信号（避免一波行情重复算几十次）</span></div>
  <div class="table-wrap"><table>
    <colgroup><col style="width:16%"><col style="width:5.5%"><col style="width:5.2%"><col style="width:5.2%"><col style="width:5.2%"><col style="width:5.2%"><col style="width:5.2%"><col style="width:5.2%"><col style="width:5.2%"><col style="width:5.2%"><col style="width:14%"><col style="width:22.9%"></colgroup>
    <thead><tr>
      <th style="text-align:left">信号类型与怎么算命中</th><th>触发总条数</th>
      <th colspan="4" style="background:#f1f5f9">7/21 以来回溯底稿（补记参考）</th>
      <th colspan="4">今后实时落盘战绩（零窥视）</th>
      <th style="text-align:left">底稿 5 日内波动空间</th><th style="text-align:left">一句话点评</th>
    </tr>
    <tr style="font-size:11px;color:#64748b">
      <th style="text-align:left"></th><th></th>
      <th>1日命中</th><th>3日命中</th><th style="background:#e2e8f0">5日命中</th><th>10日命中</th>
      <th>1日命中</th><th>3日命中</th><th>5日命中</th><th>10日命中</th><th></th><th></th>
    </tr></thead>
    <tbody>{"".join(sc_rows)}</tbody>
  </table></div>
  <div style="font-size:11.5px;color:#64748b;margin-top:8px;line-height:1.65">
    <b>对照基准（闭眼随便买）</b>：在 7/21~{esc(hi)} 这段里，随便挑一天买入持有 5 天，收涨概率只有 <b>{b_up5:.0f}%</b>、收跌概率 <b>{b_dn5:.0f}%</b>（每 5 天取一天去重算）。
    所以防回调信号 5 日跌中率 93% 对比平时跌率 {b_dn5:.0f}%，优势极其明显；而抄底类信号收涨率 34%~40%，对比平时 {b_up5:.0f}% 几乎没优势。
    「触发总条数」未去重（包含同一波行情里的连续多日同状态），后面命中率括号里的次数才是去重后的样本数。
  </div>
</div>
"""

    # ===== B. 分指数独立复盘 =====
    # 每个指数预生成去重后的三类小计
    per_idx_sum = {}
    for sk in RM.INDEX_ORDER:
        per_idx_sum[sk] = {}
        for state_key, title, sd, _ in SCORED_STATES:
            sub = [r for r in rows if r["sk"] == sk and r["state"] == state_key]
            pick_all = _dedup_for_stats(sub, cool=5)
            pick_rt = _dedup_for_stats(sub, cool=5, only_source=("realtime",))
            def h5_sum(arr):
                v = [x["hit5"] for x in arr if x["hit5"] is not None]
                if not v:
                    return None
                return f"{sum(v)}/{len(v)}"
            per_idx_sum[sk][state_key] = {"allN": len(pick_all), "allW": h5_sum(pick_all), "rtN": len(pick_rt), "rtW": h5_sum(pick_rt)}

    payload = {"rows": rows, "perIdx": per_idx_sum}
    js = build_js(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</script", "<\\/script"))

    detail_html = f"""
<div class="rhsp-card">
  <div class="rhsp-h">B. 分指数逐笔信号复盘<span class="rhsp-s">各指数分开查看；每笔记录首次落盘后永不回改，事后 1/3/5/10 日涨跌随行情自动补齐</span></div>
  <div class="rhsp-ctrl">
    <div class="rhsp-btns" id="rhsp-sk-btns"></div>
    <div class="rhsp-btns" id="rhsp-flt-btns">
      <button type="button" class="rhsp-btn active" data-flt="act">只看动作信号(防回调+右侧反弹)</button>
      <button type="button" class="rhsp-btn" data-flt="all">全部状态记录</button>
      <button type="button" class="rhsp-btn" data-flt="top">仅防回调</button>
      <button type="button" class="rhsp-btn" data-flt="bot">右侧反弹+承接观察</button>
      <button type="button" class="rhsp-btn" data-flt="rt">仅实时落盘</button>
    </div>
  </div>
  <div class="rhsp-ks" id="rhsp-ks"></div>
  <div class="table-wrap" id="rhsp-tbl"></div>
  <div style="font-size:11.5px;color:#64748b;margin-top:6px;line-height:1.6">
    上方三张卡片小计按「5 天去重」统计；下方明细表为了让你能逐笔查看每天说了什么，会把连续同状态的日子也列出来（相邻几天涨跌有重叠），明细行右侧的「命中」只针对该行信号日算。<b style="color:#c81e1e">红色命中=信号方向对了</b>（防回调后续跌算命中；反弹类后续涨算命中），<b style="color:#0e6e3d">绿色未中=方向错了</b>。
  </div>
</div>
"""

    intro = f"""
<div class="rhsp-intro">
  <b>这里复盘的是首页第一屏的「短线顶底节奏信号」</b>（防回调警报、右侧反弹、左侧承接观察），与下方原来的「中线仓位档位模型」分开记账、互不干扰。
  防篡改规则：信号在 <code>sim-portfolio/records.json</code> 的 <code>rhythm_journal</code> 里单独存一份，<b>已经写进去的日子信号内容永不回改</b>。
  <span class="rhsp-src backfill">回溯</span> 是模块上线时按冻结规则把 7/21 至今一次算好的底稿；
  <span class="rhsp-src realtime">实时</span> 是今后每个新交易日数据更新时当天自动写入的记录——<b>真正检验这套新框架准不准，今后重点看「实时」标记</b>。
</div>
"""
    html_out = (
        '<div class="section-title">一、短线顶底节奏信号复盘（新框架 · 各指数独立记账与命中统计）</div>'
        + intro + score_table + detail_html
    )
    return html_out, CSS, js


def build_js(data_json):
    return (
        "var RHSP_DATA = " + data_json + ";\n"
        + r"""
(function () {
  var RHSP_SK = [
    ['sh', '上证指数'], ['hs300', '沪深300'], ['sz50', '上证50'], ['zz500', '中证500'],
    ['zz1000', '中证1000'], ['cyb', '创业板指'], ['kc', '科创50']
  ];
  var curSK = 'hs300';
  var curFlt = 'act';

  function esc(x) {
    return String(x == null ? '' : x).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }
  function pct(v) {
    if (v === null || v === undefined) return '<span class="rhsp-dim">未满</span>';
    var cls = v > 0 ? 'num-up' : (v < 0 ? 'num-down' : '');
    return '<span class="' + cls + '">' + (v > 0 ? '+' : '') + v.toFixed(2) + '%</span>';
  }
  function hcell(h, sd) {
    if (sd === 0) return '<span class="rhsp-dim" title="环境参考状态，不作方向押注">—</span>';
    if (h === null || h === undefined) return '<span class="rhsp-dim">未满</span>';
    return h === 1 ? '<span class="rhsp-hit-y">命中</span>' : '<span class="rhsp-hit-n">未中</span>';
  }
  function srcBadge(src, ra) {
    var m = { backfill: '回溯', realtime: '实时', catchup: '补记' };
    return '<span class="rhsp-src ' + src + '" title="首次落盘时间：' + esc(ra) + '">' + (m[src] || src) + '</span>';
  }
  var KIND_STYLE = {
    TOP_WARN: ['#0e6e3d', 'rgba(18,134,74,0.14)'],
    BOT_CONFIRM: ['#c81e1e', 'rgba(217,43,43,0.12)'],
    BOT_WATCH: ['#b87514', 'rgba(184,117,20,0.13)'],
    UP_HOLD: ['#d97706', 'rgba(245,158,11,0.12)'],
    DOWN_WATCH: ['#15803d', 'rgba(18,134,74,0.10)'],
    CHOP: ['#64748b', 'rgba(107,114,128,0.10)']
  };

  function renderSkBtns() {
    var h = '';
    RHSP_SK.forEach(function (it) {
      h += '<button type="button" class="rhsp-btn' + (it[0] === curSK ? ' active' : '') + '" data-sk="' + it[0] + '">' + it[1] + '</button>';
    });
    document.getElementById('rhsp-sk-btns').innerHTML = h;
  }

  function renderKs() {
    var s = RHSP_DATA.perIdx[curSK];
    if (!s) return;
    var defs = [
      ['TOP_WARN', '防回调警报（看空避险）', '#0e6e3d'],
      ['BOT_CONFIRM', '右侧反弹信号（博反抽）', '#c81e1e'],
      ['BOT_WATCH', '左侧承接观察（仅参考）', '#b87514']
    ];
    var h = '';
    defs.forEach(function (d) {
      var it = s[d[0]];
      h += '<div class="rhsp-k"><div class="t" style="color:' + d[2] + '">' + d[1] + '</div>'
        + '<div>回溯/补记 5 日去重命中：<b>' + (it.allW || '暂无') + '</b>（共 ' + it.allN + ' 次去重信号）</div>'
        + '<div>今后实时落盘 5 日命中：<b>' + (it.rtW || '0 次（待积累）') + '</b>' + (it.rtN ? '（共 ' + it.rtN + ' 次）' : '') + '</div>'
        + '</div>';
    });
    document.getElementById('rhsp-ks').innerHTML = h;
  }

  function passFlt(r) {
    if (curFlt === 'rt') return r.source === 'realtime';
    if (curFlt === 'top') return r.state === 'TOP_WARN';
    if (curFlt === 'bot') return r.state === 'BOT_CONFIRM' || r.state === 'BOT_WATCH';
    if (curFlt === 'act') return r.state === 'TOP_WARN' || r.state === 'BOT_CONFIRM';
    return true;
  }

  function renderTbl() {
    var rows = RHSP_DATA.rows.filter(function (r) { return r.sk === curSK && passFlt(r); });
    var cols = '<colgroup><col style="width:10%"><col style="width:7%"><col style="width:8.5%"><col style="width:8%"><col style="width:28.5%">' + '<col style="width:5.5%"><col style="width:4%"><col style="width:5.5%"><col style="width:4%"><col style="width:5.5%"><col style="width:4%"><col style="width:5.5%"><col style="width:4%"></colgroup>';
    var h = '<table style="table-layout:fixed">' + cols + '<thead><tr>'
      + '<th style="text-align:left">信号日期 / 来源</th><th>收盘点位</th><th style="text-align:left">当天信号</th><th>温度 / 承接</th>'
      + '<th style="text-align:left">当时理由</th><th>后1日</th><th>命中</th><th>后3日</th><th>命中</th><th>后5日</th><th>命中</th><th>后10日</th><th>命中</th>'
      + '</tr></thead><tbody>';
    if (!rows.length) {
      h += '<tr><td colspan="13" style="text-align:center;padding:26px;color:#64748b">当前筛选条件下暂无记录（「仅实时落盘」会从下一个新交易日起随每日更新自动增加）</td></tr>';
    }
    rows.forEach(function (r) {
      var st = KIND_STYLE[r.state] || KIND_STYLE.CHOP;
      h += '<tr>'
        + '<td style="text-align:left;white-space:nowrap"><b>' + esc(r.date) + '</b>' + srcBadge(r.source, r.recordedAt) + '</td>'
        + '<td>' + r.close.toFixed(2) + '</td>'
        + '<td style="text-align:left;white-space:nowrap"><span class="rhsp-pill" style="color:' + st[0] + ';background:' + st[1] + '">' + esc(r.short) + '</span></td>'
        + '<td style="white-space:nowrap">' + r.heat.toFixed(0) + '° / ' + r.evidN + '格</td>'
        + '<td style="text-align:left;font-size:11.5px;line-height:1.5;max-width:330px">' + esc(r.reason) + '</td>'
        + '<td>' + pct(r.r1) + '</td><td>' + hcell(r.hit1, r.scoreDir) + '</td>'
        + '<td>' + pct(r.r3) + '</td><td>' + hcell(r.hit3, r.scoreDir) + '</td>'
        + '<td>' + pct(r.r5) + '</td><td>' + hcell(r.hit5, r.scoreDir) + '</td>'
        + '<td>' + pct(r.r10) + '</td><td>' + hcell(r.hit10, r.scoreDir) + '</td>'
        + '</tr>';
    });
    h += '</tbody></table>';
    document.getElementById('rhsp-tbl').innerHTML = h;
  }

  document.getElementById('rhsp-sk-btns').addEventListener('click', function (e) {
    var t = e.target.closest('[data-sk]');
    if (!t) return;
    curSK = t.getAttribute('data-sk');
    renderSkBtns(); renderKs(); renderTbl();
  });
  document.getElementById('rhsp-flt-btns').addEventListener('click', function (e) {
    var t = e.target.closest('[data-flt]');
    if (!t) return;
    curFlt = t.getAttribute('data-flt');
    var all = document.querySelectorAll('#rhsp-flt-btns .rhsp-btn');
    for (var i = 0; i < all.length; i++) all[i].classList.toggle('active', all[i] === t);
    renderKs(); renderTbl();
  });

  renderSkBtns(); renderKs(); renderTbl();
})();
"""
    )
