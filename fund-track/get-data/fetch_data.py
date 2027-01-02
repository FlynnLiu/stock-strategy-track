#!/usr/bin/env python3
"""
行情获取通用入口（腾讯财经 K 线 API）
统一提供指数/ETF 日K数据，供各模块复用（本项目的行情统一走这里）。

⚠️ 缓存坑（务必知悉）：腾讯 CDN 以 **param 整串**为缓存键，**额外 query 参数会被忽略**。
   当新增的 `_=`/`_t=` 等参数无效时仍会返回**过期快照**——典型症状：同一 URL 在 TTL 内
   重复调用拿不到当日 K 线（实测：同日 16:20 请求后，16:50 再调用仍止于前一交易日，
   而改 limit/start/end 任一字段即立刻拿到当日数据）。因此凡是**需要当日数据**的调用，
   必须传 `fresh=True`（对 limit 做运行时微扰 → 每次都是新 URL；limit 只需"足够大"，
   微扰不影响返回内容）。

⚠️ **另一个更隐蔽的坑（2026-10-08 实测）：`end` 传「远期未来」时会静默返回旧快照**，
   **limit 微扰救不了**。实测 `sh000300`：`end=今天` → 182 根含当天；`end=2030-01-01`
   → 181 根**止于上一交易日**。症状是"每日更新看起来成功、却永远差一天"
   （`fetch_main_table.py` 会打印「无待补交易日」）。现已在本函数内**统一把远期 end
   收口到今天**（日K本无未来数据，截断不改变语义），调用方不必再自行注意。

⚠️ **第三条坑（2026-10-14 实测）：`web.ifzq.gtimg.cn` 会被腾讯 WAF 拦截（HTTP 501）**，
   **与代理、header 都无关** —— 直连/走代理、加不加 Referer 一律 501，响应头是
   `server: stgw` + 跳转 `waf.tencent.com/501page.html`（WAF 挑战页）。
   同一路径换个 host **立刻 200**，且返回的数据结构**完全一致**：
     `web.ifzq.gtimg.cn/…`        → 501 ✗（原主域名）
     `ifzq.gtimg.cn/…`            → 200 ✓
     `proxy.finance.qq.com/ifzqgtimg/…` → 200 ✓
   → 故改为**按 `_TENCENT_HOSTS` 顺序做多域名回退**（各域可用性是动态变化的，单点必挂）。
   主域名成功时**不打印**（零额外开销）；发生回退才告警。

用法：
    python get-data/fetch_data.py sh000688 2026-01-01 2026-08-24
    python get-data/fetch_data.py sz399006 2020-07-23 2026-08-24 1600
"""
import json
import sys
import time
import urllib.request
from datetime import datetime

# 腾讯 K 线候选域名（顺序 = 优先级）。见文件头「第三条坑」。
# ⚠️ 只改这一个元组即可调整优先级；各条目是「host(+可选路径前缀)」，后面统一接
#    `/appstock/app/fqkline/get?param=…`。
_TENCENT_HOSTS = (
    "ifzq.gtimg.cn",                       # 主用（2026-10-14 起）
    "proxy.finance.qq.com/ifzqgtimg",      # 备选
    "web.ifzq.gtimg.cn",                   # 原主域名，保留（WAF 可能解封）
)


def kline(code: str, start: str, end: str, limit: int = 400, fresh: bool = False) -> list[dict]:
    """腾讯日K（前复权）：返回 [{date, open, close, high, low, volume}] 升序

    fresh=True → 追加运行时微扰，规避 CDN 整串缓存（需要含当日 K 线时必须开启）。

    **多域名回退**：按 `_TENCENT_HOSTS` 顺序尝试，第一个能返回**非空**数据即用。
    - 全部域名都抛异常（网络/WAF）→ `RuntimeError`（真故障，绝不静默返回空）
    - 有域名应答正常但区间内**确实没有交易日** → 返回 `[]`（合法空，交给调用方判断）
    ⚠️ 这条区分很重要：**「拿不到」和「真的没有」必须分开**，否则会把故障当空数据写进库。

    ⚠️ **`end` 传"远期未来"会静默漏掉当天**（2026-10-08 实测，比 fresh 微扰更隐蔽）：
       同一 `param` 串里若 `end` 是远期日期（如 `2030-01-01`），腾讯侧返回的是**缓存的快照**，
       `limit` 微扰**救不了** —— 实测 `sh000300`：
         end=2026-10-08（今天） → 182 根，含当天 ✓
         end=2030-01-01（远期） → 181 根，**止于上一交易日** ✗
       后果：每日更新"看起来成功"却永远差一天（`fetch_main_table` 会打印"无待补交易日"）。
       → 故此处**统一把远期 end 收口到今天**（日K本就没有未来数据，截断不改变语义）。
    """
    today = datetime.now().strftime("%Y-%m-%d")
    if end > today:
        end = today                                # 见上方说明：远期 end 命中旧快照
    if fresh:
        limit += int(time.time()) % 97             # 微扰：同一 URL 不再复用 CDN 缓存
    param = f"{code},day,{start},{end},{limit},qfq"

    errs, empties = [], []
    for hi, host in enumerate(_TENCENT_HOSTS):
        url = f"https://{host}/appstock/app/fqkline/get?param={param}"
        for attempt in (1, 2):                     # 同域名再试一次，应对瞬时抖动
            try:
                req = urllib.request.Request(url)
                req.add_header("User-Agent", "Mozilla/5.0")
                raw = urllib.request.urlopen(req, timeout=25).read().decode("utf-8")
                d = json.loads(raw)
            except Exception as e:                 # noqa: BLE001
                errs.append(f"{host}(第{attempt}次): {type(e).__name__} {e}")
                continue                           # → 重试；两次都失败则换域名
            node = (d.get("data") or {}).get(code) or {}
            days = node.get("day") or node.get("qfqday") or []
            if days:
                if hi > 0 or empties:
                    print(f"     ⚠️ 腾讯 K 线已回退到 {host}"
                          f"（先前失败：{'; '.join(errs[-2:] + empties) or '无'}）")
                return [
                    {"date": r[0], "open": float(r[1]), "close": float(r[2]),
                     "high": float(r[3]), "low": float(r[4]), "volume": float(r[5])}
                    for r in days
                ]
            empties.append(host)                   # 该域名应答正常，只是区间内无数据
            break                                  # → 换下一个域名确认

    if empties:                                    # 至少一个域名能正常应答 → 合法空
        return []
    raise RuntimeError("腾讯 K 线全部域名均失败：" + " | ".join(errs))


if __name__ == "__main__":
    code = sys.argv[1] if len(sys.argv) > 1 else "sz399006"
    start = sys.argv[2] if len(sys.argv) > 2 else "2026-01-01"
    end = sys.argv[3] if len(sys.argv) > 3 else "2026-08-24"
    limit = int(sys.argv[4]) if len(sys.argv) > 4 else 400
    rows = kline(code, start, end, limit)
    print(f"{code} 共 {len(rows)} 条: {rows[0]['date']} ~ {rows[-1]['date']}")
    for r in rows[-5:]:
        print(f"  {r['date']} close={r['close']} vol={r['volume']:.0f}")
