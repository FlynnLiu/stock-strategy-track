#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""探索（离线）：制度过滤与月度滚动因果重选（walk-forward），严格无未来数据。"""
from __future__ import annotations
import math, sys
from pathlib import Path
import numpy as np
from scipy.stats import spearmanr

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import deriv_features as DF
from research import fwd_ret

dates, spot, feats, fmeta, raw = DF.build_series()
n = len(dates)
t_oos0 = next(i for i, d in enumerate(dates) if d >= "2026-07-21")

PILLARS = [
    ("基差期现", 0.20, [
        ("qann_pct60", +1, "pct"), ("qann_chg5", +1, "raw"), ("nann_pct60", +1, "pct"), ("basis_price_quad", +1, "z"), ("basis_near_pct_lvl", +1, "raw"),
    ]),
    ("席位动向", 0.20, [
        ("zx_net5_pct", +1, "raw"), ("zx_l5_pct", +1, "raw"), ("zx_s5_pct", +1, "raw"), ("zx_far5_pct", +1, "raw"),
        ("top6_net5_pct", +1, "raw"), ("top6_breadth5", +1, "pct"),
    ]),
    ("持仓结构", 0.15, [
        ("t20_netratio_pct60", -1, "pct"), ("t20_net5_oinorm", -1, "raw"), ("t5_concdiff_z", +1, "z"),
        ("oi_price_quad5", +1, "raw"), ("mkt_doi5_z", None, "z"),
    ]),
    ("期权PCR", 0.15, [
        ("pcr_oi_chg10", -1, "raw"), ("pcr_oi_chg5", -1, "raw"), ("pcr_oi_pct60", None, "pct"),
        ("pcr_vol_pct60", +1, "pct"), ("pcr_vol_ma5_pct60", +1, "pct"),
        ("etf_pcr_oi_pct60", None, "pct"), ("etf_pcr_vol_pct60", +1, "pct"),
    ]),
    ("隐波偏斜", 0.15, [
        ("iv_pct60", +1, "pct"), ("iv_chg5", -1, "raw"), ("rr_pct60", +1, "pct"), ("rr_ratio_pct60", +1, "pct"),
        ("ivr_pure_pct", +1, "pct"), ("ivr_pure90_pct", +1, "pct"),
        ("mkt_iv_pct60", +1, "pct"), ("mkt_iv_pure_pct60", +1, "pct"), ("etf_qvix_pct60", +1, "pct"),
    ]),
    ("被动资金", 0.15, [
        ("etf_flow5", +1, "raw"),
    ]),
]

SUBGROUP = {
    "qann_pct60": "基差水平分位", "nann_pct60": "基差水平分位", "basis_near_pct_lvl": "基差水平",
    "qann_chg5": "基差边际变化", "basis_price_quad": "基差价格共振",
    "zx_net5_pct": "中信净空变化", "zx_far5_pct": "中信远月变化", "zx_l5_pct": "中信多单变化", "zx_s5_pct": "中信空单变化",
    "top6_net5_pct": "六机构减空", "top6_breadth5": "六机构减空广度",
    "t20_netratio_pct60": "前20净空水位", "t20_net5_oinorm": "前20净空边际", "t5_concdiff_z": "前五集中度", "oi_price_quad5": "持仓价格四象限", "mkt_doi5_z": "总持仓增量",
    "pcr_oi_chg10": "持仓PCR变化", "pcr_oi_chg5": "持仓PCR变化", "pcr_oi_pct60": "持仓PCR水位", "etf_pcr_oi_pct60": "ETF持仓PCR水位",
    "pcr_vol_pct60": "成交PCR情绪", "pcr_vol_ma5_pct60": "成交PCR情绪", "etf_pcr_vol_pct60": "ETF成交PCR情绪",
    "iv_pct60": "隐波水位", "mkt_iv_pct60": "隐波水位", "etf_qvix_pct60": "隐波水位", "iv_chg5": "隐波边际",
    "rr_pct60": "偏斜分位", "rr_ratio_pct60": "偏斜分位", "ivr_pure_pct": "纯化偏斜", "ivr_pure90_pct": "纯化偏斜", "mkt_iv_pure_pct60": "纯化偏斜共享",
    "etf_flow5": "ETF净申购",
}


