# -*- coding: utf-8 -*-
"""
index-strategy/panic-ivr-turnover-hs300/run.py
===============================================
策略入口（极薄）：全部通用流程都在 core.pipeline，本文件只提供「数据刷新方式」。

常用用法
--------
    # 用现有面板重算（快）
    python index-strategy/panic-ivr-turnover-hs300/run.py

    # 先增量更新数据再重算 —— 每次「信号检测」用这个
    python index-strategy/panic-ivr-turnover-hs300/run.py --refresh

    # 只刷新数据、不重新生成看板
    python index-strategy/panic-ivr-turnover-hs300/run.py --refresh --no-html

    # 追加一条人工备注到 TRACKING.md
    python index-strategy/panic-ivr-turnover-hs300/run.py --note "本周无信号变化"
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.pipeline import execute  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description="panic-ivr-turnover-hs300 · 运行与信号检测")
    ap.add_argument("--refresh", action="store_true", help="先增量更新数据再计算")
    ap.add_argument("--rebuild-iv", action="store_true", help="连带强制重算隐波曲面")
    ap.add_argument("--no-html", action="store_true", help="不重新生成 HTML 看板")
    ap.add_argument("--note", default=None, help="追加到 TRACKING.md 的备注")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    refresh_fn = None
    if args.refresh:
        import refresh  # noqa: PLC0415

        refresh_fn = lambda: refresh.refresh(verbose=not args.quiet, rebuild_iv=args.rebuild_iv)

    execute(
        HERE / "config.json",
        HERE,
        refresh_fn=refresh_fn,
        note=args.note,
        html=not args.no_html,
        notes_file="notes.html",
        quiet=args.quiet,
    )


if __name__ == "__main__":
    main()
