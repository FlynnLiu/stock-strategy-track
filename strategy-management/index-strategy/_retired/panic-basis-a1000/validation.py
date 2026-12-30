# -*- coding: utf-8 -*-
"""
index-strategy/panic-basis-a1000/validation.py
================================================
对本策略做一次完整的「过拟合 / 回测美化」体检。

九项检验，逐条给出可判定的数字结论：

    1. 前视泄漏      扩窗重算 vs 全样本（必须完全一致）
    2. 参数敏感曲面  最优解应在平台而非尖峰
    3. 滚动样本外    训练段选参 → 测试段承受
    4. 随机错位对照  同样仓位、随机时点
    5. 随机信号对照  随机进出（同持仓分布）
    6. 收益集中度    去掉最好 N 天后还剩什么
    7. Deflated Sharpe  扣掉试错次数后的显著性
    8. 成本 / 延迟敏感性
    9. 自助法置信区间

用法
----
    python index-strategy/panic-basis-a1000/validation.py
    python index-strategy/panic-basis-a1000/validation.py --fast      # 减少蒙特卡洛次数
    python index-strategy/panic-basis-a1000/validation.py --only leak,shift
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import strategy as st  # noqa: E402
from core import run  # noqa: E402
from core.validation import (  # noqa: E402
    bootstrap_ci, concentration_benchmark, cost_sensitivity, deflated_sharpe,
    dsr_breakeven, lag_sensitivity, leakage_check, leakage_summary, param_surface,
    random_shift_test, random_signal_test, return_concentration, rolling_oos,
    surface_matrix,
)

PD = [("display.width", 220), ("display.max_columns", 30)]

#: 诚实统计的「试错次数」——本项目一共评估过的配置数
#: 第一轮手调约 30 组 + 第二轮 120 组网格 + 本轮验证中的若干组
N_TRIALS = 150

#: 参数扫描范围（围绕当前取值 90 / 0.7 / 0.3）
SURFACE_GRID = {
    "factor:ivr_pct:params:window": [40, 60, 75, 90, 105, 120, 150],
    "rule:buy:threshold": [0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85],
}
THRESH_GRID = {
    "rule:buy:threshold": [0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85],
    "rule:sell:threshold": [0.10, 0.15, 0.20, 0.25, 0.30, 0.35, 0.40],
}
OOS_GRID = {
    "factor:ivr_pct:params:window": [40, 60, 90, 120],
    "execution.price": ["close", "open"],
}


def hr(title: str) -> None:
    print("\n" + "=" * 78)
    print(f"  {title}")
    print("=" * 78)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fast", action="store_true")
    ap.add_argument("--only", default=None, help="逗号分隔：leak,surface,oos,shift,signal,conc,dsr,cost,ci")
    ap.add_argument("--json", default=None)
    args = ap.parse_args()

    only = set(args.only.split(",")) if args.only else None
    N_SHIFT = 300 if args.fast else 2000
    N_SIGNAL = 100 if args.fast else 500
    N_BOOT = 300 if args.fast else 2000

    def want(k):
        return only is None or k in only

    spec = st.load_spec()
    panel = st.load_panel(spec)
    res = run(panel, spec)
    summary = {"策略": spec.name, "版本": spec.version,
               "回测区间": f"{res.bt['date'].iloc[0]} ~ {res.bt['date'].iloc[-1]}",
               "交易日数": len(res.bt)}

    pd.set_option("display.width", 220)
    pd.set_option("display.max_columns", 30)
    print(f"标的：{spec.universe.get('name')}（{spec.universe.get('index_code')}）")
    print(f"区间：{res.bt['date'].iloc[0]} ~ {res.bt['date'].iloc[-1]}　共 {len(res.bt)} 个交易日")
    m = res.metrics
    print(f"年化 {m['年化收益']:.2%}　累计 {m['累计收益']:.2%}　回撤 {m['最大回撤']:.2%}　"
          f"夏普 {m['夏普比率']:.2f}　换手 {m['换手次数']}")

    # ---------- 1. 前视泄漏 ----------
    if want("leak"):
        hr("① 前视泄漏检验（扩窗重算 vs 全样本，必须完全一致）")
        t0 = time.time()
        lk = leakage_summary(leakage_check(panel, spec, n_checkpoints=24))
        print(lk.to_string(index=False))
        ok = (lk["最大偏差"] <= 1e-9).all()
        print(f"\n结论：{'✅ 通过 —— 没有任何因子使用未来信息' if ok else '❌ 失败 —— 存在前视，回测不可信'}"
              f"（{time.time()-t0:.1f}s）")
        summary["前视泄漏"] = "通过" if ok else "失败"

    # ---------- 2. 参数敏感曲面 ----------
    surf = None
    if want("surface"):
        hr("② 参数敏感性曲面（最优解应在平台而非尖峰）")
        surf = param_surface(panel, spec, SURFACE_GRID)
        mat = surface_matrix(surf, "factor:ivr_pct:params:window", "rule:buy:threshold")
        print("年化收益矩阵（行=买入阈值，列=分位/回归窗口）：")
        print((mat * 100).round(2).to_string())
        print(f"\n曲面统计：均值 {surf['年化收益'].mean():.2%}　"
              f"标准差 {surf['年化收益'].std():.2%}　"
              f"最小 {surf['年化收益'].min():.2%}　最大 {surf['年化收益'].max():.2%}")
        pos_ratio = (surf["年化收益"] > 0).mean()
        print(f"正收益参数占比：{pos_ratio:.0%}")
        best = surf.loc[surf["年化收益"].idxmax()]
        print(f"网格最优：窗口={int(best['factor:ivr_pct:params:window'])} "
              f"阈值={best['rule:buy:threshold']} → {best['年化收益']:.2%}")
        print(f"当前设定：窗口=90 阈值=0.70 → "
              f"{res.metrics['年化收益']:.2%}（网格中排位 "
              f"{int((surf['年化收益'] > res.metrics['年化收益']).sum())+1}/{len(surf)}）")
        summary["参数曲面"] = {
            "均值": float(surf["年化收益"].mean()),
            "标准差": float(surf["年化收益"].std()),
            "最小": float(surf["年化收益"].min()),
            "最大": float(surf["年化收益"].max()),
            "正收益占比": float(pos_ratio),
        }

        hr("②b 卖出阈值 × 买入阈值 曲面")
        surf2 = param_surface(panel, spec, THRESH_GRID)
        print((surface_matrix(surf2, "rule:buy:threshold", "rule:sell:threshold") * 100).round(2).to_string())
        print(f"\n正收益组合占比：{(surf2['年化收益'] > 0).mean():.0%}")

    # ---------- 3. 滚动样本外 ----------
    if want("oos"):
        hr("③ 滚动样本外（训练段选参 → 紧邻测试段承受）")
        oos = rolling_oos(panel, spec, OOS_GRID, n_splits=4, train_ratio=0.5)
        show = oos.copy()
        for c in ["训练段年化", "测试段年化", "测试段回撤", "落差"]:
            show[c] = (show[c] * 100).round(2)
        show["测试段夏普"] = show["测试段夏普"].round(2)
        print(show.to_string(index=False))
        if len(oos):
            print(f"\n训练段平均年化 {oos['训练段年化'].mean():.2%}　"
                  f"测试段平均年化 {oos['测试段年化'].mean():.2%}　"
                  f"平均落差 {oos['落差'].mean():.2%}")
            print(f"测试段为正的比例：{(oos['测试段年化'] > 0).mean():.0%}")
        summary["滚动样本外"] = {
            "训练均值": float(oos["训练段年化"].mean()) if len(oos) else None,
            "测试均值": float(oos["测试段年化"].mean()) if len(oos) else None,
            "测试为正比例": float((oos["测试段年化"] > 0).mean()) if len(oos) else None,
        }

    # ---------- 4. 随机错位对照 ----------
    if want("shift"):
        hr(f"④ 随机错位对照（保持仓位序列不变，只改时点，n={N_SHIFT}）")
        rs = random_shift_test(res, n=N_SHIFT)
        for k, v in rs.items():
            if k.startswith("_") or k == "样本数":
                continue
            print(f"  {k:22s}: {v:.4f}" if isinstance(v, float) else f"  {k:22s}: {v}")
        p = rs.get("p值(随机≥实际)", 1.0)
        print(f"\n结论：{'✅ 有显著择时能力' if p < 0.05 else '⚠️ 未显著超越随机时点'}"
              f"（p={p:.4f}）")
        summary["随机错位"] = {k: v for k, v in rs.items() if not k.startswith("_")}

    # ---------- 5. 随机信号对照 ----------
    if want("signal"):
        hr(f"⑤ 随机信号对照（随机进出，同持仓分布，n={N_SIGNAL}）")
        sg = random_signal_test(panel, spec, res, n=N_SIGNAL)
        dist = sg.pop("_dist", None)
        for k, v in sg.items():
            print(f"  {k:22s}: {v:.4f}" if isinstance(v, float) else f"  {k:22s}: {v}")
        p = sg.get("p值(随机≥实际年化)", 1.0)
        print(f"\n结论：{'✅ 显著优于随机信号' if p < 0.05 else '⚠️ 与随机信号无显著差异'}"
              f"（p={p:.4f}）")
        if dist is not None:
            print(f"随机分布：年化 均值{dist['年化'].mean():.2%} / "
                  f"5%~95% 区间 [{dist['年化'].quantile(.05):.2%}, {dist['年化'].quantile(.95):.2%}]")
        summary["随机信号"] = sg

    # ---------- 6. 收益集中度 ----------
    if want("conc"):
        hr("⑥ 收益集中度（去掉表现最好的 N 天，与买入持有对照）")
        cb = concentration_benchmark(res)
        show = cb.copy()
        for c in ["剩余累计_策略", "剩余累计_买入持有", "剩余占比_策略", "剩余占比_买入持有"]:
            show[c] = (show[c] * 100).round(2)
        print(show.to_string(index=False))
        print("\n读法：股票指数本身的收益就极度集中（买入持有去掉最好 1 天即归零）。")
        print("      关键是**策略是否比买入持有更分散**；更分散说明不是靠几天运气。")
        s5 = cb[cb["去掉最好N天"] == 5]
        b5 = cb[cb["去掉最好N天"] == 5]
        if len(s5):
            print(f"\n去掉最好 5 天：策略保留 {s5['剩余占比_策略'].iloc[0]:.1%}，"
                  f"买入持有保留 {s5['剩余占比_买入持有'].iloc[0]:.1%}")
        summary["收益集中度"] = cb.set_index("去掉最好N天")[["剩余累计_策略", "剩余累计_买入持有"]].to_dict()

    # ---------- 7. Deflated Sharpe ----------
    if want("dsr"):
        hr("⑦ Deflated Sharpe Ratio（扣掉试错次数后的显著性）")
        sv = float(surf["夏普"].var(ddof=0)) / spec.backtest.annual_trading_days if surf is not None else None
        if sv is None:
            sv = float(param_surface(panel, spec, SURFACE_GRID)["夏普"].var(ddof=0)) / spec.backtest.annual_trading_days
        print(f"试验夏普方差（由参数曲面估计，年化标准差 "
              f"{sv*252**0.5:.3f} 折算为日频 {sv:.6f}）")
        for n_trials in [1, 10, 30, N_TRIALS, 300]:
            d = deflated_sharpe(res, n_trials=n_trials, sharpe_variance=sv)
            print(f"  试错次数 N={n_trials:<4} → 零假设期望最大夏普(年化) "
                  f"{d['零假设期望最大夏普(年化)']:.2f}　观察夏普 {d['观察夏普(年化)']:.2f}　"
                  f"DSR={d['DSR']:.4f}　{d['判定']}")
        be = dsr_breakeven(res, sharpe_variance=sv)
        print(f"\n临界试错次数：{be['临界试错次数']:.0f} 次 —— {be['说明']}")
        print(f"（宁可保守地按参数网格全部 120 组 + 手调 30 组 = {N_TRIALS} 组统计；"
              f"但它们高度相关，真正独立的设计决策约 10~20 个）")
        summary["DSR"] = deflated_sharpe(res, n_trials=N_TRIALS, sharpe_variance=sv)
        summary["DSR临界次数"] = be

    # ---------- 8. 成本 / 延迟 ----------
    if want("cost"):
        hr("⑧ 成本与执行延迟敏感性")
        cs = cost_sensitivity(panel, spec, [0, 1, 2, 3, 5, 8, 10, 15])
        show = cs.copy()
        for c in ["年化收益", "累计收益", "最大回撤", "成本拖累(年化)"]:
            show[c] = (show[c] * 100).round(2)
        show["夏普"] = show["夏普"].round(2)
        print("成本敏感性：")
        print(show.to_string(index=False))
        ls = lag_sensitivity(panel, spec, [0, 1, 2, 3, 5])
        show2 = ls.copy()
        for c in ["年化收益", "最大回撤"]:
            show2[c] = (show2[c] * 100).round(2)
        show2["夏普"] = show2["夏普"].round(2)
        print("\n执行延迟敏感性：")
        print(show2.to_string(index=False))
        summary["成本敏感性"] = cs.to_dict("records")
        summary["延迟敏感性"] = ls.to_dict("records")

    # ---------- 9. 自助法置信区间 ----------
    if want("ci"):
        hr(f"⑨ 移动区块自助法置信区间（n={N_BOOT}, block=20）")
        b = bootstrap_ci(res, n=N_BOOT, block=20)
        for k, v in b.items():
            print(f"  {k:22s}: {v:.4f}" if isinstance(v, float) else f"  {k:22s}: {v}")
        summary["自助法"] = b

    # ---------- 保存 ----------
    out = args.json or str(HERE / "data" / "validation.json")
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str),
                         encoding="utf-8")
    print(f"\n完整结果已存: {out}")


if __name__ == "__main__":
    main()
