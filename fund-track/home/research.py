#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""资金追踪首页 · 衍生品择时与品种选择因子实证研究（离线可复现；不修改生产页面）。

防过拟合纪律：
  1. 特征全部在 T 日收盘后可得（ETF 份额与 QVIX 显式滞后 1 个交易日），收益一律 T+1 收盘 → T+1+h 收盘。
  2. 样本切分：IS（训练/发现集）= 2025-11-20 ~ 2026-07-20；OOS（样本外验证）= 2026-07-21 ~ 2026-12-31
     （用户指定重点检验区间恰好作为严格样本外）。另报告 IS 前后半段与 OOS 前后半段的方向一致性。
  3. 所有统计必须考虑收益重叠：t 值用间隔 h 个交易日的非重叠子样本多空收益序列计算（t = mean/(sd/√N)），
     同时给出全样本日度（有重叠，仅辅助参考）的原始分布。
  4. 先验方向来自公开金工研究（基差顺向、偏斜/IV极端反向、成交PCR反向、持仓PCR趋势延续、席位分化）；
     入选组合因子要求 IS 与 OOS 方向一致、邻域参数同号、无孤立阈值尖峰；不用未来收益拟合连续权重（只用简单等权/小权重合成）。

用法：
  /path/to/python home/research.py          # 输出因子检验结果到 home/research_report.json 并打印摘要
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import numpy as np
from scipy.stats import spearmanr

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import deriv_features as DF  # noqa: E402

IS_START = "2025-11-20"
IS_END = "2026-07-20"
OOS_START = "2026-07-21"


def fwd_ret(s_arr, t, h):
    """T+1 收盘 → T+1+h 收盘 的收益（%）。"""
    if t + 1 + h >= len(s_arr):
        return None
    a, b = s_arr[t + 1], s_arr[t + 1 + h]
    if not a or a <= 0 or b is None:
        return None
    return (b / a - 1.0) * 100.0


def t_stat(x):
    x = np.asarray(x, dtype=float)
    T = len(x)
    if T < 4:
        return 0.0
    sd = float(np.std(x, ddof=1))
    if sd < 1e-12:
        return 0.0
    return float(np.mean(x) / (sd / math.sqrt(T)))


def eval_window(pairs, h):
    """pairs: list of (t_index, x, y) 按 t 升序。"""
    if len(pairs) < 20:
        return None
    xs = np.array([p[1] for p in pairs], dtype=float)
    ys = np.array([p[2] for p in pairs], dtype=float)
    ic = float(spearmanr(xs, ys).statistic) if np.std(xs) > 1e-12 else 0.0
    q_hi, q_lo = np.quantile(xs, 0.8), np.quantile(xs, 0.2)
    hi, lo = ys[xs >= q_hi], ys[xs <= q_lo]
    spread = float(np.mean(hi) - np.mean(lo)) if len(hi) and len(lo) else 0.0
    # 非重叠分组（按连续日历块分块，每 h 天一块，计算每块内 top20%-bottom20% 均值差）
    blocks = {}
    tmap = [p[0] for p in pairs]
    t0 = min(tmap)
    for tt, x, y in pairs:
        b = (tt - t0) // h
        blocks.setdefault(b, []).append((x, y))
    ls_blocks = []
    for b in sorted(blocks):
        sub = blocks[b]
        if len(sub) < 3:
            continue
        s_x = np.array([u[0] for u in sub])
        s_y = np.array([u[1] for u in sub])
        hh, ll = s_y[s_x >= np.quantile(s_x, 0.6)], s_y[s_x <= np.quantile(s_x, 0.4)]
        if len(hh) and len(ll):
            ls_blocks.append(float(np.mean(hh) - np.mean(ll)))
    ls_t = t_stat(ls_blocks) if len(ls_blocks) >= 5 else 0.0
    # 高分位看多命中率 / 低分位看多命中率
    hi_up = float(np.mean(hi > 0)) if len(hi) else None
    lo_up = float(np.mean(lo > 0)) if len(lo) else None
    return {
        "n": len(pairs), "ic": round(ic, 4), "spread": round(spread, 3),
        "ls_t_nonoverlap": round(ls_t, 2), "n_blocks": len(ls_blocks),
        "hi_up": round(hi_up, 3) if hi_up is not None else None,
        "lo_up": round(lo_up, 3) if lo_up is not None else None,
        "base_up": round(float(np.mean(ys > 0)), 3),
        "hi_ret": round(float(np.mean(hi)), 3) if len(hi) else None,
        "lo_ret": round(float(np.mean(lo)), 3) if len(lo) else None,
    }


