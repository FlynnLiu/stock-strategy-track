#!/usr/bin/env python3
"""stock-detail · 指标详情页数据（daily-track 8777 与 point-track 8775 共用）

为什么单独放一个共享模块：
  · 日内追踪（6 只 ETF）与波段追踪（39 只个股）都要给详情页供数，但两边的
    service.py 不能互相 import（CONVENTIONS 三·2：同名模块 / sys.path 撞车）。
    所以由两个 service.py 按路径 importlib 加载本文件，只传「自己的标的表 + 刷新节奏」。
  · 数据直接来自腾讯（与两个模块同一数据源）：
      - 分时：ifzq.gtimg.cn/appstock/app/minute/query（含累计成交量/额 → 算分时均价）
      - 日线：ifzq.gtimg.cn/appstock/app/fqkline/get?param=...,day,,,520,qfq（前复权）
      - 快照：qt.gtimg.cn/q=（现价/昨收/开高低/涨跌幅）
  · 指标在服务端一次算完再下发：BOLLB / WIDTH / WR / WRMA / BIAS 与 B / S / 破 信号，
    必须与通达信公式逐行一致（见 _calc_indicators），前端只负责画图。

⚠️ 2026-12-29 新增。腾讯字段口径已实测：
   分时每条 "HHMM price 累计量(手) 累计额(元)"，均价 = 累计额 ÷ (累计量×100)；
   日线 520 根（够 MA250 预热 + 近半年约 122 根显示），前复权；
   快照字段：3 现价 4 昨收 5 开盘 6 量(手) 30 时间 32 涨跌幅% 33 高 34 低 37 额(万)。
"""
from __future__ import annotations

import math
import threading
import time
from datetime import datetime, timedelta

import requests

# 数据源（与 daily-track/get-data/tx_api.py 同款：多域回退，避免 web 前缀被 WAF）
_KLINE_HOSTS = [
    "https://ifzq.gtimg.cn",
    "https://web.ifzq.gtimg.cn",
    "https://proxy.finance.qq.com/ifzqgtimg",
]
_KLINE_PATH = "/appstock/app/fqkline/get"
_MINUTE_URL = "https://ifzq.gtimg.cn/appstock/app/minute/query"
_QUOTE_URL = "https://qt.gtimg.cn/q="

_S = requests.Session()
_S.trust_env = False
_S.headers.update({
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Referer": "https://gu.qq.com/",
})

# 服务端短缓存：防止同一页面快速重绘/多标签同时打开反复打腾讯；手动刷新 force=1 绕过
_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_LOCK = threading.Lock()
TTL_SEC = 45
DAILY_COUNT = 520          # ≈ 2 年交易日；MA250 预热 250 根后仍有 270 根可用，显示窗口取近半年
DISP_MONTHS = 6            # 「近半年 K 线」按自然月回看 6 个月（约 122 个交易日）


def secid(code: str) -> str:
    """6 位代码 → 腾讯 secid（与 tx_api.secid 同口径，5 开头沪市 ETF 归 sh）。"""
    c = str(code).zfill(6)
    if c[0] in ("5", "6", "9"):
        return "sh" + c
    if c[0] in ("4", "8") or c.startswith("920"):
        return "bj" + c
    return "sz" + c


# ---------------------------------------------------------------------------
# 抓数
# ---------------------------------------------------------------------------
def _fetch_quote(sid: str) -> dict:
    r = _S.get(_QUOTE_URL + sid, timeout=12)
    r.encoding = "gbk"
    body = r.text.strip()
    if "=" not in body:
        raise RuntimeError("quote empty")
    f = body.split("=", 1)[1].strip().strip(';"').split("~")
    if len(f) < 46 or not f[1]:
        raise RuntimeError("quote fields invalid")

    def num(i):
        try:
            return float(f[i])
        except (ValueError, IndexError, TypeError):
            return None

    ts = str(f[30] or "")
    t_pretty = (f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]} {ts[8:10]}:{ts[10:12]}:{ts[12:14]}"
                if len(ts) >= 14 else "")
    return {
        "name": f[1].replace(" ", ""),
        "price": num(3), "prev_close": num(4), "open": num(5),
        "high": num(33), "low": num(34), "chg": num(32),
        "volume": num(6), "amount_wan": num(37), "turnover": num(38),
        "time": t_pretty,
    }


