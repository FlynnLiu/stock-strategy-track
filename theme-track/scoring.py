#!/usr/bin/env python3
"""题材追踪 · 三轴评分、硬闸门与生命周期状态机（纯 Python 标准库，确定性可回放）。

三轴定义：
  A 催化质量（外部信息本身）：权威度 / 增量超预期 / 业绩传导可见度 / 后续催化接力密度 / 新鲜度。
     ⚠️ A 轴绝不读取 A 股板块涨幅或涨跌家数（防止把盘面动量重复计进催化分）。
  B 预期差与定价位置（越高越“没透支”）：事前定价空间 / 本轮涨幅与拥挤 / 开盘与冲高回落透支 / 日历与落地距离。
  C 盘面与资金确认（越高资金越认可）：真超额强度 / 相对全市场量能热度 / 涨停梯队与上涨宽度 / 中军确认 / 收盘位置。

无未来函数铁律：
  - evaluate_theme_asof() 只使用 grid 中 <= end_idx 的 K 线（按收盘价评估用当日 15:00 时间戳）；
  - 催化只使用 publish_time（无时分按 15:00 保守） <= as_of_dt；
  - 日历节点只使用 known_from <= as_of_dt，落地日对齐到「A股首个交易日 on/after 事件日」（节假日顺延）；
  - selfcheck.py 会验证「全量序列截到 end_idx」与「物理截断序列到 end_idx」结果 100% 相等。
"""
from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent

STAGE_L0 = "L0预埋观察"
STAGE_L1 = "L1启动确认"
STAGE_L2 = "L2趋势跟踪"
STAGE_CAL = "日历兑现回避"
STAGE_CROWD = "高位拥挤观望"
STAGE_FADE = "证伪退潮"
STAGE_CHASE = "追高回避"
STAGE_WATCH = "观察未达标"

STAGE_ORDER = [STAGE_L1, STAGE_L0, STAGE_L2, STAGE_CROWD, STAGE_WATCH, STAGE_CAL, STAGE_CHASE, STAGE_FADE]
STAGE_STYLE = {
    STAGE_L1: ("stage-l1", "橙黄底·重点验证窗口"),
    STAGE_L0: ("stage-l0", "浅蓝底·左侧预埋观察"),
    STAGE_L2: ("stage-l2", "浅绿底·主升持有跟踪，不新开埋伏"),
    STAGE_CROWD: ("stage-crowd", "浅紫底·资金仍强但位置拥挤"),
    STAGE_WATCH: ("stage-watch", "白底·信号未齐，继续观察"),
    STAGE_CAL: ("stage-block", "灰红底·日历/落地兑现回避"),
    STAGE_CHASE: ("stage-block", "灰红底·高开/冲高回落透支回避"),
    STAGE_FADE: ("stage-fade", "浅灰底·逻辑或趋势证伪"),
}


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def linmap(x: float | None, xs: list[float], ys: list[float]) -> float:
    """分段线性单调/平台插值，两端截断；x=None 返回中段保守值。"""
    if x is None:
        return float(ys[0]) * 0.5 + float(ys[-1]) * 0.5
    if x <= xs[0]:
        return float(ys[0])
    if x >= xs[-1]:
        return float(ys[-1])
    for i in range(1, len(xs)):
        if x <= xs[i]:
            t = (x - xs[i - 1]) / (xs[i] - xs[i - 1]) if xs[i] != xs[i - 1] else 0.0
            return float(ys[i - 1]) + t * (float(ys[i]) - float(ys[i - 1]))
    return float(ys[-1])


def parse_dt(s: str | None, date_only_hour: int = 15) -> datetime | None:
    """解析时间戳。纯日期字符串默认补 15:00（收盘后可确认、次日开盘才可交易）。"""
    if not s:
        return None
    s = str(s).strip()
    try:
        if len(s) <= 10:
            return datetime.strptime(s[:10], "%Y-%m-%d").replace(hour=date_only_hour)
        if len(s) == 16:
            return datetime.strptime(s, "%Y-%m-%d %H:%M")
        return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return None


# ── A股交易日历（周末 + 法定节假日；读取本模块 data/holidays.json，另内置已知2027元旦兜底）──
_HOLIDAYS_CACHE: set[str] | None = None


def _holiday_set() -> set[str]:
    global _HOLIDAYS_CACHE
    if _HOLIDAYS_CACHE is not None:
        return _HOLIDAYS_CACHE
    s = {"2027-01-01"}
    # 独立运行：本模块自带 data/holidays.json（来自原仓库 daily-track 的同口径副本），不依赖外部模块
    hp = HERE / "data" / "holidays.json"
    if hp.exists():
        try:
            d = json.loads(hp.read_text(encoding="utf-8"))
            for k, v in d.items():
                if isinstance(v, list) and isinstance(k, str) and k.isdigit():
                    for x in v:
                        if isinstance(x, str):
                            s.add(x[:10])
        except Exception:  # noqa: BLE001
            pass
    _HOLIDAYS_CACHE = s
    return s


def is_trading_day(dstr: str) -> bool:
    try:
        d = datetime.strptime(dstr[:10], "%Y-%m-%d").date()
    except Exception:  # noqa: BLE001
        return False
    return d.weekday() < 5 and dstr[:10] not in _holiday_set()


def next_trading_day(dstr: str, include_self: bool = False) -> str:
    d = datetime.strptime(dstr[:10], "%Y-%m-%d").date()
    if not include_self:
        d += timedelta(days=1)
    while not is_trading_day(d.strftime("%Y-%m-%d")):
        d += timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def shift_trading_days(dstr: str, n: int) -> str:
    if n == 0:
        return dstr[:10]
    step = 1 if n > 0 else -1
    d = datetime.strptime(dstr[:10], "%Y-%m-%d").date()
    left = abs(n)
    while left > 0:
        d += timedelta(days=step)
        if is_trading_day(d.strftime("%Y-%m-%d")):
            left -= 1
    return d.strftime("%Y-%m-%d")


def trading_days_between(d1: str, d2: str) -> int:
    """d2 相对 d1 相隔的交易日数（正数表示 d2 在 d1 之后第几个交易日；同一天为0）。"""
    if d1 == d2:
        return 0
    if d1 > d2:
        return -trading_days_between(d2, d1)
    a = datetime.strptime(d1, "%Y-%m-%d").date()
    b = datetime.strptime(d2, "%Y-%m-%d").date()
    cnt = 0
    cur = a
    while cur < b:
        cur += timedelta(days=1)
        if is_trading_day(cur.strftime("%Y-%m-%d")):
            cnt += 1
    return cnt


# ── 序列对齐与自建等权指数（每日等权链式收益；停牌前向填充、新股上市后才计入）──

