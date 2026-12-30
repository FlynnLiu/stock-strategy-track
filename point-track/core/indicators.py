#!/usr/bin/env python3
"""point-track · 技术指标（纯 Python，无 pandas 依赖）

为什么不用 stockstats/pandas：
  回测要跑 10 只 × 1000+ 根 30 分钟线 × 多套参数网格，纯 list 计算更快且无版本漂移；
  且本项目其它模块已数次因 pandas 版本差异踩坑。

约定：
  所有函数输入「升序」序列（index 0 = 最早），返回等长列表；
  数据不足的位置返回 None（不插值、不填充）。
"""
from __future__ import annotations


def sma(vals: list[float], n: int) -> list[float | None]:
    """简单移动平均"""
    out: list[float | None] = [None] * len(vals)
    s = 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def sma_skip(vals: list, n: int) -> list[float | None]:
    """允许序列前段为 None 的 SMA（窗口内必须全有效才输出）。

    MACD 的 DIF/DEA 前 25 根是 None，直接喂 sma() 会抛 TypeError；
    这里用于「MACD 自身的 MA5/MA20」——即对指标值再取均线。
    """
    out: list[float | None] = [None] * len(vals)
    if n <= 0:
        return out
    for i in range(n - 1, len(vals)):
        seg = vals[i - n + 1: i + 1]
        if any(v is None for v in seg):
            continue
        out[i] = sum(seg) / n
    return out


def ema(vals: list[float], n: int) -> list[float | None]:
    """指数移动平均。首值用前 n 个的均值做种子（与通达信一致）。"""
    out: list[float | None] = [None] * len(vals)
    if len(vals) < n:
        return out
    k = 2.0 / (n + 1)
    seed = sum(vals[:n]) / n
    out[n - 1] = seed
    prev = seed
    for i in range(n, len(vals)):
        prev = vals[i] * k + prev * (1 - k)
        out[i] = prev
    return out


def macd(vals: list[float], fast: int = 12, slow: int = 26, signal: int = 9
         ) -> tuple[list, list, list]:
    """MACD → (DIF, DEA, HIST)。HIST = 2*(DIF-DEA)，与国内行情软件口径一致。"""
    ef, es = ema(vals, fast), ema(vals, slow)
    dif: list[float | None] = [None] * len(vals)
    for i in range(len(vals)):
        if ef[i] is not None and es[i] is not None:
            dif[i] = ef[i] - es[i]
    # DEA = DIF 的 EMA；DIF 前段为 None，需从首个有效值起算
    start = next((i for i, v in enumerate(dif) if v is not None), None)
    dea: list[float | None] = [None] * len(vals)
    if start is not None:
        sub = [v for v in dif[start:] if v is not None]
        if len(sub) >= signal:
            e = ema(sub, signal)
            for j, v in enumerate(e):
                dea[start + j] = v
    hist: list[float | None] = [
        (2 * (dif[i] - dea[i])) if (dif[i] is not None and dea[i] is not None) else None
        for i in range(len(vals))
    ]
    return dif, dea, hist


def kdj(high: list[float], low: list[float], close: list[float],
        n: int = 9, k_n: int = 3, d_n: int = 3) -> tuple[list, list, list]:
    """KDJ → (K, D, J)。RSV 用 n 日最高/最低，K/D 为 SMA 平滑（国内口径）。"""
    L = len(close)
    K: list[float | None] = [None] * L
    D: list[float | None] = [None] * L
    J: list[float | None] = [None] * L
    k_prev = d_prev = 50.0
    for i in range(L):
        if i < n - 1:
            continue
        hh = max(high[i - n + 1: i + 1])
        ll = min(low[i - n + 1: i + 1])
        rsv = 50.0 if hh == ll else (close[i] - ll) / (hh - ll) * 100
        k_prev = (k_n - 1) / k_n * k_prev + 1 / k_n * rsv
        d_prev = (d_n - 1) / d_n * d_prev + 1 / d_n * k_prev
        K[i], D[i], J[i] = k_prev, d_prev, 3 * k_prev - 2 * d_prev
    return K, D, J


