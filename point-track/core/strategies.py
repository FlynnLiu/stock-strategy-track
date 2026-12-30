#!/usr/bin/env python3
"""point-track · 双策略信号

两套策略都在**同一时点**（30 分钟 K 线收盘）做判断，口径可比：

  · 用户策略（基准）：5 日线 + 30 分钟 MACD
  · 本模块策略（自研）：趋势 + 量价 + 位置 + 动量 + 过热过滤，带止损/移动止盈

⚠️ 5 日线在盘中的口径：
  当日收盘还未产生，因此「盘中 5 日线」= 最近 4 个已收盘日收盘价的均值 + 当前价，
  再除以 5。这是实盘能算出来的值（不是用未来数据）。
  斜率 = 盘中 5 日线 − 昨日的 5 日线。
"""
from __future__ import annotations

from indicators import atr, boll, cross_dn, cross_up, macd, rsi, sma, sma_skip, kdj
import limits as LIM


def _slope_series(vals: list) -> list[float | None]:
    """相邻差：out[i] = vals[i] − vals[i-1]（任一为 None 则 None）。

    用于「30min MA5 斜率」。与日线 ma5_live 的斜率是同一个定义
    （当前均线 − 上一根均线），只是这里的"上一根"是前一根 30min bar。
    """
    out: list[float | None] = [None] * len(vals)
    for i in range(1, len(vals)):
        a, b = vals[i - 1], vals[i]
        if a is None or b is None:
            continue
        out[i] = b - a
    return out


def build_ctx(d: dict, only: set[str] | None = None,
              ctx_code: str | None = None) -> dict:
    """把一只标的的原始 K 线预处理成策略可直接消费的上下文（只算一次）

    `only`：透传给 `signals.build`，实时轮询时传 `required_features()` 提速；
    回测/调参不传（全量特征）。
    `ctx_code`：标的代码，用于判定涨跌幅限制（主板 10% / 双创 20% / 北交所 30%）。
    `d["code"]` 优先；两者都没有时按主板 10% 处理（保守，只会少拦不会多拦）。
    """
    daily = d["daily"]
    m30 = d["m30"]

    dc = [x["close"] for x in daily]
    dh = [x["high"] for x in daily]
    dl = [x["low"] for x in daily]
    dv = [x["vol"] for x in daily]

    d_ma5, d_ma10, d_ma20 = sma(dc, 5), sma(dc, 10), sma(dc, 20)
    # 8 日线（2026-11-26 用户提出作为卖出条件⑥「当前价 <= 8日线」）
    d_ma8 = sma(dc, 8)
    d_rsi6 = rsi(dc, 6)
    d_k, d_d, d_j = kdj(dh, dl, dc, 9, 3, 3)
    d_vma5 = sma(dv, 5)
    d_dif, d_dea, d_hist = macd(dc)
    d_atr = atr(dh, dl, dc, 14)

    mc = [x["close"] for x in m30]
    mv = [x["vol"] for x in m30]
    m_dif, m_dea, m_hist = macd(mc)
    # 30 分钟「快参数」MACD（6,13,5）：与基准的 12/26/9 同维度但更灵敏
    mf_dif, mf_dea, mf_hist = macd(mc, 6, 13, 5)
    # 30 分钟 RSI(14)：基准不做动量强弱量化
    m_rsi14 = rsi(mc, 14)
    m_atr = atr([x["high"] for x in m30], [x["low"] for x in m30], mc, 14)
    # 30 分钟均线（用于「用户策略 + MA5/MA20」的对比实验）
    m_ma5, m_ma20 = sma(mc, 5), sma(mc, 20)

    # ---------- 60 分钟序列（由 30 分钟聚合，不额外请求网络） ----------
    # A 股 30min bar 的 dt 是结束时刻：10:00/10:30 | 11:00/11:30 | 13:30/14:00 | 14:30/15:00
    # 每两根合成一根 60min，结束时刻取第二根（10:30 / 11:30 / 14:00 / 15:00），
    # 与新浪 scale=60 的标注一致（已核对）。
    # 只合成**已在 30min 序列里完整出现**的 pair，所以盘中最后一根不完整时自然会被排除。
    # 优先用**新浪真实 60min**（d["m60"]，与行情软件同源）；
    # 没有时才由 30min 聚合 —— 两者「红柱符号」差异 0.81%，回测差 0.62pt，
    # 所以实盘必须用真实数据，聚合只作兜底。
    m60: list[dict] = list(d.get("m60") or [])
    m60_to_m30: list[int] = []
    if not m60:
        k = 0
        while k + 1 < len(m30):
            a, b = m30[k], m30[k + 1]
            if a["date"] == b["date"]:
                m60.append({
                    "dt": b["dt"], "date": b["date"],
                    "open": a["open"], "close": b["close"],
                    "high": max(a["high"], b["high"]),
                    "low": min(a["low"], b["low"]),
                    "vol": (a["vol"] + b["vol"]),
                })
                m60_to_m30.append(k + 1)
                k += 2
            else:
                k += 1
    if not m60_to_m30:
        # 有真实 m60：按 dt 把每根 30min 映射到「已完成的最后一根 60min」
        m60_to_m30 = [0] * len(m30)
        j = -1
        for i, bar in enumerate(m30):
            while j + 1 < len(m60) and m60[j + 1]["dt"] <= bar["dt"]:
                j += 1
            m60_to_m30[i] = j
    _m60_hist = macd([x["close"] for x in m60])[2] if m60 else []
    m60_hist_pos = [None] * len(m30)
    # 同时保留**原始数值**：卖出侧要判断「60min 绿柱」（h < 0），bool 不够用
    m60_hist = [None] * len(m30)
    for i, j in enumerate(m60_to_m30):
        h = _m60_hist[j] if 0 <= j < len(_m60_hist) else None
        m60_hist_pos[i] = None if h is None else h > 0
        m60_hist[i] = h

    # ---------- 60min 的「价 MA5 / MA20」与死叉（2026-12-15 新增） ----------
    # 供卖出条件「换尺度」实验：把 30min 的 green / m5dn 换成 60min 口径。
    # 口径与 30min 完全一致：MA 用 sma(close,5/20)，死叉用 cross_dn(ma5,ma20) /
    # cross_dn(dif,dea)；映射按「30min bar 收盘时已走完的最后一根 60min」，
    # 无未来函数。⚠️ 与 m60_hist 同样，独立用 m30 循环映射（不依赖 m60_to_m30，
    # 它在上方「无真实 m60、由 30min 聚合」的分支里存的是 pair 下标而非逐 bar 映射）。
    m60_ma5_at: list[float | None] = [None] * len(m30)
    m60_ma20_at: list[float | None] = [None] * len(m30)
    m60_bmid_at: list[float | None] = [None] * len(m30)
    m60_cross_ma_dn: list[bool] = [False] * len(m30)
    m60_cross_dn: list[bool] = [False] * len(m30)
    if m60:
        _m60c = [x["close"] for x in m60]
        _m60_ma5, _m60_ma20 = sma(_m60c, 5), sma(_m60c, 20)
        _m60_bmid, _m60_bup, _m60_bdn, _ = boll(_m60c, 20, 2.0)
        _m60_dif, _m60_dea, _ = macd(_m60c)
        j = -1
        for i, bar in enumerate(m30):
            while j + 1 < len(m60) and m60[j + 1]["dt"] <= bar["dt"]:
                j += 1
            if j < 0:
                continue
            m60_ma5_at[i] = _m60_ma5[j]
            m60_ma20_at[i] = _m60_ma20[j]
            m60_bmid_at[i] = _m60_bmid[j]
            m60_cross_ma_dn[i] = cross_dn(_m60_ma5, _m60_ma20, j)
            m60_cross_dn[i] = cross_dn(_m60_dif, _m60_dea, j)
    # ================= 当日均价（VWAP）=================
    # 用途：拦「高开低走」—— 价格跌破当日均价，说明开盘那波买盘已被卖压吃掉。
    # 口径：从当日第一根 bar 累加到当前 bar，用**典型价** (H+L+C)/3 加权成交量，
    #       比用 close 更接近真实成交均价（bar 内成交分布未知，典型价是无偏近似）。
    # 只累加**同一 date** 的 bar，跨日重新计数。
    day_vwap: list[float | None] = [None] * len(m30)
    _cum_pv = 0.0
    _cum_v = 0.0
    for i, b in enumerate(m30):
        if i == 0 or m30[i - 1]["date"] != b["date"]:
            _cum_pv = 0.0
            _cum_v = 0.0
        _v = b.get("vol") or 0.0
        _tp = (b["high"] + b["low"] + b["close"]) / 3.0
        _cum_pv += _tp * _v
        _cum_v += _v
        day_vwap[i] = (_cum_pv / _cum_v) if _cum_v > 0 else None

    # ================= 15 分钟 MA5 斜率 =================
    # ⚠️ 15min 数据只有最近 1023 根（≈64 个交易日，起点比 30min 晚约 3 个月），
    #    没覆盖到的早期 bar 一律记为 None → 特征为 False（保守，不买）。
    # 映射规则：30min bar 的 dt=T 收盘时，同一时刻收盘的 15min bar 也是 dt=T 那根，
    #    所以取 dt_15 <= T 的最后一根，**无未来函数**。
    m15 = d.get("m15") or []
    m15_ma5_up: list[bool | None] = [None] * len(m30)
    m15_above_ma5: list[bool | None] = [None] * len(m30)
    # 15min MACD 柱（2026-11-26 用户提出的卖出条件③「15分钟MACD绿柱」）
    # 与 30min 同口径：对 15min 收盘算 MACD，再映射到「30min bar 收盘时已走完的最后一根 15min」。
    m15_hist: list[float | None] = [None] * len(m30)
    # 15min 的「价 MA5 / MA20」与死叉（2026-12-15 新增，供卖出条件换尺度实验）
    m15_ma5_at: list[float | None] = [None] * len(m30)
    m15_ma20_at: list[float | None] = [None] * len(m30)
    m15_cross_ma_dn: list[bool] = [False] * len(m30)
    m15_cross_dn: list[bool] = [False] * len(m30)
    if m15:
        _c15 = [x["close"] for x in m15]
        _ma5 = sma_skip(_c15, 5)
        _ma20_15 = sma(_c15, 20)
        _d15, _e15, _h15 = macd(_c15)
        j = -1
        for i, bar in enumerate(m30):
            while j + 1 < len(m15) and m15[j + 1]["dt"] <= bar["dt"]:
                j += 1
            if j < 1 or _ma5[j] is None or _ma5[j - 1] is None:
                m15_ma5_up[i] = None
                m15_above_ma5[i] = None
            else:
                m15_ma5_up[i] = _ma5[j] > _ma5[j - 1]
                m15_above_ma5[i] = _c15[j] >= _ma5[j]
            if 0 <= j < len(_h15):
                m15_hist[i] = _h15[j]
            if j >= 0:
                m15_ma5_at[i] = _ma5[j]
                m15_ma20_at[i] = _ma20_15[j]
                m15_cross_ma_dn[i] = cross_dn(_ma5, _ma20_15, j)
                m15_cross_dn[i] = cross_dn(_d15, _e15, j)

    # 30 分钟 **MACD 自身**的均线（MA5 / MA20）——价均线与它无关，别混用
    #   dif_*  : 对 DIF 取均线（主口径，「MACD 的 MA5」通常指这个）
    #   hist_* : 对 MACD 柱（HIST）取均线（稳健性检验用）
    m_dif_ma5, m_dif_ma20 = sma_skip(m_dif, 5), sma_skip(m_dif, 20)
    m_hist_ma5, m_hist_ma20 = sma_skip(m_hist, 5), sma_skip(m_hist, 20)

    # 每根 30min bar → 所属交易日之前最后一个日线索引
    dates = [x["date"] for x in daily]
    date2i = {dt: i for i, dt in enumerate(dates)}

    def daily_idx_before(day: str) -> int:
        """返回 < day 的最后一个日线索引（不含当日），无则 -1"""
        for i in range(len(dates) - 1, -1, -1):
            if dates[i] < day:
                return i
        return -1

    cache: dict[str, int] = {}
    prev_i = []
    for bar in m30:
        day = bar["date"]
        if day not in cache:
            cache[day] = daily_idx_before(day)
        prev_i.append(cache[day])

    # ---------- 涨跌停价（判"能不能成交"，不参与信号计算） ----------
    # 用「该 bar 所属日期的**前一日**收盘」为基准，prev_i 正好就是那个日线下标。
    code_ = str(d.get("code") or ctx_code or "")
    lim_up: list[float | None] = []
    lim_dn: list[float | None] = []
    for i, bar in enumerate(m30):
        p = prev_i[i]
        base = dc[p] if 0 <= p < len(dc) else None
        u, dn_ = LIM.limit_prices(base, code_)
        lim_up.append(u)
        lim_dn.append(dn_)

    ctx = {
        "m30": m30, "daily": daily, "dates": dates, "date2i": date2i,
        "lim_up": lim_up, "lim_dn": lim_dn,
        "dc": dc, "dh": dh, "dl": dl, "dv": dv,
        "d_ma5": d_ma5, "d_ma8": d_ma8, "d_ma10": d_ma10, "d_ma20": d_ma20,
        "d_rsi6": d_rsi6, "d_k": d_k, "d_d": d_d, "d_j": d_j,
        "d_vma5": d_vma5, "d_dif": d_dif, "d_dea": d_dea, "d_hist": d_hist,
        "d_atr": d_atr,
        "mc": mc, "mv": mv, "m_dif": m_dif, "m_dea": m_dea, "m_hist": m_hist,
        "m_atr": m_atr,
        "mf_dif": mf_dif, "mf_dea": mf_dea, "mf_hist": mf_hist,
        "m_rsi14": m_rsi14,
        "m_ma5": m_ma5, "m_ma20": m_ma20,
        "m60_hist_pos": m60_hist_pos, "m60_hist": m60_hist, "m60": m60,
        "m60_ma5_at": m60_ma5_at, "m60_ma20_at": m60_ma20_at,
        "m60_bmid_at": m60_bmid_at,
        "m60_cross_ma_dn": m60_cross_ma_dn, "m60_cross_dn": m60_cross_dn,
        "day_vwap": day_vwap, "m15_ma5_up": m15_ma5_up,
        "m15_above_ma5": m15_above_ma5, "m15_hist": m15_hist,
        "m15_ma5_at": m15_ma5_at, "m15_ma20_at": m15_ma20_at,
        "m15_cross_ma_dn": m15_cross_ma_dn, "m15_cross_dn": m15_cross_dn,
        # 30min 价均线 MA5 的斜率（条件⑤「30分钟MA5斜率<=0」）。
        # 与日线 ma5_live 的斜率同口径：用**当前 bar 的 MA5 − 上一根 bar 的 MA5**，
        # 注意是「30min 级」的一根，不是一天。
        "m_ma5_slope": _slope_series(m_ma5),
        "m_dif_ma5": m_dif_ma5, "m_dif_ma20": m_dif_ma20,
        "m_hist_ma5": m_hist_ma5, "m_hist_ma20": m_hist_ma20,
        "prev_i": prev_i,
    }
    # 附带特征矩阵（策略探测选出来的最优信号依赖它）
    # 延迟导入：signals 只依赖 indicators，不会与本模块循环
    try:
        import signals as _sg
        ctx["F"] = _sg.build(ctx, only=only)
    except Exception as _e:                     # noqa: BLE001
        # ⚠️ 绝不能静默吞掉：F 变空后所有依赖特征的策略/挖掘脚本会「全部失效但不报错」，
        # 表现为回测 0 笔、条件永不成立 —— 极难排查（2026-11-24 踩过：
        # signals.py 里把 build_ctx 的局部变量 day_vwap 写成裸名 → NameError → F={}）。
        # 现在同时：① 记到 ctx 供页面显示 ② 打到 stderr 让脚本跑的时候立刻看得见。
        ctx["F"] = {}
        ctx["_F_error"] = f"{type(_e).__name__}: {_e}"
        import sys as _sys
        print(f"[features 构建失败] {ctx_code or '?'}: {ctx['_F_error']}",
              file=_sys.stderr)

    # 「K 线 vs 5 日线」的三种口径（2026-11-20 买入侧实验用，只预处理一次）
    #   above5[i]      K 线在 5 日线上方（当前策略用的就是它）
    #   cross5[i]      本根 bar 才刚上穿（上一根还在下方）—— Q2 口径
    #   below_recent   最近 N 个交易日内曾出现「K 线 <= 5 日线」—— Q3 口径
    # N 取交易日而不是 bar 数，因为一天有 8 根 30min bar，用 bar 数会随行情长短漂移。
    n_bar = len(m30)
    above5: list[bool] = []
    for i in range(n_bar):
        lm, _pm, _sl = ma5_live(ctx, i)
        above5.append(bool(lm is not None and mc[i] >= lm))
    cross5 = [False] * n_bar
    for i in range(1, n_bar):
        cross5[i] = above5[i] and not above5[i - 1]
    # 每根 bar 的「交易日序号」，用于按交易日窗口回看
    days: list[int] = []
    dmap: dict[str, int] = {}
    for bar in m30:
        if bar["date"] not in dmap:
            dmap[bar["date"]] = len(dmap)
        days.append(dmap[bar["date"]])

    def below_within(n_days: int) -> list[bool]:
        """最近 n_days 个交易日内（含当日）是否曾出现 K 线 <= 5 日线"""
        out = [False] * n_bar
        for i in range(n_bar):
            cur_day = days[i]
            lo_day = cur_day - n_days + 1
            j = i
            hit = False
            while j >= 0 and days[j] >= lo_day:
                if not above5[j]:
                    hit = True
                    break
                j -= 1
            out[i] = hit
        return out

    def cross_within(n_bars: int) -> list[bool]:
        """最近 n_bars 根 bar 内曾上穿 5 日线，**且当前仍在线上方**

        n_bars=1 就是「本根刚上穿」。放宽到 2/3/4 根用于检验：
        若只在 n_bars=1 时有效、放宽就崩，说明是刀尖上的巧合，不能实盘用。
        """
        out = [False] * n_bar
        for i in range(n_bar):
            if not above5[i]:
                continue
            lo = max(0, i - n_bars + 1)
            out[i] = any(cross5[j] for j in range(lo, i + 1))
        return out

    ctx["above5"] = above5
    ctx["cross5"] = cross5
    def below_within_prev(n_days: int) -> list[bool]:
        """最近 n_days 个交易日内曾出现 K 线 <= 5 日线，**不含当日**

        与 below_within 的区别只在"含不含今天"。
        用户 2026-11-26 的表述「过去3个交易日有股价低于5日均价」两种理解都成立：
          · 含今日 = below_recent3（当天先跌破再收回也算，正是"刚突破"形态）
          · 不含今日 = below_prev3（必须是"先前跌破、之后才站上"）
        两者差异可能很大（当天在均线附近来回震荡时），所以都测。
        """
        out = [False] * n_bar
        for i in range(n_bar):
            cur_day = days[i]
            # 先退到**当前交易日第一根 bar 之前**（即上一交易日的最后一根），
            # 否则 days[j] == cur_day，下面的窗口判断立刻失败 → 恒为 False。
            j = i
            while j >= 0 and days[j] == cur_day:
                j -= 1
            lo_day = cur_day - n_days
            hit = False
            while j >= 0 and days[j] >= lo_day:
                if not above5[j]:
                    hit = True
                    break
                j -= 1
            out[i] = hit
        return out

    ctx["below_recent5"] = below_within(5)
    ctx["below_recent3"] = below_within(3)
    ctx["below_recent10"] = below_within(10)
    ctx["below_recent2"] = below_within(2)
    ctx["below_recent4"] = below_within(4)
    ctx["below_prev3"] = below_within_prev(3)
    ctx["below_prev5"] = below_within_prev(5)
    ctx["cross_recent2"] = cross_within(2)
    ctx["cross_recent3"] = cross_within(3)
    ctx["cross_recent4"] = cross_within(4)
    return ctx


