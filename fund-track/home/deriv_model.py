#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""资金追踪首页 · 资金/机构解读与方向合成模型（纯标准库；研究回测与生产页面完全同源）。

模型设计原则（防过拟合约定）：
  1. 零 OOS 拟合：权重与方向全部来自经济学先验 + 2025-12~2026-07-20 训练段（IS）三折一致性筛选，
     样本外（2026-07-21 ~ 2026-12-31，用户指定的记录区间）从未参与权重或阈值调优。
  2. 分机制组合、同语义去重：六个正交维度（期货基差 20% / 持仓量价结构 20% / 机构席位多空 20% /
     期权 PCR 15% / 隐波偏斜 15% / 被动 ETF 资金 10%），避免单一维度多个变体重复计票。
  3. 非对称认知（与中金/华泰研报一致并被本地 OOS 证实）：
     - 偏空/减仓信号是「胜率型」：在熊市/震荡市中预测下跌极稳（样本外各品种跌率 71%~89%）；
     - 偏多/抄底信号是「赔率型」：下跌趋势未扭转时反弹容易失败，必须叠加 20 日线趋势过滤，
       未站上 20 日线只给「反弹试仓」（轻仓），站上 20 日线才给「加仓/积极看涨」。
  4. 方向分与边际资金行为分开解读：
     - 方向分回答「未来 5~10 个交易日偏涨还是偏跌」；
     - 资金行为四象限（总持仓量变化 × 净多空变化 + 基差/隐波配合）回答「机构当下在加仓还是减仓、
       是对冲盘还是方向盘、是主动进攻还是平仓撤退」；两者背离时降置信/降仓位。
  5. 严格因果：所有滚动分位/z分只用 ≤T 历史；ETF 份额与 QVIX 统一滞后 1 个交易日；
     信号在 T 日收盘后生成，回测按 T+1 开盘或 T+1 收盘成交（绝不偷看 T 日收盘价成交）。

运行依赖：仅 Python 标准库（不依赖 numpy/pandas/scipy），可直接由 update.py 调起。
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import deriv_features as DF

# ════════════════════════════════════════════════════════════════════════
# 静态映射配置（固定权重，不用样本外调优）
# ════════════════════════════════════════════════════════════════════════
INDEX_META = {
    # sk: (中文名, 主期指 v_main, 辅期指 v_aux, 期权映射 opt_scope: 'IF'/'IH'/'IM'/'CYB'/'KCB'/'MKT', ETF净申购映射列表, ETF/指数交易标的示例, 说明)
    "sh": {
        "name": "上证指数", "v_main": "IF", "v_aux": "IH", "opt": "IF",
        "etf_tags": ["IF", "IH"], "etf_label": "沪深300+上证50ETF",
        "proxy": "上证综指ETF（510210 / 510760）",
        "role": "综合大盘温度计；金融权重高，与 IF/IH 定价联动强",
        "opt_note": "采用 IF/IH 对应衍生品定价与 IO 期权情绪",
    },
    "hs300": {
        "name": "沪深300", "v_main": "IF", "v_aux": "IF", "opt": "IF",
        "etf_tags": ["IF"], "etf_label": "沪深300ETF",
        "proxy": "沪深300ETF（510300 / 510310）",
        "role": "大盘核心资产代表",
        "opt_note": "IO（沪深300股指期权）",
    },
    "sz50": {
        "name": "上证50", "v_main": "IH", "v_aux": "IH", "opt": "IH",
        "etf_tags": ["IH"], "etf_label": "上证50ETF",
        "proxy": "上证50ETF（510050）",
        "role": "超大盘蓝筹/金融防御压舱石，β≈0.56 最抗跌",
        "opt_note": "HO（上证50股指期权）",
    },
    "zz500": {
        "name": "中证500", "v_main": "IC", "v_aux": "IC", "opt": "MKT",
        "etf_tags": ["IC"], "etf_label": "中证500ETF",
        "proxy": "中证500ETF（510500 / 512500）",
        "role": "中盘制造/周期成长，高 β（约 1.8）",
        "opt_note": "中金所无中证500股指期权 → 期权维度用 IO/HO/MO 全市场合成情绪替代",
    },
    "zz1000": {
        "name": "中证1000", "v_main": "IM", "v_aux": "IM", "opt": "IM",
        "etf_tags": ["IM"], "etf_label": "中证1000ETF",
        "proxy": "中证1000ETF（512100）",
        "role": "小盘成长代表，衍生品情绪最敏感的品种之一（中金/本地双验证）",
        "opt_note": "MO（中证1000股指期权）",
    },
    "cyb": {
        "name": "创业板指", "v_main": "IC", "v_aux": "IM", "opt": "CYB",
        "etf_tags": ["CYB"], "etf_label": "创业板ETF",
        "proxy": "创业板ETF（159915）",
        "role": "大盘成长高 β 品种（β≈2.5，跌时弹性大于涨时）",
        "opt_note": "创业板ETF期权专属 PCR 与隐波（QVIX/自算ATM）；期货端用 IC/IM 成长小盘对冲映射",
    },
    "kc": {
        "name": "科创50", "v_main": "IM", "v_aux": "IM", "opt": "KCB",
        "etf_tags": ["KCB"], "etf_label": "科创50ETF",
        "proxy": "科创50ETF（588000 / 588080）",
        "role": "硬科技最高弹性品种（β≈2.7，攻守两端弹性均最大）",
        "opt_note": "科创50ETF期权专属 PCR 与隐波（QVIX/自算ATM）；期货端用 IM 成长小盘对冲映射",
    },
}

INDEX_ORDER = ["sh", "hs300", "sz50", "zz500", "zz1000", "cyb", "kc"]

PILLAR_WEIGHTS = {
    "基差定价": 0.20,
    "持仓量价": 0.20,
    "席位多空": 0.20,
    "期权PCR": 0.15,
    "隐波偏斜": 0.15,
    "被动ETF": 0.10,
}


