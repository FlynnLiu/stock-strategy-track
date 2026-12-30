# -*- coding: utf-8 -*-
"""
index-strategy/panic-volume-a1000/refresh.py
============================================
本策略的数据刷新：增量拉取指数与 ETF 行情 → 重建**长历史面板**。

与 `panic-basis-a1000/refresh.py` 的两点不同
--------------------------------------------
1. **产出文件是 `panel_a1000_long.csv`（长历史面板）**，而不是 `panel.csv`。
   原因：本策略只用现货量能因子，完全没有理由把样本限制在期货上市日（2022-07-22）之后。
   长历史面板 = 指数（2014-10-17 起）⋈ 期货（left join）→ 2915 行，
   因子预热与回测起点都干净。
2. **不下载中金所每日行情**。本策略不用基差/隐波/PCR，所以没必要每天下载期货期权文件；
   面板里的 `im_*` / `basis_*` / `iv_*` 列由本地缓存派生（缺失就留空，不影响本策略）。
   这样刷新更快、也更少受中金所站点可用性波动影响。

⚠️ 两个面板是**并存**的：`panel.csv` 仍由 `panic-basis-a1000` 维护，本脚本不碰它。

用法
----
    python index-strategy/panic-volume-a1000/refresh.py
    python index-strategy/panic-volume-a1000/refresh.py --rebuild-iv   # 连带重算隐波曲面
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]   # ← 回到仓库根（index-strategy/<策略> → parents[1]）
sys.path.insert(0, str(ROOT / "get-data"))


def refresh(verbose: bool = True, rebuild_iv: bool = False) -> None:
    import markets  # noqa: PLC0415

    if verbose:
        print("[数据] 强制刷新指数与 ETF 缓存 → 重建长历史面板 panel_a1000_long.csv")
    markets.build_market_panel(
        markets.MARKETS["a1000"],
        rebuild_iv=rebuild_iv,
        force_data=True,      # 指数与 ETF 必须强制刷新，否则代理列会停在首次获取日
        long_history=True,    # ★ 以指数为主表 → 面板自 2014-10-17 起
        verbose=verbose,
    )


if __name__ == "__main__":
    refresh(rebuild_iv="--rebuild-iv" in sys.argv, verbose=True)