def ma5_live(ctx: dict, i: int) -> tuple[float | None, float | None, float | None]:
    """盘中 5 日线 → (live_ma5, 昨日ma5, 斜率)

    昨日 ma5 直接取已收盘日线值；live 用「最近 4 个收盘 + 当前价」。
    """
    p = ctx["prev_i"][i]
    if p < 4:
        return None, None, None
    live = (ctx["dc"][p - 3] + ctx["dc"][p - 2] + ctx["dc"][p - 1] + ctx["dc"][p]
            + ctx["mc"][i]) / 5.0
    prev = ctx["d_ma5"][p]
    if prev is None:
        return live, None, None
    return live, prev, live - prev


def daily_ma_live(ctx: dict, i: int, ma: list, n: int) -> float | None:
    """盘中 N 日均线（用最近 n-1 个收盘 + 当前价）"""
    p = ctx["prev_i"][i]
    if p < n - 1:
        return None
    s = sum(ctx["dc"][p - n + 2: p + 1]) + ctx["mc"][i]
    return s / n


# ===========================================================================
# 策略 1：用户基准（5 日线 + 30 分钟 MACD）
# ===========================================================================
# 用户策略的增强开关：是否额外要求「30 分钟 MA5 vs MA20」
#   False = 原始基准（本次回测的对照组）
#   True  = 买入另需 MA5 上穿或站上 MA20；卖出另需 MA5 下穿或跌破 MA20
#
# ⚠️ 两个容易混淆的「MA5/MA20」，别搞错：
#   ① `m_ma5 / m_ma20`   = 30 分钟 **收盘价**的 5/20 期均线 → 由 USER_USE_M30_MA 控制【现役】
#   ② `m_dif_ma5 / _ma20` = 对 **DIF 序列**再取 5/20 期均线 → 由 USER_DIF_MA_BUY 控制【已关闭】
#   用户口语的「30 分钟 MACD 的 MA5>=MA20」经确认指的是 ①（价格均线），不是 ②。
#   另注意 ③「红柱/金叉」在数学上等于「DIF>=DEA」（HIST=2*(DIF-DEA)），别把它也算成一条均线条件。
USER_USE_M30_MA = True        # 买入要求 30 分钟 **K 线价格**的 MA5 >= MA20（2026-11-23 启用）
# 买入另需 **60 分钟 MACD 红柱**（2026-11-23 启用）
# 作用：挑掉「30 分钟刚翻红、但 60 分钟还在绿」的假入场。
# 实测选择性：剔掉 16.3% 的「当日反转」坏入场，只误伤 6.2% 的稳定入场（2.6 倍）。
# 买入侧 +60min：收益 6.60%→7.41%、笔数 13.5→12.2、胜率 33.6%→35.5%、回撤 −22.83%→−21.92%
USER_USE_M60_HIST = True

