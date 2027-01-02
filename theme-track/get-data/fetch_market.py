#!/usr/bin/env python3
"""题材追踪 · 行情与同花顺板块摘要取数（纯标准库 + requests，无 akshare / 无 mini_racer）。

已在本机实测的可用端点（2026-12-31）：
  - 实时报价：腾讯 https://qt.gtimg.cn/q=... （gbk，~180ms，批量40只/次）
  - 日线K线：腾讯 https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=...
  - 板块摘要：同花顺 https://q.10jqka.com.cn/gn/detail/code/{code}/ （非AJAX HTML，含板块涨幅/排名/涨跌家数/净流入/成交额/前10成分股）

实测不可用、因此刻意不使用的：
  - 东财 push2 行情/板块接口（本机连接被远端断开）
  - 同花顺分页 AJAX（需要 hexin-v，401/403）与 py_mini_racer（本机 Python3.13 动态库缺符号）
  - 腾讯 kline/mkline（跳转 web3.ifzq.gtimg.cn 域名解析失败）

🔴 踩坑记录（量能单位）：
  腾讯日线 qfqday 的 vol 字段，科创板（如 688629）单位是「股」，主板/创业板（如 600362/300454）是「手」，
  直接混用会让科创板量比差 100 倍！本模块统一用「流通市值与换手率反推日均成交股数」自动识别每只股票
  历史 K 线的 vol 单位，全部归一成「手」（1手=100股）。实时报价则用成交额/(最低~最高)区间反推精确成交股数。
"""
from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent.parent
CACHE_DIR = HERE / "data" / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")
HEADERS_TX = {"User-Agent": UA, "Referer": "https://gu.qq.com/"}
HEADERS_THS = {"User-Agent": UA, "Referer": "https://q.10jqka.com.cn/gn/"}

BENCHMARKS = {
    "sh000300": ("000300", "沪深300", True),
    "sh000001": ("000001", "上证指数", False),
    "sz399001": ("399001", "深证成指", False),
    "sz399106": ("399106", "深证综指", False),
    "sz399006": ("399006", "创业板指", False),
}


def tx_symbol(code: str) -> str:
    c = str(code).strip()
    if c.startswith(("sh", "sz", "bj")):
        return c
    if c.startswith("6"):
        return "sh" + c
    if c.startswith(("0", "3")):
        return "sz" + c
    return "bj" + c


def norm_code(sym: str) -> str:
    return re.sub(r"^(sh|sz|bj)", "", str(sym))


def _get(url: str, params: dict | None = None, headers: dict | None = None,
         timeout: tuple = (3, 10), tries: int = 3, encoding: str | None = None) -> requests.Response:
    last = None
    for k in range(tries):
        try:
            r = requests.get(url, params=params, headers=headers or UA_HEADERS,
                             timeout=timeout)
            if r.status_code == 200 and r.content:
                if encoding:
                    r.encoding = encoding
                return r
            last = RuntimeError(f"HTTP {r.status_code}")
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(0.35 * (k + 1))
    raise last or RuntimeError("request failed")


UA_HEADERS = {"User-Agent": UA}


def _to_float(x, default=0.0) -> float:
    try:
        s = str(x).replace(",", "").strip()
        if s in ("", "-", "None"):
            return default
        return float(s)
    except Exception:  # noqa: BLE001
        return default


