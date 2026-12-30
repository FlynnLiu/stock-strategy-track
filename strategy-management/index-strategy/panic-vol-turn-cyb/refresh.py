# -*- coding: utf-8 -*-
"""
index-strategy/panic-vol-turn-cyb/refresh.py
==============================================
本策略的数据刷新：重建创业板指 市场面板。

数据源与口径全部在 get-data/ 里实现，这里只负责编排：
    1. 强制重取创业板指行情与 ETF 成交（force_data=True）
    2. 重建创业板指面板

说明
----
本策略需要创业板指 **市场面板**（`panel_cyb.csv`）中的：
  · `index_close` / `index_open` / `index_ret` → 标的行情与执行价格
  · `index_volume`  → 指数成交量（放量信号的分子）
  · `etf_activity`  → 换手率代理（由 159915ETF 成交额派生，本策略的核心因子之一）

⚠️ 创业板指 **既无股指期货、也无股指期权**（中金所只挂 IM/IC/IF/IH + MO/IO/HO），
因此面板不含基差、不含隐波曲面，**无需下载中金所文件、无需重算隐波**。

如果只在探针里实验，用 `get-data/probe_panel.py cyb`。

用法
----
    python index-strategy/panic-vol-turn-cyb/refresh.py
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "get-data"))


def refresh(verbose: bool = True) -> None:
    import markets  # noqa: PLC0415

    if verbose:
        print("[数据] 创业板指无期货/期权 —— 仅重取指数与 ETF 行情，重建面板")
    markets.build_market_panel(markets.MARKETS["cyb"], force_data=True,
                               verbose=verbose)


if __name__ == "__main__":
    refresh()
