#!/usr/bin/env python3
"""point-track · 回测引擎

对同一批标的、同一时间区间、同一成本口径，比较：
  ① 用户基准策略  ② 本模块自研策略  ③ 买入持有（对照）

三个口径：
  · 绝对收益 = 策略收益 − 0（空仓基准）
  · 超额收益 = 策略收益 − 买入持有收益
  · 最大回撤、胜率、交易次数

成本（与实盘一致、偏保守）：
  佣金 0.025%（单笔最低 5 元）+ 印花税 0.05%（仅卖出）+ 滑点 0.1%/边

用法：
    python backtest.py                 # 默认参数
    python backtest.py --grid          # 参数网格寻优（跑赢基准为目的）
"""
from __future__ import annotations

import json
import sys
from itertools import product
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "core"))

import strategies as S
import limits as LIM                       # noqa: E402
import bt_tranche as BT                    # noqa: E402  分批 + 建仓时机引擎

DATA = HERE / "data"
# 单标的初始资金（2026-12-02 由 5 万上调至 **100 万**，与模拟仓 AC.AMOUNT 对齐）
#
# 为什么必须改：5 万时预算除不尽一手、余钱大量闲置 —— 实测资金利用率仅 83.5%
# （深南电路 272 元只买得起 1 手 = 54.6%），导致**回测系统性低估收益**
# （仓位天然打不满）。模拟仓早已是 100 万/只（利用率 99.1%），
# 两者口径不一致时「回测说的」和「模拟仓跑的」根本不可比。
#
# 收益是百分比（final/CAPITAL），调大本金不改变口径，只让仓位能打满。
CAPITAL = 1000000.0
COMM, MIN_COMM = 0.00025, 5.0
STAMP = 0.0005
SLIP = 0.001


def load_codes() -> list[dict]:
    """回测全集 = 底池 watchlist.json + 回测扩展 backtest_watchlist.json（按 code 去重）。

    2026-12-19 用户要求：回测标的增加一批个股，但**底池/模拟仓/实时轮询不增加**。
    → 扩展清单单独放 `backtest_watchlist.json`，只有回测链路读它
      （backtest.py / fetch_kline.py / fetch_m60.py / build.py 回测页）。
    `pool` 标记用于页面区分「在底池（同时进模拟仓）」与「仅回测」。
    """
    out: list[dict] = []
    seen: set[str] = set()
    for s in json.loads((HERE / "watchlist.json").read_text(encoding="utf-8"))["stocks"]:
        c = str(s["code"])
        if c in seen:
            continue
        seen.add(c)
        out.append({"code": c, "name": s["name"], "kind": s.get("kind", "stock"), "pool": True})
    p = HERE / "backtest_watchlist.json"
    if p.exists():
        for s in (json.loads(p.read_text(encoding="utf-8")).get("stocks") or []):
            c = str(s["code"])
            if c in seen:
                continue
            seen.add(c)
            out.append({"code": c, "name": s["name"], "kind": s.get("kind", "stock"), "pool": False})
    return out


