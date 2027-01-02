#!/usr/bin/env python3
"""题材追踪 · 种子案例复盘、点时信号回放与规则模拟（纯标准库，严格无未来函数）。

所有收益均由前复权日线/报价直接计算：
  - 股票区间收益：固定份额买入持有（买入后不按日调仓，贴合真实持仓），停牌日价格前向填充（期间收益0）；
  - 超额收益 = 股票篮子收益 − 沪深300在完全相同起止日期与相同价格字段（开盘/收盘）上的收益；
  - MAE / MFE 用持有期内每日收盘权益相对初始成本的最大回撤/最大浮盈（并补充首根开盘买入后的盘中最高涨幅）；
  - 模拟仓按现金流精确记账（买入费用折减份额、卖出费用扣减现金），开盘涨停/停牌不可成交剔除。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

try:
    import scoring as sc  # type: ignore
except ImportError:  # 跨目录 importlib 加载时兜底
    _spec = importlib.util.spec_from_file_location("theme_scoring_local", str(Path(__file__).resolve().parent / "scoring.py"))
    sc = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(sc)


def _code_bars_by_date(bars: list[dict]) -> dict[str, dict]:
    return {b["date"]: b for b in bars}


def _close_ffill(b_by_d: dict[str, dict], dates: list[str], fallback: float) -> float:
    last = fallback
    for d in dates:
        b = b_by_d.get(d)
        if b is not None and b.get("close"):
            last = float(b["close"])
    return last


def _bench_price(bench_b: list[dict], d: str, field: str) -> float | None:
    for b in bench_b:
        if b["date"] == d:
            return float(b["open"] if field == "open" else b["close"])
    return None


def case_stock_pool(case: dict, theme: dict) -> list[dict]:
    tmap = {s["code"]: s for s in theme["stocks"]}
    for k, v in (case.get("extra_stock_meta") or {}).items():
        tmap[str(k)] = v
    if case.get("stock_codes"):
        return [tmap[str(c)] for c in case["stock_codes"] if str(c) in tmap]
    return list(theme["stocks"])


def compute_entry_trade(case: dict, theme: dict, entry: dict,
                        bars_map: dict[str, list[dict]], bench_b: list[dict],
                        bench_dates: list[str]) -> dict:
    pool = case_stock_pool(case, theme)
    ed = entry["date"]
    while ed not in bench_dates:
        ed = sc.next_trading_day(ed, include_self=False)
    ie = bench_dates.index(ed)
    field = entry.get("field", "open")

    held = []
    skipped = []
    for s in pool:
        bmap = _code_bars_by_date(bars_map.get(s["code"], []))
        eb = bmap.get(ed)
        if eb is None or not eb.get("open") or (eb.get("vol") or 0) <= 0:
            skipped.append({"code": s["code"], "name": s["name"], "reason": "入场日停牌或无有效K线"})
            continue
        p0 = float(eb[field if field in ("open", "close") else "open"])
        if p0 <= 0:
            skipped.append({"code": s["code"], "name": s["name"], "reason": "入场价无效"})
            continue
        open_px, hi_px, cl_px = float(eb["open"]), float(eb["high"]), float(eb["close"])
        held.append({
            "code": s["code"], "name": s["name"], "layer": s.get("layer", ""), "bmap": bmap,
            "p0": p0, "d0_high_gain_pct": (hi_px / p0 - 1) * 100.0,
            "d0_close_gain_pct": (cl_px / p0 - 1) * 100.0,
            "d0_fade_from_high_pct": (cl_px / hi_px - 1) * 100.0 if hi_px else 0.0,
        })

    last_idx = len(bench_dates) - 1
    # 预计算每只持仓股在 [entry_date .. 最后交易日] 上的前向填充收盘价（O(N*T)，直接精确）
    eval_span = bench_dates[ie:]
    ff_map = {}
    for h in held:
        series = {}
        last_c = h["p0"]
        for d in eval_span:
            b = h["bmap"].get(d)
            if b and b.get("close"):
                last_c = float(b["close"])
            series[d] = last_c
        ff_map[h["code"]] = series

    def metrics_to_end(end_idx: int, exit_field: str = "close") -> dict:
        d_end = bench_dates[end_idx]
        rets = []
        for h in held:
            if exit_field == "open":
                b_end = h["bmap"].get(d_end)
                px = float(b_end["open"]) if (b_end and b_end.get("open")) else ff_map[h["code"]][d_end]
            else:
                px = ff_map[h["code"]][d_end]
            rets.append((px / h["p0"] - 1.0) * 100.0)
        pr = sum(rets) / len(rets) if rets else 0.0
        b0 = _bench_price(bench_b, ed, field)
        b1 = _bench_price(bench_b, d_end, exit_field)
        br = (b1 / b0 - 1.0) * 100.0 if (b0 and b1) else 0.0
        eq_curve, ex_curve = [], []
        for j in range(ie, end_idx + 1):
            dj = bench_dates[j]
            eqv = (sum(ff_map[h["code"]][dj] / h["p0"] for h in held) / len(held)) if held else 1.0
            bj0 = b0
            bj1 = _bench_price(bench_b, dj, "close")
            beqv = (bj1 / bj0) if (bj0 and bj1) else 1.0
            eq_curve.append(eqv)
            ex_curve.append((eqv - beqv) * 100.0)
        return {
            "effective_date": d_end, "obs_days": max(0, end_idx - ie),
            "port_ret_pct": round(pr, 2), "bench_ret_pct": round(br, 2),
            "excess_pct": round(pr - br, 2),
            "mae_pct": round((min(eq_curve) - 1.0) * 100.0, 2) if eq_curve else 0.0,
            "mfe_pct": round((max(eq_curve) - 1.0) * 100.0, 2) if eq_curve else 0.0,
            "excess_curve": [round(x, 2) for x in ex_curve],
        }

    horizons = {}
    for label, nd in (("T+1", 1), ("T+3", 3), ("T+5", 5), ("T+10", 10), ("T+20", 20)):
        ti = ie + nd
        if ti <= last_idx:
            m = metrics_to_end(ti, "close")
            m.update({"target_date": bench_dates[ti], "complete": True})
        else:
            m = metrics_to_end(last_idx, "close")
            m.update({"target_date": None, "complete": False})
        horizons[label] = m
    latest_m = metrics_to_end(last_idx, "close")
    latest_m.update({"target_date": None, "complete": True, "label": "最新收盘"})
    horizons["最新收盘"] = latest_m

    fixed_exit = None
    if entry.get("exit_date"):
        ex_d = entry["exit_date"]
        while ex_d not in bench_dates and ex_d <= bench_dates[-1]:
            ex_d = sc.next_trading_day(ex_d, include_self=False)
        if ex_d in bench_dates:
            ex_idx = bench_dates.index(ex_d)
            m = metrics_to_end(ex_idx, entry.get("exit_field", "close"))
            fixed_exit = {
                "exit_date": ex_d, "exit_field": entry.get("exit_field", "close"),
                "label": entry.get("label", ""), "stance": entry.get("stance", ""),
                **{k: m[k] for k in ("port_ret_pct", "bench_ret_pct", "excess_pct", "mae_pct", "mfe_pct", "obs_days")},
            }

    stocks_detail = []
    for h in held:
        row = {"code": h["code"], "name": h["name"], "layer": h["layer"],
               "d0_high_gain_pct": round(h["d0_high_gain_pct"], 2),
               "d0_close_gain_pct": round(h["d0_close_gain_pct"], 2),
               "d0_fade_from_high_pct": round(h["d0_fade_from_high_pct"], 2)}
        for lab, nd in (("T+5", 5), ("T+10", 10)):
            hi2 = min(last_idx, ie + nd)
            end_d = bench_dates[hi2]
            px = ff_map[h["code"]][end_d]
            r = (px / h["p0"] - 1.0) * 100.0
            bp0, bp1 = _bench_price(bench_b, ed, field), _bench_price(bench_b, end_d, "close")
            br = ((bp1 / bp0 - 1.0) * 100.0) if (bp0 and bp1) else 0.0
            row[f"{lab}_ex_pct"] = round(r - br, 2)
            row[f"{lab}_complete"] = (ie + nd <= last_idx)
        stocks_detail.append(row)
    stocks_detail.sort(key=lambda r: r["T+10_ex_pct"], reverse=True)

    return {
        "label": entry.get("label", ""), "stance": entry.get("stance", "normal"),
        "entry_date": ed, "entry_field": field, "n_bought": len(held), "skipped": skipped,
        "d0_open_to_high_avg_pct": round(sum(h["d0_high_gain_pct"] for h in held) / len(held), 2) if held else 0.0,
        "d0_open_to_close_avg_pct": round(sum(h["d0_close_gain_pct"] for h in held) / len(held), 2) if held else 0.0,
        "d0_close_vs_high_avg_pct": round(sum(h["d0_fade_from_high_pct"] for h in held) / len(held), 2) if held else 0.0,
        "horizons": horizons, "stocks_detail": stocks_detail[:8], "fixed_exit": fixed_exit,
    }


def compute_outcome_window(bars_map: dict[str, list[dict]], bench_b: list[dict],
                           bench_dates: list[str], pool: list[dict], d0_date: str,
                           win_days: int = 20, curve_20: list[dict] | None = None) -> dict:
    bi = bench_dates.index(d0_date) if d0_date in bench_dates else 0
    base_d = bench_dates[max(0, bi - 1)]
    last_idx = min(len(bench_dates) - 1, bi + max(win_days, 20) - 1)

    valid = []
    for s in pool:
        bmap = _code_bars_by_date(bars_map.get(s["code"], []))
        bb = bmap.get(base_d)
        if bb and bb.get("close") and (bb.get("vol") or 0) > 0:
            valid.append((s, bmap, float(bb["close"])))

    ff_cache = {}
    for s, bmap, cb in valid:
        ser = {}
        last_c = cb
        for d in bench_dates[bi:last_idx + 1]:
            b = bmap.get(d)
            if b and b.get("close"):
                last_c = float(b["close"])
            ser[d] = last_c
        ff_cache[s["code"]] = ser

    bench_base = _bench_price(bench_b, base_d, "close")
    points, full_curve = [], []
    for j in range(bi, last_idx + 1):
        d = bench_dates[j]
        rets = [(ff_cache[s["code"]][d] / cb - 1.0) * 100.0 for s, _, cb in valid]
        b_ret = ((_bench_price(bench_b, d, "close") / bench_base - 1.0) * 100.0) if bench_base else 0.0
        b_mean = sum(rets) / len(rets) if rets else 0.0
        pt = {"date": d, "t": j - bi + 1, "ret_pct": round(b_mean, 2), "bench_pct": round(b_ret, 2),
              "excess_pct": round(b_mean - b_ret, 2)}
        full_curve.append(pt)
        if j - bi < win_days:
            points.append(pt)

    obs = len(points)
    exs = [p["excess_pct"] for p in points]
    peak_ex = max(exs) if exs else 0.0
    end_ex = exs[-1] if exs else 0.0
    retention = (end_ex / peak_ex) if peak_ex > 0 else None
    pos_days = sum(1 for x in exs if x > 0)
    ret_s = f"{retention * 100:.0f}%" if retention is not None else "N/A"
    pos_need = max(3, int(win_days * 0.5))

    if obs < win_days:
        label, color = "观察期未满", "watch"
        explain = f"自 D0（{d0_date}）起已观察 {obs}/{win_days} 个交易日，窗口未满，只展示已发生超额轨迹、不外推结局。"
    elif peak_ex >= 8.0 and end_ex >= 5.0 and (retention or 0) >= 0.5 and pos_days >= pos_need:
        label, color = "趋势持续", "pos"
        explain = f"{win_days}日窗最大超额 {peak_ex:+.2f}pct，期末超额 {end_ex:+.2f}pct（留存率 {ret_s}，正超额天数 {pos_days}/{obs}）。"
    elif ((peak_ex < 4.0 and end_ex <= 1.0) or (retention is not None and retention <= 0.25 and end_ex < 2.0)
          or (end_ex <= -1.0 and peak_ex < 6.0)):
        label, color = "一日游 / 兑现回落", "neg"
        explain = f"{win_days}日窗峰值超额 {peak_ex:+.2f}pct（留存率 {ret_s}），期末超额 {end_ex:+.2f}pct，超额未能留存。"
    else:
        label, color = "弱持续 / 波段分化", "mid"
        explain = f"{win_days}日窗峰值超额 {peak_ex:+.2f}pct、期末超额 {end_ex:+.2f}pct（留存率 {ret_s}），个股分化大于板块普涨。"

    return {
        "window_days": win_days, "d0_date": d0_date, "base_date": base_d,
        "obs_days": obs, "complete": obs >= win_days,
        "label": label, "color": color, "explain": explain,
        "peak_ex": round(peak_ex, 2), "end_ex": round(end_ex, 2),
        "retention": round(retention, 3) if retention is not None else None,
        "pos_days": pos_days, "n_stocks": len(valid),
        "points": points, "curve": full_curve[:win_days],
    }


def eligible_entry(r: dict) -> bool:
    return (not r.get("no_new_buy", True)) and r.get("stage") in (sc.STAGE_L0, sc.STAGE_L1)


def simulate_case_rule(case: dict, theme: dict, bars_map: dict,
                       bench_b: list[dict], bench_dates: list[str],
                       eval_dates: list[str], res_by_date: dict,
                       mode: str = "t1_open") -> dict:
    """同信号、两种执行时点对照（规则全局固定，不逐案例调参）：
      t1_open    ：T日收盘信号 → T+1开盘价直接买（暴露隔夜消息次日高开盲盒风险）；
      t2_confirm ：T日收盘信号 → 观察T+1全天承接（T+1收盘未破信号日收盘、无禁买闸门、非退出信号）→ T+2开盘价买。
    持仓退出（两种模式完全一致）：
      - holding_action == '次日开盘退出' → 次日开盘卖；
      - 日历/落地事件前最后1个交易日 → 14:50后按收盘价近似止盈（防开幕兑现）；
      - 持有满15个交易日 → 次日开盘到期退出（波段埋伏非无限长持）。
    成交纪律：开盘涨停（相对昨收涨幅接近涨停限制）或停牌一律视为不可买剔除；单边成本7.5bp（双边15bp）。
    """
    COST_SIDE = 0.00075
    cash = 1_000_000.0
    positions: dict[str, float] = {}
    cur_trade: dict | None = None
    pending_buy = False
    pending_sell = False
    confirm_watch: dict | None = None
    prev_signal_date = ""
    holding_days = 0
    trades = []
    skipped_limit_opens = []
    cancelled_signals = []
    curve = []

    pool = case_stock_pool(case, theme)
    pool_map = {s["code"]: s for s in pool}
    bmaps = {c: _code_bars_by_date(bars_map.get(c, [])) for c in pool_map}
    lim_rates = {c: (0.20 if c.startswith(("30", "68")) else 0.10) for c in pool_map}
    date_pos = {d: i for i, d in enumerate(bench_dates)}
    sim_b_start = _bench_price(bench_b, eval_dates[0], "close") or 1.0
    fallback_px: dict[str, float] = {}

    def ffill_close(c: str, d: str) -> float:
        i = date_pos[d]
        for k in range(i, max(i - 15, -1), -1):
            b = bmaps[c].get(bench_dates[k])
            if b and b.get("close"):
                return float(b["close"])
        return fallback_px.get(c, 1.0)

    def portfolio_equity(d: str) -> float:
        return cash + sum(sh * ffill_close(c, d) for c, sh in positions.items())

    def finalize_trade(exit_date: str, exit_field: str, exit_basis: str, reason: str) -> None:
        nonlocal cur_trade
        if cur_trade is None:
            return
        total_in = cur_trade["realized_cash"]
        init_out = cur_trade["init_cash"]
        net_ret = (total_in / init_out - 1.0) * 100.0 if init_out > 0 else 0.0
        b0 = cur_trade["entry_bench_price"]
        b1 = _bench_price(bench_b, exit_date, exit_field)
        br = (b1 / b0 - 1.0) * 100.0 if (b0 and b1) else 0.0
        h_days = max(0, date_pos.get(exit_date, 0) - date_pos.get(cur_trade["entry_date"], 0))
        trades.append({
            "signal_date": cur_trade["signal_date"], "entry_date": cur_trade["entry_date"], "entry_field": "open",
            "exit_date": exit_date, "exit_basis": exit_basis, "holding_days": h_days,
            "entry_stage": cur_trade["entry_stage"], "entry_grade": cur_trade["entry_grade"],
            "confirm_date": cur_trade.get("confirm_date"),
            "net_ret_pct": round(net_ret, 2), "bench_ret_pct": round(br, 2),
            "excess_pct": round(net_ret - br, 2), "n_stocks": len(cur_trade["bought_codes"]),
            "exit_reason": reason,
        })
        cur_trade = None

    for d in eval_dates:
        # 1) 开盘卖出（T-1 收盘信号 → T 日开盘成交）
        if pending_sell:
            if positions and cur_trade:
                for c in list(positions.keys()):
                    b = bmaps[c].get(d)
                    if not b or not b.get("open") or (b.get("vol") or 0) <= 0:
                        continue
                    proceeds = positions.pop(c) * float(b["open"]) * (1.0 - COST_SIDE)
                    cash += proceeds
                    cur_trade["realized_cash"] += proceeds
            if not positions:
                reason = (cur_trade or {}).get("exit_reason") or "次日开盘退出信号"
                finalize_trade(d, "open", "次日开盘价", reason)
            pending_sell = False

        # 2) 开盘买入
        if pending_buy and not positions:
            cands = []
            for c, s in pool_map.items():
                b = bmaps[c].get(d)
                if not b or not b.get("open") or (b.get("vol") or 0) <= 0:
                    continue
                opx = float(b["open"])
                i = date_pos[d]
                prev_c = None
                for k in range(i - 1, max(i - 15, -1), -1):
                    pb = bmaps[c].get(bench_dates[k])
                    if pb and pb.get("close"):
                        prev_c = float(pb["close"])
                        break
                if prev_c and opx >= prev_c * (1.0 + lim_rates[c]) * 0.997:
                    skipped_limit_opens.append({"date": d, "code": c, "name": s["name"], "reason": "开盘涨停（按不可成交剔除）"})
                    continue
                cands.append((c, opx))
            if cands:
                sig = res_by_date.get(prev_signal_date) or {}
                init_cash = cash
                alloc_each = init_cash / len(cands)
                bought_codes = []
                for c, opx in cands:
                    positions[c] = (alloc_each / opx) * (1.0 - COST_SIDE)
                    fallback_px[c] = opx
                    bought_codes.append(c)
                cash = 0.0
                cur_trade = {
                    "signal_date": prev_signal_date, "entry_date": d, "init_cash": init_cash,
                    "realized_cash": 0.0, "entry_bench_price": _bench_price(bench_b, d, "open"),
                    "bought_codes": bought_codes, "entry_stage": sig.get("stage", ""),
                    "entry_grade": sig.get("grade", ""),
                    "confirm_date": (confirm_meta.get("confirm_date") if 'confirm_meta' in locals() and confirm_meta and confirm_meta.get("signal_date") == prev_signal_date else None),
                    "upgraded_trend": sig.get("stage") in (sc.STAGE_L1, sc.STAGE_L2),
                    "exit_reason": None,
                }
                holding_days = 0
            pending_buy = False

        # 3) 收盘估值
        eq = portfolio_equity(d)
        curve.append({
            "date": d, "nav": round(eq / 1_000_000.0, 4),
            "bench_nav": round((_bench_price(bench_b, d, "close") or sim_b_start) / sim_b_start, 4),
            "holding": bool(positions),
        })

        # 4) T+1 承接确认判定（仅 t2_confirm 模式）
        if mode in ("t2_confirm", "layered") and confirm_watch is not None and confirm_watch["confirm_date"] == d and not positions:
            r1 = res_by_date.get(d)
            ok_conf = bool(r1 and (not r1["no_new_buy"]) and r1["holding_action"] != "次日开盘退出"
                           and r1["index_level"] >= confirm_watch["signal_close_idx"])
            if ok_conf:
                pending_buy = True
                prev_signal_date = confirm_watch["signal_date"]
                confirm_meta = {"signal_date": confirm_watch["signal_date"], "confirm_date": d}
            else:
                cancelled_signals.append({"signal_date": confirm_watch["signal_date"], "confirm_date": d,
                                          "reason": "次日承接确认未通过（跌破信号日收盘或触发禁买/退出信号）"})
            confirm_watch = None

        # 5) 收盘生成新信号
        r = res_by_date.get(d)
        if r is None:
            continue
        if positions and cur_trade is not None:
            holding_days = max(0, date_pos[d] - date_pos.get(cur_trade["entry_date"], date_pos[d]))
            if r["stage"] in (sc.STAGE_L1, sc.STAGE_L2):
                cur_trade["upgraded_trend"] = True
            land = r.get("landing")
            exit_reason, exit_now_close = None, False
            if land and land.get("landing_risk") and land.get("trading_days_to_landing") == 1:
                exit_reason = f"日历落地前最后交易日止盈（{land['landing_trade_date']}落地，14:50后按收盘价近似）"
                exit_now_close = True
            else:
                pos_ret_pct = (portfolio_equity(d) / cur_trade["init_cash"] - 1.0) * 100.0 if cur_trade["init_cash"] else 0.0
                ex_list = sc.holding_exit_reasons_from_parts(
                    {g["code"] for g in r["gates"]}, r["C"]["stats"], r["C"]["score"], r["B"]["score"],
                    r["A"]["parts"]["risk_penalty"], None, pos_ret_pct, cur_trade["upgraded_trend"]
                )
                if ex_list:
                    exit_reason = ("左侧仓退出：" if not cur_trade["upgraded_trend"] else "趋势仓退出：") + "；".join(ex_list)
                elif holding_days >= 15:
                    exit_reason = f"最长持有15个交易日到期（已持{holding_days}日，{'已升级趋势' if cur_trade['upgraded_trend'] else '仍为左侧L0'}）"
            if exit_reason:
                if exit_now_close:
                    real_in = 0.0
                    for c in list(positions.keys()):
                        b = bmaps[c].get(d)
                        if not b or not b.get("close"):
                            continue
                        p_in = positions.pop(c) * float(b["close"]) * (1.0 - COST_SIDE)
                        cash += p_in
                        real_in += p_in
                    cur_trade["realized_cash"] += real_in
                    if not positions:
                        finalize_trade(d, "close", "收盘近似价（14:50后）", exit_reason)
                        curve[-1]["nav"] = round(portfolio_equity(d) / 1_000_000.0, 4)
                        curve[-1]["holding"] = False
                    else:
                        cur_trade["exit_reason"] = exit_reason
                        pending_sell = True
                else:
                    cur_trade["exit_reason"] = exit_reason
                    pending_sell = True
        else:
            if eligible_entry(r):
                # 分层执行：L0左侧预埋不等收盘右侧确认（T+1开盘买）；L1右侧确认信号要求T+1承接确认后T+2开盘买
                buy_next_open_direct = (mode == "t1_open") or (mode == "layered" and r["stage"] == sc.STAGE_L0)
                if buy_next_open_direct:
                    if not pending_buy:
                        pending_buy = True
                        prev_signal_date = d
                else:
                    if confirm_watch is None:
                        nd = sc.next_trading_day(d, include_self=False)
                        if nd in set(eval_dates):
                            confirm_watch = {"signal_date": d, "signal_close_idx": r["index_level"], "confirm_date": nd}

    open_pos_summary = None
    if positions and cur_trade is not None:
        last_d = eval_dates[-1]
        eq_last = portfolio_equity(last_d)
        open_pos_summary = {
            "codes": sorted(positions.keys()), "as_of": last_d,
            "entry_date": cur_trade["entry_date"], "entry_stage": cur_trade["entry_stage"],
            "floating_total_ret_pct": round((eq_last / cur_trade["init_cash"] - 1.0) * 100, 2),
            "note": "回测窗口结束时仍持仓（未平仓浮动），不计入已平仓胜率。",
        }

    closed_win = sum(1 for t in trades if t["excess_pct"] > 0)
    avg_ex = round(sum(t["excess_pct"] for t in trades) / len(trades), 2) if trades else None
    win_rate = round(closed_win / len(trades) * 100, 1) if trades else None
    final_nav = curve[-1]["nav"] if curve else 1.0
    b_final_nav = curve[-1]["bench_nav"] if curve else 1.0
    return {
        "mode": mode, "trades": trades, "open_position": open_pos_summary,
        "skipped_limit_opens": skipped_limit_opens, "cancelled_signals": cancelled_signals,
        "curve": curve,
        "summary": {
            "n_trades": len(trades), "win_rate_excess_pct": win_rate, "avg_excess_pct": avg_ex,
            "final_nav": final_nav, "total_return_pct": round((final_nav - 1.0) * 100, 2),
            "bench_return_pct": round((b_final_nav - 1.0) * 100, 2),
            "open_unclosed_ret_pct": (open_pos_summary["floating_total_ret_pct"] if open_pos_summary else 0.0),
            "cancelled_count": len(cancelled_signals),
            "limit_open_skips_count": len(skipped_limit_opens),
            "start_date": eval_dates[0], "end_date": eval_dates[-1],
        },
    }


def replay_case(case: dict, theme: dict, bars_map: dict, quotes: dict, index_bars: dict,
                catalysts_all: list[dict], cal_nodes_all: list[dict]) -> dict:
    bench_b = index_bars["sh000300"]
    bench_dates = [b["date"] for b in bench_b]
    pool = case_stock_pool(case, theme)
    pool_codes = {s["code"] for s in pool}

    ctx = sc.make_ctx_cfg_for_case(case)
    eval_start = case["eval_start_date"]
    if eval_start not in bench_dates:
        eval_start = sc.next_trading_day(eval_start, include_self=True)
    eval_dates = bench_dates[bench_dates.index(eval_start):]

    timeline, res_by_date = [], {}
    for d in eval_dates:
        bv = sc.make_basket_view_for_case(case, theme, bars_map, quotes, bench_b, d)
        r = sc.evaluate_basket(bv, theme, ctx, f"{d} 15:00:00", catalysts_all, cal_nodes_all)
        res_by_date[d] = r
        timeline.append({
            "date": d, "A": round(r["A"]["score"], 1), "B": round(r["B"]["score"], 1),
            "C": round(r["C"]["score"], 1), "sweet": round(r["sweet_score"], 1),
            "total": round(r["total_score"], 1), "stage": r["stage"], "grade": r["grade"],
            "gates": [g["code"] for g in r["gates"]], "holding_action": r["holding_action"],
            "today_ex": r["C"]["stats"]["today_ex_pct"], "up_pct": r["C"]["stats"]["up_pct"],
            "n_lu": r["C"]["stats"]["n_limit_up"], "vr": r["C"]["stats"]["vol_ratio_1d"],
            "wave_ex": r["B"]["wave"]["ret_since_wave_ex_pct"], "d_wave": r["B"]["wave"]["d_idx_from_wave"],
        })

    key_dates = []
    for k_d in (eval_dates[0], case["d0_date"], sc.next_trading_day(case["d0_date"], include_self=False)):
        if k_d in res_by_date and k_d not in key_dates:
            key_dates.append(k_d)
    key_snaps = []
    for d in key_dates:
        r = res_by_date[d]
        key_snaps.append({
            "date": d, "stage": r["stage"], "grade": r["grade"], "holding_action": r["holding_action"],
            "A": round(r["A"]["score"], 1), "B": round(r["B"]["score"], 1), "C": round(r["C"]["score"], 1),
            "sweet": round(r["sweet_score"], 1),
            "today_ex": r["C"]["stats"]["today_ex_pct"], "n_lu": r["C"]["stats"]["n_limit_up"],
            "up_pct": r["C"]["stats"]["up_pct"], "vr": r["C"]["stats"]["vol_ratio_1d"],
            "open_gap_med": r["B"]["parts"]["median_open_gap_pct"], "clv": r["B"]["parts"]["mean_clv"],
            "gates_text": [g["name"] for g in r["gates"]],
        })

    trades_entry = [compute_entry_trade(case, theme, case["primary_entry"], bars_map, bench_b, bench_dates)]
    for alt in case.get("alt_entries") or []:
        trades_entry.append(compute_entry_trade(case, theme, alt, bars_map, bench_b, bench_dates))

    o10 = compute_outcome_window(bars_map, bench_b, bench_dates, pool, case["d0_date"], 10)
    o20 = compute_outcome_window(bars_map, bench_b, bench_dates, pool, case["d0_date"], 20)

    s1 = simulate_case_rule(case, theme, bars_map, bench_b, bench_dates, eval_dates, res_by_date, "t1_open")
    s2 = simulate_case_rule(case, theme, bars_map, bench_b, bench_dates, eval_dates, res_by_date, "t2_confirm")
    s3 = simulate_case_rule(case, theme, bars_map, bench_b, bench_dates, eval_dates, res_by_date, "layered")

    return {
        **{k: case[k] for k in ("id", "title", "user_ref", "group", "theme_id", "wave_start_date", "d0_date",
                                "event_date", "landing_risk", "eval_start_date", "timeline_note", "why_it_mattered", "sources")},
        "theme_short_name": theme.get("short_name", theme["name"]),
        "pool_codes": sorted(pool_codes), "pool_size": len(pool),
        "primary_entry": case["primary_entry"], "alt_entries": case.get("alt_entries") or [],
        "trades_entry": trades_entry,
        "outcome": o20, "outcome_10d": o10, "outcome_20d": o20,
        "key_snaps": key_snaps, "timeline": timeline,
        "last_timeline": (timeline[-1] if timeline else None),
        "sim_modes": {"t1_open": s1, "t2_confirm": s2, "layered": s3},
    }
