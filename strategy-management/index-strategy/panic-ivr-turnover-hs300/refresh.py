# -*- coding: utf-8 -*-
"""
index-strategy/panic-ivr-turnover-hs300/refresh.py
===================================================
本策略的数据刷新：重建沪深300 市场面板。

数据源与口径全部在 get-data/ 里实现，这里只负责编排：
    1. 增量补下载中金所每日行情文件（IF 期货 + IO 期权）
    2. 重建沪深300 面板（含 IF 基差、IO 隐波曲面、ETF 成交活跃度）

说明
----
本策略需要沪深300 **市场面板**（`panel_hs300.csv`）中的：
  · `iv_ratio`      → IV 比值（由 IO 期权隐波曲面采样得到）
  · `etf_activity`  → 换手率代理（由 510300ETF 成交额派生）

`etf_activity` 已并入市场面板（`markets.py` 的 `Market.etf` 字段），
因此**不需要**探针面板（PCR / 两融等本策略不使用的列）。

如果只在探针里实验，用 `get-data/probe_panel.py hs300`。

用法
----
    python index-strategy/panic-ivr-turnover-hs300/refresh.py
    python index-strategy/panic-ivr-turnover-hs300/refresh.py --rebuild-iv
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "get-data"))

import cffex_rtj  # noqa: E402
import index_quote  # noqa: E402


def refresh(verbose: bool = True, rebuild_iv: bool = False) -> None:
    import markets  # noqa: PLC0415

    if verbose:
        print("[数据] 检查中金所行情文件 …")
    have = set(cffex_rtj.available_dates())
    idx = index_quote.index_daily("sh000300", force=True)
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

    markets.build_market_panel(markets.MARKETS["hs300"], rebuild_iv=rebuild_iv,
                               force_data=True)


if __name__ == "__main__":
    refresh(rebuild_iv="--rebuild-iv" in sys.argv)
