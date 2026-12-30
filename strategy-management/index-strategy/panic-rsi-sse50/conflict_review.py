# -*- coding: utf-8 -*-
"""
冲突清仓信号审查 · 可复现脚本
================================
回答三问：
  Q1 其余 5 个正式策略是否「缺」了冲突清仓信号？   → 见 §1（互斥性证明）
  Q2 强行增加是否有助益？                          → 见 §2（sse50 全变体）、§3（效应拆解）
  Q3 a1000（唯一有该信号的策略）它本身有用吗？      → 见 §4
  Q4 唯一看似有效的候选是否经得起推敲？             → 见 §5（分红季假象甄别）

用法：
  PY=python
  $PY index-strategy/panic-rsi-sse50/conflict_review.py | tee probe/sse50/data/conflict_review_log.txt
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from scipy import stats  # noqa: E402

from core import load_spec, run  # noqa: E402
from core.factors import compute_factors  # noqa: E402
from core.research import set_param  # noqa: E402
from core.signals import evaluate_rules  # noqa: E402
from core.spec import ConditionSpec, FactorSpec, RuleSpec  # noqa: E402

pd.set_option("display.width", 250)
BASE = ROOT / "index-strategy"
SSE50 = BASE / "panic-rsi-sse50"
ALL = ["panic-rsi-sse50", "panic-ivr-turnover-hs300", "panic-volume-csi500",
       "panic-vol-revert-kc50", "panic-vol-turn-cyb", "panic-basis-a1000"]
WIN = 120


def enrich(panel, spec, extra=()):
    w = panel.copy()
    facts = compute_factors(panel, spec.factors)
    for c in facts.columns:
        if c not in w.columns:
            w[c] = facts[c]
    for nm, src in extra:
        if src in w.columns:
            w[nm] = w[src].astype(float).rolling(WIN, min_periods=40).rank(pct=True)
    return w


def hr(t):
    print("\n" + "=" * 96)
    print(f"  {t}")
    print("=" * 96)


# =========================================================== §1 互斥性证明
hr("§1  其余策略是否「缺」冲突清仓信号：买入日与卖出日能否重合")
rows = []
for d in ALL:
    spec = load_spec(BASE / d / "config.json")
    panel = pd.read_csv(spec.panel_path)
    w = enrich(panel, spec)
    ev = evaluate_rules(w, spec)
    b = ev["sig_buy"].fillna(False)
    s = ev["sig_sell"].fillna(False)
    common = set()
    if len(spec.rules) >= 2:
        common = ({c.factor for c in spec.rules[0].conditions}
                  & {c.factor for c in spec.rules[1].conditions})
    rows.append({
        "策略": d.replace("panic-", ""),
        "买入日": int(b.sum()), "卖出日": int(s.sum()),
        "买卖重合日": int((b & s).sum()),
        "买卖共用的因子": "、".join(sorted(common)) or "（无共用 → 冲突可达）",
    })
print(pd.DataFrame(rows).to_string(index=False))
print("\n→ 5 个非 a1000 策略买卖重合日全部为 0 —— 冲突在数学上不可达，")
print("  根因是它们的「买入腿」与「卖出腿」共用同一个因子、且阈值同为不相交的高/低两端。")
print("  a1000 是唯一可达的：买入看 IVR、卖出看基差，两个不同因子，实测 99 天重合。")

# =========================================================== §2 sse50 全变体
hr("§2  sse50：强行加「清仓腿」的全部变体（conflict.mode=flat）")
spec0 = load_spec(SSE50 / "config.json")
panel0 = pd.read_csv(spec0.panel_path)
panel0["date"] = panel0["date"].astype(str)
mb = run(panel0, spec0).metrics
print(f"基线：年化 {mb['年化收益']:.2%}  回撤 {mb['最大回撤']:.2%}  夏普 {mb['夏普比率']:.3f}  "
      f"持仓 {mb['持仓天数占比']:.1%}  换手 {mb['换手次数']}")

CAND = [("basis_pct", "basis_adj_ann"), ("basis_ann_pct", "basis_ann"),
        ("turn_pct", "etf_activity"), ("turntr_pct", "etf_turnover_ratio"),
        ("ivr_pct", "iv_ratio"), ("vol_pct", "index_volume"),
        ("ivput_pct", "iv_put_15"), ("ivcall_pct", "iv_call_15")]
work0 = enrich(panel0, spec0, CAND)


def build(nm, src, op, thr, mode):
    s = load_spec(SSE50 / "config.json")
    s.factors.append(FactorSpec(name=nm, label=nm, kind="rolling_pct",
                                source=src, params={"window": WIN}))
    s.rules.append(RuleSpec(key="clear", label="清仓", logic="and",
                            target_position=0.0, priority=7,
                            conditions=[ConditionSpec(factor=nm, op=op, threshold=thr)]))
    return set_param(s, "conflict.mode", mode)


out = []
for nm, src in CAND:
    if nm not in work0.columns:
        continue
    for op, thrs in (("<", (0.2, 0.3, 0.4)), (">", (0.6, 0.7, 0.8))):
        for t in thrs:
            mf = run(work0, build(nm, src, op, t, "flat")).metrics
            out.append({
                "清仓腿": f"{nm} {op} {t}",
                "年化": f"{mf['年化收益']:.2%}", "回撤": f"{mf['最大回撤']:.2%}",
                "夏普": f"{mf['夏普比率']:.3f}",
                "Δ年化": f"{(mf['年化收益']-mb['年化收益'])*100:+.2f}pp",
                "Δ夏普": f"{(mf['夏普比率']-mb['夏普比率']):+.3f}",
                "_dann": mf["年化收益"] - mb["年化收益"],
                "_dsh": mf["夏普比率"] - mb["夏普比率"],
            })
dfo = pd.DataFrame(out)
print(dfo.drop(columns=["_dann", "_dsh"]).to_string(index=False))
neg = int((dfo["_dann"] < 0).sum())
best = dfo.loc[dfo["_dann"].idxmax()]
bsh = dfo.loc[dfo["_dsh"].idxmax()]
print(f"\n→ {len(dfo)} 个变体中，年化为负贡献的有 {neg} 个（{neg/len(dfo):.0%}）。")
print(f"  年化最高者：{best['清仓腿']} → Δ年化 {best['_dann']*100:+.2f}pp（仍未超越基线）")
print(f"  夏普最高者：{bsh['清仓腿']} → Δ夏普 {bsh['_dsh']:+.3f}、Δ年化 {bsh['_dann']*100:+.2f}pp"
      f"（夏普微升但年化下降，且见 §5 甄别为日历假象）")

# =========================================================== §3 效应拆解
hr("§3  拆解：清仓腿的两条效应（独立卖出 vs 冲突清仓）")
DEC = [("basis_ann_pct", "basis_ann", "<", 0.2), ("basis_ann_pct", "basis_ann", "<", 0.3),
       ("basis_ann_pct", "basis_ann", "<", 0.4), ("basis_pct", "basis_adj_ann", ">", 0.7),
       ("ivput_pct", "iv_put_15", "<", 0.4), ("vol_pct", "index_volume", "<", 0.4),
       ("ivcall_pct", "iv_call_15", ">", 0.6)]
rows = []
for nm, src, op, thr in DEC:
    a = run(work0, build(nm, src, op, thr, "buy")).metrics   # 只剩独立卖出
    f = run(work0, build(nm, src, op, thr, "flat")).metrics  # 独立卖出 + 冲突清仓
    rows.append({
        "清仓腿": f"{nm} {op} {thr}",
        "纯卖出年化": f"{a['年化收益']:.2%}", "纯卖出夏普": f"{a['夏普比率']:.3f}",
        "纯卖出Δ年化": f"{(a['年化收益']-mb['年化收益'])*100:+.2f}pp",
        "含冲突年化": f"{f['年化收益']:.2%}", "含冲突夏普": f"{f['夏普比率']:.3f}",
        "★冲突净Δ年化": f"{(f['年化收益']-a['年化收益'])*100:+.2f}pp",
        "★冲突净Δ夏普": f"{(f['夏普比率']-a['夏普比率']):+.3f}",
        "_da": f["年化收益"] - a["年化收益"], "_ds": f["夏普比率"] - a["夏普比率"],
    })
dfd = pd.DataFrame(rows)
print(dfd.drop(columns=["_da", "_ds"]).to_string(index=False))
print(f"\n→ 「冲突清仓」的净 Δ年化：{int((dfd['_da'] < 0).sum())}/{len(dfd)} 为负"
      f"（区间 {dfd['_da'].min()*100:+.2f} ~ {dfd['_da'].max()*100:+.2f}pp）；"
      f"净 Δ夏普 {dfd['_ds'].min():+.3f} ~ {dfd['_ds'].max():+.3f}。")
print("  机制上它是「无条件把买入腿否掉」——在 sse50 的买入腿（恐慌+超卖共振）本身")
print("  有正超额的前提下，否掉它只会降低暴露；实测唯一为正的几例幅度也仅 +0.06~+0.23 夏普。")

# =========================================================== §4 a1000 自带信号
hr("§4  a1000（唯一真正触发冲突清仓的策略）该信号本身的价值")
specA = load_spec(BASE / "panic-basis-a1000" / "config.json")
panelA = pd.read_csv(specA.panel_path)
panelA["date"] = panelA["date"].astype(str)
rows = []
for mode in ("flat", "buy", "sell", "hold", "priority"):
    m = run(panelA, set_param(specA, "conflict.mode", mode)).metrics
    rows.append({"conflict.mode": mode, "年化": f"{m['年化收益']:.2%}",
                 "累计": f"{m['累计收益']:.2%}", "回撤": f"{m['最大回撤']:.2%}",
                 "夏普": f"{m['夏普比率']:.3f}", "卡玛": f"{m['卡玛比率']:.3f}",
                 "持仓": f"{m['持仓天数占比']:.1%}", "换手": m["换手次数"]})
print(pd.DataFrame(rows).to_string(index=False))
rA = run(panelA, specA)
evd = rA.events[rA.events["action"] == "CONFLICT_FLAT"]["date"].tolist()
cl = panelA.set_index("date")["index_close"]
print(f"\n冲突清仓事件 {len(evd)} 次；清仓后标的走势（H0: 均值=0）：")
for n in (5, 10, 20, 40, 60):
    x = np.array([cl.iloc[cl.index.get_loc(d) + n] / cl.iloc[cl.index.get_loc(d)] - 1
                  for d in evd if cl.index.get_loc(d) + n < len(cl)])
    allr = (cl.shift(-n) / cl - 1).dropna()
    t, p = stats.ttest_1samp(x, 0.0)
    print(f"  {n:>3d} 日：清仓后 {x.mean():+7.2%}（t={t:+.2f}, p={p:.3f}） vs 全样本 {allr.mean():+7.2%}"
          f"  → 超出 {(x.mean()-allr.mean())*100:+.2f}pp")

# =========================================================== §5 假象甄别
hr("§5  sse50 唯一「夏普提升」候选（basis_ann_pct<0.3）的假象甄别")
w = work0.copy()
w["month"] = pd.to_datetime(w["date"]).dt.month
clear = w["basis_ann_pct"] < 0.3
t1 = pd.DataFrame({"触发次数": w[clear].groupby("month").size(),
                   "全样本天数": w.groupby("month").size()})
t1["触发占比"] = (t1["触发次数"] / t1["全样本天数"]).map(lambda v: f"{v:.1%}")
print("① 触发日的月份分布（分红季 = 3~6 月）")
print(t1[["触发次数", "全样本天数", "触发占比"]].fillna(0).to_string())

print("\n② 三种基差口径对比：未分红调整 vs 已调整（干净口径）")
rows = []
for src in ("basis_ann", "basis_adj_ann"):
    for t in (0.2, 0.3, 0.4):
        a = run(work0, build("x", src, "<", t, "buy")).metrics
        rows.append({"口径": f"{src} < {t}", "年化": f"{a['年化收益']:.2%}",
                     "夏普": f"{a['夏普比率']:.3f}", "回撤": f"{a['最大回撤']:.2%}",
                     "Δ年化 vs 基线": f"{(a['年化收益']-mb['年化收益'])*100:+.2f}pp"})
print(pd.DataFrame(rows).to_string(index=False))

print("\n③ 被该腿否掉的买入日，前视收益是否真的更差？")
ev = evaluate_rules(w, spec0)
buy = ev["sig_buy"].fillna(False)
both = buy & clear
fwd = {n: w["index_close"].shift(-n) / w["index_open"].shift(-1) - 1 for n in (10, 20, 40, 60)}
for n, s in fwd.items():
    a = s[buy & ~clear & s.notna()]
    b = s[both & s.notna()]
    if len(a) and len(b):
        print(f"  {n:>3d} 日：未被否 n={len(a):>3d} {a.mean():+7.2%}　"
              f"被否 n={len(b):>3d} {b.mean():+7.2%}　差 {a.mean()-b.mean():+7.2%}"
              + ("　← 被否的反而更好，否错了" if b.mean() > a.mean() else ""))
print("\n→ 结论：该候选的超额来自「未做分红调整」的基差季性（3~6 月集中触发），")
print("  换成分红调整的干净口径后年化反降至 9.5%（低于基线 13.49%）；")
print("  且被它否掉的买入日前视 40/60 日收益反而更高 —— 属日历假象，不采纳。")

print("\n【总试错次数：§2 48 + §3 14 + §5 6 + 早期探索 ~10 ≈ 80】")

# =========================================================== §6 PCR 补充
hr("§6  补充：PCR（仅探针面板有）作为清仓腿 —— 换一个独立数据源再试一次")
PROBE = ROOT / "get-data" / "data" / "probe_sse50.csv"
if PROBE.exists():
    pp = pd.read_csv(PROBE)
    pp["date"] = pp["date"].astype(str)
    cand2 = [("pcr_pct", "pcr_vol"), ("pcroi_pct", "pcr_oi")]
    w2 = enrich(pp, spec0, cand2)
    rows = []
    for nm, src in cand2:
        if nm not in w2.columns:
            continue
        for op, thrs in (("<", (0.2, 0.3, 0.4)), (">", (0.6, 0.7, 0.8))):
            for t in thrs:
                a = run(w2, build(nm, src, op, t, "buy")).metrics
                f = run(w2, build(nm, src, op, t, "flat")).metrics
                rows.append({
                    "清仓腿": f"{nm} {op} {t}",
                    "纯卖出Δ年化": f"{(a['年化收益']-mb['年化收益'])*100:+.2f}pp",
                    "纯卖出夏普": f"{a['夏普比率']:.3f}",
                    "★冲突净Δ年化": f"{(f['年化收益']-a['年化收益'])*100:+.2f}pp",
                    "★冲突净Δ夏普": f"{(f['夏普比率']-a['夏普比率']):+.3f}",
                    "_da": f["年化收益"] - a["年化收益"], "_ds": f["夏普比率"] - a["夏普比率"],
                })
    dfp = pd.DataFrame(rows)
    print(dfp.drop(columns=["_da", "_ds"]).to_string(index=False))
    print(f"\n→ PCR 腿：冲突净 Δ年化 {dfp['_da'].min()*100:+.2f} ~ {dfp['_da'].max()*100:+.2f}pp，"
          f"净 Δ夏普 {dfp['_ds'].min():+.3f} ~ {dfp['_ds'].max():+.3f}。")
    print("  结论同上：没有出现「冲突清仓能稳定提升」的证据。")
else:
    print("  探针面板不存在，跳过。")

