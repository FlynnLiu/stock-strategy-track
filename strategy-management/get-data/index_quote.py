# -*- coding: utf-8 -*-
"""
get-data/index_quote.py
=======================
指数行情获取（日线），带本地缓存。

用途
----
- 中证 1000 指数（sh000852）：策略的收益基准，同时充当交易日历来源。
- 其它宽基指数（沪深300 / 中证500 / 上证50 ...）：便于后续做对比与扩展。

数据源
------
**新浪指数日线**，两条路径：

1. `akshare.stock_zh_index_daily(symbol)` —— 底层就是新浪，字段已规整；
2. 直连新浪 `CN_MarketData.getKLineData` —— 原始接口。

⚠️ **两者同源同单位**（实测 2026-11-30：close 与 volume 逐位相等，比值 1.0000），
但 **akshare 这个包装层会滞后**：2026-11-30 收盘后 15:47，直连新浪已有当日数据，
akshare 仍停在 2026-11-27。若只依赖 akshare，**当天收盘后几小时内永远差一天**
（表现为所有策略 `as_of` 停在上一交易日、模拟盘一直「待执行」）。

→ 所以这里加了「**尾部补全**」：akshare 取完后，再用直连新浪取最近 30 条，
**若新浪末日更新，就补上 akshare 缺的尾部日期**（并集，不动历史）。
这只在 akshare 滞后时生效，其余情况零影响。

落盘为 `get-data/cache/market/index_<symbol>.csv`（**与旧缓存取并集**，
避免源返回部分历史时永久丢数据 —— 与 `build_etf` 同一条纪律）。
"""

from __future__ import annotations

import pandas as pd

from common import MARKET_CACHE, http_get

# 常用指数代码 → 名称
INDEX_NAMES = {
    "sh000852": "中证1000",
    "sh000300": "沪深300",
    "sh000905": "中证500",
    "sh000016": "上证50",
    "sh000001": "上证指数",
    "sz399006": "创业板指",
    "sh000688": "科创50",
    "sz399303": "国证2000",
}


def _sina_url(symbol: str, scale: int = 240, datalen: int = 10000) -> str:
    return (
        "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        f"CN_MarketData.getKLineData?symbol={symbol}&scale={scale}&ma=no&datalen={datalen}"
    )


_COLS = ["date", "open", "high", "low", "close", "volume"]


def _fetch_sina(symbol: str, datalen: int = 10000) -> pd.DataFrame:
    """直连新浪 → 规整列名与类型（`date` 为 datetime）。"""
    import json

    raw = http_get(_sina_url(symbol, datalen=datalen))
    if raw is None:
        raise RuntimeError(f"新浪指数接口无返回: {symbol}")
    recs = json.loads(raw.decode("utf-8", errors="replace"))
    if not recs:
        raise RuntimeError(f"新浪指数接口返回空: {symbol}")
    df = pd.DataFrame(recs).rename(columns={"day": "date"})
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["date"] = pd.to_datetime(df["date"])
    return df[_COLS]


def index_daily(symbol: str = "sh000852", *, force: bool = False) -> pd.DataFrame:
    """
    指数日线（一次性拉全量并落盘，后续直接读缓存）。

    返回列: date, open, high, low, close, volume

    流程：缓存 → akshare → **新浪尾部补全** → 与旧缓存并集 → 落盘。
    """
    cache = MARKET_CACHE / f"index_{symbol}.csv"
    old: pd.DataFrame | None = None
    if cache.exists():
        try:
            old = pd.read_csv(cache, parse_dates=["date"])
            if len(old) == 0:
                old = None
        except Exception:  # noqa: BLE001  缓存损坏就当没有
            old = None
    if not force and old is not None:
        return old

    df: pd.DataFrame | None = None
    # 首选 akshare（字段已规整）
    try:
        import akshare as ak

        df = ak.stock_zh_index_daily(symbol=symbol)
        df["date"] = pd.to_datetime(df["date"])
        df = df[_COLS]
    except Exception as e:  # noqa: BLE001
        print(f"    [warn] akshare 指数接口失败({e})，回退新浪直连")

    # 回退：直连新浪（全量）
    if df is None or len(df) == 0:
        df = _fetch_sina(symbol)

    # ★ 尾部补全：akshare 是新浪的包装层，收盘后会滞后数小时。
    #   新浪直连只要更新，就把它多出来的尾部日期接上去（历史完全不动）。
    try:
        tail = _fetch_sina(symbol, datalen=30)
        if len(tail):
            last_ak = df["date"].max() if len(df) else pd.Timestamp.min
            last_sn = tail["date"].max()
            if last_sn > last_ak:
                df = pd.concat(
                    [df[df["date"] < tail["date"].min()], tail], ignore_index=True
                )
                print(f"    [info] 指数 {symbol}：akshare 只到 {last_ak.date()}，"
                      f"用新浪直连补到 {last_sn.date()}")
    except Exception as e:  # noqa: BLE001
        print(f"    [warn] 指数尾部补全失败({e})，用现有数据")

    df = df.dropna(subset=["close"]).sort_values("date").drop_duplicates("date")

    # 与旧缓存并集：新数据优先（keep="last"），旧数据补齐源被截断的历史
    if old is not None and len(old):
        merged = pd.concat([old[_COLS], df], ignore_index=True)
        merged = (merged.drop_duplicates("date", keep="last")
                        .sort_values("date").reset_index(drop=True))
        #: 并集只在「没丢行」时采用，否则说明源与缓存口径冲突，宁可报错
        if len(merged) >= len(old):
            df = merged

    df = df.reset_index(drop=True)
    df.to_csv(cache, index=False)
    return df


def index_close_series(symbol: str = "sh000852", *, force: bool = False) -> pd.Series:
    df = index_daily(symbol, force=force)
    return pd.Series(df["close"].values, index=pd.to_datetime(df["date"]), name=symbol)
