# -*- coding: utf-8 -*-
"""
index-strategy/panic-rsi-sse50/refresh.py
==========================================
本策略的数据刷新：重建上证50 市场面板。

数据源与口径全部在 get-data/ 里实现，这里只负责编排：
    1. 增量补下载中金所每日行情文件（IH 期货 + HO 期权）
    2. 重建上证50 面板（含 IH 基差、HO 隐波曲面）

说明
----
本策略只需上证50 **市场面板**（`panel_sse50.csv`），不需要探针面板
（探针面板额外含 PCR / 两融 / ETF 成交活跃度，是本策略不使用的列）。

如果只在探针里实验，用 `get-data/probe_panel.py sse50`。

用法
----
    python index-strategy/panic-rsi-sse50/refresh.py
    python index-strategy/panic-rsi-sse50/refresh.py --rebuild-iv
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
    idx = index_quote.index_daily("sh000016", force=True)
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

    markets.build_market_panel(markets.MARKETS["sse50"], rebuild_iv=rebuild_iv,
                               force_data=True)


if __name__ == "__main__":
    refresh(rebuild_iv="--rebuild-iv" in sys.argv)
