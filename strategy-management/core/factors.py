# -*- coding: utf-8 -*-
"""
core/factors.py —— 因子计算注册表
==================================

每个因子 = 从面板（DataFrame，一行一交易日）派生出的一个 Series。
因子之间可以互相引用（`source` 指向另一个因子的 name），形成计算链，
例如：iv_ratio → 滚动回归残差 → 滚动分位。

所有计算都**只用截至当日的信息**（rolling 窗口右端对齐当日），
因此不会有前视偏差；这也是回测可信的前提。

新增因子只需写一个 `@register("my_kind")` 函数并签名 `(df, spec) -> Series`。
"""

from __future__ import annotations

from typing import Callable

import numpy as np
import pandas as pd

from .spec import FactorSpec

#: 因子计算函数注册表：kind -> fn(df, spec) -> Series
REGISTRY: dict[str, Callable[[pd.DataFrame, FactorSpec], pd.Series]] = {}

#: 不依赖 `source` 的因子类型（它们从 params 里取列名，例如 ATR 需要高/低/收三列）
SOURCE_FREE_KINDS: set[str] = {"atr"}


def register(kind: str):
    def deco(fn):
        REGISTRY[kind] = fn
        return fn

    return deco


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------
def _min_periods(window: int, params: dict) -> int:
    """
    滚动窗口的最少有效样本数。

    默认 max(10, window//3)，但**必须不超过 window**（否则 pandas 直接报错），
    因此对小窗口（如 MA5）会被收敛到 window 本身。
    """
    mp = int(params.get("min_periods", max(10, window // 3)))
    return max(2, min(mp, window))


def _fetch(df: pd.DataFrame, name: str) -> pd.Series:
    if name not in df.columns:
        raise KeyError(f"因子依赖的列不存在：{name}（已计算列：{list(df.columns)[:20]}…）")
    return df[name].astype(float)


# --------------------------------------------------------------------------
# 基础
# --------------------------------------------------------------------------
@register("raw")
def _raw(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    """直接取面板列（不做任何加工）。"""
    s = _fetch(df, spec.source)
    lag = int(spec.params.get("lag", 0))
    return s.shift(lag) if lag else s


@register("pct_change")
def _pct_change(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    s = _fetch(df, spec.source)
    n = int(spec.params.get("periods", 1))
    return s.pct_change(n)


@register("diff")
def _diff(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    s = _fetch(df, spec.source)
    n = int(spec.params.get("periods", 1))
    return s.diff(n)


@register("spread")
def _spread(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    """两列之差：source − params.on（或比值，见 ratio）。"""
    a = _fetch(df, spec.source)
    b = _fetch(df, spec.params["on"])
    return a - b


@register("ratio")
def _ratio(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    a = _fetch(df, spec.source)
    b = _fetch(df, spec.params["on"])
    return a / b.replace(0, np.nan)


# --------------------------------------------------------------------------
# 滚动统计
# --------------------------------------------------------------------------
@register("rolling_mean")
def _rolling_mean(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    w = spec.window()
    return _fetch(df, spec.source).rolling(w, min_periods=_min_periods(w, spec.params)).mean()


@register("rolling_std")
def _rolling_std(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    w = spec.window()
    return _fetch(df, spec.source).rolling(w, min_periods=_min_periods(w, spec.params)).std(ddof=0)


@register("rolling_max")
def _rolling_max(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    """滚动最大值（右端对齐当日，含当日）。

    ★ 主要用途：把「连续 N 日都低于阈值」这类**有状态**的条件
    改写成**无状态**的阈值条件 ——

        连续 N 日  x < T    ⟺    近 N 日最大 x < T    ⟺  rolling_max(x, N) < T

    两个方向都成立（「连续 N 日 > T」⟺ `rolling_min(x, N) > T`）。

    意义：引擎的 `generate_positions` 是**逐日状态机**（也是回测慢的根源）。
    用这个改写，确认型条件不必进状态机，仍可走 `kit` 的向量化内核；
    正式策略也只需多一个因子，不必给引擎加新语义。
    """
    w = spec.window()
    return _fetch(df, spec.source).rolling(w, min_periods=_min_periods(w, spec.params)).max()


@register("rolling_min")
def _rolling_min(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    """滚动最小值（右端对齐当日，含当日）。用途见 `rolling_max`。"""
    w = spec.window()
    return _fetch(df, spec.source).rolling(w, min_periods=_min_periods(w, spec.params)).min()


@register("rolling_vol")
def _rolling_vol(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    """滚动年化波动率（基于日收益率）。params: window, annual=252。"""
    w = spec.window()
    ann = float(spec.params.get("annual", 252))
    s = _fetch(df, spec.source)
    r = s.pct_change() if spec.params.get("is_price", True) else s
    return r.rolling(w, min_periods=_min_periods(w, spec.params)).std(ddof=0) * np.sqrt(ann)


@register("rolling_pct")
def _rolling_pct(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    """
    滚动百分位排名：窗口内 <= 当前值的观测占比，取值 (0, 1]。
    分位越大 = 当前值在近 window 日内越高。

    注意：包含当日自身，因此最小取值不是 0 —— 与主流行情软件口径一致。
    """
    w = spec.window()
    return rolling_percentile(_fetch(df, spec.source), w, _min_periods(w, spec.params))


@register("rolling_zscore")
def _rolling_zscore(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    """滚动标准化：(x − 窗口均值) / 窗口标准差。"""
    w = spec.window()
    mp = _min_periods(w, spec.params)
    s = _fetch(df, spec.source)
    m = s.rolling(w, min_periods=mp).mean()
    sd = s.rolling(w, min_periods=mp).std(ddof=0)
    return (s - m) / sd.replace(0, np.nan)


@register("ma_ratio")
def _ma_ratio(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    """相对均线偏离：x / MA(window) − 1。常用于趋势类信号。"""
    w = spec.window()
    s = _fetch(df, spec.source)
    ma = s.rolling(w, min_periods=_min_periods(w, spec.params)).mean()
    return s / ma.replace(0, np.nan) - 1.0


@register("ewm")
def _ewm(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    span = int(spec.params.get("span", spec.window(20)))
    return _fetch(df, spec.source).ewm(span=span, adjust=False).mean()


# --------------------------------------------------------------------------
# 技术指标（经典指标，可直接复用）
# --------------------------------------------------------------------------
@register("atr")
def _atr(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    """
    平均真实波幅 ATR（Wilder 口径），默认输出**相对值** ATR/收盘价，
    便于跨指数、跨价位比较。

    params:
        window  周期，默认 14
        high/low/close  三列列名，默认 index_high / index_low / index_close
        relative 是否除以收盘价，默认 True
    """
    w = spec.window(14)
    p = spec.params
    hi = _fetch(df, p.get("high", "index_high"))
    lo = _fetch(df, p.get("low", "index_low"))
    cl = _fetch(df, p.get("close", "index_close"))
    pc = cl.shift(1)
    tr = pd.concat([(hi - lo).abs(), (hi - pc).abs(), (lo - pc).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1.0 / w, adjust=False, min_periods=w).mean()
    if p.get("relative", True):
        return atr / cl.replace(0, np.nan)
    return atr


@register("macd")
def _macd(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    """
    MACD。默认输出**柱状值**（DIF − DEA）；也可取 dif / dea 本身。

    params:
        fast   默认 12
        slow   默认 26
        signal 默认 9
        out    "hist"（默认，= DIF−DEA）| "dif" | "dea"
        norm   是否按价格归一化（除以收盘价），默认 True —— 使不同指数可比
    """
    p = spec.params
    fast = int(p.get("fast", 12))
    slow = int(p.get("slow", 26))
    sig = int(p.get("signal", 9))
    s = _fetch(df, spec.source)
    dif = s.ewm(span=fast, adjust=False).mean() - s.ewm(span=slow, adjust=False).mean()
    dea = dif.ewm(span=sig, adjust=False).mean()
    out = p.get("out", "hist")
    v = {"hist": dif - dea, "dif": dif, "dea": dea}.get(out, dif - dea)
    if p.get("norm", True):
        v = v / s.replace(0, np.nan)
    return v


@register("rsi")
def _rsi(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    """
    相对强弱指标 RSI（Wilder 平滑），取值 0~100。

    params: window（默认 14，常取 6/14/24）
    """
    w = spec.window(14)
    s = _fetch(df, spec.source)
    d = s.diff()
    up = d.clip(lower=0.0)
    dn = (-d).clip(lower=0.0)
    au = up.ewm(alpha=1.0 / w, adjust=False, min_periods=w).mean()
    ad = dn.ewm(alpha=1.0 / w, adjust=False, min_periods=w).mean()
    rs = au / ad.replace(0, np.nan)
    return 100.0 - 100.0 / (1.0 + rs)


@register("drawdown")
def _drawdown(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    """
    当前回撤（相对历史高点的跌幅，负值），可配合 params.window 限制回看窗口
    （不设 window 则用扩展窗口，即历史最高点）。
    """
    s = _fetch(df, spec.source)
    w = spec.params.get("window")
    peak = s.rolling(int(w), min_periods=1).max() if w else s.cummax()
    return s / peak.replace(0, np.nan) - 1.0


# --------------------------------------------------------------------------
# 滚动回归
# --------------------------------------------------------------------------
@register("rolling_residual")
def _rolling_residual(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    """
    滚动 OLS 残差：y_t = a + b·x_t + e_t，只用截至 t 的 window 个观测拟合，返回 e_t。
    用途：把 y 里「与 x 共动」的部分剔除，得到 y 中独立的信息（"纯化"）。
    """
    w = spec.window()
    return rolling_residual(
        _fetch(df, spec.source), _fetch(df, spec.params["on"]), w, _min_periods(w, spec.params)
    )


@register("rolling_beta")
def _rolling_beta(df: pd.DataFrame, spec: FactorSpec) -> pd.Series:
    """滚动 OLS 斜率 b（= Cov(x,y)/Var(x)），衡量 y 对 x 的敏感度。"""
    w = spec.window()
    return rolling_beta(
        _fetch(df, spec.source), _fetch(df, spec.params["on"]), w, _min_periods(w, spec.params)
    )


# --------------------------------------------------------------------------
# 底层数值实现（逐点，右端对齐当日，无前视）
# --------------------------------------------------------------------------
def _window_slice(arr: np.ndarray, i: int, window: int):
    lo = i - window + 1
    if lo < 0:
        return None
    return arr[lo : i + 1]


def rolling_percentile(s: pd.Series, window: int, min_periods: int | None = None) -> pd.Series:
    mp = min_periods if min_periods is not None else max(10, window // 3)
    v = s.to_numpy(dtype=float)
    n = len(v)
    out = np.full(n, np.nan)
    for i in range(n):
        w = _window_slice(v, i, window)
        if w is None:
            continue
        w = w[np.isfinite(w)]
        if len(w) < mp or not np.isfinite(v[i]):
            continue
        out[i] = float((w <= v[i]).sum()) / len(w)
    return pd.Series(out, index=s.index)


def rolling_residual(y: pd.Series, x: pd.Series, window: int, min_periods: int | None = None) -> pd.Series:
    mp = min_periods if min_periods is not None else max(10, window // 3)
    yy = y.to_numpy(dtype=float)
    xx = x.to_numpy(dtype=float)
    n = len(yy)
    out = np.full(n, np.nan)
    for i in range(n):
        lo = i - window + 1
        if lo < 0:
            continue
        ys, xs = yy[lo : i + 1], xx[lo : i + 1]
        m = np.isfinite(ys) & np.isfinite(xs)
        if m.sum() < mp:
            continue
        ys, xs = ys[m], xs[m]
        vx = xs.var()
        if vx < 1e-12:
            out[i] = ys[-1] - ys.mean()
            continue
        b = np.cov(xs, ys, ddof=0)[0, 1] / vx
        a = ys.mean() - b * xs.mean()
        out[i] = ys[-1] - (a + b * xs[-1])
    return pd.Series(out, index=y.index)


def rolling_beta(y: pd.Series, x: pd.Series, window: int, min_periods: int | None = None) -> pd.Series:
    mp = min_periods if min_periods is not None else max(10, window // 3)
    yy = y.to_numpy(dtype=float)
    xx = x.to_numpy(dtype=float)
    n = len(yy)
    out = np.full(n, np.nan)
    for i in range(n):
        lo = i - window + 1
        if lo < 0:
            continue
        ys, xs = yy[lo : i + 1], xx[lo : i + 1]
        m = np.isfinite(ys) & np.isfinite(xs)
        if m.sum() < mp:
            continue
        ys, xs = ys[m], xs[m]
        vx = xs.var()
        if vx < 1e-12:
            continue
        out[i] = np.cov(xs, ys, ddof=0)[0, 1] / vx
    return pd.Series(out, index=y.index)


# --------------------------------------------------------------------------
# 批量计算
# --------------------------------------------------------------------------
def compute_factors(panel: pd.DataFrame, specs: list[FactorSpec]) -> pd.DataFrame:
    """
    按依赖顺序计算全部因子，返回**只含因子列**的 DataFrame（index 与 panel 对齐）。

    支持因子引用因子：反复扫描直到没有新的可算因子为止；
    若最终仍有无法解析的因子，说明配置里存在循环依赖或引用了不存在的列，抛错。
    """
    df = panel.reset_index(drop=True)
    ctx = df.copy()          # 计算上下文：面板列 + 已算出的因子
    pending = list(specs)
    done: dict[str, pd.Series] = {}

    while pending:
        progressed = False
        still: list[FactorSpec] = []
        for spec in pending:
            if (spec.source == spec.name
                    and spec.kind not in SOURCE_FREE_KINDS
                    and spec.kind != "raw"):
                raise ValueError(
                    f"因子 {spec.name}（kind={spec.kind}）的 source 与 name 相同，形成自引用 —— "
                    f"请显式指定 source（例如 \"source\": \"index_close\"）"
                )
            try:
                series = REGISTRY[spec.kind](ctx, spec)
            except KeyError as e:
                # 依赖尚未算出（可能是"因子引用因子"还没轮到），留到下一轮
                if spec.source in {p.name for p in pending} or spec.params.get("on") in {
                    p.name for p in pending
                }:
                    still.append(spec)
                    continue
                raise KeyError(f"因子 {spec.name} 计算失败：{e}") from e
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(f"因子 {spec.name}（kind={spec.kind}）计算失败：{e}") from e
            ctx[spec.name] = series
            done[spec.name] = series
            progressed = True
        if not progressed and still:
            names = [s.name for s in still]
            raise RuntimeError(f"因子存在循环依赖或无法解析：{names}")
        pending = still

    return pd.DataFrame(done, index=df.index) if done else pd.DataFrame(index=df.index)


def list_kinds() -> list[str]:
    """列出全部已注册的因子类型（供文档/CLI 展示）。"""
    return sorted(REGISTRY)


def expand_dependencies(picked: list[FactorSpec],
                        pool: list[FactorSpec]) -> list[FactorSpec]:
    """
    从 `pool` 里补齐 `picked` 所依赖的中间因子。

    场景：探针常常只挑几个因子做实验，但例如 `ma5_20` 依赖 `ma5`/`ma20`，
    直接传子集会在计算时因缺列而报错。本函数按 source / params.on 递归补齐。

    返回：picked + 补齐的依赖（保持 pool 中定义的顺序，避免依赖倒序）。
    """
    by_name = {f.name: f for f in pool}
    needed: set[str] = set()
    frontier = list(picked)
    have = {f.name for f in picked}
    while frontier:
        f = frontier.pop()
        deps = [f.source] + ([f.params.get("on")] if f.params.get("on") else [])
        for d in deps:
            if d and d not in have and d in by_name and d not in needed:
                needed.add(d)
                frontier.append(by_name[d])
    # 保持 pool 顺序 + picked 原有的顺序
    out = [f for f in pool if f.name in needed]
    merged = {f.name: f for f in out}
    for f in picked:
        merged[f.name] = f
    order = [f.name for f in pool if f.name in merged]
    order += [f.name for f in picked if f.name not in order]
    return [merged[n] for n in dict.fromkeys(order)]