# 基准策略的「5 日均线斜率」条件开关（2026-11-20 实测结论）
#   买入侧：斜率条件**有用** —— 去掉后收益 −1.54% → −3.99%（三段全部更差）
#   卖出侧：斜率条件**有害** —— 去掉后收益 −1.54% → +1.21%、回撤 −22.16% → −19.44%、
#           胜率 20.7% → 24.8%（三段里 2 段改善）
#   原因：卖出要求「斜率<0」会延迟离场（均线还没拐头就不卖），在急跌里吃亏。
# 2026-11-24 用户决定去掉买入侧的「5 日线斜率 ≥ 0」条件。
#
# 依据：建仓时机改成 14:00/14:30 + 确认2根 + 价≥VWAP 之后重跑消融，
#   Δ超额 +3.64pt、t=+2.32、三段 3/3 同向、改善 25 / 变差 15
#   逐标的中位 +1.76pt（不是尾部驱动）；bootstrap 95%CI [+0.61, +6.70] 不含 0
#   剔除最大 3 赢家 +1.78pt、剔除 5 赢家 +1.08pt、**剔除 8-04 整天仍 +2.2%**
#   → 通过全部已知检验。收益 8.75% → 12.40%，代价是回撤 −14.73% → −16.01%。
#
# 为什么新时机下它从"有用"变成"有害"：尾盘 + 确认 2 根本身已经过滤掉了
# 「刚站上就回落」的假突破（那是斜率条件原本负责的事）。两个过滤器功能重叠，
# 同时开着等于重复收紧，反而把「趋势刚转、斜率还平但当天确实走强」的票挡在门外。
USER_SLOPE_BUY = False     # 买入不再要求 5 日线斜率 >= 0（2026-11-24）
USER_SLOPE_SELL = False    # 卖出不再要求斜率 < 0（优化项）

# 卖出后冷却期（bar 数）。2026-11-25 采纳。
#
# 解决的是「止损后立刻买回」这个亏损模式：300 组「卖→再买」配对里，
# 2 日内买回的 28 组两段合计平均 −0.65%、其中前段亏损的 19 组平均 −2.84%
# （百普赛斯 −3.34→−11.97、成都先导 −5.99→−6.63、沪电 −6.58→−5.49）；
# 而 1 周以上才买回的是 +3.37%（正的）→ 问题只在「快速买回」。
#
# 16 根 = 2 个交易日。实测：收益 12.40% → 14.18%、回撤 −16.01% → −15.28%
# （同时改善）、收益/回撤 0.77 → 0.93、胜率 37.7% → 40.1%、
# t=2.35、改善 16/变差 3、bootstrap CI [+0.36,+3.38] 不含 0。
# 邻域平缓：12/14/16/18/20/24 根分别为 +0.93/+1.28/+1.78/+1.80/+1.77/+0.86 pt。
#
# ⚠️ 只拦**买入**，完全不改卖出时机 —— 避开「卖得更晚」这个已知有害的副作用
#    （测过 6 种"延迟卖出"方案全部变差）。
USER_COOLDOWN_BARS = 16

# ===== 硬止损（2026-11-26 用户要求上线，test_whipsaw.py 验证）=====
# 动机：策略1 的卖出是 8 条件 AND，**不含任何「亏损幅度」判断** ——
#   坏单平均要亏 −4.82% 才被扫出。实测 382 笔中 ≤2 天有 115 笔（30%），胜率 0%。
#
# ⚠️ 但「延长持仓」是错的方向：反事实检验 115 笔不止损继续持有，
#   收益 −4.66% → −6.49%（越持越亏）→ 止损本身是对的，问题是亏太多才走。
#
# 实测（45 只 / 2026-05~11）：
#   基准      14.39%  回撤 −17.31%  收益/回撤 0.831
#   −3% 止损  15.39%  回撤 −15.98%  收益/回撤 0.963   ← 采用
#   −4% 止损  14.74%  回撤 −16.69%  收益/回撤 0.883
#   ATR×1.5   15.53%  回撤 −15.88%  收益/回撤 0.978（与 −3% 近似，因 ATR%≈2%）
# 邻域平滑（−3%~−6% 均优于基准）、改善 29 / 变差 12。
#
# ⚠️ 局限（如实记录）：
#   · t=0.90 **不显著**、剔 3 大赢家后仅 +0.20pt
#   · **上涨月误伤**：06 −0.85、07 −0.74；震荡月改善：10 +0.39、11 +0.38
#   · 改善的是**回撤与稳定性**（比值 +16%），不是绝对收益
#
# 为什么选固定 −3% 而不是 ATR 自适应：实盘持仓**不记录 ATR**
# （account.load 的 position 只有 code/name/qty/cost/entry_ts/peak/last…），
# 用固定比例只需 cost 与现价比较，不引入新字段与新失败点。
# 若日后要改 ATR 版，须先让 buy() 把 entry_atr 写进持仓。
#
# ===== 2026-12-01 关闭（用户决定）=====
# 用户看完 A/B 验证后决定移除。当时的结论摘要（详见 CHANGELOG 2026-12-01）：
#   · 收益 +1.31 pt（t=1.64，**不显著**）
#   · 回撤改善 1.16 pt，收益/回撤比 0.990 → 1.150
#   · 亏 >5% 笔数 102 → 56（减半）
#   · 代价：胜率 40.7% → 38.3%、**误伤率 59%**（176 次里 103 次事后涨回）
#   · **救不了极端跳空**（最差单笔各档位都是 −16.59%）
#   · 实盘按实时价触发、回测按 bar 收盘价 → 实盘频率约为回测 **2.3 倍**
#     （今日 8 笔止损的时间点都不在 bar 边界上，即是实时价触发）
# 关掉的直接影响：账本不再有「−3% 无条件离场」，卖出全部回到信号驱动。
# 想看开关的效果对比：`python3 compare_hardstop.py`（它会临时改本常量，
# 跑完自动还原，不受这里的 0 影响）。
USER_HARD_STOP = 0.0

# 另外两组待验证的增强条件：
#   ① MACD 自身 MA5 的斜率：买入要求 斜率>=0 / 卖出要求 斜率<=0
#   ② MACD 自身 MA5 vs MA20：买入要求 MA5>=MA20 / 卖出要求 MA5<=MA20
# 2026-11-20 实测（106 只 / 6 个月 / compare_macd_ma.py）：
#   ① 三种加法全部变差（−0.27 / −0.58 / −0.42 pt）→ 不加
#   ② **只在买入侧有效**：收益 1.21%→4.04%、超额 +2.82 pt、回撤略降、
#      逐标的 60 改善 / 39 变差、三段里 2 段更好、上涨票和下跌票都改善；
#      换 6 种均线口径（DIF/HIST × 5/10/20/30）全部为正 → 不是挑参数挑出来的。
#      卖出侧加 MA5<=MA20 反而 −0.71 pt（延迟离场，和当年「5 日线斜率<0」同一个坑）。
#   故：**买入侧开启，卖出侧保持关闭**，两者不叠加。
USER_DIF_SLOPE_BUY = False
USER_DIF_SLOPE_SELL = False
USER_DIF_MA_BUY = False      # ⚠️ 2026-11-23 关闭：这是「对 DIF 序列再取均线」，
#                              与用户原意（30 分钟 K 线的价格 MA5>=MA20）不符。
#                              回测：价格均线口径 +1.22pt / DIF 均线口径 +1.15pt，
#                              且价格口径的买入池大得多（7 只 vs 3 只）→ 用价格口径。
USER_DIF_MA_SELL = False

# 买入侧另外两个待验证的改法（2026-11-20 第三轮实验，见 compare_buy_variants.py）：
#   Q1 use_hist_rise：30min MACD「红柱变长」（HIST 比上一根更长）
#   Q2/Q3 buy_entry ：K 线与 5 日线的口径
#        "above"   = 现役：K 线在 5 日线上方（含刚上穿，只要是上方就算）
#        "cross"   = 只在「本根刚上穿」那一刻买（Q2）
#        "recent5" = 在 5 日线上方 + 最近 5 个交易日内曾跌破过（Q3）
USER_HIST_RISE = False
USER_BUY_ENTRY = "above"


def _dif_ma5_slope(ctx: dict, i: int) -> float | None:
    """30 分钟 MACD 的 MA5 在当前 bar 的斜率（相对上一根 bar）"""
    a = ctx.get("m_dif_ma5") or []
    if i < 1 or i >= len(a) or a[i] is None or a[i - 1] is None:
        return None
    return a[i] - a[i - 1]


def _dif_ma_gt(ctx: dict, i: int, up: bool = True) -> bool:
    """30 分钟 MACD 的 MA5 与 MA20 比较（up=True 判 MA5>=MA20）"""
    a, b = ctx.get("m_dif_ma5") or [], ctx.get("m_dif_ma20") or []
    if i >= len(a) or i >= len(b) or a[i] is None or b[i] is None:
        return False
    return a[i] >= b[i] if up else a[i] <= b[i]


