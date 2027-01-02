#!/usr/bin/env python3
"""题材追踪 · 实时追踪首页决策与模拟仓引擎（纯本地计算、不联网、不写其他模块目录）。

核心职责：
1. 把 scoring.evaluate_basket 的三轴评分、生命周期、硬闸门与分轨退出映射为 5 种操作结论：
   重仓入场 / 轻仓试错 / 提前埋伏 / 清仓离场 / 保持观察。
2. 为相关题材按层选出「弹性核心 2 只、趋势中军 2 只、扩散后排 2 只」共 6 只代表标的。
   —— 页面展示的 6 只与模拟仓目标标的严格一致（绝不偷偷买第 7 只）。
3. 模拟仓按用户指定仓位纪律执行（A 股 T+1、整手 100 股、涨停不可买/跌停不可卖、双边 15bp 费用）：
   - 2026-12-31 第三轮改造：多题材并行（有买入信号都买）+ 三类策略分仓独立记账：
     · 重仓入场分仓（初始额度 6000 万）：6 只各 100 万
     · 轻仓试错分仓（初始额度 2500 万）：弹性核心 2 + 趋势中军 2 共 4 只各 50 万
     · 提前埋伏分仓（初始额度 1500 万）：弹性核心 2 只各 50 万
     · 每个分仓有独立现金/持仓/流水/净值/已实现盈亏；同一标的可同时被不同分仓持有、各记各的账（互不补差）
   - 清仓离场：按「持仓题材」各自触发（只卖该题材在三个分仓的 lots；T+1 锁定/跌停未卖完挂 pending_exits，下轮优先补卖）
   - 保持观察：当日不入场（不加仓；已持有且未触发退出纪律的仓位继续跟踪）

防未来函数约定：
- A 轴催化与日历由 scoring 按 as_of_dt 过滤（11:00 只能看到 11:00 前已公开消息）；
- 价格与 K 线由调用方截断到信号时点；15:00 收盘后生成的预览标记 is_official=False，绝不回写虚假历史成交。
"""
from __future__ import annotations

import copy
import math
from datetime import datetime
from pathlib import Path

import scoring as sc

HERE = Path(__file__).resolve().parent

# ── 操作结论（5 种单题材动作 + 多题材并行总标记） ──
ACT_HEAVY = "重仓入场"
ACT_LIGHT = "轻仓试错"
ACT_EARLY = "提前埋伏"
ACT_EXIT = "清仓离场"
ACT_HOLD = "保持观察"
ACT_MULTI = "多题材并行"

ACTION_ORDER = [ACT_HEAVY, ACT_LIGHT, ACT_EARLY, ACT_EXIT, ACT_HOLD]

ACTION_META = {
    ACT_HEAVY: {
        "bg": "#fff1f0", "color": "#c81e1e", "border": "#fca5a5", "short_color": "#b91c1c",
        "rule": "弹性核心2 + 趋势中军2 + 扩散后排2（共6只），每只目标买入 100 万",
        "desc": "L1 甜点位强共振、中军承接扎实且开盘未透支、无临近落地风险 → 高把握右侧主仓介入",
    },
    ACT_LIGHT: {
        "bg": "#fff7ed", "color": "#c2410c", "border": "#fdba74", "short_color": "#c2410c",
        "rule": "弹性核心2 + 趋势中军2（共4只），每只目标买入 50 万",
        "desc": "L1 启动确认但预期差/中军/落地窗口有一项约束，右侧小步验证",
    },
    ACT_EARLY: {
        "bg": "#eff6ff", "color": "#1d4ed8", "border": "#93c5fd", "short_color": "#1d4ed8",
        "rule": "弹性核心2（共2只），每只目标买入 50 万",
        "desc": "L0 左侧预埋窗口：催化真实（A 高）、预期差充足（B 高）但资金尚未全面启动（C<62）→ 用弹性核心提前埋伏",
    },
    ACT_EXIT: {
        "bg": "#f3f4f6", "color": "#374151", "border": "#9ca3af", "short_color": "#374151",
        "rule": "卖出全部持仓（全卖；当日 T+1 锁定部分挂起顺延补卖）",
        "desc": "持仓题材触发证伪/趋势破坏/日历兑现等退出纪律 → 清掉模拟仓全部持仓，控制风险",
    },
    ACT_HOLD: {
        "bg": "#f8fafc", "color": "#475569", "border": "#cbd5e1", "short_color": "#475569",
        "rule": "当日不入场（不新开、不加仓；未触发退出的既有持仓继续持有跟踪）",
        "desc": "L2 不追高新开、三轴未共振、追高拥挤或禁买闸门生效中 → 管住手等确认",
    },
    ACT_MULTI: {
        "bg": "#eef2ff", "color": "#3730a3", "border": "#a5b4fc", "short_color": "#3730a3",
        "rule": "同一档全部买入信号并行执行：重仓入场（6只×100万）/ 轻仓试错（4只×50万）/ 提前埋伏（2只×50万），三类策略分仓独立记账；持仓题材各自按纪律退出",
        "desc": "多题材并行：有信号都买，重仓/轻仓/提前埋伏三类策略分仓核算，便于逐策略复盘调优",
    },
}

LAYER_LABEL = {"core": "弹性核心", "mid": "趋势中军", "follow": "扩散后排"}
INIT_CASH = 100_000_000.0      # 初始本金（资金上限）1 亿元；单笔目标金额仍为 100 万 / 50 万
# 自动刷新时点：交易日 09:25（集合竞价结果）起每 30 分钟一档；午休 11:30~13:00 跳过；14:55 为收盘前最后一档，收盘后不刷新
SLOT_TIMES = ["09:25", "09:55", "10:25", "10:55", "11:25", "13:25", "13:55", "14:25", "14:55"]
LOT = 100                      # A 股整手 100 股
COST_SIDE = 0.00075            # 单边 7.5bp（双边 15bp），与 cases_replay.py 完全一致


def action_meta(action: str) -> dict:
    return ACTION_META.get(action, ACTION_META[ACT_HOLD])


# ── 分层个股挑选（每层层内可解释排序） ──

def _layer_pos_score(layer: str, ret5: float | None, open_gap: float | None, is_lu: bool) -> float:
    r5 = ret5 if ret5 is not None else 0.0
    if layer == "core":
        base = sc.linmap(r5, [-12, 0, 8, 16, 30], [45, 78, 92, 70, 35])
    elif layer == "mid":
        base = sc.linmap(r5, [-12, -3, 0, 5, 12, 25], [25, 70, 88, 96, 82, 35])
    else:
        base = sc.linmap(r5, [-12, -3, 3, 10, 22], [35, 75, 90, 65, 30])
    pen = 0.0
    if open_gap is not None and open_gap >= 5.0:
        pen += 12.0
    if is_lu:
        pen += 25.0  # 封死涨停盘中买不进，排序靠后，优先选同层可成交标的
    return sc.clamp(base - pen, 5.0, 99.0)


def layer_pick_score(s: dict) -> float:
    pos = _layer_pos_score(s.get("layer", "core"), s.get("ret5_pct"), s.get("open_gap_pct"), bool(s.get("is_limit_up")))
    w_p = 0.65 if s.get("layer") == "mid" else 0.6
    return round(w_p * float(s.get("purity", 0)) + (1.0 - w_p) * pos, 3)


def build_layer_picks(r: dict) -> dict:
    """返回 {"core": [2只], "mid": [2只], "follow": [2只]}，各层不足2只时如实返回实际数量。"""
    picks: dict[str, list] = {"core": [], "mid": [], "follow": []}
    rows = [dict(x) for x in r.get("stock_rows", []) if "ST" not in str(x.get("name", "")).upper()]
    for lay in ("core", "mid", "follow"):
        sub_all = [x for x in rows if x.get("layer") == lay]
        # 「作中军交叉观察」类跨路线标的（如国盾量子之于 PQC）：本层纯正标的 ≥2 只时不挤占前 2 名额
        pure_sub = [x for x in sub_all if "交叉观察" not in str(x.get("reason", "")) and "交叉参考" not in str(x.get("reason", ""))]
        sub = pure_sub if len(pure_sub) >= 2 else sub_all
        # 当日正常交易（traded）优先，其次层内综合分
        sub.sort(key=lambda x: (0 if x.get("traded", True) else 1, -layer_pick_score(x), -float(x.get("purity", 0)), x["code"]))
        out = []
        for x in sub[:2]:
            out.append({
                "code": x["code"], "name": x["name"], "layer": lay, "layer_label": LAYER_LABEL[lay],
                "purity": x.get("purity"), "close": x.get("close"), "chg_pct": x.get("chg_pct"),
                "ret5_pct": x.get("ret5_pct"), "is_limit_up": bool(x.get("is_limit_up")),
                "streak": x.get("streak", 0), "open_gap_pct": x.get("open_gap_pct"),
                "turnover_pct": x.get("turnover_pct"), "float_mcap_yi": x.get("float_mcap_yi"),
                "amount_yi": x.get("amount_yi_q") if x.get("amount_yi_q") is not None else x.get("amount_yi_today"),
                "reason": x.get("reason", ""), "pick_score": layer_pick_score(x),
            })
        picks[lay] = out
    return picks


def six_codes_of(picks: dict) -> list[str]:
    out = []
    for lay in ("core", "mid", "follow"):
        out.extend(x["code"] for x in picks.get(lay, []))
    return out