def _parse_tx_quote_line(line: str) -> dict | None:
    if '="' not in line:
        return None
    body = line.split('="', 1)[1].rsplit('"', 1)[0]
    v = body.split("~")
    if len(v) < 48 or not v[3]:
        return None
    code = v[2]
    price = _to_float(v[3])
    prev = _to_float(v[4])
    op = _to_float(v[5])
    high = _to_float(v[33], price)
    low = _to_float(v[34], price)
    amount_yuan = _to_float(v[37]) * 10000.0
    raw_v = _to_float(v[35].split("/")[1]) if len(v[35].split("/")) > 1 else _to_float(v[6])
    if raw_v <= 0 and amount_yuan > 0 and price > 0:
        raw_v = amount_yuan / price
    # 反推报价成交量单位（股/手）：vwap=成交额/股数 必须落在当日最低~最高价区间内（允许2%容差）
    mult_shares = 100.0
    if amount_yuan > 0 and raw_v > 0:
        p1 = amount_yuan / raw_v
        p100 = amount_yuan / (raw_v * 100.0)
        lo_b, hi_b = low * 0.95, high * 1.05 + 1e-9
        ok1 = lo_b <= p1 <= hi_b
        ok100 = lo_b <= p100 <= hi_b
        if ok1 and not ok100:
            mult_shares = 1.0
        elif ok100 and not ok1:
            mult_shares = 100.0
        else:
            # 两者都兼容（极端窄振幅）时按离现价最近选
            if abs(p100 - price) < abs(p1 - price):
                mult_shares = 100.0
            else:
                mult_shares = 1.0
    vol_shares = raw_v * mult_shares
    vol_hand = vol_shares / 100.0
    limit_up = _to_float(v[47], 0.0)
    limit_down = _to_float(v[48], 0.0)
    ts = v[30]
    ts_fmt = (f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]} {ts[8:10]}:{ts[10:12]}:{ts[12:14]}"
              if len(ts) >= 14 else "")
    return {
        "code": code,
        "name": v[1],
        "price": price,
        "prev_close": prev,
        "open": op,
        "high": high,
        "low": low,
        "change_pct": _to_float(v[32]),
        "amount_yuan": amount_yuan,
        "vol_hand": vol_hand,
        "turnover_pct": _to_float(v[38]),
        "float_mcap_yi": _to_float(v[44]),
        "total_mcap_yi": _to_float(v[45]),
        "limit_up": limit_up,
        "limit_down": limit_down,
        "vol_ratio_quote": _to_float(v[49], 0.0),
        "ts": ts_fmt,
    }


def fetch_quotes(symbols: list[str]) -> dict[str, dict]:
    """批量抓实时报价。入参可为 6 位代码或 sh/sz 前缀代码；返回以 6 位代码为 key。"""
    syms = []
    seen = set()
    for s in symbols:
        ts = tx_symbol(s)
        if ts not in seen:
            seen.add(ts)
            syms.append(ts)
    out: dict[str, dict] = {}

    def _batch(chunk):
        q = ",".join(chunk)
        r = _get(f"https://qt.gtimg.cn/q={q}", headers=HEADERS_TX, encoding="gbk")
        res = []
        for line in r.text.strip().split(";"):
            line = line.strip()
            if not line:
                continue
            d = _parse_tx_quote_line(line)
            if d:
                res.append(d)
        return res

    chunks = [syms[i:i + 40] for i in range(0, len(syms), 40)]
    with ThreadPoolExecutor(max_workers=4) as ex:
        for part in ex.map(_batch, chunks):
            for d in part:
                out[d["code"]] = d
    return out


from datetime import datetime, timedelta

KLINE_HOSTS = [
    "https://ifzq.gtimg.cn",                         # 无前缀主域（仓库实测最稳，避开 web 前缀 WAF）
    "https://proxy.finance.qq.com/ifzqgtimg",        # 代理域名
    "https://web.ifzq.gtimg.cn",                     # 原主域（连抓易触发501，放最后兜底）
]
KLINE_CACHE_DIR = CACHE_DIR / "klines"
KLINE_CACHE_DIR.mkdir(parents=True, exist_ok=True)

# 模块级记录当前进程命中的主源，供页面披露
SOURCE_STATS = {"tx_qfq": 0, "tx_cache": 0, "sina_bfq_fallback": 0, "errors": []}


def _kline_cache_path(sym: str) -> Path:
    return KLINE_CACHE_DIR / f"{sym}.json"


def _load_kline_cache(sym: str) -> dict[str, dict]:
    fp = _kline_cache_path(sym)
    if not fp.exists():
        return {}
    try:
        j = json.loads(fp.read_text(encoding="utf-8"))
        if j.get("fq") == "qfq" and isinstance(j.get("rows"), list):
            return {r["date"]: r for r in j["rows"]}
    except Exception:  # noqa: BLE001
        pass
    return {}


