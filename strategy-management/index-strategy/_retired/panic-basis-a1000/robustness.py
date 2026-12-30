# -*- coding: utf-8 -*-
"""
index-strategy/panic-basis-a1000/robustness.py
===============================================
稳健性检验：对候选配置做「分期表现」与「单参数敏感性」检查。

**为什么必须有这一步**：网格搜索的结果几乎总能在样本内找到更漂亮的数字。
本项目两个真实教训：
  · 120 日窗口是网格最优之一，但第一子区间年化为 -1.65%（过拟合）
  · 40 日最大持仓可 +2.7pp，但全部增益来自 2026-03-16 唯一一次平仓（n=1）

用法
----
    python index-strategy/panic-basis-a1000/robustness.py
    python index-strategy/panic-basis-a1000/robustness.py --sensitivity
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import strategy as st  # noqa: E402
from core.research import sensitivity, walk_forward, yearly_returns  # noqa: E402

# 分期：前段 / 后段
SPLITS = [("2023-04-26", "2024-12-31"), ("2025-01-01", "2026-10-09")]


def candidates(spec):
    """候选配置：从「最朴素」到「网格最优」逐一列出，观察稳健性排序。"""
    from core.research import set_param

    def make(name, basis_col, window, price, hold):
        s = spec
        for k, v in {
            # IVR 的纯化来源 + 分位窗口（三条因子同步）
            "factor:ivr_purified:params:on": basis_col,
            "factor:ivr_purified:params:window": window,
            "factor:ivr_pct:params:window": window,
            "factor:basis_pct:params:window": window,
            # 基差信号自身的来源也要跟着换口径
            "factor:basis_pct:source": basis_col,
            "factor:basis_raw:source": basis_col,
            "execution.price": price,
            "max_hold.days": hold,
        }.items():
            s = set_param(s, k, v)
        return name, s

    return dict([
        make("① 原始基差 / 60 / 收盘 / 无限制", "basis_im02", 60, "close", None),
        make("② 年化 / 60 / 收盘", "basis_im02_ann", 60, "close", None),
        make("③ 年化+分红 / 90 / 开盘（当前）", "basis_im02_adj_ann", 90, "open", None),
        make("④ 年化+分红 / 90 / 开盘 / 40天", "basis_im02_adj_ann", 90, "open", 40),
        make("⑤ 年化+分红 / 120 / 收盘 / 60天", "basis_im02_adj_ann", 120, "close", 60),
    ])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sensitivity", action="store_true", help="额外跑单参数敏感性")
    args = ap.parse_args()

    spec = st.load_spec()
    panel = st.load_panel(spec)

    pd.set_option("display.width", 260)
    pd.set_option("display.max_columns", 30)

    print("=== 候选配置：全期 + 分期 ===")
    wf = walk_forward(panel, spec, SPLITS, candidates=candidates(spec))
    for c in ["全期年化", "全期累计", "全期回撤", "段1年化", "段1回撤", "段2年化", "段2回撤"]:
        wf[c] = (wf[c] * 100).round(2)
    wf["夏普"] = wf["夏普"].round(3)
    print(wf.to_string(index=False))

    print("\n=== 分年度收益（%）===")
    yr = {}
    for name, s in candidates(spec).items():
        yr[name] = (yearly_returns(panel, s) * 100).round(2)
    print(pd.concat(yr, axis=1).to_string())

    if args.sensitivity:
        print("\n=== 单参数敏感性：分位/回归窗口 ===")
        s = sensitivity(panel, spec, "factor:ivr_pct:params:window", [40, 60, 75, 90, 105, 120])
        for c in ["年化收益", "最大回撤"]:
            s[c] = (s[c] * 100).round(2)
        s["夏普"] = s["夏普"].round(3)
        print(s.to_string(index=False))

        print("\n=== 单参数敏感性：最大持仓天数 ===")
        s2 = sensitivity(panel, spec, "max_hold.days", [None, 20, 30, 40, 60, 90])
        for c in ["年化收益", "最大回撤"]:
            s2[c] = (s2[c] * 100).round(2)
        s2["夏普"] = s2["夏普"].round(3)
        print(s2.to_string(index=False))


if __name__ == "__main__":
    main()
