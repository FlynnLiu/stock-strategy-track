# -*- coding: utf-8 -*-
"""
get-data/iv_surface.py
======================
由中金所 MO（中证1000股指期权）结算价反解隐含波动率，并构建、采样 IV 曲面。

链路
----
1. 每个到期月，用看涨-看跌平价（put-call parity）线性回归拟合出该到期的
   远期 F 与贴现因子 DF：   C - P = DF * (F - K)   →   y = a + b*K,  b = -DF, a = DF*F
2. 对每个期权用 Black-76 反解 IV（只用虚值一侧：K>=F 用 call，K<F 用 put）。
3. 对每个到期月，用三次样条（CubicSpline）在 log-moneyness 上拟合波动率微笑。
4. 在曲面上固定采样「-15% 虚值看跌 / +15% 虚值看涨」（相对标的指数收盘价）。
5. 对上述两点，分别在期限维度上按总方差线性插值到固定 30 个自然日（"1个月期"）。

产出（get-data/data/）：
  * mo_iv_daily.csv      —— 每日：S、iv_put_15、iv_call_15、iv_ratio、atm_iv、各到期 T
  * mo_smile_snapshot.csv—— 每日各到期、各 log-moneyness 的 IV 采样（曲面明细，便于复查）

说明：中金所文件不提供 IV 字段，全部由结算价反解；反解所用利率隐含在 DF 中，
      不使用外部利率数据，因而没有「利率口径」带来的额外不确定性。
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from common import DATA_DIR, third_friday

SQRT_2PI = math.sqrt(2 * math.pi)
TENOR_DAYS = 30.0          # 固定期限：1 个月（自然日）
MONEYNESS_PUT = 0.85       # -15% 虚值看跌
MONEYNESS_CALL = 1.15      # +15% 虚值看涨
MIN_T_DAYS = 5.0           # 剔除临近到期的噪声合约
MAX_T_DAYS = 250.0
BAND = (0.65, 1.40)        # 用于拟合微笑的行权价/标的 区间


# --------------------------------------------------------------------------
# Black-76
# --------------------------------------------------------------------------
def _norm_cdf(x: np.ndarray | float):
    return 0.5 * (1.0 + np.vectorize(math.erf)(np.asarray(x) / math.sqrt(2.0)))


def bs76_call(F: float, K: float, T: float, sigma: float) -> float:
    """Black-76 看涨（已含 DF 之外的部分）：call/DF = F*N(d1) - K*N(d2)"""
    if sigma <= 0 or T <= 0:
        return max(F - K, 0.0)
    v = sigma * math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * v * v) / v
    d2 = d1 - v
    return F * _cdf(d1) - K * _cdf(d2)


def _cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def implied_vol(price: float, F: float, K: float, T: float, is_call: bool) -> float | None:
    """由「贴现前」期权价（price / DF）反解 IV。"""
    if T <= 0 or F <= 0 or K <= 0 or price is None:
        return None
    intrinsic = max(F - K, 0.0) if is_call else max(K - F, 0.0)
    if price <= intrinsic + 1e-9:
        return None
    lo, hi = 1e-4, 5.0
    f_lo = _call_value(lo, F, K, T, is_call) - price
    f_hi = _call_value(hi, F, K, T, is_call) - price
    if f_lo * f_hi > 0:
        return None
    for _ in range(80):  # 二分法，足够且稳定
        mid = 0.5 * (lo + hi)
        fm = _call_value(mid, F, K, T, is_call) - price
        if abs(fm) < 1e-10:
            return mid
        if f_lo * fm <= 0:
            hi, f_hi = mid, fm
        else:
            lo, f_lo = mid, fm
    return 0.5 * (lo + hi)


def _call_value(sigma: float, F: float, K: float, T: float, is_call: bool) -> float:
    c = bs76_call(F, K, T, sigma)
    if is_call:
        return c
    # put = call - (F - K)  （DF 已剔除，故为远期平价关系）
    return c - (F - K)


# --------------------------------------------------------------------------
# 单日单到期：拟合 F / DF
# --------------------------------------------------------------------------
def fit_forward(df_month: pd.DataFrame) -> tuple[float, float] | None:
    """
    用看涨-看跌平价回归出 (F, DF)。
    C - P = DF*F - DF*K  →  以 K 为自变量、C-P 为因变量做最小二乘。
    """
    need = df_month.dropna(subset=["settle"])
    c = need[need["cp"] == "C"].set_index("strike")["settle"]
    p = need[need["cp"] == "P"].set_index("strike")["settle"]
    common = c.index.intersection(p.index)
    if len(common) < 6:
        return None
    y = (c.loc[common] - p.loc[common]).astype(float)
    x = pd.Series(common, index=common).astype(float)
    # 只用近月几个平值附近的行权价，避免深虚值的微观结构噪声
    yv = np.asarray(y.values, dtype=float)
    xv = np.asarray(x.values, dtype=float)
    order = np.argsort(np.abs(xv - np.median(xv)))
    sel = order[: max(8, len(order) // 2)]
    b, a = np.polyfit(xv[sel], yv[sel], 1)
    if b >= -1e-6:
        return None
    df_ = -b
    f = a / df_
    if not (0.5 < df_ < 1.5) or f <= 0:
        return None
    return float(f), float(df_)


def smile_points(df_month: pd.DataFrame, F: float, DF: float, T: float, S: float) -> pd.DataFrame:
    """解出该到期全部可用期权的 IV，并只保留虚值一侧、位于可行区间内的点。"""
    rows = []
    for _, r in df_month.iterrows():
        k = float(r["strike"])
        m = k / S
        if not (BAND[0] <= m <= BAND[1]):
            continue
        is_call = k >= F
        if r["cp"] != ("C" if is_call else "P"):
            continue
        settle = r["settle"]
        if settle is None or not np.isfinite(settle) or settle <= 0.2:
            continue
        px = float(settle) / DF
        # 平价性检查：期权价不应显著超出远期内在价值与上限
        if px > F * 1.05:
            continue
        iv = implied_vol(px, F, k, T, is_call)
        if iv is None or not (0.01 < iv < 3.0):
            continue
        rows.append({"strike": k, "moneyness": m, "log_m": math.log(k / S), "iv": iv,
                     "cp": r["cp"], "volume": r["volume"], "open_interest": r["open_interest"]})
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def build_daily_iv(date: str, S: float, opt_day: pd.DataFrame,
                   tenor_days: float = TENOR_DAYS) -> tuple[dict, pd.DataFrame]:
    """
    单日 IV 曲面构建 + 固定期限采样。

    返回 (summary_dict, smile_df)
    """
    d = pd.Timestamp(date)
    recs = []
    for month, g in opt_day.groupby("month"):
        y, mo = int("20" + month[:2]), int(month[2:])
        expiry = third_friday(y, mo)
        T_days = (expiry - d).days
        if not (MIN_T_DAYS <= T_days <= MAX_T_DAYS):
            continue
        T = T_days / 365.0
        fit = fit_forward(g)
        if fit is None:
            continue
        F, DF = fit
        pts = smile_points(g, F, DF, T, S)
        if len(pts) < 8:
            continue
        recs.append({"month": month, "T": T, "T_days": T_days, "F": F, "DF": DF,
                     "points": pts, "expiry": expiry})

    summary: dict = {"date": date, "S": S, "n_expiry": len(recs)}
    smiles = []
    targets = {"iv_put_15": MONEYNESS_PUT, "iv_call_15": MONEYNESS_CALL, "atm_iv": 1.0}

    # 逐个到期：在 log-moneyness 上样条插值出目标点的 IV
    sampled: dict[str, list[tuple[float, float]]] = {k: [] for k in targets}
    for r in recs:
        pts = r["points"]
        x = np.asarray(pts["log_m"].values, dtype=float)
        yv = np.asarray(pts["iv"].values, dtype=float)
        order = np.argsort(x)
        x, yv = x[order], yv[order]
        # 去重（同一 log_m 多点时取均值）
        xu, inv = np.unique(np.round(x, 10), return_inverse=True)
        if len(xu) < 5:
            continue
        yu = np.zeros_like(xu)
        cnt = np.zeros_like(xu)
        np.add.at(yu, inv, yv)
        np.add.at(cnt, inv, 1.0)
        yu = yu / cnt
        if len(xu) < 8:
            continue
        try:
            from scipy.interpolate import CubicSpline

            cs = CubicSpline(xu, yu, bc_type="natural", extrapolate=True)
        except Exception:  # noqa: BLE001
            cs = None
        for key, m in targets.items():
            tgt = math.log(m)  # K/S = m  →  log(K/S)
            if cs is not None and xu[0] <= tgt <= xu[-1]:
                v = float(cs(tgt))
            else:  # 目标点超出微笑覆盖范围 → 用最近端点的线性外推兜底
                v = float(np.interp(tgt, xu, yu))
            if 0.01 < v < 3.0:
                sampled[key].append((r["T"], v))
        for _, p in pts.iterrows():
            smiles.append({"date": date, "month": r["month"], "T_days": r["T_days"],
                           "moneyness": p["moneyness"], "iv": p["iv"]})

    # 期限维度：按总方差线性插值到 30 天
    target_T = tenor_days / 365.0
    for key, pairs in sampled.items():
        pairs = sorted(pairs)
        if not pairs:
            summary[key] = None
            continue
        Ts = np.array([p[0] for p in pairs], dtype=float)
        ivs = np.array([p[1] for p in pairs], dtype=float)
        if len(pairs) == 1 or Ts[0] >= target_T:
            summary[key] = float(ivs[0])
        elif Ts[-1] <= target_T:
            summary[key] = float(ivs[-1])
        else:
            tv = (ivs**2) * Ts  # 总方差
            v = float(np.interp(target_T, Ts, tv))
            summary[key] = math.sqrt(max(v, 1e-8) / target_T)
        summary[f"{key}_n"] = len(pairs)

    if summary.get("iv_put_15") and summary.get("iv_call_15"):
        summary["iv_ratio"] = summary["iv_put_15"] / summary["iv_call_15"]
    else:
        summary["iv_ratio"] = None
    return summary, pd.DataFrame(smiles)


def build_history(panel_input: pd.DataFrame, tenor_days: float = TENOR_DAYS,
                  verbose: bool = True, snapshot_path=None) -> pd.DataFrame:
    """
    对整段历史逐日构建 IV 曲面。

    panel_input: 需含 date / S / options（每行一天，options 为该日期权明细）
    snapshot_path: 曲面明细落盘位置（默认 mo_smile_snapshot.csv）
    """
    out, all_smiles = [], []
    n = len(panel_input)
    for i, (_, row) in enumerate(panel_input.iterrows(), 1):
        if verbose and (i % 100 == 0 or i == n):
            print(f"    IV曲面 {i}/{n} …", flush=True)
        try:
            s, sm = build_daily_iv(row["date"], float(row["S"]), row["options"], tenor_days=tenor_days)
        except Exception as e:  # noqa: BLE001
            print(f"    [warn] {row['date']} 曲面构建失败: {type(e).__name__}: {e}")
            s, sm = {"date": row["date"], "S": row["S"]}, pd.DataFrame()
        out.append(s)
        if len(sm):
            all_smiles.append(sm)
    df = pd.DataFrame(out)
    if all_smiles:
        pd.concat(all_smiles, ignore_index=True).to_csv(
            snapshot_path or (DATA_DIR / "mo_smile_snapshot.csv"), index=False)
    return df