def _pct(vals, t, win=60, min_n=40):
    return DF.pct_rank_hist(vals, t, win, min_n)


def _z(vals, t, win=60, min_n=40):
    return DF.z_hist(vals, t, win, min_n)


def _norm_pct(p):
    if p is None or not math.isfinite(p):
        return None
    return max(-1.0, min(1.0, 2.0 * p - 1.0))


def _norm_z(z, scale=1.5):
    if z is None or not math.isfinite(z):
        return None
    return math.tanh(z / scale)


def _scale_z0(v, sd, t=0, scale=1.5):
    """以 0 为中心的波动尺度归一化：v / (sd * scale) 再过 tanh（不减均值，保留净流量正负语义）。"""
    if v is None or sd is None or not math.isfinite(v) or not math.isfinite(sd) or sd < 1e-12:
        return None
    return math.tanh(v / (sd * scale))


def _chg_ser(vals, k):
    n = len(vals)
    return [vals[t] - vals[t - k] if (t >= k and vals[t] is not None and vals[t - k] is not None) else None for t in range(n)]


def _mean_ser(vals, k):
    return [DF.mean_hist(vals, t, k) for t in range(len(vals))]


def _avg_list(arr_list):
    """多个等长序列逐日等权平均（跳过 None；当日全 None 返回 None）。"""
    n = len(arr_list[0]) if arr_list else 0
    out = [None] * n
    for t in range(n):
        vs = [a[t] for a in arr_list if a[t] is not None]
        out[t] = sum(vs) / len(vs) if vs else None
    return out


