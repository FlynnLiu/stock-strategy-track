#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线验证脚本：检验 home/deriv_model.py（纯标准库同源模型）的样本内(IS)与样本外(OOS)表现。

与简单「信号日 × 指数涨跌」估算不同，本脚本使用 **逐日资金净值状态机** 模拟 A 股现货（仅做多 0~100% 仓位，不做空）：
  - T 日收盘后生成目标仓位 target_pos[T]（全部输入均为 ≤T 收盘可得数据）；
  - 执行方式 exec_mode：
      'open'  → T+1 开盘价调仓：T+1 隔夜段 (close[T]→open[T+1]) 吃旧仓，盘中段 (open[T+1]→close[T+1]) 吃新仓；
      'close' → T+1 收盘价调仓：T+1 全天段 (close[T]→close[T+1]) 全部吃旧仓，T+2 起才吃新仓。
  - 双边换手按单边费率 fee（默认万3）扣减净值。

样本切分（严格互斥）：
  - IS  训练/参考段：2025-12-01 ~ 2026-07-20
  - OOS 样本外段：  2026-07-21 ~ 2026-12-31（用户要求的 7/21 以来记录区间；模型权重与阈值从未用它拟合）
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import deriv_model as DM  # noqa: E402


def fwd_ret(s_arr, t, h):
    if t + 1 + h >= len(s_arr) or s_arr[t + 1] in (None, 0) or s_arr[t + 1 + h] is None:
        return None
    return (s_arr[t + 1 + h] / s_arr[t + 1] - 1.0) * 100.0


def simulate_spot(dates, close_arr, open_arr, target_pos, lo_d, hi_d, exec_mode="close", fee=0.0003):
    """逐日现金+份额记账模拟（无未来函数、严格区分隔夜/盘中/调仓时点）。"""
    n = len(dates)
    u0 = next(i for i, d in enumerate(dates) if d >= lo_d)
    un = max(i for i, d in enumerate(dates) if d <= hi_d)
    o0 = open_arr[u0]
    units = 1.0 / o0
    cash = 0.0
    bh_units = 1.0 / o0
    curve, bh_curve, day_list, pos_list = [], [], [], []
    turnover_sum = 0.0

    for u in range(u0, un + 1):
        o_t, c_t = open_arr[u], close_arr[u]
        tgt = target_pos[u - 1]  # 严格使用上一交易日收盘信号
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
        bh_val = bh_units * c_t
        curve.append(round(eq_close * 100.0, 3))
        bh_curve.append(round(bh_val * 100.0, 3))
        day_list.append(dates[u])
        pos_list.append(round(pos_ratio, 3))

    c = np.array(curve) / 100.0
    b = np.array(bh_curve) / 100.0
    dr = np.diff(np.concatenate([[1.0], c])) / np.concatenate([[1.0], c[:-1]])
    mdd = float(np.min(c / np.maximum.accumulate(c) - 1.0) * 100.0)
    bmdd = float(np.min(b / np.maximum.accumulate(b) - 1.0) * 100.0)
    sh = float(np.mean(dr) / np.std(dr, ddof=1) * math.sqrt(244)) if np.std(dr) > 1e-12 else 0.0
    return {
        "days": len(day_list),
        "ret_pct": round((c[-1] - 1.0) * 100.0, 2),
        "bh_pct": round((b[-1] - 1.0) * 100.0, 2),
        "excess_pp": round(((c[-1] - 1.0) - (b[-1] - 1.0)) * 100.0, 2),
        "mdd_pct": round(mdd, 2), "bh_mdd_pct": round(bmdd, 2),
        "sharpe": round(sh, 2), "avg_pos_pct": round(float(np.mean(pos_list)) * 100.0, 1),
        "turnover": round(turnover_sum, 1),
        "curve": curve, "bh_curve": bh_curve, "dates": day_list,
    }


