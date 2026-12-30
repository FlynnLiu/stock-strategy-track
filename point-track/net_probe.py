#!/usr/bin/env python3
"""point-track · 出网路径自动择优（2026-11-28）

## 为什么需要

`fetch_kline` 默认**直连**（`SESSION.trust_env=False`），原因是历史上的事故：
本机代理端口由宿主进程分配、每次重启都变，后台服务继承启动那一刻的 env，
端口一换就全部失败而进程看起来还在正常跑。

但 2026-11-28 遇到相反的问题：**直连 DNS 解析要 90 秒**，而走代理 0.6 秒。
服务每只票都要请求一次报价，于是 52 只票一轮要 52×90s ——
远超 120s 单轮预算，每轮只能处理 3 只，pools.json 一直是残缺的
（表现为「更新 3 只」，页面几乎空白）。

## 做法

启动时各用**一次真实 HTTPS 请求**测两条路（各给 6s 上限），选快的那个，
把结论写到 stdout（`1` = 用代理 / `0` = 直连），由 `track.sh` 导出成
`PT_USE_PROXY`。

- 两条都失败 → 输出 `0`（保持历史默认行为，不引入新失败点）
- 代理成功但更慢 → 输出 `0`
- 探测总耗时上限 ≈ 12s，只在启动时发生一次

## 为什么不在 service 运行中动态切换

切换要让 `fetch_kline` 的 module-level SESSION 改 `trust_env`，
而它同时被 rebuild / 各个对比脚本共用 —— 运行中改写共享状态容易出
「某个脚本莫名其妙走了代理」。启动时定一次，语义简单、可复现。

用法：
    python net_probe.py        # 打印 1 或 0
    python net_probe.py -v     # 附两条路的耗时
"""
from __future__ import annotations

import sys
import time

import requests

URL = "https://qt.gtimg.cn/q=sh600183"
TIMEOUT = 6.0


def probe(use_proxy: bool) -> tuple[bool, float]:
    """→ (成功, 耗时秒)"""
    s = requests.Session()
    s.trust_env = use_proxy
    s.headers.update({"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"})
    t = time.time()
    try:
        r = s.get(URL, timeout=TIMEOUT)
        ok = r.status_code == 200 and len(r.text) > 20
    except Exception:                                    # noqa: BLE001
        ok = False
    finally:
        s.close()
    return ok, time.time() - t


def main() -> None:
    verbose = "-v" in sys.argv
    d_ok, d_t = probe(False)
    p_ok, p_t = probe(True)
    if verbose:
        print(f"  direct  ok={d_ok} {d_t:.2f}s", file=sys.stderr)
        print(f"  proxy   ok={p_ok} {p_t:.2f}s", file=sys.stderr)
    # 只有「代理通 且 直连不通或明显更慢」才切代理
    if p_ok and (not d_ok or p_t < d_t * 0.5):
        print("1")
    else:
        print("0")


if __name__ == "__main__":
    main()