class BasketView:
    """对齐到基准交易日网格的某个股票篮子视图。所有指标函数只读取 [0..end_idx]。"""

    def __init__(self, stocks_meta: list[dict], bars_map: dict[str, list[dict]],
                 quotes: dict[str, dict], bench_bars: list[dict], end_date: str,
                 pool_filter_codes: set[str] | None = None):
        # 基准网格：<= end_date 的交易日序列（用沪深300日线日期）
        self.grid = [b["date"] for b in bench_bars if b["date"] <= end_date]
        self.end_idx = len(self.grid) - 1
        if self.end_idx < 20:
            raise ValueError(f"K线历史不足（{self.end_idx + 1}根），无法计算20日基准")
        self.bench = [b for b in bench_bars if b["date"] <= end_date]
        self.end_date = end_date
        self.stocks_meta = []
        self.series = []  # 每只股票对齐到 grid 的 dict 列表（含 has_bar 标记）
        self.excluded = []

        for s in stocks_meta:
            code = str(s["code"])
            if pool_filter_codes is not None and code not in pool_filter_codes:
                continue
            q = quotes.get(code)
            nm = (q or {}).get("name") or s.get("name") or code
            if "ST" in str(nm).upper():
                self.excluded.append({"code": code, "name": nm, "reason": "ST/*ST 风险警示自动剔除"})
                continue
            bars = bars_map.get(code) or []
            by_date = {b["date"]: b for b in bars}
            first_i = None
            for i, d in enumerate(self.grid):
                if d in by_date and by_date[d].get("close"):
                    first_i = i
                    break
            if first_i is None:
                self.excluded.append({"code": code, "name": nm, "reason": "回测起点内无行情"})
                continue
            arr = [None] * len(self.grid)
            last_close = None
            lim_rate = 0.20 if code.startswith(("30", "68")) else 0.10
            for i, d in enumerate(self.grid):
                if i < first_i:
                    continue
                b = by_date.get(d)
                qd_match = q and str(q.get("ts", ""))[:10] == d and d == self.grid[-1]
                if b and b.get("close"):
                    c = float(b["close"])
                    op = float(b["open"] or c)
                    hi = float(b["high"] or c)
                    lo = float(b["low"] or c)
                    vol = float(b.get("vol") or 0.0)
                    arr[i] = {"close": c, "open": op, "high": max(hi, c, op), "low": min(lo, c, op),
                              "vol": vol, "traded": vol > 0 or (qd_match and (q.get("amount_yuan") or 0) > 0),
                              "limit_up_px": (q or {}).get("limit_up", 0) if qd_match else 0.0,
                              "is_today_quote": bool(qd_match)}
                    last_close = c
                elif last_close is not None:
                    # 停牌/缺bar：价格前向填充（当日收益0），不计成交量与盘中宽度
                    arr[i] = {"close": last_close, "open": last_close, "high": last_close,
                              "low": last_close, "vol": 0.0, "traded": False,
                              "limit_up_px": 0.0, "is_today_quote": False, "filled": True}
                # 记录涨停判定所需的 lim_rate
            # 预计算每日是否涨停/触板
            lu = [False] * len(self.grid)
            touch = [False] * len(self.grid)
            for i in range(first_i, len(self.grid)):
                a = arr[i]
                if a is None or not a["traded"]:
                    continue
                prev_c = None
                for k in range(i - 1, max(first_i - 1, -1), -1):
                    if arr[k] is not None:
                        prev_c = arr[k]["close"]
                        break
                if not prev_c:
                    continue
                if a["limit_up_px"] and a["limit_up_px"] > 0:
                    lu[i] = a["close"] >= a["limit_up_px"] - 1e-6
                    touch[i] = a["high"] >= a["limit_up_px"] - 1e-6
                else:
                    # 历史日：qfq日涨幅接近涨停阈值 且 收在当日最高价（容差0.3pct覆盖低价股0.01元最小报价）
                    r = a["close"] / prev_c - 1.0
                    lu[i] = (r >= lim_rate - 0.003) and (a["close"] >= a["high"] - 1e-6)
                    touch[i] = (a["high"] / prev_c - 1.0) >= (lim_rate - 0.003)
            self.stocks_meta.append({**s, "name": nm, "first_i": first_i})
            self.series.append({"meta": self.stocks_meta[-1], "arr": arr, "lu": lu, "touch": touch})

        # 预计算每日等权收益与三个层级的等权指数、每日总成交量
        n = len(self.grid)
        self.daily_vol = [0.0] * n
        for i in range(n):
            self.daily_vol[i] = sum(x["arr"][i]["vol"] for x in self.series
                                    if x["arr"][i] is not None and x["arr"][i]["traded"])

        self.idxs = {}
        for key in ("all", "core", "mid"):
            subset = [x for x in self.series
                      if key == "all" or x["meta"]["layer"] == key] if key != "all" else self.series
            vals = [100.0] * n
            rets = [0.0] * n
            started = False
            for i in range(n):
                day_rets = []
                if i >= 1:
                    for x in subset:
                        a0, a1 = x["arr"][i - 1], x["arr"][i]
                        if a0 and a1 and a0["close"] > 0 and a1["close"] > 0:
                            day_rets.append(a1["close"] / a0["close"] - 1.0)
                if day_rets:
                    r = sum(day_rets) / len(day_rets)
                    if not started:
                        started = True
                    rets[i] = r
                    vals[i] = vals[i - 1] * (1.0 + r)
                else:
                    vals[i] = vals[i - 1] if i > 0 else 100.0
            self.idxs[key] = vals

    # ── 基础切片计算（所有循环上界都 <= self.end_idx）──
    def bench_ret(self, n: int, end: int | None = None) -> float | None:
        e = self.end_idx if end is None else end
        if e < n or e >= len(self.bench):
            return None
        c1, c0 = self.bench[e]["close"], self.bench[e - n]["close"]
        return (c1 / c0 - 1.0) if c0 else None

    def idx_ret(self, layer: str, n: int, end: int | None = None) -> float | None:
        e = self.end_idx if end is None else end
        vals = self.idxs[layer]
        if e < n or e < 0:
            return None
        return vals[e] / vals[e - n] - 1.0

    def ma(self, layer: str, n: int) -> float | None:
        e = self.end_idx
        vals = self.idxs[layer]
        if e - n + 1 < 0:
            return None
        seg = vals[e - n + 1:e + 1]
        return sum(seg) / n

    def vol_ratio(self, n_recent: int = 1, layer: str | None = None) -> float | None:
        """最近 n_recent 日均量 / 其前 20 日均量（排除最近窗口本身）。"""
        e = self.end_idx
        base_end = e - n_recent  # 最近窗口 [e-n_recent+1 .. e]
        base_start = base_end - 19
        win_start = e - n_recent + 1
        if base_start < 0:
            return None
        if layer is None:
            v = self.daily_vol
            v_now = sum(v[win_start:e + 1]) / n_recent
            v_base = sum(v[base_start:base_end + 1]) / 20.0
        else:
            codes = {x["meta"]["code"] for x in self.series if x["meta"]["layer"] == layer}
            arr_v = []
            for i in range(base_start, e + 1):
                arr_v.append(sum(x["arr"][i]["vol"] for x in self.series
                                 if x["meta"]["code"] in codes and x["arr"][i] is not None and x["arr"][i]["traded"]))
            off = 0
            v_base = sum(arr_v[0:20]) / 20.0
            v_now = sum(arr_v[20:]) / n_recent
            _ = off
        return v_now / v_base if v_base > 0 else None

    def stock_ret_today(self, x) -> float | None:
        i = self.end_idx
        a, p = x["arr"][i], x["arr"][i - 1]
        if a is None or p is None or not a["traded"] or not p["close"]:
            return None
        return a["close"] / p["close"] - 1.0

    def stock_streak(self, x) -> int:
        i = self.end_idx
        s = 0
        while i >= 0 and s < 20:
            if x["lu"][i]:
                s += 1
                i -= 1
            else:
                break
        return s

    def stock_max_lu_in_window(self, x, win: int = 10) -> int:
        i = self.end_idx
        best = 0
        for e in range(max(0, i - 25), i + 1):
            s = max(0, e - win + 1)
            cnt = sum(1 for k in range(s, e + 1) if x["lu"][k])
            best = max(best, cnt)
        return best