def sig_user(ctx: dict, i: int, cost: float | None = None,
             peak: float | None = None, hold_days: int = 0,
             P: dict | None = None, entry_atr: float | None = None,
             last_exit_i: int | None = None,
             use_m30_ma: bool | None = None,
             use_slope_buy: bool | None = None,
             use_slope_sell: bool | None = None,
             use_dif_slope_buy: bool | None = None,
             use_dif_slope_sell: bool | None = None,
             use_dif_ma_buy: bool | None = None,
             use_dif_ma_sell: bool | None = None,
             use_hist_rise: bool | None = None,
             buy_entry: str | None = None,
             max_dev: float | None = None,
             use_m60_hist: bool | None = None,
             use_m30_red: bool = True,
             use_m30_green: bool = True,
             use_m60_green_sell: bool = False,
             use_vwap_sell: bool = False,
             ma5_band: float = 0.0,
             sell_confirm_bars: int = 0,
             use_trail: bool = False,
             trail_pct: float = 0.10,
             trail_ref: str = "peak",
             trail_nday: int = 3,
             trail_need_profit: bool = False,
             use_ma5_sell: bool = True,
             trail_ma5_mode: str = "or",
             ma5_sell_weak_only: bool = False,
             weak_ref: str = "ma20",
             trail_tier: tuple | None = None,
             sell_conds: set[str] | None = None,
             use_m15_green_sell: bool = False,
             use_m30slope_sell: bool = False,
             use_ma8_sell: bool = False,
             sell_macd_tf: str = "m30",
             sell_ma_tf: str = "m30") -> str | None:
    """买入：K 线上穿/站上 5 日线　且　5 日线斜率 >= 0　且　30min MACD 金叉或红柱
    卖出：K 线下穿/跌破 5 日线　（可选 5 日线斜率 < 0）　且　30min MACD 死叉或绿柱

    可选增强（默认关，回测对比用）：
      use_m30_ma        ：加「30min 价 MA5 vs MA20」
      use_dif_slope_*   ：加「30min MACD 的 MA5 斜率」（买 >=0 / 卖 <=0）
      use_dif_ma_*      ：加「30min MACD 的 MA5 vs MA20」（买 MA5>=MA20 / 卖 MA5<=MA20）
      use_hist_rise     ：买入另需「30min MACD 红柱变长」（HIST 高于上一根）
      buy_entry         ：K 线与 5 日线的口径 above / cross / recent5 / recent3 / recent10
      use_m60_hist      ：买入另需「60 分钟 MACD 红柱」（由 30min 聚合，不额外请求）
      use_m30_red       ：买入条件③「30min MACD 红柱/金叉」。False = 消融掉它
      use_m30_green     ：卖出条件②「30min MACD 绿柱/死叉」。False = 消融掉它
      use_m60_green_sell：卖出**新增**条件「60min MACD 绿柱」（DIF-DEA < 0）。
                          默认关；2026-11-23 用户要求验证它是否让卖出更好
                          （买入侧已有「60min 红柱」作大周期确认，卖出侧对称化）
      max_dev           ：买入时价格相对 5 日线的偏离度上限（%），防止「追高」
                          ⚠️ 实测**显著变差**（3%/5%/8% 分别 −7.19/−6.23/−3.07 pt，t≈−3.4）
                          —— 本策略的利润正是来自追动量，不要开。

    用户策略是**纯状态信号**（不依赖持仓成本），cost/peak/hold_days 仅为与自研策略
    保持同一调用签名，此处忽略。
    """
    if use_m60_hist is None:
        use_m60_hist = USER_USE_M60_HIST
    if use_m30_ma is None:
        use_m30_ma = USER_USE_M30_MA
    if use_slope_buy is None:
        use_slope_buy = USER_SLOPE_BUY
    if use_slope_sell is None:
        use_slope_sell = USER_SLOPE_SELL
    if use_dif_slope_buy is None:
        use_dif_slope_buy = USER_DIF_SLOPE_BUY
    if use_dif_slope_sell is None:
        use_dif_slope_sell = USER_DIF_SLOPE_SELL
    if use_dif_ma_buy is None:
        use_dif_ma_buy = USER_DIF_MA_BUY
    if use_dif_ma_sell is None:
        use_dif_ma_sell = USER_DIF_MA_SELL
    if use_hist_rise is None:
        use_hist_rise = USER_HIST_RISE
    if buy_entry is None:
        buy_entry = USER_BUY_ENTRY
    price = ctx["mc"][i]
    ma5, ma5_prev, sl = ma5_live(ctx, i)
    if ma5 is None or sl is None:
        return None
    h = ctx["m_hist"][i]
    if h is None:
        return None

    # ---- K 线与 5 日线的口径（真正要求「刚上穿」时必须用 cross5）----
    if buy_entry == "cross":
        above = bool(ctx["cross5"][i])
    elif buy_entry == "cross2":
        above = bool(ctx["cross_recent2"][i])
    elif buy_entry == "cross3":
        above = bool(ctx["cross_recent3"][i])
    elif buy_entry == "cross4":
        above = bool(ctx["cross_recent4"][i])
    elif buy_entry == "recent5":
        above = price >= ma5 and bool(ctx["below_recent5"][i])
    elif buy_entry == "recent3":
        above = price >= ma5 and bool(ctx["below_recent3"][i])
    elif buy_entry == "recent2":
        above = price >= ma5 and bool(ctx["below_recent2"][i])
    elif buy_entry == "recent4":
        above = price >= ma5 and bool(ctx["below_recent4"][i])
    elif buy_entry == "prev3":
        # 「过去 3 个交易日」不含今日：必须是先前跌破、之后才站上
        above = price >= ma5 and bool(ctx["below_prev3"][i])
    elif buy_entry == "prev5":
        above = price >= ma5 and bool(ctx["below_prev5"][i])
    elif buy_entry == "recent10":
        above = price >= ma5 and bool(ctx["below_recent10"][i])
    elif buy_entry == "none":
        # 完全移除「K 线 vs 5 日线」这一条（2026-11-20 用户提问：它和斜率条件高度重叠）
        # 实测：其它三条件都满足时，本条件只额外剔掉 2.4% 的 bar（481/20080）→ 近乎冗余
        above = True
    else:
        above = price >= ma5
    # 注意：卖出侧仍用「K 线在 5 日线下方」的宽松口径 —— 那是离场判断，
    # 定义「跌破」需要额外一条从上方穿下来的确认，与买入侧不对称是刻意的。

    red = h > 0 or cross_up(ctx["m_dif"], ctx["m_dea"], i)
    if use_hist_rise:
        # 红柱变长：柱体为正且比上一根更长（两根都要有值）
        hm1 = ctx["m_hist"][i - 1] if i >= 1 else None
        red = bool(h > 0 and hm1 is not None and h > hm1)

    m5, m20 = ctx.get("m_ma5", [None])[i], ctx.get("m_ma20", [None])[i]
    m5up = True
    if use_m30_ma:
        if m5 is None or m20 is None:
            return None
        m5up = m5 >= m20 or cross_up(ctx["m_ma5"], ctx["m_ma20"], i)

    # MACD 自身均线的两个增强条件（缺数据即视为不满足，宁可不买/不卖）
    ds = _dif_ma5_slope(ctx, i)
    dif_up = (ds is not None and ds >= 0) if use_dif_slope_buy else True
    dif_ma_up = _dif_ma_gt(ctx, i, True) if use_dif_ma_buy else True

    # 偏离度上限（不追高）—— 默认不启用；实测有负作用，见函数 docstring
    dev_ok = True
    if max_dev is not None:
        dev_ok = (price / ma5 - 1) * 100 <= max_dev if ma5 else False

    m60up = True
    if use_m60_hist:
        col = ctx.get("m60_hist_pos")
        m60up = bool(col and col[i])

    # ===== 当日均价（VWAP）确认（2026-11-24 从「建仓时机」移到这里）=====
    # 原先是 ENTRY_TIMING 里的 require_vwap —— 建仓前才检查。
    # 后果：标的明明「现价 < 当日均价」，页面上却显示在**买入池**里，
    #       只是永远不会被买（用户 2026-11-24 指出：中际旭创现价 417、VWAP 442，
    #       在买入池但不会买，看着自相矛盾）。
    # → 它本质是「当前是否处于日内强势」的**状态条件**，与趋势条件同级，
    #   应该参与「是否算买入信号」的判定，而不是事后一票否决。
    #   现在买入池 = 真正全部条件都满足的标的，页面不再自相矛盾。
    #
    # ⚠️ 只作用于买入。卖出分支（below / green ...）一个字都没动 ——
    #    盘中跌破均价是常态，不能因此不让卖。
    # 缺 VWAP（当日首根 bar 前的极端情况）→ 视为不满足，保守不买。
    _vw = (ctx.get("day_vwap") or [None] * len(ctx["m30"]))[i]
    vwap_ok = (_vw is not None and price >= _vw)

    # 买入侧同样让开死区上沿：价格必须在 MA5 上方才算「站上」
    # （死区内价格已跌破 MA5 但未破下沿，此时不该算买点）
    if ma5_band > 0:
        above = price > ma5

    if (above and (sl >= 0 or not use_slope_buy) and (red or not use_m30_red)
            and m5up and dif_up and dif_ma_up and dev_ok and m60up and vwap_ok):
        # ===== 冷却期：卖出后 N 根 bar 内不允许再买（2026-11-25 新增）=====
        # 为什么需要：实测 300 组「卖→再买」配对，其中 2 日内买回的 28 组
        #   两段合计平均 −0.65%；前段亏损的那些 19 组平均 −2.84%。
        #   典型模式：止损 −5% → 次日又满足买入条件 → 买回 → 继续跌 → 再止损
        #   （百普赛斯 −3.34%→−11.97%、成都先导 −5.99%→−6.63%、沪电 −6.58%→−5.49%）。
        #   而 1 周以上才买回的配对两段合计 +3.37%（正的）→ 问题只在"快速买回"。
        # ⚠️ 只拦买入，不影响卖出时机 —— 不引入"卖得晚"这个已知有害的副作用。
        #    所以之前给策略1 传 cooldown_bars 是静默无效的（2026-11-25 发现）。
        _cd = (P or {}).get("cooldown_bars", USER_COOLDOWN_BARS)
        if _cd and last_exit_i is not None and (i - last_exit_i) < _cd:
            return None
        return "buy"

    # ===== 「有效破位」：MA5 死区（2026-11-25）=====
    # 问题：5 日线走平时，K 线会反复上下穿越，导致卖出条件时有时无
    #       → 被震出来 → 又买回去 → 日间亏损。
    # 实测（341 段）：入场前 5 日穿越 MA5 ≥4 次的，亏损率 72.7%（单边只有 43.5%）；
    #   卖出后 10 根涨超 3% 的「假破位」占 19%，其中 37 次在亏损 −5% 时被震出、
    #   之后 10 根平均涨回 +8.11%。
    #
    # 解法：给 MA5 加一条**死区带**，宽度 ma5_band（如 0.01 = 1%）：
    #   价格 > MA5              → 站上（可买）
    #   MA5*(1-band) ≤ 价 ≤ MA5 → **死区：既不买也不卖**（持有者继续持有）
    #   价格 < MA5*(1-band)     → 真正破位（才卖）
    # 与「等 N 根确认」的区别：死区**不引入时间延迟**，只要求"破得够深"。
    # 前面测过所有"晚卖"的方案都有害（晚卖 = 多吃下跌），死区避开了这个陷阱。
    #
    # ⚠️ 死区同时作用于买入（above）和卖出（below），这正是它的价值：
    #    缓冲区内的震荡既不触发买也不触发卖 → 天然抑制"来回打脸"。
    # 用户条件①说的是「<=」，旧实现是「<」。差一个等号在均线附近会改变少数 bar，
    # 但为了与既有口径不冲突，`sell_conds` 通路里单独用 `below_le`（<=），
    # 旧的 `_ma5_sell` 继续用 `<`。
    below_le = price <= ma5 * (1.0 - ma5_band) if ma5_band > 0 else price <= ma5
    below = price < ma5 * (1.0 - ma5_band) if ma5_band > 0 else price < ma5
    green = h < 0 or cross_dn(ctx["m_dif"], ctx["m_dea"], i)
    # 卖出 MACD 的尺度（2026-12-15）：默认 m30 = 现役（↑上一行，逐字不变）。
    # m60 / m15 时用该尺度已完成的最后一根的 hist<0 或死叉（映射见 build_ctx）。
    # 缺数据 → green=False（不卖），与 m60dn 的保守口径一致。
    if sell_macd_tf != "m30":
        _hn = (ctx.get(f"{sell_macd_tf}_hist") or [None] * len(ctx["m30"]))[i]
        _cx = (ctx.get(f"{sell_macd_tf}_cross_dn") or [False] * len(ctx["m30"]))[i]
        green = (_hn is not None and _hn < 0) or bool(_cx)
    # ----- 条件③⑤⑥ 的取值（2026-11-26 新增，供 sell_conds 通路用）-----
    _h15 = (ctx.get("m15_hist") or [None] * len(ctx["m30"]))[i]
    _m30slope = (ctx.get("m_ma5_slope") or [None] * len(ctx["m30"]))[i]
    # 8日线：用「上一交易日」的日线值（与本策略其它日线条件同口径，避免未来函数）
    _p8 = ctx["prev_i"][i] if ctx.get("prev_i") else None
    _dma8 = ((ctx.get("d_ma8") or [None] * len(ctx["dates"]))[_p8]
             if _p8 is not None and _p8 < len(ctx.get("d_ma8") or []) else None)
    m5dn = True
    if use_m30_ma:
        # 卖出「MA5 ≤ MA20」的尺度：m30 = 现役；m60 / m15 换尺度（2026-12-15）。
        # 买入侧 m5up 仍固定 30min（sell_ma_tf 只作用于卖出）。
        if sell_ma_tf == "m30":
            if m5 is None or m20 is None:
                return None
            m5dn = m5 <= m20 or cross_dn(ctx["m_ma5"], ctx["m_ma20"], i)
        else:
            _a = (ctx.get(f"{sell_ma_tf}_ma5_at") or [None] * len(ctx["m30"]))[i]
            _b = (ctx.get(f"{sell_ma_tf}_ma20_at") or [None] * len(ctx["m30"]))[i]
            _c = (ctx.get(f"{sell_ma_tf}_cross_ma_dn") or [False] * len(ctx["m30"]))[i]
            if _a is None or _b is None:
                return None
            m5dn = _a <= _b or bool(_c)
    dif_dn = (ds is not None and ds <= 0) if use_dif_slope_sell else True
    dif_ma_dn = _dif_ma_gt(ctx, i, False) if use_dif_ma_sell else True
    # 新增条件：60min 绿柱。缺数据视为「不满足」→ 不卖（保守，避免无依据离场）
    m60dn = True
    if use_m60_green_sell:
        h60 = (ctx.get("m60_hist") or [None] * len(ctx["m30"]))[i]
        m60dn = (h60 is not None and h60 < 0)
    # ===== 移动止盈（2026-11-25 用户提出）=====
    # 动机：实测持仓期间最大浮盈中位 +4.76%，实际落袋 −1.90%
    # → **78% 的浮盈被吐回去**；从最高点回落中位 6.13% 才卖。
    # 所以「跌破 MA5 就走」在上涨途中过于敏感，把主升段让掉了。
    #
    # trail_ref 决定回撤基准用哪个：
    #   "peak"  ：持仓期间最高价（引擎维护，单调不减）——止盈线只升不降
    #   "nday"  ：近 N 日最高价（滚动）——跌几天后基准自己也会下移，
    #             所以更不容易触发，但能容忍"阴跌"
    # 两者语义不同，必须分别测（用户说的是"近3日最高"，属 nday）。
    trail_hit = False
    if use_trail:
        _ref = None
        if trail_ref == "peak" and peak and peak > 0:
            _ref = peak
        elif trail_ref == "nday" and trail_nday > 0:
            # 2026-12-27 修复未来函数：date2i 指向当日未收盘日线（含当日盘中最高），
            # 必须改用 prev_i[i]（昨日已收盘日线下标），只取昨日及以前 trail_nday 日最高价。
            _p = ctx["prev_i"][i] if ctx.get("prev_i") else None
            if _p is not None and _p >= trail_nday - 1:
                _win = [_dh for _dh in ctx["dh"][_p - trail_nday + 1:_p + 1] if _dh]
                if _win:
                    _ref = max(_win)
        if _ref:
            _dd_pct = price / _ref - 1
            # trail_need_profit：只在有浮盈时才启用止盈。
            # 否则「买入即跌」也会因 peak≈买价、回撤 10% 而触发 —— 那实质是止损，
            # 与"止盈"是两件事，必须分开评价（止损能截断尾部，但也会砍掉反转单）。
            _ok_profit = (not trail_need_profit) or (cost and price > cost)
            # 分级止盈：按**当前浮盈**选择不同的回撤阈值。
            # 逻辑：小幅浮盈时用紧阈值（锁住利润，别坐电梯）；
            #       大幅浮盈时用松阈值（让它跑，不要被正常回调洗出）。
            # 这是"让利润奔跑"的标准做法，也是唯一能同时改善
            # "上涨吃得多"和"下跌跑得快"的结构。
            _use_pct = trail_pct
            if trail_tier and cost and cost > 0:
                _gain = price / cost - 1
                # trail_tier = ((浮盈门槛, 回撤阈值), ...) 从大到小匹配
                for _g, _p2 in trail_tier:
                    if _gain >= _g:
                        _use_pct = _p2
                        break
            if _dd_pct <= -_use_pct and _ok_profit:
                trail_hit = True

    # 卖出新增条件：当前价 < 当日均价 VWAP（2026-11-25 用户提出备选）
    # 语义与买入侧的 vwap_ok 对称：买入要求站在均价上方，卖出则要求已跌破。
    # 缺 VWAP → 视为不满足 → **不卖**（保守：没有依据就不动，与 m60dn 同取向）
    vwap_dn = True
    if use_vwap_sell:
        vwap_dn = (_vw is not None and price < _vw)

    # 两个卖出来源：
    #   A. 破位组合（用户原始两条 + 30min MA5≤MA20，AND）
    #   B. 移动止盈（独立触发）
    # ===== 通用卖出条件集合（2026-11-26 用户要求做「单条 / 两两组合」寻优）=====
    # 用户列出的 6 条：
    #   ① below   当前价 <= 5日线
    #   ② m30green 30min MACD 绿柱
    #   ③ m15green 15min MACD 绿柱
    #   ④ d5slope  5日线斜率 <= 0
    #   ⑤ m30slope 30min MA5 斜率 <= 0
    #   ⑥ below8  当前价 <= 8日线
    # `sell_conds` 给出时，走这条通路：**集合内全部满足**才卖（AND），
    # 与旧的 `_ma5_sell`（固定 8 条件 AND）互斥、不叠加。
    if sell_conds is not None:
        _sc = {
            "below": below_le,
            "m30green": green,                 # m_hist < 0 或死叉
            "m15green": (_h15 is not None and _h15 < 0),
            "d5slope": (sl <= 0),
            "m30slope": (_m30slope is not None and _m30slope <= 0),
            "below8": (_dma8 is not None and price <= _dma8),
        }
        if all(_sc.get(k, False) for k in sell_conds):
            _trail_hit = False            # 走独立通路时不吃移动止盈
            if use_trail and trail_hit:
                return "sell"
            return "sell"
        return "sell" if (use_trail and trail_hit) else None

    _ma5_sell = (below and (sl < 0 or not use_slope_sell) and (green or not use_m30_green)
                 and m5dn and dif_dn and dif_ma_dn and m60dn and vwap_dn)
    # 在现有组合之上「追加」三条可选条件（2026-11-26 用户提出的③⑤⑥）。
    # 与 `sell_conds`（替换式）不同，这里是**叠加收紧**：
    # 现有条件照旧，多满足一条才卖 → 卖得更少、持仓更久。
    # 用途：检验这三条是否值得加进现役策略。
    if _ma5_sell and use_m15_green_sell:
        _ma5_sell = (_h15 is not None and _h15 < 0)
    if _ma5_sell and use_m30slope_sell:
        _ma5_sell = (_m30slope is not None and _m30slope <= 0)
    if _ma5_sell and use_ma8_sell:
        _ma5_sell = (_dma8 is not None and price <= _dma8)
    # ===== 趋势强时豁免「跌破 MA5」（2026-11-25）=====
    # 问题：策略1 只有 19.9% 时间在场内，「上涨吃不到」的直接原因是
    #   上涨途中任何一次正常回调都会跌破 MA5 → 被洗出 → 冷却 16 根 → 错过后续。
    # 但直接放宽卖出（纯移动止盈）实测更差（8.46%，回撤 −19.95%），
    #   因为下跌市里失去了 MA5 的保护。
    # → 折中：**只在趋势走强时豁免**，趋势一破立刻恢复正常卖出。
    #   趋势强的定义用日线：price > MA20 且 MA5 > MA20（用它判"还在上升通道"）。
    # 这样语义是「让利润奔跑，但趋势破了就跑」，而不是简单"卖得更晚"。
    if _ma5_sell and ma5_sell_weak_only:
        # 2026-12-27 修复口径/未来函数：原注释称用“上一日值”却用 date2i 取到当日未收盘均线；
        # 统一改用 prev_i[i]（昨日已收盘日线均线）。
        _di = (ctx.get("prev_i") or [None] * len(ctx["m30"]))[i]
        _dma5 = _dma20 = None
        if _di is not None and _di >= 0:
            _m5s = ctx.get("d_ma5") or []
            _m20s = ctx.get("d_ma20") or []
            if _di < len(_m5s):
                _dma5 = _m5s[_di]
            if _di < len(_m20s):
                _dma20 = _m20s[_di]
        _strong = False
        if _dma5 and _dma20:
            if weak_ref == "ma20":
                _strong = price > _dma20 and _dma5 > _dma20
            else:
                _strong = price > _dma20
        if _strong:
            _ma5_sell = False        # 强势中不按 MA5 卖，交给移动止盈兜底
    if not use_ma5_sell:
        _ma5_sell = False
    if trail_ma5_mode == "and":
        # 要求两者同时满足 —— 会让卖出更晚，通常有害，仅作对照
        if _ma5_sell and trail_hit:
            return "sell"
    else:
        if _ma5_sell or trail_hit:
            return "sell"
    return None


