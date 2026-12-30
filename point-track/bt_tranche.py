#!/usr/bin/env python3
"""point-track · 支持「分批建仓 + 建仓时间窗」的回测引擎

## 为什么需要它

原 `backtest.run_one` 是**一次性满仓**买入，完全没有模拟实盘的「分批建仓」
（先半仓、2 根 bar 后补满）。也就是说：**之前的回测数字与实盘行为并不一致**。

本模块把「怎么买」抽成 `plan`，出场逻辑与 `run_one` 完全一致（同一套
盈利保护 / 30min 死叉 / 硬止损），只替换买入端，从而能公平比较不同的建仓方式。

## plan 的字段

  fracs   : list[float]  每批买入占总资金的比例，例如 [1.0]=一次满仓、
                          [0.5,0.5]=两批、[0.25]*4=四批。总和应 = 1.0
  confirm : int          第一批要求「买入信号已连续成立几根 bar」（按不同 bar 计）
  wait    : int          两批之间要间隔几根 bar
  windows : list[(hhmm, hhmm)] | None
                         允许建仓的 bar **结束时刻**窗口，例如 [("14:00","15:00")]
                         None = 全天任意 bar 都可建仓
  retry_on_reject : bool 若第一批因时间窗不满足而错过，是否在后续满足的 bar 继续等
                         （True = 等，False = 该次信号作废）
  min_hold_bars : int
                         最短持有 bar 数：不满这个数**不允许卖出**（到期后立即卖）。
                         针对"买了就卖"的来回打脸 —— 2026-11-25 实测 26% 的亏损段
                         在 8 根（1 个交易日）内就被打出来。
                         ⚠️ 与 sell_windows 的区别：那是"限制何时卖"，这是"禁止过早卖"。
  sell_windows : list[(hhmm, hhmm)] | None
                         只在这些时刻允许卖出（模拟"只在早盘卖"）。
                         None = 任何时候都可卖。
                         ⚠️ 实现方式是「挂起」而非「丢弃」：命中卖出条件但不在窗口内时
                         记 pending_sell，等到窗口内（或跌停打开）才真正成交。
                         这与跌停卖不出的处理完全一致 —— 该卖的动作不能因为时机不对
                         就取消，否则持仓会永远挂着（那是"忘了卖"，不是"择时"）。
  entry_filter : list[str] | None
                         额外的买入过滤条件（特征名）。**只过滤 buy，绝不影响 sell** ——
                         出场逻辑必须与 run_one 完全一致，否则比较的不是"建仓方式"了。
                         过滤后的 buy 才参与「确认 N 根」的计数。
  skip_hhmm : list[str] | None
                         这些时刻不允许建仓（模拟实盘"那一轮轮询错过了"）。
                         用于做敏感性分析：15:00 那根 bar 收盘后只剩 ~2 分钟可下单，
                         而轮询间隔 120s，可能错过 → 用它测"错过会差多少"。
  merge_if_short : bool 若第一批成交时「窗口内已无后续 bar」，把剩余批次额度一次买满。
                         ⚠️ 为什么需要它：窗口只有 2 根 bar（14:00/14:30）时，
                         若信号在 14:30 才达标，就只剩这一根 —— 按原逻辑只能买半仓，
                         另一半要么跨日补（= 隔夜追高，语义完全变了），要么永远不补
                         （仓位永久不足）。两者都不对，所以合并成一次买满。
                         2026-11-24 用户指出这一点：等待窗口成交 + 分批 = 必然跨日。
  fill_while_held : bool 后续批次是否「只要没触发卖出就补」
                         False（默认/现役口径）= 要求买入信号仍成立
                         True  = 时间驱动金字塔，只看「还没卖」
                         ⚠️ 为什么需要它：策略2 的买入条件是**入场那一刻的状态**
                         （距20日高回撤落在区间内 + RSI 达标）。买入后价格一动，
                         回撤就离开区间 → 信号立刻返回 None →
                          「要求信号持续」的话第二批**永远补不上**。
                         2026-11-24 实测：策略2 在回测里 0/349 段补成，
                         也就是说实盘的"分批"对策略2 实际是"买半仓后不加"。
                         这只是全期半仓，不是分批。

## 与实盘的对应

实盘 `account.step_tranche` 的行为是：首个信号**立即买半仓**（等 0 根），
再过 2 根不同 bar 且信号仍成立 → 补满。等价于
`fracs=[0.5,0.5], confirm=1, wait=2`。
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "core"))

import limits as LIM                                       # noqa: E402

# 单标的初始资金（2026-12-02 由 5 万上调至 100 万）
# 必须与 backtest.CAPITAL / account.AMOUNT 三方一致，否则「回测 / 模拟仓」口径不同，
# 5 万时资金利用率仅 83.5%（凑不齐整手），会系统性低估收益。
# 本文件是**回测主体的实际执行引擎**（backtest.run_all → BT.run_tranche），
# 改本金只影响单笔手数，收益仍是百分比（final/CAPITAL）。
CAPITAL = 1000000.0
COMM, MIN_COMM = 0.00025, 5.0
STAMP = 0.0005
SLIP = 0.001
LIMIT_CHECK = True


def _hhmm(dt: str) -> str:
    return dt[11:16]


def _in_window(dt: str, windows) -> bool:
    """买入时间窗判断。

    🔴 **收盘 bar（15:00）一律不允许成交**（2026-12-03，与 rebuild_accounts /
       service.py 三处同口径）：
       14:30–15:00 这根 bar 的 OHLC 只有 15:00 收完之后才完整，而 15:00 之后
       连续竞价已结束 —— 以它的收盘价成交在实盘做不到。
       原窗口为空（策略2 / 双池）时这里直接 return True，于是 15:00 也会买；
       实测三本账 180 笔里有 20 笔（11%）是这么来的，账本因此比实盘乐观。
    """
    if _hhmm(dt) == "15:00":
        return False
    if not windows:
        return True
    t = _hhmm(dt)
    return any(a <= t <= b for a, b in windows)


def run_intersect(ctx: dict, spans_a: list, spans_b: list, start_i: int,
                  capital: float | None = None,
                  end_i: int | None = None) -> dict:
    """「双仓持仓交集」回测：只在 a、b 两个持仓区间**同时成立**时持有。

    ## 为什么需要它（2026-11-25）

    历史口径备注：买入条件还需通过建仓时机（见 ENTRY_TIMING）。原说明：user 还要过
    `entry_ok`（14:00/14:30 窗口 + 确认 2 根），both 却立刻买 → both 会买到
    "策略1 后来根本没买"的标的。用户指出「重叠应该是两者的公共子集」。

    本函数按**实际持仓区间**求交集：两者都持有才持有，任一方清仓就清仓。
    自动继承两边的全部约束（时机、VWAP、冷却、涨跌停、T+1），无需重复实现。

    ## 参数

    spans_a / spans_b : [(buy_bar, sell_bar)]，由各自 `run_tranche` 的
                        `trade_list` 反推（它是唯一权威的成交记录）。
    capital           : 初始资金（默认与 run_tranche 一致 = AC.AMOUNT 量级）

    ## 返回

    与 `run_tranche` 兼容的字段（ret / bh / excess / mdd / trades / win /
    exp / trade_list）。
    """
    if capital is None:
        capital = CAPITAL
    _end = len(ctx["m30"]) if end_i is None else min(end_i + 1, len(ctx["m30"]))

    # 求交集（双指针，逐段求交；邻接区间会各自保留）
    segs: list[tuple[int, int]] = []
    i = j = 0
    while i < len(spans_a) and j < len(spans_b):
        a1, a2 = spans_a[i]
        b1, b2 = spans_b[j]
        lo, hi = max(a1, b1), min(a2, b2)
        if lo < hi:                       # 至少重叠 1 根 bar
            segs.append((lo, min(hi, _end - 1)))
        if a2 < b2:
            i += 1
        else:
            j += 1

    cash, shares, cost = capital, 0.0, 0.0
    equity: list[float] = []
    trades: list[dict] = []
    entry_px = entry_i = None
    seg_ptr = 0
    cur_seg = segs[0] if segs else None

    for k in range(start_i, _end):
        px = ctx["mc"][k]
        # 进入 / 离开当前交集段
        if cur_seg and k == cur_seg[0] and shares == 0:
            fill = px * (1 + SLIP)
            q = int(cash / fill / 100) * 100
            if q > 0:
                g = q * fill
                fee = max(g * COMM, MIN_COMM)
                if g + fee <= cash:
                    cash -= g + fee
                    shares, cost, entry_px, entry_i = q, fill, fill, k
        if cur_seg and k == cur_seg[1] and shares > 0:
            fill = px * (1 - SLIP)
            g = shares * fill
            fee = max(g * COMM, MIN_COMM) + g * STAMP
            cash += g - fee
            trades.append({"in": ctx["m30"][entry_i]["dt"],
                           "out": ctx["m30"][k]["dt"],
                           "buy": entry_px, "sell": fill,
                           "pnl": (fill / entry_px - 1) * 100,
                           "tranches": 1})
            shares, cost, entry_px, entry_i = 0, 0.0, None, None
        if cur_seg and k >= cur_seg[1] and shares == 0:
            seg_ptr += 1
            cur_seg = segs[seg_ptr] if seg_ptr < len(segs) else None
        equity.append(cash + shares * px)

    # 期末未平仓 → 按最后价平掉（与 run_tranche 口径一致）
    if shares > 0 and entry_i is not None:
        px = ctx["mc"][_end - 1]
        fill = px * (1 - SLIP)
        g = shares * fill
        fee = max(g * COMM, MIN_COMM) + g * STAMP
        cash += g - fee
        trades.append({"in": ctx["m30"][entry_i]["dt"],
                       "out": ctx["m30"][_end - 1]["dt"],
                       "buy": entry_px, "sell": fill,
                       "pnl": (fill / entry_px - 1) * 100, "tranches": 1})
        shares = 0
        if equity:
            equity[-1] = cash

    ret = cash / capital - 1
    bh = ctx["mc"][_end - 1] / ctx["mc"][start_i] - 1
    mdd = 0.0
    if equity:
        peak = equity[0]
        for v in equity:
            peak = max(peak, v)
            if peak > 0:
                mdd = min(mdd, v / peak - 1)
    wins = [t for t in trades if t["pnl"] > 0]
    return {"ret": ret, "bh": bh, "excess": ret - bh, "mdd": mdd,
            "trades": float(len(trades)),
            "win": (len(wins) / len(trades)) if trades else 0.0,
            "exp": (sum(t["pnl"] for t in trades) / len(trades)) if trades else 0.0,
            "trade_list": trades, "fills": [], "severity": 0}


def run_tranche(ctx: dict, sigfn, start_i: int, plan: dict,
                P: dict | None = None, end_i: int | None = None,
                with_equity: bool = False) -> dict:
    """分批建仓版单标的回测。

    `end_i`：只在这个下标之前交易（None = 到末尾）。
    ⚠️ 用于分段回测。**必须传完整 ctx + end_i，不要切数组** ——
       指标（MA/MACD）需要往前看很久，切掉历史会让预热期变长、
       甚至像 ma5_live 那样直接下标越界。正确做法是"指标用全历史算，
       只限制交易的时间窗口"，这也更接近真实：你不会因为"测试某个月"
       就忘记之前的价格。

    返回字段与 `backtest.run_one` 兼容（ret / bh / excess / mdd / trades / win / exp），
    另加 `fills`（每笔买入明细）便于核查分批是否真的发生。
    """
    # ===== P 与 plan 的合并（2026-11-26 修复）=====
    # ⚠️ `P` 是 run_tranche 的独立参数，默认 None；而 `cooldown_bars` 等策略参数
    #    习惯被放进 `plan` 里。结果 sigfn 收到的是 P=None → 用默认值，
    #    **plan["cooldown_bars"] 完全无效**。
    #    实测：把 cooldown_bars 设成 9999，笔数仍是 8.5（完全没拦）。
    #    → 意味着此前所有回测**从未真正应用过冷却期**。
    # 现在把 plan 里的信号参数并入 P（P 显式传入时优先）。
    _SIGP: dict = {}
    for _k in ("cooldown_bars", "min_hold_bars"):
        if plan.get(_k) is not None:
            _SIGP[_k] = plan[_k]
    if P:
        _SIGP.update(P)
    P = _SIGP or None

    fracs = list(plan.get("fracs") or [1.0])
    confirm = int(plan.get("confirm", 1))
    wait = int(plan.get("wait", 2))
    windows = plan.get("windows")
    retry = bool(plan.get("retry_on_reject", True))
    fill_while_held = bool(plan.get("fill_while_held", False))
    merge_if_short = bool(plan.get("merge_if_short", False))
    skip_hhmm = set(plan.get("skip_hhmm") or ())
    sell_windows = plan.get("sell_windows")
    min_hold_bars = int(plan.get("min_hold_bars") or 0)
    # hard_stop：浮亏达到该比例就无条件卖（0 = 关闭）。见上面的用法说明。
    hard_stop = float(plan.get("hard_stop") or 0)
    atr_mult = float(plan.get("atr_stop_mult") or 0)

    def _in_sell_window(dt_: str) -> bool:
        # 收盘 bar 不成交（与 _in_window 同一条规则）→ pending_sell 保留到次日
        if dt_[11:16] == "15:00":
            return False
        if not sell_windows:
            return True
        t_ = dt_[11:16]
        return any(a <= t_ <= b for a, b in sell_windows)

    def _is_last_window_bar(dt_: str) -> bool:
        """当前 bar 是否窗口内的最后一根（没有后续 bar 可用来补仓）"""
        if not windows:
            return False
        t_ = dt_[11:16]
        ends = [b for _, b in windows]
        return t_ >= max(ends)
    entry_filter = list(plan.get("entry_filter") or [])

    def _pass_filter(ctx_, i_) -> bool:
        if not entry_filter:
            return True
        F_ = ctx_.get("F") or {}
        for f_ in entry_filter:
            col = F_.get(f_)
            if not col or not col[i_]:
                return False
        return True
    total_frac = sum(fracs)

    cash = CAPITAL
    shares = 0
    cost = 0.0
    peak = 0.0
    entry_i = 0
    entry_atr = None
    last_exit_i = None
    trades: list[dict] = []
    fills: list[dict] = []
    equity: list[float] = []
    n_hold = 0
    pending_sell = False

    # 分批状态
    tranche_i = 0          # 已成交几批
    persist = 0            # 信号已连续成立的 bar 数
    last_bar_seen = None   # 上一根计入 persist 的 bar（避免同 bar 重复计数）
    # ===== 确认口径（2026-11-26 用户提议：连续 N 根 → 当天累计 >= N 次）=====
    # "consecutive"（现役）：必须**连续**，中间断一根就归零。
    # "day_count"：按**当天累计**次数算，中断不清零，跨日（换交易日）才归零。
    #   用户观察到：生益科技 13:30 首现、14:00 断、14:30 重现 → 连续口径下
    #   14:30 只有 1 根，必须等到下一根；但当天其实已经触发 2 次了。
    confirm_mode = str(plan.get("confirm_mode") or "consecutive")
    # 同日内连续确认：跨交易日时把 persist 归零（见上面跨日分支的说明）
    confirm_same_day = bool(plan.get("confirm_same_day"))
    day_cnt = 0            # 当天累计出现 buy 的 bar 数
    cur_day = None         # 当前所属交易日
    bars_since_fill = 0    # 距上一批成交过了几根 bar
    bought_amount = 0.0    # 已投入本金（含费用前的 gross）

    def _blocked_buy(i: int) -> bool:
        if not LIMIT_CHECK:
            return False
        up = (ctx.get("lim_up") or [None] * len(ctx["m30"]))[i]
        return LIM.at_limit_up(ctx["mc"][i], up)

    def _blocked_sell(i: int) -> bool:
        if not LIMIT_CHECK:
            return False
        dn = (ctx.get("lim_dn") or [None] * len(ctx["m30"]))[i]
        return LIM.at_limit_dn(ctx["mc"][i], dn)

    def _t1_blocked(i: int) -> bool:
        """A 股 T+1：当天买入的仓位当天不能卖。

        ⚠️ 2026-11-26 体检发现回测**从未实现** T+1 —— 只剩
        `_blocked_sell`（跌停）和 `min_hold_bars`，两者都不管"同一天"。
        实测策略1 有 2 笔当日买当日卖（斯瑞新材 07-10、昭衍新药 07-16），
        都是当天 14:00 买入、14:30/15:00 被硬止损扫出 —— 现实里不可能成交。
        而实盘 `service` 与重建 `rebuild_accounts` 都靠 `AC.sell` 返回
        `blocked=="t1"` 拦住了，**只有回测没拦** → 回测数字系统性偏乐观。
        """
        if shares <= 0 or entry_i < 0:
            return False
        return ctx["m30"][entry_i]["date"] == ctx["m30"][i]["date"]

    # ---- 执行一批买入（必须在主循环之前定义，否则 return 之后永远不会被定义）----
    def _do_buy(i, px, dt, frac):
        nonlocal cash, shares, cost, peak, entry_i, entry_atr
        nonlocal tranche_i, bars_since_fill, bought_amount
        budget = CAPITAL * frac
        fill = px * (1 + SLIP)
        # 手数口径必须与原 run_one 完全一致：把手续费算进每股成本，
        # 否则差一点点就买不起 → 有的入场被静默跳过，两套引擎结果对不上
        # （2026-11-24 踩过：差 0.07pt，查出来是这里少了 (1+COMM)）。
        lots = int(min(budget, cash) // (fill * 100 * (1 + COMM)))
        if lots < 1:
            return
        qty = lots * 100
        gross = qty * fill
        fee = max(gross * COMM, MIN_COMM)
        if gross + fee > cash:
            return
        cash -= gross + fee
        total_cost_before = shares * cost
        shares += qty
        # 成本口径与原版一致：只记成交价，手续费已体现在 cash 里（不重复计）
        cost = (total_cost_before + gross) / shares
        if entry_i == 0:
            entry_i = i
            peak = fill
            entry_atr = ctx["m_atr"][i]
        bought_amount += gross
        tranche_i += 1
        bars_since_fill = 0
        fills.append({"dt": dt, "tranche": tranche_i, "qty": qty,
                      "price": round(fill, 3), "frac": frac})

    _end = len(ctx["m30"]) if end_i is None else min(end_i + 1, len(ctx["m30"]))
    for i in range(start_i, _end):
        px = ctx["mc"][i]
        dt = ctx["m30"][i]["dt"]

        if shares:
            hold_days = len({ctx["m30"][k]["date"] for k in range(entry_i, i + 1)})
            # ⚠️ 两个信号必须分开取：
            #   sig（带 cost）= 出场判断。s2 在 cost 非空时只返回 None 或 sell
            #                   （它走的是止损/盈利保护分支，根本不评估买入条件）。
            #   sig_state（不带 cost）= "这只票现在是否在买入池"。实盘 step_tranche
            #                   判断"信号是否持续"用的正是池子状态，也就是这个。
            # 2026-11-24 踩过：补仓判断误用了 sig（带 cost）→ 策略2 永远不等于 "buy"
            #   → 回测里 0/349 段补成，与实盘（rebuild 里 18 次补仓）完全矛盾。
            sig = sigfn(ctx, i, cost=cost, peak=peak, hold_days=hold_days, P=P,
                        entry_atr=entry_atr, last_exit_i=last_exit_i)
            sig_state = sigfn(ctx, i, P=P, last_exit_i=last_exit_i)
            # 只过滤「买」，卖出判断一个字都不动（否则出场口径变了，比较失效）
            if sig_state == "buy" and not _pass_filter(ctx, i):
                sig_state = None
            # ===== 硬止损（2026-11-26 新增，用户提出「1-2天亏损」后验证用）=====
            # 策略1 的卖出是 8 条件 AND，不含任何"亏损幅度"判断 ——
            # 坏单平均亏 −4.82% 才被扫出。这里加一条独立的价格止损线。
            # ⚠️ 只收紧出场，不放松：它只会让持仓更短，绝不会让亏损拖更久。
            if hard_stop and cost > 0 and px <= cost * (1 - hard_stop):
                sig = "sell"
            # ATR 自适应止损：波动大的票给更宽的止损线，避免被正常波动扫出。
            #   stop = max(hard_stop, atr_mult × ATR/entry价)
            # 只在同时给出 atr_mult 时启用；否则纯用固定 hard_stop。
            if atr_mult and cost > 0 and entry_atr and entry_atr > 0:
                _asp = min(max(hard_stop or 0, atr_mult * entry_atr / cost), 0.15)
                if px <= cost * (1 - _asp):
                    sig = "sell"
            if sig == "sell":
                pending_sell = True
            # 最短持有期：不满则挂起（到期后立刻卖，不再等信号重现）
            if pending_sell and min_hold_bars and (i - entry_i) < min_hold_bars:
                pass
            # 卖出时间窗：不在窗口内就挂起（pending_sell 保持 True），
            # 等进入窗口再成交。不能把 pending_sell 清掉，否则这笔卖出就永远丢了。
            elif pending_sell and not _in_sell_window(dt):
                pass                                  # 继续等
            elif pending_sell and _t1_blocked(i):
                pass                                  # T+1 锁住，保留 pending，下一根重试
            elif pending_sell and not _blocked_sell(i):
                pending_sell = False
                fill = px * (1 - SLIP)
                gross = shares * fill
                fee = max(gross * COMM, MIN_COMM) + gross * STAMP
                buy_cost = shares * cost
                proceeds = gross - fee
                cash += proceeds
                trades.append({"in": ctx["m30"][entry_i]["dt"],
                               "out": dt,
                               "buy": round(cost, 3), "sell": round(fill, 3),
                               "pnl": round((proceeds / buy_cost - 1) * 100, 2),
                               "tranches": tranche_i})
                shares, cost, peak, entry_i = 0, 0.0, 0.0, 0
                entry_atr = None
                last_exit_i = i
                tranche_i, persist, bought_amount = 0, 0, 0.0
                last_bar_seen = None
                bars_since_fill = 0
            else:
                # 持仓中的加仓（后续批次）
                bars_since_fill += 1
                if tranche_i < len(fracs) and bars_since_fill >= wait:
                    # fill_while_held：不要求买入信号重现，只要还没卖就按计划加
                    sig_buy = True if fill_while_held else (sig_state == "buy")
                    if sig_buy and _in_window(dt, windows) and not _blocked_buy(i):
                        _f = fracs[tranche_i]
                        if merge_if_short and _is_last_window_bar(dt):
                            _f = sum(fracs[tranche_i:])
                        _do_buy(i, px, dt, _f)
        else:
            pending_sell = False
            sig = sigfn(ctx, i, P=P, last_exit_i=last_exit_i)
            if sig == "buy" and not _pass_filter(ctx, i):
                sig = None
            # 跨交易日 → 当天累计归零（"当天累计"只数同一个交易日内的）
            _d = dt[:10]
            if _d != cur_day:
                cur_day = _d
                day_cnt = 0
                # ===== 同日内连续确认（2026-11-27 新增）=====
                # 问题：`persist` 原先**跨日累加**，于是「昨天 15:00 buy +
                #   今天 09:45 buy」也算连续 2 根 → 早盘 09:45 就能买进。
                #   但这两根中间隔了 17.5 小时夜市，市场信息已完全变化，
                #   "连续确认"的语义不成立。
                # 实测（无窗口，532 笔）：
                #   跨夜确认 53 笔 → 平均 **−1.19%**、胜率 26%
                #   同日确认 479 笔 → 平均 **+1.14%**、胜率 32%
                #   差 2.33pt。这是"早盘买入特别差"的真正原因，
                #   **不是**用户猜的"高开低走"（开盘缺口平均仅 0.09~0.55%）。
                if confirm_same_day:
                    persist = 0
                    last_bar_seen = None
            # 信号持续性：只在「变成 buy 的最初一根」起计数，断掉就归零
            if sig == "buy":
                if last_bar_seen != dt:
                    persist += 1
                    day_cnt += 1
                    last_bar_seen = dt
            else:
                persist = 0
                last_bar_seen = None
                tranche_i = 0

            # 生效的确认根数：连续口径用 persist，当天累计口径用 day_cnt
            _eff = persist if confirm_mode == "consecutive" else day_cnt
            if sig == "buy" and _eff >= confirm:
                if (tranche_i == 0 and not _blocked_buy(i) and _in_window(dt, windows)
                        and dt[11:16] not in skip_hhmm):
                    _f0 = fracs[0]
                    if merge_if_short and _is_last_window_bar(dt):
                        # 窗口只剩这一根 → 剩余额度一并买入，避免半仓过夜
                        _f0 = sum(fracs)
                    _do_buy(i, px, dt, _f0)
                elif tranche_i == 0 and not retry and not _in_window(dt, windows):
                    # 不等了：这次信号作废（把计数清零，需重新积累）
                    persist = 0
                    last_bar_seen = None

        peak = max(peak, px) if shares else 0.0
        equity.append(cash + shares * px)
        n_hold += 1 if shares else 0

    # 收尾平掉（2026-12-27 修复未来函数：原误用 ctx["mc"][-1] 全序列末根价格，
    # 导致传 end_i 的分段回测拿段外未来价格估值；必须用窗口末根 _end-1）
    px = ctx["mc"][_end - 1]
    final = cash + shares * px * (1 - SLIP) * (1 - COMM - STAMP) if shares else cash
    r = final / CAPITAL - 1

    mdd = 0.0
    pk = equity[0] if equity else CAPITAL
    for v in equity:
        pk = max(pk, v)
        mdd = min(mdd, v / pk - 1)

    # 买入持有基准必须用**窗口末**的价格，不能用 ctx 的最后一根 ——
    # 分段回测时后者是全局末尾，会把别的月份行情算进来。
    bh = ctx["mc"][_end - 1] / ctx["mc"][start_i] - 1
    wins = [t for t in trades if t["pnl"] > 0]
    out = {"ret": r, "bh": bh, "excess": r - bh, "mdd": mdd,
           "trades": len(trades), "exp": n_hold / max(1, len(equity)),
           "win": (len(wins) / len(trades)) if trades else 0.0,
           "trade_list": trades, "fills": fills}
    if with_equity:
        # 研究用（2026-12-20 优化底池算 Sharpe）：默认不返回，避免 backtest.json 膨胀
        out["equity"] = equity
    return out