# ── A 轴：外部催化质量（不碰股价）──

def score_axis_A(theme: dict, catalysts_all: list[dict], cal_nodes_all: list[dict],
                 as_of_dt: datetime, eval_date: str) -> dict:
    tid = theme["id"]
    pos, neg = [], []
    for c in catalysts_all:
        if c.get("theme_id") != tid:
            continue
        pdt = parse_dt(c.get("publish_time"), 15)
        if pdt is None or pdt > as_of_dt:
            continue
        age_d = max(0.0, (as_of_dt - pdt).total_seconds() / 86400.0)
        if age_d > 120:  # 超过120天的远古信息不再加权主因
            continue
        if c.get("polarity", 1) > 0:
            pos.append((c, age_d))
        else:
            if age_d <= 30:
                neg.append((c, age_d))

    if pos:
        auth_w = delta_w = trans_w = w_sum = 0.0
        for c, age_d in pos:
            imp = float(c.get("importance", 1.0))
            w = imp * (0.18 + 0.82 * math.exp(-age_d / 14.0))
            ss = c.get("subscores") or {}
            auth_w += float(ss.get("authority", 75)) * w
            delta_w += float(ss.get("delta", 60)) * w
            trans_w += float(ss.get("transmission", 55)) * w
            w_sum += w
        authority = auth_w / w_sum
        delta_base = delta_w / w_sum
        trans_base = trans_w / w_sum
    else:
        authority, delta_base, trans_base = 48.0, 38.0, 42.0

    risk_pen = 0.0
    for c, age_d in neg:
        p = float(c.get("penalty", 5)) * (0.2 + 0.8 * math.exp(-age_d / 10.0)) * (float(c.get("importance", 1)) ** 0.5)
        risk_pen += p
    risk_pen = min(25.0, risk_pen)
    delta_eff = max(8.0, delta_base - risk_pen)
    trans_eff = max(8.0, trans_base - 0.6 * risk_pen)

    # 未来30天已知日历接力节点（仅统计 known_from <= as_of_dt 且在 eval_date 之后才开始的节点）
    n_exact = n_win = n_neg_win = 0
    future_positive_titles = []
    d_end_future = (datetime.strptime(eval_date, "%Y-%m-%d") + timedelta(days=30)).strftime("%Y-%m-%d")
    for n in cal_nodes_all:
        if n.get("theme_id") != tid:
            continue
        kf = parse_dt(n.get("known_from"), 15)
        if kf is None or kf > as_of_dt:
            continue
        sd = n.get("date") or n.get("window_start")
        if not sd or not (eval_date < sd <= d_end_future):
            continue
        pol = n.get("polarity", 1)
        if pol == -1:
            n_neg_win += 1
            continue
        if n.get("date_precision") == "exact":
            n_exact += 1
        else:
            n_win += 1
        future_positive_titles.append(n.get("title", ""))

    cal_node_score = min(95.0, 32.0 + 15.0 * min(n_exact, 3) + 7.0 * min(n_win, 4))
    relay_raw = clamp(0.55 * cal_node_score + 0.45 * float(theme.get("structural_relay", 65)) - min(9.0, 3.0 * n_neg_win), 10, 96)

    # 新鲜度：只看非二次报道的正向催化（重要性>=0.5），避免旧闻重发刷新新鲜度
    fresh_ages = [age_d for c, age_d in pos if (not c.get("is_rehash")) and float(c.get("importance", 1)) >= 0.5]
    min_age = min(fresh_ages) if fresh_ages else 999.0
    freshness = linmap(min_age, [0.0, 0.5, 2.0, 5.0, 12.0, 25.0], [95.0, 90.0, 78.0, 60.0, 38.0, 18.0])

    A = clamp(0.20 * authority + 0.25 * delta_eff + 0.20 * trans_eff + 0.25 * relay_raw + 0.10 * freshness, 5.0, 98.0)
    return {
        "score": round(A, 2),
        "parts": {
            "authority": round(authority, 1), "delta": round(delta_base, 1), "risk_penalty": round(risk_pen, 1),
            "delta_eff": round(delta_eff, 1), "transmission_eff": round(trans_eff, 1),
            "relay": round(relay_raw, 1), "freshness": round(freshness, 1),
        },
        "visible_positive_count": len(pos),
        "future_node_30d": {"exact": n_exact, "window": n_win, "risk_windows": n_neg_win},
        "future_node_titles": future_positive_titles[:5],
        "last_fresh_days": round(min_age, 2) if min_age < 900 else None,
    }


# ── 落地事件定位（B4 与 日历硬闸门/提前止盈共用）──

def find_landing_info(theme: dict, ctx_cfg: dict, cal_nodes_all: list[dict],
                      as_of_dt: datetime, eval_date: str) -> dict | None:
    """找出距离评估日最近的「精确日期日历/落地事件」，并对齐到A股实际交易日（节假日顺延）。"""
    tid = theme["id"]
    candidates = []
    ev_d = ctx_cfg.get("event_date")
    if ev_d:
        kf = parse_dt(ctx_cfg.get("event_known_from"), 15)
        if kf is None or kf <= as_of_dt:
            if ctx_cfg.get("landing_risk") or ctx_cfg.get("event_type") == "known_calendar" or theme.get("event_type") == "known_calendar":
                candidates.append({
                    "date": ev_d, "title": "主题日历/落地事件（见题材详情）",
                    "known_calendar": (ctx_cfg.get("event_type") == "known_calendar") or theme.get("event_type") == "known_calendar",
                    "landing_risk": bool(ctx_cfg.get("landing_risk")),
                    "source": "theme_event",
                })
    for n in cal_nodes_all:
        if n.get("theme_id") != tid or n.get("date_precision") != "exact":
            continue
        if not (n.get("known_calendar") or n.get("landing_risk")):
            continue
        if n.get("polarity", 1) == -1:
            continue
        kf = parse_dt(n.get("known_from"), 15)
        if kf is None or kf > as_of_dt:
            continue
        if n.get("date"):
            candidates.append({
                "date": n["date"], "title": n.get("title", ""), "known_calendar": bool(n.get("known_calendar")),
                "landing_risk": bool(n.get("landing_risk")), "source": n.get("id"),
            })
    if not candidates:
        return None
    best = None
    for c in candidates:
        e_td = next_trading_day(c["date"], include_self=True)
        # 若事件日非A股交易日（如元旦1/1），A股落地冲击发生在顺延后的首个交易日 e_td
        d_rel = trading_days_between(eval_date, e_td)
        if abs(d_rel) > 30:
            continue
        item = {**c, "landing_trade_date": e_td, "trading_days_to_landing": d_rel}
        key = (abs(d_rel), 0 if d_rel >= 0 else 1)
        if best is None or key < best[0]:
            best = (key, item)
    return best[1] if best else None


