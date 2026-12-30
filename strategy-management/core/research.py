# -*- coding: utf-8 -*-
"""
core/research.py —— 参数扫描与稳健性检验
=========================================

两个工具，配套使用：

1. `param_grid`   全参数网格搜索 → 找出"全期最优"
2. `walk_forward` 分期 / 敏感性检验 → 判断这个"最优"是不是过拟合

**方法论提醒**：网格搜索的结果几乎总能在样本内找到更漂亮的数字，
因此任何来自 `param_grid` 的"最优"都必须经过 `walk_forward` 检验后才能采用。
本框架里的真实教训：某策略的 120 日窗口与 40 日最大持仓都是网格最优，
但分期检验显示前者在子区间年化为负、后者的全部增益来自单次事件，均被否决。

参数路径约定（用于 `param_grid`）
---------------------------------
    "execution.price"                  顶层字段直写
    "backtest.start"
    "conflict.mode"
    "max_hold.days"
    "factor:<因子名>:window"            写 params["window"]
    "factor:<因子名>:params:<键>"        写 params[键]
    "factor:<因子名>:kind"
    "rule:<规则名>:threshold"           写该规则第一个条件的阈值
    "rule:<规则名>:target_position"
"""

from __future__ import annotations

import copy
import itertools
from dataclasses import replace

import numpy as np
import pandas as pd

from .engine import RunResult, run
from .spec import StrategySpec


# --------------------------------------------------------------------------
# 参数覆写
# --------------------------------------------------------------------------
def _find_factor(spec: StrategySpec, name: str):
    for f in spec.factors:
        if f.name == name:
            return f
    raise KeyError(f"未找到因子：{name}")


def _find_rule(spec: StrategySpec, key: str):
    for r in spec.rules:
        if r.key == key:
            return r
    raise KeyError(f"未找到规则：{key}")


def set_param(spec: StrategySpec, path: str, value) -> StrategySpec:
    """
    返回**新的** spec（深拷贝），把 path 指向的参数设为 value。

    支持三类路径：
        "factor:<名>:params:<键>" / "factor:<名>:window"   因子参数
        "rule:<名>:threshold"                              规则参数
        "backtest.start" / "execution.price" / "max_hold.days"  嵌套字段（点号）
    """
    s = copy.deepcopy(spec)
    parts = path.split(":")

    if parts[0] == "factor":
        f = _find_factor(s, parts[1])
        if len(parts) == 3:
            setattr(f, parts[2], value)
        elif len(parts) == 4 and parts[2] == "params":
            f.params[parts[3]] = value
        else:
            raise ValueError(f"无法解析参数路径：{path}")
        return s

    if parts[0] == "rule":
        r = _find_rule(s, parts[1])
        if parts[2] == "threshold":
            if not r.conditions:
                raise ValueError(f"规则 {r.key} 没有条件，无法设置 threshold")
            r.conditions[0].threshold = value
        elif parts[2] == "threshold2":
            r.conditions[1].threshold = value
        else:
            setattr(r, parts[2], value)
        return s

    # 嵌套字段：按点号逐层下钻
    segs = path.split(".")
    obj = s
    for p in segs[:-1]:
        if not hasattr(obj, p):
            raise KeyError(f"参数路径不存在：{path}（在 {type(obj).__name__} 上找不到 {p}）")
        obj = getattr(obj, p)
    if not hasattr(obj, segs[-1]):
        raise KeyError(f"参数路径不存在：{path}（在 {type(obj).__name__} 上找不到 {segs[-1]}）")
    setattr(obj, segs[-1], value)
    return s


def build_variants(spec: StrategySpec, grid: dict[str, list]) -> list[tuple[dict, StrategySpec]]:
    """把 {路径: 候选值列表} 展开成全部组合。"""
    keys = list(grid)
    out = []
    for combo in itertools.product(*[grid[k] for k in keys]):
        assignment = dict(zip(keys, combo))
        s = spec
        for k, v in assignment.items():
            s = set_param(s, k, v)
        out.append((assignment, s))
    return out