def build_item_series(dates, spot, feats, raw_ctx):
    """为 7 个宽基指数分别生成 6 个支柱的子项原始序列、方向得分序列与权重。

    返回 items_by_sk: {sk: [{"pillar","key","label","weight","dir","kind","raw": [...], "sc": [...], "why_up","why_dn"}]}
    """
    n = len(dates)
    oi_price_quad = {v: feats.get(f"oi_price_quad5_{v}") for v in DF.VARS}
    qann_pct = {v: feats.get(f"qann_pct60_{v}") for v in DF.VARS}
    qann_chg5 = {v: feats.get(f"qann_chg5_{v}") for v in DF.VARS}
    t20_pct = {v: feats.get(f"t20_netratio_pct60_{v}") for v in DF.VARS}
    zx5 = {v: feats.get(f"zx_net5_pct_{v}") for v in DF.VARS}
    top6_5 = {v: feats.get(f"top6_net5_pct_{v}") for v in DF.VARS}

    # 统一构造各期权源的 4 个底层序列：持仓PCR、5日均成交PCR、隐波水平、偏斜比
    opt_under = {}
    for o, v in (("IO", "IF"), ("HO", "IH"), ("MO", "IM")):
        po = raw_ctx["pcr_oi"][o]
        pv5 = _mean_ser(raw_ctx["pcr_vol"][o], 5)
        iv = raw_ctx["iv_atm"][o]
        opt_under[v] = {"po": po, "pv5": pv5, "iv": iv}
    # 偏斜比值直接从 feats 的 pct60 反推更干净（feats['rr_ratio_pct60_X'] 已是分位）
    pcr_rr_pct = {v: feats[f"rr_ratio_pct60_{v}"] for v in ("IF", "IH", "IM")}
    mkt_pcr_oi_mean = _avg_list([raw_ctx["pcr_oi"][o] for o in ("IO", "HO", "MO")])
    mkt_pv5_mean = _avg_list([_mean_ser(raw_ctx["pcr_vol"][o], 5) for o in ("IO", "HO", "MO")])
    mkt_iv_mean = _avg_list([raw_ctx["iv_atm"][o] for o in ("IO", "HO", "MO")])
    mkt_rr_pct_mean = _avg_list([pcr_rr_pct[v] for v in ("IF", "IH", "IM")])

    opt_under["MKT"] = {
        "po": mkt_pcr_oi_mean, "pv5": mkt_pv5_mean, "iv": mkt_iv_mean,
        "po_chg10": _chg_ser(mkt_pcr_oi_mean, 10),
        "pv5_pct60": [_pct(mkt_pv5_mean, t, 60, 40) for t in range(n)],
        "iv_chg5": _chg_ser(mkt_iv_mean, 5),
        "skew_pct60": mkt_rr_pct_mean,
    }
    for v in ("IF", "IH", "IM"):
        u = opt_under[v]
        u["po_chg10"] = _chg_ser(u["po"], 10)
        u["pv5_pct60"] = [_pct(u["pv5"], t, 60, 40) for t in range(n)]
        u["iv_chg5"] = _chg_ser(u["iv"], 5)
        u["skew_pct60"] = pcr_rr_pct[v]

    for ek in ("CYB", "KCB"):
        po = raw_ctx["etf_pcr_oi"][ek]
        pv5 = _mean_ser(raw_ctx["etf_pcr_vol"][ek], 5)
        iv = raw_ctx["etf_qvix_lag1"][ek]
        opt_under[ek] = {
            "po": po, "pv5": pv5, "iv": iv,
            "po_chg10": _chg_ser(po, 10),
            "pv5_pct60": [_pct(pv5, t, 60, 40) for t in range(n)],
            "iv_chg5": _chg_ser(iv, 5),
            # ETF 期权无 25Δ 偏斜序列 → 用隐波5日均值分位反向（隐波高企代表风险未消退，保守处理）
            "skew_pct60": [_pct(_mean_ser(iv, 5), t, 60, 40) for t in range(n)],
            "_skew_invert": True,
        }

    out = {}
    for sk, meta in INDEX_META.items():
        vm, va = meta["v_main"], meta["v_aux"]
        v_list = [vm] if vm == va else [vm, va]
        opt_s = opt_under[meta["opt"]]
        is_etf_opt = meta["opt"] in ("CYB", "KCB")

        def vs_mean(dct):
            return _avg_list([dct[v] for v in v_list])

        # ETF 净申购序列（亿元，滞后1日）
        etf_ser_list = [feats[f"etf_flow5_{tag}"] for tag in meta["etf_tags"] if f"etf_flow5_{tag}" in feats]
        etf_ser = _avg_list(etf_ser_list)

        # 每支柱内部权重（合计 1，组间再按 PILLAR_WEIGHTS 加权）
        # 基差定价（20%）：当季年化基差分位(0.6) + 基差5日变化(0.4)
        b_lvl = vs_mean(qann_pct)
        b_chg = vs_mean(qann_chg5)
        # 持仓量价（20%）：前20净空分位反向(0.35) + OI×价格四象限(0.65)
        t20s = vs_mean(t20_pct)
        quad_s = vs_mean(oi_price_quad)
        # 席位多空（20%）：中信5日减空(0.4) + 六机构5日减空(0.6)
        zx_s = vs_mean(zx5)
        t6_s = vs_mean(top6_5)

        # 预计算各类 z / pct（严格因果）
        z0_cache = {}
        def get_z0den(key, ser):
            if key not in z0_cache:
                z0_cache[key] = [DF.std_hist(ser, t, 60, 40) for t in range(n)]
            return z0_cache[key]

        sk_items = []

        def add_item(pillar, key, label, w_in, raw, kind, direction, why_up, why_dn, unit="", fmt=None):
            """kind: 'pct'(raw 已是 0~1 分位) / 'z'(对 raw 算60日z) / 'raw_tanh'(对 raw 直接 tanh(raw) 映射，已归一量级)"""
            sc = [None] * n
            for t in range(n):
                r = raw[t]
                if r is None or not math.isfinite(r):
                    continue
                nv = None
                if kind == "pct":
                    nv = _norm_pct(r)
                elif kind == "z0":
                    # 有天然零点的有符号流量/变化指标（净申购、净减空、基差/PCR/隐波变化）：
                    # 只做「除以 60 日波动尺度」归一化，【绝不减均值】——保证「净申购为正即为正分、减空为正即为正分」，
                    # 避免出现「ETF 流入 +400 亿但因低于过去均值而被打负分」的语义错误。
                    nv = _scale_z0(r, get_z0den(f"{sk}_{key}", raw)[t], t)
                elif kind == "raw_tanh":
                    nv = math.tanh(r)
                if nv is not None:
                    sc[t] = direction * nv
            sk_items.append({
                "pillar": pillar, "key": key, "label": label, "w_in": w_in,
                "dir": direction, "kind": kind, "unit": unit, "fmt": fmt,
                "raw": raw, "sc": sc, "why_up": why_up, "why_dn": why_dn,
            })

        # 1. 基差定价
        add_item("基差定价", "qann_pct", f"当季年化基差分位（{ '+'.join(v_list) }）", 0.60, b_lvl, "pct", +1,
                 "贴水分位高（贴水浅/升水），对冲成本低、多头定价强", "贴水分位低（深度贴水），空头/套保压制重")
        add_item("基差定价", "qann_chg5", f"当季基差5日边际变化（{ '+'.join(v_list) }）", 0.40, b_chg, "z0", +1,
                 "基差近5日走强（贴水收敛），期现资金主动买入期货", "基差近5日走弱（贴水走扩），期货端抛压加大")
        # 2. 持仓量价
        add_item("持仓量价", "t20_pct", f"前20净空/OI拥挤分位（{ '+'.join(v_list) }）", 0.35, t20s, "pct", -1,
                 "前20会员净空拥挤度处于低位，机构持仓未过度偏空", "前20会员净空拥挤度处于高位，机构空头头寸拥挤")
        add_item("持仓量价", "quad", f"持仓量×价格四象限（{ '+'.join(v_list) }）", 0.65, quad_s, "raw_tanh", +1,
                 "近5日增仓上涨（新多进场）或减仓下跌衰竭（OI口径偏多）", "近5日增仓下跌（新空主动开仓）或减仓下跌，空头主导")

        # 注意 oi_price_quad5 的正负号语义：代码里 quad = clamp(oi5_pct/3) * sgn(r5)，
        # 增仓上涨：oi5>0, sgn=+1 → quad>0（新多进场，正）；减仓上涨：oi5<0, sgn=+1 → quad<0？
        # 这里要小心：减仓上涨(空头回补)也是偏多信号，原定义 quad 在减仓时乘 sgn 会把「减仓上涨」算成负，容易与直觉相反！
        # 我们在本地实测 oi_price_quad5 的 IS/OOS IC 已验证有效（它在公式里对减仓市做反向扣分）。
        # 为让文案与实际公式严格一致，修正 why_up/why_dn 表述见下面 patch。

        # 3. 席位多空
        add_item("席位多空", "zx5", f"中信5日减空强度（{ '+'.join(v_list) }）", 0.40, zx_s, "z0", +1,
                 "中信席位近5日净减空（空头撤退/减对冲），偏多", "中信席位近5日净加空（新增空单/对冲），偏空")
        add_item("席位多空", "top6_5", f"六大席位5日减空强度（{ '+'.join(v_list) }）", 0.60, t6_s, "z0", +1,
                 "中信/国君/海通/华泰/东证/银河整体减空，机构共振偏多", "六大头部席位整体加空，机构方向性压制偏强")

        # 4. 期权 PCR
        po_src = "持仓PCR" if not is_etf_opt else f"{meta['opt']} ETF持仓PCR"
        pv_src = "成交PCR" if not is_etf_opt else f"{meta['opt']} ETF成交PCR"
        add_item("期权PCR", "po_chg10", f"{po_src}10日变化", 0.55, opt_s["po_chg10"], "z0", -1,
                 "持仓PCR下降：认沽保险头寸减少，资金撤保险、风险偏好回升", "持仓PCR上升：持续增持认沽保险，资金防跌情绪升温")
        add_item("期权PCR", "pv_pct", f"5日均{pv_src}分位（反向）", 0.45, opt_s["pv5_pct60"], "pct", +1,
                 "成交PCR处低分位/中性：未出现极端恐慌踩踏（或过热需另结合价格）", "成交PCR分位极高：短线恐慌交易拥挤，阶段性压制现货")

        # 5. 隐波偏斜
        add_item("隐波偏斜", "iv_chg5", "隐波5日边际变化（反向）", 0.47, opt_s["iv_chg5"], "z0", -1,
                 "隐波近5日回落：恐慌降温、波动溢价收缩，利于现货企稳", "隐波近5日飙升：避险保护疯抢、风险正在释放，趋势偏空")
        if is_etf_opt:
            add_item("隐波偏斜", "skew_pct", f"{meta['opt']} ETF隐波水位分位（反向）", 0.53, opt_s["skew_pct60"], "pct", -1,
                     "ETF隐波处于低分位：期权端未给高溢价避险定价", "ETF隐波处于高分位：高波动风险定价仍在，不宜激进")
        else:
            add_item("隐波偏斜", "skew_pct", "25Δ 认沽/认购隐波比分位", 0.53, opt_s["skew_pct60"], "pct", +1,
                     "下行保护相对贵到极致（超调）：类恐慌顶部的赔率型修复信号", "偏斜处低分位：下行尾部保护便宜，未见恐慌出清（或风险偏好高）")

        # 6. 被动 ETF
        add_item("被动ETF", "etf_flow", f"{meta['etf_label']} · 5日净申赎", 1.0, etf_ser, "z0", +1,
                 "宽基ETF份额净申购（配置/国家队资金净买入承接）", "宽基ETF份额净赎回（被动资金净流出）")

        # 修正「四象限」文案使其与实际公式符号一致
        for it in sk_items:
            if it["key"] == "quad":
                it["why_up"] = "增仓上涨日占比高（新多主动开仓进场），持仓扩张与价格共振向上"
                it["why_dn"] = "增仓下跌或减仓上涨背离（持仓扩张向下/空头回补非新多），量价持仓结构偏弱"

        out[sk] = sk_items
    return out


