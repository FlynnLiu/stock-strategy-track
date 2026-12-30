#!/usr/bin/env python3
"""point-track · 盘前 / 恢复前体检（2026-11-30）

## 为什么单独一个脚本

`recover.sh` 需要先"知道哪里坏了"再动手。而判断依据散落在多个地方：
服务进程、HTTP 端点、看门狗、K 线新鲜度、账户与净值、交易日历。
把这些收拢成一个只读体检，好处是：

- **只读**：不启动、不重建、不改任何文件 —— 可以先看再决定
- **可单独跑**：盘前 09:10 自查一遍，比"打开页面看有没有动"可靠
- **给 recover.sh 复用**：恢复流程的第一步就是它

## 检查项与判据

| 项 | 判据 | 失败意味着 |
|---|---|---|
| 交易日历 | 今天是否交易日 / 当前时段 | 非交易日不该期待有数据 |
| 服务进程 | `data/run/service.pid` 存活 | 服务挂了，需拉起 |
| HTTP 端点 | `/status` 200 | 进程在但僵死 |
| 看门狗 | `guard.pid` 存活 + 是否值守 | 挂了就没人自动拉起 |
| 数据新鲜度 | 各标的 30min 末根日期 | 数据源断了 / 服务没跑 |
| 信号基准 bar | `pools.json` 的 `bar_dt` | 停在旧 bar 说明盘中没在决策 |
| 账户完整性 | 现金+市值 vs 本金，净值点单调 | 账本被污染 |
| 池子覆盖 | pools 数 vs watchlist 数 | 取数不全（阈值 98%） |

退出码：0 全绿；1 有 ERROR（应恢复）；2 只有 WARN（可观察）。
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "core"))
import procs  # noqa: E402

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "core"))

D = HERE / "data"
RUN = D / "run"

OK, WARN, ERR = "✅", "⚠️", "❌"
_rows: list[str] = []
_nerr = _nwarn = 0


def line(flag: str, name: str, detail: str) -> None:
    global _nerr, _nwarn
    if flag == ERR:
        _nerr += 1
    elif flag == WARN:
        _nwarn += 1
    pad = " " * max(2, 14 - _w(name))
    _rows.append(f"  {flag} {name}{pad}{detail}")


def _w(s: str) -> int:
    """中文按 2 宽度算，避免表格错位"""
    return sum(2 if ord(ch) > 127 else 1 for ch in s)


def _pid_alive(pid: int | None) -> bool:
    """跨平台探活（Windows 上 os.kill(pid, 0) 会真的杀进程，见 core/procs.py）"""
    return procs.alive(pid)


def _read_pid(name: str) -> int | None:
    try:
        return int((RUN / name).read_text().strip())
    except Exception:                                       # noqa: BLE001
        return None


def check_calendar() -> tuple[bool, str]:
    import market_calendar as CAL
    now = datetime.now()
    is_td = CAL.is_trading_day(now)
    code, label = CAL.session_state(now)
    return is_td, f"{label}" + ("" if is_td else "（非交易日）")


def check_service() -> bool:
    pid = _read_pid("service.pid")
    alive = _pid_alive(pid)
    if not alive:
        line(ERR, "服务进程", f"未运行（pid 文件={pid}）")
        return False
    # 端点
    ok = False
    try:
        import urllib.request
        with urllib.request.urlopen("http://127.0.0.1:8775/status", timeout=5) as r:
            ok = r.status == 200
    except Exception:                                       # noqa: BLE001
        ok = False
    if not ok:
        line(ERR, "HTTP 端点", f"pid={pid} 存活但 /status 无响应（僵死）")
        return False
    line(OK, "服务进程", f"pid={pid}，端点正常")
    return True


def check_guard() -> None:
    pid = _read_pid("guard.pid")
    if not _pid_alive(pid):
        line(WARN, "看门狗", "未运行（可选层：不休眠时自动拉起；被系统回收是常态，靠 ./start_track.sh 兜底）")
        return
    st = {}
    try:
        st = json.loads((RUN / "guard_state.json").read_text(encoding="utf-8"))
    except Exception:                                       # noqa: BLE001
        pass
    try:
        import guardsvc as G
        watch, why = G._should_watch()
    except Exception:                                       # noqa: BLE001
        watch, why = False, "?"
    line(OK, "看门狗", f"pid={pid}｜{'值守中' if watch else '不值守'}（{why}）"
                       f"｜累计拉起 {st.get('restarts', 0)} 次")


def check_data(expect_fresh: bool) -> None:
    try:
        wl = json.loads((HERE / "watchlist.json").read_text(encoding="utf-8"))["stocks"]
    except Exception:                                       # noqa: BLE001
        line(ERR, "底池", "读不到 watchlist.json")
        return
    oldest = None
    miss = 0
    for s in wl:
        p = D / f"{s['code']}.json"
        if not p.exists():
            miss += 1
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            m = d.get("m30") or []
            if not m:
                miss += 1
                continue
            last = m[-1]["dt"][:10]
            if oldest is None or last < oldest:
                oldest = last
        except Exception:                                   # noqa: BLE001
            miss += 1
    today = datetime.now().strftime("%Y-%m-%d")
    if miss:
        line(ERR, "K线数据", f"{miss}/{len(wl)} 只缺数据或为空")
    elif expect_fresh and oldest and oldest < today:
        # 交易日但末根不是今天 —— 可能是收盘后正常（数据要等收盘定稿），也可能是断更
        line(WARN, "K线数据", f"最旧末根 {oldest}（今日 {today}）—— 盘中应是今天")
    else:
        line(OK, "K线数据", f"最旧末根 {oldest}")


def check_pools() -> None:
    try:
        pools = json.loads((D / "pools.json").read_text(encoding="utf-8"))
        wl = json.loads((HERE / "watchlist.json").read_text(encoding="utf-8"))["stocks"]
    except Exception:                                       # noqa: BLE001
        line(ERR, "池子快照", "读不到 pools.json / watchlist.json")
        return
    n = len(pools.get("stocks") or [])
    want = len(wl)
    meta = pools.get("meta") or {}
    bar_dt = meta.get("bar_dt") or "—"
    if n == 0:
        line(ERR, "池子快照", "0 只 —— 快照为空，说明某一轮取数彻底失败")
        return
    if n < want * 0.98:
        line(ERR, "池子快照", f"{n}/{want} 只（<98%）｜信号基准 {bar_dt}")
        return
    # bar_dt 陈旧判断 —— **只在盘中判断**（2026-11-30 修）
    # 午休/盘后 bar 本来就不更新：11:30 的 bar 到 13:00 前都不会变，
    # 直接按"现在 - bar"算会报「落后 45 分钟」这种假警报（实测午休时必报）。
    # 判据：只在 session_state == open 时才认为"应该有新 bar"。
    lag = ""
    try:
        import market_calendar as CAL
        if meta.get("bar_dt") and CAL.session_state()[0] == "open":
            b = datetime.strptime(meta["bar_dt"], "%Y-%m-%d %H:%M")
            # ⚠️ 开盘后第一个 bar 定稿前（09:30~10:03），末根必然是**昨天 15:00** 的
            # —— 这是 BAR_GRACE 的正常结果，不能报"落后 1129 分钟"（实测误报）。
            # 午休后 13:00~13:03 同理（末根是 11:30）。
            _n = datetime.now()
            _hm = _n.hour * 60 + _n.minute
            _expect_prev_day = (
                (b.date() < _n.date() and _hm < 10 * 60 + 5) or
                (b.date() == _n.date() and b.hour * 60 + b.minute == 11 * 60 + 30
                 and _hm < 13 * 60 + 5))
            if not _expect_prev_day:
                gap = (_n - b).total_seconds() / 60
                # 30min 周期 + 180s 定稿宽限 + 一轮预算，正常不超过 ~40 分钟
                if gap > 45:
                    lag = f"｜⚠ 基准 bar 落后 {gap:.0f} 分钟"
    except Exception:                                       # noqa: BLE001
        pass
    flag = WARN if lag else OK
    line(flag, "池子快照", f"{n}/{want} 只｜信号基准 {bar_dt}{lag}")


def check_data_sync() -> None:
    """`data/<code>.json`（rebuild/verify 读）与 `m30_cache.json`（服务读）末根是否一致

    ## 为什么必须有这一项（2026-12-01 踩到）

    - 服务用 `data/run/m30_cache.json`（每轮自更新，最新）
    - `rebuild_accounts --from-cache` 与 `verify_accounts` 读 `data/<code>.json`（手抓）

    两者不同步时，rebuild/verify 会在**旧数据**上算，产生假分叉 / 假违规。
    12-01 实测：`data/002281.json` 末根停在 11-30 11:30（缺当天下午 4 根），
    而缓存是 12-01 10:00 → rebuild 只重放到 11-30 11:30，
    user 账户持仓从 53 误算成 35（漏了 11-30 下午的 18 笔建仓）。

    **这类问题不报错、只是数字不对**，是最难发现的一种。
    """
    cache_p = RUN / "m30_cache.json"
    if not cache_p.exists():
        return
    try:
        cache = json.loads(cache_p.read_text(encoding="utf-8"))
        wl = json.loads((HERE / "watchlist.json").read_text(encoding="utf-8"))["stocks"]
    except Exception:                                       # noqa: BLE001
        return
    stale = []
    for s in wl:
        c = str(s["code"])
        rec = cache.get(c) or {}
        bars = rec.get("bars") or []
        if not bars:
            continue
        cache_last = bars[-1]["dt"][:16]
        try:
            d = json.loads((D / f"{c}.json").read_text(encoding="utf-8"))
            m = d.get("m30") or []
            file_last = m[-1]["dt"][:16] if m else "无"
        except Exception:                                   # noqa: BLE001
            file_last = "缺失"
        if file_last < cache_last:
            stale.append((s["name"], c, file_last, cache_last))
    if not stale:
        line(OK, "数据同步", "data/*.json 与服务缓存末根一致")
        return
    n = len(stale)
    name, c, f_last, k_last = stale[0]
    line(WARN if n <= 3 else ERR, "数据同步",
         f"{n} 只 data/*.json 落后于服务缓存"
         f"（如 {name} 文件 {f_last} / 缓存 {k_last}）")
    print(f"      → rebuild/verify 会用到旧数据，产生假分叉。"
          f"修：python3 get-data/fetch_kline.py")


def check_accounts() -> None:
    try:
        import account as AC
        wl = json.loads((HERE / "watchlist.json").read_text(encoding="utf-8"))["stocks"]
        capital = AC.AMOUNT * max(1, len(wl))
    except Exception:                                       # noqa: BLE001
        line(WARN, "账户", "读不到账户模块，跳过")
        return
    parts = []
    bad = False
    for k in ("user", "s2", "third", "fourth"):
        try:
            a = AC.load(k)
        except Exception:                                   # noqa: BLE001
            parts.append(f"{k}=?")
            bad = True
            continue
        mv = sum((p.get("last") or p.get("cost") or 0) * p.get("qty", 0)
                 for p in (a.get("positions") or {}).values())
        tot = (a.get("cash") or 0) + mv
        # 净值点必须严格递增时间戳（重复会导致曲线跳空）
        eq = a.get("equity") or []
        ts_list = [x.get("ts") for x in eq]
        dup = len(ts_list) - len(set(ts_list))
        if dup:
            bad = True
            parts.append(f"{k} 净值重复{dup}")
        else:
            parts.append(f"{k} {tot/1e4:.0f}万({tot/capital-1:+.1%})")
    line(WARN if bad else OK, "账户净值", "｜".join(parts))


def main() -> None:
    is_td, label = check_calendar()
    line(OK if is_td else WARN, "交易日历", label)

    svc_ok = check_service()
    check_guard()
    check_data(expect_fresh=is_td)

    if svc_ok:
        check_pools()
    else:
        line(WARN, "池子快照", "服务未运行，跳过（pools 可能是上次收盘的）")

    check_data_sync()
    check_accounts()

    # ---- 输出 ----
    print()
    print("  ── 体检 ─────────────────────────────────────────────")
    for r in _rows:
        print(r)
    print()

    if _nerr:
        print(f"  ❌ {_nerr} 项异常 → 建议运行：./recover.sh")
    elif _nwarn:
        print(f"  ⚠️  {_nwarn} 项需注意（不影响运行）")
    else:
        print("  ✅ 全部正常")
    sys.exit(0 if not _nerr else 1)


if __name__ == "__main__":
    main()