def feat_z_series(f, win=60, min_n=40):
    return [DF.z_hist(feats[f], t, win, min_n) for t in range(n)]


feat_z60 = {f: feat_z_series(f, 60, 40) for f in feats}


def norm_val(f, t, kind):
    v = feats[f][t]
    if v is None or not math.isfinite(v):
        return None
    if kind == "pct":
        return max(-1.0, min(1.0, 2 * v - 1.0))
    z = feat_z60[f][t]
    if z is None:
        return None
    return math.tanh(z / 1.5)


def scope_ok(sc, sk):
    m = {"hs300": ("IF", "MKT"), "sz50": ("IH", "MKT"), "zz500": ("IC", "MKT"), "zz1000": ("IM", "MKT"),
         "cyb": ("CYB", "MKT"), "kc": ("KCB", "MKT"), "sh": ("MKT",)}
    return sc in m[sk]


def ic_of(vals, s_arr, h, t_lo, t_hi):
    xs, ys = [], []
    for t in range(max(0, t_lo), min(n, t_hi)):
        v = vals[t]
        r = fwd_ret(s_arr, t, h)
        if v is None or r is None or not math.isfinite(v):
            continue
        xs.append(v); ys.append(r)
    if len(xs) < 20 or np.std(xs) < 1e-12:
        return None
    return float(spearmanr(xs, ys).statistic)


