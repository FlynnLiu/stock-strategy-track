#!/usr/bin/env python3
"""
index-futures 主表（index-futures/futures_all.json）增量更新：补齐缺失交易日的
中信期货多空增减 / 存量 + 六大指数收盘。

文件结构（2026-09-29 起带 meta，与项目「每张表带 meta」约定一致）：
    { "meta": {source, built, member, range, rows, cal_code, codes, basis, unit},
      "daily": [ {date, zx_net, hs300_close, ..., zx_long_chg, ..., zx_net_pos}, ... ] }
    ⚠️ 2026-09-29 之前为**裸数组**；`load_store()` 仍兼容读取旧格式，
    写入一律为新格式，`--migrate-schema` 可把旧文件原地升级（离线、不联网）。

口径（**全合约**，勿改）：
- **增减字段**（zx_long_chg / zx_short_chg）：中信四品种**全合约**「增减」求和
  —— **交割日亦不剔除摘牌当月**：移仓的两端（当月塌缩 ↔ 后续合约承接）在同一日求和时自动抵消，
  剩下的即真实敞口变化。旧口径（2026-08-23~2026-09-27）只剔掉滚出的一半，会让交割日虚高
  （实测 9/18 净空Δ 虚高 7,891 手）；`--rebuild-chg` 用于把历史行迁移到全合约口径。
  净空Δ = 空单Δ − 多单Δ。
- **存量字段**（zx_long_pos / zx_short_pos / zx_net_pos）：官方发布口径（全合约）。
- 与 get-data/fetch_inst_history.py（分档）取自同一份排名表；history.json 的 `total` 即本口径的原始求和。

行情代码（与页面用途一一对应，改 CODES 即为改页面口径）：
- hs300=sh000300 / sz50=sh000016 / zz500=sh000905 / zz1000=sh000852
  → 四大股指期货标的指数（IF / IH / IC / IM），供 index-futures 趋势图使用
- cyb=sz399006 / 科创50ETF=sh588000 → 追踪表「创业板/科创50 次日涨跌」列

用法：
    python get-data/fetch_main_table.py                  # 按上证交易日历补齐缺失日
    python get-data/fetch_main_table.py --check          # 只校验不写入
    python get-data/fetch_main_table.py --rebuild-quotes # 按 CODES 全量重取所有行的行情列
    python get-data/fetch_main_table.py --rebuild-chg    # 按全合约口径重算历史「增减」字段（离线）
    python get-data/fetch_main_table.py --migrate-schema # 旧「裸数组」→ {meta, daily}（离线）
"""
import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fetch_cffex_detail import fetch_rank
from fetch_data import kline

ROOT = Path(__file__).resolve().parent.parent
MAIN = ROOT / "index-futures" / "futures_all.json"
MEMBER = "中信期货"
MEMBER_FULL = "中信期货(代客)"      # 排名表里的会员全称（MEMBER 为其前缀，用于包含匹配）

CODES = {
    # 四大股指期货标的指数（趋势图）
    "hs300_close": "sh000300",      # IF 沪深300
    "sz50_close": "sh000016",       # IH 上证50
    "zz500_close": "sh000905",      # IC 中证500
    "zz1000_close": "sh000852",     # IM 中证1000
    # 追踪表「次日涨跌」列（创业板无对应期货品种，仅作领先性检验）
    "cyb_close": "sz399006",        # 创业板指
    "kc_close": "sh588000",         # 科创50ETF
    # 「远月净空累计」趋势图的对照线（2026-10-19 新增）
    # 用它而不用沪深300 的理由：上证指数是**全市场情绪的代言**（散户/媒体看的都是它），
    # 而远月净空反映的是**中长期对冲盘的仓位**，两者叠在一起看「机构远端仓 vs 大众情绪」的背离更直观。
    "sh_close": "sh000001",         # 上证指数
}
CAL_CODE = "sh000300"          # 用沪深300的交易日历作为基准（与主表区间一致）


# ══════════════════════════════════════════════════════════════════════
# 存取（统一 {meta, daily}；兼容迁移期的旧「裸数组」格式）
# ══════════════════════════════════════════════════════════════════════
def load_store() -> tuple[dict, bool]:
    """读主表 → (store, 是否旧格式)。旧格式（裸数组）会被就地包成 {meta:{}, daily:[...]}。"""
    raw = json.load(open(MAIN))
    if isinstance(raw, list):
        return {"meta": {}, "daily": raw}, True
    return raw, False