def _fetch_minute(sid: str) -> dict:
    """分时（当日）。返回 {date, t[], p[], avg[], last_time}，只保留连续竞价 09:30–11:30 / 13:00–15:00。"""
    r = _S.get(_MINUTE_URL, params={"code": sid}, timeout=12)
    d = r.json()
    node = ((d.get("data") or {}).get(sid) or {}).get("data") or {}
    rows = node.get("data") or []
    date_raw = str(node.get("date") or "")
    date = (f"{date_raw[0:4]}-{date_raw[4:6]}-{date_raw[6:8]}"
            if len(date_raw) >= 8 else "")
    ts, ps, avgs = [], [], []
    for line in rows:
        parts = str(line).split()
        if len(parts) < 4:
            continue
        hhmm = parts[0]
        if not (("0930" <= hhmm <= "1130") or ("1300" <= hhmm <= "1500")):
            continue                      # 剔除盘后固定价格（1506~1530）等非连续竞价点
        try:
            price = float(parts[1])
            cum_vol = float(parts[2])     # 手
            cum_amt = float(parts[3])     # 元
        except ValueError:
            continue
        avg = (cum_amt / (cum_vol * 100.0)) if cum_vol > 0 else price
        ts.append(f"{hhmm[:2]}:{hhmm[2:]}")
        ps.append(round(price, 4))
        avgs.append(round(avg, 4))
    if not ts:
        raise RuntimeError("minute empty")
    return {"date": date, "t": ts, "p": ps, "avg": avgs,
            "n": len(ts), "last_time": ts[-1]}


def _fetch_daily(sid: str, count: int = DAILY_COUNT) -> list[dict]:
    """前复权日线（升序）→ [{date, open, high, low, close, vol}]，vol 单位：手。"""
    param = f"{sid},day,,,{count},qfq"
    last_err = None
    for host in _KLINE_HOSTS:
        try:
            r = _S.get(host + _KLINE_PATH, params={"param": param}, timeout=15)
            if r.content[:200].lstrip().startswith(b"<"):
                raise RuntimeError("waf html")
            d = r.json()
            node = (d.get("data") or {}).get(sid) or {}
            rows = node.get("qfqday") or node.get("day") or []
            if not rows:
                raise RuntimeError("empty node")
            out = []
            for x in rows:
                try:
                    out.append({
                        "date": str(x[0])[:10],
                        "open": float(x[1]), "close": float(x[2]),
                        "high": float(x[3]), "low": float(x[4]),
                        "vol": float(x[5]) if len(x) > 5 else 0.0,
                    })
                except (ValueError, IndexError, TypeError):
                    continue
            if not out:
                raise RuntimeError("no valid bars")
            out.sort(key=lambda z: z["date"])
            return out
        except Exception as e:            # noqa: BLE001
            last_err = e
            continue
    raise RuntimeError(f"日线抓取失败：{last_err}")


# ---------------------------------------------------------------------------
# 指标（逐行对照通达信公式，2026-12-29 用户给定）
# ---------------------------------------------------------------------------
def _ma(vals: list[float], n: int) -> list[float | None]:
    out: list[float | None] = []
    s = 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        out.append(round(s / n, 4) if i >= n - 1 else None)
    return out


def _std(vals: list[float], n: int) -> list[float | None]:
    """通达信 STD(X,N) = 估算标准差（样本标准差，除以 N-1）。"""
    out: list[float | None] = []
    for i in range(len(vals)):
        if i < n - 1:
            out.append(None)
            continue
        w = vals[i - n + 1:i + 1]
        m = sum(w) / n
        var = sum((x - m) ** 2 for x in w) / (n - 1) if n > 1 else 0.0
        out.append(math.sqrt(var))
    return out


def _ema(vals: list[float], n: int) -> list[float]:
    """通达信 EMA：Y = (2X + (N-1)Y')/(N+1)，首根以 X 起算。"""
    out: list[float] = []
    k = 2.0 / (n + 1.0)
    y = None
    for x in vals:
        y = x if y is None else (k * x + (1 - k) * y)
        out.append(y)
    return out


