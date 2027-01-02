#!/usr/bin/env python3
"""
机构股指期货持仓历史回溯（分品种 / 分品种汇总 / 分合约类型 / 分合约），供 index-futures 追踪页的
「主力/远月」分档、「品种/合约结构」表与「标的指数 × 分品种净空存量」趋势图使用
- 回溯每个交易日：中信期货(代客) 的多空持仓（存量）+ 变化，按合约类型（当月/下月/当季/下季）拆分
- **每日都保存 by_var**（分品种汇总，如 IF 的 long/short）—— 体积小，供趋势图逐日还原「分品种净空存量」
- **每日都保存 by_var_type**（品种 × 档位 的变化，如 IF-当月 / IF-远月）—— 供「IF/IC 分档净空累计 × 对应指数」图；
  只存 `long_chg`/`short_chg`（累计只需要 Δ；分品种×档位的存量无消费方，不存以控体积）
- **仅最新交易日**额外保存 by_contract（逐合约明细，如 IF2610），供结构表按合约期展示；其余日不保存以控制体积
- 输出：index-futures/history.json
    { "meta": {source, built, member, range, days, tiers, by_contract, by_var, unit},
      "daily": [ {date, total, by_var, by_type, [by_contract 仅最新日]} ] }   ← 2026-09-29 起带 meta

用法：
    python get-data/fetch_inst_history.py                 # 回溯全部历史（从 futures_all.json 取日期）
    python get-data/fetch_inst_history.py --from 2026-01-01 --to 2026-09-11
    python get-data/fetch_inst_history.py --detail-only   # 只重取最新交易日的分合约明细（快照刷新，1 次请求）
    python get-data/fetch_inst_history.py --backfill-vars # 只补历史缺失的 by_var（分品种汇总，幂等）
    python get-data/fetch_inst_history.py --backfill-vt   # 只补历史缺失的 by_var_type（品种×档位变化，幂等）
"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fetch_cffex_detail import (
    fetch_rank, member_position, aggregate_total, classify_day,
)

MEMBER = "中信期货(代客)"
VARS = ("IF", "IH", "IC", "IM")
ROOT = Path(__file__).resolve().parent.parent
MAIN_DATA = ROOT / "index-futures" / "futures_all.json"
OUT_FILE = ROOT / "index-futures" / "history.json"


def main_rows() -> list:
    """读主表行（index-futures/futures_all.json）；兼容迁移期的旧「裸数组」格式"""
    raw = json.load(open(MAIN_DATA))
    return raw["daily"] if isinstance(raw, dict) else raw


def var_summary(pos: dict) -> dict:
    """**分品种汇总**（IF/IH/IC/IM 各自的 long/short 及变化）—— 逐日保留，体积小。

    供页面还原「分品种净空存量」= `short − long`（与主表 `zx_net_pos` 同口径）。
    ⚠️ 逐日累加时**只按合约代码前缀**归属品种（IF2610 → IF），与 `by_contract` 的键规则一致。
    """
    out = {}
    for s, v in pos.items():
        var = s[:2]
        if var not in VARS:
            continue
        a = out.setdefault(var, {"long": 0, "short": 0, "long_chg": 0, "short_chg": 0})
        for k in ("long", "short", "long_chg", "short_chg"):
            a[k] += v[k]
    return {k: out[k] for k in VARS if k in out}


def var_type_summary(pos: dict, types: dict) -> dict:
    """**品种 × 档位**的变化汇总 → `{IF: {"当月": {"long_chg":…, "short_chg":…}, "远月": …}}`

    ⚠️ 为什么单独要这一层（2026-11-05 加）：`by_type` 是**四品种加总**的档位，`by_var` 是**品种加总**的档位，
       两者都拿不到「IF 的当月」这种交叉格 —— 而「IF 远月净空累计 × 沪深300」必须用交叉格，
       否则 IF 的图里会混进 IC/IM 的移仓量（各品种的滚仓节奏完全不同）。
    ⚠️ 只存 `long_chg`/`short_chg`：累计只用到 Δ；分品种×档位的**存量**没有消费方，
       存了会让 history.json 再涨一倍（201 天 × 16 格 × 2 个存量字段）。
    📌 档位归并：`下月/当季/下季` → **远月**（与页面「远月 = 下月 + 当季 + 下季」一致）。
    """
    out = {}
    for symbol, v in pos.items():
        var = symbol[:2]
        if var not in VARS:
            continue
        t = types[symbol]
        t = "当月" if t == "当月" else "远月"          # 下月/当季/下季 合并
        a = out.setdefault(var, {}).setdefault(t, {"long_chg": 0, "short_chg": 0})
        a["long_chg"] += v["long_chg"]
        a["short_chg"] += v["short_chg"]
    return {v: out[v] for v in VARS if v in out}


def fetch_day(date_str: str) -> dict | None:
    """某日：中信期货分品种汇总、分合约类型的多空持仓与变化（+ 逐合约明细 by_contract）"""
    try:
        result = fetch_rank(date_str.replace("-", ""))
    except Exception:
        return None
    pos = member_position(result, MEMBER)
    if not pos:
        return None

    total = aggregate_total(pos)      # 全合约原始合计（by_type 四档的校验基准）

    by_type = {}
    # 用全市场挂牌合约（result.keys()）定档，避免个别品种缺某合约导致档位偏移
    types = classify_day(list(result.keys()), date_str)
    for symbol, v in pos.items():
        t = types[symbol]
        a = by_type.setdefault(t, {"long": 0, "short": 0, "long_chg": 0, "short_chg": 0})
        for k in ("long", "short", "long_chg", "short_chg"):
            a[k] += v[k]

    # 逐合约明细：合约键保持 IF2610 形式，合约期（2610）由页面侧从键中截取
    by_contract = {s: {k: v[k] for k in ("long", "short", "long_chg", "short_chg")}
                   for s, v in sorted(pos.items())}

    return {"date": date_str, "total": total, "by_var": var_summary(pos),
            "by_var_type": var_type_summary(pos, types),
            "by_type": by_type, "by_contract": by_contract}


def write_out(done: dict):
    """落盘。by_contract 只保留最新交易日——该快照供 index-futures 结构表使用，
    历史各日的逐合约明细无消费方，全部保留会把文件撑大约 4 倍。
    **by_var（分品种汇总）则逐日全部保留** —— 它是「分品种净空存量」趋势图的数据源，
    体积小（4 品种 × 4 字段/天）。
    """
    daily = [done[d] for d in sorted(done.keys())]
    if daily:
        newest = daily[-1]["date"]
        for rec in daily:
            if rec["date"] != newest:
                rec.pop("by_contract", None)
    meta = {
        "source": "中金所（分合约分会员持仓排名，经 AKShare fetch_rank）",
        "built": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "member": MEMBER,
        "range": [daily[0]["date"], daily[-1]["date"]] if daily else [],
        "days": len(daily),
        "tiers": "当月 / 下月 / 当季 / 下季（按挂牌合约月份规则定档，不做交割日切换）",
        "by_contract": "仅最新交易日保留（供「品种 / 合约结构」表；逐合约键形如 IF2610）",
        "by_var": "逐日保留四品种汇总（long/short/long_chg/short_chg）—— 供趋势图算「分品种净空存量 = short − long」",
        "by_var_type": "逐日保留「品种 × 档位」的变化（long_chg/short_chg；档位只分 当月/远月）—— "
                       "供「IF/IC 分档净空累计 × 对应指数」图；只存 Δ，不存存量以控体积",
        "unit": "手",
    }
    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    json.dump({"meta": meta, "daily": daily}, open(OUT_FILE, "w"),
              ensure_ascii=False, indent=1)
    n_var = sum(1 for r in daily if r.get("by_var"))
    print(f"✅ 已写入 {OUT_FILE}：{len(daily)} 个交易日｜含 by_var {n_var} 天")
    if daily:
        r = daily[-1]
        print(f"   最新 {r['date']}: 全合约 多{r['total']['long']:,}/空{r['total']['short']:,} "
              f"净{r['total']['net']:+,}｜分合约明细 {len(r.get('by_contract', {}))} 个合约")
        if r.get("by_var"):
            print("   分品种净空存量：" + "｜".join(
                f"{v} {a['short'] - a['long']:+,}" for v, a in r["by_var"].items()))


def backfill_vars(store: dict):
    """**只补历史缺失的 `by_var`（分品种汇总）**，不动 `total` / `by_type` / `by_contract`。

    与 `--rebuild` 的区别：rebuild 会把所有字段按当前口径重算（有口径漂移风险），
    本通道**只新增一个字段**，因此对既有数据零风险。**幂等**：已有 `by_var` 的日期直接跳过。
    """
    daily = store["daily"]
    todo = [x for x in daily if not x.get("by_var")]
    print(f"待补 by_var：{len(todo)} / {len(daily)} 天（已有的跳过）")
    ok = fail = 0
    for i, x in enumerate(todo, 1):
        try:
            r = fetch_day(x["date"])
        except Exception as e:
            print(f"  ⚠️ {x['date']} 失败 {type(e).__name__} {str(e)[:60]}")
            r = None
        if r and r.get("by_var"):
            # ⚠️ 只写 by_var，其余字段原样保留（绝不用新拉的覆盖）
            x["by_var"] = r["by_var"]
            ok += 1
        else:
            fail += 1
            print(f"  ⚠️ {x['date']} 无 by_var（跳过）")
        if i % 20 == 0:
            print(f"  进度 {i}/{len(todo)}（成功 {ok} / 失败 {fail}）", flush=True)
        if i % 40 == 0:                       # 中途落盘，防长跑中断丢进度
            json.dump(store, open(OUT_FILE, "w"), ensure_ascii=False, indent=1)
    store["meta"]["built"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    store["meta"]["by_var"] = ("逐日保留四品种汇总（long/short/long_chg/short_chg）—— "
                              "供趋势图算「分品种净空存量 = short − long」")
    json.dump(store, open(OUT_FILE, "w"), ensure_ascii=False, indent=1)
    print(f"✅ by_var 补齐完成：成功 {ok} 天 / 失败 {fail} 天")
    return 0


def backfill_vt(store: dict):
    """**只补历史缺失的 `by_var_type`（品种 × 档位变化）**，不动任何既有字段。

    与 `--backfill-vars` 同构：独立通道、只新增字段、**幂等**（已有的日期跳过）。
    ⚠️ 每补一天都要重新抓一次分合约排名（无法从既有 `by_var`/`by_type` 反推交叉格）。
    """
    daily = store["daily"]
    todo = [x for x in daily if not x.get("by_var_type")]
    print(f"待补 by_var_type：{len(todo)} / {len(daily)} 天（已有的跳过）")
    ok = fail = 0
    for i, x in enumerate(todo, 1):
        try:
            r = fetch_day(x["date"])
        except Exception as e:
            print(f"  ⚠️ {x['date']} 失败 {type(e).__name__} {str(e)[:60]}")
            r = None
        if r and r.get("by_var_type"):
            x["by_var_type"] = r["by_var_type"]      # ⚠️ 只写这一个字段
            ok += 1
        else:
            fail += 1
            print(f"  ⚠️ {x['date']} 无 by_var_type（跳过）")
        if i % 20 == 0:
            print(f"  进度 {i}/{len(todo)}（成功 {ok} / 失败 {fail}）", flush=True)
        if i % 40 == 0:
            store["meta"]["built"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            json.dump(store, open(OUT_FILE, "w"), ensure_ascii=False, indent=1)
    store["meta"]["built"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    store["meta"]["by_var_type"] = ("逐日保留「品种 × 档位」的变化（long_chg/short_chg；档位只分 当月/远月）—— "
                                    "供「IF/IC 分档净空累计 × 对应指数」图；只存 Δ，不存存量以控体积")
    json.dump(store, open(OUT_FILE, "w"), ensure_ascii=False, indent=1)
    print(f"✅ by_var_type 补齐完成：成功 {ok} 天 / 失败 {fail} 天")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="frm", default="")
    ap.add_argument("--to", dest="to", default="")
    ap.add_argument("--rebuild", action="store_true", help="忽略已有数据，全量重跑（口径变更后使用）")
    ap.add_argument("--detail-only", action="store_true",
                    help="只重取最新交易日的分合约明细（by_contract 快照），不做历史回溯")
    ap.add_argument("--backfill-vars", action="store_true",
                    help="只补历史缺失的 by_var（分品种汇总），不动其他字段（幂等）")
    ap.add_argument("--backfill-vt", action="store_true",
                    help="只补历史缺失的 by_var_type（品种×档位变化），不动其他字段（幂等）")
    args = ap.parse_args()

    if args.backfill_vars or args.backfill_vt:   # 独立通道：只加字段，不重算任何既有数据
        if not OUT_FILE.exists():
            sys.exit(f"❌ 缺少 {OUT_FILE}，请先正常回溯：python get-data/fetch_inst_history.py")
        store = json.load(open(OUT_FILE))
        if args.backfill_vars:
            return backfill_vars(store)
        return backfill_vt(store)

    # 日期列表：默认取主表已有交易日（已验证）；可用 --from/--to 覆盖
    rows = main_rows()
    if args.frm and args.to:
        dates = [d["date"] for d in rows if args.frm <= d["date"] <= args.to]
    else:
        dates = [d["date"] for d in rows]

    # 断点续跑：已有历史则只补缺失日期
    done = {}
    if OUT_FILE.exists() and not args.rebuild:
        try:
            prev = json.load(open(OUT_FILE))
            done = {r["date"]: r for r in prev.get("daily", [])}
        except Exception:
            done = {}

    if args.detail_only:
        newest = dates[-1]
        print(f"只刷新最新交易日 {newest} 的分合约明细…")
        r = fetch_day(newest)
        if not r:
            sys.exit(f"⚠️ {newest} 拉取失败，未写入")
        done[newest] = r
        write_out(done)
        return

    todo = [d for d in dates if d not in done]
    print(f"日期范围 {dates[0]} ~ {dates[-1]}（{len(dates)} 天），已有 {len(done)} 天，待拉取 {len(todo)} 天")

    for i, ds in enumerate(todo, 1):
        r = fetch_day(ds)
        if r:
            done[ds] = r
        else:
            print(f"  ⚠️ {ds} 无数据")
        if i % 20 == 0:
            print(f"  进度 {i}/{len(todo)}")

    write_out(done)


if __name__ == "__main__":
    main()
