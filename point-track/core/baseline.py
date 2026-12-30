#!/usr/bin/env python3
"""point-track · 逐只「波段盈亏 / 累计超额 / 累计总收益」（底池页用）

用户要求（2026-12-03）：
> 波段追踪标的每行展示 vs 基线的超额，基线为 11-20 收盘价买入持有不动；
> 显示波段盈亏列，计算从买入到卖出（或至今）的波段盈亏；
> 显示累计总收益列，即需要包含波段盈亏、累计超额收益、累计总收益三列。
>
> 补充（同日，最终确认）：基线是 **满仓（100 万）** 持有不动。

三列的定义：

| 列 | 口径 |
|---|---|
| **波段盈亏** | 该标的**累计**的交易盈亏（金额）= 市值 − 净投入。策略1 是「全进全出、同一时刻只持一笔」，所以这个数天然就是「买入→卖出（或至今）」的累加 |
| **累计超额收益** | 波段盈亏 − 基线盈亏（基线 = 11-20 收盘价 **满仓 100 万**买入持有不动） |
| **累计总收益** | 波段盈亏 ÷ 单只额度（%）。分母固定为额度、不随成交次数变化，所以能和基线直接比 |

为什么「波段盈亏」用现金流法（市值 − 净投入）而不是累加每笔 pnl：
    本模块账本的 `trades` 里**卖出记录带 `pnl`**，但买入记录不带；
    而「已实现 pnl 之和 + 当前浮动」需要对当前持仓还原 cost —— 持仓快照里有 cost，
    所以其实两法都对。选现金流法是为了与 daily-track **同一套口径**：

        Σ(市值 − 净投入) = 总市值 − (本金 − 现金) = 账本盈亏

    这条恒等式在三个模块同时成立（`check_*` 会验），口径统一才便于横向对比。

⚠️ 必须按**全池**遍历：从未交易过的标的 actual=0，但基线机会成本不为 0。
"""
from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE.parent / "data"

BASE_DATE = "2026-12-04"      # 基线日（收盘价）—— 2026-12-17 用户要求：12-07 起记录、12-04 收盘为基准（此前 12-01/11-30）

# 🔴 基线仓位 = **满仓（1.0）**（2026-12-03 用户最终确认）
#    基线盈亏 = 额度 × 1.0 × (现价/基线价 − 1)，即「11-20 收盘价满仓买入后一直不动」。
#    ⚠️ 中途曾被改成 4/5（80 万），已按要求改回满仓 —— 不要再自作主张调这个值。
#    注意：满仓对照下，本模块超额天然会偏负，因为账户平均仓位只有 ~33%
#    （策略1 全进全出、只在买入池时持仓），「没满仓」本身就是机会成本。
#    这是**真实的**策略代价，不是算错。
#    2026-12-04 起无「汇总层」需要同步（track-dashboard 已移除），本常量是波段超额的唯一口径。
RATIO = 1.0


