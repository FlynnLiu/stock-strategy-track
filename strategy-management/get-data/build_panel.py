# -*- coding: utf-8 -*-
"""
get-data/build_panel.py
=======================
把各数据源拼装成策略可直接消费的「每日面板」，落盘到 get-data/data/。

产出文件
--------
1. `mo_iv_daily.csv`        —— 每日 MO 隐波曲面采样结果（±15%虚值 IV、IV比值、ATM IV）
2. `im_continuous.csv`      —— 每日 IM 四个挂牌合约（当月/下月/季月1/季月2）及各自的基差率
3. `panel.csv`              —— 上面两者的合并面板 + 中证1000指数收益，策略层的唯一输入

IM 合约口径
-----------
中金所股指期货挂牌规则为「当月、下月及随后两个季月」，因此每个交易日固定 4 个合约：
    front(当月) / next(下月) / q1(季月1) / q2(季月2)
「IM02 = 当季连续」在本项目中实现为 **季月1**（即当月、下月之后的第一个季月合约），
对应 东财/Wind 的 IM02 命名习惯。若需要改成其它口径，改 CONTRACT_COLS 里的映射即可。

用法
----
    python get-data/build_panel.py            # 增量：已算过的部分走缓存
    python get-data/build_panel.py --rebuild-iv
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cffex_rtj  # noqa: E402
import dividend as dv  # noqa: E402
import index_quote  # noqa: E402
import iv_surface  # noqa: E402
from common import DATA_DIR, quarter_months_after, third_friday  # noqa: E402

CONTRACT_COLS = ["front", "next", "q1", "q2"]        # 当月 / 下月 / 季月1 / 季月2
IM02_KEY = "q1"                                       # 「IM02 当季连续」= 季月1
DAYS_PER_YEAR = 365.0                                 # 年化基差率用自然日


# --------------------------------------------------------------------------
# IM 连续合约
# --------------------------------------------------------------------------
def _classify(months: list[str]) -> dict[str, str] | None:
    """把某日的 IM 合约月份列表映射到 front/next/q1/q2。"""
    if len(months) < 4:
        return None
    ms = sorted(months)
    front, nxt = ms[0], ms[1]
    # 季月：月份属于 3/6/9/12，且不是当月/下月
    quarters = [m for m in ms if int(m[2:]) in (3, 6, 9, 12) and m not in (front, nxt)]
    if len(quarters) < 2:
        # 兜底：直接按排序取第 3、第 4 个
        return {"front": front, "next": nxt, "q1": ms[2], "q2": ms[3]}
    return {"front": front, "next": nxt, "q1": quarters[0], "q2": quarters[1]}


def build_im_continuous() -> pd.DataFrame:
    dates = cffex_rtj.available_dates()
    print(f"  组装 IM 连续合约：{len(dates)} 个交易日")
    rows = []
    for d in dates:
        fut, _ = cffex_rtj.parse_day(d)
        if not len(fut):
            continue
        im = fut[fut["product"] == "IM"]
        if not len(im):
            continue
        mapping = _classify(list(im["month"]))
        if mapping is None:
            continue
        rec = {"date": d}
        for key, mon in mapping.items():
            sub = im[im["month"] == mon]
            if not len(sub):
                continue
            r = sub.iloc[0]
            rec[f"im_{key}_code"] = r["code"]
            rec[f"im_{key}_close"] = r["close"]
            rec[f"im_{key}_settle"] = r["settle"]
            rec[f"im_{key}_oi"] = r["open_interest"]
            rec[f"im_{key}_volume"] = r["volume"]
        rows.append(rec)
    df = pd.DataFrame(rows).sort_values("date").reset_index(drop=True)
    return df


# --------------------------------------------------------------------------
# MO 隐波
# --------------------------------------------------------------------------
def build_mo_iv(rebuild: bool = False) -> pd.DataFrame:
    cache = DATA_DIR / "mo_iv_daily.csv"
    dates = cffex_rtj.available_dates()
    if cache.exists() and not rebuild:
        done = set(pd.read_csv(cache, usecols=["date"])["date"].astype(str))
    else:
        done = set()

    idx = index_quote.index_daily("sh000852")
    close_map = {d.strftime("%Y-%m-%d"): c for d, c in zip(idx["date"], idx["close"])}

    todo = [d for d in dates if d not in done and d in close_map]
    if todo:
        print(f"  构建 MO 隐波曲面：{len(todo)} 个交易日待计算（已完成 {len(done)}）")
    elif cache.exists():
        print("  MO 隐波曲面：全部命中缓存")
        return pd.read_csv(cache)

    inputs = []
    for d in todo:
        _, opt = cffex_rtj.parse_day(d)
        if not len(opt):
            continue
        mo = opt[opt["product"] == "MO"]
        if not len(mo):
            continue
        inputs.append({"date": d, "S": close_map[d], "options": mo})

    t0 = time.time()
    new = iv_surface.build_history(pd.DataFrame(inputs)) if inputs else pd.DataFrame()
    if len(new):
        print(f"  隐波曲面完成，用时 {time.time() - t0:.1f}s")

    if cache.exists():
        old = pd.read_csv(cache)
        out = pd.concat([old, new], ignore_index=True)
    else:
        out = new
    out = out.drop_duplicates("date").sort_values("date").reset_index(drop=True)
    out.to_csv(cache, index=False)
    return out


# --------------------------------------------------------------------------
# 合并面板
# --------------------------------------------------------------------------
def build(rebuild_iv: bool = False, force_data: bool = False) -> pd.DataFrame:
    """
    构建中证1000 面板（向后兼容入口）。

    真正的实现已泛化到 `markets.build_market_panel` —— 同一套逻辑可产出
    沪深300 / 上证50 / 中证500 等市场。本函数只负责把它落到 `data/panel.csv`。

    `force_data=True` 时强制重取指数与 ETF 缓存（「更新数据」流程用）。
    """
    import markets  # noqa: PLC0415

    panel = markets.build_market_panel(markets.MARKETS["a1000"], rebuild_iv=rebuild_iv,
                                       force_data=force_data, write=False)
    out = DATA_DIR / "panel.csv"
    panel.to_csv(out, index=False)

    # 同步保留 IM 连续合约明细（历史产物，便于排查）
    cont_cols = [c for c in panel.columns if c.startswith("im_") or c == "date"]
    panel[cont_cols].to_csv(DATA_DIR / "im_continuous.csv", index=False)

    print(f"\n面板已落盘: {out}  行数={len(panel)}  "
          f"区间 {panel['date'].iloc[0]} ~ {panel['date'].iloc[-1]}")
    print(f"  IV 比值有效天数: {panel['iv_ratio'].notna().sum()} / {len(panel)}")
    print(f"  IM02 年化分红调整基差有效率: {panel['basis_adj_ann'].notna().sum()} / {len(panel)}")
    return panel


if __name__ == "__main__":
    build(rebuild_iv="--rebuild-iv" in sys.argv, force_data=True)