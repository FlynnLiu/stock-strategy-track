#!/usr/bin/env python3
"""point-track · 三套模拟仓（策略1 / 策略2 / 策略3，2026-12-27 起统一为三策略体系）

三个账户互不干扰，各自独立记账（初始本金 = AMOUNT × 标的数，单只单笔额度 AMOUNT = 100 万元）：
  · account_user   策略1 · 用户基准（5日线，内部键 user）
  · account_s2     策略2 · 新策略2（5日线防贴顶增强 + 2×ATR 自适应止损，内部键 s2）
  · account_third  策略3 · 60min（60m MACD + BOLL 中轨，内部键 third）

规则（生产统一口径）：
  · 单笔买入预算 AMOUNT（100 万元）；若一手（100 股）金额已超过预算，则按一手成交
  · 按各策略 ENTRY_TIMING 窗口与确认根数建仓；一次买满（分批比例 TRANCHE2_FRAC_BY 全为 0）
  · 同一标的同一策略同时只持有一笔；卖出/欠单/15:00 收盘 bar 不成交等规则见 service.py

每笔操作都会**另写**一份流水，供事后复盘：
"""
from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
DATA = HERE / "data"
RUN = DATA / "run"

# 单只标的的目标仓位（2026-12-02 由 10 万上调至 **100 万**）
#
# 为什么上调：10 万/只时，高价股（如深南电路 272 元、一手 2.7 万）
# 扣掉半仓后常常「差几百块不足一手」，导致分批建仓退化成一笔买满，
# 或调仓时因为凑不齐一手而卡住 —— 用户 2026-12-02 明确要求放大本金解决。
#
# 100 万/只后：半仓 50 万，一手 ≤50 万 的标的都能正常分批（含 272 元的深南电路：
# 50 万可买 18 手）；一手 >50 万 的标的在 A 股极少（需股价 >5000 元）。
#
# ⚠️ 改动本值后**必须重建模拟仓**（rebuild_accounts.py），
#    否则账本里的 init_cash / 持仓数量与新的额度不匹配，页面会显示错乱。
AMOUNT = 1000000.0
COMM, MIN_COMM = 0.00025, 5.0
STAMP = 0.0005

ACCOUNTS = {
    "user": {"name": "策略1 · 用户基准", "file": "account_user.json"},
    "s2": {"name": "策略2 · 5日线防贴顶", "file": "account_s2.json"},
    "third": {"name": "策略3 · 60min", "file": "account_third.json"},
    "fourth": {"name": "策略4 · 资金流CMF", "file": "account_fourth.json"},
}


def _path(key: str) -> Path:
    return DATA / ACCOUNTS[key]["file"]


def _log_path(key: str) -> Path:
    return RUN / f"account_{key}.log"


def _csv_path(key: str) -> Path:
    return RUN / f"account_{key}.csv"


CSV_COLS = ["ts", "account", "side", "code", "name", "qty", "price", "amount", "fee",
            "cash_after", "pnl", "pnl_pct", "entry_price", "entry_ts", "hold", "entry_atr", "reason"]


