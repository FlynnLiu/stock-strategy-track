#!/usr/bin/env python3
"""策略1 硬止损 A/B 对比（2026-12-01）

## 问题

策略1 现在有 `USER_HARD_STOP = 3%`（浮亏达 3% 无条件离场）。
用户问：**比不加好多少？**

## 怎么回答才完整

只报"总收益差 x pt"是不够的 —— 那可能是被少数几只票带出来的。
本脚本同时给出：

1. **总量**：收益 / 超额 / 回撤 / 笔数 / 胜率
2. **逐标的**：多少只改善、多少只变差（改善数是稳健性的直接证据）
3. **止损单本身**：触发多少次、平均亏多少
4. **🔴 误伤率**：止损卖出后，若后续价格涨回成本以上 → 这次止损是"错误的"
   —— 这是硬止损最大的代价，必须量化
5. **分段**：按月看，是"普遍有效"还是"某个上涨月拖累"
6. **显著性**：逐标的配对 t 检验

## 实现要点

`plan_for` 在调用时读 `S.USER_HARD_STOP`，所以临时改模块属性就能切版本，
不需要动任何文件、不需要两套配置。
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "core"))

import strategies as S                                   # noqa: E402
import backtest as BT                                    # noqa: E402


def run_variant(stop: float) -> dict:
    """按给定止损比例跑一遍策略1 → {summary, rows, trades}"""
    old = S.USER_HARD_STOP
    S.USER_HARD_STOP = stop
    try:
        codes = BT.load_codes()
        res = BT.evaluate(codes, None)
        rows = res["user"]
        sm = BT.summarize(rows)
        # 收集所有成交（含 code / 标的）
        all_tr = []
        for r in rows:
            for t in (r.get("trade_list") or []):
                t2 = dict(t)
                t2["code"] = r.get("code")
                t2["name"] = r.get("name")
                all_tr.append(t2)
        return {"summary": sm, "rows": rows, "trades": all_tr}
    finally:
        S.USER_HARD_STOP = old


def tag_stop_trades(v: dict, stop: float) -> list[dict]:
    """标出「由硬止损触发」的交易

    判据：pnl 落在 [−(stop+滑点费用), −stop+0.6] 区间。
    为什么不是精确等于 −stop：成交价含滑点，且卖出可能被跌停/时间窗延后一根 bar，
    所以实际亏损会在 −stop 附近浮动。
    """
    cost_pct = (BT.COMM * 2 + BT.STAMP + BT.SLIP * 2) * 100   # 往返成本约 %
    lo = -(stop * 100 + cost_pct + 0.8)
    hi = -(stop * 100) + 1.2
    out = []
    for t in v["trades"]:
        if lo <= t["pnl"] <= hi:
            out.append(t)
    return out


def is_whiplash(row: dict, tr: dict, ctx: dict) -> tuple[bool, float]:
    """止损后是否"误伤" → (是否误伤, 之后最高涨到相对成本的多少%)

    定义：止损卖出那根 bar 之后，若价格**回到成本价以上**，说明这次止损错了
    （本可以不止损、甚至盈利离场）。
    """
    buy = tr["buy"]
    # 找到卖出 bar 的下标
    idx = None
    for k, b in enumerate(ctx["m30"]):
        if b["dt"] == tr["out"]:
            idx = k
            break
    if idx is None:
        return False, 0.0
    best = 0.0
    # 往后看 40 根（≈ 5 个交易日）
    for k in range(idx + 1, min(idx + 41, len(ctx["m30"]))):
        px = ctx["mc"][k]
        best = max(best, (px / buy - 1) * 100)
    return best > 0, best


def by_month(trades: list[dict]) -> dict:
    """按月汇总已实现盈亏（等比累乘更准，这里用简单累加便于阅读）"""
    m: dict[str, list[float]] = {}
    for t in trades:
        key = (t.get("out") or "")[:7]
        if key:
            m.setdefault(key, []).append(t["pnl"])
    return m


def main() -> None:
    # ⚠️ 目标值**不能**从 S.USER_HARD_STOP 读（2026-12-01 踩到）：
    # 用户关掉硬止损后该值为 0，脚本就变成"对比 关闭 vs 关闭"，
    # 输出 0 差异 —— 看起来像"硬止损毫无作用"，实际是参数没传进去。
    # 改为显式指定：默认 -3%（历史默认值），可用 `--stop 0.05` 覆盖。
    stop = 0.03
    for k, a in enumerate(sys.argv):
        if a == "--stop" and k + 1 < len(sys.argv):
            try:
                stop = float(sys.argv[k + 1])
            except ValueError:
                pass          # noqa: BLE001 参数写错就沿用默认值
    cur = S.USER_HARD_STOP
    print("=" * 78)
    print(f" 策略1 硬止损 A/B 对比　对比区间：关闭 vs −{stop*100:.1f}%"
          f"（当前线上 = {'关闭' if cur == 0 else f'−{cur*100:.1f}%'}）")
    print(f" 数据：{datetime.now():%Y-%m-%d %H:%M}　底池 {len(BT.load_codes())} 只")
    print("=" * 78)

    print(f"\n[1/2] 跑「无硬止损」…", end="", flush=True)
    off = run_variant(0.0)
    print(" 完成")
    print(f"[2/2] 跑「−{stop*100:.1f}% 硬止损」…", end="", flush=True)
    on = run_variant(stop)
    print(" 完成")

    a, b = off["summary"], on["summary"]

    # ---------- ① 总量 ----------
    print("\n" + "─" * 78)
    print("① 总量对比")
    print("─" * 78)
    print(f"{'':16s}{'无止损':>12s}{f'−{stop*100:.1f}%止损':>12s}{'差异':>12s}")
    # (名称, 无止损, 有止损, 小数位, 是否带 %)
    rows = [
        ("收益", a["ret"] * 100, b["ret"] * 100, 2, True),
        ("超额(vs持有)", a["excess"] * 100, b["excess"] * 100, 2, True),
        ("最大回撤", a["mdd"] * 100, b["mdd"] * 100, 2, True),
        ("平均笔数/标的", a["trades"], b["trades"], 1, False),
        ("胜率", a["win"] * 100, b["win"] * 100, 1, True),
    ]
    for nm, x, y, d, pct in rows:
        u = "%" if pct else ""
        print(f"{nm:16s}{x:>11.{d}f}{u}{y:>11.{d}f}{u}{y-x:>+11.{d}f}{u}")

    # ---------- ② 逐标的 ----------
    print("\n" + "─" * 78)
    print("② 逐标的（同一只票，两版本收益差）")
    print("─" * 78)
    mp = {r["code"]: r for r in off["rows"]}
    better = worse = same = 0
    diffs = []
    for r in on["rows"]:
        c = r["code"]
        o = mp.get(c)
        if not o:
            continue
        d = (r["ret"] - o["ret"]) * 100
        diffs.append((c, r.get("name") or c, d, o["ret"] * 100, r["ret"] * 100))
        if d > 0.01:
            better += 1
        elif d < -0.01:
            worse += 1
        else:
            same += 1
    tot = len(diffs)
    print(f"改善 {better} 只｜变差 {worse} 只｜持平 {same} 只"
          f"　（共 {tot} 只，改善占比 {better/max(1,tot)*100:.0f}%）")
    diffs.sort(key=lambda x: -x[2])
    print("\n影响最大的前 5（止损救回来的）：")
    for c, n, d, ro, rn in diffs[:5]:
        print(f"  {n:<12}{c}  {ro:>+7.2f}% → {rn:>+7.2f}%  {d:>+7.2f} pt")
    print("\n影响最差的前 5（止损打断的）：")
    for c, n, d, ro, rn in diffs[-5:]:
        print(f"  {n:<12}{c}  {ro:>+7.2f}% → {rn:>+7.2f}%  {d:>+7.2f} pt")

    # ---------- ③ 止损单 ----------
    print("\n" + "─" * 78)
    print("③ 止损单本身")
    print("─" * 78)
    st = tag_stop_trades(on, stop)
    allb = on["trades"]
    print(f"总成交 {len(allb)} 笔｜其中疑似硬止损触发 {len(st)} 笔"
          f"（{len(st)/max(1,len(allb))*100:.0f}%）")
    if st:
        pnls = [t["pnl"] for t in st]
        print(f"止损单平均亏损 {sum(pnls)/len(pnls):+.2f}%"
              f"（最差 {min(pnls):+.2f}%、最好 {max(pnls):+.2f}%）")
        # 无止损版本里，这些票最终亏多少
        print("\n对照：这些票在「无止损」版本里怎么离场的？")
        off_by_key = {(t["code"], t["in"]): t for t in off["trades"]}
        n_better = n_worse = 0
        saved_sum = 0.0
        for t in st:
            o = off_by_key.get((t["code"], t["in"]))
            if not o:
                continue
            d = (t["pnl"] - o["pnl"])
            if d > 0:
                n_better += 1
                saved_sum += d
            elif d < 0:
                n_worse += 1
        print(f"  止损后亏得更少 {n_better} 笔（合计少亏 {saved_sum:+.1f} pt）"
              f"｜止损后反而亏更多 {n_worse} 笔")

    # ---------- ④ 误伤率 ----------
    print("\n" + "─" * 78)
    print("④ 🔴 误伤分析（这是硬止损最大的代价）")
    print("─" * 78)
    wh = 0
    wh_detail = []
    for t in st:
        try:
            ctx, _ = BT.get_ctx(t["code"])
        except Exception:                                 # noqa: BLE001
            continue
        bad, best = is_whiplash(None, t, ctx)
        if bad:
            wh += 1
            wh_detail.append((t.get("name") or t["code"], t["pnl"], best))
    if st:
        print(f"止损后又涨回成本以上：{wh}/{len(st)} 笔（{wh/max(1,len(st))*100:.0f}%）")
        if wh_detail:
            wh_detail.sort(key=lambda x: -x[2])
            print("\n误伤最严重的 5 笔（止损后最高反弹幅度）：")
            for n, pnl, best in wh_detail[:5]:
                print(f"  {n:<12} 止损在 {pnl:+6.2f}%　之后最高反弹到 {best:+6.2f}%")
    print("\n解读：误伤率高不代表策略差 —— 止损的作用是「控制单笔最坏情况」，")
    print("      不是「每一笔都判断对」。要看的是总收益与回撤的权衡。")

    # ---------- ⑤ 分段 ----------
    print("\n" + "─" * 78)
    print("⑤ 按月对比（看是否普遍有效）")
    print("─" * 78)
    ma, mb = by_month(off["trades"]), by_month(on["trades"])
    months = sorted(set(ma) | set(mb))
    print(f"{'月份':10s}{'无止损':>12s}{'−3%':>12s}{'差异':>10s}  判定")
    win_m = lose_m = 0
    for k in months:
        x = sum(ma.get(k, [])) 
        y = sum(mb.get(k, []))
        verdict = "改善" if y > x + 0.01 else ("变差" if y < x - 0.01 else "持平")
        if verdict == "改善":
            win_m += 1
        elif verdict == "变差":
            lose_m += 1
        print(f"{k:10s}{x:>+11.1f}pt{y:>+11.1f}pt{y-x:>+9.1f}pt  {verdict}")
    print(f"\n改善 {win_m} 个月｜变差 {lose_m} 个月｜共 {len(months)} 个月")

    # ---------- ⑤b 尾部风险（止损的核心价值所在）----------
    print("\n" + "─" * 78)
    print("⑤b 尾部风险（止损真正要解决的问题）")
    print("─" * 78)

    def tail(trs):
        pn = sorted(t["pnl"] for t in trs)
        if not pn:
            return {}
        bad10 = [x for x in pn if x <= -10]
        bad5 = [x for x in pn if x <= -5]
        return {"worst": pn[0], "n5": len(bad5), "n10": len(bad10),
                "avg": sum(pn) / len(pn)}

    ta, tb = tail(off["trades"]), tail(on["trades"])
    if ta and tb:
        print(f"{'':22s}{'无止损':>12s}{'−3%止损':>12s}{'差异':>12s}")
        print(f"{'最差单笔':22s}{ta['worst']:>11.2f}%{tb['worst']:>11.2f}%"
              f"{tb['worst']-ta['worst']:>+11.2f}%")
        print(f"{'亏损>5% 的笔数':22s}{ta['n5']:>11d}{tb['n5']:>11d}"
              f"{tb['n5']-ta['n5']:>+11d}")
        print(f"{'亏损>10% 的笔数':22s}{ta['n10']:>11d}{tb['n10']:>11d}"
              f"{tb['n10']-ta['n10']:>+11d}")
        print(f"{'平均单笔':22s}{ta['avg']:>11.2f}%{tb['avg']:>11.2f}%"
              f"{tb['avg']-ta['avg']:>+11.2f}%")
        print("\n说明：止损坏单越多的策略，『最差单笔』改善越明显 ——")
        print("      这正是它存在的理由：把「少数几笔灾难」变成「多数笔小亏」。")

    # ---------- ⑥ 显著性 ----------
    print("\n" + "─" * 78)
    print("⑥ 显著性（逐标的配对 t 检验）")
    print("─" * 78)
    only = [d for _c, _n, d, _a, _b in diffs]
    n = len(only)
    if n > 2:
        mean = sum(only) / n
        var = sum((x - mean) ** 2 for x in only) / (n - 1)
        se = (var / n) ** 0.5
        t = mean / se if se else 0.0
        print(f"平均差异 {mean:+.2f} pt｜标准差 {var**0.5:.2f}｜t = {t:.2f}（n={n}）")
        print(f"判据：|t| ≥ 1.98 才显著（α=0.05 双尾）→ "
              f"{'显著' if abs(t) >= 1.98 else '**不显著**'}")
        print("\n⚠️ 不显著意味着：改善可能来自少数几只票，不宜当作已验证的结论。")

    # ---------- 结论 ----------
    print("\n" + "=" * 78)
    print(" 结论")
    print("=" * 78)
    # ⚠️ mdd 是**负数**（-16.45% 表示回撤 16.45%）。
    #    「回撤变小/改善」= 绝对值变小 = b.mdd > a.mdd。
    #    2026-12-01 首版把方向写反，导致明明改善却报"回撤变大了"。
    _d_ret = (b["ret"] - a["ret"]) * 100
    _d_mdd = (abs(b["mdd"]) - abs(a["mdd"])) * 100     # 负数 = 回撤变小 = 改善
    _r_a = abs(a["ret"] / a["mdd"]) if a["mdd"] else 0
    _r_b = abs(b["ret"] / b["mdd"]) if b["mdd"] else 0
    print(f"收益 {_d_ret:+.2f} pt｜回撤 {-_d_mdd:+.2f} pt（正=改善）｜"
          f"收益/回撤比 {_r_a:.3f} → {_r_b:.3f}")
    if _d_mdd > 0.05:
        print("→ **回撤变大了**，与设计意图相反，建议复核。")
    elif abs(_d_ret) < 0.05 and abs(_d_mdd) < 0.1:
        print("→ 收益与回撤都几乎没变 —— 硬止损在当前样本里影响很小。")
    else:
        print(f"→ 收益 {_d_ret:+.2f} pt、回撤 {-_d_mdd:+.2f} pt，"
              f"收益/回撤比提升 {(_r_b/_r_a-1)*100:+.0f}%。")


if __name__ == "__main__":
    main()