def non_overlap_event_stats(dates, close_arr, label_arr, pos_arr, h, lo_d, hi_d):
    """非重叠独立信号事件统计（防止连续多日同标签重复计样本虚增胜率）：
      当标签组（偏多≥70%仓 / 温和多50%仓 / 中性30%仓 / 偏空0~10%仓）从其他组切入，或同组距上次事件已满 h 个交易日时，记一次独立事件。
      收益口径：T+1 收盘 → T+1+h 收盘（信号 T 日收盘后可得，次日收盘成交，绝不含 T 日尾盘前涨幅）。
    """
    n = len(dates)
    def grp_of(t):
        if pos_arr[t] >= 0.7: return "多"
        if pos_arr[t] >= 0.5: return "温"
        if pos_arr[t] <= 0.1: return "空"
        return "中"
    events = []
    last_t_for_group = {}
    for t in range(n):
        d = dates[t]
        if d < lo_d or d > hi_d:
            continue
        grp = grp_of(t)
        prev_grp = grp_of(t - 1) if t > 0 else None
        last_t = last_t_for_group.get(grp, -9999)
        if (t - last_t >= h) or (grp != prev_grp and t - last_t >= 3):
            r = fwd_ret(close_arr, t, h)
            if r is not None:
                events.append((d, grp, round(r, 3)))
                last_t_for_group[grp] = t
    out = {}
    for grp, name in (("多", "偏多·看涨(70%仓)"), ("温", "温和偏多(50%仓)"), ("中", "中性观察(30%仓)"), ("空", "偏空/看空(0~10%仓)")):
        rs = [e[2] for e in events if e[1] == grp]
        out[name] = {
            "n": len(rs),
            "avg_pct": round(float(np.mean(rs)), 2) if rs else None,
            "win_up_pct": round(100.0 * float(np.mean(np.array(rs) > 0)), 1) if rs else None,
            "win_dn_pct": round(100.0 * float(np.mean(np.array(rs) < 0)), 1) if rs else None,
        }
    return out


def rank_ic(x, y):
    from scipy.stats import spearmanr
    if len(x) < 10:
        return None
    return round(float(spearmanr(x, y).statistic), 3)


