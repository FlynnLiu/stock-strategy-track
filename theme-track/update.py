#!/usr/bin/env python3
"""题材追踪 · 一键更新管线（口令：「更新题材追踪」）。

用法：
    cd theme-track
    python3 update.py 更新题材追踪          # 正常在线更新：行情/THS/新浪归档 -> 打分/回放 -> 自检 -> 生成静态页
    python3 update.py --offline             # 完全离线（零网络）：用本地K线缓存与已归档JSON重建静态页
    python3 update.py --check               # 只跑自检，不写产物文件（用本地缓存K线）
    python3 update.py 更新今日数据           # ❌ 防串台：拒绝执行并退出码2（该口令专属 money-management 操作追踪）

本模块无任何常驻 HTTP 服务端口；绝不影响 8777 / 8775 / 8000 等已有服务，也不写任何其他模块目录（只读 holidays.json）。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import scoring as sc            # noqa: E402
import cases_replay as cr       # noqa: E402
import selfcheck as scheck      # noqa: E402


def _load_mod(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, str(HERE / rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _atomic_write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def _all_codes(themes: list[dict], cases: list[dict]) -> list[str]:
    s = {str(x["code"]) for t in themes for x in t.get("stocks", [])}
    for c in cases:
        s.update(str(x) for x in (c.get("stock_codes") or []))
        s.update(str(k) for k in (c.get("extra_stock_meta") or {}).keys())
    return sorted(s)


def _offline_mkt(fm, start: str, end: str) -> dict:
    """纯离线模式（零 requests）：优先读取最近一次在线成功运行落盘的完整行情快照，保证离线重建分数不回退。"""
    snap_fp = HERE / "data" / "cache" / "mkt_snapshot.json"
    ths_cache = HERE / "data" / "cache" / "ths_boards.json"
    news_file = HERE / "data" / "news_recent.json"
    ths_boards = json.loads(ths_cache.read_text(encoding="utf-8"))["boards"] if ths_cache.exists() else {}
    news_disk = json.loads(news_file.read_text(encoding="utf-8")) if news_file.exists() else {"meta": {}, "items": []}
    if snap_fp.exists():
        m = json.loads(snap_fp.read_text(encoding="utf-8"))
        m["ths_boards"] = ths_boards or m.get("ths_boards", {})
        m["news"] = {"meta": news_disk.get("meta", {}), "items": news_disk.get("items", [])}
        m["errors"] = list(m.get("errors", [])) + ["离线模式：复用最近一次在线行情快照，未拉实时报价"]
        m["fm_source_stats"] = {"mode": "offline_snapshot_cache"}
        return m
    themes, _, _, cases = sc.load_reference_data()
    codes = _all_codes(themes, cases)
    bars_s = {}
    for c in codes:
        raw_list = fm._load_kline_cache(fm.tx_symbol(c))
        arr = [{"date": k, "open": v["open"], "close": v["close"], "high": v["high"], "low": v["low"], "vol_raw": v["vol_raw"]}
               for k, v in sorted(raw_list.items()) if start <= k <= end]
        bars_s[c] = fm.normalize_stock_kline_vol_hand(arr, None) if arr else []
    index_bars = {}
    for sym in fm.BENCHMARKS.keys():
        raw_list = fm._load_kline_cache(sym)
        arr = [{"date": k, "open": v["open"], "close": v["close"], "high": v["high"], "low": v["low"], "vol_raw": v["vol_raw"]}
               for k, v in sorted(raw_list.items()) if start <= k <= end]
        index_bars[sym] = fm._norm_index_bars(arr) if arr else []
    ths_cache = HERE / "data" / "cache" / "ths_boards.json"
    ths_boards = json.loads(ths_cache.read_text(encoding="utf-8"))["boards"] if ths_cache.exists() else {}
    news_file = HERE / "data" / "news_recent.json"
    news = json.loads(news_file.read_text(encoding="utf-8")) if news_file.exists() else {"meta": {}, "items": []}
    return {
        "bars": bars_s, "quotes": {}, "errors": ["离线模式：行情为本地K线缓存尾bar，未拉实时报价"],
        "index_bars": index_bars, "index_quotes": {},
        "index_quotes_by_code": {}, "ths_boards": ths_boards,
        "news": news, "fm_source_stats": {"mode": "offline_cache"},
    }


def _build_calendar_view(cals: list[dict], eval_date: str, now_dt: datetime) -> dict:
    soon, passed, far = [], [], []
    limit_future = (datetime.strptime(eval_date, "%Y-%m-%d") + timedelta(days=45)).strftime("%Y-%m-%d")
    for n in cals:
        sd = n.get("date") or n.get("window_start") or ""
        ed = n.get("date") or n.get("window_end") or sd
        rec = dict(n)
        rec["sort_date"] = sd
        rec["landing_trade_date"] = sc.next_trading_day(sd, include_self=True) if sd else None
        rec["calendar_days_from_eval"] = (datetime.strptime(sd, "%Y-%m-%d") - datetime.strptime(eval_date, "%Y-%m-%d")).days if sd else None
        # 过滤确保不展示 known_from 尚未到来的信息（理论上配置文件都应 <= now）
        kf = sc.parse_dt(n.get("known_from"), 15)
        rec["known_ok"] = bool(kf is None or kf <= now_dt)
        if sd and sd < eval_date and ed < eval_date:
            passed.append(rec)
        elif sd and sd > limit_future:
            far.append(rec)
        else:
            soon.append(rec)
    soon.sort(key=lambda x: x["sort_date"])
    passed.sort(key=lambda x: x["sort_date"], reverse=True)
    return {"soon": soon, "passed": passed[:12], "far": far}


def run_update(args) -> int:
    # 防串台铁律：用户口令若是「更新今日数据」「更新数据」必须拒绝
    pos_args = args.passthrough or []
    for a in pos_args:
        if a.strip() in ("更新今日数据", "更新数据"):
            print("[REFUSED] 「更新今日数据 / 更新数据」专属 money-management（操作追踪），题材追踪不接收该口令。请使用口令「更新题材追踪」。", file=sys.stderr)
            return 2

    themes, cats, cals, cases = sc.load_reference_data()
    assert len(themes) >= 5 and len(cases) >= 5, "题材或种子案例数量异常"
    fm = _load_mod("theme_fetch_market", "get-data/fetch_market.py")
    fn = _load_mod("theme_fetch_news", "get-data/fetch_news.py")

    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    today = now_dt.strftime("%Y-%m-%d")
    start_d = (now_dt - timedelta(days=275)).strftime("%Y-%m-%d")

    if args.offline or args.check:
        mkt = _offline_mkt(fm, start_d, today)
        news_info = mkt["news"]
        ths_boards = mkt["ths_boards"]
        index_quotes = {}
    else:
        print(f"[1/6] 拉取腾讯实时报价与日线K线（多域名回退 + 增量缓存）...")
        mkt = fm.collect_quotes_and_klines(themes, cases, start_d, today)
        print(f"      个股K线 {len(mkt['bars'])} 只，取数异常 {len(mkt['errors'])} 条，源统计 {fm.SOURCE_STATS}")

        print("[2/6] 拉取同花顺板块摘要与成分交叉参考...")
        ths_codes = sorted({b["code"] for t in themes for b in t.get("ths_boards", [])})
        ths_boards = fm.fetch_ths_boards(ths_codes)
        ok_cnt = sum(1 for v in ths_boards.values() if v.get("ok"))
        print(f"      同花顺板块成功 {ok_cnt}/{len(ths_codes)}")

        print("[3/6] 增量落盘新浪 7×24 快讯并做关键词粗筛...")
        news_info = fn.update_news_archive(themes, pages=4)
        news_info["items"] = news_info["recent"]
        print(f"      新浪档案累计 {news_info['meta'].get('archive_count')} 条，本次新增 {news_info['meta'].get('new_this_run')} 条")
        index_quotes = mkt["index_quotes"]
        mkt["ths_boards"] = ths_boards
        mkt["news"] = news_info
        mkt["fm_source_stats"] = dict(fm.SOURCE_STATS)
        if not args.dry_run:
            _atomic_write_json(HERE / "data" / "cache" / "mkt_snapshot.json", mkt)

    if args.check:
        rep = scheck.run_checks(mkt, ths_boards=ths_boards, verbose=True)
        print("CHECK MODE PASS" if rep["pass"] else "CHECK MODE FAIL")
        return 0 if rep["pass"] else 1

    print("[4/6] 计算 9 个题材三轴分数与生命周期状态...")
    bench_b = mkt["index_bars"]["sh000300"]
    eval_date = bench_b[-1]["date"]
    live_results = []
    for t in themes:
        bv = sc.make_basket_view_for_theme(t, mkt["bars"], mkt["quotes"], bench_b, eval_date)
        ths_primary = ths_boards.get(t["ths_boards"][0]["code"]) if t.get("ths_boards") else None
        r = sc.evaluate_basket(bv, t, sc.make_ctx_cfg_for_theme(t), now_str, cats, cals, ths_primary=ths_primary)
        # 补充同花顺副板块参考与实时换手/市值字段
        r["ths_boards_all"] = [ths_boards.get(b["code"]) for b in t.get("ths_boards", [])]
        r["ths_boards_meta"] = t.get("ths_boards", [])
        for row in r["stock_rows"]:
            q = mkt["quotes"].get(row["code"])
            if q and q.get("ts", "")[:10] == eval_date:
                row["turnover_pct"] = q.get("turnover_pct")
                row["float_mcap_yi"] = q.get("float_mcap_yi")
                row["amount_yi_q"] = round((q.get("amount_yuan") or 0) / 1e8, 2)
        live_results.append(r)

    # 雷达排序：甜点位行优先展示（同一阶段内按 sweet_score 降序；硬闸门在最后）
    stage_rank = {
        sc.STAGE_L1: 1, sc.STAGE_L0: 2, sc.STAGE_L2: 3, sc.STAGE_WATCH: 4,
        sc.STAGE_CROWD: 5, sc.STAGE_CAL: 6, sc.STAGE_CHASE: 7, sc.STAGE_FADE: 8,
    }
    for r in live_results:
        r["stage_rank"] = stage_rank.get(r["stage"], 9)
        r["is_sweet"] = r["grade"].startswith("甜点位") and not r["no_new_buy"]
    live_results.sort(key=lambda r: (0 if r["is_sweet"] else 1, r["stage_rank"], -r["sweet_score"]))

    print("[5/6] 点时回放 6 个种子案例与双/三执行模式模拟...")
    tmap = {t["id"]: t for t in themes}
    case_results = []
    for c in cases:
        case_results.append(cr.replay_case(c, tmap[c["theme_id"]], mkt["bars"], mkt["quotes"], mkt["index_bars"], cats, cals))

    print("[6/6] 运行严格自检（含点时截断无未来函数对抗测试）...")
    rep = scheck.run_checks(mkt, ths_boards=ths_boards, verbose=False)
    _atomic_write_json(HERE / "data" / "selfcheck_report.json", rep)
    if not rep["pass"]:
        print("[ABORT] 自检未通过，不覆盖页面产物！", file=sys.stderr)
        return 1
    print(f"      自检全部通过：{rep['n_checks']} 组检查，{rep['n_no_lookahead_comparisons']} 次点时截断比对 100% 一致。")

    # 市场环境卡数据（index_quotes 键为6位代码，如 '000300'、'000001'）
    iq_by_code = {v["code"]: v for v in (index_quotes or {}).values() if v and v.get("code")}
    sh_amt = (iq_by_code.get("000001") or {}).get("amount_yuan", 0)
    sz_amt = (iq_by_code.get("399106") or {}).get("amount_yuan", 0)
    turnover_wan_yi = (sh_amt + sz_amt) / 1e12  # 万亿元

    # 大盘近5日量能对比（用沪深300 vol）
    mkt_env = {
        "eval_date": eval_date,
        "price_as_of_label": f"{eval_date} 收盘" if (not mkt["quotes"] or max((q["ts"][11:16] for q in mkt["quotes"].values() if q.get("ts")), default="15:00") >= "14:55") else f"{eval_date} 盘中",
        "quote_ts_sample": max((q["ts"] for q in mkt["quotes"].values() if q.get("ts")), default=None),
        "turnover_all_yi": round((sh_amt + sz_amt) / 1e8, 0),
        "turnover_wan_yi": round(turnover_wan_yi, 3),
        "indices": [
            {"code": c6, "label": label, "name": (iq_by_code.get(c6) or {}).get("name", label),
             "price": (iq_by_code.get(c6) or {}).get("price"),
             "chg_pct": (iq_by_code.get(c6) or {}).get("change_pct")}
            for c6, label in (("000001", "上证指数"), ("000300", "沪深300"), ("399001", "深证成指"), ("399006", "创业板指"))
        ],
        "news_cutoff": now_str,
        "next_trade_date": sc.next_trading_day(eval_date),
    }

    meta = {
        "built_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "eval_date": eval_date,
        "news_cutoff": now_str,
        "price_as_of_label": mkt_env["price_as_of_label"],
        "next_trade_date": mkt_env["next_trade_date"],
        "ths_fetched_range": sorted({v["fetched_at"] for v in ths_boards.values() if v.get("fetched_at")}),
        "news_meta": (news_info or {}).get("meta", {}),
        "kline_errors": mkt.get("errors", []),
        "source_stats": mkt.get("fm_source_stats", {}),
        "selfcheck": {"pass": rep["pass"], "n_checks": rep["n_checks"], "n_no_lookahead_comparisons": rep["n_no_lookahead_comparisons"]},
    }

    cal_view = _build_calendar_view(cals, eval_date, now_dt)

    bundle = {
        "meta": meta, "mkt_env": mkt_env, "themes_cfg": themes,
        "live_results": live_results, "cases": case_results,
        "calendar_view": cal_view, "catalysts": cats, "cal_nodes": cals,
        "ths_boards": ths_boards,
        "news": {"meta": mkt["news"].get("meta", {}), "items": (mkt["news"].get("items") or mkt["news"].get("recent") or [])[:180]},
    }

    # 当日快照（含当日实际计分成分股列表，消除未来回看成分事后偏差）
    snap = {
        "date": eval_date, "saved_at": now_str,
        "themes": [
            {"theme_id": r["theme_id"], "pool_codes": sorted(s["code"] for s in r["stock_rows"]),
             "A": r["A"]["score"], "B": r["B"]["score"], "C": r["C"]["score"],
             "stage": r["stage"], "grade": r["grade"], "sweet_score": r["sweet_score"]}
            for r in live_results
        ],
    }
    if not args.dry_run:
        _atomic_write_json(HERE / "data" / "radar_latest.json", {**bundle})
        _atomic_write_json(HERE / "data" / "latest_bundle.json", bundle)
        snap_path = HERE / "data" / "snapshots" / f"{eval_date}.json"
        _atomic_write_json(snap_path, snap)
        bmod = _load_mod("theme_build", "build.py")
        # 手动「更新题材追踪」同步刷新：实时首页的「最新预览」与模拟仓估值（不交易、不覆盖当日已执行正式定时信号）
        import rt_service as rts
        with rts.file_lock():
            try:
                pv = rts.update_preview_from_live(live_results, mkt, now_dt, eval_date)
                print(f"      实时首页预览结论：{pv['action']} · {pv['theme_short_name']}（仅预览未交易；正式信号仍按交易日 09:25 起每 30 分钟一档由 rt_service 生成，收盘后不刷新）")
            except Exception as e:  # noqa: BLE001
                print(f"[WARN] 实时首页预览/模拟仓估值刷新异常（不影响题材雷达等原有产物）：{type(e).__name__}: {e}", file=sys.stderr)
            bmod.build_html(bundle, out_path=HERE / "index.html")
        print(f"[DONE] 已生成 {HERE / 'index.html'}（数据日 {eval_date}，下一交易日 {mkt_env['next_trade_date']}）")

        # 甜点位名单打印摘要（便于对话回复直接引用）
        sweets = [r["short_name"] for r in live_results if r["is_sweet"]]
        l1s = [f"{r['short_name']}({r['grade']})" for r in live_results if r["stage"] == sc.STAGE_L1]
        print("      甜点位：", sweets or "无")
        print("      L1全部：", l1s or "无")
    else:
        print("[DRY-RUN] 仅计算与自检，未写产物文件。")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="题材追踪更新管线（口令：更新题材追踪）")
    ap.add_argument("passthrough", nargs="*", help="可传中文口令「更新题材追踪」")
    ap.add_argument("--offline", action="store_true", help="离线模式：零网络，用本地缓存重建")
    ap.add_argument("--no-network", dest="offline", action="store_true", help="--offline 别名")
    ap.add_argument("--check", action="store_true", help="只跑自检，不写任何产物文件")
    ap.add_argument("--dry-run", action="store_true", help="联网计算并自检，但不写文件")
    run_update_args = ap.parse_args()
    sys.exit(run_update(run_update_args))
