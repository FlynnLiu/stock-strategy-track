#!/usr/bin/env python3
"""题材追踪 · 实时信号与模拟仓后台调度器（无 HTTP 端口，绝不触碰 8777 / 8775 / 8000）。

职责与边界：
1. 每个 A 股交易日 **09:25 起每 30 分钟一档**（09:25 / 09:55 / 10:25 / 10:55 / 11:25 / 13:25 / 13:55 / 14:25 / 14:55，午休跳过，14:55 为收盘前最后一档，**收盘后不刷新**；每档 +10 秒触发）各刷新一次正式操作信号：
   - 拉取腾讯实时报价与日线 K 线（含当日盘中 bar 合并）；
   - 按当前 `themes.json` / `catalysts.json` / `calendar.json` 打分（as_of = 信号生成时刻，盘中看不到尚未公开的消息）；
   - 生成多题材并行信号：所有 重仓入场 / 轻仓试错 / 提前埋伏 题材都生成买入计划（三类策略分仓独立记账），持仓题材各自按纪律触发清仓离场；
   - 按用户规则驱动模拟仓成交（1 亿元初始本金上限、整手、T+1、涨停不买/跌停不卖、双边 15bp）并落盘；
   - 重建 `theme-track/index.html`，只刷新实时追踪首页数据，不改动其他 4 个子 Tab 的题材分析内容。
2. 交易时段内每 ~60 秒做一次轻量报价估值（只刷持仓现价/浮盈和展示标的最新价，不重新发信号、不交易；收盘后不刷新）。
3. **题材本身（题材池 themes.json、催化库 catalysts.json、日历 calendar.json）绝不自动修改**，只能由用户手动口令「更新题材追踪」触发 `update.py` 更新。本模块也不接受「更新今日数据」（该口令专属操作追踪 money-management）。

用法：
    python3 rt_service.py start       # 后台启动常驻调度进程（写 pid 文件、日志到 logs/rt_service.log）
    python3 rt_service.py stop        # 停止本模块调度进程（校验 PID 命令行归属 theme-track/rt_service.py）
    python3 rt_service.py restart     # 重启
    python3 rt_service.py status      # 查看运行状态、下一刷新时点、模拟仓概况
    python3 rt_service.py run-now     # 立即跑一次「正式信号流程」（仅允许交易时段且当日该档未执行过；否则仅刷新估值/预览）
    python3 rt_service.py preview     # 仅刷新行情、预览结论与模拟仓估值（不交易，可在任意时间手动运行）
    python3 rt_service.py close-fill  # 用户明确要求的「收盘后按当日收盘价补做今日信号」（仅当日交易日、仅一次，幂等）
    python3 rt_service.py daemon      # 内部：前台运行调度主循环（由 start 通过 start_new_session 拉起）
"""
from __future__ import annotations

import copy
import importlib.util
import json
import os
import signal
import subprocess
import sys
import time

_IS_WIN = os.name == "nt"
if _IS_WIN:  # Windows 无 fcntl：文件锁改用 msvcrt.locking
    import msvcrt
else:
    import fcntl
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "data"
LOG_DIR = HERE / "logs"

sys.path.insert(0, str(HERE))

import scoring as sc                 # noqa: E402
import live_strategy as ls           # noqa: E402

ACCT_PATH = DATA_DIR / "sim_account.json"
STATE_PATH = DATA_DIR / "rt_state.json"
HIST_PATH = DATA_DIR / "signal_history.json"
HEARTBEAT_PATH = DATA_DIR / "rt_heartbeat.json"
PID_PATH = DATA_DIR / "rt_service.pid"
LOCK_PATH = DATA_DIR / ".rt_signal.lock"
LOG_PATH = LOG_DIR / "rt_service.log"

# (档位名, 触发时间, 允许补跑截止时间)：09:25 起每 30 分钟一档（与 live_strategy.SLOT_TIMES 对齐），
# 午休 11:30~13:00 跳过，14:55 为收盘前最后一档；只在窗口内补跑，避免休眠唤醒后在过时价位追单；收盘后不刷新。
_SLOT_END = {
    "09:25": "09:45:00", "09:55": "10:15:00", "10:25": "10:45:00", "10:55": "11:15:00",
    "11:25": "11:30:00",
    "13:25": "13:45:00", "13:55": "14:15:00", "14:25": "14:45:00", "14:55": "14:59:50",
}
SLOTS = [(hm, f"{hm}:10", _SLOT_END[hm]) for hm in ls.SLOT_TIMES]

STOP_FLAG = False


