#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""资金追踪「首页」页面生成 —— 衍生品资金/机构方向综合解读（纯标准库，可直接由 update.py 调用）。

运行：
    python home/gen_html.py

输入（均由 update.py 在调用本脚本前已更新）：
    home/panel.json              中金所期货全合约行情/OI、期权持仓成交、各会员持仓排名（IPv4 直连 CFFEX）
    basis/history.json           近月基差年化、IO/HO/MO ATM 与 25Δ IV、偏斜、ETF 期权 PCR 与隐波
    etf-flow/snapshot.json       宽基 ETF 份额与收盘价（模型内统一滞后 1 个交易日使用）

输出：
    home/index.html              独立页面（也被根目录 build_page.py 提取集成进 fund-track/index.html 的首个 Tab）
    home/analysis.json           结构化结论快照（供复盘与其他工具读取）

防过拟合与口径承诺（写进页面与数据文件）：
    - 模型权重与方向在 2026-07-21 之前已按经济学先验 + 三折一致性冻结；2026-07-21 ~ 最新为样本外（OOS），未参与调参。
    - 所有信号在 T 日收盘后可得；回测按 T+1 开盘或收盘调仓（严格次日执行，不吃 T 日尾盘前收益）。
    - 页面同时披露「分档事件前瞻收益/胜率」与「五档仓位净值策略」，如实展示模型强项（偏空避险、压缩回撤）与边界（追多信号同步偏滞后、不保证每次反弹抄底都赢）。
