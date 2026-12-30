#!/usr/bin/env python3
"""point-track · 多维度特征库（策略探测用）

思路：把每根 30 分钟 bar 上**所有可能用到的判断**预先算成布尔/数值特征，
存成 {feature: [value...]}。之后搜索策略组合时只需做布尔运算 + 模拟交易，
不必每次重算指标 —— 106 只 × 1000 根 × 上百特征的重算代价过高。

所有特征都用**盘中可得的实时口径**（不偷未来数据）：
  · 均线类：用「最近 n-1 个已收盘日 + 当前价」算盘中均线
  · 量能类：当日累计量按已过时点折算全天
  · 日线指标：只用「昨天及以前」已收盘的日线（prev_i 指向的那根）

命名约定（便于搜索时代码拼装）：
  px_gt_ma10        价格 > 盘中日线 MA10
  ma10_gt_ma20      MA10 > MA20
  ma10_slope_up     盘中 MA10 高于昨日 MA10
  m30_hist_pos      30min MACD(12/26/9) 红柱
  mf_hist_pos       30min MACD(6/13/5) 红柱
  ...
"""
from __future__ import annotations

from indicators import (boll, cross_dn, cross_up, highest,
                        lowest, macd, rsi, sma, streak)


def live_ma(ctx: dict, i: int, ma: list, k: int) -> float | None:
    """盘中 k 日均线 =（最近 k-1 个已收盘日 + 当前价）/ k

    自己实现，不 import strategies —— 否则 strategies 反过来 import signals 会循环。
    """
    p = ctx["prev_i"][i]
    if p < k - 1:
        return None
    return (sum(ctx["dc"][p - k + 2: p + 1]) + ctx["mc"][i]) / k


