# -*- coding: utf-8 -*-
"""
index-strategy/panic-basis-a1000/experiments.py
================================================
参数实验：扫描基差口径 / 回归窗口 / 执行价格 / 最大持仓，寻找改进空间。

全部逻辑复用 `core.research`，本文件只声明「扫什么」。

用法
----
    python index-strategy/panic-basis-a1000/experiments.py
    python index-strategy/panic-basis-a1000/experiments.py --top 25
    python index-strategy/panic-basis-a1000/experiments.py --by factor:ivr_pct:window
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import strategy as st  # noqa: E402
from core.research import param_grid, sensitivity, summarize  # noqa: E402

# ---- 扫描网格（键是 core.research 约定的参数路径）----
GRID = {
    # 只动 IVR 的纯化来源 + 两条因子的窗口（分位窗口与回归窗口同步）
    "factor:ivr_purified:params:on": [
        "basis_im02",           # 原始基差率
        "basis_im02_ann",       # 年化基差率
        "basis_im02_adj_ann",   # 年化 + 分红调整
    ],
    "factor:ivr_pct:params:window": [40, 60, 90, 120],
    "execution.price": ["close", "open"],
    "max_hold.days": [None, 30, 40, 60, 120],
}

SYNC_TARGETS = [
    # 让基差分位/回归窗口与 IVR 分位窗口保持一致
    ("factor:ivr_pct:params:window", "factor:basis_pct:params:window"),
    ("factor:ivr_pct:params:window", "factor:ivr_purified:params:window"),
    # 换基差口径时，基差信号自身的来源必须同步
    ("factor:ivr_purified:params:on", "factor:basis_pct:source"),
    ("factor:ivr_purified:params:on", "factor:basis_raw:source"),
]


def build_variants_with_sync(spec, grid):
    """在 core.research 的组合基础上，把「同口径联动」这类约束补上。"""
    from core.research import build_variants, set_param

    out = []
    for assign, s in build_variants(spec, grid):
        for src_key, dst_key in SYNC_TARGETS:
            if src_key in assign:
                s = set_param(s, dst_key, assign[src_key])
        out.append((assign, s))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--by", default=None, help="按某参数维度汇总，如 factor:ivr_pct:params:window")
    ap.add_argument("--csv", default=str(HERE / "data" / "experiments.csv"))
    args = ap.parse_args()

    spec = st.load_spec()
    panel = st.load_panel(spec)
    print(f"面板 {len(panel)} 行，回测起点 {spec.backtest.start}\n")

    # 网格（带窗口同步约束）
    rows = []
    variants = build_variants_with_sync(spec, GRID)
    print(f"共 {len(variants)} 组参数，开始回测…")
    from core import run as core_run

    for i, (assign, s) in enumerate(variants, 1):
        try:
            res = core_run(panel, s)
        except Exception as e:  # noqa: BLE001
            print(f"  [{i}/{len(variants)}] 失败 {assign}: {e}")
            continue
        m = res.metrics
        row = dict(assign)
        row.update({
            "累计收益": m.get("累计收益"), "年化收益": m.get("年化收益"),
            "最大回撤": m.get("最大回撤"), "夏普": m.get("夏普比率"),
            "卡玛": m.get("卡玛比率"), "持仓占比": m.get("持仓天数占比"),
            "换手": m.get("换手次数"), "事件数": len(res.events),
        })
        rows.append(row)
        if i % 24 == 0:
            print(f"  [{i}/{len(variants)}] …")

    df = pd.DataFrame(rows).sort_values("年化收益", ascending=False).reset_index(drop=True)
    Path(args.csv).parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(args.csv, index=False)

    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 30)

    show = df.head(args.top).copy()
    for c in ["累计收益", "年化收益", "最大回撤", "持仓占比"]:
        show[c] = (show[c] * 100).round(2)
    for c in ["夏普", "卡玛"]:
        show[c] = show[c].round(3)
    print("\n=== 按年化收益 TOP ===")
    print(show.to_string(index=False))

    for key in (args.by, "factor:ivr_purified:params:on", "factor:ivr_pct:params:window",
                "execution.price", "max_hold.days"):
        if key and key in df.columns:
            print(f"\n=== 按 {key} 汇总（年化收益）===")
            print(summarize(df, key).to_string())

    print(f"\n明细已存: {args.csv}")
    print("下一步：用 robustness.py 对候选做分期检验，避免网格过拟合。")


if __name__ == "__main__":
    main()
