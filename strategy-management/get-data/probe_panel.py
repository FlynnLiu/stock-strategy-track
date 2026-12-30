# -*- coding: utf-8 -*-
"""
get-data/probe_panel.py
=======================
策略探针专用的「因子面板」：在市场面板（`markets.py` 产出）之上，
再补一层**外生因子列**，供探针批量试策略。

为什么单独一层
--------------
`markets.py` 产出的是「交易所衍生品 + 指数行情」这类结构性数据；
而探针还需要**资金面 / 情绪面**的额外数据源（期权 PCR、两融余额、ETF 换手率）。
这些数据源各不相同、更新频率不同、可得性也参差不齐，因此独立成模块，
并在缺失时**明确报错或降级**，而不是静默填 0。

补入的列
--------
| 列名 | 含义 | 数据源 | 可得性 |
| --- | --- | --- | --- |
| `pcr_vol` | 期权 PCR（成交量口径 = Put量/Call量） | 中金所期权链（本地缓存） | ✅ 完整 |
| `pcr_oi` | 期权 PCR（持仓量口径） | 同上 | ✅ 完整 |
| `margin_short` | 融券余量金额（上交所全市场） | akshare `stock_margin_sse` | ✅ 2023-04 起 |
| `margin_long` | 融资余额（上交所全市场） | 同上 | ✅ 2023-04 起 |
| `etf_turnover` | 对应 ETF 的换手率(%) | akshare `fund_etf_hist_em` | ✅ 完整 |
| `etf_volume` | 对应 ETF 的成交量 | 同上 | ✅ 完整 |

**已评估但剔除的因子**（探针报告中需说明）
--------------------------------------------
· `北向资金净流入`：akshare `stock_hsgt_hist_em` 的净买额**停更于 2024-08-16**，
  无法覆盖回测区间（2023-04-26 ~ 2026-09-30）的后 2/3 → 剔除。
· `ETF份额变化`：`fund_etf_scale_sse` 仅提供**单日快照**（无日度历史序列）→ 剔除。

用法
----
    from probe_panel import build_probe_panel
    panel = build_probe_panel("sse50", etf="510050")
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cffex_rtj  # noqa: E402
from common import DATA_DIR, MARKET_CACHE  # noqa: E402
from markets import MARKETS, _long_panel_name, build_etf, build_margin  # noqa: E402

#: 各市场默认使用的 ETF（用于「换手率」因子）—— 与 markets.Market.etf 保持一致
DEFAULT_ETF = {k: m.etf for k, m in MARKETS.items() if m.etf}


# --------------------------------------------------------------------------
# PCR（由本地缓存的中金所期权链计算，不额外发请求）
# --------------------------------------------------------------------------
def build_pcr(market_key: str) -> pd.DataFrame:
    """逐日计算该市场期权品种的 Put/Call 比率（成交量口径与持仓量口径）。"""
    m = MARKETS[market_key]
    if not m.has_options:
        return pd.DataFrame(columns=["date", "pcr_vol", "pcr_oi"])

    cache = MARKET_CACHE / f"pcr_{m.options.lower()}.csv"
    if cache.exists():
        df = pd.read_csv(cache)
        if len(df) > 100:
            return df

    rows = []
    for d in cffex_rtj.available_dates():
        _, opt = cffex_rtj.parse_day(d)
        if not len(opt):
            continue
        g = opt[opt["product"] == m.options]
        if not len(g):
            continue
        pv = g.loc[g["cp"] == "P", "volume"].sum()
        cv = g.loc[g["cp"] == "C", "volume"].sum()
        po = g.loc[g["cp"] == "P", "open_interest"].sum()
        co = g.loc[g["cp"] == "C", "open_interest"].sum()
        rows.append({
            "date": d,
            "pcr_vol": (pv / cv) if cv else np.nan,
            "pcr_oi": (po / co) if co else np.nan,
        })
    df = pd.DataFrame(rows)
    if len(df):
        df.to_csv(cache, index=False)
    return df


# --------------------------------------------------------------------------
# 两融（融券余额 / 融资余额）
# --------------------------------------------------------------------------
# `build_margin` 已上移到 markets.py（2026-10-17）—— 两融是**市场层面**的结构性数据，
# 正式策略（panic-rsi-sse50 v2.0.0 的「空头拥挤」腿）也需要它，故按三层架构
# 「取数只在 get-data/」由**市场面板**提供；本模块用 `from markets import build_margin` 复用，
# 不再重复实现（与 `build_etf` 同样的处置）。
# ⚠️ 市场面板（markets.py）现在已包含 margin_* 列，因此下面的 merge 会**跳过**，
#    只在旧面板上才会补（保留向后兼容）。


# --------------------------------------------------------------------------
# ETF 换手率 / 成交量
# --------------------------------------------------------------------------
# `build_etf` 已上移到 markets.py（它属于市场面板，正式策略也依赖），
# 本模块通过 `from markets import build_etf` 直接复用，不再重复实现。


# --------------------------------------------------------------------------
# 组装
# --------------------------------------------------------------------------
def build_probe_panel(market_key: str, *, etf: str | None = None,
                      write: bool = True, long_history: bool = False) -> pd.DataFrame:
    """市场面板 + 外生因子列 → 探针面板。

    `long_history=True` 时以**长历史市场面板**（`markets.py --long` 产出的
    `panel_<key>_long.csv`）为底表 —— 期货/IV 列在其上市前为空，但指数行情与
    ETF 代理列可回溯到各自最早的缓存日期（中证1000：指数 2014-10 / ETF 2016-11）。
    输出文件名不变（`probe_<key>.csv`）。
    """
    m = MARKETS[market_key]
    etf = etf or DEFAULT_ETF.get(market_key)

    base = DATA_DIR / (_long_panel_name(m) if long_history else m.panel_file)
    if not base.exists():
        if long_history:
            raise FileNotFoundError(
                f"长历史市场面板不存在：{base}（先跑 get-data/markets.py {market_key} --long）")
        # 兼容历史命名：中证1000 的市场面板历史上叫 panel.csv
        legacy = DATA_DIR / "panel.csv"
        if legacy.exists():
            base = legacy
        else:
            raise FileNotFoundError(
                f"市场面板不存在：{base}（先跑 get-data/markets.py {market_key}）")
    panel = pd.read_csv(base)
    panel["date"] = panel["date"].astype(str)

    # PCR
    pcr = build_pcr(market_key)
    coverage = {}
    if len(pcr):
        panel = panel.merge(pcr, on="date", how="left")
        coverage["pcr_vol"] = int(panel["pcr_vol"].notna().sum())
    else:
        panel["pcr_vol"] = np.nan
        panel["pcr_oi"] = np.nan
        coverage["pcr_vol"] = 0

    # 两融 —— 市场面板（markets.py，2026-10-17 起）已包含 margin_* 列；
    #        这里只在**旧面板**上补齐，避免 merge 产生 _x/_y 列名冲突。
    if "margin_short" not in panel.columns:
        try:
            mg = build_margin("sse")
            panel = panel.merge(mg, on="date", how="left")
        except Exception as e:  # noqa: BLE001
            print(f"  [warn] 两融数据获取失败：{type(e).__name__}: {e}")
            panel["margin_short"] = np.nan
            panel["margin_long"] = np.nan
    if "margin_short" not in panel.columns:
        panel["margin_short"] = np.nan
        panel["margin_long"] = np.nan
    coverage["margin_short"] = int(panel["margin_short"].notna().sum())

    # ETF —— 市场面板（markets.py）已包含 etf_* 列，这里只在缺失时补齐，
    #        避免 merge 产生 _x/_y 列名冲突。
    etf_cols = ["etf_turnover", "etf_activity", "etf_turnover_ratio", "etf_volume"]
    if etf and "etf_activity" not in panel.columns:
        try:
            e = build_etf(etf)
            panel = panel.merge(e.drop(columns=[c for c in ["source"] if c in e.columns]),
                                on="date", how="left")
        except Exception as ex:  # noqa: BLE001
            print(f"  [warn] ETF {etf} 数据获取失败：{type(ex).__name__}: {ex}")
    for c in etf_cols:
        if c not in panel.columns:
            panel[c] = np.nan
        coverage[c] = int(panel[c].notna().sum())

    # 指数自身的成交量（已在 base 里）→ 加个变化率列便于直接用
    panel["index_volume_chg"] = panel["index_volume"].pct_change()

    panel = panel.sort_values("date").reset_index(drop=True)
    if write:
        out = DATA_DIR / f"probe_{market_key}.csv"
        panel.to_csv(out, index=False)
        print(f"\n探针面板已落盘: {out}  行数={len(panel)}  "
              f"区间 {panel['date'].iloc[0]} ~ {panel['date'].iloc[-1]}")
        print("  外生列有效天数：")
        for k, v in coverage.items():
            print(f"    {k:14s}: {v}/{len(panel)}")
    return panel


if __name__ == "__main__":
    keys = [a for a in sys.argv[1:] if not a.startswith("-")] or ["sse50"]
    long_hist = "--long" in sys.argv
    for k in keys:
        print(f"\n{'='*70}\n构建探针面板：{MARKETS[k].name}"
              f"{'（长历史）' if long_hist else ''}\n{'='*70}")
        build_probe_panel(k, long_history=long_hist)
