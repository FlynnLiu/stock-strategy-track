# -*- coding: utf-8 -*-
"""
core/spec.py —— 策略规格
=========================

把「一个策略」完整描述为可序列化的声明式配置。整条链是：

    panel(数据)
      └─ factors   因子：从面板列派生出指标序列（可链式引用）
           └─ rules    规则：因子 + 比较符 + 阈值 → 触发信号
                └─ policy 冲突策略：多个规则同时触发时怎么办
                     └─ position 仓位状态机：触发则调仓，不触发则维持
                          └─ execution 执行口径：何时、按什么价成交
                               └─ backtest 回测口径：区间、资金、成本

对应 config.json 的结构：

    {
      "strategy_id": "...", "name": "...", "version": "...",
      "data":      {"panel": "..."},
      "universe":  {"symbol": "...", "name": "...", "index_code": "..."},
      "factors":   [{"name":..., "kind":..., "source":..., "params":{...}}],
      "signals":   {"rules": [...], "conflict": {...}, "max_hold": {...}},
      "execution": {"lag":1, "price":"open", "cost_bps":0},
      "backtest":  {"start":"...", "end":null, "initial_capital":1.0},
      "report":    {...},
      "tracking":  {...}
    }
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# ==========================================================================
# 因子
# ==========================================================================
@dataclass
class FactorSpec:
    """
    一个因子 = 从面板派生出的一个序列。

    kind 支持（见 factors.py 注册表）：
        raw                直接取面板列
        rolling_pct        滚动百分位排名，取值 (0,1]
        rolling_zscore     滚动标准化 (x-mean)/std
        rolling_mean       滚动均值
        rolling_std        滚动标准差
        rolling_vol        滚动收益波动率
        rolling_residual   对另一列做滚动 OLS 取残差
        rolling_beta       滚动 OLS 斜率
        pct_change         变化率
        diff               一阶差分
        spread             两列之差 (source - params.on)
        ratio              两列之比 (source / params.on)
        ma_ratio           相对均线偏离 (x/ma - 1)
        ewm                指数加权均值

    params 常用键：
        window     窗口长度（交易日）
        on         第二列（rolling_residual / spread / ratio 用）
        min_periods 最少有效样本数，默认 max(10, window//3)
        lag        先平移 n 期（避免用到当日信息）
    """

    name: str
    kind: str = "raw"
    source: str | None = None
    params: dict = field(default_factory=dict)
    label: str = ""

    def __post_init__(self) -> None:
        if self.source is None:
            self.source = self.name
        if not self.label:
            self.label = self.name

    @classmethod
    def from_dict(cls, d: dict | str) -> "FactorSpec":
        if isinstance(d, str):
            return cls(name=d)
        return cls(
            name=d["name"],
            kind=d.get("kind", "raw"),
            source=d.get("source"),
            params=dict(d.get("params", {})),
            label=d.get("label", ""),
        )

    def window(self, default: int = 60) -> int:
        return int(self.params.get("window", default))


# ==========================================================================
# 条件与规则
# ==========================================================================
#: 支持的条件运算符
OPS = {
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
    # 穿越类：今日不满足、昨日满足（或反之）
    "cross_above": lambda a, b: (a > b) & (a.shift(1) <= b),
    "cross_below": lambda a, b: (a < b) & (a.shift(1) >= b),
}


@dataclass
class ConditionSpec:
    """一个比较条件：factor OP threshold（或 factor OP 另一个 factor）。"""

    factor: str
    op: str = ">"
    threshold: float | None = None
    ref_factor: str | None = None
    label: str = ""

    @classmethod
    def from_dict(cls, d: dict) -> "ConditionSpec":
        return cls(
            factor=d["factor"],
            op=d.get("op", ">"),
            threshold=d.get("threshold"),
            ref_factor=d.get("ref_factor"),
            label=d.get("label", ""),
        )

    def describe(self, value: float | None, ref_value: float | None = None) -> str:
        """生成人类可读的条件描述，用于事件原因。"""
        v = "—" if value is None else f"{value:.3f}"
        if self.ref_factor:
            r = "—" if ref_value is None else f"{ref_value:.3f}"
            return f"{self.factor} {v} {self.op} {self.ref_factor} {r}"
        return f"{self.factor} {v} {self.op} {self.threshold}"


@dataclass
class RuleSpec:
    """
    一条规则：若干条件按 logic 组合，触发后把仓位调整为 target_position。

    key              规则标识，会生成列 `sig_<key>`，也是 action 名
    label            中文名（"买入"），用于事件原因与看板
    conditions       条件列表
    logic            and / or
    target_position  触发后的目标仓位（1=满仓，0=空仓，也可给 0.5 半仓）
    priority         冲突时的优先级，数值大者胜（conflict.mode="priority" 时生效）
    color            看板配色
    """

    key: str
    label: str = ""
    conditions: list[ConditionSpec] = field(default_factory=list)
    logic: str = "and"
    target_position: float = 1.0
    priority: int = 0
    color: str = ""

    def __post_init__(self) -> None:
        if not self.label:
            self.label = self.key

    @classmethod
    def from_dict(cls, d: dict) -> "RuleSpec":
        return cls(
            key=d["key"],
            label=d.get("label", ""),
            conditions=[ConditionSpec.from_dict(c) for c in d.get("conditions", [])],
            logic=d.get("logic", "and"),
            target_position=float(d.get("target_position", 1.0)),
            priority=int(d.get("priority", 0)),
            color=d.get("color", ""),
        )


@dataclass
class ConflictSpec:
    """
    冲突处理：多个规则同时触发时的处置方式。

    mode:
        flat      全部平仓（转空仓观望）—— 最保守
        priority  采用 priority 最高的规则的目标仓位
        buy       买入方向优先（取所有触发规则中最大的 target_position）
        sell      卖出方向优先（取所有触发规则中最小的 target_position）
        hold      忽略冲突，维持上一日仓位
        first     采用规则列表中靠前的那个
    """

    mode: str = "flat"
    flat_position: float = 0.0

    @classmethod
    def from_dict(cls, d: dict | None) -> "ConflictSpec":
        d = d or {}
        return cls(mode=d.get("mode", "flat"), flat_position=float(d.get("flat_position", 0.0)))


@dataclass
class MaxHoldSpec:
    """
    最大持仓周期：持满 N 个交易日后强制平仓。

    days:    天数；None / 0 表示不启用
    rearm:   强制平仓后何时允许重新入场
             signal_reset  需触发规则先「失效」再「成立」（默认，最保守）
             immediate     立即允许
    """

    days: int | None = None
    rearm: str = "signal_reset"
    rule_key: str | None = None   # 指明用哪个规则判定「复位」，默认取 target_position>0 的第一条

    @classmethod
    def from_dict(cls, d: dict | None) -> "MaxHoldSpec":
        d = d or {}
        days = d.get("days")
        return cls(
            days=int(days) if days else None,
            rearm=d.get("rearm", "signal_reset"),
            rule_key=d.get("rule_key"),
        )

    @property
    def enabled(self) -> bool:
        return bool(self.days and self.days > 0)


# ==========================================================================
# 执行与回测
# ==========================================================================
@dataclass
class ExecutionSpec:
    """
    执行口径。

    lag         信号产生后第几个交易日成交（1 = T+1，避免前视）
    price       成交价类型：
                  close  按 T+lag 收盘价成交（收益 = 收盘-收盘）
                  open   按 T+lag 开盘价成交（当日收益拆隔夜段+日内段，最贴近实盘）
    open_col    开盘价列名
    close_col   收盘价列名
    ret_col     标的多头日收益列名（用于基准与 close 模式）
    cost_bps    单边成本（手续费+滑点），单位 bp，按换手扣减
    """

    lag: int = 1
    price: str = "close"
    open_col: str = "index_open"
    close_col: str = "index_close"
    ret_col: str = "index_ret"
    cost_bps: float = 0.0

    @classmethod
    def from_dict(cls, d: dict | None) -> "ExecutionSpec":
        d = d or {}
        cost = d.get("cost_bps")
        if cost is None:
            # 兼容 commission_bps / slippage_bps 分开写的旧格式
            cost = float(d.get("commission_bps", 0.0)) + float(d.get("slippage_bps", 0.0))
        return cls(
            lag=int(d.get("lag", 1)),
            price=d.get("price", "close"),
            open_col=d.get("open_col", "index_open"),
            close_col=d.get("close_col", "index_close"),
            ret_col=d.get("ret_col", "index_ret"),
            cost_bps=float(cost),
        )


@dataclass
class BacktestSpec:
    """
    回测区间与基准。

    start_flat  True 时在回测起点把仓位归零重来，使区间内每一次持仓
                都能被某个信号解释（事件表自洽）。
    benchmark   基准类型：buy_hold（买入持有）| none
    """

    start: str = "2020-01-01"
    end: str | None = None
    initial_capital: float = 1.0
    annual_trading_days: int = 252
    start_flat: bool = True
    benchmark: str = "buy_hold"

    @classmethod
    def from_dict(cls, d: dict | None) -> "BacktestSpec":
        d = d or {}
        return cls(
            start=d.get("start", "2020-01-01"),
            end=d.get("end"),
            initial_capital=float(d.get("initial_capital", 1.0)),
            annual_trading_days=int(d.get("annual_trading_days", 252)),
            start_flat=bool(d.get("start_flat", True)),
            benchmark=d.get("benchmark", "buy_hold"),
        )


# ==========================================================================
# 完整策略
# ==========================================================================
@dataclass
class StrategySpec:
    """一个完整策略的声明。"""

    strategy_id: str
    name: str = ""
    version: str = "1.0.0"
    panel_path: str = ""
    universe: dict = field(default_factory=dict)
    factors: list[FactorSpec] = field(default_factory=list)
    rules: list[RuleSpec] = field(default_factory=list)
    conflict: ConflictSpec = field(default_factory=ConflictSpec)
    max_hold: MaxHoldSpec = field(default_factory=MaxHoldSpec)
    execution: ExecutionSpec = field(default_factory=ExecutionSpec)
    backtest: BacktestSpec = field(default_factory=BacktestSpec)
    report: dict = field(default_factory=dict)
    tracking: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.name:
            self.name = self.strategy_id

    # ---- 解析 ----
    @classmethod
    def from_dict(cls, d: dict) -> "StrategySpec":
        sig = d.get("signals", {})
        return cls(
            strategy_id=d.get("strategy_id", "strategy"),
            name=d.get("name", ""),
            version=d.get("version", "1.0.0"),
            panel_path=(d.get("data") or {}).get("panel", ""),
            universe=dict(d.get("universe", {})),
            factors=[FactorSpec.from_dict(x) for x in d.get("factors", [])],
            rules=[RuleSpec.from_dict(x) for x in sig.get("rules", [])],
            conflict=ConflictSpec.from_dict(sig.get("conflict")),
            max_hold=MaxHoldSpec.from_dict(sig.get("max_hold")),
            execution=ExecutionSpec.from_dict(d.get("execution")),
            backtest=BacktestSpec.from_dict(d.get("backtest")),
            report=dict(d.get("report", {})),
            tracking=dict(d.get("tracking", {})),
            raw=d,
        )

    # ---- 校验 ----
    def validate(self, panel_columns: list[str] | None = None) -> list[str]:
        """返回问题列表（空表示通过）。panel_columns 传入时会检查列是否存在。"""
        problems: list[str] = []
        if not self.rules:
            problems.append("未定义任何规则（signals.rules 为空）")
        keys = [r.key for r in self.rules]
        if len(set(keys)) != len(keys):
            problems.append(f"规则 key 重复：{keys}")

        fnames = {f.name for f in self.factors}
        for f in self.factors:
            if f.kind != "raw" and f.source not in fnames and panel_columns and f.source not in panel_columns:
                problems.append(f"因子 {f.name} 的 source({f.source}) 既不是已定义因子也不是面板列")
            on = f.params.get("on")
            if f.kind in ("rolling_residual", "rolling_beta", "spread", "ratio") and not on:
                problems.append(f"因子 {f.name}（kind={f.kind}）必须指定 params.on")
        for r in self.rules:
            for c in r.conditions:
                if c.factor not in fnames and (panel_columns and c.factor not in panel_columns):
                    problems.append(f"规则 {r.key} 引用了未定义的因子 {c.factor}")
                if c.op not in OPS:
                    problems.append(f"规则 {r.key} 使用了不支持的运算符 {c.op}")
                if c.threshold is None and not c.ref_factor:
                    problems.append(f"规则 {r.key} 的条件缺少 threshold")
        if self.conflict.mode not in ("flat", "priority", "buy", "sell", "hold", "first"):
            problems.append(f"不支持的冲突处理模式：{self.conflict.mode}")
        if self.execution.price not in ("close", "open"):
            problems.append(f"不支持的成交价类型：{self.execution.price}")
        return problems

    # ---- 辅助 ----
    def rule(self, key: str) -> RuleSpec | None:
        for r in self.rules:
            if r.key == key:
                return r
        return None

    @property
    def entry_rule(self) -> RuleSpec | None:
        """主入场规则（第一个 target_position > 0 且 priority 最高的）。"""
        cands = [r for r in self.rules if r.target_position > 0]
        if not cands:
            return None
        return max(cands, key=lambda r: r.priority)

    def factor_label(self, name: str) -> str:
        for f in self.factors:
            if f.name == name:
                return f.label
        return name


# ==========================================================================
# 载入
# ==========================================================================
def load_spec(path: str | Path) -> StrategySpec:
    """从 config.json 载入策略规格，并把 data.panel 解析为相对该文件的绝对路径。"""
    p = Path(path).resolve()
    d = json.loads(p.read_text(encoding="utf-8"))
    spec = StrategySpec.from_dict(d)
    if spec.panel_path:
        spec.panel_path = str((p.parent / spec.panel_path).resolve())
    return spec