def plan_for_action(action: str, picks: dict) -> dict:
    """按用户规则生成目标买入清单（只列目标，不代表现金一定全部成交，成交由账户执行器校验）。"""
    targets = []
    sell_all = (action == ACT_EXIT)
    amt_map = {}
    if action == ACT_HEAVY:
        amt_map = {"core": 1_000_000, "mid": 1_000_000, "follow": 1_000_000}
    elif action == ACT_LIGHT:
        amt_map = {"core": 500_000, "mid": 500_000, "follow": None}
    elif action == ACT_EARLY:
        amt_map = {"core": 500_000, "mid": None, "follow": None}
    elif action == ACT_HOLD:
        amt_map = {"core": None, "mid": None, "follow": None}

    for lay in ("core", "mid", "follow"):
        for x in picks.get(lay, []):
            per_amt = amt_map.get(lay)
            note = ""
            if sell_all:
                act_txt = "全卖（若持有）"
            elif per_amt:
                act_txt = f"目标买 {per_amt / 10000:.0f} 万"
            else:
                act_txt = "不买入（观察）"
            targets.append({
                "code": x["code"], "name": x["name"], "layer": lay, "layer_label": LAYER_LABEL[lay],
                "target_amt": float(per_amt or 0), "per_amt": per_amt, "action_text": act_txt,
            })
    if action == ACT_HEAVY:
        summary = "弹性核心2 + 趋势中军2 + 扩散后排2（6只）各买 100 万，合计目标 600 万"
    elif action == ACT_LIGHT:
        summary = "弹性核心2 + 趋势中军2（4只）各买 50 万，合计目标 200 万（扩散后排不买）"
    elif action == ACT_EARLY:
        summary = "弹性核心2（2只）各买 50 万，合计目标 100 万（中军/后排不买）"
    elif action == ACT_EXIT:
        summary = "清仓离场：卖出模拟仓全部持仓（T+1 锁定或跌停卖不出部分下轮优先补卖）"
    else:
        summary = "保持观察：当日不入场（不新开仓、不加仓；未触发退出的既有持仓继续跟踪）"
    return {"targets": targets, "sell_all": sell_all, "summary": summary}


# ── 单题材动作分类 ──

def classify_theme(r: dict) -> tuple[str, str]:
    """返回 (action, reason)。

    映射建立在 scoring 原生 stage / grade / no_new_buy / gates 之上（不推翻阶段机约束），
    仅把 L1 细分为重仓/轻仓、L0 过滤强催化埋伏、L2 与观望阶段归为保持观察。
    分级阈值经 222 个案例点时样本 + 6 案例次日开盘组合回放校验（拒绝 B4 自弹假左侧与波段第3天追高）。
    """
    A_s, B_s, C_s = float(r["A"]["score"]), float(r["B"]["score"]), float(r["C"]["score"])
    stg, grade = r["stage"], r.get("grade", "")
    gates = set(r.get("gate_codes") or [])
    st = r["C"]["stats"]
    bp = r["B"]["parts"]
    c4_mid = float(r["C"]["parts"].get("c4_mid_army", 50))
    mid_div = bool(st.get("mid_divergence"))
    gap_med = float(bp.get("median_open_gap_pct") or 0.0)
    giveback = float(bp.get("mean_giveback_pct") or 0.0)
    wv = r["B"]["wave"]
    ret_wave_ex = float(wv.get("ret_since_wave_ex_pct") or 0.0)
    d_w = wv.get("d_idx_from_wave")
    ld = r.get("landing") or {}
    d_land = ld.get("trading_days_to_landing")
    near_land_risk = bool(ld.get("landing_risk") and d_land is not None and d_land <= 2)

    # 1) 单题材清仓离场标签只用于真正的退潮/证伪/日历落地兑现区
    # （不把给持仓用的 MA10/C<40 止损公式贴到未持有的观察题材上，避免把主升前洗盘误判成清仓信号）
    if stg in (sc.STAGE_FADE, sc.STAGE_CAL) or "falsified" in gates or "calendar_landing" in gates:
        rs = r.get("exit_reasons") or [g.get("reason", "") for g in r.get("gates", []) if g["code"] in ("falsified", "calendar_landing")] or [grade]
        return ACT_EXIT, f"进入退出/兑现区：{rs[0]}" + (f"（另{len(rs)-1}条）" if len(rs) > 1 else "")

    # 2) 禁新开闸门 / 观察未达标 / 追高回避 / 拥挤观望 -> 保持观察（不入场）
    if r.get("no_new_buy"):
        gnames = [g["name"] for g in r.get("gates", [])]
        why = "、".join(gnames) if gnames else grade
        return ACT_HOLD, f"禁新开/观望条件生效（{why}），不入场"

    # L2 趋势跟踪：已持有按分轨纪律继续拿，新开仓不追高
    if stg == sc.STAGE_L2:
        return ACT_HOLD, f"L2趋势跟踪（A{A_s:.0f}/B{B_s:.0f}/C{C_s:.0f}，本轮超额{ret_wave_ex:+.1f}%）：已持有可跟踪，新开仓不追高"

    # 3) 重仓入场：L1 甜点位 + 中军强承接 + 开盘未大幅跳空 + 盘中回吐可控 + 本轮超额未极端透支
    if stg == sc.STAGE_L1 and grade.startswith("甜点位"):
        if (c4_mid >= 65.0 and not mid_div and gap_med <= 3.0 and giveback <= 3.5
                and ret_wave_ex <= 25.0 and not near_land_risk):
            return ACT_HEAVY, (
                f"L1甜点位强共振（A{A_s:.0f}/B{B_s:.0f}/C{C_s:.0f}），中军承接强（C4={c4_mid:.0f}），"
                f"开盘跳空{gap_med:+.2f}%、本轮超额{ret_wave_ex:+.1f}%未透支，无临近落地压制"
            )

    # 4) 轻仓试错（两条机制路径，均要求 L1 且可买）
    if stg == sc.STAGE_L1:
        # 4a 起爆首日/次日资金强度先行（若 A 尚在积累则卡位小仓；若 A 已高但只是某项甜点位细项差一点也走这里）
        if (d_w is not None and d_w <= 1 and ret_wave_ex <= 15.0
                and B_s >= 60.0 and C_s >= 62.0 and c4_mid >= 60.0 and gap_med <= 3.5 and not mid_div):
            a_note = f"权威分 A{A_s:.0f} 尚在积累" if A_s < 58.0 else f"A{A_s:.0f}亦强，属起爆初期共振"
            return ACT_LIGHT, (
                f"起爆第 {d_w} 天资金强度先行（B{B_s:.0f}/C{C_s:.0f}/C4中军={c4_mid:.0f}，本轮超额仅 {ret_wave_ex:+.1f}%），"
                f"{a_note} → 轻仓试错卡位"
            )
        # 4b L1 质地尚可但未达重仓细项（或临落地窗口 d_land<=2 降档保护）
        if (A_s >= 55.0 and B_s >= 48.0 and C_s >= 62.0 and c4_mid >= 55.0
                and gap_med <= 3.5 and giveback <= 4.0 and not mid_div and ret_wave_ex <= 32.0):
            cav = []
            if near_land_risk:
                cav.append(f"距落地交易日仅 {d_land} 天（{ld.get('landing_trade_date')}），防落地兑现")
            if not grade.startswith("甜点位"):
                cav.append(grade)
            else:
                w = []
                if c4_mid < 65.0:
                    w.append(f"C4={c4_mid:.0f}<65")
                if gap_med > 3.0:
                    w.append(f"开盘跳空{gap_med:.1f}%")
                if giveback > 3.5:
                    w.append(f"日内回吐{giveback:.1f}%")
                if ret_wave_ex > 25.0:
                    w.append(f"本轮超额{ret_wave_ex:.0f}%偏高")
                if near_land_risk:
                    pass
                cav.append("重仓线外放宽项：" + ("/".join(w) if w else "仓位保守降档"))
            return ACT_LIGHT, "L1启动确认（" + "；".join(cav) + "）→ 轻仓试错验证承接"
        return ACT_HOLD, f"L1阶段但强度/承接/位置未达轻仓线（{grade}，A{A_s:.0f}/B{B_s:.0f}/C{C_s:.0f}，C4={c4_mid:.0f}），保持观察"

    # 5) 提前埋伏：L0 且由强催化 A>=65 驱动（拒绝 B4 超跌自弹造成的假预期差），无中军背离且不压近落地
    if stg == sc.STAGE_L0:
        early_land_block = bool(ld.get("landing_risk") and d_land is not None and d_land <= 1)
        if A_s >= 65.0 and B_s >= 55.0 and not mid_div and not early_land_block:
            return ACT_EARLY, (
                f"L0左侧强催化预埋：A{A_s:.0f}强催化驱动、B{B_s:.0f}预期差充足（非B4自弹），"
                f"C{C_s:.0f}资金尚处发酵前段，用弹性核心提前埋伏"
            )
        why = []
        if early_land_block:
            why.append(f"距落地交易日仅 {d_land} 天")
        if A_s < 65:
            why.append(f"A{A_s:.0f}<65（预期差可能来自超跌自弹而非强新催化）")
        if B_s < 55:
            why.append(f"B{B_s:.0f}<55")
        return ACT_HOLD, "L0阶段但左侧质量未达标（" + ("、".join(why) or "中军背离") + "），保持观察"

    return ACT_HOLD, f"{grade}（A{A_s:.0f}/B{B_s:.0f}/C{C_s:.0f}），保持观察"


