# -*- coding: utf-8 -*-
"""
core/engine.py —— 状态机 + 回测 + 绩效指标
==========================================

这是框架对外的**唯一入口**：`run(panel, spec) -> RunResult`。

流程
----
    panel
      → compute_factors   因子（可链式）
      → evaluate_rules    每条规则生成 sig_<key>
      → generate_positions 状态机：定目标仓位（含冲突 / 最大持仓 / 预热 / 维持）
      → backtest          执行口径 + 成本 → 逐日收益与净值
      → metrics           绩效指标
      → RunResult(bt 区间内 + 事件表 + 指标)

仓位状态机语义（关键，务必保持一致）
------------------------------------
1. **维持**：若当日无任何规则触发，则维持上一日仓位（不是"每天重置"）。
2. **冲突**：多条规则同时触发时按 ConflictSpec.mode 处置。
3. **预热**：规则引用的因子尚未算出（NaN）时，保持仓位不动，也不产生事件。
4. **最大持仓**：仅在"当日无任何信号触发"且持仓已达 N 日时强制平仓；
   平仓后可锁定，直到入场信号「先失效再成立」才允许重新入场（rearm=signal_reset）。
5. **起点归零**：start_flat=True 时，回测起点把仓位与状态全部重置，
   使区间内每次持仓都能被某个信号解释（事件表自洽）。

执行价格口径
------------
    price="close"  信号 T 日收盘产生，按 T+lag 收盘价成交，收益为收盘-收盘。
    price="open"   信号 T 日收盘产生，按 T+lag 开盘价成交。当日收益拆两段：
                   隔夜段（前收→今开）由旧仓位承担，
                   日内段（今开→今收）由新仓位承担，
                   避免"以收盘价建仓却赚取当日涨幅"的隐性前视。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from .factors import compute_factors
from .signals import (
    conflict_description,
    evaluate_rules,
    format_reason,
    resolve,
    triggered_rules,
    warmup_mask,
)
from .spec import RuleSpec, StrategySpec


# ==========================================================================
# 结果容器
# ==========================================================================
@dataclass
class RunResult:
    spec: StrategySpec
    full: pd.DataFrame          # 全历史（含预热期），含全部中间列
    bt: pd.DataFrame            # 回测区间
    metrics: dict               # 策略绩效
    metrics_bench: dict         # 基准绩效
    events: pd.DataFrame        # 仓位变化事件表
    warnings: list[str] = field(default_factory=list)

    # ---- 常用快捷访问 ----
    @property
    def last(self) -> pd.Series:
        return self.bt.iloc[-1]

    @property
    def last_full(self) -> pd.Series:
        return self.full.iloc[-1]

    def state(self) -> dict:
        """
        最新状态快照（供看板 / 追踪文档使用）。

        除通用字段外，还会把 `spec.tracking.state_factors` 里声明的因子值带上，
        这样不同策略只需在配置里声明「要展示哪些因子」，无需改代码。
        """
        last, last_full = self.last, self.last_full
        pos = last.get("target_position")
        st = {
            "as_of": str(last["date"]),
            "data_last_date": str(last_full["date"]),
            "date": str(last["date"]),
            "target_position": float(pos) if pd.notna(pos) else None,
            "target_position_label": None,
            "position": float(last.get("position", np.nan)) if pd.notna(last.get("position", np.nan)) else None,
            "nav": float(last["nav"]),
            "nav_bench": float(last["nav_bench"]),
            "last_event": None,
        }
        # 仓位的中文展示
        entry = self.spec.entry_rule
        if st["target_position"] is not None:
            if abs(st["target_position"]) < 1e-9:
                st["target_position_label"] = "空仓观望"
            elif entry is not None and abs(st["target_position"] - entry.target_position) < 1e-9:
                st["target_position_label"] = "满仓做多"
            else:
                st["target_position_label"] = f"仓位 {st['target_position']:g}"

        # 声明式因子快照（数值转 float，字符串类字段原样保留）
        for f in (self.spec.tracking or {}).get("state_factors", []):
            col = f.get("factor", f.get("key"))
            key = f.get("key", col)
            v = last.get(col) if col in last.index else None
            if v is None or (not isinstance(v, str) and pd.isna(v)):
                st[key] = None
                continue
            try:
                st[key] = float(v)
            except (TypeError, ValueError):
                st[key] = str(v)

        if not self.events.empty:
            e = self.events.iloc[-1]
            st["last_event"] = {
                "date": str(e["date"]),
                "action": str(e["action"]),
                "reason": str(e["reason"]),
            }
        return st


# ==========================================================================
# 仓位状态机
# ==========================================================================
def _pick_forced_action(spec: StrategySpec) -> str:
    return "MAXHOLD_FLAT"


def generate_positions(df: pd.DataFrame, spec: StrategySpec) -> pd.DataFrame:
    """逐日生成目标仓位、动作与原因。"""
    ex = spec.execution
    mh = spec.max_hold
    entry: RuleSpec | None = spec.entry_rule
    entry_key = entry.key.upper() if entry else None
    forced_action = _pick_forced_action(spec)

    n = len(df)
    target = np.full(n, np.nan)
    action = [""] * n
    reason = [""] * n

    warm = warmup_mask(df, spec)
    cur = 0.0
    prev_valid = False
    hold_days = 0
    blocked = False
    reset_done = not spec.backtest.start_flat

    for i in range(n):
        # --- 起点归零 ---
        if not reset_done and str(df["date"].iat[i]) >= spec.backtest.start:
            cur, prev_valid, hold_days, blocked = 0.0, False, 0, False
            reset_done = True

        # --- 预热期：保持仓位，不产生事件 ---
        if not bool(warm.iat[i]):
            target[i] = cur
            reason[i] = "指标预热中"
            continue

        row = df.iloc[i]
        trig = triggered_rules(spec, row)
        any_trig = len(trig) > 0

        # --- 入场信号复位后解除锁定 ---
        if blocked and not any(r.key.upper() == entry_key for r in trig):
            blocked = False

        prev = cur
        kind = "HOLD"
        forced = False

        # --- 最大持仓周期（仅在无任何信号时生效）---
        if (cur > 0 and mh.enabled and hold_days >= int(mh.days) and not any_trig):
            cur = 0.0
            forced = True
            kind = forced_action
            reason[i] = f"达到最大持仓周期 {mh.days} 天，到期平仓"
            if mh.rearm == "signal_reset":
                blocked = True

        if not forced:
            if not any_trig:
                reason[i] = "无信号，维持仓位"
            else:
                new_pos, kind = resolve(spec, trig, cur)
                is_entry = entry_key is not None and kind == entry_key
                if kind == "CONFLICT_HOLD":
                    reason[i] = conflict_description(spec, trig) + "，仓位不变"
                elif is_entry and blocked:
                    r = trig[0]
                    reason[i] = f"{r.label}信号成立，但处于最大持仓锁定中（待信号复位）"
                else:
                    cur = new_pos
                    reason[i] = (
                        conflict_description(spec, trig)
                        if len(trig) > 1
                        else format_reason(spec, trig[0], row)
                    )
                    if not is_entry:
                        blocked = False

        # --- 持仓天数 ---
        if cur > 0 and prev <= 0:
            hold_days = 1
        elif cur > 0:
            hold_days += 1
        else:
            hold_days = 0

        target[i] = cur

        # --- 动作标识 ---
        if prev_valid and prev != cur:
            if forced:
                action[i] = forced_action
            elif cur > prev:
                action[i] = kind if kind != "HOLD" else (entry_key or "ENTRY")
            else:
                action[i] = kind if kind != "HOLD" else "EXIT"
        elif not prev_valid and cur > 0:
            action[i] = entry_key or "ENTRY"
        prev_valid = True

    out = df.copy()
    out["target_position"] = target
    out["action"] = action
    out["reason"] = reason
    return out


# ==========================================================================
# 回测
# ==========================================================================
def backtest(df: pd.DataFrame, spec: StrategySpec) -> pd.DataFrame:
    df = df.copy()
    ex = spec.execution
    lag = int(ex.lag)
    flat = 0.0

    p = df["target_position"].shift(lag).fillna(flat)
    df["position"] = p

    # 换手（首日建仓也计入）
    # ⚠️ 列名用 `pos_turnover` 而非 `turnover`：后者是常见的**因子名**
    #    （例如「换手率代理」），若同名会被这里覆盖，导致看板/状态快照显示错值。
    df["pos_turnover"] = p.diff().abs()
    if len(df):
        df.loc[df.index[0], "pos_turnover"] = abs(p.iloc[0])

    cost_rate = float(ex.cost_bps) / 10000.0
    df["cost"] = df["pos_turnover"] * cost_rate

    if ex.price == "open" and ex.open_col in df.columns:
        c = df[ex.close_col].astype(float)
        o = df[ex.open_col].astype(float)
        overnight = o / c.shift(1) - 1.0
        intraday = c / o - 1.0
        p_prev = p.shift(1).fillna(flat)
        df["strategy_ret"] = p_prev * overnight.fillna(0.0) + p * intraday.fillna(0.0) - df["cost"]
    else:
        df["strategy_ret"] = p * df[ex.ret_col].fillna(0.0) - df["cost"]

    df["benchmark_ret"] = (
        df[ex.ret_col].fillna(0.0) if spec.backtest.benchmark != "none" else 0.0
    )
    cap = spec.backtest.initial_capital
    df["nav"] = cap * (1.0 + df["strategy_ret"]).cumprod()
    df["nav_bench"] = cap * (1.0 + df["benchmark_ret"]).cumprod()
    return df


# ==========================================================================
# 绩效指标
# ==========================================================================
def metrics(df: pd.DataFrame, spec: StrategySpec, ret_col: str = "strategy_ret",
            pos_col: str | None = "position") -> dict:
    r = df[ret_col].fillna(0.0)
    n = len(r)
    if n == 0:
        return {}
    nav = (1.0 + r).cumprod()
    ann = spec.backtest.annual_trading_days
    years = n / ann
    total = nav.iloc[-1] - 1.0
    cagr = nav.iloc[-1] ** (1 / years) - 1 if years > 0 else np.nan
    vol = r.std(ddof=0) * np.sqrt(ann)
    sharpe = (r.mean() * ann) / vol if vol > 0 else np.nan
    dd = (nav / nav.cummax() - 1.0).min()
    downside = r[r < 0].std(ddof=0) * np.sqrt(ann)
    sortino = (r.mean() * ann) / downside if downside and downside > 0 else np.nan
    calmar = cagr / abs(dd) if dd < 0 else np.nan
    win = (r[r != 0] > 0).mean() if (r != 0).any() else np.nan
    out = {
        "交易日数": int(n),
        "累计收益": float(total),
        "年化收益": float(cagr),
        "年化波动": float(vol),
        "夏普比率": float(sharpe),
        "索提诺比率": float(sortino) if sortino == sortino else None,
        "最大回撤": float(dd),
        "卡玛比率": float(calmar) if calmar == calmar else None,
        "日胜率": float(win) if win == win else None,
    }
    if pos_col and pos_col in df.columns:
        out["持仓天数占比"] = float((df[pos_col] > 0).mean())
        out["换手次数"] = (int(df["pos_turnover"].sum())
                          if "pos_turnover" in df.columns else None)
    return out


# ==========================================================================
# 主入口
# ==========================================================================
def run(panel: pd.DataFrame, spec: StrategySpec) -> RunResult:
    """计算因子 → 评估规则 → 状态机 → 回测 → 指标。"""
    df = panel.copy().reset_index(drop=True)
    if "date" in df.columns:
        df["date"] = df["date"].astype(str)

    warnings = spec.validate(list(df.columns))

    fac = compute_factors(df, spec.factors)
    for c in fac.columns:
        df[c] = fac[c].values

    df = evaluate_rules(df, spec)
    df = generate_positions(df, spec)
    df = backtest(df, spec)

    mask = df["date"] >= spec.backtest.start
    if spec.backtest.end:
        mask &= df["date"] <= spec.backtest.end
    bt = df[mask].reset_index(drop=True)

    # ---- 净值序列在回测起点「重新基准化」----
    # ⚠️ backtest() 里的 nav / nav_bench 是自**面板首行**起累乘，包含回测起点之前的
    #    预热段（策略在预热期同样会按规则持仓）。若不重新基准化：
    #      · 看板净值图的两条线会各自带一个起始偏移量（如创业板指策略 4.29 / 基准 2.36），
    #        视觉上的「谁跑赢谁」被扭曲；
    #      · 「策略净值」卡片会虚高，与「累计收益」对不上。
    #    这里按回测区间重算（与 metrics() 的口径完全一致）。
    #    ⚠️ 只改 bt，不动 full —— 体检（validation.py）用 full 的因子列，净值改动与它无关。
    cap = spec.backtest.initial_capital
    if len(bt):
        bt["nav"] = cap * (1.0 + bt["strategy_ret"].fillna(0.0)).cumprod()
        bt["nav_bench"] = cap * (1.0 + bt["benchmark_ret"].fillna(0.0)).cumprod()

    m = metrics(bt, spec, "strategy_ret")
    mb = metrics(bt, spec, "benchmark_ret", pos_col=None)

    ev_cols = ["date", "action", "reason", "target_position", "position"]
    for extra in (spec.execution.close_col, "nav"):
        if extra in bt.columns and extra not in ev_cols:
            ev_cols.append(extra)
    events = bt[bt["action"] != ""][ev_cols].reset_index(drop=True)

    return RunResult(spec=spec, full=df, bt=bt, metrics=m, metrics_bench=mb,
                     events=events, warnings=warnings)
