#!/usr/bin/env python3
"""point-track · 回测/实盘一致性校验

## 为什么需要它

2026-11-24 踩到：策略1 的建仓窗口设成 [14:30, 15:00]，但
`service.build_live_ctx` 会丢弃未完成 bar，最后一根**可下单**的 bar 是 14:30
（15:00 那根要 15:00 之后才"已收盘"，那时已停盘）。
→ 回测凭空多出「按 15:00 收盘价买入」的机会，实盘根本做不到。

这类偏差不会报错、不会让数字难看（反而更好看），极难自己发现。
所以固化成校验：**回测出现的成交时刻，必须是实盘也能成交的时刻**。

## 检查项

1. **时刻一致性**：回测的入场时刻集合 ⊆ 重建日志的入场时刻集合
   （后者是"实盘真实发生过"的时刻，代表真的可下单）
2. **VWAP 约束**：策略1 的每笔买入价格都应 ≥ 当日 VWAP
3. **窗口约束**：策略1 的入场时刻都应落在配置窗口内
4. **账目自洽**：现金 + 市值 ≈ 初始本金
5. **净值点唯一**：没有重复时间戳
6. **底池恒等式**：波段盈亏 = 已实现 + 浮动 − 买入费（残差必须**等于**解析预测值
   `Σ(数量×账本价 − 买入金额)`，即纯价格取整残差；对不上就是真记错了钱）

用法：python check_consistency.py
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "core"))

import account as AC                                       # noqa: E402
import backtest as B                                       # noqa: E402
import baseline as BL                                      # noqa: E402
import strategies as S                                     # noqa: E402


def read_log(kind: str) -> list[tuple[str, str, str, float]]:
    """→ [(ts, side, code, price)]"""
    p = HERE / "data" / "run" / f"account_{kind}.log"
    out = []
    for line in p.read_text(encoding="utf-8").split("\n"):
        m = re.match(r"(\S+ \S+) \| (买入|补仓|卖出) \| (\S+) \S+ \| (\d+)股 @ ([\d.]+)", line)
        if m:
            out.append((m.group(1), m.group(2), m.group(3), float(m.group(5))))
    return out


def main() -> None:
    ok = True

    # ---------- 1. 时刻可成交性 ----------
    # ⚠️ 判据不是"实盘是否出现过" —— 实盘重放只有 2 天（16 根 bar），
    # 覆盖不到 6 个月回测里出现的每个时刻，那样会大量误报（如 10:30）。
    # 正确判据：bar 收盘后 1 分钟内是否仍在交易时段。
    #   bar 的 dt 是结束时刻，`build_live_ctx` 保留 `dt <= now` 的 bar，
    #   所以 dt 那一刻起该 bar 就可用；只要此刻仍在 in_session 内就能下单。
    from datetime import datetime, timedelta
    from market_calendar import in_session

    def tradable(hhmm: str) -> bool:
        t = datetime.strptime(f"2026-11-24 {hhmm}:00", "%Y-%m-%d %H:%M:%S")
        return in_session(t + timedelta(seconds=30))

    def margin_min(hhmm: str) -> float:
        """收盘后还剩多少分钟可下单（越小越依赖轮询时机）"""
        t = datetime.strptime(f"2026-11-24 {hhmm}:00", "%Y-%m-%d %H:%M:%S")
        if t.hour < 11:
            return (datetime.strptime(f"2026-11-24 11:32:00", "%Y-%m-%d %H:%M:%S") - t
                    ).total_seconds() / 60 if hhmm >= "11:30" else 999
        return (datetime.strptime(f"2026-11-24 15:02:00", "%Y-%m-%d %H:%M:%S") - t
                ).total_seconds() / 60

    print("① 回测成交时刻的可成交性")
    ev = B.evaluate(B.load_codes())
    for strat in ("user", "s2", "third", "fourth"):
        r_cnt = Counter(t["in"][11:16] for r in ev[strat] for t in r["trade_list"])
        if not r_cnt:
            continue
        bad = [hh for hh in r_cnt if not tradable(hh)]
        tight = [hh for hh in r_cnt if tradable(hh) and margin_min(hh) <= 2.5]
        inwin = [hh for hh in r_cnt if S.entry_window_ok(f"2026-01-01 {hh}:00", strat)]
        print(f"   {strat:5s} 时刻 {dict(sorted(r_cnt.items()))}")
        if bad:
            print(f"         ❌ 完全不可成交：{sorted(bad)}")
            ok = False
        if tight:
            n = sum(r_cnt[hh] for hh in tight)
            print(f"         ⚠️ 时间窗极窄（≤2.5 分钟，依赖轮询 lucky）：{sorted(tight)}，"
                  f"共 {n} 笔 —— 实盘可能错过")
        if strat in ("user", "s2") and len(inwin) != len(r_cnt):
            print(f"         ❌ 有时刻不在配置窗口内")
            ok = False
        if not bad and not tight:
            print(f"         ✅ 全部可靠可成交")

    # ---------- 2/3. 策略1 VWAP 与窗口 ----------
    print("\n② 策略1 买入的 VWAP / 窗口约束")
    a = AC.load("user")
    buys = [t for t in a["trades"] if t["side"] == "buy"]
    bad_vw = bad_win = 0
    for t in buys:
        ctx, _ = B.get_ctx(t["code"])
        i = next((j for j, b in enumerate(ctx["m30"]) if b["dt"][:16] == t["ts"]), None)
        if i is None:
            continue
        vw = ctx["day_vwap"][i]
        if vw is None or t["price"] < vw:
            bad_vw += 1
        if not S.entry_window_ok(t["ts"], "user"):
            bad_win += 1
    print(f"   买入 {len(buys)} 笔 ｜ VWAP 违规 {bad_vw} ｜ 窗口违规 {bad_win} "
          f"{'✅' if bad_vw == 0 and bad_win == 0 else '❌'}")
    if bad_vw or bad_win:
        ok = False

    # ---------- 4/5. 账目 ----------
    print("\n③ 账目与净值点")
    for k in AC.ACCOUNTS:
        acc = AC.load(k)
        eq = acc["equity"]
        mv = sum(p["qty"] * (p.get("last") or p["cost"]) for p in acc["positions"].values())
        init = acc["meta"]["init_cash"]
        diff = acc["cash"] + mv - init
        ts = [x["ts"] for x in eq]
        dup = len(ts) - len(set(ts))
        flag = "✅" if dup == 0 and abs(diff) < init * 0.05 else "⚠️"
        print(f"   {k:5s} 净值 {len(eq)} 点（重复 {dup}）｜ 合计 {acc['cash']+mv:,.0f} "
              f"｜ 与本金差 {diff:+,.0f} {flag}")
        if dup:
            ok = False

    # ---------- 6. 底池恒等式 ----------
    # ⚠️ 2026-12-10：这条恒等式**本来就不精确**，原注释「误差 < 0.02 元」是错的。
    #    行情源给的 30min close 是 4 位小数（25.9894），而账本成本价只存 3 位（25.989）
    #    → 买入金额按 4 位结算、成本额按 3 位折算，逐只差「数量 × 第 4 位小数」。
    #    实测 mine/both 各 26.4 元（兴业银锡 23.40 + 光迅科技 3.03）。
    #    所以判据不是「≈0」，而是「残差 == 解析预测值」，这才排除真记错钱。
    print("\n④ 底池恒等式：波段盈亏 = 已实现 + 浮动 − 买入费")
    wl = json.loads((HERE / "watchlist.json").read_text(encoding="utf-8")).get("stocks") or []
    for k in AC.ACCOUNTS:
        sm = BL.summary(AC.load(k), wl, 1_000_000.0)
        d = round(sm["ident_gap"] - sm["ident_pred"], 2)
        bad_one = [(v["name"], v["ident_gap"], v["ident_pred"])
                   for v in sm["per"].values()
                   if abs(v["ident_gap"] - v["ident_pred"]) > 0.02]
        flag = "✅" if abs(d) <= sm["ident_tol"] and not bad_one else "❌"
        print(f"   {k:5s} 残差 {sm['ident_gap']:+9.2f} ｜ 解析预测 {sm['ident_pred']:+9.2f} "
              f"｜ 差 {d:+.2f}（容差 {sm['ident_tol']:.2f}）{flag}")
        for nm, g, pr in bad_one:
            print(f"         ❌ {nm} 残差 {g:+.2f} ≠ 预测 {pr:+.2f} —— 疑似真记错账")
        if flag == "❌":
            ok = False

    print("\n" + ("=" * 60))
    print("✅ 全部通过" if ok else "❌ 存在问题，见上面标记")


if __name__ == "__main__":
    main()
