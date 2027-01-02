#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""资金追踪 · 模拟仓（各指数逐日解读/预判落盘与模拟收益复盘）生成器。

核心原则：
1. 7 个宽基指数完全分开记录、各自独立 100 万初始模拟资金。
2. 预判落盘防篡改：已存在于 records.json 的交易日，其信号字段（档位/参考仓位/分数/理由/落盘时间/来源）
   永远保留首次写入的值，绝不被后续重算覆盖；事后涨跌与模拟盈亏每天按最新行情计算填入展示层。
3. 来源三档透明标注：
   - realtime：首次写入当天该日期即为面板最新交易日（实时跟踪记录）；
   - catchup：事后补跑时补记的非最新交易日（非当天落盘）；
   - backfill：首次建立模拟仓时一次性回溯补录的历史记录。
4. 模拟成交口径（与首页回测 T+1 开盘口径一致）：T 日收盘产生信号与目标参考仓位，
   T+1 开盘价调仓至目标参考仓位（70/50/30/10/0%），单边手续费万 3（0.0003）。
5. 文件写入顺序：先写 records.json 与 summary.json，最后写 index.html。
6. 纯标准库，可独立运行（不依赖 home 已先跑）；幂等（重复执行不改写任何已落盘预判）。
"""
from __future__ import annotations

import json
import math
import random
import sys
from datetime import datetime
from pathlib import Path

SP_DIR = Path(__file__).resolve().parent
FT_ROOT = SP_DIR.parent
sys.path.insert(0, str(FT_ROOT / "home"))
sys.path.insert(0, str(FT_ROOT / "get-data"))

import deriv_model as DM  # noqa: E402
import page_kit as PK  # noqa: E402
sys.path.insert(0, str(SP_DIR))
import rhythm_sim as RSIM  # noqa: E402

RECORDS_PATH = SP_DIR / "records.json"
SUMMARY_PATH = SP_DIR / "summary.json"
HTML_PATH = SP_DIR / "index.html"

START_DATE = "2026-07-21"          # 样本外起点（回溯预填起点；后续每日实时追加）
INIT_CAPITAL = 1_000_000.0         # 每个指数独立 100 万
FEE_RATE = 0.0003                  # 单边万 3

SHORT_PROXY = {
    "sh": "510210/510760", "hs300": "510300/510310", "sz50": "510050",
    "zz500": "510500/512500", "zz1000": "512100/159845", "cyb": "159915/159952", "kc": "588000/588080",
}


def esc(x) -> str:
    return (str(x if x is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


def lkind(label_dir: str) -> str:
    if label_dir in ("偏多配置", "温和偏多"):
        return "k-up" if label_dir == "偏多配置" else "k-mup"
    if label_dir in ("偏空减仓", "看空离场"):
        return "k-dn" if label_dir == "看空离场" else "k-mdn"
    return "k-neu"


def brief_reason(res, sk, i) -> str:
    """当日精简核心依据（≤44 字，随信号一起落盘存档）。"""
    pil = res["model"][sk]["pillars"]
    pvals = []
    for k, arr in pil.items():
        if isinstance(arr, list) and i < len(arr) and arr[i] is not None:
            pvals.append((k, float(arr[i])))
    if not pvals:
        return "各支柱信号接近中性"
    short_map = {"基差定价": "基差", "持仓量价": "持仓", "席位多空": "席位", "期权PCR": "PCR", "隐波偏斜": "隐波", "被动ETF": "ETF"}
    pos_p = sorted([x for x in pvals if x[1] > 0.15], key=lambda x: -x[1])[:2]
    neg_p = sorted([x for x in pvals if x[1] < -0.15], key=lambda x: x[1])[:1]
    parts = []
    if pos_p:
        parts.append(" ".join(f"{short_map.get(k, k)}+{int(round(v*100))}" for k, v in pos_p))
    if neg_p:
        parts.append("拖累:" + " ".join(f"{short_map.get(k, k)}{int(round(v*100))}" for k, v in neg_p))
    if not parts:
        parts.append("各支柱信号接近中性")
    return "；".join(parts)[:44]


def extract_signals_for_date(res, date_str):
    pos_of = {d: i for i, d in enumerate(res["dates"])}
    if date_str not in pos_of:
        return None
    i = pos_of[date_str]
    out = {}
    beh = res["beh"]["behavior"][i]
    for sk in DM.INDEX_ORDER:
        m = res["model"][sk]
        out[sk] = {
            "close": round(res["spot"][sk][i], 4),
            "score": round(m["score"][i], 4),
            "score_ma3": round(m["score_ma3"][i], 4),
            "pos_ref": m["pos_dir"][i],
            "label_dir": m["label_dir"][i],
            "label_short": m["label_short"][i],
            "beh_tag": beh.get("tag", ""),
            "b_score": round(beh.get("b_score", 0), 1),
            "reason": brief_reason(res, sk, i),
        }
    return out


def load_or_update_records(res):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    latest_d = res["dates"][-1]
    avail = [d for d in res["dates"] if d >= START_DATE]
    if not avail:
        raise RuntimeError("面板中没有可用交易日（>= 2026-07-21）")

    if RECORDS_PATH.exists():
        rec = json.loads(RECORDS_PATH.read_text(encoding="utf-8"))
    else:
        rec = {
            "meta": {
                "created_at": now_str,
                "start_date": START_DATE,
                "init_capital_per_index": INIT_CAPITAL,
                "exec_mode": "open",
                "fee": FEE_RATE,
            },
            "journal": {},
        }
    rec.setdefault("journal", {})
    j = rec["journal"]
    had_any = len(j) > 0
    max_existing = max(j.keys()) if had_any else None
    added_rt, added_other = 0, 0

    for d in avail:
        if d in j:
            # 已落盘的历史预判永不修改！
            continue
        sigs = extract_signals_for_date(res, d)
        if sigs is None:
            continue
        if not had_any:
            # 首次建账：历史一律标 backfill，确保「实时」100% 来自启用后新发生的记录
            source = "backfill"
        elif d == latest_d and (max_existing is None or d > max_existing):
            source = "realtime"
            added_rt += 1
        else:
            source = "catchup"
            added_other += 1
        j[d] = {"recorded_at": now_str, "source": source, "signals": sigs}

    r_rj_rt, r_rj_ot = RSIM.update_rhythm_journal(rec, res, now_str, START_DATE)
    rec["meta"]["rhythm_added_last"] = {"realtime": r_rj_rt, "other": r_rj_ot}
    rec["meta"]["updated_at"] = now_str
    rec["meta"]["latest_trade_date"] = latest_d
    RECORDS_PATH.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    return rec, (added_rt, added_other)


def mdd_pct(vals):
    pk = vals[0]
    m = 0.0
    for v in vals:
        if v > pk:
            pk = v
        dd = v / pk - 1.0
        if dd < m:
            m = dd
    return m * 100.0


def simulate_index(res, sk, jd_valid, journal):
    """按已落盘的每日 pos_ref 做 T+1 开盘调仓逐日记账，并补算事后 1/5/10 日表现。"""
    dates_all = res["dates"]
    pos_of = {d: i for i, d in enumerate(dates_all)}
    close = res["spot"][sk]
    opn = res["spot_open"][sk]
    u0 = pos_of[jd_valid[0]]

    units = INIT_CAPITAL / opn[u0]
    cash = 0.0
    bh_units = INIT_CAPITAL / opn[u0]
    last_sig_pos = res["model"][sk]["pos_dir"][max(0, u0 - 1)]  # 首日开盘用前一交易日信号建仓
    last_sig_pos_exec = last_sig_pos

    daily_rows = {}      # date -> display dict
    curve_eq, curve_bh, curve_pos = [], [], []
    hit1_win, hit1_n, hit5_win, hit5_n, hit10_win, hit10_n = 0, 0, 0, 0, 0, 0

    for d in jd_valid:
        u = pos_of[d]
        sig = journal[d]["signals"][sk]
        tgt_exec = last_sig_pos  # 今日开盘执行昨日收盘信号的参考仓位
        o_t, c_t = opn[u], close[u]

        eq_open = cash + units * o_t
        target_val = tgt_exec * eq_open
        delta_val = target_val - units * o_t
        fee_amt = abs(delta_val) * FEE_RATE
        units = target_val / o_t
        cash = cash - delta_val - fee_amt

        eq_close = cash + units * c_t
        bh_close = bh_units * c_t
        pos_end = (units * c_t / eq_close) if eq_close else 0.0

        if abs(delta_val) < eq_open * 0.004:
            act = "持有不动"
        elif delta_val > 0:
            act = f"买至{tgt_exec*100:.0f}%"
        else:
            act = f"卖至{tgt_exec*100:.0f}%"

        r1 = (close[u + 1] / c_t - 1) * 100 if u + 1 < len(close) else None
        r5 = (close[u + 5] / c_t - 1) * 100 if u + 5 < len(close) else None
        r10 = (close[u + 10] / c_t - 1) * 100 if u + 10 < len(close) else None

        # 方向命中：只在明确方向押注上判定（参考仓 >=50% 看涨、<=10% 看跌；中性 30% 不算押注）
        pos_ref = float(sig["pos_ref"])
        is_bull = pos_ref >= 0.5 - 1e-9
        is_bear = pos_ref <= 0.1 + 1e-9
        def _hit(r):
            if r is None or not (is_bull or is_bear):
                return None
            return 1 if ((is_bull and r > 0) or (is_bear and r < 0)) else 0
        hit1 = _hit(r1)
        hit5 = _hit(r5)
        hit10 = _hit(r10)
        if hit1 is not None:
            hit1_n += 1
            hit1_win += hit1
        if hit5 is not None:
            hit5_n += 1
            hit5_win += hit5
        if hit10 is not None:
            hit10_n += 1
            hit10_win += hit10

        ret_pct = (eq_close / INIT_CAPITAL - 1) * 100
        bh_pct = (bh_close / INIT_CAPITAL - 1) * 100
        ex_pp = (eq_close - bh_close) / INIT_CAPITAL * 100

        prev_ref = res["model"][sk]["pos_dir"][max(0, u - 1)] if u == 0 else journal[dates_all[u - 1]]["signals"][sk]["pos_ref"] if dates_all[u - 1] in journal else last_sig_pos_exec
        delta_ref = (pos_ref - prev_ref) * 100
        if abs(delta_ref) < 0.5:
            plan_next = f"维持 {pos_ref*100:.0f}%"
        elif delta_ref > 0:
            plan_next = f"调至 {pos_ref*100:.0f}%（+{delta_ref:.0f}%）"
        else:
            plan_next = f"调至 {pos_ref*100:.0f}%（{delta_ref:.0f}%）"
        last_sig_pos_exec = pos_ref

        daily_rows[d] = {
            "date": d,
            "source": journal[d]["source"],
            "recordedAt": journal[d]["recorded_at"],
            "close": round(c_t, 3),
            "labelDir": sig["label_dir"],
            "labelShort": sig["label_short"],
            "behTag": sig["beh_tag"],
            "scoreMa3": round(sig["score_ma3"] * 100, 1),
            "posRef": round(pos_ref * 100),
            "execTgt": round(tgt_exec * 100),
            "posEnd": round(pos_end * 100),
            "act": act,
            "planNext": plan_next,
            "reason": sig["reason"],
            "equityWan": round(eq_close / 10000.0, 2),
            "pnlWan": round((eq_close - INIT_CAPITAL) / 10000.0, 2),
            "retPct": round(ret_pct, 2),
            "bhPct": round(bh_pct, 2),
            "excessPp": round(ex_pp, 2),
            "r1": round(r1, 2) if r1 is not None else None,
            "r5": round(r5, 2) if r5 is not None else None,
            "r10": round(r10, 2) if r10 is not None else None,
            "hit1": hit1,
            "hit5": hit5,
            "hit10": hit10,  # 1 命中 / 0 未中 / None 未到期或中性不计
        }
        curve_eq.append(round(eq_close / INIT_CAPITAL * 100, 3))
        curve_bh.append(round(bh_close / INIT_CAPITAL * 100, 3))
        curve_pos.append(round(pos_end * 100, 1))
        last_sig_pos = pos_ref  # 明日开盘按今日信号调仓

    summary = {
        "equityWan": round(curve_eq[-1] / 100 * 100, 2),  # 万元 (净值 100 = 100 万)
        "pnlWan": round((curve_eq[-1] - 100) * 1.0, 2),
        "retPct": round(curve_eq[-1] - 100, 2),
        "bhRetPct": round(curve_bh[-1] - 100, 2),
        "excessPp": round(curve_eq[-1] - curve_bh[-1], 2),
        "mddPct": round(mdd_pct(curve_eq), 2),
        "bhMddPct": round(mdd_pct(curve_bh), 2),
        "avgPos": round(sum(curve_pos) / len(curve_pos), 1),
        "posNow": round(curve_pos[-1], 1),
        "posRefNow": round(journal[jd_valid[-1]]["signals"][sk]["pos_ref"] * 100),
        "hit1Pct": round(hit1_win / hit1_n * 100, 1) if hit1_n else None,
        "hit1N": hit1_n,
        "hit5Pct": round(hit5_win / hit5_n * 100, 1) if hit5_n else None,
        "hit5N": hit5_n,
        "hit10Pct": round(hit10_win / hit10_n * 100, 1) if hit10_n else None,
        "hit10N": hit10_n,
        "nDays": len(jd_valid),
        "nRealtime": sum(1 for d in jd_valid if journal[d]["source"] == "realtime"),
        "navNow": round(curve_eq[-1], 2),
        "bhNavNow": round(curve_bh[-1], 2),
    }
    summary["equityWan"] = round(INIT_CAPITAL * curve_eq[-1] / 100.0 / 10000.0, 2)
    return daily_rows, {
        "dates": jd_valid, "nav": curve_eq, "bhNav": curve_bh, "pos": curve_pos,
    }, summary


EXTRA_CSS = """
.sp-kpis { display: grid; grid-template-columns: repeat(6, 1fr); gap: 10px; margin-bottom: 6px; }
.sp-kpi { background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 10px; padding: 11px 13px; }
.sp-kpi .t { font-size: 12px; color: var(--text-secondary); margin-bottom: 5px; }
.sp-kpi .v { font-size: 20px; font-weight: 700; line-height: 1.2; }
.sp-kpi .s { font-size: 11px; color: var(--text-secondary); margin-top: 4px; line-height: 1.45; }

