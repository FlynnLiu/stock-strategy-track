# -*- coding: utf-8 -*-
"""
get-data/download_cffex_history.py
==================================
把「起始日 ~ 今天」的全部中金所每日行情文件拉到本地缓存。

用法
----
    python get-data/download_cffex_history.py                # 默认 2022-07-22 起
    python get-data/download_cffex_history.py 2023-01-01     # 指定起始日
    python get-data/download_cffex_history.py 2023-01-01 --force
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cffex_rtj  # noqa: E402
import index_quote  # noqa: E402

DEFAULT_START = "2022-07-22"  # 中证1000股指期货/期权上市日


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    force = "--force" in sys.argv
    start = args[0] if args else DEFAULT_START

    idx = index_quote.index_daily("sh000852")
    all_days = [d.strftime("%Y-%m-%d") for d in idx["date"]]
    dates = [d for d in all_days if d >= start]
    print(f"交易日总数 {len(dates)}  ({dates[0]} ~ {dates[-1]})，开始下载中金所行情文件…")

    t0 = time.time()
    res = cffex_rtj.download_range(dates, force=force, workers=10)
    print(
        f"完成：成功 {res['ok']} / 失败 {len(res['fail'])} / 新增文件 {res['new_files']} "
        f"/ 缓存合计 {res['cached_total']}，用时 {time.time() - t0:.1f}s"
    )
    if res["fail"]:
        print("失败日期（前 20 个）:", res["fail"][:20])


if __name__ == "__main__":
    main()
