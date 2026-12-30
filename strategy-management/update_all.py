#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
update_all.py —— 统一跑全部正式策略（「更新数据」/「更新信号」）
==================================================================

为什么需要它
------------
正式策略有多个（当前 6 个），每个都要「拉数 → 重建面板 → 重算信号 → 刷看板 → 记追踪」。
逐个手敲 `run.py --refresh` 既啰嗦又容易漏。
本脚本**自动发现 `index-strategy/` 下所有正式策略**并批量执行，最后给出一张汇总表，
**高亮「是否有新的信号诞生」**（仓位变化 / 新增买卖事件）。

两种模式（对应日常两句话）
--------------------------
· **更新数据**（`data`）  ：增量拉取行情 → 重建各策略的面板；**不重算信号**。
  → 适合盘中/收盘后先把数据准备好。
· **更新信号**（`signal`）：用**现有面板**重算信号 → 刷新 `index.html` 看板与 `TRACKING.md`。
  → 适合「数据已就绪，我只想看有没有新信号」。
· **一并执行**（`all`）    ：先更新数据、再更新信号（等价于各策略的 `run.py --refresh`）。
  → 日常巡检用这个最省事。

用法
----
    python update_all.py data                     # 更新数据
    python update_all.py signal                   # 更新信号
    python update_all.py all                      # 数据 + 信号
    python update_all.py all --note "周度巡检"     # 顺带把备注写进各策略的 TRACKING.md
    python update_all.py signal --only panic-vol-revert-kc50,panic-vol-turn-cyb
    python update_all.py all --no-html            # 只更新数据与追踪日志，不重建看板

⚠️ 不涉及探针（`probe/`）。探针是研究阶段的东西，用 `probe/run_probe.py --market <key>`。
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import sys
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.pipeline import execute  # noqa: E402

#: Tab / 执行顺序复用聚合看板的定义，保持单一事实来源
try:
    from build_dashboard import _sort_key  # noqa: E402
except Exception:  # noqa: BLE001
    def _sort_key(key: str):  # type: ignore[misc]
        return (0, key)


# ==========================================================================
# 工具
# ==========================================================================
def _load_module(path: Path, name: str):
    """按文件路径载入模块（避免多个策略都叫 `refresh` 时在 sys.modules 里撞车）。"""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法载入模块：{path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _read_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


#: 终端里对齐中文要用「显示宽度」（CJK 字符占 2 格），str.ljust 只数字符数
def _w(s) -> int:
    import unicodedata

    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in str(s))


def _pad(s, width: int, align: str = "<") -> str:
    s = str(s)
    gap = width - _w(s)
    if gap <= 0:
        return s
    return s + " " * gap if align == "<" else " " * gap + s


def _strategies(only: set[str] | None) -> list[Path]:
    """自动发现 index-strategy/ 下的正式策略目录。"""
    out = []
    for d in sorted((ROOT / "index-strategy").glob("*/")):
        # ⚠️ 下划线开头 = 归档目录（`_retired/`），不参与日常巡检
        if d.name.startswith("_"):
            continue
        if not (d / "config.json").exists():
            continue
        if only and d.name not in only:
            continue
        out.append(d)
    out.sort(key=lambda d: _sort_key(d.name))
    return out


def _brief(st: dict) -> dict:
    ev = st.get("last_event") or {}
    return {
        "position": st.get("target_position"),
        "label": st.get("target_position_label") or "—",
        "nav": st.get("nav"),
        "event_date": ev.get("date"),
        "event_action": ev.get("action"),
    }


# ==========================================================================
# 两种模式
# ==========================================================================
def run_data(dirs: list[Path], *, quiet: bool) -> None:
    """更新数据：逐个跑该策略的 refresh（增量拉取 → 重建面板）。"""
    for d in dirs:
        print(f"\n{'='*72}\n[更新数据] {d.name}\n{'='*72}")
        try:
            mod = _load_module(d / "refresh.py", f"_refresh_{d.name}")
            mod.refresh(verbose=not quiet)
        except Exception:  # noqa: BLE001
            print(f"  ❌ {d.name} 数据更新失败：")
            traceback.print_exc()

    # ---- 两融补跑（判据见 `_margin_stale`）----
    for d in dirs:
        if not _margin_stale(d):
            continue
        print(f"\n{'='*72}\n[补跑] {d.name}：面板末日两融缺失，而缓存已更新 → 重跑一次\n{'='*72}")
        try:
            mod = _load_module(d / "refresh.py", f"_refresh_{d.name}_marginretry")
            mod.refresh(verbose=not quiet)
        except Exception:  # noqa: BLE001
            print(f"  [warn] {d.name} 两融补跑失败：")
            traceback.print_exc()