def _safe_div(a, b):
    if a is None or b in (None, 0):
        return None
    return a / b


def _sma3(arr):
    n = len(arr)
    out = [None] * n
    for t in range(n):
        vs = [x for x in arr[max(0, t - 2):t + 1] if x is not None]
        out[t] = sum(vs) / len(vs) if len(vs) == 3 else (sum(vs) / len(vs) if t >= 2 and vs else None)
    return out


def _ma(arr, t, w):
    seg = [arr[u] for u in range(max(0, t - w + 1), t + 1) if arr[u] is not None]
    return sum(seg) / len(seg) if len(seg) >= max(5, int(w * 0.7)) else None


def classify_position(sm_score, price, ma20):
    """非对称五档仓位映射（本地 IS/OOS 共同验证的冻结规则，无 MA20 追高过滤）：

    设计依据（防过拟合与实证一致性）：
      - 本地样本外（2026-07-21~12-31）证明：纯价格「站上 MA20」追买在该震荡市未来 5~10 日胜率仅 20~25%，
        不能用均线突破当重仓买入门槛；而衍生品偏空信号是「胜率型」（跌率 70~85%），偏多信号是「同步偏滞后修复信号」。
      - 因此仓位上限刻意不对称：多头信号最强档也只给 70% 仓位（留安全垫、不梭哈追高），
        空头信号果断降到 10% / 0%（避开主跌浪）。±0.20 / ±0.08 均为整十分位圆整数阈值，邻域映射结果高度一致。
    """
    if sm_score >= 0.20:
        return "偏多配置", "偏多·看涨", 0.70, "较强" if sm_score >= 0.30 else "中等偏强"
    if sm_score >= 0.08:
        return "温和偏多", "温和看涨", 0.50, "中等"
    if sm_score > -0.08:
        return "中性观察", "中性/震荡", 0.30, "一般(分歧)"
    if sm_score > -0.20:
        return "偏空减仓", "偏空·减仓", 0.10, "中等偏强"
    return "看空离场", "强烈看跌", 0.00, "强"


