# -*- coding: utf-8 -*-
"""
index-strategy/panic-basis-a1000/transfer.py
=============================================
跨市场复现检验 —— 本项目**最强**的外部有效性证据。

逻辑
----
把 a1000 的策略配置**原样**（因子定义、阈值、规则、冲突、执行口径全部不变）
换到其它市场跑：

    中证1000（IM + MO）  ← 原市场，参数在这里被选定
    沪深300 （IF + IO）  ← 真正的外部样本
    上证50  （IH + HO）  ← 真正的外部样本

为什么这比统计检验更硬
----------------------
所有统计检验（随机对照、DSR、自助法）都建立在「同一段历史」上，
无法排除"这段历史恰好特殊"。换到另一个指数，等于换了一段完全不同的行情、
不同的成分股、不同的期权市场参与者——如果逻辑是真的（隐波偏斜 + 基差能刻画
短期情绪极值），它应当仍然有效；如果只是在特定品种上拟合出来的，多半失效。

注意
----
中证500（IC）没有对应股指期权，无法构建 IV 比值，因此不纳入本检验。

用法
----
    python index-strategy/panic-basis-a1000/transfer.py
"""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "get-data"))

import strategy as st  # noqa: E402
from core import run  # noqa: E402
from core.research import set_param  # noqa: E402
from core.validation import transfer_test  # noqa: E402

DATA = ROOT / "get-data" / "data"

#: 市场 → 面板文件（由 get-data/markets.py 产出）
MARKET_PANELS = {
    "中证1000（IM+MO）· 原市场": "panel.csv",
    "沪深300（IF+IO）· 外部样本": "panel_hs300.csv",
    "上证50（IH+HO）· 外部样本": "panel_sse50.csv",
}


def generic_spec(spec):
    """
    把配置里的「品种前缀列名」换成通用列名，使同一份声明可跨市场复用。

    这是本检验唯一允许的改动 —— 只是改列名，不改任何逻辑、阈值或口径：
        basis_im02_adj_ann  →  basis_adj_ann   （都指"当季连续合约的年化分红调整基差率"）
        im_q1_days / im_q1_div / im_q1_code  →  fut_days / fut_div / fut_code
        basis_q1 / basis_q1_ann              →  basis_plain / basis_ann
    """
    s = spec
    for k, v in {
        "factor:ivr_purified:params:on": "basis_adj_ann",
        "factor:basis_raw:source": "basis_adj_ann",
        "factor:basis_pct:source": "basis_adj_ann",
    }.items():
        s = set_param(s, k, v)
    # 看板用的展示列（本检验不渲染看板，仅为一致性）
    for f, new in [("basis_plain", "basis_plain"), ("basis_ann", "basis_ann"),
                   ("div_pts", "fut_div"), ("days_to_expiry", "fut_days"),
                   ("im02_code", "fut_code")]:
        for sf in (s.tracking or {}).get("state_factors", []):
            if sf.get("key") == f:
                sf["factor"] = new
    return s


def main() -> None:
    pd.set_option("display.width", 240)
    pd.set_option("display.max_columns", 30)
    base = st.load_spec()
    spec = generic_spec(base)

    print("策略逻辑（跨市场完全一致）：")
    for r in spec.rules:
        for c in r.conditions:
            print(f"  {r.label}：{c.factor} {c.op} {c.threshold} → 仓位 {r.target_position:g}")
    print(f"  冲突处理：{spec.conflict.mode}　执行：T+{spec.execution.lag} {spec.execution.price}")
    print(f"  因子：{[(f.name, f.kind, f.params) for f in spec.factors]}")

    # 读面板
    panels = {}
    for name, fn in MARKET_PANELS.items():
        p = DATA / fn
        if not p.exists():
            print(f"\n[跳过] {name}：面板不存在（{p}）")
            continue
        panel = pd.read_csv(p)
        panel["date"] = panel["date"].astype(str)
        if "iv_ratio" not in panel.columns or panel["iv_ratio"].notna().sum() < 100:
            print(f"\n[跳过] {name}：无有效 IV 数据")
            continue
        panels[name] = panel
        iv = panel[panel["iv_ratio"].notna()]
        print(f"\n{name}：{len(iv)} 个有效 IV 交易日　{iv['date'].min()} ~ {iv['date'].max()}")

    # ---- 视图 A：同一起点（严格可比）----
    print("\n" + "=" * 78)
    print(f"  视图 A：统一起点 {spec.backtest.start}（严格可比，与 a1000 回测区间一致）")
    print("=" * 78)
    resA = transfer_test({k: (v, spec) for k, v in panels.items()})
    _show(resA)

    # ---- 视图 B：各市场全可用区间（最大化样本外）----
    print("\n" + "=" * 78)
    print("  视图 B：各市场全可用区间（最大化样本外，检验是否只是某段行情的产物）")
    print("=" * 78)
    full = {}
    for name, panel in panels.items():
        iv = panel[panel["iv_ratio"].notna()]
        s = set_param(spec, "backtest.start", str(iv["date"].min()))
        full[name] = (panel, s)
    resB = transfer_test(full)
    _show(resB)


def _show(res: pd.DataFrame) -> None:
    if res.empty:
        print("  无可用市场")
        return
    show = res.copy()
    for c in ["年化收益", "累计收益", "最大回撤", "持仓占比", "基准年化"]:
        if c in show.columns:
            show[c] = (show[c] * 100).round(2)
    if "夏普" in show.columns:
        show["夏普"] = show["夏普"].round(2)
    print(show.to_string(index=False))
    if "年化收益" in res.columns and "基准年化" in res.columns:
        res = res.copy()
        res["超额年化"] = res["年化收益"] - res["基准年化"]
        print("\n相对各自买入持有的超额年化：")
        for _, r in res.iterrows():
            if pd.notna(r.get("超额年化")):
                print(f"  {r['市场']:32s}: {r['超额年化']*100:+7.2f}%　"
                      f"（策略 {r['年化收益']*100:6.2f}% vs 基准 {r['基准年化']*100:6.2f}%）")
        pos = (res["超额年化"] > 0).sum()
        print(f"  → 有效市场 {len(res)} 个，其中超额为正 {pos} 个")


if __name__ == "__main__":
    main()
