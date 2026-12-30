# -*- coding: utf-8 -*-
"""
get-data/cffex_rtj.py
=====================
中金所「每日行情」文件下载与解析。

为什么用它
----------
中金所的每个交易日行情文件（`YYYYMMDD_1.csv`）里**同时**包含：
  * 股指期货 IM/IC/IF/IH 的全部挂牌合约（开盘/收盘/结算/持仓）
  * 股指期权 MO/IO/HO 的全部挂牌合约（含各行权价结算价、Delta）
一份文件即可同时支撑「IM 基差率」与「MO 隐波曲面」两条链路，且是交易所原始数据，
不存在第三方接口的复权、插值、口径漂移问题。

文件地址
--------
    http://www.cffex.com.cn/sj/hqsj/rtj/{YYYYMM}/{DD}/{YYYYMMDD}_1.csv
编码为 GBK，表头 14 列，但期货行只有 13 列（无 Delta 列）。

落盘
----
    get-data/cache/cffex_rtj/YYYYMMDD_1.csv
"""

from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime

import pandas as pd

from common import CFFEX_CACHE, http_get, read_text_auto

BASE = "http://www.cffex.com.cn/sj/hqsj/rtj"
FIELD_FUTURES = [
    "code",
    "open",
    "high",
    "low",
    "volume",
    "turnover",
    "open_interest",
    "oi_change",
    "close",
    "settle",
    "prev_settle",
    "chg1",
    "chg2",
]

RE_FUT = re.compile(r"^([A-Z]{1,2})(\d{4})$")
RE_OPT = re.compile(r"^([A-Z]{1,2})(\d{4})-([CP])-(\d+)$")


def _url(date: str) -> str:
    y, m, d = date.split("-")
    return f"{BASE}/{y}{m}/{d}/{y}{m}{d}_1.csv"


def _num(x: str):
    x = x.strip()
    if x in ("", "-", "--", "----"):
        return None
    try:
        return float(x)
    except ValueError:
        return None


# --------------------------------------------------------------------------
# 下载
# --------------------------------------------------------------------------
#: 负缓存：确认「中金所没有这一天」的日期（一行一个 YYYYMMDD）。
#: 目的只有一个 —— **别每次巡检都为不存在的日期重发请求**。
_MISSING = CFFEX_CACHE / "_missing.txt"
_missing_lock = threading.Lock()
_missing_cache: set[str] | None = None
#: 近 N 天内的失败**不进**负缓存（当天文件可能只是还没发布，次日应重试）
_RETRY_WINDOW_DAYS = 3


def _load_missing() -> set[str]:
    global _missing_cache
    if _missing_cache is None:
        try:
            _missing_cache = {ln.strip() for ln in
                              _MISSING.read_text(encoding="utf-8").splitlines()
                              if ln.strip()}
        except FileNotFoundError:
            _missing_cache = set()
        except Exception:  # noqa: BLE001
            _missing_cache = set()
    return _missing_cache


def _note_missing(date8: str) -> None:
    """记下「这天没有数据」。近几天的失败不记 —— 可能只是还没发布。"""
    global _missing_cache
    try:
        d = datetime.strptime(date8, "%Y%m%d").date()
    except ValueError:
        return
    if (date.today() - d).days <= _RETRY_WINDOW_DAYS:
        return
    with _missing_lock:
        miss = _load_missing()
        if date8 in miss:
            return
        miss.add(date8)
    try:
        _MISSING.parent.mkdir(parents=True, exist_ok=True)
        with _MISSING.open("a", encoding="utf-8") as f:
            f.write(date8 + "\n")
    except Exception:  # noqa: BLE001
        pass


def _bytes_valid(raw: bytes | None) -> bool:
    """校验「这是一份中金所行情 CSV」，而不是「网页错误」页。

    ⚠️ 2026-11-30 实测踩坑：当天文件尚未发布时，中金所返回的是
    **HTTP 200 + 一个「网页错误」HTML**（约 2.1 KB），而 `cached_binary`
    会把任何非空响应**原样写进缓存**。之后 `parse_day` 解析出 0 行 →
    该市场面板推进不了，且下次命中缓存还会继续读这个坏文件。

    ★ 判据要**先解码再判**（GBK 报头 `合...` 不是 ASCII），且只在**下载后**用；
      历史上已有的 2002~2010 坏文件（共 1983 个，都是这种 2.1 KB 错误页）
      **不要**因为校验失败就删/重下 —— 那些日期中金所本来就没有数据，
      `parse_day` 解析 0 行自然跳过，删了反而每次巡检重下 1500+ 个 404。
    """
    if not raw or len(raw) < 64:
        return False
    try:
        text = read_text_auto(raw)
    except Exception:  # noqa: BLE001
        return False
    head = text.lstrip()[:200].lower()
    if head.startswith("<") or "<html" in head or "<!doctype" in head:
        return False
    hit = 0
    for line in text.splitlines():
        code = line.split(",")[0].strip()
        if RE_FUT.match(code) or RE_OPT.match(code):
            hit += 1
            if hit >= 3:
                return True
    return hit > 0