def _execute_one(d: Path, *, refresh, note, html, quiet) -> dict:
    """跑一个策略的完整周期，返回前后状态对比。"""
    prev = _read_json(d / "data" / "state.json")
    cfg = _read_json(d / "config.json")
    notes = (cfg.get("report") or {}).get("notes_file") or "notes.html"

    res = execute(
        d / "config.json",
        d,
        refresh_fn=refresh,
        note=note,
        html=html,
        notes_file=notes,
        quiet=quiet,
    )
    now = _read_json(d / "data" / "state.json")
    return {"dir": d, "res": res, "prev": prev, "now": now}


def _short_dir(name: str) -> str:
    """`panic-basis-a1000` → `basis-a1000`：去掉公共前缀，便于在汇总表里区分同标的策略。"""
    return name[len("panic-"):] if name.startswith("panic-") else name


def _report(rows: list[dict]) -> list[dict]:
    """打印汇总表，返回「有新信号」的策略列表。"""
    print(f"\n{'='*100}\n更新信号汇总　（{datetime.now().strftime('%Y-%m-%d %H:%M')}）\n{'='*100}")

    # ⚠️ 可能出现「同一标的有两个策略」（如历史上中证1000 的放量择时 + 恐慌隐波×基差）→
    #    重复时在第一列补上策略目录的短名，避免汇总表出现两行难以区分的「中证1000」。
    _uni_all = [(r["res"].spec.universe or {}).get("name") or r["dir"].name
                for r in rows]
    _dup = {u: _uni_all.count(u) for u in set(_uni_all)}
    _w0 = max([12] + [_w(u) + len("（") + len(_short_dir(d.name)) + len("）")
                     for u, d in zip(_uni_all, [r["dir"] for r in rows])
                     if _dup[u] > 1] or [12])

    W = [("标的", _w0), ("最新日", 12), ("仓位", 10), ("净值", 9),
         ("年化", 10), ("最近事件", 22), ("变化", 24)]
    total = sum(w for _, w in W) + (len(W) - 1)
    print(" ".join(_pad(t, w) for t, w in W))
    print("-" * total)

    changed = []
    for r in rows:
        d, res, prev, now = r["dir"], r["res"], r["prev"], r["now"]
        uni = (res.spec.universe or {}).get("name") or d.name
        if _dup.get(uni, 1) > 1:
            uni = f"{uni}（{_short_dir(d.name)}）"
        cagr = res.metrics.get("年化收益")
        pf, nf = _brief(prev), _brief(now)

        # 变化判定：仓位变化 或 事件日期/方向变化
        delta = []
        if prev and pf["position"] != nf["position"]:
            delta.append(f"仓位 {pf['label']}→{nf['label']}")
        if prev and (pf["event_date"], pf["event_action"]) != (nf["event_date"], nf["event_action"]):
            delta.append("新增事件")
        delta_s = "；".join(delta) if delta else "—"
        if delta:
            changed.append((uni, delta_s, nf))

        ev = f"{nf['event_date'] or '—'} {nf['event_action'] or ''}".strip()
        nav_s = f"{nf['nav']:.4f}" if isinstance(nf["nav"], (int, float)) else "—"
        cagr_s = f"{cagr * 100:.2f}%" if isinstance(cagr, (int, float)) else "—"
        cells = [uni, str(now.get("as_of")), nf["label"], nav_s, cagr_s, ev, delta_s]
        print(" ".join(_pad(v, w, ">" if i in (3, 4) else "<")
                       for i, (v, (_, w)) in enumerate(zip(cells, W))))

    print("-" * total)
    if changed:
        print(f"★ 有新信号的策略：{len(changed)} 个")
        for uni, ds, nf in changed:
            print(f"   · {uni}：{ds} → 当前 {nf['label']}"
                  f"（{nf['event_date'] or '—'} {nf['event_action'] or ''}）")
    else:
        print("○ 本次无新信号（各策略仓位与事件均未变化）")
    return changed


