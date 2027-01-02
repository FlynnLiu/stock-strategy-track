#!/usr/bin/env python3
"""
东财 / 中金所 取数统一入口 —— 本项目**所有** A 股数据获取的公共底座。

项目约定：任何数据获取方法解耦到 get-data/，其他模块调用本目录方法，不得重复实现。
本文件提供四类底座能力：

  1. `em_get()`  东财 HTTP 统一入口（串行节流 + 会话复用 + 重试 + 不继承系统代理）
  2. `dc()` / `dc_all()`  东财数据中心（datacenter-web）查询：两融/龙虎榜/大宗/解禁/北向…
  3. `clist()` / `ulist()`  东财 push2 列表查询：行业板块、ETF（份额 = f38）
  4. `cffex_quotes()`  中金所每日行情原始 CSV 解析（期货 + 股指期权，GBK）

⚠️ 实测记录的坑（2026-09-29，详见 get-data/README「数据源实测报告」）：
- 东财风控：每秒 >5 次 / 并发 ≥10 / 每分钟 ≥200 次 → 临时封 IP。**一律走 em_get()**。
- 系统代理会导致 push2 连接被重置 → 会话固定 `trust_env=False`。
- push2 的 `pz` 过大会被掐断（实测 2000 即失败）→ 批量取指定标的用 `ulist()`，或分页用小 pz。
- 排序字段名写错**不会报错**，只会静默返回空（典型：两融用 `DIM_DATE` 而非 `TRADE_DATE`；
  龙虎榜用 `BILLBOARD_NET_AMT` 而非 `NET_BUY_AMT`）→ 新增报表时先用 `dc_all` 只取 1 行验证。
"""
import random
import re
import time

import requests

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
PUSH2_CLIST = "https://push2.eastmoney.com/api/qt/clist/get"
PUSH2_ULIST = "https://push2.eastmoney.com/api/qt/ulist.np/get"
PUSH2_STOCK_GET = "https://push2.eastmoney.com/api/qt/stock/get"     # 单标的快照（含市值 f116）
PUSH2_KLINE = "https://push2his.eastmoney.com/api/qt/stock/kline/get"  # 日K（含成交额 f57）
CFFEX_QUOTE = "http://www.cffex.com.cn/sj/hqsj/rtj/{ym}/{dd}/{ds}_1.csv"

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA})
SESSION.trust_env = False                      # 不继承系统代理（代理会重置 push2 连接）
MIN_INTERVAL = 1.1                             # 东财两次请求最小间隔（秒）
_last = [0.0]


def em_get(url, params=None, headers=None, timeout=20, retries=3, **kw):
    """东财统一请求入口：串行节流 + 会话复用 + 失败重试。所有 eastmoney.com 请求都应走这里。"""
    wait = MIN_INTERVAL - (time.time() - _last[0])
    if wait > 0:
        time.sleep(wait + random.uniform(0.1, 0.4))
    try:
        err = None
        for i in range(retries):
            try:
                return SESSION.get(url, params=params, headers=headers, timeout=timeout, **kw)
            except Exception as e:             # 连接重置 / 代理异常 → 退避重试
                err = e
                time.sleep(1.5 * (i + 1))
        raise err
    finally:
        _last[0] = time.time()


def dc(report_name, filter_str="", page_size=50, page_number=1,
       sort_columns="", sort_types="-1", columns="ALL"):
    """东财数据中心查询（单页）。返回 (rows, total)；报表不存在/字段写错时 rows 为空、total 为 None。"""
    params = {
        "reportName": report_name, "columns": columns, "filter": filter_str,
        "pageNumber": str(page_number), "pageSize": str(page_size),
        "sortColumns": sort_columns, "sortTypes": sort_types,
        "source": "WEB", "client": "WEB",
    }
    d = em_get(DATACENTER_URL, params=params).json()
    res = d.get("result") or {}
    return (res.get("data") or []), res.get("count")


