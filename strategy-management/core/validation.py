# -*- coding: utf-8 -*-
"""
core/validation.py —— 过拟合与回测美化检验工具包
=================================================

回测结果好看有很多种「假」的可能，本模块把它们分类成可执行的检验：

┌──────────────────────┬───────────────────────────────────────────────┐
│ 怀疑              　 │ 检验                           　              │
├──────────────────────┼───────────────────────────────────────────────┤
│ 用了未来信息（泄漏）   │ `leakage_check`      扩窗重算 vs 全样本比对     │
│ 参数被"调"到最优      │ `param_surface`      参数敏感性曲面            │
│ 只知道这一段历史      │ `rolling_oos`        滚动样本外（训练→测试）    │
│ 恰好赶上了行情        │ `random_shift_test`  随机错位对照              │
│ 没跑赢随机择时        │ `random_signal_test` 随机信号对照（同持仓分布）  │
│ 收益集中在少数几天    │ `return_concentration` 收益集中度              │
│ 靠试参数试出来的      │ `deflated_sharpe`    多重检验修正的夏普         │
│ 没算成本              │ `cost_sensitivity`   成本敏感性                │
│ 依赖"恰好能成交"      │ `lag_sensitivity`    执行延迟敏感性            │
│ 换个市场就失效        │ `transfer_test`      跨市场复现                │
└──────────────────────┴───────────────────────────────────────────────┘

判据（经验法则）
----------------
- `leakage_check`：必须**完全相等**，出现任何差异都说明有前视，回测全部作废。
- `param_surface`：最优解应在**平台上而非尖峰上**；邻域整体塌陷 = 过拟合。
- `rolling_oos`：测试段应保留大部分收益；若测试段普遍远低于训练段 = 过拟合。
- `random_shift_test`：p 值 < 0.05 才算择时有效；否则"只是碰巧持有对了时候"。
- `random_signal_test`：真实夏普应显著高于随机信号分布的高分位。
- `return_concentration`：去掉最好的 N 天后仍有正收益；否则靠运气。
- `deflated_sharpe`：DSR > 0.95 才在考虑了试错次数后仍显著。
- 成本/延迟：加 5bp 成本、延迟 1 天仍成立，才算有真 edge。
- `transfer_test`：同一逻辑换标的仍有效 → 大概率是真规律而非噪声。
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd

from .engine import RunResult, backtest, metrics, run
from .factors import compute_factors
from .research import set_param
from .spec import StrategySpec

EULER = 0.5772156649015329


# ==========================================================================
# 1. 前视泄漏检验
# ==========================================================================
def leakage_check(panel: pd.DataFrame, spec: StrategySpec,
                  n_checkpoints: int = 24, seed: int = 0,
                  tol: float = 1e-9) -> pd.DataFrame:
    """
    扩窗重算检验：把面板截断到某日 T（只用 T 及之前的数据）重算全部因子，
    与全样本口径下 T 日的因子值比较。

    原理：任何合法的时序因子都只能依赖 t <= T 的信息，因此两者**必须完全相等**。
    只要出现差异，就说明因子用到了未来数据（全样本统计量、中心对齐窗口、shift(-n)、
    或用全期分位做标准化等），整个回测随之作废。

    返回每个因子在各检查点的最大绝对偏差。
    """
    df = panel.copy().reset_index(drop=True)
    df["date"] = df["date"].astype(str)
    total = len(df)
    if total < 200:
        raise ValueError("面板太短，无法做泄漏检验")

    # 全样本口径的因子
    full_fac = compute_factors(df, spec.factors)

    lo = int(total * 0.4)
    idxs = np.unique(np.linspace(lo, total - 1, n_checkpoints).astype(int))

    rows = []
    for i in idxs:
        sub = df.iloc[: i + 1]
        try:
            sub_fac = compute_factors(sub, spec.factors)
        except Exception as e:  # noqa: BLE001
            rows.append({"date": df["date"].iat[i], "factor": "*", "max_abs_diff": np.nan,
                         "note": f"重算失败: {e}"})
            continue
        for f in spec.factors:
            if f.name not in full_fac.columns or f.name not in sub_fac.columns:
                continue
            a = full_fac[f.name].iat[i]
            b = sub_fac[f.name].iat[-1]
            if (a is None) or (isinstance(a, float) and np.isnan(a)):
                diff = 0.0 if (b is None or (isinstance(b, float) and np.isnan(b))) else np.inf
            else:
                diff = abs(float(a) - float(b))
            rows.append({"date": df["date"].iat[i], "factor": f.name, "max_abs_diff": diff})
    out = pd.DataFrame(rows)
    return out


def leakage_summary(res: pd.DataFrame, tol: float = 1e-9) -> pd.DataFrame:
    """汇总泄漏检验：逐因子给出最大偏差与是否通过。"""
    g = res.groupby("factor")["max_abs_diff"].agg(["max", "count"]).reset_index()
    g.rename(columns={"max": "最大偏差", "count": "检查点数"}, inplace=True)
    g["判定"] = np.where(g["最大偏差"] <= tol, "通过", "❌ 存在前视")
    return g


# ==========================================================================
# 2. 参数敏感性曲面
# ==========================================================================
def param_surface(panel: pd.DataFrame, spec: StrategySpec,
                  params: dict[str, list], metric: str = "年化收益") -> pd.DataFrame:
    """
    多维参数曲面。neighbourhood 的整体水平比单点最优更重要：
    如果最优点周围明显塌陷，说明这个"最优"是噪声。
    """
    import itertools
    keys = list(params)
    rows = []
    for combo in itertools.product(*[params[k] for k in keys]):
        s = spec
        for k, v in zip(keys, combo):
            s = set_param(s, k, v)
        try:
            r = run(panel, s)
        except Exception:  # noqa: BLE001
            continue
        rec = dict(zip(keys, combo))
        rec["年化收益"] = r.metrics.get("年化收益")
        rec["最大回撤"] = r.metrics.get("最大回撤")
        rec["夏普"] = r.metrics.get("夏普比率")
        rec["换手"] = r.metrics.get("换手次数")
        rows.append(rec)
    return pd.DataFrame(rows)


def surface_matrix(df: pd.DataFrame, x: str, y: str, metric: str = "年化收益") -> pd.DataFrame:
    """把曲面透视成矩阵，便于肉眼看是否连续、是否有孤峰。"""
    return df.pivot_table(index=y, columns=x, values=metric)


# ==========================================================================
# 3. 滚动样本外（训练 → 测试）
# ==========================================================================
def rolling_oos(panel: pd.DataFrame, spec: StrategySpec, grid: dict[str, list],
                n_splits: int = 4, train_ratio: float = 0.5,
                metric: str = "年化收益") -> pd.DataFrame:
    """
    滚动样本外：在训练段挑最优参数，拿到紧邻的测试段去跑，观察「训练-测试落差」。

    这是最接近真实使用场景的检验：你只能根据历史挑参数，然后承受未来。
    若测试段收益普遍远低于训练段（甚至为负），说明参数是拟合出来的。
    """
    df = panel.copy().reset_index(drop=True)
    df["date"] = df["date"].astype(str)
    dates = df["date"].tolist()
    n = len(dates)
    step = int(n * (1 - train_ratio) / n_splits) if n_splits else 0
    if step <= 0:
        raise ValueError("n_splits 太大或面板太短")

    rows = []
    for k in range(n_splits):
        tr_end = int(n * train_ratio) + k * step
        te_start, te_end = tr_end, min(tr_end + step, n)
        if te_end - te_start < 60 or tr_end < 300:
            continue
        tr_a, tr_b = dates[0], dates[tr_end - 1]
        te_a, te_b = dates[te_start], dates[te_end - 1]

        # 训练段选参
        best, best_m, best_desc = None, -1e9, None
        for desc, s in _grid_variants(spec, grid):
            s_tr = set_param_fixed(s, {"backtest.start": tr_a, "backtest.end": tr_b})
            try:
                r = run(df, s_tr)
            except Exception:  # noqa: BLE001
                continue
            v = r.metrics.get(metric)
            if v is not None and v > best_m:
                best, best_m, best_desc = s, v, desc
        if best is None:
            continue
        # 测试段评估（用训练段选出的参数）
        s_te = set_param_fixed(best, {"backtest.start": te_a, "backtest.end": te_b})
        r_te = run(df, s_te)
        rows.append({
            "训练段": f"{tr_a}~{tr_b}", "测试段": f"{te_a}~{te_b}",
            "选出参数": _desc_str(best_desc),
            "训练段年化": best_m,
            "测试段年化": r_te.metrics.get("年化收益"),
            "测试段回撤": r_te.metrics.get("最大回撤"),
            "测试段夏普": r_te.metrics.get("夏普比率"),
            "测试段事件": len(r_te.events),
        })
    out = pd.DataFrame(rows)
    if len(out):
        out["落差"] = out["测试段年化"] - out["训练段年化"]
    return out


def set_param_fixed(spec: StrategySpec, overrides: dict) -> StrategySpec:
    for k, v in overrides.items():
        spec = set_param(spec, k, v)
    return spec


def _grid_variants(spec: StrategySpec, grid: dict[str, list]):
    import itertools
    keys = list(grid)
    for combo in itertools.product(*[grid[k] for k in keys]):
        desc = dict(zip(keys, combo))
        s = spec
        for k, v in desc.items():
            s = set_param(s, k, v)
        yield desc, s


def _desc_str(desc: dict) -> str:
    if not desc:
        return "—"
    return ", ".join(f"{k.split(':')[-1]}={v}" for k, v in desc.items())


# ==========================================================================
# 4. 随机错位对照（circular shift）
# ==========================================================================
def random_shift_test(res: RunResult, n: int = 2000, seed: int = 0) -> dict:
    """
    保持仓位序列的**完整结构**（持仓段长度、切换节奏一模一样），
    只把它相对收益序列随机旋转错位，看能跑出多少收益。

    这检验的是「择时」本身：如果真实结果落在随机分布中间，说明这个仓位序列
    只是"恰好"对上了行情，没有超越"同样持仓、随机时点"的能力。

    返回 {实际值, 随机均值, 随机标准差, p值, 分位数}
    """
    rng = np.random.default_rng(seed)
    df = res.full.copy()
    if len(df) < 200:
        raise ValueError("数据太短")
    pos = df["target_position"].fillna(0.0).to_numpy(dtype=float)
    n_pos = len(pos)

    # 回测区间掩码
    m = df["date"].astype(str) >= res.spec.backtest.start
    if res.spec.backtest.end:
        m &= df["date"].astype(str) <= res.spec.backtest.end

    actual = res.metrics.get("年化收益")
    ann, dds = [], []
    for _ in range(n):
        k = int(rng.integers(1, n_pos))
        d2 = df.copy()
        d2["target_position"] = np.roll(pos, k)
        d2 = backtest(d2, res.spec)
        bt = d2[m.to_numpy()]
        if len(bt) < 60:
            continue
        mm = metrics(bt, res.spec, "strategy_ret")
        ann.append(mm.get("年化收益"))
        dds.append(mm.get("最大回撤"))
    ann = np.array([x for x in ann if x is not None and np.isfinite(x)])
    if len(ann) == 0:
        return {"实际年化": actual, "可比较样本": 0}
    p = float((ann >= actual).mean())
    return {
        "实际年化": float(actual),
        "随机均值": float(ann.mean()),
        "随机标准差": float(ann.std(ddof=0)),
        "随机5%分位": float(np.percentile(ann, 5)),
        "随机50%分位": float(np.percentile(ann, 50)),
        "随机95%分位": float(np.percentile(ann, 95)),
        "随机最大": float(ann.max()),
        "p值(随机≥实际)": p,
        "z分数": float((actual - ann.mean()) / ann.std(ddof=0)) if ann.std(ddof=0) > 0 else np.nan,
        "样本数": int(len(ann)),
        "实际最大回撤": res.metrics.get("最大回撤"),
        "随机回撤中位": float(np.nanmedian(dds)) if len(dds) else None,
    }


# ==========================================================================
# 5. 随机信号对照（校准到相同的持仓分布）
# ==========================================================================
def random_signal_test(panel: pd.DataFrame, spec: StrategySpec, res: RunResult,
                       n: int = 500, seed: int = 0) -> dict:
    """
    生成与真实策略**持仓占比与切换频率都相近**的随机仓位序列，比较绩效分布。

    与 random_shift 的区别：那个保持仓位序列不变只改时点；
    这个是完全随机生成信号（用真实策略的 0→1 / 1→0 转移概率校准成马尔可夫链），
    回答「随便什么时候进出，能跑出这个成绩的概率有多大」。
    """
    rng = np.random.default_rng(seed)
    df = res.full.copy()
    pos = df["target_position"].fillna(0.0).to_numpy(dtype=float)
    m = df["date"].astype(str) >= spec.backtest.start
    if spec.backtest.end:
        m &= df["date"].astype(str) <= spec.backtest.end
    mm = m.to_numpy()

    # 从真实序列估计转移概率
    p01 = float(((pos[1:] > 0) & (pos[:-1] <= 0)).sum() / max((pos[:-1] <= 0).sum(), 1))
    p10 = float(((pos[1:] <= 0) & (pos[:-1] > 0)).sum() / max((pos[:-1] > 0).sum(), 1))
    p_start = float((pos > 0).mean())

    actual = res.metrics.get("年化收益")
    out = []
    for _ in range(n):
        sim = np.zeros(len(pos))
        cur = 1.0 if rng.random() < p_start else 0.0
        for i in range(len(pos)):
            sim[i] = cur
            if cur > 0:
                cur = 0.0 if rng.random() < p10 else 1.0
            else:
                cur = 1.0 if rng.random() < p01 else 0.0
        d2 = df.copy()
        d2["target_position"] = sim
        d2 = backtest(d2, spec)
        bt = d2[mm]
        if len(bt) < 60:
            continue
        met = metrics(bt, spec, "strategy_ret")
        out.append((met.get("年化收益"), met.get("夏普比率"), met.get("最大回撤"),
                    met.get("持仓天数占比")))
    arr = pd.DataFrame(out, columns=["年化", "夏普", "回撤", "持仓占比"]).dropna(subset=["年化"])
    if arr.empty:
        return {"实际年化": actual, "样本数": 0}
    return {
        "真实转移概率 p(空→多)": p01,
        "真实转移概率 p(多→空)": p10,
        "实际年化": float(actual),
        "实际夏普": res.metrics.get("夏普比率"),
        "随机年化均值": float(arr["年化"].mean()),
        "随机年化95%分位": float(arr["年化"].quantile(0.95)),
        "随机年化最大": float(arr["年化"].max()),
        "随机夏普均值": float(arr["夏普"].mean()),
        "随机夏普95%分位": float(arr["夏普"].quantile(0.95)),
        "p值(随机≥实际年化)": float((arr["年化"] >= actual).mean()),
        "样本数": int(len(arr)),
        "_dist": arr,
    }


# ==========================================================================
# 6. 收益集中度
# ==========================================================================
def return_concentration(res: RunResult, n_list=(1, 5, 10, 20, 30)) -> pd.DataFrame:
    """
    去掉表现最好的 N 个交易日后，剩余收益如何？
    如果策略的全部收益都来自极少数几天，那它在统计上几乎是不可复制的。
    """
    r = res.bt["strategy_ret"].fillna(0.0).to_numpy(dtype=float)
    total = float(np.prod(1 + r) - 1)
    order = np.argsort(-r)
    rows = [{"去掉最好N天": 0, "剩余累计收益": total, "剩余占比": 1.0,
             "剩余年化": (1 + total) ** (252 / len(r)) - 1}]
    for k in n_list:
        if k >= len(r):
            continue
        keep = np.delete(r, order[:k])
        c = float(np.prod(1 + keep) - 1)
        rows.append({
            "去掉最好N天": k,
            "剩余累计收益": c,
            "剩余占比": c / total if total != 0 else np.nan,
            "剩余年化": (1 + c) ** (252 / len(keep)) - 1,
        })
    return pd.DataFrame(rows)


# ==========================================================================
# 7. Deflated Sharpe Ratio（多重检验修正）
# ==========================================================================
def deflated_sharpe(res: RunResult, n_trials: int,
                    sharpe_variance: float | None = None) -> dict:
    """
    Bailey & López de Prado (2014) 的 Deflated Sharpe Ratio。

    直觉：如果你试了 N 组参数，即使全是纯噪声，「最好的那个」夏普也会相当高。
    DSR 把「试错次数」折算进显著性门槛，回答「扣掉试错后还剩多少显著性」。

    参数
    ----
    n_trials          : 一共试过多少组配置（必须诚实统计，含失败的）
    sharpe_variance   : 各次试验夏普的方差（本模块可用 param_surface 结果传入）

    判定：DSR > 0.95 才算在多重检验下仍显著。
    """
    r = res.bt["strategy_ret"].fillna(0.0).to_numpy(dtype=float)
    T = len(r)
    if T < 30:
        raise ValueError("样本太短")
    sd = r.std(ddof=0)
    sr = r.mean() / sd if sd > 0 else np.nan           # 日频夏普
    g3 = float(pd.Series(r).skew())
    g4 = float(pd.Series(r).kurtosis() + 3.0)          # 转换为非超额峰度
    ann = res.spec.backtest.annual_trading_days
    sr_ann = sr * np.sqrt(ann)

    # 若未提供试验夏普方差，用「纯噪声下夏普的标准误」近似
    if sharpe_variance is None:
        sharpe_variance = 1.0 / T     # 单次试验夏普的近似方差（日频尺度）

    # 期望的最大夏普（在 N 次独立试验的零假设下）
    from math import erf, sqrt
    def _z(p):
        # 标准正态分位（Acklam 近似，足够精确）
        a = [-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
             1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00]
        b = [-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
             6.680131188771972e+01, -1.328068155288572e+01]
        c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
             -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00]
        d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
             3.754408661907416e+00]
        plow, phigh = 0.02425, 1 - 0.02425
        if p < plow:
            q = sqrt(-2 * np.log(p))
            return (((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1)
        if p <= phigh:
            q = p - 0.5; rr = q*q
            return (((((a[0]*rr+a[1])*rr+a[2])*rr+a[3])*rr+a[4])*rr+a[5])*q / (((((b[0]*rr+b[1])*rr+b[2])*rr+b[3])*rr+b[4])*rr+1)
        q = sqrt(-2 * np.log(1 - p))
        return -(((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1)

    def _cdf(x):
        return 0.5 * (1.0 + erf(x / np.sqrt(2.0)))

    N = max(int(n_trials), 2)
    e = np.e
    sr0 = np.sqrt(sharpe_variance) * (
        (1 - EULER) * _z(1 - 1.0 / N) + EULER * _z(1 - 1.0 / (N * e))
    )
    # 非正态修正后的 DSR
    denom = np.sqrt(1 - g3 * sr + (g4 - 1) / 4.0 * sr**2)
    dsr = _cdf((sr - sr0) * np.sqrt(T - 1) / denom) if denom > 0 else np.nan

    return {
        "观察夏普(年化)": float(sr_ann),
        "日频夏普": float(sr),
        "偏度": g3, "峰度": g4,
        "试错次数 N": N,
        "零假设下的期望最大夏普(日频)": float(sr0),
        "零假设期望最大夏普(年化)": float(sr0 * np.sqrt(ann)),
        "DSR": float(dsr),
        "判定": "通过（DSR>0.95）" if (dsr == dsr and dsr > 0.95) else "未通过",
    }


def dsr_breakeven(res: RunResult, sharpe_variance: float | None = None,
                  target: float = 0.95, hi: int = 4096) -> dict:
    """
    DSR 的「临界试错次数」：试到多少次之后 DSR 会跌破 target（默认 0.95）。

    这比单点报告 DSR 更有信息量：它把结论从「通过/不通过」变成
    「只要独立试验不超过 N 次就仍然显著」。若 N 远大于实际做过的**独立**设计决策数，
    说明策略在多重检验下依然站得住。
    """
    lo = 1
    d_hi = deflated_sharpe(res, n_trials=hi, sharpe_variance=sharpe_variance)
    if d_hi["DSR"] > target:
        return {"临界试错次数": float(hi), "说明": f"试到 {hi} 次仍未跌破 {target}"}
    for _ in range(40):
        mid = (lo + hi) / 2
        d = deflated_sharpe(res, n_trials=int(round(mid)), sharpe_variance=sharpe_variance)
        if d["DSR"] > target:
            lo = mid
        else:
            hi = mid
    return {
        "临界试错次数": float(round(lo, 1)),
        "说明": f"独立试验超过约 {round(lo)} 次后，DSR 将跌破 {target}",
    }


def concentration_benchmark(res: RunResult, n_list=(1, 5, 10, 20, 30)) -> pd.DataFrame:
    """
    收益集中度对照：策略 vs 买入持有。

    单看策略「去掉最好 N 天就归零」不够 —— 股票指数的收益本身就是极度集中的。
    必须和买入持有对比：若策略的集中度**低于**买入持有，说明它反而更分散、
    而不是「靠几天运气」。
    """
    def conc(r):
        r = np.asarray(r, dtype=float)
        total = float(np.prod(1 + r) - 1)
        order = np.argsort(-r)
        rows = []
        for k in n_list:
            if k >= len(r):
                continue
            keep = np.delete(r, order[:k])
            c = float(np.prod(1 + keep) - 1)
            rows.append({"去掉最好N天": k, "剩余累计": c,
                         "剩余占比": (c / total) if total else np.nan})
        return pd.DataFrame(rows)

    a = conc(res.bt["strategy_ret"].fillna(0.0))
    b = conc(res.bt["benchmark_ret"].fillna(0.0))
    m = a.merge(b, on="去掉最好N天", suffixes=("_策略", "_买入持有"))
    return m


# ==========================================================================
# 8. 成本与执行延迟敏感性
# ==========================================================================
def cost_sensitivity(panel: pd.DataFrame, spec: StrategySpec,
                     costs_bps: list[float]) -> pd.DataFrame:
    """加成本后还剩多少？换手高的策略在这一关掉得最快。"""
    rows = []
    for c in costs_bps:
        s = set_param(spec, "execution.cost_bps", c)
        r = run(panel, s)
        rows.append({
            "单边成本(bp)": c,
            "年化收益": r.metrics.get("年化收益"),
            "累计收益": r.metrics.get("累计收益"),
            "最大回撤": r.metrics.get("最大回撤"),
            "夏普": r.metrics.get("夏普比率"),
            "换手次数": r.metrics.get("换手次数"),
            "成本拖累(年化)": r.metrics.get("年化收益") - run(panel, spec).metrics.get("年化收益"),
        })
    return pd.DataFrame(rows)


def lag_sensitivity(panel: pd.DataFrame, spec: StrategySpec,
                    lags: list[int]) -> pd.DataFrame:
    """
    执行延迟敏感性。真实边缘应当"缓降"；
    若延迟 1 天收益就崩塌，说明信号捕捉的是极短期效应（很可能是噪声或隐含前视）。
    """
    rows = []
    for L in lags:
        s = set_param(spec, "execution.lag", L)
        r = run(panel, s)
        rows.append({
            "执行延迟(交易日)": L,
            "年化收益": r.metrics.get("年化收益"),
            "最大回撤": r.metrics.get("最大回撤"),
            "夏普": r.metrics.get("夏普比率"),
            "换手次数": r.metrics.get("换手次数"),
        })
    return pd.DataFrame(rows)


# ==========================================================================
# 9. 跨市场复现
# ==========================================================================
def transfer_test(markets: dict[str, tuple[pd.DataFrame, StrategySpec]],
                  ) -> pd.DataFrame:
    """
    把**同一份策略配置**（因子定义/阈值/规则/执行口径完全不变）换到其它标的上跑。

    这是最强的外部有效性检验：如果逻辑是"真规律"（比如隐波偏斜与基差能反映
    短期情绪极值），换一个品种应当仍有正效果；如果只是在特定品种特定时段
    拟合出来的，换个市场多半失效。

    markets: {市场名: (panel, spec)}
    """
    rows = []
    for name, (panel, spec) in markets.items():
        bt = panel.copy()
        bt["date"] = bt["date"].astype(str)
        try:
            r = run(bt, spec)
        except Exception as e:  # noqa: BLE001
            rows.append({"市场": name, "年化收益": None, "备注": f"失败: {e}"})
            continue
        m = r.metrics
        rows.append({
            "市场": name,
            "区间": f"{r.bt['date'].iloc[0]}~{r.bt['date'].iloc[-1]}",
            "交易日数": m.get("交易日数"),
            "年化收益": m.get("年化收益"),
            "累计收益": m.get("累计收益"),
            "最大回撤": m.get("最大回撤"),
            "夏普": m.get("夏普比率"),
            "持仓占比": m.get("持仓天数占比"),
            "换手": m.get("换手次数"),
            "基准年化": r.metrics_bench.get("年化收益"),
        })
    return pd.DataFrame(rows)


def bootstrap_ci(res: RunResult, n: int = 2000, block: int = 20,
                 seed: int = 0) -> dict:
    """
    移动区块自助法（moving block bootstrap）：对日收益抽样重排，
    给出年化收益与夏普的置信区间。

    用区块而非单点，是为了保留收益的短期自相关（波动聚集）。
    """
    rng = np.random.default_rng(seed)
    r = res.bt["strategy_ret"].fillna(0.0).to_numpy(dtype=float)
    T = len(r)
    nb = int(np.ceil(T / block))
    ann = res.spec.backtest.annual_trading_days
    outs = []
    for _ in range(n):
        starts = rng.integers(0, T - block, size=nb)
        sample = np.concatenate([r[s : s + block] for s in starts])[:T]
        c = float(np.prod(1 + sample) - 1)
        sd = sample.std(ddof=0)
        outs.append(((1 + c) ** (ann / T) - 1, sample.mean() / sd * np.sqrt(ann) if sd > 0 else np.nan))
    arr = np.array(outs, dtype=float)
    return {
        "年化收益_点估计": res.metrics.get("年化收益"),
        "年化收益_2.5%分位": float(np.nanpercentile(arr[:, 0], 2.5)),
        "年化收益_97.5%分位": float(np.nanpercentile(arr[:, 0], 97.5)),
        "年化收益_中位": float(np.nanmedian(arr[:, 0])),
        "夏普_2.5%分位": float(np.nanpercentile(arr[:, 1], 2.5)),
        "夏普_97.5%分位": float(np.nanpercentile(arr[:, 1], 97.5)),
        "P(年化<=0)": float((arr[:, 0] <= 0).mean()),
        "区块长度": block, "样本数": n,
    }