def build_meta(rows: list) -> dict:
    """meta 说明数据的来源 / 口径 / 单位——「凭什么信这个数」的可追溯凭证。"""
    return {
        "source": "中金所（分合约分会员持仓排名，经 AKShare fetch_rank）+ 腾讯财经 K 线（指数收盘）",
        "built": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "member": MEMBER_FULL,
        "range": [rows[0]["date"], rows[-1]["date"]] if rows else [],
        "rows": len(rows),
        "cal_code": CAL_CODE,
        "codes": CODES,
        "basis": "全合约口径：交割日不剔除摘牌当月（移仓两端同日求和自动抵消）",
        "unit": "手（增减 / 存量）",
    }


def save_store(store: dict):
    store["meta"] = build_meta(store["daily"])
    json.dump(store, open(MAIN, "w"), ensure_ascii=False, indent=1)


def fetch_day(date_str: str) -> dict | None:
    """拉取某日中信四品种增减/存量。date_str 形如 2026-09-16。

    ⚠️ **数据未发布 → 返回 None（绝不返回全 0）**：中金所持仓排名是**盘后**才发布
    （通常 15:30~16:00，节假日顺延），收盘后立刻跑会拿到**空 dict**。若把它当作
    「当天多空都没动」写进主表，就会**静默污染**数据（实测 2026-10-08 15:0x 写入一行
    净空Δ=0，验证脚本无法察觉）。故此处明确区分「未发布」与「真实为 0」。

    ⚠️ **交割日不再剔除摘牌当月**（2026-09-28 修正，此前为 2026-08-23~2026-09-27 的旧口径）：
    旧口径只剔掉「当月塌缩」这一半、却保留「滚入后续合约」那一半，使交割日的增减被高估
    （实测 9/18 净空Δ 虚高 7,891 手、多单Δ 甚至符号反转）。
    全合约一起求和时，**移仓的两端天然抵消**，剩下的就是真实敞口变化。
    """
    result = None
    for attempt in range(3):                 # 瞬时网络失败（实测偶发返回 None）→ 重试
        result = fetch_rank(date_str.replace("-", ""))
        if result:
            break
        if attempt < 2:
            time.sleep(2)
    if not result:
        return None                          # 未发布 / 持续失败：交给调用方跳过

    chg_l = chg_s = pos_l = pos_s = 0
    for symbol, df in result.items():
        zl = df[df["long_party_name"].str.contains(MEMBER, na=False)]
        zs = df[df["short_party_name"].str.contains(MEMBER, na=False)]
        pos_l += int(zl["long_open_interest"].sum()) if len(zl) else 0
        pos_s += int(zs["short_open_interest"].sum()) if len(zs) else 0
        chg_l += int(zl["long_open_interest_chg"].sum()) if len(zl) else 0
        chg_s += int(zs["short_open_interest_chg"].sum()) if len(zs) else 0
    if pos_l == 0 and pos_s == 0:
        return None                          # 有合约但中信未上榜 → 同样视为数据不可用
    return {"long_chg": chg_l, "short_chg": chg_s,
            "long_pos": pos_l, "short_pos": pos_s}


