# -*- coding: utf-8 -*-
"""
core/pipeline.py —— 策略运行流水线（编排层）
=============================================

把「加载配置 → 取面板 → 算信号 → 回测 → 落盘 → 出看板 → 追加追踪日志」
串成一条标准流水线。**每个策略的 run.py 因此可以只有十几行**：

    from core.pipeline import execute
    execute(here / "config.json", here, refresh_fn=refresh, notes_file="notes.html")

产出物（统一约定，便于跨策略批量对比）
--------------------------------------
    <策略目录>/data/signals.csv    回测区间逐日明细（含全部因子与信号）
    <策略目录>/data/nav.csv        净值曲线（精简）
    <策略目录>/data/events.csv     仓位变化事件表
    <策略目录>/data/metrics.json   绩效指标（策略 + 基准）
    <策略目录>/data/state.json     最新状态快照
    <策略目录>/index.html          自包含看板
    <策略目录>/TRACKING.md         追加式信号追踪日志
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Callable

import pandas as pd

# 允许策略目录不安装为包，直接 `python <策略>/run.py` 运行
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.engine import RunResult, run  # noqa: E402
from core.report import build_html  # noqa: E402
from core.spec import OPS, StrategySpec, load_spec  # noqa: E402


# ==========================================================================
# 落盘
# ==========================================================================
def save_outputs(res: RunResult, out_dir: str | Path) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    spec, bt = res.spec, res.bt

    bt.to_csv(out / "signals.csv", index=False)

    keep = ["date", "nav", "nav_bench", "position", "target_position"]
    for c in (spec.execution.close_col, spec.execution.open_col):
        if c in bt.columns and c not in keep:
            keep.append(c)
    bt[[c for c in keep if c in bt.columns]].to_csv(out / "nav.csv", index=False)

    res.events.to_csv(out / "events.csv", index=False)

    m = res.metrics
    payload = {
        "strategy_id": spec.strategy_id,
        "name": spec.name,
        "version": spec.version,
        "strategy": m,
        "benchmark_buyhold": res.metrics_bench,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "backtest": {
            "start": spec.backtest.start,
            "end": spec.backtest.end or (str(bt["date"].iloc[-1]) if len(bt) else None),
            "rows": int(len(bt)),
            "execution": {"lag": spec.execution.lag, "price": spec.execution.price,
                          "cost_bps": spec.execution.cost_bps},
        },
    }
    (out / "metrics.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    state = res.state()
    state["start"] = spec.backtest.start
    (out / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    return state


# ==========================================================================
# 追踪日志
# ==========================================================================
def _check_ok(value, op: str, threshold) -> bool:
    if value is None:
        return False
    try:
        return bool(OPS[op](float(value), float(threshold)))
    except Exception:  # noqa: BLE001
        return False


def _fmt_num(v, digits: int = 3) -> str:
    if v is None:
        return "—"
    try:
        return f"{float(v):.{digits}f}"
    except (TypeError, ValueError):
        return str(v)


def tracking_header(spec: StrategySpec) -> str:
    t = spec.tracking or {}
    lines = [f"# {t.get('title', spec.name + ' · 信号追踪日志')}", ""]
    for ln in t.get("header_lines", []):
        lines.append(f"> {ln}")
    lines += ["", "---", "", "## 策略规则速查", "", "| 项 | 设定 |", "| --- | --- |"]
    for row in t.get("rule_table", []):
        lines.append(f"| {row[0]} | {row[1]} |")
    lines += ["", "---", ""]
    return "\n".join(lines)


def render_tracking_entry(res: RunResult, note: str | None = None) -> str:
    spec = res.spec
    t = spec.tracking or {}
    state = res.state()
    m, mb = res.metrics, res.metrics_bench
    checks = t.get("checks", [])
    now = datetime.now().strftime("%Y-%m-%d %H:%M")

    lines = [f"## {now} · 信号检测", ""]
    lines.append(f"- **数据截止**：{state['data_last_date']}（策略口径基准日 {state['as_of']}）")

    # 每项检查
    ok_by_rule: dict[str, bool] = {}
    seen_rule: dict[str, bool] = {}
    for c in checks:
        v = state.get(c["key"])
        ok = _check_ok(v, c.get("op", ">"), c.get("threshold"))
        rule = c.get("rule")
        if rule:
            seen_rule[rule] = True
            # 兜底聚合（仅当引擎没有 `sig_<rule>` 列时才会用到）
            ok_by_rule[rule] = ok_by_rule.get(rule, True) and ok
        mark = "✅ 成立" if ok else "❌ 未触发"
        thr = c.get("threshold")
        lines.append(
            f"- **{c.get('label', c['key'])}**：{_fmt_num(v)}　"
            f"条件 {c.get('op')} {thr} → {mark}"
        )

    # ★★ 规则级「是否成立」一律取引擎算好的 `sig_<key>`（2026-12-09 修）★★
    # 这里原先用 `ok_by_rule[rule] = ... and ok` 把同一规则下的多条腿**写死 AND 聚合**，
    # 但规则可以声明 `logic: "or"`（如创业板指「卖出」= 量能腿 OR 价格兜底腿）。
    # 现场：2026-12-08 收盘创业板指「卖出」已触发（量能腿 0.250 < 0.30 成立、价格腿
    # -0.146 未成立），聚合却算成 False → 追踪日志写出「无信号触发，维持当前仓位不变」，
    # 与同一段上方「当前建议仓位：**空仓观望**」自相矛盾，且「多条件同时成立」也误报「否」。
    # 正确做法是不要在这里二次推断 —— 引擎的 `sig_<key>` 已经尊重每条规则的 AND/OR
    # 与冲突处置，直接读最后一行的布尔值即可。
    last = res.last
    for rule in seen_rule:
        col = f"sig_{rule}"
        if col in last.index:
            val = last[col]
            ok_by_rule[rule] = bool(val) if val == val else False  # NaN → False

    # 冲突判定
    all_ok = [k for k, v in ok_by_rule.items() if v]
    conflict = len(all_ok) > 1
    lines.append(f"- **多条件同时成立**：{'⚠️ 是（' + '、'.join(all_ok) + '）' if conflict else '否'}")

    # 额外明细（如基差的原始/年化/分红分解）
    for d in t.get("details", []):
        vals = []
        for item in d.get("items", []):
            vals.append(f"{item.get('label')} {_fmt_num(state.get(item['key']), item.get('digits', 3))}")
        unit = d.get("unit", "")
        lines.append(f"- **{d['label']}**：" + "　→　".join(vals) + (f"（{unit}）" if unit else ""))

    pos_label = state.get("target_position_label") or "—"
    lines.append(f"- **当前建议仓位**：**{pos_label}**")
    lines.append(f"- **策略净值**：{state['nav']:.4f}　｜　基准（买入持有）净值：{state['nav_bench']:.4f}")
    lines.append(
        f"- **区间绩效（自 {spec.backtest.start} 起）**：累计 {m.get('累计收益', 0):.2%}，"
        f"年化 {m.get('年化收益', 0):.2%}，最大回撤 {m.get('最大回撤', 0):.2%}，"
        f"夏普 {m.get('夏普比率', 0):.2f}；同期买入持有累计 {mb.get('累计收益', 0):.2%}，"
        f"最大回撤 {mb.get('最大回撤', 0):.2%}"
    )
    if note:
        lines.append(f"- **备注**：{note}")
    if state.get("last_event"):
        e = state["last_event"]
        lines.append(f"- **最近一次信号事件**：{e['date']} {e['action']} —— {e['reason']}")

    # 结论
    # ★★ 「哪条规则成立」与「仓位是否需要调整」是两件事（J29 同一教训）★★
    # 早期只判「规则是否成立」→ 已空仓而卖出腿持续成立（hs300/csi500）、
    # 已满仓而买入腿持续成立（kc50）时，日志会写「建议卖出/买入」，同样误导。
    cur, tgt = state.get("position"), state.get("target_position")
    moved = (cur is not None and tgt is not None
             and abs(float(cur) - float(tgt)) > 1e-9)
    _label = {r.key: r.label for r in (spec.rules or [])}

    if conflict:
        concl = f"多条件冲突，按 <code>{spec.conflict.mode}</code> 规则处置。"
        if spec.conflict.mode == "flat":
            # 冲突清仓也是「需要动作」的一种：已空仓时同样要写「无需操作」，
            # 否则每天都会喊一次「清仓观望」，读者无法分辨当天是否真的要下单
            # （2026-12-10 实测：sse50 买入/卖出腿同时成立已持续多日，仓位始终为 0）。
            concl = ("两条件冲突，按规则**清仓**。" if moved
                     else f"两条件冲突，按规则清仓；当前已**{pos_label}**，**无需操作**。")
    elif all_ok:
        lab = "、".join(_label.get(k, k) for k in all_ok)
        if moved:
            concl = f"{lab}信号成立，建议**{lab}**。"
        else:
            concl = f"{lab}条件成立，但目标仓位与当前一致（**{pos_label}**），**无需操作**。"
    else:
        concl = "无信号触发，**维持当前仓位不变**。"
    lines.append(f"- **判定结论**：{concl}")
    return "\n".join(lines) + "\n"


def _entry_signature(entry: str) -> str:
    """把一条记录规范化成签名：去掉时间戳标题，只留实质内容。"""
    lines = [l.strip() for l in entry.splitlines() if l.strip() and not l.startswith("## ")]
    return "\n".join(lines)


def update_tracking(res: RunResult, out_dir: str | Path, note: str | None = None,
                    skip_duplicate: bool = True) -> Path:
    """
    向 TRACKING.md 追加一条检测记录（append-only）。

    同一天多次运行且结论未变时，默认跳过重复追加（避免开发调试把日志刷满）；
    带 `note` 时总是追加。
    """
    path = Path(out_dir) / "TRACKING.md"
    entry = render_tracking_entry(res, note)

    if path.exists():
        if skip_duplicate and not note:
            text = path.read_text(encoding="utf-8")
            chunks = text.split("\n## ")
            if len(chunks) > 1 and _entry_signature("\n## " + chunks[-1]) == _entry_signature(entry):
                return path
        with path.open("a", encoding="utf-8") as f:
            f.write("\n" + entry)
    else:
        path.write_text(tracking_header(res.spec) + "\n" + entry, encoding="utf-8")
    return path


# ==========================================================================
# 主流水线
# ==========================================================================
def execute(config_path: str | Path, out_dir: str | Path, *,
            refresh_fn: Callable[[], None] | None = None,
            note: str | None = None,
            html: bool = True,
            notes_file: str | None = None,
            quiet: bool = False) -> RunResult:
    """
    跑一个完整周期。refresh_fn 由策略自己提供（不同策略的数据源不同）。
    """
    out_dir = Path(out_dir)

    if refresh_fn is not None:
        refresh_fn()

    spec = load_spec(config_path)
    panel_path = Path(spec.panel_path)
    if not panel_path.exists():
        raise FileNotFoundError(f"面板数据不存在：{panel_path}（先跑一次数据刷新）")
    panel = pd.read_csv(panel_path)

    res = run(panel, spec)

    if res.warnings and not quiet:
        for w in res.warnings:
            print(f"  [配置警告] {w}")

    # 落盘统一进 <策略目录>/data/
    state = save_outputs(res, out_dir / "data")

    if not quiet:
        m = res.metrics
        print(f"\n=== {spec.name} (v{spec.version}) ===")
        print(f"回测区间: {res.bt['date'].iloc[0]} ~ {res.bt['date'].iloc[-1]}  共 {len(res.bt)} 个交易日")
        print(f"最新交易日: {state['as_of']}  收盘={state.get('index_close', float('nan')):.2f}  "
              f"仓位={state.get('target_position_label')}")
        print("\n--- 策略 ---")
        for k, v in m.items():
            print(f"  {k}: {v:.4f}" if isinstance(v, float) else f"  {k}: {v}")
        print("--- 基准(买入持有) ---")
        for k, v in res.metrics_bench.items():
            print(f"  {k}: {v:.4f}" if isinstance(v, float) else f"  {k}: {v}")

    update_tracking(res, out_dir, note)

    if html:
        p = build_html(res, out_dir / "index.html", notes_file=notes_file)
        if not quiet:
            print(f"\n看板已生成: {p}")
    return res
