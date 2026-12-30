#!/usr/bin/env python3
"""point-track · ETF/基金份额折算修正（2026-11-28）

## 为什么需要（这是把 ETF 并入主池的**前置条件**）

ETF 会做「份额折算」（把净值归一，份额按比例增加，价格同步除以比例）。
实测 2026-05~11：

| 代码 | 名称 | 折算日 | 比例 | 不复权时的假跌幅 |
|---|---|---|---|---|
| 588200 | 科创芯片ETF嘉实 | 2026-07-21 | ×3.048 | **−61.9%** |
| 588170 | 科创半导体ETF华夏 | 2026-07-06 | ×2.967 | **−66.7%** |
| 588020 | 科创成长ETF易方达 | 2026-07-09 | ×2.952 | **−64.3%** |

**新浪 30min 不复权；腾讯 `qfq` 对基金也不修正**（只对股票有效）。
不修的后果：

- 回测：折算日被当暴跌 → 持仓被假止损扫出，收益完全失真
- **实盘更危险**：service 每轮重算指标，折算日附近 MA5/MACD 全错，
  会凭空产生买卖信号
- 窗口是最近 1023 根 30min（≈6 个月），2026-07 的折算**就在窗口内**

## 🔴 比例必须用「盘中 bar 边界」算，不能用日线边界

这是 2026-11-28 踩到的第二个坑。两种算法结果差 16%：

| 算法 | 588200 算出的比例 | 后果 |
|---|---|---|
| 日线边界（前一日收盘 ÷ 当日收盘） | 2.623 | 折算当天的**真实涨跌被抹平**（变成 0%），30min 残留 −14% 跳变 |
| **盘中 bar 边界（前日末根 ÷ 当日首根）** | **3.048** | 正确：折算日仍保留真实涨跌 |

原因：折算当日的日线收盘 = 新基准 × (1+当日真实涨跌)，把它当分母会把涨跌算进比例里。
盘中 bar 边界跨的是**隔夜**，隔夜不交易，所以比值接近纯比例。

→ 所以本模块**必须拿到盘中数据**（30min 或 60min）才能算准。

## 只需要修 `daily`，m30/m60 会自动跟着对

`fetch_kline.align_m30` 的算法是「逐日 factor = 日线收盘 ÷ 当日 30min 最后收盘」，
再把 factor 乘到当天所有 30min 上。

因为 daily 已修正成前复权、而 m30 还是原始价，所以折算之前的那些日子
factor ≈ 1/ratio → m30 自动被拉回前复权口径。

**因此本模块只管 daily，调用方随后照常跑 align_m30 即可。**

## 用法

    from split_fix import fix_daily
    daily, applied = fix_daily(code, daily, ref=intraday_bars)
    m30 = align_m30(daily, m30)      # 自动带上修正

`ref` 传 30min 或 60min 任一种（优先 30min，覆盖更细）。
传 None 时退回日线边界（精度略差，仅作兜底）。
"""
from __future__ import annotations

# 检测阈值：单日变动超出该证券涨跌幅限制的这个倍数，就认定为折算。
# 1.6 倍留足余量（20% 限制 → 32% 阈值；10% 限制 → 16% 阈值）。
SPLIT_TOL = 1.6

# 合理比例区间：1:1.2 ~ 1:10。小于 1.2 基本是数据噪声。
RATIO_MIN, RATIO_MAX = 1.2, 10.0


def _limit_pct(code: str) -> float:
    """轻量实现，避免 import 环（core.limits 与本模块同级）"""
    c = str(code)
    if c.startswith("588") or c in ("159967",):
        return 0.20
    if c.startswith(("688", "689", "300", "301")):
        return 0.20
    if c.startswith(("8", "4", "9")):
        return 0.30
    return 0.10


def is_fund(code: str) -> bool:
    """沪市 5xxxxx / 深市 15xxxx、16xxxx 视为基金/ETF"""
    c = str(code)
    return c.startswith("5") or c.startswith(("15", "16"))


def detect_split_dates(daily: list[dict], code: str = "") -> list[str]:
    """→ 折算日列表（该日为折算后第一根）

    判据：单日变动超出涨跌幅限制的 1.6 倍 —— 正常交易不可能达到。
    """
    if not daily:
        return []
    thr = _limit_pct(code) * SPLIT_TOL
    out = []
    for i in range(1, len(daily)):
        c0 = daily[i - 1].get("close")
        c1 = daily[i].get("close")
        if not c0 or c0 <= 0 or not c1 or c1 <= 0:
            continue
        if abs(c1 / c0 - 1) > thr:
            d = daily[i].get("date")
            if d:
                out.append(d)
    return out


def ratio_from_bars(ref: list[dict], split_date: str) -> float | None:
    """盘中 bar 边界算比例：折算日之前最后一根 ÷ 折算日第一根"""
    before = [b for b in ref if (b.get("date") or b.get("dt", "")[:10]) < split_date]
    after = [b for b in ref if (b.get("date") or b.get("dt", "")[:10]) >= split_date]
    if not before or not after:
        return None
    c0 = before[-1].get("close")
    c1 = after[0].get("close")
    if not c0 or not c1 or c0 <= 0 or c1 <= 0:
        return None
    r = c0 / c1
    return r if RATIO_MIN < r < RATIO_MAX else None


def ratio_from_daily(daily: list[dict], split_date: str) -> float | None:
    """日线边界算比例（兜底；会吃掉折算当天的真实涨跌，精度差 16%）"""
    idx = next((i for i, b in enumerate(daily) if b.get("date") == split_date), None)
    if idx is None or idx == 0:
        return None
    c0 = daily[idx - 1].get("close")
    c1 = daily[idx].get("close")
    if not c0 or not c1 or c0 <= 0 or c1 <= 0:
        return None
    r = c0 / c1
    return r if RATIO_MIN < r < RATIO_MAX else None


def fix_daily(code: str, daily: list[dict],
              ref: list[dict] | None = None) -> tuple[list[dict], list[list]]:
    """修正 daily 的份额折算 → (daily, [[折算日, 比例], ...])

    `ref`：盘中 bar（30min 优先）。给了就用 bar 边界算比例（准确）；
           不给则退回日线边界（兜底，会吃掉折算当天真实涨跌）。

    ⚠️ 只处理基金/ETF。个股的除权由腾讯 qfq 处理，不在这里做 ——
       个股若出现超限跳变那是数据错误，不该被"修"成正常值。
    """
    if not daily or not is_fund(code):
        return daily, []
    dates = detect_split_dates(daily, code)
    if not dates:
        return daily, []

    applied: list[list] = []
    for sd in dates:
        r = (ratio_from_bars(ref, sd) if ref else None) or ratio_from_daily(daily, sd)
        if r:
            applied.append([sd, round(r, 5)])
    if not applied:
        return daily, []

    # 折算日之前的所有 bar 价格**除以**比例（老基准 → 新基准）
    # ⚠️ 方向极易搞错：写成"乘"会造出 +200% 级假暴涨（2026-11-28 踩过）
    out = []
    for b in daily:
        d = b.get("date") or ""
        f = 1.0
        for sd, r in applied:
            if d < sd:
                f /= r
        if abs(f - 1.0) > 1e-12:
            nb = dict(b)
            for k in ("open", "high", "low", "close"):
                if nb.get(k) is not None:
                    nb[k] = nb[k] * f
            out.append(nb)
        else:
            out.append(dict(b))
    return out, applied
