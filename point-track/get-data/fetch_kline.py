#!/usr/bin/env python3
"""
point-track · 行情抓取（日线 + 30 分钟线）

数据源（实测可用性见 PROJECT.md）：
  日线   前复权  → 腾讯 fqkline（不封 IP，走本目录 tx_api.py）
  30分钟 不复权  → 新浪 CN_MarketDataService.getKLineData（datalen 上限 1023 ≈ 6 个月）
                  ⚠️ 实测其价格与腾讯前复权日线一致（区间内无除权），故可直接对齐

为什么不自己写腾讯 K 线：
  tx_api.py 已踩过 WAF 坑（web.ifzq 会被拦成 501 HTML，
  须用 ifzq.gtimg.cn 且校验 body 前缀），直接复用，不再重复实现。

用法：
    python fetch_kline.py                 # 全部标的
    python fetch_kline.py 300308          # 单只
    python fetch_kline.py --check         # 只检查本地缓存新鲜度
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DATA = ROOT / "data"
# 腾讯日线接口（含 WAF 降级与重试）。2026-11-29 起本模块**自带** tx_api.py + net.py：
# 原先从 `hotspot-track/get-data/` 借用，但热点雷达模块已移除，改为内联以保持自包含。
sys.path.insert(0, str(HERE))
import tx_api as TX          # noqa: E402  腾讯日线/报价（WAF 降级 + 重试）

# ===== 沪市 ETF 的 secid 前缀修正（2026-11-28 加入 ETF 主池时新增）=====
# `tx_api.secid` 只把 6/9 开头判为 sh，**5 开头的沪市基金/ETF 会落到 sz**
# （512100 / 510500 / 563230 / 588xxx 全部中招）→ 腾讯返回空，报价与日线都拿不到。
# 不改第三方代码，而是用 tx_api 自带的 FORCE_MARKET 扩展点：
# 这是模块级字典，填 {code: "sh"} 就能覆盖前缀判断。
# ⚠️ 它同时影响 TX.klines 和 TX.quotes，所以一处补齐、两条链路都对。
def _patch_tx_secid() -> int:
    """给 5 开头的代码补 sh 前缀 → 返回补了几条

    惰性：只处理 watchlist 里真实出现的代码，不枚举整个 5xxxxx 段。
    """
    n = 0
    try:
        wl = json.loads(WATCHLIST.read_text(encoding="utf-8"))["stocks"]
    except Exception:                                       # noqa: BLE001
        return 0
    for st in wl:
        c = str(st.get("code") or "")
        if c.startswith("5") and c not in TX.FORCE_MARKET:
            TX.FORCE_MARKET[c] = "sh"
            n += 1
    return n

sys.path.insert(0, str(ROOT / "core"))
from split_fix import (detect_split_dates, fix_daily)   # noqa: E402  ETF 份额折算修正
from limits import limit_pct as LIMIT_PCT                # noqa: E402

WATCHLIST = ROOT / "watchlist.json"

# ⚠️ 必须在 WATCHLIST 定义之后调用（函数内部要读它）
_ETF_PATCHED = _patch_tx_secid()

SINA_URL = "https://quotes.sina.cn/cn/api/jsonp_v2.php/x/CN_MarketDataService.getKLineData"
SINA_LEN = 1023              # 上限；30min ≈ 128 个交易日 ≈ 6 个月

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Referer": "https://finance.sina.com.cn",
})
# ⚠️ 默认**直连**，不吃 HTTP_PROXY/HTTPS_PROXY 环境变量。
# 原因（2026-11-23 实测事故）：本机代理端口由宿主进程分配，**每次重启/刷新都会变**
# （见过 51551 → 58653 → 64926 → 50665，最短 12 分钟内就换一次）。
# 后台服务继承的是「启动那一刻」的 env，端口一换就全部 ProxyError / 无法解析域名，
# 而进程看起来还在正常跑 —— 非常难发现。实测直连反而更快（0.2~0.3s vs 0.4s）且稳定。
# 需要走代理时设 PT_USE_PROXY=1 即可恢复旧行为。
SESSION.trust_env = os.environ.get("PT_USE_PROXY", "") == "1"


def sina_prefixed(code: str) -> str:
    """代码 → 新浪 symbol 前缀

    ⚠️ 2026-11-28 补「5 开头 = 沪市基金/ETF」：
    原先只有 6/9→sh、8→bj、其余→sz，于是 563230 / 512100 / 588200 这类
    **沪市 ETF 会被判成 sz**，新浪返回 null（不是报错，是空→静默无数据）。
    实测：sz563230 → null，sh563230 → 有数据。

    A 股代码分配（与本函数相关部分）：
      · 6xxxxx / 9xxxxx → 沪市股票（9 为 B 股）
      · 5xxxxx          → **沪市基金/ETF**（510300/512100/563230/588xxx）
      · 1xxxxx          → 深市基金/ETF（159xxx、16xxxx）
      · 0xx / 3xx       → 深市股票
      · 8xxxxx          → 北交所（83/87/88 开头）
    → 5 开头归 sh，与 8 开头的 bj 不冲突（无 58xxxx 的北交所标的）。
    """
    if code.startswith(("6", "9", "5")):
        return f"sh{code}"
    if code.startswith("8"):
        return f"bj{code}"
    return f"sz{code}"


def _sina_kline(code: str, scale: int, tries: int = 4) -> list[dict]:
    """新浪 K 线通用抓取（scale=30/60），返回升序 bar 列表"""
    last = None
    for i in range(tries):
        try:
            r = SESSION.get(SINA_URL,
                            params={"symbol": sina_prefixed(code), "scale": scale,
                                    "ma": "no", "datalen": SINA_LEN},
                            timeout=20)
            m = re.search(r"\((\[.*\])\)", r.text, re.S)
            if not m:
                raise RuntimeError("jsonp 解析失败")
            body = m.group(1)
            for k in ("day", "open", "high", "low", "close", "volume"):
                body = body.replace(f"{k}:", f'"{k}":')
            arr = json.loads(body)
            out = []
            for x in arr:
                dt = x["day"]
                out.append({
                    "dt": dt, "date": dt[:10],
                    "open": float(x["open"]), "high": float(x["high"]),
                    "low": float(x["low"]), "close": float(x["close"]),
                    "vol": float(x["volume"]),
                })
            out.sort(key=lambda z: z["dt"])
            return out
        except Exception as e:                       # noqa: BLE001
            last = e
            time.sleep(1.2 * (i + 1))
    raise RuntimeError(f"{scale}min 抓取失败 {code}: {type(last).__name__} {last}")


def fetch_60m(code: str, tries: int = 3) -> list[dict]:
    """新浪 60 分钟线（与行情软件同源，避免自己聚合引入复权误差）

    60min bar 的 dt 是结束时刻：10:30 / 11:30 / 14:00 / 15:00，每天 4 根。
    """
    return _sina_kline(code, 60, tries)


def fetch_120m(code: str, tries: int = 3) -> list[dict]:
    """新浪 120 分钟线（每日 2 根：11:30 / 15:00），历史比 60min 更长（约 2 年）"""
    return _sina_kline(code, 120, tries)


def fetch_30m(code: str, tries: int = 4) -> list[dict]:
    """新浪 30 分钟线 → [{dt, date, open, high, low, close, vol}] 升序

    新浪返回 JSONP：var x=([{day:'...',open:'...'},...])，键无引号，需预处理。
    """
    last = None
    for i in range(tries):
        try:
            r = SESSION.get(SINA_URL,
                            params={"symbol": sina_prefixed(code), "scale": 30,
                                    "ma": "no", "datalen": SINA_LEN},
                            timeout=20)
            m = re.search(r"\((\[.*\])\)", r.text, re.S)
            if not m:
                raise RuntimeError("jsonp 解析失败")
            body = m.group(1)
            for k in ("day", "open", "high", "low", "close", "volume"):
                body = body.replace(f"{k}:", f'"{k}":')
            arr = json.loads(body)
            out = []
            for x in arr:
                dt = x["day"]                       # '2026-11-19 15:00:00'
                out.append({
                    "dt": dt, "date": dt[:10],
                    "open": float(x["open"]), "high": float(x["high"]),
                    "low": float(x["low"]), "close": float(x["close"]),
                    "vol": float(x["volume"]),
                })
            out.sort(key=lambda z: z["dt"])
            return out
        except Exception as e:                       # noqa: BLE001
            last = e
            time.sleep(1.2 * (i + 1))
    raise RuntimeError(f"30min 抓取失败 {code}: {type(last).__name__} {last}")


# 每只标的被检测到的份额折算记录 → {code: [[折算日, 比例], ...]}
# 放在模块级，供 fetch_etf.py 等调用方取用（返回值类型不便扩展）。
SPLITS_SEEN: dict[str, list] = {}


def fetch_daily(code: str, count: int = 320) -> list[dict]:
    """腾讯前复权日线 → [{date, open, high, low, close, vol}] 升序

    ⚠️ 对 **ETF/基金**会额外做「份额折算」前复权修正（2026-11-28 起）。

    为什么修在这里而不是调用方：`fetch_daily` 是所有链路的**唯一日线入口**
    （fetch_kline / fetch_m60 / service / rebuild / fetch_etf 全走它）。
    腾讯 `qfq` 只对股票生效，基金不修正 → 折算日出现 −60% 级假跳变。
    在入口处统一修，可以保证"所有地方看到的日线是同一基准"，
    而不是每加一个调用方就要记得补一次（那正是 2026-11-28 差点漏掉的地方）。

    记录写进 `SPLITS_SEEN[code]`，方便排查"为什么历史价格被改过"。
    """
    rows = TX.klines(code, count)                    # 已含多域名回退 + 新浪降级
    out = []
    for r in rows:
        out.append({
            "date": r["date"],
            "open": float(r["open"]), "high": float(r["high"]),
            "low": float(r["low"]), "close": float(r["close"]),
            "vol": float(r.get("vol") or 0),
        })
    out.sort(key=lambda z: z["date"])
    # 折算修正：**先廉价检测，命中才多抓一次盘中数据**
    # 比例必须用盘中 bar 边界算（隔夜不交易 → 接近纯比例）；
    # 用日线边界会把折算当天的真实涨跌吃进比例里，留下 −14% 级残留跳变。
    # 折算极罕见（11 只 ETF 里 3 只），所以在命中分支里多抓 60min，
    # 日常路径零额外开销。
    _dates = detect_split_dates(out, code)
    if _dates:
        try:
            # 用 **30min** 而不是 60min：60min 的首根是 10:30，
            # 30min 的首根是 10:00 —— 后者边界更贴近折算生效时刻，
            # 实测同一只 588200：60min 算出 ×2.971、30min 算出 ×3.048（真值≈3.05）。
            _ref = _sina_kline(code, 30, tries=2)
        except Exception:                               # noqa: BLE001
            _ref = None
        out, _sp = fix_daily(code, out, ref=_ref)
        if _sp:
            SPLITS_SEEN[code] = _sp
    return out


def align_m30(daily: list[dict], m30: list[dict]) -> list[dict]:
    """把不复权的 30 分钟线对齐到**前复权**日线口径。

    ⚠️ 这是个必须做的坑：新浪 30min 是**不复权**原始价，日线是腾讯**前复权**。
    一旦区间内有除权（送转/派息），30min 会出现假跳变 —— 实测：
      · 中微公司 688012 2026-05-29 10:00  453.12 → 299.08（−34%，实为除权）
      · 伯特利 603596 2026-11-10 10:00  27.11 → 19.61（−28%，实为除权）
    不修正的话回测会把除权当暴跌，策略被凭空打止损（中微因此多亏 13 个点）。

    做法：逐日算 factor = 前复权日线收盘 ÷ 当日 30min 最后一根收盘（即原始日收盘）。
    factor 就是该日的前复权乘数（除权后为 1，除权前 <1），乘到当天所有 30min 价格上。
    这样既修掉跳变，又保持日内形态比例不变。
    """
    raw_close = {}
    last_dt = {}
    for b in m30:
        raw_close[b["date"]] = b["close"]          # 升序，最后覆盖即当日收盘
        last_dt[b["date"]] = b["dt"][11:16]

    factor = {}
    # 30min 序列里的**最后一个交易日**：前复权的定义是「最新价即实际价」，
    # 所以这一天的 factor 必然 = 1，任何偏离都说明日线或 30min 有一边是脏的。
    _last_date = m30[-1]["date"] if m30 else None
    _warn: list[str] = []
    for d in daily:
        rc = raw_close.get(d["date"])
        if not rc:
            continue
        # ⚠️ 只有「当日 30min 已经走完（最后一根是 15:00）」才能拿它当原始收盘价。
        # 盘中抓数据时最后一根是 10:30/11:30/14:30，用它算 factor 会把**整天**
        # 的价格错误缩放 —— 2026-11-25 实测：用 14:30 的 123.70 当收盘价、
        # 日线收盘 122.00 → factor=0.986，当天所有 bar 偏高约 1.4%，
        # 于是 m_ma5/m_ma20 的相对大小翻转，`m5dn` 由 True 变 False，
        # 卖出信号直接消失（同一个 bar 回测说不能卖、重建说能卖）。
        # 盘中数据本身就是实时价，不需要也不应该做复权对齐 → factor 取 1。
        if last_dt.get(d["date"]) != "15:00":
            continue
        # ⚠️⚠️ 最新交易日强制 factor = 1（2026-11-26 踩到的严重 bug）：
        # 服务端缓存的「日线」可能是**盘中快照** —— 11-26 那行 close 记的是
        # 盘中某个时刻的价格 60.63，而 30min 已经是最终收盘 58.45。
        # 于是 factor = 60.63/58.45 = 1.037，**当天所有 bar 被放大 3.7%**，
        # 导致「价 ≤ MA5」不成立 → 毕得医药该卖没卖（历史数据算出来是 sell，
        # 服务端算出来是 None，同一根 15:00 bar 给出相反结论）。
        # 前复权下最新一天的实际价就是复权价，factor 必须为 1。
        if d["date"] == _last_date:
            _dev = d["close"] / rc - 1
            if abs(_dev) > 0.005:
                _warn.append(f"{d['date']} 日线 {d['close']} 与 30min {rc} 差 "
                             f"{_dev*100:+.2f}%（日线疑似盘中快照）→ 该日按 factor=1 处理")
            factor[d["date"]] = 1.0
            continue
        factor[d["date"]] = d["close"] / rc
    if _warn:
        ALIGN_WARN.extend(_warn)
    out = []
    for b in m30:
        f = factor.get(b["date"], 1.0)
        out.append({**b,
                    "open": round(b["open"] * f, 4),
                    "high": round(b["high"] * f, 4),
                    "low": round(b["low"] * f, 4),
                    "close": round(b["close"] * f, 4)})
    return out


def check_m30_jumps(daily: list[dict], m30: list[dict],
                    code: str = "") -> list[str]:
    """对齐后仍存在的异常跳变（正常应为 0）

    阈值按**该标的的涨跌幅限制**定（2026-11-28 修）：
    原先固定 12%，对 20% 限制的科创板 ETF 会误报 —— 实测 588170
    2026-07-31 早盘高开 +12.2%（日线 open=1.00/high=1.017，真实行情），
    被当成"残留跳变"报警，反而掩盖真正的折算残留（那才是要抓的）。

    现在：阈值 = 限制 × 1.25 + 2%，即
      10% 限制 → 14.5%（仍能抓到 12% 级异常）
      20% 限制 → 27%  （正常真跳空最高 20%）
      30% 限制 → 39.5%
    """
    lim = LIMIT_PCT(code) if code else 0.10
    thr = lim * 1.25 + 0.02
    bad = []
    for a, b in zip(m30, m30[1:]):
        if a["close"] and abs(b["close"] / a["close"] - 1) > thr:
            bad.append(f"{b['dt']} {a['close']:.2f}→{b['close']:.2f}")
    return bad


ALIGN_WARN: list[str] = []


def check_alignment(daily: list[dict], m30: list[dict]) -> str:
    """校验 30min 与日线是否对齐（抓完立即自检）。

    核心判据：**同一天的 30min 最后一根收盘 == 日线收盘**（差 < 0.05%）。
    不满足说明当天 30min 还没走完（盘中抓的）或对齐失败 ——
    后者会让 factor 算错、整天价格被缩放，进而翻转均线关系、改变信号。
    2026-11-25 就是靠这个差异发现「回测说不能卖、重建说能卖」的根因。
    """
    if not daily or not m30:
        return "无数据"
    last_day = daily[-1]
    same = [b for b in m30 if b["date"] == last_day["date"]]
    if not same:
        return f"⚠️ 30min 缺当日 {last_day['date']} 数据"
    tail = same[-1]
    if tail["dt"][11:16] != "15:00":
        return f"⚠️ 当日 {last_day['date']} 只到 {tail['dt'][11:16]}（未收盘，属正常）"
    dev = tail["close"] / last_day["close"] - 1 if last_day["close"] else 0
    if abs(dev) > 0.0005:
        return (f"❌ 对齐偏差 {dev*100:+.2f}%："
                f"30min末根 {tail['close']:.2f} vs 日线 {last_day['close']:.2f}")
    return ""


def save(code: str, daily: list, m30: list,
         splits: list | None = None) -> None:
    p = DATA / f"{code}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "meta": {"code": code, "built": datetime.now().strftime("%Y-%m-%d %H:%M"),
                 "daily_n": len(daily), "m30_n": len(m30),
                 "daily_range": [daily[0]["date"], daily[-1]["date"]] if daily else [],
                 "m30_range": [m30[0]["dt"], m30[-1]["dt"]] if m30 else [],
                 "source": "日线=腾讯fqkline(qfq) / 30min=新浪(scale=30)"},
        "daily": daily, "m30": m30,
        # 折算记录（只对 ETF 有值）：便于排查"为什么历史价格被改过"
        **({"splits": splits} if splits else {}),
    }, ensure_ascii=False), encoding="utf-8")


def load_watchlist() -> list[dict]:
    if not WATCHLIST.exists():
        raise SystemExit(f"缺少 {WATCHLIST}")
    return json.loads(WATCHLIST.read_text(encoding="utf-8"))["stocks"]


BACKTEST_WATCHLIST = ROOT / "backtest_watchlist.json"


def load_backtest_stocks() -> list[dict]:
    """回测全集 = 底池 watchlist + 回测扩展 `backtest_watchlist.json`（按 code 去重）。

    ⚠️ 只有**回测相关脚本**（fetch_kline / fetch_m60 / backtest / build 回测页）用它；
       实时轮询 service 仍只走 `load_watchlist()` —— 扩展标的绝不进底池/模拟仓。
    """
    out: list[dict] = []
    seen: set[str] = set()
    for s in load_watchlist():
        c = str(s["code"])
        if c not in seen:
            seen.add(c)
            out.append(s)
    if BACKTEST_WATCHLIST.exists():
        for s in (json.loads(BACKTEST_WATCHLIST.read_text(encoding="utf-8")).get("stocks") or []):
            c = str(s["code"])
            if c not in seen:
                seen.add(c)
                out.append({"code": c, "name": s["name"], "kind": s.get("kind", "stock")})
    return out


ALIGN_BAD: list[str] = []


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    stocks = load_backtest_stocks()
    if args:
        stocks = [s for s in stocks if s["code"] in args]
    if "--check" in sys.argv:
        print(f"{'代码':8s}{'名称':12s}{'日线':>6s}{'30min':>7s}  区间")
        for s in stocks:
            p = DATA / f"{s['code']}.json"
            if not p.exists():
                print(f"{s['code']:8s}{s['name']:12s}   —  未缓存")
                continue
            d = json.loads(p.read_text(encoding="utf-8"))
            m = d["meta"]
            print(f"{s['code']:8s}{s['name']:12s}{m['daily_n']:>6d}{m['m30_n']:>7d}  "
                  f"日线 {m['daily_range'][0]}~{m['daily_range'][1]}  "
                  f"30m {m['m30_range'][0][:10]}~{m['m30_range'][1][:10]}")
        return

    for s in stocks:
        code, name = s["code"], s["name"]
        try:
            daily = fetch_daily(code)
            m30 = fetch_30m(code)
        except Exception as e:                        # noqa: BLE001
            print(f"✗ {code} {name}: {e}")
            continue
        if not daily or not m30:
            print(f"✗ {code} {name}: 数据为空")
            continue
        # fetch_daily 内部已对 ETF 做完份额折算修正（见其 docstring），
        # 这里只需 align_m30 —— 它是「用日线反推 factor」，会把 30min 自动拉正。
        daily, _splits = fix_daily(code, daily)
        m30 = align_m30(daily, m30)                    # 复权对齐（去掉除权假跳变）
        jumps = check_m30_jumps(daily, m30, code)
        save(code, daily, m30, splits=SPLITS_SEEN.get(code) or _splits)
        tag = f"  ⚠️ 残留跳变 {len(jumps)}: {jumps[0]}" if jumps else ""
        if _splits:
            tag += "  🔧折算 " + ",".join(f"{d}×{r}" for d, r in _splits)
        mis = check_alignment(daily, m30)
        if mis:
            tag += f"  {mis}"
            ALIGN_BAD.append(f"{code} {name}: {mis}")
        print(f"✓ {code} {name}: 日线 {len(daily)} 根 / 30min {len(m30)} 根 "
              f"({m30[0]['date']} ~ {m30[-1]['date']}){tag}")
        time.sleep(0.6)                               # 温和节流

    if ALIGN_BAD:
        print(f"\n⚠️ {len(ALIGN_BAD)} 只对齐异常（会影响均线关系、改变信号）：")
        for x in ALIGN_BAD[:10]:
            print(f"   · {x}")
        print("   多数是「盘中抓取」所致，收盘后（15:05 之后）重跑即可。")


if __name__ == "__main__":
    main()
