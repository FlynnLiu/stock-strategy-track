# -*- coding: utf-8 -*-
"""
index-strategy/panic-volume-a1000/strategy.py
=============================================
本策略的「定义」——只做两件事：加载配置、加载面板。

策略逻辑**不在这里**：全部由 `config.json` 声明（因子 → 条件 → 规则 → 冲突 → 执行），
由 `core/` 的通用引擎执行。这样新增策略无需写代码，只需写配置。

如果要在 notebook / 脚本里复用本策略：

    import strategy
    spec = strategy.load_spec()
    panel = strategy.load_panel()
    res = strategy.run(panel)          # core.RunResult
    res.metrics, res.events, res.bt
"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import RunResult, load_spec as _load_spec, run as _run  # noqa: E402

CONFIG = HERE / "config.json"


def load_spec():
    """载入策略规格（含把 data.panel 解析为绝对路径）。"""
    return _load_spec(CONFIG)


def load_panel(spec=None) -> pd.DataFrame:
    """载入面板数据（由 get-data/build_panel.py 产出）。"""
    spec = spec or load_spec()
    return pd.read_csv(spec.panel_path)


def run(panel: pd.DataFrame | None = None, spec=None) -> RunResult:
    spec = spec or load_spec()
    panel = load_panel(spec) if panel is None else panel
    return _run(panel, spec)


# 向后兼容：旧代码里的 `import strategy as st; st.StrategyConfig.from_dict(...)`
StrategyConfig = None  # 已废弃，改用 core.spec.StrategySpec

if __name__ == "__main__":
    import json

    s = load_spec()
    p = load_panel(s)
    print(json.dumps({
        "strategy_id": s.strategy_id,
        "version": s.version,
        "factors": [f.name for f in s.factors],
        "rules": [r.key for r in s.rules],
        "panel_rows": len(p),
        "panel_range": [str(p["date"].iloc[0]), str(p["date"].iloc[-1])],
    }, ensure_ascii=False, indent=2))