def _rebuild_root(*, quiet: bool = False) -> None:
    """重建根目录的三个跨策略页面。

    ⚠️ 这几个页面**不属于任何单个策略**（`run.py` 不会生成它们），必须在这里补一步：
      · `paper/paper.html` —— 模拟盘（每户 10 万，10-01 起跟单）
      · `index.html`       —— Tab 工作台（逐策略深看，内嵌总览 + 模拟盘）
      · `overview.html`    —— 一屏总览（信号 / 仓位 / 因子 / 绩效横比）

    历史教训：`update_all.py` 曾不含这一步 → 根页面长期停在旧时间戳，需手工补跑。
    现在收进统一入口，`--no-html` 时一并跳过。
    ⚠️ **顺序有意义**：模拟盘先跑（它读各策略的 `data/signals.csv`），
    再建 `index.html`（它要读 `paper/*/summary.json` 拼信息条）。
    """
    ok, fail = [], []
    # ⚠️ 顺序有依赖：build_pool 要先把 pool.html 生成出来，
    #    build_dashboard 才能把「底池」Tab 登记进去（它会检查文件是否存在）。
    for mod_name, label in (("paper_sync", "模拟盘 paper/paper.html"),
                            ("build_pool", "底池 paper/pool.html"),
                            ("build_dashboard", "工作台 index.html"),
                            ("build_overview", "总览 overview.html")):
        try:
            mod = importlib.import_module(mod_name)
            if mod_name == "paper_sync":
                mod.sync(html=True, quiet=True)
                ok.append(f"{label} → paper.html")
            elif mod_name == "build_pool":
                out = mod.build()
                ok.append(f"{label} → {out.name}")
            else:
                out = mod.build()
                ok.append(f"{label} → {out.name}")
        except Exception as e:  # noqa: BLE001
            fail.append(f"{label}：{type(e).__name__}: {e}")

    if not quiet:
        for s in ok:
            print(f"  ✅ 已重建 {s}")
    for s in fail:
        print(f"  ❌ 重建失败 {s}")


def run_signal(dirs: list[Path], *, note, quiet: bool, html: bool) -> list[dict]:
    """更新信号：用现有面板重算 + 刷看板与追踪日志。"""
    rows = []
    for d in dirs:
        print(f"\n{'='*72}\n[更新信号] {d.name}\n{'='*72}")
        try:
            rows.append(_execute_one(d, refresh=None, note=note, html=html, quiet=quiet))
        except Exception:  # noqa: BLE001
            print(f"  ❌ {d.name} 信号更新失败：")
            traceback.print_exc()
    return rows


def _margin_stale(d: Path) -> bool:
    """本策略面板末日 `margin_short` 为空、而两融缓存已覆盖该日 → 值得补跑一次。

    ★ 为什么需要（2026-12-08 实测）：两融是**全市场上交所口径**，与具体标的市场无关，
      但 `build_market_panel` 会在**每个市场**各拉一次。若两融请求恰好在**第一个市场**
      超时（`build_margin` 按设计回退旧缓存），该市场面板末日就是 NaN，而后续市场
      会把缓存刷到最新 —— 于是只有「跑得早」的那一个市场静默缺 margin，
      `short_ratio` 退化为 NaN，`panic-rsi-sse50` 的「空头拥挤」腿在末日静默失效。

    判据「缓存已覆盖」很关键：两融源本身未发布时（如当日早晨），重跑也拿不到，
    只会白白再等一次 30s 超时 —— 这种情形返回 False，不重试。
    """
    import pandas as pd

    rel = (_read_json(d / "config.json").get("data") or {}).get("panel")
    if not rel:
        return False
    panel_path = (d / rel).resolve()
    if not panel_path.exists():
        return False

    gd = ROOT / "get-data"
    if str(gd) not in sys.path:
        sys.path.insert(0, str(gd))
    try:
        from common import MARKET_CACHE  # noqa: E402
        cache = MARKET_CACHE / "margin_sse.csv"
        if not cache.exists():
            return False
        panel = pd.read_csv(panel_path, usecols=["date", "margin_short"])
        mg = pd.read_csv(cache, usecols=["date"])
    except Exception:  # noqa: BLE001
        return False

    if not len(panel) or not len(mg):
        return False
    last = panel.iloc[-1]
    if pd.notna(last["margin_short"]):
        return False
    return str(mg["date"].iloc[-1]) >= str(last["date"])


