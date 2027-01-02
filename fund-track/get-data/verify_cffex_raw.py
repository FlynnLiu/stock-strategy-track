#!/usr/bin/env python3
"""
独立校验：绕开 akshare 与项目内全部解析/分类代码，直接从中金所原始 CSV
（http://www.cffex.com.cn/sj/ccpm/YYYYMM/DD/{品种}_1.csv）重算中信期货持仓，
与项目内三层数据逐项对账：

  ① index-futures/futures_all.json   主表（增减 / 存量）
  ② index-futures/history.json       原始档位（当月/下月/当季/下季，不做交割日切换）
  ③ index-futures/index.html         页面显示值（主力/远月 + 跨档移仓 + 「品种/合约结构」表逐合约 + 去移仓列）

本脚本自带独立的合约档位推断（按到期年月 + 季月规则），不 import 项目内任何模块。

用法：python get-data/verify_cffex_raw.py [YYYY-MM-DD ...]
"""
import csv
import io
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
VARIETIES = ["IF", "IC", "IH", "IM"]
MEMBER = "中信期货"
UA = {"User-Agent": "Mozilla/5.0"}

DELIVERY = {"2026-01-16", "2026-02-24", "2026-03-20", "2026-04-17",
            "2026-05-15", "2026-06-22", "2026-07-17", "2026-08-21",
            "2026-09-18", "2026-10-16", "2026-11-20", "2026-12-18"}


def fetch_raw(date_str: str) -> dict:
    """直接解析中金所原始 CSV → {合约: {long, long_chg, short, short_chg}}"""
    ym, dd = date_str[:6], date_str[6:]
    out = defaultdict(lambda: {"long": 0, "long_chg": 0, "short": 0, "short_chg": 0})
    for v in VARIETIES:
        url = f"http://www.cffex.com.cn/sj/ccpm/{ym}/{dd}/{v}_1.csv"
        r = requests.get(url, headers=UA, timeout=25)
        if r.status_code != 200:
            continue
        for row in list(csv.reader(io.StringIO(r.content.decode("gbk", errors="replace"))))[2:]:
            if len(row) < 12 or not row[1].strip():
                continue
            sym = row[1].strip()
            if row[6].strip().startswith(MEMBER):          # 持买单排名
                out[sym]["long"] += int(row[7])
                out[sym]["long_chg"] += int(row[8])
            if row[9].strip().startswith(MEMBER):          # 持卖单排名
                out[sym]["short"] += int(row[10])
                out[sym]["short_chg"] += int(row[11])
    return dict(out)


def ym_of(sym: str):
    s = sym[-4:]
    return (2000 + int(s[:2]), int(s[2:]))


def tier_of(syms):
    """独立档位推断：当月=最早到期；下月=当月+1月；当季/下季=当月之后前两个季月"""
    months = sorted({ym_of(s) for s in syms})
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
    return {s: order.get(ym_of(s), "其他") for s in syms}


def grp(raw, syms, key):
    return sum(raw[s][key] for s in syms)


def page_rows():
    """解析页面表格 → {日期: {列名: 值}}"""
    html = open(ROOT / "index-futures" / "index.html").read()
    seg = html[html.find("中信期货净空单追踪"):]
    cols = ["多Δ", "空Δ", "净空Δ", "累计净空", "存量", "移仓",
            "主力多Δ", "主力空Δ", "主力净空Δ", "主力多累计", "主力空累计", "主力累计",
            "远月多Δ", "远月空Δ", "远月净空Δ", "远月多累计", "远月空累计", "远月净空累计",
            "创次", "科次"]
    out = {}
    for dt, body in re.findall(r"<tr><td[^>]*>(\d+/\d+)(.*?)</tr>", seg, re.DOTALL):
        c = [re.sub(r"<[^>]+>", "", x).strip() for x in re.findall(r"<td[^>]*>(.*?)</td>", body, re.DOTALL)]
        out[dt] = dict(zip(cols, c))
    return out


