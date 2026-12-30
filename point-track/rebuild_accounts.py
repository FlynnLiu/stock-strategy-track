#!/usr/bin/env python3
"""point-track · 模拟仓回溯重建（策略1 / 策略2 / 策略3 / 策略4 四本账；2026-12-28 增定向回溯）

四策略内部键（与 `core/account.py::ACCOUNTS`、`service.py` 完全一致）：
  · `user`  = 策略1 · 用户基准（5日线）
  · `s2`    = 策略2 · 新策略2（5日线防贴顶增强 + 2×ATR 自适应止损，夹紧 3%~15%）
  · `third` = 策略3 · 60min
  · `fourth` = 策略4 · 资金流 CMF-Pro（8%硬止损 + 短期踩踏 + 双共振离场）

定向安全回溯（推荐用于新策略上线，绝不覆盖现有实盘账本）：
  `python3 rebuild_accounts.py --only=fourth --with-cache`
  · `--only=k1,k2`：只重放并落盘指定账户；归档移动也只移动这些账户的文件，
    其它账户的 account_*.json / .csv / .log / swings_*.csv 原地分毫不动。
  · `--with-cache`：在本地 data/{code}.json 历史尾部拼接 8775 服务缓存
    data/run/m30_cache.json 中更新的已收盘 30min bar（与实盘最新交易日齐平）。

安全与一致性保证：
  1. `replay_build()` 是**纯函数**：运行期间强制 `AC.JOURNAL_ENABLED = False`（`try/finally` 恢复），
     绝不向任何 `.log` / `.csv` 追加写；`--dry-run` **绝不触碰、绝不删除任何磁盘文件**
     （修复了旧版 dry-run 也先 unlink CSV 的危险缺陷）。
  2. 正式落盘**先算完、后动盘**：全部内存重放完成并通过基本健康断言后，才把现有
     `data/account_*.json` 以及 `data/run/` 下的旧 `account_*.log/.csv`、`swings_*.csv`
     **移动到归档目录** `data/archive/<ts>-s123-rebuild/`（含已退役的 both/mine 残留文件，活动目录零残留），
     随后写入三本新账本的 JSON、`swings_<k>.csv`，并按新账本 `trades` **精确重写** `.log` 与 `.csv`，
     保证 JSON 成交笔数 == CSV 行数 == LOG 行数、现金流水余额逐笔一致。
  3. 规则与 `service.py` 实盘一致：
     · 从 `START`（默认 2026-12-07 10:00）起按本地已收盘 30min bar 收盘价重放；
     · 15:00 收盘 bar 只算信号不成交，触发卖出挂 `sell_pending` 顺延次日；跌停挂欠单、涨停不买；
     · T+1（当日买入不可当日卖）；同 bar 卖出后不买回；欠单在卖出理由消失后取消；
     · 买入时机 `S.entry_ok(strat, ...)`（策略1/2：14:00~14:30 窗口 + 连续确认2根；策略3：14:00 单时点）；
     · `s2` 持仓卖出用带成本与 `entry_atr` 的 `S.sig_s2`（含 ATR 止损与破位），买入时把该 bar 的
       `ctx["m_atr"][i]` 存进持仓 `entry_atr`（卖出流水同时记 `entry_atr` 供对账复现）。
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "core"))
sys.path.insert(0, str(HERE / "get-data"))

import account as AC
import market_calendar as MC          # noqa: E402
import fetch_kline as FK              # noqa: E402
import limits as LIM                  # noqa: E402
import strategies as S                # noqa: E402

START = "2026-12-07 10:00"
CUTOFF = None                         # None = 当前时刻；或显式 "YYYY-MM-DD HH:MM" 便于离线复现

USE_LOCAL = not ("--live" in sys.argv
                 or os.environ.get("PT_REBUILD_LIVE", "") == "1")
DRY_RUN = ("--dry-run" in sys.argv
           or os.environ.get("PT_REBUILD_DRY", "") == "1")
EMIT_JSON = "--json" in sys.argv
WITH_CACHE = "--with-cache" in sys.argv


def _parse_only() -> tuple[str, ...] | None:
    for a in sys.argv[1:]:
        if a.startswith("--only="):
            vals = tuple(x.strip() for x in a.split("=", 1)[1].split(",")
                         if x.strip() in AC.ACCOUNTS)
            return vals or None
    return None


ONLY_KEYS: tuple[str, ...] | None = _parse_only()


def _closed(dt: str, now: str) -> bool:
    return dt[:16] <= now[:16]


def _load_local(code: str):
    """从 data/{code}.json 读（已含前复权修正与 m60）→ (daily, m30, m60)"""
    d = json.loads((HERE / "data" / f"{code}.json").read_text(encoding="utf-8"))
    daily = d.get("daily") or []
    bars = d.get("m30") or []
    b60 = d.get("m60")
    if not b60:
        try:
            b60 = json.loads((HERE / "data" / "m60.json").read_text(
                encoding="utf-8")).get(code) or []
        except Exception:                                   # noqa: BLE001
            b60 = []
    return daily, bars, b60


def _merge_cache_tail(code: str, daily: list, bars: list, b60: list):
    """把 data/run/m30_cache.json 中比本地 bars 更新的已收盘 30min bar 追加到尾部。

    历史 bars 与历史 daily 保持原样（保证 12-25 及之前信号与本地回测逐位同源），
    只追加 dt > bars[-1].dt 且 dt <= cutoff 的新 bar；daily 同样只追加 date > 本地最后日期的行。
    """
    mp = HERE / "data" / "run" / "m30_cache.json"
    if not mp.exists():
        return daily, bars, b60
    try:
        vc = (json.loads(mp.read_text(encoding="utf-8")) or {}).get(code) or {}
    except Exception:
        return daily, bars, b60
    cb = vc.get("bars") or []
    if not cb or not bars:
        return daily, bars, b60
    now = CUTOFF or datetime.now().strftime("%Y-%m-%d %H:%M")
    last_local_dt = bars[-1]["dt"]
    last_local_day = daily[-1]["date"] if daily else bars[-1]["date"]
    # 重叠收盘价一致性护栏（若有除权大幅偏差则拒绝盲拼）
    local_map = {b["dt"]: b["close"] for b in bars[-40:]}
    diffs = [abs(x["close"] / local_map[x["dt"]] - 1.0)
             for x in cb if x["dt"] in local_map and local_map[x["dt"]] > 0]
    if diffs and max(diffs) > 0.01:
        print(f"   ⚠ {code} 缓存与本地重叠价差 {max(diffs):.2%} > 1%，跳过缓存尾部拼接（防复权断层）")
        return daily, bars, b60
    new_bars = [dict(x) for x in cb
                if x["dt"] > last_local_dt and _closed(x["dt"], now)]
    new_daily = [dict(x) for x in (vc.get("daily") or [])
                 if x.get("date", "") > last_local_day and x.get("date", "") <= now[:10]]
    new_b60 = [dict(x) for x in (vc.get("bars60") or [])
               if x["dt"] > (b60[-1]["dt"] if b60 else "") and _closed(x["dt"], now)]
    if new_bars:
        bars = list(bars) + new_bars
    if new_daily:
        daily = list(daily) + new_daily
    if new_b60 and b60:
        b60 = list(b60) + new_b60
    return daily, bars, b60


def ctx_with_history(code: str, with_cache: bool = False):
    """→ (ctx, start_i)：带完整历史预热指标，末尾截断到最后一根已收盘 bar。"""
    if USE_LOCAL:
        daily, bars, b60 = _load_local(code)
        if with_cache or WITH_CACHE:
            daily, bars, b60 = _merge_cache_tail(code, daily, bars, b60)
        if not bars:
            raise ValueError("本地无 30min 数据")
    else:
        bars = FK.fetch_30m(code)
        daily = FK.fetch_daily(code)
        bars = FK.align_m30(daily, bars)
        b60 = FK.align_m30(daily, FK.fetch_60m(code))
    ctx = S.build_ctx({"daily": daily, "m30": bars, "m60": b60}, ctx_code=code)
    now = CUTOFF or datetime.now().strftime("%Y-%m-%d %H:%M")
    start = next((i for i, b in enumerate(bars) if b["dt"][:16] >= START), None)
    if start is None:
        return ctx, None
    end = len(bars) - 1
    while end >= start and not _closed(bars[end]["dt"], now):
        end -= 1
    if end < start:
        return ctx, None
    ctx["_end"] = end
    return ctx, start


def _ensure_m60_fresh() -> None:
    """确保 data/m60.json 覆盖最近交易日（与 verify_accounts 同源）。非交易日取上周五比对。"""
    from datetime import timedelta
    mp = HERE / "data" / "m60.json"
    _d = datetime.now()
    for _ in range(10):
        if MC.is_trading_day(_d):
            break
        _d -= timedelta(days=1)
    today = _d.strftime("%Y-%m-%d")
    stale = True
    if mp.exists():
        try:
            d = json.loads(mp.read_text(encoding="utf-8"))
            ends = [v[-1]["dt"][:10] for v in d.values() if v]
            stale = (not ends) or (max(ends) < today)
        except Exception:                                   # noqa: BLE001
            stale = True
    if not stale:
        print(f"m60 缓存已是最新（最近交易日 {today}），跳过更新")
        return
    print(f"⚠️ m60 缓存早于最近交易日 {today} → 先更新，否则校验口径分叉")
    try:
        import subprocess
        r = subprocess.run([sys.executable, str(HERE / "fetch_m60.py"), "--all"],
                           capture_output=True, text=True, timeout=600)
        tail = (r.stdout or "").strip().split("\n")[-1:]
        print("   " + (" / ".join(tail) if tail else f"返回码 {r.returncode}"))
    except Exception as e:                                  # noqa: BLE001
        print(f"   ⚠️ 更新异常（{type(e).__name__}），继续重放")


def _s2_hold_sig(ctx: dict, i: int, pos: dict) -> tuple[str | None, str]:
    """策略2 持仓出场判断 → (信号, 触发原因说明)。与实盘下单循环完全同口径。"""
    px = ctx["mc"][i]
    cost = pos.get("cost") or 0.0
    eatr = pos.get("entry_atr")
    sig = S.sig_s2(ctx, i, cost=cost, peak=pos.get("peak"), entry_atr=eatr)
    if sig != "sell":
        return None, ""
    if cost > 0 and eatr and eatr > 0:
        w = min(max(S.S2_ATR_STOP_K * eatr / cost, S.S2_ATR_STOP_MIN), S.S2_ATR_STOP_MAX)
        if px / cost - 1.0 <= -w:
            return "sell", f"s2 ATR止损（线 -{w*100:.2f}%）"
    return "sell", "s2 破位卖出"


def replay_build(stocks: list[dict] | None = None,
                 cash0: float | None = None,
                 verbose: bool = True,
                 stats: dict | None = None,
                 only_keys: tuple[str, ...] | None = None,
                 with_cache: bool = False) -> dict[str, dict]:
    """纯函数重放指定账本（默认全部）→ {key: acc}。**绝不落盘、不追加日志。**"""
    prev_j = AC.JOURNAL_ENABLED
    AC.JOURNAL_ENABLED = False
    try:
        return _replay_impl(stocks=stocks, cash0=cash0, verbose=verbose, stats=stats,
                            only_keys=only_keys, with_cache=with_cache)
    finally:
        AC.JOURNAL_ENABLED = prev_j


def _replay_impl(stocks: list[dict] | None = None,
                 cash0: float | None = None,
                 verbose: bool = True,
                 stats: dict | None = None,
                 only_keys: tuple[str, ...] | None = None,
                 with_cache: bool = False) -> dict[str, dict]:
    tkeys = tuple(k for k in AC.ACCOUNTS if (only_keys is None or k in only_keys))
    stocks = stocks if stocks is not None else FK.load_watchlist()
    n = len(stocks)
    cash0 = float(cash0) if cash0 is not None else AC.initial_cash(n)
    ts_tag = datetime.now().strftime("%Y%m%d-%H%M%S")

    accs = {}
    for k in tkeys:
        accs[k] = {
            "meta": {"key": k, "name": AC.ACCOUNTS[k]["name"], "start": START[:10],
                     "init_cash": cash0, "amount_per_trade": AC.AMOUNT,
                     "reset_note": f"{ts_tag} 从 {START} 重放（按已收盘 bar 统一估值）"},
            "cash": cash0, "positions": {}, "trades": [],
            "equity": [{"ts": START[:11] + "09:30", "total": cash0, "mv": 0.0}],
        }

    ctxs, starts = {}, {}
    for s_ in stocks:
        try:
            ctx, start = ctx_with_history(s_["code"], with_cache=with_cache)
        except Exception as e:                              # noqa: BLE001
            if verbose:
                print(f"  跳过 {s_['name']}：{type(e).__name__} {e}")
            continue
        if start is None:
            if verbose:
                print(f"  跳过 {s_['name']}：窗口内无 bar")
            continue
        ctxs[s_["code"]] = ctx
        starts[s_["code"]] = start

    ends = {c: int(ctx.get("_end", len(ctx["m30"]) - 1)) for c, ctx in ctxs.items()}
    by_dt: dict[str, list[str]] = defaultdict(list)
    for code, ctx in ctxs.items():
        for i in range(starts[code], ends[code] + 1):
            by_dt[ctx["m30"][i]["dt"]].append(code)

    order = {s_["code"]: s_ for s_ in stocks}
    idx_of = {c: {ctxs[c]["m30"][j]["dt"]: j
                  for j in range(starts[c], ends[c] + 1)} for c in ctxs}

    cur_bars: dict[str, dict[str, int]] = {}
    last_exit: dict[tuple[str, str], int] = {}
    bar_count = 0

    for dt in sorted(by_dt):
        ts = dt[:16]
        NO_TRADE = dt[11:16] == "15:00"
        price_map: dict[str, float] = {}

        for code in sorted(by_dt[dt]):
            ctx = ctxs[code]
            i = idx_of[code].get(dt)
            if i is None:
                continue
            nm = order[code]["name"]
            px = ctx["mc"][i]
            price_map[code] = px

            _up = (ctx.get("lim_up") or [None])[i]
            _dn = (ctx.get("lim_dn") or [None])[i]
            blocked_buy = LIM.at_limit_up(px, _up)
            blocked_sell = LIM.at_limit_dn(px, _dn)
            _vw = (ctx.get("day_vwap") or [None] * len(ctx["m30"]))[i]

            # ① 各策略状态信号（买入判断 + 连续根数累计）
            sig_state = {}
            if "user" in tkeys:
                sig_state["user"] = S.sig_user(ctx, i, last_exit_i=last_exit.get((code, "user")))
            if "s2" in tkeys:
                sig_state["s2"] = S.sig_s2(ctx, i, last_exit_i=last_exit.get((code, "s2")))
            if "third" in tkeys:
                sig_state["third"] = S.sig_third(ctx, i)
            if "fourth" in tkeys:
                sig_state["fourth"] = S.sig_fourth(ctx, i, last_exit_i=last_exit.get((code, "fourth")))
            _cb = cur_bars.setdefault(code, {})
            for _st in tkeys:
                _cb[_st] = (_cb.get(_st, 0) + 1) if sig_state.get(_st) == "buy" else 0

            # ② 各策略逐个独立处理自己的账本
            for strat in tkeys:
                acc = accs[strat]
                pos = acc["positions"].get(code)
                held = pos is not None

                # 持仓卖出信号（user / third 纯状态；s2 含成本 ATR 止损；fourth 含 8%硬止损/踩踏/双共振）
                hold_sig, hold_reason = sig_state.get(strat), ""
                if held:
                    if strat == "s2":
                        hold_sig, hold_reason = _s2_hold_sig(ctx, i, pos)
                    elif strat == "fourth":
                        hold_sig = S.sig_fourth(ctx, i, cost=pos.get("cost"), peak=pos.get("peak"))
                        if hold_sig == "sell":
                            hold_reason = S.fourth_exit_reason(ctx, i, pos.get("cost"))
                    else:
                        hold_sig = sig_state.get(strat)
                        hold_reason = f"{strat} 卖出信号"

                # --- (a) user 硬止损（仅 USER_HARD_STOP > 0 时生效，默认关闭）---
                if held and strat == "user" and S.USER_HARD_STOP > 0:
                    _hc = pos.get("cost") or 0
                    if _hc > 0 and px <= _hc * (1 - S.USER_HARD_STOP):
                        pos["hs_pending"] = True
                    if pos.get("hs_pending"):
                        if not NO_TRADE and not blocked_sell:
                            _hr = AC.sell(acc, code, px, ts,
                                          f"{strat} 硬止损 −{S.USER_HARD_STOP*100:.0f}%")
                            if not (isinstance(_hr, dict) and _hr.get("blocked") == "t1"):
                                last_exit[(code, strat)] = i
                                continue    # 卖出后本 bar 不再处理其它动作
                        continue            # 已有硬止损欠单，不再做正常买卖

                # --- (b) 欠卖单处理（与 service.py 欠单段一致）---
                if pos and pos.get("sell_pending"):
                    if hold_sig != "sell":
                        pos.pop("sell_pending", None)
                        continue            # 欠单理由已消失 → 取消欠单，本 bar 不立即反向操作
                    if NO_TRADE or blocked_sell:
                        continue            # 收盘 bar / 跌停卖不出 → 保留欠单顺延
                    _r = AC.sell(acc, code, px, ts, "挂起卖单，补卖")
                    if isinstance(_r, dict) and _r.get("blocked") == "t1":
                        continue            # T+1 仍锁，保留欠单下轮再试
                    # 补卖成功 → 记冷却，本 bar 不买回
                    last_exit[(code, strat)] = i
                    continue

                # 同 bar 内刚正常卖出过（上面硬止损已 continue，这里防正常路径内重复）
                if not held:
                    # --- (c) 买入（未持仓）---
                    sig = sig_state[strat]
                    if sig == "buy" and not blocked_buy and not NO_TRADE:
                        _sbt = (cur_bars.get(code) or {}).get(strat, 0)
                        _eok, _ = S.entry_ok(strat, dt, _sbt, px, _vw, now=ts)
                        if _eok:
                            _eatr = (ctx.get("m_atr") or [None] * len(ctx["m30"]))[i] if strat == "s2" else None
                            AC.buy(acc, code, nm, px, ts, f"{strat} 进买入池",
                                   strategy=strat, entry_atr=_eatr)
                    continue

                # --- (d) 持仓正常卖出 ---
                if hold_sig == "sell":
                    if NO_TRADE or blocked_sell:
                        # 收盘 bar 或跌停：挂欠单顺延（与 service.py 完全一致）
                        pos["sell_pending"] = True
                        continue
                    _r = AC.sell(acc, code, px, ts, hold_reason or f"{strat} 卖出")
                    if isinstance(_r, dict) and _r.get("blocked") == "t1":
                        pos["sell_pending"] = True
                    else:
                        last_exit[(code, strat)] = i

        # ---- 统一估值（每根 bar 每个账户只出一个净值点）----
        bar_count += 1
        for k in tkeys:
            AC.mark(accs[k], price_map, ts)

    if stats is not None:
        stats.update({
            "bar_count": bar_count,
            "n_codes": len(ctxs),
            "last_dt": max((ctxs[c]["m30"][ends[c]]["dt"][:16] for c in ends), default="?"),
        })
    return accs


def _rewrite_journals(key: str, acc: dict) -> None:
    """按新账本 `trades` 精确重写 `.csv` 与 `.log`（保证三者笔数与余额 100% 对齐）。"""
    run_dir = HERE / "data" / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    cash = float(acc["meta"].get("init_cash") or 0.0)
    csv_rows, log_lines = [], []
    for t in acc["trades"]:
        side = t.get("side")
        amt = float(t.get("amount") or 0.0)
        fee = float(t.get("fee") or 0.0)
        rec = dict(t)
        if side in ("buy", "add"):
            cash -= (amt + fee)
            tag = "买入" if side == "buy" else "补仓"
            line = (f"{rec['ts']} | {tag} | {rec['code']} {rec['name']} | {rec['qty']}股 @ "
                    f"{rec['price']:.3f} | 金额 {amt:.2f} | 佣金 {fee:.2f} | 余额 {cash:.2f} | {rec['reason']}")
        elif side == "note":
            line = f"{rec['ts']} | 备注 | {rec['code']} {rec['name']} | {rec['reason']}"
        else:
            cash += (amt - fee)
            line = (f"{rec['ts']} | 卖出 | {rec['code']} {rec['name']} | {rec['qty']}股 @ "
                    f"{rec['price']:.3f} | 金额 {amt:.2f} | 费用 {fee:.2f} | "
                    f"盈亏 {rec.get('pnl', 0):+.2f} ({rec.get('pnl_pct', 0):+.2f}%) | "
                    f"持有 {rec.get('hold', '—')} | 余额 {cash:.2f} | {rec['reason']}")
        rec["cash_after"] = round(cash, 2)
        csv_rows.append({c: rec.get(c, "") for c in AC.CSV_COLS} | {"account": key})
        log_lines.append(line)

    cp = run_dir / f"account_{key}.csv"
    with open(cp, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=AC.CSV_COLS)
        w.writeheader()
        w.writerows(csv_rows)
    (run_dir / f"account_{key}.log").write_text(
        ("\n".join(log_lines) + "\n") if log_lines else "", encoding="utf-8")


def _assert_healthy(accs: dict) -> None:
    for k, a in accs.items():
        assert a.get("cash") is not None and a["cash"] > -1.0, f"{k} 现金异常 {a.get('cash')}"
        for c, p in a.get("positions", {}).items():
            assert int(p.get("qty") or 0) > 0, f"{k} {c} 持仓股数非正"
        assert (a.get("meta") or {}).get("total", 0) > 0, f"{k} 总权益非正"


def main() -> None:
    if DRY_RUN:
        print("🔍 DRY-RUN：纯内存重放，不归档、不删除、不写任何账本/CSV/LOG 文件")
        stats: dict = {}
        accs = replay_build(stats=stats, only_keys=ONLY_KEYS, with_cache=WITH_CACHE)
        if EMIT_JSON:
            _out = {}
            for k in accs:
                a = accs[k]
                mv = sum(p["qty"] * (p.get("last") or p["cost"]) for p in a["positions"].values())
                _out[k] = {
                    "n_pos": len(a["positions"]), "cash": a["cash"], "total": a["cash"] + mv,
                    "buys": sum(1 for t in a["trades"] if t["side"] == "buy"),
                    "sells": sum(1 for t in a["trades"] if t["side"] == "sell"),
                    "codes": {p["code"]: p["name"] for p in a["positions"].values()},
                }
            print("__DRYRUN_JSON__" + json.dumps(_out, ensure_ascii=False))
        else:
            for k, a in accs.items():
                print(f"  {AC.ACCOUNTS[k]['name']}: 现金 {a['cash']:,.0f}，持仓 {len(a['positions'])} 只，成交 {len(a['trades'])} 笔")
        return

    if not ONLY_KEYS:
        _ensure_m60_fresh()
    stats = {}
    tkeys = ONLY_KEYS or tuple(AC.ACCOUNTS)
    print(f"开始在内存中重放 {START} 起的 {len(tkeys)} 本账（{' / '.join(tkeys)}，with_cache={WITH_CACHE}）……", flush=True)
    accs = replay_build(stats=stats, only_keys=ONLY_KEYS, with_cache=WITH_CACHE)
    _assert_healthy(accs)
    print("内存重放完成且健康检查通过，开始归档目标旧账并原子替换（未选中账户文件绝不动）。")

    ts_tag = datetime.now().strftime("%Y%m%d-%H%M%S")
    arch = HERE / "data" / "archive" / f"{ts_tag}-{'_'.join(tkeys)}-rebuild"
    arch.mkdir(parents=True, exist_ok=False)

    run_dir = HERE / "data" / "run"
    if ONLY_KEYS:
        for k in tkeys:
            for f in (HERE / "data" / f"account_{k}.json",
                      run_dir / f"account_{k}.log",
                      run_dir / f"account_{k}.csv",
                      run_dir / f"swings_{k}.csv"):
                if f.exists():
                    shutil.move(str(f), str(arch / f.name))
    else:
        for f in sorted((HERE / "data").glob("account_*.json")):
            shutil.move(str(f), str(arch / f.name))
        for pat in ("account_*.log", "account_*.csv", "swings_*.csv"):
            for f in sorted(run_dir.glob(pat)):
                shutil.move(str(f), str(arch / f.name))

    for k in tkeys:
        AC.save(k, accs[k])              # 写 account_<k>.json 并生成新 swings_<k>.csv
        _rewrite_journals(k, accs[k])    # 精确重写 account_<k>.csv / .log

    print(f"\n✅ 重放完成：{stats.get('bar_count', 0)} 根 bar × {stats.get('n_codes', 0)} 只标的"
          f"（{START} ~ {stats.get('last_dt', '?')}，仅已收盘 bar）")
    print(f"   旧账本与旧流水已完整归档 → {arch.relative_to(HERE)}")
    for k in tkeys:
        a = accs[k]
        tot = a["meta"]["total"]
        ini = a["meta"]["init_cash"]
        sells = [t for t in a["trades"] if t["side"] == "sell"]
        wins = sum(1 for t in sells if (t.get("pnl") or 0) > 0)
        print(f"   {AC.ACCOUNTS[k]['name']:20s}: 总资产 {tot/1e4:,.2f} 万（{tot/ini-1:+.2%}），"
              f"持仓 {len(a['positions']):2d} 只，买 {sum(1 for t in a['trades'] if t['side']=='buy')} 笔 / "
              f"卖 {len(sells)} 笔（胜率 {(wins/len(sells)*100 if sells else 0):.1f}%）")


if __name__ == "__main__":
    main()
