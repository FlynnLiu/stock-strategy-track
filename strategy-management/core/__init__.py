# -*- coding: utf-8 -*-
"""
core —— 跨策略通用的回测/追踪框架
==================================

设计目标
--------
1. **声明式**：一个策略 = 一份 `config.json`。引擎不包含任何具体策略的知识，
   不知道「IVR」「基差」是什么，只知道「因子 → 条件 → 规则 → 仓位 → 回测」这条链。
2. **可组合**：因子可引用因子（形成计算链），条件可组合成规则，规则可组合成策略。
3. **可复用**：换标的、换因子、换阈值、换执行方式，都只改配置，不改引擎。
4. **可研究**：内置参数网格与稳健性检验，避免"网格最优即上线"。

与 get-data 的分工
------------------
    get-data/   只负责「取数」，产出标准面板（一列一个字段，一行一个交易日）
    core/       只负责「算策略」，吃面板、吐信号与净值
    策略目录/    只负责「声明配置」+「编排入口」

目录
----
    spec.py      策略规格定义与解析（FactorSpec / RuleSpec / ExecutionSpec / ...）
    factors.py   因子计算注册表（滚动分位、回归残差、zscore、均线偏离 ...）
    signals.py   条件评估、规则引擎、冲突处理
    engine.py    仓位状态机 + 回测 + 绩效指标（对外唯一入口 `run`）
    report.py    配置驱动的自包含 HTML 看板
    research.py  参数网格 + 分期稳健性检验
"""

from .engine import RunResult, run  # noqa: F401
from .spec import StrategySpec, load_spec  # noqa: F401

__all__ = ["StrategySpec", "load_spec", "run", "RunResult"]
__version__ = "1.0.0"