def rebuild_chg(data: list) -> list:
    """按**全合约口径**重算历史「增减」字段（口径变更后一次性迁移）。

    数据来源为 index-futures/history.json 的 `total`（该字段就是全合约原始求和，且被
    verify_cffex_raw.py 用中金所原始 CSV 独立校验过），因此不必重新联网取数。
    返回被修正的行（date/旧值/新值），供打印差异。
    """
    hist = {d["date"]: d for d in json.load(open(ROOT / "index-futures" / "history.json"))["daily"]}
    fixed = []
    for r in data:
        t = hist.get(r["date"], {}).get("total")
        if not t:
            continue
        if (r["zx_long_chg"], r["zx_short_chg"]) != (t["long_chg"], t["short_chg"]):
            fixed.append((r["date"], r["zx_long_chg"], r["zx_short_chg"],
                          t["long_chg"], t["short_chg"]))
            r["zx_long_chg"], r["zx_short_chg"] = t["long_chg"], t["short_chg"]
            r["zx_net"] = t["short_chg"] - t["long_chg"]
    return fixed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只校验既有数据，不拉取/写入")
    ap.add_argument("--rebuild-quotes", action="store_true",
                    help="按 CODES 全量重取所有行的行情列（新增/移除指数口径后使用）")
    ap.add_argument("--rebuild-chg", action="store_true",
                    help="按全合约口径重算历史「增减」字段（口径变更后一次性迁移，离线、不联网）")
    ap.add_argument("--migrate-schema", action="store_true",
                    help="旧「裸数组」格式 → {meta, daily}（离线、不联网；已是新格式则只刷新 meta）")
    args = ap.parse_args()

    store, legacy = load_store()
    data = store["daily"]
    have = {r["date"] for r in data}

    # ---- 结构迁移：裸数组 → {meta, daily}（幂等）
    if args.migrate_schema:
        save_store(store)
        print(f"✅ 已写入 {MAIN}：{len(data)} 条（{data[0]['date']} ~ {data[-1]['date']}）"
              f"｜原格式：{'裸数组（已升级）' if legacy else '已是 {meta, daily}'}")
        return

    if legacy:
        print(f"ℹ️ 主表仍是旧「裸数组」格式（{len(data)} 条）——"
              f"本次写入会自动升级；也可单跑 --migrate-schema", file=sys.stderr)

    trading_days = [r["date"] for r in kline(CAL_CODE, "2026-01-01", "2030-01-01", 1600, fresh=True)]
    todo = [d for d in trading_days if d not in have and d > max(have)]

    if args.check:
        print(f"主表 {len(data)} 条，最新 {max(have)}｜待补 {len(todo)} 天 {todo}"
              f"｜meta {'有' if store['meta'] else '❌ 无（跑 --migrate-schema 补）'}")
        return

    # ---- 口径迁移：增减字段改为「全合约」（含交割日摘牌当月，使移仓两端自动抵消）
    if args.rebuild_chg:
        fixed = rebuild_chg(data)
        if not fixed:
            print("✅ 增减字段已是全合约口径，无需修正")
            return
        save_store(store)
        print(f"✅ 已按全合约口径重算 {len(fixed)} 行并写入 {MAIN}（均为交割日）")
        for dt, ol, os_, nl, ns in fixed:
            print(f"   {dt}: 多Δ {ol:+,} → {nl:+,}｜空Δ {os_:+,} → {ns:+,}"
                  f"｜净空Δ {os_ - ol:+,} → {ns - nl:+,}")
        return

    # ---- 全量重取行情列（口径变更：如替换指数集合）
    if args.rebuild_quotes:
        days = [r["date"] for r in data]
        quotes = {k: {r["date"]: r["close"] for r in kline(c, days[0], days[-1], 1600, fresh=True)}
                  for k, c in CODES.items()}
        miss = {k: [d for d in days if quotes[k].get(d) is None] for k in CODES}
        if any(miss.values()):
            print(f"⚠️ 行情缺失，未写入：{ {k: v[:5] for k, v in miss.items() if v} }", file=sys.stderr)
            return
        for r in data:
            for k in CODES:
                r[k] = quotes[k][r["date"]]
            for dead in ("sz_close", "kc_idx_close"):   # 已无引用的旧行情列
                r.pop(dead, None)
        save_store(store)
        print(f"✅ 已按 CODES 重取行情列并写入 {MAIN}：{len(data)} 条（{days[0]} ~ {days[-1]}）")
        print(f"   行情列：{', '.join(CODES)}")
        return

    if not todo:
        print(f"✅ 主表已是最新（{max(have)}），无待补交易日")
        if legacy:                                     # 没有新数据也要把格式升级落盘
            save_store(store)
            print(f"   顺带完成结构升级：{MAIN} 已写入 meta")
        return

    print(f"待补 {len(todo)} 个交易日：{todo}")
    quotes = {k: {r["date"]: r["close"] for r in kline(c, todo[0], todo[-1], 60, fresh=True)}
              for k, c in CODES.items()}

    added = []
    skipped = []
    for d in todo:
        if any(quotes[k].get(d) is None for k in CODES):
            print(f"  {d} 行情未齐，跳过")
            skipped.append(d)
            continue
        f = fetch_day(d)
        if f is None:
            print(f"  {d} 中金所持仓排名尚未发布（或取数失败）—— **跳过，不写入**"
                  f"（通常盘后 15:30~16:00 发布，稍后重跑即可）")
            skipped.append(d)
            continue
        row = {"date": d, "zx_net": f["short_chg"] - f["long_chg"]}
        row.update({k: quotes[k][d] for k in CODES})        # 行情列：与 CODES 严格同步
        row.update({
            "zx_long_chg": f["long_chg"], "zx_short_chg": f["short_chg"],
            "zx_long_pos": f["long_pos"], "zx_short_pos": f["short_pos"],
            "zx_net_pos": f["short_pos"] - f["long_pos"],
        })
        print(f"  {d}: 多Δ{f['long_chg']:+7,} 空Δ{f['short_chg']:+7,} 净空Δ{row['zx_net']:+7,}"
              f" | 创业板 {row['cyb_close']}")
        data.append(row)
        added.append(d)

    if added:
        data.sort(key=lambda x: x["date"])
        save_store(store)
        print(f"\n✅ 已写入 {MAIN}：{len(data)} 条，最新 {data[-1]['date']}")
    if skipped and not added:
        print(f"\n⚠️ 待补 {len(skipped)} 天全部跳过，主表未改动（最新仍是 {max(have)}）")
    elif skipped:
        print(f"⚠️ 另有 {len(skipped)} 天被跳过（未发布/行情未齐）：{skipped}")


if __name__ == "__main__":
    main()
