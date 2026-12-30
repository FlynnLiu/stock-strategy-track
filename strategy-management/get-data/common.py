# -*- coding: utf-8 -*-
"""
get-data/common.py
==================
数据层公共工具：路径约定、本地缓存、HTTP 重试、交易日历。

设计原则
--------
1. 所有数据获取逻辑一律放在 get-data/ 下，策略目录只消费「已落盘的面板数据」。
2. 任何一次网络请求都必须先落盘为缓存文件；命中缓存则不再发起请求，
   保证「同一个交易日的结果可复现」，也让策略回测可以离线重跑。
3. 上层模块（cffex_rtj / index_quote / ...）只暴露「取数函数」，
   不负责拼接业务指标——业务指标在 iv_surface.py / build_panel.py 里算。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pandas as pd
import requests

# --------------------------------------------------------------------------
# 路径约定
# --------------------------------------------------------------------------
GET_DATA_DIR = Path(__file__).resolve().parent
CACHE_DIR = GET_DATA_DIR / "cache"          # 原始数据缓存（中金所 csv、行情 json）
DATA_DIR = GET_DATA_DIR / "data"            # 派生面板数据（给策略消费）
CFFEX_CACHE = CACHE_DIR / "cffex_rtj"       # 中金所每日行情原始文件
MARKET_CACHE = CACHE_DIR / "market"         # 指数 / 期货行情

for _d in (CACHE_DIR, DATA_DIR, CFFEX_CACHE, MARKET_CACHE):
    _d.mkdir(parents=True, exist_ok=True)

STRATEGY_ROOT = GET_DATA_DIR.parent

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

_session = requests.Session()
_session.headers.update({"User-Agent": UA, "Connection": "keep-alive"})


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def http_get(url: str, *, timeout: int = 20, retries: int = 4, backoff: float = 0.8) -> bytes | None:
    """带重试的 GET，返回原始 bytes（None 表示最终失败）。"""
    last_err = None
    for i in range(retries):
        try:
            r = _session.get(url, timeout=timeout)
            if r.status_code == 200 and r.content:
                return r.content
            last_err = f"HTTP {r.status_code}"
        except Exception as e:  # noqa: BLE001
            last_err = f"{type(e).__name__}: {e}"
        time.sleep(backoff * (2**i))
    if last_err:
        print(f"    [warn] GET 失败 {url} -> {last_err}")
    return None


def cached_binary(url: str, path: Path, *, force: bool = False, **kw) -> bytes | None:
    """下载并缓存二进制内容；已存在则直接读缓存。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > 0 and not force:
        return path.read_bytes()
    data = http_get(url, **kw)
    if data:
        path.write_bytes(data)
    return data


def cached_json(url: str, path: Path, *, force: bool = False, **kw):
    raw = cached_binary(url, path, force=force, **kw)
    if raw is None:
        return None
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return None


def read_text_auto(raw: bytes) -> str:
    """中金所文件是 GBK，指数接口是 UTF-8，这里做自适应解码。"""
    for enc in ("utf-8-sig", "gbk", "utf-8"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


# --------------------------------------------------------------------------
# 交易日历
# --------------------------------------------------------------------------
def trading_days(start: str, end: str, index_symbol: str = "sh000852") -> list[str]:
    """
    取 [start, end] 区间内的 A 股交易日（YYYY-MM-DD）。

    直接复用中证 1000 指数日线自带的交易日序列——它本身就是「交易所交易日历」，
    且与 MO/IM 的交易日完全一致，避免自己去维护节假日表。
    """
    from index_quote import index_daily  # 延迟导入，避免循环依赖

    df = index_daily(index_symbol)
    d = pd.to_datetime(df["date"])
    mask = (d >= pd.Timestamp(start)) & (d <= pd.Timestamp(end))
    return [x.strftime("%Y-%m-%d") for x in d[mask]]


def ym(df: pd.DataFrame | None = None) -> pd.DataFrame:
    return df


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------
def third_friday(year: int, month: int) -> pd.Timestamp:
    """某年某月的第三个星期五——中金所股指期货/期权的最后交易日。"""
    d = pd.Timestamp(year=year, month=month, day=1)
    # weekday(): Mon=0 ... Fri=4
    offset = (4 - d.weekday()) % 7
    first_friday = d + pd.Timedelta(days=offset)
    return first_friday + pd.Timedelta(days=14)


def quarter_months_after(year: int, month: int, n: int = 2) -> list[tuple[int, int]]:
    """返回严格晚于 (year, month) 的前 n 个季月（3/6/9/12）。"""
    out: list[tuple[int, int]] = []
    y, m = year, month
    while len(out) < n:
        m += 1
        if m > 12:
            m = 1
            y += 1
        if m in (3, 6, 9, 12):
            out.append((y, m))
    return out
