# -*- coding: utf-8 -*-
"""
paper_sync.py —— 模拟盘（每个指数 10 万初始资金，10-01 起逐日跟单）
====================================================================

做什么
------
把各家正式策略的**信号流水**翻译成一张**真实资金账本**：
现金 / 持仓份额 / 逐笔成交 / 逐日权益 / 已实现与未实现盈亏。

为什么不是「把回测净值乘个系数」
--------------------------------
因为要留给后续的**防过拟合分析**用，必须能回答这些问题：
· 这一笔是按哪个价格成交的？信号收盘价到成交价之间滑了多少？
· 持仓了多少天？这一笔赚/亏多少？胜率如何？
· 现金与持仓市值各是多少？中间有没有因为空仓躲过大跌（捕获率）？
净值曲线回答不了，账本才能回答。

三条口径（与项目标准严格一致，不要改）
--------------------------------------
1. **T 日收盘出信号 → T+1 开盘成交**（`core` 引擎 `lag=1, price=open`）。
2. **主账本 `cost_bps = 0`**（项目标准口径，毛收益）。
3. 同时另算一条 **15bp 单边** 的含费权益 `equity_c15`，只作敏感性参考。
   ⚠️ 15bp 不是项目标准口径，别拿它去和 `metrics.json` 比。

★★ 与引擎 nav 的关系（重要，别误判成 bug）
-------------------------------------------
引擎的日收益是 `p_prev×隔夜段 + p×日内段`（**加性**），而真实资金账户是**复利** ——
两者差一个 cross term（`隔夜×日内`）。方向不固定：**整段回测实测 6 家全为负**
（−0.21 ~ −2.03pp / 3.5 年，隔夜与日内常反号 → cross term 多为负）；
但短窗口下跌段可能为正（a1000 在 10-01~11-19 是 +0.74pp）。
本脚本用两道校验把这件事分开：

· **时点校验**：按引擎加性口径重放 → 必须与 `nav` 逐日一致（偏差 < 1e-9）→ 证明
  「成交日、成交价、仓位」与引擎完全相同；
· **复利差**：`engine_nav_gap` 只**记录**不报错，在汇总里如实打印。
  详见 `paper/README.md` 与 `probe/JUDGEMENTS.md` J25。

账户开立
--------
`BASE_DATE = 2026-09-30`（10-01 前的最后一个交易日）：

· 10-01~10-07 是长假，10-08 才是第一个可交易日 → 账户以 **09-30 收盘**为起点，
  这样「10 月以来的全部涨跌」都被计入，不会漏掉 10-08 的跳空。
· **承接持仓**：若策略在 09-30 已满仓（a1000 / sse50），账户直接按 09-30 收盘价建仓，
  否则持币待信号。⚠️ 不能一律从空仓开始 —— 那样 a1000 会一直空仓到 11-19 的 SELL，
  整段行情都测不到，等于测了个假账户。

产出
----
    paper/config.json                 账户参数（初始资金 / 基准日 / 费率）
    paper/<策略>/{ledger,equity}.csv   流水 + 逐日权益
    paper/<策略>/summary.json         当前状态快照（供后续分析程序读）
    paper/paper.html                  看板（被 index.html 作为 Tab 内嵌）

用法
----
    python paper_sync.py                  # 增量同步（幂等：每次从 signals.csv 重算）
    python paper_sync.py --check          # 只打印汇总，不写文件
    python paper_sync.py --no-html        # 不重建 paper.html
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PAPER = ROOT / "paper"
STRAT = ROOT / "index-strategy"

#: 账户参数（改这里就够）
INITIAL_CAPITAL = 100_000.0
BASE_DATE = "2026-09-30"      # 10-01 起计的最后一个交易日
FEE_BPS_MAIN = 0.0            # 项目标准：毛收益
FEE_BPS_SENS = 15.0           # 敏感性：单边 15bp
ANN_DAYS = 244

#: ★ 账户按「指数最新交易日收盘」重估，不等策略因子落库。
#: 这是**资金口径**与**策略口径**的分离：
#:   · 策略信号/看板 → 仍是 T 日收盘出信号、T+1 开盘成交，数据日取决于面板（含期货的等中金所）；
#:   · 账户权益 → 每天收盘按持仓市值重估，只要有指数日线就能算。
#: `--no-extend` 可关闭（回到「账户只跟策略数据日」的旧行为）。
EXTEND_TO_CLOSE = True


# ==========================================================================
# 账本
# ==========================================================================
def _account(df: pd.DataFrame, initial: float, fee_bps: float) -> tuple[pd.DataFrame, pd.DataFrame]:
    """把「逐日仓位序列」翻译成账本。

    参数
    ----
    df : 至少含 date / index_open / index_close / position 四列，**首行是基准日**。
    fee_bps : 单边费率（万分之一单位为 bp）。

    返回 (ledger, equity)
    ---------------------
    ledger : 每笔成交一行（含首次建仓）
    equity : 每个交易日一行（现金 / 份额 / 市值 / 权益）
    """
    fee = float(fee_bps) / 10000.0
    rows: list[dict] = []
    eq: list[dict] = []
    cash = float(initial)
    shares = 0.0
    entry: dict | None = None
    cost_drag = 0.0

    d0 = df.iloc[0]
    # ---- 开仓：承接基准日已有仓位 ----
    pos0 = float(d0["position"])
    if pos0 > 0:
        px = float(d0["index_close"])
        budget = cash
        qty = budget / (px * (1 + fee))
        amount = qty * px
        f = amount * fee
        cash = budget - amount - f
        shares = qty
        cost_drag += f
        entry = {"date": str(d0["date"]), "price": px, "qty": qty, "amount": amount}
        rows.append({
            "seq": len(rows) + 1, "signal_date": "—", "exec_date": str(d0["date"]),
            "action": "OPEN", "action_label": "开局建仓（承接策略持仓）",
            "from_position": 0.0, "to_position": pos0,
            "signal_close": px, "exec_price": px, "gap_pct": 0.0,
            "qty": qty, "amount": amount, "fee": f, "cash_after": cash,
            "holding_value": qty * px, "equity_after": cash + qty * px,
            "reason": f"策略在 {d0['date']} 已持有 {pos0:.0%} 仓位 → 按收盘价承接",
            "hold_days": None, "realized_pnl": None, "realized_ret": None,
        })
    eq.append({
        "date": str(d0["date"]), "close": float(d0["index_close"]),
        "position": pos0, "shares": shares, "cash": cash,
        "holding_value": shares * float(d0["index_close"]),
        "equity": cash + shares * float(d0["index_close"]),
    })

    # ---- 逐日：仓位发生变化的日子 = 当日开盘成交 ----
    for i in range(1, len(df)):
        r = df.iloc[i]
        prev = df.iloc[i - 1]
        date = str(r["date"])
        pos_now = float(r["position"])
        pos_prev = float(prev["position"])

        if abs(pos_now - pos_prev) > 1e-9:
            px_sig = float(prev["index_close"])
            px_exec = float(r["index_open"])
            equity_prev = cash + shares * px_sig

            if pos_now > pos_prev:                       # 买入（清仓后满仓）
                amount = cash / (1 + fee)
                qty = amount / px_exec
                f = amount * fee
                cash = cash - amount - f
                shares += qty
                cost_drag += f
                entry = {"date": date, "price": px_exec, "qty": qty, "amount": amount}
                pnl = ret = hold_days = None
            else:                                        # 卖出（满仓后清仓）
                qty = shares
                amount = qty * px_exec
                f = amount * fee
                cash = cash + amount - f
                shares = 0.0
                cost_drag += f
                pnl = ret = hold_days = None
                if entry:
                    pnl = amount - f - entry["amount"] * (1 + fee)
                    ret = pnl / (entry["amount"] * (1 + fee))
                    hold_days = int(
                        df.index[df["date"].astype(str) == date][0]
                        - df.index[df["date"].astype(str) == entry["date"]][0]
                    )
                    entry = None

            rows.append({
                "seq": len(rows) + 1,
                "signal_date": str(prev["date"]), "exec_date": date,
                "action": str(prev.get("action") or ("BUY" if pos_now > pos_prev else "SELL")),
                "action_label": _act_label(prev.get("action"), pos_now, pos_prev),
                "from_position": pos_prev, "to_position": pos_now,
                "signal_close": px_sig, "exec_price": px_exec,
                "gap_pct": (px_exec / px_sig - 1) if px_sig else None,
                "qty": qty, "amount": amount, "fee": f, "cash_after": cash,
                "holding_value": shares * float(r["index_close"]),
                "equity_after": cash + shares * float(r["index_close"]),
                "reason": str(prev.get("reason") or ""),
                "hold_days": hold_days, "realized_pnl": pnl, "realized_ret": ret,
                "equity_before": equity_prev,
            })

        eq.append({
            "date": date, "close": float(r["index_close"]),
            "position": pos_now, "shares": shares, "cash": cash,
            "holding_value": shares * float(r["index_close"]),
            "equity": cash + shares * float(r["index_close"]),
        })

    ledger = pd.DataFrame(rows)
    if len(ledger) and "equity_before" not in ledger.columns:
        ledger["equity_before"] = None
    equity = pd.DataFrame(eq)
    equity.attrs["cost_drag"] = cost_drag
    return ledger, equity


def _act_label(action, pos_now: float, pos_prev: float) -> str:
    a = str(action or "").upper()
    if a == "CONFLICT_FLAT":
        return "冲突清仓"
    if a == "BUY":
        return "买入建仓"
    if a == "SELL":
        return "卖出清仓"
    return "买入建仓" if pos_now > pos_prev else "卖出清仓"


# ==========================================================================
# 单个策略
# ==========================================================================
def _rule_factors(cfg: dict) -> list[str]:
    out = []
    for r in ((cfg.get("signals") or {}).get("rules") or []):
        for c in (r.get("conditions") or []):
            f = c.get("factor")
            if f and f not in out:
                out.append(f)
    return out


# ==========================================================================
# ★ 收盘重估：把账户延展到「最新交易日收盘」，不必等策略因子落库
# ==========================================================================
def _index_px(market: str) -> pd.DataFrame | None:
    """取该市场的指数日线（含 open/close），用于账户重估。

    为什么用指数而不是策略 `signals.csv`
    ------------------------------------
    账户权益是**资金口径**：每天都按收盘价重估持仓，这与「策略是否已算到这一天」无关。
    而策略面板里含有期货/期权列，需要等中金所每日文件（次日 00:09~09:30）；
    指数日线（新浪）收盘后十几分钟就有。

    ★ 延展只用两样东西，都**不依赖当日因子**：
      · **成交价** = 信号日次日（= 缺失日首日）的**开盘价** —— 决策在信号日收盘就定了；
      · **重估价** = 每日**收盘价**。
    所以「用 11-30 的行情把 11-27 的信号执行掉」不是前视：11-27 那天并不知道 11-30 的价格。
    """
    try:
        sys.path.insert(0, str(ROOT / "get-data"))
        import markets  # noqa: PLC0415
        from index_quote import index_daily  # noqa: PLC0415

        sym = markets.MARKETS[market].index_symbol
        d = index_daily(sym, force=True)          # 强制刷新，但内部有尾部补全+并集
        d["date"] = pd.to_datetime(d["date"]).dt.strftime("%Y-%m-%d")
        return d[["date", "open", "close"]]
    except Exception as e:  # noqa: BLE001
        print(f"    [warn] {market} 指数重估取数失败：{type(e).__name__}: {e}")
        return None


def _extend_to_close(df: pd.DataFrame, px: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """把逐日表延展到指数最新交易日（只补价格与仓位，不补因子）。

    返回 (延展后的 df, 元信息)
    -------------------------
    元信息含 `signal_as_of`（策略原始数据日）与 `executed_on`（延展期首日成交日），
    供页面区分「策略数据日」与「账户数据日」。
    """
    meta = {"signal_as_of": str(df["date"].iloc[-1]), "extended": 0,
            "executed_on": None, "exec_action": None}
    if px is None or not len(px):
        return df, meta

    last_date = str(df["date"].iloc[-1])
    later = px[px["date"] > last_date].reset_index(drop=True)
    if not len(later):
        return df, meta

    last = df.iloc[-1]
    pos0 = float(last["position"])
    tgt = last.get("target_position")
    tgt = pos0 if (tgt is None or pd.isna(tgt)) else float(tgt)
    #: 信号日收盘已定的那次调仓 → 在延展期**第一个交易日开盘**执行
    exec_action = str(last.get("action") or "") if abs(tgt - pos0) > 1e-9 else ""
    reason0 = str(last.get("reason") or "")

    add = []
    for i, r in later.iterrows():
        add.append({
            "date": str(r["date"]),
            "index_open": float(r["open"]),
            "index_close": float(r["close"]),
            "position": tgt,               # 执行后仓位（无 pending 时等于原仓位）
            "target_position": tgt,
            "action": exec_action if i == 0 else None,
            "reason": (reason0 + "　【账户按收盘重估延展，成交价=该日开盘】") if (i == 0 and exec_action) else (
                "账户收盘重估延展（无新信号）" if i == 0 else None),
            "nav": float("nan"),           # 策略未算这一天 → 不参与时点校验
            "_extended": True,
        })
    if add:
        meta["extended"] = len(add)
        meta["executed_on"] = add[0]["date"] if exec_action else None
        meta["exec_action"] = exec_action or None
    return pd.concat([df, pd.DataFrame(add)], ignore_index=True), meta


def build_one(d: Path, *, check: bool = False) -> dict:
    cfg = json.loads((d / "config.json").read_text(encoding="utf-8"))
    sig = pd.read_csv(d / "data" / "signals.csv")
    sig["date"] = sig["date"].astype(str)

    if BASE_DATE not in set(sig["date"]):
        raise ValueError(f"{d.name}: signals.csv 缺基准日 {BASE_DATE}")

    df = sig[sig["date"] >= BASE_DATE].reset_index(drop=True).copy()

    # ---- ★ 收盘重估：延展到指数最新交易日（不等策略因子）----
    #   策略看板仍是 T+1、有自己的数据日；**账户**是资金口径，每天按收盘重估。
    meta = {"signal_as_of": str(df["date"].iloc[-1]), "extended": 0,
            "executed_on": None, "exec_action": None}
    if EXTEND_TO_CLOSE:
        px = _index_px(str(sig["market"].iloc[-1]))
        if px is not None:
            df, meta = _extend_to_close(df, px)
            if meta["extended"]:
                print(f"    [重估] {d.name}：策略数据日 {meta['signal_as_of']} → 账户延展 "
                      f"{meta['extended']} 天到 {df['date'].iloc[-1]}"
                      + (f"（{meta['exec_action']} 于 {meta['executed_on']} 开盘成交）"
                         if meta["executed_on"] else "（无新信号，仅按收盘重估）"))

    #: 时点校验只能用策略**自己算过**的行（延展行的 nav 是 NaN）
    core = df[df.get("_extended", False) != True] if "_extended" in df.columns else df  # noqa: E712

    ledger, equity = _account(df, INITIAL_CAPITAL, FEE_BPS_MAIN)
    _, equity_c15 = _account(df, INITIAL_CAPITAL, FEE_BPS_SENS)
    equity["equity_c15"] = equity_c15["equity"].values

    # ---- 校验：① 成交时点（引擎加性口径重放必须与 nav 逐日一致）----
    nav = core.set_index("date")["nav"].astype(float)
    engine = _engine_curve(core, INITIAL_CAPITAL)
    engine.index = nav.index.tolist()
    ratio_e = engine / nav
    dev = float((ratio_e / ratio_e.iloc[0] - 1).abs().max())
    # ---- ② 真实复利 vs 引擎 nav 的差（cross term，非错误）----
    #    ⚠️ 必须**同一日**比较：延展后 equity 比 engine 多几天，直接用末值会比错。
    eq_core = equity[equity["date"].isin(nav.index)]["equity"]
    gap = float(eq_core.iloc[-1] / engine.iloc[-1] - 1)
    _check_consistency(d.name, dev, gap)

    # ---- 信号明细：把触发日的因子快照挂到每一笔成交上 ----
    facs = [f for f in _rule_factors(cfg) if f in df.columns]
    if facs and len(ledger):
        snap = df.set_index("date")[facs]
        for f in facs:
            vals = []
            for sd in ledger["signal_date"]:
                vals.append(snap[f].get(sd) if sd != "—" else None)
            ledger[f"f__{f}"] = vals

    # ---- 基准（同期买入持有） ----
    # 🔴 基准价用**基准日开盘价**，不是收盘价（2026-12-03 统一口径）
    #    理由：策略是「T 日收盘出信号、T+1 **开盘**成交」（config: execution.lag=1,
    #    price=open），所以「同一时点能买入」的对照就是基准日**开盘**买入持有。
    #    用收盘价会与策略成交价不同源，且让「同期基准」系统性偏乐观
    #    （开盘买入到当日收盘其实已经亏了）。
    #    实测科创50：9-30 开盘 1576.514 / 收盘 1530.006，差 3.04%
    #    → 该策略超额由 +29.94% 变 +32.64%，与底池页（build_pool.py）对齐。
    base_px = float(df["index_open"].iloc[0])
    equity["benchmark"] = INITIAL_CAPITAL * equity["close"] / base_px

    last = equity.iloc[-1]
    init_eq = INITIAL_CAPITAL
    ret = last["equity"] / init_eq - 1
    ret15 = last["equity_c15"] / init_eq - 1
    ret_b = last["benchmark"] / init_eq - 1
    days = len(equity)

    dd = equity["equity"] / equity["equity"].cummax() - 1
    i_min = dd.idxmin()
    peak_date = str(equity.loc[:i_min, "date"][equity.loc[:i_min, "equity"].idxmax()])
    trough_date = str(equity.loc[i_min, "date"])

    closed = ledger[ledger["realized_pnl"].notna()] if len(ledger) else ledger
    n_trade = int(len(ledger))
    n_closed = int(len(closed))
    win = float((closed["realized_pnl"] > 0).mean()) if n_closed else None
    avg_hold = float(closed["hold_days"].mean()) if n_closed else None
    realized = float(closed["realized_pnl"].sum()) if n_closed else 0.0

    st = json.loads((d / "data" / "state.json").read_text(encoding="utf-8"))
    pending = None
    if st.get("target_position") is not None and abs(float(st["target_position"]) - float(st["position"])) > 1e-9:
        #: 策略层面「还没落库确认」的待执行；账户层可能已按收盘重估提前执行了
        booked = meta.get("executed_on") is not None
        pending = {
            "target_position": float(st["target_position"]),
            "current_position": float(st["position"]),
            "signal_date": (st.get("last_event") or {}).get("date"),
            "booked_by_account": booked,
            "booked_on": meta.get("executed_on"),
            "note": (f"账户已按收盘重估在 {meta['executed_on']} 开盘成交；"
                     f"策略数据日仍为 {meta['signal_as_of']}，待数据齐后确认"
                     if booked else "T 日收盘出信号 → 下一交易日开盘成交"),
        }

    summary = {
        "strategy": d.name,
        "name": cfg.get("name") or d.name,
        "universe": (cfg.get("universe") or {}).get("name"),
        "version": cfg.get("version"),
        "base_date": BASE_DATE,
        "initial_capital": INITIAL_CAPITAL,
        "as_of": str(equity["date"].iloc[-1]),
        #: 账户数据日（按收盘重估）可以与策略数据日不同 —— 见 EXTEND_TO_CLOSE 注释
        "signal_as_of": meta.get("signal_as_of"),
        "extended_days": int(meta.get("extended") or 0),
        "extended_exec": ({"date": meta.get("executed_on"), "action": meta.get("exec_action")}
                          if meta.get("executed_on") else None),
        "trading_days": days,
        "equity": float(last["equity"]),
        "equity_c15": float(last["equity_c15"]),
        "total_return": ret,
        "total_return_c15": ret15,
        "benchmark_return": ret_b,
        "excess": ret - ret_b,
        "cagr": (1 + ret) ** (ANN_DAYS / days) - 1 if days > 0 else None,
        "cagr_note": "样本不足 120 个交易日，年化为机械外推，仅供参考",
        "max_drawdown": float(dd.min()),
        "dd_peak_date": peak_date,
        "dd_trough_date": trough_date,
        "current_position": float(last["position"]),
        "target_position": st.get("target_position"),
        "cash": float(last["cash"]),
        "holding_value": float(last["holding_value"]),
        "holding_days_ratio": float((equity["position"] > 0).mean()),
        "n_trades": n_trade,
        "n_round_trips": n_closed,
        "win_rate": win,
        "avg_hold_days": avg_hold,
        "realized_pnl": realized,
        "pending": pending,
        "fee_bps_main": FEE_BPS_MAIN,
        "fee_bps_sens": FEE_BPS_SENS,
        "timing_check_max_dev": dev,
        "engine_nav_gap": gap,
    }

    ledger_out = ledger.drop(columns=[c for c in ("equity_before",) if c in ledger.columns])
    if not check:
        out = PAPER / d.name
        out.mkdir(parents=True, exist_ok=True)
        ledger_out.to_csv(out / "ledger.csv", index=False, encoding="utf-8")
        equity.to_csv(out / "equity.csv", index=False, encoding="utf-8")
        (out / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    summary["_ledger"] = ledger_out
    summary["_equity"] = equity
    return summary


def _engine_curve(df: pd.DataFrame, initial: float) -> pd.Series:
    """按**引擎口径**重放净值：`ret = p_prev*隔夜 + p*日内`（加性拆解）。

    用途：验证模拟盘的**成交时点与仓位**与引擎完全一致（这条必须过）。
    ⚠️ 注意引擎把两段**相加**而不是复利相乘，真实资金账户是复利 —— 两者会差一个
    cross term（`隔夜×日内`）。所以这条曲线**只用来对齐时点**，不用来当账户权益。
    详见 `paper/README.md`「引擎近似」一节与 `probe/JUDGEMENTS.md` J25。
    """
    c = df["index_close"].astype(float)
    o = df["index_open"].astype(float)
    ov = o / c.shift(1) - 1.0
    idr = c / o - 1.0
    p = df["position"].astype(float)
    pp = p.shift(1).fillna(0.0)
    ret = pp * ov.fillna(0.0) + p * idr.fillna(0.0)
    return initial * (1.0 + ret.fillna(0.0)).cumprod()


def _check_consistency(name: str, dev: float, gap: float) -> None:
    """① 成交时点必须与引擎逐日一致（硬断言）；② 复利差只记录不报错。"""
    if dev > 1e-9:
        _CONS_ERR.append(f"{name} 成交时点偏差 {dev:.2e}（>1e-9，说明仓位/成交价没对上）")
    _GAPS[name] = gap


_CONS_ERR: list[str] = []
_GAPS: dict[str, float] = {}


# ==========================================================================
# 看板
# ==========================================================================
def _pct(v, n=2, sign=False):
    if v is None or (isinstance(v, float) and v != v):
        return "—"
    s = f"{v*100:+.{n}f}%" if sign else f"{v*100:.{n}f}%"
    return s


def render_html(summaries: list[dict]) -> Path:
    data = []
    for s in summaries:
        led = s.pop("_ledger")
        eq = s.pop("_equity")
        s["ledger"] = led.fillna("").to_dict("records")
        s["equity_curve"] = [
            {"d": r["date"], "e": round(r["equity"], 2), "b": round(r["benchmark"], 2)}
            for _, r in eq.iterrows()
        ]
        data.append(s)

    payload = json.dumps({"accounts": data}, ensure_ascii=False, separators=(",", ":"))
    payload = payload.replace("</", "<\\/")

    return _write_html(payload)


def _write_html(payload: str) -> Path:
    html = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>模拟盘 · 10-01 起逐日跟单（每个指数 10 万）</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
:root{--bg:#f5f6f8;--card:#fff;--line:#e4e7ec;--text:#1b2230;--muted:#6b7480;
--red:#d64541;--red-soft:#fdeceb;--green:#00a06b;--green-soft:#e8f6f1;--blue:#3b7dd8;--blue-soft:#eaf2fd;
--amber:#d99414;--amber-soft:#fdf4e3;--grey:#8b95a3;
--shadow:0 1px 2px rgba(16,24,40,.06),0 1px 3px rgba(16,24,40,.04)}
body{background:var(--bg);color:var(--text);font:13px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;padding:18px 20px 40px}
.wrap{max-width:1320px;margin:0 auto}
h1{font-size:18px;font-weight:650;letter-spacing:.2px}
h1 .sub{color:var(--muted);font-size:12px;font-weight:400;margin-left:10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;box-shadow:var(--shadow);margin-top:14px;overflow:hidden}
.card>.hd{display:flex;align-items:center;gap:12px;flex-wrap:wrap;padding:12px 16px;border-bottom:1px solid var(--line);background:linear-gradient(#fcfdfdfd,#f8f9fb)}
.card>.hd .nm{font-size:15px;font-weight:640}
.card>.hd .tag{font-size:11px;color:var(--muted);border:1px solid var(--line);border-radius:5px;padding:1px 6px;background:#fff}
/* 数据日落后于其他账户（有期货的市场要等中金所文件）→ 琥珀色提示 */
.tag.stale{background:var(--amber-soft);border-color:#f0d9a8;color:#8a5d00;font-weight:600}
.kpis{display:flex;flex-wrap:wrap;gap:0;border-bottom:1px solid var(--line)}
.kpi{flex:1 1 128px;padding:10px 14px;border-right:1px solid var(--line);min-width:118px}
.kpi:last-child{border-right:none}
.kpi .k{display:block;color:var(--muted);font-size:11px;margin-bottom:2px}
.kpi .v{font-size:15px;font-weight:650;font-variant-numeric:tabular-nums}
.pos{color:var(--red)}.neg{color:var(--green)}.dim{color:var(--muted)}
table{width:100%;border-collapse:collapse;font-size:12px}
th,td{padding:7px 10px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
th{background:#fafbfc;color:var(--muted);font-weight:600;font-size:11.5px;position:sticky;top:0}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
tr:hover td{background:#fbfcfd}
.pill{display:inline-block;padding:1px 7px;border-radius:5px;font-size:11.5px;font-weight:600}
.pill.buy{background:var(--red-soft);color:var(--red)}
.pill.sell{background:var(--green-soft);color:var(--green)}
.pill.flat{background:var(--amber-soft);color:#8a5d00}
.pill.open{background:var(--blue-soft);color:var(--blue)}
.reason{white-space:normal;color:var(--muted);max-width:420px;min-width:260px}
.spark{display:block}
.foot{color:var(--muted);font-size:11.5px;padding:10px 16px;background:#fafbfc;border-top:1px solid var(--line)}
.foot b{color:var(--text)}
details>summary{cursor:pointer;color:var(--blue);font-size:12px;padding:8px 16px;user-select:none;background:#fafbfc}
/* 次级指标条：默认折叠，只露一行提示，把屏留给核心 KPI 与操作记录 */
details.more{border-top:1px solid var(--line)}
details.more>summary{list-style:none;display:flex;align-items:center;gap:6px;
  padding:6px 14px;color:var(--muted);font-size:11.5px;background:#fcfcfd}
details.more>summary::-webkit-details-marker{display:none}
details.more>summary::before{content:"▸";color:var(--grey);font-size:10px;transition:transform .15s}
details.more[open]>summary::before{content:"▾"}
details.more>summary:hover{background:#f7f8fa;color:var(--text)}
details.more .morebody{padding:8px 14px 10px;font-size:12px;color:var(--text);
  border-top:1px dashed var(--line);background:#fdfdfd}
.sect{padding:0}
.hint{color:var(--muted);font-size:11.5px;margin-top:10px}
.warn{background:var(--amber-soft);color:#8a5d00;border-radius:6px;padding:3px 9px;font-size:11.5px;display:inline-block}
/* 已入账（账户按收盘重估提前成交，策略数据待齐）—— 用蓝色区别于「待执行」的琥珀色 */
.booked{background:var(--blue-soft);color:#1d4f91;border-radius:6px;padding:3px 9px;font-size:11.5px;display:inline-block}
</style></head>
<body><div class="wrap">
<h1>模拟盘 · 逐日跟单<span class="sub" id="sub"></span></h1>
<div class="hint">口径：<b>T 日收盘出信号 → T+1 开盘成交</b>；主账本 <b>cost_bps=0</b>（与正式策略一致，可与 <code>metrics.json</code> 对照），
另列 <b>15bp 单边</b>含费权益仅作敏感性参考。开局按 2026-09-30 收盘承接策略持仓。</div>
<div id="cards"></div>
<div class="foot">
<b>怎么读</b>：①「当前权益」= 现金 + 持仓市值（按最新收盘）；②「区间收益」是 09-30 至最新交易日，
样本仅数十个交易日，<b>年化为机械外推、无统计意义</b>；③「滑点」= 成交开盘价 / 信号日收盘价 − 1，
正数表示高开成交（买贵/卖贵）；④每笔的「持仓天数 / 已实现盈亏」用于后续做胜率与捕获率分析。
</div>
</div>
<script>
const DATA = __PAYLOAD__;
const accounts = DATA.accounts;
function fmtPct(v,n=2,sign=true){ if(v===null||v===undefined||isNaN(v)) return '—';
  return (sign&&v>0?'+':'') + (v*100).toFixed(n) + '%'; }
function cls(v){ if(v===null||v===undefined||isNaN(v)) return ''; return v>0?'pos':(v<0?'neg':''); }
function money(v){ if(v===null||v===undefined||isNaN(v)) return '—';
  return v.toLocaleString('zh-CN',{maximumFractionDigits:0}); }
function pill(a,label){
  const t=(a||'').toUpperCase();
  const k=t==='BUY'?'buy':(t==='SELL'?'sell':(t==='CONFLICT_FLAT'?'flat':(t==='OPEN'?'open':'buy')));
  return '<span class="pill '+k+'">'+(label||a||'')+'</span>';
}
//: 各户数据日可能不同（有期货的市场要等中金所每日行情文件，通常次日早上才发布）
var asofs = accounts.map(function(a){return a.as_of||''}).sort();
var latest = asofs.length ? asofs[asofs.length-1] : '—';
var staleN = accounts.filter(function(a){return a.as_of!==latest}).length;
var sigStale = accounts.filter(function(a){return a.signal_as_of && a.signal_as_of!==a.as_of}).length;
document.getElementById('sub').textContent =
  accounts.length + ' 个账户　·　每户 ' + money(accounts[0].initial_capital) + ' 元　·　基准日 ' + accounts[0].base_date + ' 开盘' +
  '　·　账户权益已到 ' + latest + (staleN ? '（' + staleN + ' 户滞后）' : '') +
  (sigStale ? '　·　其中 ' + sigStale + ' 户的策略信号日仍是上一交易日（账户已按收盘重估）' : '');

const cards = document.getElementById('cards');
accounts.forEach(function(a,i){
  const behind = a.as_of && latest && a.as_of !== latest;
  //: 账户数据日（权益重估到哪天）与策略数据日（信号算到哪天）是两个概念，都要标出来
  const asofTag = '<span class="tag' + (behind?' stale':'') + '" title="账户权益按该日收盘重估">账户 ' +
      (a.as_of||'—') + '</span>';
  const sigTag = (a.signal_as_of && a.signal_as_of !== a.as_of)
      ? '<span class="tag stale" title="策略面板的数据日（含期货的市场要等中金所文件）">信号 ' +
        a.signal_as_of + '</span>' : '';
  let pend = '';
  if (a.pending) {
    if (a.pending.booked_by_account) {
      pend = '<span class="booked">已入账：' + (a.pending.signal_date||'') + ' 信号，' +
        (a.pending.booked_on||'') + ' 开盘成交（策略数据齐后确认）</span>';
    } else {
      pend = '<span class="warn">待执行：' + (a.pending.signal_date||'') +
        ' 信号，下一交易日开盘成交（目标 ' + a.pending.target_position + '）</span>';
    }
  }
  let h = '<div class="card"><div class="hd"><span class="nm">' + (a.universe||a.strategy) +
    '</span>' + asofTag + sigTag + '<span class="tag">' + (a.name||'') + '</span><span class="tag">v' + (a.version||'—') +
    '</span><span class="tag">' + (a.strategy||'') + '</span>' + pend + '</div>';
  h += '<div class="kpis">';
  [[ '当前权益', money(a.equity)+' 元', ''],
   [ '区间收益', fmtPct(a.total_return,2,true), cls(a.total_return)],
   [ '同期基准', fmtPct(a.benchmark_return,2,true), cls(a.benchmark_return)],
   [ '超额', fmtPct(a.excess,2,true), cls(a.excess)],
   [ '含费(15bp)', fmtPct(a.total_return_c15,2,true), cls(a.total_return_c15)],
   [ '最大回撤', fmtPct(a.max_drawdown,2,false), 'neg'],
   [ '当前仓位', (a.current_position>0?'满仓':'空仓'), ''],
   [ '持仓市值', money(a.holding_value)+' 元', 'dim'],
   [ '成交笔数', a.n_trades, ''],
   [ '已实现', money(a.realized_pnl)+' 元', cls(a.realized_pnl)]
  ].forEach(function(k){
    h += '<div class="kpi"><span class="k">'+k[0]+'</span><span class="v '+k[2]+'">'+k[1]+'</span></div>';
  });
  h += '</div>';
  //: 次级指标折叠起来：默认只留上面那行核心 KPI 卡，提高一屏能看到的账户数。
  var more = '<span class="k">回撤峰谷</span> ' +
       '<span class="dim">'+(a.dd_peak_date||'—')+' → '+(a.dd_trough_date||'—')+'</span>' +
       '　<span class="k">持仓天数占比</span> '+fmtPct(a.holding_days_ratio,1,false) +
       '　<span class="k">收盘笔数</span> '+(a.n_round_trips||0) +
       (a.win_rate!==null&&a.win_rate!==undefined?('　<span class="k">胜率</span> '+fmtPct(a.win_rate,1,false)):'') +
       (a.avg_hold_days?('　<span class="k">平均持仓</span> '+a.avg_hold_days.toFixed(1)+' 交易日'):'');
  h += '<details class="more"><summary>' +
       '<span class="dim">更多指标</span>' +
       '<span class="dim" style="opacity:.75">（回撤峰谷 · 持仓占比 · 收盘笔数 · 胜率 · 平均持仓）</span>' +
       '</summary><div class="morebody">' + more + '</div></details>';
  h += '<details><summary>操作记录（'+(a.ledger?a.ledger.length:0)+' 笔）</summary><div class="sect" style="max-height:420px;overflow:auto">';
  h += '<table><thead><tr><th>#</th><th>信号日</th><th>成交日</th><th>操作</th><th class="num">成交价</th>' +
       '<th class="num">信号收盘</th><th class="num">滑点</th><th class="num">数量</th><th class="num">金额</th>' +
       '<th class="num">成交后权益</th><th class="num">持仓天数</th><th class="num">已实现盈亏</th><th>触发原因</th></tr></thead><tbody>';
  (a.ledger||[]).forEach(function(r){
    h += '<tr><td>'+(r.seq||'')+'</td><td>'+(r.signal_date||'')+'</td><td>'+(r.exec_date||'')+'</td>' +
      '<td>'+pill(r.action, r.action_label)+'</td>' +
      '<td class="num">'+(r.exec_price!=null?Number(r.exec_price).toFixed(2):'—')+'</td>' +
      '<td class="num">'+(r.signal_close!=null?Number(r.signal_close).toFixed(2):'—')+'</td>' +
      '<td class="num '+cls(r.gap_pct)+'">'+(r.gap_pct!=null?fmtPct(r.gap_pct,2,true):'—')+'</td>' +
      '<td class="num">'+(r.qty!=null?(Number(r.qty)/10000).toFixed(2)+'万':"—")+'</td>' +
      '<td class="num">'+money(r.amount)+'</td>' +
      '<td class="num">'+money(r.equity_after)+'</td>' +
      '<td class="num">'+(r.hold_days!=null&&r.hold_days!==""?r.hold_days:'—')+'</td>' +
      '<td class="num '+cls(r.realized_pnl)+'">'+(r.realized_pnl!=null&&r.realized_pnl!==""?money(r.realized_pnl):'—')+'</td>' +
      '<td class="reason">'+(r.reason||'')+'</td></tr>';
  });
  h += '</tbody></table></div></details>';
  h += '</div>';
  cards.insertAdjacentHTML('beforeend', h);
});
</script></body></html>
"""
    out = PAPER / "paper.html"
    out.write_text(html.replace("__PAYLOAD__", payload), encoding="utf-8")
    return out