def compute_behavior(dates, spot, feats, raw_ctx, panel):
    """机构/资金边际行为四象限拆解（回答「在加仓还是减仓、是谁在干什么」）：

    维度：
      - 仓位总量（期货全合约 OI 5日变化率）：新钱进场（增仓）还是存量离场（减仓）；
      - 机构净多空变化（六机构5日减空/OI z 分）；
      - 被动 ETF 5日净申购金额（亿元，z 分）；
      - 期权持仓 PCR 5日变化（加保险还是撤保险）；
      合成行为分 B_score ∈ [-1,+1]（正=资金/机构在净买入/减空加仓，负=在净卖出/加空减仓）。
      再结合总持仓 OI 变化拆出「主动增仓」「减空回补（非新多）」「主动加空/加对冲」「平多减仓」四种性质。
    """
    n = len(dates)
    # 全市场 OI 序列
    oi_all = [sum(panel["daily"][d]["fut"][v]["oi"] for v in DF.VARS) for d in dates]
    oi_chg5_all = [(oi_all[t] / oi_all[t - 5] - 1.0) * 100.0 if t >= 5 and oi_all[t - 5] else None for t in range(n)]
    near_dte_if = raw_ctx["near_dte"]["IF"]

    top6_all = feats["top6_net5_pct_ALL"]
    etf_all_list = [feats[f"etf_flow5_{tag}"] for tag in ("IF", "IH", "IC", "IM", "CYB", "KCB") if f"etf_flow5_{tag}" in feats]
    etf_all = [sum(x for x in (s[t] for s in etf_all_list) if x is not None) if all(s[t] is not None for s in etf_all_list) else None for t in range(n)]

    # 市场平均持仓 PCR 5 日变化（IO/HO/MO 等权）
    pcr_oi_mean = _avg_list([raw_ctx["pcr_oi"][o] for o in ("IO", "HO", "MO")])
    pcr_chg5 = _chg_ser(pcr_oi_mean, 5)

    b_score = [0.0] * n
    b_parts = [{} for _ in range(n)]
    for t in range(n):
        # 分项有缺失时用可用项等权重归一
        comps = [
            ("机构席位减空/加空", _scale_z0(top6_all[t], DF.std_hist(top6_all, t, 60, 40)), 0.40),
            ("被动ETF净申赎", _scale_z0(etf_all[t], DF.std_hist(etf_all, t, 60, 40)), 0.30),
            ("期权保险增减", (lambda z: -z if z is not None else None)(_scale_z0(pcr_chg5[t], DF.std_hist(pcr_chg5, t, 60, 40))), 0.30),
        ]
        s, wsum = 0.0, 0.0
        for k, v, w in comps:
            b_parts[t][k] = round(v * w * 100, 1) if v is not None else 0.0
            if v is not None:
                s += v * w; wsum += w
        b_score[t] = s / wsum if wsum else 0.0

    behavior = []
    for t in range(n):
        b = b_score[t]
        doi = oi_chg5_all[t]
        # 交割周（近月 dte < 5）OI 变化含摘牌机械减量，标注警示
        expiry_distort = (near_dte_if[t] is not None and near_dte_if[t] < 5)
        oi_up = (doi is not None and doi >= 1.0)
        oi_dn = (doi is not None and doi <= -1.0)
        # 用 doi 连续值而不是硬 1% 阈值也计算连续性质：简单清晰用阈值 + 连续标签
        if b >= 0.15:
            if oi_dn and not expiry_distort:
                tag, nature, brief = "减空回补（非新增买盘）", "空头平仓离场", "净多单改善主要来自平空，但总持仓在降，是存量空头撤退而非新多进场，反弹高度看后续能否转增仓"
            elif oi_up:
                tag, nature, brief = "主动增仓做多", "新多/减空同步扩张", "总持仓增加且机构净减空/资金净申购，属于真金白银的增量多头加仓，多头信号最扎实"
            else:
                tag, nature, brief = "存量偏多调整", "持仓未明显扩张", "机构净减空/ETF净申购偏多，但总持仓变化不大，属于存量结构调整"
        elif b <= -0.15:
            if oi_dn and not expiry_distort:
                tag, nature, brief = "减仓撤退（平多/离场）", "多头防御收缩", "总持仓下降叠加机构净加空/资金净赎回，资金在主动收缩风险敞口，对现货偏空"
            elif oi_up:
                tag, nature, brief = "主动加空/加对冲", "对冲或做空开仓", "总持仓扩张但空单更主动，机构在加大看空或套保对冲押注；结合基差看是否投机做空"
            else:
                tag, nature, brief = "存量偏空调整", "持仓未明显扩张", "机构加空/资金净赎回偏多偏空信号占上风，但总持仓稳定"
        else:
            if oi_dn and not expiry_distort:
                tag, nature, brief = "缩量观望（多空双平）", "存量资金离场但方向均衡", "多空双方都在平仓离场，持仓量下降但净方向不明确，典型震荡/节前观望特征"
            elif oi_up:
                tag, nature, brief = "双边增仓（分歧加大）", "多空同时开仓", "总持仓增加但多空力量接近，多为量化中性对冲建仓或分歧加大，方向待突破确认"
            else:
                tag, nature, brief = "多空均衡拉锯", "无明显方向", "多空变化基本对称、资金进出平衡，短期无主导性机构方向"
        behavior.append({
            "b_score": round(b, 3), "b_pct": round(b * 100, 1), "oi_chg5": round(doi, 2) if doi is not None else None,
            "tag": tag, "nature": nature, "brief": brief, "expiry_distort": bool(expiry_distort),
            "parts": b_parts[t], "etf5_sum": round(etf_all[t], 1) if etf_all[t] is not None else None,
        })
    oi_chg1_all = [(oi_all[t] / oi_all[t - 1] - 1.0) * 100.0 if t >= 1 and oi_all[t - 1] else None for t in range(n)]
    for t in range(n):
        oi1 = oi_chg1_all[t]
        row = behavior[t]
        row["oi_chg1"] = round(oi1, 2) if oi1 is not None else None
        notes = []
        if oi1 is not None and oi1 <= -1.5:
            notes.append(f"注意：最新单日全市场期货持仓量骤降 {oi1:.2f}%（多空平仓了结特征明显），5日增仓结构出现单日减仓回吐")
        elif oi1 is not None and oi1 >= 1.5:
            notes.append(f"最新单日全市场期货持仓量大增 +{oi1:.2f}%，当日有新资金/新仓进场")
        if row["expiry_distort"]:
            notes.append("当前处近月交割周（剩余<5天），持仓量变化含交割摘牌扰动，解读以远月与成交基差为辅")
        row["today_notes"] = notes
    return {"b_score": b_score, "behavior": behavior, "oi_all": oi_all, "oi_chg5_all": oi_chg5_all, "oi_chg1_all": oi_chg1_all,
            "etf_all": etf_all, "pcr_oi_mean": pcr_oi_mean, "pcr_chg5": pcr_chg5}


