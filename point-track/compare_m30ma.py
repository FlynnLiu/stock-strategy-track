#!/usr/bin/env python3
"""point-track · 用户策略「加不加 30 分钟 MA5/MA20」A/B 对比

只在用户基准策略上做实验，不动自研策略：
  A（对照）= 原始：K线 vs MA5 + MA5 斜率 + 30min MACD
  B（增强）= A + 买入另需 30min「MA5 上穿或站上 MA20」/ 卖出另需「MA5 下穿或跌破 MA20」

输出：绝对收益、超额收益（vs 买入持有）、最大回撤、笔数、胜率，以及逐标的胜负。
用法：python compare_m30ma.py [--detail]
"""
# [STATUS:ACTIVE] 页面数据（结论已固化 USER_USE_M30_MA=True，改策略后须重跑以刷新页面）
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "core"))

import strategies as S          # noqa: E402
from backtest import DATA, get_ctx, plan_for, summarize   # noqa: E402
import bt_tranche as BT                                     # noqa: E402


def run_variant(codes: list[dict], use_ma: bool) -> list[dict]:
    rows = []
    for s in codes:
        if not (DATA / f"{s['code']}.json").exists():
            continue
        ctx, start_i = get_ctx(s["code"])

        def fn(c, i, cost=None, peak=None, hold_days=0, P=None,
               entry_atr=None, last_exit_i=None, _u=use_ma):
            # 口径固定为「原始基准」（关掉 2026-11-20 新增的 MACD 均线条件），
            # 否则实盘默认值一变，这个 A/B 的"A 原始"就不再是原始了。
            return S.sig_user(c, i, cost=cost, peak=peak, hold_days=hold_days, P=P,
                              entry_atr=entry_atr, last_exit_i=last_exit_i,
                              use_m30_ma=_u, use_dif_ma_buy=False,
                              use_dif_slope_buy=False, use_dif_slope_sell=False,
                              use_dif_ma_sell=False)

        r = BT.run_tranche(ctx, fn, start_i, plan_for("user"))
        r["code"], r["name"] = s["code"], s["name"]
        rows.append(r)
    return rows


def main() -> None:
    codes = json.loads((HERE / "watchlist.json").read_text(encoding="utf-8"))["stocks"]
    a = run_variant(codes, False)
    b = run_variant(codes, True)
    sa, sb = summarize(a), summarize(b)
    detail = "--detail" in sys.argv

    print(f"标的数 {len(a)}（有行情缓存的）")
    print("=" * 78)
    print(f"{'版本':16s}{'收益':>10s}{'绝对':>10s}{'超额':>10s}{'回撤':>9s}{'笔数':>7s}{'胜率':>8s}")
    for nm, s in (("A 原始（对照）", sa), ("B 加30min均线", sb)):
        print(f"{nm:16s}{s['ret']*100:>9.2f}%{s['ret']*100:>9.2f}%"
              f"{s['excess']*100:>9.2f}%{s['mdd']*100:>8.2f}%{s['trades']:>7.1f}{s['win']*100:>7.1f}%")
    print(f"{'买入持有':16s}{sb['bh']*100:>9.2f}%{sb['bh']*100:>9.2f}%{0.0:>9.2f}%")
    print("=" * 78)
    d_ret, d_ex = (sb["ret"] - sa["ret"]) * 100, (sb["excess"] - sa["excess"]) * 100
    verdict = "更好 → 建议加入" if sb["excess"] > sa["excess"] else "更差 → 不建议加入"
    print(f"B − A：收益率 {d_ret:+.2f} pt｜超额 {d_ex:+.2f} pt｜回撤 {(sb['mdd']-sa['mdd'])*100:+.2f} pt")
    print(f"结论：{verdict}")

    if detail:
        am = {r["code"]: r for r in a}
        win = lose = tie = 0
        print("\n逐标的（超额收益 B − A）：")
        diff = []
        for r in b:
            ra = am.get(r["code"])
            if not ra:
                continue
            d = (r["excess"] - ra["excess"]) * 100
            diff.append((d, r["name"], ra["excess"] * 100, r["excess"] * 100,
                         ra["trades"], r["trades"]))
            if d > 0.01:
                win += 1
            elif d < -0.01:
                lose += 1
            else:
                tie += 1
        diff.sort(key=lambda x: -x[0])
        for d, nm, ea, eb, ta, tb in diff[:8]:
            print(f"  {nm:8s} {ea:+7.2f}% → {eb:+7.2f}%  ({d:+.2f} pt)  笔数 {ta}→{tb}")
        print("  ...")
        for d, nm, ea, eb, ta, tb in diff[-5:]:
            print(f"  {nm:8s} {ea:+7.2f}% → {eb:+7.2f}%  ({d:+.2f} pt)  笔数 {ta}→{tb}")
        print(f"\nB 更好的标的 {win} 只 / 更差 {lose} 只 / 持平 {tie} 只")

    # 落盘供页面展示
    (HERE / "data" / "compare_m30ma.json").write_text(json.dumps({
        "meta": {"built": __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M"),
                 "n": len(a)},
        "A": {"summary": sa, "rows": a}, "B": {"summary": sb, "rows": b},
        "verdict": {"diff_ret": d_ret, "diff_excess": d_ex,
                    "adopt": sb["excess"] > sa["excess"]},
    }, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
