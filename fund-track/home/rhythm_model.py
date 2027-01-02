#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""短线节奏与顶底研判模型（rhythm_model）—— 纯标准库、研究/回测/页面/模拟仓台账同源。

设计原则（2027-01-02 定版）：
1. 先判大环境：只用沪深300的 MA20 / MA60 客观划分「牛市趋势环境」（收盘在 MA60 上且 MA20>=MA60）
   与「震荡/偏弱环境」。原因：IS（2025-04~2026-07-20）57% 处于牛市趋势、其余也是牛市途中的短暂回调；
   而 7/21 之后 112 个交易日 0 天处于牛市趋势环境，环境剧变导致牛市抄底尺子失效。
2. 不对称、诚实给信号，绝不硬造高胜率买点：
   - TOP_WARN（防回调警报）：唯一经首轮零窥视盲测验证且此后参数一字未改的强信号（牛熊通用）。
     OOS 7/21~12/31 去重后 14 次信号 13 次随后 5 日下跌（93%），5 日均跌 4.38%，跌超 3% 概率 71%（平时 38%）。
   - BOT_CONFIRM（右侧反弹信号）：弱势背景拉出 >1.5% 中阳 + 全市场机构 5 日大幅减空 >0.2%OI。
     诚实定位「参考信号·快进快出」：非首次零窥视盲测；7/21 后参考对照 5 日收涨率仅 40%（基准 34%），
     但 5 日内冲高超 3% 概率 30%（基准 16%）——说明常能弹一波但不持久，只适合小仓短线快进快出。
   - BOT_WATCH（左侧承接观察）：RSI6<32 且全市场机构减空 >0。IS 胜率 73% 但 OOS 仅 34%（=随机），
     因此降级为「观察提示」：明确告诉用户左侧抄底在弱市胜率低，不鼓励重仓抄底。
   - UP_HOLD / DOWN_WATCH / CHOP：纯环境状态，给「当前处在什么位置」的解释与应对，不冒充必涨必跌预测。
3. 两个连续可读标尺（每天都有信息，不让页面 90% 日子全是「观望」两个字）：
   - 短线热度温度计 heat（0~100°）：RSI6（占一半）+ 成交 PCR 拥挤度（占一半，PCR 分位越低买购追涨越挤越热；
     无 PCR 分位的品种用偏离 20 日线幅度折算）。只是位置温度，不是单独买卖指令。
   - 底部承接证据 4 格：①跌超卖 RSI6<32 ②跌离均线远 dev20<-3% ③本品种机构减空 top6>0 ④价格翻红或基差走强（r1>0 或 qb>0）。
     直接展示「跌不动了没有、齐了几格证据、还差哪一格」。