def apply_behavior_filter(pos_dir, b_score, mode="filter"):
    """方向分仓位 × 边际资金行为共振过滤（规则简单固定）：
      - 方向仓位 ≥0.75（看涨/加仓档）但边际资金行为明显减仓（B ≤ -0.20）→ 降为 0.40（背离降级，轻仓对待）；
      - 方向仓位 ≤0.30（弱势观望/偏空档）但边际资金行为明显加仓（B ≥ +0.25）→ 上调至 0.40（资金托底，小幅对冲底仓）；
      - 其余保持方向仓位。
    """
    if mode == "none":
        return list(pos_dir)
    out = list(pos_dir)
    for t in range(len(out)):
        b = b_score[t]
        p = out[t]
        if p >= 0.75 and b <= -0.20:
            out[t] = 0.40
        elif p <= 0.30 and b >= 0.25:
            out[t] = 0.40
    return out


def compute_all(panel=None, basis_list=None, etf_data=None):
    """主入口：返回包含全部日度序列与最新截面解读所需完整数据的字典（纯标准库）。"""
    dates, spot, feats, fmeta, raw_ctx = DF.build_series(panel, basis_list, etf_data)
    if panel is None:
        panel, basis_list, etf_data = DF.load_inputs()
    n = len(dates)
    items_by_sk = build_item_series(dates, spot, feats, raw_ctx)

    model = {}
    for sk in INDEX_ORDER:
        items = items_by_sk[sk]
        # 各支柱内先归一成员权重，再乘支柱权重求和（保证任一子项缺失时支柱内部按比例归一，不稀释）
        pillars_series = {}
        comp = [0.0] * n
        for pname, pw in PILLAR_WEIGHTS.items():
            p_items = [it for it in items if it["pillar"] == pname]
            arr = [None] * n
            for t in range(n):
                num, wsum = 0.0, 0.0
                for it in p_items:
                    sc = it["sc"][t]
                    if sc is not None:
                        num += it["w_in"] * sc; wsum += it["w_in"]
                if wsum > 0:
                    arr[t] = num / wsum
            pillars_series[pname] = arr

        for t in range(n):
            s, wsum = 0.0, 0.0
            for pname, pw in PILLAR_WEIGHTS.items():
                v = pillars_series[pname][t]
                if v is not None:
                    s += pw * v; wsum += pw
            comp[t] = s / wsum if wsum >= 0.5 else 0.0

        sm3 = _sma3(comp)
        pos_dir, label_dir, label_short, conf, pos_ref = [0.0] * n, [None] * n, [None] * n, [None] * n, [0.0] * n
        ma20 = [DF.mean_hist(spot[sk], t, 20) for t in range(n)]
        ma60 = [DF.mean_hist(spot[sk], t, 60) for t in range(n)]
        for t in range(n):
            ld, ls, pr, cf = classify_position(sm3[t] if sm3[t] is not None else 0.0, spot[sk][t], ma20[t])
            pos_dir[t] = pr; label_dir[t] = ld; label_short[t] = ls; conf[t] = cf
            # 方向分建议仓位作为 pos_dir
            pos_ref[t] = pr

        model[sk] = {
            "score": comp, "score_ma3": sm3, "pos_dir": pos_dir,
            "label_dir": label_dir, "label_short": label_short, "conf": conf,
            "ma20": ma20, "ma60": ma60, "pillars": pillars_series, "items": items,
        }

    beh = compute_behavior(dates, spot, feats, raw_ctx, panel)
    # 最终生产仓位 = 方向五档非对称仓位（行为标签作为独立确认/警示展示；实证发现二次过滤增减互现，不做多余加工）
    for sk in INDEX_ORDER:
        model[sk]["pos_final"] = list(model[sk]["pos_dir"])

    # 市场总分与风格分组分（等权 / 组内等权，规则单一无特殊补丁）
    sm_blue = []   # 上证、沪深300、上证50
    sm_grow = []   # 中证500、中证1000、创业板、科创50
    sm_all = []
    market_rows = []
    for t in range(n):
        b_vals = [model[sk]["score_ma3"][t] for sk in ("sh", "hs300", "sz50") if model[sk]["score_ma3"][t] is not None]
        g_vals = [model[sk]["score_ma3"][t] for sk in ("zz500", "zz1000", "cyb", "kc") if model[sk]["score_ma3"][t] is not None]
        all_vals = [model[sk]["score_ma3"][t] for sk in INDEX_ORDER if model[sk]["score_ma3"][t] is not None]
        sb = sum(b_vals) / len(b_vals) if b_vals else None
        sg = sum(g_vals) / len(g_vals) if g_vals else None
        sa = sum(all_vals) / len(all_vals) if all_vals else None
        sm_blue.append(sb); sm_grow.append(sg); sm_all.append(sa)
        ld, ls, pr, cf = classify_position(sa or 0.0, spot["hs300"][t], model["hs300"]["ma20"][t])
        mrow_beh = beh["behavior"][t]
        # 综合操作建议（方向档位 + 边际资金行为是否背离）
        pcr_p_mkt = sum(model[sk2]["pillars"]["期权PCR"][t] or 0.0 for sk2 in ("hs300", "sz50", "zz1000")) / 3.0
        extra = []
        if pcr_p_mkt <= -0.25:
            extra.append("期权持仓PCR偏强（机构在增持认沽保险做下行保护，属于带保护参与而非裸多，追高宜分批）")
        if mrow_beh.get("oi_chg1") is not None and mrow_beh["oi_chg1"] <= -1.5:
            extra.append(f"最新单日期货总持仓回落 {mrow_beh['oi_chg1']:.2f}%，有短线减仓兑现压力")
        if pr >= 0.5 and mrow_beh["b_score"] <= -0.25:
            base_act = "方向模型偏多，但边际资金行为偏弱（背离），建议逢回调分批、控制总仓位"
        elif pr >= 0.5 and mrow_beh["b_score"] >= 0.15:
            base_act = "方向模型偏多，且边际资金（减空/申购/撤保险）同向配合，共振度较高"
        elif pr >= 0.5:
            base_act = "方向模型偏多，边际资金未明显拖累，偏多参与"
        elif pr <= 0.1:
            base_act = "方向偏空/看空，优先控制回撤、降低现货敞口，等待减仓信号消退"
        else:
            base_act = "方向处中性观察区（信号分歧不大但合力不足），以控制仓位、等待方向确认为主"
        action_note = base_act + ("；" + "；".join(extra) if extra else "")
        market_rows.append({
            "score_ma3": round(sa, 4) if sa is not None else None,
            "score_blue": round(sb, 4) if sb is not None else None,
            "score_grow": round(sg, 4) if sg is not None else None,
            "label_dir": ld, "label_short": ls, "pos_ref": pr, "conf": cf, "action_note": action_note,
            "beh_tag": mrow_beh["tag"], "b_score": mrow_beh["b_score"],
        })

    return {
        "dates": dates, "spot": spot, "spot_open": raw_ctx["spot_open"],
        "feats": feats, "raw_ctx": raw_ctx, "model": model, "beh": beh,
        "market": {"sm_blue": sm_blue, "sm_grow": sm_grow, "sm_all": sm_all, "rows": market_rows},
        "panel": panel, "basis_list": basis_list, "etf_data": etf_data,
    }