def _calc_indicators(bars: list[dict]) -> dict:
    """按通达信公式算 BOLLB / WIDTH / WR / WRMA / BIAS / B / S / 破。

    MID:=MA(C,20); TMP:=STD(C,20); UPPER:=MID+2*TMP; LOWER:=MID-2*TMP;
    BOLLB:(C-LOWER)/(UPPER-LOWER); WIDTH:0.6*(UPPER-LOWER)/MID;
    M:=3; WR:=(HHV(H,14)-C)/(HHV(H,14)-LLV(L,14)); WRMA:=MA(WR,M);
    DIF:=EMA(C,12)-EMA(C,26); DEA:=EMA(DIF,9); MD:=2*(DIF-DEA);
    B条件:=CROSS(BOLLB,WIDTH) AND MD>=REF(MD,1);
    S条件:=REF(BOLLB,1)>1 AND BOLLB<1;
    BIAS:(C-LOWER)/LOWER*100（NODRAW）；BIAS<0 处画「破」。
    """
    n = len(bars)
    c = [b["close"] for b in bars]
    h = [b["high"] for b in bars]
    l = [b["low"] for b in bars]
    mid = _ma(c, 20)
    tmp = _std(c, 20)
    bollb: list[float | None] = []
    width: list[float | None] = []
    bias: list[float | None] = []
    upper: list[float | None] = []
    lower: list[float | None] = []
    for i in range(n):
        if mid[i] is None or tmp[i] is None:
            bollb.append(None); width.append(None); bias.append(None)
            upper.append(None); lower.append(None)
            continue
        u = mid[i] + 2 * tmp[i]
        lo = mid[i] - 2 * tmp[i]
        upper.append(round(u, 4)); lower.append(round(lo, 4))
        den = u - lo
        bollb.append(round((c[i] - lo) / den, 4) if den else None)
        width.append(round(0.6 * den / mid[i], 4) if mid[i] else None)
        bias.append(round((c[i] - lo) / lo * 100, 3) if lo else None)

    # WR(14) / WRMA(M=3，2026-12-30 由 5 改 3)
    wr: list[float | None] = []
    for i in range(n):
        if i < 13:
            wr.append(None); continue
        hh = max(h[i - 13:i + 1])
        ll = min(l[i - 13:i + 1])
        wr.append(round((hh - c[i]) / (hh - ll), 4) if hh > ll else None)
    wr_valid, wr_pos = [], []
    for i, x in enumerate(wr):
        if x is not None:
            wr_valid.append(x)
            wr_pos.append(i)
    wrma_tmp = _ma(wr_valid, 3)
    wrma: list[float | None] = [None] * n
    for j, idx in enumerate(wr_pos):
        wrma[idx] = wrma_tmp[j]

    # DIF / DEA / MD
    e12 = _ema(c, 12)
    e26 = _ema(c, 26)
    dif = [e12[i] - e26[i] for i in range(n)]
    dea = _ema(dif, 9)
    md = [2 * (dif[i] - dea[i]) for i in range(n)]

    b_sig = [False] * n
    s_sig = [False] * n
    po_sig = [False] * n
    for i in range(1, n):
        if (bollb[i] is not None and width[i] is not None
                and bollb[i - 1] is not None and width[i - 1] is not None
                and bollb[i] > width[i] and bollb[i - 1] <= width[i - 1]
                and md[i] >= md[i - 1]):
            b_sig[i] = True
        if bollb[i] is not None and bollb[i - 1] is not None and bollb[i - 1] > 1 and bollb[i] < 1:
            s_sig[i] = True
        if bias[i] is not None and bias[i] < 0:
            po_sig[i] = True

    return {
        "mid": [round(x, 4) if x is not None else None for x in mid],
        "upper": upper, "lower": lower,
        "bollb": bollb, "width": width, "bias": bias,
        "wr": wr, "wrma": wrma,
        "B": [1 if x else 0 for x in b_sig],
        "S": [1 if x else 0 for x in s_sig],
        "po": [1 if x else 0 for x in po_sig],
    }


def _disp_start(bars: list[dict], months: int = DISP_MONTHS) -> int:
    """近半年显示起点：最后日期回看 N 个自然月对应的首个交易日。"""
    if not bars:
        return 0
    try:
        last = datetime.strptime(bars[-1]["date"], "%Y-%m-%d")
        cut = (last - timedelta(days=months * 30 + 3)).strftime("%Y-%m-%d")
        for i, b in enumerate(bars):
            if b["date"] >= cut:
                return i
    except Exception:                     # noqa: BLE001
        pass
    return max(0, len(bars) - 122)