def dc_all(report_name, filter_str="", sort_columns="", sort_types="-1",
           columns="ALL", page_size=500, max_rows=20000):
    """东财数据中心分页取全量（自动翻页，带节流）。"""
    rows, page = [], 1
    while len(rows) < max_rows:
        batch, total = dc(report_name, filter_str, page_size, page,
                          sort_columns, sort_types, columns)
        if not batch:
            break
        rows.extend(batch)
        if total and len(rows) >= total:
            break
        if len(batch) < page_size:
            break
        page += 1
    return rows[:max_rows]


def clist(fs, fields, fid="f3", pz=100, pn=1):
    """东财 push2 列表查询（板块 / ETF / 全市场）。pz ≤ 500 较稳。"""
    params = {"pn": str(pn), "pz": str(pz), "po": "1", "np": "1", "fltt": "2", "invt": "2",
              "fid": fid, "fs": fs, "fields": fields}
    d = em_get(PUSH2_CLIST, params=params).json().get("data") or {}
    return d.get("diff") or [], d.get("total")


def ulist(secids, fields):
    """按指定 secid 批量取（一次请求拿多只，适合固定标清单）。
    secid 形如 `1.510300`（1=沪 / 0=深）。"""
    params = {"secids": ",".join(secids) if isinstance(secids, (list, tuple)) else secids,
              "invt": "2", "fltt": "2", "fields": fields}
    return em_get(PUSH2_ULIST, params=params).json().get("data", {}).get("diff") or []


def index_mktcap(secid="1.000300"):
    """指数快照里的**市值** → {name, close, total_mv, float_mv}（单位：元）；失败返 None。

    ⚠️ 这两个字段只在**快照接口**里有，历史 K 线接口**不返回市值**：
       - `f116` = **总市值**、`f117` = **流通市值**（实测 沪深300：51.42 万亿 / 48.81 万亿）
       - `f43` = 最新价（**放大 100 倍**，要 ÷100）、`f48` = 当日成交额
    📌 所以「历史总市值」只能靠**点位 × 换算系数**外推（系数 = 当日总市值 ÷ 当日收盘），
       系数由调用方每天校准 —— 见 `fetch_etf_flow.py` 里 `hs300_mktcap` 的说明。
    """
    try:
        r = em_get(PUSH2_STOCK_GET, params={"secid": secid,
                                            "fields": "f43,f48,f57,f58,f116,f117"})
        d = r.json().get("data") or {}
        if not d.get("f116"):
            return None
        return {"name": d.get("f58"), "close": (d.get("f43") or 0) / 100,
                "total_mv": float(d["f116"]), "float_mv": float(d.get("f117") or 0),
                "amount": float(d.get("f48") or 0)}
    except Exception as e:                              # noqa: BLE001 —— 辅助数据，降级
        print(f"   ⚠️ 指数市值快照取数失败（{type(e).__name__}）：{str(e)[:60]}")
        return None


def kline_amounts(secid, limit=400, fqt=1, retries=3):
    """东财日 K 的**成交额**序列 → [{date, close, amount, volume}]；失败抛异常（由调用方决定降级）。

    ⚠️ 腾讯 K 线只给 `volume`（手）**不给成交额**，而成交量 × 价格只是近似（各标的均价不同、
       盘中价格波动）→ 凡是「成交额占比」这类指标一律用本函数取**交易所口径的成交额**（元）。
    ⚠️ `end` 固定传 `20500101` 是东财的惯用写法（等于「到现在」），与腾讯那条「远期 end 返旧快照」
       的坑不同 —— 东财此参不影响快照新鲜度，实测能拿到当日。
    ⚠️⚠️ **`retries` 必须能由调用方调小**（2026-12-03 修）：`em_get()` 内部默认已重试 3 次、
       每次超时 20s；若外层再包一层「N 次重试」，就是 **N × 3 次真实请求**。
       `fetch_etf_flow.em_kline_cached()` 原为外层 6 次 → 最坏 **18 次 × 20s ≈ 6 分钟/只**，
       4 只沪深300 头部就能把一次日常更新拖到 20 分钟以上（实测卡 ④ 成交额 8 分钟以上不动）。
       → 需要自己管重试的调用方传 `retries=1`，让总尝试次数可控。
    返回按日期升序。
    """
    params = {"secid": secid, "fields1": "f1,f2,f3,f4,f5,f6",
              "fields2": "f51,f52,f53,f54,f55,f56,f57", "klt": "101", "fqt": str(fqt),
              "lmt": str(limit), "end": "20500101"}
    d = em_get(PUSH2_KLINE, params=params, retries=retries).json().get("data") or {}
    out = []
    for line in d.get("klines") or []:
        p = line.split(",")
        if len(p) < 7:
            continue
        out.append({"date": p[0], "close": float(p[2]),
                    "volume": float(p[5] or 0), "amount": float(p[6] or 0)})
    return out