# ── B 轴：预期差与定价位置 ──

def score_axis_B(bv: BasketView, theme: dict, ctx_cfg: dict, landing: dict | None,
                 catalysts_all: list[dict], as_of_dt: datetime, eval_date: str) -> dict:
    e = bv.end_idx
    wave_start = ctx_cfg["wave_start_date"]
    w_idx = None
    for i, d in enumerate(bv.grid):
        if d >= wave_start:
            w_idx = i
            break
    wave_started = w_idx is not None
    if not wave_started:
        w_idx = e  # 波尚未开始：仅作参考锚，d_idx_from_wave 记为 -1
    base_idx = max(0, (w_idx - 1) if wave_started else (e - 5))
    d_idx_from_wave = max(0, e - w_idx) if wave_started else -1

    # B1 事前10日空间
    if w_idx >= 11 and d_idx_from_wave <= 4:
        pre_end, pre_base = w_idx - 1, w_idx - 11
        b_ret = bv.idxs["all"][pre_end] / bv.idxs["all"][pre_base] - 1.0
        m_ret = bv.bench[pre_end]["close"] / bv.bench[pre_base]["close"] - 1.0
        pre10_ex = b_ret - m_ret
        pre10_kind = "近波启动前10日超额"
    else:
        pre10_ex = (bv.idx_ret("all", 10) or 0.0) - (bv.bench_ret(10) or 0.0)
        pre10_kind = "近10日滚动超额（老波已过观察初期）"
    b1 = linmap(pre10_ex * 100, [-8, -3, 0, 3, 6, 10, 16], [92, 85, 78, 64, 48, 30, 12])

    # B2 本轮起涨后累计超额（含D0）与近5日量能热度
    ret_since_ex = (bv.idxs["all"][e] / bv.idxs["all"][base_idx] - 1.0) - (bv.bench[e]["close"] / bv.bench[base_idx]["close"] - 1.0)
    vr5 = bv.vol_ratio(5) or 1.0
    runup_score = linmap(ret_since_ex * 100, [-5, 0, 4, 8, 15, 25, 40], [92, 86, 75, 60, 38, 20, 10])
    heat_score = linmap(vr5, [1.0, 1.5, 2.2, 3.2, 4.5], [88, 78, 58, 35, 18])
    b2 = 0.65 * runup_score + 0.35 * heat_score

    # B3 开盘透支与冲高回落（若核心催化在今日11:00后才公开，早盘开盘尚未反应，改看日内冲高幅度与回吐）
    gaps, clvs, givebacks, bodies = [], [], [], []
    for x in bv.series:
        i = e
        a, p = x["arr"][i], x["arr"][i - 1]
        if a is None or p is None or not a["traded"] or not p["close"]:
            continue
        gaps.append((a["open"] / p["close"] - 1.0) * 100)
        span = a["high"] - a["low"]
        clvs.append((a["close"] - a["low"]) / span if span > 1e-9 else 0.5)
        givebacks.append(max(0.0, (a["high"] - a["close"]) / p["close"] * 100))
        bodies.append((a["close"] / a["open"] - 1.0) * 100 if a["open"] else 0.0)
    gaps_sorted = sorted(gaps)
    med_gap = gaps_sorted[len(gaps_sorted) // 2] if gaps_sorted else 0.0
    mean_clv = sum(clvs) / len(clvs) if clvs else 0.5
    mean_giveback = sum(givebacks) / len(givebacks) if givebacks else 0.0
    mean_body = sum(bodies) / len(bodies) if bodies else 0.0

    late_intraday_news = False
    for c in catalysts_all:
        if c.get("theme_id") == theme["id"] and c.get("polarity", 1) > 0 and not c.get("is_rehash") and float(c.get("importance", 1)) >= 0.8:
            pdt = parse_dt(c.get("publish_time"), 15)
            if pdt and pdt.strftime("%Y-%m-%d") == eval_date and (pdt.hour > 11 or (pdt.hour == 11 and pdt.minute >= 0)) and pdt <= as_of_dt:
                late_intraday_news = True
    if late_intraday_news:
        gap_base = 74.0
        body_pen = min(20.0, max(0.0, mean_body - 5.0) * 2.5)
        b3 = clamp(gap_base - body_pen - min(28.0, max(0.0, mean_giveback - 1.5) * 4.0), 8.0, 95.0)
    else:
        gap_base = linmap(med_gap, [-2, 0, 1.5, 3, 5, 8], [86, 88, 84, 68, 40, 18])
        give_pen = min(30.0, max(0.0, mean_giveback - 1.2) * 4.5)
        b3 = clamp(gap_base - give_pen, 8.0, 95.0)

    # B4 日历与落地位置
    if landing is None:
        b4 = 62.0
    else:
        d_rel = landing["trading_days_to_landing"]
        if d_rel < 0:
            b4 = linmap(-d_rel, [1, 3, 8, 15, 25], [12, 16, 28, 45, 58])
        elif d_rel == 0:
            b4 = 10.0
        elif landing.get("known_calendar"):
            b4 = linmap(d_rel, [1, 2, 4, 7, 12, 25], [35, 48, 72, 82, 72, 62])
        else:
            b4 = linmap(d_rel, [1, 2, 5, 10], [56, 64, 74, 68])

    B = clamp(0.35 * b1 + 0.35 * b2 + 0.15 * b3 + 0.15 * b4, 5.0, 98.0)
    return {
        "score": round(B, 2),
        "parts": {
            "pre10_ex_pct": round(pre10_ex * 100, 2), "pre10_kind": pre10_kind, "b1": round(b1, 1),
            "wave_ex_pct": round(ret_since_ex * 100, 2), "vr5": round(vr5, 2), "b2": round(b2, 1),
            "median_open_gap_pct": round(med_gap, 2), "mean_clv": round(mean_clv, 3),
            "mean_giveback_pct": round(mean_giveback, 2), "b3": round(b3, 1), "b4": round(b4, 1),
            "late_intraday_news": late_intraday_news,
        },
        "wave": {
            "wave_start_date": wave_start, "wave_start_trade_date": bv.grid[w_idx], "wave_started": wave_started,
            "d_idx_from_wave": d_idx_from_wave, "wave_day_label": (f"D{d_idx_from_wave}" if wave_started else "未启动"),
            "base_date": bv.grid[base_idx], "base_close_idx": round(bv.idxs["all"][base_idx], 4),
            "ret_since_wave_ex_pct": round(ret_since_ex * 100, 2),
            "ret_since_wave_pct": round((bv.idxs["all"][e] / bv.idxs["all"][base_idx] - 1.0) * 100, 2),
            "bench_since_wave_pct": round((bv.bench[e]["close"] / bv.bench[base_idx]["close"] - 1.0) * 100, 2),
        },
    }


# ── C 轴：盘面与资金确认（纯K线/报价可复算子项）──

def score_axis_C(bv: BasketView) -> dict:
    e = bv.end_idx
    today_ret = bv.idx_ret("all", 1) or 0.0
    bench_today = bv.bench_ret(1) or 0.0
    today_ex = today_ret - bench_today
    ret5_ex = (bv.idx_ret("all", 5) or 0.0) - (bv.bench_ret(5) or 0.0)
    ret20_ex = (bv.idx_ret("all", 20) or 0.0) - (bv.bench_ret(20) or 0.0)

    # 相对全市场量能热度：篮子量比 / 沪深300量比（衡量资金是否向该方向集中）
    vr1 = bv.vol_ratio(1) or 1.0
    vr5 = bv.vol_ratio(5) or 1.0
    bvr1 = None
    if e >= 20:
        vb = sum(bv.bench[k]["vol"] for k in range(e - 20, e))
        vb_now = sum(bv.bench[k]["vol"] for k in range(e - 20, e + 1)) / 21.0
        bvr1 = (bv.bench[e]["vol"] / (sum(bv.bench[k]["vol"] for k in range(e - 20, e)) / 20.0)) if vb > 0 else 1.0
        _ = vb_now
    bvr1 = bvr1 or 1.0
    rel_vol1 = vr1 / max(0.3, bvr1)
    rel_vol5 = vr5 / max(0.3, bvr1)

    # 上涨宽度、涨停梯队、炸板率、连板高度
    rets_t, n_lu, n_touch, max_streak, max_lu10 = [], 0, 0, 0, 0
    mid_rets, mid_ex5, core_rets = [], [], []
    clvs = []
    for x in bv.series:
        a = x["arr"][e]
        r = bv.stock_ret_today(x)
        if r is not None:
            rets_t.append(r)
            sp = a["high"] - a["low"]
            clvs.append((a["close"] - a["low"]) / sp if sp > 1e-9 else 0.5)
        if x["meta"]["layer"] == "core" and r is not None:
            core_rets.append(r)
        if x["meta"]["layer"] == "mid":
            mr5 = None
            # 中军个股近5日收益（用个股自身收盘价，避免组合层混淆）
            if e >= 5 and a and a["close"]:
                # 找5个交易日前收盘
                c0 = bv.idxs  # 占位不用
                _ = c0
            if r is not None:
                mid_rets.append(r)
        if x["lu"][e]:
            n_lu += 1
        if x["touch"][e]:
            n_touch += 1
        max_streak = max(max_streak, bv.stock_streak(x))
        max_lu10 = max(max_lu10, bv.stock_max_lu_in_window(x, 10))

    # 中军层独立序列
    mid_today_ex = (bv.idx_ret("mid", 1) or 0.0) - bench_today
    mid_ret5_ex = (bv.idx_ret("mid", 5) or 0.0) - (bv.bench_ret(5) or 0.0)
    mid_vr = bv.vol_ratio(1, "mid") or 1.0
    core_today_ret = (sum(core_rets) / len(core_rets)) if core_rets else (today_ret)

    up_pct = (sum(1 for r in rets_t if r > 0) / len(rets_t) * 100) if rets_t else 50.0
    strong_pct = (sum(1 for r in rets_t if r >= 0.05) / len(rets_t) * 100) if rets_t else 0.0
    broken_rate = ((n_touch - n_lu) / n_touch) if n_touch > 0 else 0.0
    mean_clv = sum(clvs) / len(clvs) if clvs else 0.5

    c1 = (0.40 * linmap(today_ex * 100, [-2, 0, 2, 5, 8], [10, 38, 65, 88, 96])
          + 0.35 * linmap(ret5_ex * 100, [-5, 0, 5, 12, 20], [15, 40, 65, 86, 95])
          + 0.25 * linmap(ret20_ex * 100, [-10, 0, 8, 20, 35], [15, 40, 62, 85, 94]))

    c2 = (0.65 * linmap(rel_vol1, [0.5, 0.8, 1.15, 1.6, 2.4, 3.5], [15, 30, 58, 80, 92, 78])
          + 0.35 * linmap(rel_vol5, [0.5, 0.8, 1.15, 1.6, 2.4, 3.5], [15, 30, 58, 80, 92, 78]))

    breadth_part = (0.6 * linmap(up_pct, [25, 45, 65, 85, 100], [15, 35, 60, 82, 95])
                    + 0.4 * linmap(strong_pct, [0, 10, 25, 45, 70], [15, 35, 60, 82, 95]))
    ladder_part = linmap(min(max_streak, 6) + 0.30 * min(n_lu, 12) + 0.12 * min(max_lu10, 10),
                         [0, 1.5, 4, 8, 14], [20, 38, 62, 82, 95])
    pen_broken = linmap(broken_rate, [0.15, 0.35, 0.55, 0.80], [0, 4, 14, 26]) if n_touch > 0 else 0.0
    c3 = clamp(0.55 * breadth_part + 0.45 * ladder_part - pen_broken, 5, 98)

    c4 = (0.35 * linmap(mid_today_ex * 100, [-3, 0, 2, 5, 8], [12, 38, 65, 88, 95])
          + 0.35 * linmap(mid_ret5_ex * 100, [-6, 0, 4, 10, 18], [12, 38, 62, 85, 94])
          + 0.30 * linmap(mid_vr, [0.6, 1.0, 1.4, 2.2, 3.5], [20, 42, 68, 88, 90]))
    mid_divergence = (mid_today_ex < 0 and core_today_ret * 100 > 4.0)
    if mid_divergence:
        c4 = min(c4, 45.0)

    ma5, ma20 = bv.ma("all", 5), bv.ma("all", 20)
    ma10 = bv.ma("all", 10)
    above_trend = (ma5 is not None and ma20 is not None and bv.idxs["all"][e] > ma5 and ma5 > ma20)
    c5 = clamp(linmap(mean_clv, [0.15, 0.35, 0.55, 0.80], [15, 38, 62, 90]) + (10.0 if above_trend else 0.0), 5, 98)

    C = clamp(0.25 * c1 + 0.20 * c2 + 0.25 * c3 + 0.20 * c4 + 0.10 * c5, 5.0, 99.0)
    return {
        "score": round(C, 2),
        "parts": {"c1_excess": round(c1, 1), "c2_rel_vol": round(c2, 1), "c3_breadth_ladder": round(c3, 1),
                  "c4_mid_army": round(c4, 1), "c5_close_pos": round(c5, 1)},
        "stats": {
            "today_ret_pct": round(today_ret * 100, 2), "bench_today_pct": round(bench_today * 100, 2),
            "today_ex_pct": round(today_ex * 100, 2), "ret5_ex_pct": round(ret5_ex * 100, 2),
            "ret20_ex_pct": round(ret20_ex * 100, 2),
            "vol_ratio_1d": round(vr1, 2), "vol_ratio_5d": round(vr5, 2),
            "bench_vol_ratio_1d": round(bvr1, 2), "rel_vol_heat": round(rel_vol1, 2),
            "up_count": sum(1 for r in rets_t if r > 0), "down_count": sum(1 for r in rets_t if r < 0),
            "flat_count": sum(1 for r in rets_t if r == 0), "n_traded": len(rets_t), "n_pool": len(bv.series),
            "up_pct": round(up_pct, 1), "strong_pct": round(strong_pct, 1),
            "n_limit_up": n_lu, "n_touched_limit": n_touch, "broken_rate_pct": round(broken_rate * 100, 1),
            "max_streak": max_streak, "max_lu_in_10d": max_lu10,
            "mid_today_ret_pct": round((bv.idx_ret("mid", 1) or 0.0) * 100, 2),
            "mid_today_ex_pct": round(mid_today_ex * 100, 2), "mid_5d_ex_pct": round(mid_ret5_ex * 100, 2),
            "mid_vol_ratio": round(mid_vr, 2), "core_today_ret_pct": round(core_today_ret * 100, 2),
            "mid_divergence": mid_divergence, "mean_clv": round(mean_clv, 3),
            "ma5": round(ma5, 2) if ma5 else None, "ma20": round(ma20, 2) if ma20 else None,
            "ma10": round(ma10, 2) if ma10 else None,
            "above_ma_trend": above_trend, "index_last": round(bv.idxs["all"][e], 2),
        },
    }


# ── 综合评分 + 硬闸门 + 生命周期 ──

def holding_exit_reasons_from_parts(gate_codes: set[str], st: dict, C_s: float, B_s: float,
                                   risk_pen: float, ret2_ex_pct: float | None = None,
                                   pos_ret_pct: float | None = None,
                                   upgraded_trend: bool = True) -> list[str]:
    """持仓退出统一判定（左侧 L0 未升级仓 vs 已确认趋势仓 分开止损，避免自相矛盾地把左侧埋伏洗在起涨前）。

    左侧 L0 仓特征：买入时本来就在 MA10/MA20 下方或附近、C<40，若用趋势 MA10/C40 止损必在发酵期被洗出。
    因此左侧未升级仓只看：日历落地 / 逻辑证伪 / 风险催化密集转弱 / 绝对浮亏超8%硬止损；
    一旦阶段升级为 L1/L2（upgraded_trend=True），切换为右侧趋势跟踪止损。
    """
    ex = []
    if "calendar_landing" in gate_codes:
        ex.append("日历/政策落地兑现期：按日历纪律退出")
    if "falsified" in gate_codes:
        ex.append("逻辑/趋势证伪：跌破MA20且缩量跑输基准")
    if upgraded_trend:
        r2 = ret2_ex_pct if ret2_ex_pct is not None else st.get("ret2_ex_pct", 0.0)
        if st.get("ma5") and st["index_last"] < st["ma5"] and r2 <= -4.0:
            ex.append(f"连续走弱：近2日超额 {r2:+.2f}% 且收盘跌破MA5")
        if st.get("ma10") and st["index_last"] < st["ma10"] and C_s < 40.0 and st["index_last"] < st["ma5"]:
            ex.append(f"趋势破坏：收盘低于MA10（{st['ma10']}）且 C={C_s:.1f}<40")
        if B_s < 26.0 and C_s < 45.0 and st["today_ex_pct"] < -2.0:
            ex.append(f"拥挤退潮：B={B_s:.1f}<26 且 C={C_s:.1f}<45，当日超额 {st['today_ex_pct']:+.2f}%")
        if risk_pen >= 14.0 and st["today_ex_pct"] < 0:
            ex.append(f"负向风险催化密集（风险扣分 {risk_pen:.1f}）且当日超额转负")
    else:
        # 左侧未升级仓：只有逻辑风险或绝对硬止损才割，不被均线纠缠洗出
        if risk_pen >= 14.0 and st["today_ex_pct"] < 0:
            ex.append(f"左侧仓风险催化证伪（风险扣分 {risk_pen:.1f}）且当日超额转负")
        if pos_ret_pct is not None and pos_ret_pct <= -8.0:
            ex.append(f"左侧仓绝对止损：相对买入净值浮亏 {pos_ret_pct:.2f}% ≤ -8%")
    return ex



def evaluate_basket(bv: BasketView, theme: dict, ctx_cfg: dict, as_of: str,
                    catalysts_all: list[dict], cal_nodes_all: list[dict],
                    ths_primary: dict | None = None) -> dict:
    eval_date = bv.end_date
    as_of_dt = parse_dt(as_of, 15) or datetime.strptime(eval_date, "%Y-%m-%d").replace(hour=15)
    landing = find_landing_info(theme, ctx_cfg, cal_nodes_all, as_of_dt, eval_date)

    A = score_axis_A(theme, catalysts_all, cal_nodes_all, as_of_dt, eval_date)
    B = score_axis_B(bv, theme, ctx_cfg, landing, catalysts_all, as_of_dt, eval_date)
    C = score_axis_C(bv)

    # 补充个股展示指标（当前 bar）
    stock_rows = []
    for x in bv.series:
        s = x["meta"]
        a, p = x["arr"][bv.end_idx], x["arr"][bv.end_idx - 1]
        if a is None or p is None:
            continue
        ret5 = None
        if bv.end_idx >= 5:
            c5 = None
            for k in range(bv.end_idx - 5, -1, -1):
                if x["arr"][k] is not None:
                    c5 = x["arr"][k]["close"]
                    break
            if c5:
                ret5 = (a["close"] / c5 - 1.0) * 100
        q = (a.get("limit_up_px") or 0)
        stock_rows.append({
            "code": s["code"], "name": s["name"], "layer": s["layer"], "purity": s["purity"], "reason": s["reason"],
            "close": round(a["close"], 3), "chg_pct": round(((a["close"] / p["close"]) - 1.0) * 100, 2) if p["close"] else 0.0,
            "ret5_pct": round(ret5, 2) if ret5 is not None else None,
            "is_limit_up": bool(x["lu"][bv.end_idx]), "streak": bv.stock_streak(x),
            "vol": round(a["vol"], 1), "traded": a["traded"], "open_gap_pct": round((a["open"] / p["close"] - 1.0) * 100, 2) if p["close"] else None,
            "amount_yi_today": round(a["vol"] * 100 * a["close"] / 1e8, 2),
            "high_gain_pct": round((a["high"] / p["close"] - 1.0) * 100, 2) if p["close"] else None,
            "is_today_quote": a["is_today_quote"],
        })

    A_s, B_s, C_s = A["score"], B["score"], C["score"]
    wv = B["wave"]
    st = C["stats"]
    total_score = round(0.35 * A_s + 0.30 * B_s + 0.35 * C_s, 1)
    sweet_score = round(math.sqrt(max(0.0, B_s) * max(0.0, C_s)) * (0.55 + 0.45 * A_s / 100.0), 1)

    gates = []
    stage = STAGE_WATCH
    grade = "观察"
    gate_capped = False

    # 1) 日历落地闸门：A股落地交易日起（含当日）后8个交易日禁新开追高
    d_land = landing["trading_days_to_landing"] if landing else None
    if landing and landing.get("landing_risk") and d_land is not None and -8 <= d_land <= 0:
        gates.append({
            "code": "calendar_landing", "name": "日历/政策落地兑现闸门",
            "reason": f"{landing['title']} 对应A股落地交易日为 {landing['landing_trade_date']}（当前相对落地交易日 {d_land:+d} 个交易日），预期由发酵转入兑现期，禁止按事件追高新开仓。",
        })
        stage = STAGE_CAL
        grade = "禁追/规避兑现窗"
        gate_capped = True

    # 2) 高开低走/冲高回吐透支闸门
    if stage != STAGE_CAL and st["mean_clv"] < 0.40 and C_s < 72:
        # 条件A：中位高开>=4%且收在日内区间下半部（典型隔夜消息竞价透支）
        if B["parts"]["median_open_gap_pct"] >= 4.0 and st["today_ex_pct"] < 2.5:
            gates.append({
                "code": "open_overdraft", "name": "高开低走透支闸门",
                "reason": f"篮子今日开盘涨幅中位数 +{B['parts']['median_open_gap_pct']:.2f}%，但收盘位置仅处于日内区间 {st['mean_clv']*100:.0f}% 分位、超额 {st['today_ex_pct']:+.2f}%，典型利好竞价一次性透支。",
            })
            stage = STAGE_CHASE
            grade = "高开低走·禁追高"
            gate_capped = True
        elif B["parts"]["mean_giveback_pct"] >= 4.5 and st["today_ex_pct"] <= 1.0:
            gates.append({
                "code": "fade_intraday", "name": "冲高回吐闸门",
                "reason": f"篮子平均日内最高到收盘回吐 {B['parts']['mean_giveback_pct']:.2f}%，收盘仅处于区间 {st['mean_clv']*100:.0f}% 位置，追高资金当日被套，接力意愿不足。",
            })
            stage = STAGE_CHASE
            grade = "冲高回落·禁追高"
            gate_capped = True

    # 3) 逻辑/趋势证伪闸门（仅在非日历主闸门时判）
    if stage not in (STAGE_CAL, STAGE_CHASE):
        falsified = theme.get("falsified_reason")
        ma20 = st["ma20"]
        trend_broken = (ma20 is not None and st["index_last"] < ma20
                        and wv["ret_since_wave_ex_pct"] < -3.0 and st["vol_ratio_5d"] < 0.85
                        and wv["d_idx_from_wave"] >= 3)
        if falsified or trend_broken:
            gates.append({
                "code": "falsified", "name": "逻辑/趋势证伪",
                "reason": falsified or f"自建指数跌破MA20（{st['index_last']} < {ma20}），本轮相对沪深300超额 {wv['ret_since_wave_ex_pct']:+.2f}% 且近5日量能缩至 {st['vol_ratio_5d']:.2f} 倍。",
            })
            stage = STAGE_FADE
            grade = "退出/回避"

    # 4) 正常生命周期判定
    if not gate_capped and stage not in (STAGE_FADE,):
        d_w = wv["d_idx_from_wave"]
        ret_wave_ex = wv["ret_since_wave_ex_pct"]
        future_pos_nodes = A["future_node_30d"]["exact"] + A["future_node_30d"]["window"]
        has_soon_node = False
        for t_node in []:
            _ = t_node
        # 未来15个自然日内有正面节点（用已有A统计推算不足时结合 calendar 精确检查）
        d15_end = (datetime.strptime(eval_date, "%Y-%m-%d") + timedelta(days=15)).strftime("%Y-%m-%d")
        for n in cal_nodes_all:
            if n.get("theme_id") == theme["id"] and n.get("polarity", 1) > 0:
                sd = n.get("date") or n.get("window_start")
                kf = parse_dt(n.get("known_from"), 15)
                if sd and eval_date < sd <= d15_end and kf and kf <= as_of_dt:
                    has_soon_node = True
                    break

        # 高潮拥挤否决 L1：预期差很低 且 本轮相对超额已大或5日暴涨
        crowd_block = (B_s < 36.0 and (ret_wave_ex >= 8.0 or st["ret5_ex_pct"] >= 10.0)) or (B_s < 26.0)

        l2_cond = (wv.get("wave_started", True) and (
            (d_w >= 5 and ret_wave_ex >= 7.0 and st["ma5"] and st["index_last"] >= st["ma5"])
            or (d_w >= 3 and st["max_streak"] >= 4 and ret_wave_ex >= 10.0)))
        if l2_cond:
            stage = STAGE_L2
            if B_s < 34.0:
                grade = "趋势后段·拥挤（持有跟踪/不新开埋伏）"
            else:
                grade = "趋势进行中（不追高，等分歧回踩）"
        elif crowd_block and C_s >= 52.0:
            stage = STAGE_CROWD
            grade = "资金仍热但预期差不足（不追新仓）"
        elif wv.get("wave_started", True) and 0 <= d_w <= 4 and C_s >= 60.0 and B_s >= 35.0:
            stage = STAGE_L1
            if B_s >= 48.0 and C_s >= 64.0 and A_s >= 62.0 and d_land != 0 and not (d_land is not None and d_land <= 1):
                grade = "甜点位（预期差+资金共振）"
            elif C_s >= 75.0 and B_s < 48.0:
                grade = "右侧强确认·追高性价比一般"
            else:
                grade = "初步确认（仍需次日承接验证）"
        elif B_s >= 58.0 and C_s < 62.0 and (has_soon_node or (0 <= d_w <= 1)):
            stage = STAGE_L0
            grade = "左侧预埋观察（小仓/等放量确认）" if C_s >= 38.0 else "只观察不下手（盘面未企稳）"
        else:
            stage = STAGE_WATCH
            grade = "三轴未共振（继续观察）"

    # 5) 已消耗日历事件锁：硬闸门（落地后8个交易日）过去以后，若事件后仍无新的非二次报道正向催化，
    #    禁止旧消息反复触发 L0/L1 买入（例如航展闭幕后两周B4回升，不能因旧开幕消息再触发埋伏）。
    if not gate_capped and stage not in (STAGE_FADE,) and landing and d_land is not None and d_land < -8:
        land_cut = datetime.strptime(landing["date"][:10] + " 15:00", "%Y-%m-%d %H:%M")
        fresh_after = False
        for c in catalysts_all:
            if c.get("theme_id") != theme["id"] or c.get("polarity", 1) <= 0 or c.get("is_rehash"):
                continue
            if float(c.get("importance", 1)) < 0.5:
                continue
            pdt = parse_dt(c.get("publish_time"), 15)
            if pdt and land_cut <= pdt <= as_of_dt:
                fresh_after = True
                break
        if not fresh_after:
            gates.append({
                "code": "calendar_consumed", "name": "旧日历事件已消耗（软阻断）",
                "reason": f"{landing['title']} 已于 {landing['date']}（A股落地交易日 {landing['landing_trade_date']}）落地超过8个交易日，且落地后未出现新的非二次报道正向催化，不因B4回升而重新开仓。",
            })
            if stage in (STAGE_L0, STAGE_L1):
                stage = STAGE_WATCH
                grade = "旧日历事件已兑现·缺新催化接力"
                sweet_score = min(sweet_score, 32.0)

    # 节假日/临落地提示（硬闸门之外的风险徽章）
    warnings = []
    if landing and landing.get("known_calendar") and 1 <= (d_land or 99) <= 8 and not gate_capped:
        warnings.append(f"已知日历临近：{landing['title']} 对应A股落地日 {landing['landing_trade_date']}（还有 {d_land} 个交易日）。展前博弈属已知日历交易，须严格在落地日前了结，不与趋势埋伏混同。")
    if landing and landing.get("landing_risk") and 1 <= (d_land or 99) <= 2:
        warnings.append(f"距落地交易日（{landing['landing_trade_date']}）仅 {d_land} 个交易日：事件生效在周末/元旦假期内，A股节后首日才集中定价，谨防高开后兑现。")
    if st["mid_divergence"]:
        warnings.append(f"中军背离：弹性核心今日均涨 {st['core_today_ret_pct']:+.2f}%，但中军相对超额 {st['mid_today_ex_pct']:+.2f}%（大市值机构资金未同步跟进）。")
    if st["n_limit_up"] > 0 and st["max_streak"] >= 3:
        warnings.append(f"情绪梯队较高：最高 {st['max_streak']} 连板，涨停 {st['n_limit_up']} 只（炸板率 {st['broken_rate_pct']:.1f}%），次日重点看分歧承接而非竞价追高。")
    if theme.get("risk_flags") and not gate_capped:
        # 取最重要的一条资金/风险事实放提示栏（完整风险在详情区展示）
        pass
    if C_s >= 60.0 and A["parts"]["transmission_eff"] < 58.0:
        warnings.append(f"盘面强但业绩传导偏弱（transmission {A['parts']['transmission_eff']:.0f}）：上涨更多由预期/情绪驱动，需防财报或标准节点证伪。")

    gate_codes = {g["code"] for g in gates}
    if gate_capped:
        sweet_score = min(sweet_score, 18.0 if stage != STAGE_WATCH else 22.0)
        total_score = min(total_score, 38.0 if stage == STAGE_CAL else 42.0)
    elif stage == STAGE_CROWD:
        sweet_score = min(sweet_score, 45.0)
    elif stage == STAGE_L0 and grade.startswith("只观察不下手"):
        sweet_score = min(sweet_score, 40.0)

    # 未来可交易时点提示：若最新行情已是今天15:00之后收盘，次日开盘才是最早可执行时点
    next_td = next_trading_day(eval_date)
    # 次日（下一交易日）提示（硬闸门之外的风险徽章之后统一计算）
    # 分离「禁买闸门」与「持仓卖出触发」：单日冲高回落/高开低走阻止新开追高，但不在强催化第一波良性分歧里次日开盘立刻割肉。
    hard_block_codes = {"calendar_landing", "open_overdraft", "fade_intraday", "falsified"}
    no_new_buy = bool(gate_codes & hard_block_codes) or stage in (STAGE_CROWD, STAGE_WATCH, STAGE_FADE, STAGE_CAL, STAGE_CHASE) or (stage == STAGE_L0 and grade.startswith("只观察不下手"))
    st['ret2_ex_pct'] = round(((bv.idx_ret('all', 2) or 0.0) - (bv.bench_ret(2) or 0.0)) * 100, 2)
    exit_reasons = holding_exit_reasons_from_parts(
        gate_codes, st, C_s, B_s, A["parts"]["risk_penalty"], st['ret2_ex_pct'], None, True
    )
    if exit_reasons:
        holding_action = "次日开盘退出"
    elif stage in (STAGE_L0, STAGE_L1) and not no_new_buy:
        holding_action = "新开观察区·已持可持"
    elif stage == STAGE_L2:
        holding_action = "趋势跟踪持有（不新开追高）"
    else:
        holding_action = "观望（不新开仓）"

    entry_timing = {
        "data_date": eval_date,
        "next_trade_date": next_td,
        "earliest_entry_label": f"{next_td} 开盘（按下一交易日开盘价，不假设能买在 {eval_date} 收盘价）",
        "ths_reference": ths_primary,
    }

    # 当日情绪与中军摘要曲线（供详情图绘制，只包含 <= end_idx 的数据）
    series_chart = _build_chart_series(bv, landing)

    return {
        "theme_id": theme["id"], "name": theme["name"], "short_name": theme.get("short_name", theme["name"]),
        "archetype": theme.get("archetype", ""), "as_of": as_of, "eval_date": eval_date,
        "A": A, "B": B, "C": C,
        "total_score": total_score, "sweet_score": sweet_score,
        "stage": stage, "grade": grade, "stage_style": STAGE_STYLE.get(stage, ("stage-watch", ""))[0],
        "gates": gates, "gate_codes": sorted(gate_codes), "no_new_buy": no_new_buy,
        "holding_action": holding_action, "exit_reasons": exit_reasons,
        "index_level": round(bv.idxs["all"][bv.end_idx], 6),
        "warnings": warnings,
        "entry_timing": entry_timing,
        "landing": landing,
        "chart_series": series_chart,
        "stock_rows": stock_rows,
        "excluded_stocks": bv.excluded,
    }


def _build_chart_series(bv: BasketView, landing: dict | None) -> dict:
    """自建篮子相对沪深300的区间归一化净值曲线（最近120个交易日）与超额收益曲线。"""
    e = bv.end_idx
    s_idx = max(0, e - 119)
    base_all = bv.idxs["all"][s_idx]
    base_mid = bv.idxs["mid"][s_idx]
    base_b = bv.bench[s_idx]["close"]
    dates, norm_all, norm_mid, excess_pct, vol_sum = [], [], [], [], []
    for i in range(s_idx, e + 1):
        dates.append(bv.grid[i])
        va = bv.idxs["all"][i] / base_all * 100.0
        vm = bv.idxs["mid"][i] / base_mid * 100.0
        vb = bv.bench[i]["close"] / base_b * 100.0
        norm_all.append(round(va, 2))
        norm_mid.append(round(vm, 2))
        excess_pct.append(round(va - vb, 2))
        vol_sum.append(round(bv.daily_vol[i], 1))
    return {"dates": dates, "basket": norm_all, "mid_army": norm_mid, "excess_pct": excess_pct, "vol_hand": vol_sum}


def load_reference_data() -> tuple[list[dict], list[dict], list[dict], dict]:
    themes = json.loads((HERE / "themes.json").read_text(encoding="utf-8"))["themes"]
    cats = json.loads((HERE / "catalysts.json").read_text(encoding="utf-8"))["catalysts"]
    cals = json.loads((HERE / "calendar.json").read_text(encoding="utf-8"))["nodes"]
    cases = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))["cases"]
    return themes, cats, cals, cases