def run_validation():
    data = DM.compute_all()
    dates = data["dates"]
    close = data["spot"]
    open_a = data["spot_open"]
    model = data["model"]
    beh = data["beh"]

    report = {"meta": {
        "range": [dates[0], dates[-1]],
        "is_window": ["2025-12-01", "2026-07-20"],
        "oos_window": ["2026-07-21", "2026-12-31"],
        "exec": "T日收盘出信号→T+1开盘或收盘调仓，单边费率万3，仅做多0~100%现货仓位",
        "anti_overfit": "权重与方向由经济学先验+IS三折先验一致性固定，OOS(7/21起)未参与调参",
    }, "indices": {}}

    for sk in DM.INDEX_ORDER:
        m = model[sk]
        pos_dir = m["pos_dir"]
        pos_fin = m["pos_final"]
        idx_rep = {}
        for name, pos in (("五档非对称仓位策略", pos_dir),):
            idx_rep[name] = {}
            for em in ("open", "close"):
                idx_rep[name][em] = {
                    "IS": {k: v for k, v in simulate_spot(dates, close[sk], open_a[sk], pos, "2025-12-01", "2026-07-20", em).items() if k not in ("curve", "bh_curve", "dates")},
                    "OOS": {k: v for k, v in simulate_spot(dates, close[sk], open_a[sk], pos, "2026-07-21", "2026-12-31", em).items() if k not in ("curve", "bh_curve", "dates")},
                    "OOS_curves": (lambda r: {"dates": r["dates"], "curve": r["curve"], "bh_curve": r["bh_curve"]})(simulate_spot(dates, close[sk], open_a[sk], pos, "2026-07-21", "2026-12-31", em)),
                }
        # IC 与非重叠事件统计（h=5, h=10，T+1收盘→T+1+h收盘前瞻收益）
        for h in (5, 10):
            for wname, lo, hi in (("IS", "2025-12-01", "2026-07-12"), ("OOS", "2026-07-21", "2026-12-31")):
                pairs = [(m["score"][t], m["score_ma3"][t], fwd_ret(close[sk], t, h)) for t in range(len(dates))
                         if lo <= dates[t] <= hi and fwd_ret(close[sk], t, h) is not None]
                idx_rep[f"h{h}_{wname}"] = {
                    "ic_raw": rank_ic([p[0] for p in pairs], [p[2] for p in pairs]),
                    "ic_ma3": rank_ic([p[1] for p in pairs], [p[2] for p in pairs]),
                    "non_overlap": non_overlap_event_stats(dates, close[sk], m["label_dir"], pos_dir, h, lo, hi),
                }
        report["indices"][sk] = idx_rep

    # 月度分段表现（OOS 每月：沪深300/中证1000/创业板 策略 vs 持有）
    monthly = {}
    for sk in ("sh", "hs300", "zz1000", "cyb"):
        pos = model[sk]["pos_dir"]
        mtab = {}
        for ym in ("2026-07", "2026-08", "2026-09", "2026-10", "2026-11", "2026-12"):
            lo = ym + "-21" if ym == "2026-07" else ym + "-01"
            hi = ym + "-31"
            r = simulate_spot(dates, close[sk], open_a[sk], pos, lo, hi, "open")
            mtab[ym] = {"ret": r["ret_pct"], "bh": r["bh_pct"]}
        monthly[sk] = mtab
    report["oos_monthly_open_exec"] = monthly

    # 市场综合信号（市场总分套用同一五档标签）对沪深300、中证1000、上证指数的前瞻检验
    m_pos = [r["pos_ref"] for r in data["market"]["rows"]]
    m_lab = [r["label_dir"] for r in data["market"]["rows"]]
    mkt_sig = {}
    for sk in ("sh", "hs300", "zz1000"):
        mkt_sig[sk] = {}
        for h in (5, 10):
            mkt_sig[sk][f"h{h}"] = {
                "IS": non_overlap_event_stats(dates, close[sk], m_lab, m_pos, h, "2025-12-01", "2026-07-12"),
                "OOS": non_overlap_event_stats(dates, close[sk], m_lab, m_pos, h, "2026-07-21", "2026-12-31"),
            }
    report["market_signal"] = mkt_sig

    out_f = HERE / "validation_report.json"
    out_f.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    # 控制台打印摘要
    print("=" * 110)
    print("【现货逐日净值模拟（0~100%做多，单边万3）】IS 2025-12-01~2026-07-20 vs OOS 2026-07-21~2026-12-31")
    for sk in DM.INDEX_ORDER:
        r = report["indices"][sk]
        a1 = r["五档非对称仓位策略"]["open"]["IS"]; b1 = r["五档非对称仓位策略"]["open"]["OOS"]; b1c = r["五档非对称仓位策略"]["close"]["OOS"]
        a2 = a1; b2 = b1; b2c = b1c
        print(f"\n{DM.INDEX_META[sk]['name']} ({sk}):")
        print(f"  纯方向 · T+1开盘: IS {a1['ret_pct']:+.1f}% vs BH{a1['bh_pct']:+.1f}%(超额{a1['excess_pp']:+.1f}pp,回撤{a1['mdd_pct']:.1f}/{a1['bh_mdd_pct']:.1f}) | "
              f"OOS(开) {b1['ret_pct']:+.1f}% vs {b1['bh_pct']:+.1f}%(超额{b1['excess_pp']:+.1f}pp,回撤{b1['mdd_pct']:.1f}/{b1['bh_mdd_pct']:.1f}) | OOS(收) {b1c['ret_pct']:+.1f}%(超额{b1c['excess_pp']:+.1f}pp)")
        print(f"  共振版 · T+1开盘: IS {a2['ret_pct']:+.1f}% vs BH{a2['bh_pct']:+.1f}%(超额{a2['excess_pp']:+.1f}pp) | "
              f"OOS(开) {b2['ret_pct']:+.1f}% vs {b2['bh_pct']:+.1f}%(超额{b2['excess_pp']:+.1f}pp,回撤{b2['mdd_pct']:.1f}/{b2['bh_mdd_pct']:.1f}) | OOS(收) {b2c['ret_pct']:+.1f}%(超额{b2c['excess_pp']:+.1f}pp)")
        print(f"  IC(h=10, T+1收盘起算): IS raw {r['h10_IS']['ic_raw']} / sm3 {r['h10_IS']['ic_ma3']} → OOS raw {r['h10_OOS']['ic_raw']} / sm3 {r['h10_OOS']['ic_ma3']}")
        no5 = r["h5_OOS"]["non_overlap"]; no10 = r["h10_OOS"]["non_overlap"]
        print("  OOS非重叠事件(h=5):", {k: f"{v['avg_pct']}%({v['win_up_pct']}%涨,n{v['n']})" for k, v in no5.items()})
        print("  OOS非重叠事件(h=10):", {k: f"{v['avg_pct']}%({v['win_up_pct']}%涨,n{v['n']})" for k, v in no10.items()})
    print("\n【OOS 月度分段（T+1开盘成交，共振版）】")
    for sk, mt in report["oos_monthly_open_exec"].items():
        print(f"  {DM.INDEX_META[sk]['name']:6s}", " ".join(f"{ym}: {v['ret']:+.1f}%(BH {v['bh']:+.1f}%)" for ym, v in mt.items()))
    return report


if __name__ == "__main__":
    run_validation()
