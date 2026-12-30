#!/usr/bin/env python3
"""point-track · 策略1 卖出侧换尺度：30min → 60min / 15min（2026-12-15）

用户问题：「策略1 的卖出条件里有 30 分钟 MACD 死叉或绿柱；30 分钟 K 线的
MA5 ≤ MA20。把 30 分钟尺度换成 60 分钟或者 15 分钟，会更好吗？回测一下。」

## 口径（只改这两条的尺度，其余一字不动）

  买入（现役）：K 线站上 5 日线 + 30min 红柱/金叉 + 30min MA5≥MA20
               + 60min 红柱 + 价≥当日 VWAP + 14:00/14:30 窗口 + 信号连续 2 根
  卖出（现役）：below(价<5日线) + green(30min 死叉/绿柱) + m5dn(30min MA5≤MA20)
               + 冷却 16 根（无死区/无移动止盈/无硬止损）
  引擎：bt_tranche.run_tranche + plan_for("user")，33 只、100 万/只、真实成交约束

  变体只动 `sell_macd_tf` / `sell_ma_tf`（core/strategies.py::sig_user 新参数，
  默认 "m30" 时走原代码，逐字不变）：
    · m60：用「30min bar 收盘时已走完的最后一根 60min」的 hist<0/死叉、价 MA5≤MA20
    · m15：同上，用 15min 已走完的最后一根
  买入侧 m5up（30min MA5≥MA20）不换 —— 用户问的是卖出条件。

## 两种尺度各自的区间（⚠️ 决定能不能直接比）

  · 60min：data/m60.json 1023 根 ≈ 1 年 → 覆盖 30min 全期（~6 个月），可直接比
  · 15min：新浪只给 1023 根 ≈ 64 交易日（2026-09-08 起）→ **只能与同窗口基线比**；
    30min 全期还含 7~8 月，直接比会把「窗口不同」记成「变体变差」

分段：按各自窗口 bar 数三等分；判据沿用四道关（Δ超额、配对 t、三段同向、逐只改善数）。
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "core"))

import strategies as S                                        # noqa: E402
import bt_tranche as BT                                        # noqa: E402
from backtest import DATA, get_ctx, plan_for, summarize        # noqa: E402

WL = json.loads((HERE / "watchlist.json").read_text(encoding="utf-8"))["stocks"]
CODES = [s for s in WL if (DATA / f"{s['code']}.json").exists()]
NAME = {s["code"]: s["name"] for s in CODES}
CTX = {s["code"]: get_ctx(s["code"]) for s in CODES}

SEGS = ((0.0, 1 / 3), (1 / 3, 2 / 3), (2 / 3, 1.0))


def _a15(c, st):
    """该标的 15min 指标就绪后的第一根 30min bar 下标。"""
    for i in range(st, len(c["m30"])):
        if (c["m15_hist"][i] is not None
                and c["m15_ma5_at"][i] is not None
                and c["m15_ma20_at"][i] is not None):
            return i
    return len(c["m30"]) - 1


A15 = {s["code"]: _a15(*CTX[s["code"]]) for s in CODES}


def _fn(macd_tf: str, ma_tf: str):
    def fn(cc, i, cost=None, peak=None, hold_days=0, P=None,
           entry_atr=None, last_exit_i=None):
        return S.sig_user(cc, i, cost=cost, peak=peak, hold_days=hold_days, P=P,
                          entry_atr=entry_atr, last_exit_i=last_exit_i,
                          sell_macd_tf=macd_tf, sell_ma_tf=ma_tf)
    return fn


def run(macd_tf: str = "m30", ma_tf: str = "m30", a_map=None, seg=None):
    """a_map: code→起始下标（15min 窗口用）；seg: (lo, hi) 分段。"""
    plan = plan_for("user")
    fn = _fn(macd_tf, ma_tf)
    out = {}
    for s in CODES:
        code = s["code"]
        c, st = CTX[code]
        a0 = st if a_map is None else max(st, a_map[code])
        if seg is None:
            r = BT.run_tranche(c, fn, a0, plan)
        else:
            n = len(c["m30"]) - a0
            a = a0 + int(n * seg[0])
            b = a0 + int(n * seg[1]) - 1
            cc = {k: (v[:b + 1] if isinstance(v, list) else v) for k, v in c.items()}
            r = BT.run_tranche(cc, fn, a, plan)
        r["code"] = code
        out[code] = r
    return out


def m_of(rows) -> dict:
    sm = summarize(list(rows.values()))
    pnl, hold = [], []
    for code, r in rows.items():
        c = CTX[code][0]
        idx = {b["dt"]: k for k, b in enumerate(c["m30"])}
        for t in r["trade_list"]:
            pnl.append(t["pnl"])
            if t["in"] in idx and t["out"] in idx:
                hold.append(idx[t["out"]] - idx[t["in"]])
    return {"ret": sm["ret"], "excess": sm["excess"], "mdd": sm["mdd"],
            "trades": sm["trades"], "win": sm["win"],
            "rr": sm["ret"] / abs(sm["mdd"]) if sm["mdd"] else 0.0,
            "avg": sum(pnl) / len(pnl) if pnl else 0.0,
            "hold": sum(hold) / len(hold) if hold else 0.0, "n": len(pnl)}


def dstat(base, cur):
    keys = [c for c in base if c in cur]
    d = [(cur[c]["excess"] - base[c]["excess"]) * 100 for c in keys]
    m = sum(d) / len(d)
    sd = math.sqrt(sum((x - m) ** 2 for x in d) / (len(d) - 1))
    t = m / (sd / math.sqrt(len(d))) if sd > 1e-12 else 0.0
    return d, m, t


def _line(tag, m, dm=None, t=None, ci=None, pos=None, neg=None, same=None, extra=""):
    s = (f"{tag:<22}{m['ret']*100:>8.2f}%{m['excess']*100:>8.2f}%"
         f"{m['mdd']*100:>8.2f}%{m['rr']:>6.2f}{m['trades']:>6.1f}"
         f"{m['win']*100:>6.1f}%{m['hold']:>7.1f}")
    if dm is not None:
        s += f"{dm:>+8.2f}{t:>7.2f}{('±%.1f' % ci):>8}{f'{pos}/{neg}':>7}{same:>4}/3"
    if extra:
        s += "  " + extra
    return s


def _hdr(has_stat=True):
    h = (f"{'方案':<22}{'收益':>9}{'超额':>9}{'回撤':>9}{'比值':>6}{'笔数':>6}"
         f"{'胜率':>7}{'持仓根':>7}")
    if has_stat:
        h += f"{'Δ超额':>8}{'t':>7}{'95%CI':>8}{'改/差':>7}{'同向':>5}"
    return h


def selfcheck() -> None:
    """闸门：默认 m30/m30 必须 == data/backtest.json 的 user 汇总（逐字段全等）"""
    bt = json.loads((DATA / "backtest.json").read_text(encoding="utf-8"))["user"]["summary"]
    m = m_of(run())
    for k in ("ret", "excess", "mdd", "trades", "win"):
        assert abs(m[k] - bt[k]) < 1e-9, (k, m[k], bt[k])


def part_a() -> None:
    print("A. 数据 / 窗口 / 自检")
    m30r = [(c["m30"][st]["dt"], c["m30"][-1]["dt"], len(c["m30"]) - st)
            for c, st in CTX.values()]
    print(f"  标的 {len(CODES)} 只｜30min 评测区间 {min(x[0] for x in m30r)[:10]} ~ "
          f"{max(x[1] for x in m30r)[:10]}（均 {sum(x[2] for x in m30r)/len(m30r):.0f} 根/只）")
    m60 = [len(c["m60"]) for c, _ in CTX.values()]
    print(f"  60min 数据 {min(m60)}~{max(m60)} 根/只，起点 "
          f"{min(c['m60'][0]['dt'] for c, _ in CTX.values())[:10]} → 覆盖 30min 全期")
    r15 = [(c["m30"][A15[k]]["dt"], len(c["m30"]) - A15[k]) for k, (c, _) in CTX.items()]
    print(f"  15min 就绪起点 {min(x[0] for x in r15)[:10]} ~ {max(x[0] for x in r15)[:10]}"
          f"（均 {sum(x[1] for x in r15)/len(r15):.0f} 根 30min/只 ≈ "
          f"{sum(x[1] for x in r15)/len(r15)/8:.0f} 个交易日）")
    # 自检：默认参数 == 生产 sig_user 直接调用 == data/backtest.json
    selfcheck()
    base = run()
    m = m_of(base)
    bt = json.loads((DATA / "backtest.json").read_text(encoding="utf-8"))
    u = bt["user"]["summary"]
    ok = (abs(m["ret"] - u["ret"]) < 1e-9 and abs(m["excess"] - u["excess"]) < 1e-9
          and abs(m["mdd"] - u["mdd"]) < 1e-9)
    print(f"  自检：默认 m30/m30 回测 收益 {m['ret']*100:.2f}% 超额 {m['excess']*100:.2f}%"
          f" 回撤 {m['mdd']*100:.2f}% == data/backtest.json user "
          f"({'一致 ✅' if ok else '不一致 ❌'})")
    if not ok:
        print(f"    backtest.json：{u['ret']*100:.2f}% / {u['excess']*100:.2f}% / "
              f"{u['mdd']*100:.2f}%")


V60 = [
    ("MACD→60（MA留30）", "m60", "m30"),
    ("MA→60（MACD留30）", "m30", "m60"),
    ("两条都→60", "m60", "m60"),
]


V15 = [
    ("MACD→15（MA留30）", "m15", "m30"),
    ("MA→15（MACD留30）", "m30", "m15"),
    ("两条都→15", "m15", "m15"),
]


def _table(variants, a_map, title, tag_prefix=""):
    print()
    print(title)
    base = run(a_map=a_map)
    b = m_of(base)
    bs = [m_of(run(a_map=a_map, seg=sg))["ret"] for sg in SEGS]
    print(_hdr())
    print("-" * 112)
    print(_line("基线（现役）m30/m30", b))
    rows = []
    for tag, mtf, atf in variants:
        r = run(mtf, atf, a_map=a_map)
        m = m_of(r)
        d, dm, t = dstat(base, r)
        sd = math.sqrt(sum((x - dm) ** 2 for x in d) / (len(d) - 1))
        ci = 1.96 * sd / math.sqrt(len(d))
        pos = sum(1 for x in d if x > 0.01)
        neg = sum(1 for x in d if x < -0.01)
        segs = [m_of(run(mtf, atf, a_map=a_map, seg=sg))["ret"] for sg in SEGS]
        same = sum(1 for x, y in zip(segs, bs) if (x - y) * dm > 0)
        print(_line(tag, m, dm, t, ci, pos, neg, same))
        rows.append((tag, m, dm, t, pos, neg, same, segs))
    print(f"  三分段（收益）：基线 {'/'.join(f'{x*100:+.2f}%' for x in bs)}")
    for tag, m, dm, t, pos, neg, same, segs in rows:
        print(f"  {tag:<22}{'/'.join(f'{x*100:+.2f}%' for x in segs)}  同向 {same}/3")
    return base, rows


def part_b():
    _table(V60, None, "B. 60min 尺度（全期，33 只，与基线同窗口）")


def part_c():
    _table(V15, A15, "C. 15min 尺度（同窗口 = 15min 数据覆盖区间）")


def _masks(c):
    """逐 bar 的两个卖出条件（不含持仓/冷却，仅信号层）"""
    n = len(c["m30"])
    below = [False] * n
    g30 = [False] * n
    ma30 = [False] * n
    g60 = [False] * n
    ma60 = [False] * n
    g15 = [False] * n
    ma15 = [False] * n
    for i in range(n):
        m5, _, _ = S.ma5_live(c, i)
        if m5 is None:
            continue
        below[i] = c["mc"][i] < m5
        h = c["m_hist"][i]
        g30[i] = (h is not None and h < 0) or S.cross_dn(c["m_dif"], c["m_dea"], i)
        a, b = c["m_ma5"][i], c["m_ma20"][i]
        ma30[i] = a is not None and b is not None and (
            a <= b or S.cross_dn(c["m_ma5"], c["m_ma20"], i))
        h60 = c["m60_hist"][i]
        g60[i] = (h60 is not None and h60 < 0) or bool(c["m60_cross_dn"][i])
        a, b = c["m60_ma5_at"][i], c["m60_ma20_at"][i]
        ma60[i] = a is not None and b is not None and (
            a <= b or bool(c["m60_cross_ma_dn"][i]))
        h15 = c["m15_hist"][i]
        g15[i] = (h15 is not None and h15 < 0) or bool(c["m15_cross_dn"][i])
        a, b = c["m15_ma5_at"][i], c["m15_ma20_at"][i]
        ma15[i] = a is not None and b is not None and (
            a <= b or bool(c["m15_cross_ma_dn"][i]))
    return below, g30, ma30, g60, ma60, g15, ma15


def part_d():
    print()
    print("D. 信号层：30min 条件 vs 60min / 15min 条件 的分歧（逐 bar，不含持仓/冷却）")
    n_all = 0
    gd60 = md60 = 0
    b30 = b60 = both = o30 = o60 = 0
    n15 = gd15 = md15 = b30w = b15 = both15 = o30w = o15 = 0
    fwd = {k: {4: [], 8: []} for k in ("o30", "o60", "o30_15", "o15")}

    def add(key, i, code):
        for h in (4, 8):
            fwd[key][h].append((i, code))

    for s in CODES:
        code = s["code"]
        c, st = CTX[code]
        below, g30, ma30, g60, ma60, g15, ma15 = _masks(c)
        for i in range(st, len(c["m30"])):
            n_all += 1
            gd60 += (g30[i] != g60[i])
            md60 += (ma30[i] != ma60[i])
            x30 = below[i] and g30[i] and ma30[i]
            x60 = below[i] and g60[i] and ma60[i]
            b30 += x30
            b60 += x60
            both += (x30 and x60)
            o30 += (x30 and not x60)
            o60 += ((not x30) and x60)
            if x30 and not x60:
                add("o30", i, code)
            if x60 and not x30:
                add("o60", i, code)
            if i >= A15[code]:
                n15 += 1
                gd15 += (g30[i] != g15[i])
                md15 += (ma30[i] != ma15[i])
                x15 = below[i] and g15[i] and ma15[i]
                b30w += x30
                b15 += x15
                both15 += (x30 and x15)
                o30w += (x30 and not x15)
                o15 += ((not x30) and x15)
                if x30 and not x15:
                    add("o30_15", i, code)
                if x15 and not x30:
                    add("o15", i, code)

    print(f"  全期 {n_all} 根 30min bar："
          f"MACD 绿柱/死叉 30↔60 不一致 {gd60/n_all*100:.1f}% ｜ "
          f"MA5≤MA20 30↔60 不一致 {md60/n_all*100:.1f}%")
    print(f"  15min 窗口 {n15} 根："
          f"MACD 30↔15 不一致 {gd15/n15*100:.1f}% ｜ "
          f"MA5≤MA20 30↔15 不一致 {md15/n15*100:.1f}%")
    print()
    print("  卖出三条件全满足的 bar 数（信号层）：")
    print(f"    全期：30min 基线 {b30} ｜ 60min 口径 {b60} ｜ 同 true {both}"
          f" ｜ 只 30min(延迟卖) {o30} ｜ 只 60min(提前卖) {o60}")
    print(f"    15min 窗口：30min 基线 {b30w} ｜ 15min 口径 {b15} ｜ 同 true {both15}"
          f" ｜ 只 30min {o30w} ｜ 只 15min {o15}")

    def _avg_fwd(key, h):
        vals = []
        for i, code in fwd[key][h]:
            mc = CTX[code][0]["mc"]
            if i + h < len(mc):
                vals.append((mc[i + h] / mc[i] - 1) * 10000)
        return (sum(vals) / len(vals) if vals else float("nan")), len(vals)

    # 全样本均值（对照）：同样窗口内任意 bar 的前向收益
    all4, all8, all15_4, all15_8 = [], [], [], []
    for s_ in CODES:
        c, st = CTX[s_["code"]]
        mc = c["mc"]
        for i in range(st, len(mc)):
            if i + 4 < len(mc):
                all4.append((mc[i + 4] / mc[i] - 1) * 10000)
            if i + 8 < len(mc):
                all8.append((mc[i + 8] / mc[i] - 1) * 10000)
            if i >= A15[s_["code"]]:
                if i + 4 < len(mc):
                    all15_4.append((mc[i + 4] / mc[i] - 1) * 10000)
                if i + 8 < len(mc):
                    all15_8.append((mc[i + 8] / mc[i] - 1) * 10000)
    print()
    print(f"  全样本均值（对照）：全期 h=4 {sum(all4)/len(all4):+.1f}bp  h=8 {sum(all8)/len(all8):+.1f}bp"
          f" ｜ 15min 窗口 h=4 {sum(all15_4)/len(all15_4):+.1f}bp  h=8 {sum(all15_8)/len(all15_8):+.1f}bp")
    print()
    print("  分歧 bar 的前向收益（close[i] → close[i+h]，bp）：")
    for key, nm in (("o30", "只 30min 卖（60min 不卖→延迟卖）"),
                    ("o60", "只 60min 卖（提前卖）"),
                    ("o30_15", "只 30min 卖（15min 不卖→延迟卖）"),
                    ("o15", "只 15min 卖（提前卖）")):
        a4, k4 = _avg_fwd(key, 4)
        a8, k8 = _avg_fwd(key, 8)
        print(f"    {nm:<32} h=4 {a4:+7.1f}bp (n={k4:>6})   h=8 {a8:+7.1f}bp (n={k8:>6})")


def part_e():
    """成本敏感：0bp vs 25bp 下，60min 变体的 Δ超额是否还站得住"""
    print()
    print("E. 成本敏感（全期，60min 变体）")
    b25 = m_of(run())
    m25 = {tag: m_of(run(mtf, atf)) for tag, mtf, atf in V60}
    print(f"  25bp（默认）基线：收益 {b25['ret']*100:.2f}% / 超额 {b25['excess']*100:.2f}%")
    for tag, _, _ in V60:
        print(f"  25bp  {tag:<20} 超额 {m25[tag]['excess']*100:6.2f}%"
              f"  Δvs基线 {(m25[tag]['excess']-b25['excess'])*100:+.2f}pt")
    old = (BT.COMM, BT.MIN_COMM, BT.STAMP, BT.SLIP)
    try:
        BT.COMM, BT.MIN_COMM, BT.STAMP, BT.SLIP = 0.0, 0.0, 0.0, 0.0
        b0 = m_of(run())
        m0 = {tag: m_of(run(mtf, atf)) for tag, mtf, atf in V60}
    finally:
        BT.COMM, BT.MIN_COMM, BT.STAMP, BT.SLIP = old
    print(f"  0bp 基线：收益 {b0['ret']*100:.2f}% / 超额 {b0['excess']*100:.2f}%")
    for tag, _, _ in V60:
        print(f"  0bp   {tag:<20} 超额 {m0[tag]['excess']*100:6.2f}%"
              f"  Δvs基线 {(m0[tag]['excess']-b0['excess'])*100:+.2f}pt")


def main() -> None:
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    if which in ("all", "a"):
        part_a()
    if which in ("all", "b"):
        part_b()
    if which in ("all", "c"):
        part_c()
    if which in ("all", "d"):
        part_d()
    if which in ("all", "e"):
        part_e()


if __name__ == "__main__":
    main()