def make_basket_view_for_theme(theme: dict, bars_map: dict, quotes: dict,
                               bench_bars: list[dict], end_date: str) -> BasketView:
    return BasketView(theme["stocks"], bars_map, quotes, bench_bars, end_date)


def make_ctx_cfg_for_theme(theme: dict) -> dict:
    return {
        "wave_start_date": theme["wave_start_date"],
        "event_date": theme.get("event_date"),
        "landing_risk": bool(theme.get("landing_risk")),
        "event_type": theme.get("event_type"),
        "event_known_from": theme.get("event_known_from"),
    }


def make_basket_view_for_case(case: dict, theme: dict, bars_map: dict, quotes: dict,
                              bench_bars: list[dict], end_date: str) -> BasketView:
    tmap = {s["code"]: s for s in theme["stocks"]}
    tmap.update(case.get("extra_stock_meta") or {})
    if case.get("stock_codes"):
        pool_codes = set(str(c) for c in case["stock_codes"])
        stocks = [tmap[c] for c in case["stock_codes"] if c in tmap]
    else:
        pool_codes = None
        stocks = theme["stocks"]
    return BasketView(stocks, bars_map, quotes, bench_bars, end_date, pool_filter_codes=pool_codes)


def make_ctx_cfg_for_case(case: dict) -> dict:
    return {
        "wave_start_date": case["wave_start_date"],
        "event_date": case.get("event_date"),
        "landing_risk": bool(case.get("landing_risk")),
        "event_type": "known_calendar" if case.get("event_date") and case.get("landing_risk") and case["theme_id"] == "airshow" else "case_event",
        "event_known_from": case.get("event_known_from"),
    }