def _save_kline_cache(sym: str, by_date: dict[str, dict]) -> None:
    rows = [by_date[k] for k in sorted(by_date)]
    fp = _kline_cache_path(sym)
    tmp = fp.with_suffix(".tmp")
    tmp.write_text(json.dumps({"fq": "qfq", "rows": rows}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(fp)


def _fetch_tx_kline_rows(sym: str, req_start: str, end: str, count: int = 320) -> list[dict]:
    """多域名回退拉取腾讯前复权日线。501/403/HTML/空节点立即换域，不重试被封域名。

    行格式（与仓库既有 tx_api.py 完全一致）：[date, open, close, high, low, vol]
    """
    last_err = None
    for host in KLINE_HOSTS:
        try:
            r = requests.get(
                host + "/appstock/app/fqkline/get",
                params={"param": f"{sym},day,{req_start},{end},{count},qfq"},
                headers=HEADERS_TX, timeout=(3, 10),
            )
            if r.status_code in (501, 403, 502, 503) or not r.content.lstrip().startswith(b"{"):
                last_err = RuntimeError(f"{host} HTTP {r.status_code} non-json/waf")
                continue
            j = r.json()
            if j.get("code") != 0:
                last_err = RuntimeError(f"{host} code={j.get('code')} msg={j.get('msg')}")
                continue
            node = (j.get("data") or {}).get(sym) or {}
            arr = node.get("qfqday") or node.get("day") or []
            if not arr:
                last_err = RuntimeError(f"{host} empty rows")
                continue
            out = []
            for row in arr:
                if len(row) >= 6:
                    out.append({
                        "date": row[0][:10], "open": _to_float(row[1]), "close": _to_float(row[2]),
                        "high": _to_float(row[3]), "low": _to_float(row[4]), "vol_raw": _to_float(row[5]),
                    })
            if out:
                return out
        except Exception as e:  # noqa: BLE001
            last_err = e
            continue
    raise last_err or RuntimeError(f"all tencent hosts failed for {sym}")


def _fetch_sina_daily_bfq(sym: str, datalen: int = 220) -> list[dict]:
    """新浪日线降级源（不复权，volume单位为股；转为vol_raw手并标记 bfq=True）。"""
    r = requests.get(
        "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData",
        params={"symbol": sym, "scale": "240", "ma": "no", "datalen": str(datalen)},
        headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"}, timeout=(3, 10),
    )
    arr = r.json()
    out = []
    for x in arr or []:
        try:
            out.append({
                "date": str(x["day"])[:10], "open": float(x["open"]), "close": float(x["close"]),
                "high": float(x["high"]), "low": float(x["low"]), "vol_raw": float(x.get("volume") or 0) / 100.0,
                "bfq": True,
            })
        except Exception:  # noqa: BLE001
            continue
    return out


def _get_stock_raw_with_cache(sym: str, code6: str, start: str, end: str) -> list[dict]:
    """增量缓存：首次拉全量并落盘；后续若缓存已覆盖至 end 则直接复用，只增量补缺失尾部日期。"""
    cache = _load_kline_cache(sym)
    last_cached = max(cache.keys()) if cache else None
    # 若缓存已覆盖到 end（含 end 当日或其后日期），且起点不晚于所需 start，则零网络请求直接用缓存
    need_from = start
    if last_cached and last_cached >= end and (not cache or min(cache.keys()) <= start):
        rows = [cache[k] for k in sorted(cache) if start <= k <= end]
        SOURCE_STATS["tx_cache"] += 1
        return rows
    if last_cached and last_cached >= start:
        # 从 last_cached 前推12天开始增量补（前复权历史价格可能因新除权微调，重叠段用新值覆盖刷新）
        need_from = max(start, (datetime.strptime(last_cached, "%Y-%m-%d") - timedelta(days=12)).strftime("%Y-%m-%d"))
    try:
        fresh = _fetch_tx_kline_rows(sym, need_from, end, count=320)
        for r in fresh:
            cache[r["date"]] = r
        _save_kline_cache(sym, cache)
        SOURCE_STATS["tx_qfq"] += 1
        return [cache[k] for k in sorted(cache) if start <= k <= end]
    except Exception as e_tx:  # noqa: BLE001
        if cache:
            rows = [cache[k] for k in sorted(cache) if start <= k <= end]
            if len(rows) >= 60:
                SOURCE_STATS["errors"].append(f"{sym} 腾讯实时失败改用本地缓存({len(rows)}根): {str(e_tx)[:60]}")
                return rows
        # 新浪不复权降级
        try:
            sr = _fetch_sina_daily_bfq(sym, datalen=220)
            sr = [r for r in sr if start <= r["date"] <= end]
            if sr:
                SOURCE_STATS["sina_bfq_fallback"] += 1
                SOURCE_STATS["errors"].append(f"{sym} 降级新浪不复权日线({len(sr)}根)")
                return sr
        except Exception as e_sina:  # noqa: BLE001
            SOURCE_STATS["errors"].append(f"{sym} 全源失败 tx={str(e_tx)[:50]} sina={str(e_sina)[:50]}")
            return []


def _get_index_raw_with_cache(sym: str, start: str, end: str) -> list[dict]:
    """指数同样走多域名 + 缓存（指数无复权问题）。"""
    cache = _load_kline_cache(sym)
    last_cached = max(cache.keys()) if cache else None
    if last_cached and last_cached >= end and min(cache.keys()) <= start:
        SOURCE_STATS["tx_cache"] += 1
        return [cache[k] for k in sorted(cache) if start <= k <= end]
    need_from = start
    if last_cached and last_cached >= start:
        need_from = max(start, (datetime.strptime(last_cached, "%Y-%m-%d") - timedelta(days=12)).strftime("%Y-%m-%d"))
    try:
        fresh = _fetch_tx_kline_rows(sym, need_from, end, count=320)
        for r in fresh:
            cache[r["date"]] = r
        _save_kline_cache(sym, cache)
        SOURCE_STATS["tx_qfq"] += 1
        return [cache[k] for k in sorted(cache) if start <= k <= end]
    except Exception as e_tx:  # noqa: BLE001
        if cache:
            rows = [cache[k] for k in sorted(cache) if start <= k <= end]
            if rows:
                SOURCE_STATS["errors"].append(f"指数 {sym} 用本地缓存 {len(rows)}根")
                return rows
        try:
            sr = _fetch_sina_daily_bfq(sym, datalen=220)
            sr = [r for r in sr if start <= r["date"] <= end]
            SOURCE_STATS["sina_bfq_fallback"] += 1
            return sr
        except Exception:  # noqa: BLE001
            SOURCE_STATS["errors"].append(f"指数 {sym} 全源失败 {str(e_tx)[:60]}")
            return []


def normalize_stock_kline_vol_hand(bars: list[dict], q: dict | None) -> list[dict]:
    """把单只股票历史 K 线 vol 统一换算成「手」，并附带成交额估算（亿元，用典型价×手数近似）。"""
    if not bars:
        return []
    mult_to_shares = 100.0  # 默认手 -> 乘100得股
    ref_bar = bars[-1]
    # 若最后一根就是今天实时合并前的残缺bar，往前找最近一根正常量bar
    for b in reversed(bars):
        if b["vol_raw"] > 0:
            ref_bar = b
            break
    if q and q.get("float_mcap_yi", 0) > 0 and q.get("price", 0) > 0:
        # 流通股本 ≈ 流通市值(元)/现价；以典型换手 1%~8% 反推合理日成交股数量级
        float_shares = q["float_mcap_yi"] * 1e8 / max(q["price"], 0.01)
        if float_shares > 0:
            s1 = ref_bar["vol_raw"]              # 假设 vol_raw 已是股
            s100 = ref_bar["vol_raw"] * 100.0    # 假设 vol_raw 是手（乘100得股）
            t1 = s1 / float_shares * 100.0
            t100 = s100 / float_shares * 100.0
            # 合理日换手率范围 0.15%~40%（宽边界覆盖极端行情），选落入区间者
            ok1 = 0.12 <= t1 <= 45.0
            ok100 = 0.12 <= t100 <= 45.0
            if ok1 and not ok100:
                mult_to_shares = 1.0
            elif ok100 and not ok1:
                mult_to_shares = 100.0
            else:
                # 都合理或都不合理时，取隐含换手率更接近 3%（A股常见水平）者
                if abs(__import__("math").log(max(t100, 1e-6) / 3.0)) < abs(__import__("math").log(max(t1, 1e-6) / 3.0)):
                    mult_to_shares = 100.0
                else:
                    mult_to_shares = 1.0
    else:
        # 无报价元数据兜底：按数值尺度判断（科创板几千股为数值几十万~千万）
        if ref_bar["vol_raw"] > 2_000_000:
            mult_to_shares = 1.0

    out = []
    for b in bars:
        vol_hand = b["vol_raw"] * mult_to_shares / 100.0
        typ_px = (b["high"] + b["low"] + b["close"]) / 3.0
        amt_yi = vol_hand * 100.0 * typ_px / 1e8
        out.append({
            "date": b["date"], "open": b["open"], "close": b["close"],
            "high": b["high"], "low": b["low"],
            "vol": round(vol_hand, 4),        # 统一为手
            "amt_yi": round(amt_yi, 4),       # 典型价估算成交额（亿元），仅用于量能比例
        })
    return out


def merge_quote_bar(bars: list[dict], q: dict | None, is_stock: bool = True) -> list[dict]:
    """把实时报价合并为当日 bar（若K线已含当日则按报价刷新OHLC；若未含则追加）。

    返回新列表，不改原列表。日线未收盘（quote ts < 15:00）也照实合入，页面通过 as_of 标明盘中价。
    """
    if not q or not q.get("ts"):
        return list(bars)
    qd = q["ts"][:10]
    op, cl, hi, lo = q["open"] or q["price"], q["price"], q["high"], q["low"]
    vol = q["vol_hand"]
    amt_yi = q["amount_yuan"] / 1e8
    out = [dict(b) for b in bars if b["date"] <= qd]
    bar = {"date": qd, "open": op, "close": cl, "high": hi, "low": lo,
           "vol": vol, "amt_yi": amt_yi}
    if out and out[-1]["date"] == qd:
        out[-1] = bar
    else:
        out.append(bar)
    return out


def fetch_all_bars(codes: list[str], start: str, end: str, quotes: dict[str, dict],
                   max_workers: int = 6) -> tuple[dict[str, list[dict]], list[dict]]:
    """并发拉取全部A股个股日线（前复权，增量缓存，多域回退），合并 <= end 的最新报价bar。key为6位个股代码。"""
    uniq = sorted(set(codes))
    raw_map: dict[str, list[dict]] = {}
    errors: list[dict] = []

    def _one(c):
        sym = tx_symbol(c)
        arr = _get_stock_raw_with_cache(sym, c, start, end)
        if not arr:
            return c, [], f"{c} 全源无K线"
        return c, arr, None

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        for c, arr, err in ex.map(_one, uniq):
            if err:
                errors.append({"code": c, "err": err})
            else:
                raw_map[c] = arr

    out: dict[str, list[dict]] = {}
    for c, arr in raw_map.items():
        q = quotes.get(c)
        # 若新浪降级（bfq=True）则直接用其自带vol（已转手）并标记不复权，不与前复权缓存混拼
        if arr and arr[0].get("bfq"):
            norm = []
            for b in arr:
                typ = (b["high"] + b["low"] + b["close"]) / 3.0
                norm.append({"date": b["date"], "open": b["open"], "close": b["close"], "high": b["high"],
                             "low": b["low"], "vol": round(b["vol_raw"], 4), "amt_yi": round(b["vol_raw"] * 100 * typ / 1e8, 4), "bfq": True})
        else:
            norm = normalize_stock_kline_vol_hand(arr, q)
        # 合并报价（仅当报价日期 <= end，避免拿未来实时报价污染历史截止）
        q_use = dict(q) if (q and q.get("ts") and q["ts"][:10] <= end) else None
        merged = merge_quote_bar(norm, q_use, is_stock=True)
        out[c] = merged

    return out, errors


def fetch_index_bars(index_syms: list[str], start: str, end: str,
                     index_quotes: dict[str, dict]) -> tuple[dict[str, list[dict]], list[dict]]:
    """单独拉取指数日线（key 为 sh000300 等完整指数代码），增量缓存+多域回退。"""
    out: dict[str, list[dict]] = {}
    errors: list[dict] = []
    for sym in index_syms:
        arr = _get_index_raw_with_cache(sym, start, end)
        if not arr:
            errors.append({"symbol": sym, "err": "指数全源无K线"})
            out[sym] = []
            continue
        norm = _norm_index_bars(arr)
        q = index_quotes.get(norm_code(sym))
        q_use = dict(q) if (q and q.get("ts") and q["ts"][:10] <= end) else None
        out[sym] = merge_quote_bar(norm, q_use, is_stock=False)
    return out, errors


def _norm_index_bars(arr: list[dict]) -> list[dict]:
    out = []
    for b in arr:
        typ_px = (b["high"] + b["low"] + b["close"]) / 3.0
        out.append({
            "date": b["date"], "open": b["open"], "close": b["close"],
            "high": b["high"], "low": b["low"],
            "vol": b["vol_raw"],  # 指数报价与K线vol单位实测一致，量比内部自洽即可
            "amt_yi": round(b["vol_raw"] * typ_px / 1e8, 4),
        })
    return out


class _TableParser(HTMLParser):
    """只解析第一个成分股表格（class含m-pager-table）的 <tr>/<td> 文本。"""

    def __init__(self):
        super().__init__()
        self.in_target_table = False
        self.done_table = False
        self.in_row = False
        self.in_cell = False
        self.cur_cell: list[str] = []
        self.cur_row: list[str] = []
        self.rows: list[list[str]] = []

    def handle_starttag(self, tag, attrs):
        ad = dict(attrs)
        cls = ad.get("class", "")
        if tag == "table":
            if not self.done_table and not self.in_target_table and "m-pager-table" in cls:
                self.in_target_table = True
        elif self.in_target_table:
            if tag == "tr":
                self.in_row = True
                self.cur_row = []
            elif tag in ("td", "th") and self.in_row:
                self.in_cell = True
                self.cur_cell = []

    def handle_data(self, data):
        if self.in_cell:
            self.cur_cell.append(data)

    def handle_endtag(self, tag):
        if self.in_target_table:
            if tag in ("td", "th") and self.in_cell:
                txt = "".join(self.cur_cell).replace("\xa0", " ").strip()
                txt = re.sub(r"\s+", " ", txt)
                self.cur_row.append(txt)
                self.in_cell = False
            elif tag == "tr" and self.in_row:
                if self.cur_row:
                    self.rows.append(self.cur_row)
                self.in_row = False
            elif tag == "table":
                self.in_target_table = False
                self.done_table = True


def _strip_tags(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s)
    s = s.replace("&nbsp;", " ")
    return re.sub(r"\s+", " ", s).strip()


def parse_ths_board_html(html: str, code: str) -> dict:
    dls = re.findall(r"<dl[^>]*>\s*<dt[^>]*>(.*?)</dt>\s*<dd[^>]*>(.*?)</dd>\s*</dl>",
                     html, re.S)
    kv = {}
    for k, v in dls:
        kv[_strip_tags(k)] = _strip_tags(v)
    pct = _to_float(re.sub(r"[^-\d.]", "", kv.get("板块涨幅", "")), None)
    rank_s = kv.get("涨幅排名", "")
    m_rank = re.search(r"(\d+)\s*/\s*(\d+)", rank_s)
    rank = int(m_rank.group(1)) if m_rank else None
    total_rank = int(m_rank.group(2)) if m_rank else None
    ud = re.findall(r"\d+", kv.get("涨跌家数", ""))
    up = int(ud[0]) if len(ud) >= 1 else None
    down = int(ud[1]) if len(ud) >= 2 else None
    inflow = _to_float(kv.get("资金净流入(亿)", "").replace("亿", ""), None)
    amt = _to_float(kv.get("成交额(亿)", "").replace("亿", ""), None)

    top = []
    p = _TableParser()
    p.feed(html)
    for row in p.rows[1:]:  # 跳过表头
        if len(row) >= 12 and re.fullmatch(r"\d{6}", row[1] or ""):
            top.append({
                "code": row[1], "name": row[2],
                "price": _to_float(row[3], None),
                "chg_pct": _to_float(row[4], None),
                "turnover_pct": _to_float(row[7], None),
                "vol_ratio": _to_float(row[8], None),
                "amount_txt": row[10],
                "float_mcap_txt": row[12] if len(row) > 12 else "",
            })
    # 部分板块（如 309090 华为昇腾）在 THS 服务端返回精简模板 board-infos fr：只静态给 板块涨幅 与 涨跌家数，
    # 排名/净流入/成交额不内嵌在 HTML 中。这些静态可得字段照常展示（缺失字段为 None 显示“-”），不误判为整页失败。
    ok = pct is not None and up is not None
    return {
        "code": code, "ok": ok, "pct": pct, "rank": rank, "total_rank": total_rank,
        "up": up, "down": down, "inflow_yi": inflow, "amt_yi": amt,
        "top_stocks": top[:10], "n_table_rows": len(top),
    }


def fetch_ths_board(code: str, tries: int = 4) -> dict:
    url = f"https://q.10jqka.com.cn/gn/detail/code/{code}/"
    last = None
    for k in range(tries):
        try:
            r = _get(url, headers=HEADERS_THS, encoding="gbk", tries=1)
            d = parse_ths_board_html(r.text, code)
            if d.get("ok"):
                d["url"] = url
                d["fetched_at"] = _now_str()
                return d
            last = RuntimeError(f"parse incomplete for {code}")
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(0.5 * (k + 1))
    return {"code": code, "ok": False, "err": str(last)[:120], "url": url, "fetched_at": _now_str()}


def fetch_ths_boards(codes: list[str]) -> dict[str, dict]:
    uniq = sorted(set(codes))
    out = {}
    with ThreadPoolExecutor(max_workers=3) as ex:
        for d in ex.map(fetch_ths_board, uniq):
            out[d["code"]] = d
    (CACHE_DIR / "ths_boards.json").write_text(
        json.dumps({"built": _now_str(), "boards": out}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    return out


def _now_str() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def collect_quotes_and_klines(themes: list[dict], cases: list[dict], start: str, end: str):
    """汇总雷达题材 + 案例股票（含案例额外成分股）的报价与K线，返回 {quotes, bars, errors, benchmarks, bench_quotes}。"""
    all_codes = set()
    for t in themes:
        for s in t.get("stocks", []):
            all_codes.add(str(s["code"]))
    for c in cases:
        for cc in c.get("stock_codes", []) or []:
            all_codes.add(str(cc))
        for cc in (c.get("extra_stock_meta") or {}).keys():
            all_codes.add(str(cc))
    bench_syms = list(BENCHMARKS.keys())
    stock_quotes = fetch_quotes(sorted(all_codes))
    index_quotes = fetch_quotes(bench_syms)
    stock_bars, err1 = fetch_all_bars(sorted(all_codes), start, end, stock_quotes)
    index_bars, err2 = fetch_index_bars(bench_syms, start, end, index_quotes)
    # 把指数报价按 6 位 key 也放入 index_quotes_by_code 方便页面卡片索引（不放入个股quotes）
    index_quotes_by_code = {norm_code(s): q for s, q in index_quotes.items()}
    return {
        "quotes": stock_quotes, "bars": stock_bars, "errors": err1 + err2,
        "index_quotes": index_quotes, "index_bars": index_bars,
        "index_quotes_by_code": index_quotes_by_code,
    }