"""
from __future__ import annotations

import html
import json
import math
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "get-data"))

import page_kit as PK  # noqa: E402
import deriv_model as DM  # noqa: E402
import deriv_features as DF  # noqa: E402
import rhythm_model as RM  # noqa: E402
import rhythm_section as RS  # noqa: E402


def esc(s) -> str:
    return html.escape(str(s), quote=True)


def fmt_pct(v, digits=2, sign=True) -> str:
    if v is None:
        return "--"
    return (f"{v:+.{digits}f}%" if sign else f"{v:.{digits}f}%")


def pct_span(v, digits=2) -> str:
    if v is None:
        return '<span class="num-zero">--</span>'
    cls = "num-up" if v > 0 else ("num-down" if v < 0 else "num-zero")
    return f'<span class="{cls}">{v:+.{digits}f}%</span>'


def signed_span(v, digits=1, suffix="") -> str:
    if v is None:
        return '<span class="num-zero">--</span>'
    cls = "num-up" if v > 0 else ("num-down" if v < 0 else "num-zero")
    return f'<span class="{cls}">{v:+.{digits}f}{esc(suffix)}</span>'


def int_chg_span(v) -> str:
    """净空单变化手数：正=加空（偏空，绿色警示/负向）。此处统一颜色语义：对现货利好(减空)=红，利空(加空)=绿！"""
    if v is None:
        return '<span class="num-zero">--</span>'
    bull = -v  # 减空为利好
    cls = "num-up" if bull > 0 else ("num-down" if bull < 0 else "num-zero")
    sign = "+" if v > 0 else ""
    return f'<span class="{cls}">{sign}{int(round(v)):,}</span>'


def pill(text, kind="mid"):
    # kind: bull(红涨) / bear(绿跌) / warm(琥珀偏多) / cool(蓝绿偏空) / neutral
    return f'<span class="fh-pill fh-p-{kind}">{esc(text)}</span>'


def label_kind(label_dir: str) -> str:
    return {"偏多配置": "bull", "温和偏多": "warm", "中性观察": "neutral", "偏空减仓": "cool", "看空离场": "bear"}.get(label_dir, "neutral")


def score_cell(score100) -> str:
    """小分值格（-100~100），正红淡底、负绿淡底，用于六支柱矩阵展示。"""
    if score100 is None:
        return '<td class="num-zero">--</td>'
    cls = "fh-sc-pos" if score100 >= 15 else ("fh-sc-pos2" if score100 >= 5 else ("fh-sc-neg" if score100 <= -15 else ("fh-sc-neg2" if score100 <= -5 else "fh-sc-mid")))
    txt = f"{score100:+.0f}"
    return f'<td class="{cls}" style="font-variant-numeric:tabular-nums">{txt}</td>'


# ════════════════════════════════════════════════════════════════════════
# 品种级 β 弹性与方向逻辑加工
# ════════════════════════════════════════════════════════════════════════
def compute_beta_table(res):
    dates, spot = res["dates"], res["spot"]
    out = {}
    for label, lo, hi in (("oos", "2026-07-21", "2026-12-31"), ("is", "2025-11-20", "2026-07-20")):
        idxs = [i for i, d in enumerate(dates) if lo <= d <= hi]
        hs_r = [(spot["hs300"][i] / spot["hs300"][i - 1] - 1.0) for i in idxs]
        mh = sum(hs_r) / len(hs_r)
        vh = sum((r - mh) ** 2 for r in hs_r)
        for sk in DM.INDEX_ORDER:
            rs = [(spot[sk][i] / spot[sk][i - 1] - 1.0) for i in idxs]
            ms = sum(rs) / len(rs)
            cov = sum((a - ms) * (b - mh) for a, b in zip(rs, hs_r))
            beta = cov / vh if vh else 1.0
            up_d = [(spot[sk][i] / spot[sk][i - 1] - 1.0) * 100.0 for i in idxs if spot["hs300"][i] > spot["hs300"][i - 1]]
            dn_d = [(spot[sk][i] / spot[sk][i - 1] - 1.0) * 100.0 for i in idxs if spot["hs300"][i] < spot["hs300"][i - 1]]
            corr = cov / math.sqrt(max(1e-18, sum((a - ms) ** 2 for a in rs) * vh))
            out.setdefault(sk, {})[label] = {
                "beta": round(beta, 2), "corr": round(corr, 2),
                "up_avg": round(sum(up_d) / len(up_d), 2) if up_d else None,
                "dn_avg": round(sum(dn_d) / len(dn_d), 2) if dn_d else None,
            }
    return out


def fmt_item_raw(it, t):
    r = it["raw"][t]
    if r is None:
        return "--", "--"
    key = it["key"]
    unit = it["unit"]
    if key in ("qann_pct", "t20_pct", "pv_pct", "skew_pct"):
        # pct 存的是 0~1 分位
        return f"{r*100:.0f}% 分位", ""
    if key == "qann_chg5":
        return f"{r:+.2f} pct", "5日年化基差变化"
    if key == "quad":
        # 反推说明文字（根据正负）
        return f"{r:+.2f}", "持仓×涨跌共振值"
    if key == "zx5" or key == "top6_5":
        return f"{r:+.2f}% OI", "5日减空占比"
    if key == "po_chg10":
        return f"{r:+.3f}", "持仓PCR 10日变化"
    if key == "iv_chg5":
        return f"{r:+.2f} vol", "隐波 5 日变化"
    if key == "etf_flow":
        return f"{r:+.1f} 亿", "5日净申购估算"
    return f"{r:+.2f}", ""


def build_index_cards_data(res, beta_tbl):
    dates, spot, model = res["dates"], res["spot"], res["model"]
    t = len(dates) - 1
    out = []
    for sk in DM.INDEX_ORDER:
        meta = DM.INDEX_META[sk]
        m = model[sk]
        sa = spot[sk]
        sm3 = m["score_ma3"][t] or 0.0
        raw_s = m["score"][t]
        chg1 = (sa[t] / sa[t - 1] - 1) * 100
        chg5 = (sa[t] / sa[t - 5] - 1) * 100
        chg20 = (sa[t] / sa[t - 20] - 1) * 100
        ma20, ma60 = m["ma20"][t], m["ma60"][t]
        pos20_txt = "MA20上方" if (ma20 and sa[t] >= ma20) else "MA20下方"
        # 支柱得分
        pillars = {}
        for pname in DM.PILLAR_WEIGHTS:
            v = m["pillars"][pname][t]
            pillars[pname] = round(v * 100, 1) if v is not None else None

        # 子项明细
        items_out = []
        w_pillar = DM.PILLAR_WEIGHTS
        # 支柱内权重归一计算有效权重
        eff_w = {}
        for pname in w_pillar:
            its = [it for it in m["items"] if it["pillar"] == pname]
            tw = sum(it["w_in"] for it in its)
            for it in its:
                eff_w[it["key"]] = w_pillar[pname] * (it["w_in"] / tw if tw else 0)
        for it in m["items"]:
            rstr, rsub = fmt_item_raw(it, t)
            sc = it["sc"][t]
            contrib = (eff_w[it["key"]] * sc * 100.0) if sc is not None else None
            why = it["why_up"] if (sc is not None and sc >= 0) else it["why_dn"]
            items_out.append({
                "pillar": it["pillar"], "label": it["label"], "raw": rstr, "sub": rsub,
                "sc": round(sc * 100, 1) if sc is not None else None,
                "w": round(eff_w[it["key"]] * 100, 1),
                "contrib": round(contrib, 2) if contrib is not None else None,
                "why": why,
            })
        pos_items = sorted([x for x in items_out if x["contrib"] is not None], key=lambda x: -x["contrib"])[:3]
        neg_items = sorted([x for x in items_out if x["contrib"] is not None], key=lambda x: x["contrib"])[:3]

        # 一句话核心逻辑：按六支柱强弱提炼品种个性（带特异数值，避免七行雷同模板）
        p_dict = pillars
        b_lvl_val = None
        SHORT_DESC = {
            "基差定价": (f"基差分位{b_lvl_val:.0f}%贴水浅" if b_lvl_val is not None else "基差偏强", "基差走弱/贴水深"),
            "持仓量价": ("量价持仓偏多(增仓上涨)" if (p_dict.get("持仓量价") or 0) > 30 else "持仓结构尚可", "增仓下跌/持仓结构弱"),
            "席位多空": ("机构席位减空" if (p_dict.get("席位多空") or 0) > 30 else "席位减空", "席位加空压制"),
            "期权PCR": ("期权保险撤除", "持仓PCR升·买认沽保险"),
            "隐波偏斜": ("隐波/偏斜修复", "隐波偏斜压制"),
            "被动ETF": ("ETF净申购流入", "ETF净赎回"),
        }
        # 特异读数：基差分位取本品种主映射 qann_pct 分位（从 items 取）
        b_lvl_val = None
        for it0 in m["items"]:
            if it0["key"] == "qann_pct" and it0["raw"][t] is not None:
                b_lvl_val = it0["raw"][t] * 100
                break
        SHORT_DESC["基差定价"] = (f"基差分位{b_lvl_val:.0f}%高位" if b_lvl_val is not None else "基差偏强", f"基差分位偏低({b_lvl_val:.0f}%)" if b_lvl_val is not None else "基差偏弱")
        ranked_p = sorted(p_dict.items(), key=lambda kv: -(kv[1] if kv[1] is not None else -999))
        top_p = [k for k, v in ranked_p if v is not None and v >= 25][:2]
        low_p = [k for k, v in ranked_p if v is not None and v <= -5][:2]
        up_part = "、".join(SHORT_DESC[k][0] for k in top_p) if top_p else "衍生信号温和偏多"
        dn_part = "、".join(SHORT_DESC[k][1] for k in low_p) if low_p else "空头压制项少"
        core_logic = up_part + ("；" if dn_part != "空头压制项少" else "，") + (("拖累：" + dn_part) if dn_part != "空头压制项少" else dn_part)

        beta_o = beta_tbl[sk]["oos"]
        beta_i = beta_tbl[sk]["is"]
        # 角色定位与 β 说明
        b = beta_o["beta"]
        beta_desc = f"高 β 进攻型（对沪深300 β≈{b:.2f}）" if b >= 1.5 else ("低 β 防御型（β≈" + f"{b:.2f}" + "）" if b < 0.8 else f"中 β 核心型（β≈{b:.2f}）")

        # 系列（供详情切换或图表）：近120日 sm3
        sm_series = [round(x * 100, 2) if x is not None else None for x in m["score_ma3"][-120:]]

        out.append({
            "sk": sk, "name": meta["name"], "proxy": meta["proxy"], "etf_label": (meta["proxy"].split("（")[0] if "（" in meta["proxy"] else meta["proxy"]),
            "role": meta["role"], "opt_note": meta["opt_note"],
            "close": round(sa[t], 2), "chg1": round(chg1, 2), "chg5": round(chg5, 2), "chg20": round(chg20, 2),
            "ma20": round(ma20, 2) if ma20 else None, "ma60": round(ma60, 2) if ma60 else None, "pos20": pos20_txt,
            "score": round(raw_s * 100, 1), "sm3": round(sm3 * 100, 1), "sm3_raw": round(sm3, 4),
            "label_dir": m["label_dir"][t], "label_short": m["label_short"][t], "pos_ref": m["pos_dir"][t], "conf": m["conf"][t],
            "pillars": pillars, "items": items_out,
            "up_reasons": [f"{x['label']}（贡献 {x['contrib']:+.1f}，当前 {x['raw']}）" for x in pos_items if (x["contrib"] or 0) > 0],
            "dn_reasons": [f"{x['label']}（贡献 {x['contrib']:+.1f}，当前 {x['raw']}）" for x in neg_items if (x["contrib"] or 0) < 0],
            "core_logic": core_logic, "beta": b, "beta_desc": beta_desc,
            "beta_oos": beta_o, "beta_is": beta_i,
            "sm_series": sm_series,
        })
    return out


def compute_picks(res, cards_data):
    """看涨 / 看跌品种名单（清晰分层、严格互斥）：
      1) 看涨主线（确定性共振）：自身进入最高偏多档(pos_ref>=0.7)且「机构期货质量分(席位+持仓均值)>0」的品种，按共振强度取 Top3；
      2) 进攻弹性备选（高 β 博弹性）：未进主线、但自身偏多(pos_ref>=0.5)且 β≥1.7 的高弹性品种 Top2（明确提示须右侧确认）；
      3) 看跌信号名单 / 相对弱项：
         - 若市场偏空：列自身触发偏空/看空档(pos_ref<=0.1)的品种（真正看空信号）；
         - 若市场偏多：明确声明「当前无市场级单边看跌信号」，仅列出剩余品种中「席位加空最明显」的 2 个作为【相对回避/防跑输提示】（卡片上同时显示其真实方向档位，避免误读为做空指令）；
      4) 高 β 领跌压力测试：列出若市场转跌时 β 最高、跌幅放大最猛的品种，以及低 β 防御避风港（上证50）。
    """
    mkt_pos = res["market"]["rows"][-1]["pos_ref"]
    inst_qual = {}
    for c in cards_data:
        s6 = c["pillars"].get("席位多空") or 0.0
        s2 = c["pillars"].get("持仓量价") or 0.0
        inst_qual[c["sk"]] = round(0.5 * s6 + 0.5 * s2, 1)

    # 1. 看涨主线（pos_ref>=0.7 且 inst_qual>0，按 inst_qual 为主排序）
    main_pool = [c for c in cards_data if c["pos_ref"] >= 0.7 and inst_qual[c["sk"]] > 0]
    main_pool.sort(key=lambda c: -(inst_qual[c["sk"]] + c["sm3_raw"] * 50))
    bull_blue = main_pool[:3]

    # 2. 进攻弹性备选（未进主线的 β≥1.7 且自身偏多品种）
    used_sk = {c["sk"] for c in bull_blue}
    grow_pool = [c for c in cards_data if c["sk"] not in used_sk and c["beta"] >= 1.7 and c["pos_ref"] >= 0.5 and (c["pillars"].get("席位多空") or 0) >= -10]
    grow_pool.sort(key=lambda c: -c["sm3_raw"])
    bull_elastic = grow_pool[:2]
    used_sk.update(c["sk"] for c in bull_elastic)

    # 3. 看跌信号名单 / 相对弱项（严格与看涨互斥）
    remain = [c for c in cards_data if c["sk"] not in used_sk]
    active_bears = sorted([c for c in remain if c["pos_ref"] <= 0.1], key=lambda c: c["sm3_raw"])
    remain_by_seat = sorted(remain, key=lambda c: (c["pillars"].get("席位多空") or 0))
    is_market_bearish = (mkt_pos <= 0.15 or len(active_bears) > 0)
    if mkt_pos <= 0.15:
        bear_headline = "市场处偏空/看空档：以下为模型自身触发减仓/看空信号的品种（真看空信号）"
        bear_list = active_bears[:3]
        for c in remain_by_seat:
            if len(bear_list) >= 3:
                break
            if c not in bear_list:
                bear_list.append(c)
        bear_mode = "signal"
    else:
        bear_mode = "relative"
        bear_headline = "当前无市场级单边看跌信号（不做空指数）；以下为「机构席位加空较多」的相对弱项，提示防跑输而非做空"
        bear_list = active_bears[:2]
        for c in remain_by_seat:
            if len(bear_list) >= 2:
                break
            if (c["pillars"].get("席位多空") or 0) < 0 and c not in bear_list:
                bear_list.append(c)
    high_beta_stress = sorted(cards_data, key=lambda c: -c["beta"])[:2]

    def enrich(c, role_txt):
        s6 = c["pillars"].get("席位多空") or 0
        s2 = c["pillars"].get("持仓量价") or 0
        qual_desc = "席位与持仓同向配合" if (s6 > 0 and s2 > 0) else ("席位偏多但持仓走弱" if (s6 > 0 and s2 <= 0) else ("席位加空但持仓偏多" if (s6 < 0 and s2 > 0) else "期货持仓结构偏弱"))
        reasons = [
            f"自身信号「{c['label_dir']}」参考仓 {int(c['pos_ref']*100)}%；机构期货结构：{qual_desc}（席位 {s6:+.0f} / 持仓 {s2:+.0f}）",
            f"{c['beta_desc']}（沪深300 涨日均 {c['beta_oos']['up_avg']:+.2f}% / 跌日均 {c['beta_oos']['dn_avg']:+.2f}%）",
        ]
        if c["up_reasons"]:
            reasons.append("主要支撑：" + c["up_reasons"][0])
        if c["dn_reasons"]:
            reasons.append("主要顾虑：" + c["dn_reasons"][0])
        return {
            "sk": c["sk"], "name": c["name"], "proxy": c["proxy"], "etf_label": c["etf_label"],
            "label_dir": c["label_dir"], "sm3": c["sm3"], "beta": c["beta"], "inst_qual": inst_qual[c["sk"]],
            "pos_ref": c["pos_ref"], "role_tag": role_txt, "reasons": reasons,
        }

    out = {
        "bull_blue": [enrich(c, "看涨主线") for c in bull_blue],
        "bull_grow_core": [],
        "bull_elastic": [enrich(c, "弹性备选·待右侧") for c in bull_elastic],
        "bear_list": [enrich(c, ("看跌信号·减仓" if c["pos_ref"] <= 0.1 else "结构弱项·非做空") if bear_mode == "relative" else ("看跌信号·减仓" if c["pos_ref"] <= 0.1 else "相对弱项")) for c in bear_list],
        "bear_headline": bear_headline,
        "bear_mode": bear_mode,
        "high_beta_stress": [enrich(c, "高β领跌风险") for c in high_beta_stress],
        "active_bears_n": sum(1 for c in cards_data if c["pos_ref"] <= 0.1),
        "inst_qual": inst_qual,
        "bull_total_n": sum(1 for c in cards_data if c["pos_ref"] >= 0.5),
        "bear_total_n": sum(1 for c in cards_data if c["pos_ref"] <= 0.1),
    }
    blue_names = "、".join(x["name"] for x in out["bull_blue"]) or "暂无高共振看涨主线"
    grow_names = "、".join(x["name"] for x in out["bull_elastic"]) or "暂无右侧确认前的高β进攻推荐"
    weak_names = "、".join(x["name"] for x in out["bear_list"]) or "无明显弱项"
    stress_names = "、".join(x["name"] for x in out["high_beta_stress"])
    if bear_mode == "relative":
        risk_txt = f"当前没有触发模型偏空/看空信号的指数（不作单边做空判断）；相对偏弱、需防跑输的是 {weak_names}（机构期货端席位偏加空，确定性弱于上述看涨主线）。"
    else:
        risk_txt = f"当前偏空/看空信号明确指向 {weak_names}（减仓优先级高）。"
    out["summary_line"] = (
        f"【看涨主线】{blue_names}（方向分高且机构期货席位、量价持仓同向配合）；"
        f"【进攻弹性备选】{grow_names}（β 高、弹性大，但期货端有增仓下跌或分歧，须右侧确认）。"
        f"【看跌与风险】{risk_txt}一旦市场未来整体转入偏空/看空档，领跌弹性最大的品种通常是 {stress_names}（β≈2.5~2.7），最抗跌的避风港是上证50（β≈0.56）。"
    )
    return out


# ════════════════════════════════════════════════════════════════════════
# 明细表数据准备
# ════════════════════════════════════════════════════════════════════════
def build_variety_table(res):
    dates, panel, feats, raw = res["dates"], res["panel"], res["feats"], res["raw_ctx"]
    n = len(dates)
    P = panel["daily"]
    rows = []
    for v in DF.VARS:
        f_arr = [P[d]["fut"][v] for d in dates]
        oi_t, oi_t1, oi_t5 = f_arr[n - 1]["oi"], f_arr[n - 2]["oi"], f_arr[n - 6]["oi"]
        s_arr = [raw["spot"][DF.VAR_META[v]["name"].split("（")[0] if False else {"IF": "hs300", "IH": "sz50", "IC": "zz500", "IM": "zz1000"}[v]][i] for i in range(n)]
        net_d1 = f_arr[n - 1]["sc20"] - f_arr[n - 1]["lc20"]
        net_d5 = sum(f_arr[n - 1 - k]["sc20"] - f_arr[n - 1 - k]["lc20"] for k in range(5))
        net_stock = f_arr[n - 1]["s20"] - f_arr[n - 1]["l20"]
        q_pct = feats[f"qann_pct60_{v}"][n - 1]
        qann = raw["q_ann"][v][n - 1]
        nann = raw["n_ann"][v][n - 1]
        bv = (res["basis_list"][-1].get("varieties") or {}).get(v, {})
        oi5_pct = (oi_t / oi_t5 - 1) * 100 if oi_t5 else None
        oi1_pct = (oi_t / oi_t1 - 1) * 100 if oi_t1 else None
        chg1 = (s_arr[n - 1] / s_arr[n - 2] - 1) * 100
        rows.append({
            "v": v, "name": DF.VAR_META[v]["short"], "spot": round(s_arr[n - 1], 2), "chg1": round(chg1, 2),
            "oi": oi_t, "oi1_pct": round(oi1_pct, 2) if oi1_pct is not None else None,
            "oi5_pct": round(oi5_pct, 2) if oi5_pct is not None else None,
            "l20": f_arr[n - 1]["l20"], "s20": f_arr[n - 1]["s20"], "net_stock": net_stock,
            "net_ratio_pct": round(net_stock / oi_t * 100, 2) if oi_t else None,
            "net_d1": net_d1, "net_d5": net_d5,
            "near": f_arr[n - 1]["near"], "near_ann": round(nann, 2) if nann is not None else None,
            "q": f_arr[n - 1]["q"], "q_dte": f_arr[n - 1]["q_dte"], "qann": round(qann, 2) if qann is not None else None,
            "q_pct": round(q_pct * 100, 0) if q_pct is not None else None,
            "q_basis_pct": round((f_arr[n - 1]["q_c"] / s_arr[n - 1] - 1) * 100, 2) if f_arr[n - 1].get("q_c") else None,
        })
    return rows


def build_seats_table(res):
    dates, panel = res["dates"], res["panel"]
    n = len(dates)
    P = panel["daily"]
    seat_names = set(m for d in dates for m in P[d]["seats"])
    # 取全市场持仓规模（多+空均值）最大的前 14 家 + 六机构，保证覆盖主力
    avg_pos = {}
    for m in seat_names:
        pos_list = []
        for d in dates[-20:]:
            sv = P[d]["seats"].get(m)
            if sv:
                l = sum(sv.get(v, [0] * 7)[0] or 0 for v in DF.VARS)
                s = sum(sv.get(v, [0] * 7)[2] or 0 for v in DF.VARS)
                pos_list.append(l + s)
        avg_pos[m] = sum(pos_list) / len(pos_list) if pos_list else 0
    top_members = sorted(seat_names, key=lambda m: -avg_pos[m])[:14]

    grp6_names = ("中信期货", "国泰君安", "海通期货", "华泰期货", "东证期货", "银河期货")
    rows = []
    for m in top_members:
        def net_short_chg_at(u):
            sv = P[dates[u]]["seats"].get(m)
            if not sv:
                return None
            s_tot = sum((sv.get(v, [0]*7)[3] or 0) - (sv.get(v, [0]*7)[1] or 0) for v in DF.VARS)
            return s_tot
        d1s = net_short_chg_at(n - 1)
        d5s = sum(x for x in (net_short_chg_at(u) for u in range(n - 5, n)) if x is not None)
        sv_last = P[dates[n - 1]]["seats"][m]
        l_tot = sum((sv_last.get(v) or [0]*7)[0] or 0 for v in DF.VARS)
        s_tot = sum((sv_last.get(v) or [0]*7)[2] or 0 for v in DF.VARS)
        vol_tot = sum((sv_last.get(v) or [0]*7)[4] or 0 for v in DF.VARS)
        net_stock = s_tot - l_tot
        # 分品种 5 日净空单 Δ
        by_v_d5 = {}
        for v in DF.VARS:
            by_v_d5[v] = sum(((P[dates[u]]["seats"].get(m, {}).get(v, [0]*7)[3] or 0) - (P[dates[u]]["seats"].get(m, {}).get(v, [0]*7)[1] or 0))
                             for u in range(n - 5, n) if v in P[dates[u]]["seats"].get(m, {}))
        turn = vol_tot / (l_tot + s_tot) if (l_tot + s_tot) else 0
        t_type = "短线交易型(高换手)" if turn >= 1.5 else ("持仓/套保型(低换手)" if turn <= 0.8 else "均衡型")
        rows.append({
            "name": m, "is_zx": m == "中信期货", "in6": m in grp6_names,
            "l": l_tot, "s": s_tot, "net_stock": net_stock, "net_d1": d1s, "net_d5": d5s,
            "by_v_d5": by_v_d5, "turn": round(turn, 2), "t_type": t_type,
        })
    # 六机构合计与全前20合计行
    for label, members in (("【六大头部席位合计】", [m for m in grp6_names if m in seat_names]), ("【全部可见席位合计】", sorted(seat_names))):
        d1s = sum(((P[dates[n-1]]["seats"].get(m, {}).get(v, [0]*7)[3] or 0) - (P[dates[n-1]]["seats"].get(m, {}).get(v, [0]*7)[1] or 0))
                  for m in members for v in DF.VARS if v in P[dates[n-1]]["seats"].get(m, {}))
        d5s = sum(((P[dates[u]]["seats"].get(m, {}).get(v, [0]*7)[3] or 0) - (P[dates[u]]["seats"].get(m, {}).get(v, [0]*7)[1] or 0))
                  for u in range(n - 5, n) for m in members for v in DF.VARS if v in P[dates[u]]["seats"].get(m, {}))
        l_tot = sum(P[dates[n-1]]["seats"].get(m, {}).get(v, [0]*7)[0] for m in members for v in DF.VARS if v in P[dates[n-1]]["seats"].get(m, {}))
        s_tot = sum(P[dates[n-1]]["seats"].get(m, {}).get(v, [0]*7)[2] for m in members for v in DF.VARS if v in P[dates[n-1]]["seats"].get(m, {}))
        by_v = {}
        for v in DF.VARS:
            by_v[v] = sum(((P[dates[u]]["seats"].get(m, {}).get(v, [0]*7)[3] or 0) - (P[dates[u]]["seats"].get(m, {}).get(v, [0]*7)[1] or 0))
                          for u in range(n - 5, n) for m in members if v in P[dates[u]]["seats"].get(m, {}))
        rows.append({"name": label, "is_zx": label.startswith("【六"), "in6": True,
                     "l": l_tot, "s": s_tot, "net_stock": s_tot - l_tot, "net_d1": d1s, "net_d5": d5s,
                     "by_v_d5": by_v, "turn": None, "t_type": "合计参考", "summary_row": True})
    return rows


def build_opt_table(res):
    dates, raw, feats, basis_list = res["dates"], res["raw_ctx"], res["feats"], res["basis_list"]
    n = len(dates)
    rows = []
    for o, v, label in (("IO", "IF", "IO 沪深300股指期权"), ("HO", "IH", "HO 上证50股指期权"), ("MO", "IM", "MO 中证1000股指期权")):
        po = raw["pcr_oi"][o][n - 1]
        po10 = (po - raw["pcr_oi"][o][n - 11]) if (po is not None and raw["pcr_oi"][o][n - 11] is not None) else None
        po_pct = feats[f"pcr_oi_pct60_{v}"][n - 1]
        pv = raw["pcr_vol"][o][n - 1]
        pv5 = DF.mean_hist(raw["pcr_vol"][o], n - 1, 5)
        pv_pct = feats[f"pcr_vol_ma5_pct60_{v}"][n - 1]
        iv = raw["iv_atm"][o][n - 1]
        iv_chg5 = (iv - raw["iv_atm"][o][n - 6]) if (iv is not None and raw["iv_atm"][o][n - 6] is not None) else None
        iv_pct = feats[f"iv_pct60_{v}"][n - 1]
        # 偏斜 rr 与 put25/call25 分位
        bv = (basis_list[-1].get("iv") or {}).get(o) or {}
        rr = bv.get("rr")
        rr_pct = feats[f"rr_ratio_pct60_{v}"][n - 1]
        # 情绪解读
        if po10 is not None and po10 > 0.04:
            sig = "持仓PCR显著上升 → 机构买认沽加保险，防跌情绪升温"
        elif po10 is not None and po10 < -0.04:
            sig = "持仓PCR显著下降 → 撤保险/卖沽承接，风险偏好回升"
        else:
            sig = "持仓PCR小幅波动，保险端未现剧烈单边押注"
        if pv_pct is not None and pv_pct >= 0.8:
            sig += "；成交PCR高分位（短线恐慌拥挤，反向留意超调）"
        elif pv_pct is not None and pv_pct <= 0.2:
            sig += "；成交PCR低分位（认沽交易清淡或认购亢奋，情绪偏热）"
        rows.append({
            "code": o, "label": label, "opt_note": f"映射 {v} / {DF.VAR_META[v]['short']}",
            "po": po, "po10": po10, "po_pct": round(po_pct * 100, 0) if po_pct is not None else None,
            "pv": pv, "pv5": round(pv5, 3) if pv5 else None, "pv_pct": round(pv_pct * 100, 0) if pv_pct is not None else None,
            "iv": iv, "iv_chg5": iv_chg5, "iv_pct": round(iv_pct * 100, 0) if iv_pct is not None else None,
            "rr": rr, "skew_pct": round(rr_pct * 100, 0) if rr_pct is not None else None,
            "sig": sig, "is_etf": False,
        })
    # ETF 期权（创业板 / 科创50）
    for ek, label in (("CYB", "创业板 ETF 期权"), ("KCB", "科创50 ETF 期权")):
        po = raw["etf_pcr_oi"][ek][n - 1]
        po10 = (po - raw["etf_pcr_oi"][ek][n - 11]) if (po is not None and raw["etf_pcr_oi"][ek][n - 11] is not None) else None
        po_pct = feats[f"etf_pcr_oi_pct60_{ek}"][n - 1]
        pv = raw["etf_pcr_vol"][ek][n - 1]
        pv5 = DF.mean_hist(raw["etf_pcr_vol"][ek], n - 1, 5)
        pv_pct = feats[f"etf_pcr_vol_pct60_{ek}"][n - 1]
        qv = raw["etf_qvix_lag1"][ek][n - 1]
        qv_chg5 = (qv - raw["etf_qvix_lag1"][ek][n - 6]) if (qv is not None and raw["etf_qvix_lag1"][ek][n - 6] is not None) else None
        qv_pct = feats[f"etf_qvix_pct60_{ek}"][n - 1]
        sig = ("持仓PCR上升（加认沽保护）" if (po10 or 0) > 0.04 else ("持仓PCR下降（保险需求降温）" if (po10 or 0) < -0.04 else "持仓PCR持平"))
        sig += "；隐波/ QVIX 高位未回落" if (qv_pct is not None and qv_pct > 0.6) else "；隐波未处极端高位"
        rows.append({
            "code": ek, "label": label, "opt_note": f"ETF期权专属 · 标的{ek}ETF（IV已滞后1日使用）",
            "po": po, "po10": po10, "po_pct": round(po_pct * 100, 0) if po_pct is not None else None,
            "pv": pv, "pv5": round(pv5, 3) if pv5 else None, "pv_pct": round(pv_pct * 100, 0) if pv_pct is not None else None,
            "iv": round(qv, 2) if qv is not None else None, "iv_chg5": qv_chg5, "iv_pct": round(qv_pct * 100, 0) if qv_pct is not None else None,
            "rr": None, "skew_pct": None,
            "sig": sig + "（IV列：11-18前为官方QVIX，其后为校准自算ATM隐波）" if ek == "KCB" else sig,
            "is_etf": True,
        })
    return rows


def build_etf_table(res):
    etf_daily = res["etf_data"]["daily"]
    n = len(etf_daily)
    grp_map = [("宽基·沪深300", "沪深300ETF", "IF"), ("宽基·上证50", "上证50ETF", "IH"),
               ("宽基·中证500", "中证500ETF", "IC"), ("宽基·中证1000", "中证1000ETF", "IM"),
               ("宽基·创业板", "创业板ETF", "CYB"), ("宽基·科创50", "科创50ETF", "KCB")]
    out = []
    for g, label, tag in grp_map:
        flows = []
        scales_last = 0.0
        for i in range(max(1, n - 20), n):
            r1, r0 = etf_daily[i]["rows"], etf_daily[i - 1]["rows"]
            s = 0.0
            for c, row in r1.items():
                if row.get("group") == g and c in r0 and r0[c].get("shares") is not None:
                    s += (row["shares"] - r0[c]["shares"]) * (row.get("price") or 0) / 1e8
            flows.append(s)
        for c, row in etf_daily[n - 1]["rows"].items():
            if row.get("group") == g:
                scales_last += (row.get("scale") or 0) / 1e8
        out.append({
            "label": label, "grp": g, "tag": tag, "date": etf_daily[n - 1]["date"],
            "d1": round(flows[-1], 1), "d5": round(sum(flows[-5:]), 1), "d20": round(sum(flows), 1),
            "scale": round(scales_last, 1),
        })
    return out


# ════════════════════════════════════════════════════════════════════════
# 页面 CSS（追加进第一个 <style> 块，确保 Shadow DOM 抽取时完整保留）
# ════════════════════════════════════════════════════════════════════════
EXTRA_CSS = """
  /* ── 首页专属组件（重排清爽版）── */
  .fh-rate-simple { font-size: 12px; color: var(--text-secondary); background: rgba(255,255,255,0.85); border: 1px solid var(--card-border); border-radius: 8px; padding: 7px 12px; margin-bottom: 12px; line-height: 1.6; }
  .fh-sec-wrap { margin-top: 6px; }

  /* Hero 核心驾驶舱 */
  .fh-hero { margin-top: 4px; margin-bottom: 6px; }
  .fh-banner {
    position: relative; overflow: hidden;
    background: linear-gradient(120deg, #ffffff 0%, #fffaf4 65%, #fff5ea 100%);
    border: 1px solid #ead8be; border-left: 6px solid var(--red);
    border-radius: 14px; padding: 16px 20px; margin-bottom: 12px;
    display: grid; grid-template-columns: minmax(220px, 1.05fr) minmax(360px, 1.55fr) minmax(270px, 1.15fr);
    gap: 20px; align-items: center; box-shadow: 0 2px 10px rgba(31,41,55,0.04);
  }
  .fh-b-label { font-size: 12px; color: var(--text-secondary); font-weight: 600; letter-spacing: .3px; }
  .fh-b-verdict { font-size: 32px; font-weight: 800; margin: 4px 0 6px; line-height: 1.2; letter-spacing: .5px; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .fh-b-meta { font-size: 11.5px; color: var(--text-secondary); }
  .fh-b-metrics { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); border-left: 1px solid rgba(31,41,55,0.08); }
  .fh-bm { padding: 2px 14px; border-right: 1px solid rgba(31,41,55,0.08); }
  .fh-bm:last-child { border-right: none; }
  .fh-bm .k { font-size: 11.5px; color: var(--text-secondary); margin-bottom: 4px; }
  .fh-bm .v { font-size: 23px; font-weight: 700; line-height: 1.2; color: var(--text); }
  .fh-bm .s { font-size: 11px; color: var(--text-secondary); margin-top: 4px; white-space: nowrap; }
  .fh-prog { height: 5px; background: #f1e8da; border-radius: 99px; overflow: hidden; margin-top: 5px; width: 90%; }
  .fh-prog i { display: block; height: 100%; background: linear-gradient(90deg, #f59e0b, #d92b2b); border-radius: 99px; }
  .fh-b-act { background: rgba(255,255,255,0.88); border: 1px solid #efe2cc; border-radius: 10px; padding: 10px 13px; font-size: 12.3px; line-height: 1.7; color: #263244; }
  .fh-b-act .h { font-size: 11.5px; font-weight: 700; color: var(--accent); margin-bottom: 3px; }

  .fh-qgrid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
  .fh-qcard {
    background: var(--card-bg); border: 1px solid var(--card-border);
    border-radius: 12px; padding: 14px 16px 12px; display: flex; flex-direction: column;
    box-shadow: 0 1px 4px rgba(31,41,55,0.03);
  }
  .fh-qcard.c1 { border-top: 3px solid var(--red); }
  .fh-qcard.c2 { border-top: 3px solid #d97706; }
  .fh-qcard.c3 { border-top: 3px solid #2563eb; }
  .fh-qh { display: flex; align-items: center; gap: 8px; font-size: 13.5px; font-weight: 700; color: var(--text); margin-bottom: 8px; }
  .fh-qno { display: inline-flex; align-items: center; justify-content: center; width: 21px; height: 21px; border-radius: 50%; font-size: 12px; color: #fff; background: var(--accent); flex-shrink: 0; }
  .fh-qcard.c1 .fh-qno { background: var(--red); }
  .fh-qcard.c2 .fh-qno { background: #d97706; }
  .fh-qcard.c3 .fh-qno { background: #2563eb; }
  .fh-qbig { font-size: 20px; font-weight: 800; line-height: 1.3; margin-bottom: 10px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .fh-qi { display: flex; align-items: baseline; gap: 8px; padding: 5px 0; border-top: 1px dashed rgba(31,41,55,0.08); font-size: 12.3px; line-height: 1.5; }
  .fh-qi .lb { color: var(--text-secondary); flex-shrink: 0; min-width: 52px; font-size: 11.5px; }
  .fh-qi .vl { color: #1f2937; flex: 1; }
  .fh-qi .vl b { font-weight: 700; }

  .fh-threshold-note { font-size: 11px; color: #8b98a9; margin: 8px 2px 2px; line-height: 1.6; }

  .fh-pill { display: inline-block; padding: 2px 8px; border-radius: 5px; font-size: 11.5px; font-weight: 600; white-space: nowrap; border: 1px solid transparent; }
  .fh-p-bull { background: rgba(217,43,43,0.12); color: #c81e1e; border-color: rgba(217,43,43,0.32); }
  .fh-p-warm { background: rgba(217,43,43,0.06); color: #d04b36; border-color: rgba(217,43,43,0.2); }
  .fh-p-cool { background: rgba(18,134,74,0.08); color: #12864a; border-color: rgba(18,134,74,0.25); }
  .fh-p-bear { background: rgba(18,134,74,0.14); color: #0e6e3d; border-color: rgba(18,134,74,0.38); }
  .fh-p-neutral { background: rgba(107,114,128,0.1); color: #4b5563; border-color: rgba(107,114,128,0.25); }

  .fh-sc-pos { background: rgba(217,43,43,0.16); color: #c81e1e; font-weight: 700; }
  .fh-sc-pos2 { background: rgba(217,43,43,0.06); color: #d04b36; font-weight: 600; }
  .fh-sc-neg { background: rgba(18,134,74,0.16); color: #0e6e3d; font-weight: 700; }
  .fh-sc-neg2 { background: rgba(18,134,74,0.06); color: #12864a; font-weight: 600; }
  .fh-sc-mid { background: rgba(148,163,184,0.06); color: #64748b; }

  .fh-row { cursor: pointer; transition: background 0.15s; }
  .fh-row:hover { background: rgba(184,117,20,0.05); }
  .fh-row.sel { outline: 2px solid var(--accent); outline-offset: -2px; background: rgba(184,117,20,0.08); }

  /* 品种明细卡：内嵌工具栏，无悬空按钮行 */
  .fh-detail-box { background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 12px; padding: 14px 16px; margin-top: 14px; }
  .fh-detail-bar { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px 14px; padding-bottom: 12px; margin-bottom: 12px; border-bottom: 1px solid var(--card-border); }
  .fh-detail-bar .t { font-size: 13.5px; font-weight: 700; color: var(--text); }
  .fh-detail-bar .t small { font-weight: 400; font-size: 11.5px; color: var(--text-secondary); margin-left: 8px; }
  .fh-btn-row { display: flex; flex-wrap: wrap; gap: 6px; }

  .fh-pick-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
  .fh-pick-card { background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 12px; padding: 12px 13px; display: flex; flex-direction: column; }
  .fh-pick-card h4 { font-size: 13px; font-weight: 700; margin-bottom: 6px; display: flex; align-items: center; justify-content: space-between; gap: 6px; }
  .fh-pick-note { font-size: 11px; color: var(--text-secondary); line-height: 1.55; background: #f8fafc; border-radius: 6px; padding: 5px 8px; margin-bottom: 6px; }
  .fh-pick-item { border-top: 1px dashed rgba(31,41,55,0.12); padding: 8px 0 6px; }
  .fh-pick-item:last-child { padding-bottom: 2px; }
  .fh-pick-hd { display: flex; justify-content: space-between; align-items: center; gap: 4px; font-size: 12.5px; font-weight: 700; margin-bottom: 3px; }
  .fh-pick-sub { font-size: 10.5px; color: #8b98a9; margin-bottom: 3px; }
  .fh-pick-rs { font-size: 11.4px; color: #475569; line-height: 1.6; }

  .fh-subj-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; margin-top: 12px; }
  .fh-subj { background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 10px; padding: 10px 12px; }
  .fh-subj h5 { font-size: 12.3px; margin-bottom: 6px; color: var(--text); display: flex; justify-content: space-between; align-items: center; gap: 4px; }
  .fh-subj p { font-size: 11.5px; line-height: 1.7; color: var(--text-secondary); }

  details.fh-fold { margin-top: 12px; background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 10px; padding: 10px 14px; }
  details.fh-fold summary { cursor: pointer; font-size: 12.5px; font-weight: 600; color: var(--text); user-select: none; }
  details.fh-fold summary:hover { color: var(--accent); }
  details.fh-fold .fh-fold-body { margin-top: 10px; }

  .fh-jump-bar {
    margin-top: 18px; background: linear-gradient(90deg, #f8faff, #ffffff);
    border: 1px solid #d8e3f8; border-radius: 12px; padding: 13px 18px;
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px;
  }
  .fh-jump-bar .t { font-size: 14px; font-weight: 700; color: #1e3a8a; margin-bottom: 3px; }
  .fh-jump-bar .s { font-size: 12px; color: var(--text-secondary); line-height: 1.6; }

  .fh-controls { display: flex; flex-wrap: wrap; gap: 8px 14px; align-items: center; margin-bottom: 10px; font-size: 12px; }
  .fh-btn {
    border: 1px solid var(--card-border); background: #f8fafc; color: var(--text);
    padding: 4px 12px; border-radius: 999px; cursor: pointer; font-size: 12px; font-family: inherit; transition: all .15s;
  }
  .fh-btn:hover { border-color: var(--accent); color: var(--accent); }
  .fh-btn.active { background: #1e293b; color: #fff; border-color: #1e293b; font-weight: 600; }
  .fh-btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; font-weight: 600; padding: 7px 18px; font-size: 12.5px; }
  .fh-btn.primary:hover { filter: brightness(1.05); color: #fff; }
  .fh-select { border: 1px solid var(--card-border); border-radius: 6px; padding: 4px 8px; font-size: 12px; background: var(--card-bg); color: var(--text); }
  .fh-two-col { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; align-items: start; }
  .fh-panel { background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 12px; padding: 13px 15px; }
  .fh-panel h4 { font-size: 13px; margin-bottom: 9px; }
  .fh-quad-wrap { display: flex; justify-content: center; }
  .fh-legend { font-size: 11px; color: var(--text-secondary); line-height: 1.65; margin-top: 8px; }
  .fh-a { color: var(--blue); text-decoration: none; }
  .fh-a:hover { text-decoration: underline; }
  .fh-flow-bar { display: inline-block; height: 6px; border-radius: 3px; vertical-align: middle; margin-right: 4px; }

  .section-title { margin-top: 22px; margin-bottom: 10px; }
  .fh-appendix-note { font-size: 12px; color: var(--text-secondary); margin: 18px 0 0; padding-top: 10px; border-top: 1px dashed var(--card-border); }

  @media (max-width: 1180px) {
    .fh-banner { grid-template-columns: 1fr 1fr; }
    .fh-b-act { grid-column: span 2; }
    .fh-pick-grid, .fh-subj-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  }
  @media (max-width: 820px) {
    .fh-banner, .fh-qgrid, .fh-two-col { grid-template-columns: 1fr; }
    .fh-b-act { grid-column: span 1; }
    .fh-b-metrics { border-left: none; }
    .fh-qbig { font-size: 18px; }
  }
"""


# ════════════════════════════════════════════════════════════════════════
# 各区块 HTML 拼装
# ════════════════════════════════════════════════════════════════════════
def build_hero_html(res, cards_data, picks):
    mkt = res["market"]["rows"][-1]
    dates = res["dates"]
    t = len(dates) - 1
    sm_now = mkt["score_ma3"] or 0.0
    sm_5ago = res["market"]["rows"][max(0, t - 5)]["score_ma3"] or 0.0
    sm_delta = sm_now - sm_5ago
    beh = res["beh"]["behavior"][t]

    pos_pct = int(mkt["pos_ref"] * 100)
    dir_color = "var(--red)" if mkt["pos_ref"] >= 0.5 else ("var(--green)" if mkt["pos_ref"] <= 0.1 else "#b87514")
    border_col = "var(--red)" if mkt["pos_ref"] >= 0.5 else ("var(--green)" if mkt["pos_ref"] <= 0.1 else "#d97706")

    blue_sm = (mkt["score_blue"] or 0.0) * 100
    grow_sm = (mkt["score_grow"] or 0.0) * 100
    if blue_sm - grow_sm >= 15:
        style_txt = f"蓝筹偏强（{blue_sm:+.0f} > 成长 {grow_sm:+.0f}）"
    elif grow_sm - blue_sm >= 15:
        style_txt = f"成长更强（{grow_sm:+.0f} > 蓝筹 {blue_sm:+.0f}）"
    else:
        style_txt = f"大小盘均衡（{blue_sm:+.0f} / {grow_sm:+.0f}）"

    oi5, oi1 = beh["oi_chg5"] or 0.0, beh["oi_chg1"] or 0.0
    b_label = "主动加仓做多" if mkt["b_score"] >= 0.15 else ("主动减仓防守" if mkt["b_score"] <= -0.15 else "多空存量拉锯")
    if 0 < mkt["b_score"] < 0.15:
        b_label = "温和加仓 / 减空"
    elif -0.15 < mkt["b_score"] < 0:
        b_label = "小幅减仓 / 加空"
    b_cls = "num-up" if mkt["b_score"] > 0.05 else ("num-down" if mkt["b_score"] < -0.05 else "")
    b_sub = "净买入/减空占优" if mkt["b_score"] > 0.05 else ("净卖出/加空占优" if mkt["b_score"] < -0.05 else "多空力量接近平衡")

    etf_t = build_etf_table(res)
    etf5_all = sum(x["d5"] for x in etf_t)
    io_p = res["raw_ctx"]["pcr_oi"]["IO"][t]
    io_p10 = io_p - res["raw_ctx"]["pcr_oi"]["IO"][t - 10] if io_p and res["raw_ctx"]["pcr_oi"]["IO"][t - 10] else 0.0
    ins_txt = "在买认沽保险防跌" if io_p10 > 0.03 else ("在撤保险转乐观" if io_p10 < -0.03 else "保险仓位平稳")

    bmain = "、".join(f"<b>{esc(x['name'])}</b>" for x in picks["bull_blue"]) or "暂无强共振主线"
    bgrow = "、".join(f"<b>{esc(x['name'])}</b>" for x in picks["bull_elastic"]) or "暂无（未达右侧门槛）"
    bweak = "、".join(f"<b>{esc(x['name'])}</b>" for x in picks["bear_list"]) or "无"
    stress_txt = "、".join(x["name"].replace("中证", "").replace("上证", "") for x in picks["high_beta_stress"][:2]) or "中证1000"
    weak_cap = "相对弱项" if picks["bear_mode"] == "relative" else "偏空信号"
    weak_extra = "（非做空）" if picks["bear_mode"] == "relative" else ""

    q1_cls = "num-up" if mkt["pos_ref"] >= 0.5 else ("num-down" if mkt["pos_ref"] <= 0.1 else "")
    # 精炼操作指引
    act_short = (
        f"上限 {pos_pct}% 分批参与，逢回调加不追高；优先 {esc(picks['bull_blue'][0]['name']) if picks['bull_blue'] else '大盘蓝筹'} 主线。"
        + ("机构保险未撤保，保留现金应对回撤。" if io_p10 > 0.03 else "保险端未加码，按档位纪律执行。")
    )

    return f"""
    <div class="fh-hero">
      <div class="fh-banner" style="border-left-color:{border_col}">
        <div>
          <div class="fh-b-label">市场短期方向结论 · 未来 5~10 个交易日</div>
          <div class="fh-b-verdict" style="color:{dir_color}">{esc(mkt['label_short'])}<span class="fh-pill" style="font-size:12px;background:rgba(255,255,255,.85);border-color:{border_col};color:{dir_color}">{esc(mkt['label_dir'])}</span></div>
          <div class="fh-b-meta">截至 {esc(dates[t])} 收盘 ｜ 置信度：{esc(mkt['conf'])} ｜ T+1 现货参考</div>
        </div>
        <div class="fh-b-metrics">
          <div class="fh-bm">
            <div class="k">参考现货仓位</div>
            <div class="v" style="color:{dir_color}">{pos_pct}%</div>
            <div class="fh-prog"><i style="width:{pos_pct}%"></i></div>
            <div class="s">五档上限 70% 不梭哈</div>
          </div>
          <div class="fh-bm">
            <div class="k">方向综合分 (3日均)</div>
            <div class="v {'num-up' if sm_now >= 0 else 'num-down'}">{sm_now*100:+.1f}</div>
            <div class="s">较5日前 <span class="{'num-up' if sm_delta>=0 else 'num-down'}">{sm_delta*100:+.1f}</span></div>
          </div>
          <div class="fh-bm">
            <div class="k">边际资金行为</div>
            <div class="v" style="font-size:18px;padding-top:2px">{esc(beh['tag'][:6])}</div>
            <div class="s">{esc(b_sub)}</div>
          </div>
        </div>
        <div class="fh-b-act"><div class="h">一句话执行策略</div>{act_short}</div>
      </div>

      <div class="fh-qgrid">
        <div class="fh-qcard c1">
          <div class="fh-qh"><span class="fh-qno">1</span>短期现货：看涨还是看跌？</div>
          <div class="fh-qbig {q1_cls}">{esc(mkt['label_short'])}</div>
          <div class="fh-qi"><span class="lb">多空家数</span><span class="vl"><b>{picks['bull_total_n']} 个偏多</b> · {picks['bear_total_n']} 个偏空（共7指数）</span></div>
          <div class="fh-qi"><span class="lb">风格结构</span><span class="vl">{esc(style_txt)}</span></div>
          <div class="fh-qi"><span class="lb">操作定位</span><span class="vl">现货仓位参考 <b>{pos_pct}%</b>，偏空信号优先防守</span></div>
        </div>
        <div class="fh-qcard c2">
          <div class="fh-qh"><span class="fh-qno">2</span>资金/机构：加仓还是减仓？</div>
          <div class="fh-qbig {b_cls}" style="font-size:19px">{b_label}</div>
          <div class="fh-qi"><span class="lb">期货持仓</span><span class="vl">5日 OI <b class="num-zero">{oi5:+.2f}%</b>，单日 {oi1:+.2f}%</span></div>
          <div class="fh-qi"><span class="lb">配置买盘</span><span class="vl">宽基 ETF 5日净申赎 <b class="{'num-up' if etf5_all>=0 else 'num-down'}">{etf5_all:+.0f} 亿</b></span></div>
          <div class="fh-qi"><span class="lb">保险动作</span><span class="vl">{ins_txt}（IO PCR 10日 {io_p10:+.3f}）</span></div>
        </div>
        <div class="fh-qcard c3">
          <div class="fh-qh"><span class="fh-qno">3</span>看涨 / 看跌品种是哪些？</div>
          <div class="fh-qbig" style="font-size:18px">蓝筹主线 + 高β右侧备选</div>
          <div class="fh-qi"><span class="lb">看涨主线</span><span class="vl">{bmain}</span></div>
          <div class="fh-qi"><span class="lb">弹性备选</span><span class="vl">{bgrow} <span style="font-size:10.5px;color:#8b98a9">右侧</span></span></div>
          <div class="fh-qi"><span class="lb">{weak_cap}</span><span class="vl">{bweak} <span style="font-size:10.5px;color:#8b98a9">{weak_extra}</span></span></div>
          <div class="fh-qi"><span class="lb">压力测试</span><span class="vl">转跌防 {esc(stress_txt)}；上证50 最抗跌</span></div>
        </div>
      </div>
      <div class="fh-threshold-note">档位阈值（方向分 3 日均值）：≥ +20 偏多配置(70%) ｜ +8~+20 温和偏多(50%) ｜ −8~+8 中性观察(30%) ｜ −20~−8 偏空减仓(10%) ｜ ≤ −20 看空离场(0%)。</div>
    </div>
    """

def build_indices_section(res, cards_data, picks):
    headers = ["品种<br>(参考ETF)", "现价(日涨跌)", "方向结论", "参考仓", "综合分<br>(3日/当日)",
               "基差", "持仓", "席位", "PCR", "隐波", "ETF", "β弹性", "核心多空逻辑（点击行看明细）"]
    rows = []
    order_p = ["基差定价", "持仓量价", "席位多空", "期权PCR", "隐波偏斜", "被动ETF"]
    for c in cards_data:
        code_s = c["proxy"].split("（")[-1].rstrip("）") if "（" in c["proxy"] else c["proxy"]
        td_name = f'<td class="lft"><b>{esc(c["name"])}</b><br><span style="font-size:10.5px;color:#8b98a9">{esc(code_s)}</span></td>'
        td_close = f'<td>{c["close"]:.2f}<br>{pct_span(c["chg1"])}</td>'
        td_lab = f'<td>{pill(c["label_dir"], label_kind(c["label_dir"]))}</td>'
        td_pos = f'<td style="font-weight:700;font-size:13.5px">{int(c["pos_ref"]*100)}%</td>'
        sm_cls = "num-up" if c["sm3"] >= 20 else ("num-down" if c["sm3"] <= -10 else "")
        td_sc = f'<td class="{sm_cls}" style="font-weight:700">{c["sm3"]:+.0f} <span style="font-weight:400;font-size:10.5px;color:#8b98a9">/ {c["score"]:+.0f}</span></td>'
        p_tds = "".join(score_cell(c["pillars"].get(p)) for p in order_p)
        td_beta = f'<td style="font-weight:600">{c["beta"]:.2f}<br><span style="font-size:10px;color:#8b98a9">{"高弹性" if c["beta"]>=1.5 else ("抗跌" if c["beta"]<0.8 else "中弹性")}</span></td>'
        td_logic = f'<td class="lft" style="white-space:normal;min-width:235px;max-width:320px;line-height:1.5;font-size:11.5px;color:#374151">{esc(c["core_logic"])}</td>'
        rows.append(f'<tr class="fh-row" data-sk="{c["sk"]}" title="点击切换下方品种明细">{td_name}{td_close}{td_lab}{td_pos}{td_sc}{p_tds}{td_beta}{td_logic}</tr>')

    tbl = ('<div class="table-wrap"><table style="width:100%;min-width:1120px"><thead><tr>'
           + "".join(f'<th class="{"lft" if i in (0,12) else ""}">{h}</th>' for i, h in enumerate(headers))
           + '</tr></thead><tbody>' + "".join(rows) + '</tbody></table></div>')

    btns = "".join(
        f'<button type="button" class="fh-btn fh-sel-btn{" active" if c["sk"]=="hs300" else ""}" data-sk="{c["sk"]}">{esc(c["name"])}</button>'
        for c in cards_data
    )

    detail_divs = []
    for c in cards_data:
        up_lis = "".join(f"<li>{esc(x)}</li>" for x in c["up_reasons"][:3]) or "<li>暂无显著正向驱动项</li>"
        dn_lis = "".join(f"<li>{esc(x)}</li>" for x in c["dn_reasons"][:3]) or "<li>暂无显著负向拖累项</li>"
        item_rows = []
        for it in c["items"]:
            it_sc = f'<span class="{"num-up" if it["sc"]>=10 else ("num-down" if it["sc"]<=-10 else "")}">{it["sc"]:+.0f}</span>' if it["sc"] is not None else "--"
            item_rows.append([
                esc(it["pillar"]), f'<td class="lft">{esc(it["label"])}</td>',
                f'<b>{esc(it["raw"])}</b>' + (f'<br><span style="font-size:10.5px;color:#8b98a9">{esc(it["sub"])}</span>' if it["sub"] else ""),
                it_sc, f'{it["w"]:.0f}%', signed_span(it["contrib"], 1),
                f'<td class="lft" style="white-space:normal;min-width:240px;font-size:11.5px;line-height:1.5">{esc(it["why"])}</td>',
            ])
        it_headers = ["支柱", "指标", "当前读数", "得分", "权重", "贡献", "多空含义解读"]
        pos_style = "" if c["sk"] == "hs300" else "display:none"
        detail_divs.append(
            f'<div class="fh-detail" id="fh-detail-{c["sk"]}" data-sk="{c["sk"]}" style="{pos_style}">'
            f'<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin-bottom:10px">'
            f'<div><strong style="font-size:14px">{esc(c["name"])}</strong> · {pill(c["label_dir"], label_kind(c["label_dir"]))} 参考仓 {int(c["pos_ref"]*100)}%'
            f'<span style="font-size:11.5px;color:#8b98a9;margin-left:8px">5日 {c["chg5"]:+.2f}% / 20日 {c["chg20"]:+.2f}% · {c["pos20"]} · MA20 {c["ma20"]}</span></div>'
            f'<div style="font-size:11px;color:#8b98a9">参考标的：{esc(c["proxy"])}</div></div>'
            f'<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:10px;margin-bottom:10px;font-size:12px;line-height:1.7">'
            f'<div style="background:rgba(217,43,43,0.04);padding:8px 12px;border-radius:8px"><b style="color:var(--red)">主要利多支撑</b><ul style="padding-left:16px;margin-top:3px">{up_lis}</ul></div>'
            f'<div style="background:rgba(18,134,74,0.04);padding:8px 12px;border-radius:8px"><b style="color:var(--green)">主要利空 / 风险项</b><ul style="padding-left:16px;margin-top:3px">{dn_lis}</ul></div>'
            f'</div>'
            + PK.table(it_headers, item_rows, left_cols=(1, 6))
            + '</div>'
        )

    detail_box = (
        '<div class="fh-detail-box">'
        '<div class="fh-detail-bar"><div class="t">品种明细拆解<small>点击上方总表任意行，或直接点右侧按钮切换</small></div>'
        f'<div class="fh-btn-row">{btns}</div></div>'
        + "".join(detail_divs) + '</div>'
    )
    return (PK.section("① 七大宽基方向总表（方向 · 仓位 · 六支柱信号 · β弹性）")
            + tbl + detail_box)

def build_picks_section(cards_data, picks):
    def card_block(title, badge, items, empty_txt, top_note="", accent="#d92b2b"):
        badge_html = f'<span class="fh-pill fh-p-neutral">{esc(badge)}</span>' if badge else ""
        tn = f'<div class="fh-pick-note">{esc(top_note)}</div>' if top_note else ""
        if not items:
            inner = f'<div style="font-size:12px;color:#8b98a9;padding:8px 0">{esc(empty_txt)}</div>'
        else:
            blocks = []
            for x in items[:3]:
                rs_list = x["reasons"][:2]
                rs = "".join(f"<div>· {esc(r)}</div>" for r in rs_list)
                role_pill = pill(x["role_tag"], "cool" if ("弱" in x["role_tag"] or "回避" in x["role_tag"] or "减仓" in x["role_tag"]) else ("warm" if "弹性" in x["role_tag"] else "bull"))
                etf_code = x["etf_label"].split(" ")[0]
                blocks.append(
                    f'<div class="fh-pick-item"><div class="fh-pick-hd"><span>{esc(x["name"])}</span>{role_pill}</div>'
                    f'<div class="fh-pick-sub">{esc(etf_code)} · 档位 {int(x["pos_ref"]*100)}%仓 · 均分 {x["sm3"]:+.1f}</div>'
                    f'<div class="fh-pick-rs">{rs}</div></div>'
                )
            inner = "".join(blocks)
        return f'<div class="fh-pick-card" style="border-top:3px solid {accent}"><h4>{esc(title)}{badge_html}</h4>{tn}{inner}</div>'

    c1 = card_block("看涨主线 · 确定性", f"{len(picks['bull_blue'])}只", picks["bull_blue"], "当前无强共振主线，不宜追多。", "自身最高偏多档且期货席位/持仓同向", "#d92b2b")
    c2 = card_block("进攻弹性 · 博高β", f"{len(picks['bull_elastic'])}只备选", picks["bull_elastic"], "高β品种未入偏多档，暂不重仓博弹性。", "β≥1.7 且偏多档，涨弹性大须右侧确认", "#f59e0b")
    c3 = card_block("相对弱项 / 偏空", ("看空信号" if picks["bear_mode"] == "signal" else "非做空"), picks["bear_list"], "当前无偏空品种。", ("真偏空减仓信号品种" if picks["bear_mode"] == "signal" else "分数靠后或资金偏弱，仅防跑输非做空"), "#16a34a")
    c4 = card_block("压力测试 · 若转跌", "风险预警", picks["high_beta_stress"], "—", "若市场转跌时跌幅弹性最大的高β品种", "#64748b")

    return (PK.section("② 看涨 / 看跌品种分层名单（方向 × 机构资金 × β弹性）")
            + '<div class="fh-pick-grid">' + c1 + c2 + c3 + c4 + '</div>')

def build_behavior_section(res, variety_rows, seats_rows, etf_rows):
    beh = res["beh"]
    b_now = beh["behavior"][-1]
    # SVG 四象限轨迹图：X = 5日OI变化率%（clip -12..+16），Y = 行为分 b_score（-1..1 或 -80..+80）
    W, H = 560, 380
    pad_l, pad_r, pad_t, pad_b = 56, 24, 30, 44
    plot_w, plot_h = W - pad_l - pad_r, H - pad_t - pad_b

    def to_xy(xv, yv):
        xc = max(-12.0, min(18.0, xv if xv is not None else 0.0))
        yc = max(-0.85, min(0.85, yv if yv is not None else 0.0))
        x = pad_l + (xc - (-12.0)) / (18.0 - (-12.0)) * plot_w
        y = pad_t + (0.85 - yc) / 1.70 * plot_h
        return round(x, 1), round(y, 1)

    # 零轴像素
    x0, y0 = to_xy(0.0, 0.0)
    svg = [f'<svg viewBox="0 0 {W} {H}" width="100%" style="max-width:640px;height:auto;font-family:inherit">']
    # 四个象限底色
    svg.append(f'<rect x="{pad_l}" y="{pad_t}" width="{x0-pad_l:.1f}" height="{y0-pad_t:.1f}" fill="rgba(18,134,74,0.06)"/>')      # 左上：减仓+加多? X减 Y加 → 减空回补(非新增买盘)
    svg.append(f'<rect x="{x0}" y="{pad_t}" width="{pad_l+plot_w-x0:.1f}" height="{y0-pad_t:.1f}" fill="rgba(217,43,43,0.07)"/>') # 右上：增仓+加多 → 主动增仓做多
    svg.append(f'<rect x="{pad_l}" y="{y0}" width="{x0-pad_l:.1f}" height="{pad_t+plot_h-y0:.1f}" fill="rgba(18,134,74,0.10)"/>') # 左下：减仓+偏空 → 减仓撤退
    svg.append(f'<rect x="{x0}" y="{y0}" width="{pad_l+plot_w-x0:.1f}" height="{pad_t+plot_h-y0:.1f}" fill="rgba(234,88,12,0.07)"/>')# 右下：增仓+偏空 → 主动加空/加对冲
    # 轴线与网格
    svg.append(f'<line x1="{x0}" y1="{pad_t}" x2="{x0}" y2="{pad_t+plot_h}" stroke="#94a3b8" stroke-width="1.2"/>')
    svg.append(f'<line x1="{pad_l}" y1="{y0}" x2="{pad_l+plot_w}" y2="{y0}" stroke="#94a3b8" stroke-width="1.2"/>')
    # 象限标签
    svg.append(f'<text x="{pad_l+8}" y="{pad_t+16}" font-size="12" font-weight="700" fill="#b45309">减空回补（总仓缩/平空非新多）</text>')
    svg.append(f'<text x="{pad_l+plot_w-8}" y="{pad_t+16}" text-anchor="end" font-size="12" font-weight="700" fill="#d92b2b">主动增仓做多（新多/减空扩张）</text>')
    svg.append(f'<text x="{pad_l+8}" y="{pad_t+plot_h-8}" font-size="12" font-weight="700" fill="#12864a">减仓撤退（平多离场/防御收缩）</text>')
    svg.append(f'<text x="{pad_l+plot_w-8}" y="{pad_t+plot_h-8}" text-anchor="end" font-size="12" font-weight="700" fill="#ea580c">主动加空 / 加对冲（增仓开空）</text>')
    # 轴标签
    svg.append(f'<text x="{pad_l+plot_w/2}" y="{H-10}" text-anchor="middle" font-size="11.5" fill="#5b6b7f">四品种期货总持仓量 OI 近5日变化率 %（左=减仓，右=增仓）</text>')
    svg.append(f'<text x="16" y="{pad_t+plot_h/2}" text-anchor="middle" font-size="11.5" fill="#5b6b7f" transform="rotate(-90 16 {pad_t+plot_h/2})">资金行为净倾向（下=加空/赎回/保险，上=减空/申购）</text>')
    # 刻度
    for xv in (-10, -5, 0, 5, 10, 15):
        xx, _ = to_xy(xv, 0)
        svg.append(f'<text x="{xx}" y="{y0+14}" text-anchor="middle" font-size="10" fill="#8b98a9">{xv}%</text>')
    # 近 25 个交易日轨迹
    n = len(res["dates"])
    pts = []
    start = max(0, n - 25)
    for u in range(start, n):
        row = beh["behavior"][u]
        xv = row["oi_chg5"] or 0.0
        yv = row["b_score"]
        xx, yy = to_xy(xv, yv)
        pts.append((xx, yy, res["dates"][u], xv, yv))
    poly = " ".join(f"{p[0]},{p[1]}" for p in pts)
    svg.append(f'<polyline points="{poly}" fill="none" stroke="rgba(184,117,20,0.45)" stroke-width="1.6" stroke-dasharray="3,2"/>')
    for i, (xx, yy, d, xv, yv) in enumerate(pts):
        is_last = (i == len(pts) - 1)
        r = 7 if is_last else 3.2
        col = "#d92b2b" if yv >= 0 else "#12864a"
        svg.append(f'<circle cx="{xx}" cy="{yy}" r="{r}" fill="{col}" opacity="{1.0 if is_last else 0.55}" stroke="{"#1f2937" if is_last else "none"}" stroke-width="1.2"><title>{d}：OI 5日 {xv:+.2f}%，行为分 {yv*100:+.1f}</title></circle>')
    # 当前点文字标注
    if pts:
        lx, ly, _, _, _ = pts[-1]
        anchor = "end" if lx > pad_l + plot_w * 0.7 else "start"
        dx = -10 if anchor == "end" else 10
        svg.append(f'<text x="{lx+dx}" y="{ly-10}" text-anchor="{anchor}" font-size="11.5" font-weight="700" fill="#1f2937">{esc(b_now["tag"])}</text>')
        svg.append(f'<text x="{lx+dx}" y="{ly+22}" text-anchor="{anchor}" font-size="10.5" fill="#5b6b7f">最新 {res["dates"][-1]}</text>')
    svg.append('</svg>')
    svg_str = "".join(svg)

    # 四象限解读说明卡 + 当前机构行为证据
    # 计算前20合计净空与5日Δ
    sum_net20 = sum(r["net_stock"] for r in variety_rows)
    sum_netd1 = sum(r["net_d1"] for r in variety_rows)
    sum_netd5 = sum(r["net_d5"] for r in variety_rows)
    # 找六机构合计行
    six_row = next((r for r in seats_rows if r["name"] == "【六大头部席位合计】"), None)
    zx_row = next((r for r in seats_rows if r["is_zx"] and not r.get("summary_row")), None)

    zx5 = (zx_row['net_d5'] if zx_row else 0)
    six5 = (six_row['net_d5'] if six_row else 0)
    io10 = res["raw_ctx"]["pcr_oi"]["IO"][-1] - res["raw_ctx"]["pcr_oi"]["IO"][-11]
    etf5_sum = sum(x['d5'] for x in etf_rows)
    subjects = f"""
    <div class="fh-subj-grid">
      <div class="fh-subj"><h5><span>前20会员（代客汇总）</span>{pill('5日' + ('减空' if sum_netd5<0 else '加空'), 'bull' if sum_netd5<0 else 'bear')}</h5>
      <p>净空单存量 <b>{sum_net20:,} 手</b>；5日变化 <b>{sum_netd5:+,} 手</b>（单日 {sum_netd1:+,}）。代客含套保盘，看趋势不看作自营观点。</p></div>
      <div class="fh-subj"><h5><span>主力席位（中信 / 六机构）</span>{pill('重点跟踪', 'neutral')}</h5>
      <p>中信 5日净空单变化 <b>{zx5:+,} 手</b>；六大头部席位合计 <b>{six5:+,} 手</b>。蓝筹与中小盘席位方向可分开看。</p></div>
      <div class="fh-subj"><h5><span>期权保险资金</span>{pill('看持仓PCR趋势', 'neutral')}</h5>
      <p>IO 持仓 PCR <b>{res['raw_ctx']['pcr_oi']['IO'][-1]:.3f}</b>（10日 {io10:+.3f}），MO <b>{res['raw_ctx']['pcr_oi']['MO'][-1]:.3f}</b>。PCR 上升代表认沽保护买得更多。</p></div>
      <div class="fh-subj"><h5><span>被动配置 / 国家队 ETF</span>{pill('5日' + ('净申购' if etf5_sum>0 else '净赎回'), 'bull' if etf5_sum>0 else 'bear')}</h5>
      <p>宽基 ETF 5日净申购估算 <b>{etf5_sum:+.0f} 亿</b>（20日 {sum(x['d20'] for x in etf_rows):+.0f} 亿），份额直接对应现货买盘，模型内滞后 1 日使用。</p></div>
    </div>
    """

    # 四品种明细表
    var_headers = ["品种", "现货涨跌", "全合约持仓量 OI<br>(1日 / 5日变化)", "前20净空存量<br>(占OI%)", "前20净空单变化<br>(1日 / 5日)", "当季合约基差<br>(当季年化 / 分位)", "近月年化基差"]
    var_rows_html = []
    for r in variety_rows:
        oi_cell = f'<td><b>{r["oi"]:,}</b><br>{pct_span(r["oi1_pct"],1)} / {pct_span(r["oi5_pct"],1)}</td>'
        # OI 增减本身无方向：用中性色（灰/蓝），避免误导为涨跌！
        oi_cell = f'<td><b>{r["oi"]:,}</b><br><span style="color:#5b6b7f">{r["oi1_pct"]:+.2f}% / {r["oi5_pct"]:+.2f}%</span></td>'
        q_cell = f'<td>{esc(r["q"])} <b>{r["qann"]:+.2f}%</b><br><span style="font-size:11px;color:#8b98a9">基差 {r["q_basis_pct"]:+.2f}% · 分位 {r["q_pct"]:.0f}%</span></td>' if r["qann"] is not None else "<td>--</td>"
        var_rows_html.append([
            f'<b>{r["name"]}</b><br><span style="font-size:11px;color:#8b98a9">{r["v"]}</span>',
            f'<td>{r["spot"]:.2f}<br>{pct_span(r["chg1"])}</td>',
            oi_cell,
            f'<td>{r["net_stock"]:,} 手<br><span style="font-size:11px;color:#8b98a9">占OI {r["net_ratio_pct"]:.2f}%</span></td>',
            f'<td><span style="font-size:11px">1日</span> {int_chg_span(r["net_d1"])}<br><span style="font-size:11px">5日</span> <b>{int_chg_span(r["net_d5"])}</b></td>',
            q_cell,
            f'{r["near"]:s} <b>{r["near_ann"]:+.2f}%</b>' if r["near_ann"] is not None else "--",
        ])

    # 席位表
    seat_headers = ["席位（代客）", "净空单存量<br>(空−多)", "当日净空单Δ", "5日净空单Δ", "5日分品种净空单Δ<br>IF / IH / IC / IM", "资金性质", "类型解读"]
    seat_rows_html = []
    for r in seats_rows:
        style_td = ' style="font-weight:700;background:rgba(184,117,20,0.07)"' if r.get("summary_row") or r["is_zx"] else ""
        nm = esc(r["name"]).replace("【", "").replace("】", "")
        tag = ' <span class="fh-pill fh-p-warm" style="padding:0 4px;font-size:10px">重点</span>' if r["is_zx"] and not r.get("summary_row") else ""
        byv = " / ".join(f'<span class="{"num-up" if r["by_v_d5"][v]<0 else ("num-down" if r["by_v_d5"][v]>0 else "")}">{int(round(r["by_v_d5"][v])):+,}</span>' for v in ("IF", "IH", "IC", "IM"))
        turn_txt = f'{r["turn"]:.2f}x · {esc(r["t_type"].split("(")[0])}' if r["turn"] is not None else esc(r["t_type"])
        interp = ("减空（净多增加）" if r["net_d5"] < 0 else ("加空（净空增加）" if r["net_d5"] > 0 else "持平"))
        interp_cls = "num-up" if r["net_d5"] < 0 else ("num-down" if r["net_d5"] > 0 else "num-zero")
        seat_rows_html.append([
            f'<td{style_td}>{nm}{tag}</td>',
            f'<td{style_td}>{r["net_stock"]:,}</td>',
            f'<td{style_td}>{int_chg_span(r["net_d1"])}</td>',
            f'<td{style_td}><b>{int_chg_span(r["net_d5"])}</b></td>',
            f'<td style="{"font-weight:700;background:rgba(184,117,20,0.07);" if (r.get("summary_row") or r["is_zx"]) else ""}font-size:11px">{byv}</td>',
            f'<td{style_td}><span class="{interp_cls}">{interp}</span></td>',
            f'<td class="lft" style="{"font-weight:700;background:rgba(184,117,20,0.07);" if (r.get("summary_row") or r["is_zx"]) else ""}font-size:11.5px">{turn_txt}</td>',
        ])

    return (PK.section("③ 资金与机构：在加仓还是减仓？（行为象限 · 期货持仓基差 · 期权保险）")
            + '<div class="fh-two-col">'
            + '<div class="fh-panel"><h4>资金行为四象限定位（近 25 个交易日轨迹 · 橙色虚线为时间路径）</h4><div class="fh-quad-wrap">' + svg_str + '</div>'
            + f'<div class="fh-legend"><b>当前定位：{esc(b_now["tag"])}</b> —— {esc(b_now["brief"])}<br>'
            + f'行为分构成（百分点）：机构减空/加空 {b_now["parts"].get("机构席位减空/加空",0):+.1f}、被动ETF申赎 {b_now["parts"].get("被动ETF净申赎",0):+.1f}、期权保险增减 {b_now["parts"].get("期权保险增减",0):+.1f}（合计行为分 {b_now["b_pct"]:+.1f}）。'
            + '<br><b>读图铁律：</b>「减空回补」是空头平仓（存量离场）而非新多买入，反弹持续性需观察能否转为「增仓做多」；「加空」若基差同步走阔恶化才是投机做空压制，若基差未恶化而更偏中性对冲盘扩容。</div></div>'
            + '<div class="fh-panel"><h4>四品种期货持仓、前20多空与基差结构</h4>'
            + PK.table(var_headers, var_rows_html, left_cols=())
            + '<div class="fh-legend" style="margin-top:8px">注：① OI 变化本身只代表「资金进出场规模」，方向由价格与多空谁更主动决定（增仓上涨=新多进场、增仓下跌=新空主动开仓），故 OI 增减用中性灰显示；② 净空单变化列统一按对现货利弊着色：<b style="color:var(--red)">红色=减空（利好）</b>、<b style="color:var(--green)">绿色=加空（利空）</b>；③ 中金所前20会员持仓是<b>代客汇总</b>（含机构套保与散户），不等于期货公司自营观点。</div></div>'
            + '</div>'
            + subjects
            + '<details class="fh-fold"><summary>展开查看重点席位分品种多空变动明细（前 20 会员汇总、中信 / 国君 / 海通 / 华泰等，点击展开）</summary><div class="fh-fold-body">'
            + PK.table(seat_headers, seat_rows_html, left_cols=(6,))
            + '</div></details>')


def build_options_etf_section(res, opt_rows, etf_rows):
    opt_headers = ["期权品种", "持仓 PCR<br>(10日变化 / 分位)", "成交 PCR<br>(当日 / 5日均·分位)", "隐波 IV / QVIX<br>(5日变化 / 分位)", "25Δ 偏斜<br>(rr / 比值分位)", "保险与情绪解读"]
    o_rows = []
    for r in opt_rows:
        po_chg_cls = "num-down" if (r["po10"] or 0) > 0.03 else ("num-up" if (r["po10"] or 0) < -0.03 else "")
        po_cell = f'<td><b>{r["po"]:.3f}</b><br><span class="{po_chg_cls}" style="font-size:11px">{r["po10"]:+.3f}</span> <span style="font-size:10.5px;color:#8b98a9">({r["po_pct"]:.0f}%分位)</span></td>' if r["po"] is not None and r["po10"] is not None else "<td>--</td>"
        pv_cell = f'<td>{r["pv"]:.3f}<br><span style="font-size:11px">{r["pv5"]} / 分位{r["pv_pct"]:.0f}%</span></td>' if r["pv"] is not None and r["pv5"] is not None else "<td>--</td>"
        iv_cell = (f'<td><b>{r["iv"]:.2f}</b><br>{signed_span(r["iv_chg5"],2)} <span style="font-size:10.5px;color:#8b98a9">(分位{r["iv_pct"]:.0f}%)</span></td>'
                   if r["iv"] is not None and r["iv_chg5"] is not None else "<td>--</td>")
        rr_cell = (f'<td>{r["rr"]:+.2f}<br><span style="font-size:11px;color:#8b98a9">偏斜分位 {r["skew_pct"]:.0f}%</span></td>'
                   if r["rr"] is not None and r["skew_pct"] is not None else '<td class="num-zero">无25Δ序列</td>')
        o_rows.append([
            f'<td class="lft"><b>{esc(r["label"])}</b><br><span style="font-size:10.5px;color:#8b98a9">{esc(r["opt_note"])}</span></td>',
            po_cell, pv_cell, iv_cell, rr_cell,
            f'<td class="lft" style="white-space:normal;min-width:180px;font-size:11px;line-height:1.5">{esc(r["sig"])}</td>',
        ])

    max_abs5 = max([abs(x["d5"]) for x in etf_rows] + [1.0])
    e_rows = []
    for r in etf_rows:
        w = max(3, int(abs(r["d5"]) / max_abs5 * 52))
        color = "var(--red)" if r["d5"] >= 0 else "var(--green)"
        bar = f'<span class="fh-flow-bar" style="width:{w}px;background:{color}"></span>'
        e_rows.append([
            f'<td class="lft"><b>{esc(r["label"])}</b><br><span style="font-size:10.5px;color:#8b98a9">规模 {r["scale"]:.0f} 亿</span></td>',
            f'<td>{signed_span(r["d1"], 1, " 亿")}</td>',
            f'<td><b>{signed_span(r["d5"], 1, " 亿")}</b><br>{bar}</td>',
            f'<td>{signed_span(r["d20"], 1, " 亿")}</td>',
            f'<td>{pill("净申购流入" if r["d5"]>0 else "净赎回流出", "bull" if r["d5"]>0 else "bear")}</td>',
        ])

    return (PK.section("④ 期权 PCR / 隐波与宽基 ETF 资金（保险压力与配置买盘明细）")
            + '<div class="fh-two-col">'
            + '<div class="fh-panel"><h4>股指期权 &amp; ETF 期权读数</h4>'
            + PK.table(opt_headers, o_rows, left_cols=(0, 5))
            + '<div class="fh-legend">持仓 PCR = 未平仓认沽÷认购（机构保险存量，看趋势变化，顺势解读）；成交 PCR = 成交量比（短线投机情绪，极端分位反向看超调）；IV 5日快速抬升 = 恐慌正在释放（趋势偏空延续），IV 见顶回落才是修复起点。</div></div>'
            + '<div class="fh-panel"><h4>宽基 ETF 份额净申赎（国家队/配置资金足迹）</h4>'
            + PK.table(["宽基组", "当日净申赎", "5日累计净申赎", "20日累计净申赎", "方向"], e_rows, left_cols=(0,))
            + f'<div class="fh-legend">份额数据源：沪深交易所官方日频规模披露，最新披露日 {esc(etf_rows[0]["date"])}。<b>防未来函数：</b>交易所份额在 T 日晚间或 T+1 完整披露，模型所有 ETF 特征统一滞后 1 个交易日使用；此处表格展示原始最新披露值供直观查看。份额变化已剔除已登记的份额折算跳变。</div></div>'
            + '</div>')


def build_backtest_section(res, bt):
    # 回测收益表（开 / 收盘两套 DOM，按钮切换显隐）
    def bt_table(em):
        headers = ["品种 / 信号", "IS 策略收益", "IS 买入持有", "IS 超额(pp)", "IS 最大回撤<br>(策略 vs 持有)",
                   "OOS(7/21后) 策略", "OOS 买入持有", "OOS 超额(pp)", "OOS 最大回撤<br>(策略 vs 持有)", "OOS 平均仓位"]
        rows = []
        for sk in DM.INDEX_ORDER:
            d = bt["indices"][sk][em]
            a, b = d["IS"], d["OOS"]
            rows.append([
                f'<td class="lft"><b>{esc(DM.INDEX_META[sk]["name"])}</b> <span style="font-size:11px;color:#8b98a9">单品种仓位策略</span></td>',
                f'<td class="num-up">{a["ret_pct"]:+.2f}%</td>' if a["ret_pct"] >= 0 else f'<td class="num-down">{a["ret_pct"]:+.2f}%</td>',
                f'<td>{a["bh_pct"]:+.2f}%</td>',
                f'<td class="{"num-up" if a["excess_pp"]>=0 else "num-down"}"><b>{a["excess_pp"]:+.2f}</b></td>',
                f'<td style="font-size:11.5px">{a["mdd_pct"]:.1f}% / <span style="color:#8b98a9">{a["bh_mdd_pct"]:.1f}%</span></td>',
                f'<td class="{"num-up" if b["ret_pct"]>=0 else "num-down"}"><b>{b["ret_pct"]:+.2f}%</b></td>',
                f'<td>{b["bh_pct"]:+.2f}%</td>',
                f'<td class="{"num-up" if b["excess_pp"]>=0 else "num-down"}"><b>{b["excess_pp"]:+.2f}</b></td>',
                f'<td style="font-size:11.5px"><b>{b["mdd_pct"]:.1f}%</b> / <span style="color:#8b98a9">{b["bh_mdd_pct"]:.1f}%</span></td>',
                f'<td style="font-size:11.5px;color:#5b6b7f">{b["avg_pos_pct"]:.0f}%</td>',
            ])
        # 市场综合信号应用于三个核心宽基
        for sk, note in (("sh", "市场信号→上证"), ("hs300", "市场信号→沪深300"), ("zz1000", "市场信号→中证1000")):
            d = bt["market"][sk][em]
            a, b = d["IS"], d["OOS"]
            rows.append([
                f'<td class="lft" style="background:rgba(184,117,20,0.06)"><b>{esc(DM.INDEX_META[sk]["name"])}</b> <span style="font-size:11px;color:#b87514">{note}</span></td>',
                f'<td style="background:rgba(184,117,20,0.04)">{a["ret_pct"]:+.2f}%</td>',
                f'<td style="background:rgba(184,117,20,0.04)">{a["bh_pct"]:+.2f}%</td>',
                f'<td class="{"num-up" if a["excess_pp"]>=0 else "num-down"}" style="background:rgba(184,117,20,0.04)"><b>{a["excess_pp"]:+.2f}</b></td>',
                f'<td style="background:rgba(184,117,20,0.04);font-size:11.5px">{a["mdd_pct"]:.1f}% / {a["bh_mdd_pct"]:.1f}%</td>',
                f'<td style="background:rgba(184,117,20,0.06)"><b>{b["ret_pct"]:+.2f}%</b></td>',
                f'<td style="background:rgba(184,117,20,0.06)">{b["bh_pct"]:+.2f}%</td>',
                f'<td class="{"num-up" if b["excess_pp"]>=0 else "num-down"}" style="background:rgba(184,117,20,0.06)"><b>{b["excess_pp"]:+.2f}</b></td>',
                f'<td style="background:rgba(184,117,20,0.06);font-size:11.5px"><b>{b["mdd_pct"]:.1f}%</b> / {b["bh_mdd_pct"]:.1f}%</td>',
                f'<td style="background:rgba(184,117,20,0.06);font-size:11.5px">{b["avg_pos_pct"]:.0f}%</td>',
            ])
        return PK.table(headers, rows, left_cols=(0,))

    tbl_open = f'<div id="fh-bt-open">{bt_table("open")}</div>'
    tbl_close = f'<div id="fh-bt-close" style="display:none">{bt_table("close")}</div>'

    # 非重叠事件表（OOS h=10 & h=5 合并展示核心列，单品种自身信号）
    ev_headers = ["品种（自身信号）", "样本数 n<br>(偏多 / 偏空)", "偏多·看涨 10日均收益<br>(上涨概率)", "偏空/看空 10日均收益<br>(下跌概率)",
                  "偏多·看涨 5日均收益<br>(上涨概率)", "偏空/看空 5日均收益<br>(下跌概率)", "读表结论"]
    ev_rows = []
    for sk in DM.INDEX_ORDER:
        e10 = bt["indices"][sk]["h10_OOS"]["non_overlap"]
        e5 = bt["indices"][sk]["h5_OOS"]["non_overlap"]
        L10, S10 = e10["偏多·看涨(70%仓)"], e10["偏空/看空(0~10%仓)"]
        L5, S5 = e5["偏多·看涨(70%仓)"], e5["偏空/看空(0~10%仓)"]
        dn10 = (100 - S10["win_up_pct"]) if S10["win_up_pct"] is not None else None
        dn5 = (100 - S5["win_up_pct"]) if S5["win_up_pct"] is not None else None
        diff_dn = (dn10 - (L10["win_up_pct"] or 0)) if (dn10 is not None and L10["win_up_pct"] is not None) else None
        concl = ("偏空信号跌率明显高于偏多上涨率 → 适合作减仓风控" if (diff_dn is not None and diff_dn >= 25)
                 else ("偏多信号样本少，方向区分一般 → 看仓位净值策略而非单次抄底胜率" if L10["n"] < 10 else "多空信号区分中等"))
        ev_rows.append([
            f'<td class="lft"><b>{esc(DM.INDEX_META[sk]["name"])}</b></td>',
            f'<td>{L10["n"]} / {S10["n"]}</td>',
            f'<td>{signed_span(L10["avg_pct"],2,"%")}<br><span style="font-size:11px;color:#8b98a9">涨 {L10["win_up_pct"] if L10["win_up_pct"] is not None else "--"}%</span></td>',
            f'<td>{signed_span(S10["avg_pct"],2,"%")}<br><span style="font-size:11px;color:#0e6e3d">跌 {dn10 if dn10 is not None else "--"}%</span></td>',
            f'<td>{signed_span(L5["avg_pct"],2,"%")}<br><span style="font-size:11px;color:#8b98a9">涨 {L5["win_up_pct"] if L5["win_up_pct"] is not None else "--"}%</span></td>',
            f'<td>{signed_span(S5["avg_pct"],2,"%")}<br><span style="font-size:11px;color:#0e6e3d">跌 {dn5 if dn5 is not None else "--"}%</span></td>',
            f'<td class="lft" style="font-size:11.5px;color:#374151;white-space:normal;min-width:190px">{esc(concl)}</td>',
        ])

    return (PK.section("附录 A ｜ 实测验证：样本内与样本外真实回测表现（非首屏核心信息，供核查）")
            + note_kit_anti_overfit(bt)
            + '<div class="fh-controls" style="margin-top:12px"><span>执行方式切换：</span>'
            + '<button type="button" class="fh-btn fh-exec-btn active" data-em="open">T+1 开盘调仓（次日早盘执行）</button>'
            + '<button type="button" class="fh-btn fh-exec-btn" data-em="close">T+1 收盘调仓（次日尾盘执行）</button>'
            + '<span style="color:#8b98a9;font-size:11.5px">｜ 仅做多 0~100% 现货仓位（不做空），单边手续费万3，初始均为满仓起步</span></div>'
            + tbl_open + tbl_close
            + '<div class="fh-two-col" style="margin-top:12px">'
            + '<div class="fh-panel"><h4>样本外（2026-07-21 ~ 最新）策略净值 vs 买入持有净值（非从0起，起点=100） '
            + '<select class="fh-select" id="fh-bt-select" style="float:right">'
            + "".join(f'<option value="{sk}"{" selected" if sk=="zz1000" else ""}>{esc(DM.INDEX_META[sk]["name"])}</option>' for sk in DM.INDEX_ORDER)
            + '</select></h4><div style="position:relative;height:290px;width:100%"><canvas id="fh-bt-canvas"></canvas></div><div class="fh-legend" id="fh-bt-cur-info"></div></div>'
            + '<div class="fh-panel"><h4>市场综合方向分（3日均，-100~+100）与指数走势对照（近 120 个交易日，非从0起）</h4>'
            + '<div style="position:relative;height:290px;width:100%"><canvas id="fh-score-canvas"></canvas></div><div class="fh-legend">红线=市场综合方向分（左轴），灰/蓝虚线=沪深300/中证1000 指数归一化点位（右轴，近120日首日=100）。可以看到综合分在下跌波段前走弱转负、支持降仓避险。</div></div>'
            + '</div>'
            + '<div style="margin-top:12px"><div style="font-size:12.5px;font-weight:600;margin-bottom:6px">非重叠独立信号事件前瞻收益与胜率（样本外 7/21 以来至最新数据；T+1 收盘建仓 → T+1+h 收盘平仓；同一标签连续出现不重复计数）</div>'
            + PK.table(ev_headers, ev_rows, left_cols=(0, 6)) + '</div>')


def note_kit_anti_overfit(bt) -> str:
    oos_hi = bt["meta"]["oos_window"][1]
    def bh(sk):
        return bt["indices"][sk]["open"]["OOS"]["bh_pct"]
    open_ex = [bt["indices"][sk]["open"]["OOS"]["excess_pp"] for sk in DM.INDEX_ORDER]
    close_ex = [bt["indices"][sk]["close"]["OOS"]["excess_pp"] for sk in DM.INDEX_ORDER]
    n_win_open = sum(1 for x in open_ex if x > 0)
    n_win_close = sum(1 for x in close_ex if x > 0)
    return PK.note(
        "<strong>防过拟合铁律与能力边界（如实披露，不吹胜率）：</strong><br>"
        "① <b>权重与阈值零样本外拟合</b>：六支柱权重（基差20%、持仓量价20%、席位多空20%、期权PCR15%、隐波偏斜15%、被动ETF10%）与方向先验在冻结前只用经济学含义及 7/21 前训练段（IS：2025-12-01~07-20）三折一致性确定；用户指定的 <b>2026-07-21 以来区间（OOS）从未参与调参</b>，是市场真实盲测。<br>"
        f"② <b>真正的强项是「避跌、压缩回撤」而非「次次精准抄底」</b>：OOS（7/21~{esc(oos_hi)}）买入持有收益为：沪深300 {bh('hs300'):+.1f}%、中证1000 {bh('zz1000'):+.1f}%、创业板 {bh('cyb'):+.1f}%、科创50 {bh('kc'):+.1f}%。"
        f"模型现货仓位策略取得正超额的品种数：T+1 开盘 <b>{n_win_open}/7</b>（超额 {min(open_ex):+.1f}~{max(open_ex):+.1f}pp），T+1 收盘 <b>{n_win_close}/7</b>（超额 {min(close_ex):+.1f}~{max(close_ex):+.1f}pp），且最大回撤普遍明显小于买入持有。<br>"
        "③ <b>已知短板</b>：衍生品资金信号具有同步/滞后性——信号转多时价格常已从低点反弹一段，因此在 OOS 震荡下跌市中「偏多信号出现后立刻买并持有满 10 天」的胜率并不高（见下方非重叠事件表）；此外在 2026 上半年科创50 式单边逼空主升段，模型因保守仓位会明显跑输满仓持有（换取回撤减半）。<b>实战用法：把它当作「现货仓位风控与方向天平」，重点跟随其减仓避险信号，看多时分批不追高。</b>"
    )


def build_methodology_section():
    # 五步框架 + 文献对照表
    headers = ["思路来源", "网上 / 研报主流观点", "本地历史数据实证检验（2025末 ~ 2026-12-31）", "本页采纳与改造"]
    lit = [
        ("中金《衍生品系列报告（5）》<br><a class='fh-a' href='https://mkt.ciccwm.com/cc-content/detail/cms_79e03e0c535f4a4ea35c13a1c440c7f8?channel=db' target='_blank'>原文链接</a>",
         "基差刻画拥挤延续（低分位空/高分位多）；期权 IVR 偏斜纯化后反向看修复（&gt;0.7多、基差&lt;0.3空、冲突清仓、持有≤7日）；空头是胜率型、多头是赔率型（牛熊市分工），信号集中在中证1000/小盘。",
         "原版「纯化IVR+IM基差」状态机在本地严格 T+1 收盘执行下 IS/OOS 均亏损（如 mh5 0.7/0.3：IS −12.6%，OOS −13.4%）；其报告样本止于 2026-08 且最大盈利依赖 2024-09 政策级逼空。本地 7/21 后是二次探底震荡熊，非单边政策市。",
         "<b>采纳「信号性质决定用法、非对称仓位、冲突降仓」核心思想</b>；不照搬其原版状态机参数，自主构建多支柱共振分数。"),
        ("华泰金工 · 期权择时<br><a class='fh-a' href='http://m.hibor.com.cn/wap_detail.aspx?id=91faa3de243121838aa09357c8c972d6' target='_blank'>研报摘要</a> / <a class='fh-a' href='https://finance.sina.cn/stock/ggyj/2025-05-31/detail-ineymsee1844346.d.html' target='_blank'>多维择时</a>",
         "成交 PCR 反映短期投机情绪，极端处反向使用；持仓 PCR 与行情趋势同向；波动率/偏斜极端后反转。",
         "本地 IO/HO 持仓 PCR 10日变化与沪深300/上证50 未来收益在 IS 稳定负相关（持仓PCR升=加保险=偏空），OOS 偏空信号跌率 75~100%（n小但方向一致）；隐波 5日急升在本地更偏「恐慌蔓延」而非立即反弹。",
         "持仓 PCR 变化作趋势反向指标（−向：PCR升偏空），成交 PCR 5日均分位作反向情绪项（+向）；隐波区分「5日变化（趋势）」与「偏斜分位（超调）」。"),
        ("华泰期货 · 席位策略<br><a class='fh-a' href='https://htfc.com/wz_upload/png_upload/20250729/1753781692917e5927f.pdf' target='_blank'>PDF</a>",
         "IH/IF 大盘蓝筹席位趋势性更好；IC/IM 参与者套保/中性/投机混杂，席位信号须结合行情共振过滤。",
         "本地验证 IC/IM 上中信「加空」在 IS 阶段经常对应未来上涨（量化中性盘上涨扩容对冲），单押中信符号不稳；六席位合计减空方向更稳健，持仓×价格四象限在 IC/IM 上有效。",
         "席位支柱采用「中信 + 六席位5日减空混合」，持仓支柱叠加「OI变化×价格四象限」，且按品种区分 IF/IH 与 IC/IM 映射。"),
        ("中金所官方警示<br><a class='fh-a' href='http://www.cffex.com.cn/cn/mtxw/20150821/19240.html' target='_blank'>官方说明</a>",
         "前20会员持仓为代客汇总（机构+散户+套保），不是期货公司自营观点；全市场多空恒等，单看净持仓分不清动机。",
         "本地实测「净空单下降」有时伴随多单也在减少（12-31 多空双减，中信净空仅 −561 手），是减仓了结而非看多加仓。",
         "把「资金总量（OI增减）」与「净多空方向」分开，建立四象限区分「主动增仓做多 / 减空回补 / 主动加空对冲 / 减仓撤退」。"),
        ("东吴衍生品择时<br><a class='fh-a' href='http://m.microbell.com/wap_detail.aspx?id=8224542bd0ec4d4946607c8c918e6d5b' target='_blank'>摘要</a> · 中信避险贴水观点<br><a class='fh-a' href='https://finance.sina.com.cn/wm/2026-12-11/doc-inkctktv4984962.shtml.md' target='_blank'>链接</a>",
         "低位修复、高位防守、定价背离场景化决策；避险贴水与 RR25 反映尾部保护需求。",
         "纯价格「站上 MA20」追涨在 OOS 未来 5~10 日胜率仅 20~25%（反弹至压力位后回落）；纯分数档位不设均线追高过滤反而 IS/OOS 更稳。",
         "取消 MA20 追涨门槛，改用<b>非对称五档仓位（最高70%、偏空直接10%/0%）</b>；有符号净流量统一用「零中心波动尺度」归一化，保证流入即正分。"),
    ]
    lit_rows = [[a, b, c, d] for a, b, c, d in lit]
    # 用完整 td 让左对齐与换行正常
    lit_rows_td = []
    for r in lit_rows:
        lit_rows_td.append([f'<td class="lft" style="white-space:normal;min-width:150px;line-height:1.6">{x}</td>' for x in r])
    # 修正上面长度：4列全部包 td
    lit_rows_td = [[f'<td class="lft" style="white-space:normal;min-width:{w}px;line-height:1.65;font-size:11.5px">{val}</td>' for val, w in zip(r, (175, 270, 340, 270))] for r in lit_rows]

    return (PK.section("附录 B ｜ 沉淀后的最优解读框架（网上方法论 × 本地自主挖掘 · 防过拟合）")
            + PK.note(
                "<strong>每天盘后按这五步顺序读，就不会被单一指标骗线：</strong><br>"
                "<b>第1步 · 看总持仓量 OI 定资金进出规模</b>：全合约 OI 增=新钱/新对冲盘进场，OI 减=存量平仓离场（剔除近月交割周与年末摘牌扰动）。OI 本身无方向，方向看多空谁更主动。<br>"
                "<b>第2步 · 看净多空变化 + 基差辨机构动机（对冲还是看方向）</b>：净空单减少时，若总 OI 也在降→多为<b>减空回补</b>（反弹非新多推动）；若基差贴水同步收敛、价格上涨→<b>主动做多</b>。净空单增加时，若贴水大幅加深→<b>投机做空/避险抛压</b>；若基差稳、总 OI 大增→更像<b>量化中性套保扩容</b>。分品种看 IF/IH 与 IC/IM 是否背离。<br>"
                "<b>第3步 · 看期权 PCR 与隐波判保险/恐慌</b>：持仓 PCR 持续走高 = 机构在买认沽保险防底仓下跌（趋势性谨慎）；隐波 5 日急升 = 恐慌蔓延中（不接飞刀）；只有「偏斜分位极高 + 隐波开始回落 + 持仓 PCR 见顶」才构成赔率型超跌修复组合。<br>"
                "<b>第4步 · 看宽基 ETF 份额申赎找配置承接</b>：ETF 净申购直接转化为现货买盘（国家队/配置资金足迹），净赎回代表被动资金撤退（严格滞后 1 日防未来函数）。<br>"
                "<b>第5步 · 方向分定档 × 边际行为确认 × β 弹性选品种</b>：方向分给五档仓位（70/50/30/10/0%）；边际资金行为与之共振则置信上调、背离则分批降预期；选品种时不直接拿横截面排名硬赌强弱，而用「市场方向 × 品种 β 弹性 × 品种自身席位/持仓质量」确定看涨主线与高弹性方向。"
            )
            + PK.table(["思路来源", "网上 / 研报主流观点", "本地实证检验结果", "本页采纳与改造"], lit_rows_td)
            + PK.note(
                "<strong>本地自主挖掘得到的 4 条独有规律（在 IS 与 7/21 后 OOS 交叉验证）：</strong><br>"
                "1️⃣ <b>β 弹性高度不对称</b>：7/21 后相对沪深300，上证50 β≈0.56（涨跌日均 ±0.36%），沪深300 β≈1.0（+0.67%/−0.81%），中证500/1000 β≈1.8，创业板 β≈2.50、科创50 β≈2.75。<b>看涨博弹性看科创50/创业板/中证1000，看跌防回撤首先砍高 β，防守避风港是上证50</b>。<br>"
                "2️⃣ <b>「看跌信号」胜率远高于「看涨信号」</b>：7/21 后偏空信号各品种未来 10 日下跌概率多在 75~100%（高β品种偏空桶 10 日均跌 5~9%），而衍生品偏多信号是同步修复信号，追涨胜率仅 30~40%。所以最优框架天然<b>非对称</b>：偏空果断降仓，偏多不上满仓。<br>"
                "3️⃣ <b>高换手席位 vs 低换手持仓席位分工不同</b>：换手率（成交量÷持仓量）高的席位偏短线交易博弈、方向噪声大；低换手大持仓席位偏套保/配置底仓，其多空变化更持久（本页席位表展示换手率分类）。<br>"
                "4️⃣ <b>归一化口径决定语义正确性</b>：对净申购、净减空、基差变化等有天然 0 点的流量指标，用「除以 60 日波动标准差」而非「z-score 减均值」，否则会出现「ETF 净流入 +400 亿但因低于历史均值而算负分」的荒谬误读。<br>"
                "<strong>口径与风险声明</strong>：中金所股指期权仅 IO（沪深300）、HO（上证50）、MO（中证1000），<b>中证500（IC）无对应股指期权</b>，其期权维度采用 IO/HO/MO 合成市场期权情绪替代；创业板与科创50 采用各自 ETF 期权 PCR 与隐波（QVIX 官方值止于 2026-11-18，其后为经重叠期系数校准的自算 ATM 隐波，仍按滞后 1 日保守处理）。历史回测含单边万3手续费，不含滑点冲击，实盘请结合流动性，本页仅为衍生品资金研究参考，不构成投资建议。"
            ))


def build_history_section(res):
    dates = res["dates"]
    n = len(dates)
    headers = ["日期", "市场综合分(3日均)<br>(蓝筹 / 成长)", "方向结论", "参考仓位", "边际资金行为(行为分)", "事后5日涨跌<br>沪深300 / 中证1000", "事后10日涨跌<br>沪深300 / 中证1000"]
    rows = []
    for t in range(max(0, n - 30), n):
        r = res["market"]["rows"][t]
        def fut(sk, h):
            sa = res["spot"][sk]
            return round((sa[t + h] / sa[t] - 1) * 100, 2) if t + h < n else None
        h5a, h5b = fut("hs300", 5), fut("zz1000", 5)
        h10a, h10b = fut("hs300", 10), fut("zz1000", 10)
        c5 = "num-up" if (h5a is not None and ((r["pos_ref"] >= 0.5 and h5a > 0) or (r["pos_ref"] <= 0.1 and h5a < 0))) else ("num-down" if (h5a is not None and ((r["pos_ref"] >= 0.5 and h5a < 0) or (r["pos_ref"] <= 0.1 and h5a > 0))) else "")
        note5 = "符合" if (c5 == "num-up") else ("背离" if c5 == "num-down" else "")
        r5cell = (f'<td>{pct_span(h5a)} / {pct_span(h5b)}</td>') if h5a is not None else '<td class="num-zero">未满5日</td>'
        r10cell = (f'<td>{pct_span(h10a)} / {pct_span(h10b)}</td>') if h10a is not None else '<td class="num-zero">未满10日</td>'
        rows.append([
            f'<b>{dates[t]}</b>',
            f'<td>{(r["score_ma3"] or 0)*100:+.1f}<br><span style="font-size:11px;color:#8b98a9">{(r["score_blue"] or 0)*100:+.0f} / {(r["score_grow"] or 0)*100:+.0f}</span></td>',
            f'<td>{pill(r["label_dir"], label_kind(r["label_dir"]))}</td>',
            f'{int(r["pos_ref"]*100)}%',
            f'<td>{esc(r["beh_tag"])}<br><span style="font-size:11px;color:#8b98a9">{(r["b_score"] or 0)*100:+.1f}</span></td>',
            r5cell, r10cell,
        ])
    rows.reverse()
    return (PK.section("⑦ 近 30 个交易日信号回看与事后走势对照（可每日自行验账）")
            + PK.table(headers, rows)
            + PK.note("注：事后涨跌为信号日收盘 → 第 5 / 10 个交易日收盘的指数涨跌幅（直观对照口径）；未满 5 日或 10 日的最近日期如实显示「未满」，绝不拿未来数据填充。方向结论的评级标准是 <b>3 日均市场综合分</b>（≥+20 偏多配置、+8~+20 温和偏多、−8~+8 中性观察、−20~−8 偏空减仓、≤−20 看空离场）。"))


def build_js(res, bt):
    dates = res["dates"]
    n = len(dates)
    s_idx = [i for i in range(max(0, n - 120), n)]
    dates_120 = [dates[i] for i in s_idx]
    base_hs = res["spot"]["hs300"][s_idx[0]]
    base_zz = res["spot"]["zz1000"][s_idx[0]]
    sm_all_120 = [round((res["market"]["sm_all"][i] or 0.0) * 100, 2) for i in s_idx]
    hs_norm = [round(res["spot"]["hs300"][i] / base_hs * 100, 2) for i in s_idx]
    zz_norm = [round(res["spot"]["zz1000"][i] / base_zz * 100, 2) for i in s_idx]

    curves = {}
    for sk in DM.INDEX_ORDER:
        curves[sk] = {
            "name": DM.INDEX_META[sk]["name"],
            "open": bt["indices"][sk]["oos_curve_open"],
            "close": bt["indices"][sk]["oos_curve_close"],
            "open_ex": bt["indices"][sk]["open"]["OOS"]["excess_pp"],
            "close_ex": bt["indices"][sk]["close"]["OOS"]["excess_pp"],
            "open_ret": bt["indices"][sk]["open"]["OOS"]["ret_pct"],
            "close_ret": bt["indices"][sk]["close"]["OOS"]["ret_pct"],
        }

    payload = {
        "btCurves": curves,
        "scoreChart": {"dates": dates_120, "sm": sm_all_120, "hs": hs_norm, "zz": zz_norm},
    }
    js = PK.chart_theme_js() + "\nvar FH_D = " + json.dumps(payload, ensure_ascii=False).replace("</script", "<\\/script") + ";\n"
    js += r"""
(function () {
  function $(id) { return document.getElementById(id); }

  // 1. 品种明细展开切换
  function selectDetail(sk) {
    var divs = document.querySelectorAll('.fh-detail');
    for (var i = 0; i < divs.length; i++) {
      divs[i].style.display = (divs[i].getAttribute('data-sk') === sk) ? '' : 'none';
    }
    var btns = document.querySelectorAll('.fh-sel-btn');
    for (var j = 0; j < btns.length; j++) {
      btns[j].classList.toggle('active', btns[j].getAttribute('data-sk') === sk);
    }
    var rows = document.querySelectorAll('.fh-row');
    for (var k = 0; k < rows.length; k++) {
      rows[k].classList.toggle('sel', rows[k].getAttribute('data-sk') === sk);
    }
  }
  (function bindDetail() {
    var rows = document.querySelectorAll('.fh-row');
    for (var i = 0; i < rows.length; i++) {
      (function (el) {
        el.addEventListener('click', function () { selectDetail(el.getAttribute('data-sk')); });
      })(rows[i]);
    }
    var btns = document.querySelectorAll('.fh-sel-btn');
    for (var j = 0; j < btns.length; j++) {
      (function (el) {
        el.addEventListener('click', function () { selectDetail(el.getAttribute('data-sk')); });
      })(btns[j]);
    }
    selectDetail('hs300');
  })();

  // 2. 图表与执行时点切换
  var curEM = 'open';
  var curSK = 'zz1000';
  var btChart = null, scoreChart = null;
  var hasChart = (typeof Chart !== 'undefined');

  function drawBt() {
    var infoEl = $('fh-bt-cur-info');
    if (infoEl) {
      var c = FH_D.btCurves[curSK];
      var emTxt = curEM === 'open' ? 'T+1 开盘调仓' : 'T+1 收盘调仓';
      var ret = curEM === 'open' ? c.open_ret : c.close_ret;
      var ex = curEM === 'open' ? c.open_ex : c.close_ex;
      infoEl.innerHTML = c.name + '（' + emTxt + '）：样本外策略收益 <b>' + (ret >= 0 ? '+' : '') + ret.toFixed(2) + '%</b>，相对买入持有超额 <b>' + (ex >= 0 ? '+' : '') + ex.toFixed(2) + 'pp</b>';
    }
    if (!hasChart) return;
    var c = FH_D.btCurves[curSK];
    var d = c[curEM];
    if (!btChart) {
      var ctx = $('fh-bt-canvas');
      if (!ctx) return;
      btChart = new Chart(ctx, {
        type: 'line',
        data: {
          labels: d.dates,
          datasets: [
            { label: '五档仓位策略净值', data: d.curve, borderColor: '#d97706', backgroundColor: 'rgba(217,119,6,0.08)', borderWidth: 2, pointRadius: 0, tension: 0.15, fill: false },
            { label: '买入持有指数净值', data: d.bh_curve, borderColor: '#64748b', borderDash: [5, 3], borderWidth: 1.6, pointRadius: 0, tension: 0.15, fill: false }
          ]
        },
        options: {
          responsive: true, maintainAspectRatio: false, animation: false,
          interaction: { mode: 'index', intersect: false },
          plugins: {
            legend: { labels: { color: TH.legend, font: { size: 11 }, boxWidth: 14 } },
            tooltip: { backgroundColor: TH.tipBg, titleColor: TH.tipTitle, bodyColor: TH.tipBody, borderColor: '#e3e8ef', borderWidth: 1 }
          },
          scales: {
            x: { ticks: { color: TH.axis, maxTicksLimit: 9, font: { size: 10 } }, grid: { display: false } },
            y: { beginAtZero: false, ticks: { color: TH.axis, font: { size: 10 } }, grid: { color: TH.grid } }
          }
        }
      });
    } else {
      btChart.data.labels = d.dates;
      btChart.data.datasets[0].data = d.curve;
      btChart.data.datasets[1].data = d.bh_curve;
      btChart.update('none');
    }
  }

  function drawScore() {
    if (!hasChart) return;
    var s = FH_D.scoreChart;
    var ctx = $('fh-score-canvas');
    if (!ctx || scoreChart) return;
    var zeros = s.dates.map(function () { return 0; });
    scoreChart = new Chart(ctx, {
      type: 'line',
      data: {
        labels: s.dates,
        datasets: [
          { label: '市场综合分(3日均)', data: s.sm, yAxisID: 'y', borderColor: '#d97706', backgroundColor: 'rgba(217,119,6,0.12)', borderWidth: 2, pointRadius: 0, tension: 0.2, fill: true },
          { label: '中性分界 0', data: zeros, yAxisID: 'y', borderColor: '#94a3b8', borderDash: [3, 3], borderWidth: 1, pointRadius: 0, fill: false },
          { label: '沪深300(归一)', data: s.hs, yAxisID: 'y1', borderColor: '#2563eb', borderDash: [4, 3], borderWidth: 1.4, pointRadius: 0, tension: 0.15, fill: false },
          { label: '中证1000(归一)', data: s.zz, yAxisID: 'y1', borderColor: '#94a3b8', borderWidth: 1.2, pointRadius: 0, tension: 0.15, fill: false }
        ]
      },
      options: {
        responsive: true, maintainAspectRatio: false, animation: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: { labels: { color: TH.legend, font: { size: 10 }, boxWidth: 12 } },
          tooltip: { backgroundColor: TH.tipBg, titleColor: TH.tipTitle, bodyColor: TH.tipBody, borderColor: '#e3e8ef', borderWidth: 1 }
        },
        scales: {
          x: { ticks: { color: TH.axis, maxTicksLimit: 8, font: { size: 10 } }, grid: { display: false } },
          y: { position: 'left', suggestedMin: -40, suggestedMax: 40, ticks: { color: '#d97706', font: { size: 10 } }, grid: { color: TH.grid } },
          y1: { position: 'right', ticks: { color: TH.axis, font: { size: 10 } }, grid: { drawOnChartArea: false } }
        }
      }
    });
  }

  (function bindBtControls() {
    var ebtns = document.querySelectorAll('.fh-exec-btn');
    for (var i = 0; i < ebtns.length; i++) {
      (function (el) {
        el.addEventListener('click', function () {
          curEM = el.getAttribute('data-em') || 'open';
          for (var j = 0; j < ebtns.length; j++) ebtns[j].classList.toggle('active', ebtns[j] === el);
          var o = $('fh-bt-open'), c = $('fh-bt-close');
          if (o && c) { o.style.display = (curEM === 'open') ? '' : 'none'; c.style.display = (curEM === 'close') ? '' : 'none'; }
          drawBt();
        });
      })(ebtns[i]);
    }
    var sel = $('fh-bt-select');
    if (sel) {
      sel.addEventListener('change', function () { curSK = sel.value; drawBt(); });
    }
    drawBt();
    drawScore();
  })();

  // 3. 跳转「模拟仓」子 Tab（外层第 2 个 Tab，index = 1）
  (function bindSimJump() {
    var b1 = $('fh-go-sim'), b2 = $('fh-go-sim-top');
    [b1, b2].forEach(function (el) {
      if (!el) return;
      el.addEventListener('click', function () {
        if (typeof window.__fundSwitchTab === 'function') {
          window.__fundSwitchTab(1, true);
        } else {
          location.hash = 'sim-portfolio';
        }
      });
    });
  })();
})();
"""
    return js


def main():
    res = DM.compute_all()
    bt = DM.backtest_all(res)
    beta_tbl = compute_beta_table(res)
    cards_data = build_index_cards_data(res, beta_tbl)
    picks = compute_picks(res, cards_data)
    variety_rows = build_variety_table(res)
    seats_rows = build_seats_table(res)
    opt_rows = build_opt_table(res)
    etf_rows = build_etf_table(res)
    rhythm_series = RM.build_rhythm_series(res)
    rhythm_states = RM.build_states(rhythm_series)
    rhythm_html, rhythm_js = RS.build_html(res, rhythm_series, rhythm_states)

    dates = res["dates"]
    latest = dates[-1]
    rate_badge = PK.rate_tags(
        [("可信度", "A"), ("方向推断", "B")],
        ["中金所官方行情/持仓排名 CSV + 交易所份额 + 腾讯指数日K，原始可复算",
         "方向推断依赖历史统计与经济学先验，非确定性规律；OOS 显示避跌与控回撤强、追多胜率一般"],
    )
    subtitle = (
        f"🟢 天级别 · 数据截至 <b>{latest}</b>（T日收盘出信号）· <b>第一屏：短线顶底节奏（3~5日）</b>｜下方辅助：中线参考仓位（5~10日）· "
        f"逐日预判与模拟复盘见「模拟仓」子 Tab · 更新口令：<b>更新资金首页</b>"
    )

    sim_jump = (
        '<div class="fh-jump-bar">'
        '<div><div class="t">📒 各指数逐日预判记录与模拟仓复盘已移至「模拟仓」子 Tab</div>'
        '<div class="s">原「近 30 日信号回看」已并入模拟仓：按上证指数、沪深300、上证50、中证500、中证1000、创业板指、科创50 各自分开记录每日解读、参考仓位、模拟盈亏与事后命中；新交易日信号逐日落盘固化，便于定期复盘。</div></div>'
        '<button type="button" class="fh-btn primary" id="fh-go-sim">前往「模拟仓」复盘 →</button>'
        '</div>'
    )
    body = (
        rhythm_html
        + '<div class="fh-rate-simple">📋 <b>数据口径</b>：中金所官方持仓/行情 CSV + 交易所 ETF 份额 + 腾讯指数，原始可复算（原始数据可信度 A；方向推断为概率模型，评级 B）。'
        ' <span style="color:#cbd5e1">｜</span> <b>防过拟合</b>：权重与阈值只用经济学先验与 7/21 前样本冻结，7/21 之后完全盲测。'
        ' <span style="color:#cbd5e1">｜</span> <b>配色</b>：<span class="num-up">红=偏多/减空利好</span>，<span class="num-down">绿=偏空/加空利空</span>，OI 总量变化用中性灰。</div>'
        + build_hero_html(res, cards_data, picks)
        + build_indices_section(res, cards_data, picks)
        + build_picks_section(cards_data, picks)
        + build_behavior_section(res, variety_rows, seats_rows, etf_rows)
        + build_options_etf_section(res, opt_rows, etf_rows)
        + sim_jump
        + '<div class="fh-appendix-note">以下为实证检验与方法论附录（不影响上方每日核心决策阅读，需要核查时再往下翻阅）。</div>'
        + build_backtest_section(res, bt)
        + build_methodology_section()
        + "<script>\n" + rhythm_js + "\n" + build_js(res, bt) + "\n</script>\n"
    )

    html_str = PK.page("资金追踪首页 · 短线顶底节奏与机构资金解读", subtitle, body, chart_js=True, badge=rate_badge)
    html_str = html_str.replace("</style>", EXTRA_CSS + RS.CSS + "\n</style>", 1)
    # 结构化快照 JSON（daily 供 update.py / build_page.py 自动同步日期）
    mkt = res["market"]["rows"][-1]
    daily = []
    for u in range(max(0, len(dates) - 250), len(dates)):
        r = res["market"]["rows"][u]
        daily.append({
            "date": dates[u], "score_ma3": r["score_ma3"], "score_blue": r["score_blue"], "score_grow": r["score_grow"],
            "label_dir": r["label_dir"], "pos_ref": r["pos_ref"], "b_score": r["b_score"], "beh_tag": r["beh_tag"],
        })
    analysis = {
        "meta": {
            "built": __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "source": "中金所官方日行情/持仓排名CSV + 交易所ETF份额 + 腾讯指数日K（本地自主因子模型）",
            "model": "六支柱非对称方向模型 v1.0（基差20/持仓量价20/席位20/PCR15/隐波偏斜15/ETF10，冻结权重，零OOS调参）",
            "horizon": "未来5~10个交易日",
        },
        "date": latest,
        "summary": {
            "date": latest, "direction_label": mkt["label_dir"], "short_label": mkt["label_short"],
            "score_ma3": mkt["score_ma3"], "score_blue": mkt["score_blue"], "score_grow": mkt["score_grow"],
            "pos_ref": mkt["pos_ref"], "conf": mkt["conf"], "action_note": mkt["action_note"],
            "beh_tag": mkt["beh_tag"], "b_score": mkt["b_score"],
            "bull_names": [x["name"] for x in picks["bull_blue"]],
            "bull_etf": [x["etf_label"] for x in picks["bull_blue"]],
            "bull_elastic_names": [x["name"] for x in picks["bull_elastic"]],
            "bear_risk_names": [x["name"] for x in picks["bear_list"]],
            "bear_risk_mode": picks["bear_mode"],
            "high_beta_stress": [x["name"] for x in picks["high_beta_stress"]],
            "summary_line": picks["summary_line"],
        },
        "indices": [
            {k: c[k] for k in ("sk", "name", "close", "chg1", "sm3", "score", "label_dir", "pos_ref", "conf", "pillars", "beta")}
            for c in cards_data
        ],
        "bt_oos": {
            sk: {"open": bt["indices"][sk]["open"]["OOS"], "close": bt["indices"][sk]["close"]["OOS"]}
            for sk in DM.INDEX_ORDER
        },
        "daily": daily,
        "rhythm": {
            "mkt_bull": rhythm_series["per_idx"]["hs300"][-1]["mkt_bull"],
            "top_warn_names": [RM.RHYTHM_INDEX_MAP[sk]["name"] for sk in RM.INDEX_ORDER if rhythm_states[sk][-1]["state"] == "TOP_WARN"],
            "indices": {
                sk: {"name": RM.RHYTHM_INDEX_MAP[sk]["name"], "state": rhythm_states[sk][-1]["state"],
                     "short": rhythm_states[sk][-1]["short"], "kind": rhythm_states[sk][-1]["kind"],
                     "heat": rhythm_states[sk][-1]["heat"], "evid_n": rhythm_states[sk][-1]["evid"]["n"],
                     "action": rhythm_states[sk][-1]["action"]}
                for sk in RM.INDEX_ORDER
            },
        },
    }
    # 先写数据快照、再写 HTML：确保 index.html 修改时间不早于任何输入/输出数据文件（update.py --check 据此判滞后）
    (HERE / "analysis.json").write_text(json.dumps(analysis, ensure_ascii=False, indent=1), encoding="utf-8")
    (HERE / "index.html").write_text(html_str, encoding="utf-8")
    print(f"✅ 已生成资金追踪首页：{HERE / 'index.html'}（{len(html_str):,} bytes），数据截至 {latest}；结论：{mkt['label_dir']}（参考仓 {int(mkt['pos_ref']*100)}%）")


if __name__ == "__main__":
    main()
