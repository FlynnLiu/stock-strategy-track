# -*- coding: utf-8 -*-
"""
index-strategy/panic-volume-csi500/refresh.py
===============================================
本策略的数据刷新：重建中证500 市场面板。

数据源与口径全部在 get-data/ 里实现，这里只负责编排：
    1. 增量补下载中金所每日行情文件（IC 期货；中证500 无对应股指期权）
    2. 重建中证500 面板（含 IC 基差、ETF 成交活跃度）

说明
----
本策略需要中证500 **市场面板**（`panel_csi500.csv`）中的：
  · `index_volume`  → 指数成交量（放量信号的分子）
  · `etf_activity`  → 换手率代理（由 510500ETF 成交额派生）

`etf_activity` 已并入市场面板（`markets.py` 的 `Market.etf` 字段），
因此**不需要**探针面板。

⚠️ 中证500 只挂 IC 期货、**没有股指期权**（中金所只挂 IO/MO/HO），
所以本策略**不使用任何期权类因子**，与 panic-ivr-turnover-hs300 的依赖完全不同。

如果只在探针里实验，用 `get-data/probe_panel.py csi500`。

用法
----
    python index-strategy/panic-volume-csi500/refresh.py
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "get-data"))

import cffex_rtj  # noqa: E402
import index_quote  # noqa: E402


def refresh(verbose: bool = True) -> None:
    import markets  # noqa: PLC0415

    if verbose:
        print("[数据] 检查中金所行情文件 …")
    have = set(cffex_rtj.available_dates())
    idx = index_quote.index_daily("sh000905", force=True)
    want = [d.strftime("%Y-%m-%d") for d in idx["date"]]
    todo = [d for d in want if d not in have]
    if todo:
        if verbose:
            print(f"[数据] 新增 {len(todo)} 个交易日待下载：{todo[0]} ~ {todo[-1]}")
        res = cffex_rtj.download_range(todo, workers=8)
        if verbose:
            print(f"[数据] 下载完成：成功 {res['ok']}，失败 {len(res['fail'])}")
    elif verbose:
        print("[数据] 无新增交易日")

    markets.build_market_panel(markets.MARKETS["csi500"], force_data=True)


if __name__ == "__main__":
    refresh()