def run_all(dirs: list[Path], *, note, quiet: bool, html: bool) -> list[dict]:
    """数据 + 信号：每个策略「刷新面板 → 重算信号」一次完成。"""
    rows = []
    for d in dirs:
        print(f"\n{'='*72}\n[更新数据+信号] {d.name}\n{'='*72}")
        try:
            mod = _load_module(d / "refresh.py", f"_refresh_{d.name}")
            rows.append(_execute_one(
                d,
                refresh=lambda m=mod, q=quiet: m.refresh(verbose=not q),
                note=note, html=html, quiet=quiet,
            ))
        except Exception:  # noqa: BLE001
            print(f"  ❌ {d.name} 失败：")
            traceback.print_exc()

    # ---- 两融补跑（见 `_margin_stale` 的说明）----
    for i, r in enumerate(rows):
        d = r["dir"]
        if not _margin_stale(d):
            continue
        print(f"\n{'='*72}\n[补跑] {d.name}：面板末日两融缺失，而缓存已更新 → 重跑一次\n{'='*72}")
        try:
            mod = _load_module(d / "refresh.py", f"_refresh_{d.name}_marginretry")
            new = _execute_one(d, refresh=lambda m=mod, q=quiet: m.refresh(verbose=not q),
                               note=note, html=html, quiet=quiet)
            new["prev"] = r["prev"]      # ★ 保留首次跑之前的状态，否则汇总表会漏掉本次变化
            rows[i] = new
        except Exception:  # noqa: BLE001
            print(f"  [warn] {d.name} 两融补跑失败（保留首次结果）：")
            traceback.print_exc()
    return rows


# ==========================================================================
# CLI
# ==========================================================================
def main() -> None:
    ap = argparse.ArgumentParser(
        description="统一跑全部正式策略（更新数据 / 更新信号）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例：\n"
               "  python update_all.py data\n"
               "  python update_all.py signal\n"
               "  python update_all.py all --note '周度巡检'\n",
    )
    ap.add_argument("mode", choices=["data", "signal", "all"],
                    help="data=只更新数据；signal=只更新信号；all=数据+信号")
    ap.add_argument("--only", default=None,
                    help="只跑指定策略（目录名，逗号分隔）")
    ap.add_argument("--note", default=None, help="追加到各策略 TRACKING.md 的备注")
    ap.add_argument("--no-html", action="store_true", help="不重建 HTML 看板")
    ap.add_argument("--quiet", action="store_true", help="精简输出")
    args = ap.parse_args()

    only = {s.strip() for s in args.only.split(",")} if args.only else None
    dirs = _strategies(only)
    if not dirs:
        raise SystemExit("未发现任何正式策略（检查 index-strategy/ 下的 config.json）")

    print(f"共发现 {len(dirs)} 个正式策略：")
    for d in dirs:
        name = (_read_json(d / "config.json").get("universe") or {}).get("name", "")
        print(f"  · {d.name:28s} {name}")

    if args.mode == "data":
        run_data(dirs, quiet=args.quiet)
        print(f"\n数据更新完成（{len(dirs)} 个策略）。"
              f"下一步可执行 `python update_all.py signal` 重算信号。")
    elif args.mode == "signal":
        rows = run_signal(dirs, note=args.note, quiet=args.quiet, html=not args.no_html)
        _report(rows)
        if not args.no_html:
            _rebuild_root(quiet=args.quiet)
    else:
        rows = run_all(dirs, note=args.note, quiet=args.quiet, html=not args.no_html)
        _report(rows)
        if not args.no_html:
            _rebuild_root(quiet=args.quiet)


if __name__ == "__main__":
    main()