# ===========================================================================
# 策略 2（2026-12-27 新策略2 转正：5日线防贴顶增强 + ATR 自适应止损）
# ===========================================================================
# 冻结参数（strategy-lab 多轮严格 Train/Val 选参、Test 时间与扩展 76 只横截面一次性盲测，
# 完整证据见 docs/策略2重新挖掘研究报告_2026-12-27.md）：
#   入场：策略1（sig_user 默认口径）全部买入条件 ＋
#         ① 当日涨幅 ≥ 0（不在当日下跌时买入）；② 非贴顶：现价距「昨日及以前 20 日最高价」
#         不足 0.5%（px/hi20_prev - 1 > -0.005）时不追；③ 卖出后冷却 16 根 30min bar。
#   出场：ATR 自适应止损（宽度 w = min(max(2.0*entry_atr/cost, 3%), 15%)，浮亏 ≤ -w 立即卖）
#         ＋ 策略1 破位卖出（价 < 5日线 且 30m 绿柱/死叉 且 30m MA5 ≤ MA20/死叉）。
#   口径：只用 prev_i 与已收盘 bar 数据，零未来函数；持仓出场统一走 cost 非空分支。
S2_BASE_RATIO_FRACTIONS = (1.0,)
S2_COOLDOWN_BARS = 16
S2_AVOID_TOP_PCT = 0.005
S2_MIN_DAY_CHG = 0.0
S2_ATR_STOP_K = 2.0
S2_ATR_STOP_MIN = 0.03
S2_ATR_STOP_MAX = 0.15


def sig_s2(ctx: dict, i: int, cost: float | None = None,
           peak: float | None = None, hold_days: int = 0,
           P: dict | None = None, entry_atr: float | None = None,
           last_exit_i: int | None = None) -> str | None:
    """策略2 信号（新策略2：5日线防贴顶增强 + ATR 止损）。

    - `cost is None`（空仓/池子状态口径）：满足买入返回 `"buy"`，满足 5 日线破位返回 `"sell"`，
      其余 `None`。回测/实盘/重放的买入均只看 `"buy"`。
    - `cost is not None`（持仓出场口径，下单与回测统一调用）：ATR 止损或破位满足返回 `"sell"`，
      否则 `None`（永不返回 `"buy"`）。
    - `entry_atr`：买入那根 bar 的 30m ATR14（`ctx["m_atr"][i]`，复权价尺度），买入时写入持仓。
    """
    n = len(ctx["m30"])
    if i < 45 or i >= n:
        return None
    px = ctx["mc"][i]
    prev_arr = ctx.get("prev_i") or []
    pdi = prev_arr[i] if i < len(prev_arr) else None
    if pdi is None or pdi < 25:
        return None
    # 与候选 C 挖掘实现 ma5_l 完全同表达式（含浮点求和顺序），保证逐 bit 对齐
    ma5 = daily_ma_live(ctx, i, ctx.get("d_ma5") or [], 5)
    if ma5 is None:
        return None
    h30 = ctx["m_hist"][i]
    m5_30 = (ctx.get("m_ma5") or [None] * n)[i]
    m20_30 = (ctx.get("m_ma20") or [None] * n)[i]

    # ===== 出场 =====
    if cost is not None:
        if cost > 0 and entry_atr and entry_atr > 0:
            w = min(max(S2_ATR_STOP_K * entry_atr / cost,
                        S2_ATR_STOP_MIN), S2_ATR_STOP_MAX)
            if px / cost - 1.0 <= -w:
                return "sell"
        if h30 is None or m5_30 is None or m20_30 is None:
            return None
        below = px < ma5
        green = (h30 < 0) or cross_dn(ctx["m_dif"], ctx["m_dea"], i)
        m5dn = (m5_30 <= m20_30) or cross_dn(ctx["m_ma5"], ctx["m_ma20"], i)
        return "sell" if (below and green and m5dn) else None

    # ===== 空仓状态/入场 =====
    # 状态型卖出信号（用于卖出信号池展示；实际持仓卖出见上方 cost 分支，不受冷却限制）
    if h30 is not None and m5_30 is not None and m20_30 is not None:
        below = px < ma5
        green = (h30 < 0) or cross_dn(ctx["m_dif"], ctx["m_dea"], i)
        m5dn = (m5_30 <= m20_30) or cross_dn(ctx["m_ma5"], ctx["m_ma20"], i)
        if below and green and m5dn:
            return "sell"

    cd = (P or {}).get("cooldown_bars", S2_COOLDOWN_BARS)
    if cd and last_exit_i is not None and (i - last_exit_i) < cd:
        return None
    u = sig_user(ctx, i, last_exit_i=last_exit_i, P=P)
    if u != "buy":
        return None
    # 附加①：当日涨幅 >= 0（现价不低于昨收，复权价同尺度比较）
    dc_prev = (ctx.get("dc") or [None] * len(ctx["dates"]))[pdi]
    chg_day = (px / dc_prev - 1.0) if (dc_prev and dc_prev > 0) else 0.0
    if chg_day < S2_MIN_DAY_CHG:
        return None
    # 附加②：avoid_top —— 距昨日及以前 20 日最高价不足 0.5% 不追
    _dh = ctx.get("dh") or []
    if pdi < len(_dh):
        win = [v for v in _dh[max(0, pdi - 19):pdi + 1] if v]
        hi20 = max(win) if win else None
        if hi20 and hi20 > 0 and (px / hi20 - 1.0) > -S2_AVOID_TOP_PCT:
            return None
    return "buy"