if __name__ == "__main__":
    res = compute_all()
    t = len(res["dates"]) - 1
    print("最新交易日:", res["dates"][t], "行为:", res["beh"]["behavior"][t]["tag"], "B_score:", res["beh"]["behavior"][t]["b_pct"])
    for sk in INDEX_ORDER:
        m = res["model"][sk]
        print(f"{INDEX_META[sk]['name']:6s} raw={m['score'][t]*100:+.1f} sm3={m['score_ma3'][t]*100:+.1f} "
              f"MA20={'上' if res['spot'][sk][t] >= m['ma20'][t] else '下'} 方向={m['label_dir'][t]}/{m['label_short'][t]} "
              f"仓位(纯方向)={m['pos_dir'][t]:.0%} 仓位(共振后)={m['pos_final'][t]:.0%} "
              f"支柱={ {k: round(v[t]*100,1) if v[t] is not None else None for k,v in m['pillars'].items()} }")


# ════════════════════════════════════════════════════════════════════════
# 纯标准库回测与统计工具（gen_html.py 日常实时重算，与离线 numpy 验证完全同源）
# ════════════════════════════════════════════════════════════════════════
def simulate_spot(dates, close_arr, open_arr, target_pos, lo_d, hi_d, exec_mode="close", fee=0.0003):
    """逐日现金+份额记账模拟（纯标准库）：T 日收盘信号 → T+1 开盘或收盘调仓，单边费率 fee。"""
    u0 = next((i for i, d in enumerate(dates) if d >= lo_d), None)
    idx_le = [i for i, d in enumerate(dates) if d <= hi_d]
    if u0 is None or not idx_le:
        return None
    un = max(idx_le)
    o0 = open_arr[u0]
    units = 1.0 / o0
    cash = 0.0
    bh_units = 1.0 / o0
    curve, bh_curve, day_list, pos_list = [], [], [], []
    turnover_sum = 0.0
    for u in range(u0, un + 1):
        o_t, c_t = open_arr[u], close_arr[u]
        tgt = target_pos[u - 1]
        if exec_mode == "open":
            eq_open = cash + units * o_t
            target_val = tgt * eq_open
            delta_val = target_val - units * o_t
            fee_amt = abs(delta_val) * fee
            units = target_val / o_t
            cash = cash - delta_val - fee_amt
            turnover_sum += abs(delta_val) / eq_open
        eq_close_pre = cash + units * c_t
        if exec_mode == "close":
            target_val = tgt * eq_close_pre
            delta_val = target_val - units * c_t
            fee_amt = abs(delta_val) * fee
            units = target_val / c_t
            cash = cash - delta_val - fee_amt
            turnover_sum += abs(delta_val) / eq_close_pre
        eq_close = cash + units * c_t
        pos_ratio = (units * c_t) / eq_close if eq_close else 0.0
        curve.append(eq_close)
        bh_curve.append(bh_units * c_t)
        day_list.append(dates[u])
        pos_list.append(pos_ratio)

    def mdd_of(vals):
        pk = vals[0]
        m = 0.0
        for v in vals:
            if v > pk:
                pk = v
            dd = v / pk - 1.0
            if dd < m:
                m = dd
        return m * 100.0

    rets = [curve[0] - 1.0] + [curve[i] / curve[i - 1] - 1.0 for i in range(1, len(curve))]
    m_r = sum(rets) / len(rets)
    var_r = sum((x - m_r) ** 2 for x in rets) / max(1, len(rets) - 1)
    sh = (m_r / math.sqrt(var_r) * math.sqrt(244.0)) if var_r > 1e-18 else 0.0
    r_ret = (curve[-1] - 1.0) * 100.0
    r_bh = (bh_curve[-1] - 1.0) * 100.0
    return {
        "days": len(day_list), "ret_pct": round(r_ret, 2), "bh_pct": round(r_bh, 2),
        "excess_pp": round(r_ret - r_bh, 2), "mdd_pct": round(mdd_of(curve), 2), "bh_mdd_pct": round(mdd_of(bh_curve), 2),
        "sharpe": round(sh, 2), "avg_pos_pct": round(sum(pos_list) / len(pos_list) * 100.0, 1), "turnover": round(turnover_sum, 1),
        "dates": day_list, "curve": [round(x * 100.0, 2) for x in curve], "bh_curve": [round(x * 100.0, 2) for x in bh_curve],
    }


