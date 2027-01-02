#!/usr/bin/env python3
"""
中金所股指期货持仓明细获取（分合约、分会员、多空持仓+变化）

数据结构说明（akshare.get_cffex_rank_table 返回）：
- 返回 dict：key 为合约代码（如 IF2609 / IF2612 / IM2610），value 为 DataFrame
- 每合约 DataFrame 列：
    long_open_interest / long_open_interest_chg / long_party_name   # 多单持仓 / 多单变化 / 多方会员
    short_open_interest / short_open_interest_chg / short_party_name # 空单持仓 / 空单变化 / 空方会员
    vol / vol_chg / vol_party_name / variety / rank / symbol
- 会员名带"(代客)"后缀（如"中信期货(代客)"），区分"中信建投(代客)"

合约月份命名：YYMM，如 2609=2026年9月（当月）、2610=下月、2612=当季、2703=下季。
每个品种最多 4 个合约（当月/下月/当季/下季），但排名表只返回有数据的合约。

用法：
    python get-data/fetch_cffex_detail.py 20260901            # 打印中信期货分合约多空
    python get-data/fetch_cffex_detail.py 20260901 --member 中信期货
"""
import argparse
from datetime import datetime

import akshare as ak

# 品种 → 现货对应（用于风格方向映射）
VARIETY_MAP = {
    "IF": {"name": "沪深300", "style": "大盘蓝筹/权重核心"},
    "IH": {"name": "上证50", "style": "超大盘权重（金融为主）"},
    "IC": {"name": "中证500", "style": "中盘成长"},
    "IM": {"name": "中证1000", "style": "小盘成长"},
}


def fetch_rank(date_str: str) -> dict:
    """拉取某日中金所股指期货会员持仓排名（分合约）。date_str 形如 20260901。

    ⚠️ 已知数据源限制：中金所**不发布低流动性合约**的持仓排名（原始 CSV 即无该合约），
    典型是「下月为非季月」的小合约（如 2026-02-25 的 IF2604，全市场持仓仅 2,727 手）。
    此时该合约整体缺失，四档合计会少一档（已在 index-futures/README「数据源已知限制」说明）。
    """
    return ak.get_cffex_rank_table(date=date_str, vars_list=["IF", "IC", "IH", "IM"])


def delivery_dates(trading_days: list) -> set:
    """股指期货交割日集合：每月第三个周五，遇法定节假日顺延到下一交易日。

    trading_days 为已知的交易日列表（如主表日期），顺延时只在列表内寻找。
    与中金所实际口径逐日比对一致（2026 年 8 个交割日：01-16/02-24/03-20/04-17/
    05-15/06-22/07-17/08-21），本项目各模块共用本函数，避免各写一套。
    """
    from datetime import date as _date, timedelta as _td
    days = set(trading_days)
    if not days:
        return set()
    max_day = max(days)
    out = set()
    for y in sorted({d[:4] for d in trading_days}):
        for m in range(1, 13):
            d = _date(int(y), m, 1)
            d += _td(days=(4 - d.weekday()) % 7 + 14)   # 当月第三个周五
            ds = d.isoformat()
            while ds not in days:
                d += _td(days=1)
                ds = d.isoformat()
                if ds > max_day:
                    break
            else:
                out.add(ds)
    return out


def member_position(result: dict, member: str) -> dict:
    """
    提取某会员在所有合约上的多空持仓与变化。
    返回：{合约: {"long": 多持仓, "long_chg": 多变化, "short": 空持仓, "short_chg": 空变化}}
    """
    out = {}
    for symbol, df in result.items():
        l = df[df["long_party_name"] == member]
        s = df[df["short_party_name"] == member]
        lp = int(l["long_open_interest"].sum()) if len(l) else 0
        lc = int(l["long_open_interest_chg"].sum()) if len(l) else 0
        sp = int(s["short_open_interest"].sum()) if len(s) else 0
        sc = int(s["short_open_interest_chg"].sum()) if len(s) else 0
        out[symbol] = {"long": lp, "long_chg": lc, "short": sp, "short_chg": sc}
    return out


def _contract_diff(symbol: str, date_str: str) -> int:
    """合约到期月相对当前月的月份差（跨年已处理）"""
    yymm = symbol[-4:]
    y, m = 2000 + int(yymm[:2]), int(yymm[2:])
    if len(date_str) == 8:
        cy, cm = int(date_str[:4]), int(date_str[4:6])
    else:
        cy, cm = int(date_str[:4]), int(date_str[5:7])
    return (y - cy) * 12 + (m - cm)


def classify_contract(symbol: str, date_str: str) -> str:
    """
    单合约粗分类：当月 / 下月 / 远期（季月）。
    symbol 形如 IF2609，date_str 形如 2026-09-01 或 20260901。
    用于移仓识别（只需区分"当月（即将交割、持仓滚出）"与"非当月（承接滚入）"）。
    ⚠️ 需要区分「当季 / 下季」时请用 classify_day（批处理，可精确定序）。
    """
    d = _contract_diff(symbol, date_str)
    if d == 0:
        return "当月"
    if d == 1:
        return "下月"
    return "远期"