.sp-card { background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 12px; padding: 14px 16px; margin-bottom: 14px; }
.sp-legend { display: flex; flex-wrap: wrap; gap: 14px; align-items: center; font-size: 12px; color: var(--text-secondary); margin-bottom: 10px; }
.sp-tag { display: inline-block; font-size: 10px; padding: 1px 6px; border-radius: 4px; font-weight: 600; line-height: 1.5; vertical-align: middle; margin-left: 4px; }
.sp-tag.rt { background: rgba(217,43,43,.12); color: #d92b2b; border: 1px solid rgba(217,43,43,.3); }
.sp-tag.cs { background: rgba(184,117,20,.12); color: #b87514; border: 1px solid rgba(184,117,20,.3); }
.sp-tag.bf { background: rgba(91,107,127,.12); color: #5b6b7f; border: 1px solid rgba(91,107,127,.25); }

.sp-ctrl { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin: 4px 0 14px; padding: 10px 12px; background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 10px; }
.sp-btn-row { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.sp-btn { border: 1px solid var(--card-border); background: #f8fafc; color: var(--text); padding: 5px 12px; border-radius: 999px; font-size: 12px; cursor: pointer; font-family: inherit; transition: all .15s; }
.sp-btn:hover { border-color: var(--accent); }
.sp-btn.active { background: #1e293b; color: #fff; border-color: #1e293b; font-weight: 600; }
.sp-range .sp-btn.active { background: var(--accent); border-color: var(--accent); }

.sp-idx-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; background: #f8fafc; border: 1px solid var(--card-border); border-radius: 10px; padding: 10px 14px; margin-bottom: 12px; }
.sp-idx-head .nm { font-size: 15px; font-weight: 700; margin-right: 10px; }
.sp-idx-kpis { display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; color: var(--text-secondary); }
.sp-idx-kpis b { color: var(--text); font-size: 13px; }

.sp-pill { display: inline-block; padding: 2px 8px; border-radius: 6px; font-size: 11.5px; font-weight: 600; white-space: nowrap; }
.sp-pill.k-up { background: rgba(217,43,43,.13); color: #c81e1e; }
.sp-pill.k-mup { background: rgba(217,43,43,.07); color: #c81e1e; }
.sp-pill.k-neu { background: rgba(107,122,141,.12); color: #475569; }
.sp-pill.k-mdn { background: rgba(18,134,74,.08); color: #12864a; }
.sp-pill.k-dn { background: rgba(18,134,74,.15); color: #0e6e3d; }

.sp-scroll { max-height: 660px; overflow-y: auto; border: 1px solid var(--card-border); border-radius: 10px; }
.sp-scroll table { margin-bottom: 0; }
.sp-scroll thead th { position: sticky; top: 0; z-index: 2; background: #f1f5f9; }
.sp-sub { font-size: 11px; color: var(--text-secondary); margin-top: 2px; line-height: 1.4; }
.sp-chart-wrap { position: relative; height: 300px; }
.sp-chart-wrap.sm { height: 250px; }
details.sp-fold { border: 1px solid var(--card-border); border-radius: 10px; background: var(--card-bg); padding: 10px 14px; margin-bottom: 12px; }
details.sp-fold summary { cursor: pointer; font-weight: 600; font-size: 13px; color: var(--text); }
@media (max-width: 1100px) { .sp-kpis { grid-template-columns: repeat(3, 1fr); } }
"""



def _sim_cap_start100(close, opn, morning_tgt, fee=FEE_RATE, start_cap=1_000_000.0):
    """与 simulate_index 完全一致的逐日开盘调仓记账：首日开盘前持有 100% 份额（初始资金=100万）。
    morning_tgt[k] 是第 k 个模拟交易日开盘要调到的目标仓位。
    返回 (每日收盘净值列表, 每日收盘仓位比例列表)。
    """
    cash = 0.0
    units = start_cap / opn[0]
    eqs, poss = [], []
    for k in range(len(close)):
        o, c = opn[k], close[k]
        tgt = morning_tgt[k]
        eq_o = cash + units * o
        tv = tgt * eq_o
        dv = tv - units * o
        f = abs(dv) * fee
        units = tv / o
        cash = cash - dv - f
        eq_c = cash + units * c
        eqs.append(eq_c)
        poss.append(units * c / eq_c if eq_c else 0.0)
    return eqs, poss


def compute_timing_diagnostics(res, jd_valid, journal, per_idx):
    """超额来源精确拆解（恒定均仓对照）+ 随机乱调仓置换检验 + 五档信号收益分层 + 无条件基准胜率。"""
    dates_all = res["dates"]
    pos_of = {d: i for i, d in enumerate(dates_all)}
    n = len(jd_valid)
    lo_i, hi_i = pos_of[jd_valid[0]], pos_of[jd_valid[-1]]
    N_ALL = len(dates_all)

    diag_indices = []
    eq_mat, bh_mat, const_mat = [], [], []

    for sk in DM.INDEX_ORDER:
        close_full = res["spot"][sk]
        opn_full = res["spot_open"][sk]
        # 严格使用已落盘的 pos_ref 序列（首日开盘用前一交易日信号，与 simulate_index 完全一致）
        m_open_pos = [res["model"][sk]["pos_dir"][max(0, lo_i - 1)]] + [
            journal[jd_valid[k - 1]]["signals"][sk]["pos_ref"] for k in range(1, n)
        ]
        close_w = [close_full[pos_of[d]] for d in jd_valid]
        opn_w = [opn_full[pos_of[d]] for d in jd_valid]

        # 动态策略（与 simulate_index 首日处理对齐：首日初始份额为 start_cap/opn_w[0]，首日 morning_tgt[0]=前日信号）
        # 注意 simulate_index 首日 cash=0, units=C0/opn[lo]，当天开盘从 100% 调往 morning_tgt[0]
        def run_local(mtgt, fee=FEE_RATE):
            cash = 0.0
            units = 1_000_000.0 / opn_w[0]
            eqs, poss = [], []
            for k in range(n):
                o, c = opn_w[k], close_w[k]
                eq_o = cash + units * o
                tv = mtgt[k] * eq_o
                dv = tv - units * o
                f = abs(dv) * fee
                units = tv / o
                cash = cash - dv - f
                eq_c = cash + units * c
                eqs.append(eq_c)
                poss.append(units * c / eq_c if eq_c else 0.0)
            return eqs, poss

        eqs, poss = run_local(m_open_pos)
        bh_eqs = [1_000_000.0 * close_w[k] / opn_w[0] for k in range(n)]
        dyn_ex = (eqs[-1] - bh_eqs[-1]) / 10_000.0  # 万元级对应每100万=100个bp*10? 直接用百分比:
        dyn_ex_pp = (eqs[-1] / 10_000.0) - (bh_eqs[-1] / 10_000.0)
        avg_pos = sum(poss) / n

        const_mtgt = [avg_pos] * n
        ceqs, _ = run_local(const_mtgt)
        const_ex_pp = (ceqs[-1] - bh_eqs[-1]) / 10_000.0

        # 无手续费纯择时对照
        eqs_nf, poss_nf = run_local(m_open_pos, fee=0.0)
        avg_nf = sum(poss_nf) / n
        ceqs_nf, _ = run_local([avg_nf] * n, fee=0.0)
        tim_nf_pp = ((eqs_nf[-1] - ceqs_nf[-1]) / 10_000.0)

        # 随机置换检验 1000 次（保持仓位多重集与费率完全不变，打乱时间先后）
        rng = random.Random(20260721)
        perm_ex = []
        pool_base = list(m_open_pos)
        for _ in range(1000):
            pool = list(pool_base)
            rng.shuffle(pool)
            peqs, _ = run_local(pool)
            perm_ex.append((peqs[-1] - bh_eqs[-1]) / 10_000.0)
        pm = sum(perm_ex) / len(perm_ex)
        pct_rank = sum(1 for x in perm_ex if x < dyn_ex_pp) / len(perm_ex) * 100.0
        pval = (sum(1 for x in perm_ex if x >= dyn_ex_pp) + 1) / (len(perm_ex) + 1)
        low_pos_share = (const_ex_pp / dyn_ex_pp * 100.0) if dyn_ex_pp > 0.01 else None

        # 五档未来 5 日表现（用落盘的 pos_ref 分组）与无条件上涨概率基准
        buckets = {0.7: [], 0.5: [], 0.3: [], 0.1: [], 0.0: []}
        all_r5 = []
        for k, d in enumerate(jd_valid):
            u = pos_of[d]
            if u + 5 >= N_ALL:
                continue
            r5 = (close_full[u + 5] / close_full[u] - 1) * 100.0
            all_r5.append(r5)
            pr = float(journal[d]["signals"][sk]["pos_ref"])
            for b in buckets:
                if abs(pr - b) < 1e-6:
                    buckets[b].append(r5)
        base_up5 = (sum(1 for x in all_r5 if x > 0) / len(all_r5) * 100.0) if all_r5 else None
        bkt_stats = {}
        for b, arr in buckets.items():
            if arr:
                bkt_stats[str(b)] = {
                    "n": len(arr), "mean": round(sum(arr) / len(arr), 2),
                    "win": round(sum(1 for x in arr if x > 0) / len(arr) * 100.0, 1),
                }
            else:
                bkt_stats[str(b)] = {"n": 0, "mean": None, "win": None}

        # 与主表一致性自检（允许 <1 元浮点舍入误差）
        main_eq_last = per_idx[sk]["summary"]["equityWan"]
        assert abs(main_eq_last - round(eqs[-1] / 10000.0, 2)) <= 0.011, f"体检净值与模拟仓净值不一致 {sk}: {main_eq_last} vs {eqs[-1]/10000}"

        diag_indices.append({
            "sk": sk, "name": DM.INDEX_META[sk]["name"], "avgPos": round(avg_pos * 100, 1),
            "dynEx": round(dyn_ex_pp, 2), "constEx": round(const_ex_pp, 2),
            "timAlpha": round(dyn_ex_pp - const_ex_pp, 2), "timAlphaNf": round(tim_nf_pp, 2),
            "lowShare": round(low_pos_share, 0) if low_pos_share is not None else None,
            "permMean": round(pm, 2), "pctRank": round(pct_rank, 1), "pval": round(pval, 3),
            "baseUp5": round(base_up5, 1) if base_up5 is not None else None,
            "buckets": bkt_stats,
        })
        eq_mat.append(eqs)
        bh_mat.append(bh_eqs)
        # equal-weight 恒定均仓组合
        const_mat.append(ceqs)

    # 7 仓等权组合合计
    d_avg_last = sum(eq_mat[k][-1] for k in range(7)) / 7.0
    b_avg_last = sum(bh_mat[k][-1] for k in range(7)) / 7.0
    c_avg_last = sum(const_mat[k][-1] for k in range(7)) / 7.0
    agg_dyn_ex = (d_avg_last - b_avg_last) / 10_000.0
    agg_const_ex = (c_avg_last - b_avg_last) / 10_000.0
    agg_tim = agg_dyn_ex - agg_const_ex
    low_share_agg = (agg_const_ex / agg_dyn_ex * 100.0) if agg_dyn_ex > 0.01 else None
    agg = {
        "dynRet": round((d_avg_last - 1_000_000.0) / 10_000.0, 2),
        "constRet": round((c_avg_last - 1_000_000.0) / 10_000.0, 2),
        "bhRet": round((b_avg_last - 1_000_000.0) / 10_000.0, 2),
        "dynEx": round(agg_dyn_ex, 2), "constEx": round(agg_const_ex, 2), "timAlpha": round(agg_tim, 2),
        "lowShare": round(low_share_agg, 0) if low_share_agg is not None else None,
        "avgPos": round(sum(x["avgPos"] for x in diag_indices) / 7.0, 1),
        "avgBaseUp5": round(sum(x["baseUp5"] for x in diag_indices if x["baseUp5"] is not None) / 7.0, 1),
    }
    return {"indices": diag_indices, "agg": agg}


def build_diagnostics_html(diag):
    agg = diag["agg"]
    a = agg
    def sc(v):
        return "num-up" if v > 0.05 else ("num-down" if v < -0.05 else "")

    # 表 A 行
    rows_a = []
    for x in diag["indices"]:
        ls = f"{x['lowShare']:.0f}%" if x["lowShare"] is not None else ("≈全部" if abs(x["timAlpha"]) < 0.5 else "—")
        pcls = "num-up" if x["pval"] < 0.05 else ""
        pv = f"<span class='{pcls}' style='font-weight:600'>{x['pval']:.3f}</span>"
        rows_a.append([
            f"<td style='text-align:left'><strong>{esc(x['name'])}</strong></td>",
            f"{x['avgPos']:.0f}%",
            f"<span class='{sc(x['dynEx'])}'>{x['dynEx']:+.2f}</span>",
            f"{x['constEx']:+.2f}",
            f"<span class='{sc(x['timAlpha'])}' style='font-weight:700'>{x['timAlpha']:+.2f}</span>",
            f"<span class='{sc(x['timAlphaNf'])}'>{x['timAlphaNf']:+.2f}</span>",
            ls,
            f"{x['permMean']:+.2f}",
            f"{x['pctRank']:.0f}%",
            pv,
        ])
    ls_a = f"{a['lowShare']:.0f}%" if a["lowShare"] is not None else "—"
    rows_a.append([
        "<td style='text-align:left;background:#f8fafc'><strong>7 仓等权组合</strong></td>",
        "<td style='background:#f8fafc'><strong>" + f"{a['avgPos']:.0f}%" + "</strong></td>",
        "<td style='background:#f8fafc'><strong>" + f"{a['dynEx']:+.2f}" + "</strong></td>",
        "<td style='background:#f8fafc'><strong>" + f"{a['constEx']:+.2f}" + "</strong></td>",
        "<td style='background:#f8fafc'><strong>" + f"{a['timAlpha']:+.2f}" + "</strong></td>",
        "<td style='background:#f8fafc'>—</td>",
        "<td style='background:#f8fafc'><strong>" + ls_a + "</strong></td>",
        "<td style='background:#f8fafc'>—</td>",
        "<td style='background:#f8fafc'>—</td>",
        "<td style='background:#f8fafc'>—</td>",
    ])
    tbl_a = PK.table(
        ["指数", "平均仓位", "动态超额(pp)", "固定均仓超额(pp)<br>(少亏效应)", "择时净贡献(pp)<br>(扣费后)", "择时净贡献(pp)<br>(免手续费)", "低仓位效应<br>占超额比重", "随机乱调仓<br>平均超额(pp)", "真实胜过<br>随机比例", "置换检验 p 值"],
        rows_a, left_cols=(0,),
    )

    # 表 B：五档收益分层 + 无条件基准
    order_b = [("0.7", "70%仓档(偏多配置)"), ("0.5", "50%仓档(温和偏多)"), ("0.3", "30%仓档(中性)"), ("0.1", "10%仓档(偏空减仓)"), ("0.0", "0%仓档(看空离场)")]
    rows_b = []
    for x in diag["indices"]:
        cells = [f"<td style='text-align:left'><strong>{esc(x['name'])}</strong></td>",
                 f"<td><strong>{x['baseUp5']:.0f}%</strong><br><span class='sp-sub'>同期任意日涨率</span></td>"]
        for key, _ in order_b:
            b = x["buckets"][key]
            if not b["n"]:
                cells.append("<td><span class='sp-sub'>0 次</span></td>")
                continue
            bad_chase = (key == "0.7" and b["mean"] < 0 and x["baseUp5"] is not None and b["win"] < x["baseUp5"])
            style = " style='background:rgba(18,134,74,0.12);border:1px solid rgba(18,134,74,0.35)'" if bad_chase else ""
            mcls = "num-up" if b["mean"] > 0 else ("num-down" if b["mean"] < 0 else "")
            cells.append(f"<td{style}><span class='{mcls}' style='font-weight:600'>{b['mean']:+.2f}%</span><br><span class='sp-sub'>{b['win']:.0f}% 涨 ({b['n']}次)</span></td>")
        rows_b.append(cells)
    tbl_b = PK.table(
        ["指数"] + ["同期 5 日<br>上涨基准"] + [lbl + "<br>(5日均涨跌 / 涨率·样本)" for _, lbl in order_b],
        rows_b, left_cols=(0,),
    )

    # 自动生成的诚实体检结论（大白话版）
    pos_t = "、".join(x["name"] for x in diag["indices"] if x["timAlpha"] > 0.5)
    neg_t = "、".join(f"{x['name']}({x['timAlpha']:+.2f}个点)" for x in diag["indices"] if x["timAlpha"] <= 0.5)
    n_sig = sum(1 for x in diag["indices"] if x["pval"] < 0.05)
    chase_bad = "、".join(x["name"] for x in diag["indices"] if x["buckets"]["0.7"]["mean"] is not None and x["buckets"]["0.7"]["mean"] < 0 and x["buckets"]["0.7"]["win"] < (x["baseUp5"] or 50))
    ls_text = f"{a['lowShare']:.0f}%" if a["lowShare"] is not None else "绝大部分"
    concl = (
        "<strong>体检结论（全是大白话，好坏如实说）：</strong><br>"
        f"1. <b>大头确实是「仓位不满少亏」，不是精准预判。</b>模拟期 7 个指数平均收益 {a['dynRet']:+.2f}%、一直满仓拿着是 {a['bhRet']:+.2f}%（跑赢 {a['dynEx']:+.2f} 个点）。"
        f"但如果根本不择时、每天雷打不动只拿平均仓位 {a['avgPos']:.0f}%，也能跑赢 {a['constEx']:+.2f} 个点（占总跑赢幅度的 {ls_text}）；真正靠「加减仓踩对点」额外多赚的只有 <b>{a['timAlpha']:+.2f} 个点</b>。<br>"
        f"2. <b>不同指数差别很大</b>：{esc(pos_t) or '部分蓝筹'} 还有一点点正择时贡献；而 <b>{esc(neg_t) or '部分成长指数'}</b> 是负的——这些品种跑赢满仓纯粹因为平时拿得少。<br>"
        f"3. <b>还没赢过「闭眼瞎蒙调仓」</b>：让电脑把仓位顺序打乱、闭眼乱调仓 1000 次（手续费照扣），模型能明显胜过瞎蒙的指数只有 <b>{n_sig}/7</b> 个。说明择时能力还没被证明。<br>"
        f"4. <b>最大败笔在「70% 最高看多档追高」</b>：在 {esc(chase_bad) or '部分品种'} 上，模型给出 70% 重仓档后 5 天平均反而亏、还不如闭眼押涨准。它相对有点用的是「降到 10%~30% 防守减仓」提示。<br>"
        f"5. <b>那为什么 5 日命中不足 50%？</b>因为这半年多在跌，闭眼随便买、5 天后涨的自然概率平均只有 <b>{a['avgBaseUp5']:.0f}%</b>（不是一半一半）。模型综合方向命中只有三成多，跟闭眼差不多，所以<b>老仓位模型只适合当「仓位上限刹车」，不适合猜顶底</b>——猜顶底请用上面第一节的「短线节奏信号」。"
    )
    return (
        PK.section("四、中线老模型体检：超额是不是只靠「少拿仓位少亏」？（大白话版）")
        + '<div class="sp-card" style="font-size:12.5px;color:var(--text-secondary);line-height:1.75;margin-bottom:12px">'
        + '<b>这节在检查什么：</b>模型少亏钱了，到底是它「真会高抛低吸」，还是单纯因为「平时只拿四成仓、跌得少」？'
        + '我们拿一个「不预判、每天固定拿平均仓位」的假想账户跟它比：<b>固定账户也能跑赢的部分叫「少拿仓少亏」，只有比固定账户多出来的那部分才叫「真择时」</b>。下方折叠区可点开核对明细数字。</div>'
        + PK.note(concl)
        + '<details class="sp-fold" style="margin-top:12px"><summary>点开查看详细对照数据表（固定均仓对比、1000 次随机打乱对照、五档分层表现）</summary>'
        + '<div class="sp-card" style="margin-top:10px;margin-bottom:12px"><div style="font-size:13px;font-weight:700;margin-bottom:8px">① 超额来源精确拆解（表中 pp = 百分点差）</div>'
        + tbl_a
        + '<div style="font-size:11px;color:var(--text-secondary);margin-top:6px;line-height:1.6">说明：「择时净贡献」= 动态超额 − 固定均仓超额；「真实胜过随机比例」= 1000 次闭眼乱调仓中有多少比例赚得比真模型少。</div></div>'
        + '<div class="sp-card" style="margin-bottom:12px"><div style="font-size:13px;font-weight:700;margin-bottom:8px">② 五档参考仓位发出后的未来 5 日表现</div>'
        + tbl_b
        + '<div style="font-size:11px;color:var(--text-secondary);margin-top:6px;line-height:1.6">如果模型看涨真准，70% 仓档的 5 日表现应该明显好于 0% 仓档、也好于左侧「闭眼押涨基准」。绿底格表示 70% 最高看多档反而跑输基准（追高反指）。</div></div>'
        + '</details>'
    )


def build_page_html(res, rec, per_idx, meta_info):
    journal = rec["journal"]
    jd_valid = [d for d in sorted(journal.keys()) if d in set(res["dates"])]
    n_days = len(jd_valid)
    latest_d = jd_valid[-1]
    n_rt_total = sum(1 for d in jd_valid if journal[d]["source"] == "realtime")

    diag_html = build_diagnostics_html(compute_timing_diagnostics(res, jd_valid, journal, per_idx))

    # 7 仓等权平均曲线
    avg_nav, avg_bh = [], []
    for k in range(n_days):
        avg_nav.append(round(sum(per_idx[sk]["chart"]["nav"][k] for sk in DM.INDEX_ORDER) / len(DM.INDEX_ORDER), 3))
        avg_bh.append(round(sum(per_idx[sk]["chart"]["bhNav"][k] for sk in DM.INDEX_ORDER) / len(DM.INDEX_ORDER), 3))

    tot_equity = sum(per_idx[sk]["summary"]["equityWan"] for sk in DM.INDEX_ORDER)
    tot_pnl = tot_equity - 700.0
    avg_ret = sum(per_idx[sk]["summary"]["retPct"] for sk in DM.INDEX_ORDER) / 7
    avg_bh_ret = sum(per_idx[sk]["summary"]["bhRetPct"] for sk in DM.INDEX_ORDER) / 7
    tot_excess = avg_ret - avg_bh_ret

    kpis_html = f"""
<div class="sp-kpis">
  <div class="sp-kpi"><div class="t">7 仓合计总资产（初始 700 万）</div><div class="v">{tot_equity:.2f} 万</div><div class="s">每指数独立 100 万 × 7</div></div>
  <div class="sp-kpi"><div class="t">7 仓合计累计盈亏</div><div class="v {'num-up' if tot_pnl >= 0 else 'num-down'}">{tot_pnl:+.2f} 万</div><div class="s">平均收益 {avg_ret:+.2f}%</div></div>
  <div class="sp-kpi"><div class="t">相对满仓持有超额</div><div class="v {'num-up' if tot_excess >= 0 else 'num-down'}">{tot_excess:+.2f} pp</div><div class="s">同期满仓均值 {avg_bh_ret:+.2f}%</div></div>
  <div class="sp-kpi"><div class="t">当前平均模拟仓位</div><div class="v">{sum(per_idx[sk]['summary']['posNow'] for sk in DM.INDEX_ORDER)/7:.0f}%</div><div class="s">按模型目标仓位动态调仓</div></div>
  <div class="sp-kpi"><div class="t">实时落盘记录天数</div><div class="v">{n_rt_total} 天</div><div class="s">其余 {n_days - n_rt_total} 天为回溯/补记</div></div>
  <div class="sp-kpi"><div class="t">最新模拟记账日</div><div class="v" style="font-size:17px">{esc(latest_d)}</div><div class="s">模拟口径：T+1 开盘调仓</div></div>
</div>"""

    # 7 仓对比表
    ov_rows = []
    for sk in DM.INDEX_ORDER:
        nm = DM.INDEX_META[sk]["name"]
        s = per_idx[sk]["summary"]
        last_row = per_idx[sk]["rows_desc"][0]
        ex_cls = "num-up" if s["excessPp"] >= 0 else "num-down"
        rt_cls = "num-up" if s["retPct"] >= 0 else "num-down"
        bh_cls = "num-up" if s["bhRetPct"] >= 0 else "num-down"
        def hcell(pc, nn):
            return f"<b>{pc:.0f}%</b> <span class='sp-sub'>({nn})</span>" if pc is not None else "—"
        h1c = hcell(s["hit1Pct"], s["hit1N"])
        h5c = hcell(s["hit5Pct"], s["hit5N"])
        h10c = hcell(s["hit10Pct"], s["hit10N"])
        ov_rows.append([
            f"<td style='text-align:left'><strong>{esc(nm)}</strong><div class='sp-sub'>{esc(SHORT_PROXY[sk])}</div></td>",
            f"<td><span class='sp-pill {lkind(last_row['labelDir'])}'>{esc(last_row['labelShort'])} {last_row['posRef']}%</span></td>",
            f"{s['posNow']:.0f}%",
            f"<strong>{s['equityWan']:.2f}</strong>",
            f"<span class='{rt_cls}'>{s['pnlWan']:+.2f}</span>",
            f"<span class='{rt_cls}'>{s['retPct']:+.2f}%</span>",
            f"<span class='{bh_cls}'>{s['bhRetPct']:+.2f}%</span>",
            f"<span class='{ex_cls}'><strong>{s['excessPp']:+.2f}</strong></span>",
            f"{s['mddPct']:.1f}% / {s['bhMddPct']:.1f}%",
            h1c,
            h5c,
            h10c,
        ])
    ov_table = PK.table(
        ["指数 / 对标ETF", "最新预判档位", "当前模拟仓位", "总资产(万)", "盈亏(万)", "模拟收益", "同期满仓", "超额(pp)", "最大回撤(模/持)", "1日命中", "5日命中", "10日命中"],
        ov_rows, left_cols=(0,),
    )

    js_payload = {
        "meta": {
            "latestDate": latest_d, "startDate": jd_valid[0], "nDays": n_days, "nRt": n_rt_total,
            "updatedAt": rec["meta"]["updated_at"],
        },
        "avg": {"dates": jd_valid, "nav": avg_nav, "bh": avg_bh},
        "indices": [
            {
                "sk": sk, "name": DM.INDEX_META[sk]["name"], "proxy": DM.INDEX_META[sk]["proxy"],
                "proxyShort": SHORT_PROXY[sk],
                "summary": per_idx[sk]["summary"],
                "chart": per_idx[sk]["chart"],
                "rows": per_idx[sk]["rows_desc"],
            }
            for sk in DM.INDEX_ORDER
        ],
    }
    data_js = json.dumps(js_payload, ensure_ascii=False, separators=(",", ":")).replace("</script", "<\\/script")

    rh_html, rh_css, rh_js = RSIM.build_section_html(res, rec, START_DATE)
    body = (
        rh_html
        + f"<div style='font-size:12.5px;color:var(--text-secondary);margin:22px 0 12px;padding:10px 14px;border-radius:9px;background:#f1f5f9;line-height:1.7'>"
        f"<b>以下是原来的「中线仓位模型」模拟仓（辅助参考）</b>：记录 70%/50%/30%/10%/0% 五档参考仓位在 7 个指数上的模拟买卖盈亏与逐日预判，账本与上方节奏信号完全独立、均未篡改。</div>"
        + f"<div style='font-size:12.5px;color:var(--text-secondary);margin-bottom:12px;line-height:1.7'>"
        f"每个指数独立模拟 100 万元资金，互不占资金、分开记录每日预判与模拟仓位。交易日 T 收盘生成解读与目标参考仓位 → "
        f"<b>T+1 开盘调仓</b>（单边手续费万 3）。<b>已落盘的预判永不回改</b>：事后涨跌与模拟盈亏随新行情逐日自动补齐。</div>"
        + kpis_html
        + f"<div class='section-title'>二、中线仓位模拟仓总览（原五档参考仓位 · 区间 {esc(jd_valid[0])} ~ {esc(latest_d)}）</div>"
        + "<div class='sp-card'><div style='font-size:12.5px;font-weight:600;margin-bottom:8px;color:var(--text)'>各仓净值对比（起点=100，等权 7 仓平均）</div><div class='sp-chart-wrap'><canvas id='sp-avg-canvas'></canvas></div></div>"
        + ov_table
        + "<div style='font-size:12px;color:var(--text-secondary);margin:8px 0 4px;line-height:1.7'>注：「1日/5日/10日命中」仅统计方向押注明确的记录（参考仓位 ≥50% 看涨、≤10% 看跌，要求未来 N 日涨/跌方向一致；参考仓 30% 的中性观察不计胜负），括号内为已到期样本数。<b>注意：跌市里随机猜涨的自然胜率本来就远低于 50%</b>（下方第四节给出同期涨跌基准与择时真伪拆解）。</div>"
        + "<div class='section-title'>三、分指数中线仓位逐日预判与模拟复盘（各指数分开记录，最新在上）</div>"
        + """
<div class="sp-ctrl">
  <div class="sp-btn-row" id="sp-sk-btns"></div>
  <div class="sp-btn-row sp-range" id="sp-range-btns">
    <button class="sp-btn active" data-rg="30">近 30 个交易日</button>
    <button class="sp-btn" data-rg="60">近 60 个交易日</button>
    <button class="sp-btn" data-rg="all">全部记录</button>
    <button class="sp-btn" data-rg="rt">仅实时落盘</button>
  </div>
</div>
<div class="sp-idx-head" id="sp-idx-head"></div>
<div class="sp-card" style="margin-bottom:14px">
  <div style="font-size:12.5px;font-weight:600;margin-bottom:8px;color:var(--text)" id="sp-chart-title">模拟仓净值 vs 买入持有</div>
  <div class="sp-chart-wrap sm"><canvas id="sp-idx-canvas"></canvas></div>
</div>
<div class="sp-legend">
  <span>预判来源（悬停看首次落盘时间）：</span>
  <span><span class="sp-tag rt" style="margin-left:0">实时</span>当天首次落盘的最新交易日信号</span>
  <span><span class="sp-tag cs" style="margin-left:0">补记</span>事后补跑新增的非最新日期（落盘时间可见）</span>
  <span><span class="sp-tag bf" style="margin-left:0">回溯</span>首次建模块时批量回填的历史（不可当作实时战绩）</span>
</div>
<div class="sp-scroll table-wrap" id="sp-table-wrap"></div>
__DIAG_PLACEHOLDER__
<details class="sp-fold" style="margin-top:14px">
  <summary>查看模拟记账规则与复盘口径说明</summary>
  <div style="font-size:12.5px;color:var(--text-secondary);line-height:1.85;margin-top:8px">
    1. <b>信号与执行分离</b>：T 日收盘后算出的参考仓位（偏多配置 70% / 温和偏多 50% / 中性观察 30% / 偏空减仓 10% / 看空离场 0%）不会用于 T 日，而是在 <b>T+1 开盘价</b>执行调仓。<br>
    2. <b>持仓与现金记账</b>：每个指数初始现金 100 万元。首个模拟日（7/21）开盘先按前一交易日（7/20）的模型信号建仓，之后每日开盘按「前一交易日已落盘的参考仓位」调整份额并扣万 3 单边手续费；现金不计利息，不做空、不融资（仓位 0~100%）。<br>
    3. <b>不可篡改保证</b>：台账持久化在 <code>sim-portfolio/records.json</code>。每次更新只追加尚未记录的交易日；若某交易日已存在记录，则其档位、参考仓位、分数、理由、首次落盘时间一律保持原样。事后 1/5/10 日涨跌按该信号日收盘价对未来收盘价计算，未到期显示「未满」。<br>
    4. <b>怎么定期复盘</b>：看两张表——①「仅实时落盘」筛选下，判断模型在今后实盘跟踪中的方向胜率与超额；②「全部记录」下看完整样本外表现与不同档位的得失。右上可点击「前往首页看当前信号」联动。
  </div>
</details>
<div style="margin:12px 0 4px"><button class="sp-btn" id="sp-go-home" style="padding:7px 16px">← 返回资金首页查看今日核心信号</button></div>
"""
    )

    script_js = f"""
var SP = {data_js};
(function() {{
  var curSK = 'hs300';
  var curRG = '30';
  var chAvg = null, chIdx = null;

  function esc(x) {{
    return String(x == null ? '' : x).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
  }}
  function lkind(ld) {{
    if (ld === '偏多配置') return 'k-up';
    if (ld === '温和偏多') return 'k-mup';
    if (ld === '偏空减仓') return 'k-mdn';
    if (ld === '看空离场') return 'k-dn';
    return 'k-neu';
  }}
  function pct(v) {{
    if (v === null || v === undefined) return "<span style='color:var(--text-dim)'>未满</span>";
    var cls = v > 0 ? 'num-up' : (v < 0 ? 'num-down' : '');
    var sg = v > 0 ? '+' : '';
    return "<span class='" + cls + "'>" + sg + v.toFixed(2) + "%</span>";
  }}
  function srcBadge(src, ra) {{
    var map = {{ realtime: ['rt', '实时'], catchup: ['cs', '补记'], backfill: ['bf', '回溯'] }};
    var it = map[src] || map.backfill;
    return "<span class='sp-tag " + it[0] + "' title='首次落盘时间：" + esc(ra) + "' style='margin-left:4px'>" + it[1] + "</span>";
  }}
  function getCurIdx() {{
    for (var i = 0; i < SP.indices.length; i++) if (SP.indices[i].sk === curSK) return SP.indices[i];
    return SP.indices[0];
  }}

  function renderBtns() {{
    var h = '';
    SP.indices.forEach(function(it) {{
      h += "<button class='sp-btn" + (it.sk === curSK ? ' active' : '') + "' data-sk='" + it.sk + "'>" + esc(it.name) + "</button>";
    }});
    document.getElementById('sp-sk-btns').innerHTML = h;
  }}

  function renderHead() {{
    var it = getCurIdx(), s = it.summary;
    var h = "<div><span class='nm'>" + esc(it.name) + "模拟仓</span><span style='font-size:12px;color:var(--text-secondary)'>对标 " + esc(it.proxy) + "</span></div>"
      + "<div class='sp-idx-kpis'>"
      + "<span>总资产 <b>" + s.equityWan.toFixed(2) + "万</b></span>"
      + "<span>累计盈亏 <b class='" + (s.pnlWan >= 0 ? 'num-up' : 'num-down') + "'>" + (s.pnlWan >= 0 ? '+' : '') + s.pnlWan.toFixed(2) + "万 (" + (s.retPct >= 0 ? '+' : '') + s.retPct.toFixed(2) + "%)</b></span>"
      + "<span>超额 <b class='" + (s.excessPp >= 0 ? 'num-up' : 'num-down') + "'>" + (s.excessPp >= 0 ? '+' : '') + s.excessPp.toFixed(2) + "pp</b></span>"
      + "<span>最新档位 <b>" + esc(it.rows[0].labelShort) + "（参考 " + s.posRefNow + "%）</b></span>"
      + "<span>实时记录 <b>" + s.nRealtime + "/" + s.nDays + " 天</b></span>"
      + "</div>";
    document.getElementById('sp-idx-head').innerHTML = h;
    document.getElementById('sp-chart-title').textContent = it.name + "：模拟仓净值 vs 同期买入持有（起点 = 100，T+1 开盘调仓）";
  }}

  function renderTable() {{
    var it = getCurIdx();
    var rows = it.rows;
    if (curRG === 'rt') {{
      rows = rows.filter(function(r) {{ return r.source === 'realtime'; }});
    }} else if (curRG !== 'all') {{
      var n = parseInt(curRG, 10);
      rows = rows.slice(0, n);
    }}
    var th = "<thead><tr>"
      + "<th>信号日期</th><th>收盘点位</th><th>当日解读与预判</th><th>参考仓</th><th>次日开盘调仓计划</th>"
      + "<th>3日均分</th><th>核心理由</th><th>事后1日</th><th>1日命中</th><th>事后5日</th><th>5日命中</th><th>事后10日</th><th>10日命中</th><th>模拟累计收益</th>"
      + "</tr></thead><tbody>";
    if (!rows.length) {{
      th += "<tr><td colspan='14' style='text-align:center;color:var(--text-secondary);padding:24px'>暂无符合筛选条件的落盘记录（实时落盘将在未来新交易日随更新自动增加）</td></tr>";
    }}
    rows.forEach(function(r) {{
      function hfmt(h, pr) {{
      if (h === 1) return "<span class='num-up' style='font-weight:600'>命中</span>";
      if (h === 0) return "<span class='num-down'>未中</span>";
      if (pr === 30) return "<span style='color:var(--text-dim);font-size:11px'>中性不计</span>";
      return "<span style='color:var(--text-dim)'>未满</span>";
    }}
    var h1 = hfmt(r.hit1, r.posRef), h5 = hfmt(r.hit5, r.posRef), h10 = hfmt(r.hit10, r.posRef);
      var rc = r.retPct >= 0 ? 'num-up' : 'num-down';
      th += "<tr>"
        + "<td style='white-space:nowrap'><strong>" + esc(r.date.slice(5)) + "</strong><div class='sp-sub' style='margin-top:1px'>" + srcBadge(r.source, r.recordedAt) + "</div></td>"
        + "<td>" + r.close.toFixed(2) + "</td>"
        + "<td style='text-align:left;white-space:nowrap'><span class='sp-pill " + lkind(r.labelDir) + "'>" + esc(r.labelShort) + "</span><div class='sp-sub'>" + esc(r.behTag) + "</div></td>"
        + "<td style='font-weight:700'>" + r.posRef + "%</td>"
        + "<td style='font-size:11.5px;white-space:nowrap'>" + esc(r.planNext) + "</td>"
        + "<td class='" + (r.scoreMa3 >= 0 ? 'num-up' : (r.scoreMa3 < 0 ? 'num-down' : '')) + "'>" + (r.scoreMa3 > 0 ? '+' : '') + r.scoreMa3.toFixed(1) + "</td>"
        + "<td style='text-align:left;max-width:210px;font-size:11.5px;line-height:1.45'>" + esc(r.reason) + "</td>"
        + "<td style='white-space:nowrap'>" + pct(r.r1) + "</td><td style='white-space:nowrap'>" + h1 + "</td>"
        + "<td style='white-space:nowrap'>" + pct(r.r5) + "</td><td style='white-space:nowrap'>" + h5 + "</td>"
        + "<td style='white-space:nowrap'>" + pct(r.r10) + "</td><td style='white-space:nowrap'>" + h10 + "</td>"
        + "<td class='" + rc + "' style='font-weight:600;white-space:nowrap'>" + (r.retPct >= 0 ? '+' : '') + r.retPct.toFixed(2) + "%</td>"
        + "</tr>";
    }});
    th += "</tbody>";
    document.getElementById('sp-table-wrap').innerHTML = "<table>" + th + "</table>";
  }}

  function makeCharts() {{
    if (typeof Chart === 'undefined') return;
    if (window.chartTheme) window.chartTheme();
    var a = SP.avg;
    chAvg = new Chart(document.getElementById('sp-avg-canvas'), {{
      type: 'line',
      data: {{
        labels: a.dates,
        datasets: [
          {{ label: '7 仓模拟平均净值', data: a.nav, borderColor: '#d92b2b', backgroundColor: 'rgba(217,43,43,0.06)', fill: true, tension: 0.25, pointRadius: 0, borderWidth: 2 }},
          {{ label: '7 仓同期满仓持有均值', data: a.bh, borderColor: '#64748b', borderDash: [4, 4], tension: 0.25, pointRadius: 0, borderWidth: 1.5 }}
        ]
      }},
      options: {{
        responsive: true, maintainAspectRatio: false, interaction: {{ mode: 'index', intersect: false }},
        plugins: {{ legend: {{ labels: {{ boxWidth: 14, font: {{ size: 11 }} }} }} }},
        scales: {{ x: {{ ticks: {{ maxTicksLimit: 10, font: {{ size: 10 }} }} }}, y: {{ ticks: {{ font: {{ size: 10 }} }} }} }}
      }}
    }});
    var it = getCurIdx();
    chIdx = new Chart(document.getElementById('sp-idx-canvas'), {{
      type: 'line',
      data: {{
        labels: it.chart.dates,
        datasets: [
          {{ label: '模拟仓净值', data: it.chart.nav, borderColor: '#d92b2b', backgroundColor: 'rgba(217,43,43,0.07)', fill: true, tension: 0.25, pointRadius: 0, borderWidth: 2 }},
          {{ label: '买入持有净值', data: it.chart.bhNav, borderColor: '#64748b', borderDash: [4, 4], tension: 0.25, pointRadius: 0, borderWidth: 1.5 }}
        ]
      }},
      options: {{
        responsive: true, maintainAspectRatio: false, interaction: {{ mode: 'index', intersect: false }},
        plugins: {{ legend: {{ labels: {{ boxWidth: 14, font: {{ size: 11 }} }} }} }},
        scales: {{ x: {{ ticks: {{ maxTicksLimit: 10, font: {{ size: 10 }} }} }}, y: {{ ticks: {{ font: {{ size: 10 }} }} }} }}
      }}
    }});
  }}

  function updateIdxChart() {{
    if (!chIdx) return;
    var it = getCurIdx();
    chIdx.data.labels = it.chart.dates;
    chIdx.data.datasets[0].data = it.chart.nav;
    chIdx.data.datasets[1].data = it.chart.bhNav;
    chIdx.data.datasets[0].label = it.name + ' 模拟仓净值';
    chIdx.update('none');
  }}

  document.getElementById('sp-sk-btns').addEventListener('click', function(e) {{
    var t = e.target.closest('[data-sk]');
    if (!t) return;
    curSK = t.getAttribute('data-sk');
    renderBtns(); renderHead(); renderTable(); updateIdxChart();
  }});
  document.getElementById('sp-range-btns').addEventListener('click', function(e) {{
    var t = e.target.closest('[data-rg]');
    if (!t) return;
    curRG = t.getAttribute('data-rg');
    var btns = document.querySelectorAll('#sp-range-btns .sp-btn');
    for (var i = 0; i < btns.length; i++) btns[i].classList.toggle('active', btns[i] === t);
    renderTable();
  }});
  var goHome = document.getElementById('sp-go-home');
  if (goHome) goHome.addEventListener('click', function() {{
    if (typeof window.__fundSwitchTab === 'function') {{
      window.__fundSwitchTab(0, true);
    }} else {{
      location.hash = 'home';
    }}
  }});

  renderBtns(); renderHead(); renderTable();
  if (typeof Chart !== 'undefined') {{
    setTimeout(makeCharts, 30);
  }}
}})();
"""
    # TH helper from page_kit (chartTheme) if available — guard already present
    body = body.replace("__DIAG_PLACEHOLDER__", diag_html)
    html_str = PK.page(
        "📒 资金信号模拟仓 · 各指数逐日预判与复盘",
        f"7 大指数分开独立模拟 · 数据截至 {latest_d} · 已落盘预判固化不改写 · 单独更新口令：更新模拟仓",
        body,
        chart_js=True,
        badge='<span class="tag tag-a">预判落盘存档</span><span class="tag tag-b">T+1 开盘执行</span>',
    )
    html_str = html_str.replace("</style>", EXTRA_CSS + rh_css + "\n</style>", 1)
    script_tag = "<script>" + PK.chart_theme_js() + "\n" + script_js + "\n</script>\n</body>"
    script_tag = "<script>" + PK.chart_theme_js() + "\n" + script_js + "\n" + rh_js + "\n</script>\n</body>"
    html_str = html_str.replace("</body>", script_tag, 1)
    return html_str


def main():
    res = DM.compute_all()
    rec, (added_rt, added_other) = load_or_update_records(res)
    journal = rec["journal"]
    avail_set = set(res["dates"])
    jd_valid = [d for d in sorted(journal.keys()) if d in avail_set and d >= START_DATE]

    per_idx = {}
    daily_for_summary = []
    for sk in DM.INDEX_ORDER:
        rows_map, chart, summary = simulate_index(res, sk, jd_valid, journal)
        rows_desc = [rows_map[d] for d in reversed(jd_valid)]
        per_idx[sk] = {"rows_desc": rows_desc, "chart": chart, "summary": summary}

    for d in jd_valid:
        daily_for_summary.append({"date": d, "sources": journal[d]["source"], "n_indices": len(DM.INDEX_ORDER)})

    summary_json = {
        "updated_at": rec["meta"]["updated_at"],
        "meta": rec["meta"],
        "indices": {sk: per_idx[sk]["summary"] for sk in DM.INDEX_ORDER},
        "daily": daily_for_summary,  # build_page.latest_date() 依赖 daily[-1].date
    }
    SUMMARY_PATH.write_text(json.dumps(summary_json, ensure_ascii=False, indent=1), encoding="utf-8")
    html_str = build_page_html(res, rec, per_idx, rec["meta"])
    HTML_PATH.write_text(html_str, encoding="utf-8")
    print(
        f"✅ 已生成模拟仓：{HTML_PATH.name}（{len(html_str):,} 字符）｜台账记录 {len(jd_valid)} 天 "
        f"（{jd_valid[0]} ~ {jd_valid[-1]}）｜本次中线新增实时 {added_rt} 天、补记 {added_other} 天｜节奏台账 {len(rec.get('rhythm_journal', {}))} 天（本次新增 {rec.get('meta', {}).get('rhythm_added_last', {})}）"
    )


if __name__ == "__main__":
    main()
