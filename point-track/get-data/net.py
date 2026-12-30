"""取数底座 —— 会话复用 / 串行节流 / 重试 / 编码。

项目约定：任何外网请求都必须走本模块的 `Client`，不要在 fetch_*.py 里裸用 requests。
理由（实测教训）：
  1. 东财有风控：并发 >5/s、单 IP 连接 ≥10、5 分钟 >300 次会被临时封 IP（表现为连接被重置 / 返回空）。
     因此必须「串行 + 间隔 ≥1s + 抖动 + 复用连接」。
  2. 本机出网偶发 RemoteDisconnected / ProxyError，必须带重试。
  3. 东财/腾讯在偶尔会返回 200 但 body 为空（风控软拦截），这类也要重试。
"""
from __future__ import annotations

import json
import random
import time

import requests

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")


class _NoRetry(Exception):
    """不该重试的失败（风控/WAF）。"""


class Client:
    """一个上游域一个实例，自带节流与重试。"""

    def __init__(self, name: str, min_interval: float = 1.0, jitter: float = 0.5,
                 retries: int = 4, proxy: bool = False):
        self.name = name
        self.min_interval = min_interval
        self.jitter = jitter
        self.retries = retries
        self._last = 0.0
        self.s = requests.Session()
        # 实测：走系统代理会 ProxyError，直连（trust_env=False）稳定
        self.s.trust_env = proxy
        self.s.headers.update({"User-Agent": UA, "Accept": "*/*",
                               "Accept-Language": "zh-CN,zh;q=0.9"})

    def _wait(self):
        gap = self.min_interval + random.uniform(0, self.jitter)
        dt = time.time() - self._last
        if dt < gap:
            time.sleep(gap - dt)
        self._last = time.time()

    def get(self, url: str, params: dict | None = None, headers: dict | None = None,
            timeout: int = 20, encoding: str | None = None, expect_json: bool = False):
        last_err = None
        for attempt in range(self.retries):
            self._wait()
            try:
                r = self.s.get(url, params=params, headers=headers, timeout=timeout)
                if r.status_code in (403, 429, 501):
                    # 风控/WAF 直接拒绝：重试没用，立刻抛出，交给上层换域名
                    raise _NoRetry(f"HTTP {r.status_code}")
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}")
                if encoding:
                    r.encoding = encoding
                if expect_json and not (r.content or b"").strip():
                    raise RuntimeError("empty body")
                return r
            except _NoRetry:
                raise
            except Exception as e:  # noqa: BLE001 - 网络类异常统一重试
                last_err = e
                time.sleep(0.8 * (attempt + 1) + random.uniform(0, 0.6))
        raise RuntimeError(f"[{self.name}] 请求失败 {self.retries} 次: {url} :: {last_err}")

    def get_json(self, url: str, params: dict | None = None, headers: dict | None = None,
                 timeout: int = 20, encoding: str | None = None):
        r = self.get(url, params=params, headers=headers, timeout=timeout,
                     encoding=encoding, expect_json=True)
        return r.json()


def jsonp_to_obj(text: str):
    """东财 search-api-web 返回 `cb({...})`，剥离外层。"""
    i, j = text.find("("), text.rfind(")")
    if i < 0 or j < 0:
        raise ValueError("not jsonp")
    return json.loads(text[i + 1:j])