def _board_sort_key(item: dict) -> tuple:
    order_idx = {ACT_HEAVY: 0, ACT_LIGHT: 1, ACT_EARLY: 2, ACT_EXIT: 3, ACT_HOLD: 4}.get(item["action"], 5)
    # 同动作内部按 sweet_score 排；清仓按持仓/风险排
    return (order_idx, -float(item.get("sweet_score", 0)), -float(item.get("total_score", 0)), item["theme_id"])


# ── 模拟仓结构（多题材并行 + 三类策略分仓）、T+1 与分题材持仓退出 ──
# 2026-12-31 第三轮改造（用户要求）：
#   1) 多题材并行：同一档位里所有「重仓入场 / 轻仓试错 / 提前埋伏」信号都执行，不再只选 1 个主选题材；
#   2) 三类策略分仓独立记账：重仓入场 / 轻仓试错 / 提前埋伏 各自有独立初始额度、现金、持仓、流水、净值与已实现盈亏，
#      同一标的可同时被不同分仓持有、各记各的账（互不补差），便于未来逐策略复盘调优；
#   3) 清仓离场按「持仓题材」独立触发（只卖该题材在各分仓的持仓），不再一个题材退潮就把整个模拟仓清空。

SLEEVE_ACTIONS = [ACT_HEAVY, ACT_LIGHT, ACT_EARLY]
SLEEVE_LABEL = {ACT_HEAVY: "重仓入场分仓", ACT_LIGHT: "轻仓试错分仓", ACT_EARLY: "提前埋伏分仓"}
SLEEVE_ALLOC = {ACT_HEAVY: 60_000_000.0, ACT_LIGHT: 25_000_000.0, ACT_EARLY: 15_000_000.0}  # 合计 = INIT_CASH 1 亿元
ACCOUNT_VERSION = 2


def action_meta_ext(action: str) -> dict:
    if action == ACT_MULTI:
        return ACTION_META[ACT_MULTI]
    return action_meta(action)


def _init_sleeve(action: str) -> dict:
    alloc = float(SLEEVE_ALLOC[action])
    return {
        "action": action,
        "label": SLEEVE_LABEL[action],
        "init_cash": alloc,
        "cash": alloc,
        "positions": {},       # code -> {code,name,theme_id,theme_name,layer,qty,lots:[{qty,buy_date,cost_px,theme_id,layer,sleeve}],cost_amt,cost_px,first_buy_ts,last,src_action,sleeve}
        "trades": [],          # 本分仓成交流水（时间升序）
        "equity": [],          # [{ts,date,equity,cash,mv,pnl}]
        "realized_pnl": 0.0,   # 已卖出落袋盈亏（扣卖费、成本含买费）
        "pending_exits": [],   # 兼容保留：该分仓待补卖题材（顶层 pending_exits 为准）
    }


def init_account(now_str: str | None = None) -> dict:
    now_str = now_str or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return {
        "meta": {
            "name": "题材追踪 · 模拟仓（多题材并行 · 三策略分仓）",
            "version": ACCOUNT_VERSION,
            "mode": "multi_theme_sleeves",
            "init_cash": INIT_CASH,
            "created_at": now_str,
            "lot": LOT,
            "cost_side": COST_SIDE,
            "sleeve_alloc": {k: float(v) for k, v in SLEEVE_ALLOC.items()},
            "cost_note": "单边 7.5bp（双边 15bp），买入含费摊入成本、卖出扣费；整手 100 股向下取整",
        },
        "sleeves": {a: _init_sleeve(a) for a in SLEEVE_ACTIONS},
        "theme_state": {},        # theme_id -> {upgraded_trend: bool}（跨分仓按题材锁存）
        "pending_exits": [],      # 待补卖的题材 id 列表（T+1 锁定/跌停未卖完）
        "pending_exit": False,    # 兼容镜像：bool(pending_exits)
        "applied_signal_ids": [],
        "last_exec": None,
        "equity": [],             # 合计净值曲线 [{ts,date,equity,cash,mv,pnl}]
    }