# ===========================================================================
# 策略 3（2026-12-27 转正为生产策略3，对应内部键 third）
# ===========================================================================
# 规则（用户原话）：
#   1. 60 分钟 MACD 变红，60 分钟 BOLL 上穿中轨或大于中轨，当前价大于均线价，
#      在当天下午 1 点 / 2 点执行买入；
#   2. 60 分钟 MACD 变绿，60 分钟 BOLL 下穿中轨或小于中轨，立即卖出。
#
# 口径（实现约定，均按无未来函数）：
#   · 60min MACD 红/绿 = 已完成最后一根 60min bar 的 `m60_hist`（build_ctx 已映射为
#     `m60_hist`，按 30min bar 收盘时点 as-of）；"变红/变绿" 取**状态**（>0 / <0）。
#   · 60min BOLL 中轨 = 60min 收盘价 20 期 BOLL(20,2) 的中轨（`m60_bmid_at`）；
#     "上穿中轨或大于中轨" = 当前价 > 60min 中轨；
#     "下穿中轨或小于中轨" = 当前价 < 中轨。
#   · **卖出 = 60min MACD 绿柱（h60<0）** 或（OR）**当前价 < 60min BOLL 中轨** —— 任一满足
#     立即卖。2026-12-26 优化：原为两者 AND（需同时满足）；实测 OR 显著更好
#     （116 只 full ret 1.51%→5.34%、超额 25.22%→29.06%、timing +7.54%→+10.04%、
#     mdd −23.9→−19.6%；IS/OOS timing 同步 +0.88/+1.86，逐只 71/116 改善）。
#     单看「仅绿柱」或「仅跌破中轨」也都比 AND 好，OR 是把两个卖点取并集（不是挑参数）。
#   · "均线价" = **当日均价 VWAP**（`day_vwap`，典型价加权成交量，与策略1 的
#     「价≥当日VWAP」同口径；2026-12-26 用户确认）；买入要求当前价 ≥ 当日 VWAP。
#   · "下午 1 点/2 点"：**60min K 线**在下午只于 14:00 收盘（13:00-14:00 那根），
#     13:30 时 60min 数据仍停在 11:30、没有新一根 60min 信号 → **唯一可成交的买入点
#     是 14:00 那根 30min bar 收盘**（2026-12-26 用户指出 13:30 无法成交，已修正）。
#     其余时刻不买；卖出不限时段（但仍遵守 15:00 那根不成交、跌停卖不出）。
THIRD_BUY_TIMES = ("14:00",)


def _third_buy_state(ctx: dict, i: int) -> bool:
    """策略3「处于买入池」的状态口径：60min MACD 红柱 + 现价 > 60min BOLL 中轨 + 现价 ≥ 当日 VWAP。

    不含 14:00 这个**执行时点**限制 —— 时点是「什么时候下单」，不是「算不算看多」。
    策略3 空仓买入状态判断（60m 红柱 + 价在 60m BOLL 中轨上方 + 价 ≥ 当日 VWAP）。
    """
    n = len(ctx["m30"])
    if i >= n:
        return False
    h60 = (ctx.get("m60_hist") or [None] * n)[i]
    mid60 = (ctx.get("m60_bmid_at") or [None] * n)[i]
    price = ctx["mc"][i]
    vwap = (ctx.get("day_vwap") or [None] * n)[i]
    if h60 is None or mid60 is None or price is None or vwap is None:
        return False
    return bool(h60 > 0 and price > mid60 and price >= vwap)


def sig_third(ctx: dict, i: int, cost: float | None = None,
              peak: float | None = None, hold_days: int = 0,
              P: dict | None = None, entry_atr: float | None = None,
              last_exit_i: int | None = None) -> str | None:
    """策略3（2026-12-27 起**转正为生产策略**，取代策略2 进实时/底池/模拟仓；回测也继续用）。

    口径分两层（与 sig_user / sig_s2 同构）：
      · **状态口径**（`cost=None`，池子/买入卖出池用）：
          - 买入池 = `_third_buy_state`（60min红柱 + 价>60min BOLL中轨 + 价≥当日VWAP），
            不含执行时点 —— 时点由 `ENTRY_TIMING["third"]`（仅 14:00 这一根 bar）约束；
          - 卖出池 = 60min 绿柱（`h60<0`）**或** 当前价 < 60min BOLL 中轨（任一），立即卖；
          - 两者互斥，既非买也非卖 → None。
      · **持仓口径**（`cost` 非空，回测/持仓下单用）：
          只判断卖出条件（同状态口径的卖出侧），命中返回 "sell"，否则 None。
    """
    n = len(ctx["m30"])
    h60 = (ctx.get("m60_hist") or [None] * n)[i]
    mid60 = (ctx.get("m60_bmid_at") or [None] * n)[i]
    price = ctx["mc"][i]
    if h60 is None or mid60 is None or price is None:
        return None
    _sell = (h60 < 0 or price < mid60)
    if cost is not None:
        # 持仓：60min MACD 绿柱 OR 当前价 < 60min BOLL 中轨（任一）→ 立即卖
        return "sell" if _sell else None
    # 状态口径：先判买入池（买条件与卖条件互斥），再判卖出池
    if not _sell and _third_buy_state(ctx, i):
        return "buy"
    if _sell:
        return "sell"
    return None


# ======================================================================
# 策略4 · 资金流 CMF-Pro（2026-12-28 用户拍板转正接入，内部键 fourth）
#
# 来源：量价/换手/资金流独立挖掘 → CMF2 干净版 → 受控机制优化定稿的 CMF-Pro。
# 与策略 1/2/3（均线 + 30m/60m MACD 右侧趋势）逻辑完全不同：用蔡金资金流量 CMF
# 度量真实资金承接，配合量能节奏过滤无量假反弹，并在价格趋势结构未破时豁免资金流噪声。
#
# 规则（参数已冻结，未在 12 月数据上做任何调参）：
#   入场（空仓）：CMF16 ≥ 0.04 且 CMF10 ≥ 0 且 量能节奏 pace ≥ 0.75（当日截至当前 bar 累计量
#                相对过去 10 个完整交易日均量与同刻量占比之比）且 现价 ≥ 当日 VWAP；
#                冷却 16 根 30m bar；建仓窗口 14:00~14:30，连续确认 2 根，一次买满（不 T 仓）。
#   出场（持仓）：① 硬止损 -8%（px/cost - 1 ≤ -0.08）；
#                ② 短期踩踏：CMF10 < -0.12 且当日跌幅 < -1.5%；
#                ③ 中期资金流双共振：CMF16 < -0.02 且 现价 < 30m MA20。
#
# 口径分层（与 sig_s2 同构，保证回测/重放/实盘三者成交完全一致）：
#   · cost 传入（持仓分支）：执行上面三条持仓出场规则（含依赖成本的 8% 硬止损）。
#   · cost=None（状态/空仓分支）：先判与成本无关的卖出状态（双共振破位 或 短期踩踏 → "sell"），
#     再判买入。由于卖出要求 CMF16 < -0.02 而买入要求 CMF16 ≥ 0.04，两者严格互斥、绝不互相拦截；
#     回测引擎空仓分支只认 sig=="buy"、持仓分支 fracs=[1.0] 不读取状态加仓信号，
#     因此本函数在 bt_tranche.run_tranche 下的成交与原版 sig_cmf_pro 逐笔 100% 一致。
# ======================================================================
FOURTH_K1 = 16
FOURTH_K2 = 10
FOURTH_BUY_TH = 0.04
FOURTH_S_TH = 0.0
FOURTH_SELL_TH = -0.02
FOURTH_FAST_EXIT = -0.12
FOURTH_FAST_DAY_CHG = -1.5
FOURTH_SL = 0.08
FOURTH_PACE_MIN = 0.75
FOURTH_COOLDOWN_BARS = 16



def _fourth_cmf(ctx: dict, i: int, k: int) -> float:
    """第 i 根 bar 的 CMF(k)（窗口内顺序与原版完全一致，逐 bit 相同）"""
    bars = ctx["m30"]
    s = max(0, i - k + 1)
    num = 0.0
    den = 0.0
    for j in range(s, i + 1):
        b = bars[j]
        h, l, c, v = (float(b["high"]), float(b["low"]),
                      float(b["close"]), float(b["vol"]))
        mfm = ((c - l) - (h - c)) / (h - l) if h > l else 0.0
        num += mfm * v
        den += v
    return num / den if den > 0 else 0.0


def _fourth_pace_arr(ctx: dict) -> list:
    """预计算全序列量能节奏 pace（与 sig_cmf_pro.clean_vol_pace_prod 公式与求和顺序逐位一致）

    缓存挂在当前 ctx 字典自身（_f4_pace），严禁用 id(bars) 做全局键：
    循环切换标的时旧 ctx 释放、内存地址复用会串票。挂在 ctx 上随 ctx 生命周期回收，安全隔离。
    """
    bars = ctx["m30"]
    hit = ctx.get("_f4_pace")
    if hit is not None and len(hit) == len(bars):
        return hit
    n = len(bars)
    day_order: list[str] = []
    day_bars: dict[str, list[int]] = {}
    for j, b in enumerate(bars):
        d = b.get("date") or (b.get("dt") or "")[:10]
        if d not in day_bars:
            day_bars[d] = []
            day_order.append(d)
        day_bars[d].append(j)
    pace: list[float] = [1.0] * n
    # 预先为每个完整交易日算 vtot 与「截至各 hm 的前缀累计量字典」
    day_vt: dict[str, float] = {}
    day_hm_vcum: dict[str, dict[str, float]] = {}
    for dd in day_order:
        idxs = day_bars[dd]
        vt = sum(float(bars[j].get("vol") or 0.0) for j in idxs)
        day_vt[dd] = vt
        hm_cum: dict[str, float] = {}
        _c = []
        _acc = 0.0
        for j in idxs:
            _acc += float(bars[j].get("vol") or 0.0)
            _c.append(_acc)
        hms = [(bars[j].get("dt") or "")[11:16] for j in idxs]
        # 与原版 le = [idxs[k] ... if h <= hm] 严格等价（同一天 hms 单调不减）
        k_max = 0
        for hm in sorted(set(hms)):
            while k_max < len(hms) and hms[k_max] <= hm:
                k_max += 1
            # 注意：若 hms 非单调，严格按筛选顺序累加
            if hms == sorted(hms):
                hm_cum[hm] = _c[k_max - 1]
            else:
                hm_cum[hm] = sum(float(bars[idxs[k]].get("vol") or 0.0)
                                 for k, h in enumerate(hms) if h <= hm)
        day_hm_vcum[dd] = hm_cum

    for di, d in enumerate(day_order):
        idxs = day_bars[d]
        full_days = day_order[max(0, di - 10):di]
        if not full_days:
            continue
        _t = 0.0
        today_cum_by_pos = []
        for j in idxs:
            _t += float(bars[j].get("vol") or 0.0)
            today_cum_by_pos.append(_t)
        for k_idx, j in enumerate(idxs):
            hm = (bars[j].get("dt") or "")[11:16]
            today_cum_v = today_cum_by_pos[k_idx]
            day_means: list[float] = []
            progress_means: list[float] = []
            for dd in full_days:
                vtot = day_vt[dd]
                if vtot <= 0:
                    continue
                vcum = day_hm_vcum[dd].get(hm)
                if vcum is None:
                    continue
                day_means.append(vtot)
                progress_means.append(vcum / vtot)
            if not day_means:
                pace[j] = 1.0
                continue
            avg_day_v = sum(day_means) / len(day_means)
            avg_prog = sum(progress_means) / len(progress_means)
            if avg_day_v <= 0 or avg_prog < 0.05:
                pace[j] = 1.0
            else:
                pace[j] = (today_cum_v / avg_day_v) / max(avg_prog, 0.05)
    ctx["_f4_pace"] = pace
    return pace