4. 全部输入只用 T 日收盘可知数据；统计默认 5 个交易日冷却去重（避免一波行情重复算几十次）。
"""
from __future__ import annotations

from pathlib import Path

INDEX_ORDER = ["sh", "hs300", "sz50", "zz500", "zz1000", "cyb", "kc"]

RHYTHM_INDEX_MAP = {
    "sh":     {"v": "IF", "opt": "IO",  "iv_f": "IF", "etf": "IF",  "name": "上证指数",  "proxy": "510210 / 510760"},
    "hs300":  {"v": "IF", "opt": "IO",  "iv_f": "IF", "etf": "IF",  "name": "沪深300",   "proxy": "510300 / 510310"},
    "sz50":   {"v": "IH", "opt": "HO",  "iv_f": "IH", "etf": "IH",  "name": "上证50",    "proxy": "510050"},
    "zz500":  {"v": "IC", "opt": "MO",  "iv_f": "IM", "etf": "IC",  "name": "中证500",   "proxy": "510500 / 512500"},
    "zz1000": {"v": "IM", "opt": "MO",  "iv_f": "IM", "etf": "IM",  "name": "中证1000",  "proxy": "512100 / 159845"},
    "cyb":    {"v": "IM", "opt": "CYB", "iv_f": None, "etf": "CYB", "name": "创业板指",  "proxy": "159915 / 159952"},
    "kc":     {"v": "IC", "opt": "KCB", "iv_f": None, "etf": "KCB", "name": "科创50",    "proxy": "588000 / 588080"},
}

# kind: strong=盲测验证强信号；ref=参考信号（非零窥视盲测）；watch=左侧观察提示；env=环境状态（不计方向命中）
STATE_META = {
    "TOP_WARN": {
        "group": "TOP", "label": "反弹过热·防回调警报", "short": "防回调警报", "dir": -1, "kind": "strong",
        "scored": True, "tag": "盲测强信号",
        "color": "#0e6e3d", "bg": "rgba(18,134,74,0.16)",
        "action": "别追高！持仓可逢高减一部分落袋锁利润，等回踩企稳再接",
    },
    "BOT_CONFIRM": {
        "group": "BOT_OK", "label": "右侧反弹信号·快进快出", "short": "右侧反弹", "dir": 1, "kind": "ref",
        "scored": True, "tag": "参考信号",
        "color": "#c81e1e", "bg": "rgba(217,43,43,0.14)",
        "action": "跌中出有力中阳且机构减空：可小仓博短线反弹、涨起来见好就收；震荡市易冲高回落，别重仓当反转死拿",
    },
    "BOT_WATCH": {
        "group": "BOT_LO", "label": "跌出空间·左侧承接观察", "short": "承接观察", "dir": 1, "kind": "watch",
        "scored": True, "tag": "仅观察·别重仓",
        "color": "#b87514", "bg": "rgba(184,117,20,0.13)",
        "action": "跌超卖且有机构减空苗头，但弱市左侧抄底胜率仅三四成：放进自选重点盯，等中阳确认，或仅极小仓试错",
    },
    "UP_HOLD": {
        "group": "UP_ENV", "label": "站上均线·趋势未坏", "short": "趋势未坏", "dir": 0, "kind": "env",
        "scored": False, "tag": "环境参考",
        "color": "#d97706", "bg": "rgba(245,158,11,0.12)",
        "action": "趋势结构未坏（具体看是否在牛市大环境：牛市拿稳不追高；震荡市别当主升浪追）",
    },
    "DOWN_WATCH": {
        "group": "DN_ENV", "label": "弱势磨底·不盲目抄底", "short": "弱势磨底", "dir": 0, "kind": "env",
        "scored": False, "tag": "环境参考",
        "color": "#15803d", "bg": "rgba(18,134,74,0.10)",
        "action": "还在20日线下方弱势区：不追反抽、不提前重仓抄底；但机构加空与恐慌保护已多时，继续暴跌概率反而不高，也不必低位割肉",
    },
    "CHOP": {
        "group": "CHOP", "label": "方向不明·震荡观望", "short": "震荡观望", "dir": 0, "kind": "env",
        "scored": False, "tag": "环境参考",
        "color": "#64748b", "bg": "rgba(107,114,128,0.10)",
        "action": "没有清晰的顶底强信号：多看少动、避免来回追涨杀跌，重点看下方温度与承接证据变化",
    },
}

FROZEN_RULES = {
    # ① 防回调警报：自首轮零窥视盲测冻结后永不修改
    "top_rsi": 75.0,
    "top_pcrvp": 0.20,
    "top_max_top6": 0.5,
    # ② 右侧反弹信号：按清晰因果定义固定（弱势/10日下跌背景 + 单日>1.5%中阳 + 全市场机构5日减空>0.2%OI）
    "bot_conf_r1": 1.5,
    "bot_conf_mkt_top6": 0.2,
    # ③ 左侧承接观察：RSI6<32 且全市场机构5日减空>0
    "bot_watch_rsi": 32.0,
    "cooldown": 5,
}


def _rsi(arr, t, p=6):
    if t < p:
        return None
    g = l = 0.0
    for j in range(t - p + 1, t + 1):
        d = arr[j] - arr[j - 1]
        if d > 0:
            g += d
        else:
            l -= d
    if g + l == 0:
        return 50.0
    return 100.0 * g / (g + l)


def _mean(arr, t, w):
    if t < w - 1:
        return None
    vals = [arr[u] for u in range(t - w + 1, t + 1) if arr[u] is not None]
    return sum(vals) / w if len(vals) == w else None


def _chg(arr, t, w):
    if t < w or arr[t] is None or arr[t - w] is None or arr[t - w] == 0:
        return None
    return (arr[t] / arr[t - w] - 1.0) * 100.0


def build_rhythm_series(res, panel_daily=None):
    """从 DM.compute_all() 的 res 直接计算逐日指标（无未来函数）与市场牛熊大环境序列。"""
    dates = res["dates"]
    n = len(dates)
    feats = res["feats"]
    raw_ctx = res["raw_ctx"]
    if panel_daily is None and isinstance(res.get("panel"), dict):
        panel_daily = res["panel"].get("daily")
    if panel_daily is None:
        import json
        panel_daily = json.loads((Path(__file__).resolve().parent / "panel.json").read_text(encoding="utf-8"))["daily"]

    def farr(key):
        a = feats.get(key, [None] * n)
        return [float(x) if x is not None else None for x in a]

    mkt_top6 = farr("top6_net5_pct_ALL")
    oi_sum = []
    for d in dates:
        fut = panel_daily.get(d, {}).get("fut", {})
        vals = [fut.get(v, {}).get("oi") for v in ("IF", "IH", "IC", "IM")]
        oi_sum.append(sum(float(x) for x in vals) if all(x is not None for x in vals) else None)

    per_idx = {}
    for sk in INDEX_ORDER:
        cfg = RHYTHM_INDEX_MAP[sk]
        v = cfg["v"]
        close = [float(x) for x in res["spot"][sk]]
        opn = [float(x) for x in res["spot_open"][sk]]
        ma5 = [_mean(close, t, 5) for t in range(n)]
        ma20 = [_mean(close, t, 20) for t in range(n)]
        ma60 = [_mean(close, t, 60) for t in range(n)]

        top6 = farr(f"top6_net5_pct_{v}")
        zx = farr(f"zx_net5_pct_{v}")
        qb = farr(f"qann_chg5_{v}")
        quad = farr(f"oi_price_quad5_{v}")
        etf = farr(f"etf_flow5_{cfg['etf']}")
        opt_suf = "IF" if cfg["opt"] == "IO" else ("IH" if cfg["opt"] == "HO" else "IM")
        pcr_vp = farr(f"pcr_vol_pct60_{opt_suf}")
        if cfg["iv_f"]:
            iv5 = farr(f"iv_chg5_{cfg['iv_f']}")
        else:
            tag = "CYB" if sk == "cyb" else "KCB"
            qv = [float(x) if x is not None else None for x in raw_ctx["etf_qvix_lag1"][tag]]
            iv5 = [None if (t < 5 or qv[t] is None or qv[t - 5] is None) else qv[t] - qv[t - 5] for t in range(n)]

        rows = []
        for t in range(n):
            r1, r5, r10 = _chg(close, t, 1), _chg(close, t, 5), _chg(close, t, 10)
            m20, m60 = ma20[t], ma60[t]
            dev20 = (close[t] / m20 - 1.0) * 100.0 if m20 else None
            above20 = (close[t] >= m20) if m20 is not None else None
            ma20_up = (m20 >= ma20[t - 3]) if (m20 is not None and t >= 3 and ma20[t - 3] is not None) else None
            oi5_pct = (oi_sum[t] / oi_sum[t - 5] - 1.0) * 100.0 if (t >= 5 and oi_sum[t] and oi_sum[t - 5]) else None

            r1_f = (close[t + 1] / close[t] - 1.0) * 100.0 if t + 1 < n else None
            r3_f = (close[t + 3] / close[t] - 1.0) * 100.0 if t + 3 < n else None
            r5_f = (close[t + 5] / close[t] - 1.0) * 100.0 if t + 5 < n else None
            r10_f = (close[t + 10] / close[t] - 1.0) * 100.0 if t + 10 < n else None
            up5 = dn5 = None
            if t + 5 < n:
                seg5 = close[t + 1:t + 6]
                up5 = (max(seg5) / close[t] - 1.0) * 100.0
                dn5 = (min(seg5) / close[t] - 1.0) * 100.0

            rows.append({
                "t": t, "date": dates[t], "close": close[t], "open": opn[t],
                "ma5": ma5[t], "ma20": m20, "ma60": m60,
                "r1": r1, "r5": r5, "r10": r10, "rsi6": _rsi(close, t, 6),
                "dev20": dev20, "above20": above20, "ma20_up": ma20_up,
                "above_ma5": (close[t] >= ma5[t] if ma5[t] is not None else None),
                "top6": top6[t], "zx": zx[t], "qb": qb[t], "quad": quad[t], "etf": etf[t],
                "mkt_top6": mkt_top6[t], "oi5_pct": oi5_pct, "pcr_vp": pcr_vp[t], "iv5": iv5[t],
                "r1_f": r1_f, "r3_f": r3_f, "r5_f": r5_f, "r10_f": r10_f, "up5": up5, "dn5": dn5,
            })
        per_idx[sk] = rows

    # 市场宽度 + 客观牛熊大环境（沪深300 在 MA60 上方且 MA20>=MA60）
    hs_close = [r["close"] for r in per_idx["hs300"]]
    for t in range(n):
        hs_ma20 = _mean(hs_close, t, 20)
        hs_ma60 = _mean(hs_close, t, 60)
        mkt_bull = bool(hs_ma20 is not None and hs_ma60 is not None and hs_close[t] > hs_ma60 and hs_ma20 >= hs_ma60)
        br_dn20 = sum(1 for sk in INDEX_ORDER if per_idx[sk][t]["above20"] is False)
        br_up20 = sum(1 for sk in INDEX_ORDER if per_idx[sk][t]["above20"] is True)
        for sk in INDEX_ORDER:
            per_idx[sk][t]["mkt_bull"] = mkt_bull
            per_idx[sk][t]["br_dn20"] = br_dn20
            per_idx[sk][t]["br_up20"] = br_up20

    return {"dates": dates, "per_idx": per_idx}


def heat_score(r):
    """短线过热温度计（0~100，纯位置刻度，不是单独买卖指令）。"""
    rsi = r["rsi6"] if r["rsi6"] is not None else 50.0
    if r["pcr_vp"] is not None:
        crowd = (1.0 - r["pcr_vp"]) * 100.0
    else:
        d20 = r["dev20"] if r["dev20"] is not None else 0.0
        crowd = max(0.0, min(100.0, (d20 + 6.0) / 16.0 * 100.0))
    h = 0.5 * max(0.0, min(100.0, rsi)) + 0.5 * max(0.0, min(100.0, crowd))
    return round(h, 1)


def evidence(r):
    """底部承接 4 格证据（与互斥状态独立，每天都显示齐了几格）。"""
    rsi = r["rsi6"] if r["rsi6"] is not None else 50.0
    d20 = r["dev20"] if r["dev20"] is not None else 0.0
    t6 = r["top6"] if r["top6"] is not None else 0.0
    qb = r["qb"] if r["qb"] is not None else 0.0
    r1 = r["r1"] if r["r1"] is not None else 0.0
    items = [
        {"label": "短线跌超卖（RSI6<32）", "short": "跌超卖", "ok": bool(rsi < 32.0), "val": f"RSI6={rsi:.0f}"},
        {"label": "跌离20日线较远（<-3%）", "short": "偏离深", "ok": bool(d20 < -3.0), "val": f"偏离{d20:+.1f}%"},
        {"label": "本品种机构减空（5日>0）", "short": "机构减空", "ok": bool(t6 > 0), "val": f"{t6:+.2f}%OI"},
        {"label": "价格翻红或基差走强", "short": "初步企稳", "ok": bool(r1 > 0 or qb > 0), "val": f"日{r1:+.1f}%/基差{qb:+.1f}"},
    ]
    return {"n": sum(1 for x in items if x["ok"]), "items": items}


def classify_day(r, rules=FROZEN_RULES):
    rsi6 = r["rsi6"]
    top6 = r["top6"]
    qb = r["qb"] if r["qb"] is not None else 0.0
    pvp = r["pcr_vp"]
    r1 = r["r1"] if r["r1"] is not None else 0.0
    r10 = r["r10"] if r["r10"] is not None else 0.0
    mkt_t6 = r["mkt_top6"] if r["mkt_top6"] is not None else 0.0

    # ① 防回调警报（零窥视盲测王牌，参数冻结不动）
    if (
        rsi6 is not None and rsi6 > rules["top_rsi"]
        and pvp is not None and pvp < rules["top_pcrvp"]
        and ((top6 is not None and top6 < 0) or qb < 0)
        and not (top6 is not None and top6 > rules["top_max_top6"])
    ):
        return "TOP_WARN"

    # ② 右侧反弹信号（参考规则：快进快出）
    weak_bg = (r["above20"] is False) or (r10 < 0)
    if weak_bg and r1 > rules["bot_conf_r1"] and mkt_t6 > rules["bot_conf_mkt_top6"]:
        return "BOT_CONFIRM"

    # ③ 左侧承接观察（超卖+市场减空，仅观察）
    if rsi6 is not None and rsi6 < rules["bot_watch_rsi"] and mkt_t6 > 0:
        return "BOT_WATCH"

    # ④ 站上均线·趋势未坏（环境）
    if r["above20"] is True and r["ma20_up"] is True and rsi6 is not None and rsi6 < 85:
        return "UP_HOLD"

    # ⑤ 弱势磨底（环境）
    if r["above20"] is False and ((top6 is not None and top6 < 0) or mkt_t6 < 0 or r["br_dn20"] >= 4):
        return "DOWN_WATCH"

    return "CHOP"


def build_reasons(sk, st, r):
    rsi_s = f"RSI6 {r['rsi6']:.0f}" if r["rsi6"] is not None else "RSI--"
    t6 = r["top6"]
    mkt_t6 = r["mkt_top6"] if r["mkt_top6"] is not None else 0.0
    r1 = r["r1"] if r["r1"] is not None else 0.0
    r5 = r["r5"] if r["r5"] is not None else 0.0
    qb = r["qb"]
    pvp = r["pcr_vp"]
    bull = bool(r["mkt_bull"])

    if st == "TOP_WARN":
        w = [f"短线涨急超买（{rsi_s}，近5日 {r5:+.1f}%）"]
        if pvp is not None:
            w.append(f"追涨买认购很挤（成交PCR在近60天里仅 {pvp*100:.0f}% 低位）")
        if t6 is not None and t6 < 0:
            w.append(f"六大机构在撤退加空（5日加空 {t6:+.2f}%OI）")
        else:
            w.append(f"期货跟不上现货（基差5日走弱 {qb:+.1f}点）" if qb is not None else "期货基差背离")
        return w

    if st == "BOT_CONFIRM":
        bg = "还在20日线下方" if r["above20"] is False else "近10日跌过一波"
        return [
            f"{bg}，当天拉出 {r1:+.1f}% 有力中阳线",
            f"全市场六大机构5天净减空单 {mkt_t6:+.2f}%OI（空头撤退）",
            "历史参考：5日内弹超3%概率翻倍(30% vs 16%)，但收涨率仅40%——宜快进快出",
        ]

    if st == "BOT_WATCH":
        return [
            f"短线已跌超卖（{rsi_s}，近5日 {r5:+.1f}%）",
            f"全市场机构5天净减空 {mkt_t6:+.2f}%OI（有初步承接苗头）",
            "但7/21后这类左侧抄底胜率只有34%（等于没优势），只观察别重仓",
        ]

    if st == "UP_HOLD":
        if bull:
            act = "大盘处于牛市趋势环境：顺势持有即可，不必因短期波动轻易下车"
        else:
            act = "大盘不在牛市趋势里：7/21后站回均线多为反弹尾声（5日均冲仅+0.7%），拿着可以、别追高加仓"
        return [
            f"站上20日线且均线上行（高于均线 {r['dev20']:+.1f}%，{rsi_s}）",
            act,
            f"本品种机构5日净空单变动 {t6:+.2f}%OI（负值=机构在加空）" if t6 is not None else "席位数据中性",
        ]

    if st == "DOWN_WATCH":
        w = [f"股价压在20日线下方（偏离 {r['dev20']:+.1f}%，{rsi_s}）"]
        if t6 is not None and t6 < 0:
            w.append(f"本品种六机构5日加空 {t6:+.2f}%OI，空头尚未收手")
        elif mkt_t6 < 0:
            w.append(f"全市场机构5日加空 {mkt_t6:+.2f}%OI，整体空头仍压顶")
        else:
            w.append(f"全市场 {r['br_dn20']}/7 个宽基在20日线下，整体偏弱")
        w.append("数据实证：这种已加空+弱市位置随后5日跌超3%概率反而仅6%~10%（低于平时38%），多为磨底而非暴跌")
        return w

    # CHOP
    d20_txt = f"{r['dev20']:+.1f}%" if r["dev20"] is not None else "--"
    if r["above20"] is True:
        first = f"刚站上20日线但均线还没抬头（{rsi_s}，偏离 {d20_txt}）" if not r["ma20_up"] else f"站上20日线但RSI偏热（{rsi_s}）"
    else:
        first = f"略低于20日线（{rsi_s}，偏离 {d20_txt}）"
    return [
        first,
        f"全市场机构5日净空单变化 {mkt_t6:+.2f}%OI，多空拉锯",
        "多空信号互相抵消、没有清晰顶底，少动多看",
    ]


def build_states(series, rules=FROZEN_RULES):
    out = {}
    for sk in INDEX_ORDER:
        lst = []
        rows = series["per_idx"][sk]
        for r in rows:
            key = classify_day(r, rules)
            meta = STATE_META[key]
            action = meta["action"]
            if key == "UP_HOLD" and r["mkt_bull"]:
                action = "大盘在牛市趋势环境：顺势拿住为主、别轻易下车，也避免短线过热时追加"
            lst.append({
                "state": key, "group": meta["group"], "label": meta["label"], "short": meta["short"],
                "dir": meta["dir"], "scored": meta["scored"], "kind": meta["kind"], "tag": meta["tag"],
                "color": meta["color"], "bg": meta["bg"], "action": action,
                "why": build_reasons(sk, key, r), "heat": heat_score(r), "evid": evidence(r),
                "mkt_bull": r["mkt_bull"],
            })
        out[sk] = lst
    return out


def _pick_events(series, states, sk_list, group_key, lo_date, hi_date, cooldown=5, pred=None):
    picked = []
    for sk in sk_list:
        last_t = -9999
        rows = series["per_idx"][sk]
        for t, d in enumerate(series["dates"]):
            if d < lo_date or d > hi_date:
                continue
            if states[sk][t]["group"] != group_key:
                continue
            r = rows[t]
            if r["r5_f"] is None or r["up5"] is None:
                continue
            if t - last_t < cooldown:
                continue
            if pred is not None and not pred(r):
                continue
            last_t = t
            picked.append({"sk": sk, "t": t, "date": d, "r3": r["r3_f"], "r5": r["r5_f"],
                           "up5": r["up5"], "dn5": r["dn5"]})
    return picked


def _baseline_events(series, sk_list, lo_date, hi_date, cooldown=5):
    base = []
    for sk in sk_list:
        last_t = -9999
        rows = series["per_idx"][sk]
        for t, d in enumerate(series["dates"]):
            if d < lo_date or d > hi_date:
                continue
            r = rows[t]
            if r["r5_f"] is None or r["up5"] is None or t - last_t < cooldown:
                continue
            last_t = t
            base.append(r)
    return base


def evaluate_group(series, states, group_key, lo_date, hi_date, sk_list=None, cooldown=5, dir_sign=None):
    """统一统计某状态组表现（5日冷却去重）。dir_sign: -1看空、+1看多、None按状态定义。"""
    sk_list = sk_list or INDEX_ORDER
    picked = _pick_events(series, states, sk_list, group_key, lo_date, hi_date, cooldown)
    base = _baseline_events(series, sk_list, lo_date, hi_date, cooldown)
    if dir_sign is None:
        dir_sign = STATE_META["TOP_WARN"]["dir"] if group_key == "TOP" else 1
    is_long = dir_sign > 0

    def win_of(x):
        return (x > 0) if is_long else (x < 0)

    b_r5 = [r["r5_f"] for r in base]
    b_up = [r["up5"] for r in base]
    b_dn = [r["dn5"] for r in base]
    base_r5_mean = sum(b_r5) / len(b_r5) if b_r5 else 0.0
    base_win = sum(1 for x in b_r5 if win_of(x)) / len(b_r5) * 100.0 if b_r5 else None
    base_up3 = sum(1 for x in b_up if x >= 3.0) / len(b_up) * 100.0 if b_up else None
    base_dn3 = sum(1 for x in b_dn if x <= -3.0) / len(b_dn) * 100.0 if b_dn else None

    n = len(picked)
    if not n:
        return {"n": 0, "win_pct": None, "base_win_pct": round(base_win, 1) if base_win is not None else None,
                "mean_r5": None, "base_r5_mean": round(base_r5_mean, 2), "mean_r3": None,
                "mean_up5": None, "mean_dn5": None, "up3_pct": None, "dn3_pct": None,
                "base_up3_pct": round(base_up3, 1) if base_up3 is not None else None,
                "base_dn3_pct": round(base_dn3, 1) if base_dn3 is not None else None}

    r5s = [x["r5"] for x in picked]
    r3s = [x["r3"] for x in picked if x["r3"] is not None]
    ups = [x["up5"] for x in picked]
    dns = [x["dn5"] for x in picked]
    return {
        "n": n,
        "win_pct": round(sum(1 for x in r5s if win_of(x)) / n * 100.0, 1),
        "base_win_pct": round(base_win, 1) if base_win is not None else None,
        "mean_r5": round(sum(r5s) / n, 2),
        "base_r5_mean": round(base_r5_mean, 2),
        "mean_r3": round(sum(r3s) / len(r3s), 2) if r3s else None,
        "mean_up5": round(sum(ups) / n, 2),
        "mean_dn5": round(sum(dns) / n, 2),
        "up3_pct": round(sum(1 for x in ups if x >= 3.0) / n * 100.0, 1),
        "dn3_pct": round(sum(1 for x in dns if x <= -3.0) / n * 100.0, 1),
        "base_up3_pct": round(base_up3, 1) if base_up3 is not None else None,
        "base_dn3_pct": round(base_dn3, 1) if base_dn3 is not None else None,
    }


def journal_snapshot(series, states, t):
    """生成某交易日可落盘的节奏信号快照（只含信号本身，不含事后涨跌；落盘后永不改写）。"""
    out = {}
    for sk in INDEX_ORDER:
        s = states[sk][t]
        r = series["per_idx"][sk][t]
        # 落盘的命中记分方向：防回调 -1（看跌）、右侧反弹/承接观察 +1（看涨）、其余 0（环境不记分）
        score_dir = -1 if s["state"] == "TOP_WARN" else (1 if s["state"] in ("BOT_CONFIRM", "BOT_WATCH") else 0)
        out[sk] = {
            "state": s["state"], "group": s["group"], "label": s["label"], "short": s["short"],
            "kind": s["kind"], "tag": s["tag"], "score_dir": score_dir,
            "close": round(r["close"], 4), "heat": s["heat"], "evid_n": s["evid"]["n"],
            "reason": "；".join(s["why"][:2])[:90],
        }
    return out