def num(x):
    return int(str(x).replace(",", "").replace("+", "")) if re.fullmatch(r"[+\-\d,]+", str(x).strip()) else None


def cycle_roll(hists: dict, deliv: list) -> dict:
    """按**交割周期**重算跨档滚仓量及其按日分摊 → {日期: (多单移仓, 空单移仓)}

    口径与 index-futures/gen_html.py 一致（两者都实现一遍，互为独立实现）：
      周期滚仓 = min(周期内当月净减少, 周期内远月净增加)，多/空分别；再按当日「当月减少量」占比分摊。
    输入为 history.json 的 by_type——该档位数据已被本脚本 ② 用中金所原始 CSV 逐日校验，
    故本函数校验的是**页面侧的配对/分摊/取整**是否正确。
    """
    def near_far(dt):
        bt = hists[dt]["by_type"]
        g = lambda tp, k: bt.get(tp, {}).get(k, 0)
        nl = g("当月", "long_chg")
        ns = g("当月", "short_chg")
        fl = g("下月", "long_chg") + g("当季", "long_chg") + g("下季", "long_chg")
        fs = g("下月", "short_chg") + g("当季", "short_chg") + g("下季", "short_chg")
        return nl, ns, fl, fs

    def cyc(dt):
        for x in deliv:
            if dt <= x:
                return x
        return "open"

    groups = defaultdict(list)
    for dt in sorted(hists):
        groups[cyc(dt)].append(dt)
    out = {}
    for days in groups.values():
        nf = {dt: near_far(dt) for dt in days}
        roll_l = min(max(-sum(v[0] for v in nf.values()), 0), max(sum(v[2] for v in nf.values()), 0))
        roll_s = min(max(-sum(v[1] for v in nf.values()), 0), max(sum(v[3] for v in nf.values()), 0))
        den_l = sum(max(-v[0], 0) for v in nf.values())
        den_s = sum(max(-v[1], 0) for v in nf.values())
        for dt, (nl, ns, _, _) in nf.items():
            out[dt] = (round(roll_l * max(-nl, 0) / den_l) if den_l else 0,
                       round(roll_s * max(-ns, 0) / den_s) if den_s else 0)
    return out


def page_structure():
    """解析页面「品种 / 合约结构」表（仅最新交易日）
    → (快照日期, {合约: [多Δ, 空Δ, 净空Δ, 多, 空, 净空]})
    该表的品种列用 rowspan 合并，故按 var-code 切块后再取组内逐合约行。
    """
    html = open(ROOT / "index-futures" / "index.html").read()
    m = re.search(r"品种 / 合约结构（中信分品种 · 分合约 · (\d{4}-\d{2}-\d{2})）", html)
    if not m:
        return None, {}
    seg = html[m.end():html.find("<!-- ===== 趋势图", m.end())]
    out = {}
    parts = re.split(r'<td rowspan="\d+" class="var-code">(\w{2})</td>', seg)
    for var, body in zip(parts[1::2], parts[2::2]):
        for code, tds in re.findall(
                r'<td class="c-code">(\d{4})</td><td class="c-type">[^<]*</td>'
                r'((?:<td[^>]*>[^<]*</td>){6})', body):
            nums = [num(re.sub(r"<[^>]+>", "", x))
                    for x in re.findall(r"<td[^>]*>([^<]*)</td>", tds)]
            out[f"{var}{code}"] = nums
    return m.group(1), out


