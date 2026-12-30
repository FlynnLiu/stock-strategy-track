# -*- coding: utf-8 -*-
"""
index-strategy/panic-basis-a1000/refresh.py
===========================================
本策略的数据刷新：增量拉取中金所行情 → 重建面板。

数据源与口径全部在 get-data/ 里实现，这里只负责「编排」：
    1. 查出本地已有 / 缺失的交易日
    2. 补下载缺失的中金所每日行情文件
    3. 重建面板（含隐波曲面、分红调整基差等派生列）

用法
----
    python index-strategy/panic-basis-a1000/refresh.py
    python index-strategy/panic-basis-a1000/refresh.py --rebuild-iv   # 强制重算隐波曲面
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
    import build_panel  # noqa: PLC0415

    have = set(cffex_rtj.available_dates())
    idx = index_quote.index_daily("sh000852", force=True)
    want = [d.strftime("%Y-%m-%d") for d in idx["date"]]
    todo = [d for d in want if d not in have]

    if todo:
        if verbose:
            print(f"[数据] 新增 {len(todo)} 个交易日待下载：{todo[0]} ~ {todo[-1]}")
        res = cffex_rtj.download_range(todo, workers=8)
        if verbose:
            print(f"[数据] 下载完成：成功 {res['ok']}，失败 {len(res['fail'])}")
    elif verbose:
        print("[数据] 无新增交易日，跳过下载")

    build_panel.build(rebuild_iv=rebuild_iv, force_data=True)


if __name__ == "__main__":
    refresh(rebuild_iv="--rebuild-iv" in sys.argv)