def build(ctx: dict, only: set[str] | None = None) -> dict[str, list]:
    """返回特征字典：{name: list}，长度 = len(m30)

    `only`（2026-11-23 新增）：只构建指定字段，用于**实时轮询**提速。
    本函数会建 ~93 个特征，但实时策略只用到其中 8 个
    （`ENTRY_BRANCHES` 的分支因子 + `m30_cross_dn`）；其余是给回测调参/探测用的。
    实测：全建 48ms/只 × 106 只 ≈ 5s，按需后降到 2ms/只 → 必须显式传 `only`，
    **回测与调参一律不传**（保持全量，行为不变）。
    ⚠️ 传 `only` 时若漏了某个字段，策略里 `F.get(name)` 会静默拿到 None
    并被当成"条件不成立"→ 信号消失且无报错。所以调用方必须从
    `strategies.required_features()` 取集合，不要手写。
    """
    m30, daily = ctx["m30"], ctx["daily"]
    n = len(m30)
    prev_i = ctx["prev_i"]
    mc = ctx["mc"]
    mv = ctx["mv"]

    # ---------- 日线侧（用已收盘日线，索引 p = prev_i[i]）----------
    dc, dh, dl, dv = ctx["dc"], ctx["dh"], ctx["dl"], ctx["dv"]
    d_ma = {k: sma(dc, k) for k in (3, 5, 7, 10, 13, 20, 30, 60)}
    d_rsi6 = ctx["d_rsi6"]
    d_k, d_d, d_j = ctx["d_k"], ctx["d_d"], ctx["d_j"]
    d_atr = ctx["d_atr"]
    d_dif, d_dea, d_hist = ctx["d_dif"], ctx["d_dea"], ctx["d_hist"]
    d_vma5 = ctx["d_vma5"]
    d_bmid, d_bup, d_bdn, d_bw = boll(dc, 20, 2.0)
    d_hi20 = highest(dh, 20)
    d_lo20 = lowest(dl, 20)
    d_hi60 = highest(dh, 60)

    # ---------- 30min 侧 ----------
    m_ma = {k: sma(mc, k) for k in (5, 10, 20, 60)}
    m_dif, m_dea, m_hist = ctx["m_dif"], ctx["m_dea"], ctx["m_hist"]
    mf_dif, mf_dea, mf_hist = ctx["mf_dif"], ctx["mf_dea"], ctx["mf_hist"]
    m_rsi6 = rsi(mc, 6)
    m_rsi14 = ctx["m_rsi14"]
    m_hi20 = highest([b["high"] for b in m30], 20)
    m_lo20 = lowest([b["low"] for b in m30], 20)
    m_bmid, m_bup, m_bdn, m_bw = boll(mc, 20, 2.0)

    # 每根 bar 所属日的首根索引（算当日累计量 / 当日涨幅 / 日内位置）
    day_first: list[int] = []
    day_open: list[float] = []
    for i, b in enumerate(m30):
        if i == 0 or m30[i - 1]["date"] != b["date"]:
            day_first.append(i)
            day_open.append(b["open"])
        else:
            day_first.append(day_first[-1])
            day_open.append(day_open[-1])

    # 日内位置：(收-低)/(高-低)，用当日至今的高低
    intraday_pos: list[float | None] = [None] * n
    hi_today = lo_today = None
    for i, b in enumerate(m30):
        if i == 0 or m30[i - 1]["date"] != b["date"]:
            hi_today, lo_today = b["high"], b["low"]
        else:
            hi_today = max(hi_today, b["high"])
            lo_today = min(lo_today, b["low"])
        rng = hi_today - lo_today
        intraday_pos[i] = (b["close"] - lo_today) / rng if rng > 0 else 0.5

    # 当日累计量 / 折合全天 / 5日均量
    # ⚠️ 单位坑：日线 vol 来自腾讯（单位=手，100股），30min vol 来自新浪（单位=股），
    #    相差正好 100 倍。不统一的话 vol_ratio 恒为 ~100，量能过滤完全失效（实测命中率 100%）。
    MV_TO_LOT = 100.0
    vol_ratio: list[float | None] = [None] * n
    for i in range(n):
        f = day_first[i]
        cum = sum(mv[f:i + 1]) / MV_TO_LOT          # 股 → 手，与日线同口径
        bars = i - f + 1
        p = prev_i[i]
        v5 = d_vma5[p] if 0 <= p < len(d_vma5) else None
        if v5 and v5 > 0:
            vol_ratio[i] = (cum / bars * 8) / v5

    # 连续阳线 / 阴线（30min）
    up_bar = [b["close"] >= b["open"] for b in m30]
    dn_bar = [b["close"] < b["open"] for b in m30]
    up_streak = streak(up_bar)
    dn_streak = streak(dn_bar)
    # 日线连阳
    d_up = [dc[i] >= (dc[i - 1] if i else dc[i]) for i in range(len(dc))]
    d_up_streak = streak(d_up)

    def _lma(i: int, k: int) -> float | None:
        return live_ma(ctx, i, d_ma[k], k)

    F: dict[str, list] = {}

    def put(name: str, fn) -> None:
        if only is not None and name not in only:
            return
        F[name] = [fn(i) for i in range(n)]

    # ================= 1. 日线均线结构 =================
    for k in (5, 10, 13, 20):
        put(f"px_gt_ma{k}", lambda i, k=k: (lambda m: m is not None and mc[i] >= m)(_lma(i, k)))
    for a, b in ((5, 10), (5, 20), (10, 20), (10, 13), (13, 20)):
        put(f"ma{a}_gt_ma{b}", lambda i, a=a, b=b: (lambda x, y: x is not None and y is not None and x >= y)(_lma(i, a), _lma(i, b)))
    for k, th in ((5, 0.0), (10, 0.0), (10, 0.1), (13, 0.0)):
        def _sl(i, k=k, th=th):
            m = _lma(i, k)
            p = prev_i[i]
            h = d_ma[k][p] if 0 <= p < len(d_ma[k]) else None
            if m is None or h is None or h == 0:
                return False
            return (m - h) / h * 100 > th
        put(f"ma{k}_slope_gt{th}", _sl)

    # ================= 2. 日线 MACD / RSI / KDJ =================
    put("d_dif_pos", lambda i: (lambda p: p >= 0 and d_dif[p] is not None and d_dif[p] > 0)(prev_i[i]))
    put("d_dif_gt_dea", lambda i: (lambda p: p >= 0 and d_dif[p] is not None and d_dea[p] is not None and d_dif[p] >= d_dea[p])(prev_i[i]))
    put("d_dif_rising", lambda i: (lambda p: p >= 1 and d_dif[p] is not None and d_dif[p - 1] is not None and d_dif[p] > d_dif[p - 1])(prev_i[i]))
    put("d_hist_rising", lambda i: (lambda p: p >= 1 and d_hist[p] is not None and d_hist[p - 1] is not None and d_hist[p] > d_hist[p - 1])(prev_i[i]))
    put("d_k_gt_d", lambda i: (lambda p: p >= 0 and d_k[p] is not None and d_d[p] is not None and d_k[p] >= d_d[p])(prev_i[i]))
    for lo, hi in ((20, 80), (30, 85), (40, 90)):
        put(f"d_j_{lo}_{hi}", lambda i, lo=lo, hi=hi: (lambda p: p >= 0 and d_j[p] is not None and lo <= d_j[p] <= hi)(prev_i[i]))
    for th in (40, 50, 60, 70):
        put(f"d_rsi6_gt{th}", lambda i, th=th: (lambda p: p >= 0 and d_rsi6[p] is not None and d_rsi6[p] >= th)(prev_i[i]))
    for th in (70, 80, 88):
        put(f"d_rsi6_lt{th}", lambda i, th=th: (lambda p: p >= 0 and d_rsi6[p] is not None and d_rsi6[p] <= th)(prev_i[i]))

    # ================= 3. 30min MACD / RSI =================
    put("m30_hist_pos", lambda i: m_hist[i] is not None and m_hist[i] > 0)
    put("m30_hist_neg", lambda i: m_hist[i] is not None and m_hist[i] < 0)
    put("m30_cross_up", lambda i: cross_up(m_dif, m_dea, i))
    put("m30_cross_dn", lambda i: cross_dn(m_dif, m_dea, i))
    put("m30_dif_pos", lambda i: m_dif[i] is not None and m_dif[i] > 0)
    put("mf_hist_pos", lambda i: mf_hist[i] is not None and mf_hist[i] > 0)
    put("mf_cross_up", lambda i: cross_up(mf_dif, mf_dea, i))
    put("m30_hist_rising", lambda i: i >= 1 and m_hist[i] is not None and m_hist[i - 1] is not None and m_hist[i] > m_hist[i - 1])
    for th in (40, 45, 50, 55, 60):
        put(f"m30_rsi14_gt{th}", lambda i, th=th: m_rsi14[i] is not None and m_rsi14[i] >= th)
    for th in (70, 75, 80):
        put(f"m30_rsi14_lt{th}", lambda i, th=th: m_rsi14[i] is not None and m_rsi14[i] <= th)

    # ================= 4. 30min 均线排列 =================
    for k in (5, 10, 20):
        put(f"m30_px_gt_ma{k}", lambda i, k=k: m_ma[k][i] is not None and mc[i] >= m_ma[k][i])
    put("m30_ma5_gt_ma20", lambda i: m_ma[5][i] is not None and m_ma[20][i] is not None and m_ma[5][i] >= m_ma[20][i])
    put("m30_ma5_gt_ma10", lambda i: m_ma[5][i] is not None and m_ma[10][i] is not None and m_ma[5][i] >= m_ma[10][i])
    put("m30_long_align", lambda i: all(x is not None for x in (m_ma[5][i], m_ma[10][i], m_ma[20][i])) and m_ma[5][i] >= m_ma[10][i] >= m_ma[20][i])
    put("m30_short_align", lambda i: all(x is not None for x in (m_ma[5][i], m_ma[10][i], m_ma[20][i])) and m_ma[5][i] <= m_ma[10][i] <= m_ma[20][i])

    # ================= 5. 布林带 =================
    put("d_px_gt_bmid", lambda i: (lambda p: p >= 0 and d_bmid[p] is not None and mc[i] >= d_bmid[p])(prev_i[i]))
    put("d_px_gt_bup", lambda i: (lambda p: p >= 0 and d_bup[p] is not None and mc[i] >= d_bup[p])(prev_i[i]))
    put("d_bw_squeeze", lambda i: (lambda p: p >= 20 and d_bw[p] is not None and d_bw[p - 20] is not None and d_bw[p] < d_bw[p - 20] * 0.85)(prev_i[i]))
    put("m30_px_gt_bup", lambda i: m_bup[i] is not None and mc[i] >= m_bup[i])
    put("m30_px_gt_bmid", lambda i: m_bmid[i] is not None and mc[i] >= m_bmid[i])
    put("m30_bw_squeeze", lambda i: i >= 20 and m_bw[i] is not None and m_bw[i - 20] is not None and m_bw[i] < m_bw[i - 20] * 0.85)

    # ================= 6. 位置（距高低点） =================
    def _dd_high(i, win_d):
        p = prev_i[i]
        h = d_hi20[p] if win_d == 20 else d_hi60[p]
        if not h or h <= 0:
            return None
        return mc[i] / h - 1
    for lo, hi in ((-0.05, 0.0), (-0.10, -0.03), (-0.15, -0.05), (-0.25, -0.10), (-0.40, -0.15)):
        put(f"dd20_{abs(int(lo*100))}_{abs(int(hi*100))}", lambda i, lo=lo, hi=hi: (lambda d: d is not None and lo <= d <= hi)(_dd_high(i, 20)))
    put("dd20_gt_neg5", lambda i: (lambda d: d is not None and d > -0.05)(_dd_high(i, 20)))
    put("dd20_lt_neg20", lambda i: (lambda d: d is not None and d < -0.20)(_dd_high(i, 20)))

    def _up_from_low(i, win_d=20):
        p = prev_i[i]
        l = d_lo20[p] if win_d == 20 else None
        if not l or l <= 0:
            return None
        return mc[i] / l - 1
    put("up20_gt10", lambda i: (lambda d: d is not None and d >= 0.10)(_up_from_low(i)))
    put("up20_gt25", lambda i: (lambda d: d is not None and d >= 0.25)(_up_from_low(i)))

    # ================= 7. 量能 =================
    for th in (0.7, 1.0, 1.3, 1.8):
        put(f"vol_ratio_gt{th}", lambda i, th=th: vol_ratio[i] is not None and vol_ratio[i] >= th)
    put("vol_ratio_lt09", lambda i: vol_ratio[i] is not None and vol_ratio[i] < 0.9)

    # ================= 8. 日内结构 =================
    for th in (0.6, 0.75):
        put(f"intraday_pos_gt{th}", lambda i, th=th: intraday_pos[i] is not None and intraday_pos[i] >= th)
    put("intraday_pos_lt04", lambda i: intraday_pos[i] is not None and intraday_pos[i] <= 0.4)

    def _gap(i):
        p = prev_i[i]
        if p < 1 or not dc[p]:
            return 0.0
        return day_open[i] / dc[p] - 1
    put("gap_up_gt1", lambda i: _gap(i) > 0.01)
    put("gap_down_lt_neg1", lambda i: _gap(i) < -0.01)
    put("gap_flat", lambda i: abs(_gap(i)) <= 0.01)

    def _day_chg(i):
        p = prev_i[i]
        if p < 1 or not dc[p]:
            return 0.0
        return mc[i] / dc[p] - 1
    put("day_chg_pos", lambda i: _day_chg(i) > 0)
    put("day_chg_gt2", lambda i: _day_chg(i) > 0.02)
    put("day_chg_lt_neg2", lambda i: _day_chg(i) < -0.02)
    put("day_chg_abs_lt2", lambda i: abs(_day_chg(i)) < 0.02)

    # ===== 2026-11-24 新增：拦「高开低走」的三个条件 =====
    # 用户痛点：大幅高开时立刻触发买入，随后低走 → 亏损，甚至买入信号消失。
    # 三个条件都要求「当前仍强于某个日内基准」，防止买在开盘冲高后的回落里。
    #
    #   vs_vwap  ：当前价 >= 当日均价（成交量加权，最能代表"平均持仓成本"）
    #   px_ge_open：当前价 >= 今日开盘价（连开盘那笔都没跌破）
    #   m15_ma5_up：15 分钟 MA5 向上（更短周期确认日内动能没转弱）
    #
    # ⚠️ m15_ma5_up 受数据长度限制：新浪 15min 只给最近 1023 根（≈64 交易日），
    #    早期 bar 没有 15min 数据 → 记为 None → 特征 False（保守不买）。
    #    → 用它的回测只能在「15min 覆盖区间」上做，不能与全期结果直接比。
    # ⚠️ 必须从 ctx 取，不能直接用裸名 —— day_vwap / m15_ma5_up 是
    # strategies.build_ctx 的局部变量，本模块看不到。写成裸名会抛 NameError，
    # 而 build_ctx 用 try/except 包住 features() → **整个 F 静默变空**，
    # 所有依赖 F 的策略/挖掘脚本会全部失效且不报错（2026-11-24 踩过）。
    _vwap = ctx.get("day_vwap") or [None] * n
    _m15up = ctx.get("m15_ma5_up") or [None] * n
    put("vs_vwap", lambda i: (lambda v: v is not None and mc[i] >= v)(_vwap[i]))
    put("px_ge_open", lambda i: mc[i] >= day_open[i])
    put("m15_ma5_up", lambda i: bool(_m15up[i]))

    # ================= 9. 连阳 / 连阴 =================
    for k in (2, 3):
        put(f"up_streak_ge{k}", lambda i, k=k: up_streak[i] >= k)
        put(f"dn_streak_ge{k}", lambda i, k=k: dn_streak[i] >= k)
    put("d_up_streak_ge2", lambda i: (lambda p: p >= 0 and d_up_streak[p] >= 2)(prev_i[i]))

    # ================= 10. 波动率 =================
    def _atr_pct(i):
        p = prev_i[i]
        if p < 0 or d_atr[p] is None or not mc[i]:
            return None
        return d_atr[p] / mc[i] * 100
    for th in (3.0, 4.5):
        put(f"atr_pct_lt{th}", lambda i, th=th: (lambda v: v is not None and v < th)(_atr_pct(i)))
        put(f"atr_pct_gt{th}", lambda i, th=th: (lambda v: v is not None and v >= th)(_atr_pct(i)))

    # ================= 11. 突破 =================
    put("m30_break_hi20", lambda i: m_hi20[i] is not None and mc[i] >= m_hi20[i] * 0.999)
    put("d_break_hi20", lambda i: (lambda p: p >= 0 and d_hi20[p] is not None and mc[i] >= d_hi20[p] * 0.999)(prev_i[i]))
    put("d_break_hi60", lambda i: (lambda p: p >= 0 and d_hi60[p] is not None and mc[i] >= d_hi60[p] * 0.999)(prev_i[i]))

    if only is not None:
        missing = only - set(F)
        if missing:
            raise RuntimeError(f"signals.build 缺字段：{sorted(missing)}")
    return F


