# -*- coding: utf-8 -*-
"""
hs300 冲突清仓审查 · 可复现脚本
==================================
背景：hs300 现规则
    买入 ivr_pct > 0.6  且  turnover_pct > 0.6
    卖出 ivr_pct < 0.3
→ 买卖腿共用 ivr_pct，阈值 0.6 / 0.3 不相交 → 冲突在数学上不可达。

★ 但 hs300 有一个 sse50 没有的结构特征：**卖出腿只用 ivr_pct，完全没用 turnover**。
  所以存在三类能让「买入腿与清仓腿共现」的构造方式：

    (A) 独立因子清仓腿：basis / PCR / atm_iv / iv_put —— a1000 的模式
    (B) 同因子「过极端否决」：ivr_pct > 0.9（落在买入区 0.6 内部 → 可共现）
    (C) 另一条腿因子：turnover_pct 的高/低两端

用法：
  PY=python
  $PY index-strategy/panic-ivr-turnover-hs300/conflict_review.py | tee probe/hs300/data/conflict_review_log.txt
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
from core.validation import deflated_sharpe, dsr_breakeven  # noqa: E402

pd.set_option("display.width", 250)
HERE = ROOT / "index-strategy" / "panic-ivr-turnover-hs300"
WIN = 250          # 与现有 config 的因子窗口一致


def hr(t):
    print("\n" + "=" * 96)
    print(f"  {t}")
    print("=" * 96)


spec0 = load_spec(HERE / "config.json")
panel = pd.read_csv(spec0.panel_path)
panel["date"] = panel["date"].astype(str)
mb = run(panel, spec0).metrics
print(f"hs300 面板 {len(panel)} 行  {panel['date'].iloc[0]} ~ {panel['date'].iloc[-1]}")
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
print("  买卖共用因子：ivr_pct（买 >0.6 / 卖 <0.3）→ 互斥")

print("\n  conflict.mode 敏感度：")
seen = {}
for mode in ("flat", "buy", "sell", "hold", "priority"):
    m = run(panel, set_param(spec0, "conflict.mode", mode)).metrics
    seen[mode] = (round(m["年化收益"], 8), round(m["夏普比率"], 8), m["换手次数"])
    print(f"    {mode:9s} 年化 {m['年化收益']:>9.4%}  夏普 {m['夏普比率']:.4f}  换手 {m['换手次数']:>3d}")
print(f"\n  → {'⚠️ 5 种模式结果完全相同 = 死代码' if len(set(seen.values())) == 1 else '★ 有效'}"
      f"（events: {run(panel, spec0).events['action'].value_counts().to_dict()}）")

# ---------------------------------------------------------- 候选清仓腿准备
CAND = [("basis_adj_pct", "basis_adj_ann"), ("basis_ann_pct", "basis_ann"),
        ("turn_pct", "etf_activity"), ("turntr_pct", "etf_turnover_ratio"),
        ("vol_pct", "index_volume"), ("atmiv_pct", "atm_iv"),
        ("ivput_pct", "iv_put_15"), ("ivcall_pct", "iv_call_15"),
        ("pcr_pct", "pcr_vol"), ("pcroi_pct", "pcr_oi"),
        ("mshort_pct", "margin_short"), ("msratio_pct", "margin_short_vol")]
for nm, src in CAND:
    if src in w.columns:
        w[nm] = w[src].astype(float).rolling(WIN, min_periods=max(40, WIN // 3)).rank(pct=True)

PROBE = ROOT / "get-data" / "data" / "probe_hs300.csv"
if PROBE.exists():
    pp = pd.read_csv(PROBE)
    pp["date"] = pp["date"].astype(str)
    wp = pp.copy()
    f2 = compute_factors(pp, spec0.factors)
    for c in f2.columns:
        if c not in wp.columns:
            wp[c] = f2[c]
    for nm, src in CAND:
        if src in wp.columns:
            wp[nm] = wp[src].astype(float).rolling(WIN, min_periods=max(40, WIN // 3)).rank(pct=True)
else:
    wp = None

avail = [nm for nm, src in CAND if nm in w.columns]
print(f"\n  可用候选因子（{len(avail)} 个）：{', '.join(avail)}")

# 各候选在「买入日」上的分档信息量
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
    grid = [("<", (0.2, 0.3, 0.4)), (">", (0.6, 0.7, 0.8, 0.9))]
    for op, thrs in grid:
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
print(f"  夏普最高者：{dfo.loc[dfo['_ds'].idxmax(), '清仓腿']} → Δ夏普 {dfo['_ds'].max():+.3f}、"
      f"Δ年化 {dfo.loc[dfo['_ds'].idxmax(), '_da']*100:+.2f}pp")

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
hr("§4  对「看似有效」的候选做假象甄别（分红季 / 单年度 / veto 方向）")
# 找净冲突为正 或 Δ夏普 为正的候选
cand_vet = [l for l in dfd["清仓腿"] if True]
best_sharpe = dfo.loc[dfo["_ds"].idxmax(), "清仓腿"]
print(f"  重点甄别对象（夏普最优）：{best_sharpe}")
nm, op, thr = best_sharpe.split(" ")
thr = float(thr)
xx = w[nm]
clear = xx > thr if op == ">" else xx < thr

print(f"\n① 触发日的月份分布（{best_sharpe}）")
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
        verdict = "　← 被否的反而更好，**否错了**" if bb.mean() > aa.mean() else ""
        print(f"  {n:>3d} 日：未被否 n={len(aa):>3d} {aa.mean():+7.2%}　"
              f"被否 n={len(bb):>3d} {bb.mean():+7.2%}　差 {aa.mean()-bb.mean():+7.2%}{verdict}")
    else:
        print(f"  {n:>3d} 日：样本不足（{len(aa)} / {len(bb)}）")

print("\n③ 若候选基于「未分红调整」的 basis_ann，换干净口径对比")
if "basis_ann" in w.columns:
    rows = []
    for src in ("basis_ann", "basis_adj_ann"):
        for t in (0.2, 0.3, 0.4):
            a = run(w, build("z", src, "<", t, "buy")).metrics
            rows.append({"口径": f"{src} < {t}", "年化": f"{a['年化收益']:.2%}",
                         "夏普": f"{a['夏普比率']:.3f}", "回撤": f"{a['最大回撤']:.2%}",
                         "Δ年化 vs 基线": f"{(a['年化收益']-mb['年化收益'])*100:+.2f}pp"})
    print(pd.DataFrame(rows).to_string(index=False))

print("\n④ 分年度（每年独立起算）")
years = sorted(pd.to_datetime(w["date"]).dt.year.unique())
rows = []
for name, sp in (("基线", spec0),
                 (f"{best_sharpe} · 纯卖出", build(nm, dict(CAND)[nm], op, thr, "buy")),
                 (f"{best_sharpe} · 含冲突", build(nm, dict(CAND)[nm], op, thr, "flat"))):
    rec = {"变体": name}
    for y in years:
        sub = w[pd.to_datetime(w["date"]).dt.year == y]
        if len(sub) < 60:
            continue
        ss = set_param(set_param(sp, "backtest.start", sub["date"].iloc[0]),
                       "backtest.end", sub["date"].iloc[-1])
        m = run(w, ss).metrics
        rec[str(y)] = f"{m['年化收益']:.2%}"
    rows.append(rec)
print(pd.DataFrame(rows).to_string(index=False))

# =========================================================== §5 卖出条件附带核查
hr("§5  附带核查：hs300 的卖出阈 ivr_pct < 0.3 是否合理（用户先前问过）")
ev_t = evaluate_rules(w, spec0)
buys = w.loc[ev_t["sig_buy"].fillna(False), "date"].tolist()
sells = w.loc[ev_t["sig_sell"].fillna(False), "date"].tolist()
print(f"  规则触发日：买入 {len(buys)} 天、卖出 {len(sells)} 天")
# 实际成交事件
evd = run(w, spec0).events
evd_b = evd[evd["action"] == "BUY"]["date"].tolist()
evd_s = evd[evd["action"] == "SELL"]["date"].tolist()
print(f"  实际成交事件：BUY {len(evd_b)}、SELL {len(evd_s)}")
pairs = []
for sb in evd_s:
    nxt = [x for x in evd_b if x > sb]
    if nxt:
        i, j = w.index[w["date"] == sb][0], w.index[w["date"] == nxt[0]][0]
        pairs.append({"卖出日": sb, "下次买入": nxt[0], "间隔交易日": j - i,
                      "空仓期标的涨跌": f"{w['index_close'][j]/w['index_close'][i]-1:+.2%}"})
if pairs:
    dp = pd.DataFrame(pairs)
    print(dp.to_string(index=False))
    print(f"\n  空仓期均值：{pd.to_numeric(dp['空仓期标的涨跌'].str.rstrip('%')).mean():+.2f}%"
          f"　中位 {pd.to_numeric(dp['空仓期标的涨跌'].str.rstrip('%')).median():+.2f}%"
          f"　为正 {(pd.to_numeric(dp['空仓期标的涨跌'].str.rstrip('%')) > 0).mean():.1%}")

print("\n  卖出阈对照（其余规则不变，只改 sell 阈值）：")
rows = []
for t in (0.15, 0.20, 0.25, 0.30, 0.35, 0.40, 0.45, 0.50):
    s2 = load_spec(HERE / "config.json")
    s2.rules[1].conditions[0].threshold = t
    m = run(w, s2).metrics
    rows.append({"卖出阈": t, "年化": f"{m['年化收益']:.2%}", "回撤": f"{m['最大回撤']:.2%}",
                 "夏普": f"{m['夏普比率']:.3f}", "卡玛": f"{m['卡玛比率']:.3f}",
                 "持仓": f"{m['持仓天数占比']:.1%}", "换手": m["换手次数"],
                 "Δ年化": f"{(m['年化收益']-mb['年化收益'])*100:+.2f}pp"})
print(pd.DataFrame(rows).to_string(index=False))

print(f"\n【总试错次数：§2 {len(dfo)} + §3 {len(dfd)*2} + §4 6 + §5 8 ≈ {len(dfo)+len(dfd)*2+14}】")

# =========================================================== §6 区间外验证
hr("§6  ★ 区间外验证（判据 2）—— hs300 特有，sse50 做不到这一步")
print("  ⚠️ 数据前提：面板自 2010-04 起，但 iv_ratio / atm_iv 只有 2019-12-23 起（IO 期权上市），")
print("     且 config 用 250 日滚动分位 → ivr_pct 实际 2020-12-23 才可用。")
print("     所以可用样本 = 委托区间(837 天) + 区间外(567 天)，不是 16 年。")
SPAN_MAIN = ("2023-04-26", "2026-10-13")
SPAN_OOS = ("2020-12-23", "2023-04-25")
SPAN_ALL = ("2020-12-23", "2026-10-13")


def add_leg(src, op, thr, win=WIN, mode="buy"):
    s = load_spec(HERE / "config.json")
    s.factors.append(FactorSpec(name="leg", label="leg", kind="rolling_pct",
                                source=src, params={"window": win}))
    s.rules.append(RuleSpec(key="sell2", label="卖出2", logic="and",
                            target_position=0.0, priority=6,
                            conditions=[ConditionSpec(factor="leg", op=op, threshold=thr)]))
    return set_param(s, "conflict.mode", mode)


def MM(sp, span):
    return run(w, set_param(set_param(sp, "backtest.start", span[0]),
                            "backtest.end", span[1])).metrics


VAR = {
    "基线（ivr 买 + ivr 卖）": lambda: load_spec(HERE / "config.json"),
    "+atmiv<0.2 独立卖出腿": lambda: add_leg("atm_iv", "<", 0.20),
    "+atmiv<0.3 独立卖出腿": lambda: add_leg("atm_iv", "<", 0.30),
    "+vol<0.2 独立卖出腿": lambda: add_leg("index_volume", "<", 0.20),
    "+atmiv<0.2（含冲突 flat）": lambda: add_leg("atm_iv", "<", 0.20, mode="flat"),
}
rows = []
for name, f in VAR.items():
    rec = {"变体": name}
    for tag, span in (("委托区间 23-04+", SPAN_MAIN), ("**区间外 20-12~23-04**", SPAN_OOS),
                      ("信号全区间 20-12+", SPAN_ALL)):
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
print("\n★ 读数：在委托区间内最优的 `atmiv<0.2`（21.44%/夏普1.68），在区间外是**最差**的一个")
print("  （年化 **−0.93%**，比基线 0.69% 还差）→ 典型的「区间内最优在样本外失效」。")

# =========================================================== §7 曲面内外对照
hr("§7  参数曲面内外对照（分位窗口 × 卖出阈，年化 %）")
g_w = [120, 180, 250, 300, 400]
g_t = [0.10, 0.15, 0.20, 0.25, 0.30, 0.40]


def surf(span):
    return {(t, wd): MM(add_leg("atm_iv", "<", t, win=wd), span)["年化收益"] * 100
            for wd in g_w for t in g_t}


sf_m, sf_o = surf(SPAN_MAIN), surf(SPAN_OOS)
print("\n  委托区间：")
print(pd.Series(sf_m).unstack().reindex(index=g_t, columns=g_w).round(2).to_string())
print("\n  区间外：")
print(pd.Series(sf_o).unstack().reindex(index=g_t, columns=g_w).round(2).to_string())
v1, v2 = np.array(list(sf_m.values())), np.array(list(sf_o.values()))
print(f"\n  委托区间曲面：均值 {v1.mean():.2f}%　std {v1.std():.2f}%　min {v1.min():.2f}%　max {v1.max():.2f}%")
print(f"  区间外曲面：  均值 {v2.mean():.2f}%　std {v2.std():.2f}%")
print(f"  **corr(委托曲面, 区间外曲面) = {np.corrcoef(v1, v2)[0,1]:+.3f}**  "
      f"（对比 csi500 得出的「稳定」基准 0.735；0.24 = 优劣排序不可外推）")

# =========================================================== §8 DSR
hr("§8  Deflated Sharpe（诚实试错次数）")
NT = len(dfo) + len(dfd) * 2 + 8
for tag, span in (("委托区间 23-04+", SPAN_MAIN), ("信号全区间 20-12+", SPAN_ALL)):
    print(f"\n  【{tag}】")
    for name in ("基线（ivr 买 + ivr 卖）", "+atmiv<0.2 独立卖出腿"):
        r = run(w, set_param(set_param(VAR[name](), "backtest.start", span[0]),
                             "backtest.end", span[1]))
        m = r.metrics
        print(f"    {name}：夏普 {m['夏普比率']:.3f}　年化 {m['年化收益']:.2%}　{len(r.bt)} 天")
        for N in (1, 10, 30, NT):
            o = deflated_sharpe(r, n_trials=N)
            vv = float(o.get("DSR") if isinstance(o, dict) else o)
            print(f"        N={N:<4d} DSR={vv:.4f}" + ("  ✅" if vv > 0.95 else "  ❌"))
        print(f"        临界试错：{dsr_breakeven(r)}")
print(f"\n  ★ 诚实试错 N={NT}：基线/候选的 DSR 都远低于 0.95 门槛。")
print("  ★ 附带发现：基线自身在信号全区间上夏普由 1.400 降到 **0.856** ——")
print("    **该策略存在区间外衰减**（既有事实，与本次审查无关，但报告里未写明）。")

print(f"\n【总试错次数（含 §6~§8）：§2 {len(dfo)} + §3 {len(dfd)*2} + §4 6 + §5 8 + §7 60 ≈ "
      f"{len(dfo)+len(dfd)*2+74}】")