def run_one(ctx: dict, sigfn, start_i: int, P: dict | None = None) -> dict:
    """单标的回测。信号在 30min bar 收盘产生，按该 bar 收盘价 + 滑点成交。"""
    cash = CAPITAL
    shares = 0
    cost = 0.0
    peak = 0.0
    entry_i = 0
    entry_atr = None
    last_exit_i = None
    trades: list[dict] = []
    equity: list[float] = []
    n_hold = 0                 # 持仓 bar 数（算暴露度用：满仓时间占比）
    pending_sell = False       # 卖出信号曾被跌停挡住 → 待下次能卖时立刻卖
    pending_buy = False        # 买入信号曾被涨停挡住 → （可选）下根继续尝试

    def _blocked_buy(i: int) -> bool:
        """涨停封板的 bar 买不进（按 bar 收盘价成交，收盘在板上就是抢不到）"""
        if not LIMIT_CHECK:
            return False
        up = (ctx.get("lim_up") or [None] * len(ctx["m30"]))[i]
        return LIM.at_limit_up(ctx["mc"][i], up)

    def _blocked_sell(i: int) -> bool:
        """跌停封板的 bar 卖不出"""
        if not LIMIT_CHECK:
            return False
        dn = (ctx.get("lim_dn") or [None] * len(ctx["m30"]))[i]
        return LIM.at_limit_dn(ctx["mc"][i], dn)

    for i in range(start_i, len(ctx["m30"])):
        px = ctx["mc"][i]
        if shares:
            hold_days = len({ctx["m30"][k]["date"] for k in range(entry_i, i + 1)})
            sig = sigfn(ctx, i, cost=cost, peak=peak, hold_days=hold_days, P=P,
                        entry_atr=entry_atr, last_exit_i=last_exit_i)
            # 跌停卖不出：记下待卖，一旦某根 bar 打开跌停就立刻成交。
            # ⚠️ 不能简单地"跳过这一根" —— 有些卖出条件是**一次性事件**
            #    （如 60min MACD 由红转绿只在转的那一根成立），跳过就永远不卖了。
            if sig == "sell":
                pending_sell = True
            if pending_sell and not _blocked_sell(i):
                pending_sell = False
                fill = px * (1 - SLIP)
                gross = shares * fill
                fee = max(gross * COMM, MIN_COMM) + gross * STAMP
                buy_cost = shares * cost
                proceeds = gross - fee
                cash += proceeds
                trades.append({"in": ctx["m30"][entry_i]["dt"],
                               "out": ctx["m30"][i]["dt"],
                               "buy": round(cost, 3), "sell": round(fill, 3),
                               "pnl": round((proceeds / buy_cost - 1) * 100, 2)})
                shares, cost, peak, entry_i = 0, 0.0, 0.0, 0
                entry_atr = None
                last_exit_i = i
        else:
            pending_sell = False
            sig = sigfn(ctx, i, P=P, last_exit_i=last_exit_i)
            # ---- 涨停买不进：封板就买不到 ----
            if _blocked_buy(i):
                if sig == "buy":
                    pending_buy = True        # 欠一笔买，看下一根是否打开
                sig = None                    # 这根无论如何买不到
            elif pending_buy:
                # 涨停已打开：要不要把欠的这一笔补上？
                if LIMIT_BUY_RETRY:
                    sig = "buy"               # 隔根追买（现实中常见的做法）
                pending_buy = False           # 不论追不追，这笔挂单到此为止
            if sig == "buy":
                fill = px * (1 + SLIP)
                # 手数必须按**可用现金**算，不能按固定 CAPITAL。
                # 原写法 `lots = CAPITAL // (fill*100)` + `if gross+fee <= cash` 有个隐藏矛盾：
                # 亏损累积后 cash 略低于 CAPITAL，会出现「价格 67 元该买 700 股但差几十块买不起→跳过」，
                # 而「价格涨到 71 元只买 600 股反而买得起」→ 买不买取决于手数取整，与信号无关。
                # 2026-11-20 实测踩到：兆威机电 10-19 14:30 信号成立却没成交，被误判成"策略差异"。
                lots = int(min(CAPITAL, cash) // (fill * 100 * (1 + COMM)))
                if lots >= 1:
                    qty = lots * 100
                    gross = qty * fill
                    fee = max(gross * COMM, MIN_COMM)
                    if gross + fee <= cash:
                        cash -= gross + fee
                        shares, cost, peak, entry_i = qty, fill, fill, i
                        entry_atr = ctx["m_atr"][i]

        peak = max(peak, px) if shares else 0.0
        equity.append(cash + shares * px)
        n_hold += 1 if shares else 0

    # 收尾：用最后一根 bar 平掉（便于与买入持有对比）
    px = ctx["mc"][-1]
    final = cash + shares * px * (1 - SLIP) * (1 - COMM - STAMP) if shares else cash
    r = final / CAPITAL - 1

    # 最大回撤
    mdd = 0.0
    pk = equity[0] if equity else CAPITAL
    for v in equity:
        pk = max(pk, v)
        mdd = min(mdd, v / pk - 1)

    bh = ctx["mc"][-1] / ctx["mc"][start_i] - 1
    wins = [t for t in trades if t["pnl"] > 0]
    exp = n_hold / max(1, len(equity))          # 持仓时间占比（暴露度）
    return {"ret": r, "bh": bh, "excess": r - bh, "mdd": mdd,
            "trades": len(trades), "exp": exp,
            "win": (len(wins) / len(trades)) if trades else 0.0,
            "trade_list": trades}


def summarize(rows: list[dict]) -> dict:
    n = len(rows)
    if not n:
        return {}
    avg = lambda k: sum(r[k] for r in rows if k in r) / max(1, sum(1 for r in rows if k in r))
    out = {"ret": avg("ret"), "bh": avg("bh"), "excess": avg("excess"),
           "mdd": avg("mdd"), "trades": avg("trades"), "win": avg("win"), "n": n}
    if any("exp" in r for r in rows):
        out["exp"] = avg("exp")
    return out


_CTX_CACHE: dict[str, tuple] = {}
_M60_CACHE: dict[str, list] = {}
_M15_CACHE: dict[str, list] = {}
# 是否启用涨跌停成交约束（涨停买不进 / 跌停卖不出）。关掉即可复现旧口径做对比。
LIMIT_CHECK = True
# 涨停买不进后，是否「下一根 bar 继续尝试买入」。
#   False（默认）= 放弃这次入场，与用户描述的"无法买入"完全一致
#   True          = 隔一根追买（现实中常见：涨停打开后追），但价格通常已更高
LIMIT_BUY_RETRY = False


def get_ctx(code: str):
    """预处理缓存（参数网格下避免重复算指标）

    ⚠️ start_i 必须等**所有指标都就绪**，不能只看日线 MA20：
      30 分钟 MACD 需要 26 根 EMA 种子 + 9 根 DEA → HIST 第 35 根才有值；
      再对 DIF 取 20 期均线（USER_DIF_MA_BUY）→ 第 55 根才有值。
      新浪 30min 接口只给最近 1023 根（≈6 个月），数据起点附近的这些 bar
      天然算不出指标 → 若 start_i 设在 0，开头约 5 个交易日的信号会被无声吃掉。
      2026-11-20 实测：风华高科 5-18 大涨 26.67→29.33 站上 MA5、斜率转正，
      本该是买点，但因 MACD 未就绪而错过，直到 5-25（41.28）才买入，成本高 40%。
    实盘不受影响（service.py 取的是数据**末尾**，指标必然就绪）。
    """
    if code not in _CTX_CACHE:
        d = json.loads((DATA / f"{code}.json").read_text(encoding="utf-8"))
        # 注入 60min（与实盘同源的新浪数据），保证回测口径 = 实盘口径。
        # 缺失时 build_ctx 会退化为「由 30min 聚合」，符号差异 0.81%（可接受但次优）。
        if "m60" not in d:
            _m60 = _M60_CACHE.get(code)
            if _m60 is None:
                try:
                    _m60 = json.loads((DATA / "m60.json").read_text(
                        encoding="utf-8")).get(code) or []
                except Exception:               # noqa: BLE001
                    _m60 = []
                _M60_CACHE[code] = _m60
            if _m60:
                d["m60"] = _m60
        # 注入 15min（供「15min MA5 斜率」条件用）。
        # ⚠️ 单独存 data/m15/，因为新浪 15min 只给 1023 根（≈64 交易日），
        #    与 30min 的 6 个月不同源长度，混存会让人误以为区间一致。
        if "m15" not in d:
            _m15 = _M15_CACHE.get(code)
            if _m15 is None:
                try:
                    _m15 = json.loads((DATA / "m15" / f"{code}.json").read_text(
                        encoding="utf-8")).get("m15") or []
                except Exception:               # noqa: BLE001
                    _m15 = []
                _M15_CACHE[code] = _m15
            if _m15:
                d["m15"] = _m15
        ctx = S.build_ctx(d, ctx_code=code)
        warm = next((i for i in range(len(ctx["m30"]))
                     if ctx["prev_i"][i] >= 25
                     and ctx["m_hist"][i] is not None
                     and ctx["m_dif_ma20"][i] is not None), None)
        start_i = warm if warm is not None else len(ctx["m30"]) - 1
        _CTX_CACHE[code] = (ctx, start_i)
    return _CTX_CACHE[code]


def plan_for(strategy: str, P: dict | None = None) -> dict:
    """把 strategies.ENTRY_TIMING 翻译成 bt_tranche 的 plan（回测与实盘共用同一配置）。

    四策略内部键：
      · "user"  → 策略1（5日线用户基准，14:00~14:30 窗口 + 确认2根）
      · "s2"    → 策略2（新策略2：5日线防贴顶 + ATR 止损；止损在 sig_s2 持仓分支内完成）
      · "third" → 策略3（60min，14:00 单一时点 + 一次买满）
      · "fourth" → 策略4（资金流 CMF-Pro，14:00~14:30 窗口 + 确认2根；8%止损/踩踏/双共振在 sig_fourth 内完成）
    """
    if strategy == "third":
        return {"fracs": [1.0], "confirm": 1, "wait": 0,
                "windows": [("14:00", "14:00")]}
    t = S.entry_timing(strategy) or {}
    plan = {"fracs": [1.0], "confirm": int(t.get("confirm_bars", 1)), "wait": 0,
            "windows": t.get("windows") or [("14:00", "14:30")]}
    if strategy == "user" and getattr(S, "USER_HARD_STOP", 0) > 0:
        plan["hard_stop"] = S.USER_HARD_STOP
    return plan


# 回测页第二个区间：11-01 至今（指标仍用全历史预热，只截交易起点）
SINCE_1101 = "2026-11-01"


def window_start_i(ctx: dict, base_start_i: int, start_date: str | None) -> int | None:
    """该区间第一个可交易 bar 下标（None = 用默认预热起点；无 bar 返回 None）。"""
    if not start_date:
        return base_start_i
    for k in range(base_start_i, len(ctx["m30"])):
        if ctx["m30"][k]["dt"][:10] >= start_date:
            return k
    return None


def evaluate(codes: list[dict], P: dict | None = None, verbose: bool = False,
             start_date: str | None = None) -> dict:
    """回测策略1 / 策略2 / 策略3 / 策略4（资金流CMF）四策略（已移除旧超跌策略2、双池重叠与13/123重叠）。"""
    out = {"user": [], "s2": [], "third": [], "fourth": []}
    sig_map = {"user": S.sig_user, "s2": S.sig_s2, "third": S.sig_third, "fourth": S.sig_fourth}
    for s_ in codes:
        if not (DATA / f"{s_['code']}.json").exists():
            continue
        ctx, start_i0 = get_ctx(s_["code"])
        start_i = window_start_i(ctx, start_i0, start_date)
        if start_i is None:
            continue
        res3 = {}
        for k in ("user", "s2", "third", "fourth"):
            r = BT.run_tranche(ctx, sig_map[k], start_i, plan_for(k, P))
            r["code"], r["name"] = s_["code"], s_["name"]
            r["pool"] = bool(s_.get("pool", True))
            res3[k] = r
            out[k].append(r)
        if verbose:
            print(f"  {s_['name']:6s} 策略1 {res3['user']['ret']*100:+7.2f}%  "
                  f"策略2 {res3['s2']['ret']*100:+7.2f}%  策略3 {res3['third']['ret']*100:+7.2f}%  "
                  f"策略4 {res3['fourth']['ret']*100:+7.2f}%  持有 {res3['user']['bh']*100:+7.2f}%")
    return out

def range_stats(codes: list[dict], start_date: str | None = None) -> dict:
    """回测区间（起点=实战起点，终点=末根 bar）；众数 + 例外。"""
    from collections import Counter
    spans = []
    for s in codes:
        ctx, si0 = get_ctx(s["code"])
        si = window_start_i(ctx, si0, start_date)
        if si is None:
            continue
        spans.append({
            "code": s["code"], "name": s["name"],
            "data_start": ctx["m30"][0]["dt"][:10],
            "start": ctx["m30"][si]["dt"],
            "end": ctx["m30"][-1]["dt"],
        })
    starts = Counter(x["start"][:10] for x in spans)
    ends = Counter(x["end"][:10] for x in spans)
    mode_start = starts.most_common(1)[0][0] if starts else ""
    mode_end = ends.most_common(1)[0][0] if ends else ""
    return {
        "start": mode_start,
        "end": mode_end,
        "n_same_start": starts.get(mode_start, 0),
        "n_total": len(spans),
        "data_start": min((x["data_start"] for x in spans), default=""),
        "data_end": max((x["end"][:10] for x in spans), default=""),
        "first_bar": min((x["start"] for x in spans), default=""),
        "exceptions": [
            {"code": x["code"], "name": x["name"],
             "start": x["start"][:10], "data_start": x["data_start"]}
            for x in spans if x["start"][:10] != mode_start
        ],
    }


def _pct_ranks(vals: dict[str, float]) -> dict[str, float]:
    """全样本百分位排名（0=最差，1=最好；并列取平均名次）。"""
    items = sorted(vals.items(), key=lambda kv: (kv[1], kv[0]))
    n = len(items)
    out: dict[str, float] = {}
    i = 0
    while i < n:
        j = i + 1
        while j < n and abs(items[j][1] - items[i][1]) <= 1e-12:
            j += 1
        avg = ((i + j - 1) / 2.0) / (n - 1) if n > 1 else 1.0
        for k in range(i, j):
            out[items[k][0]] = avg
        i = j
    return out


def recommend_stocks(res_full: dict, res_1101: dict, strat: str,
                     top_n: int = 30) -> tuple[list[dict], dict[str, float]]:
    """2026-12-20 用户要求：综合两区间 + 绝对/超额，给「策略1」和「重叠」各选最值得做的 Top30。

    综合分（0~100，越高越好）= 四项百分位排名的等权平均：
      ① 全区间（06-23~12-18）绝对收益  ② 全区间超额收益
      ③ 11-01 至今绝对收益            ④ 11-01 至今超额收益
    每项在原 114 只中做百分位（并列取平均）；同分依次比全区间超额、全区间绝对收益、代码。
    """
    f = {r["code"]: r for r in res_full[strat]}
    t = {r["code"]: r for r in res_1101[strat]}
    codes = [c for c in f if c in t]
    r_fr = _pct_ranks({c: f[c]["ret"] for c in codes})
    r_fe = _pct_ranks({c: f[c]["excess"] for c in codes})
    r_tr = _pct_ranks({c: t[c]["ret"] for c in codes})
    r_te = _pct_ranks({c: t[c]["excess"] for c in codes})
    scores = {c: 100.0 * (r_fr[c] + r_fe[c] + r_tr[c] + r_te[c]) / 4.0 for c in codes}
    order = sorted(codes, key=lambda c: (-scores[c], -f[c]["excess"],
                                         -f[c]["ret"], c))
    top = []
    for i, c in enumerate(order[:top_n], 1):
        top.append({
            "rank": i, "code": c, "name": f[c]["name"],
            "score": round(scores[c], 2),
            "full_ret": round(f[c]["ret"], 6),
            "full_ex": round(f[c]["excess"], 6),
            "since_ret": round(t[c]["ret"], 6),
            "since_ex": round(t[c]["excess"], 6),
            "pool": bool(f[c].get("pool", True)),
        })
    return top, {c: round(scores[c], 2) for c in codes}


def main() -> None:
    codes = load_codes()
    _np = sum(1 for s_ in codes if s_.get("pool", True))
    print(f"回测全集 {len(codes)} 只（底池 {_np} 只 + 扩展 {len(codes) - _np} 只）—— 策略1 / 策略2 / 策略3 / 策略4")
    res = evaluate(codes, None, verbose=True)
    sums = {k: summarize(res[k]) for k in ("user", "s2", "third", "fourth")}
    bh = sums["user"]["bh"]

    print("\n" + "=" * 78)
    print(f"{'策略':22s}{'收益':>10s}{'超额(vs持有)':>14s}{'回撤':>9s}{'笔数':>8s}{'胜率':>9s}")
    for nm, s in (("策略1 · 5日线基准", sums["user"]),
                  ("策略2 · 5日线防贴顶(新)", sums["s2"]),
                  ("策略3 · 60min", sums["third"]),
                  ("策略4 · 资金流CMF", sums["fourth"])):
        print(f"{nm:22s}{s['ret']*100:>9.2f}%{s['excess']*100:>13.2f}%{s['mdd']*100:>8.2f}%{s['trades']:>8.1f}{s['win']*100:>8.1f}%")
    print(f"{'买入持有':22s}{bh*100:>9.2f}%{0.0:>13.2f}%")
    print("=" * 78)

    _range = range_stats(codes)
    print(f"实际回测区间：{_range['start']} ~ {_range['end']}（{_range['n_same_start']}/{_range['n_total']} 只同起点）")

    res1101 = evaluate(codes, None, start_date=SINCE_1101)
    sums1101 = {k: summarize(res1101[k]) for k in ("user", "s2", "third", "fourth")}
    _range1101 = range_stats(codes, SINCE_1101)
    print(f"\n[11-01 至今] 区间 {_range1101['start']} ~ {_range1101['end']}（{_range1101['n_same_start']}/{_range1101['n_total']} 只同起点）")
    for nm, k in (("策略1", "user"), ("策略2", "s2"), ("策略3", "third"), ("策略4", "fourth")):
        x = sums1101[k]
        print(f"  {nm}: 收益 {x['ret']*100:+.2f}%  超额 {x['excess']*100:+.2f}%  回撤 {x['mdd']*100:.2f}%  笔数 {x['trades']:.1f}  胜率 {x['win']*100:.1f}%")

    _rec_meta = {
        "top_n": 30, "n": len(codes),
        "method": "四项等权百分位排名：全区间绝对收益 / 全区间超额收益 / "
                  "11-01至今绝对收益 / 11-01至今超额收益（各占 25%，0~100 越高越好）；"
                  "按综合分降序取前 30",
    }
    _rec_s1, _rec_scores_s1 = recommend_stocks(res, res1101, "user", 30)
    _rec_s2, _rec_scores_s2 = recommend_stocks(res, res1101, "s2", 30)

    out = {
        "meta": {"built": __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M"),
                 "capital": CAPITAL, "cost": {"comm": COMM, "stamp": STAMP, "slip": SLIP},
                 "n_pool": _np, "n_extra": len(codes) - _np,
                 "n_total": len(codes), "range": _range,
                 "strategies": ["user", "s2", "third", "fourth"]},
        "user": {"summary": sums["user"], "rows": res["user"]},
        "s2": {"summary": sums["s2"], "rows": res["s2"]},
        "third": {"summary": sums["third"], "rows": res["third"]},
        "fourth": {"summary": sums["fourth"], "rows": res["fourth"]},
        "params": S.DEFAULT,
        "recommend": {
            "meta": _rec_meta,
            "s1": _rec_s1,
            "s2": _rec_s2,
            "scores": {"s1": _rec_scores_s1, "s2": _rec_scores_s2},
        },
        "since1101": {
            "meta": {"label": "11-01 至今", "cut": SINCE_1101,
                     "built": __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M"),
                     "capital": CAPITAL,
                     "cost": {"comm": COMM, "stamp": STAMP, "slip": SLIP},
                     "n_pool": sum(1 for s_ in codes if s_.get("pool", True)),
                     "n_extra": sum(1 for s_ in codes if not s_.get("pool", True)),
                     "n_total": len(codes), "range": _range1101},
            "user": {"summary": sums1101["user"], "rows": res1101["user"]},
            "s2": {"summary": sums1101["s2"], "rows": res1101["s2"]},
            "third": {"summary": sums1101["third"], "rows": res1101["third"]},
            "fourth": {"summary": sums1101["fourth"], "rows": res1101["fourth"]},
        },
    }
    (HERE / "data" / "backtest.json").write_text(
        json.dumps(out, ensure_ascii=False), encoding="utf-8")
    print("\n已写入 data/backtest.json（user / s2 / third / fourth）")


if __name__ == "__main__":
    main()