# --------------------------------------------------------------------------
# 网格搜索
# --------------------------------------------------------------------------
def param_grid(panel: pd.DataFrame, spec: StrategySpec, grid: dict[str, list],
               base_overrides: dict | None = None, verbose: bool = True) -> pd.DataFrame:
    """
    遍历参数网格，返回每组的绩效（按年化收益降序）。

    base_overrides: 对所有组合都生效的固定覆写（例如统一改回测区间）。
    """
    variants = build_variants(spec, grid)
    if base_overrides:
        variants = [
            (a, set_param_fixed(s, base_overrides)) for a, s in variants
        ]
    rows = []
    for i, (assign, s) in enumerate(variants, 1):
        try:
            res = run(panel, s)
        except Exception as e:  # noqa: BLE001
            if verbose:
                print(f"  [{i}/{len(variants)}] 失败 {assign}: {e}")
            continue
        m = res.metrics
        row = dict(assign)
        row.update({
            "累计收益": m.get("累计收益"),
            "年化收益": m.get("年化收益"),
            "最大回撤": m.get("最大回撤"),
            "夏普": m.get("夏普比率"),
            "卡玛": m.get("卡玛比率"),
            "持仓占比": m.get("持仓天数占比"),
            "换手": m.get("换手次数"),
            "事件数": int(len(res.events)),
        })
        rows.append(row)
        if verbose and i % 24 == 0:
            print(f"  [{i}/{len(variants)}] …")
    df = pd.DataFrame(rows)
    return df.sort_values("年化收益", ascending=False).reset_index(drop=True)


def set_param_fixed(spec: StrategySpec, overrides: dict) -> StrategySpec:
    for k, v in overrides.items():
        spec = set_param(spec, k, v)
    return spec


def summarize(df: pd.DataFrame, by: str, metric: str = "年化收益") -> pd.DataFrame:
    """按某个参数维度汇总均值/最优/标准差 —— 用于判断该维度是否真的有区分度。"""
    return df.groupby(by)[metric].agg(["mean", "max", "std", "count"]).round(4)


# --------------------------------------------------------------------------
# 稳健性检验
# --------------------------------------------------------------------------
def walk_forward(panel: pd.DataFrame, spec: StrategySpec,
                 splits: list[tuple[str, str]],
                 candidates: dict[str, StrategySpec] | None = None) -> pd.DataFrame:
    """
    分期检验：把（若干）候选配置分别在全期与各子区间上跑，输出对照表。

    splits: [("2023-04-26","2024-12-31"), ("2025-01-01","2026-10-09")]
    candidates: {名称: spec}；为空时只检验传入的 spec 自身。
    """
    cands = candidates or {spec.name: spec}
    rows = []
    for name, s in cands.items():
        res = run(panel, s)
        rec = {"配置": name, "全期年化": res.metrics.get("年化收益"),
               "全期累计": res.metrics.get("累计收益"),
               "全期回撤": res.metrics.get("最大回撤"),
               "夏普": res.metrics.get("夏普比率"),
               "换手": res.metrics.get("换手次数")}
        for i, (a, b) in enumerate(splits, 1):
            s2 = set_param_fixed(s, {"backtest.start": a, "backtest.end": b})
            r2 = run(panel, s2)
            rec[f"段{i}年化"] = r2.metrics.get("年化收益")
            rec[f"段{i}回撤"] = r2.metrics.get("最大回撤")
        rows.append(rec)
    return pd.DataFrame(rows)


def yearly_returns(panel: pd.DataFrame, spec: StrategySpec) -> pd.Series:
    """分年度收益（按复利），用于快速观察策略在牛熊不同年份的表现。"""
    res = run(panel, spec)
    bt = res.bt.copy()
    bt["y"] = pd.to_datetime(bt["date"]).dt.year
    return bt.groupby("y")["strategy_ret"].apply(lambda s: (1 + s).prod() - 1)