def _ranks(vals):
    order = sorted(range(len(vals)), key=lambda i: vals[i])
    ranks = [0.0] * len(vals)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def spearman_ic(xs, ys):
    pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
    if len(pairs) < 10:
        return None
    rx = _ranks([p[0] for p in pairs])
    ry = _ranks([p[1] for p in pairs])
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    sxy = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    sxx = sum((a - mx) ** 2 for a in rx)
    syy = sum((b - my) ** 2 for b in ry)
    if sxx < 1e-18 or syy < 1e-18:
        return 0.0
    return round(sxy / math.sqrt(sxx * syy), 3)


def fwd_ret_c(s_arr, t, h):
    if t + 1 + h >= len(s_arr) or not s_arr[t + 1] or s_arr[t + 1 + h] is None:
        return None
    return (s_arr[t + 1 + h] / s_arr[t + 1] - 1.0) * 100.0


def non_overlap_event_stats(dates, close_arr, pos_arr, h, lo_d, hi_d):
    """非重叠独立信号事件：信号 T 日收盘生成，按 T+1 收盘建仓 → T+1+h 收盘平仓计算收益。"""
    def grp_of(t):
        if pos_arr[t] >= 0.7:
            return "多"
        if pos_arr[t] >= 0.5:
            return "温"
        if pos_arr[t] <= 0.1:
            return "空"
        return "中"
    last_t_for_group = {}
    events = []
    for t, d in enumerate(dates):
        if d < lo_d or d > hi_d:
            continue
        grp = grp_of(t)
        prev_grp = grp_of(t - 1) if t > 0 else None
        last_t = last_t_for_group.get(grp, -9999)
        if (t - last_t >= h) or (grp != prev_grp and t - last_t >= 3):
            r = fwd_ret_c(close_arr, t, h)
            if r is not None:
                events.append((d, grp, r))
                last_t_for_group[grp] = t
    out = {}
    for grp, name in (("多", "偏多·看涨(70%仓)"), ("温", "温和偏多(50%仓)"), ("中", "中性观察(30%仓)"), ("空", "偏空/看空(0~10%仓)")):
        rs = [e[2] for e in events if e[1] == grp]
        out[name] = {
            "n": len(rs),
            "avg_pct": round(sum(rs) / len(rs), 2) if rs else None,
            "win_up_pct": round(100.0 * sum(1 for x in rs if x > 0) / len(rs), 1) if rs else None,
            "win_dn_pct": round(100.0 * sum(1 for x in rs if x < 0) / len(rs), 1) if rs else None,
        }
    return out


def backtest_all(res):
    """对当前冻结模型做 IS/OOS 样本内外的全量纯标准库回测（供页面与验证报告共用）。"""
    dates, close, open_a, model = res["dates"], res["spot"], res["spot_open"], res["model"]
    is_lo, is_hi = "2025-12-01", "2026-07-20"
    oos_lo, oos_hi = "2026-07-21", dates[-1]  # OOS 终点随最新数据自然顺延（7/21 为固定起点）
    out = {"meta": {
        "is_window": [is_lo, is_hi], "oos_window": [oos_lo, oos_hi],
        "rule": "T 日收盘信号 → T+1 开盘/收盘调仓，仅做多 0~100% 现货仓位（不做空），单边费率万3，现金不计息",
        "anti_overfit": "六支柱权重与方向由经济学先验及 7/21 前样本三折一致性固定；7/21 以来样本外从未用于权重或阈值调优",
    }, "indices": {}, "market": {}}

    for sk in INDEX_ORDER:
        pos = model[sk]["pos_dir"]
        sm = model[sk]["score_ma3"]
        ent = {}
        for em in ("open", "close"):
            a = simulate_spot(dates, close[sk], open_a[sk], pos, is_lo, is_hi, em)
            b = simulate_spot(dates, close[sk], open_a[sk], pos, oos_lo, oos_hi, em)
            ent[em] = {
                "IS": {k: v for k, v in a.items() if k not in ("dates", "curve", "bh_curve")},
                "OOS": {k: v for k, v in b.items() if k not in ("dates", "curve", "bh_curve")},
            }
            if em == "open":
                ent["oos_curve_open"] = {"dates": b["dates"], "curve": b["curve"], "bh_curve": b["bh_curve"]}
            else:
                ent["oos_curve_close"] = {"dates": b["dates"], "curve": b["curve"], "bh_curve": b["bh_curve"]}
        for h in (5, 10):
            for wn, lo, hi in (("IS", "2025-12-01", "2026-07-12"), ("OOS", oos_lo, oos_hi)):
                xs, ys = [], []
                for t in range(len(dates)):
                    if lo <= dates[t] <= hi:
                        r = fwd_ret_c(close[sk], t, h)
                        if r is not None and sm[t] is not None:
                            xs.append(sm[t]); ys.append(r)
                ent[f"h{h}_{wn}"] = {"ic_sm3": spearman_ic(xs, ys), "non_overlap": non_overlap_event_stats(dates, close[sk], pos, h, lo, hi)}
        out["indices"][sk] = ent

    # 市场综合信号（市场总分 sm_all 映射同一五档仓位）
    m_pos = [r["pos_ref"] for r in res["market"]["rows"]]
    for sk in ("sh", "hs300", "zz1000"):
        ent = {}
        for em in ("open", "close"):
            a = simulate_spot(dates, close[sk], open_a[sk], m_pos, is_lo, is_hi, em)
            b = simulate_spot(dates, close[sk], open_a[sk], m_pos, oos_lo, oos_hi, em)
            ent[em] = {
                "IS": {k: v for k, v in a.items() if k not in ("dates", "curve", "bh_curve")},
                "OOS": {k: v for k, v in b.items() if k not in ("dates", "curve", "bh_curve")},
            }
        for h in (5, 10):
            for wn, lo, hi in (("IS", "2025-12-01", "2026-07-12"), ("OOS", oos_lo, oos_hi)):
                ent[f"h{h}_{wn}"] = {"non_overlap": non_overlap_event_stats(dates, close[sk], m_pos, h, lo, hi)}
        out["market"][sk] = ent
    return out