def rsi(vals: list[float], n: int = 6) -> list[float | None]:
    """RSI（SMA 平滑口径，与通达信一致）"""
    L = len(vals)
    out: list[float | None] = [None] * L
    if L <= n:
        return out
    gain = loss = 0.0
    for i in range(1, n + 1):
        d = vals[i] - vals[i - 1]
        gain += max(d, 0.0)
        loss += max(-d, 0.0)
    ag, al = gain / n, loss / n
    out[n] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    for i in range(n + 1, L):
        d = vals[i] - vals[i - 1]
        ag = (ag * (n - 1) + max(d, 0.0)) / n
        al = (al * (n - 1) + max(-d, 0.0)) / n
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def cross_up(a: list, b: list, i: int) -> bool:
    """a 在 i 处上穿 b"""
    if i < 1 or None in (a[i], b[i], a[i - 1], b[i - 1]):
        return False
    return a[i - 1] <= b[i - 1] and a[i] > b[i]


def cross_dn(a: list, b: list, i: int) -> bool:
    """a 在 i 处下穿 b"""
    if i < 1 or None in (a[i], b[i], a[i - 1], b[i - 1]):
        return False
    return a[i - 1] >= b[i - 1] and a[i] < b[i]


def slope(vals: list, i: int, look: int = 1) -> float | None:
    """i 处的斜率（相对 look 根之前），供 MA 走平/向上判断"""
    j = i - look
    if j < 0 or vals[i] is None or vals[j] is None:
        return None
    return vals[i] - vals[j]


def atr(high: list[float], low: list[float], close: list[float], n: int = 14
        ) -> list[float | None]:
    """ATR（真实波幅均值，Wilder 平滑）"""
    L = len(close)
    out: list[float | None] = [None] * L
    if L <= n:
        return out
    trs = [high[0] - low[0]]
    for i in range(1, L):
        tr = max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))
        trs.append(tr)
    a = sum(trs[1:n + 1]) / n
    out[n] = a
    for i in range(n + 1, L):
        a = (a * (n - 1) + trs[i]) / n
        out[i] = a
    return out


def boll(vals: list[float], n: int = 20, k: float = 2.0
         ) -> tuple[list, list, list, list]:
    """布林带 → (中轨, 上轨, 下轨, 带宽%)。带宽 = (上-下)/中轨"""
    mid = sma(vals, n)
    L = len(vals)
    up: list[float | None] = [None] * L
    dn: list[float | None] = [None] * L
    width: list[float | None] = [None] * L
    for i in range(L):
        if i < n - 1 or mid[i] is None:
            continue
        seg = vals[i - n + 1: i + 1]
        m = mid[i]
        var = sum((v - m) ** 2 for v in seg) / n
        sd = var ** 0.5
        up[i], dn[i] = m + k * sd, m - k * sd
        width[i] = (up[i] - dn[i]) / m * 100 if m else None
    return mid, up, dn, width


def highest(vals: list[float], n: int) -> list[float | None]:
    """滚动最高（含当前）"""
    out: list[float | None] = [None] * len(vals)
    for i in range(len(vals)):
        if i >= n - 1:
            out[i] = max(vals[i - n + 1: i + 1])
    return out


def lowest(vals: list[float], n: int) -> list[float | None]:
    """滚动最低（含当前）"""
    out: list[float | None] = [None] * len(vals)
    for i in range(len(vals)):
        if i >= n - 1:
            out[i] = min(vals[i - n + 1: i + 1])
    return out


def streak(flags: list[bool]) -> list[int]:
    """连续为真的根数（用于连阳/连阴）"""
    out = [0] * len(flags)
    c = 0
    for i, f in enumerate(flags):
        c = c + 1 if f else 0
        out[i] = c
    return out