def _ym(symbol: str):
    """合约到期年月：(2026, 9)"""
    s = symbol[-4:]
    return (2000 + int(s[:2]), int(s[2:]))


def classify_day(symbols, date_str: str = "") -> dict:
    """
    当天挂牌的全部合约 → {symbol: 当月 / 下月 / 当季 / 下季}。

    两步定档（两个坑都要绕开）：
    ① **当月不能按日历月算**——交割后当月合约即切换（8/21 交割后，8/24 起当月已是
       2609，但日历仍是 8 月）。改用「挂牌合约中最早到期的月份」＝ 实际当月。
    ② **其余档位不能按排序取**——交易所偶尔只挂 3 个合约（如 8/24 仅 2609/2612/2703，
       缺非季月的 2610），这时把 2612 排为「下月」就错了。改为按月份规则推算：
       下月 = 当月+1 月；当季/下季 = 当月之后的前两个季月（3/6/9/12 月）。

    示例：2026-08-20 → 当月 2608 / 下月 2609 / 当季 2612 / 下季 2703
          2026-08-24 → 当月 2609 / 下月 2610 / 当季 2612 / 下季 2703（2609 已切换）
    """
    months = sorted({_ym(s) for s in symbols})
    if not months:
        return {}
    near = months[0]

    ny, nm = near[0], near[1] + 1
    if nm > 12:
        ny, nm = ny + 1, 1
    nxt = (ny, nm)

    seasons, y, m = [], near[0], near[1]
    while len(seasons) < 2:
        m += 1
        if m > 12:
            y, m = y + 1, 1
        if m in (3, 6, 9, 12) and (y, m) not in (near, nxt):
            seasons.append((y, m))

    order = {near: "当月", nxt: "下月"}
    for i, s in enumerate(seasons):
        order[s] = "当季" if i == 0 else "下季"
    return {s: order.get(_ym(s), "其他") for s in symbols}


def variety_of(symbol: str) -> str:
    """提取品种：IF2609 → IF"""
    return symbol[:2]


def aggregate_by_variety(pos: dict) -> dict:
    """
    按品种合计（IF/IC/IH/IM）：多持仓、空持仓、多变化、空变化、净持仓、净变化。
    pos = member_position 返回的 {合约: {...}}
    """
    agg = {}
    for symbol, v in pos.items():
        var = variety_of(symbol)
        a = agg.setdefault(var, {"long": 0, "short": 0, "long_chg": 0, "short_chg": 0})
        a["long"] += v["long"]
        a["short"] += v["short"]
        a["long_chg"] += v["long_chg"]
        a["short_chg"] += v["short_chg"]
    for var, a in agg.items():
        a["net"] = a["short"] - a["long"]          # 净持仓（空-多，正=净空）
        a["net_chg"] = a["short_chg"] - a["long_chg"]  # 净变化（正=净空增加）
    return agg


def aggregate_total(pos: dict) -> dict:
    """全品种合计：多持仓、空持仓、净持仓、多变化、空变化、净变化"""
    t = {"long": 0, "short": 0, "long_chg": 0, "short_chg": 0}
    for v in pos.values():
        t["long"] += v["long"]
        t["short"] += v["short"]
        t["long_chg"] += v["long_chg"]
        t["short_chg"] += v["short_chg"]
    t["net"] = t["short"] - t["long"]
    t["net_chg"] = t["short_chg"] - t["long_chg"]
    return t


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("date", help="日期 YYYYMMDD")
    ap.add_argument("--member", default="中信期货(代客)", help="会员名（默认中信期货(代客)）")
    args = ap.parse_args()

    result = fetch_rank(args.date)
    pos = member_position(result, args.member)
    print(f"=== {args.member} {args.date} 分合约多空持仓 ===")
    print(f"{'合约':<8}{'类型':<5}{'多持仓':>8}{'多变化':>8}{'空持仓':>8}{'空变化':>8}{'净持仓':>8}")
    for symbol in sorted(pos.keys()):
        v = pos[symbol]
        typ = classify_contract(symbol, args.date)
        print(f"{symbol:<8}{typ:<5}{v['long']:>8}{v['long_chg']:>+8}{v['short']:>8}{v['short_chg']:>+8}{v['short']-v['long']:>8}")
    print()
    print("=== 按品种合计 ===")
    agg = aggregate_by_variety(pos)
    print(f"{'品种':<6}{'现货标的':<10}{'风格':<16}{'多持仓':>8}{'空持仓':>8}{'净持仓':>8}{'净变化':>8}")
    for var in ["IF", "IH", "IC", "IM"]:
        if var not in agg:
            continue
        a = agg[var]
        info = VARIETY_MAP[var]
        print(f"{var:<6}{info['name']:<10}{info['style']:<16}{a['long']:>8}{a['short']:>8}{a['net']:>8}{a['net_chg']:>+8}")
    t = aggregate_total(pos)
    print(f"{'合计':<6}{'':<10}{'':<16}{t['long']:>8}{t['short']:>8}{t['net']:>8}{t['net_chg']:>+8}")
