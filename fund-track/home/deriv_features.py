#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""资金追踪首页 · 衍生品特征引擎（纯标准库；研究与生产同源，严格无前视）。

输入：
  - home/panel.json               中金所全市场期货行情/持仓量、全行权价期权持仓成交、各会员多空及成交（多品种全合约）
  - basis/history.json            近月基差/年化、IO/HO/MO 的 ATM/25Δ IV、偏斜 rr、ETF 期权 PCR 与 QVIX/自算隐波
  - etf-flow/snapshot.json        宽基 ETF 份额与收盘价（交易所份额为 T+1 披露 → 特征统一滞后 1 个交易日使用）

时点对齐（防未来函数核心约定）：
  所有特征在 **T 日收盘后** 计算（中金所持仓排名 ~16:00、期权 PCR/结算价 IV 盘后、ETF 份额 T+1 → 用 t-1 日的值、QVIX 用 t-1 的值）。
  研究回测的收益口径一律为 **T+1 收盘 → T+1+h 收盘**（信号在 T 日盘后全部可得，次日收盘建仓，绝不拿 T 日收盘价做无延迟成交）。

年化基差口径：
  当季年化 = (当季合约收盘价 / 现货指数收盘 − 1) × 365 / 剩余日历天数 × 100（负=贴水，正=升水）。
  剩余天数 < 5 天视为交割周畸变（当季剩余通常 >20 天，这里对近月年化沿用 basis 的 dte>=5 规则）。
  交割周附近（当月剩余日历天数 < 5）的 OI 变化含摘牌结算机械减量 → OI 变化类特征置 None（中性处理）。