def fourth_exit_reason(ctx: dict, i: int, cost: float | None) -> str:
    """持仓卖出原因文本（实盘 service 与模拟仓重放共用，保证流水可解释）"""
    bars = ctx["m30"]
    mc = ctx.get("mc")
    px = mc[i] if mc is not None and mc[i] is not None else bars[i]["close"]
    if cost and cost > 0 and (px / cost - 1.0 <= -FOURTH_SL):
        return f"fourth 硬止损({px / cost - 1.0:+.2%})"
    cmf2 = _fourth_cmf(ctx, i, FOURTH_K2)
    prev_arr = ctx.get("prev_i")
    p = prev_arr[i] if prev_arr is not None and i < len(prev_arr) else None
    dc = ctx.get("dc") or []
    prev_close = dc[p] if (p is not None and 0 <= p < len(dc)) else None
    chg_day = (px / prev_close - 1.0) * 100.0 if prev_close else 0.0
    if cmf2 < FOURTH_FAST_EXIT and chg_day < FOURTH_FAST_DAY_CHG:
        return f"fourth 短期踩踏(CMF10 {cmf2:.3f}/日跌{chg_day:.2f}%)"
    return "fourth 双共振离场(CMF16<-0.02且破30mMA20)"


def sig_fourth(ctx: dict, i: int, cost: float | None = None, peak: float | None = None,
               hold_days: float = 0.0, P: dict | None = None,
               entry_atr: float | None = None,
               last_exit_i: int | None = None) -> str | None:
    """策略4 · 资金流 CMF-Pro（签名与 sig_user / 回测引擎完全兼容）"""
    bars = ctx["m30"]
    n = len(bars)
    if i < max(FOURTH_K1, FOURTH_K2) + 2 or i >= n:
        return None
    mc = ctx.get("mc")
    px = mc[i] if mc is not None and mc[i] is not None else bars[i]["close"]
    cmf1 = _fourth_cmf(ctx, i, FOURTH_K1)
    cmf2 = _fourth_cmf(ctx, i, FOURTH_K2)

    prev_arr = ctx.get("prev_i")
    p = prev_arr[i] if prev_arr is not None and i < len(prev_arr) else None
    dc = ctx.get("dc") or []
    prev_close = dc[p] if (p is not None and 0 <= p < len(dc)) else None
    chg_day = (px / prev_close - 1.0) * 100.0 if prev_close else 0.0
    ma20_arr = ctx.get("m_ma20")
    ma20 = ma20_arr[i] if ma20_arr is not None and i < len(ma20_arr) else None
    if ma20 is None:
        s = max(0, i - 19)
        ma20 = sum(bars[j]["close"] for j in range(s, i + 1)) / (i + 1 - s)
    _fast_sell = (cmf2 < FOURTH_FAST_EXIT and chg_day < FOURTH_FAST_DAY_CHG)
    _cmfsell = (cmf1 < FOURTH_SELL_TH and px < ma20)

    if cost is not None and cost > 0:
        # ---- 持仓出场口径（与原版 sig_cmf_pro 持仓分支逐条一致）----
        if px / cost - 1.0 <= -FOURTH_SL:
            return "sell"
        if _fast_sell or _cmfsell:
            return "sell"
        return None

    # ---- 状态/空仓口径（实时追踪卖出池 + 空仓买入）----
    if _fast_sell or _cmfsell:
        return "sell"
    cd = (P or {}).get("cooldown_bars", FOURTH_COOLDOWN_BARS)
    if cd and last_exit_i is not None and (i - last_exit_i) < cd:
        return None
    if cmf1 < FOURTH_BUY_TH or cmf2 < FOURTH_S_TH:
        return None
    pace = _fourth_pace_arr(ctx)
    if pace[i] < FOURTH_PACE_MIN:
        return None
    vw_arr = ctx.get("day_vwap")
    vw = vw_arr[i] if vw_arr is not None and i < len(vw_arr) else None
    if vw is not None and px < vw:
        return None
    return "buy"


# ===========================================================================
# 策略 2：本模块自研（趋势 + 量价 + 位置 + 动量 + 过热过滤）
# ===========================================================================
# 策略2 入场：**双分支**（突破 + 回调低吸）
# ---------------------------------------------------------------------------
# 演进（2026-11-20 用户反馈「不要完全错开，否则没法互相校准」）：
#   第一版只用突破分支 → 收益率最高（+6.21%），但与基准交集太小：
#     基准 23,246 次买入信号里只有 6.1% 被采用，今日池子常为 0 只，无法对照。
#   改为双分支后，覆盖基准信号的比例提升到 26.8%，今日池子 3 只（基准 7 只），
#   代价是收益 6.21% → 4.75%、回撤 −6.99% → −10.74%，但三段行情收益仍全为正。
#
# 分支 A（突破追强）—— 与基准「回踩 MA5」逻辑相反：
#   m30_break_hi20   30min 收盘创近 20 根新高
#   up_streak_ge3    连续 3 根 30min 阳线
#   m30_dif_pos      30min MACD DIF 在零轴上
#   atr_pct_gt4.5    日线 ATR/价 ≥ 4.5%
#
# 分支 B（趋势中回调低吸）—— 与基准同族但条件更严：
#   dd20_15_5        距 20 日最高回撤 5%~15%（深度回调区，不追高也不接深跌）
#   m30_dif_pos      30min DIF 在零轴上（中期动能未坏）
#   m30_hist_pos     30min MACD 红柱（短线动能恢复）
#   vol_ratio_gt1.0  当日折合量 ≥ 5 日均量（放量）
#
# 出场（两支共用）：30min MACD 死叉  或  硬止损 −7%
# ===========================================================================
ENTRY_BRANCHES = {
    # 档位：键 → (分支列表, 说明)
    #
    # ⚠️ 2026-11-23 重新设计：旧的两个分支在**真实成交约束**（涨停买不进）下都失效了。
    #   · 旧分支A「30min 突破新高 + 3连阳」：1513 次触发里 **1231 次(81.4%) 在涨停板上**，
    #     根本买不进；可成交的 282 次只赚 0.18%。
    #   · 旧分支B「回调 5~15%」：是特征库里 MFE 最差的一档之一（比全样本低 0.50%）。
    #   合起来真实收益 2.18%，跑输策略1 的 5.21%。
    #
    # 新设计换成**超跌反弹**（与策略1 的"涨了才买"逻辑相反，故互补性强）：
    #   · 趋势层：距 20 日最高回撤 15~25%（跌了不少、但没崩）
    #   · 确认层：30min DIF > 0（下跌末端的动能转正，唯一在单特征分析中正贡献的短周期指标）
    #   · 过热过滤：30min RSI14 > 55（要求已有反弹力度，避免接飞刀）
    #
    # 实测（106 只 / 6 个月 / 真实成交约束）：
    #   收益 2.18% → 5.92%、回撤 −13.78% → −15.86%、胜率 34.9% → 42.0%、笔数 9.2 → 9.1
    #   与策略1 的 Jaccard 0.224（不同路），三分段 2 改善 1 略降，逐标的 64 改善 / 38 变差 (t=1.69)
    # ⚠️ 2026-11-23（45 只池）重新挖掘的结果：在 2~3 条件 AND 空间里全量搜索了两两组合
    # （1953 组）+ 三条件扩展（2440 组），**没有任何组合能稳健超过超跌反弹结构** ——
    # 赢的那 26 组全部靠 8-04 等全市场跳空日（单日盈亏占 59~63%），被"日期集中度"
    # 硬性否决（单日 >40% 即否决，因为它本质是"某天满仓"，不是可复用规律）。
    # 唯一稳健的改进是给两个分支各加「日线 MA5 斜率 ≥ 0」：
    #   收益 9.47% → 10.19%、回撤 −17.12% → −15.06%、收益/回撤 0.55 → 0.68。
    #   三分段与分半的回撤**全部改善**（−8.9→−7.8 / −8.2→−7.1 / −11.7→−9.7）。
    #   但收益改善不显著（bootstrap 95%CI 含 0、剔除最大 3 个赢家后 −0.89pt）——
    #   所以它是一条**降风险**的改进，不是"多赚钱"的改进。经济含义：超跌反弹
    #   只在日线趋势没有继续恶化时才做，避免接飞刀。
    "breakout": ([
        ["m30_break_hi20", "up_streak_ge3", "m30_dif_pos", "atr_pct_gt4.5"],
    ], "【已弃用】只做 30min 突破 —— 81% 触发在涨停板上买不进，仅作对照留档"),
    "balanced": ([
        # 档1 甜蜜点：跌 15~25%，RSI>55 即可
        ["dd20_25_10", "m30_dif_pos", "m30_rsi14_gt55", "ma5_slope_gt0.0"],
        # 档2 深跌：跌超 20%，要更强的反弹确认（RSI>60）
        #
        # 2026-11-23 用户指出：跌超 25% 但反弹同样有力的票被"15~25%"上限排除了，
        # 不合理。当天就有 8 只被漏（天孚通信 −42%、中际旭创 −34%、新易盛 −29%…）。
        # 但直接去掉上限会稀释质量（跌15%以上只有 3.55%，低于 5.92%）——
        # 说明**深跌需要更强的确认**，而不是简单放宽。
        # 实测「深跌>20% + RSI>60」并列后：5.92% → 8.08%、胜率 42.0% → 44.3%，
        # 逐标的 t=2.90（47 改善 / 29 变差），三分段段2 从 +2.79% 提到 +5.37%。
        # RSI 阈值单调改善（gt50 7.21% / gt55 7.34% / gt60 8.08%），非孤立峰值。
        ["dd20_lt_neg20", "m30_dif_pos", "m30_rsi14_gt60", "ma5_slope_gt0.0"],
    ], "超跌反弹 + 日线MA5斜率≥0（现役）：15~25%&RSI>55 ｜ 深跌>20%&RSI>60"),
    "overlap": ([
        ["dd20_25_10", "m30_dif_pos", "m30_rsi14_gt50"],
        ["dd20_lt_neg20", "m30_dif_pos", "m30_rsi14_gt50"],
    ], "超跌反弹（宽口径）：两级回撤 + DIF>0 + RSI>50，信号更多"),
}

ENTRY_MODE = "balanced"