def feature_groups() -> dict[str, list[str]]:
    """特征按语义分组（供探测时按组抽，避免组合全是同一族冗余条件）"""
    return {
        "trend_ma": ["px_gt_ma5", "px_gt_ma10", "px_gt_ma13", "px_gt_ma20",
                     "ma5_gt_ma10", "ma5_gt_ma20", "ma10_gt_ma20", "ma10_gt_ma13",
                     "ma13_gt_ma20"],
        "ma_slope": ["ma5_slope_gt0.0", "ma10_slope_gt0.0", "ma10_slope_gt0.1",
                     "ma13_slope_gt0.0"],
        "d_momentum": ["d_dif_pos", "d_dif_gt_dea", "d_dif_rising", "d_hist_rising",
                       "d_k_gt_d", "d_rsi6_gt50", "d_rsi6_gt60", "d_rsi6_lt80"],
        "m30_momentum": ["m30_hist_pos", "m30_cross_up", "m30_dif_pos", "mf_hist_pos",
                         "mf_cross_up", "m30_hist_rising", "m30_rsi14_gt50",
                         "m30_rsi14_gt55", "m30_rsi14_lt75"],
        "m30_ma": ["m30_px_gt_ma5", "m30_px_gt_ma10", "m30_px_gt_ma20",
                   "m30_ma5_gt_ma20", "m30_ma5_gt_ma10", "m30_long_align",
                   "m30_short_align"],
        "boll": ["d_px_gt_bmid", "d_px_gt_bup", "d_bw_squeeze",
                 "m30_px_gt_bup", "m30_px_gt_bmid", "m30_bw_squeeze"],
        "position": ["dd20_5_0", "dd20_10_3", "dd20_15_5", "dd20_25_10", "dd20_40_15",
                     "dd20_gt_neg5", "dd20_lt_neg20", "up20_gt10", "up20_gt25"],
        "volume": ["vol_ratio_gt0.7", "vol_ratio_gt1.0", "vol_ratio_gt1.3",
                   "vol_ratio_gt1.8", "vol_ratio_lt09"],
        "intraday": ["intraday_pos_gt0.6", "intraday_pos_gt0.75", "intraday_pos_lt04",
                     "gap_up_gt1", "gap_down_lt_neg1", "gap_flat",
                     "vs_vwap", "px_ge_open", "m15_ma5_up",
                     "day_chg_pos", "day_chg_gt2", "day_chg_lt_neg2", "day_chg_abs_lt2"],
        "streak": ["up_streak_ge2", "up_streak_ge3", "dn_streak_ge2", "dn_streak_ge3",
                   "d_up_streak_ge2"],
        "volatility": ["atr_pct_lt3.0", "atr_pct_lt4.5", "atr_pct_gt3.0", "atr_pct_gt4.5"],
        "breakout": ["m30_break_hi20", "d_break_hi20", "d_break_hi60"],
    }