def sensitivity(panel: pd.DataFrame, spec: StrategySpec, path: str, values: list,
                metric: str = "年化收益") -> pd.DataFrame:
    """单参数敏感性：只动一个参数，看绩效如何变化（曲线越平越稳健）。"""
    rows = []
    for v in values:
        s = set_param(spec, path, v)
        r = run(panel, s)
        rows.append({path: v, "年化收益": r.metrics.get("年化收益"),
                     "最大回撤": r.metrics.get("最大回撤"),
                     "夏普": r.metrics.get("夏普比率"),
                     "换手": r.metrics.get("换手次数")})
    return pd.DataFrame(rows)


# ==========================================================================
# 因子信息系数（策略探针用）
# ==========================================================================
def factor_ic(panel: pd.DataFrame, factors: list, horizons=(1, 5, 10, 20),
              price_col: str = "index_close", method: str = "spearman",
              start: str | None = None, end: str | None = None,
              pool: list | None = None, verbose: bool = True) -> pd.DataFrame:
    """
    逐因子计算「信息系数 IC」：因子值与未来 N 日收益的秩相关。

    为什么先做 IC 再设计策略
    ------------------------
    在不知道哪个因子有效时直接枚举因子组合，是盲目的组合爆炸。
    先做无参数的 IC 扫描，用**数据**筛掉没有预测力的因子，
    再围绕有预测力的因子设计规则与阈值，效率高得多、也更容易解释。

    参数
    ----
    factors   : FactorSpec 列表（用 core.factors 的计算能力）
    horizons  : 未来收益的持有期（交易日）
    start/end : 限定样本区间（默认全区间）
    pool      : 依赖查找用的完整因子池（子集筛选时传入，用于自动补齐中间因子）

    返回列：因子 / 未来N日 / IC / 样本数 / t值 / 方向

    判读
    ----
    · |IC| < 0.02 基本无预测力（噪声）
    · |IC| > 0.05 值得进一步考察；> 0.10 较强
    · t 值 = IC × sqrt(N-2) / sqrt(1-IC²)，|t| > 2 才算统计显著
    · 符号为正 = 因子值越高，未来越倾向上涨
    """
    from .factors import compute_factors, expand_dependencies

    df = panel.copy().reset_index(drop=True)
    df["date"] = df["date"].astype(str)
    # 自动补齐因子之间的依赖（例如 ma5_20 依赖 ma5 / ma20）
    resolved = expand_dependencies(factors, pool or factors)
    fac = compute_factors(df, resolved)
    for c in fac.columns:
        df[c] = fac[c].values

    mask0 = pd.Series(True, index=df.index)
    if start:
        mask0 &= df["date"] >= start
    if end:
        mask0 &= df["date"] <= end

    rows = []
    for f in factors:
        if f.name not in df.columns:
            continue
        for h in horizons:
            fwd = df[price_col].shift(-h) / df[price_col] - 1.0
            m = mask0 & df[f.name].notna() & fwd.notna()
            n = int(m.sum())
            if n < 60:
                continue
            ic = df.loc[m, f.name].corr(fwd[m], method=method)
            if ic != ic:
                continue
            t = ic * np.sqrt(n - 2) / np.sqrt(max(1 - ic * ic, 1e-12))
            rows.append({
                "因子": f.name,
                "标签": f.label if f.label != f.name else f.name,
                "未来N日": h,
                "IC": ic,
                "样本数": n,
                "t值": t,
                "显著": "是" if abs(t) > 2 else "否",
            })
        if verbose:
            pass
    out = pd.DataFrame(rows)
    if len(out):
        out["方向"] = np.where(out["IC"] > 0, "正（越高越涨）", "负（越高越跌）")
        out = out.sort_values(["未来N日", "IC"], ascending=[True, False]).reset_index(drop=True)
    return out


def ic_pivot(ic: pd.DataFrame, horizon: int) -> pd.DataFrame:
    """把 IC 结果透视成「因子 × 持有期」矩阵，便于一眼看出哪个因子在哪个期限有效。"""
    sub = ic[ic["未来N日"] == horizon]
    return sub.pivot_table(index="因子", columns="未来N日", values="IC")
