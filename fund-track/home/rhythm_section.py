#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""资金追踪首页 · 短线顶底与节奏研判台展示层（大白话版，纯标准库）。

数据来源：home/rhythm_model.py（与模拟仓落盘同源，杜绝研究与页面两套口径）。
页面结构：
  1. 顶部一句话结论横幅 + 当前牛熊大环境判定
  2. 四问四答卡片（跌不动了吗 / 过热回调风险 / 继续大涨吗 / 继续大跌吗）
  3. 七大宽基短线节奏体检表（状态 + 怎么做 + 温度进度条 + 承接4格证据 + 机构动向 + 期权基差旁证）
  4. 近 90 日「信号红绿灯」复盘带（可点击查看任意一格的历史信号与事后涨跌）
  5. 每类信号的真实成绩单（7/21 前 vs 7/21 后，区分零窥视盲测与参考对照，不藏失败）
"""
from __future__ import annotations

import html
import json

import rhythm_model as RM

CSS = r"""
.rh-wrap { margin-bottom: 22px; }
.rh-hero {
  border: 1px solid #e3e8ef; border-left: 5px solid #0e6e3d; border-radius: 12px;
  background: linear-gradient(135deg, #ffffff 0%, #f6faf8 100%);
  padding: 18px 20px 16px; margin-bottom: 14px;
  box-shadow: 0 2px 10px rgba(15,23,42,0.03);
}
.rh-hero.warn-active { border-left-color: #0e6e3d; background: linear-gradient(135deg,#ffffff 0%,#eef8f1 100%); }
.rh-hero-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; flex-wrap: wrap; }
.rh-hero-kicker { font-size: 12px; color: #64748b; font-weight: 600; margin-bottom: 6px; }
.rh-hero-title { font-size: 23px; font-weight: 800; color: #0f172a; line-height: 1.38; margin-bottom: 8px; letter-spacing: 0.2px; }
.rh-hero-sub { font-size: 13.5px; color: #334155; line-height: 1.75; max-width: 960px; }
.rh-hero-pills { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
.rh-pill {
  display: inline-flex; align-items: center; gap: 5px; font-size: 12px; font-weight: 600;
  padding: 5px 11px; border-radius: 999px; background: rgba(255,255,255,0.9); border: 1px solid #dbe3ec; color: #334155;
}
.rh-btn {
  border: 1px solid #cbd5e1; background: #fff; color: #0f172a; font-size: 12.5px; font-weight: 600;
  padding: 8px 14px; border-radius: 8px; cursor: pointer; transition: all .15s; white-space: nowrap;
}
.rh-btn:hover { background: #f1f5f9; border-color: #94a3b8; }
.rh-btn.primary { background: #1e293b; color: #fff; border-color: #1e293b; }
.rh-btn.primary:hover { background: #0f172a; }

.rh-q4 { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin-bottom: 18px; }
@media (max-width: 1320px) { .rh-q4 { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media (max-width: 760px) { .rh-q4 { grid-template-columns: 1fr; } }
.rh-qcard {
  border: 1px solid #e3e8ef; border-radius: 11px; background: #fff; padding: 13px 14px 12px;
  display: flex; flex-direction: column; gap: 8px;
}
.rh-qh { font-size: 12.5px; font-weight: 700; color: #64748b; display: flex; align-items: center; gap: 6px; }
.rh-qbig { font-size: 17px; font-weight: 800; line-height: 1.35; color: #0f172a; }
.rh-qbody { font-size: 12.3px; color: #334155; line-height: 1.65; }
.rh-qfoot {
  font-size: 11.8px; line-height: 1.6; padding: 7px 9px; border-radius: 7px; background: #f8fafc; color: #475569;
  margin-top: auto; border-left: 3px solid #cbd5e1;
}
.rh-qfoot.warn { background: rgba(245,158,11,0.08); border-left-color: #d97706; color: #92400e; }
.rh-qfoot.good { background: rgba(18,134,74,0.07); border-left-color: #0e6e3d; color: #14532d; }

.rh-card { border: 1px solid #e3e8ef; border-radius: 11px; background: #fff; padding: 14px 16px; margin-bottom: 14px; }
.rh-card-h { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; }
.rh-card-t { font-size: 14px; font-weight: 800; color: #0f172a; }
.rh-card-s { font-size: 12px; color: #64748b; font-weight: 400; margin-left: 8px; }

.rh-table-wrap { overflow-x: auto; }
.rh-table { width: 100%; border-collapse: collapse; table-layout: fixed; min-width: 0 !important; }
.rh-table th {
  background: #f8fafc; color: #475569; font-size: 11.5px; font-weight: 700; padding: 9px 8px;
  border-bottom: 1px solid #e3e8ef; text-align: left; line-height: 1.35;
  white-space: normal !important; word-break: break-word;
}
.rh-table td {
  padding: 10px 8px; border-bottom: 1px solid #f0f3f7; font-size: 12px; color: #1e293b;
  vertical-align: top; line-height: 1.52; word-break: break-word;
  white-space: normal !important; text-align: left;
}
.fh-panel { min-width: 0 !important; max-width: 100% !important; }
.rh-table tr:hover td { background: rgba(241,245,249,0.55); }

.rh-badge {
  display: inline-block; font-weight: 800; font-size: 12.5px; padding: 3px 9px; border-radius: 6px; margin-bottom: 4px;
  white-space: nowrap;
}
.rh-tag { display: inline-block; font-size: 10.5px; padding: 1px 6px; border-radius: 4px; background: #f1f5f9; color: #64748b; }
.rh-tag.strong { background: rgba(18,134,74,0.12); color: #0e6e3d; font-weight: 700; }
.rh-tag.ref { background: rgba(217,43,43,0.10); color: #c81e1e; font-weight: 700; }
.rh-tag.watch { background: rgba(184,117,20,0.12); color: #b87514; }

.rh-heat-num { font-size: 17px; font-weight: 800; }
.rh-bar-bg {
  position: relative; height: 7px; border-radius: 99px; margin: 5px 0 4px;
  background: linear-gradient(90deg, #38bdf8 0%, #facc15 55%, #f97316 76%, #ef4444 100%);
  opacity: 0.95;
}
.rh-bar-bg i {
  position: absolute; top: -3px; width: 3px; height: 13px; background: #0f172a; border-radius: 2px;
  border: 1px solid #fff; box-shadow: 0 0 2px rgba(0,0,0,0.25);
}
.rh-heat-scale { position: relative; height: 2px; background: transparent; margin-bottom: 2px; }

.rh-evid-cells { display: inline-flex; gap: 3px; vertical-align: middle; margin-right: 6px; }
.rh-evid-b { width: 13px; height: 13px; border-radius: 3px; background: #e2e8f0; display: inline-block; }
.rh-evid-b.on { background: #d92b2b; }

.rh-dots-wrap { display: flex; flex-direction: column; gap: 6px; }
.rh-dot-row { display: grid; grid-template-columns: 96px 1fr 92px; align-items: center; gap: 10px; }
.rh-dot-nm { font-size: 12px; font-weight: 700; color: #1e293b; }
.rh-dot-strip { display: grid; grid-template-columns: repeat(90, 1fr); gap: 2px; height: 18px; }
.rh-dot { border-radius: 2px; cursor: pointer; opacity: 0.86; transition: transform .08s, opacity .08s; border: 1px solid transparent; }
.rh-dot:hover { opacity: 1; transform: scaleY(1.35); }
.rh-dot.active { outline: 2px solid #0f172a; outline-offset: 1px; opacity: 1; z-index: 2; position: relative; }
.rh-dot-latest { font-size: 11.5px; font-weight: 600; text-align: right; white-space: nowrap; }
.rh-legend { display: flex; flex-wrap: wrap; gap: 12px; font-size: 11.5px; color: #475569; align-items: center; }
.rh-legend span.sw { display: inline-block; width: 11px; height: 11px; border-radius: 2px; margin-right: 4px; vertical-align: -1px; }

.rh-detail-box {
  margin-top: 12px; border: 1px solid #dbe3ec; background: #f8fafc; border-radius: 9px; padding: 11px 14px;
  font-size: 12.5px; line-height: 1.7;
}
.rh-mid-divider {
  margin: 26px 0 16px; padding: 13px 16px; border-radius: 10px;
  background: linear-gradient(90deg, #f1f5f9 0%, #f8fafc 100%); border: 1px solid #dbe3ec;
  border-left: 4px solid #64748b;
}
.rh-mid-divider .t { font-size: 14.5px; font-weight: 800; color: #334155; }
.rh-mid-divider .s { font-size: 12px; color: #64748b; margin-top: 3px; line-height: 1.6; }
.rh-muted { font-size: 11px; color: #8b98a9; }
.rh-mid-ref-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 10px; }
"""

# 信号红绿灯格子的具体颜色（浅淡一点的色带，让强信号跳出来）
CELL_BG = {
    "TOP_WARN": "#159a52",       # 深绿：防回调（看跌）
    "BOT_CONFIRM": "#e03c3c",    # 红：右侧反弹（看涨）
    "BOT_WATCH": "#eab308",      # 黄琥珀：左侧承接观察
    "UP_HOLD": "#f59e0b",        # 橙黄：趋势未坏
    "DOWN_WATCH": "#86efac",     # 浅绿：弱势磨底
    "CHOP": "#e2e8f0",           # 浅灰：震荡观望
}


def esc(x) -> str:
    return html.escape(str(x if x is not None else ""), quote=True)


def pct_html(v, digits=2):
    if v is None:
        return '<span style="color:#94a3b8">--</span>'
    cls = "num-up" if v > 0 else ("num-down" if v < 0 else "num-zero")
    return f'<span class="{cls}">{v:+.{digits}f}%</span>'


def fmt_ev_stat(ev, is_long):
    if not ev or not ev.get("n"):
        return '<span style="color:#94a3b8">无样本</span>'
    w = ev["win_pct"]
    bw = ev["base_win_pct"]
    mr = ev["mean_r5"]
    wcls = "num-up" if (w is not None and bw is not None and w >= bw + 8) else ("num-down" if (w is not None and bw is not None and w < bw - 8) else "")
    return (
        f'<div><b>{ev["n"]}</b> 次 · 5日{"收涨" if is_long else "收跌"}率 '
        f'<b class="{wcls}">{w:.0f}%</b> <span class="rh-muted">(平时{bw:.0f}%)</span></div>'
        f'<div class="rh-muted">5日均涨跌 {mr:+.2f}%（同期平时 {ev["base_r5_mean"]:+.2f}%）</div>'
    )


def _pcr_text(pvp):
    if pvp is None:
        return "成交PCR：未满60天分位"
    p = pvp * 100
    if p < 20:
        return f"追涨买认购极挤（近60天第 {p:.0f}% 低分位）"
    if p < 35:
        return f"买盘略偏热（成交PCR分位 {p:.0f}%）"
    if p > 80:
        return f"恐慌买认沽保护多（分位 {p:.0f}%）"
    if p > 65:
        return f"避险买保护偏多（分位 {p:.0f}%）"
    return f"期权买卖情绪平稳（分位 {p:.0f}%）"


def build_html(res, series, states):
    dates = series["dates"]
    t = len(dates) - 1
    latest = dates[t]
    last_rows = {sk: series["per_idx"][sk][t] for sk in RM.INDEX_ORDER}
    last_st = {sk: states[sk][t] for sk in RM.INDEX_ORDER}
    mkt_bull = last_rows["hs300"]["mkt_bull"]
    mkt_t6 = last_rows["hs300"]["mkt_top6"] or 0.0
    dn20_n = last_rows["hs300"]["br_dn20"]

    # 分状态归类
    tops = [RM.RHYTHM_INDEX_MAP[sk]["name"] for sk in RM.INDEX_ORDER if last_st[sk]["state"] == "TOP_WARN"]
    bots_c = [RM.RHYTHM_INDEX_MAP[sk]["name"] for sk in RM.INDEX_ORDER if last_st[sk]["state"] == "BOT_CONFIRM"]
    bots_w = [RM.RHYTHM_INDEX_MAP[sk]["name"] for sk in RM.INDEX_ORDER if last_st[sk]["state"] == "BOT_WATCH"]
    heats = sorted([(last_st[sk]["heat"], RM.RHYTHM_INDEX_MAP[sk]["name"], sk) for sk in RM.INDEX_ORDER], reverse=True)
    hot3 = heats[:3]

    # ===== 1. 顶部横幅 =====
    env_txt = (
        '<span style="color:#0e6e3d">震荡 / 偏弱市</span>（沪深300在60日均线下方）'
        if not mkt_bull else
        '<span style="color:#c81e1e">牛市趋势环境</span>（沪深300站上60日均线且均线上行）'
    )
    verdict_parts = []
    if tops:
        main_title = f"⚠️ 防回调警报触发：{'、'.join(tops)}"
        verdict_parts.append(
            f"<b style='color:#0e6e3d'>防回调警报</b>是当前唯一经过零窥视盲测验证的强信号（7/21后 14 次中 13 次随后 5 日下跌，平均跌 4.38%）。"
            f"{'、'.join(tops)}短线涨急且机构/基差背离，建议别追高、持仓可逢高减一部分落袋。"
        )
    else:
        top_heat_name = hot3[0][1]
        top_heat_val = hot3[0][0]
        main_title = f"未触发「防回调强警报」，{top_heat_name}温度最高（{top_heat_val:.0f}°）但机构未撤退"
        t6_top = last_rows[hot3[0][2]]["top6"]
        t6_txt = f"六大机构5日减空 {t6_top:+.2f}%（空头还在撤，没拉警报）" if (t6_top or 0) > 0.5 else f"机构5日净空单变动 {t6_top:+.2f}%"
        verdict_parts.append(
            f"热度最高的是 <b>{top_heat_name}（{top_heat_val:.0f}°）</b>：{t6_txt}，不满足「机构背离撤退」条件，暂不触发防回调强警报，但短线已偏热、不宜追高。"
        )

    if bots_c:
        verdict_parts.append(
            f"<b style='color:#c81e1e'>右侧反弹信号（参考）</b>出现在 <b>{'、'.join(bots_c)}</b>："
            "弱势里拉出中阳 + 全市场机构减空。但历史参考显示这类信号<b>能弹一波、不一定守住涨幅</b>"
            "（7/21后5日内弹超3%概率30% vs 平时16%，但5日收涨率仅40%）——只适合<b>小仓快进快出</b>，别重仓当反转死拿。"
        )
    if bots_w:
        verdict_parts.append(
            f"<b style='color:#b87514'>左侧承接观察</b>：{'、'.join(bots_w)} 跌超卖且机构减空，但弱市左侧抄底胜率低（34%），先盯别重仓。"
        )
    sub_html = "<br>".join(verdict_parts)

    hero_cls = "rh-hero warn-active" if tops else "rh-hero"
    banner = f"""
<div class="{hero_cls}">
  <div class="rh-hero-top">
    <div style="flex:1;min-width:300px">
      <div class="rh-hero-kicker">短线顶底与大波动节奏研判 · 观察窗口：未来 3~5 个交易日 · 数据截至 {esc(latest)} 收盘</div>
      <div class="rh-hero-title">{main_title}</div>
      <div class="rh-hero-sub">{sub_html}</div>
      <div class="rh-hero-pills">
        <span class="rh-pill">大盘大环境：{env_txt}</span>
        <span class="rh-pill">六大机构期货空单 5 日变动：<b class="{'num-up' if mkt_t6 > 0 else 'num-down'}">{mkt_t6:+.2f}%OI</b>（正=减空/空头撤退）</span>
        <span class="rh-pill">7 个宽基里 <b>{dn20_n}</b> 个压在 20 日线下</span>
      </div>
    </div>
    <div style="display:flex;flex-direction:column;gap:8px;align-items:flex-end">
      <button type="button" class="rh-btn primary" id="rh-go-sim">前往模拟仓看逐笔复盘 →</button>
      <span class="rh-muted" style="max-width:210px;text-align:right">节奏信号每日自动落盘记账，之后绝不回改</span>
    </div>
  </div>
</div>
"""

    # ===== 2. 四问四答 =====
    # Q1 跌不动了没
    evid_sorted = sorted(RM.INDEX_ORDER, key=lambda s: (-last_st[s]["evid"]["n"], last_st[s]["heat"]))
    top_evid_txt = "、".join(f"{RM.RHYTHM_INDEX_MAP[s]['name']}({last_st[s]['evid']['n']}/4格)" for s in evid_sorted[:3])
    if bots_c:
        q1_big = f"{'、'.join(bots_c)} 有右侧反弹苗头"
    elif bots_w:
        q1_big = f"{'、'.join(bots_w)} 进入超卖承接观察"
    else:
        q1_big = "未出现集中「跌不动」信号"
    q1_body = f"目前承接证据 4 格得分领先的是：{top_evid_txt}。但大部分指数承接证据还没凑齐 3 格以上。"
    q1_foot_cls = "warn"
    q1_foot = "实话：只靠期货持仓数据左侧猜底，7/21 后胜率只有 34%（跟抛硬币一样）。所以超卖只提示你盯盘，重仓抄底请等放量中阳确认。"

    # Q2 过热回调
    hot_list_txt = "、".join(f"{nm}（{h:.0f}°）" for h, nm, _ in hot3)
    q2_big = ("触发警报：" + "、".join(tops)) if tops else f"未触发强警报；较热：{hot_list_txt}"
    q2_body = (
        f"温度计前三名：{hot_list_txt}。比如 {heats[0][1]} 温度虽高，"
        + (f"但六机构5日减空 {last_rows[heats[0][2]]['top6']:+.2f}%（空头还在减，没背离撤退），所以没触发警报。" if not tops else "但已满足「涨急+买购拥挤+背离」，需防回调。")
    )
    q2_foot_cls = "good"
    q2_foot = "这是本框架最准的一招：防回调警报在 7/21 后盲测 14 次 13 跌（93%），5 日均跌 4.38%，跌超 3% 概率 71%（平时 38%）。"

    # Q3 继续大涨
    q3_big = "非牛市趋势环境：别把反弹当主升浪追" if not mkt_bull else "处于牛市趋势环境：顺势为主"
    q3_body = (
        "7/21 以来沪深300 一天都没站上过「60日均线上方的牛市线」。在这段震荡市里，「站上20日线且均线上行」的位置随后 5 天收涨率只有 "
        f"22%、平均冲高仅 +0.67%（而下跌超2%的概率 50%）。"
        if not mkt_bull else
        "趋势环境向上，机构持仓与基差配合时顺势持有体验更好，但短线温度超过 80° 仍不宜追加。"
    )
    q3_foot_cls = "warn"
    q3_foot = "操作建议：继续大涨需要「大盘重回牛市趋势 + 机构持续减空 + 基差走强」配合，单凭一天中阳线不够。"

    # Q4 继续大跌
    q4_big = "防「顶部退潮大跌」；弱势加空区反而少暴跌"
    q4_body = (
        "实测反常识但训练段/样本外一致：真大跌（5天跌超3%）高发在顶部过热退潮时（概率 71% vs 平时 38%）；"
        "而跌到弱势后机构大举加空、隐波升高时，随后 5 天跌超 3% 概率反而只有 <b>6%</b>（平时 38%）——对冲保护已进场，更多是磨底。"
    )
    q4_foot_cls = ""
    q4_foot = "怎么用：看到防回调警报要坚决防大跌；已经跌到弱势加空区时别在低位恐慌割肉（但也别提前重仓抄底）。"

    q4 = f"""
<div class="rh-q4">
  <div class="rh-qcard">
    <div class="rh-qh">❶ 是不是跌不动了、在酝酿反弹？</div>
    <div class="rh-qbig">{esc(q1_big)}</div>
    <div class="rh-qbody">{q1_body}</div>
    <div class="rh-qfoot {q1_foot_cls}">{q1_foot}</div>
  </div>
  <div class="rh-qcard">
    <div class="rh-qh">❷ 反弹过热、有回调风险吗？（强项）</div>
    <div class="rh-qbig" style="color:#0e6e3d">{esc(q2_big[:46]) + ("…" if len(q2_big) > 46 else "")}</div>
    <div class="rh-qbody">{q2_body}</div>
    <div class="rh-qfoot {q2_foot_cls}">{q2_foot}</div>
  </div>
  <div class="rh-qcard">
    <div class="rh-qh">❸ 还会继续大涨吗？</div>
    <div class="rh-qbig">{esc(q3_big)}</div>
    <div class="rh-qbody">{q3_body}</div>
    <div class="rh-qfoot {q3_foot_cls}">{q3_foot}</div>
  </div>
  <div class="rh-qcard">
    <div class="rh-qh">❹ 还会继续大跌吗？</div>
    <div class="rh-qbig">{esc(q4_big)}</div>
    <div class="rh-qbody">{q4_body}</div>
    <div class="rh-qfoot {q4_foot_cls}">{q4_foot}</div>
  </div>
</div>
"""

    # ===== 3. 主表：7 大宽基短线节奏体检表 =====
    trs = []
    for sk in RM.INDEX_ORDER:
        r = last_rows[sk]
        s = last_st[sk]
        name = RM.RHYTHM_INDEX_MAP[sk]["name"]
        v_code = RM.RHYTHM_INDEX_MAP[sk]["v"]
        td0 = (
            f'<td style="text-align:left"><b style="font-size:13px">{esc(name)}</b> <span class="rh-muted">{v_code}</span><br>'
            f'{pct_html(r["r1"])} <span class="rh-muted">/ 5日 {pct_html(r["r5"], 1)}</span></td>'
        )
        td1 = (
            f'<td style="text-align:left"><span class="rh-badge" style="color:{s["color"]};background:{s["bg"]}">{esc(s["short"])}</span><br>'
            f'<span class="rh-tag {s["kind"]}">{esc(s["tag"])}</span></td>'
        )
        why_show = "<br>".join(f"· {esc(w)}" for w in s["why"][:2])
        td2 = (
            f'<td style="text-align:left">'
            f'<div style="font-weight:600;color:#0f172a;margin-bottom:3px">{esc(s["action"])}</div>'
            f'<div style="font-size:11.3px;color:#64748b;line-height:1.5">{why_show}</div></td>'
        )
        h = s["heat"]
        hcol = "#dc2626" if h >= 80 else ("#ea580c" if h >= 70 else ("#ca8a04" if h >= 55 else "#0284c7"))
        t6 = r["top6"]
        t6_txt = f"{t6:+.2f}%" if t6 is not None else "--"
        t6_act = "减空单·空头撤退" if (t6 or 0) > 0.2 else ("加空单·空头压顶" if (t6 or 0) < -0.2 else "空单变化不大")
        t6_cls = "num-up" if (t6 or 0) > 0.2 else ("num-down" if (t6 or 0) < -0.2 else "num-zero")
        td3 = (
            f'<td style="text-align:left"><span class="rh-heat-num" style="color:{hcol}">{h:.0f}°</span>'
            f'<div class="rh-bar-bg"><i style="left:calc({min(99.5, max(0.5, h))}% - 1px)"></i></div>'
            f'<div class="rh-muted">RSI {r["rsi6"]:.0f} · 偏离20日 {r["dev20"]:+.1f}%</div></td>'
        )
        ev = s["evid"]
        boxes = "".join(f'<i class="rh-evid-b{" on" if it["ok"] else ""}"></i>' for it in ev["items"])
        miss = [it["short"] for it in ev["items"] if not it["ok"]]
        tip_txt = "；".join(f"{it['label']}：{'✓ 已满足' if it['ok'] else '✗ 未满足'}（{it['val']}）" for it in ev["items"])
        miss_txt = "4格全齐！" if not miss else "缺：" + "、".join(miss[:2]) + ("…" if len(miss) > 2 else "")
        td4 = (
            f'<td style="text-align:left" title="{esc(tip_txt)}">'
            f'<span class="rh-evid-cells">{boxes}</span><b>{ev["n"]}/4</b><br>'
            f'<span class="rh-muted" style="font-size:10.5px">{esc(miss_txt)}</span></td>'
        )
        td5 = (
            f'<td style="text-align:left"><b class="{t6_cls}">{t6_txt}</b><br>'
            f'<span style="font-size:11px">{t6_act}</span><br>'
            f'<span class="rh-muted">全市场均值 {mkt_t6:+.2f}%</span></td>'
        )
        qb = r["qb"]
        qb_txt = f"基差走强 {qb:+.1f}点" if (qb is not None and qb >= 0) else (f"基差走弱 {qb:+.1f}点" if qb is not None else "基差--")
        qb_cls = "num-up" if (qb or 0) >= 0 else "num-down"
        td6 = (
            f'<td style="text-align:left;font-size:11.5px">{esc(_pcr_text(r["pcr_vp"]))}<br>'
            f'<span class="{qb_cls}" style="font-size:11px">{esc(qb_txt)}</span></td>'
        )
        trs.append("<tr>" + td0 + td1 + td2 + td3 + td4 + td5 + td6 + "</tr>")

    main_table = f"""
<div class="rh-card">
  <div class="rh-card-h">
    <div class="rh-card-t">7 大宽基短线节奏体检表<span class="rh-card-s">状态互斥，每个指数每天只落在一档；温度计和承接格每天都更新</span></div>
    <div class="rh-muted">配色约定：红=偏多/上涨 · 绿=偏空/回调风险</div>
  </div>
  <div class="rh-table-wrap">
    <table class="rh-table">
      <colgroup><col style="width:10%"><col style="width:11%"><col style="width:31%"><col style="width:12%"><col style="width:12%"><col style="width:12%"><col style="width:12%"></colgroup>
      <thead><tr><th>指数（当日/近5日）</th><th>今日节奏状态</th><th>怎么做 + 为什么（大白话）</th><th>短线热度温度</th><th>底部承接证据</th><th>机构期货空单(5日)</th><th>期权与基差旁证</th></tr></thead>
      <tbody>{"".join(trs)}</tbody>
    </table>
  </div>
  <div style="font-size:11.5px;color:#64748b;margin-top:8px;line-height:1.65">
    <b>温度计怎么看：</b>一半看 RSI6（涨速快慢），一半看成交 PCR 拥挤度（买认购追涨挤不挤；没有期权分位的用偏离 20 日线幅度代替）。温度 ≥80° 说明短线很烫，但要等机构背离才触发强警报。
    &nbsp;｜&nbsp; <b>底部承接 4 格怎么看：</b>①跌超卖(RSI6&lt;32) ②跌离20日线远(&lt;-3%) ③本品种机构5日减空 ④当天翻红或基差走强。鼠标放在方格上可看具体数值。
  </div>
</div>
"""

    # ===== 4. 近 90 日信号红绿灯 =====
    n = len(dates)
    w = min(90, n)
    t0 = n - w
    detail_map = {}
    default_keys = {}
    rows_html = []
    for sk in RM.INDEX_ORDER:
        name = RM.RHYTHM_INDEX_MAP[sk]["name"]
        # 默认选中：该指数最近一次 TOP_WARN，其次最近一次 BOT_CONFIRM，都没有则最后一天
        pick_t = None
        for want in ("TOP_WARN", "BOT_CONFIRM", "BOT_WATCH"):
            for u in range(n - 1, t0 - 1, -1):
                if states[sk][u]["state"] == want:
                    pick_t = u
                    break
            if pick_t is not None:
                break
        if pick_t is None:
            pick_t = t - 1
        default_keys[sk] = f"{sk}_{pick_t}"

        cells = []
        for u in range(t0, n):
            s = states[sk][u]
            rr = series["per_idx"][sk][u]
            key = f"{sk}_{u}"
            bg = CELL_BG[s["state"]]
            cells.append(f'<i class="rh-dot{" active" if u == pick_t else ""}" data-k="{key}" style="background:{bg}" title="{esc(rr["date"])} · {esc(s["short"])}"></i>')
            why_txt = "".join(f"<li>{esc(x)}</li>" for x in s["why"])
            r1h = f"{rr['r1_f']:+.2f}%" if rr["r1_f"] is not None else "未满"
            r5h = f"{rr['r5_f']:+.2f}%" if rr["r5_f"] is not None else "未满"
            uph = f"{rr['up5']:+.2f}%" if rr["up5"] is not None else "--"
            dnh = f"{rr['dn5']:+.2f}%" if rr["dn5"] is not None else "--"
            if s["state"] == "TOP_WARN":
                verdict = f'<b style="color:#0e6e3d">命中判断：随后5日收跌了 ✓</b>' if (rr["r5_f"] is not None and rr["r5_f"] < 0) else (f'<b style="color:#c81e1e">未按预期下跌 ✗</b>' if rr["r5_f"] is not None else "事后未满5日")
            elif s["state"] in ("BOT_CONFIRM", "BOT_WATCH"):
                verdict = f'<b style="color:#c81e1e">随后5日收涨 ✓</b>' if (rr["r5_f"] is not None and rr["r5_f"] > 0) else (f'<b style="color:#0e6e3d">随后5日收跌 ✗</b>' if rr["r5_f"] is not None else "事后未满5日")
            else:
                verdict = '<span style="color:#64748b">环境状态（不计单次胜负，看上方体检表怎么用）</span>'

            detail_map[key] = (
                f'<div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px">'
                f'<div><b>{esc(name)} · {esc(rr["date"])}</b>（收盘 {rr["close"]:.2f}，当日 {rr["r1"]:+.2f}%）'
                f'&nbsp;<span class="rh-badge" style="color:{s["color"]};background:{s["bg"]}">{esc(s["label"])}</span> <span class="rh-tag {s["kind"]}">{esc(s["tag"])}</span></div>'
                f'<div>温度 <b>{s["heat"]:.0f}°</b> · 承接证据 <b>{s["evid"]["n"]}/4</b> 格</div></div>'
                f'<div style="margin:4px 0">理由：<ul style="margin:2px 0 4px 18px;padding:0">{why_txt}</ul></div>'
                f'<div>当时应对建议：{esc(s["action"])}</div>'
                f'<div style="margin-top:4px;border-top:1px dashed #cbd5e1;padding-top:4px">'
                f'事后走势：次日 {r1h} ｜ <b>随后5日收盘 {r5h}</b>（5日内最高 {uph} / 最低 {dnh}） &nbsp;→&nbsp; {verdict}</div>'
            )

        last_s = states[sk][t]
        rows_html.append(
            f'<div class="rh-dot-row"><div class="rh-dot-nm">{esc(name)}</div>'
            f'<div class="rh-dot-strip">{"".join(cells)}</div>'
            f'<div class="rh-dot-latest" style="color:{last_s["color"]}">{esc(last_s["short"])}</div></div>'
        )

    legend_items = [
        ("TOP_WARN", "防回调警报（看跌强信号）"),
        ("BOT_CONFIRM", "右侧反弹（参考）"),
        ("BOT_WATCH", "左侧承接观察"),
        ("UP_HOLD", "趋势未坏"),
        ("DOWN_WATCH", "弱势磨底"),
        ("CHOP", "震荡观望"),
    ]
    legend_html = "".join(f'<span><i class="sw" style="background:{CELL_BG[k]}"></i>{esc(txt)}</span>' for k, txt in legend_items)
    default_html = detail_map[default_keys["zz1000"]]

    timeline_html = f"""
<div class="rh-card">
  <div class="rh-card-h">
    <div class="rh-card-t">近 {w} 个交易日信号红绿灯<span class="rh-card-s">每一格 = 一天；点任意格子看当天的信号理由和后来 5 天怎么走（默认展示各指数最近一次信号）</span></div>
  </div>
  <div class="rh-legend" style="margin-bottom:10px">{legend_html}</div>
  <div class="rh-dots-wrap">{"".join(rows_html)}</div>
  <div class="rh-detail-box" id="rh-cell-detail">{default_html}</div>
</div>
"""
    # 存下全部详情，供 JS 切换
    payload = json.dumps(detail_map, ensure_ascii=False).replace("</script", "<\\/script")

    # ===== 5. 真实成绩单 =====
    score_rows = []
    meta_rows = [
        {"g": "TOP", "sk": "TOP_WARN", "title": "过热防回调警报（看跌避险）", "cond": "RSI6>75 + 买购拥挤(PCR分位<20%) + 机构加空或基差走弱（且机构未大举减空）", "tag": "盲测强信号（参数从未改过）", "dsign": -1},
        {"g": "BOT_OK", "sk": "BOT_CONFIRM", "title": "右侧反弹信号（看涨博反抽）", "cond": "弱势/近10日跌过 + 当日涨>1.5%中阳 + 全市场机构5日减空>0.2%", "tag": "参考信号（非首次盲测）", "dsign": 1},
        {"g": "BOT_LO", "sk": "BOT_WATCH", "title": "左侧承接观察（看涨·已降级）", "cond": "RSI6<32 跌超卖 + 全市场机构5日减空>0", "tag": "仅观察·勿重仓", "dsign": 1},
        {"g": "UP_ENV", "sk": "UP_HOLD", "title": "站上均线·趋势未坏（偏多环境）", "cond": "收盘价在20日线上 且 20日线向上 且 RSI6<85", "tag": "环境参考·不计单次押注", "dsign": 1},
        {"g": "DN_ENV", "sk": "DOWN_WATCH", "title": "弱势磨底区（偏空环境）", "cond": "压在20日线下 且（机构加空/市场减空为负/全市场多数走弱）", "tag": "环境参考·不计单次押注", "dsign": -1},
    ]
    for item in meta_rows:
        gkey, skey, title, cond, tag = item["g"], item["sk"], item["title"], item["cond"], item["tag"]
        dsign = item["dsign"]
        is_long = dsign > 0
        ev_is = RM.evaluate_group(series, states, gkey, "2025-04-01", "2026-07-20", dir_sign=dsign)
        ev_oos = RM.evaluate_group(series, states, gkey, "2026-07-21", "2026-12-31", dir_sign=dsign)
        c_is = fmt_ev_stat(ev_is, is_long)
        c_oos = fmt_ev_stat(ev_oos, is_long)
        if ev_oos.get("n"):
            path_s = (
                f'<div>平均冲高 <b class="num-up">{ev_oos["mean_up5"]:+.2f}%</b> / 最深跌 <b class="num-down">{ev_oos["mean_dn5"]:+.2f}%</b></div>'
                f'<div class="rh-muted">弹超3% {ev_oos["up3_pct"]:.0f}%(平时{ev_oos["base_up3_pct"]:.0f}%) · 跌超3% {ev_oos["dn3_pct"]:.0f}%(平时{ev_oos["base_dn3_pct"]:.0f}%)</div>'
            )
        else:
            path_s = "--"
        if skey == "TOP_WARN":
            concl = "<b style='color:#0e6e3d'>真好使，重点信。</b>规则从首轮冻结后一字没改，7/21 后盲测命中率反而比训练期更高（93% vs 77%）。"
        elif skey == "BOT_CONFIRM":
            concl = "能看到「一波弹性」（5日冲超3%概率翻倍），但收盘守不住（收涨率40%）。所以只能小仓短线抢一口就跑，不能当反转重仓。"
        elif skey == "BOT_WATCH":
            concl = "<b style='color:#b87514'>认栽降级。</b>训练期胜率 73%，一到 7/21 后真实下跌市胜率就掉到 34%（跟没信号一样）。这就是为什么旧模型抄底总不准。"
        elif skey == "UP_HOLD":
            concl = f"在 7/21 后震荡市里 5 日收涨率只有 {ev_oos['win_pct']:.0f}%（平时 {ev_oos['base_win_pct']:.0f}%）、平均冲高仅 +{ev_oos['mean_up5']:.2f}%，证明「站回20日线」不是追涨理由。"
        else:
            concl = f"5 日收跌率 {ev_oos['win_pct']:.0f}% 反而低于平时的 {ev_oos['base_win_pct']:.0f}%——弱势区常有技术反抽，它的作用是「提醒环境弱别重仓抄底」，不是「明天必跌」。"
        score_rows.append([
            f'<td style="text-align:left"><b>{esc(title)}</b><br><span class="rh-tag">{esc(tag)}</span></td>',
            f'<td style="text-align:left">{esc(cond)}</td>',
            f'<td style="text-align:left">{c_is}</td>', f'<td style="text-align:left">{c_oos}</td>',
            f'<td style="text-align:left">{path_s}</td>', f'<td style="text-align:left">{concl}</td>',
        ])
    score_html_rows = ["<tr>" + "".join(r) + "</tr>" for r in score_rows]
    score_table = f"""
<div class="rh-card">
  <div class="rh-card-h">
    <div class="rh-card-t">每类信号的真实成绩单（不藏丑、不吹牛）<span class="rh-card-s">同类信号间隔满 5 个交易日才记一次新信号，去掉一波行情重复计算的虚高胜率</span></div>
  </div>
  <div class="rh-table-wrap">
    <table class="rh-table">
      <colgroup><col style="width:18%"><col style="width:18%"><col style="width:15%"><col style="width:15%"><col style="width:18%"><col style="width:16%"></colgroup>
      <thead><tr><th>信号类型</th><th>怎么触发（大白话）</th><th>7/21前 训练期</th><th>7/21后 样本外</th><th>7/21后 信号后5天路径</th><th>我们的真实结论</th></tr></thead>
      <tbody>{"".join(score_html_rows)}</tbody>
    </table>
  </div>
  <div style="font-size:11.5px;color:#64748b;margin-top:8px;line-height:1.7">
    <b>为什么要分成两列：</b>7/21 之前是长达 16 个月的大牛市（沪深300 有 57% 时间在 60 日线上方），模型在牛市里学抄底「一抄一个准」（73%），但那只是「牛市回调后还会创新高」的环境红利。
    7/21 之后大盘转入震荡下跌市（112 个交易日 0 天符合牛市趋势条件），抄底尺子就失灵了。所以本框架把<b>经过盲测的「防回调」</b>作为核心强信号，把<b>左侧抄底降级为观察</b>，剩下的交给模拟仓每天实时记账检验。
    注：「环境参考」类状态触发条件宽松、包含大量普通日子，表中的收涨率/收跌率只用于说明所处环境的倾向，不对它们做单次买卖押注（模拟仓中也不记入命中统计）。
  </div>
</div>
"""

    out = (
        '<div class="rh-wrap">'
        + PK_SECTION("① 短线顶底与节奏研判（优先看这个 · 未来 3~5 个交易日）")
        + banner + q4 + main_table + timeline_html + score_table
        + "</div>"
        + """
<div class="rh-mid-divider">
  <div class="t">② 以下为「中线仓位与品种结构参考」（辅助 · 未来 5~10 个交易日，原六支柱模型）</div>
  <div class="s">你关心的短线顶底与大涨大跌已在上方给出；下面保留原来的参考仓位档位（70%/50%/30%/10%/0%）、板块多空名单和席位/基差明细，作为中线仓位管理的辅助。日常做 T 或短线波段以①的节奏判断为主，参考仓位档位辅助控制总敞口。</div>
</div>
"""
    )
    js = build_js(payload)
    return out, js


def PK_SECTION(title):
    return f'<div class="section-title">{title}</div>'


def build_js(detail_payload):
    # 纯普通字符串，不使用 f-string，避免花括号转义坑
    return (
        "var RH_DETAILS = " + detail_payload + ";\n"
        + r"""
(function () {
  var stripHost = document.querySelectorAll('.rh-dot-strip');
  function onClick(e) {
    var t = e.target.closest('.rh-dot');
    if (!t) return;
    var k = t.getAttribute('data-k');
    var all = document.querySelectorAll('.rh-dot.active');
    for (var i = 0; i < all.length; i++) all[i].classList.remove('active');
    t.classList.add('active');
    var box = document.getElementById('rh-cell-detail');
    if (box && RH_DETAILS[k]) box.innerHTML = RH_DETAILS[k];
  }
  for (var i = 0; i < stripHost.length; i++) {
    stripHost[i].addEventListener('click', onClick);
  }
  var goBtn = document.getElementById('rh-go-sim');
  if (goBtn) {
    goBtn.addEventListener('click', function () {
      if (typeof window.__fundSwitchTab === 'function') {
        window.__fundSwitchTab(1, true);
      } else {
        location.hash = 'sim-portfolio';
      }
    });
  }
})();
"""
    )
