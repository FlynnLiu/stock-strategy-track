# -*- coding: utf-8 -*-
"""
index-strategy/panic-vol-revert-kc50/refresh.py
=================================================
本策略的数据刷新：重建科创50 市场面板。

数据源与口径全部在 get-data/ 里实现，这里只负责编排：
    1. 强制重取科创50 指数行情与 ETF 成交（force_data=True）
    2. 重建科创50 面板

说明
----
本策略只需科创50 **市场面板**（`panel_kc50.csv`）中的：
  · `index_close` / `index_open` / `index_ret` → 标的行情与执行价格
  · `index_volume`  → 指数成交量（放量信号的分子）
  · `etf_activity`  → 换手率代理（可选用，本策略不依赖，但面板自带）

⚠️ 科创50 **既无股指期货、也无股指期权**（中金所只挂 IM/IC/IF/IH + MO/IO/HO），
因此面板不含基差、不含隐波曲面，**无需下载中金所文件、无需重算隐波**。
这使本策略的刷新比 hs300 / sse50 快得多。

如果只在探针里实验，用 `get-data/probe_panel.py kc50`。

用法
----
    python index-strategy/panic-vol-revert-kc50/refresh.py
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
        print("[数据] 科创50 无期货/期权 —— 仅重取指数与 ETF 行情，重建面板")
    markets.build_market_panel(markets.MARKETS["kc50"], force_data=True,
                               verbose=verbose)


if __name__ == "__main__":
    refresh()
