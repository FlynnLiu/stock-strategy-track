#!/usr/bin/env python3
"""point-track · A 股涨跌停判定

为什么需要：策略信号是「状态型」的，不看能不能成交。但实盘里
  · 涨停封板时买不进（卖单排不到，或根本没有卖单）
  · 跌停封板时卖不出（同理）
如果回测/模拟仓照旧按收盘价成交，就会凭空赚到那些**根本抢不到板**的收益。

实测（106 只 / 2026-05~11 / 103211 根 30min bar）：
  · 涨停价收盘 1895 根（1.84%），其中同时是买入信号 **1457 根**
  · 跌停价收盘 767 根（0.74%），其中同时是卖出信号 **732 根**
量级足够大，必须处理。

口径说明：
  · 涨跌幅限制按板块：主板 ±10%、创业板/科创板 ±20%、北交所 ±30%
    （ST 股 ±5% 未单独处理 —— 自选池里目前没有 ST 标的；若将来加入需要另行识别）
  · 涨跌停价 = round(昨收 × (1 ± 限制), 2)，与交易所一致（四舍五入到分）
  · 判定用「**收盘价**」而不是最高/最低价：我们的成交模型是**按 bar 收盘价成交**，
    所以只有"收盘时仍封在板上"才真的买不进/卖不出。
    盘中触及涨停但收盘回落 → 收盘价不在板上 → 视为可成交（模型上合理）。
  · 涨停时**可以卖**（有大量买盘），跌停时**可以买**（有大量卖盘）——
    所以只拦「涨停买入」和「跌停卖出」，不拦反向。
"""
from __future__ import annotations

# 容差：涨跌停价保留 2 位小数，数据里的前复权价可能有 3~4 位小数，
# 直接相等容易因为舍入差 1 分而漏判。半分为界，超过即认为不在板上。
TOL = 0.011


# ===== ETF 特例（2026-11-28 加入 ETF 候选池时新增）=====
# 交易所规则：ETF 默认 ±10%，但**跟踪创业板指数、科创板指数的 ETF 为 ±20%**。
# 代码前缀无法完整表达这条规则（同为 159xxx，159992 创新药是 10%、
# 159967 创业板成长是 20%），所以 20% 的深市 ETF 用显式名单。
# ⚠️ 扩充 ETF 池时必须同时检查这个名单；`fetch_etf.py` 会用
#     「实测历史最大单日涨跌」校验并报警，漏加会被发现。
ETF_LIMIT_20 = {
    "159967",   # 创业板成长ETF华夏（跟踪创业板指数）
}
# 588xxx = 科创板 ETF（科创芯片/科创半导体/科创成长…）。
# 注意与 688/689（科创板**股票**）区分：588 是基金，不是股票。
_ETF_KCB_PREFIXES = ("588",)


def is_etf(code: str) -> bool:
    """沪市 5xxxxx / 深市 15xxxx、16xxxx 视为基金/ETF"""
    c = str(code)
    return c.startswith("5") or c.startswith(("15", "16"))


def limit_pct(code: str) -> float:
    """按板块返回涨跌幅限制（0.10 / 0.20 / 0.30）"""
    c = str(code)
    # ETF 规则必须在股票前缀判断**之前** —— 588 以 5 开头，会落到"沪深主板"。
    if c.startswith(_ETF_KCB_PREFIXES) or c in ETF_LIMIT_20:
        return 0.20
    if c.startswith(("688", "689")):        # 科创板
        return 0.20
    if c.startswith(("300", "301")):        # 创业板（含注册制）
        return 0.20
    if c.startswith(("8", "4", "9")):       # 北交所（4xx/8xx）、老三板 9xx
        return 0.30
    return 0.10                              # 沪深主板（含多数 ETF）


def limit_prices(prev_close: float | None, code: str) -> tuple[float | None, float | None]:
    """→ (涨停价, 跌停价)，昨收缺失时返回 (None, None)"""
    if not prev_close or prev_close <= 0:
        return None, None
    p = limit_pct(code)
    up = round(prev_close * (1 + p), 2)
    dn = round(prev_close * (1 - p), 2)
    return up, dn


def at_limit_up(close: float, up: float | None) -> bool:
    return up is not None and close >= up - TOL


def at_limit_dn(close: float, dn: float | None) -> bool:
    return dn is not None and close <= dn + TOL