def select_spec(h, sk, win_start_t, end_t):
    """在 [win_start_t, end_t) 内用 IS 规则（先验 + 三折同号）选特征，不接触 end_t 之后任何数据。"""
    span = end_t - win_start_t
    w = max(20, span // 3)
    folds_r = [(win_start_t, win_start_t + w), (win_start_t + w, win_start_t + 2 * w), (win_start_t + 2 * w, end_t)]
    sel = {}
    for pname, pw, pcands in PILLARS:
        bucket = {}
        for pat, prior, kind in pcands:
            for f in feats:
                if f != pat and not (f.startswith(pat + "_") and f[len(pat):] in ("_IF", "_IH", "_IC", "_IM", "_CYB", "_KCB")):
                    continue
                if not scope_ok(fmeta[f]["scope"], sk):
                    continue
                ic_all = ic_of(feats[f], spot[sk], h, win_start_t, end_t)
                if ic_all is None:
                    continue
                folds = [ic_of(feats[f], spot[sk], h, a, b) for a, b in folds_r]
                if any(x is None for x in folds):
                    continue
                if prior is not None:
                    sign = prior
                    keep = (ic_all * sign >= 0.07 and sum(1 for x in folds if x * sign > 0) >= 2)
                else:
                    sign = 1 if np.median(folds) > 0 else -1
                    keep = (ic_all * sign >= 0.10 and all(x * sign > 0 for x in folds))
                if keep:
                    sg = SUBGROUP.get(pat, pat)
                    bucket.setdefault(sg, []).append({"f": f, "sign": sign, "kind": kind, "ic": round(ic_all, 4), "pat": pat, "folds": [round(x, 3) for x in folds]})
        groups = {}
        for sg, lst in bucket.items():
            lst.sort(key=lambda x: -abs(x["ic"] * x["sign"]))
            groups[sg] = lst[:2]
        if groups:
            sel[pname] = {"weight": pw, "groups": groups}
    return sel


def score_series(sel):
    comp = [None] * n
    pillar_series = {}
    for pname, pd in sel.items():
        arr = [None] * n
        for t in range(n):
            gvals = []
            for sg, lst in pd["groups"].items():
                vs = []
                for x in lst:
                    nv = norm_val(x["f"], t, x["kind"])
                    if nv is not None:
                        vs.append(x["sign"] * nv)
                if vs:
                    gvals.append(sum(vs) / len(vs))
            arr[t] = sum(gvals) / len(gvals) if gvals else None
        pillar_series[pname] = arr
    for t in range(n):
        num, wsum = 0.0, 0.0
        for pname, pd in sel.items():
            v = pillar_series[pname][t]
            if v is not None:
                num += pd["weight"] * v; wsum += pd["weight"]
        comp[t] = (num / wsum) if wsum >= 0.30 else None
    return comp, pillar_series


def ma_series(vals, w):
    return [DF.mean_hist(vals, t, w) for t in range(n)]


def eval_strategy(comp, sk, lo_d, hi_d, h, mode="no_trend", ma_w=20, thr=0.15):
    """把综合分转为现货方向判断（看多/中性/看跌）：
      raw: comp>=thr 多, <=-thr 空, 其他平
      trend_filter: 多需 价>=MA(ma_w)（顺势才信多），空直接信空（空头防守不设趋势门）；中间维持上一仓（滞后1日执行）
      trend_strict: 多需 价>=MA 且 MA斜率>=0，空需 价<=MA，纯顺势
    """
    sk_arr = spot[sk]
    ma = ma_series(sk_arr, ma_w)
    pos_sig = [0] * n
    cur = 0
    for t in range(n):
        v = comp[t]
        m = ma[t]
        above = (v is not None and False)
        is_up = (m is not None and sk_arr[t] >= m)
        m_up = (t >= 5 and m is not None and ma[t - 5] is not None and m >= ma[t - 5])
        if mode == "raw":
            if v is not None and v >= thr: cur = 1
            elif v is not None and v <= -thr: cur = -1
            else: cur = 0
        elif mode == "trend_filter":
            if v is not None and v >= thr and is_up: cur = 1
            elif v is not None and v <= -thr: cur = -1
            else: cur = 0
        elif mode == "hysteresis":
            # 带滞回的持有：进入需 |score|>=thr 且方向过滤；退出需 score 反号超 0.05
            if cur == 1:
                if (v is not None and v <= 0.0) or (m is not None and sk_arr[t] < m): cur = -1 if (v is not None and v <= -thr) else 0
            elif cur == -1:
                if v is not None and v >= 0.0: cur = 1 if (v >= thr and is_up) else 0
            else:
                if v is not None and v >= thr and is_up: cur = 1
                elif v is not None and v <= -thr: cur = -1
        pos_sig[t] = cur

    # T+1 收盘执行：日 u 收益用 pos_sig[u-2]
    rets, bhs, ps = [], [], []
    for u in range(2, n):
        if not (lo_d <= dates[u] <= hi_d):
            continue
        r = (sk_arr[u] / sk_arr[u - 1] - 1) * 100
        p = pos_sig[u - 2]
        rets.append(p * r); bhs.append(r); ps.append(p)
    rets = np.array(rets); bhs = np.array(bhs); ps = np.array(ps)
    eq = np.cumprod(1 + rets / 100); bheq = np.cumprod(1 + bhs / 100)
    sh = float(np.mean(rets) / np.std(rets, ddof=1) * math.sqrt(244)) if np.std(rets) > 1e-9 else 0
    mdd = float(np.min(eq / np.maximum.accumulate(eq) - 1) * 100)
    # 分桶前瞻收益（持有 h 日，T+1收盘→T+1+h收盘）
    pairs = [(pos_sig[t], fwd_ret(sk_arr, t, h)) for t in range(n) if lo_d <= dates[t] <= hi_d and fwd_ret(sk_arr, t, h) is not None]
    L = [y for p, y in pairs if p == 1]; S = [y for p, y in pairs if p == -1]; Z = [y for p, y in pairs if p == 0]
    # 用「原始 comp 信号方向（非保持）」算未来收益桶纯度更客观：直接用 t 时刻规则判断的方向
    dL, dS = [], []
    for t in range(n):
        if not (lo_d <= dates[t] <= hi_d): continue
        r = fwd_ret(sk_arr, t, h)
        if r is None: continue
        # 信号生效方向由 pos_sig 在 t 的决策方向即可
        if pos_sig[t] == 1: dL.append(r)
        elif pos_sig[t] == -1: dS.append(r)
    return {
        "strat_tot": round(float((eq[-1] - 1) * 100), 1), "bh_tot": round(float((bheq[-1] - 1) * 100), 1),
        "sharpe": round(sh, 2), "mdd": round(mdd, 1), "expo": round(float(np.mean(ps != 0)), 2),
        "L_n": len(dL), "L_avg": round(float(np.mean(dL)), 2) if dL else None, "L_win": round(100 * float(np.mean(np.array(dL) > 0)), 1) if dL else None,
        "S_n": len(dS), "S_avg": round(float(np.mean(dS)), 2) if dS else None, "S_dn": round(100 * float(np.mean(np.array(dS) < 0)), 1) if dS else None,
    }


if __name__ == "__main__":
    # 固定 IS 选择（截至 7/21 前，持有期不跨 7/21）
    h = 5
    t_is_end = max(t for t in range(n) if t + 1 + h < t_oos0 and dates[t] >= "2025-11-20") + 1
    is_start_t = next(i for i, d in enumerate(dates) if d >= "2025-11-20")
    for sk in ["sh", "hs300", "sz50", "zz500", "zz1000"]:
        sel = select_spec(h, sk, is_start_t, t_is_end)
        comp, _ = score_series(sel)
        print(f"\n=== 固定IS合成 {sk} ===")
        for mode in ("raw", "trend_filter"):
            for mw in ((20, 40, 60) if mode == "trend_filter" else (20,)):
                a = eval_strategy(comp, sk, "2025-11-20", dates[t_is_end - 1], h, mode, mw, 0.15)
                b = eval_strategy(comp, sk, "2026-07-21", "2026-12-31", h, mode, mw, 0.15)
                print(f"  {mode:13s} mw{mw}: IS 策略{a['strat_tot']:+.1f}% vs BH{a['bh_tot']:+.1f}% Sh{a['sharpe']:+.2f} L{a['L_avg']}%/{a['L_win']}% S{a['S_avg']}%(跌{a['S_dn']}%)")
                print(f"                   OOS 策略{b['strat_tot']:+.1f}% vs BH{b['bh_tot']:+.1f}% Sh{b['sharpe']:+.2f} mdd{b['mdd']}% | L {b['L_avg']}% 胜率{b['L_win']}% (n{b['L_n']}) | S {b['S_avg']}% 跌率{b['S_dn']}% (n{b['S_n']})")

    # 月度滚动因果重选（每 21 个交易日用过去 130 个交易日数据重选，预测未来一个月；100% 因果）
    print("\n=== 月度滚动因果重选（walk-forward，过去130日选，未来21日盲跑，h=5）===")
    for sk in ["sh", "hs300", "sz50", "zz500", "zz1000"]:
        comp_wf = [None] * n
        t = max(130, is_start_t)
        # 从 2026-02-02 开始每月初重选（要求严格不含当月未来数据）
        anchor = next(i for i, d in enumerate(dates) if d >= "2026-02-02")
        t = anchor
        while t < n:
            t_end_next = min(n, t + 21)
            end_tr = max(t - h - 2, 0)  # 训练样本最后一条的持有期在 t 之前结束
            win_start = max(0, end_tr - 130)
            sel = select_spec(h, sk, win_start, end_tr)
            comp, _ = score_series(sel)
            for u in range(t, t_end_next):
                comp_wf[u] = comp[u]
            t = t_end_next
        # 把 comp_wf 视作完整分数序列（未开始段补 0）用于 eval_strategy
        comp_full = [c if c is not None else 0.0 for c in comp_wf]
        for mode, mw in (("raw", 20), ("trend_filter", 20), ("trend_filter", 60)):
            a = eval_strategy(comp_full, sk, "2026-02-02", "2026-07-20", h, mode, mw, 0.15)
            b = eval_strategy(comp_full, sk, "2026-07-21", "2026-12-31", h, mode, mw, 0.15)
            print(f"{sk:6s} WF {mode:13s} mw{mw}: 2-7月策略{a['strat_tot']:+.1f}% vs BH{a['bh_tot']:+.1f}% Sh{a['sharpe']:+.2f} | 7/21后策略{b['strat_tot']:+.1f}% vs BH{b['bh_tot']:+.1f}% Sh{b['sharpe']:+.2f} mdd{b['mdd']}% | L {b['L_avg']}%/{b['L_win']}%(n{b['L_n']}) S {b['S_avg']}%/跌{b['S_dn']}%(n{b['S_n']})")