def build_payload(code: str, name: str, kind: str, src: str) -> dict:
    sid = secid(code)
    quote = _fetch_quote(sid)
    minute = _fetch_minute(sid)
    bars = _fetch_daily(sid)
    ind = _calc_indicators(bars)
    dates = [b["date"] for b in bars]
    disp_from = _disp_start(bars)

    daily = {
        "dates": dates,
        "open": [round(b["open"], 4) for b in bars],
        "high": [round(b["high"], 4) for b in bars],
        "low": [round(b["low"], 4) for b in bars],
        "close": [round(b["close"], 4) for b in bars],
        "vol": [round(b["vol"], 2) for b in bars],
        "ma5": _ma([b["close"] for b in bars], 5),
        "ma10": _ma([b["close"] for b in bars], 10),
        "ma20": _ma([b["close"] for b in bars], 20),
        "ma60": _ma([b["close"] for b in bars], 60),
        "ma250": _ma([b["close"] for b in bars], 250),
        "bollb": ind["bollb"], "width": ind["width"],
        "wr": ind["wr"], "wrma": ind["wrma"], "bias": ind["bias"],
        "B": ind["B"], "S": ind["S"], "po": ind["po"],
        "mid": ind["mid"], "upper": ind["upper"], "lower": ind["lower"],
        "disp_from": disp_from,
        "count": len(bars),
    }
    i = len(bars) - 1
    win_idx = list(range(disp_from, len(bars)))
    sig_dates = lambda arr: [dates[k] for k in win_idx if arr[k]]
    summary = {
        "price": quote.get("price"), "chg": quote.get("chg"),
        "bollb": ind["bollb"][i], "width": ind["width"][i],
        "wr": ind["wr"][i], "wrma": ind["wrma"][i], "bias": ind["bias"][i],
        "mid": ind["mid"][i], "upper": ind["upper"][i], "lower": ind["lower"][i],
        "last_B": (sig_dates(ind["B"]) or [None])[-1],
        "last_S": (sig_dates(ind["S"]) or [None])[-1],
        "last_po": (sig_dates(ind["po"]) or [None])[-1],
        "b_list": sig_dates(ind["B"])[-3:],
        "s_list": sig_dates(ind["S"])[-3:],
        "po_count": len(sig_dates(ind["po"])),
        "last_date": dates[i] if dates else None,
    }
    return {
        "ok": True, "code": code, "sid": sid,
        "name": quote.get("name") or name, "kind": kind, "src": src,
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "quote": quote,
        "minute": minute,
        "daily": daily,
        "summary": summary,
        "interval": None,           # 由 service.py 填（900 / 1800）
        "final_after": None,        # 由 service.py 填（"15:05" / "15:10"）
        "next_refresh_ts": None,    # 由 service.py 填（epoch ms）
    }


def get_detail(code: str, name: str, kind: str, src: str,
               force: bool = False, ttl: int = TTL_SEC) -> dict:
    """取详情数据（带短缓存）。force=True 时绕过缓存，立即重新抓一次最新数据。"""
    code = str(code)
    with _CACHE_LOCK:
        hit = _CACHE.get(code)
        if (not force) and hit and (time.time() - hit[0] < ttl):
            return dict(hit[1], cached=True)
    payload = build_payload(code, name, kind, src)
    with _CACHE_LOCK:
        _CACHE[code] = (time.time(), payload)
    out = dict(payload, cached=False)
    return out


def next_refresh_ms(interval: int, settle: int, final_after: tuple[int, int],
                    is_trading_day, in_session, next_session_start) -> int | None:
    """下一次「与追踪服务同节奏」的刷新时代码（epoch ms）。

    · 交易时段内：下一个 interval 整点（15m / 30m）+ settle（195s），与服务轮次同口径
    · 收盘后：今日定稿时刻（日内 15:05 / 波段 15:10）再刷一次（拿收盘定稿数据）
    · 其余时段：下一个交易时段的首个整点 + settle；完全不自动请求收盘后的无意义刷新
    """
    now = datetime.now()
    try:
        slot = (math.floor(now.timestamp() / interval) + 1) * interval
        cand = datetime.fromtimestamp(slot + settle)
        if in_session(cand):
            return int(cand.timestamp() * 1000)
        if is_trading_day(now):
            ft = now.replace(hour=final_after[0], minute=final_after[1], second=0, microsecond=0)
            if now < ft:
                return int(ft.timestamp() * 1000)
        # 跳到下一交易时段
        ns = next_session_start(cand)
        for _ in range(64):
            slot = (math.floor(ns.timestamp() / interval) + 1) * interval
            cand = datetime.fromtimestamp(slot + settle)
            if in_session(cand):
                return int(cand.timestamp() * 1000)
            ns = next_session_start(cand + timedelta(seconds=1))
    except Exception:                     # noqa: BLE001
        return None
    return None
