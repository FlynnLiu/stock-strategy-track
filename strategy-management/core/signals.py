# -*- coding: utf-8 -*-
"""
core/signals.py —— 条件评估、规则引擎与冲突处置
================================================

职责边界
--------
本模块是**纯函数层**：给定当日各因子的值，回答三个问题：
    1. 每条规则今天触发了没有？          → evaluate_rules
    2. 为什么触发？                       → format_reason
    3. 多条规则同时触发时该拿什么仓位？   → resolve

「维持仓位 / 最大持仓周期 / 预热」这类**跨日状态**由 engine.py 负责。

冲突处置模式（ConflictSpec.mode）
--------------------------------
    flat      全部平仓（转空仓观望）—— 最保守
    priority  取 priority 最高的规则的目标仓位
    buy       取所有触发规则中最大的目标仓位（偏多）
    sell      取所有触发规则中最小的目标仓位（偏空）
    hold      忽略冲突，维持上一日仓位
    first     采用规则列表中靠前的那个
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from .spec import OPS, RuleSpec, StrategySpec


# --------------------------------------------------------------------------
# 条件与规则评估
# --------------------------------------------------------------------------
def evaluate_condition(df: pd.DataFrame, factor: str, op: str, threshold, ref_factor: str | None):
    """评估单个条件，返回布尔 Series（NaN 视为不成立）。"""
    a = df[factor].astype(float)
    if ref_factor:
        b = df[ref_factor].astype(float)
    else:
        b = threshold
    fn = OPS.get(op)
    if fn is None:
        raise ValueError(f"不支持的运算符：{op}")
    res = fn(a, b)
    return res.fillna(False).astype(bool)


def rule_trigger(df: pd.DataFrame, rule: RuleSpec) -> pd.Series:
    """评估一条规则：条件按 logic 组合。"""
    if not rule.conditions:
        return pd.Series(False, index=df.index)
    cols = []
    for c in rule.conditions:
        cols.append(evaluate_condition(df, c.factor, c.op, c.threshold, c.ref_factor))
    mat = pd.concat(cols, axis=1)
    trig = mat.all(axis=1) if rule.logic == "and" else mat.any(axis=1)
    return trig.astype(bool)


def evaluate_rules(df: pd.DataFrame, spec: StrategySpec) -> pd.DataFrame:
    """为每条规则生成 `sig_<key>` 布尔列。"""
    out = df.copy()
    for r in spec.rules:
        out[f"sig_{r.key}"] = rule_trigger(out, r)
    return out


def _cond_holds(row: pd.Series, c) -> bool:
    """单行上判断一个条件是否成立（用于 OR 规则的原因文案）。"""
    try:
        data = {c.factor: [row.get(c.factor)]}
        if c.ref_factor:
            data[c.ref_factor] = [row.get(c.ref_factor)]
        sub = pd.DataFrame(data)
        return bool(evaluate_condition(sub, c.factor, c.op, c.threshold, c.ref_factor).iloc[0])
    except Exception:  # noqa: BLE001
        return False


def format_reason(spec: StrategySpec, rule: RuleSpec, row: pd.Series) -> str:
    """生成人类可读的触发原因，例如：买入信号（IVR分位 0.783 > 0.7）。

    ⚠️ OR 规则**只列已成立的条件**：否则会打印出「A < 0.5 或 B < 0.5」而其中
    一项明明不成立（B=0.822），读者会以为条件写错了。AND 规则不变（全部成立）。
    """
    conds = rule.conditions
    if rule.logic == "or" and len(conds) > 1:
        hit = [c for c in conds if _cond_holds(row, c)]
        conds = hit or conds
    parts = []
    for c in conds:
        v = row.get(c.factor)
        rv = row.get(c.ref_factor) if c.ref_factor else None
        v = None if v is None or pd.isna(v) else float(v)
        rv = None if rv is None or pd.isna(rv) else float(rv)
        flabel = spec.factor_label(c.factor)
        # 有中文标签时用「标签 值 运算符 阈值」，否则退回列名
        head = flabel if flabel != c.factor else c.factor
        if c.ref_factor:
            vv = "—" if v is None else f"{v:.3f}"
            rr = "—" if rv is None else f"{rv:.3f}"
            parts.append(f"{head} {vv} {c.op} {spec.factor_label(c.ref_factor)} {rr}")
        else:
            vv = "—" if v is None else f"{v:.3f}"
            parts.append(f"{head} {vv} {c.op} {c.threshold}")
    joiner = " 且 " if rule.logic == "and" else " 或 "
    return f"{rule.label}信号（{joiner.join(parts)}）"


# --------------------------------------------------------------------------
# 冲突处置
# --------------------------------------------------------------------------
def resolve(spec: StrategySpec, triggered: list[RuleSpec], cur_pos: float) -> tuple[float, str]:
    """
    给定当日触发的规则集合与当前仓位，返回 (目标仓位, 动作标识)。

    动作标识：
        单规则触发   → rule.key.upper()（如 BUY / SELL）
        冲突处置     → CONFLICT_FLAT / CONFLICT_HOLD
        无触发       → HOLD（仓位不变）
    """
    if not triggered:
        return cur_pos, "HOLD"

    if len(triggered) == 1:
        r = triggered[0]
        return r.target_position, r.key.upper()

    mode = spec.conflict.mode
    if mode == "flat":
        return spec.conflict.flat_position, "CONFLICT_FLAT"
    if mode == "priority":
        r = max(triggered, key=lambda x: x.priority)
        return r.target_position, r.key.upper()
    if mode == "buy":
        r = max(triggered, key=lambda x: x.target_position)
        return r.target_position, r.key.upper()
    if mode == "sell":
        r = min(triggered, key=lambda x: x.target_position)
        return r.target_position, r.key.upper()
    if mode == "first":
        order = {r.key: i for i, r in enumerate(spec.rules)}
        r = min(triggered, key=lambda x: order[x.key])
        return r.target_position, r.key.upper()
    # hold
    return cur_pos, "CONFLICT_HOLD"


def conflict_description(spec: StrategySpec, triggered: list[RuleSpec]) -> str:
    """冲突时的原因文案。"""
    names = " 且 ".join(r.label for r in triggered)
    mode = spec.conflict.mode
    tail = {
        "flat": "冲突清仓，转为空仓观望",
        "priority": "按优先级取高者",
        "buy": "取偏多方向",
        "sell": "取偏空方向",
        "hold": "维持原仓位",
        "first": "取列表靠前者",
    }.get(mode, mode)
    return f"{names}同时成立 → {tail}"


# --------------------------------------------------------------------------
# 便捷查询
# --------------------------------------------------------------------------
def signal_columns(spec: StrategySpec) -> list[str]:
    return [f"sig_{r.key}" for r in spec.rules]


def triggered_rules(spec: StrategySpec, row: pd.Series) -> list[RuleSpec]:
    """从一行数据里取出当日触发的规则对象列表。"""
    out = []
    for r in spec.rules:
        col = f"sig_{r.key}"
        if col in row.index and bool(row[col]):
            out.append(r)
    return out


def warmup_mask(df: pd.DataFrame, spec: StrategySpec) -> pd.Series:
    """
    预热掩码：所有被规则引用的因子当日均为有效值才算「可交易」。

    由于规则里的条件值 = 因子列，NaN 说明回看窗口还不够长。
    """
    used = {c.factor for r in spec.rules for c in r.conditions}
    if not used:
        return pd.Series(True, index=df.index)
    ok = pd.Series(True, index=df.index)
    for f in used:
        if f in df.columns:
            ok &= df[f].notna()
    return ok
