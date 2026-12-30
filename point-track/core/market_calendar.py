#!/usr/bin/env python3
"""point-track · 交易日 / 交易时段判定（service.py 与 build.py 共用）

为什么要单独一个模块：轮询服务（决定要不要拉行情）和页面（决定要不要自动刷新）
必须**共用同一套口径**，否则会出现「服务在拉、页面不刷」或反过来的错位。

口径：
  · 交易日 = 周一~周五 且 不在 data/holidays.json 的休市日
  · 时段   = 09:25–11:32、12:57–15:02（比 9:30/11:30/13:00/15:00 各放几分钟余量，
             因为 30 分钟线的「正在形成 bar」要在收盘前后各留一点窗口）
"""
from __future__ import annotations

import json
from datetime import datetime, time as dtime, timedelta
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"
HOLIDAYS = DATA / "holidays.json"

# 末端 11:32 → 11:36（2026-12-08）：11:30 的 bar 要 3 分钟定稿，
# 轮次落在 11:33 才能用上最后一根；原 11:32 会把这一轮挡在时段外。
MORNING = (dtime(9, 25), dtime(11, 36))
AFTERNOON = (dtime(12, 57), dtime(15, 2))

_cache: dict | None = None


def holidays() -> set[str]:
    global _cache
    if _cache is None:
        try:
            _cache = json.loads(HOLIDAYS.read_text(encoding="utf-8"))
        except Exception:                       # noqa: BLE001
            _cache = {}
    out: set[str] = set()
    for k, v in _cache.items():
        if k.startswith("_") or not isinstance(v, list):
            continue
        out.update(v)
    return out


def reload_holidays() -> None:
    """文件改过后清缓存（服务运行中换年份不用重启）"""
    global _cache
    _cache = None


def is_trading_day(now: datetime | None = None) -> bool:
    now = now or datetime.now()
    if now.weekday() >= 5:
        return False
    return now.strftime("%Y-%m-%d") not in holidays()


def in_session(now: datetime | None = None) -> bool:
    now = now or datetime.now()
    if not is_trading_day(now):
        return False
    t = now.time()
    return MORNING[0] <= t <= MORNING[1] or AFTERNOON[0] <= t <= AFTERNOON[1]


def session_state(now: datetime | None = None) -> tuple[str, str]:
    """→ (状态码, 中文说明)。页面和 /status 都用它，保证说法一致。"""
    now = now or datetime.now()
    t = now.time()
    if now.weekday() >= 5:
        return "closed", "周末休市"
    if not is_trading_day(now):
        return "holiday", "节假日休市"
    if t < MORNING[0]:
        return "pre", "盘前"
    if MORNING[0] <= t <= MORNING[1]:
        return "open", "盘中"
    if MORNING[1] < t < AFTERNOON[0]:
        return "lunch", "午间休市"
    if AFTERNOON[0] <= t <= AFTERNOON[1]:
        return "open", "盘中"
    return "post", "已收盘"


def next_session_start(now: datetime | None = None) -> datetime:
    """下一次「开始轮询」的时刻（盘前/午休/收盘后/休市都适用）"""
    now = now or datetime.now()
    if in_session(now):
        return now
    for k in range(0, 30):
        d = (now + timedelta(days=k)).date()
        day = datetime.combine(d, dtime(0, 0))
        if not is_trading_day(day):
            continue
        if k == 0:
            t = now.time()
            if t < MORNING[0]:
                return datetime.combine(d, MORNING[0])
            if MORNING[1] < t < AFTERNOON[0]:
                return datetime.combine(d, AFTERNOON[0])
            if t > AFTERNOON[1]:
                continue
        elif k > 0:
            return datetime.combine(d, MORNING[0])
    return now


def next_session_text(now: datetime | None = None) -> str:
    """→「11-23 09:25」这种给人看的短格式"""
    return next_session_start(now).strftime("%m-%d %H:%M")
