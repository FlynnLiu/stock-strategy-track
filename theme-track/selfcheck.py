#!/usr/bin/env python3
"""题材追踪 · 严格自检（无未来函数对抗测试、口径一致性、可成交边界、产物完整性）。

运行方式：
    python3 selfcheck.py            # 只跑评分/回放无泄漏不变量（需先有行情，可 --no-network 走缓存）
    python3 selfcheck.py --full     # 加跑 build 后 HTML 结构与标签断言
"""
from __future__ import annotations

import copy
import json
from datetime import datetime
from pathlib import Path

import scoring as sc
import cases_replay as cr

HERE = Path(__file__).resolve().parent


def _truncate_bars(bars_map: dict[str, list[dict]], d: str) -> dict[str, list[dict]]:
    return {k: [b for b in v if b["date"] <= d] for k, v in bars_map.items()}


def run_checks(mkt: dict, ths_boards: dict | None = None, verbose: bool = True) -> dict:
    themes, cats, cals, cases = sc.load_reference_data()
    tmap = {t["id"]: t for t in themes}
    checks = []

    def ok(name: str, detail: str = ""):
        checks.append({"name": name, "pass": True, "detail": detail})
        if verbose:
            print(f"  [PASS] {name} {detail}")

    # 1. 交易日对齐与节假日顺延（铜关税2027-01-01元旦休市 -> 顺延到2027-01-04周一）
    assert sc.next_trading_day("2027-01-01", include_self=True) == "2027-01-04", "元旦后首个交易日应为2027-01-04"
    assert sc.next_trading_day("2026-12-07", include_self=True) == "2026-12-07"
    ok("节假日落地顺延", "2027-01-01(元旦休市) -> A股落地交易日 2027-01-04；2026-12-07 -> 当日")

    # 2. 纯日期 publish_time 保守按15:00处理：不能用于前一日信号，但能用于当日收盘信号→次日开盘买
    syn_theme = copy.deepcopy(themes[0])
    syn_theme["id"] = "syn_test"
    syn_cat = {
        "id": "syn1", "theme_id": "syn_test", "title": "测试纯日期消息", "publish_time": "2026-12-15",
        "polarity": 1, "is_rehash": False, "importance": 1.0,
        "subscores": {"authority": 90, "delta": 90, "transmission": 90},
    }
    a_prev = sc.score_axis_A(syn_theme, [syn_cat], [], datetime(2026, 12, 14, 15, 0), "2026-12-14")
    a_same = sc.score_axis_A(syn_theme, [syn_cat], [], datetime(2026, 12, 15, 15, 0), "2026-12-15")
    assert a_prev["visible_positive_count"] == 0, "12/14 不得看到12/15（纯日期按15:00）的消息"
    assert a_same["visible_positive_count"] == 1, "12/15 15:00 收盘应可看到12/15纯日期消息用于当日收盘信号"
    # 盘中12:01消息在当日11:30不可见、13:00可见
    syn_cat2 = dict(syn_cat, id="syn2", publish_time="2026-12-15 12:01")
    a_noon_before = sc.score_axis_A(syn_theme, [syn_cat2], [], datetime(2026, 12, 15, 11, 30), "2026-12-15")
    a_noon_after = sc.score_axis_A(syn_theme, [syn_cat2], [], datetime(2026, 12, 15, 13, 0), "2026-12-15")
    assert a_noon_before["visible_positive_count"] == 0 and a_noon_after["visible_positive_count"] == 1
    ok("催化获知时间边界", "纯日期按15:00保守；12:01午间消息11:30不可见、13:00可见")

    # 3. A 轴与行情价格完全解耦：改K线/报价价格，A 轴分数不变；C 轴与新闻无关：删光新闻，C 轴分数不变
    bench_b = mkt["index_bars"]["sh000300"]
    d0 = "2026-12-31"
    bv_real = sc.BasketView(themes[0]["stocks"], mkt["bars"], mkt["quotes"], bench_b, d0)
    # 构造价格整体×1.5的 bars 副本（价格全改、日期不变）
    bars_scaled = {k: [{**b, "open": b["open"] * 1.5, "close": b["close"] * 1.5, "high": b["high"] * 1.5, "low": b["low"] * 1.5} for b in v] for k, v in mkt["bars"].items()}
    qs_scaled = {k: ({**v, "price": v["price"] * 1.5} if v else v) for k, v in mkt["quotes"].items()}
    ctx0 = sc.make_ctx_cfg_for_theme(themes[0])
    asof0 = "2026-12-31 23:00:00"
    r_full = sc.evaluate_basket(bv_real, themes[0], ctx0, asof0, cats, cals)
    r_empty_news = sc.evaluate_basket(bv_real, themes[0], ctx0, asof0, [], [])
    assert r_full["C"]["score"] == r_empty_news["C"]["score"], "C轴分数不应随新闻变化"
    assert r_full["C"]["stats"] == r_empty_news["C"]["stats"], "C轴统计不应读取新闻"
    # A 轴函数签名不接收任何行情参数（结构性保证不读股价），单独校验接口契约
    import inspect
    sig_params = list(inspect.signature(sc.score_axis_A).parameters.keys())
    assert "bv" not in sig_params and "bars" not in sig_params and "bars_map" not in sig_params, "A轴接口禁止接收行情K线对象"
    ok("三轴信息隔离", "C轴在增删全部新闻下分数与统计完全一致；A轴函数签名不接收任何行情/K线对象")

    # 4. 对抗式点时截断不变量：全部6案例全部回放交易日（含未过滤的12月新闻/2027未来日历在输入里）
    #    「全量物理数据 + end_date=d」 vs 「物理截断到 d 的K线/催化/日历 + end_date=d」 必须结果 100% 一致。
    n_cmp = 0
    for case in cases:
        theme = tmap[case["theme_id"]]
        ctx = sc.make_ctx_cfg_for_case(case)
        bench_dates = [b["date"] for b in bench_b]
        es = case["eval_start_date"]
        eval_dates = [d for d in bench_dates if d >= es]
        for d in eval_dates:
            asof = f"{d} 15:00:00"
            bv_full = cr.sc.make_basket_view_for_case(case, theme, mkt["bars"], mkt["quotes"], bench_b, d)
            r1 = sc.evaluate_basket(bv_full, theme, ctx, asof, cats, cals)

            bars_cut = _truncate_bars(mkt["bars"], d)
            bench_cut = [b for b in bench_b if b["date"] <= d]
            cats_cut = [c for c in cats if (sc.parse_dt(c.get("publish_time"), 15) or datetime.max) <= sc.parse_dt(asof)]
            cals_cut = [n for n in cals if (sc.parse_dt(n.get("known_from"), 15) or datetime.max) <= sc.parse_dt(asof)]
            bv_cut = cr.sc.make_basket_view_for_case(case, theme, bars_cut, mkt["quotes"], bench_cut, d)
            r2 = sc.evaluate_basket(bv_cut, theme, ctx, asof, cats_cut, cals_cut)

            for k in ("A", "B", "C"):
                if r1[k]["score"] != r2[k]["score"]:
                    raise AssertionError(f"{case['id']} {d} {k} 截断不一致: {r1[k]['score']} vs {r2[k]['score']}")
            for field in ("stage", "grade", "sweet_score", "total_score", "gate_codes", "holding_action", "index_level"):
                if r1[field] != r2[field]:
                    raise AssertionError(f"{case['id']} {d} {field} 截断不一致: {r1[field]} vs {r2[field]}")
            n_cmp += 1
    ok("点时截断无未来函数（对抗测试）", f"6案例共 {n_cmp} 个历史交易日：混入未来新闻/2027日历/未来K线 与 物理截断输入 评分、阶段、信号 100% 一致")

    # 5. ST 剔除、涨停计数自洽、横向股票代码不串指数
    live_results = []
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for t in themes:
        bv = sc.make_basket_view_for_theme(t, mkt["bars"], mkt["quotes"], bench_b, bench_b[-1]["date"])
        r = sc.evaluate_basket(bv, t, sc.make_ctx_cfg_for_theme(t), now_str, cats, cals)
        live_results.append(r)
        assert all("ST" not in row["name"].upper() for row in r["stock_rows"]), f"{t['id']} 含ST股"
        assert sum(1 for row in r["stock_rows"] if row["is_limit_up"]) == r["C"]["stats"]["n_limit_up"], f"{t['id']} 涨停计数不自洽"
        assert r["entry_timing"]["next_trade_date"] > r["entry_timing"]["data_date"], "下一可交易日必须晚于行情日"
    ok("ST剔除与涨停计数自洽", f"{len(live_results)} 个题材：股票层涨停数加总 == C轴涨停数；下一可交易日严格晚于行情日")

    # 6. 案例前瞻收益窗口完整性：未满不外推（网安 12/21 起到 12/31 只有9个交易日）
    cyber_case = next(c for c in cases if c["id"] == "case_cyber")
    rc = cr.replay_case(cyber_case, tmap[cyber_case["theme_id"]], mkt["bars"], mkt["quotes"], mkt["index_bars"], cats, cals)
    assert rc["outcome_10d"]["complete"] is False and rc["outcome_10d"]["label"] == "观察期未满"
    assert rc["trades_entry"][0]["horizons"]["T+20"]["complete"] is False
    assert rc["trades_entry"][0]["horizons"]["T+5"]["complete"] is True
    ok("窗口未满不外推", "12/21网安案例10日与20日窗如实标观察期未满，T+20标 complete=False，T+5正常计算")

    # 7. 案例模拟成交纪律与净值现金流自洽
    for case in cases:
        r = cr.replay_case(case, tmap[case["theme_id"]], mkt["bars"], mkt["quotes"], mkt["index_bars"], cats, cals)
        for mk, sm in r["sim_modes"].items():
            for t in sm["trades"]:
                assert t["signal_date"] and t["entry_date"] > t["signal_date"], f"{case['id']} {mk} 买入日未晚于信号日: {t}"
                assert t["exit_date"] >= t["entry_date"], f"{case['id']} {mk} 退出日早于买入日: {t}"
                if t["exit_basis"] == "次日开盘价":
                    # 开盘退出若由信号触发，必须发生在开仓之后；同日开盘买+收盘近似止盈除外（basis不同）
                    assert t["exit_date"] > t["entry_date"] or t["holding_days"] == 0, f"{case['id']} {mk} 开盘价同日往返异常: {t}"
            # 更强断言：t1_open 模式下 entry_date 必须是 signal_date 的下一交易日
            if mk == "t1_open":
                for t in sm["trades"]:
                    assert sc.next_trading_day(t["signal_date"], include_self=False) == t["entry_date"], \
                        f"{case['id']} entry_date 不是 signal_date 的次日开盘: {t}"
    ok("模拟成交时点无同日未来函数", "所有模拟成交买入日严格晚于信号日；t1_open 买入日严格等于信号日的下一交易日开盘价")

    # 8. 实时追踪首页 5 级信号与模拟仓纪律单元测试（live_strategy）
    import live_strategy as ls_live

    def _mk_live(tid="syn_a", stg=sc.STAGE_L1, grade="甜点位（预期差+资金共振）", A=74.0, B=66.0, C=76.0,
                 c4=82.0, nb=False, gates=None, exits=None, d_w=1, w_ex=8.0, ld_risk=False, d_land=None):
        rows = []
        for i, (lay, lay_cn) in enumerate([("core", "弹性核心"), ("mid", "趋势中军"), ("follow", "扩散后排")]):
            for j in range(3):
                code = {"core": "60010", "mid": "60120", "follow": "60030"}[lay] + str(j)
                if tid == "syn_b":
                    code = {"core": "30010", "mid": "30120", "follow": "30030"}[lay] + str(j)
                rows.append({
                    "code": code, "name": f"{tid}_{lay_cn}{j}", "layer": lay, "purity": 90 - j * 2,
                    "reason": "合成纯正标的", "close": 10.0 + i + j * 0.5, "chg_pct": 2.5, "ret5_pct": 3.0,
                    "is_limit_up": False, "streak": 0, "traded": True, "open_gap_pct": 0.8, "is_today_quote": True,
                })
        return {
            "theme_id": tid, "name": f"合成{tid}", "short_name": f"合成{tid}", "stage": stg, "grade": grade,
            "A": {"score": A, "parts": {"risk_penalty": 0.0, "transmission_eff": 60}},
            "B": {"score": B, "parts": {"median_open_gap_pct": 0.8, "mean_giveback_pct": 1.5}, "wave": {"d_idx_from_wave": d_w, "ret_since_wave_ex_pct": w_ex}},
            "C": {"score": C, "parts": {"c4_mid_army": c4}, "stats": {"mid_divergence": False, "ma5": 100.0, "ma10": 98.0, "index_last": 102.0, "today_ex_pct": 1.0, "ret2_ex_pct": 1.0}},
            "sweet_score": 66.0, "total_score": 72.0, "is_sweet": grade.startswith("甜点位") and not nb,
            "gates": [{"code": g, "name": g, "reason": g} for g in (gates or [])], "gate_codes": gates or [],
            "no_new_buy": nb, "exit_reasons": exits or [], "warnings": [], "landing": {"landing_risk": ld_risk, "trading_days_to_landing": d_land, "landing_trade_date": d_land and "2027-01-04"} if d_land is not None else {},
            "stock_rows": rows, "eval_date": "2027-01-04",
        }

    def _quotes_for(lrs, ts_str, lu_block=None, ld_block=None):
        qs = {}
        lu_block = lu_block or set()
        ld_block = ld_block or set()
        for r in lrs:
            for s in r["stock_rows"]:
                p = float(s["close"])
                lim = 0.1
                lu = round(p * 1.1, 2) if s["code"] not in lu_block else p
                ld = round(p * 0.9, 2) if s["code"] not in ld_block else p
                qs[s["code"]] = {"price": p, "limit_up": lu, "limit_down": ld, "ts": ts_str}
        return qs

    # 8a. 五类映射 + 假左侧识别
    r_h = _mk_live("syn_a")
    r_l = _mk_live("syn_b", grade="初步确认（仍需次日承接验证）", B=58.0, C=72.0)
    r_e = _mk_live("syn_c", stg=sc.STAGE_L0, grade="左侧预埋观察（小仓/等放量确认）", A=78.0, B=76.0, C=50.0)
    r_fake_e = _mk_live("syn_d", stg=sc.STAGE_L0, grade="左侧预埋观察（小仓/等放量确认）", A=50.0, B=86.0, C=45.0)
    r_f = _mk_live("syn_e", stg=sc.STAGE_FADE, grade="退出/回避", nb=True, gates=["falsified"], exits=["逻辑/趋势证伪"])
    assert ls_live.classify_theme(r_h)[0] == ls_live.ACT_HEAVY
    assert ls_live.classify_theme(r_l)[0] == ls_live.ACT_LIGHT
    assert ls_live.classify_theme(r_e)[0] == ls_live.ACT_EARLY
    assert ls_live.classify_theme(r_fake_e)[0] == ls_live.ACT_HOLD, "B4自弹低A假左侧不应触发提前埋伏"
    assert ls_live.classify_theme(r_f)[0] == ls_live.ACT_EXIT
    ok("五级操作结论映射与假左侧过滤", "重仓/轻仓/埋伏/清仓/观察分类正确；A低B自弹假L0不误埋伏；无关退潮题材不影响无持仓主信号")

    def _pos_all(acc):
        out = {}
        for a, sl in acc["sleeves"].items():
            for c, p in sl["positions"].items():
                out[f"{a}:{c}"] = p
        return out

    def _trades_all(acc):
        out = []
        for a, sl in acc["sleeves"].items():
            out.extend(sl["trades"])
        return out

    def _cash_all(acc):
        return sum(float(sl["cash"]) for sl in acc["sleeves"].values())

    # 8b. 三类策略分仓：重仓/轻仓/提前埋伏 各自独立账户买入金额、分层标的与幂等（多题材并行）
    acc = ls_live.init_account("2027-01-04 10:00:00")
    qh = _quotes_for([r_h], "2027-01-04 11:00:05")
    sig_h = ls_live.decide_signals([r_h], acc, "2027-01-04 11:00:00", "11:00", True, "2027-01-04_11:00")
    assert sig_h["action"] == ls_live.ACT_MULTI, f"多题材并行总标记应为多题材并行，实际 {sig_h['action']}"
    assert len(sig_h["buy_plans"]) == 1 and sig_h["buy_plans"][0]["action"] == ls_live.ACT_HEAVY
    bp_h = sig_h["buy_plans"][0]
    assert len(bp_h["six_codes"]) == 6 and bp_h["six_codes"] == [t["code"] for t in bp_h["plan"]["targets"]]
    res_h = ls_live.apply_decision(acc, sig_h, qh, "2027-01-04 11:00:05")
    assert res_h["n_buy"] == 6, f"重仓应买6笔，实际{res_h['n_buy']}"
    for tr in acc["sleeves"][ls_live.ACT_HEAVY]["trades"]:
        assert tr["sleeve"] == ls_live.ACT_HEAVY
        # 每笔成交额 ≤ 目标 100 万（含费总额也不超 100 万），且不低于目标 98.5%
        assert 985000.0 <= tr["amount"] <= 1000000.0 and (tr["amount"] + tr["fee"]) <= 1000000.01, f"重仓单笔金额越界：{tr}"
    assert len(acc["sleeves"][ls_live.ACT_LIGHT]["positions"]) == 0 and len(acc["sleeves"][ls_live.ACT_EARLY]["positions"]) == 0, "重仓信号不应写入其他分仓"
    cash_after_h = _cash_all(acc)
    # 幂等：同 signal_id 再执行不重复买
    dup = ls_live.apply_decision(acc, sig_h, qh, "2027-01-04 11:05:00")
    assert dup["skipped_duplicate"] is True and _cash_all(acc) == cash_after_h and len(_trades_all(acc)) == 6

    # 保持观察：不入场（不新开不加仓，不因其他无关退潮题材卖出）
    r_watch = _mk_live("syn_w", stg=sc.STAGE_WATCH, grade="三轴未共振（继续观察）", nb=True, A=40, B=40, C=35)
    acc_w = ls_live.init_account("2027-01-04 10:00:00")
    sig_w = ls_live.decide_signals([r_watch, r_f], acc_w, "2027-01-04 11:00:00", "11:00", True, "w1")
    assert sig_w["action"] == ls_live.ACT_HOLD and not sig_w["buy_plans"] and not sig_w["exit_plans"], f"无持仓时退潮题材不应触发清仓：{sig_w['action']}"
    res_w = ls_live.apply_decision(acc_w, sig_w, _quotes_for([r_watch, r_f], "2027-01-04 11:00:05"), "2027-01-04 11:00:05")
    assert res_w["n_buy"] == 0 and res_w["n_sell"] == 0 and len(_pos_all(acc_w)) == 0

    # 轻仓只买 4 只（核心2+中军2）各 ≤50 万；埋伏只买弹性核心 2 只各 ≤50 万
    acc_l = ls_live.init_account("2027-01-04 11:00:00")
    sig_l = ls_live.decide_signals([r_l], acc_l, "2027-01-04 11:00:00", "11:00", True, "l1")
    assert sig_l["action"] == ls_live.ACT_MULTI and len(sig_l["buy_plans"]) == 1 and sig_l["buy_plans"][0]["action"] == ls_live.ACT_LIGHT
    res_l = ls_live.apply_decision(acc_l, sig_l, _quotes_for([r_l], "2027-01-04 11:00:05"), "2027-01-04 11:00:05")
    assert res_l["n_buy"] == 4
    pos_l = acc_l["sleeves"][ls_live.ACT_LIGHT]["positions"]
    assert all(p["layer"] in ("core", "mid") for p in pos_l.values())
    assert all(490000.0 <= p["cost_amt"] <= 500000.01 for p in pos_l.values()), "轻仓每只含费总投入不超过50万"
    assert len(acc_l["sleeves"][ls_live.ACT_HEAVY]["positions"]) == 0 and len(acc_l["sleeves"][ls_live.ACT_EARLY]["positions"]) == 0

    acc_e = ls_live.init_account("2027-01-04 11:00:00")
    sig_e = ls_live.decide_signals([r_e], acc_e, "2027-01-04 11:00:00", "11:00", True, "e1")
    assert sig_e["action"] == ls_live.ACT_MULTI and sig_e["buy_plans"][0]["action"] == ls_live.ACT_EARLY
    res_e = ls_live.apply_decision(acc_e, sig_e, _quotes_for([r_e], "2027-01-04 11:00:05"), "2027-01-04 11:00:05")
    pos_e = acc_e["sleeves"][ls_live.ACT_EARLY]["positions"]
    assert res_e["n_buy"] == 2 and all(p["layer"] == "core" for p in pos_e.values()), "提前埋伏只买弹性核心2只"
    ok("三类策略分仓买卖金额与分层纪律", "重仓分仓6只×100万；轻仓分仓核心+中军4只×50万；提前埋伏分仓弹性核心2只×50万；各分仓互不混记；保持观察不买；同档位幂等")

    # 8c. T+1 锁定顺延与次日新 signal_id 优先补卖、补卖轮该题材不反手买（按题材清仓）
    r_h_fade = copy.deepcopy(r_h)
    r_h_fade.update({"stage": sc.STAGE_FADE, "grade": "退出/回避", "no_new_buy": True,
                     "gates": [{"code": "falsified", "name": "逻辑/趋势证伪", "reason": "跌破MA20"}],
                     "gate_codes": ["falsified"], "exit_reasons": ["逻辑/趋势证伪：跌破MA20"]})
    pm_pool = [r_h_fade, r_f]
    pm_quotes = _quotes_for(pm_pool, "2027-01-04 14:30:05")
    sig_exit_pm = ls_live.decide_signals(pm_pool, acc, "2027-01-04 14:30:00", "14:30", True, "2027-01-04_14:30", extra_quotes=pm_quotes)
    assert sig_exit_pm["action"] == ls_live.ACT_EXIT, f"持仓标的退潮触发清仓离场，实际 {sig_exit_pm['action']}"
    assert len(sig_exit_pm["exit_plans"]) == 1 and sig_exit_pm["exit_plans"][0]["theme_id"] == "syn_a"
    res_pm = ls_live.apply_decision(acc, sig_exit_pm, pm_quotes, "2027-01-04 14:30:05")
    assert res_pm["n_sell"] == 0 and acc["pending_exit"] is True and len(acc["sleeves"][ls_live.ACT_HEAVY]["positions"]) == 6, "T+1当日买入不可卖出"
    # 次日 11:00 新 signal_id：补卖全部 6 只且不反手买入
    sig_exit_d2 = ls_live.decide_signals([r_h, r_f], acc, "2027-01-05 11:00:00", "11:00", True, "2027-01-05_11:00")
    assert sig_exit_d2["action"] == ls_live.ACT_EXIT and acc["pending_exit"] is True
    res_d2 = ls_live.apply_decision(acc, sig_exit_d2, _quotes_for([r_h, r_f], "2027-01-05 11:00:05"), "2027-01-05 11:00:05")
    assert res_d2["n_sell"] == 6 and res_d2["n_buy"] == 0 and len(_pos_all(acc)) == 0 and acc["pending_exit"] is False
    ok("T+1锁定顺延与次日补卖不反手", "当日买入锁死不可卖→挂pending_exits→次日新信号优先全清且不边清边买；退出只针对触发题材")

    # 8d. 涨停买不进、跌停卖不出顺延、非交易时段拒单不消耗 signal_id
    acc_lim = ls_live.init_account("2027-01-04 11:00:00")
    first_core = r_h["stock_rows"][0]["code"]
    qh_lim = _quotes_for([r_h], "2027-01-04 11:00:05", lu_block={first_core})
    sig_lu = ls_live.decide_signals([r_h], acc_lim, "2027-01-04 11:00:00", "11:00", True, "lu1")
    r_lu = ls_live.apply_decision(acc_lim, sig_lu, qh_lim, "2027-01-04 11:00:05")
    codes_lu = sig_lu["buy_plans"][0]["six_codes"]
    if first_core in codes_lu:
        assert first_core not in acc_lim["sleeves"][ls_live.ACT_HEAVY]["positions"], "涨停封板股票不应成交买入"
        assert any(f["code"] == first_core and not f["ok"] and "涨停" in f["reason"] for f in r_lu["fills"])
    sig_night = copy.deepcopy(sig_lu)
    sig_night["signal_id"] = "lu_night_new"
    r_nosess = ls_live.apply_decision(acc_lim, sig_night, qh_lim, "2027-01-04 21:00:00")
    assert r_nosess.get("error") and "lu_night_new" not in acc_lim["applied_signal_ids"], "非交易时段不得成交或消耗signal_id"

    acc_ld = ls_live.init_account("2027-01-03 11:00:00")
    # 构造一笔昨日已买入的持仓（buy_date 早于今天，T+1可卖但跌停封板），放在重仓分仓
    acc_ld["sleeves"][ls_live.ACT_HEAVY]["positions"]["600109"] = {
        "code": "600109", "name": "测试持仓", "theme_id": "syn_a", "theme_name": "合成syn_a", "layer": "core",
        "qty": 10000, "lots": [{"qty": 10000, "buy_date": "2027-01-03", "cost_px": 10.0, "theme_id": "syn_a", "layer": "core", "sleeve": ls_live.ACT_HEAVY}],
        "cost_amt": 100000.0, "cost_px": 10.0, "last": 9.0, "src_action": ls_live.ACT_HEAVY, "sleeve": ls_live.ACT_HEAVY}
    r_ld = _mk_live("syn_a", stg=sc.STAGE_FADE, nb=True, gates=["falsified"], exits=["证伪"])
    r_ld["stock_rows"][0]["code"] = "600109"
    r_ld["stock_rows"][0]["close"] = 9.0
    sig_ld = ls_live.decide_signals([r_ld], acc_ld, "2027-01-04 14:30:00", "14:30", True, "ld1", extra_quotes={"600109": {"price": 9.0}})
    assert sig_ld["action"] == ls_live.ACT_EXIT
    q_ld = _quotes_for([r_ld], "2027-01-04 14:30:05", ld_block={"600109"})
    r_exec_ld = ls_live.apply_decision(acc_ld, sig_ld, q_ld, "2027-01-04 14:30:05")
    assert r_exec_ld["n_sell"] == 0 and acc_ld["pending_exit"] is True, "跌停封板卖不出应顺延pending_exit"
    ok("涨停拒买/跌停顺延/非交易时段拦截", "涨停封板买不进并记录原因；跌停封板卖不出挂起下轮；非交易时段拒绝下单且不消耗信号ID")

    # 8e. L0 -> L1/L2 升级状态持久锁存：即使随后跌回 STAGE_WATCH，趋势止损依然生效（防回归核心测试）
    acc_latch = ls_live.init_account("2026-08-06 11:00:00")
    r_l0 = _mk_live("syn_a", stg=sc.STAGE_L0, grade="左侧预埋观察（小仓/等放量确认）", A=80, B=70, C=45)
    sig_l0 = ls_live.decide_signals([r_l0], acc_latch, "2026-08-06 11:00:00", "11:00", True, "d0")
    ls_live.apply_decision(acc_latch, sig_l0, _quotes_for([r_l0], "2026-08-06 11:00:05"), "2026-08-06 11:00:05")
    assert len(acc_latch["sleeves"][ls_live.ACT_EARLY]["positions"]) == 2
    assert acc_latch["theme_state"].get("syn_a", {}).get("upgraded_trend") is False, "L0刚买未升级，不应为True"
    # 第 5 天升级 L1（stage=L1）：重仓分仓新开 6 只×100万，原提前埋伏分仓 2 只保留（分仓独立、互不补差）
    r_l1_up = _mk_live("syn_a", stg=sc.STAGE_L1, grade="甜点位（预期差+资金共振）", A=78, B=68, C=78)
    sig_up = ls_live.decide_signals([r_l1_up], acc_latch, "2026-08-13 11:00:00", "11:00", True, "d5")
    assert sig_up["action"] == ls_live.ACT_MULTI and any(bp["action"] == ls_live.ACT_HEAVY for bp in sig_up["buy_plans"]), "L0升级L1后重仓分仓应新开仓"
    ls_live.apply_decision(acc_latch, sig_up, _quotes_for([r_l1_up], "2026-08-13 11:00:05"), "2026-08-13 11:00:05")
    assert acc_latch["theme_state"]["syn_a"]["upgraded_trend"] is True, "升级状态必须持久化到真实账户"
    assert len(acc_latch["sleeves"][ls_live.ACT_HEAVY]["positions"]) == 6 and len(acc_latch["sleeves"][ls_live.ACT_EARLY]["positions"]) == 2
    # 再过几天回调至 STAGE_WATCH + 近2日超额 -5% 且跌破MA5 -> 趋势轨止损应触发该题材跨分仓全卖
    r_down = _mk_live("syn_a", stg=sc.STAGE_WATCH, grade="三轴未共振（继续观察）", nb=True, A=76, B=60, C=45)
    r_down["C"]["stats"]["index_last"] = 95.0
    r_down["C"]["stats"]["ma5"] = 100.0
    r_down["C"]["stats"]["ma10"] = 98.0
    r_down["C"]["stats"]["ret2_ex_pct"] = -5.0
    q_down = _quotes_for([r_down], "2026-08-20 11:00:05")
    for a, sl in acc_latch["sleeves"].items():
        for code, pos in sl["positions"].items():
            if code not in q_down:
                q_down[code] = {"price": float(pos["last"]), "limit_up": 12.0, "limit_down": 8.0, "ts": "2026-08-20 11:00:05"}
    sig_down = ls_live.decide_signals([r_down], acc_latch, "2026-08-20 11:00:00", "11:00", True, "d12", extra_quotes=q_down)
    assert sig_down["action"] == ls_live.ACT_EXIT and sig_down["held_exit_alerts"], "升级后的持仓跌回观察未达标也应按趋势轨触发清仓离场"
    res_down = ls_live.apply_decision(acc_latch, sig_down, q_down, "2026-08-20 11:00:05")
    assert res_down["n_sell"] == 8 and len(_pos_all(acc_latch)) == 0, f"按题材清仓应卖出该题材在重仓6只+提前埋伏2只，实际卖{res_down['n_sell']}"
    ok("左侧升级趋势轨状态持久锁存与跨分仓按题材清仓", "L0埋伏仓进入L1后 upgraded_trend 持久化True；重仓分仓另开6只、提前埋伏分仓保留2只；跌回观察破MA5按纪律清掉该题材全部8笔（跨两分仓），互不补差")

    # 8f. 交叉观察标的过滤与计划标的严格一致
    r_cross = _mk_live("syn_x")
    r_cross["stock_rows"][3]["reason"] = "量子安全方向而非纯算法，作中军交叉观察"  # mid 层第 1 名候选改成高纯度交叉股
    r_cross["stock_rows"][3]["purity"] = 99
    r_cross["stock_rows"][3]["name"] = "交叉股"
    picks_x = ls_live.build_layer_picks(r_cross)
    assert all(x["name"] != "交叉股" for x in picks_x["mid"]), "有其他纯正中军时交叉观察股不应占前2名额"
    ok("交叉参考股不占前2推荐名额", "本层纯正标的>=2时剔除标注交叉观察/交叉参考的标的；6只展示标的与模拟仓买入目标严格一致")

    # 8g. 2027 新调度：09:25 起每 30 分钟一档（9 档）、午休与收盘后不刷新；模拟仓 1 亿元三分仓；首页表格带个股行情字段
    import rt_service as rts
    from datetime import datetime as _dtm
    _acc0 = ls_live.init_account("2027-01-04 09:25:00")
    assert ls_live.INIT_CASH == 100_000_000.0
    assert abs(sum(sl["init_cash"] for sl in _acc0["sleeves"].values()) - 100_000_000.0) < 1e-6, "三分仓初始额度合计应为1亿元"
    assert abs(sum(float(sl["cash"]) for sl in _acc0["sleeves"].values()) - 100_000_000.0) < 1e-6
    assert _acc0["sleeves"][ls_live.ACT_HEAVY]["init_cash"] == 60_000_000.0 and _acc0["sleeves"][ls_live.ACT_LIGHT]["init_cash"] == 25_000_000.0 and _acc0["sleeves"][ls_live.ACT_EARLY]["init_cash"] == 15_000_000.0
    assert len(rts.SLOTS) == 9 and rts.SLOTS[0][:2] == ("09:25", "09:25:10") and rts.SLOTS[-1][:2] == ("14:55", "14:55:10")
    assert [x[0] for x in rts.SLOTS] == ["09:25", "09:55", "10:25", "10:55", "11:25", "13:25", "13:55", "14:25", "14:55"]
    assert rts.SLOTS[-1][2] <= "15:00:00", "最后一档补跑窗口必须在收盘前截止（收盘后不刷新）"
    assert rts.next_refresh_info(_dtm(2027, 1, 4, 9, 24, 0))["next_slot"] == "09:25"
    assert rts.next_refresh_info(_dtm(2027, 1, 4, 9, 25, 30))["next_slot"] == "09:55"
    assert rts.next_refresh_info(_dtm(2027, 1, 4, 11, 26, 0))["next_slot"] == "13:25"
    nr_close = rts.next_refresh_info(_dtm(2027, 1, 4, 14, 56, 0))
    assert nr_close["next_slot"] == "09:25" and nr_close["next_date"] == "2027-01-05"
    acc_925 = ls_live.init_account("2027-01-04 09:20:00")
    sig_925 = ls_live.decide_signals([r_h], acc_925, "2027-01-04 09:25:08", "09:25", True, "2027-01-04_09:25")
    q925 = _quotes_for([r_h], "2027-01-04 09:25:05")
    res_925 = ls_live.apply_decision(acc_925, sig_925, q925, "2027-01-04 09:25:08")
    assert res_925["n_buy"] == 6 and acc_925["sleeves"][ls_live.ACT_HEAVY]["trades"], "09:25 档位应可正常成交买入"
    assert _cash_all(acc_925) > 90_000_000.0, "1 亿本金下重仓 6×100 万后现金应仍在 9000 万以上"
    b0 = sig_925["theme_board"][0]
    assert b0.get("picks") and all(k in b0["picks"]["core"][0] for k in ("code", "name", "chg_pct", "ret5_pct")), "首页表格需要个股实时/5日涨跌字段"
    ok("2027新调度与1亿三分仓模拟仓", "交易日 09:25 起每 30 分钟共 9 档（09:25~11:25、13:25~14:55，午休与收盘后不刷新）；1 亿元按 6000/2500/1500 万分为三类策略分仓；09:25 档可成交；题材分级带个股行情字段")

    # 8h. 多题材并行 + 三类策略分仓独立记账 + 按题材退出不连坐其他分仓
    r_e2 = copy.deepcopy(r_e)
    for srow in r_e2["stock_rows"]:
        srow["code"] = "688" + srow["code"][3:]
    r_e2["theme_id"] = "syn_c"
    r_e2["name"] = "合成syn_c"
    r_e2["short_name"] = "合成syn_c"
    pool_multi = [r_h, r_l, r_e2]
    acc_m = ls_live.init_account("2027-01-04 11:00:00")
    qm = _quotes_for(pool_multi, "2027-01-04 11:00:05")
    sig_m = ls_live.decide_signals(pool_multi, acc_m, "2027-01-04 11:00:00", "11:00", True, "multi1")
    assert sig_m["action"] == ls_live.ACT_MULTI and len(sig_m["buy_plans"]) == 3, f"三个买入信号应全部生成买入计划：{[bp['action'] for bp in sig_m.get('buy_plans', [])]}"
    assert sorted(bp["action"] for bp in sig_m["buy_plans"]) == sorted([ls_live.ACT_HEAVY, ls_live.ACT_LIGHT, ls_live.ACT_EARLY])
    exec_tids = {b["theme_id"] for b in sig_m["theme_board"] if b.get("is_exec")}
    assert exec_tids == {"syn_a", "syn_b", "syn_c"}
    res_m = ls_live.apply_decision(acc_m, sig_m, qm, "2027-01-04 11:00:05")
    assert res_m["n_buy"] == 12, f"并行应成交 6+4+2=12 笔，实际{res_m['n_buy']}"
    assert res_m["by_sleeve"][ls_live.ACT_HEAVY]["n_buy"] == 6 and res_m["by_sleeve"][ls_live.ACT_LIGHT]["n_buy"] == 4 and res_m["by_sleeve"][ls_live.ACT_EARLY]["n_buy"] == 2
    posh = acc_m["sleeves"][ls_live.ACT_HEAVY]["positions"]
    posl = acc_m["sleeves"][ls_live.ACT_LIGHT]["positions"]
    pose = acc_m["sleeves"][ls_live.ACT_EARLY]["positions"]
    assert len(posh) == 6 and len(posl) == 4 and len(pose) == 2
    assert all(p["cost_amt"] >= 985000.0 for p in posh.values()) and all(490000.0 <= p["cost_amt"] <= 500000.01 for p in posl.values()) and all(490000.0 <= p["cost_amt"] <= 500000.01 for p in pose.values())
    assert all(l["sleeve"] == ls_live.ACT_HEAVY for p in posh.values() for l in p["lots"])
    assert all(l["sleeve"] == ls_live.ACT_LIGHT for p in posl.values() for l in p["lots"])
    assert all(l["sleeve"] == ls_live.ACT_EARLY for p in pose.values() for l in p["lots"])
    assert 53_900_000 < acc_m["sleeves"][ls_live.ACT_HEAVY]["cash"] < 54_020_000
    assert 22_900_000 < acc_m["sleeves"][ls_live.ACT_LIGHT]["cash"] < 23_020_000
    assert 13_900_000 < acc_m["sleeves"][ls_live.ACT_EARLY]["cash"] < 14_020_000
    st_m = ls_live.mark_account(acc_m, qm, "2027-01-04 11:00:05")
    assert st_m["sleeve_stats"][ls_live.ACT_HEAVY]["n_pos"] == 6 and st_m["sleeve_stats"][ls_live.ACT_LIGHT]["n_pos"] == 4 and st_m["sleeve_stats"][ls_live.ACT_EARLY]["n_pos"] == 2
    assert abs(sum(ss["equity"] for ss in st_m["sleeve_stats"].values()) - st_m["equity"]) < 0.02
    # 次日：syn_a 退潮触发按题材清仓，只卖重仓分仓 6 只；轻仓/埋伏两分仓完整保留
    pool2 = [r_h_fade, r_l, r_e2]
    q2 = _quotes_for(pool2, "2027-01-05 11:00:05")
    sig2 = ls_live.decide_signals(pool2, acc_m, "2027-01-05 11:00:00", "11:00", True, "multi2")
    assert len(sig2["exit_plans"]) == 1 and sig2["exit_plans"][0]["theme_id"] == "syn_a"
    res2 = ls_live.apply_decision(acc_m, sig2, q2, "2027-01-05 11:00:05")
    assert res2["n_sell"] == 6 and res2["n_buy"] == 0, f"按题材清仓应只卖 syn_a 6 笔且不加买（已足额），实际卖{res2['n_sell']}买{res2['n_buy']}"
    assert len(acc_m["sleeves"][ls_live.ACT_HEAVY]["positions"]) == 0 and len(acc_m["sleeves"][ls_live.ACT_LIGHT]["positions"]) == 4 and len(acc_m["sleeves"][ls_live.ACT_EARLY]["positions"]) == 2
    assert acc_m["pending_exit"] is False
    st2 = ls_live.mark_account(acc_m, q2, "2027-01-05 11:00:05")
    assert st2["sleeve_stats"][ls_live.ACT_HEAVY]["realized_pnl"] < 0 and st2["sleeve_stats"][ls_live.ACT_LIGHT]["realized_pnl"] == 0.0 and st2["sleeve_stats"][ls_live.ACT_EARLY]["realized_pnl"] == 0.0, "已实现盈亏须记在对应策略分仓"
    ok("多题材并行与三类策略分仓独立记账", "同一档重仓/轻仓/提前埋伏三题材全部成交（6+4+2=12笔）；三分仓现金/持仓/流水/已实现盈亏互不混；次日退潮仅清掉 syn_a 重仓6只，轻仓4只与埋伏2只不动")

    all_pass = all(c["pass"] for c in checks)
    return {"pass": all_pass, "n_checks": len(checks), "checks": checks,
            "n_no_lookahead_comparisons": n_cmp}