def _hold_desc(entry_ts: str, ts: str) -> str:
    """持有时间（按分钟换算成「N天N小时N分」，跨日也准）"""
    try:
        a = datetime.strptime(entry_ts, "%Y-%m-%d %H:%M")
        b = datetime.strptime(ts, "%Y-%m-%d %H:%M")
    except Exception:                          # noqa: BLE001
        return "—"
    mins = int((b - a).total_seconds() // 60)
    if mins < 0:
        return "—"
    d, rem = divmod(mins, 1440)
    h, m = divmod(rem, 60)
    if d:
        return f"{d}天{h}小时"
    if h:
        return f"{h}小时{m}分"
    return f"{m}分"


JOURNAL_ENABLED = True   # False 时禁止向 .log/.csv 追加写（重放/dry-run 专用保险丝）


def journal(key: str, acc: dict, rec: dict) -> None:
    """记一笔流水到 <仓>.log 与 <仓>.csv（只追加，不覆盖）"""
    if not JOURNAL_ENABLED:
        return
    RUN.mkdir(parents=True, exist_ok=True)

    lp = _log_path(key)
    if rec["side"] in ("buy", "add"):
        tag = "买入" if rec["side"] == "buy" else "补仓"
        line = (f"{rec['ts']} | {tag} | {rec['code']} {rec['name']} | {rec['qty']}股 @ "
                f"{rec['price']:.3f} | 金额 {rec['amount']:.2f} | 佣金 {rec['fee']:.2f} | "
                f"余额 {acc['cash']:.2f} | {rec['reason']}")
    elif rec["side"] == "note":
        line = f"{rec['ts']} | 备注 | {rec['code']} {rec['name']} | {rec['reason']}"
    else:
        line = (f"{rec['ts']} | 卖出 | {rec['code']} {rec['name']} | {rec['qty']}股 @ "
                f"{rec['price']:.3f} | 金额 {rec['amount']:.2f} | 费用 {rec['fee']:.2f} | "
                f"盈亏 {rec.get('pnl', 0):+.2f} ({rec.get('pnl_pct', 0):+.2f}%) | "
                f"持有 {rec.get('hold', '—')} | 余额 {acc['cash']:.2f} | {rec['reason']}")
    old = lp.read_text(encoding="utf-8") if lp.exists() else ""
    with open(lp, "a", encoding="utf-8") as f:
        if old and not old.endswith("\n"):
            f.write("\n")
        f.write(line + "\n")

    cp = _csv_path(key)
    new = not cp.exists() or cp.stat().st_size == 0
    with open(cp, "a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLS)
        if new:
            w.writeheader()
        w.writerow({c: rec.get(c, "") for c in CSV_COLS} | {"account": key,
                                                            "cash_after": round(acc["cash"], 2)})


def backfill_journal(key: str, acc: dict) -> None:
    """首次启用日志时，把 JSON 里已有的成交补写成流水（不重复追加）"""
    trades = acc.get("trades") or []
    if not trades or _csv_path(key).exists():
        return
    cash = (acc.get("meta") or {}).get("init_cash") or 0.0
    for t in trades:
        rec = dict(t)
        if t["side"] == "buy":
            cash -= t["amount"] + t["fee"]
        else:
            cash += t["amount"] - t["fee"]
        rec["cash_after"] = round(cash, 2)
        rec.setdefault("hold", _hold_desc(t.get("entry_ts", t["ts"]), t["ts"])
                       if t["side"] == "sell" else "")
        journal(key, {"cash": cash}, rec)


def load(key: str) -> dict:
    p = _path(key)
    if p.exists():
        try:
            acc = json.loads(p.read_text(encoding="utf-8"))
            acc.setdefault("meta", {})["key"] = key     # 供 buy/sell 写日志时识别仓库
            return acc
        except Exception:                      # noqa: BLE001
            pass
    return {"meta": {"key": key, "name": ACCOUNTS[key]["name"],
                     "start": datetime.now().strftime("%Y-%m-%d"),
                     "init_cash": None, "amount_per_trade": AMOUNT},
            "cash": None, "positions": {}, "trades": [], "equity": []}


SWING_COLS = ["account", "code", "name", "buy_ts", "sell_ts", "hold_days",
              "buy_price", "sell_price", "qty", "pnl", "pnl_pct", "fee", "reason"]


def export_swings(key: str, acc: dict) -> None:
    """把「波段（买入→卖出）」导成 CSV，供 Excel 复盘

    与 account_<key>.csv（逐笔委托流水）互补：那是每个买卖动作一条，
    这是每个**完整回合**一条，可直接算平均收益率、盈亏比、持有天数分布。
    """
    try:
        RUN.mkdir(parents=True, exist_ok=True)
        rows = pair_swings(acc)
        with open(RUN / f"swings_{key}.csv", "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=SWING_COLS)
            w.writeheader()
            for r in rows:
                hd = _hold_days(r["buy_ts"], r["sell_ts"])
                w.writerow({
                    "account": key, "code": r["code"], "name": r["name"],
                    "buy_ts": r["buy_ts"], "sell_ts": r["sell_ts"],
                    "hold_days": (round(hd, 2) if hd is not None else ""),
                    "buy_price": r["buy"], "sell_price": r["sell"], "qty": r["qty"],
                    "pnl": r["pnl"], "pnl_pct": r["pnl_pct"],
                    "fee": r["fee"], "reason": r["reason"],
                })
    except Exception:                          # noqa: BLE001
        pass                                    # 导出失败不该影响记账


def save(key: str, acc: dict) -> None:
    _path(key).parent.mkdir(parents=True, exist_ok=True)
    _path(key).write_text(json.dumps(acc, ensure_ascii=False, indent=1), encoding="utf-8")
    export_swings(key, acc)


def initial_cash(n_stocks: int) -> float:
    """初始本金 = 单笔 5 万 × 标的数

    这样每个账户都有足够额度在全部标的上各建一笔 5 万仓位，
    三个账户起点一致、可直接横向比较（不按已持仓折算，简单可复现）。
    """
    return AMOUNT * max(1, n_stocks)


def init_if_needed(key: str, n_stocks: int) -> dict:
    acc = load(key)
    if acc.get("cash") is None:
        cash = initial_cash(n_stocks)
        acc["cash"] = cash
        acc["meta"]["init_cash"] = cash
        acc["equity"] = [{"ts": datetime.now().strftime("%Y-%m-%d %H:%M"),
                          "total": cash, "mv": 0.0}]
        save(key, acc)
    backfill_journal(key, acc)          # 老仓补流水（已有 csv 则跳过）
    return acc


# ---------------------------------------------------------------------------
# 分批建仓（2026-11-23 启用）
#
# 动机：回测显示「入场当天即反转」的假入场平均 −1.18%、胜率 23.7%，
# 而稳定入场 +1.34%、胜率 37.0%。但没人能提前知道哪个是假的。
# 于是不预测，改为**结构性限制伤害**：首信号只买一半，等 TRANCHE_WAIT_BARS 根
# 30min bar 后信号仍成立才补满。
#
# 实测（106 只 / 6 个月）：回撤 −21.92% → −18.53%（改善 3.4pt），收益 7.41% → 7.72%，
# 收益/回撤 0.34 → 0.42。补仓间隔 1~5 根**全部有效**（回撤单调改善到 −17.83%），
# 参数不敏感 —— 这点比「冷却期峰值在 8~10 根」稳健得多，故采用。
# ---------------------------------------------------------------------------
# 2026-11-24 按策略分别配置（原为全局 0.5，两个策略共用）
#
# 实测（45 只池，`bt_tranche` 引擎，该引擎用 fracs=[1.0] 可复现原 run_one 到 0.0000pt）：
#   策略1（趋势跟随）：一次买满 4.60% / 分批2 5.11%（t=+0.60）→ **分批略好，保留**
#   策略2（超跌反弹）：一次买满 **9.53%** / 分批2 5.87%（t=−1.98）/ 时间驱动分批 6.97%（t=−2.79）
#     → **分批明确有害，关闭**
#
# 为什么策略2 分批有害：超跌反弹的买点就是「第一次触及超跌+反弹确认」的那一刻，
# 价格随后上行，第二批必然买得更贵 —— 分批等于系统性抬高成本。
# 而策略1 是趋势跟随，回调中加仓反而摊低成本，所以分批不亏。
# 2026-11-24 策略1 也关闭分批：改为尾盘建仓后，窗口内最多 2 根 bar，
# 原 wait=2 会让第二批落到**次日**（实测芒果超媒 31.36→次日 32.22、景旺电子 57.06→61.77，
# 变成隔夜追高）。改 wait=1（14:00 半仓/14:30 半仓）实测 8.76% ≈ 一次买满 8.75%，
# 回撤只小 0.8pt，但 bootstrap CI 反而含 0（显著性下降）→ 不值得为它增加状态复杂度。
# 2026-11-24 双池重叠也关闭分批（用户决定）。
# 依据：both 在「立即建仓」下——一次买满 8.95% / 分批2 6.43%，
# 收益差 2.5pt 而收益/回撤比 0.87 vs 0.85 基本持平 → 分批没有换来风险优势。
# 与策略2 的结论一致：分批对「进场即最优」的策略是有害的（第二批必然更贵）。
TRANCHE2_FRAC_BY = {"user": 0.0, "s2": 0.0, "third": 0.0, "fourth": 0.0}
# ⚠️ 只在「调用方没传 strategy」时兜底。所有实际调用点都已显式传 strategy，
# 因此取 0.0（= 一次买满）作为兜底 —— 宁可满仓，也不要因为漏传参数而静默变成半仓
# （半仓过夜看起来像"轻仓保守"，实际是 bug，且很难从账面上看出来）。
TRANCHE2_FRAC = 0.0
TRANCHE_WAIT_BARS = 2    # 首笔之后，需再过几根「不同的」30min bar 才补满


def tranche_frac(strategy: str) -> float:
    """该策略的分批比例（0 = 关闭分批，一次买满）"""
    return TRANCHE2_FRAC_BY.get(strategy, TRANCHE2_FRAC)


def buy(acc: dict, code: str, name: str, price: float, ts: str,
        reason: str = "", amount: float | None = None,
        strategy: str | None = None,
        entry_atr: float | None = None) -> dict | None:
    """买入。amount 默认 = AMOUNT；分批时传 AMOUNT*(1-tranche_frac(strategy))。"""
    if code in acc["positions"]:
        return None
    budget = AMOUNT if amount is None else amount
    lot_cost = price * 100
    lots = 1 if lot_cost > budget else max(1, int(budget // lot_cost))
    qty = lots * 100
    gross = qty * price
    fee = max(gross * COMM, MIN_COMM)
    need = gross + fee
    if acc["cash"] < need:
        lots = int(acc["cash"] / (price * 100 * (1 + COMM)))
        if lots < 1:
            return None
        qty = lots * 100
        gross = qty * price
        fee = max(gross * COMM, MIN_COMM)
        need = gross + fee
        if acc["cash"] < need:
            return None
    acc["cash"] -= need
    pos = {"code": code, "name": name, "qty": qty, "cost": round(price, 3),
           "entry_ts": ts, "entry_reason": reason, "peak": round(price, 3)}
    # 策略2 ATR 自适应止损需要入场 bar 的 30m ATR14（复权尺度），持久化进持仓供出场与对账复算
    if entry_atr and entry_atr > 0:
        pos["entry_atr"] = round(float(entry_atr), 6)
    # 只有「确实只买了首批」才挂待补仓标记。
    # ⚠️ 必须判 amount 是否真的小于 AMOUNT —— 否则满仓买入（如双池重叠仓）也会挂标记，
    # 下一轮 step_tranche 会再加 50%，变成 150% 仓位。
    _frac = tranche_frac(strategy) if strategy else TRANCHE2_FRAC
    _partial = amount is not None and amount < AMOUNT - 1e-9
    if _frac > 0 and _partial:
        # 分批的前提：**半仓额度买得起至少 1 手**。买不起就只能一次性建仓
        # （典型：中际旭创 417 元 → 一手 41700 > 半仓 25000；寒武纪 915 元一手 9 万+）。
        # 这种仓位必须显式标记，否则看起来像"忘了补仓"。
        if lot_cost > budget:
            pos["oneshot"] = True
            pos["oneshot_why"] = f"一手 {lot_cost:,.0f} 元 > 半仓额度 {budget:,.0f} 元"
        else:
            pos["pending"] = {"frac": _frac, "need": TRANCHE_WAIT_BARS,
                              "seen": 0, "last_bar": None}
    acc["positions"][code] = pos
    rec = {"ts": ts, "code": code, "name": name, "side": "buy",
           "qty": qty, "price": round(price, 3),
           "amount": round(gross, 2), "fee": round(fee, 2),
           "reason": reason}
    acc["trades"].append(rec)
    journal(acc["meta"]["key"], acc, rec)
    return acc["positions"][code]


def step_tranche(acc: dict, code: str, price: float, ts: str,
                 bar_dt: str | None, signal: str | None,
                 can_buy: bool = True) -> dict | None:
    """分批建仓的第二批：按「不同的 30min bar 数」倒计时，到时补满

    调用时机：每轮轮询，对该标的是否「仍在买入池」判完之后。
      · signal 不是 buy → **取消待补**（首个信号没守住，就停在半仓，不再加）
      · signal 是 buy  → 累计见过的不同 bar 数；达到 need 就补满
    返回补仓的成交记录（没补则 None）。
    """
    pos = acc.get("positions", {}).get(code)
    if not pos:
        return None
    pend = pos.get("pending")
    # 涨停封板时补不了仓 → 保持 pending 等下一根 bar（不是取消！）
    # 2026-11-23 踩到：漏了这一层，拓普集团/风华高科的补仓都成交在涨停价上。
    if pend and not can_buy:
        return None
    if not pend or signal != "buy":
        if pend and signal != "buy":
            # 信号没守住：撤销待补，仓位保持半仓（不加、也不减）
            pos.pop("pending", None)
            rec = {"ts": ts, "code": code, "name": pos["name"], "side": "note",
                   "qty": 0, "price": round(price, 3), "amount": 0.0, "fee": 0.0,
                   "reason": "分批取消：信号未持续，维持半仓"}
            acc["trades"].append(rec)
            journal(acc["meta"]["key"], acc, rec)
        return None
    if bar_dt and bar_dt != pend.get("last_bar"):
        pend["last_bar"] = bar_dt
        pend["seen"] = pend.get("seen", 0) + 1
    if pend.get("seen", 0) < pend.get("need", TRANCHE_WAIT_BARS):
        return None

    budget = AMOUNT * pend["frac"]
    fill = price
    lot_cost = fill * 100
    lots = 1 if lot_cost > budget else max(1, int(budget // lot_cost))
    qty = lots * 100
    gross = qty * fill
    fee = max(gross * COMM, MIN_COMM)
    if gross + fee > acc["cash"]:
        lots = int(acc["cash"] / (fill * 100 * (1 + COMM)))
        if lots < 1:
            pos.pop("pending", None)
            return None
        qty = lots * 100
        gross = qty * fill
        fee = max(gross * COMM, MIN_COMM)
        if gross + fee > acc["cash"]:
            pos.pop("pending", None)
            return None
    acc["cash"] -= gross + fee
    total_qty = pos["qty"] + qty
    pos["cost"] = round((pos["cost"] * pos["qty"] + fill * qty) / total_qty, 3)
    pos["qty"] = total_qty
    pos["peak"] = max(pos.get("peak") or 0, fill)
    # T+1 用较晚的日期（保守：宁可晚一天可卖，也不产生非法成交）
    if ts[:10] > (pos.get("entry_ts") or "")[:10]:
        pos["entry_ts"] = ts
    pos.pop("pending", None)
    rec = {"ts": ts, "code": code, "name": pos["name"], "side": "add",
           "qty": qty, "price": round(fill, 3),
           "amount": round(gross, 2), "fee": round(fee, 2),
           "reason": f"分批补仓（信号持续 {pend.get('need')} 根）"}
    acc["trades"].append(rec)
    journal(acc["meta"]["key"], acc, rec)
    return rec


def t1_locked(pos: dict, ts: str) -> bool:
    """A 股 **T+1**：当天买入的股票当天不能卖出 → 返回 True 表示被锁

    按**自然日**比较建仓日与拟卖出日（`YYYY-MM-DD`）。当日买入当日不可卖，
    次一交易日起可卖 —— 中间遇到周末/节假日不需要特判，因为卖出信号只在
    交易日盘中才会触发，只要日期不同就说明已经过了结算。
    """
    entry = (pos.get("entry_ts") or "")[:10]
    day = (ts or "")[:10]
    if not entry or not day:
        return False            # 拿不到建仓日就不拦（宁可漏拦，不要凭空卡单）
    return entry == day


def sell(acc: dict, code: str, price: float, ts: str, reason: str = "",
         force: bool = False) -> dict | None:
    """卖出。**默认遵守 T+1**：当天买入的当天不能卖，此时返回 None 且不动账户

    `force=True` 仅供离线修正脚本使用（重放历史成交时按"次日"结算）。
    """
    pos = acc["positions"].get(code)
    if not pos:
        return None
    if not force and t1_locked(pos, ts):
        return {"blocked": "t1", "code": code, "name": pos.get("name", ""),
                "entry_ts": pos.get("entry_ts", ""), "ts": ts}
    gross = pos["qty"] * price
    fee = max(gross * COMM, MIN_COMM) + gross * STAMP
    proceeds = gross - fee
    acc["cash"] += proceeds
    pnl = proceeds - (pos["qty"] * pos["cost"])
    pnl_pct = pnl / (pos["qty"] * pos["cost"]) * 100 if pos["cost"] else 0
    # ⚠️ peak 必须记进流水（2026-12-01 修）：
    # 出场判定里的「盈利保护」是 `price / peak - 1 <= -profit_trail`，
    # 校验/复盘时必须知道**当时的 peak 是多少**才能复现判定。
    # 此前流水不含 peak → verify 只能瞎猜（曾经错用卖出价当 cost，dd 恒为 0），
    # 或漏传 peak 导致盈利保护永不触发 → 校验比账本宽松，漏报真问题。
    # 峰值从持仓里取（mark 每轮用实时价更新），缺失时退化为成本价。
    rec = {"ts": ts, "code": code, "name": pos["name"], "side": "sell",
           "qty": pos["qty"], "price": round(price, 3),
           "amount": round(gross, 2), "fee": round(fee, 2),
           "pnl": round(pnl, 2), "pnl_pct": round(pnl_pct, 2),
           "entry_price": pos["cost"], "entry_ts": pos.get("entry_ts", ""),
           "peak": round(pos.get("peak") or pos["cost"], 3),
           "entry_atr": pos.get("entry_atr"),
           "hold": _hold_desc(pos.get("entry_ts", ""), ts),
           "reason": reason}
    acc["trades"].append(rec)
    journal(acc["meta"]["key"], acc, rec)
    del acc["positions"][code]
    return {"pnl": pnl, "pnl_pct": pnl_pct}


def mark(acc: dict, price_map: dict[str, float], ts: str) -> dict:
    """按最新价估值，追加净值点（同日同分钟去重由调用方保证）"""
    mv = 0.0
    for code, pos in acc["positions"].items():
        px = price_map.get(code) or pos["cost"]
        pos["peak"] = max(pos.get("peak", px), px)
        pos["last"] = round(px, 3)
        pos["mkt_val"] = round(px * pos["qty"], 2)
        pos["pnl_pct"] = round((px / pos["cost"] - 1) * 100, 2) if pos["cost"] else 0
        mv += px * pos["qty"]
    total = acc["cash"] + mv
    acc["meta"]["last_mark"] = ts
    acc["meta"]["market_value"] = round(mv, 2)
    acc["meta"]["total"] = round(total, 2)
    # 同一分钟只保留**最新**一个点（覆盖而非追加）。
    # 为什么：手动刷新 / 服务重启 / 定时轮询三者可能在同一分钟各 mark 一次，
    # 无条件 append 会让净值曲线出现同时间戳的两个值 —— 图上表现为垂直毛刺，
    # 且"净值点唯一"这类校验会报错。2026-11-25 实测一天内积了 4 个重复点。
    _pt = {"ts": ts, "total": round(total, 2), "mv": round(mv, 2)}
    # 二分定位插入位置（ts 为 YYYY-MM-DD HH:MM，字典序即时间序）：
    # 重启回放 / 只读刷新常按 bar_dt（如 10:00）补 mark，而上一笔可能是盘中时刻（如 13:33），
    # 若只比较 [-1] 就会把 10:00 append 到 15:00 后面，造成乱序 + 同 ts 重复。
    _eq = acc["equity"]
    lo, hi = 0, len(_eq)
    while lo < hi:
        mid = (lo + hi) // 2
        if _eq[mid]["ts"] < ts:
            lo = mid + 1
        else:
            hi = mid
    if lo < len(_eq) and _eq[lo]["ts"] == ts:
        _eq[lo] = _pt
    else:
        _eq.insert(lo, _pt)
    acc["equity"] = _eq[-2000:]      # 控制体积
    return acc


def pair_swings(acc: dict) -> list[dict]:
    """把成交配成「波段」（买入 → 卖出），返回每个完整回合

    为什么要配对而不是只读 sell 记录：
      · 老数据（2026-11-20 之前）的 sell 没有 entry_ts，算不出持有时间；
      · 复盘要的是「这一波段从哪天到哪天、拿了多久、赚赔多少」，
        拿 buy/sell 两条流水拼起来才完整。
    配对规则：同一标的按时间顺序 FIFO —— 一个卖出消耗掉它之前最早的一笔未配对买入。
    """
    trades = sorted(acc.get("trades") or [], key=lambda x: x.get("ts", ""))
    pending: dict[str, list[dict]] = {}
    out: list[dict] = []
    for t in trades:
        code = t.get("code")
        if not code:
            continue
        if t.get("side") == "buy":
            pending.setdefault(code, []).append(t)
        elif t.get("side") == "sell":
            lst = pending.get(code) or []
            b = lst.pop(0) if lst else None
            out.append({
                "code": code, "name": t.get("name") or (b or {}).get("name", ""),
                "buy_ts": (b or {}).get("ts") or t.get("entry_ts") or "",
                "sell_ts": t.get("ts", ""),
                "buy": (b or {}).get("price") or t.get("entry_price"),
                "sell": t.get("price"),
                "qty": t.get("qty"),
                "pnl": t.get("pnl", 0.0),
                "pnl_pct": t.get("pnl_pct", 0.0),
                "fee": t.get("fee", 0.0),
                "reason": t.get("reason", ""),
                "matched": b is not None,
            })
    return out


def _hold_days(entry_ts: str, ts: str) -> float | None:
    """持有天数（卖出时间 − 建仓时间），用于「波段」时长统计"""
    try:
        a = datetime.strptime(entry_ts, "%Y-%m-%d %H:%M")
        b = datetime.strptime(ts, "%Y-%m-%d %H:%M")
    except Exception:                          # noqa: BLE001
        return None
    d = (b - a).total_seconds() / 86400
    return d if d >= 0 else None


def summary(acc: dict) -> dict:
    """收益统计

    两套口径，含义完全不同，页面上必须并列展示：

    · `ret`（总收益）= 总资产曲线首尾变化 / 初始本金。**受仓位占比稀释**：
      单笔只投 5 万、而本金是「5 万 × 标的数」（约 530 万），
      所以一笔 −5% 的交易只让总资产动 −0.05%。
    · `avg_pnl_pct`（平均每笔波段收益）= 每个「买入→卖出」回合的收益率算术平均。
      **这才是策略本身的质量**，不被仓位大小稀释。

    2026-11-23 实测就是这个反差：总收益 −0.41%，而 8 笔波段平均 −5.54%
    —— 策略在亏，但因为每笔只占总资金 ~1%，总资产几乎没动。
    """
    eq = acc.get("equity") or []
    base = eq[0]["total"] if eq else (acc.get("meta", {}).get("total") or 0)
    cur = eq[-1]["total"] if eq else 0
    ret = (cur / base - 1) * 100 if base else 0
    closed = [t for t in acc.get("trades", []) if t["side"] == "sell"]
    wins = [t for t in closed if t.get("pnl", 0) > 0]

    # ---------- 波段（买入→卖出）统计 ----------
    swings = pair_swings(acc)
    pcts = [s["pnl_pct"] for s in swings if s.get("pnl_pct") is not None]
    amts = [s.get("pnl", 0.0) for s in swings]
    win_p = [s["pnl_pct"] for s in swings if (s.get("pnl_pct") or 0) > 0]
    loss_p = [s["pnl_pct"] for s in swings if (s.get("pnl_pct") or 0) <= 0]
    holds = [_hold_days(s["buy_ts"], s["sell_ts"]) for s in swings]
    holds = [h for h in holds if h is not None]

    avg_pct = sum(pcts) / len(pcts) if pcts else 0.0
    med_pct = sorted(pcts)[len(pcts) // 2] if pcts else 0.0
    avg_win = sum(win_p) / len(win_p) if win_p else 0.0
    avg_loss = sum(loss_p) / len(loss_p) if loss_p else 0.0
    # 盈亏比 = 平均盈利 / |平均亏损|；某一侧无样本时为 None（不能报 0 或 ∞）
    pl_ratio = (abs(avg_win / avg_loss) if (win_p and loss_p and avg_loss) else None)

    return {
        "ret": round(ret, 2), "total": round(cur, 2), "base": round(base, 2),
        "cash": round(acc.get("cash") or 0, 2),
        "mv": round(acc.get("meta", {}).get("market_value") or 0, 2),
        "n_pos": len(acc.get("positions") or {}),
        "n_trades": len(closed),
        "win": round(len(wins) / len(closed) * 100, 1) if closed else 0.0,
        "realized": round(sum(amts), 2),
        # ---- 波段收益（本次新增）----
        "avg_pnl_pct": round(avg_pct, 2),
        "med_pnl_pct": round(med_pct, 2),
        "avg_win_pct": round(avg_win, 2),
        "avg_loss_pct": round(avg_loss, 2),
        "pl_ratio": (round(pl_ratio, 2) if pl_ratio is not None else None),
        "avg_pnl_amt": round(sum(amts) / len(amts), 0) if amts else 0,
        "best_pct": round(max(pcts), 2) if pcts else 0.0,
        "worst_pct": round(min(pcts), 2) if pcts else 0.0,
        "avg_hold": round(sum(holds) / len(holds), 1) if holds else None,
        # 单笔仓位占当前总资产的比例（解释「为什么单笔 -5% 而总收益几乎不动」）
        "exposure": round((acc.get("meta", {}).get("market_value") or 0) / cur * 100, 1) if cur else 0.0,
        "swings": swings,
    }

