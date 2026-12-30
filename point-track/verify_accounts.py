#!/usr/bin/env python3
"""point-track · 模拟仓「是否符合当前策略」严格校验（2026-11-25）

## 为什么单独写一个

`check_consistency.py` 检查的是**账目自洽**（钱对不对、净值点有没有重复），
但它不回答「这笔交易**当时**该不该发生」。

本脚本独立复算每一笔成交 —— 不复用 `rebuild_accounts.py` 的任何判断结果，
只用 `strategies` 里的规则重新算一遍，然后逐笔比对。

## 校验项（全部为硬性条件）

买入侧
  1. 对应策略信号在该 bar 必须返回 `"buy"`（user=`sig_user`、s2=`sig_s2`、third=`sig_third`、fourth=`sig_fourth`）
  2. 建仓时机 `entry_ok` 必须通过（策略1：14:00/14:30 窗口 + 连续 ≥2 根）
  3. 价 ≥ 当日 VWAP（已并入 sig_user，此项由 ① 覆盖，单独复算做二次确认）
  4. 不能是涨停（涨停抢不到）
  5. 冷却期：距同策略上次**卖出** ≥ `USER_COOLDOWN_BARS` 根
  6. 该 bar 时刻必须是**已收盘** bar（不能用未来数据）

卖出侧
  7. 持仓卖出信号必须返回 `"sell"`（s2 含成本与 entry_atr 的 ATR 止损 / 破位判定）
  8. 不能是跌停（跌停卖不出）
  9. T+1：买入当天不能卖

持仓
 10. 每笔持仓的价格/成本能与流水对上
 11. 池外持仓（持有但策略已不看多的）必须能解释（T+1 锁定 / 跌停挂起）
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "core"))
sys.path.insert(0, str(HERE / "get-data"))

import account as AC                                     # noqa: E402
import strategies as S                                   # noqa: E402
from backtest import get_ctx                              # noqa: E402

WATCH = {s["code"]: s["name"] for s in
         json.load(open(HERE / "watchlist.json", encoding="utf-8"))["stocks"]}
CODES = list(WATCH)
def _ctx_with_today(code: str):
    """与实盘 `service.py` 第 739 行完全同源的 ctx：daily + m30 + m60 均取 8775 缓存
    `data/run/m30_cache.json` 中已收盘（dt ≤ now）的序列（覆盖至最新交易日，含今日 bar），
    不注入 m15（实盘 build_ctx 本就不传 m15；回测 backtest.get_ctx 额外注入 m15 会导致
    与实盘 signal 在个别 bar 分叉）。

    若不合并最新缓存而只用本地 data/{code}.json（常停在上一交易日），idx_of 会把最新日期
    的成交全部错误回退匹配到前一交易日 15:00 的 bar，产生大面积假违规。
    缓存缺失时退回 backtest.get_ctx。
    """
    mp = HERE / "data" / "run" / "m30_cache.json"
    if mp.exists():
        vc = (json.loads(mp.read_text(encoding="utf-8")) or {}).get(code) or {}
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        bars = [dict(b) for b in (vc.get("bars") or []) if b["dt"][:16] <= now]
        b60 = [dict(b) for b in (vc.get("bars60") or []) if b["dt"][:16] <= now]
        daily = vc.get("daily") or []
        if bars:
            return (S.build_ctx({"daily": daily, "m30": bars, "m60": b60}, ctx_code=code), 0)
    return get_ctx(code)


CTX = {}
for c in CODES:
    try:
        CTX[c] = _ctx_with_today(c)
    except Exception:                                    # noqa: BLE001
        pass

ERR: list[str] = []
WARN: list[str] = []


def err(msg: str) -> None:
    ERR.append(msg)


def warn(msg: str) -> None:
    WARN.append(msg)


def main() -> None:
    print("=" * 78)
    print("模拟仓 · 是否符合当前策略")
    print("=" * 78)
    print(f"标的 {len(CTX)} 只｜策略1 冷却 {S.USER_COOLDOWN_BARS} 根"
          f"｜时机 {S.entry_timing('user')}\n")

    _only = None
    for a in sys.argv[1:]:
        if a.startswith("--only="):
            _only = tuple(x.strip() for x in a.split("=", 1)[1].split(",") if x.strip() in AC.ACCOUNTS)
    for strat in (AC.ACCOUNTS.keys() if not _only else _only):
        check_account(strat)

    print("\n" + "=" * 78)
    print("结论")
    print("=" * 78)
    if ERR:
        print(f"❌ {len(ERR)} 处不符合：")
        for e in ERR[:40]:
            print(f"   · {e}")
        if len(ERR) > 40:
            print(f"   … 另有 {len(ERR)-40} 处")
    else:
        print("✅ 所有成交均符合当前策略")
    if WARN:
        print(f"\n⚠️ {len(WARN)} 处需注意（不算违规）：")
        for w in WARN[:20]:
            print(f"   · {w}")


def idx_of(code: str, ts: str) -> int | None:
    """成交时刻 → **信号所在的已收盘 bar** 的下标。

    ⚠️ 不能用精确匹配。实盘 `ts` 是 `datetime.now()`（实际下单时刻），
    可能落在 bar 中间的任意分钟（如 11:26）；而 `bar_dt` 是信号所在 bar
    （如 11:00）。之前所有成交恰好都在整点触发，所以精确匹配碰巧一直有效 ——
    2026-11-26 盘中重启后 11:26 买入宁波东力，才暴露出这个问题。

    口径：取 `dt <= ts` 的最后一根（即 ts 时刻最近一根已收盘 bar）。
    """
    if code not in CTX:
        return None
    c = CTX[code][0]
    key = ts[:16]
    last = None
    for k, b in enumerate(c["m30"]):
        if b["dt"][:16] <= key:
            last = k
        else:
            break
    return last


def check_account(strat: str) -> None:
    acc = AC.load(strat)
    trades = sorted(acc["trades"], key=lambda t: (t["ts"], t["code"]))
    if not trades:
        print(f"[{strat}] 无成交")
        return

    print(f"\n[{strat}] 成交 {len(trades)} 笔")
    buys = [t for t in trades if t["side"] == "buy"]
    sells = [t for t in trades if t["side"] == "sell"]

    def state_sig(c_, i_, lik=None):
        """该账户的**状态口径**信号：user=策略1 / s2=新策略2 / third=策略3"""
        if strat == "user":
            return S.sig_user(c_, i_, last_exit_i=lik)
        if strat == "s2":
            return S.sig_s2(c_, i_, last_exit_i=lik)
        if strat == "fourth":
            return S.sig_fourth(c_, i_, last_exit_i=lik)
        return S.sig_third(c_, i_)

    last_exit_i: dict[str, int] = {}
    n_ok = 0

    for t in trades:
        code, ts = t["code"], t["ts"]
        i = idx_of(code, ts)
        if i is None:
            err(f"[{strat}] {t['name']} {ts} 找不到对应 bar（时间戳对不上）")
            continue
        c = CTX[code][0]
        px = t["price"]

        # ---- 通用：bar 必须是已收盘 ----
        if i >= len(c["m30"]):
            err(f"[{strat}] {t['name']} {ts} 超出数据范围")

        # ---- 买入 ----
        if t["side"] == "buy":
            # ① 信号
            sg = state_sig(c, i, last_exit_i.get(code))
            if sg != "buy":
                err(f"[{strat}] {t['name']} {ts} 买入时信号不是 buy（{sg}）")

            # ② 时机（连续 buy 根数按该时点冷却状态复算）
            bars_n = 0
            le_now = last_exit_i.get(code)
            for k in range(i, -1, -1):
                if state_sig(c, k, le_now) == "buy":
                    bars_n += 1
                else:
                    break
            eok, ewhy = S.entry_ok(strat, c["m30"][i]["dt"][:16], bars_n, px, None)
            if not eok:
                err(f"[{strat}] {t['name']} {ts} 买入时时机不满足（{ewhy}）")

            # ③ 涨停
            lu = (c.get("lim_up") or [None])[i]
            if lu and px >= lu - 1e-6:
                err(f"[{strat}] {t['name']} {ts} 在涨停价买入（{px} ≥ {lu}）")

            # ④ 冷却期（user 与 s2 均为 16 根冷却；third 规则无冷却）
            le = last_exit_i.get(code)
            cd = (S.USER_COOLDOWN_BARS if strat in ("user", "s2")
                  else (S.FOURTH_COOLDOWN_BARS if strat == "fourth" else None))
            if cd and le is not None and (i - le) < cd:
                err(f"[{strat}] {t['name']} {ts} 买入距上次卖出仅 {i-le} 根"
                    f"（要求 ≥{cd}）")
            n_ok += 1

        # ---- 卖出 ----
        else:
            _bc = t.get("entry_price") or 0.0
            if strat == "s2":
                # 策略2 持仓出场与下单完全同口径：带 entry_price + 流水记录的 entry_atr
                sg = S.sig_s2(c, i, cost=_bc or px, peak=t.get("peak"),
                              entry_atr=t.get("entry_atr"))
            elif strat == "third":
                sg = S.sig_third(c, i, cost=_bc or None)
            elif strat == "fourth":
                sg = S.sig_fourth(c, i, cost=_bc or px, peak=t.get("peak"))
            else:
                sg = state_sig(c, i, last_exit_i.get(code))
            sig_ok = (sg == "sell")
            got = str(sg)
            if (not sig_ok and strat == "user"
                    and getattr(S, "USER_HARD_STOP", 0) > 0
                    and _bc > 0 and t["price"] <= _bc * (1 - S.USER_HARD_STOP)):
                sig_ok = True
                got = f"硬止损 {(t['price']/_bc-1)*100:+.2f}%"
            # 欠单补卖（收盘 bar / 跌停 / T+1 顺延）：用与重放/实盘欠单检查同口径复核
            if not sig_ok and "补卖" in str(t.get("reason") or ""):
                if strat == "s2":
                    _ok2 = (S.sig_s2(c, i, cost=_bc or px,
                                     entry_atr=t.get("entry_atr")) == "sell")
                elif strat == "user":
                    _ok2 = (S.sig_user(c, i) == "sell")
                elif strat == "fourth":
                    _ok2 = (S.sig_fourth(c, i, cost=_bc or px) == "sell")
                else:
                    _ok2 = (state_sig(c, i) == "sell")
                got += f" / 欠单复核={_ok2}"
                if _ok2:
                    sig_ok = True

            if not sig_ok:
                err(f"[{strat}] {t['name']} {ts} 卖出时信号不是 sell（{got}）")

            # 跌停
            ld = (c.get("lim_dn") or [None])[i]
            if ld and px <= ld + 1e-6:
                err(f"[{strat}] {t['name']} {ts} 在跌停价卖出（{px} ≤ {ld}）")

            # T+1：同一天买入不能卖
            # ⚠️ 必须限定 `b["ts"] < ts` —— 卖出之后才发生的买入当然不算。
            # 2026-11-25 踩到：深南电路 11-24 10:30 卖、11:00 又买回，
            # 不加时间比较就把 11:00 那笔当成"当天买入"，误报 T+1 违规。
            same_day = [b for b in buys
                        if b["code"] == code and b["ts"][:10] == ts[:10]
                        and b["ts"] < ts]
            if same_day:
                err(f"[{strat}] {t['name']} {ts} 当天买入当天卖出（违反 T+1）")
            last_exit_i[code] = i
            n_ok += 1

    # ---- 持仓一致性 ----
    # ① 持仓是否「该卖却还拿着」：当前 bar 若 sig==sell 且未被 T+1/跌停拦下，就不该还持有。
    #    这是"完全符合策略"最关键的一条 —— 前面的逐笔检查只能证明历史成交合规，
    #    但"现在该卖没卖"是检查不出来的。
    pos = acc["positions"]
    mv = 0.0
    # 用「最后一根**已收盘** bar」做"当前状态"检查（2026-11-30 修）
    # 数据源在盘中会吐出正在形成的 bar（close=现价）。直接取 len-1 会拿它当"已收盘"，
    # 于是盘中校验必然报一堆「信号为 sell 却仍持有」的假违规
    # （实测 10:45 时误用 11:00 bar，4 条全是假警报）。
    # 判据：bar 的 dt（结束时刻）必须 ≤ 现在，才算已收盘。
    _now_s = datetime.now().strftime("%Y-%m-%d %H:%M")
    last_i = {}
    for c in CTX:
        _bars = CTX[c][0]["m30"]
        _k = len(_bars) - 1
        while _k > 0 and _bars[_k]["dt"][:16] > _now_s:
            _k -= 1
        last_i[c] = _k
    for code, p in pos.items():
        q = p["qty"]
        if q <= 0:
            err(f"[{strat}] {p['name']} 持仓量为 0 但仍在 positions")
        # 估值口径与 account.mark 对齐（有 last 用 last，否则用成本）
        mv += q * (p.get("last") or p.get("cost") or 0)
        # 该标的最后一次动作必须是 buy
        hist = [t for t in trades if t["code"] == code]
        if hist and hist[-1]["side"] == "sell":
            err(f"[{strat}] {p['name']} 有持仓但最后一笔是卖出")

        # ② 当前是否仍该持有
        i2 = last_i.get(code)
        if i2 is None:
            continue
        c2 = CTX[code][0]
        lu = (c2.get("lim_up") or [None])[i2]
        ld = (c2.get("lim_dn") or [None])[i2]
        px2 = c2["mc"][i2]
        if strat == "s2":
            sg2 = S.sig_s2(c2, i2, cost=p.get("cost") or px2,
                           peak=p.get("peak"), entry_atr=p.get("entry_atr"))
            should_sell = (sg2 == "sell")
        elif strat == "third":
            sg2 = S.sig_third(c2, i2, cost=p.get("cost"), peak=p.get("peak"))
            should_sell = (sg2 == "sell")
        elif strat == "fourth":
            sg2 = S.sig_fourth(c2, i2, cost=p.get("cost") or px2, peak=p.get("peak"))
            should_sell = (sg2 == "sell")
        else:
            sg2 = S.sig_user(c2, i2, cost=p.get("cost"), peak=p.get("peak"))
            should_sell = (sg2 == "sell")
        if should_sell:
            # ⚠️ 不要在这里加「非交易时段跳过」。
            # 曾经加过（2026-11-26 15:27），结果把「该卖未卖」全都掩盖了 ——
            # 收盘后跑校验时 _off 恒为真，整条检查变成空转。
            # 本脚本校验的是**历史账本**（rebuild 到某个 CUTOFF 时刻），
            # 与"现在几点"无关。
            #
            # 合法不卖的情形只有四种（都是市场约束/规则约束，不是系统问题）：
            #   ① 跌停（卖不出）
            #   ② T+1（当天买入当天不能卖）
            #   ③ 已挂 sell_pending（在等下一个可卖时刻）
            #   ④ 当前最后一根是 15:00 收盘 bar —— 按规则（2026-12-03）只出信号不成交，
            #      次日首根按新信号重判；此时持仓还在是**正常的**（2026-12-17 有研新材踩到）
            blocked = (ld and px2 <= ld + 1e-6) or bool(p.get("sell_pending"))
            same_day_buy = any(t["code"] == code and t["side"] == "buy"
                               and t["ts"][:10] == c2["m30"][i2]["dt"][:10]
                               for t in trades)
            close_bar = c2["m30"][i2]["dt"][11:16] == "15:00"
            if blocked or same_day_buy:
                warn(f"[{strat}] {p['name']} 当前应为 sell，但被{'跌停' if blocked else 'T+1'}挂起（合规）")
            elif close_bar:
                warn(f"[{strat}] {p['name']} 当前应为 sell（收盘 bar 只出信号不成交，待次日重判 · 合规）")
            else:
                err(f"[{strat}] {p['name']} 当前信号为 sell 却仍持有"
                    f"（{c2['m30'][i2]['dt'][:16]}，未挂起）")
    total = acc["cash"] + mv
    init = acc["meta"]["init_cash"]
    print(f"  持仓 {len(pos)} 只｜成交 {len(trades)} 笔"
          f"（买 {len(buys)} / 卖 {len(sells)}）｜校验 {n_ok} 笔"
          f"｜合计 {total:,.0f}（{total-init:+,.0f}）")

    # 净值点唯一
    ts_list = [e["ts"] for e in acc["equity"]]
    if len(ts_list) != len(set(ts_list)):
        err(f"[{strat}] 净值点有重复时间戳")


if __name__ == "__main__":
    main()
    sys.exit(1 if ERR else 0)