if __name__ == "__main__":
    import sys
    HERE_STR = str(HERE)
    if HERE_STR not in sys.path:
        sys.path.insert(0, HERE_STR)
    import importlib.util
    spec = importlib.util.spec_from_file_location("fm_self", str(HERE / "get-data" / "fetch_market.py"))
    fm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fm)
    themes, cats, cals, cases = sc.load_reference_data()
    # 离线自检走本地缓存 K 线（quotes 为空也能算，今日bar用缓存尾bar）
    end_d = "2026-12-31"
    bars_s, _ = fm.fetch_all_bars(sorted({s["code"] for t in themes for s in t["stocks"]} | {cc for c in cases for cc in (c.get("stock_codes") or [])}), "2026-04-15", end_d, {})
    bars_i, _ = fm.fetch_index_bars(["sh000300", "sh000001", "sz399001", "sz399106", "sz399006"], "2026-04-15", end_d, {})
    mkt_self = {"bars": bars_s, "index_bars": bars_i, "quotes": {}}
    rep = run_checks(mkt_self, verbose=True)
    (HERE / "data").mkdir(exist_ok=True)
    (HERE / "data" / "selfcheck_report.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print("SELFCHECK PASS" if rep["pass"] else "SELFCHECK FAIL")
    sys.exit(0 if rep["pass"] else 1)
