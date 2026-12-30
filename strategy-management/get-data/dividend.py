# -*- coding: utf-8 -*-
"""
get-data/dividend.py
====================
中证1000 指数分红点位的测算与「未来分红」预估。

核心思路（完全数据驱动，无需成分股分红公告）
--------------------------------------------
中证1000 价格指数（000852）在成分股除息时**自然回落**，而中证1000 全收益指数
（H00852）会把分红再投资、不受除息影响。因此：

    当日分红收益率 = 全收益指数日收益率 − 价格指数日收益率
    当日分红点数   = 当日分红收益率 × 前一交易日价格指数收盘

这样得到的，就是**逐日、真实的除息点位**（含时间分布），比用股息率按年平摊
精确得多，也不需要预测成分股分红方案。

未来分红预估（无前视）
----------------------
对任意 (t, T] 区间，用**往年同期的分红分布**外推（对应华泰期货「除息日≈去年除息日+365天」的
规则）。实现上把分红表示为「按自然年累计的分红收益率曲线」，对查询年份**之前**的各年取平均，
得到一条与指数点位无关的季节曲线 C_bar(doy)：

    预期分红点数(t→T) = S(t) × [ C_bar(doy_T) − C_bar(doy_t) ]     （跨年则分段相加）

用收益率而非点数，可自然适配指数水平的变化。

产出缓存：get-data/cache/market/div_profile.csv
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from common import MARKET_CACHE

MIN_YEAR = 2021

TR_CACHE_TMPL = MARKET_CACHE / "total_return_{sym}.csv"
MIN_YEAR = 2021


# --------------------------------------------------------------------------
# 拉取全收益指数
# --------------------------------------------------------------------------
def total_return_index(symbol: str = "H00852", *, force: bool = False) -> pd.DataFrame:
    """
    指数全收益版日线，列 date / tr_close。

    用法：中证1000=H00852，沪深300=H00300，上证50=H00016，中证500=H00905。
    """
    TR_CACHE = Path(str(TR_CACHE_TMPL).format(sym=symbol))
    if TR_CACHE.exists() and not force:
        df = pd.read_csv(TR_CACHE, parse_dates=["date"])
        if len(df) > 100:
            return df

    import akshare as ak

    d = ak.stock_zh_index_hist_csindex(
        symbol=symbol, start_date=f"{MIN_YEAR}0101",
        end_date=pd.Timestamp.today().strftime("%Y%m%d")
    )
    df = d[["日期", "收盘"]].rename(columns={"日期": "date", "收盘": "tr_close"})
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    df.to_csv(TR_CACHE, index=False)
    return df


# --------------------------------------------------------------------------
# 已实现分红点位
# --------------------------------------------------------------------------
def realized_dividend(px: pd.DataFrame, tr: pd.DataFrame) -> pd.DataFrame:
    """
    由「全收益 − 价格」还原逐日分红点位。

    px / tr 均为 date + close 结构。返回 date / px_close / div_yield / div_pts。
    """
    p = px[["date", "close"]].rename(columns={"close": "px_close"})
    m = p.merge(tr, on="date", how="inner").sort_values("date").reset_index(drop=True)
    m["tr_ret"] = m["tr_close"].pct_change()
    m["px_ret"] = m["px_close"].pct_change()
    m["div_yield"] = m["tr_ret"] - m["px_ret"]
    m["div_pts"] = m["div_yield"] * m["px_close"].shift(1)
    # 噪声过滤：分红不会为负，且单日分红收益率不会超过 2%
    m.loc[m["div_pts"] < 0, "div_pts"] = 0.0
    m.loc[m["div_yield"] > 0.02, ["div_yield", "div_pts"]] = 0.0
    return m.dropna(subset=["div_pts"]).reset_index(drop=True)


# --------------------------------------------------------------------------
# 季节性分红曲线（按自然年累计的分红收益率）
# --------------------------------------------------------------------------
def build_profile(px: pd.DataFrame, tr: pd.DataFrame) -> pd.DataFrame:
    """
    构造按「距离 1 月 1 日的自然日天数」累计的分红收益率曲线。

    返回 date(名义日历日) / doy / cum_yield，其中 cum_yield 为**往年平均**的
    年内累计分红收益率（对查询年份之前的各年平均）。
    """
    r = realized_dividend(px, tr)
    r["year"] = r["date"].dt.year
    r["doy"] = r["date"].dt.dayofyear
    # 按 (年, doy) 聚成当日内累计收益率
    daily = r.groupby(["year", "doy"], as_index=False)["div_yield"].sum()

    frames = []
    for y, g in daily.groupby("year"):
        full = pd.DataFrame({"doy": np.arange(1, 367)})
        g = g.set_index("doy").reindex(full["doy"]).fillna(0.0).reset_index()
        g["cum"] = g["div_yield"].cumsum()
        g["year"] = y
        frames.append(g)
    allc = pd.concat(frames, ignore_index=True)

    # 逐 doy 对「往年」求平均 —— 用扩展均值，便于按查询年份取用历史信息
    years = sorted(allc["year"].unique())
    prof = []
    for qy in years:
        past = allc[allc["year"] < qy]
        if past.empty:
            continue
        curve = past.groupby("doy")["cum"].mean()
        prof.append(pd.DataFrame({"query_year": qy, "doy": curve.index, "cum": curve.values}))
    if not prof:
        return pd.DataFrame(columns=["query_year", "doy", "cum"])
    return pd.concat(prof, ignore_index=True)


CURVE_CACHE_TMPL = MARKET_CACHE / "div_curve_{sym}.csv"


def load_profile(px: pd.DataFrame, tr: pd.DataFrame, *, symbol: str = "H00852",
                 force: bool = False) -> pd.DataFrame:
    CURVE_CACHE = Path(str(CURVE_CACHE_TMPL).format(sym=symbol))
    if CURVE_CACHE.exists() and not force:
        df = pd.read_csv(CURVE_CACHE)
        if len(df):
            return df
    prof = build_profile(px, tr)
    if len(prof):
        prof.to_csv(CURVE_CACHE, index=False)
    return prof


# --------------------------------------------------------------------------
# 预期分红点数
# --------------------------------------------------------------------------
def _cum_at(prof: pd.DataFrame, year: int, doy: float) -> float:
    """取查询年份 year 下、第 doy 天处的累计分红收益率（无该年则回退到最近可用年份）。"""
    sub = prof[prof["query_year"] <= year]
    if sub.empty:
        return 0.0
    y = sub["query_year"].max()
    g = prof[prof["query_year"] == y].sort_values("doy")
    return float(np.interp(doy, g["doy"].values, g["cum"].values))


def expected_dividend_points(prof: pd.DataFrame, t: pd.Timestamp, expiry: pd.Timestamp,
                             spot: float) -> float:
    """
    (t, expiry] 区间内的**预期分红点数**（用往年同期分布外推，无前视）。

    跨年时按 365 天一段分段累加。
    """
    if prof is None or len(prof) == 0 or expiry <= t:
        return 0.0
    total_yield = 0.0
    cur = t
    guard = 0
    while cur < expiry and guard < 6:
        guard += 1
        y = cur.year
        # 本段终点：min(expiry, 当年 12/31)
        seg_end = min(expiry, pd.Timestamp(year=y, month=12, day=31))
        d_start = cur.dayofyear + (cur.hour / 24 if hasattr(cur, "hour") else 0)
        d_end = seg_end.dayofyear if seg_end.year == y else 365
        total_yield += _cum_at(prof, y, d_end) - _cum_at(prof, y, d_start - 1e-6)
        cur = pd.Timestamp(year=y + 1, month=1, day=1)
    return spot * total_yield
