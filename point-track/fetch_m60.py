#!/usr/bin/env python3
"""point-track · 更新 data/m60.json（2026-11-25 新增）

## 为什么需要这个脚本

`backtest.get_ctx()` 从 `data/m60.json` 读 60 分钟数据注入 ctx，
而 `rebuild_accounts.py` 是**现场** `FK.fetch_60m()` 抓的。

两边数据源不同 → 口径会分叉。2026-11-25 校验时发现：
`data/m60.json` **停留在 2026-11-23 15:00**（两天没更新），
于是回测里 11-24 / 11-25 的 `m60_hist` 全为 `None`
→ `m60up = False` → **这两天完全不产生买入信号**。
而重建却能买（它现场抓的是最新数据）。

后果：回测数字（13.52%）与模拟仓不是同一套数据算的，
并且恰好避开了 11-25 这个大跌日 —— 等于高估了策略的避险力。

## 用法

    python fetch_m60.py            # 更新 watchlist 里的 45 只
    python fetch_m60.py --all      # 同时保留 m60.json 里其他标的的旧数据

⚠️ 必须与 `fetch_kline.py` 一起跑：30min 和 60min 的窗口要同一天，
   否则 `align_m30` 会对不齐、`m60_hist` 的下标映射出错。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "get-data"))

import fetch_kline as FK                                  # noqa: E402

DATA = HERE / "data"
OUT = DATA / "m60.json"


def main() -> None:
    # 2026-12-19：回测扩展标的（backtest_watchlist.json）也必须有 m60，
    # 否则 backtest.get_ctx 注入空 m60 → 策略1 的「60min 红柱」条件恒 False。
    wl = FK.load_backtest_stocks()
    codes = [s["code"] for s in wl]
    names = {s["code"]: s["name"] for s in wl}

    old: dict = {}
    if OUT.exists():
        try:
            old = json.loads(OUT.read_text(encoding="utf-8"))
        except Exception:                                # noqa: BLE001
            old = {}
    print(f"现有 m60.json：{len(old)} 只")
    if old:
        sample = next(iter(old.values()))
        if sample:
            print(f"  旧数据末端：{sample[-1].get('dt')}")

    out = dict(old)          # 保底：抓失败的标的保留旧数据
    ok = fail = 0
    for k, code in enumerate(codes, 1):
        try:
            daily = FK.fetch_daily(code)
            bars = FK.align_m30(daily, FK.fetch_60m(code))
            if not bars:
                raise ValueError("空数据")
            out[code] = bars
            ok += 1
            if k % 10 == 0 or k == len(codes):
                print(f"  [{k}/{len(codes)}] {code} {names.get(code,'')}"
                      f" → {len(bars)} 根，末根 {bars[-1]['dt']}")
        except Exception as e:                           # noqa: BLE001
            fail += 1
            print(f"  ❌ {code} {names.get(code,'')}: {e}（保留旧数据）")
        time.sleep(0.15)

    OUT.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    print(f"\n完成：成功 {ok}、失败 {fail}、写入 {len(out)} 只 → {OUT}")
    sample = out.get(codes[0]) or []
    if sample:
        print(f"新数据末端：{sample[-1].get('dt')}")


if __name__ == "__main__":
    main()