def sweep_all():
    """全量校验：逐日从中金所原始 CSV 重算主表 + history 原始档位，逐项比对全部 172 天。"""
    mains = {r["date"]: r for r in json.load(open(ROOT / "index-futures" / "futures_all.json"))["daily"]}
    hists = {d["date"]: d for d in json.load(open(ROOT / "index-futures" / "history.json"))["daily"]}
    dates = sorted(mains)
    print(f"全量独立校验：{len(dates)} 个交易日 {dates[0]} ~ {dates[-1]}")
    print("=" * 96)
    fails, done = [], 0
    for dt in dates:
        raw = fetch_raw(dt.replace("-", ""))
        if not raw:
            fails.append(f"{dt}: 原始 CSV 无数据")
            continue
        m, h = mains[dt], hists[dt]
        syms = sorted(raw, key=ym_of)
        tiers = tier_of(syms)
        by_t = defaultdict(list)
        for s in syms:
            by_t[tiers[s]].append(s)
        # 主表为**全合约口径**（含交割日摘牌当月；移仓两端在同一日求和时自动抵消）
        e_l, e_s = grp(raw, syms, "long_chg"), grp(raw, syms, "short_chg")
        checks = {
            "主表多单Δ": (e_l, m["zx_long_chg"]),
            "主表空单Δ": (e_s, m["zx_short_chg"]),
            "主表净空Δ": (e_s - e_l, m["zx_net"]),
            "主表多存": (grp(raw, syms, "long"), m["zx_long_pos"]),
            "主表空存": (grp(raw, syms, "short"), m["zx_short_pos"]),
            "主表净存": (grp(raw, syms, "short") - grp(raw, syms, "long"), m["zx_net_pos"]),
        }
        for t in ("当月", "下月", "当季", "下季"):
            if by_t.get(t) and t in h["by_type"]:
                checks[f"档{t}多Δ"] = (grp(raw, by_t[t], "long_chg"), h["by_type"][t]["long_chg"])
                checks[f"档{t}空Δ"] = (grp(raw, by_t[t], "short_chg"), h["by_type"][t]["short_chg"])
        # by_var（分品种汇总）—— 趋势图「分品种净空存量」的数据源：逐品种按前缀分组对账。
        # 存量（long/short）即可覆盖趋势图所需（净空 = short − long），不必逐字段。
        bv = h.get("by_var") or {}
        for v in ("IF", "IH", "IC", "IM"):
            syms_v = sorted(s for s in syms if s.startswith(v))
            if not syms_v or v not in bv:
                continue
            checks[f"by_var{v}多"] = (grp(raw, syms_v, "long"), bv[v]["long"])
            checks[f"by_var{v}空"] = (grp(raw, syms_v, "short"), bv[v]["short"])
        bad = {k: v for k, v in checks.items() if v[0] != v[1]}
        if bad:
            fails.append(f"{dt}: " + "; ".join(f"{k} 原始{v[0]}≠表内{v[1]}" for k, v in bad.items()))
        done += 1
        if done % 20 == 0:
            print(f"  进度 {done}/{len(dates)}　累计不一致 {len(fails)} 天")
    print("=" * 96)
    if fails:
        print(f"❌ {len(fails)} 个交易日存在不一致：")
        for f in fails:
            print("   -", f)
    else:
        print(f"✅ 全量通过：{done} 个交易日的全部字段"
              f"（主表 6 项 + history 四档 8 项 + by_var 四品种 8 项）与中金所原始 CSV 逐项一致")