def _J(p: Path, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:                                # noqa: BLE001
        return default if default is not None else {}


def base_price(code: str) -> float | None:
    """基线价 = 基线日的日线收盘（前复权，与 30min 同源）"""
    rows = (_J(DATA / f"{code}.json", {}) or {}).get("daily") or []
    day = [b for b in rows if b.get("date") == BASE_DATE]
    try:
        return float(day[-1]["close"]) if day else None
    except (TypeError, ValueError, KeyError):
        return None


def net_inflow(acc: dict) -> dict[str, float]:
    """逐只净投入现金 = Σ(买入金额 + 买入费) − Σ(卖出金额 − 卖出费)"""
    net: dict[str, float] = {}
    for t in acc.get("trades") or []:
        code = t.get("code")
        if not code:
            continue
        amt = float(t.get("amount") or 0.0)
        fee = float(t.get("fee") or 0.0)
        net[code] = net.get(code, 0.0) + ((amt + fee) if t.get("side") == "buy"
                                          else -(amt - fee))
    return net


def round_trips(acc: dict) -> dict[str, int]:
    """逐只完成的往返次数（卖出笔数），仅用于展示「交易过几次」"""
    out: dict[str, int] = {}
    for t in acc.get("trades") or []:
        if t.get("side") == "sell":
            out[str(t.get("code"))] = out.get(str(t.get("code")), 0) + 1
    return out


def _last_bar(code: str) -> float | None:
    rows = (_J(DATA / f"{code}.json", {}) or {}).get("m30") or []
    try:
        return float(rows[-1]["close"]) if rows else None
    except (TypeError, ValueError, KeyError):
        return None


def per_symbol(acc: dict | None, wl: list[dict], quota: float,
               px: dict[str, float] | None = None) -> dict[str, dict]:
    """逐只三列：波段盈亏 / 基线盈亏 / 累计超额 / 累计总收益

    `px`：全池现价（来自 pools.json）；缺省时退回最后一根 30min 收盘。
    """
    acc = acc or {}
    net = net_inflow(acc)
    trips = round_trips(acc)
    pos = acc.get("positions") or {}
    px = px or {}
    out: dict[str, dict] = {}
    for it in wl:
        code = str(it["code"])
        p = pos.get(code) or {}
        qty = int(p.get("qty") or 0)
        # 现价：持仓 → 持仓 last；空仓 → pools 价 / 最后一根 bar（绝不能是 0）
        last = float(p.get("last") or 0.0) or float(px.get(code) or 0.0) or (_last_bar(code) or 0.0)
        wave = qty * last - net.get(code, 0.0)        # 波段盈亏（累计）
        # ---- 对账拆分（2026-12-03 用户问「为什么和模拟仓的已实现盈亏不一样」）----
        # 波段盈亏 ≈ 已实现 + 浮动 − 买入手续费
        #   已实现 = Σ卖出记录里的 pnl（已扣卖出费，但**没扣买入费**）
        #   浮动   = (现价 − cost) × qty（cost 是成交均价，不含买入费）
        #   买入费 = 该只所有买入记录的 fee 之和 —— 上面两项都没扣过它，
        #            所以现金流法（净投入含买入费）比「已实现+浮动」少这一笔。
        realized = round(sum(float(t.get("pnl") or 0) for t in (acc.get("trades") or [])
                             if t.get("code") == code and t.get("side") == "sell"), 2)
        float_pnl = round((last - float(p.get("cost") or 0.0)) * qty, 2) if qty else 0.0
        buy_fee = round(sum(float(t.get("fee") or 0) for t in (acc.get("trades") or [])
                            if t.get("code") == code and t.get("side") == "buy"), 2)
        # 🔴 恒等式带 ±几十元的**取整残差**（2026-12-10 量化定位，原来注释写「误差<0.02」是错的）
        #    30min bar 的 close 是 **4 位小数**（新浪源，如 25.9894 / 98.4283），
        #    而 `pos["cost"]` 只存 **3 位**（rec["price"] 同样）。
        #    → 买入金额按 4 位价算（`amount = round(qty*price,2)`），成本额按 3 位价算，
        #      逐只差 `Σ qty × (真实价 − 3位价)`。
        #    实测 mine/both 各 +26.43 元，逐只完全对得上：
        #      · 000426 兴业银锡 38400×0.0004 + 40200×0.0002 = 23.40
        #      · 002281 光迅科技 10100×0.0003            =  3.03
        #    **不是账错**：现金 / 市值 / meta.total 三条精确闭合（差 0），
        #    只是「已实现+浮动」这一列的展示精度。
        ident_gap = round(round(wave, 2) - (realized + float_pnl - buy_fee), 2)
        # 残差的**解析预测值**：Σ买入(数量×账本价 − 金额)。
        # 推导：gap = wave − (已实现+浮动−买入费) = −(买入总额 − 数量×成本价)，
        # 所以 gap 必须等于 `Σ(qty×账本价 − 金额)`（±0.02 = 三处 round 到分）。
        # 这是**硬判据**：只要对不上，就说明真有一笔钱记错了，不是取整。
        # ⚠️ 有 `add`（分批补仓）时成本是加权平均再取 3 位，预测只是近似。
        ident_pred = round(sum(int(t.get("qty") or 0) * float(t.get("price") or 0)
                               - float(t.get("amount") or 0)
                               for t in (acc.get("trades") or [])
                               if t.get("code") == code
                               and t.get("side") in ("buy", "add")), 2)
        p0 = base_price(code)
        # 基线投入 = 额度 × RATIO（满仓 = 1.0）
        base = (quota * RATIO * (last / p0 - 1)) if (p0 and last) else None
        out[code] = {
            "code": code, "name": it.get("name") or code,
            "kind": it.get("kind") or "stock",
            "px": last or None, "p0": p0, "qty": qty,
            "held_px": (float(p.get("last") or 0.0) or None),
            "trips": trips.get(code, 0),
            "holding": bool(qty),
            "net_in": round(net.get(code, 0.0), 2),
            "wave": round(wave, 2),
            "realized": realized, "float": float_pnl, "buy_fee": buy_fee,
            "ident_gap": ident_gap,
            "ident_pred": ident_pred,
            "base": round(base, 2) if base is not None else None,
            "excess": round(wave - base, 2) if base is not None else None,
            "total_ret": (wave / quota) if quota else 0.0,
            "excess_ret": ((wave - base) / quota) if (quota and base is not None) else None,
            "base_ret": (base / quota) if (quota and base is not None) else None,
            "w": quota * RATIO,
        }
    return out


def summary(acc: dict | None, wl: list[dict], quota: float,
            px: dict[str, float] | None = None) -> dict:
    acc = acc or {}
    meta = acc.get("meta") or {}
    init = float(meta.get("init_cash") or quota * max(1, len(wl)))
    total = float(meta.get("total") or init)
    per = per_symbol(acc, wl, quota, px)
    base_sum = sum((v["base"] or 0) for v in per.values())
    wave_sum = sum(v["wave"] for v in per.values())
    # 对账三项：Σ已实现 + Σ浮动 − Σ买入费 ≈ Σ波段盈亏
    # ⚠️ 容差 = Σ逐只取整残差（见 per_symbol 里的 `ident_gap` 注释），
    #    量级 = 本金 × 1e-6，绝不能再照抄「误差 < 0.02 元」。
    r_sum = round(sum(v["realized"] for v in per.values()), 2)
    f_sum = round(sum(v["float"] for v in per.values()), 2)
    bf_sum = round(sum(v["buy_fee"] for v in per.values()), 2)
    gap_sum = round(sum(v["ident_gap"] for v in per.values()), 2)
    pred_sum = round(sum(v["ident_pred"] for v in per.values()), 2)
    return {
        "init": init, "total": total, "base_date": BASE_DATE,
        "wave": round(wave_sum, 2),
        "realized": r_sum, "float": f_sum, "buy_fee": bf_sum,
        "ident_gap": gap_sum,
        "ident_pred": pred_sum,
        # 硬判据的容差：逐只 ±0.02 × 只数（三处 round 到分）
        "ident_tol": round(0.02 * max(1, len(per)), 2),
        "actual": round(total - init, 2),
        "actual_ret": (total / init - 1) if init else 0.0,
        "base": round(base_sum, 2),
        "base_ret": (base_sum / init) if init else 0.0,
        "excess": round(wave_sum - base_sum, 2),
        "excess_ret": ((wave_sum - base_sum) / init) if init else 0.0,
        "pos_pct": (float(meta.get("market_value") or 0) / total) if total else 0.0,
        "n_holding": sum(1 for v in per.values() if v["holding"]),
        "n_traded": sum(1 for v in per.values() if v["trips"]),
        "per": per,
    }