def migrate_account(acct: dict, now_str: str | None = None) -> dict:
    """把 2026-12-31 之前的单账户结构迁移为多题材并行 + 三类策略分仓（幂等：已是 v2 原样返回）。"""
    if isinstance(acct, dict) and isinstance(acct.get("sleeves"), dict) and all(a in acct["sleeves"] for a in SLEEVE_ACTIONS):
        acct.setdefault("pending_exits", [])
        acct["pending_exit"] = bool(acct.get("pending_exits"))
        acct.setdefault("applied_signal_ids", [])
        acct.setdefault("theme_state", {})
        acct.setdefault("equity", [])
        return acct
    old = copy.deepcopy(acct or {})
    now_s = now_str or old.get("meta", {}).get("created_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    new = init_account(now_s)
    old_meta = old.get("meta") or {}
    new["meta"].update({k: old_meta[k] for k in ("name", "created_at", "cost_note") if k in old_meta})
    new["meta"]["migrated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    new["meta"]["migration_note"] = "旧单账户结构 → 重仓入场/轻仓试错/提前埋伏三分仓（旧持仓按 src_action 归入对应分仓）"

    # 1) 旧持仓按 src_action（或首个 lot 的 sleeve）归入分仓
    for code, pos in (old.get("positions") or {}).items():
        if not pos or pos.get("qty", 0) <= 0:
            continue
        p = copy.deepcopy(pos)
        sv = p.get("src_action") or p.get("sleeve")
        if sv not in SLEEVE_ALLOC:
            sv = next((l.get("sleeve") for l in p.get("lots", []) if l.get("sleeve") in SLEEVE_ALLOC), ACT_HEAVY)
        if sv not in SLEEVE_ALLOC:
            sv = ACT_HEAVY
        for l in p.get("lots", []):
            l["sleeve"] = l.get("sleeve") if l.get("sleeve") in SLEEVE_ALLOC else sv
            l["theme_id"] = l.get("theme_id") or p.get("theme_id")
        p["src_action"] = sv
        p["sleeve"] = sv
        new["sleeves"][sv]["positions"][code] = p

    # 2) 旧流水归入对应分仓（记录 sleeve / strategy 字段）
    for tr in (old.get("trades") or []):
        t = copy.deepcopy(tr)
        sv = t.get("sleeve") or t.get("strategy") or t.get("action_label")
        if sv not in SLEEVE_ALLOC:
            sv = ACT_HEAVY
        t["sleeve"] = sv
        t["strategy"] = sv
        new["sleeves"][sv]["trades"].append(t)

    # 3) 现金：轻仓/埋伏按「额度 − 其持仓成本」给足，重仓作为平衡项吸收原账户剩余现金
    old_cash = float(old.get("cash", INIT_CASH))
    cost_by = {}
    for a in SLEEVE_ACTIONS:
        cost_by[a] = round(sum(float(p.get("cost_amt") or sum(float(l["qty"]) * float(l["cost_px"]) for l in p.get("lots", [])))
                               for p in new["sleeves"][a]["positions"].values()), 2)
    for a in (ACT_LIGHT, ACT_EARLY):
        new["sleeves"][a]["cash"] = round(float(SLEEVE_ALLOC[a]) - cost_by[a], 2)
    new["sleeves"][ACT_HEAVY]["cash"] = round(old_cash - new["sleeves"][ACT_LIGHT]["cash"] - new["sleeves"][ACT_EARLY]["cash"], 2)

    # 4) 旧净值曲线：顶层保留；各分仓用当前市值回填首个净值点
    old_eq = old.get("equity") or []
    new["equity"] = copy.deepcopy(old_eq)
    ts_seed = old_eq[-1]["ts"] if old_eq else now_s
    for a in SLEEVE_ACTIONS:
        sl = new["sleeves"][a]
        mv = round(sum(int(p.get("qty", 0)) * float(p.get("last") or p.get("cost_px") or 0) for p in sl["positions"].values()), 2)
        eq = round(float(sl["cash"]) + mv, 2)
        sl["equity"] = [{"ts": ts_seed, "date": ts_seed[:10], "equity": eq, "cash": round(float(sl["cash"]), 2), "mv": mv,
                         "pnl": round(eq - float(sl["init_cash"]), 2)}]
    new["theme_state"] = copy.deepcopy(old.get("theme_state") or {})
    new["pending_exits"] = sorted({l.get("theme_id") for sl in new["sleeves"].values() for p in sl["positions"].values() for l in p.get("lots", []) if l.get("theme_id")}) if old.get("pending_exit") else []
    new["pending_exit"] = bool(new["pending_exits"])
    new["applied_signal_ids"] = list(old.get("applied_signal_ids") or [])
    new["last_exec"] = copy.deepcopy(old.get("last_exec"))
    return new


def ensure_account_v2(acct: dict, now_str: str | None = None) -> dict:
    acct = migrate_account(acct or init_account(now_str), now_str)
    acct.setdefault("meta", {})
    acct["meta"].setdefault("init_cash", INIT_CASH)
    acct.setdefault("theme_state", {})
    acct.setdefault("pending_exits", [])
    acct["pending_exit"] = bool(acct.get("pending_exits"))
    acct.setdefault("applied_signal_ids", [])
    acct.setdefault("equity", [])
    acct.setdefault("last_exec", None)
    return acct


def iter_sleeves(acct: dict):
    sleeves = acct.get("sleeves") or {}
    for a in SLEEVE_ACTIONS:
        sl = sleeves.get(a)
        if sl is not None:
            yield a, sl


def iter_positions(acct: dict):
    for a, sl in iter_sleeves(acct):
        for code, pos in (sl.get("positions") or {}).items():
            if pos.get("qty", 0) > 0:
                yield a, code, pos


def all_trades(acct: dict) -> list[dict]:
    out = []
    for a, sl in iter_sleeves(acct):
        for tr in (sl.get("trades") or []):
            t = dict(tr)
            t.setdefault("sleeve", a)
            t.setdefault("strategy", a)
            out.append(t)
    out.sort(key=lambda x: (str(x.get("ts", "")), 0 if x.get("side") == "买" else 1))
    return out


def _total_cash(acct: dict) -> float:
    return round(sum(float(sl.get("cash", 0.0)) for _, sl in iter_sleeves(acct)), 2)


def _sync_pos_fields(pos: dict) -> None:
    lots = pos["lots"]
    pos["qty"] = sum(int(l["qty"]) for l in lots)
    pos["cost_amt"] = round(sum(float(l["qty"]) * float(l["cost_px"]) for l in lots), 2)
    pos["cost_px"] = round(pos["cost_amt"] / pos["qty"], 4) if pos["qty"] > 0 else 0.0
    # 主归属题材取剩余股数最多的 lot 对应题材（稳定可解释）
    if lots:
        by_tid: dict[str, int] = {}
        for l in lots:
            by_tid[l["theme_id"]] = by_tid.get(l["theme_id"], 0) + int(l["qty"])
        main_tid = max(sorted(by_tid.keys()), key=lambda t: by_tid[t])
        sample = next(l for l in lots if l["theme_id"] == main_tid)
        pos["theme_id"] = main_tid
        pos["layer"] = sample.get("layer", pos.get("layer", "mid"))
        if sample.get("theme_name"):
            pos["theme_name"] = sample["theme_name"]


def avail_qty_of(pos: dict, today: str) -> int:
    """T+1 可卖股数：只有 buy_date < 当日 的批次可卖。"""
    return sum(int(l["qty"]) for l in pos["lots"] if str(l["buy_date"]) < today)


def _mark_positions(positions: dict, quotes: dict, ts_label: str, sleeve_action: str) -> dict:
    mv = 0.0
    cost_amt = 0.0
    n_pos = 0
    tids = set()
    rows = []
    today = (ts_label or "")[:10]
    for code, pos in positions.items():
        if pos.get("qty", 0) <= 0:
            continue
        _sync_pos_fields(pos)
        q = quotes.get(code)
        if q and q.get("price"):
            pos["last"] = float(q["price"])
        last = float(pos.get("last") or pos.get("cost_px") or 0.0)
        pos["last"] = last
        p_mv = round(pos["qty"] * last, 2)
        p_cost = round(pos["cost_amt"], 2)
        avail = avail_qty_of(pos, today)
        mv += p_mv
        cost_amt += p_cost
        n_pos += 1
        tids.add(pos.get("theme_id"))
        rows.append({
            "code": code, "name": pos["name"], "theme_id": pos.get("theme_id"),
            "theme_name": pos.get("theme_name") or pos.get("theme_id"),
            "layer": pos.get("layer"), "layer_label": LAYER_LABEL.get(pos.get("layer"), "趋势中军"),
            "qty": pos["qty"], "avail_qty": avail, "t1_locked": pos["qty"] - avail,
            "cost_px": pos["cost_px"], "last": round(last, 3), "mv": p_mv, "cost_amt": p_cost,
            "pnl": round(p_mv - p_cost, 2), "ret_pct": round((last / pos["cost_px"] - 1) * 100, 2) if pos["cost_px"] else 0.0,
            "src_action": pos.get("src_action", ""), "sleeve": sleeve_action,
            "sleeve_label": SLEEVE_LABEL.get(sleeve_action, sleeve_action),
        })
    rows.sort(key=lambda x: -x["mv"])
    return {"rows": rows, "mv": round(mv, 2), "cost_amt": round(cost_amt, 2), "n_pos": n_pos, "tids": tids}


def mark_sleeve(sl: dict, quotes: dict | None = None, ts_label: str | None = None) -> dict:
    quotes = quotes or {}
    action = sl.get("action") or ""
    mp = _mark_positions(sl.get("positions") or {}, quotes, ts_label or "", action)
    cash = round(float(sl.get("cash", 0.0)), 2)
    mv = mp["mv"]
    equity = round(cash + mv, 2)
    init = float(sl.get("init_cash", SLEEVE_ALLOC.get(action, 0.0)))
    pnl = round(equity - init, 2)
    ret_pct = round(pnl / init * 100, 2) if init else 0.0
    float_pnl = round(mv - mp["cost_amt"], 2)
    float_pct = round(float_pnl / mp["cost_amt"] * 100, 2) if mp["cost_amt"] > 0 else 0.0
    today = (ts_label or "")[:10]
    prev_eq = None
    if today:
        prior = [e for e in (sl.get("equity") or []) if e.get("date") and e["date"] < today]
        if prior:
            prev_eq = float(prior[-1]["equity"])
    day_pnl = round(equity - prev_eq, 2) if prev_eq is not None else None
    realized = round(float(sl.get("realized_pnl", 0.0)), 2)
    return {
        "action": action, "label": SLEEVE_LABEL.get(action, action), "init_cash": init, "cash": cash,
        "mv": mv, "cost_amt": mp["cost_amt"], "equity": equity, "pnl": pnl, "ret_pct": ret_pct,
        "float_pnl": float_pnl, "float_pnl_pct": float_pct, "realized_pnl": realized, "day_pnl": day_pnl,
        "n_pos": mp["n_pos"], "n_themes": len([t for t in mp["tids"] if t]),
        "n_trades": len(sl.get("trades") or []), "pos_rows": mp["rows"],
    }


def mark_account(acct: dict, quotes: dict | None = None, ts_label: str | None = None) -> dict:
    """三分仓分别估值后汇总返回（不写盘；会同步各持仓 last/qty/cost_px 字段）。"""
    quotes = quotes or {}
    acct = ensure_account_v2(acct)
    sleeve_stats = {}
    total_cash = total_mv = total_cost = 0.0
    rows = []
    n_positions = 0
    codes = set()
    tids = set()
    n_trades = 0
    for action, sl in iter_sleeves(acct):
        ss = mark_sleeve(sl, quotes, ts_label)
        sleeve_stats[action] = ss
        total_cash += ss["cash"]
        total_mv += ss["mv"]
        total_cost += ss["cost_amt"]
        rows.extend(ss["pos_rows"])
        n_positions += ss["n_pos"]
        for r in ss["pos_rows"]:
            codes.add(r["code"])
            if r.get("theme_id"):
                tids.add(r["theme_id"])
        n_trades += ss["n_trades"]
    total_cash = round(total_cash, 2)
    total_mv = round(total_mv, 2)
    total_cost = round(total_cost, 2)
    equity = round(total_cash + total_mv, 2)
    init = float(acct["meta"].get("init_cash", INIT_CASH))
    pnl = round(equity - init, 2)
    ret_pct = round(pnl / init * 100, 2) if init else 0.0
    float_pnl = round(total_mv - total_cost, 2)
    float_pct = round(float_pnl / total_cost * 100, 2) if total_cost > 0 else 0.0
    today = (ts_label or "")[:10]
    prev_eq = None
    if today:
        prior = [e for e in (acct.get("equity") or []) if e.get("date") and e["date"] < today]
        if prior:
            prev_eq = float(prior[-1]["equity"])
    day_pnl = round(equity - prev_eq, 2) if prev_eq is not None else None
    order = {a: i for i, a in enumerate(SLEEVE_ACTIONS)}
    rows.sort(key=lambda x: (order.get(x.get("sleeve"), 9), -x["mv"]))
    return {
        "equity": equity, "cash": total_cash, "mv": total_mv, "init_cash": init, "pnl": pnl, "ret_pct": ret_pct,
        "cost_amt": total_cost, "float_pnl": float_pnl, "float_pnl_pct": float_pct,
        "n_pos": len(codes), "n_positions": n_positions, "n_themes": len(tids), "n_trades": n_trades,
        "day_pnl": day_pnl, "pos_rows": rows, "sleeve_stats": sleeve_stats,
        "pending_exit": bool(acct.get("pending_exits")), "pending_exits": list(acct.get("pending_exits") or []),
        "as_of_label": ts_label or "",
    }


def _held_theme_metrics(acct: dict, r: dict, ts_label: str, upgraded_trend: bool) -> dict:
    """计算账户在某题材上的持仓市值、浮盈亏比例与分轨退出理由（跨三个策略分仓汇总该题材的 lots）。"""
    tid = r["theme_id"]
    pos_codes = []
    mv = 0.0
    cost = 0.0
    by_sleeve = {}
    for action, sl in iter_sleeves(acct):
        for code, pos in (sl.get("positions") or {}).items():
            if pos.get("qty", 0) <= 0:
                continue
            rel_lots = [l for l in pos.get("lots", []) if l.get("theme_id") == tid]
            if not rel_lots:
                continue
            last = float(pos.get("last") or pos.get("cost_px") or 0)
            q = sum(int(l["qty"]) for l in rel_lots)
            c_amt = sum(float(l["qty"]) * float(l["cost_px"]) for l in rel_lots)
            if code not in pos_codes:
                pos_codes.append(code)
            mv += q * last
            cost += c_amt
            bs = by_sleeve.setdefault(action, {"qty": 0, "mv": 0.0, "cost": 0.0, "codes": []})
            bs["qty"] += q
            bs["mv"] += q * last
            bs["cost"] += c_amt
            if code not in bs["codes"]:
                bs["codes"].append(code)
    pos_ret_pct = round((mv / cost - 1) * 100, 2) if cost > 0 else None

    st = r["C"]["stats"]
    ret2_ex = st.get("ret2_ex_pct")
    exit_rs = sc.holding_exit_reasons_from_parts(
        set(r.get("gate_codes") or []), st, float(r["C"]["score"]), float(r["B"]["score"]),
        float(r["A"]["parts"].get("risk_penalty") or 0.0),
        ret2_ex_pct=ret2_ex, pos_ret_pct=pos_ret_pct, upgraded_trend=bool(upgraded_trend),
    )
    return {"theme_id": tid, "pos_codes": pos_codes, "mv": mv, "cost": cost, "pos_ret_pct": pos_ret_pct,
            "by_sleeve": by_sleeve,
            "upgraded_trend": bool(upgraded_trend), "exit_reasons": exit_rs}


# ── 多题材并行信号决策 ──

def held_theme_ids(acct: dict) -> set[str]:
    tids = set()
    for _a, _c, pos in iter_positions(acct):
        if pos.get("theme_id"):
            tids.add(pos["theme_id"])
        for l in pos.get("lots", []):
            if l.get("qty", 0) > 0 and l.get("theme_id"):
                tids.add(l["theme_id"])
    return tids


def _theme_sleeves_held(acct: dict, tid: str) -> list[str]:
    out = []
    for a, sl in iter_sleeves(acct):
        for pos in (sl.get("positions") or {}).values():
            if any(l.get("theme_id") == tid and l.get("qty", 0) > 0 for l in pos.get("lots", [])):
                out.append(a)
                break
    return out


def _buy_plan_of(it: dict) -> dict:
    return {
        "theme_id": it["theme_id"], "short_name": it["short_name"], "name": it["name"],
        "action": it["action"], "reason": it["reason"], "A": it["A"], "B": it["B"], "C": it["C"],
        "sweet_score": it["sweet_score"], "total_score": it["total_score"], "stage": it["stage"],
        "grade": it["grade"], "is_sweet": it["is_sweet"], "picks": it["picks"],
        "six_codes": it["six_codes"], "plan": plan_for_action(it["action"], it["picks"]),
    }


def decide_signals(live_results: list[dict], acct: dict, as_of_str: str,
                   slot_label: str = "", is_official: bool = False,
                   signal_id: str | None = None, extra_quotes: dict | None = None) -> dict:
    """多题材并行决策：返回 {buy_plans, exit_plans, theme_board, plan, ...}。

    - 所有分类为 重仓入场 / 轻仓试错 / 提前埋伏 的题材都生成买入计划（不再只选唯一主选题材）；
    - 已持仓题材按各自分轨纪律触发退出 → 生成该题材专属的 exit_plan（只卖该题材持仓，跨分仓）；
    - 上轮 T+1/跌停未卖完的题材进 pending_exits，下轮优先补卖，补卖期间该题材不新买；
    - 其余题材（保持观察 / L2 / 非持仓退潮回避）只展示不执行。
    """
    if "sleeves" not in acct:
        acct = migrate_account(copy.deepcopy(acct))
    acct_view = copy.deepcopy(acct)
    pseudo_quotes = {x["code"]: {"price": x["close"]} for r in live_results for x in r.get("stock_rows", [])}
    if extra_quotes:
        for c, q in extra_quotes.items():
            if q and q.get("price"):
                pseudo_quotes[c] = q
    mark_account(acct_view, pseudo_quotes, as_of_str)

    items = []
    by_tid = {}
    for r in live_results:
        act, why = classify_theme(r)
        picks = build_layer_picks(r)
        it = {
            "theme_id": r["theme_id"], "short_name": r.get("short_name", r["name"]), "name": r["name"],
            "action": act, "reason": why, "A": r["A"]["score"], "B": r["B"]["score"], "C": r["C"]["score"],
            "sweet_score": r.get("sweet_score", 0), "total_score": r.get("total_score", 0),
            "stage": r["stage"], "grade": r["grade"], "is_sweet": bool(r.get("is_sweet")),
            "no_new_buy": bool(r.get("no_new_buy")), "gates": r.get("gate_codes", []),
            "warnings": r.get("warnings", [])[:3], "picks": picks, "six_codes": six_codes_of(picks),
            "stock_board_names": {
                "core": "、".join(x["name"] for x in picks["core"]) or "—",
                "mid": "、".join(x["name"] for x in picks["mid"]) or "—",
                "follow": "、".join(x["name"] for x in picks["follow"]) or "—",
            },
        }
        it["_r"] = r
        items.append(it)
        by_tid[r["theme_id"]] = it

    # 持仓分轨退出检查（升级状态持久化在 acct['theme_state']，当前 L1/L2 即时升级锁存）
    held_tids = held_theme_ids(acct)
    latch_tids = []
    eff_upg_map = {}
    for tid in sorted(held_tids):
        prev_upg = bool((acct.get("theme_state", {}).get(tid) or {}).get("upgraded_trend"))
        cur_stg = by_tid[tid]["_r"]["stage"] if tid in by_tid else None
        eff = prev_upg or (cur_stg in (sc.STAGE_L1, sc.STAGE_L2))
        eff_upg_map[tid] = eff
        if eff:
            latch_tids.append(tid)

    held_metrics = []
    for tid in sorted(held_tids):
        if tid in by_tid:
            hm = _held_theme_metrics(acct_view, by_tid[tid]["_r"], as_of_str, eff_upg_map.get(tid, False))
            if hm["pos_codes"]:
                held_metrics.append(hm)

    exit_alerts = []
    exit_tids = set()
    exit_hm = {}
    for hm in held_metrics:
        if hm["exit_reasons"]:
            it = by_tid[hm["theme_id"]]
            exit_alerts.append(f"{it['short_name']}：{'；'.join(hm['exit_reasons'])}")
            exit_tids.add(hm["theme_id"])
            exit_hm[hm["theme_id"]] = hm

    pending = [t for t in (acct.get("pending_exits") or []) if t in held_tids]

    # 1) 退出计划（按题材，只卖该题材的持仓）
    exit_plans = []
    for tid in sorted(held_tids):
        if tid not in exit_tids and tid not in pending:
            continue
        it = by_tid.get(tid)
        if it is None:
            tname = tid
            for a, sl in iter_sleeves(acct):
                for p in sl.get("positions", {}).values():
                    if any(l.get("theme_id") == tid for l in p.get("lots", [])):
                        tname = p.get("theme_name") or tid
                        break
            it = {"theme_id": tid, "short_name": tname, "name": tname, "action": ACT_EXIT, "reason": "上轮清仓未卖完，本轮继续补卖",
                  "A": None, "B": None, "C": None, "sweet_score": 0, "total_score": 0, "stage": "", "grade": "",
                  "is_sweet": False, "picks": {"core": [], "mid": [], "follow": []}, "six_codes": [], "warnings": []}
        reasons_t = exit_hm.get(tid, {}).get("exit_reasons") or []
        why = "；".join(reasons_t) if reasons_t else "上一轮清仓尚有 T+1 锁定/跌停未卖完股份，本轮优先补卖"
        picks_t = it.get("picks") or {"core": [], "mid": [], "follow": []}
        pl = plan_for_action(ACT_EXIT, picks_t)
        pl["sell_all"] = False
        pl["theme_scoped"] = True
        pl["summary"] = f"清仓离场（仅该题材）：卖出「{it['short_name']}」在三个分仓的全部持仓（T+1 锁定/跌停未卖完部分挂起下轮补卖）"
        exit_plans.append({
            "theme_id": tid, "short_name": it["short_name"], "name": it.get("name") or it["short_name"],
            "action": ACT_EXIT, "reason": why, "A": it.get("A"), "B": it.get("B"), "C": it.get("C"),
            "stage": it.get("stage", ""), "grade": it.get("grade", ""), "picks": picks_t,
            "six_codes": it.get("six_codes") or [], "plan": pl,
            "held_by_sleeve": [a for a, bs in (exit_hm.get(tid, {}).get("by_sleeve") or {}).items() if bs.get("qty")],
        })

    # 2) 买入计划：所有买入信号题材并行（按 重仓→轻仓→提前埋伏 优先、题材内按甜点分排序；同分仓现金独立）
    exit_or_pending = exit_tids | set(pending)
    buy_plans = []
    for it in sorted(items, key=_board_sort_key):
        if it["action"] in SLEEVE_ACTIONS and it["theme_id"] not in exit_or_pending:
            buy_plans.append(_buy_plan_of(it))

    # 3) 总览
    action_parts = []
    for a in SLEEVE_ACTIONS:
        ps = [bp for bp in buy_plans if bp["action"] == a]
        if ps:
            action_parts.append(f"{a}×{len(ps)}（{'、'.join(p['short_name'] for p in ps)}）")
    if exit_plans:
        action_parts.append(f"清仓离场×{len(exit_plans)}（{'、'.join(p['short_name'] for p in exit_plans)}）")

    if buy_plans:
        headline = ACT_MULTI
        summary = "多题材并行：" + "；".join(action_parts)
    elif exit_plans:
        headline = ACT_EXIT
        summary = "清仓离场：" + "；".join(f"{p['short_name']}（{'、'.join(p.get('held_by_sleeve') or []) or '持仓'}）" for p in exit_plans)
    else:
        headline = ACT_HOLD
        summary = "保持观察：当日无符合买入信号的题材，亦无持仓退出触发（不新开、不加仓）"

    reasons = [f"[{bp['action']}] {bp['short_name']}：{bp['reason']}" for bp in buy_plans]
    reasons += [f"[清仓离场] {ep['short_name']}：{ep['reason']}" for ep in exit_plans]
    if not reasons:
        non_exit = [it for it in items if it["action"] != ACT_EXIT]
        non_exit.sort(key=lambda x: (-float(x["sweet_score"]), -float(x["total_score"])))
        held_items = [it for it in non_exit if it["theme_id"] in held_tids]
        if held_items:
            reasons = [f"当前无符合入场门槛的题材，保持观察不入场；继续跟踪持仓题材「{held_items[0]['short_name']}」（{held_items[0]['grade']}）"]
        elif non_exit:
            reasons = [f"当前 9 个题材均未达到重仓/轻仓/埋伏触发条件，保持观察、当日不入场；最接近条件的是「{non_exit[0]['short_name']}」（{non_exit[0]['grade']}）"]
        else:
            reasons = ["当前无题材数据"]

    # 主展示题材（兼容旧字段）：首个买入计划 > 首个退出计划 > 首个观察题材
    all_items_by_tid = by_tid
    if buy_plans:
        prim = buy_plans[0]
    elif exit_plans:
        prim = exit_plans[0]
    elif items:
        prim = min(items, key=_board_sort_key)
    else:
        raise ValueError("live_results 为空，无法生成信号")
    prim_r = all_items_by_tid.get(prim["theme_id"], {}).get("_r") if prim["theme_id"] in all_items_by_tid else None

    # 合并 plan（兼容旧页面/消费方）：targets 为所有买入计划 targets 并集
    all_targets = []
    for bp in buy_plans:
        for t in bp["plan"]["targets"]:
            tt = dict(t)
            tt["theme_id"] = bp["theme_id"]
            tt["theme_short_name"] = bp["short_name"]
            tt["action"] = bp["action"]
            all_targets.append(tt)
    sell_codes = set()
    for ep in exit_plans:
        tid = ep["theme_id"]
        for a, sl in iter_sleeves(acct):
            for code, pos in sl.get("positions", {}).items():
                if any(l.get("theme_id") == tid and l.get("qty", 0) > 0 for l in pos.get("lots", [])):
                    sell_codes.add(code)
    plan = {"targets": all_targets, "sell_all": bool(exit_plans), "summary": summary,
            "sell_holdings_count": len(sell_codes), "theme_scoped": True}

    # 风险提示：所有买入计划 warnings + 临近落地提示
    risks = []
    for bp in buy_plans:
        it = all_items_by_tid.get(bp["theme_id"])
        if not it:
            continue
        for w in (it.get("warnings") or [])[:2]:
            if w not in risks:
                risks.append(w)
        ld0 = it["_r"].get("landing") or {}
        if ld0.get("landing_risk") and ld0.get("trading_days_to_landing") is not None:
            dl = ld0["trading_days_to_landing"]
            if 0 <= dl <= 5:
                s = f"{it['short_name']}落地窗口：{ld0.get('title', '相关事件')} A股落地交易日 {ld0.get('landing_trade_date')}（距今 {dl} 个交易日），注意兑现节奏"
                if s not in risks:
                    risks.append(s)
    risks = risks[:8]

    # 题材一览表（全部题材）
    buy_tid_set = {bp["theme_id"] for bp in buy_plans}
    exit_tid_set = {ep["theme_id"] for ep in exit_plans}
    board = []
    for it in sorted(items, key=_board_sort_key):
        b = {k: v for k, v in it.items() if k != "_r"}
        b["picks"] = it["picks"]
        b["plan"] = plan_for_action(it["action"], it["picks"])
        b["is_exec"] = (it["theme_id"] in buy_tid_set) or (it["theme_id"] in exit_tid_set)
        b["exec_kind"] = "buy" if it["theme_id"] in buy_tid_set else ("exit" if it["theme_id"] in exit_tid_set else None)
        b["exec_action"] = it["action"] if it["theme_id"] in buy_tid_set else (ACT_EXIT if it["theme_id"] in exit_tid_set else None)
        b["is_main"] = b["is_exec"]   # 兼容旧字段语义：本轮是否执行
        hs = _theme_sleeves_held(acct_view, it["theme_id"])
        b["held_sleeves"] = hs
        b["held_in_sim"] = bool(hs)
        board.append(b)
    # 持仓但今日 live_results 未覆盖的题材（极端兜底）也补进 board？不补，退出计划已单列 exit_plans。

    eval_date = prim.get("eval_date") if isinstance(prim, dict) and prim.get("eval_date") else None
    if not eval_date:
        first_r = live_results[0] if live_results else {}
        eval_date = first_r.get("eval_date") or as_of_str[:10]
    sig_id = signal_id or f"{as_of_str[:10]}_{slot_label or 'preview'}"
    mode_label = f"定时信号 {slot_label}" if is_official else (slot_label or "实时参考预览")
    return {
        "signal_id": sig_id,
        "ts": as_of_str,
        "slot_label": slot_label or ("定时信号" if is_official else "预览"),
        "is_official": bool(is_official),
        "mode_label": mode_label,
        "eval_date": eval_date,
        "multi": True,
        "action": headline,
        "action_meta": ACTION_META.get(headline, ACTION_META[ACT_HOLD]),
        "theme_id": prim["theme_id"],
        "theme_name": prim["name"],
        "theme_short_name": prim["short_name"],
        "stage": prim.get("stage", ""), "grade": prim.get("grade", ""),
        "A": prim.get("A"), "B": prim.get("B"), "C": prim.get("C"),
        "sweet_score": prim.get("sweet_score"), "total_score": prim.get("total_score"),
        "is_sweet": bool(prim.get("is_sweet")),
        "picks": prim.get("picks") or {},
        "six_codes": prim.get("six_codes") or [],
        "plan": plan,
        "buy_plans": buy_plans,
        "exit_plans": exit_plans,
        "plans": buy_plans + exit_plans,
        "reasons": reasons,
        "risks": risks,
        "held_exit_alerts": exit_alerts,
        "pending_exits": pending,
        "theme_board": board,
        "latch_theme_ids": latch_tids,
        "exec_result": None,
    }


# 兼容旧调用名
decide_main_signal = decide_signals


def upgrade_legacy_signal(sig: dict | None) -> dict | None:
    """把旧版单主选信号（无 buy_plans/exit_plans）适配成新版结构，供页面渲染兼容历史 rt_state / signal_history。"""
    if not sig or not isinstance(sig, dict):
        return sig
    if "buy_plans" in sig and "exit_plans" in sig:
        return sig
    s = copy.deepcopy(sig)
    act = s.get("action")
    buy_plans, exit_plans = [], []
    base = {k: s.get(k) for k in ("theme_id", "theme_name", "theme_short_name", "stage", "grade", "A", "B", "C",
                                  "sweet_score", "total_score", "is_sweet", "picks", "six_codes")}
    base["short_name"] = s.get("theme_short_name")
    base["name"] = s.get("theme_name")
    if act in SLEEVE_ACTIONS:
        bp = dict(base)
        bp["action"] = act
        bp["reason"] = (s.get("reasons") or [""])[0]
        bp["plan"] = s.get("plan") or {"targets": [], "summary": "", "sell_all": False}
        buy_plans.append(bp)
    elif act == ACT_EXIT:
        ep = dict(base)
        ep["action"] = ACT_EXIT
        ep["reason"] = (s.get("reasons") or [""])[0]
        ep["plan"] = s.get("plan") or {"targets": [], "summary": "", "sell_all": True}
        ep["plan"] = dict(ep["plan"], legacy_sell_all=True)
        ep["held_by_sleeve"] = []
        exit_plans.append(ep)
    s["buy_plans"] = buy_plans
    s["exit_plans"] = exit_plans
    s["plans"] = buy_plans + exit_plans
    s["pending_exits"] = s.get("pending_exits") or []
    for b in s.get("theme_board") or []:
        b["plan"] = b.get("plan") or plan_for_action(b.get("action", ACT_HOLD), b.get("picks") or {"core": [], "mid": [], "follow": []})
        b["is_exec"] = bool(b.get("is_main")) and b.get("action") in (SLEEVE_ACTIONS + [ACT_EXIT])
        b["exec_kind"] = "buy" if (b["is_exec"] and b.get("action") in SLEEVE_ACTIONS) else ("exit" if b["is_exec"] else None)
        b["exec_action"] = b.get("action") if b["is_exec"] else None
        b["held_in_sim"] = bool(b.get("held_in_sim"))
        b["held_sleeves"] = b.get("held_sleeves") or []
    s["_legacy_single"] = True
    return s


# ── 模拟交易执行 ──

def _buy_price_and_limit(code: str, quotes: dict, today: str) -> tuple[float | None, float | None, str | None]:
    """返回 (price, limit_up, error_reason)。官方执行要求报价日期 == 当日。"""
    q = quotes.get(code)
    if not q or not q.get("price") or float(q["price"]) <= 0:
        return None, None, "无有效实时报价"
    qd = str(q.get("ts", ""))[:10]
    if qd != today:
        return None, None, f"报价日期 {qd or '未知'} 非当日 {today}（不在交易时段，拒绝用旧价成交）"
    price = float(q["price"])
    lu = float(q.get("limit_up") or 0.0)
    return price, (lu if lu > 0 else None), None


def _sell_price_and_limit(code: str, quotes: dict, pos_last: float, today: str) -> tuple[float | None, float | None, str | None]:
    q = quotes.get(code)
    if not q or not q.get("price") or float(q["price"]) <= 0:
        return None, None, "无有效实时报价（无法确认可卖价格）"
    qd = str(q.get("ts", ""))[:10]
    if qd != today:
        return None, None, f"报价日期 {qd or '未知'} 非当日 {today}"
    price = float(q["price"])
    ld = float(q.get("limit_down") or 0.0)
    return price, (ld if ld > 0 else None), None


def _theme_lot_qty(acct: dict, tid: str) -> int:
    return sum(int(l.get("qty", 0)) for _a, _c, p in iter_positions(acct) for l in p.get("lots", []) if l.get("theme_id") == tid)


def apply_decision(acct: dict, sig: dict, quotes: dict, now_str: str,
                   allow_offsession: bool = False) -> dict:
    """对 acct 原地执行一次官方信号对应的模拟交易（外部负责原子落盘）。返回 exec_result。

    - 支持多题材并行信号（sig["buy_plans"] / sig["exit_plans"]）；老格式信号自动升级适配；
    - 每个买入计划只在对应策略分仓（重仓入场/轻仓试错/提前埋伏）里记账与扣现金；
    - 退出先补卖 pending_exits → 再按 exit_plans 题材逐个卖出（只卖该题材 lots）→ 再执行买入计划；
    - allow_offsession=True 仅供「收盘后按当日收盘价补做今日信号」使用。
    """
    acct = ensure_account_v2(acct)
    sid = sig["signal_id"]
    if sid in acct.setdefault("applied_signal_ids", []):
        return {"skipped_duplicate": True, "summary_text": f"信号 {sid} 已执行过，幂等跳过不重复下单", "fills": [], "n_buy": 0, "n_sell": 0, "buy_amt": 0.0, "sell_amt": 0.0, "by_sleeve": {}}

    today = now_str[:10]
    hm = now_str[11:16]
    if (not allow_offsession) and not (("09:25" <= hm <= "11:30") or ("13:00" <= hm <= "15:00")):
        return {"skipped_duplicate": False, "error": f"当前时刻 {now_str} 不在连续竞价可交易时段，未执行交易",
                "summary_text": f"非交易时段（{hm}），模拟仓未成交", "fills": [], "n_buy": 0, "n_sell": 0, "buy_amt": 0.0, "sell_amt": 0.0, "by_sleeve": {}}

    sig = upgrade_legacy_signal(sig)

    # 先持久化升级状态锁存（按题材，跨分仓）
    for lt in sig.get("latch_theme_ids", []):
        acct.setdefault("theme_state", {}).setdefault(lt, {"upgraded_trend": False})["upgraded_trend"] = True

    fills = []
    stats_by_sleeve = {a: {"n_buy": 0, "n_sell": 0, "buy_amt": 0.0, "sell_amt": 0.0} for a in SLEEVE_ACTIONS}
    buy_amt = sell_amt = 0.0

    def _sell_theme(tid: str, tname: str, reason: str, trigger_action: str = ACT_EXIT) -> int:
        nonlocal sell_amt
        sold = 0
        for action, sl in iter_sleeves(acct):
            for code in sorted(list((sl.get("positions") or {}).keys())):
                pos = sl["positions"].get(code)
                if not pos:
                    continue
                theme_lots = [l for l in pos.get("lots", []) if l.get("theme_id") == tid and l.get("qty", 0) > 0]
                if not theme_lots:
                    continue
                _sync_pos_fields(pos)
                avail = sum(int(l["qty"]) for l in theme_lots if str(l["buy_date"]) < today)
                price, ld, err = _sell_price_and_limit(code, quotes, pos.get("last"), today)
                if err:
                    fills.append({"side": "卖", "code": code, "name": pos["name"], "ok": False, "qty": 0, "price": None, "amount": 0.0,
                                  "sleeve": action, "theme_id": tid, "reason": f"{reason}｜未成交：{err}"})
                    continue
                if ld and price <= ld + 1e-6:
                    fills.append({"side": "卖", "code": code, "name": pos["name"], "ok": False, "qty": 0, "price": price, "amount": 0.0,
                                  "sleeve": action, "theme_id": tid, "reason": f"{reason}｜未成交：跌停封板（现价 {price} ≤ 跌停价 {ld}）顺延补卖"})
                    continue
                if avail <= 0:
                    fills.append({"side": "卖", "code": code, "name": pos["name"], "ok": False, "qty": 0, "price": price, "amount": 0.0,
                                  "sleeve": action, "theme_id": tid, "reason": f"{reason}｜当日买入受 T+1 锁定（{sum(int(l['qty']) for l in theme_lots)} 股今日不可卖），顺延下轮优先补卖"})
                    continue
                gross = round(avail * price, 2)
                fee = round(gross * COST_SIDE, 2)
                remain = avail
                cost_sold = 0.0
                new_lots = []
                for l in sorted(pos["lots"], key=lambda x: (x["buy_date"], 0)):
                    if remain > 0 and l.get("theme_id") == tid and str(l["buy_date"]) < today:
                        take = min(int(l["qty"]), remain)
                        remain -= take
                        cost_sold += take * float(l["cost_px"])
                        left = int(l["qty"]) - take
                        if left > 0:
                            new_lots.append(dict(l, qty=left))
                    else:
                        new_lots.append(dict(l))
                pos["lots"] = new_lots
                _sync_pos_fields(pos)
                pos["last"] = price
                sl["cash"] = round(float(sl["cash"]) + gross - fee, 2)
                sl["realized_pnl"] = round(float(sl.get("realized_pnl", 0.0)) + (gross - fee) - cost_sold, 2)
                st = stats_by_sleeve[action]
                st["n_sell"] += 1
                st["sell_amt"] += gross
                sell_amt += gross
                sold += 1
                rec = {"ts": now_str, "side": "卖", "code": code, "name": pos["name"], "theme_id": tid,
                       "theme_name": tname or pos.get("theme_name") or "", "layer": pos.get("layer"),
                       "sleeve": action, "strategy": action, "action_label": trigger_action,
                       "price": round(price, 4), "qty": avail, "amount": gross, "fee": fee, "net_cash": round(gross - fee, 2),
                       "realized_pnl": round((gross - fee) - cost_sold, 2),
                       "slot": sig.get("slot_label"), "signal_id": sid, "reason": reason}
                sl["trades"].append(rec)
                fills.append({"side": "卖", "code": code, "name": pos["name"], "ok": True, "qty": avail, "price": round(price, 4),
                              "amount": gross, "fee": fee, "sleeve": action, "theme_id": tid, "reason": reason})
                if pos.get("qty", 0) <= 0:
                    del sl["positions"][code]
        return sold

    def _cleanup_empty_and_state():
        for _a, sl in iter_sleeves(acct):
            for code in list((sl.get("positions") or {}).keys()):
                p = sl["positions"][code]
                _sync_pos_fields(p)
                if p.get("qty", 0) <= 0:
                    del sl["positions"][code]
        alive_tids = {l.get("theme_id") for _a, _c, p in iter_positions(acct) for l in p.get("lots", []) if l.get("qty", 0) > 0}
        acct["theme_state"] = {t: v for t, v in acct.get("theme_state", {}).items() if t in alive_tids}
        acct["pending_exits"] = [t for t in acct.get("pending_exits") or [] if t in alive_tids]
        acct["pending_exit"] = bool(acct["pending_exits"])

    # 1) 先补卖上轮未卖完的 pending_exits（按题材）
    pending_set = set(acct.get("pending_exits") or [])
    for tid in sorted(list(pending_set)):
        tname = tid
        for _a, sl in iter_sleeves(acct):
            for p in (sl.get("positions") or {}).values():
                if any(l.get("theme_id") == tid for l in p.get("lots", [])):
                    tname = p.get("theme_name") or tid
                    break
        _sell_theme(tid, tname, "清仓离场补卖（上轮 T+1 锁定/跌停未成交部分）", ACT_EXIT)
        if _theme_lot_qty(acct, tid) <= 0:
            acct["pending_exits"] = [t for t in acct.get("pending_exits") or [] if t != tid]
    _cleanup_empty_and_state()

    # 2) 按题材执行 exit_plans（legacy 信号保留全清语义）
    exit_plans = sig.get("exit_plans") or []
    legacy_sell_all = any(ep.get("legacy_sell_all") for ep in exit_plans)
    if legacy_sell_all:
        tids_all = sorted({l.get("theme_id") for _a, _c, p in iter_positions(acct) for l in p.get("lots", []) if l.get("theme_id")})
        for tid in tids_all:
            _sell_theme(tid, "", f"清仓离场全卖（{sig.get('theme_short_name', '')} 触发退出纪律）", ACT_EXIT)
            if _theme_lot_qty(acct, tid) > 0 and tid not in acct["pending_exits"]:
                acct["pending_exits"].append(tid)
    else:
        for ep in exit_plans:
            tid = ep["theme_id"]
            if tid in (acct.get("pending_exits") or []):
                continue
            _sell_theme(tid, ep.get("name") or ep.get("short_name") or "", f"清仓离场·按题材纪律卖出（{ep.get('short_name', '')}）：{ep.get('reason', '')}", ACT_EXIT)
            if _theme_lot_qty(acct, tid) > 0 and tid not in acct["pending_exits"]:
                acct["pending_exits"].append(tid)
    _cleanup_empty_and_state()
    exiting = set(acct.get("pending_exits") or [])

    # 3) 并行执行所有买入计划（各自分仓独立现金、独立持仓、独立流水）
    buy_plans = sig.get("buy_plans") or []
    for bp in buy_plans:
        action = bp.get("action")
        tid = bp.get("theme_id")
        if action not in SLEEVE_ALLOC or not tid:
            continue
        if tid in exiting:
            fills.append({"side": "买", "code": "", "name": bp.get("short_name", ""), "ok": False, "qty": 0, "price": None, "amount": 0.0,
                          "sleeve": action, "theme_id": tid, "reason": f"题材 {bp.get('short_name', tid)} 处于清仓补卖中，本轮不新买"})
            continue
        sl = acct["sleeves"][action]
        targets = [t for t in (bp.get("plan") or {}).get("targets", []) if t.get("per_amt")]
        for t in targets:
            code = t["code"]
            tgt_amt = float(t["target_amt"])
            pos = sl["positions"].get(code)
            if pos and pos.get("qty", 0) > 0:
                _sync_pos_fields(pos)
                cur_mv = pos["qty"] * float((quotes.get(code) or {}).get("price") or pos.get("last") or 0.0)
                if cur_mv >= tgt_amt * 0.90:
                    fills.append({"side": "买", "code": code, "name": t["name"], "ok": False, "qty": 0, "price": None, "amount": 0.0,
                                  "sleeve": action, "theme_id": tid,
                                  "reason": f"{SLEEVE_LABEL[action]}已持有 {pos['qty']} 股（市值约 {cur_mv/10000:.1f} 万）覆盖目标 {tgt_amt/10000:.0f} 万，不重复买入"})
                    continue
                want_amt = tgt_amt - cur_mv
                reason_extra = f"{action}·{bp['short_name']}｜已有市值 {cur_mv/10000:.1f} 万，补足至目标 {tgt_amt/10000:.0f} 万（补差额）"
            else:
                want_amt = tgt_amt
                reason_extra = f"{action}·{bp['short_name']}｜{action}买入目标 {tgt_amt/10000:.0f} 万"

            price, lu, err = _buy_price_and_limit(code, quotes, today)
            if err:
                fills.append({"side": "买", "code": code, "name": t["name"], "ok": False, "qty": 0, "price": price, "amount": 0.0,
                              "sleeve": action, "theme_id": tid, "reason": f"{reason_extra}｜未成交：{err}"})
                continue
            if lu and price >= lu - 1e-6:
                fills.append({"side": "买", "code": code, "name": t["name"], "ok": False, "qty": 0, "price": price, "amount": 0.0,
                              "sleeve": action, "theme_id": tid, "reason": f"{reason_extra}｜未成交：涨停封板（现价 {price} ≥ 涨停价 {lu}）买不进"})
                continue

            max_by_cash = sl["cash"] / (1.0 + COST_SIDE)
            spend_cap = min(want_amt / (1.0 + COST_SIDE), max_by_cash)
            lot_qty = int(spend_cap // (price * LOT)) * LOT
            if lot_qty < LOT:
                fills.append({"side": "买", "code": code, "name": t["name"], "ok": False, "qty": 0, "price": price, "amount": 0.0,
                              "sleeve": action, "theme_id": tid,
                              "reason": f"{reason_extra}｜未成交：{SLEEVE_LABEL[action]}可用现金 {sl['cash']:,.0f} 元 / 补差额不足一手（100股）"})
                continue
            gross = round(lot_qty * price, 2)
            fee = round(gross * COST_SIDE, 2)
            sl["cash"] = round(float(sl["cash"]) - gross - fee, 2)
            if sl["cash"] < -0.01:
                sl["cash"] = round(sl["cash"] + gross + fee, 2)
                continue
            lot_cost_px = (gross + fee) / lot_qty
            if pos is None:
                pos = {"code": code, "name": t["name"], "theme_id": tid, "theme_name": bp["short_name"],
                       "layer": t["layer"], "qty": 0, "lots": [], "cost_amt": 0.0, "cost_px": 0.0,
                       "first_buy_ts": now_str, "last": price, "src_action": action, "sleeve": action}
                sl["positions"][code] = pos
            pos["lots"].append({"qty": lot_qty, "buy_date": today, "cost_px": float(lot_cost_px),
                                "theme_id": tid, "theme_name": bp["short_name"], "layer": t["layer"], "sleeve": action})
            pos["last"] = price
            _sync_pos_fields(pos)

            tstate = acct.setdefault("theme_state", {}).setdefault(tid, {"upgraded_trend": False})
            if bp.get("stage") in (sc.STAGE_L1, sc.STAGE_L2) or action in (ACT_HEAVY, ACT_LIGHT):
                tstate["upgraded_trend"] = True

            st = stats_by_sleeve[action]
            st["n_buy"] += 1
            st["buy_amt"] += gross
            buy_amt += gross
            rec = {"ts": now_str, "side": "买", "code": code, "name": t["name"], "theme_id": tid,
                   "theme_name": bp["short_name"], "layer": t["layer"], "sleeve": action, "strategy": action,
                   "action_label": action, "price": round(price, 4), "qty": lot_qty, "amount": gross, "fee": fee,
                   "net_cash": round(-(gross + fee), 2), "slot": sig.get("slot_label"), "signal_id": sid, "reason": reason_extra}
            sl["trades"].append(rec)
            fills.append({"side": "买", "code": code, "name": t["name"], "ok": True, "qty": lot_qty, "price": round(price, 4),
                          "amount": gross, "fee": fee, "sleeve": action, "theme_id": tid, "reason": reason_extra})

    _cleanup_empty_and_state()
    acct["applied_signal_ids"].append(sid)

    n_buy = sum(s["n_buy"] for s in stats_by_sleeve.values())
    n_sell = sum(s["n_sell"] for s in stats_by_sleeve.values())
    _record_equity(acct, now_str, quotes)

    parts = []
    for a in SLEEVE_ACTIONS:
        st = stats_by_sleeve[a]
        if st["n_buy"] or st["n_sell"]:
            seg = []
            if st["n_buy"]:
                seg.append(f"买{st['n_buy']}笔/{st['buy_amt']:,.0f}元")
            if st["n_sell"]:
                seg.append(f"卖{st['n_sell']}笔/{st['sell_amt']:,.0f}元")
            parts.append(f"{a}：" + "、".join(seg))
    if n_buy or n_sell:
        summary = ("多题材并行 · " if n_buy and len([1 for s in stats_by_sleeve.values() if s['n_buy']]) >= 2 else "") + "；".join(parts)
    elif exit_plans:
        summary = "清仓离场信号触发，但相关题材已无可卖持仓（或全部无法成交，见明细）"
    elif buy_plans:
        summary = "有买入信号但均未新增成交（已足额/涨停封板/分仓现金约束，详见执行明细）"
    else:
        summary = f"保持观察：当日无买入/清仓执行（继续跟踪现有 {sum(1 for _ in iter_positions(acct))} 只持仓）"
    if acct.get("pending_exit"):
        summary += f"；待补卖题材 {len(acct['pending_exits'])} 个（T+1/跌停），下轮优先补卖"
    if fills and all(not f.get("ok") for f in fills) and (buy_plans or exit_plans):
        summary += "（目标均已足额/涨停封板/现金约束未新增成交，详见下方执行明细）"

    res = {"skipped_duplicate": False, "summary_text": summary, "fills": fills,
           "n_buy": n_buy, "n_sell": n_sell, "buy_amt": round(buy_amt, 2), "sell_amt": round(sell_amt, 2),
           "cash_after": _total_cash(acct), "by_sleeve": stats_by_sleeve}
    acct["last_exec"] = {"ts": now_str, "slot": sig.get("slot_label"), "action": sig.get("action"),
                         "summary": summary, "fills": fills, "by_sleeve": stats_by_sleeve}
    return res


def _record_equity(acct: dict, now_str: str, quotes: dict) -> None:
    for _a, sl in iter_sleeves(acct):
        ss = mark_sleeve(sl, quotes, now_str)
        rec = {"ts": now_str, "date": now_str[:10], "equity": ss["equity"], "cash": ss["cash"], "mv": ss["mv"], "pnl": ss["pnl"]}
        eq = sl.setdefault("equity", [])
        if eq and eq[-1]["ts"] == now_str:
            eq[-1] = rec
        else:
            eq.append(rec)
    st = mark_account(acct, quotes, now_str)
    rec = {"ts": now_str, "date": now_str[:10], "equity": st["equity"], "cash": st["cash"], "mv": st["mv"], "pnl": st["pnl"]}
    eq = acct.setdefault("equity", [])
    if eq and eq[-1]["ts"] == now_str:
        eq[-1] = rec
    else:
        eq.append(rec)
