#!/usr/bin/env python3
"""资金追踪首页 · 衍生品与会员席位面板取数（中金所官方原始 CSV + 腾讯现货日K）。

为什么单独建这个面板（不改动 index-futures 原表口径）：
1. `index-futures` 原表只追踪「中信期货(代客)」一家；首页要回答「背后的资金/机构在加仓还是减仓」，
   必须同时看到：全市场期货持仓量/成交量、前 20 会员多空集中度、以及主要席位（中信/国君/海通/东证等）
   在 IF / IH / IC / IM 四个品种上的多空增减与成交活跃度。
2. 中金所原始 CSV 用 IPv4 直连可在 0.05s 内返回（IPv6 会等待约 15~20s 超时后才回退 IPv4）：
     持仓排名  http://www.cffex.com.cn/sj/ccpm/YYYYMM/DD/{IF,IC,IH,IM}_1.csv
     日行情    http://www.cffex.com.cn/sj/hqsj/rtj/YYYYMM/DD/YYYYMMDD_1.csv（全合约含期权结算价/持仓量）
3. 本脚本增量回补缺失交易日（默认回溯到 2025-04-01 供滚动分位预热），落盘 `fund-track/home/panel.json`。
   日常「更新资金追踪」只补最近新交易日并刷新最近 2 个交易日（防盘后发布不全）。

口径纪律（防前视、防口径跳变）：
- 会员「变化」一律用交易所公布的比上一交易日增减字段（chg），不用存量相减（进出前20榜会造成假跳变）。
- 品种四档「当月/下月/当季/下季」按当日全部挂牌期货合约规则推算（复用 classify_day 规则）。
- 期权 PCR 用中金所日行情全行权价、全到期月份持仓量/成交量加总（与 basis/history.json 的 pcr 完全一致，已抽样对平）。
- 所有指数现货收盘/开盘取腾讯日K（fetch_data.kline），不混用 ETF 价格（科创50用 sh000688 指数）。
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import fetch_data as FD  # noqa: E402

OUT = ROOT / "home" / "panel.json"
VARS = ("IF", "IH", "IC", "IM")
OPT_VARS = ("IO", "HO", "MO")
SPOT_MAP = [
    ("hs300", "sh000300"),
    ("sz50", "sh000016"),
    ("zz500", "sh000905"),
    ("zz1000", "sh000852"),
    ("cyb", "sz399006"),
    ("kc", "sh000688"),
    ("sh", "sh000001"),
]
DEFAULT_START = "2025-04-01"

_TLS = threading.local()
_ORIG_GAI = socket.getaddrinfo


def _ipv4_getaddrinfo(*args, **kwargs):
    res = _ORIG_GAI(*args, **kwargs)
    v4 = [x for x in res if x[0] == socket.AF_INET]
    return v4 or res


def _patch_ipv4_once():
    # 本脚本为独立子进程，进程内全部联网请求强制优先 IPv4（解决 CFFEX IPv6 超时）
    if socket.getaddrinfo is not _ipv4_getaddrinfo:
        socket.getaddrinfo = _ipv4_getaddrinfo


def _sess() -> requests.Session:
    s = getattr(_TLS, "s", None)
    if s is None:
        s = requests.Session()
        s.headers.update({"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                                        "AppleWebKit/537.36 Chrome/124 Safari/537.36"})
        adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=8, max_retries=0)
        s.mount("http://", adapter)
        s.mount("https://", adapter)
        _TLS.s = s
    return s


def _http(url: str, timeout: int = 12) -> bytes:
    last = None
    for attempt in (1, 2, 3):
        try:
            r = _sess().get(url, timeout=timeout)
            if r.status_code == 200 and len(r.content) > 500 and b"DOCTYPE html" not in r.content[:200]:
                return r.content
            last = f"status={r.status_code} len={len(r.content)}"
        except Exception as e:  # noqa: BLE001
            last = str(e)
        time.sleep(0.5 * attempt)
    raise RuntimeError(f"fetch failed {url}: {last}")


def _ym(s: str):
    yymm = s[-4:]
    return (2000 + int(yymm[:2]), int(yymm[2:]))


def classify_day(symbols, date_str: str) -> dict:
    """与 fetch_cffex_detail.classify_day 完全一致：当月=挂牌最早到期月；下月=当月+1；当季/下季=之后前两个季月（排除当月与下月）。"""
    months = sorted({_ym(s) for s in symbols if len(s) == 6 and s[:2] in VARS})
    if not months:
        return {}
    near = months[0]
    ny, nm = near[0], near[1] + 1
    if nm > 12:
        ny, nm = ny + 1, 1
    nxt = (ny, nm)
    seasons, y, m = [], near[0], near[1]
    while len(seasons) < 2:
        m += 1
        if m > 12:
            y, m = y + 1, 1
        if m in (3, 6, 9, 12) and (y, m) not in (near, nxt):
            seasons.append((y, m))
    order = {near: "当月", nxt: "下月"}
    for i, s in enumerate(seasons):
        order[s] = "当季" if i == 0 else "下季"
    out = {}
    for s in symbols:
        if len(s) == 6 and s[:2] in VARS:
            out[s] = order.get(_ym(s), "其他")
    return out


def _expiry_date(ym) -> date:
    """第三个周五（未考虑节假日顺延，当季 dte 误差 1~2 天对年化影响 <3%，与 basis README 口径一致）。"""
    y, m = ym
    d = date(y, m, 1)
    from datetime import timedelta
    d += timedelta(days=(4 - d.weekday()) % 7 + 14)
    return d


def _clean_member(name: str) -> str:
    s = (name or "").strip()
    for suf in ("(代客)", "（代客）"):
        if s.endswith(suf):
            s = s[:-len(suf)]
    return s.strip()


def _num(x):
    try:
        s = str(x).strip()
        if s in ("", "--", "null", "None"):
            return 0.0
        return float(s)
    except Exception:  # noqa: BLE001
        return 0.0


def fetch_one_day_full(iso: str) -> dict:
    _patch_ipv4_once()
    ymd = iso.replace("-", "")
    y, m, d = ymd[:4], ymd[4:6], ymd[6:]
    q_raw = _http(f"http://www.cffex.com.cn/sj/hqsj/rtj/{y}{m}/{d}/{ymd}_1.csv")
    q_rows = list(csv.reader(io.StringIO(q_raw.decode("gbk", errors="replace"))))
    if not q_rows or "合约代码" not in q_rows[0][0]:
        raise RuntimeError(f"{iso} 日行情CSV格式异常")
    hdr = q_rows[0]
    ci_oi = hdr.index("持仓量"); ci_ochg = hdr.index("持仓变化"); ci_close = hdr.index("今收盘")
    ci_settle = hdr.index("今结算"); ci_vol = hdr.index("成交量"); ci_amt = hdr.index("成交金额")

    fut_q: dict[str, dict] = {}
    opt_q = {v: {"po": 0, "co": 0, "pv": 0, "cv": 0} for v in OPT_VARS}
    for row in q_rows[1:]:
        if len(row) <= ci_settle:
            continue
        sym = row[0].strip()
        if not sym or sym in ("小计", "合计"):
            continue
        if "-" in sym:
            pre, side, _k = sym.split("-", 2)
            pv = pre[:2]
            if pv in opt_q:
                o = int(_num(row[ci_oi])); vv = int(_num(row[ci_vol]))
                if side == "P":
                    opt_q[pv]["po"] += o; opt_q[pv]["pv"] += vv
                elif side == "C":
                    opt_q[pv]["co"] += o; opt_q[pv]["cv"] += vv
        elif len(sym) == 6 and sym[:2] in VARS:
            fut_q[sym] = {
                "close": _num(row[ci_close]), "settle": _num(row[ci_settle]),
                "oi": int(_num(row[ci_oi])), "oi_chg": int(_num(row[ci_ochg])),
                "vol": int(_num(row[ci_vol])), "amt": _num(row[ci_amt]),
            }

    types = classify_day(list(fut_q.keys()), iso)
    dt_obj = date(int(y), int(m), int(d))
    fut_out = {}
    for v in VARS:
        contracts = [s for s in fut_q if s.startswith(v) and types.get(s) != "其他"]
        near_s = next((s for s in sorted(contracts, key=_ym) if types.get(s) == "当月"), None)
        q_s = next((s for s in sorted(contracts, key=_ym) if types.get(s) == "当季"), None)
        # 若「下月恰好是季月」，classify_day 会把下一个季月记为当季；CICC 的当季口径取挂牌第3个合约（剔除下月后），保持一致
        oi = sum(fut_q[s]["oi"] for s in contracts)
        oi_chg = sum(fut_q[s]["oi_chg"] for s in contracts)
        vol = sum(fut_q[s]["vol"] for s in contracts)
        amt = sum(fut_q[s]["amt"] for s in contracts)  # 万元
        def _cd(sym):
            if not sym:
                return None, None
            c = fut_q[sym]["close"] or fut_q[sym]["settle"]
            dte = (_expiry_date(_ym(sym)) - dt_obj).days
            return c, dte
        nc, ndte = _cd(near_s)
        qc, qdte = _cd(q_s)
        fut_out[v] = {
            "oi": oi, "oi_chg": oi_chg, "vol": vol, "amt": round(amt, 2),
            "near": near_s, "near_c": nc, "near_dte": ndte,
            "q": q_s, "q_c": qc, "q_dte": qdte,
        }

    # 席位聚合：先按合约存，再按品种与档位归并
    # seats_c[mem][sym] = [l, lc, s, sc, v]
    seats_c: dict[str, dict[str, list[int]]] = {}
    rank_agg = {v: {"l20": 0, "s20": 0, "lc20": 0, "sc20": 0, "l5": 0, "s5": 0} for v in VARS}
    for v in VARS:
        raw = _http(f"http://www.cffex.com.cn/sj/ccpm/{y}{m}/{d}/{v}_1.csv")
        rows = list(csv.reader(io.StringIO(raw.decode("gbk", errors="replace"))))
        for row in rows[2:]:
            if len(row) < 12 or not row[1].strip():
                continue
            sym = row[1].strip()
            rk_txt = row[2].strip()
            rk = int(rk_txt) if rk_txt.isdigit() else 999
            vm = _clean_member(row[3])
            lm = _clean_member(row[6])
            sm = _clean_member(row[9])
            if vm:
                seats_c.setdefault(vm, {}).setdefault(sym, [0, 0, 0, 0, 0])[4] += int(_num(row[4]))
            if lm:
                a = seats_c.setdefault(lm, {}).setdefault(sym, [0, 0, 0, 0, 0])
                a[0] += int(_num(row[7])); a[1] += int(_num(row[8]))
            if sm:
                a = seats_c.setdefault(sm, {}).setdefault(sym, [0, 0, 0, 0, 0])
                a[2] += int(_num(row[10])); a[3] += int(_num(row[11]))
            if rk <= 20:
                rank_agg[v]["l20"] += int(_num(row[7]))
                rank_agg[v]["lc20"] += int(_num(row[8]))
                rank_agg[v]["s20"] += int(_num(row[10]))
                rank_agg[v]["sc20"] += int(_num(row[11]))
                if rk <= 5:
                    rank_agg[v]["l5"] += int(_num(row[7]))
                    rank_agg[v]["s5"] += int(_num(row[10]))

    seats_out = {}
    for mem, cmap in seats_c.items():
        byv = {}
        for v in VARS:
            arr = [0, 0, 0, 0, 0, 0, 0]  # l, lc, s, sc, vol, near_lc, near_sc
            hit = False
            for sym, x in cmap.items():
                if not sym.startswith(v):
                    continue
                hit = True
                for k in range(5):
                    arr[k] += x[k]
                if types.get(sym) == "当月":
                    arr[5] += x[1]; arr[6] += x[3]
            if hit:
                byv[v] = arr
        if byv:
            seats_out[mem] = byv

    # 挂上前20排名汇总到 fut_out
    for v in VARS:
        fut_out[v].update(rank_agg[v])

    return {"fut": fut_out, "opt": opt_q, "seats": seats_out}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default=DEFAULT_START)
    ap.add_argument("--refresh-tail", type=int, default=2, help="重刷最近 N 个交易日（防盘后发布不全）")
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args()

    _patch_ipv4_once()
    old = {}
    if OUT.exists():
        old = json.loads(OUT.read_text(encoding="utf-8"))

    skeys = [k for k, _ in SPOT_MAP]
    # 兼容磁盘格式（{date: [7个数]}）与内存中间格式（{date: {key: val}}），保证增量更新可重复运行
    spot, spot_o = {}, {}
    for d, v in (old.get("spot") or {}).items():
        if isinstance(v, dict):
            spot[d] = dict(v)
        elif isinstance(v, list):
            spot[d] = {k: v[i] for i, k in enumerate(skeys) if i < len(v)}
    for d, v in (old.get("spot_o") or {}).items():
        if isinstance(v, dict):
            spot_o[d] = dict(v)
        elif isinstance(v, list):
            spot_o[d] = {k: v[i] for i, k in enumerate(skeys) if i < len(v)}
    for key, code in SPOT_MAP:
        kl = FD.kline(code, args.start, datetime.now().strftime("%Y-%m-%d"), 800, fresh=True)
        for r in kl:
            dt = r["date"]
            spot.setdefault(dt, {})[key] = r["close"]
            spot_o.setdefault(dt, {})[key] = r.get("open", r["close"])
    all_days = sorted(d for d in spot if d >= args.start and d in spot and len(spot[d]) == len(SPOT_MAP))
    if not all_days:
        raise RuntimeError("未取到交易日历行情")
    have = dict(old.get("daily") or {})
    last_n = set(all_days[-max(args.refresh_tail, 1):])
    todo = [d for d in all_days if d not in have or d in last_n]
    print(f"交易日 {len(all_days)} 天（{all_days[0]} ~ {all_days[-1]}），待拉取/刷新 {len(todo)} 天（并发 {args.workers}）", flush=True)

    t0 = time.time()
    errs = {}
    done_cnt = 0
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        from concurrent.futures import as_completed
        fut_map = {ex.submit(fetch_one_day_full, d): d for d in todo}
        for fu in as_completed(fut_map):
            d = fut_map[fu]
            try:
                have[d] = fu.result()
            except Exception as e:  # noqa: BLE001
                errs[d] = str(e)
            done_cnt += 1
            if done_cnt % 50 == 0 or done_cnt == len(todo):
                print(f"  进度 {done_cnt}/{len(todo)}，失败 {len(errs)}，用时 {time.time()-t0:.1f}s", flush=True)

    # 只保留有日行情且交易日历对齐的日期（剔除节假日残缺）
    valid_days = [d for d in all_days if d in have and have[d].get("fut", {}).get("IF", {}).get("oi", 0) > 0]
    daily = {d: have[d] for d in valid_days}
    out = {
        "meta": {
            "built": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "start": valid_days[0] if valid_days else None,
            "end": valid_days[-1] if valid_days else None,
            "n_days": len(valid_days),
            "source": "中金所官方日行情CSV + 持仓排名CSV（IPv4直连），腾讯现货指数日K",
            "seat_arr": "l(多持仓), lc(多Δ), s(空持仓), sc(空Δ), vol(成交量), near_lc(当月多Δ), near_sc(当月空Δ)",
            "spot_keys": [k for k, _ in SPOT_MAP],
        },
        "spot": {d: [spot[d][k] for k, _ in SPOT_MAP] for d in valid_days},
        "spot_o": {d: [(spot_o.get(d) or {}).get(k, spot[d][k]) for k, _ in SPOT_MAP] for d in valid_days},
        "daily": daily,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"✅ 已写入 {OUT}（{len(valid_days)} 天，{OUT.stat().st_size/1024/1024:.2f} MB），失败 {len(errs)} 天")
    if errs:
        sample = sorted(errs.items())[:5]
        print("  失败样例：", sample)


if __name__ == "__main__":
    main()