def download_one(date: str, *, force: bool = False) -> bool:
    """下一天的中金所行情。**先校验再落盘** —— 绝不写入错误页，也绝不删已有文件。

    ⚠️ 不用 `cached_binary`：它「拿到什么就写什么」。这里改成先读进内存、
      校验通过才写盘，从而**不产生任何删除操作**（沙箱对批量 unlink 有阈值，
      而校验失败时删文件本来也没必要 —— 不写就行了）。

    ★ 负缓存（2026-12-04 加）：确认「中金所本来没有这一天」的日期记进
      `_missing.txt`，下次不再发请求。起因是 2026-12-01 一个错误修法删掉了
      21 个 2004 年的坏文件，之后每次巡检都为这 21 天重发请求；
      而中金所站点会**超时**（不是快速 404），单次 25s × 3 重试 × 21 天
      ≈ 数分钟，把一次巡检从 2.5 分钟拖到 11 分钟以上。
    """
    date8 = date.replace("-", "")
    path = CFFEX_CACHE / f"{date8}_1.csv"

    if path.exists() and path.stat().st_size > 0 and not force:
        return True                       # 命中缓存（可能是历史坏文件，交给 parse 跳过）

    if not force and date8 in _load_missing():
        return False                      # 已知「这天没有数据」→ 不再发请求

    raw = http_get(_url(date), timeout=25, retries=3)
    if not raw:
        _note_missing(date8)
        return False
    if not _bytes_valid(raw):
        #: 源还没发布（或那天本来就没数据）→ **不写盘**，直接判失败
        _note_missing(date8)
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".csv.tmp")
    tmp.write_bytes(raw)
    tmp.replace(path)                     # 原子替换，避免半截文件
    return True


def download_range(dates: list[str], *, force: bool = False, workers: int = 8) -> dict:
    """并发下载一批交易日的行情文件，返回 {新增/命中统计}。"""
    before = {p.name for p in CFFEX_CACHE.glob("*_1.csv")}
    ok, fail = 0, []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(download_one, d, force=force): d for d in dates}
        for f in as_completed(futs):
            d = futs[f]
            try:
                if f.result():
                    ok += 1
                else:
                    fail.append(d)
            except Exception:  # noqa: BLE001
                fail.append(d)
    after = {p.name for p in CFFEX_CACHE.glob("*_1.csv")}
    return {"ok": ok, "fail": fail, "new_files": len(after - before), "cached_total": len(after)}


# --------------------------------------------------------------------------
# 解析
# --------------------------------------------------------------------------
def available_dates() -> list[str]:
    """缓存里有的交易日（**按文件名，不按内容校验**）。

    ★ 为什么不做内容校验：2002~2010 有 1983 个历史文件是 2.1 KB 的「网页错误」页
      （那些年份中金所本来没数据）。若在这里过滤掉，`refresh.py` 的
      `todo = want - have` 会把它们全部判为「缺失」→ 每次巡检重下 1500+ 个无效请求。
      正确的做法是**交给 `parse_day`**：解析出 0 行 → 该日无数据 → 面板自然跳过。
    """
    out = []
    for p in CFFEX_CACHE.glob("*_1.csv"):
        s = p.name.split("_")[0]
        if len(s) == 8 and s.isdigit():
            out.append(f"{s[:4]}-{s[4:6]}-{s[6:]}")
    #: ★ 负缓存里的日期也算「有」（已知不存在），否则 refresh 的 todo 会永远包含它们
    for s in _load_missing():
        if len(s) == 8 and s.isdigit():
            out.append(f"{s[:4]}-{s[4:6]}-{s[6:]}")
    return sorted(out)


def parse_day(date: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    解析某一天的行情文件。

    返回 (futures, options)：
      futures: product, month, code, open/high/low/close/settle/volume/open_interest/...
      options: product, month, cp, strike, close, settle, volume, open_interest, delta
    """
    date8 = date.replace("-", "")
    path = CFFEX_CACHE / f"{date8}_1.csv"
    if not path.exists():
        return pd.DataFrame(), pd.DataFrame()

    text = read_text_auto(path.read_bytes())
    futs, opts = [], []
    for line in text.splitlines()[1:]:
        if not line.strip():
            continue
        f = [x.strip() for x in line.split(",")]
        if not f or not f[0]:
            continue
        code = f[0]
        mf = RE_FUT.match(code)
        if mf and len(f) >= 13:
            prod, mon = mf.group(1), mf.group(2)
            rec = {"product": prod, "month": mon, "code": code}
            for i, name in enumerate(FIELD_FUTURES[1:], start=1):
                rec[name] = _num(f[i]) if i < len(f) else None
            futs.append(rec)
            continue
        mo = RE_OPT.match(code)
        if mo and len(f) >= 14:
            prod, mon, cp, strike = mo.group(1), mo.group(2), mo.group(3), int(mo.group(4))
            opts.append(
                {
                    "product": prod,
                    "month": mon,
                    "cp": cp,
                    "strike": strike,
                    "code": code,
                    "volume": _num(f[4]),
                    "open_interest": _num(f[6]),
                    "close": _num(f[8]),
                    "settle": _num(f[9]),
                    "prev_settle": _num(f[10]),
                    "delta": _num(f[13]),
                }
            )

    df_f = pd.DataFrame(futs)
    df_o = pd.DataFrame(opts)
    if len(df_f):
        df_f.insert(0, "date", date)
    if len(df_o):
        df_o.insert(0, "date", date)
    return df_f, df_o


def load_futures(dates: list[str] | None = None, product: str = "IM") -> pd.DataFrame:
    dates = dates or available_dates()
    frames = []
    for d in dates:
        fut, _ = parse_day(d)
        if len(fut):
            frames.append(fut[fut["product"] == product])
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def load_options(dates: list[str] | None = None, product: str = "MO") -> pd.DataFrame:
    dates = dates or available_dates()
    frames = []
    for d in dates:
        _, opt = parse_day(d)
        if len(opt):
            frames.append(opt[opt["product"] == product])
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)