def _load_fm():
    spec = importlib.util.spec_from_file_location("theme_rt_fetch_market", str(HERE / "get-data" / "fetch_market.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def atomic_write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def read_json(path: Path, default=None):
    if not path.exists():
        return copy.deepcopy(default) if default is not None else None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return copy.deepcopy(default) if default is not None else None


@contextmanager
def file_lock():
    """进程间互斥锁：防止定时信号进程与手动「更新题材追踪」并发读写模拟仓/状态/页面。

    跨平台：POSIX 用 fcntl.flock，Windows 用 msvcrt.locking（锁定文件首字节）。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fd = open(LOCK_PATH, "a+")
    try:
        if _IS_WIN:
            if os.fstat(fd.fileno()).st_size == 0:
                fd.write("L")
                fd.flush()
            while True:
                try:
                    fd.seek(0)
                    msvcrt.locking(fd.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            try:
                yield
            finally:
                try:
                    fd.seek(0)
                    msvcrt.locking(fd.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                try:
                    fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
    finally:
        fd.close()


def load_account(now_str: str | None = None) -> dict:
    acct = read_json(ACCT_PATH, None)
    # v2 = 多题材并行·三类策略分仓（有 meta + sleeves，无顶层 cash）；v1 = 旧单账户（有 meta + cash）
    is_v2 = isinstance(acct, dict) and "meta" in acct and isinstance(acct.get("sleeves"), dict)
    is_v1 = isinstance(acct, dict) and "meta" in acct and "cash" in acct
    if not is_v2 and not is_v1:
        acct = ls.init_account(now_str)
        return acct
    if is_v1:
        # 旧字段兜底（向后兼容）→ 迁移为 v2 三分仓
        acct.setdefault("positions", {})
        acct.setdefault("trades", [])
        acct.setdefault("equity", [])
        acct.setdefault("theme_state", {})
        acct.setdefault("pending_exit", False)
        acct.setdefault("applied_signal_ids", [])
        acct["meta"].setdefault("init_cash", ls.INIT_CASH)
        acct["meta"].setdefault("cost_side", ls.COST_SIDE)
        acct = ls.migrate_account(acct, now_str)
    acct = ls.ensure_account_v2(acct, now_str)
    return acct


def save_account(acct: dict) -> None:
    atomic_write_json(ACCT_PATH, acct)


def load_rt_state() -> dict:
    st = read_json(STATE_PATH, None) or {}
    st.setdefault("current_official", None)
    st.setdefault("latest_preview", None)
    st.setdefault("latest_quotes", {})
    st.setdefault("updated_at", None)
    st.setdefault("price_as_of_label", None)
    st.setdefault("quote_ts_sample", None)
    st.setdefault("last_tick", None)
    st.setdefault("last_error", None)
    return st


def save_rt_state(st: dict) -> None:
    atomic_write_json(STATE_PATH, st)


def append_signal_history(sig_entry: dict) -> None:
    obj = read_json(HIST_PATH, None) or {"signals": []}
    signals = obj.get("signals") or []
    # 幂等去重：同一 signal_id 不重复入库
    sid = sig_entry.get("signal_id")
    if any(x.get("signal_id") == sid for x in signals):
        # 若重跑是幂等跳过的也不覆盖原始正式记录（保留首次执行流水）
        return
    signals.insert(0, sig_entry)
    obj["signals"] = signals[:600]
    atomic_write_json(HIST_PATH, obj)


def write_heartbeat(running: bool = True, extra: dict | None = None) -> None:
    now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    h = read_json(HEARTBEAT_PATH, None) or {}
    h.update({"ts": now_s, "epoch": time.time(), "pid": os.getpid(), "running": running, "slots": list(ls.SLOT_TIMES)})
    if extra:
        h.update(extra)
    atomic_write_json(HEARTBEAT_PATH, h)


def next_refresh_info(now_dt: datetime | None = None) -> dict:
    now_dt = now_dt or datetime.now()
    today = now_dt.strftime("%Y-%m-%d")
    hms = now_dt.strftime("%H:%M:%S")
    is_td = sc.is_trading_day(today)
    next_d = today
    next_hm = ls.SLOT_TIMES[0]
    is_td_slot = False
    hit_today = None
    if is_td:
        for hm in ls.SLOT_TIMES:
            if hms < f"{hm}:10":
                hit_today = hm
                break
    if hit_today:
        next_d, next_hm, is_td_slot = today, hit_today, True
    else:
        next_d = sc.next_trading_day(today, include_self=False)
        next_hm, is_td_slot = ls.SLOT_TIMES[0], True
    target_dt = datetime.strptime(f"{next_d} {next_hm}:00", "%Y-%m-%d %H:%M:%S")
    delta_s = max(0, int((target_dt - now_dt).total_seconds()))
    hh, rem = divmod(delta_s, 3600)
    mm, ss = divmod(rem, 60)
    day_tag = "今日" if next_d == today else next_d
    return {
        "next_date": next_d, "next_slot": next_hm, "next_ts": target_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "text": f"{day_tag} {next_hm}（约 {hh}小时{mm:02d}分{ss:02d}秒后）", "epoch": int(target_dt.timestamp()),
        "is_today": is_td_slot and next_d == today,
    }


def score_live_results(mkt: dict, themes: list[dict], cats: list[dict], cals: list[dict],
                       now_str: str, ths_boards: dict | None = None, board_meta_themes: list[dict] | None = None) -> tuple[list[dict], str]:
    """共享打分入口（update.py 与 rt_service.py 完全同口径）。"""
    ths_boards = ths_boards or {}
    bench_b = mkt["index_bars"]["sh000300"]
    eval_date = bench_b[-1]["date"]
    out = []
    for t in themes:
        bv = sc.make_basket_view_for_theme(t, mkt["bars"], mkt.get("quotes", {}), bench_b, eval_date)
        ths_primary = ths_boards.get(t["ths_boards"][0]["code"]) if t.get("ths_boards") and t["ths_boards"] else None
        r = sc.evaluate_basket(bv, t, sc.make_ctx_cfg_for_theme(t), now_str, cats, cals, ths_primary=ths_primary)
        r["ths_boards_all"] = [ths_boards.get(b["code"]) for b in t.get("ths_boards", [])]
        r["ths_boards_meta"] = t.get("ths_boards", [])
        for row in r["stock_rows"]:
            q = mkt.get("quotes", {}).get(row["code"])
            if q and q.get("ts", "")[:10] == eval_date:
                row["turnover_pct"] = q.get("turnover_pct")
                row["float_mcap_yi"] = q.get("float_mcap_yi")
                row["amount_yi_q"] = round((q.get("amount_yuan") or 0) / 1e8, 2)
        r["is_sweet"] = r["grade"].startswith("甜点位") and not r["no_new_buy"]
        out.append(r)
    return out, eval_date


def _quotes_summary(quotes: dict, eval_date: str) -> dict:
    out = {}
    for c, q in (quotes or {}).items():
        if not q or not q.get("price"):
            continue
        pc = q.get("prev_close")
        chg = round((float(q["price"]) / float(pc) - 1) * 100, 2) if pc else None
        out[c] = {"price": q["price"], "chg_pct": chg, "ts": q.get("ts"), "limit_up": q.get("limit_up"), "limit_down": q.get("limit_down")}
    return out


def _price_label(mkt: dict, now_dt: datetime, eval_date: str) -> tuple[str, str]:
    quotes = mkt.get("quotes", {})
    tss = [q.get("ts", "") for q in quotes.values() if q.get("ts")]
    ts_sample = max(tss) if tss else ""
    if eval_date == now_dt.strftime("%Y-%m-%d") and ("09:25:00" <= now_dt.strftime("%H:%M:%S") <= "15:00:00"):
        label = f"{eval_date} 盘中实时价"
    elif eval_date == now_dt.strftime("%Y-%m-%d"):
        label = f"{eval_date} 收盘"
    else:
        label = f"{eval_date} 最近交易日收盘"
    return label, ts_sample


def _compact_account_after(st: dict) -> dict:
    """去掉逐持仓明细后写入 rt_state（保留分仓统计，避免状态文件膨胀）。"""
    out = {k: v for k, v in st.items() if k != "pos_rows"}
    ss = {}
    for a, d in (st.get("sleeve_stats") or {}).items():
        ss[a] = {k: v for k, v in d.items() if k != "pos_rows"}
    out["sleeve_stats"] = ss
    return out


def update_preview_from_live(live_results: list[dict], mkt: dict, now_dt: datetime,
                             eval_date: str, label: str = "") -> dict:
    """供 update.py 在手动「更新题材追踪」后调用：刷新预览结论与模拟仓估值，但绝不交易、绝不覆盖已执行的定时正式信号。

    调用方必须已持有 file_lock() 或自行保证无并发。
    """
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    acct = load_account(now_str)
    ls.mark_account(acct, mkt.get("quotes", {}), now_str)
    save_account(acct)

    # 判断预览标签：收盘后/非交易时段统一标为「收盘/最新预案预览（未交易）」，避免与盘中正式信号混淆
    if label:
        mode_label = label
    elif eval_date == now_dt.strftime("%Y-%m-%d") and (("09:30:00" <= now_dt.strftime("%H:%M:%S") <= "11:30:00") or ("13:00:00" <= now_dt.strftime("%H:%M:%S") <= "15:00:00")):
        mode_label = "盘中即时参考（未交易）"
    else:
        mode_label = "收盘预案预览（未交易）"

    sig_id = f"{now_dt.strftime('%Y-%m-%d')}_preview_{now_dt.strftime('%H%M%S')}"
    preview = ls.decide_signals(live_results, acct, now_str, mode_label, is_official=False,
                                    signal_id=sig_id, extra_quotes=mkt.get("quotes", {}))
    price_label, ts_sample = _price_label(mkt, now_dt, eval_date)

    st = load_rt_state()
    st["latest_preview"] = preview
    st["latest_quotes"] = _quotes_summary(mkt.get("quotes", {}), eval_date)
    st["updated_at"] = now_str
    st["price_as_of_label"] = price_label
    st["quote_ts_sample"] = ts_sample
    st["price_label_for_preview"] = price_label
    save_rt_state(st)
    return preview


def _fetch_and_score_online(now_dt: datetime) -> tuple[dict, list[dict], dict, str]:
    themes, cats, cals, cases = sc.load_reference_data()
    fm = _load_fm()
    today = now_dt.strftime("%Y-%m-%d")
    start_d = (now_dt - timedelta(days=275)).strftime("%Y-%m-%d")
    mkt = fm.collect_quotes_and_klines(themes, cases, start_d, today)
    ths_cache = read_json(DATA_DIR / "cache" / "ths_boards.json", {}) or {}
    ths_boards = ths_cache.get("boards") or {}
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    live, eval_date = score_live_results(mkt, themes, cats, cals, now_str, ths_boards=ths_boards)
    return mkt, live, ths_boards, eval_date


def run_official_tick(slot_label: str, now_dt: datetime | None = None, force_window_check: bool = False) -> dict:
    """执行一次正式档位信号（09:25 起每 30 分钟一档；拉行情→打分→分级→模拟成交→落盘→重建 HTML）。"""
    now_dt = now_dt or datetime.now()
    today = now_dt.strftime("%Y-%m-%d")
    with file_lock():
        st = load_rt_state()
        if not sc.is_trading_day(today) and not force_window_check:
            raise RuntimeError(f"{today} 非交易日，拒绝执行正式盘中信号")
        try:
            mkt, live, _ths, eval_date = _fetch_and_score_online(now_dt)
            now_exec_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if not (("09:25:00" <= now_exec_str[11:] <= "11:30:00") or ("13:00:00" <= now_exec_str[11:] <= "15:00:00")) and not force_window_check:
                raise RuntimeError(f"当前系统时间 {now_exec_str} 不在交易时段内，取消正式信号执行")

            acct = load_account(now_exec_str)
            sid = f"{today}_{slot_label}"
            # 先按当前持仓和最新行情判定主信号，再执行模拟交易
            sig = ls.decide_signals(live, acct, now_exec_str, slot_label, is_official=True,
                                        signal_id=sid, extra_quotes=mkt.get("quotes", {}))
            exec_res = ls.apply_decision(acct, sig, mkt.get("quotes", {}), now_exec_str)
            sig["exec_result"] = exec_res
            st_after = ls.mark_account(acct, mkt.get("quotes", {}), now_exec_str)
            sig["account_after"] = _compact_account_after(st_after)

            save_account(acct)
            append_signal_history(sig)

            # 正式信号作为主结论（即便本次是重复幂等执行也指向同一 sid 的结论）
            st["current_official"] = sig
            st["latest_preview"] = ls.decide_signals(live, acct, now_exec_str, "最新行情即时参考（未交易）",
                                                         is_official=False, signal_id=f"{sid}_after_preview",
                                                         extra_quotes=mkt.get("quotes", {}))
            st["latest_quotes"] = _quotes_summary(mkt.get("quotes", {}), eval_date)
            st["updated_at"] = now_exec_str
            price_label, ts_sample = _price_label(mkt, now_dt, eval_date)
            st["price_as_of_label"] = price_label
            st["quote_ts_sample"] = ts_sample
            st["last_tick"] = {"slot_label": slot_label, "ts": now_exec_str, "signal_id": sid,
                               "action": sig["action"], "summary": exec_res.get("summary_text", ""), "ok": True}
            st["last_error"] = None
            st["next_refresh"] = next_refresh_info(now_dt)
            save_rt_state(st)

            bundle = read_json(DATA_DIR / "latest_bundle.json", None)
            if bundle:
                import build as html_build
                html_build.build_html(bundle)
            write_heartbeat(True, {"last_official_ts": now_exec_str})
            return {"ok": True, "signal_id": sid, "action": sig["action"], "summary": exec_res.get("summary_text", "")}
        except Exception as e:  # noqa: BLE001
            err_s = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} [{slot_label}] {type(e).__name__}: {e}"
            st["last_error"] = err_s
            save_rt_state(st)
            raise


def run_close_fill(slot_label: str = "15:00收盘", now_dt: datetime | None = None) -> dict:
    """用户明确要求的「收盘后按当日收盘价补做今日信号」。

    使用最新 bundle 打分结论 + 当日收盘报价（latest_quotes / stock_rows.close），
    以 15:00:00 作为信号与成交时点（允许收盘后执行，其余约束照旧）；同一 signal_id 幂等。
    """
    now_dt = now_dt or datetime.now()
    today = now_dt.strftime("%Y-%m-%d")
    now_exec = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    with file_lock():
        if not sc.is_trading_day(today):
            raise RuntimeError(f"{today} 非交易日，拒绝按收盘价补做信号")
        bundle = read_json(DATA_DIR / "latest_bundle.json", None)
        if not bundle:
            raise RuntimeError("缺少 latest_bundle.json，请先运行 update.py 更新题材追踪")
        live = bundle["live_results"]
        st = load_rt_state()
        lq = st.get("latest_quotes") or {}
        quotes = {}
        for c, q in lq.items():
            if q and q.get("price") and str(q.get("ts", ""))[:10] == today:
                quotes[c] = {"price": float(q["price"]), "limit_up": q.get("limit_up"),
                             "limit_down": q.get("limit_down"), "ts": q.get("ts")}
        # 补齐 live_results 中缺报价的标的（用当日收盘价 stock_rows.close）
        for r in live:
            for srow in r.get("stock_rows", []):
                c = srow.get("code")
                if c and c not in quotes and srow.get("close"):
                    quotes[c] = {"price": float(srow["close"]), "limit_up": srow.get("limit_up"),
                                 "limit_down": srow.get("limit_down"), "ts": f"{today} 15:00:00"}

        acct = load_account(now_exec)
        sig_ts = f"{today} 15:00:00"
        sid = f"{today}_close"
        sig = ls.decide_signals(live, acct, sig_ts, slot_label, is_official=True,
                                    signal_id=sid, extra_quotes=quotes)
        exec_res = ls.apply_decision(acct, sig, quotes, sig_ts, allow_offsession=True)
        sig["exec_result"] = exec_res
        st_after = ls.mark_account(acct, quotes, now_exec)
        sig["account_after"] = _compact_account_after(st_after)
        save_account(acct)
        append_signal_history(sig)

        st["current_official"] = sig
        st["latest_preview"] = ls.decide_signals(live, acct, now_exec, "最新行情即时参考（未交易）",
                                                     is_official=False, signal_id=f"{sid}_after_preview",
                                                     extra_quotes=quotes)
        st["updated_at"] = now_exec
        st["last_tick"] = {"slot_label": slot_label, "ts": sig_ts, "signal_id": sid,
                           "action": sig["action"], "summary": exec_res.get("summary_text", ""), "ok": True}
        st["last_error"] = None
        st["next_refresh"] = next_refresh_info(now_dt)
        save_rt_state(st)

        import build as html_build
        html_build.build_html(bundle)
        write_heartbeat(True, {"last_official_ts": sig_ts})
        return {"ok": True, "signal_id": sid, "action": sig["action"], "theme": sig["theme_short_name"],
                "summary": exec_res.get("summary_text", ""), "fills": exec_res.get("fills", [])}


def run_preview_refresh(label: str = "", mkt: dict | None = None) -> dict:
    """只刷新行情、预览与模拟仓估值（绝不交易），可在任意时间手动或收盘后调用。"""
    now_dt = datetime.now()
    with file_lock():
        if mkt is None:
            mkt, live, _ths, eval_date = _fetch_and_score_online(now_dt)
        else:
            themes, cats, cals, _cases = sc.load_reference_data()
            bench_b = mkt["index_bars"]["sh000300"]
            eval_date = bench_b[-1]["date"]
            live, eval_date = score_live_results(mkt, themes, cats, cals, now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                                                 ths_boards=mkt.get("ths_boards") or {})
        preview = update_preview_from_live(live, mkt, now_dt, eval_date, label=label)
        bundle = read_json(DATA_DIR / "latest_bundle.json", None)
        if bundle:
            import build as html_build
            html_build.build_html(bundle)
        return preview


def run_valuation_tick(online: bool = True) -> dict:
    """交易时段每 ~60 秒一次的轻量估值：只拉实时报价，更新持仓浮盈与展示标的现价，不改信号、不交易。"""
    with file_lock():
        now_dt = datetime.now()
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        st = load_rt_state()
        acct = load_account(now_str)
        themes, _cats, _cals, _cases = sc.load_reference_data()
        codes = sorted({str(s["code"]) for t in themes for s in t.get("stocks", [])} | set(acct.get("positions", {}).keys()))
        if online:
            fm = _load_fm()
            quotes = fm.fetch_quotes(codes)
            iq = fm.fetch_quotes(list(fm.BENCHMARKS.keys()))
            for k, v in (iq or {}).items():
                if v and v.get("price"):
                    st.setdefault("index_quotes", {})[k] = {"price": v["price"], "chg_pct": round((float(v["price"]) / float(v["prev_close"]) - 1) * 100, 2) if v.get("prev_close") else None}
            qd_ok = sum(1 for q in quotes.values() if str(q.get("ts", ""))[:10] == now_dt.strftime("%Y-%m-%d"))
            if quotes and qd_ok == 0:
                # 非交易日或报价日期未滚动到今天（如节假日调休）：仍可用于显示报价，但不写当日净值曲线误导
                is_real_today_quote = False
            else:
                is_real_today_quote = True
        else:
            quotes = {}
            is_real_today_quote = False

        ls.mark_account(acct, quotes, now_str)
        for _a, _sl in ls.iter_sleeves(acct):
            for code, pos in (_sl.get("positions") or {}).items():
                q = quotes.get(code)
                if q and q.get("price"):
                    pos["last"] = float(q["price"])
        # 盘中净值曲线每 60s 记一点（只在报价确实属于今天时记）
        if is_real_today_quote:
            m = ls.mark_account(acct, quotes, now_str)
            eq = acct.setdefault("equity", [])
            rec_a = {"ts": now_str, "date": now_str[:10], "equity": m["equity"], "cash": m["cash"], "mv": m["mv"], "pnl": m["pnl"]}
            if not eq or (datetime.strptime(now_str, "%Y-%m-%d %H:%M:%S") - datetime.strptime(eq[-1]["ts"], "%Y-%m-%d %H:%M:%S")).total_seconds() >= 50:
                eq.append(rec_a)
            else:
                eq[-1] = rec_a
            # 三类策略分仓各自记录盘中浮盈净值曲线（每 50s 一点，供逐策略复盘对比）
            for _a, _sl in ls.iter_sleeves(acct):
                ss_v = ls.mark_sleeve(_sl, quotes, now_str)
                seq_v = _sl.setdefault("equity", [])
                rec_v = {"ts": now_str, "date": now_str[:10], "equity": ss_v["equity"], "cash": ss_v["cash"], "mv": ss_v["mv"], "pnl": ss_v["pnl"]}
                if not seq_v or (datetime.strptime(now_str, "%Y-%m-%d %H:%M:%S") - datetime.strptime(seq_v[-1]["ts"], "%Y-%m-%d %H:%M:%S")).total_seconds() >= 50:
                    seq_v.append(rec_v)
                else:
                    seq_v[-1] = rec_v
        save_account(acct)

        st["latest_quotes"] = _quotes_summary(quotes, now_dt.strftime("%Y-%m-%d")) or st.get("latest_quotes", {})
        st["last_valuation_ts"] = now_str
        save_rt_state(st)
        bundle = read_json(DATA_DIR / "latest_bundle.json", None)
        if bundle:
            import build as html_build
            html_build.build_html(bundle)
        return {"ts": now_str, "n_quotes": len(quotes), "cash": round(sum(float(sl.get("cash", 0)) for _a, sl in ls.iter_sleeves(acct)), 2)}


# ── 进程守护管理（只认 theme-track/rt_service.py，绝不 pkill） ──

def _proc_alive(pid: int) -> bool:
    """跨平台进程探活。

    ⚠️ Windows 上 `os.kill(pid, 0)` 不是探活而是真的杀进程（CPython 走 TerminateProcess），
    所以 Windows 改用 OpenProcess + WaitForSingleObject（tasklist 兜底）。"""
    if pid <= 0:
        return False
    if _IS_WIN:
        try:
            import ctypes
            from ctypes import wintypes
            SYNCHRONIZE = 0x00100000
            WAIT_TIMEOUT = 0x00000102
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            h = k32.OpenProcess(SYNCHRONIZE, False, int(pid))
            if not h:
                return False
            try:
                return k32.WaitForSingleObject(wintypes.HANDLE(h), 0) == WAIT_TIMEOUT
            finally:
                k32.CloseHandle(wintypes.HANDLE(h))
        except Exception:  # noqa: BLE001
            try:
                out = subprocess.run(["tasklist", "/FI", f"PID eq {int(pid)}", "/NH"],
                                     capture_output=True, text=True, timeout=10).stdout or ""
                return str(int(pid)) in out
            except Exception:  # noqa: BLE001
                return False
    try:
        os.kill(pid, 0)                     # POSIX：只发信号 0 = 不投递，仅做存在性检查
    except OSError as e:
        import errno
        return e.errno == errno.EPERM    # 存在但属于别的用户 → 视为活着
    except Exception:  # noqa: BLE001
        return False
    try:                                  # 子进程已退出但未回收（僵尸）时 kill(0) 仍成功 → 先回收再判
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return False
    except (ChildProcessError, OSError):
        pass
    return True


def _proc_cmdline(pid: int) -> str | None:
    """取进程命令行，用于确认「是本模块的 rt_service.py」；取不到返回 None。"""
    try:
        if _IS_WIN:
            ps = "".join([
                "(Get-CimInstance Win32_Process -Filter \"ProcessId=", str(int(pid)),
                "\").CommandLine"])
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                               capture_output=True, text=True, timeout=20)
            out = (r.stdout or "").strip()
            return out or None
        try:
            out = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                                 capture_output=True, text=True, timeout=5).stdout.strip()
            if out:
                return out
        except Exception:  # noqa: BLE001
            pass
        proc = Path(f"/proc/{int(pid)}/cmdline")   # Linux 无 ps 时兜底
        if proc.exists():
            raw = proc.read_bytes().replace(b"\x00", b" ").decode("utf-8", "ignore").strip()
            return raw or None
    except Exception:  # noqa: BLE001
        return None
    return None


def _terminate_pid(pid: int, force: bool = False) -> None:
    """终止进程：POSIX 用 SIGTERM（force 用 SIGKILL）；Windows 用 os.kill（TerminateProcess）。"""
    if _IS_WIN:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        return
    try:
        os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
    except OSError:
        pass


def _pid_running_and_ours(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    if not _proc_alive(pid):
        return False
    cmd = _proc_cmdline(pid)
    if cmd is None:
        # 取不到命令行（ps/powershell 都不可用）时降级信任本模块 PID 文件（PID 复用窗口极小）
        return True
    clow = cmd.lower().replace("\\", "/")
    hlow = str(HERE).lower().replace("\\", "/")
    return ("rt_service.py" in clow) and (hlow in clow)


def _read_pid() -> int:
    try:
        return int(PID_PATH.read_text().strip())
    except Exception:  # noqa: BLE001
        return 0


def cmd_start() -> int:
    pid = _read_pid()
    if pid and _pid_running_and_ours(pid):
        print(f"[rt_service] 已在运行中（PID {pid}），无需重复启动。")
        return 0
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log_f = open(LOG_PATH, "a", encoding="utf-8")
    target = str(HERE / "rt_service.py")
    popen_kw = dict(stdin=subprocess.DEVNULL, stdout=log_f, stderr=log_f, cwd=str(HERE))
    if _IS_WIN:
        # Windows：独立进程组 + 不弹控制台窗口（start_new_session 是 POSIX 语义，Windows 上无效）
        popen_kw["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kw["start_new_session"] = True
    p = subprocess.Popen([sys.executable, target, "daemon"], **popen_kw)
    log_f.close()
    PID_PATH.write_text(str(p.pid), encoding="utf-8")
    time.sleep(1.5)
    if not _pid_running_and_ours(p.pid):
        print(f"[rt_service] ❌ 启动失败，请查看日志 {LOG_PATH}", file=sys.stderr)
        return 1
    print(f"[rt_service] ✅ 已启动后台定时调度（PID {p.pid}，无 HTTP 端口）")
    print(f"   每个交易日 {' / '.join(ls.SLOT_TIMES)} 自动刷新正式操作信号并执行模拟仓（收盘后不刷新）；交易时段每 60 秒轻量估值持仓。")
    print(f"   日志：{LOG_PATH}")
    if _IS_WIN:
        print(f"   查看状态：\"{sys.executable}\" \"{target}\" status    停止：\"{sys.executable}\" \"{target}\" stop")
    else:
        print(f"   查看状态：{HERE}/track.sh status    停止：{HERE}/track.sh stop")
    return 0


def cmd_stop() -> int:
    pid = _read_pid()
    if not pid or not _pid_running_and_ours(pid):
        print("[rt_service] 当前未检测到本模块的调度进程在运行。")
        if PID_PATH.exists():
            PID_PATH.unlink()
        write_heartbeat(False)
        return 0
    _terminate_pid(pid)
    for _ in range(40):
        if not _pid_running_and_ours(pid):
            break
        time.sleep(0.2)
    if _pid_running_and_ours(pid):
        # 最后兜底强杀（仍严格校验是本模块 PID）
        _terminate_pid(pid, force=True)
    if PID_PATH.exists():
        PID_PATH.unlink()
    write_heartbeat(False)
    print(f"[rt_service] ✅ 已停止题材追踪定时调度（原 PID {pid}），未影响日内 8777 / 波段 8775 等其他服务。")
    return 0


def cmd_status() -> int:
    pid = _read_pid()
    alive = bool(pid and _pid_running_and_ours(pid))
    st = load_rt_state()
    acct = load_account()
    nr = next_refresh_info()
    print("=== 题材追踪 · 定时信号调度状态 ===")
    print(f"守护进程：{'✅ 运行中 (PID ' + str(pid) + ')' if alive else '❌ 未运行'}（无常驻 HTTP 端口）")
    print(f"下次计划刷新：{nr['text']}")
    if st.get("last_tick"):
        lt = st["last_tick"]
        print(f"最近一次正式信号：{lt.get('ts')} [{lt.get('slot_label')}] {lt.get('action')} — {lt.get('summary')}")
    else:
        print("最近一次正式信号：尚未生成（将于下一个 09:25 起每 30 分钟档位生成）")
    if st.get("current_official"):
        co = st["current_official"]
        print(f"当前生效定时结论：{co['action']} · {co['theme_short_name']}（{co.get('slot_label')} 档，{co['ts']}）")
    if st.get("last_error"):
        print(f"最近错误记录：{st['last_error']}")
    st_acct = ls.mark_account(acct, {}, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    print(f"模拟仓总资产：{st_acct['equity']:,.2f} 元（现金 {st_acct['cash']:,.2f} / 持仓市值 {st_acct['mv']:,.2f}）；持仓 {st_acct['n_pos']} 只 / {st_acct['n_themes']} 题材；pending_exit={acct.get('pending_exit')}")
    for a, ss in st_acct["sleeve_stats"].items():
        print(f"  · {a}分仓：总资产 {ss['equity']:,.2f}（现金 {ss['cash']:,.2f} / 持仓 {ss['n_pos']} 只 / 市值 {ss['mv']:,.2f} / 盈亏 {ss['pnl']:+,.2f} / 已实现 {ss['realized_pnl']:+,.2f}）")
    return 0 if alive else 1


def daemon_loop() -> int:
    global STOP_FLAG

    def _on_sig(signum, _frame):
        global STOP_FLAG
        STOP_FLAG = True

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)

    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] rt_service daemon started, pid={os.getpid()}", flush=True)
    last_val_epoch = 0.0
    last_hb_epoch = 0.0
    err_cooldown_until = 0.0

    while not STOP_FLAG:
        now_dt = datetime.now()
        today = now_dt.strftime("%Y-%m-%d")
        now_hms = now_dt.strftime("%H:%M:%S")
        epoch = time.time()

        if epoch - last_hb_epoch >= 20:
            try:
                write_heartbeat(True)
                last_hb_epoch = epoch
            except Exception as e:  # noqa: BLE001
                print(f"heartbeat error: {e}", flush=True)

        is_td = sc.is_trading_day(today)
        if is_td and epoch >= err_cooldown_until and not STOP_FLAG:
            # 1) 正式信号档位触发
            ran_official = False
            for slot_label, trig_hms, end_hms in SLOTS:
                if trig_hms <= now_hms <= end_hms and not STOP_FLAG:
                    acct = load_account()
                    sid = f"{today}_{slot_label}"
                    if sid not in acct.get("applied_signal_ids", []):
                        print(f"[{now_dt.strftime('%Y-%m-%d %H:%M:%S')}] triggering official slot {slot_label} ({sid})", flush=True)
                        try:
                            r = run_official_tick(slot_label)
                            print(f"official slot done: {json.dumps(r, ensure_ascii=False)}", flush=True)
                            ran_official = True
                            last_val_epoch = time.time()
                            break
                        except Exception as e:  # noqa: BLE001
                            err_cooldown_until = time.time() + 35  # 出错退避 35 秒后在窗口内重试
                            print(f"official slot {slot_label} error: {type(e).__name__}: {e}", flush=True)
                            break

            # 2) 轻量估值（每 ~60s 一次；刚跑完正式 tick 的当轮跳过）
            in_mkt_hours = ("09:25:00" <= now_hms <= "11:31:00") or ("12:58:00" <= now_hms <= "15:06:00")
            if (not ran_official) and in_mkt_hours and (time.time() - last_val_epoch >= 58) and time.time() >= err_cooldown_until and not STOP_FLAG:
                try:
                    run_valuation_tick(online=True)
                    last_val_epoch = time.time()
                except Exception as e:  # noqa: BLE001
                    err_cooldown_until = time.time() + 45
                    print(f"valuation tick error: {type(e).__name__}: {e}", flush=True)

        # 分段 sleep 以便收到 SIGTERM 快速退出
        for _ in range(10):
            if STOP_FLAG:
                break
            time.sleep(0.5)

    write_heartbeat(False)
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] rt_service daemon stopped cleanly", flush=True)
    return 0


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    cmd = sys.argv[1]
    # 防串台铁律同步拦截
    if cmd in ("更新今日数据", "更新数据"):
        print("[REFUSED] 「更新今日数据 / 更新数据」专属 money-management（操作追踪），题材追踪不接收该口令。", file=sys.stderr)
        return 2
    if cmd == "start":
        return cmd_start()
    if cmd == "stop":
        return cmd_stop()
    if cmd == "restart":
        cmd_stop()
        time.sleep(0.8)
        return cmd_start()
    if cmd == "status":
        return cmd_status()
    if cmd == "daemon":
        return daemon_loop()
    if cmd == "preview":
        pv = run_preview_refresh()
        print(f"[preview] {pv['action']} · {pv['theme_short_name']}（{pv['mode_label']}，未交易）")
        return 0
    if cmd == "close-fill":
        r = run_close_fill()
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0
    if cmd == "run-now":
        now_dt = datetime.now()
        today = now_dt.strftime("%Y-%m-%d")
        hms = now_dt.strftime("%H:%M:%S")
        acct = load_account()
        # 仅在真实交易时段且当前正落在某个档位窗口内、该档当日尚未执行过时，按该档位正式执行
        slot = None
        for sl, trig_hms, end_hms in SLOTS:
            if trig_hms <= hms <= end_hms:
                slot = sl
                break
        if slot and sc.is_trading_day(today) and f"{today}_{slot}" not in acct.get("applied_signal_ids", []):
            r = run_official_tick(slot)
            print(json.dumps(r, ensure_ascii=False, indent=2))
            return 0
        print(f"[run-now] 当前 {now_dt.strftime('%Y-%m-%d %H:%M:%S')} 非盘中未执行档位窗口，仅刷新行情预览与模拟仓估值（不交易、不伪造盘中成交）。")
        pv = run_preview_refresh()
        print(f"[preview] {pv['action']} · {pv['theme_short_name']}（{pv['mode_label']}）")
        return 0
    print(f"未知命令：{cmd}", file=sys.stderr)
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