# ==========================================================================
# 入口
# ==========================================================================
def sync(*, check: bool = False, html: bool = True, quiet: bool = False) -> list[dict]:
    #: 复位校验缓存：同一进程里可能被多次调用（update_all 会 import 本模块）
    _CONS_ERR.clear()
    _GAPS.clear()
    PAPER.mkdir(parents=True, exist_ok=True)
    dirs = sorted(p for p in STRAT.glob("panic-*") if (p / "data" / "signals.csv").exists())
    if not dirs:
        raise SystemExit("未找到任何策略的 data/signals.csv")

    (PAPER / "config.json").write_text(json.dumps({
        "initial_capital": INITIAL_CAPITAL,
        "base_date": BASE_DATE,
        "fee_bps_main": FEE_BPS_MAIN,
        "fee_bps_sensitivity": FEE_BPS_SENS,
        "execution": {"lag": 1, "price": "open"},
        "note": "主账本为项目标准口径（0bp 毛收益），equity_c15 为 15bp 单边敏感性",
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    out = []
    for d in dirs:
        s = build_one(d, check=check)
        out.append(s)

    if not quiet:
        print(f"\n{'='*104}\n模拟盘　初始资金 {INITIAL_CAPITAL:,.0f}　基准日 {BASE_DATE}　"
              f"（{pd.Timestamp(BASE_DATE).date()} 收盘，10-01 起计）\n{'='*104}")
        print(f"{'标的':10s} {'最新日':12s} {'仓位':6s} {'权益':>10s} {'区间收益':>9s} "
              f"{'基准':>8s} {'超额':>8s} {'含费15':>8s} {'回撤':>8s} {'笔数':>4s}")
        print("-" * 104)
        for s in out:
            print(f"{(s['universe'] or s['strategy']):10s} {s['as_of']:12s} "
                  f"{'满仓' if s['current_position']>0 else '空仓':6s} "
                  f"{s['equity']:10,.0f} {s['total_return']*100:+8.2f}% {s['benchmark_return']*100:+7.2f}% "
                  f"{s['excess']*100:+7.2f}% {s['total_return_c15']*100:+7.2f}% "
                  f"{s['max_drawdown']*100:7.2f}% {s['n_trades']:4d}")
        tot = sum(s["equity"] for s in out)
        print("-" * 104)
        print(f"{'合计':10s} {'':12s} {'':6s} {tot:10,.0f} "
              f"{(tot/(INITIAL_CAPITAL*len(out))-1)*100:+8.2f}%")

        if _CONS_ERR:
            print("\n❌ 成交时点校验失败（模拟盘的成交日/成交价与引擎不一致）：")
            for e in _CONS_ERR:
                print("   ·", e)
        else:
            print(f"\n✓ 成交时点校验通过：{len(out)} 家的成交日 / 成交价 / 仓位与引擎逐日一致"
                  f"（按引擎加性口径重放，偏差 < 1e-9）")
            print("⚠ 复利差（真实资金账户 − 引擎 nav）："
                  + "　".join(f"{k.split('-',1)[-1]} {v*100:+.2f}pp"
                              for k, v in _GAPS.items()))
            print("  → 引擎把隔夜段与日内段**相加**、账户是**复利**，缺 cross term。"
                  "整段回测 6 家全为负（−0.21~−2.03pp/3.5 年）→ 引擎 nav 略偏乐观。"
                  "见 J25，未擅自改引擎。")

    if html and not check:
        p = render_html(out)
        if not quiet:
            print(f"  ✅ 看板已生成 {p.relative_to(ROOT)}")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="模拟盘同步（10-01 起，每户 10 万）")
    ap.add_argument("--check", action="store_true", help="只打印汇总，不写文件")
    ap.add_argument("--no-html", action="store_true", help="不重建 paper.html")
    ap.add_argument("--no-extend", action="store_true",
                    help="不做收盘重估（账户数据日与策略数据日强制一致；旧行为）")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()
    if a.no_extend:
        global EXTEND_TO_CLOSE
        EXTEND_TO_CLOSE = False
    sync(check=a.check, html=not a.no_html, quiet=a.quiet)


if __name__ == "__main__":
    main()