def cffex_quotes(date_str):
    """中金所每日行情原始 CSV（`cffex.com.cn/sj/hqsj/rtj/`）。date_str 形如 2026-09-28。
    返回 [{合约代码, 昨结算, 今开盘, 最高价, 最低价, 成交量, 成交额, 持仓量, 持仓变化, 今收盘, 今结算, 涨跌1, 涨跌2, Delta}]
    文件为 GBK 编码；含 IF/IH/IC/IM 期货、IO/HO/MO 股指期权、TS/TF/T/TL 国债期货。
    取不到（非交易日 / 未发布）返回 []。"""
    ds = date_str.replace("-", "")
    url = CFFEX_QUOTE.format(ym=ds[:6], dd=ds[6:], ds=ds)
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=25)
    except Exception:
        return []
    if r.status_code != 200:
        return []
    r.encoding = "gbk"
    lines = r.text.strip().splitlines()
    if len(lines) < 2:
        return []
    hdr = [h.strip() for h in lines[0].split(",")]
    out = []
    for line in lines[1:]:
        cells = [c.strip() for c in line.split(",")]
        if len(cells) != len(hdr):
            continue
        out.append(dict(zip(hdr, cells)))
    return out


def cffex_number(v):
    """中金所 CSV 数值解析：'--' / '' / 非法 → None"""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


CONTRACT_RE = re.compile(r"^(IF|IH|IC|IM)(\d{4})$")
OPTION_RE = re.compile(r"^(IO|HO|MO)(\d{4})-([CP])-(\d+)$")


def cffex_futures(date_str):
    """中金所**股指期货**收盘与持仓：{合约: {close, settle, oi, oi_chg, volume}}（排除国债期货）"""
    out = {}
    for row in cffex_quotes(date_str):
        code = row.get("合约代码", "")
        if not CONTRACT_RE.match(code):
            continue
        out[code] = {
            "close": cffex_number(row.get("今收盘")),
            "settle": cffex_number(row.get("今结算")),
            "open": cffex_number(row.get("今开盘")),
            "high": cffex_number(row.get("最高价")),
            "low": cffex_number(row.get("最低价")),
            "volume": cffex_number(row.get("成交量")),
            "oi": cffex_number(row.get("持仓量")),
            "oi_chg": cffex_number(row.get("持仓变化")),
        }
    return out


def cffex_options(date_str):
    """中金所**股指期权**（IO/HO/MO）：返回 [{品种, 到期, 类型 C/P, 行权价, volume, oi, settle, delta}]

    ⚠️ `settle`（今结算）与 `delta`（中金所**官方 Delta**）是反解**隐含波动率**的原料：
    逐合约的 IV 由调用方（`fetch_basis.py`）用 Black-76 从 `settle` 反解，
    并用**官方 `delta` 交叉校验**（实测反算 Delta 与官方值平均绝对误差 0.0015 → 口径一致），
    同时用官方 `delta` 选 25Δ 翼。两者都可能是 None（未发布 / 无成交）。
    """
    out = []
    for row in cffex_quotes(date_str):
        m = OPTION_RE.match(row.get("合约代码", ""))
        if not m:
            continue
        out.append({
            "code": row["合约代码"], "variety": m.group(1), "expiry": m.group(2),
            "kind": m.group(3), "strike": int(m.group(4)),
            "volume": cffex_number(row.get("成交量")) or 0,
            "oi": cffex_number(row.get("持仓量")) or 0,
            "settle": cffex_number(row.get("今结算")),
            "delta": cffex_number(row.get("Delta")),
        })
    return out