def main():
    if "--all" in sys.argv:
        sweep_all()
        return
    dates = sys.argv[1:] or ["2026-09-16", "2026-09-14", "2026-08-21", "2026-08-03", "2026-07-21"]
    mains = {r["date"]: r for r in json.load(open(ROOT / "index-futures" / "futures_all.json"))["daily"]}
    hists = {d["date"]: d for d in json.load(open(ROOT / "index-futures" / "history.json"))["daily"]}
    pages = page_rows()
    snap_dt, snap_contracts = page_structure()
    ro_map = cycle_roll(hists, sorted(DELIVERY))       # 与页面同口径的「周期滚仓 + 按日分摊」
    if snap_dt and snap_dt not in dates:
        dates = dates + [snap_dt]      # 结构表只展示最新交易日 → 自动纳入该日以便逐合约核对

    print("=" * 104)
    print("独立校验 · 中金所原始 CSV  →  ① 主表　② 原始档位(history.json)　③ 页面显示值")
    print("=" * 104)
    fails = []

    def chk(label, expect, actual, fmt="{:>16,}"):
        good = expect == actual
        if not good:
            fails.append(f"{label}: 原始 {expect} vs 表内 {actual}")
        print(f"   {label:<30}{fmt.format(expect):>18}{fmt.format(actual):>16}   {'✓' if good else '✗'}")

    for dt in dates:
        ds = dt.replace("-", "")
        raw = fetch_raw(ds)
        if not raw:
            print(f"\n{dt}: 原始 CSV 无数据，跳过")
            continue
        m, h = mains.get(dt), hists.get(dt)
        syms = sorted(raw, key=ym_of)
        tiers = tier_of(syms)
        by_t = defaultdict(list)
        for s in syms:
            by_t[tiers[s]].append(s)
        is_dlv = dt in DELIVERY
        short = f"{int(dt[5:7])}/{int(dt[8:10])}"      # 页面日期格式为 M/D（无前导零）

        print(f"\n{'-' * 104}")
        print(f"{dt}　挂牌 {len(syms)} 合约｜当月 {ym_of(syms[0])[0] % 100:02d}{ym_of(syms[0])[1]:02d}"
              f"｜档位 {sorted(set(tiers.values()))}{'　【交割日】' if is_dlv else ''}")
        print(f"   {'检查项（单位：手）':<30}{'原始 CSV 重算':>18}{'项目内':>16}")

        # ① 主表（**全合约口径**：含交割日摘牌当月，移仓两端自动抵消）
        tot_l = grp(raw, syms, "long")
        tot_s = grp(raw, syms, "short")
        cur = by_t["当月"]
        e_l, e_s = grp(raw, syms, "long_chg"), grp(raw, syms, "short_chg")
        chk("① 主表 多单Δ", e_l, m["zx_long_chg"])
        chk("① 主表 空单Δ", e_s, m["zx_short_chg"])
        chk("① 主表 净空Δ", e_s - e_l, m["zx_net"])
        chk("① 主表 多单存量", tot_l, m["zx_long_pos"])
        chk("① 主表 空单存量", tot_s, m["zx_short_pos"])
        chk("① 主表 净空存量", tot_s - tot_l, m["zx_net_pos"])

        # ② 原始档位（history.json）
        for t in ("当月", "下月", "当季", "下季"):
            got = h["by_type"].get(t)
            if not by_t.get(t):
                continue
            chk(f"② history 「{t}」多Δ", grp(raw, by_t[t], "long_chg"), got["long_chg"])
            chk(f"② history 「{t}」空Δ", grp(raw, by_t[t], "short_chg"), got["short_chg"])
        # ②b history 自洽：四档合计 == total（total 为全合约原始求和，是四档的校验基准）
        chk("② history 四档合计=total 多",
            sum(h["by_type"][t]["long_chg"] for t in h["by_type"]), h["total"]["long_chg"])
        chk("② history 四档合计=total 空",
            sum(h["by_type"][t]["short_chg"] for t in h["by_type"]), h["total"]["short_chg"])

        # ②c **by_var（分品种汇总）** —— 趋势图「分品种净空存量」的数据源，两条自洽性：
        #     ① 四品种合计 == total（与 ②b 的四档口径互为交叉验证）；
        #     ② 逐品种与中金所原始 CSV 一致（把原始合约按 IF/IH/IC/IM 前缀分组）。
        bv = h.get("by_var") or {}
        if bv:
            chk("② history by_var 四品种合计=total 多",
                sum(a["long"] for a in bv.values()), h["total"]["long"])
            chk("② history by_var 四品种合计=total 空",
                sum(a["short"] for a in bv.values()), h["total"]["short"])
            for v in ("IF", "IH", "IC", "IM"):
                syms_v = sorted(s for s in syms if s.startswith(v))
                if not syms_v or v not in bv:
                    continue
                chk(f"② history by_var 「{v}」多", grp(raw, syms_v, "long"), bv[v]["long"])
                chk(f"② history by_var 「{v}」空", grp(raw, syms_v, "short"), bv[v]["short"])
        else:
            print(f"  ⚠️ {dt} 的 history 无 by_var（该字段为 2026-10-12 后补；"
                  f"跑 `fetch_inst_history.py --backfill-vars` 补齐）")

        # ③ 页面显示值（主力 = 当月，远月 = 其余全部；两档均为**去移仓**值）
        pg = pages.get(short)
        if pg:
            rest = [s for s in syms if tiers[s] != "当月"]
            rl, rs = ro_map.get(dt, (0, 0))        # 本日分摊到的周期滚仓（多/空）

            # ④ 跨档移仓列 = 当日分摊到的滚仓规模
            chk("④ 页面 跨档移仓(分摊)", abs(rl) + abs(rs), num(pg["移仓"]))
            # ③ 去移仓后的两档：主力* = 当月 + 移仓，远月* = 其余 − 移仓
            chk("③ 页面 主力多Δ*（+移仓）", grp(raw, cur, "long_chg") + rl, num(pg["主力多Δ"]))
            chk("③ 页面 主力空Δ*（+移仓）", grp(raw, cur, "short_chg") + rs, num(pg["主力空Δ"]))
            chk("③ 页面 远月多Δ*（−移仓）", grp(raw, rest, "long_chg") - rl, num(pg["远月多Δ"]))
            chk("③ 页面 远月空Δ*（−移仓）", grp(raw, rest, "short_chg") - rs, num(pg["远月空Δ"]))

            chk("⑤ 页面 主力*+远月*=净空Δ",
                num(pg["主力净空Δ"]) + num(pg["远月净空Δ"]), num(pg["净空Δ"]))
            # 累计列自洽：净空累计 = 空单累计 − 多单累计（主力、远月各一条）
            chk("⑦ 页面 主力净空累计=空累计−多累计",
                num(pg["主力空累计"]) - num(pg["主力多累计"]), num(pg["主力累计"]))
            chk("⑦ 页面 远月净空累计=空累计−多累计",
                num(pg["远月空累计"]) - num(pg["远月多累计"]), num(pg["远月净空累计"]))

        # ⑥ 页面「品种 / 合约结构」表（只展示最新交易日 → 仅当被测日期即快照日时逐合约核对）
        if snap_dt == dt and snap_contracts:
            bad = 0
            for sym in sorted(raw, key=ym_of):
                got = snap_contracts.get(sym)
                if got is None:
                    fails.append(f"⑥ 结构表 缺合约 {sym}")
                    bad += 1
                    continue
                exp = [raw[sym]["long_chg"], raw[sym]["short_chg"],
                       raw[sym]["short_chg"] - raw[sym]["long_chg"],
                       raw[sym]["long"], raw[sym]["short"],
                       raw[sym]["short"] - raw[sym]["long"]]
                for lab, e, a in zip(("多Δ", "空Δ", "净空Δ", "多", "空", "净空"), exp, got):
                    if e != a:
                        fails.append(f"⑥ 结构表 {sym} {lab}: 原始 {e} vs 页面 {a}")
                        bad += 1
            print(f"   ⑥ 页面「品种 / 合约结构」表（快照日 {snap_dt}）：逐合约 {len(raw)} 个 × 6 项 "
                  f"→ {'全部一致 ✓' if not bad else f'{bad} 项不一致 ✗'}")

    print("\n" + "=" * 104)
    if fails:
        print(f"❌ {len(fails)} 项不一致：")
        for f in fails:
            print("   -", f)
    else:
        print("✅ 全部检查项通过 —— 项目内三层数据与中金所原始 CSV 完全一致")
    print("=" * 104)


if __name__ == "__main__":
    main()
