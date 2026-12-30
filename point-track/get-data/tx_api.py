"""腾讯财经 —— 行情 / K线（不封 IP，作为行情主源）。

为什么不用东财 push2：实测消息类接口（资讯/研报/搜索）正常，但 push2 行情域名
在连续请求后会被风控（连接重置 / 空 body），而腾讯 K线 与快照一直稳定。
所以本项目的「价格类」数据一律走腾讯。
"""
from __future__ import annotations

import sys
from pathlib import Path as _P
sys.path.insert(0, str(_P(__file__).resolve().parent))

from net import Client

# ⚠️ 实测教训（2026-10-25）：连续抓 250+ 只后，web.ifzq.gtimg.cn 会被腾讯云 WAF 拦成
#    HTTP 501 + 一个跳转 waf.tencent.com 的 HTML 页；而 ifzq.gtimg.cn（无 web 前缀）正常。
#    所以这里做成「多域回退」，并把 501/403 视为不可重试 → 立刻换域。
KLINE_HOSTS = [
    "https://ifzq.gtimg.cn",
    "https://web.ifzq.gtimg.cn",
    "https://proxy.finance.qq.com/ifzqgtimg",
]
KLINE_PATH = "/appstock/app/fqkline/get"
QUOTE = "https://qt.gtimg.cn/q="

tx = Client("tencent", min_interval=0.35, jitter=0.2, retries=2)

# 降级源：新浪日线（腾讯全域名被 WAF 封时用）。
# ⚠️ 差异：① 新浪**不复权**（腾讯是前复权），除权日会跳空；② volume 单位是「股」，腾讯是「手」（差 100 倍）。
#    因此只作降级，并在返回时把 vol /100 对齐腾讯口径；比值类指标（量比）不受影响。
SINA = "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
sina = Client("sina", min_interval=0.4, jitter=0.2, retries=2)


def sina_klines(code: str, count: int = 160) -> list[dict]:
    sid = secid(code)
    rows = sina.get_json(SINA, params={"symbol": sid, "scale": "240", "ma": "no",
                                      "datalen": str(count)},
                         headers={"Referer": "https://finance.sina.com.cn/"})
    out = []
    for r in rows or []:
        try:
            out.append({"date": r["day"], "open": float(r["open"]), "close": float(r["close"]),
                        "high": float(r["high"]), "low": float(r["low"]),
                        "vol": float(r.get("volume") or 0) / 100})
        except (KeyError, ValueError, TypeError):
            continue          # noqa: BLE001 单条脏数据跳过，不拖垮整批
    return out


# 指数与个股的 6 位码会撞号（如 000001 平安银行 vs 上证指数），显式指定市场
FORCE_MARKET = {"000300": "sh", "000905": "sh", "000852": "sh", "000688": "sh",
                "000016": "sh", "000001": "sh", "399006": "sz", "399001": "sz"}


def secid(code: str) -> str:
    """6 位代码 → 腾讯 secid（sh/sz/bj 前缀）。"""
    c = str(code).zfill(6)
    if c in FORCE_MARKET:
        return FORCE_MARKET[c] + c
    if c[0] in ("6", "9") or c.startswith("688") or c.startswith("605") or c.startswith("603"):
        return "sh" + c
    if c.startswith(("8", "4")) or c.startswith("920"):
        return "bj" + c
    return "sz" + c


def klines(code: str, count: int = 160, end: str = "") -> list[dict]:
    """日线前复权。返回 [{date, open, close, high, low, vol}] 升序。

    count 上限 320；end 为空表示取到最新。
    """
    sid = secid(code)
    param = f"{sid},day,,,{count},qfq"
    last_err = None
    for host in KLINE_HOSTS:
        try:
            r = tx.get(host + KLINE_PATH, params={"param": param},
                       headers={"Referer": "https://gu.qq.com/"})
            if r.content[:200].lstrip().startswith(b"<"):
                raise RuntimeError("waf html")
            d = r.json()
            node = (d.get("data") or {}).get(sid) or {}
            if not node:
                raise RuntimeError("empty node")
            break
        except Exception as e:  # noqa: BLE001
            last_err = e
            continue
    else:
        # 腾讯全域名被 WAF 封（实测封禁期间连主域都 501，会持续 10~30 分钟）
        # → 降级到新浪（不复权）。调用方必须知道这点：短线指标可用，跨越除权日的长周期会失真。
        try:
            fb = sina_klines(code, count)
            if fb:
                print(f"  · 腾讯全域名失败，{code} 降级到新浪（不复权）")
                return fb
        except Exception as e2:  # noqa: BLE001
            raise RuntimeError(f"[tencent] K线全部域名失败 {code}: {last_err}；新浪降级也失败: {e2}")
        raise RuntimeError(f"[tencent] K线全部域名失败 {code}: {last_err}")
    rows = node.get("qfqday") or node.get("day") or []
    out = []
    for r in rows:
        try:
            out.append({"date": r[0], "open": float(r[1]), "close": float(r[2]),
                        "high": float(r[3]), "low": float(r[4]),
                        "vol": float(r[5]) if len(r) > 5 else 0.0})
        except (ValueError, IndexError):
            continue          # noqa: BLE001 同上
    return out


