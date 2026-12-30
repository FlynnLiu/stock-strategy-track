# -*- coding: utf-8 -*-
"""
中证500 冲突清仓审查 · 可复现脚本
==================================
背景：csi500 现规则
    买入 vol_ratio_pct250 > 0.7  且  turnover_pct250 > 0.7
    卖出 vol_ratio_pct250 < 0.45
→ 买卖腿共用 vol_ratio_pct250，阈值 0.7 / 0.45 不相交 → 冲突在数学上不可达。

★ 两个与其他市场不同的前提：
  ① **本市场没有股指期权**（中金所只挂 IC，无 IO/MO/HO）→ iv_ratio / atm_iv / pcr 全部为空，
     候选清仓腿只能来自「期货基差 / 现货量能 / 换手率代理 / 两融」。
  ② ★ **信号可回溯到 2016-04 起**（ETC 面板自 2015-04，250 日分位预热后可用），
     而委托区间只从 2023-04 开始 → **有约 7 年的区间外样本可做「判据 2」**，
     是本次审查中区间外验证力度最强的一个市场。

★ 与 hs300 相同的结构特征：**卖出腿没用 turnover** →
  清仓腿有三类构造：(A) 独立因子 (B) 同因子「过极端否决」 (C) turnover 另一腿

用法：
  PY=python
  $PY index-strategy/panic-volume-csi500/conflict_review.py | tee probe/csi500/data/conflict_review_log.txt
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from core import load_spec, run  # noqa: E402
from core.factors import compute_factors  # noqa: E402
from core.research import set_param  # noqa: E402
from core.signals import evaluate_rules  # noqa: E402
from core.spec import ConditionSpec, FactorSpec, RuleSpec  # noqa: E402
from core.validation import deflated_sharpe, dsr_breakeven  # noqa: E402

pd.set_option("display.width", 250)
HERE = ROOT / "index-strategy" / "panic-volume-csi500"
WIN = 250          # 与现有 config 的因子窗口一致
SPAN_MAIN = ("2023-04-26", "2026-10-13")     # 委托区间
SPAN_OOS = ("2016-04-01", "2023-04-25")      # ★ 区间外（本市场最长可用）
SPAN_ALL = ("2016-04-01", "2026-10-13")      # 信号可用全区间


def hr(t):
    print("\n" + "=" * 96)
    print(f"  {t}")
    print("=" * 96)


spec0 = load_spec(HERE / "config.json")
panel = pd.read_csv(spec0.panel_path)
panel["date"] = panel["date"].astype(str)
mb = run(panel, spec0).metrics
print(f"csi500 面板 {len(panel)} 行  {panel['date'].iloc[0]} ~ {panel['date'].iloc[-1]}")
print(f"\n[基线] 年化 {mb['年化收益']:.2%}  回撤 {mb['最大回撤']:.2%}  夏普 {mb['夏普比率']:.3f}  "
      f"卡玛 {mb['卡玛比率']:.3f}  持仓 {mb['持仓天数占比']:.1%}  换手 {mb['换手次数']}")

# =========================================================== §1 互斥性 / 死代码
hr("§1  互斥性证明：买入日与卖出日能否重合 + conflict.mode 敏感度")
w = panel.copy()
facts = compute_factors(panel, spec0.factors)
for c in facts.columns:
    if c not in w.columns:
        w[c] = facts[c]
ev = evaluate_rules(w, spec0)
b, s = ev["sig_buy"].fillna(False), ev["sig_sell"].fillna(False)
print(f"  买入触发 {int(b.sum())} 天　卖出触发 {int(s.sum())} 天　**重合 {(b & s).sum()} 天**")
print("  买卖共用因子：vol_ratio_pct250（买 >0.7 / 卖 <0.45）→ 互斥")

print("\n  conflict.mode 敏感度：")
seen = {}
for mode in ("flat", "buy", "sell", "hold", "priority"):
    m = run(panel, set_param(spec0, "conflict.mode", mode)).metrics
    seen[mode] = (round(m["年化收益"], 8), round(m["夏普比率"], 8), m["换手次数"])
    print(f"    {mode:9s} 年化 {m['年化收益']:>9.4%}  夏普 {m['夏普比率']:.4f}  换手 {m['换手次数']:>3d}")
print(f"\n  → {'⚠️ 5 种模式结果完全相同 = 死代码' if len(set(seen.values())) == 1 else '★ 有效'}"
      f"（events: {run(panel, spec0).events['action'].value_counts().to_dict()}）")

# ★ 本市场有无期权
print("\n  期权列可用性（决定候选范围）：")
for c in ("iv_ratio", "atm_iv", "pcr_vol"):
    if c in w.columns:
        print(f"    {c:10s} 非空 {int(w[c].notna().sum()):>5d} 天"
              + ("　← 本市场无期权，不可用" if w[c].notna().sum() == 0 else ""))
    else:
        print(f"    {c:10s} 列不存在")

# ---------------------------------------------------------- 候选清仓腿准备
CAND = [("basis_adj_pct", "basis_adj_ann"), ("basis_ann_pct", "basis_ann"),
        ("basis_q1_pct", "basis_q1_adj_ann"),
        ("turn_pct", "etf_activity"), ("turntr_pct", "etf_turnover_ratio"),
        ("vol_pct", "index_volume"),
        ("mshort_pct", "margin_short"), ("msratio_pct", "margin_short_vol"),
        ("mlong_pct", "margin_long")]
for nm, src in CAND:
    if src in w.columns and w[src].notna().sum() > 200:
        w[nm] = w[src].astype(float).rolling(WIN, min_periods=max(40, WIN // 3)).rank(pct=True)

# 探针面板（补两融；PCR 在本市场为空，无用）
PROBE = ROOT / "get-data" / "data" / "probe_csi500.csv"
if PROBE.exists():
    pp = pd.read_csv(PROBE)
    pp["date"] = pp["date"].astype(str)
    print(f"\n  探针面板：{len(pp)} 行 {pp['date'].iloc[0]} ~ {pp['date'].iloc[-1]}"
          f"（用于两融，覆盖率见下）")
else:
    pp = None

avail = [nm for nm, src in CAND if nm in w.columns and w[nm].notna().sum() > 100]
print(f"\n  可用候选因子（{len(avail)} 个）：{', '.join(avail)}")

fwd20 = w["index_close"].shift(-20) / w["index_open"].shift(-1) - 1
rows = []
for nm in avail:
    x = w[nm]
    mask = b & x.notna() & fwd20.notna()
    if mask.sum() < 10:
        continue
    lo, hi = mask & (x < 0.30), mask & (x > 0.70)
    rows.append({
        "候选腿": nm, "买入日可用n": int(mask.sum()),
        "低30%_n": int(lo.sum()), "低30%_fwd20": f"{fwd20[lo].mean():+.2%}" if lo.sum() else "—",
        "高70%_n": int(hi.sum()), "高70%_fwd20": f"{fwd20[hi].mean():+.2%}" if hi.sum() else "—",
        "差(低-高)": f"{(fwd20[lo].mean()-fwd20[hi].mean()):+.2%}" if lo.sum() and hi.sum() else "—",
    })
print("\n  === 候选清仓腿在「买入触发日」的分档信息量（前视 20 日，自次日开盘）===")
print(pd.DataFrame(rows).to_string(index=False))


# ------------------------------------------------------------------ 构造工具
def build(nm, src, op, thr, mode, win=WIN):
    s = load_spec(HERE / "config.json")
    if nm not in {f.name for f in s.factors}:
        s.factors.append(FactorSpec(name=nm, label=nm, kind="rolling_pct",
                                    source=src, params={"window": win}))
    s.rules.append(RuleSpec(key="clear", label="清仓", logic="and",
                            target_position=0.0, priority=7,
                            conditions=[ConditionSpec(factor=nm, op=op, threshold=thr)]))
    return set_param(s, "conflict.mode", mode)


# =========================================================== §2 全变体（flat）
hr("§2  追加「清仓腿」后的完整回测（conflict.mode=flat）")
out = []
for nm in avail:
    src = dict(CAND)[nm]
    for op, thrs in (("<", (0.2, 0.3, 0.4)), (">", (0.6, 0.7, 0.8, 0.9))):
        for t in thrs:
            mf = run(w, build(nm, src, op, t, "flat")).metrics
            out.append({
                "清仓腿": f"{nm} {op} {t}",
                "年化": f"{mf['年化收益']:.2%}", "回撤": f"{mf['最大回撤']:.2%}",
                "夏普": f"{mf['夏普比率']:.3f}",
                "Δ年化": f"{(mf['年化收益']-mb['年化收益'])*100:+.2f}pp",
                "Δ夏普": f"{(mf['夏普比率']-mb['夏普比率']):+.3f}",
                "_da": mf["年化收益"] - mb["年化收益"], "_ds": mf["夏普比率"] - mb["夏普比率"],
            })
dfo = pd.DataFrame(out)
print(dfo.drop(columns=["_da", "_ds"]).to_string(index=False))
neg = int((dfo["_da"] < 0).sum())
print(f"\n→ {len(dfo)} 个变体中，年化为负贡献 {neg} 个（{neg/len(dfo):.0%}）")
print(f"  年化最高者：{dfo.loc[dfo['_da'].idxmax(), '清仓腿']} → Δ年化 {dfo['_da'].max()*100:+.2f}pp")
bsh = dfo.loc[dfo["_ds"].idxmax()]
print(f"  夏普最高者：{bsh['清仓腿']} → Δ夏普 {bsh['_ds']:+.3f}、Δ年化 {bsh['_da']*100:+.2f}pp")

# =========================================================== §3 效应拆解
hr("§3  拆解：清仓腿的两条效应（独立卖出 vs 纯冲突清仓）")
SHOW = list(dict.fromkeys(
    list(dfo.nlargest(4, "_ds")["清仓腿"]) + list(dfo.nlargest(4, "_da")["清仓腿"])))[:9]
rows = []
for label in SHOW:
    nm, op, thr = label.split(" ")
    src = dict(CAND)[nm]
    a = run(w, build(nm, src, op, float(thr), "buy")).metrics    # 只剩独立卖出
    f = run(w, build(nm, src, op, float(thr), "flat")).metrics   # + 冲突清仓
    rows.append({
        "清仓腿": label, "纯卖出年化": f"{a['年化收益']:.2%}", "纯卖出夏普": f"{a['夏普比率']:.3f}",
        "纯卖出Δ年化": f"{(a['年化收益']-mb['年化收益'])*100:+.2f}pp",
        "含冲突年化": f"{f['年化收益']:.2%}", "含冲突夏普": f"{f['夏普比率']:.3f}",
        "★冲突净Δ年化": f"{(f['年化收益']-a['年化收益'])*100:+.2f}pp",
        "★冲突净Δ夏普": f"{(f['夏普比率']-a['夏普比率']):+.3f}",
        "_da": f["年化收益"] - a["年化收益"], "_ds": f["夏普比率"] - a["夏普比率"],
    })
dfd = pd.DataFrame(rows)
print(dfd.drop(columns=["_da", "_ds"]).to_string(index=False))
print(f"\n→ 纯冲突效应净 Δ年化：{int((dfd['_da'] < 0).sum())}/{len(dfd)} 为负"
      f"（{dfd['_da'].min()*100:+.2f} ~ {dfd['_da'].max()*100:+.2f}pp）；"
      f"净 Δ夏普 {dfd['_ds'].min():+.3f} ~ {dfd['_ds'].max():+.3f}")

# =========================================================== §4 假象甄别
hr("§4  对「看似有效」的候选做假象甄别")
best_sharpe = str(bsh["清仓腿"])
nm, op, thr = best_sharpe.split(" ")
thr = float(thr)
xx = w[nm]
clear = xx > thr if op == ">" else xx < thr

print(f"  重点甄别对象（夏普最优）：{best_sharpe}")
print(f"\n① 触发日的月份分布")
w2 = w.copy()
w2["month"] = pd.to_datetime(w2["date"]).dt.month
t1 = pd.DataFrame({"触发次数": w2[clear].groupby("month").size(),
                   "全样本天数": w2.groupby("month").size()})
t1["触发占比"] = (t1["触发次数"] / t1["全样本天数"]).map(lambda v: f"{v:.1%}")
print(t1[["触发次数", "全样本天数", "触发占比"]].fillna(0).to_string())

print(f"\n② 被该腿否掉的买入日，前视收益是否真的更差？")
both = b & clear
fwd = {n: w["index_close"].shift(-n) / w["index_open"].shift(-1) - 1 for n in (10, 20, 40, 60)}
for n, ser in fwd.items():
    aa, bb = ser[b & ~clear & ser.notna()], ser[both & ser.notna()]
    if len(aa) and len(bb):
        verdict = "　← 被否的反而更好，**否错了**" if bb.mean() > aa.mean() else "　← 否对了"
        print(f"  {n:>3d} 日：未被否 n={len(aa):>3d} {aa.mean():+7.2%}　"
              f"被否 n={len(bb):>3d} {bb.mean():+7.2%}　差 {aa.mean()-bb.mean():+7.2%}{verdict}")
    else:
        print(f"  {n:>3d} 日：样本不足（{len(aa)} / {len(bb)}）")

print("\n③ 若候选基于「未分红调整」的 basis_ann，换干净口径对比")
rows = []
for src in ("basis_ann", "basis_adj_ann", "basis_q1_adj_ann"):
    if src not in w.columns:
        continue
    for t in (0.2, 0.3, 0.4):
        a = run(w, build("z", src, "<", t, "buy")).metrics
        rows.append({"口径": f"{src} < {t}", "年化": f"{a['年化收益']:.2%}",
                     "夏普": f"{a['夏普比率']:.3f}", "回撤": f"{a['最大回撤']:.2%}",
                     "Δ年化 vs 基线": f"{(a['年化收益']-mb['年化收益'])*100:+.2f}pp"})
if rows:
    print(pd.DataFrame(rows).to_string(index=False))
print("  （注：本市场 basis 是 IC 期货，中证500 无期权、分红调整口径同样适用）")

# =========================================================== §5 区间外验证
hr("§5  ★★ 区间外验证（判据 2）—— 本市场区间外样本最长（约 7 年）")
print("  数据前提：etf_activity / index_volume / basis 自面板首日 2015-04-16 起可得，")
print("  250 日分位预热后 → 信号自 **2016-04** 起可用。委托区间只从 2023-04 开始，")
print(f"  故区间外样本 = {SPAN_OOS[0]} ~ {SPAN_OOS[1]}（约 7 年）。")


def MM(sp, span):
    return run(w, set_param(set_param(sp, "backtest.start", span[0]),
                            "backtest.end", span[1])).metrics


VAR = {"基线（vol 买 + vol 卖）": lambda: load_spec(HERE / "config.json")}
for label in SHOW[:5]:
    n2, o2, t2 = label.split(" ")
    VAR[f"+{label}（独立卖出）"] = (lambda n2=n2, o2=o2, t2=t2:
                                build(n2, dict(CAND)[n2], o2, float(t2), "buy"))
    VAR[f"+{label}（含冲突）"] = (lambda n2=n2, o2=o2, t2=t2:
                              build(n2, dict(CAND)[n2], o2, float(t2), "flat"))

rows = []
for name, f in VAR.items():
    rec = {"变体": name}
    for tag, span in (("委托区间 23-04+", SPAN_MAIN), ("**区间外 16-04~23-04**", SPAN_OOS),
                      ("信号全区间 16-04+", SPAN_ALL)):
        mm = MM(f(), span)
        rec[f"{tag} 年化"] = f"{mm['年化收益']:>7.2%}"
        rec[f"{tag} 夏普"] = f"{mm['夏普比率']:>5.2f}"
    rows.append(rec)
print("\n" + pd.DataFrame(rows).to_string(index=False))
print("\n  基准（买入持有）：", end="")
for tag, span in (("委托区间", SPAN_MAIN), ("区间外", SPAN_OOS), ("信号全区间", SPAN_ALL)):
    sub = w[(w["date"] >= span[0]) & (w["date"] <= span[1])]
    ann = (1 + (1 + sub["index_ret"]).prod() - 1) ** (243.0 / len(sub)) - 1
    print(f"{tag} {ann:.2%}（{len(sub)}天）　", end="")
print()

# =========================================================== §6 曲面内外对照
hr("§6  参数曲面内外对照（分位窗口 × 阈值，年化 %）—— 主候选")
g_w = [120, 180, 250, 300, 400]
g_t = [0.10, 0.15, 0.20, 0.25, 0.30, 0.40]
main_nm = nm


def surf(span, op="<"):
    return {(t, wd): MM(build(main_nm, dict(CAND)[main_nm], op, t, "buy", win=wd), span)["年化收益"] * 100
            for wd in g_w for t in g_t}


sf_m, sf_o = surf(SPAN_MAIN), surf(SPAN_OOS)
print(f"\n  （主候选 {main_nm}，{'<' if op == '<' else '>'} 阈值）")
print("\n  委托区间 2023-04+：")
print(pd.Series(sf_m).unstack().reindex(index=g_t, columns=g_w).round(2).to_string())
print("\n  区间外 2016-04~2023-04：")
print(pd.Series(sf_o).unstack().reindex(index=g_t, columns=g_w).round(2).to_string())
v1, v2 = np.array(list(sf_m.values())), np.array(list(sf_o.values()))
print(f"\n  委托区间曲面：均值 {v1.mean():.2f}%　std {v1.std():.2f}%　min {v1.min():.2f}%　max {v1.max():.2f}%")
print(f"  区间外曲面：  均值 {v2.mean():.2f}%　std {v2.std():.2f}%　正收益占比 {(v2 > 0).mean():.0%}")
print(f"  **corr(委托曲面, 区间外曲面) = {np.corrcoef(v1, v2)[0,1]:+.3f}**"
      f"　（对比基准：csi500 自身历史 60窗 0.188 → 250窗 0.735）")

# =========================================================== §7 DSR
hr("§7  Deflated Sharpe（诚实试错次数）")
NT = len(dfo) + len(dfd) * 2 + 8
print(f"  诚实试错 N ≈ {NT}（§2 {len(dfo)} + §3 {len(dfd)*2} + §5/§6 若干）")
for tag, span in (("委托区间 23-04+", SPAN_MAIN), ("信号全区间 16-04+", SPAN_ALL)):
    print(f"\n  【{tag}】")
    for name in ("基线（vol 买 + vol 卖）", f"+{best_sharpe}（独立卖出）"):
        r = run(w, set_param(set_param(VAR[name](), "backtest.start", span[0]),
                             "backtest.end", span[1]))
        m = r.metrics
        print(f"    {name}：夏普 {m['夏普比率']:.3f}　年化 {m['年化收益']:.2%}　{len(r.bt)} 天")
        for N in (1, 10, 30, NT):
            o = deflated_sharpe(r, n_trials=N)
            vv = float(o.get("DSR") if isinstance(o, dict) else o)
            print(f"        N={N:<4d} DSR={vv:.4f}" + ("  ✅" if vv > 0.95 else "  ❌"))
        print(f"        临界试错：{dsr_breakeven(r)}")

# =========================================================== §8 2025 无超额核查
hr("§8  附带核查：2025 年「无超额」是怎么来的（memory 记录 −3.43pp）")
years = ["2023", "2024", "2025", "2026"]
for name in ("基线（vol 买 + vol 卖）",):
    print(f"\n  {name}")
    for y in years:
        sub = w[w["date"].str.startswith(y)]
        mm = MM(VAR[name](), (sub["date"].iloc[0], sub["date"].iloc[-1]))
        bn = run(w, set_param(set_param(load_spec(HERE / "config.json"),
                                        "backtest.start", sub["date"].iloc[0]),
                              "backtest.end", sub["date"].iloc[-1])).metrics_bench
        print(f"    {y}: 策略 {mm['年化收益']:>7.2%}  基准 {bn['年化收益']:>7.2%}  "
              f"超额 {(mm['年化收益']-bn['年化收益'])*100:>+6.2f}pp  "
              f"持仓 {mm['持仓天数占比']:>5.1%}  换手 {mm['换手次数']:>3d}")
print("\n  ★ 2025 的问题不是「信号失效」，而是**持仓期跑输基准** —— 见下拆解。")
sub25 = w[w["date"].str.startswith("2025")]
r25 = run(w, set_param(set_param(load_spec(HERE / "config.json"),
                                 "backtest.start", sub25["date"].iloc[0]),
                       "backtest.end", sub25["date"].iloc[-1]))
bt25 = r25.bt.copy()
hold = bt25[bt25["position"] > 0]
flat = bt25[bt25["position"] <= 0]
print(f"    2025 持仓日 {len(hold)} 天（{len(hold)/len(bt25):.1%}），持仓日日均 "
      f"{hold['strategy_ret'].mean():+.3%}；空仓日 {len(flat)} 天，标的日均 "
      f"{flat['benchmark_ret'].mean():+.3%}")
print(f"    持仓期标的累计 {(1+hold['benchmark_ret']).prod()-1:+.2%}　"
      f"空仓期标的累计 {(1+flat['benchmark_ret']).prod()-1:+.2%}")

print(f"\n【总试错次数：§2 {len(dfo)} + §3 {len(dfd)*2} + §5 {len(VAR)*3} + §6 60 + §7 8 ≈ "
      f"{len(dfo)+len(dfd)*2+len(VAR)*3+68}】")

# =========================================================== §9 2025 精确拆解
hr("§9  2025 年精确拆解（引擎口径 ret = p_prev×隔夜 + p×日内）")
r25 = run(w, set_param(set_param(spec0, "backtest.start", "2025-01-01"),
                       "backtest.end", "2025-12-31"))
bt = r25.bt.copy()
bt["chg"] = bt["position"].diff().fillna(0).ne(0)
bt["组"] = np.where(bt["chg"], "换仓日",
                    np.where(bt["position"] > 0, "稳定持仓日", "稳定空仓日"))
g = bt.groupby("组").agg(天数=("date", "size"),
                        策略累计=("strategy_ret", lambda s: (1 + s).prod() - 1),
                        标的累计=("benchmark_ret", lambda s: (1 + s).prod() - 1))
print(g.to_string())
print(f"\n  合计：策略 {(1+bt['strategy_ret']).prod()-1:+.3%}　标的 {(1+bt['benchmark_ret']).prod()-1:+.3%}")
print("\n  换仓日明细（卖出日的隔夜跳空由旧仓位承担、当日日内反弹被空仓错过）：")
ch = bt[bt["组"] == "换仓日"][["date", "position", "strategy_ret", "benchmark_ret"]].copy()
ch["差额"] = ch["strategy_ret"] - ch["benchmark_ret"]
print(ch.to_string(index=False, float_format=lambda v: f"{v:+.4f}"))
print(f"\n  ★ 换仓日合计：策略 {(1+ch['strategy_ret']).prod()-1:+.3%}"
      f" vs 标的 {(1+ch['benchmark_ret']).prod()-1:+.3%}"
      f" → 差 {((1+ch['strategy_ret']).prod()/(1+ch['benchmark_ret']).prod()-1):+.3%}")
print("  ★ 结论：2025 的「无超额」**不是信号失效**，而是 lag=1 在换仓日的固有成本；")
print("    策略在 145 个稳定空仓日恰好避开了 **−2.20%** 的下跌。")

# =========================================================== §10 事件对照
hr("§10  事件对照：加一条同向卖出腿会改变整条路径")
ev0 = run(w, spec0).events
ev1 = run(w, VAR[f"+{best_sharpe}（独立卖出）"]()).events
for name, e in (("基线", ev0), (f"+{best_sharpe}（独立卖出）", ev1)):
    print(f"  {name:30s} 事件 {len(e):>3d} 次　构成 {e['action'].value_counts().to_dict()}")
d0, d1 = set(ev0[ev0["action"] == "BUY"]["date"]), set(ev1[ev1["action"] == "BUY"]["date"])
s0, s1 = set(ev0[ev0["action"] == "SELL"]["date"]), set(ev1[ev1["action"] == "SELL"]["date"])
print(f"  BUY 日：基线 {len(d0)}　加腿 {len(d1)}　新增 {len(d1-d0)}　丢失 {len(d0-d1)}")
print(f"  SELL 日：基线 {len(s0)}　加腿 {len(s1)}　新增 {len(s1-s0)}　丢失 {len(s0-s1)}")
print("  ★ 本策略持仓仅 28%、换手 65 次（全区间 240 次），是「高频进出」型；")
print("    加腿后提前离场 → 多出 11 次新 BUY，原 13 个 SELL 日被新腿的 CLEAR 接管。")

# =========================================================== §11 成本敏感性
hr("§11  成本敏感性（15bp 单边）—— 加腿多出的换手是否吃掉增益")
for name in ("基线（vol 买 + vol 卖）", f"+{best_sharpe}（独立卖出）", f"+{best_sharpe}（含冲突）"):
    for cb in (0, 15):
        m = MM(set_param(VAR[name](), "execution.cost_bps", cb), SPAN_MAIN)
        print(f"  {name:30s} cost={cb:>2d}bp　年化 {m['年化收益']:>7.2%}　夏普 {m['夏普比率']:.3f}　"
              f"回撤 {m['最大回撤']:>7.2%}　换手 {m['换手次数']:>3d}")