def collect_pairs(fvals, s_arr, dates, h, lo_d, hi_d):
    n = len(dates)
    out = []
    for t in range(n):
        d = dates[t]
        if d < lo_d or d > hi_d:
            continue
        v = fvals[t]
        if v is None or not math.isfinite(v):
            continue
        r = fwd_ret(s_arr, t, h)
        if r is None:
            continue
        out.append((t, float(v), float(r)))
    return out


def main():
    dates, spot, feats, fmeta, raw = DF.build_series()
    # IS 截止日：OOS 从 7/21 开始；注意 IS 末端信号若持有期跨入 7/21 之后属于 IS 前瞻收益落入 OOS 区间，
    # 为避免边界重叠污染 OOS，严格把 IS 信号截在 2026-07-20 前 h+1 个交易日之外（用日期截断：IS 信号 ≤ 2026-07-13 使 h=5 收益结束 ≤ 7/21 前）。
    # 精确做法：按 t 下标截断 IS 使 t+1+h <= 第一个 >= OOS_START 的下标。
    t_oos0 = next(i for i, d in enumerate(dates) if d >= OOS_START)

    def is_pairs(fvals, s_arr, h):
        return [(t, float(fvals[t]), float(fwd_ret(s_arr, t, h)))
                for t in range(0, t_oos0)
                if dates[t] >= IS_START and fvals[t] is not None and math.isfinite(fvals[t]) and t + 1 + h < t_oos0 and fwd_ret(s_arr, t, h) is not None]

    def oos_pairs(fvals, s_arr, h):
        return [(t, float(fvals[t]), float(fwd_ret(s_arr, t, h)))
                for t in range(t_oos0, len(dates))
                if fvals[t] is not None and math.isfinite(fvals[t]) and fwd_ret(s_arr, t, h) is not None]

    skey_map = {"MKT": ["sh", "hs300", "zz500", "zz1000"], "IF": ["hs300"], "IH": ["sz50"],
                "IC": ["zz500"], "IM": ["zz1000"], "CYB": ["cyb"], "KCB": ["kc"]}

    results = []
    for fname, meta in fmeta.items():
        scope = meta["scope"]
        for sk in skey_map.get(scope, ["hs300"]):
            for h in (3, 5, 10):
                p_is = is_pairs(feats[fname], spot[sk], h)
                p_oos = oos_pairs(feats[fname], spot[sk], h)
                r_is = eval_window(p_is, h)
                r_oos = eval_window(p_oos, h)
                if not r_is or not r_oos:
                    continue
                # 分段一致性（IS 分前后两半，OOS 分前后两半）
                mid_is = (p_is[0][0] + p_is[-1][0]) // 2
                mid_oos = (p_oos[0][0] + p_oos[-1][0]) // 2
                is_h1 = eval_window([p for p in p_is if p[0] <= mid_is], h)
                is_h2 = eval_window([p for p in p_is if p[0] > mid_is], h)
                oos_h1 = eval_window([p for p in p_oos if p[0] <= mid_oos], h)
                oos_h2 = eval_window([p for p in p_oos if p[0] > mid_oos], h)
                results.append({
                    "f": fname, "scope": scope, "sk": sk, "h": h, "fam": meta["family"], "desc": meta["desc"],
                    "is": r_is, "oos": r_oos,
                    "sub_ic": [is_h1["ic"] if is_h1 else None, is_h2["ic"] if is_h2 else None,
                               oos_h1["ic"] if oos_h1 else None, oos_h2["ic"] if oos_h2 else None],
                    "same_sign": r_is["ic"] * r_oos["ic"] > 0,
                })

    # 品种横截面测试（对四品种 IF/IH/IC/IM 的特征按相同后缀分组测试跨品种排名预测）
    cs_results = []
    vnames = ["IF", "IH", "IC", "IM"]
    s_map = {"IF": "hs300", "IH": "sz50", "IC": "zz500", "IM": "zz1000"}
    # 取命名形如 xxx_IF / xxx_IH / xxx_IC / xxx_IM 且四者齐全的特征前缀
    prefixes = set()
    for f in feats:
        if f.endswith("_IF"):
            p = f[:-3]
            if all(f"{p}_{v}" in feats for v in vnames):
                prefixes.add(p)
    for p in sorted(prefixes):
        for h in (3, 5, 10):
            def cs_window(lo_d, hi_d, max_t):
                rows_t = []
                for t in range(max_t):
                    if dates[t] < lo_d or dates[t] > hi_d:
                        continue
                    xs, rs = [], []
                    ok = True
                    for v in vnames:
                        xv = feats[f"{p}_{v}"][t]
                        rv = fwd_ret(spot[s_map[v]], t, h)
                        if xv is None or rv is None or not math.isfinite(xv):
                            ok = False
                            break
                        xs.append(xv); rs.append(rv)
                    if ok and max(xs) - min(xs) > 1e-12:
                        rows_t.append((t, xs, rs))
                if len(rows_t) < 15:
                    return None
                # rank IC 均值：每个截面 4 个值的 spearman 均值
                ics = []
                spreads = []
                for t, xs, rs in rows_t:
                    # spearman 4点手算（平均秩）
                    def rank(a):
                        order = sorted(range(len(a)), key=lambda i: a[i])
                        r = [0.0] * len(a)
                        i = 0
                        while i < len(order):
                            j = i
                            while j + 1 < len(order) and a[order[j + 1]] == a[order[i]]:
                                j += 1
                            for k in range(i, j + 1):
                                r[order[k]] = (i + j) / 2.0 + 1
                            i = j + 1
                        return r
                    rx, rr = rank(xs), rank(rs)
                    mx, mr = sum(rx) / 4, sum(rr) / 4
                    num = sum((rx[i] - mx) * (rr[i] - mr) for i in range(4))
                    den = math.sqrt(sum((rx[i] - mx) ** 2 for i in range(4)) * sum((rr[i] - mr) ** 2 for i in range(4)))
                    ics.append(num / den if den else 0.0)
                    spreads.append(rs[xs.index(max(xs))] - rs[xs.index(min(xs))])
                # 非重叠块 t 值（按 stride h 抽样截面）
                sp_sub = [spreads[i] for i in range(0, len(spreads), h)]
                return {"n": len(rows_t), "mean_rank_ic": round(sum(ics) / len(ics), 4),
                        "top1_minus_bot1_bp": round(sum(spreads) / len(spreads) * 100, 1),
                        "spread_t_nonoverlap": round(t_stat(sp_sub), 2) if len(sp_sub) >= 5 else 0.0,
                        "win_rate": round(sum(1 for s in spreads if s > 0) / len(spreads), 3)}
            a = cs_window(IS_START, IS_END, t_oos0)
            b = cs_window(OOS_START, "2099-12-31", len(dates))
            if a and b:
                cs_results.append({"p": p, "h": h, "is": a, "oos": b})

    out = {"meta": {"is": f"{IS_START}~{IS_END}（信号且持有期不跨 OOS）", "oos": f"{OOS_START}~{dates[-1]}（未满 h 日持仓不计）",
                    "ret_rule": "T+1 收盘 → T+1+h 收盘（%）"}, "factors": results, "cross_section": cs_results}
    (HERE / "research_report.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"因子×标的×周期 测试组数：{len(results)}；横截面测试组数：{len(cs_results)}")


if __name__ == "__main__":
    main()