def quotes(codes: list[str]) -> dict[str, dict]:
    """批量快照。字段位置（实测 88 段）：
    1 名称 2 代码 3 现价 32 涨跌幅% 39 PE(TTM) 44 流通市值(亿) 45 总市值(亿) 46 换手率%
    """
    if not codes:
        return {}
    out: dict[str, dict] = {}
    for i in range(0, len(codes), 40):          # 腾讯单次上限约 60，40 更稳
        chunk = codes[i:i + 40]
        url = QUOTE + ",".join(secid(c) for c in chunk)
        r = tx.get(url, headers={"Referer": "https://gu.qq.com/"}, encoding="gbk")
        for line in r.text.strip().split("\n"):
            if "=" not in line:
                continue
            head, _, body = line.partition("=")
            sid = head.split("_")[-1]
            f = body.strip().strip(';"').split("~")
            if len(f) < 46 or not f[1]:
                continue

            def num(idx):
                try:
                    return float(f[idx])
                except (ValueError, IndexError):
                    return None

            out[sid[2:]] = {
                "name": f[1].replace(" ", "").replace("XD", "").replace("XR", "").replace("DR", ""),
                "price": num(3), "chg": num(32),
                "pe": num(39), "mkt_float": num(44), "mkt_cap": num(45),
                "turnover": num(46),
            }
    return out


# ──────────────────────── 外盘（隔夜信息，前瞻因子）────────────────────────
# 为什么单独取：美股收盘（美东 16:00）≈ 北京时间 04:00~05:00，**在 A 股开盘前已确定**，
# 但 A 股尚未定价 → 这是本项目唯一「合法且有效」的前瞻信息（无未来函数）。
# 实证（/tmp/fprobe6.py，699 交易日）：
#   隔夜 SOXX < -2% → 次日 A 股科技链超额 -0.44%（t=-2.91）
#   隔夜 SOXX > +2% → +0.35%（t=2.77）；+1~+2% → +0.30%（t=2.26）
#   而非科技链几乎无反应（+0.08% / -0.06%）→ 是真产业链传导，不是大盘 beta。
# 数据源：腾讯快照只给当日，历史走新浪美股日K（全历史，实测 5805 根）。
US_WATCH = ["NVDA", "AMD", "TSM", "SOXX"]
SINA_US = "https://stock.finance.sina.com.cn/usstock/api/jsonp.php/x/US_MinKService.getDailyK"
sina_us = Client("sina-us", min_interval=0.5, jitter=0.2, retries=2)


def us_daily(symbol: str) -> list[dict]:
    """美股日线（新浪，全历史）。返回 [{date, close}]，已排序。"""
    r = sina_us.get(SINA_US, params={"symbol": symbol},
                    headers={"Referer": "https://finance.sina.com.cn/"})
    import json as _j
    import re as _re
    m = _re.search(r"x\((\[.*\])\)", r.text, _re.S)
    if not m:
        return []
    try:
        rows = _j.loads(m.group(1))
    except Exception:  # noqa: BLE001
        return []
    out = []
    for x in rows:
        try:
            out.append({"date": x["d"], "close": float(x["c"])})
        except (KeyError, TypeError, ValueError):
            continue          # noqa: BLE001 同上
    out.sort(key=lambda z: z["date"])
    return out


def us_overnight(tdate: str) -> dict:
    """返回 T 日 A 股开盘前最后一个美股交易日的单日涨跌幅（%）。

    ⚠️ 必须做异常值处理：新浪美股偶有复权/拆股造成的假暴跌
    （实测 2026-11-06 SOXX 出现 -70.72%，实际是数据源问题）。
    超过 ±15% 一律视为脏数据丢弃。
    """
    out = {}
    for sym in US_WATCH:
        try:
            rows = us_daily(sym)
        except Exception as e:  # noqa: BLE001
            out[sym] = {"chg": None, "date": None, "err": str(e)[:60]}
            continue
        ds = [r for r in rows if r["date"] < tdate]
        if len(ds) < 2:
            out[sym] = {"chg": None, "date": None}
            continue
        d1, d0 = ds[-1], ds[-2]
        chg = (d1["close"] / d0["close"] - 1) * 100 if d0["close"] else None
        if chg is not None and abs(chg) > 15:
            out[sym] = {"chg": None, "date": d1["date"], "dirty": round(chg, 2)}
            continue
        out[sym] = {"chg": round(chg, 2) if chg is not None else None, "date": d1["date"],
                    "close": d1["close"]}
    return out