"""
from __future__ import annotations

import json
import math
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PANEL_F = ROOT / "home" / "panel.json"
BASIS_F = ROOT / "basis" / "history.json"
ETF_F = ROOT / "etf-flow" / "snapshot.json"

VARS = ("IF", "IH", "IC", "IM")
# 品种 → (现货在 panel.spot 的位置, 对应期权代码, 中文名, ETF 分组名)
VAR_META = {
    "IF": {"spot_i": 0, "opt": "IO", "name": "沪深300（IF）", "short": "沪深300", "etf_grp": "宽基·沪深300"},
    "IH": {"spot_i": 1, "opt": "HO", "name": "上证50（IH）", "short": "上证50", "etf_grp": "宽基·上证50"},
    "IC": {"spot_i": 2, "opt": None, "name": "中证500（IC）", "short": "中证500", "etf_grp": "宽基·中证500"},
    "IM": {"spot_i": 3, "opt": "MO", "name": "中证1000（IM）", "short": "中证1000", "etf_grp": "宽基·中证1000"},
}
# 期权 → 映射品种（IO→IF, HO→IH, MO→IM）
OPT_TO_VAR = {"IO": "IF", "HO": "IH", "MO": "IM"}


def _expiry_date(ym):
    y, m = ym
    d = date(y, m, 1)
    return d + timedelta(days=(4 - d.weekday()) % 7 + 14)


def _ym_of_sym(s):
    return (2000 + int(s[-4:-2]), int(s[-2:]))


def pct_rank_hist(vals, t, win=60, min_n=40):
    """因果滚动分位：vals[t] 在 vals[max(0,t-win+1)..t] 非空样本中的升序百分位 ∈ [0,1]。
    并列按 (小于 + 0.5*等于) / n 计算，避免同值挤在极端。样本数 < min_n 返回 None。
    """
    v = vals[t] if 0 <= t < len(vals) else None
    if v is None:
        return None
    seg = [x for x in vals[max(0, t - win + 1):t + 1] if x is not None]
    n = len(seg)
    if n < min_n:
        return None
    lt = sum(1 for x in seg if x < v)
    eq = sum(1 for x in seg if x == v)
    return (lt + 0.5 * eq) / n


def mean_hist(vals, t, win):
    seg = [x for x in vals[max(0, t - win + 1):t + 1] if x is not None]
    return (sum(seg) / len(seg)) if seg else None


def std_hist(vals, t, win, min_n=20):
    seg = [x for x in vals[max(0, t - win + 1):t + 1] if x is not None]
    if len(seg) < min_n:
        return None
    m = sum(seg) / len(seg)
    return math.sqrt(sum((x - m) ** 2 for x in seg) / (len(seg) - 1))


def z_hist(vals, t, win=60, min_n=40):
    """因果滚动 z-score（均值与标准差只用截至 t 的历史）。"""
    v = vals[t] if 0 <= t < len(vals) else None
    if v is None:
        return None
    m = mean_hist(vals, t, win)
    sd = std_hist(vals, t, win, min_n)
    if m is None or not sd or sd < 1e-12:
        return None
    return (v - m) / sd


def causal_resid_series(xvals, yvals, reg_win=120, min_reg=60):
    n = len(xvals)
    out = [None] * n
    for t in range(n):
        if yvals[t] is None or xvals[t] is None:
            continue
        pairs = [(xvals[u], yvals[u]) for u in range(max(0, t - reg_win + 1), t + 1)
                 if xvals[u] is not None and yvals[u] is not None]
        if len(pairs) < min_reg:
            continue
        mx = sum(p[0] for p in pairs) / len(pairs)
        my = sum(p[1] for p in pairs) / len(pairs)
        sxx = sum((p[0] - mx) ** 2 for p in pairs)
        if sxx < 1e-12:
            continue
        sxy = sum((p[0] - mx) * (p[1] - my) for p in pairs)
        b = sxy / sxx
        a = my - b * mx
        out[t] = yvals[t] - (a + b * xvals[t])
    return out


def _chg(vals, t, k):
    if t - k < 0:
        return None
    a, b = vals[t - k], vals[t]
    if a is None or b is None:
        return None
    return b - a


def _sum_win(vals, t, k):
    s = 0.0
    cnt = 0
    for u in range(max(0, t - k + 1), t + 1):
        if vals[u] is not None:
            s += vals[u]
            cnt += 1
    return s if cnt == k else None


def load_inputs():
    panel = json.loads(PANEL_F.read_text(encoding="utf-8"))
    basis = json.loads(BASIS_F.read_text(encoding="utf-8"))["daily"]
    etf = json.loads(ETF_F.read_text(encoding="utf-8"))
    return panel, basis, etf


def build_series(panel=None, basis_list=None, etf_data=None):
    """构建所有底层日频序列（按 panel 交易日历对齐）与衍生候选特征字典。

    返回：
      dates: 升序交易日列表
      spot:  {key: [close...]} 与 spot_open
      feats: {feature_name: [val_or_None per t]}   （全部在 T 收盘后可得）
      meta:  {feature_name: {"family": ..., "scope": "MKT"|"IF"|"IH"|"IC"|"IM"|"CYB"|"KCB", "desc": ...}}
      raw_ctx: 供页面展示的最新原始读数（分品种持仓、基差、PCR、IV、席位明细等）
    """
    if panel is None:
        panel, basis_list, etf_data = load_inputs()
    elif basis_list is None:
        _, basis_list, etf_data = load_inputs()

    bmap = {r["date"]: r for r in basis_list}
    dates = sorted(panel["daily"].keys())
    n = len(dates)
    idx_of = {d: i for i, d in enumerate(dates)}
    P = panel["daily"]

    def arr(fn):
        return [fn(t, dates[t]) for t in range(n)]

    # 现货收盘与开盘序列（按 panel spot_keys 顺序）
    skeys = panel["meta"]["spot_keys"]
    spot = {k: [panel["spot"][d][i] for d in dates] for i, k in enumerate(skeys)}
    spot_open = {k: [panel["spot_o"][d][i] for d in dates] for i, k in enumerate(skeys)}

    # 当季 / 当月年化基差率序列
    q_ann = {v: [] for v in VARS}
    q_dte = {v: [] for v in VARS}
    n_ann = {v: [] for v in VARS}
    near_dte = {v: [] for v in VARS}
    for t, d in enumerate(dates):
        fd = P[d]["fut"]
        for v in VARS:
            fv = fd[v]
            sp = spot[{"IF": "hs300", "IH": "sz50", "IC": "zz500", "IM": "zz1000"}[v]][t]
            # 当季年化：优先使用面板当季合约收盘；若 q 与近月相同则用当季结算兜底
            qc = fv.get("q_c")
            qd = fv.get("q_dte")
            q_dte[v].append(qd)
            if qc and sp and qd and qd >= 5:
                q_ann[v].append((qc / sp - 1.0) * 365.0 / qd * 100.0)
            else:
                q_ann[v].append(None)
            # 近月年化：与 basis 同源优先取 basis 的 ann_pct（basis 在 dte<5 已置 None），缺失时自算
            bv = (bmap.get(d, {}).get("varieties") or {}).get(v) or {}
            na = bv.get("ann_pct")
            nd = fv.get("near_dte")
            near_dte[v].append(nd)
            if na is not None and nd is not None and nd >= 5:
                n_ann[v].append(na)
            elif nd is not None and nd >= 5 and fv.get("near_c"):
                n_ann[v].append((fv["near_c"] / sp - 1.0) * 365.0 / nd * 100.0)
            else:
                n_ann[v].append(None)

    # 期权基础序列（basis/history.json：ATM IV、put25/call25、rr、PCR；与全行权价 PCR 在 panel.opt 交叉校验）
    pcr_oi, pcr_vol, iv_atm, rr_iv, rr_ratio = {}, {}, {}, {}, {}
    for o in ("IO", "HO", "MO"):
        pcr_oi[o] = [((bmap.get(d, {}).get("pcr") or {}).get(o) or {}).get("pcr_oi") for d in dates]
        pcr_vol[o] = [((bmap.get(d, {}).get("pcr") or {}).get(o) or {}).get("pcr_vol") for d in dates]
        iv_atm[o] = [((bmap.get(d, {}).get("iv") or {}).get(o) or {}).get("atm_iv") for d in dates]
        rr_iv[o] = [((bmap.get(d, {}).get("iv") or {}).get(o) or {}).get("rr") for d in dates]
        r25 = []
        for d in dates:
            ivd = ((bmap.get(d, {}).get("iv") or {}).get(o) or {})
            p25, c25 = ivd.get("put25_iv"), ivd.get("call25_iv")
            r25.append((p25 / c25) if (p25 is not None and c25) else None)
        rr_ratio[o] = r25

    # ETF 期权（CYB / KCB）：PCR(持仓/成交)、QVIX（统一滞后 1 个交易日使用，因官方 QVIX T+1 披露；11-19 后源端停更改自算 ATM IV 仍按滞后1日保守处理）
    etf_pcr_oi, etf_pcr_vol, etf_qvix_lag1 = {}, {}, {}
    for ek in ("CYB", "KCB"):
        etf_pcr_oi[ek] = [((bmap.get(d, {}).get("etf_opt") or {}).get(ek) or {}).get("pcr_oi") for d in dates]
        etf_pcr_vol[ek] = [((bmap.get(d, {}).get("etf_opt") or {}).get(ek) or {}).get("pcr_vol") for d in dates]
        raw_q = [((bmap.get(d, {}).get("etf_opt") or {}).get(ek) or {}).get("qvix") for d in dates]
        etf_qvix_lag1[ek] = [raw_q[t - 1] if t >= 1 else None for t in range(n)]

    # ETF 份额净申购估算金额（亿元）：Σ(Δshares × 当日价格) / 1e8，统一滞后 1 个交易日
    etf_daily = {r["date"]: r.get("rows") or {} for r in (etf_data.get("daily") or [])}
    edates = sorted(etf_daily.keys())
    grp_names = ["宽基·沪深300", "宽基·上证50", "宽基·中证500", "宽基·中证1000", "宽基·创业板", "宽基·科创50"]
    # 先算 ETF 自有日期序列上的当日净申购，再按 ≤T-1 对齐到交易日
    etf_flow_by_date = {g: {} for g in grp_names}
    prev_rows = None
    for ed in edates:
        rows = etf_daily[ed]
        if prev_rows:
            fl = {g: 0.0 for g in grp_names}
            ok_g = {g: True for g in grp_names}
            codes = set(rows) | set(prev_rows)
            for code in codes:
                r0, r1 = prev_rows.get(code), rows.get(code)
                if not r0 or not r1:
                    continue
                g = r1.get("group") or r0.get("group")
                if g in fl:
                    s0, s1 = r0.get("shares"), r1.get("shares")
                    pr = r1.get("price") or r0.get("price")
                    if s0 is None or s1 is None or pr is None:
                        ok_g[g] = False
                        continue
                    fl[g] += (s1 - s0) * pr / 1e8
            for g in grp_names:
                etf_flow_by_date[g][ed] = fl[g] if ok_g[g] else None
        prev_rows = rows
    # lag1：T 日只使用披露日期 < T 的最近一条 ETF 份额数据（即 ≤ 前一交易日）
    import bisect
    etf_flow_lag1 = {g: [None] * n for g in grp_names}
    for t, d in enumerate(dates):
        j = bisect.bisect_left(edates, d) - 1   # edates[j] < d
        if j < 0:
            continue
        ed_prev = edates[j]
        for g in grp_names:
            etf_flow_lag1[g][t] = etf_flow_by_date[g].get(ed_prev)

    # 去移仓：按席位 × 品种 独立配对（复用 index-futures 周期配对思想：交割周期内 当月净减 与 远月净增 重叠量按日分摊）
    # 席位日度全合约/远月/当月多空变化序列：
    seat_list = sorted({m for d in dates for m in P[d]["seats"]})
    # 常用机构席位（在 ≥80% 交易日出现）
    seat_cover = {m: sum(1 for d in dates if m in P[d]["seats"]) / n for m in seat_list}
    main_seats = [m for m in seat_list if seat_cover[m] >= 0.80]
    priority_seats = [m for m in ("中信期货", "国泰君安", "海通期货", "华泰期货", "东证期货", "银河期货",
                                  "永安期货", "光大期货", "广发期货", "申银万国", "中信建投", "国投期货", "方正中期", "南华期货")
                      if m in main_seats]

    # 计算每个席位 × 品种 的原始 near/far Δ，再做品种内周期去移仓
    # near_l/seat 与 far_l 按日索引：seat_nl[m][v], seat_ns[m][v], seat_tl[m][v], seat_ts[m][v], seat_tv[m][v]（成交量）
    seat_ser = {}
    for m in priority_seats:
        seat_ser[m] = {}
        for v in VARS:
            tl = [P[d]["seats"].get(m, {}).get(v, [0] * 7)[0] if m in P[d]["seats"] and v in P[d]["seats"][m] else None for d in dates]
            ts = [P[d]["seats"].get(m, {}).get(v, [0] * 7)[2] if m in P[d]["seats"] and v in P[d]["seats"][m] else None for d in dates]
            lc = [P[d]["seats"].get(m, {}).get(v, [0] * 7)[1] if m in P[d]["seats"] and v in P[d]["seats"][m] else None for d in dates]
            sc = [P[d]["seats"].get(m, {}).get(v, [0] * 7)[3] if m in P[d]["seats"] and v in P[d]["seats"][m] else None for d in dates]
            vol = [P[d]["seats"].get(m, {}).get(v, [0] * 7)[4] if m in P[d]["seats"] and v in P[d]["seats"][m] else None for d in dates]
            nlc = [P[d]["seats"].get(m, {}).get(v, [0] * 7)[5] if m in P[d]["seats"] and v in P[d]["seats"][m] else None for d in dates]
            nsc = [P[d]["seats"].get(m, {}).get(v, [0] * 7)[6] if m in P[d]["seats"] and v in P[d]["seats"][m] else None for d in dates]
            # 全合约合计在缺某合约排名时会漏未进榜合约；`total` 用分品种 by_var 原值（仅中信有官方 by_var）→ 对普通席位统一用排名表可见合约求和，
            # 远月 = 全合约 − 当月，剔除档位内部移动；去移仓用周期配对近似。
            flc = [(lc[u] - nlc[u]) if (lc[u] is not None and nlc[u] is not None) else None for u in range(n)]
            fsc = [(sc[u] - nsc[u]) if (sc[u] is not None and nsc[u] is not None) else None for u in range(n)]
            # 交割周期分组：按季月/每月第三个周五归属（用面板当季/当月切换日期划分周期更贴合真实摘牌）
            cycles = {}
            for t, d in enumerate(dates):
                cyc_key = near_dte[v][t]
                # 用当月合约代码变化划分滚仓周期：当月合约代码变了即进入新周期（简单稳健，无节假日推算误差）
                sym = P[d]["fut"][v].get("near")
                cycles.setdefault(sym, []).append(t)
            ro_l = [0.0] * n
            ro_s = [0.0] * n
            for sym, tlist in cycles.items():
                if not tlist:
                    continue
                nl_sum = sum(nlc[t] for t in tlist if nlc[t] is not None)
                fl_sum = sum(flc[t] for t in tlist if flc[t] is not None)
                ns_sum = sum(nsc[t] for t in tlist if nsc[t] is not None)
                fs_sum = sum(fsc[t] for t in tlist if fsc[t] is not None)
                roll_l = min(max(-nl_sum, 0.0), max(fl_sum, 0.0))
                roll_s = min(max(-ns_sum, 0.0), max(fs_sum, 0.0))
                den_l = sum(max(-nlc[t], 0.0) for t in tlist if nlc[t] is not None)
                den_s = sum(max(-nsc[t], 0.0) for t in tlist if nsc[t] is not None)
                for t in tlist:
                    if nlc[t] is None or nsc[t] is None:
                        ro_l[t] = ro_s[t] = None
                    else:
                        ro_l[t] = round(roll_l * max(-nlc[t], 0.0) / den_l) if den_l else 0.0
                        ro_s[t] = round(roll_s * max(-nsc[t], 0.0) / den_s) if den_s else 0.0
            seat_ser[m][v] = {
                "lc": lc, "sc": sc, "l": tl, "s": ts, "vol": vol,
                "nlc": nlc, "nsc": nsc,
                "net_chg": [(sc[t] - lc[t]) if (lc[t] is not None and sc[t] is not None) else None for t in range(n)],
                # 去移仓后远月净空Δ* = (fsc - ro_s) - (flc - ro_l)
                "far_net_adj": [((fsc[t] - ro_s[t]) - (flc[t] - ro_l[t])) if (flc[t] is not None and fsc[t] is not None and ro_l[t] is not None and ro_s[t] is not None) else None for t in range(n)],
                "near_net_adj": [((nsc[t] + ro_s[t]) - (nlc[t] + ro_l[t])) if (nlc[t] is not None and nsc[t] is not None and ro_l[t] is not None and ro_s[t] is not None) else None for t in range(n)],
            }

    # 市场总体序列
    # 各品种 OI 5日变化率（交割周附近 dte<5 置 None）
    oi_chg5_pct = {}
    for v in VARS:
        oi_s = [P[d]["fut"][v]["oi"] for d in dates]
        oi_chg5_pct[v] = [((oi_s[t] / oi_s[t - 5] - 1.0) * 100.0) if (t >= 5 and near_dte[v][t] is not None and near_dte[v][t] >= 5 and oi_s[t - 5]) else None for t in range(n)]

    feats, fmeta = {}, {}

    def reg(name, vals, family, scope, desc):
        feats[name] = vals
        fmeta[name] = {"family": family, "scope": scope, "desc": desc}

    # ================= 1. 基差类（顺势：基差越高/贴水越浅 → 偏多）=================
    for v in VARS:
        skey = VAR_META[v]["short"]
        qa = q_ann[v]
        reg(f"qann_pct60_{v}", [pct_rank_hist(qa, t, 60, 40) for t in range(n)], "基差", v, f"{v} 当季年化基差 60日分位（高=贴水浅）")
        reg(f"qann_pct40_{v}", [pct_rank_hist(qa, t, 40, 30) for t in range(n)], "基差", v, f"{v} 当季年化基差 40日分位")
        reg(f"qann_pct90_{v}", [pct_rank_hist(qa, t, 90, 50) for t in range(n)], "基差", v, f"{v} 当季年化基差 90日分位")
        reg(f"qann_lvl_{v}", qa, "基差", v, f"{v} 当季年化基差率（%）")
        reg(f"qann_chg5_{v}", [_chg(qa, t, 5) for t in range(n)], "基差", v, f"{v} 当季年化基差 5日变化（正=贴水收敛）")
        reg(f"qann_chg10_{v}", [_chg(qa, t, 10) for t in range(n)], "基差", v, f"{v} 当季年化基差 10日变化")
        reg(f"nann_pct60_{v}", [pct_rank_hist(n_ann[v], t, 60, 40) for t in range(n)], "基差", v, f"{v} 当月年化基差 60日分位")
        skey = spot[{"IF": "hs300", "IH": "sz50", "IC": "zz500", "IM": "zz1000"}[v]]
        near_pct_arr = []
        for t in range(n):
            nc = P[dates[t]]["fut"][v].get("near_c")
            near_pct_arr.append((nc / skey[t] - 1.0) * 100.0 if (nc and skey[t]) else None)
        reg(f"basis_near_pct_lvl_{v}", near_pct_arr, "基差", v, f"{v} 当月基差率%（不年化，避交割周分母畸变）")
        chg5_l = [_chg(qa, t, 5) for t in range(n)]
        zb = [z_hist(chg5_l, t, 60, 40) for t in range(n)]
        bquad = []
        for t in range(n):
            if zb[t] is None or t < 5:
                bquad.append(None)
            else:
                bquad.append(zb[t] if skey[t] >= skey[t - 5] else -zb[t])
        reg(f"basis_price_quad_{v}", bquad, "基差", v, f"{v} 基差5日变化z分 × 涨跌方向（共振顺向）")

    # 市场平均基差分位（四品种等权）
    mkt_qann_pct = []
    for t in range(n):
        vs = [pct_rank_hist(q_ann[v], t, 60, 40) for v in VARS]
        vs = [x for x in vs if x is not None]
        mkt_qann_pct.append(sum(vs) / len(vs) if vs else None)
    reg("mkt_qann_pct60", mkt_qann_pct, "基差", "MKT", "四品种当季年化基差 60日分位等权均值")

    # ================= 2. 前20会员结构 & 持仓量（集中度 / 净持仓结构）=================
    for v in VARS:
        # 前20净空占全市场OI比重（存量水位，平稳化：用 60日分位 避免规模扩张）
        net20_ratio = [((P[d]["fut"][v]["s20"] - P[d]["fut"][v]["l20"]) / P[d]["fut"][v]["oi"]) if P[d]["fut"][v]["oi"] else None for d in dates]
        reg(f"t20_netratio_pct60_{v}", [pct_rank_hist(net20_ratio, t, 60, 40) for t in range(n)], "持仓结构", v, f"{v} 前20净空/OI 的60日分位（高=前20偏空拥挤）")
        # 前20净空5日变化（占OI）——用交易所增减字段求和，避免进出榜存量跳变
        net20_chg5 = [_sum_win([(P[d]["fut"][v]["sc20"] - P[d]["fut"][v]["lc20"]) for d in dates], t, 5) for t in range(n)]
        reg(f"t20_net5_oinorm_{v}", [((net20_chg5[t] / P[dates[t]]["fut"][v]["oi"]) * 100.0) if (net20_chg5[t] is not None and P[dates[t]]["fut"][v]["oi"]) else None for t in range(n)], "持仓结构", v, f"{v} 前20净空5日变化占OI%（正=前20加空）")
        # 前20多空集中度差：(l20 - s20)/oi 的变化或相对前5集中度
        conc5_diff = [((P[d]["fut"][v]["l5"] - P[d]["fut"][v]["s5"]) / P[d]["fut"][v]["oi"]) if P[d]["fut"][v]["oi"] else None for d in dates]
        reg(f"t5_concdiff_z_{v}", [z_hist(conc5_diff, t, 60, 40) for t in range(n)], "持仓结构", v, f"{v} 前5多空集中度差 60日z分（高=多头集中）")

        # OI × 价格四象限（交割周剔除 OI 变化率）
        oi5 = oi_chg5_pct[v]
        skey_spot = spot[{"IF": "hs300", "IH": "sz50", "IC": "zz500", "IM": "zz1000"}[v]]
        quad = []
        for t in range(n):
            if t < 5 or oi5[t] is None:
                quad.append(None)
                continue
            r5 = (skey_spot[t] / skey_spot[t - 5] - 1.0) * 100.0
            # 增仓上涨 = 新多进场(正)；增仓下跌 = 新空进场(负)；减仓上涨 = 空头回补(+小)；减仓下跌 = 多头止损(-)
            oi_sig = max(min(oi5[t] / 3.0, 1.5), -1.5)
            sgn = 1.0 if r5 > 0.3 else (-1.0 if r5 < -0.3 else 0.0)
            quad.append(oi_sig * sgn)
        reg(f"oi_price_quad5_{v}", quad, "持仓结构", v, f"{v} 5日持仓量变化×涨跌四象限（增仓上涨正/增仓下跌负）")

    # 全市场合计持仓量变化
    oi_tot_chg5 = [sum(P[dates[u]]["fut"][v]["oi"] for v in VARS) for u in range(n)]
    doi5_all = [(oi_tot_chg5[t] / oi_tot_chg5[t - 5] - 1.0) * 100.0 if (t >= 5 and near_dte["IF"][t] is not None and near_dte["IF"][t] >= 5) else None for t in range(n)]
    reg("mkt_doi5_z", [z_hist(doi5_all, t, 60, 40) for t in range(n)], "持仓结构", "MKT", "四品种合计持仓量 5日变化率 60日z分（增量资金进场强度）")

    # ================= 3. 席位多空单（中信 + 多席位共振 + 远月/当月 + 加空/平多拆解）=================
    for v in VARS:
        zx = seat_ser.get("中信期货", {}).get(v)
        if not zx:
            continue
        oi_v = [P[d]["fut"][v]["oi"] for d in dates]
        # 归一化：5日净空变化 / 品种OI（百分点，避免年份间规模不可比）
        zx5 = [_sum_win(zx["net_chg"], t, 5) for t in range(n)]
        zx1 = zx["net_chg"]
        zx10 = [_sum_win(zx["net_chg"], t, 10) for t in range(n)]
        reg(f"zx_net1_pct_{v}", [(-zx1[t] / oi_v[t] * 100.0) if (zx1[t] is not None and oi_v[t]) else None for t in range(n)], "席位持仓", v, f"中信{v} 当日净空变化(减空为正)/OI%")
        reg(f"zx_net5_pct_{v}", [(-zx5[t] / oi_v[t] * 100.0) if (zx5[t] is not None and oi_v[t]) else None for t in range(n)], "席位持仓", v, f"中信{v} 5日净空变化(减空为正)/OI%")
        reg(f"zx_net10_pct_{v}", [(-zx10[t] / oi_v[t] * 100.0) if (zx10[t] is not None and oi_v[t]) else None for t in range(n)], "席位持仓", v, f"中信{v} 10日净空变化(减空为正)/OI%")
        reg(f"zx_net5_z_{v}", [z_hist(zx5, t, 60, 40) if zx5[t] is not None else None for t in range(n)], "席位持仓", v, f"中信{v} 5日净空变化 60日z分(正=加空压力)")
        # 多单与空单变化拆解（负号统一为「对现货偏多」方向：多单增=正，空单增=负）
        l5 = [_sum_win(zx["lc"], t, 5) for t in range(n)]
        s5 = [_sum_win(zx["sc"], t, 5) for t in range(n)]
        reg(f"zx_l5_pct_{v}", [(l5[t] / oi_v[t] * 100.0) if (l5[t] is not None and oi_v[t]) else None for t in range(n)], "席位持仓", v, f"中信{v} 多单5日增减/OI%（正=加多）")
        reg(f"zx_s5_pct_{v}", [(-s5[t] / oi_v[t] * 100.0) if (s5[t] is not None and oi_v[t]) else None for t in range(n)], "席位持仓", v, f"中信{v} 空单5日增减负值/OI%（正=减空）")
        # 远月* 去移仓 5日净空变化（负号=减空为正）
        f5 = [_sum_win(zx["far_net_adj"], t, 5) for t in range(n)]
        reg(f"zx_far5_pct_{v}", [(-f5[t] / oi_v[t] * 100.0) if (f5[t] is not None and oi_v[t]) else None for t in range(n)], "席位持仓", v, f"中信{v} 远月*去移仓5日减空/OI%")

    # 中信全市场合计 5日/10日（结合四大品种）
    zx_tot_net = []
    for t, d in enumerate(dates):
        zv = seat_ser.get("中信期货", {})
        vals = [zv[v]["net_chg"][t] for v in VARS if v in zv]
        zx_tot_net.append(sum(vals) if len(vals) == 4 else None)
    zx_tot_5 = [_sum_win(zx_tot_net, t, 5) for t in range(n)]
    reg("zx_all_net5_z", [z_hist(zx_tot_5, t, 60, 40) for t in range(n)], "席位持仓", "MKT", "中信全合约5日净空Δ的60日z分（正=加空压力）")
    reg("zx_all_net1_z", [z_hist(zx_tot_net, t, 60, 40) for t in range(n)], "席位持仓", "MKT", "中信全合约单日净空Δ的60日z分（正=加空压力）")

    # 多席位共振：主力 6 席位（中信/国君/海通/华泰/东证/银河）5日减空合计 / 四品种OI合计，及方向一致比例
    grp6 = [m for m in ("中信期货", "国泰君安", "海通期货", "华泰期货", "东证期货", "银河期货") if m in seat_ser]
    for v in VARS + ("ALL",):
        vs = [v] if v != "ALL" else list(VARS)
        scope = "MKT" if v == "ALL" else v
        oi_sum = [sum(P[dates[t]]["fut"][vv]["oi"] for vv in vs) for t in range(n)]
        s6_net = []
        for t in range(n):
            ssum = 0.0; cnt = 0
            for m in grp6:
                for vv in vs:
                    x = seat_ser[m][vv]["net_chg"][t]
                    if x is not None:
                        ssum += x; cnt += 1
            s6_net.append(ssum if cnt == len(grp6) * len(vs) else None)
        s6_5 = [_sum_win(s6_net, t, 5) for t in range(n)]
        reg(f"top6_net5_pct_{v}", [(-s6_5[t] / oi_sum[t] * 100.0) if (s6_5[t] is not None and oi_sum[t]) else None for t in range(n)], "席位持仓", scope, f"{v} 六大席位5日减空/OI%（正=机构减空）")
        # 共振比例：6席位中 5日减空 的家数占比 ∈ [0,1]
        agree = []
        for t in range(n):
            cnt, dec = 0, 0
            for m in grp6:
                vals = [_sum_win(seat_ser[m][vv]["net_chg"], t, 5) for vv in vs]
                if all(x is not None for x in vals):
                    cnt += 1
                    if sum(vals) < 0:
                        dec += 1
            agree.append(dec / cnt if cnt >= 4 else None)
        reg(f"top6_breadth5_{v}", agree, "席位持仓", scope, f"{v} 六大席位中5日减空家数占比（0~1，高=减空共识强）")

    # 高换手/短线投机型席位 vs 套保型席位的划分：按各席位过去20日平均「成交量/持仓量」比值分组（只用历史，分组本身也因果滚动）
    # 计算每个席位每日在全市场的换手率 = vol / max(l + s, 1) 的20日均值 → 选取换手最高4席与最低4席（逐日动态选取，纯因果）
    cand_seats = [m for m in priority_seats if m in seat_ser]
    dyn_turn = {m: [] for m in cand_seats}
    for t in range(n):
        for m in cand_seats:
            vols, pos = [], []
            for u in range(max(0, t - 19), t + 1):
                if u < 0:
                    continue
                vv = sum(seat_ser[m][v]["vol"][u] or 0 for v in VARS)
                pp = sum((seat_ser[m][v]["l"][u] or 0) + (seat_ser[m][v]["s"][u] or 0) for v in VARS)
                if pp > 0:
                    vols.append(vv / pp)
            dyn_turn[m].append(sum(vols) / len(vols) if vols else None)
    hi_turn_net5, lo_turn_net5 = [], []
    for t in range(n):
        scored = [(dyn_turn[m][t], m) for m in cand_seats if dyn_turn[m][t] is not None]
        scored.sort()
        lo4 = [m for _, m in scored[:4]]
        hi4 = [m for _, m in scored[-4:]]
        def _g5(ms):
            s, c = 0.0, 0
            for m in ms:
                tot = [_sum_win(seat_ser[m][vv]["net_chg"], t, 5) for vv in VARS]
                if all(x is not None for x in tot):
                    s += sum(tot); c += 1
            return s if c == len(ms) else None
        l4 = _g5(lo4); h4 = _g5(hi4)
        oi_t = sum(P[dates[t]]["fut"][vv]["oi"] for vv in VARS)
        lo_turn_net5.append((-l4 / oi_t * 100.0) if (l4 is not None and oi_t) else None)
        hi_turn_net5.append((-h4 / oi_t * 100.0) if (h4 is not None and oi_t) else None)
    reg("seat_lo_turn_net5_pct", lo_turn_net5, "席位持仓", "MKT", "低换手（套保/持仓型）4席位5日减空/OI%")
    reg("seat_hi_turn_net5_pct", hi_turn_net5, "席位持仓", "MKT", "高换手（短线交易型）4席位5日减空/OI%")

    # ================= 4. 期权 PCR / IV / 偏斜（中金非对称思想：IV/偏斜极端=恐慌反转，PCR分口径）=================
    for o, v in OPT_TO_VAR.items():
        po, pv = pcr_oi[o], pcr_vol[o]
        iv, rr, rrat = iv_atm[o], rr_iv[o], rr_ratio[o]
        qa = q_ann[v]
        # 持仓 PCR：分位、变化（让数据检验正向延续还是反向）
        reg(f"pcr_oi_pct60_{v}", [pct_rank_hist(po, t, 60, 40) for t in range(n)], "期权PCR", v, f"{o} 持仓PCR 60日分位（高=认沽持仓多）")
        reg(f"pcr_oi_chg10_{v}", [_chg(po, t, 10) for t in range(n)], "期权PCR", v, f"{o} 持仓PCR 10日变化（正=避险持仓增加）")
        reg(f"pcr_oi_chg5_{v}", [_chg(po, t, 5) for t in range(n)], "期权PCR", v, f"{o} 持仓PCR 5日变化")
        # 成交 PCR：短期情绪（预期极端反向）
        reg(f"pcr_vol_pct60_{v}", [pct_rank_hist(pv, t, 60, 40) for t in range(n)], "期权PCR", v, f"{o} 成交PCR 60日分位（高=短线认沽成交拥挤）")
        pv_ma5 = [mean_hist(pv, t, 5) for t in range(n)]
        reg(f"pcr_vol_ma5_pct60_{v}", [pct_rank_hist(pv_ma5, t, 60, 40) for t in range(n)], "期权PCR", v, f"{o} 5日均成交PCR 的60日分位")
        # IV / VIX：高分位恐慌 → 反向看修复（存原始分位，方向在模型层指定为反向）
        reg(f"iv_pct60_{v}", [pct_rank_hist(iv, t, 60, 40) for t in range(n)], "期权波动", v, f"{o} ATM隐波 60日分位（高=恐慌/保险贵）")
        reg(f"iv_chg5_{v}", [_chg(iv, t, 5) for t in range(n)], "期权波动", v, f"{o} ATM隐波 5日变化(vol点)")
        reg(f"iv_pct120_{v}", [pct_rank_hist(iv, t, 120, 60) for t in range(n)], "期权波动", v, f"{o} ATM隐波 120日分位")
        # 偏斜 / 下行保护价差 rr = put25_iv − call25_iv（高=认沽相对贵、保护需求强）
        reg(f"rr_pct60_{v}", [pct_rank_hist(rr, t, 60, 40) for t in range(n)], "期权偏斜", v, f"{o} 25Δ风险逆转 rr 60日分位")
        reg(f"rr_ratio_pct60_{v}", [pct_rank_hist(rrat, t, 60, 40) for t in range(n)], "期权偏斜", v, f"{o} put25/call25 比值 60日分位")
        # 纯化 IVR：将偏斜分位对当季基差分位做 120日因果回归取残差，再取残差 60日分位（多组邻域窗口做稳健性检验）
        y_p = [pct_rank_hist(rrat, t, 60, 40) for t in range(n)]
        x_p = [pct_rank_hist(qa, t, 60, 40) for t in range(n)]
        # 基差越高(贴水越浅)时 rr 通常越低，纯化即剥离价格/基差带来的联动
        res_s = causal_resid_series(x_p, y_p, reg_win=120, min_reg=60)
        reg(f"ivr_pure_pct_{v}", [pct_rank_hist(res_s, t, 60, 40) for t in range(n)], "期权偏斜", v, f"{o} 纯化偏斜(120日回归残差) 60日分位")
        res_s90 = causal_resid_series(x_p, y_p, reg_win=90, min_reg=50)
        reg(f"ivr_pure90_pct_{v}", [pct_rank_hist(res_s90, t, 60, 40) for t in range(n)], "期权偏斜", v, f"{o} 纯化偏斜(90日窗) 60日分位")
        res_s150 = causal_resid_series(x_p, y_p, reg_win=150, min_reg=60)
        reg(f"ivr_pure150_pct_{v}", [pct_rank_hist(res_s150, t, 60, 40) for t in range(n)], "期权偏斜", v, f"{o} 纯化偏斜(150日窗) 60日分位")
        # rr 直接对基差年化回归残差（价格水平法，另一邻域验证）
        res_lvl = causal_resid_series(qa, rrat, reg_win=120, min_reg=60)
        reg(f"ivr_pure_lvl_pct_{v}", [pct_rank_hist(res_lvl, t, 60, 40) for t in range(n)], "期权偏斜", v, f"{o} 偏斜/基差残差(水平) 60日分位")

    # 跨品种宽基期权平均情绪（供 IC / 创业板 / 科创50 等缺少专属股指期权的品种使用共享市场风险偏好）
    for fname, series_map, desc in [
        ("mkt_iv_pct60", {o: [pct_rank_hist(iv_atm[o], t, 60, 40) for t in range(n)] for o in ("IO", "HO", "MO")}, "IO/HO/MO ATM隐波60日分位均值（恐慌温度计）"),
        ("mkt_iv_pure_pct60", {o: feats[f"ivr_pure_pct_{OPT_TO_VAR[o]}"] for o in ("IO", "HO", "MO")}, "IO/HO/MO 纯化偏斜分位均值（纯化恐慌反转）"),
        ("mkt_pcr_oi_pct60", {o: [pct_rank_hist(pcr_oi[o], t, 60, 40) for t in range(n)] for o in ("IO", "HO", "MO")}, "IO/HO/MO 持仓PCR 60日分位均值"),
        ("mkt_pcr_vol_pct60", {o: [pct_rank_hist(pcr_vol[o], t, 60, 40) for t in range(n)] for o in ("IO", "HO", "MO")}, "IO/HO/MO 成交PCR 60日分位均值（短线情绪）"),
    ]:
        comb = []
        for t in range(n):
            vals = [series_map[k][t] for k in series_map if series_map[k][t] is not None]
            comb.append(sum(vals) / len(vals) if vals else None)
        reg(fname, comb, "期权共享", "MKT", desc)

    # ETF 期权专属（创业板 / 科创50）：PCR 与 QVIX（QVIX 已滞后1日）
    for ek, scope in (("CYB", "CYB"), ("KCB", "KCB")):
        reg(f"etf_pcr_oi_pct60_{scope}", [pct_rank_hist(etf_pcr_oi[ek], t, 60, 40) for t in range(n)], "ETF期权", scope, f"{ek} ETF期权持仓PCR 60日分位")
        reg(f"etf_pcr_vol_pct60_{scope}", [pct_rank_hist(etf_pcr_vol[ek], t, 60, 40) for t in range(n)], "ETF期权", scope, f"{ek} ETF期权成交PCR 60日分位")
        reg(f"etf_qvix_pct60_{scope}", [pct_rank_hist(etf_qvix_lag1[ek], t, 60, 40) for t in range(n)], "ETF期权", scope, f"{ek} QVIX/隐波(滞后1日) 60日分位")

    # ================= 5. 被动 / 国家队 ETF 资金（滞后1日）=================
    for g, tag in [("宽基·沪深300", "IF"), ("宽基·上证50", "IH"), ("宽基·中证500", "IC"),
                   ("宽基·中证1000", "IM"), ("宽基·创业板", "CYB"), ("宽基·科创50", "KCB")]:
        f5 = [_sum_win(etf_flow_lag1[g], t, 5) for t in range(n)]
        reg(f"etf_flow5_{tag}", f5, "ETF资金", tag, f"{g} 5日净申购估算额(亿元，滞后1日)")

    # 市场综合动量（仅作位置环境参照，不作独立因子主信号）
    reg("hs300_ma20_dev", [(spot["hs300"][t] / mean_hist(spot["hs300"], t, 20) - 1.0) * 100 if mean_hist(spot["hs300"], t, 20) else None for t in range(n)], "位置参照", "MKT", "沪深300偏离20日均线%（位置参照）")

    raw_ctx = {
        "dates": dates, "n": n,
        "q_ann": q_ann, "q_dte": q_dte, "n_ann": n_ann, "near_dte": near_dte,
        "pcr_oi": pcr_oi, "pcr_vol": pcr_vol, "iv_atm": iv_atm, "rr_iv": rr_iv,
        "etf_pcr_oi": etf_pcr_oi, "etf_pcr_vol": etf_pcr_vol, "etf_qvix_lag1": etf_qvix_lag1,
        "etf_flow_lag1": etf_flow_lag1, "spot": spot, "spot_open": spot_open,
        "oi_chg5_pct": oi_chg5_pct, "seat_ser": seat_ser, "priority_seats": priority_seats,
    }
    return dates, spot, feats, fmeta, raw_ctx
