# -*- coding: utf-8 -*-
"""
get-data/etf_option.py
======================
交易所 **ETF 期权** 日度因子（上交所 588000/588080、深交所 159915）。

为什么单独一个模块
------------------
中金所只挂 **股指** 期权（MO/IO/HO），创业板指与科创50 没有股指期货/期权，
但它们的 **ETF 期权** 在交易所挂牌：

| 标的 | 期权标的 | 交易所 | 上市日 |
| --- | --- | --- | --- |
| 创业板指 399006 | 159915（易方达创业板ETF） | 深交所 | **2022-09-19** |
| 科创50 000688 | 588000 / 588080 | 上交所 | **2023-06-05** |

⚠️ 这两个日期是**硬约束**：科创50 的 ETF 期权比委托区间起点（2023-04-26）还晚
→ 它的期权因子**没有任何区间外样本**（详见 `probe/JUDGEMENTS.md` J2）。

数据来源（akshare，均为交易所官方口径）
--------------------------------------
· `option_daily_stats_sse(date)`  —— 上交所：成交量 / 认沽认购量 / 未平仓合约数
· `option_daily_stats_szse(date)` —— 深交所：成交量 / 认沽认购持仓比 / 未平仓
· `option_risk_indicator_sse(date)` —— 上交所：逐合约 **IMPLC_VOLATLTY(隐含波动率)** + Delta

★ 深交所**没有** IV 接口（只有量/仓）→ 创业板只能做 PCR 类因子，科创50 才有 IV 类因子。

因子口径
--------
* `pcr_vol` = 认沽成交量 / 认购成交量（比率，无量纲）
* `pcr_oi`  = 认沽持仓量 / 认购持仓量
* `iv_atm`  = |Delta| ∈ [0.4, 0.6] 的合约 IV 均值（跨 call/put，近似平值）
* `iv_skew` = **虚值 Put IV − 虚值 Call IV**（risk reversal，用 Delta 分档而不靠行权价，
  避免不同标的行权价间距差异）：put 取 Delta ∈ [−0.35, −0.15]，call 取 Delta ∈ [0.15, 0.35]

⚠️ `iv_*` 只用**近月**合约（`CONTRACT_ID` 里的年月 = 当月或下月最近者），
否则会把季月的期限溢价混进偏斜。

用法
----
    python get-data/etf_option.py                 # 增量更新（默认）
    python get-data/etf_option.py --force         # 全量重取
    python get-data/etf_option.py --check         # 只看覆盖情况

落盘：`get-data/cache/etfopt/daily.csv`（一行 = 一个交易日）
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

CACHE_DIR = ROOT / "cache" / "etfopt"
OUT = CACHE_DIR / "daily.csv"

#: 要采集的期权标的（沪：走 SSE stats + risk indicator；深：只有 SSE 之外的 SZSE stats）
SSE_UNDERLYINGS = ("588000", "588080", "510050", "510300", "510500")
SZSE_UNDERLYINGS = ("159915",)

#: 每个标的的因子前缀（与 markets.py 的面板列名对齐）
PREFIX = {
    "588000": "kc50_opt",
    "588080": "kc50b_opt",
    "159915": "cyb_opt",
    "510050": "sse50_opt",
    "510300": "hs300_opt",
    "510500": "csi500_opt",
}

#: ★ 期权**上市日**（交易所公告）：早于此日无数据是正常的，不能当「缺洞」去补
LISTING = {
    "588000": "2023-06-05",   # 上交所 科创50ETF期权（华夏）
    "588080": "2023-06-05",   # 上交所 科创50ETF期权（易方达）
    "159915": "2022-09-19",   # 深交所 创业板ETF期权
    "510050": "2015-02-09",   # 上交所 50ETF期权（国内首只）
    "510300": "2019-12-23",   # 上交所 沪深300ETF期权（华泰柏瑞）
    "510500": "2022-09-19",   # 上交所 中证500ETF期权（南方）
}


def _retry(fn, n=3, sleep=0.6):
    import time

    last = None
    for i in range(n):
        try:
            r = fn()
            #: ⚠️ 交易所接口偶发返回**空表**（不是异常）—— 若只重试异常，
            #: 该日就会静默只剩一半字段。实测深交所 2022-09~2024-04 整段被这样漏掉。
            if r is None or len(r) == 0:
                raise ValueError("空表")
            return r
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(sleep * (i + 1))
    raise last  # type: ignore[misc]


def _iv_stats(date: str) -> dict:
    """上交所逐合约 IV → 各标的的 atm / skew（只用近月）。

    ⚠️ akshare 这几个接口的 `date` 参数要 **YYYYMMDD（无横线）**，传 ISO 会静默失败。
    """
    import akshare as ak

    d8 = date.replace("-", "")
    out: dict[str, float] = {}
    try:
        r = _retry(lambda: ak.option_risk_indicator_sse(date=d8))
    except Exception:  # noqa: BLE001
        return out
    if r is None or len(r) == 0:
        return out

    r = r.copy()
    r["cid"] = r["CONTRACT_ID"].astype(str)
    r["und"] = r["cid"].str[:6]
    r["cp"] = r["cid"].str[6]
    #: 合约年月，如 `588000C2611M01000` → `2611`
    r["exp"] = r["cid"].str.extract(r"^[0-9]{6}[CP](\d{4})M", expand=False)
    r["iv"] = pd.to_numeric(r["IMPLC_VOLATLTY"], errors="coerce")
    r["delta"] = pd.to_numeric(r["DELTA_VALUE"], errors="coerce")

    for und in SSE_UNDERLYINGS:
        g = r[(r["und"] == und) & r["iv"].gt(0) & r["delta"].notna()]
        if len(g) == 0:
            continue
        #: 近月 = 合约年月最小的那一档（当月或下月，随到期滚动）
        exps = sorted(g["exp"].dropna().unique())
        if len(exps) == 0:
            continue

        def _agg(frame: pd.DataFrame) -> tuple[float | None, float | None]:
            put = frame[frame["cp"] == "P"]
            call = frame[frame["cp"] == "C"]
            atm = pd.concat([put[put["delta"].abs().between(0.4, 0.6)],
                             call[call["delta"].abs().between(0.4, 0.6)]])["iv"]
            vp = put[put["delta"].between(-0.35, -0.15)]["iv"]
            vc = call[call["delta"].between(0.15, 0.35)]["iv"]
            return (float(atm.mean()) if len(atm) else None,
                    float(vp.mean() - vc.mean()) if (len(vp) and len(vc)) else None)

        #: ⚠️ 临近到期时近月常常**没有** Delta 落在 0.4~0.6 的合约（全部深度实/虚值）
        #: → 退回「近月 + 次月」合并，避免 IV 序列出现无意义的洞（实测 2024-06-14 就命中）。
        atm_v, skew_v = _agg(g[g["exp"] == exps[0]])
        if atm_v is None and len(exps) > 1:
            atm_v, skew_v = _agg(g[g["exp"].isin(exps[:2])])
            if atm_v is None:
                atm_v, _ = _agg(g)

        p = PREFIX[und]
        if atm_v is not None:
            out[f"{p}_iv_atm"] = atm_v
        if skew_v is not None:
            out[f"{p}_iv_skew"] = skew_v
        out[f"{p}_n"] = float(len(g))
    return out


def _day(date: str) -> dict:
    """取一个交易日的全部 ETF 期权聚合量。"""
    import akshare as ak

    d8 = date.replace("-", "")
    row: dict = {"date": date}

    # ---- 上交所：量 / 仓 ----
    try:
        s = _retry(lambda: ak.option_daily_stats_sse(date=d8))
        if s is not None and len(s):
            s = s.copy()
            s["und"] = s["合约标的代码"].astype(str)
            for und in SSE_UNDERLYINGS:
                g = s[s["und"] == und]
                if len(g) == 0:
                    continue
                r0 = g.iloc[0]
                p = PREFIX[und]
                cv = float(r0.get("认购成交量") or 0)
                pv = float(r0.get("认沽成交量") or 0)
                co = float(r0.get("未平仓认购合约数") or 0)
                po = float(r0.get("未平仓认沽合约数") or 0)
                if cv > 0:
                    row[f"{p}_pcr_vol"] = pv / cv
                if co > 0:
                    row[f"{p}_pcr_oi"] = po / co
                row[f"{p}_volume"] = cv + pv
                row[f"{p}_oi"] = co + po
    except Exception:  # noqa: BLE001
        pass

    # ---- 深交所：量 / 仓 ----
    try:
        z = _retry(lambda: ak.option_daily_stats_szse(date=d8))
        if z is not None and len(z):
            z = z.copy()
            z["und"] = z["合约标的代码"].astype(str)
            for und in SZSE_UNDERLYINGS:
                g = z[z["und"] == und]
                if len(g) == 0:
                    continue
                r0 = g.iloc[0]
                p = PREFIX[und]
                cv = float(r0.get("认购成交量") or 0)
                pv = float(r0.get("认沽成交量") or 0)
                co = float(r0.get("未平仓认购合约数") or 0)
                po = float(r0.get("未平仓认沽合约数") or 0)
                if cv > 0:
                    row[f"{p}_pcr_vol"] = pv / cv
                if co > 0:
                    row[f"{p}_pcr_oi"] = po / co
                row[f"{p}_volume"] = cv + pv
                row[f"{p}_oi"] = co + po
    except Exception:  # noqa: BLE001
        pass

    # ---- 上交所：IV（深交所无此接口）----
    row.update(_iv_stats(date))
    return row


def _trading_days(start: str, end: str | None) -> list[str]:
    """交易日从已有面板取（避免自己维护日历）。"""
    days: set[str] = set()
    for p in (ROOT / "data").glob("panel*.csv"):
        try:
            d = pd.read_csv(p, usecols=["date"])
        except Exception:  # noqa: BLE001
            continue
        d = d["date"].astype(str)
        days.update(d[d >= start].tolist())
    if end:
        days = {d for d in days if d <= end}
    return sorted(days)


def refresh(start: str = "2022-09-01", *, force: bool = False, workers: int = 6,
            verbose: bool = True) -> pd.DataFrame:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    old = pd.DataFrame()
    if OUT.exists() and not force:
        try:
            old = pd.read_csv(OUT)
            old["date"] = old["date"].astype(str)
        except Exception:  # noqa: BLE001
            old = pd.DataFrame()

    days = _trading_days(start, None)
    have = set(old["date"]) if len(old) else set()
    todo = [d for d in days if d not in have]
    #: 已存在但**某个标的在其上市之后**仍为空的行 → 重试
    #: ⚠️ 不能只看「全列为空」：实测深交所（159915）2022-09~2024-04 整段漏抓，
    #:    而同日的上交所字段是好的，按整行判空会完全漏补。
    #: ⚠️ 判「洞」必须用 **LISTING 上市日**，不能用「首个有效日」—— 否则上市后
    #:    一整段连续漏抓会被当成「上市日就是这么晚」，永远补不回来（本次实测踩到）。
    if len(old):
        hole = pd.Series(False, index=old.index)
        for und, pre in PREFIX.items():
            c = f"{pre}_pcr_vol"
            if c not in old.columns:
                continue
            hole |= old[c].isna() & (old["date"] >= LISTING.get(und, "1900-01-01"))
        todo += [d for d in old.loc[hole, "date"].tolist() if d not in todo]
        todo = sorted(set(todo))

    if verbose:
        print(f"[ETF期权] 交易日 {len(days)} 个，已有 {len(have)} 个，待取 {len(todo)} 个")

    rows = []
    if todo:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(_day, d): d for d in todo}
            done = 0
            for f in as_completed(futs):
                d = futs[f]
                try:
                    rows.append(f.result())
                except Exception as e:  # noqa: BLE001
                    if verbose:
                        print(f"  [warn] {d} 失败：{type(e).__name__}: {e}")
                done += 1
                if verbose and done % 100 == 0:
                    print(f"  … {done}/{len(todo)}")

    new = pd.DataFrame(rows)
    if len(new) and len(old):
        # ★ 并集：旧数据不能被新结果覆盖成空（源偶发返回不全）
        df = pd.concat([old, new], ignore_index=True)
        df = df.drop_duplicates(subset="date", keep="last").sort_values("date")
    elif len(new):
        df = new.sort_values("date")
    else:
        df = old
    if len(df) == 0:
        if verbose:
            print("  [warn] 未取到任何数据")
        return df

    df.to_csv(OUT, index=False)
    if verbose:
        print(f"[ETF期权] 落盘 {OUT}  行数={len(df)}  {df['date'].min()} ~ {df['date'].max()}")
        cols = [c for c in df.columns if c != "date"]
        for c in cols:
            print(f"  {c:22s} 有效 {df[c].notna().sum():5d}/{len(df)}")
    return df


def main() -> None:
    ap = argparse.ArgumentParser(description="ETF 期权日度因子（创业板 / 科创50）")
    ap.add_argument("--force", action="store_true", help="全量重取")
    ap.add_argument("--check", action="store_true", help="只看覆盖，不取数")
    ap.add_argument("--start", default="2022-09-01")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()

    if args.check:
        if not OUT.exists():
            raise SystemExit("尚无缓存，先跑一次不带 --check")
        df = pd.read_csv(OUT)
        df["date"] = df["date"].astype(str)
        print(f"行数={len(df)}  区间 {df['date'].min()} ~ {df['date'].max()}")
        for c in [c for c in df.columns if c != "date"]:
            first = df.loc[df[c].notna(), "date"].min() if df[c].notna().any() else "—"
            print(f"  {c:22s} 有效 {df[c].notna().sum():5d}/{len(df)}  首个有效日 {first}")
        return

    refresh(args.start, force=args.force, workers=args.workers)


if __name__ == "__main__":
    main()