# ===========================================================================
DEFAULT = {
    # =========================================================================
    # ⚠️ 2026-11-23 清理：这里原有 26 个参数，实际**只有下面 5 个被代码使用**，
    #    其余 23 个（trail / max_hold_days / chase_guard / fast_ma / slow_ma /
    #    m_rsi_min / atr_* / exit_below_ma10 / exit_m30_dead / need_* / vol_ratio_min /
    #    max_dd_from_high20 / min_break_pct / rsi6_max / j_max / ma20_up_look /
    #    buy_min_score2 / d_macd_mode / slope_min / m30_macd）全是早期版本遗留的死参数。
    #
    #    怎么发现的：调参实验里改了它们，回测结果**一字不变**（连 3 位小数都相同），
    #    说明根本没进入执行路径。留着它们只会让调参得出"这个参数不重要"的错误结论。
    #    已删除 —— 需要时从 git 历史找回，不要再往这里塞不生效的键。
    # =========================================================================

    # ---- 入场：分支式（任一分支全部条件成立即买） ----
    "entry_branches": ENTRY_BRANCHES[ENTRY_MODE][0],

    # ---- 出场 ①：硬止损（相对成本） ----
    "stop_loss": -0.07,

    # ---- 出场 ②：盈利保护（2026-11-23 新增，核心改进） ----
    # 浮盈 ≥ profit_run_from 后，出场从「30min 死叉」放宽为
    # 「60min 死叉 或 峰值回撤 profit_trail」，让盈利单跑完主升段。
    "profit_run_from": 0.05,
    "profit_trail": 0.12,

    # ---- 出场 ③：未达盈利阈值时用 30min 死叉（快止损） ----
    "exit_m30_cross": True,

    # ---- 双池重叠（组合口径）的出场 ----
    # 原先是「任一方不再买入就平仓」，盈利单被截断（均 +3.78%）→ 加盈利保护。
    # 2026-11-23 底池换成 45 只、策略2 加了「日线MA5斜率」过滤后，重叠仓样本变了，重调：
    #   阈值 0.3%→8.84% / 0.5%→9.13% / **1%→9.37%** / 1.5%→8.93% / 2%→8.80%
    #   （收益回撤比 0.84 / 0.89 / **0.92** / 0.88 / 0.89 —— 0.3~2% 是平缓区，非孤立峰值）
    #   trail 8% 略好于 12/18%，且 12→18 几乎不变（不敏感）
    # 取 1% / 8%：平缓区内最优，且 trail 的邻域不敏感，不像拟合。
    "overlap_profit_from": 0.01,
    "overlap_profit_trail": 0.08,

    # ---- 卖出池展示口径（不进持仓出场，只决定"这只票现在该不该卖"） ----
    "sell_break_dd": 0.12,       # 破位：跌破 MA20 且距 20 日高回撤 ≥ 12%
    "sell_deep_dd": 0.20,        # 深跌：不管均线，距 20 日高回撤 ≥ 20%
    # 距涨停价 3% 以内视为"当日极强势"，不进卖出池（实测该组后续 +4.7%/胜率 68%）
    "sell_skip_near_limit": 0.03,
}






# ===========================================================================
# 建仓时机（2026-11-24 用户采纳）
#
# 策略1 原先「首次进入买入池就立刻买」，实测会把「开盘冲高、随后低走」的假信号
# 也买进来。改为三个条件同时满足才建仓：
#   ① bar 结束时刻落在尾盘窗口内（严格口径 14:30/15:00，即覆盖 14:00-15:00 的两根）
#   ② 买入信号已连续成立 >= 2 根 bar（不是"刚出现就买"）
#   ③ 当前价 >= 当日均价 VWAP（成交量加权，代表当天平均持仓成本）
#
# 实测（45 只池 / 2026-05~今天 / bt_tranche 引擎，2026-11-24 修正窗口后重算）：
#   一次买满基线（无时机）      4.56%
#   14:00/14:30 + 确认2 + VWAP  8.75%  回撤 −14.73%  Δ+4.19  t=2.06  CI [+0.15,+8.30] ✅
#   仅 14:00 单根               9.26%  回撤 −13.18%  Δ+4.70  t=2.12  CI [+0.45,+9.14] ✅ ← 最优
#   14:30/15:00 旧配置          8.10%  （且 15:00 那根实盘买不进，是假象）
#
# ⚠️ 为什么**不做分批**（2026-11-24 用户追问后查清）：
#   窗口内最多 2 根 bar，原 wait=2 意味着第一批 14:30、第二批必须等 2 根 →
#   实际在**次日 10:00** 才补（重建日志实测：芒果超媒 31.36 → 次日 32.22、
#   景旺电子 57.06 → 次日 61.77）。"分批"变成了"隔夜追高"，语义完全变了。
#   改 wait=1（14:00 半仓 / 14:30 半仓）可行，但实测 8.76% ≈ 一次买满 8.75%，
#   回撤只小 0.8pt，而统计显著性反而下降（CI 含 0）。收益几乎无差异，
#   却引入"信号断了停在半仓"的额外状态 → **关闭策略1 的分批，一次买满**。
#
# ⚠️ 关键实现约束：**这条只作用于买入，绝不能影响卖出**。
#    卖出必须随时可以触发（急跌等不到尾盘）。2026-11-24 曾因过滤写反
#    （条件不满足就 return None，连 sell 一起挡掉）得出过完全错误的结论。
#
# ⚠️ 代价：交易段从 459 降到 283（少 38%）；三分段里第 2 段（强趋势）
#    +8.22% → +5.86% 变差 —— 等尾盘会错过当天涨幅。这是「少做、少错」型改进。
# ===========================================================================
ENTRY_TIMING = {
    # 策略1：午后尾段 + 确认 2 根 + 价 ≥ 当日 VWAP
    #
    # ⚠️ 窗口为什么是 14:00/14:30 而不是 14:30/15:00（2026-11-24 用户指出后修正）：
    #   bar 的 dt 是**结束时刻**，且 service.build_live_ctx 会丢弃未完成 bar，
    #   所以最后一根能用于下单的 bar 是 14:30（覆盖 14:00-14:30，14:30:00 收盘）。
    #   15:00 那根要到 15:00 之后才"已收盘"，那时已进入非交易时段 → **实盘永远买不进**。
    #   旧配置 [14:30,15:00] 里那 1 笔 15:00 成交是回测的假象。
    #   实测（45 只池）：[14:30,15:00] 确认1/2/3根 = +5.85/8.10/8.36%（对参数敏感）
    #                   [14:00,14:30]       = +8.74/8.75/8.09%（平缓且整体更高）
    #   → 15:00 那根恰好是最差的买点（尾盘拉高），去掉它反而更好。
    # ⚠️ require_vwap 已移除（2026-11-24）：条件移进 sig_user 本身，
    # 因为它属于「是否算买入信号」而非「什么时候下手」。
    # 现在这里只剩真正的**时机**约束：何时建仓 + 需确认几根。
    "user": {"windows": [("14:00", "14:30")], "confirm_bars": 2},
    # 策略2（2026-12-27 新策略2 = 5日线防贴顶增强）：与策略1 同为 5 日线体系，沿用 14:00~14:30
    # 尾盘窗口 + 确认 2 根（经挖掘验证的 plan 原值，不改参数）。
    "s2": {"windows": [("14:00", "14:30")], "confirm_bars": 2},
    # 策略3（2026-12-27 转正）：60min K 线 14:00 才收盘 → 唯一可成交时点是 14:00 这一根
    # 30min bar（13:30 时 60min 数据仍停在 11:30，没有新信号）。窗口写在这层，
    # 状态口径 `sig_third` 不再内嵌时点（与策略1 把窗口放在 ENTRY_TIMING 同构）。
    "third": {"windows": [("14:00", "14:00")], "confirm_bars": 1},
    # 策略4 · 资金流 CMF-Pro（2026-12-28 转正）：14:00~14:30 窗口、连续 2 根确认
    "fourth": {"windows": [("14:00", "14:30")], "confirm_bars": 2},
}


def entry_timing(strategy: str) -> dict | None:
    """该策略的建仓时机配置（None = 立即建仓）"""
    return ENTRY_TIMING.get(strategy)


def entry_window_ok(bar_dt: str | None, strategy: str) -> bool:
    """bar 结束时刻是否落在该策略允许的建仓窗口内"""
    t = entry_timing(strategy)
    if not t or not t.get("windows"):
        return True
    if not bar_dt:
        return False
    hhmm = bar_dt[11:16]
    return any(a <= hhmm <= b for a, b in t["windows"])


def entry_confirm_ok(sig_bars: int | None, strategy: str) -> bool:
    """买入信号是否已连续成立足够根数"""
    t = entry_timing(strategy)
    if not t:
        return True
    return (sig_bars or 0) >= int(t.get("confirm_bars", 1))


def entry_vwap_ok(price: float | None, vwap: float | None, strategy: str) -> bool:
    """当前价是否 ≥ 当日均价。缺 VWAP 数据时视为不满足（保守，不买）"""
    t = entry_timing(strategy)
    if not t or not t.get("require_vwap"):
        return True
    if price is None or vwap is None:
        return False
    return price >= vwap


def entry_ok(strategy: str, bar_dt: str | None, sig_bars: int | None,
             price: float | None, vwap: float | None,
             now: str | None = None) -> tuple[bool, str]:
    """综合判断 → (能否建仓, 不能的原因)。原因用于日志，便于排查为什么没买。

    `now`：当前时刻（"YYYY-MM-DD HH:MM"）。只影响**原因文案**，不影响判定。
    ⚠️ 2026-11-26 踩到：早盘 09:32 页面显示「已过 14:30」——因为那时
       最近一根已收盘 bar 是**昨天 15:00**，按 bar_dt 判断就成了"已过窗口"。
       对用户是误导：他要知道的是"今天还要等到 14:00"。
       所以当 bar_dt 不是今天时，文案改用 `now` 的时分来判断该等还是已过。
    """
    if not entry_window_ok(bar_dt, strategy):
        # 给出可操作的原因（用户 2026-11-25 要求「尚未到 14:00」要能看出来）
        t = entry_timing(strategy) or {}
        wins = t.get("windows") or []
        # 文案用的时刻：bar 不是今天 → 用 now（今天几点），否则用 bar 自身
        _ref = (bar_dt or "")[11:16]
        if now and bar_dt and now[:10] != bar_dt[:10]:
            _ref = now[11:16]
        if wins:
            a, b = wins[0]
            if _ref and _ref < a:
                return False, f"等 {a}（现 {_ref}）"
            if _ref and _ref > b:
                return False, f"已过 {b}（等明日 {a}）"
        return False, "非尾盘窗口"
    if not entry_confirm_ok(sig_bars, strategy):
        t = entry_timing(strategy) or {}
        return False, f"确认不足({sig_bars or 0}/{t.get('confirm_bars', 1)}根)"
    if not entry_vwap_ok(price, vwap, strategy):
        return False, "低于当日均价"
    return True, ""


def required_features(P: dict | None = None) -> set[str]:
    """实时策略真正会用到的特征集合 —— 供 `signals.build(only=...)` 按需构建

    从 ENTRY_BRANCHES 的全部模式（不只当前默认）收集分支因子，
    再加上 F 被**直接索引**的字段（`m30_cross_dn`）。
    自动推导而非手写：以后改分支、换模式都不会漏字段。
    """
    need: set[str] = set()
    for _mode, v in ENTRY_BRANCHES.items():
        for br in v[0]:
            need.update(br)
    # exit 分支直接索引的字段
    if (P or DEFAULT).get("exit_m30_cross"):
        need.add("m30_cross_dn")
    return need















# ---------------------------------------------------------------------------
# 趋势状态 + 强度（**纯展示层**，不参与任何买卖决策）
#
# 为什么需要：池子是二元的（买/卖/不在），所以任何临界波动都表现为「标签翻来翻去」。
# 而决策实际只在每根 bar 收盘时做一次 —— 看到的"乱"主要来自展示频率（2 分钟）
# 远高于决策频率（30 分钟）。给出连续的趋势强度后，用户能看到"在变强/在变弱"
# 而不是"进来/出去了"，观感抖动从根上消失。
#
# 强度 = 6 个维度等权打分（每项 -1 / 0 / +1），再归一化到 0~100。
# ---------------------------------------------------------------------------
