#!/usr/bin/env python3
"""point-track · 波段追踪服务（**单进程**：一轮 = 刷行情 + 算信号）

**只在交易日开盘时段工作，其余时间待机**（不拉行情、不刷新页面，但进程和页面都活着）：
  1. 拉实时价（腾讯批量，不封 IP）
  2. 拉/复用 30 分钟 K 线（新浪，TTL 240s），用实时价刷新最后一根「正在形成」的 bar
  3. 两套策略各算一次信号 → 更新买入池 / 卖出池
  4. 池子发生「首次进入」时立即给对应模拟仓下单（每笔另写流水日志）
  5. 重建 index.html（**一轮只重建一次**）

调度（常驻 + 时段内轮询）：
  · 09:25–11:32 / 12:57–15:02 且是交易日 → 每 30 分钟一轮（对齐 30min bar 收完）
  · 其它时间 → 只待机（每 60s 看一眼是否到点），不做任何网络请求
  · 电脑休眠/断网导致卡住 → 看门狗原地 exec 自愈（阈值随「执行/等待」两阶段切换）

⚠️ 2026-12-04 服务合并：原「行情服务 300s + 信号服务 1800s」双进程已删除。
   信号只在 30min bar 收完才变，行情比它刷得快没有意义；合并后价与信号同轮同源，
   也不会再出现「行情进程活着、信号进程挂了」这种半死状态。

用法：
    python service.py start     # 后台常驻
    python service.py once      # 立即跑一整轮（调试用，忽略时段）
    python service.py status    # 看运行状态、时段、最后更新时间
    python service.py stop      # 停止
"""
from __future__ import annotations

import json
import math
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, time as dtime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE / "core"))
sys.path.insert(0, str(HERE / "get-data"))

import procs                  # noqa: E402  （跨平台探活/终止）
import account as AC          # noqa: E402
import strategies as S
import limits as LIM        # noqa: E402
import fetch_kline as FK      # noqa: E402
import tx_api as TX           # noqa: E402
import market_calendar as CAL # noqa: E402

DATA = HERE / "data"
POOLS = DATA / "pools.json"
PID = DATA / "run" / "service.pid"
LIVE = DATA / "run" / "live.json"           # 行情快照（本轮抓的价，供页面/信号读）
LOG = DATA / "run" / "service.log"
STATE = DATA / "run" / "m30_cache.json"

INTERVAL = 1800        # 一轮间隔 = 30min

# 🔴 2026-12-04 服务合并（用户要求）：**单进程**，一轮 = 刷行情 + 算信号。
#   原「行情 300s + 信号 1800s」双进程已删除。
#   为什么波段是 30 分钟：策略1/2 的信号都基于 **30min bar**，bar 收完才可能变，
#   盘中比 bar 更密地重算没有意义（只会重复下单/白算指标）；行情刷得比信号快也没用。
# 实时轮询只需这 8 个特征（回测/调参仍用全量）→ build_ctx 少算 ~85 个，单轮省约 1.4s
ONLY_F: set[str] | None = None      # 启动时由 _init_only_f() 填入
# 出池去抖：入池立即、出池需连续 N 根 30min bar 确认（N=1 关闭）
# 出池去抖：**已关闭（2026-11-25）**。
#
# 原设计（2026-11-23 用户诉求「指标照旧实时，但池子别早上在、下午掉」）：
#   入池立即、出池需连续 3 根不同 30min bar 确认。
#
# 关掉的两个理由：
#
# ① **实盘与回测口径不一致（严重）**：
#    bt_tranche 里是 `if sig == "sell": pending_sell = True` —— **即时卖出**；
#    而实盘用去抖后的 pools 判断，卖出最多被延迟 3 根 bar（90 分钟）。
#    实测「卖得更晚」的 6 个方案全部变差（−0.4 ~ −1.8pt），
#    所以实盘的实际表现可能比回测差，而我们一直在用回测数字做决策。
#
# ② **池子被「僵尸标的」占满**：
#    2026-11-24 把 VWAP 并进 sig_user 后，价格在当日均价附近会频繁穿越，
#    出池确认让这些已经不满足条件的标的继续挂在「买入池」里。
#    2026-11-25 实测：策略1 买入池 8 只里 7 只即时信号已是 None，
#    用户直接指出「买入池里很多标的不满足入池条件」。
#    更糟的是去抖累计靠「不同 bar_dt」，而 bar_dt 每 30 分钟才变一次 ——
#    当天重启 81 次，每次都清空累计，导致永远攒不到 3 根，这些标的彻底卡住。
#
# 替代方案：池子严格反映即时条件；「刚转弱」用 `pool_exit` 字段单独标注
#   （页面显示「N 根前在池」），信息不丢失，但不再混淆「能买的」和「曾符合的」。
POOL_EXIT_DEBOUNCE = 1
_POOL_STATE: dict[tuple, dict] = {}
# 本轮每只标的的 30min bar 时间序列（只存 dt[:16]，19MB 文件不必重复持有）。
# 用途：去抖把池子状态改写成「保持的旧状态」之后，需要用**池子状态**重新算持续根数，
# 而那个循环里已经没有 ctx 了。
_M30_DT: dict[str, list[str]] = {}
# 每只标的「不带冷却期」的 user 信号（本轮）。仅用于出池原因标注。
_BARE_SIG: dict[str, str | None] = {}
# 每只标的的冷却期剩余根数（本轮，0=无冷却）。同上，只用于标注。
_CD_LEFT: dict[str, int] = {}
# 每个 (code, strategy) 最近一次**卖出成交**所依据的 bar_dt。
# 用途：sig_user 的冷却期需要知道"上一笔卖出是几根 bar 之前"。
# ⚠️ 必须跨轮持久化（写进 pools.json 的 last_exit 字段），否则服务一重启
#    冷却期就归零 —— 那正是它要防的"止损后立刻买回"场景，重启就失效等于没做。
_LAST_EXIT: dict[tuple[str, str], str] = {}
# 每个 (code, strategy) 最后**在池**的 bar_dt。用于页面标注「刚转弱」：
# 关闭出池去抖后，标的会立即从池子里消失，用户会觉得"突然没了"。
# 有了这个，可以在页面上显示「3 根前在买入池」，信息不丢失。
_LAST_IN_POOL: dict[tuple[str, str], str] = {}
# 「补卖后当日禁买」：{(code, strat): "YYYY-MM-DD"}
#
# 为什么需要（2026-11-26 实测）：修完「涨跌停价串用」bug 后，5 只被误判跌停的
# 仓位走"补卖"路径集中卖出；其中 mine 的 景旺/天孚/福莱 在下一根 bar 信号就
# 反转回 buy → 立刻买回，**白付一轮佣金+印花税 ≈ 294 元**（占本金 0.147%）。
# 同类事故 2026-11-24 已发生过一次（深南电路/利通电子各往返一次，89 元）。
#
# 补卖本身是"迟到的卖出"（信号早就该执行），此时再追高买回没有意义。
# → 规则：补卖成功后，该标的**当天**不再买入；次日自动失效（比较日期即可）。
# 只作用于异常路径（欠单补卖），完全不影响正常买卖。
_BLOCK_BUY: dict[tuple[str, str], str] = {}
# ===== 同一根 bar 内禁止买回（2026-11-27 复盘发现的口径分叉）=====
# 问题：回测 bt_tranche 用 `if shares: ... else: ...` 互斥，
#   卖出的那根 bar **不会再走买入分支** → 最早下一根 bar 才能买回。
#   而实盘是"每轮巡检"（120s），同一根 30min bar 内可以巡检 15 轮，
#   于是出现「14:04 卖 → 14:06 买回同一只票」（2026-11-27 中际旭创实测）。
#   → 实盘比回测多出"同一 bar 内往返"，白付一轮佣金+印花税（约 0.15%）。
# 修法：正常卖出后记下 bar_dt，**同一根 bar 内**不再买回。
#   不用 _BLOCK_BUY（那是"当天禁买"，语义过强）——
#   策略2 的 exit/entry 条件常年同时成立，当天禁买会显著改变其行为。
#   用 bar 级拦截才能与回测口径对齐（回测也是 bar 级）。
# 不落盘：bar_dt 变了就失效，跨重启也无意义（重启后 bar_dt 必然不同）。
_BLOCK_BUY_BAR: dict[tuple[str, str], str] = {}
# 上一轮的 bar_dt。用于检测「数据源把最后一根 bar 退化」的情况：
# 新浪 30min 偶发在分钟边界返回上上一根作为最后一根（例如本该 10:30、却给了 10:00）。
# 这种回退会让去抖逻辑以为"又过了一根不同 bar"，累积够 N 根就误判出池，
# 接着下一轮 bar 恢复又立即入池 → 池子反复进出、持续时长被反复清零。
# 2026-11-25 实测踩到：10:54 一轮把 6 只洗出池，10:56 又全部洗回来。
_LAST_BAR_DT: str | None = None
# 30min 线**分轮摊派**：全量冷抓 106 只要 46s，会顶穿 1 分钟间隔。
# 每轮最多新抓 FETCH_CAP 只，其余顺延到下一轮（用缓存，且不算 stale）。
# 配合 KLINE_TTL=240s：每分钟一轮 → 每轮自然到期约 106/4≈27 只，正好被 cap 消化。
#
# 🔴 **FETCH_CAP 必须每轮显式复位，否则一次归零就永久失抓**（2026-12-09 修）：
#   `_poll_once_inner(net=False)`（信号轮）会把它设成 0 —— 那是**该轮内**的意图
#   （信号只用刚刷热的缓存，不再发请求）。但它是模块全局量，而 `_reset_round_fetch()`
#   只清 `_ROUND_FETCH[0]` 计数器、**不清 FETCH_CAP**。
#   于是 `round_once()` = quote_once → poll_once(net=False) 执行一次之后，
#   FETCH_CAP 永久停在 0 → 此后每轮 quote_once 的预热全部走「配额已满」分支、
#   一根 bar 都不抓、`_touch_cache()` 不触发 → 缓存**再也不落盘**。
#   实测后果（12-09 11:19）：`data/run/m30_cache.json` mtime 停在 10:17:25，
#   14 只的末根是 10:30、17 只还是**昨日 15:00** → 11:19 页面信号仍基于 10:30。
#   修法：立一个 DEFAULT，并在**每一轮**的入口无条件复位（见 quote_once / _poll_once_inner）。
FETCH_CAP_DEFAULT = 100     # ≥ 池子上限（当前 33 只）+ 余量；实际由 deadline 兜底
FETCH_CAP = FETCH_CAP_DEFAULT
# 「用盘中实时价覆盖未完成 bar」——**信号抖动的唯一根源**，默认关闭。
# 打开会把 30 分钟指标改成"2 分钟变动"，信号在 bar 内反复翻转（实测 4.7% 的 bar 会翻），
# 而模拟仓是"状态变化即交易"→ 交易次数从 13.5 暴增到 170 次/6个月，手续费吃掉全部收益。
# 仅用于「盘中预估」展示对比，不要用来下决策。
USE_LIVE_BAR = False
_ROUND_FETCH = [0]


def _reset_round_fetch() -> None:
    _ROUND_FETCH[0] = 0
KLINE_TTL = 240        # 30min K 线缓存有效期（秒）
# ===== bar「定稿」宽限（2026-11-30 体检发现的重大缺陷）=====
# 新浪的 30min bar 在**结束之后仍会被持续改写**：它把实时价不断写进"最后一根"，
# 所以 bar 结束瞬间抓到的 close 只是**残片**，几分钟后才变成真值。
#
# 实测（芒果超媒 300413，2026-11-30）：
#   11:00:05 抓到 11:00 bar 的 close ≈ 29.91 → 服务判定"买入"→ 以 32.19 成交
#   11:27    同一根 bar 的 close 已被改写为 32.20 → 信号实际是"卖出"
#   → 一次**基于残片的错误买入**，且与回测（用最终完整 bar）永远不一致
#
# 同一个缺陷也放大了 11-30 早上 both 误清仓：10:32 那轮用的是 10:30 bar 的 2 分钟残片。
#
# 修法：bar 的 dt（=结束时刻）必须 ≤ now − GRACE 才可用于决策。
#
# GRACE 取值有实测依据（2026-11-30 午休时用 11:30 bar 观察，40s 间隔抓 6 次）：
#   11:27:48  dt=11:30  close=32.97  vol=17,639,006   ← bar 还没结束就被返回了！
#   11:28:28  dt=11:30  close=32.86  vol=17,881,806
#   11:29:08  dt=11:30  close=32.80  vol=18,044,006
#   11:29:48  dt=11:30  close=32.85  vol=18,331,706
#   11:30:29  dt=11:30  close=32.95  vol=18,504,505   ← 结束后 29s
#   11:31:09  dt=11:30  close=32.95  vol=18,504,505   ← 完全不变 = 定稿
# → 两条结论：① bar 结束**前**就会返回（dt 在未来），必须过滤；
#             ② 结束后约 **70 秒** 定稿。
# GRACE=180s（3 分钟）留了 2.5 倍余量。30 分钟周期策略晚 3 分钟决策无实质影响，
# 而回测用的就是最终完整 bar —— 延后反而是**修正了对齐**。
BAR_GRACE = 180
# 轮次相对整点的偏移（秒）：必须 > BAR_GRACE，否则抓到的是还没定稿的残片。
# 180 是定稿时间，再留 15s 网络余量。
BAR_SETTLE = 195
HTTP_PORT = int(os.environ.get("PT_PORT", "8775"))   # 手动刷新用的本地端口

# 本轮实时价快照（`_poll_once_inner` 每轮写入）。
# 存在的唯一理由：收盘定稿轮走 `signal_once()` → `poll_once()`，**不经过
# `quote_once()`**，所以 live.json 不会更新；而 `_final_px_ok()` 必须拿
# 「本轮刚抓的价」跟 15:00 bar 的 close 对账，读 live.json 会拿到收盘前的旧价。
_LAST_PX: dict[str, float] = {}
_LAST_PX_TS: float = 0.0

ROUND_BUDGET = 120     # 单轮耗时上限（秒）——超了就先收工，避免一轮拖成 20 分钟
                       # （优化后正常一轮 2~3s；配额摊派最坏约 15s；120s 只兜网络异常）
FAIL_BREAK = 8         # 连续几只抓取失败就判定"网断了"，中止本轮（别再一只只白等）
STALL_LIMIT = 900      # 主循环**执行中**多少秒没有进展 → 判定卡死，自愈重启
STALL_SLACK = 600      # 睡眠等待时在预计醒来时刻之后再宽限这么多秒（见 loop()）
                       # ⚠ 2026-12-04 踩过：watchdog 原来只看 last_tick 且阈值固定 900s，
                       # 而信号轮间隔是 1800s（30min）→ 每轮之间第 15 分钟必然被判"卡死"，
                       # 于是在 :15 / :45 各 exec 重启一次（日志「♻ 自动重启进程：主循环 15 分钟无进展」），
                       # 白重跑一轮信号、池子状态抖一次。修法是在**睡眠时**把允许的静默上限
                       # 放宽到「本次睡眠时长 + SLACK」，执行中仍用 900s。
IDLE_CHECK = 60        # 非交易时段的检查间隔（只判断时间，不发请求）
QUIET_MIN_ROUNDS = 3   # 连续几轮"全部标的报价都没变"就判定非交易/接口停更
QUIET_AFTER = (9, 40)  # 9:40 之后才启用上面的判定（开盘头几分钟本来就不动）

# 🔴 数据源延迟补抓（2026-12-10 用户要求：「半小时整点时数据还没更新，就隔 1 分钟
#    重试，直到更新」）。原实现是「补抓一次、等 120s」，若那次仍没生成就干等
#    下一个整点（30 分钟）——实测新浪的 bar 要 5~8 分钟才出现，运气差就丢一整轮。
RETRY_GAP = 60         # 每次重试间隔（秒）
RETRY_MAX = 20         # 最多重试次数（20 次 = 20 分钟，超过仍未就绪就放弃本轮）
# A 股 30min bar 的结束时刻（bar 的 dt 就是这些时刻）
BAR_SLOTS = ("10:00", "10:30", "11:00", "11:30",
             "13:30", "14:00", "14:30", "15:00")
BAR_READY_DELAY = 3    # 该时刻 +3 分钟仍未见到新 bar，才算「数据源延迟」

POLL_LOCK = threading.Lock()
MORNING, AFTERNOON = CAL.MORNING, CAL.AFTERNOON
START_TS = time.time()      # 进程启动时刻（页面用来区分「刚起来」和「真的停更了」）

# 运行时健康状态（/status 与看门狗共用）
HEALTH: dict = {
    "last_round": 0.0,     # 上一轮开始时间（wall clock）
    "last_ok": 0.0,        # 上一轮**成功拿到行情**的时间
    "last_tick": time.time(),
    "stall_limit": STALL_LIMIT,   # 当前允许的静默上限（睡眠时放宽，执行中 = STALL_LIMIT）
    "rounds": 0,           # 累计轮数
    "stale": 0,            # 上一轮里有多少只是用旧缓存顶的
    "aborted": "",         # 上一轮中止原因（timeout / network / ""）
    "quiet": 0,            # 连续"报价无变化"轮数
    "note": "",            # 给页面看的补充说明
    "retry": 0,            # 本轮为等「新 bar」已重试几次（0 = 首次就就绪）
}


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    print(line, flush=True)


def in_session(now: datetime | None = None) -> bool:
    return CAL.in_session(now)


def _next_sig_at() -> str | None:
    """下一轮信号预计时刻 = 下一个 30min 整点 + BAR_SETTLE（与 loop 的对齐口径一致）

    非交易时段返回 None —— 页面据此显示「收盘后不再更新」，而不是给个假倒计时。

    🔴 **必须跨过午休**（2026-12-09 修）：11:33 那轮算出的「下一轮 12:03:15」在午休期间
       仍然挂在页面上，可 12:03 根本不会跑（服务 12:57 才醒）。所以目标时刻若不在交易
       时段，就按 INTERVAL 顺延，直到落进时段内（11:48 → 12:03 → … → 13:03:15）。
    """
    try:
        if not in_session():
            return None
        now = datetime.now()
        slots = max(1, INTERVAL // 60)
        base = now.replace(second=0, microsecond=0) + timedelta(
            minutes=((now.minute // slots) * slots + slots) - now.minute)
        target = base + timedelta(seconds=BAR_SETTLE)
        if target <= now:
            target += timedelta(seconds=INTERVAL)
        for _ in range(64):                  # 最多找 32 小时，防死循环
            # 🔴 跨日就停：14:50 那轮算出的 15:03 不在时段内，若一路顺延会顺到
            #    **次日 09:33**，「下一轮 09:33:15」挂在今天收盘前的页面上纯属误导
            if target.date() != now.date():
                return None
            if in_session(target):
                return target.strftime("%H:%M:%S")
            target += timedelta(seconds=INTERVAL)
        # 🔴 顺延一整天都没落进交易时段 = 今天没有下一轮（收盘前那几轮）
        #    必须返回 None，否则会吐回「64 步之后」的假时刻（实测 14:50 → 次日 09:33:15）
        return None
    except Exception:                        # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# 出网体检：代理端口会随宿主重启而变，而 daemon 继承的是**启动那一刻**的 env
# ---------------------------------------------------------------------------
_NET: tuple[bool, str] = (True, "未探测")


def use_proxy() -> bool:
    return os.environ.get("PT_USE_PROXY", "") == "1"


def net_check(refresh: bool = True) -> tuple[bool, str]:
    """出网体检 → (ok, 说明)

    **优先直连探测**（因为 fetch_kline 默认 trust_env=False 直连）。
    2026-11-23 事故：本机代理端口由宿主分配，**每次重启都会变**
    （实测 51551 → 58653 → 64926 → 50665，最短 12 分钟换一次）；
    后台服务继承的是启动那一刻的 env，端口一换就全部失败，而进程看起来还在跑。
    所以现在默认直连，探测也改成"能不能连上行情域名"，而不是"本地代理端口活不活"。
    """
    global _NET
    if not refresh:
        return _NET
    import socket
    hosts = [("qt.gtimg.cn", 443), ("quotes.sina.cn", 443)]
    errs = []
    for host, port in hosts:
        sk = socket.socket()
        sk.settimeout(3.0)
        try:
            sk.connect((host, port))
            _NET = (True, f"直连 {host}:{port} 正常")
            return _NET
        except Exception as e:                  # noqa: BLE001
            errs.append(f"{host}: {type(e).__name__}")
        finally:
            try:
                sk.close()
            except Exception:                   # noqa: BLE001
                pass
    _NET = (False, "直连行情源失败（" + "；".join(errs) + "）")
    return _NET




def quotes(codes: list[str]) -> dict[str, dict]:
    return TX.quotes(codes)


# ---------------------------------------------------------------------------
# 30min K 线缓存：**进程内常驻**，每轮只落盘一次
#
# 2026-11-23 性能事故：缓存文件 17MB，而 klines_cached/daily_cached 原先
# **每只票都 read+write 整个文件** → 106 × 2 × 17MB ≈ 3.6GB I/O，
# 单轮光这一项就 12.6s（占一半时间）。改成内存缓存后降到 ~0.2s。
# 崩溃最多丢一轮缓存更新，可接受。
# ---------------------------------------------------------------------------
_CACHE: dict | None = None
_CACHE_DIRTY = False


def _read_cache() -> dict:
    """读缓存（首次从磁盘加载，之后返回内存引用）

    ⚠️ 返回的是内存对象本身，调用方就地修改即视为已更新；
    落盘由 `_flush_cache()` 在轮末统一做（不要自己 write_text）。
    """
    global _CACHE
    if _CACHE is None:
        if STATE.exists():
            try:
                _CACHE = json.loads(STATE.read_text(encoding="utf-8"))
            except Exception:                   # noqa: BLE001
                _CACHE = {}
        else:
            _CACHE = {}
    return _CACHE


def _touch_cache() -> None:
    global _CACHE_DIRTY
    _CACHE_DIRTY = True


def _flush_cache(force: bool = False) -> None:
    """把内存缓存写回磁盘（原子写：先写 .tmp 再 rename）"""
    global _CACHE_DIRTY
    if _CACHE is None or not (_CACHE_DIRTY or force):
        return
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        # ===== 裁剪孤儿标的（2026-12-01 新增，治本）=====
        # 「底池缩小后旧数据不自动清理」已复发三次：
        #   ① data/<code>.json 残留 63 个 ② m60.json 残留 63 个键
        #   ③ 本缓存残留 63 个键（126 只 / 30MB，其中 15MB 是垃圾）
        # 根因：抓取按 watchlist 写入，但**从不按 watchlist 删除**。
        # 在落盘处统一裁剪，以后换池子不会再积累。
        try:
            _wl = {s_["code"] for s_ in json.loads(
                (HERE / "watchlist.json").read_text(encoding="utf-8"))["stocks"]}
            _drop = [k for k in _CACHE if k not in _wl]
            for k in _drop:
                _CACHE.pop(k, None)
            if _drop:
                log(f"  缓存裁剪：移除 {len(_drop)} 个不在底池的标的")
        except Exception:                       # noqa: BLE001
            pass                                # 裁剪失败不影响落盘
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(_CACHE, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STATE)
        _CACHE_DIRTY = False
    except Exception as e:                      # noqa: BLE001
        log(f"⚠ 缓存落盘失败：{type(e).__name__} {str(e)[:100]}")


def daily_cached(code: str, cache: dict | None = None,
                 deadline: float | None = None, force: bool = False) -> list[dict]:
    """日线（前复权），**按自然日刷新一次** → 返回 bars

    ⚠️ 早先 daily 只在缓存里缺失时才抓，抓到就一直用 → 缓存被"冻结"在第一次抓的那天。
    2026-11-23 实测踩到：缓存日线停在 11-19，而 11-20 早已收盘，
    于是 ma5_live 用「11-16~11-19 四个收盘 + 现价」算 MA5（少了一天的真实收盘），
    **所有信号都跟着偏一天**。日线一天只需抓一次，代价可忽略。
    """
    cache = cache if cache is not None else _read_cache()
    rec = cache.get(code) or {}
    today = datetime.now().strftime("%Y-%m-%d")
    daily = rec.get("daily")
    if daily and rec.get("daily_day") == today and not force:
        return daily
    if deadline is not None and time.time() > deadline - 10 and daily:
        return daily                              # 预算不足：先用旧的
    try:
        fresh = FK.fetch_daily(code)
    except Exception:                             # noqa: BLE001
        return daily or []
    if not fresh:
        return daily or []
    # ETF/基金份额折算修正已在 FK.fetch_daily 内部完成（唯一实现），
    # 这里只需把折算记录带进 HEALTH，便于日志与页面追溯。
    # ⚠️ 服务窗口是最近 1023 根 30min（≈6 个月），2026-07 的折算**就在窗口内**，
    #    不修会让 MA5/MACD 全错、凭空产生买卖信号（比回测失真更危险）。
    _sp = FK.SPLITS_SEEN.get(code)
    if _sp:
        HEALTH.setdefault("splits", {})[code] = _sp
    cache.setdefault(code, {}).update({"daily": fresh, "daily_day": today})
    _touch_cache()
    return fresh


def _bar_end_ts(dt_str: str) -> float | None:
    """把 bar 结束时刻标签 'YYYY-MM-DD HH:MM:SS' 解析为 epoch 秒（解析失败返回 None）。"""
    try:
        return datetime.strptime(str(dt_str)[:19], "%Y-%m-%d %H:%M:%S").timestamp()
    except Exception:                                   # noqa: BLE001
        return None


def _drop_premature_bars(bars: list[dict], fetch_ts: float | None) -> list[dict]:
    """剔除「采集时刻早于该 bar 收盘结束时刻」的预挂伪 bar（2026-12-28 新增安全防线）。

    背景 bug（2026-12-28 实盘踩到）：
      09:25 集合竞价撮合后，新浪接口在 09:26 就会提前生成带「未来结束时间标签」的预挂 K 线：
      30m 标签 dt=10:00、60m 标签 dt=10:30、日线当日条目，但 OHLC 全是集合竞价开盘价
      （如复旦微电 50.40 四价平推）、成交量仅为竞价量（38,522 股）。
      当盘中网络故障回退到这份 09:26 旧缓存时（10:08），_cut 只看当前墙上时间
      （10:08 - 180s = 10:05 > 10:00），误把这根竞价伪 bar 当成「10:00 已收盘正式 bar」，
      把 VWAP 拉成恰好等于收盘价、骗过策略1/策略3 的「价≥VWAP」条件，算出假 buy。

    物理因果判据（零误杀真实 bar）：
      一根 bar 标签为收盘结束时刻 T，那么它只有在 **抓取时刻 fetch_ts >= T** 时才可能
      包含该时段的真实收盘数据；凡 fetch_ts < T 的 bar 一律是预挂伪 bar（或未走完 bar），剔除。
    """
    if not bars or not fetch_ts:
        return list(bars or [])
    out = []
    for b in bars:
        end_ts = _bar_end_ts(b.get("dt") or "")
        if end_ts is None or end_ts <= fetch_ts + 1e-6:
            out.append(b)
    # 极端兜底：若过滤后一根不剩（例如时间戳异常），退回原列表防指标全空
    return out or list(bars)


def _cache_bars_stale_for_slot(bars: list[dict], fetch_ts: float | None) -> bool | None:
    """判断缓存回退（预算/配额用尽未重抓）时，这份 bars 对「当前应到 bar」是否确实滞后。

    返回 True=确实旧缓存；False=已达当前应到 bar（或当前尚无所期 bar）；None=无法判定（无期望时刻）。
    """
    exp = _expected_bar()                 # 形如 '2026-12-28 10:00'，盘前/午休返回 ''
    clean = _drop_premature_bars(bars, fetch_ts)
    if not clean:
        return True
    if not exp:
        return None
    return str(clean[-1].get("dt") or "")[:16] < exp


def klines_cached(code: str, force_cache: bool = False,
                  deadline: float | None = None,
                  refresh: bool = False) -> tuple[list[dict], bool]:
    """30 分钟线（带 TTL 缓存）→ (bars, 是否为旧缓存)

    · `force_cache=True`  → **强制用缓存**（数据源熔断时），标 stale
    · `refresh=True`      → **强制重新抓**（收盘定稿轮），忽略 TTL 与配额

    ⚠️ 抓取失败时**回退到上一份缓存**而不是把这只票踢出本轮：
    早先失败就直接 continue，结果 106 只里有几只掉队 → 页面少几只、
    信号一进一出 → 模拟仓被误判"首次进入"。宁可用略旧的数据顶一下。
    （2026-11-20 实际踩到：新浪整段挂掉那一轮，pools.json 被写成 n=0，页面池子全空。）
    """
    DATA.mkdir(parents=True, exist_ok=True)
    cache = _read_cache()
    c = cache.get(code)
    now = time.time()
    if c and c.get("bars") and not refresh and (
            force_cache or now - c.get("t", 0) < KLINE_TTL):
        return c["bars"], bool(force_cache) or now - c.get("t", 0) >= KLINE_TTL
    # 本轮预算已尽：不再发起网络请求，直接用缓存（否则单只重试会把整轮拖成 15 分钟）
    if deadline is not None and time.time() > deadline - 15:
        if c and c.get("bars"):
            # 2026-12-28 修：回退缓存是否算 stale 按「是否含当前应到 bar」判定，不再一律硬标或漏标
            _st = _cache_bars_stale_for_slot(c["bars"], c.get("t"))
            return c["bars"], (True if _st is None else _st)
    # 本轮抓取配额已满 → 回退缓存（2026-12-28 修：原先无条件返回 stale=False，导致预热只刷成 2 只、
    # 其余 37 只拿 09:26 旧缓存也被当成新鲜数据，stale_ratio=0 骗过 trusted 护栏放行交易！）。
    # 现规则：回退缓存若未达到当前应到 bar，如实标 stale=True（触发 trusted=False 本轮只展示不下单）；
    # 若已达当前应到 bar，才视为非 stale。
    if (not refresh) and c and c.get("bars") and _ROUND_FETCH[0] >= FETCH_CAP:
        # 仅在 FETCH_CAP > 0（本轮原本允许联网抓 K 线，却因预算/网络只刷到部分）时，
        # 才把滞后于当前应到 bar 的回退缓存标 stale=True 触发 trusted=False 保护；
        # 若 FETCH_CAP == 0（调用方显式 net=False 只读本地缓存），回退缓存是预期行为，不计 stale 防误熔断。
        if FETCH_CAP > 0:
            _st = _cache_bars_stale_for_slot(c["bars"], c.get("t"))
            return c["bars"], (False if _st is None else _st)
        return c["bars"], False
    _ROUND_FETCH[0] += 1
    try:
        bars = FK.fetch_30m(code, tries=2)       # 重试 4 次 × 20s 最坏 80s/只，太多
    except Exception:                           # noqa: BLE001
        if c and c.get("bars"):
            return c["bars"], True
        raise
    daily = daily_cached(code, cache)
    if daily:
        _nw = len(FK.ALIGN_WARN)
        bars = FK.align_m30(daily, bars)
        # 对齐告警必须打出来：2026-11-26 的「日线盘中快照」问题就是静默发生的 ——
        # 价格被放大 3.7%、卖出信号消失，日志里一个字都没有，极难发现。
        for _w in FK.ALIGN_WARN[_nw:]:
            log(f"⚠ {code} 复权对齐异常：{_w}")
    # cache 是内存对象本身（_read_cache 返回引用），就地更新即可；
    # 落盘交给轮末 _flush_cache()，避免每只票都重写 17MB 文件。
    # 入库前剔除预挂伪 bar（例如 09:26 抓回的 dt=10:00 竞价预挂 bar，fetch_ts=now < bar 结束时刻）
    bars = _drop_premature_bars(bars, time.time())
    cache.setdefault(code, {}).update({"bars": bars, "t": time.time()})
    _touch_cache()
    return bars, False


KLINE60_TTL = 900      # 60min bar 每 60 分钟才变；900s 足够新鲜又不浪费请求


def klines60_cached(code: str, force_cache: bool = False,
                    deadline: float | None = None,
                    refresh: bool = False) -> list[dict]:
    """60 分钟线缓存 → bars（失败返回旧缓存或空，绝不抛）"""
    cache = _read_cache()
    c = cache.get(code) or {}
    now = time.time()
    bars = _drop_premature_bars(c.get("bars60"), c.get("t60")) if c.get("bars60") else c.get("bars60")
    if bars and not refresh and (force_cache or now - c.get("t60", 0) < KLINE60_TTL):
        return bars
    if deadline is not None and time.time() > deadline - 10 and bars:
        return bars
    if (not refresh) and bars and _ROUND_FETCH[0] >= FETCH_CAP:
        return bars
    _ROUND_FETCH[0] += 1
    try:
        fresh = FK.fetch_60m(code)
    except Exception:                           # noqa: BLE001
        return bars or []
    if not fresh:
        return bars or []
    # 60min 与 30min 一样是**不复权**原始价，必须同样对齐到前复权日线，
    # 否则除权日会出现假跳变（与 align_m30 同一个坑）
    daily = daily_cached(code, deadline=deadline)
    if daily:
        try:
            fresh = FK.align_m30(daily, fresh)
        except Exception:                       # noqa: BLE001
            pass
    cache = _read_cache()
    fresh = _drop_premature_bars(fresh, time.time())
    cache.setdefault(code, {}).update({"bars60": fresh, "t60": time.time()})
    _touch_cache()
    return fresh


def span_bars(m30: list[dict], since: str | None, until: str | None,
              inclusive: bool = False) -> int | None:
    """信号已持续的**真实 bar 根数**

    `inclusive=False`（默认，向后兼容）：`since < dt <= until` —— 不含起始那根。
        用于**冷却期**计算（"卖出之后又过了几根"），卖出那根本身不算。
    `inclusive=True`：`since <= dt <= until` —— **含起始那根**。
        用于**信号持续根数**（"这个信号已经连续站了几根"），首根本身就算 1 根。

    ⚠️ 2026-11-26 发现的口径 bug：`sig_bars` 原先用 inclusive=False，
    导致「首根=0、第二根=1」，而回测 `bt_tranche` 的 `persist` 是
    「首根=1、第二根=2」→ **实盘比回测晚一根才建仓**。
    实测后果：生益科技/中际旭创 11-26 14:30 首现 buy、15:00 连续第 2 根，
    回测口径下已满足 confirm=2 该买，实盘算出 sig_bars=1 < 2 → 买不进。

    ⚠️ 也不能用「时间差 / 30 分钟」算：那样会把夜间、午休、周末全算成 bar。
    2026-11-23 实测踩到：11-19 15:00 → 11-23 15:00 时间差 4 天，
    除 30 分钟后得 192 根，而实际只有 3 个交易日的 23 根。
    直接数 bar 列表里落在区间内的个数，天然跳过所有非交易时段。
    """
    return span_bars_dt([b["dt"] for b in m30], since, until, inclusive)


def day_sig_times(ctx: dict, code: str, day: str,
                  last_exit: str | None = None,
                  last_exit_fourth: str | None = None) -> dict:
    """当天每根已收盘 bar 上四策略（user / s2 / third / fourth）的信号时刻（buy / sell 分组）。"""
    out = {k: {"buy": [], "sell": []} for k in ("user", "s2", "third", "fourth")}
    m30 = ctx.get("m30") or []
    dts = [b["dt"][:16] for b in m30]
    le_dt = (last_exit or "")[:16]
    le_dt4 = (last_exit_fourth or "")[:16]
    for k, b in enumerate(m30):
        if str(b.get("date") or b["dt"][:10]) != day:
            continue
        lei = None
        if le_dt and dts[k] > le_dt:
            n = span_bars_dt(dts, le_dt, dts[k])
            if n is not None:
                lei = k - n
        try:
            su = S.sig_user(ctx, k, last_exit_i=lei)
        except Exception:                                # noqa: BLE001
            su = None
        try:
            ss2 = S.sig_s2(ctx, k, last_exit_i=lei)
        except Exception:                                # noqa: BLE001
            ss2 = None
        try:
            st3 = S.sig_third(ctx, k)
        except Exception:                                # noqa: BLE001
            st3 = None
        lei4 = None
        if le_dt4 and dts[k] > le_dt4:
            n4 = span_bars_dt(dts, le_dt4, dts[k])
            if n4 is not None:
                lei4 = k - n4
        try:
            sf4 = S.sig_fourth(ctx, k, last_exit_i=lei4)
        except Exception:                                # noqa: BLE001
            sf4 = None
        for st, v in (("user", su), ("s2", ss2), ("third", st3), ("fourth", sf4)):
            if v in ("buy", "sell"):
                out[st][v].append(dts[k][11:16])
    return out


def span_bars_dt(dts: list[str], since: str | None, until: str | None,
                 inclusive: bool = False) -> int | None:
    """`span_bars` 的**纯时间串**版本（不依赖 ctx）

    为什么需要：`pools.items()` 那个循环里**拿不到本标的的 ctx**
    （那里的 `ctx` 是第一个循环残留的最后一只标的的）。
    而 `_M30_DT[code]` 存的正是每只标的自己的 bar 时间串 ——
    在这个循环里只有它是对的。

    ⚠️ 2026-11-26 体检发现：`sig_bars` 的两处计算传的是 `ctx["m30"]`，
    即**别的标的**的 bar 序列。多数时候两者长度相同（同交易日）
    所以看不出来，但停牌/停复牌/新上市的标的会算错根数。
    """
    if not since or not until:
        return None
    # ⚠️ 必须都截到分钟：bar 的 dt 是 "2026-11-23 15:00:00"，
    # 而 sig_since/bar_dt 是 "2026-11-23 15:00"。直接比较字符串时
    # "15:00:00" > "15:00" 为真 → break 提前触发，**最后一根 bar 永远漏计**（少 1 根）。
    since, until = since[:16], until[:16]
    n = 0
    for d0 in dts:
        d = d0[:16]
        if d > until:
            break
        if (d >= since) if inclusive else (d > since):
            n += 1
    return n


def build_live_ctx(code: str, price: float, force_cache: bool = False,
                   deadline: float | None = None,
                   only: set[str] | None = None,
                   refresh_daily: bool = False,
                   refresh: bool = False) -> tuple[dict, bool]:
    """构造「含当前正在形成的 30min bar」的上下文 → (ctx, 是否用旧缓存)

    `only`：透传给 build_ctx，实时轮询传 required_features() 可少算 ~85 个特征。
    """
    bars, stale = klines_cached(code, force_cache, deadline, refresh)
    bars60 = klines60_cached(code, force_cache, deadline, refresh)
    daily = daily_cached(code, deadline=deadline, force=refresh_daily)
    # 2026-12-28 防线：按缓存条目自身记录的采集时刻 t / t60 剔除「采集时刻尚未到收盘结束时刻」的预挂伪 bar，
    # 确保即使磁盘缓存中已有 09:26 预挂的 dt=10:00 bar，在 10:08 回退读取时也绝不会被当成 10:00 已收盘 bar。
    _cc = _read_cache().get(code) or {}
    bars = _drop_premature_bars(bars, _cc.get("t"))
    bars60 = _drop_premature_bars(bars60, _cc.get("t60"))
    live = [dict(b) for b in bars]
    if live:
        if USE_LIVE_BAR:
            # 【旧行为，默认关闭】用实时价覆盖最后一根：信号会随价格抖动
            last = live[-1]
            if last["date"] == datetime.now().strftime("%Y-%m-%d"):
                last["close"] = price
                last["high"] = max(last["high"], price)
                last["low"] = min(last["low"], price)
        else:
            # 【现役】丢弃**未完成**的 30min bar —— 指标周期是 30 分钟，
            # 就不能拿 2 分钟的价格去改它，否则信号在 bar 内反复翻转。
            # 2026-11-23 实测：用实时价覆盖时，同一根 bar 内 4.7% 会翻转，
            # 折算盘中决策产生 170 次交易/6个月（回测口径仅 13.5 次），
            # 手续费损耗约 23.5%，足以吃光策略全部收益。
            # 丢掉未完成 bar 后，信号只在每根 bar 收盘时更新一次（每 30 分钟），
            # bar 内**恒定**，抖动归零，且与回测口径完全一致。
            # ⚠️ 用 GRACE 而不是 now：bar 结束瞬间的数据是残片，之后会被改写
            # （详见 BAR_GRACE 的实测记录）
            _cut = (datetime.now()
                    - timedelta(seconds=BAR_GRACE)).strftime("%Y-%m-%d %H:%M:%S")
            while live and live[-1]["dt"] > _cut:
                live.pop()
    if not live:                                # 极端情况兜底（如开盘瞬间全是未完成 bar）
        live = [dict(b) for b in bars]
    # ⚠️ 60min 也必须同样过滤（2026-11-30 发现：原先完全没过滤）
    # 现在 11:27 时，60min 的最后一根 dt=11:30 是**正在形成**的，却会被当成已完成 →
    # m60 MACD/死叉全错。而 both 的盈利保护出场正是靠 `_m60_cross_dn`，
    # 用未完成 bar 算死叉等于随机出场（11-30 both 误清仓的帮凶之一）。
    if bars60:
        _cut60 = (datetime.now()
                  - timedelta(seconds=BAR_GRACE)).strftime("%Y-%m-%d %H:%M:%S")
        _b60 = [dict(b) for b in bars60 if b["dt"] <= _cut60]
        if _b60:                    # 兜底：全被过滤时退回原样，别让指标全 None
            bars60 = _b60
    _ctx = S.build_ctx({"daily": daily, "m30": live, "m60": bars60},
                       only=only, ctx_code=code)
    # ⚠️ 把**实时价**带进 ctx（2026-12-01 修）
    # 持仓风控（止损/盈利保护/峰值回撤）里 `price` 与 `peak` 必须同时点：
    #   peak 由 account.mark 用实时价维护，若 price 仍取「已定稿 bar 的收盘价」，
    #   开盘后 ~3 分钟内（末根定稿 bar 还是昨天 15:00 的）会造出假回撤 →
    #   实测误卖光迅科技（假 −8.94% vs 真实 −0.09%）、长飞光纤（假 −8.12% vs 0）。
    # 回测/重建没有这个字段，自动回退 bar 收盘价，行为不变。
    if price and price > 0:
        _ctx["live_px"] = float(price)
    return _ctx, stale


# ---------------------------------------------------------------------------
# 一轮轮询
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 行情层（quote 服务）：只抓行情，不算信号、不动账本
# ---------------------------------------------------------------------------
def save_live(q: dict, ok: bool = True, err: str = "") -> None:
    """落行情快照。`at` 是**这批价格**的抓取时刻 —— 页面判"停更"必须用它，
    不能用信号轮的 last_ok（信号 30 分钟才动一次，见 /status 注释）。
    """
    LIVE.parent.mkdir(parents=True, exist_ok=True)
    LIVE.write_text(json.dumps(
        {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
         "ok": bool(ok), "err": err, "n": len(q),
         "quotes": {c: {"price": v.get("price"), "chg": v.get("chg"),
                        "name": v.get("name")}
                    for c, v in q.items() if v.get("price")}},
        ensure_ascii=False), encoding="utf-8")


def mark_live_fail(err: str) -> None:
    """行情抓取失败：**保留原 `at` 与价格**（页面继续显示上一批真实价），
    只把 ok/err 改写 → 页面能立刻区分「接口停了」和「价格没变」。
    """
    d = load_live_raw()
    if not d:
        return
    d["ok"] = False
    d["err"] = str(err)[:200]
    d["fail_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        LIVE.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except Exception:                          # noqa: BLE001
        pass


def load_live_raw() -> dict:
    """读行情快照（不管跨不跨日，不看有效性）"""
    if not LIVE.exists():
        return {}
    try:
        return json.loads(LIVE.read_text(encoding="utf-8")) or {}
    except Exception:                          # noqa: BLE001
        return {}


def live_at_ts(d: dict | None = None) -> float:
    """行情快照的时刻 → epoch 秒（跨日作废，返回 0）"""
    d = d if d is not None else load_live()
    try:
        s = str(d.get("at") or "")
        if s[:10] != datetime.now().strftime("%Y-%m-%d"):
            return 0.0
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").timestamp()
    except Exception:                          # noqa: BLE001
        return 0.0


def load_live() -> dict:
    """读行情快照；跨日快照作废（否则第二天开盘会显示昨天的价）"""
    if not LIVE.exists():
        return {}
    try:
        d = json.loads(LIVE.read_text(encoding="utf-8"))
    except Exception:                          # noqa: BLE001
        return {}
    if str(d.get("at") or "")[:10] != datetime.now().strftime("%Y-%m-%d"):
        return {}
    return d


def quote_once(rebuild: bool = True) -> dict:
    """抓行情：实时报价 + 预热 30min/60min bar 缓存 → live.json

    这里的 `build_live_ctx` 只为**把缓存刷热**（TTL 内的会直接复用），
    结果丢弃 —— 信号在同一个进程的下一步另算，避免两处各算一遍指标。

    `rebuild=False`：交给 round_once 在信号算完后统一重建一次页面
    （否则一轮会跑两遍 build.py，单轮多花 6~10 秒）。
    """
    t0 = time.time()
    stocks = FK.load_watchlist()
    codes = [x["code"] for x in stocks]
    try:
        q = quotes(codes)
    except Exception as e:                     # noqa: BLE001
        log(f"⚠ 行情拉取失败：{type(e).__name__} {e}")
        mark_live_fail(f"{type(e).__name__}: {e}")
        return {"ok": False, "err": str(e)}
    if not q:
        log("⚠ 行情返回为空")
        mark_live_fail("行情返回为空")
        return {"ok": False, "err": "empty"}
    price_map = {c: v["price"] for c, v in q.items() if v.get("price")}
    deadline = t0 + ROUND_BUDGET
    global ONLY_F
    if ONLY_F is None:
        ONLY_F = S.required_features()
    # 🔴 每轮预热前无条件复位抓取配额（2026-12-09 修，详见 FETCH_CAP_DEFAULT 注释）
    globals()["FETCH_CAP"] = FETCH_CAP_DEFAULT
    _reset_round_fetch()
    warmed = 0
    for s_ in stocks:
        if time.time() > deadline:
            break
        code = s_["code"]
        px = price_map.get(code)
        if not px:
            continue
        try:
            build_live_ctx(code, px, deadline=deadline, only=ONLY_F)
            warmed += 1
        except Exception:                      # noqa: BLE001
            pass
        time.sleep(0.05)
    _flush_cache()
    save_live(q, ok=True, err="")
    if rebuild:
        rebuild_page()
    log(f"行情 {len(price_map)} 只 · 缓存预热 {warmed} 只（{time.time()-t0:.1f}s）")
    return {"ok": True, "n": len(price_map), "warmed": warmed,
            "elapsed": round(time.time() - t0, 2)}


def rebuild_page() -> None:
    try:
        subprocess.run([sys.executable, str(HERE / "build.py")], cwd=str(HERE),
                       capture_output=True, timeout=180, stdin=subprocess.DEVNULL)
    except Exception as e:                     # noqa: BLE001
        log(f"⚠ 页面重建失败：{type(e).__name__} {e}")


def round_once() -> dict:
    """**一整轮** = 先刷行情，再算信号 → 调仓 → 落账本 → 重建页面一次。

    定时轮、手动刷新、`once` 命令的唯一入口：保证「看到的价」与
    「据此成交的价」出自同一轮，不会出现两个进程各说一套。
    """
    t0 = time.time()
    try:
        quote_once(rebuild=False)
    except Exception as e:                     # noqa: BLE001
        log(f"⚠ 本轮行情失败：{type(e).__name__} {e}")
        # 抓不到行情也继续算 —— 用落盘的旧价出结果，页面照样能重建
    r = poll_once(rebuild=True, final=False, allow_trade=None, net=False)
    r["elapsed"] = round(time.time() - t0, 2)
    return r


def signal_once(final: bool = False) -> dict:
    """只算信号（不动行情）：用本轮刷热的缓存 + live.json 的价 → 调仓 → 落账本

    `final=True`（收盘定稿）例外：必须**自己抓**一次真实收盘数据，
    不能信几分钟前的快照（否则账本收盘价停在前一个 tick）。
    """
    if final:
        return poll_once(rebuild=True, final=True, allow_trade=None, net=True)
    return poll_once(rebuild=True, final=False, allow_trade=None, net=False)


def poll_once(rebuild: bool = True, final: bool = False,
              allow_trade: bool | None = None, net: bool = True) -> dict:
    """跑一轮。加锁串行化 —— 手动刷新与定时轮询撞车时不会重复下单。

    `final=True`：**收盘定稿轮**。强制全量抓 30min + 日线（绕过分轮配额），
    因为收盘后缓存里最后 1~2 根 bar 还是收盘前抓的残缺数据。

    `allow_trade`：**是否允许下单**。默认按当前时段自动判定
    （非交易时段 = 不许下单）。这是硬保护：
    2026-11-23 踩到 —— 收盘后手动跑 poll_once 触发了一次补仓，
    时间戳记成 16:51、价格却是 15:00 收盘价，产生了一笔"收盘后成交"。
    收盘后只该更新数据与展示，任何买卖都应等到下一个交易时段。
    """
    if not POLL_LOCK.acquire(timeout=1):
        return {"ok": False, "err": "上一轮仍在进行中"}
    try:
        if allow_trade is None:
            allow_trade = in_session()
        return _poll_once_inner(rebuild, final, allow_trade, net)
    finally:
        POLL_LOCK.release()


def _poll_once_inner(rebuild: bool = True, final: bool = False,
                     allow_trade: bool = True, net: bool = True) -> dict:
    t0 = time.time()
    deadline = t0 + ROUND_BUDGET
    HEALTH["last_round"] = t0
    HEALTH["aborted"] = ""
    HEALTH["note"] = ""

    global ONLY_F
    if ONLY_F is None:
        ONLY_F = S.required_features()
    _reset_round_fetch()
    # 🔴 三条分支必须**互斥且完整**（2026-12-09 修）：
    #   原来只有 `if not net and not final: = 0` 和 `if final: = 10**6`，
    #   **缺 else** → (net=True, final=False) 这种情况沿用上一轮留下的值。
    #   一旦被信号轮设成 0，收盘定稿之外的"强制抓取轮"也抓不到任何东西。
    if final:
        # 定稿轮不设配额上限：必须把 31 只全部刷成收盘完整数据
        globals()["FETCH_CAP"] = 10**6
        log("📌 收盘定稿：全量刷新当日 30min + 日线（前几轮缓存停在收盘前）")
    elif not net:
        # 常规轮：一根 bar 都不抓，全部读本轮 quote_once 刚刷热的缓存。
        # 走「配额已满」分支（见 klines_cached）→ 返回缓存且**不标 stale**，
        # 所以 trusted 仍然成立，信号/账本照常推进。
        globals()["FETCH_CAP"] = 0
    else:
        # 显式要求联网（net=True）且不是定稿 → 恢复默认配额，
        # 否则会继承上一次信号轮留下的 0
        globals()["FETCH_CAP"] = FETCH_CAP_DEFAULT

    ok_px, px_msg = net_check()
    if not ok_px:
        HEALTH["aborted"] = "net"
        HEALTH["note"] = px_msg
        log(f"⛔ {px_msg}")
        return {"ok": False, "err": px_msg}

    stocks = FK.load_watchlist()
    codes = [s["code"] for s in stocks]
    try:
        if net:
            q = quotes(codes)
        else:
            # 常规轮：读本轮 quote_once 刚写的快照（自己再抓一遍纯属浪费）
            q = (load_live() or {}).get("quotes") or {}
            if not q:
                log("（无行情快照 → 退回自己抓一次；本轮行情步骤可能失败了）")
                q = quotes(codes)
    except Exception as e:                      # noqa: BLE001
        log(f"⚠ 实时行情拉取失败：{e}")
        HEALTH["aborted"] = "network"
        return {"ok": False, "err": str(e)}
    if not q:
        HEALTH["aborted"] = "network"
        return {"ok": False, "err": "行情返回为空（可能断网）"}
    HEALTH["last_ok"] = time.time()

    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    price_map = {c: v["price"] for c, v in q.items() if v.get("price")}
    # 🔴 把本轮价格暴露出去（2026-12-11）：`_final_px_ok()` 要用「本轮刚抓的价」
    #    做收盘价对账。**不能读 live.json** —— 那个只有 `quote_once()` 才写，
    #    而收盘定稿轮走的是 `signal_once()` → `poll_once()`，**不经过 quote_once**
    #    → live.json 还停在收盘前的快照（实测 14:37 的价 vs 15:00 真实收盘，
    #    新易盛 185.80 vs 180.00），拿它去对账会把完整的 bar 全判成「未对齐」。
    #    这跟「ctx 在循环结束后只剩最后一只」是同一类作用域陷阱：一律显式存下来。
    globals()["_LAST_PX"] = dict(price_map)
    globals()["_LAST_PX_TS"] = time.time()

    pools: dict[str, dict] = {}
    _M30_DT.clear()        # 每轮重建（数据源异常时本轮可能只处理部分标的，
                           # 残留旧 key 会让去抖按过期 bar 序列算出错误根数）
    bar_dt: str | None = None      # 本轮信号所依据的最后一根「已收盘」30min bar

    # 上一轮快照：循环内就要用（判断信号是否变化 → 维护 sig_since），故提到循环前
    prev: dict = {}
    prev_meta: dict = {}
    if POOLS.exists():
        try:
            _pd = json.loads(POOLS.read_text(encoding="utf-8"))
            prev = {x["code"]: x for x in _pd.get("stocks", [])}
            prev_meta = _pd.get("meta") or {}
        except Exception:                       # noqa: BLE001
            prev = {}
    # 恢复冷却期所需的「上次卖出」记录（跨重启持久化，否则重启即失效）
    if not _LAST_IN_POOL:
        for _k, _dt in (prev_meta.get("last_in_pool") or {}).items():
            if _dt and "|" in _k:
                _c, _st = _k.rsplit("|", 1)
                _LAST_IN_POOL[(_c, _st)] = _dt
    if not _BLOCK_BUY:
        for _k, _d in (prev_meta.get("block_buy") or {}).items():
            if _d and "|" in _k:
                _c, _st = _k.rsplit("|", 1)
                _BLOCK_BUY[(_c, _st)] = _d
    if not _LAST_EXIT:
        for _k, _v in ((prev_meta.get("last_exit") or {})).items():
            if isinstance(_v, dict):
                for _st, _dt in _v.items():
                    if _dt:
                        _LAST_EXIT[(_k, _st)] = _dt
    # ===== 兜底：从账户流水恢复冷却期（2026-11-26）=====
    # 场景：`rebuild_accounts.py` 只重写 account_*.json，**不会**同步 pools.json 的
    #   meta.last_exit（重建那套流程根本不知道这个字段的语义）。
    #   于是重建后重启，_LAST_EXIT 全空 → 冷却期归零 →
    #   **刚止损完的票可能立刻被买回**，正是冷却期要防的事。
    # 对策：meta 里没有时，从账本流水的最后一笔卖出回填。
    #   账户流水是**唯一可信来源**（重建后它一定是最新的）。
    # ⚠️ 只回填「缺失的」，不覆盖 meta 已有值 —— meta 里可能有更精确的 bar_dt
    #    （流水只有分钟级 ts，两者语义一致，但不必多此一举）。
    if True:  # 不只限于 _LAST_EXIT 全空：新上线策略（如 fourth）在旧 pools.json meta.last_exit 中缺键时也需补齐
        _filled = 0
        _full_restore = not _LAST_EXIT
        for _k in AC.ACCOUNTS:
            try:
                _acc = AC.load(_k)
            except Exception:                       # noqa: BLE001
                continue
            for _t in _acc.get("trades") or []:
                if _t.get("side") != "sell":
                    continue
                _c = _t.get("code")
                _ts = (_t.get("ts") or "")[:16]
                if not _c or not _ts:
                    continue
                _prev = _LAST_EXIT.get((_c, _k))
                # meta 已有的键保持其精确 bar_dt 不动；仅补缺失键（或全空恢复时取最新卖出）
                if _prev is None or (_full_restore and _ts > _prev):
                    _LAST_EXIT[(_c, _k)] = _ts
                    _filled += 1
        if _filled:
            log(f"🔄 冷却期从账户流水恢复（{_filled} 条）—— pools.json 缺 last_exit")
    stale_n = fail_n = 0
    source_down = False        # 数据源熔断：连续失败后不再逐只去试，直接用缓存
    # code → (ctx, i)：把每个标的的上下文显式带到「下单循环」去。
    # 为什么必须有它：下单循环里 `ctx` 是**上面这个循环残留的最后一只标的**，
    # 2026-11-30 因此把 37 只 both 仓位一次性误清仓（详见赋值处的说明）。
    _CTX_OF: dict[str, tuple] = {}
    for s_ in stocks:
        if time.time() > deadline:
            HEALTH["aborted"] = "timeout"
            log(f"⚠ 本轮超过 {ROUND_BUDGET}s 预算，已处理 {len(pools)}/{len(stocks)} 只，先收工")
            break
        if fail_n >= FAIL_BREAK:
            HEALTH["aborted"] = "network"
            log(f"⚠ 连续 {fail_n} 只抓取失败（且无缓存可退），判定网络异常，中止本轮")
            break
        code = s_["code"]
        px = price_map.get(code)
        if not px:
            continue
        t_stock = time.time()
        try:
            ctx, stale = build_live_ctx(code, px,
                                        # 🔴 net=False（信号轮）**不能传 force_cache=True**：
                                        #    那条分支会把每只都标成"旧缓存"→ stale_ratio=1.0
                                        #    → trusted=False →「数据不可信」→ 回退信号状态、不下单。
                                        #    实测 15:24 就跑成了"回退到上一轮"。正确做法是
                                        #    把抓取配额置 0（见下面 FETCH_CAP=0），走「配额已满」分支：
                                        #    返回 (缓存, **不标 stale**)，因为数据由本轮的行情步骤保新。
                                        force_cache=source_down,
                                        deadline=deadline, only=ONLY_F,
                                        refresh_daily=final, refresh=final)
        except Exception as e:                  # noqa: BLE001
            fail_n += 1
            log(f"⚠ {code} 上下文构建失败（无缓存可退）：{type(e).__name__} {str(e)[:140]}")
            continue
        # 单只耗时护栏：预算只在循环头检查，抓取里若有重试/挂起会整轮超时
        if time.time() - t_stock > 60:
            HEALTH["aborted"] = "slow"
            log(f"⚠ {code} 单只耗时 {time.time()-t_stock:.0f}s，判定数据源异常，中止本轮")
            break
        if stale and not source_down:
            fail_n += 1
            if fail_n >= 3:
                source_down = True
                HEALTH["aborted"] = "source"
                log("⚠ 30 分钟线连续抓不到，数据源熔断：本轮其余标的直接用旧缓存")
        else:
            fail_n = 0
        stale_n += stale
        i = len(ctx["m30"]) - 1
        # 冷却期：把「上一笔卖出」换算成 bar 下标差（sig_user 内部只做 i - last_exit_i）
        _lei = None
        _le_dt = _LAST_EXIT.get((code, "user"))
        if _le_dt:
            _n = span_bars(ctx["m30"], _le_dt, bar_dt) if bar_dt else None
            if _n is not None:
                _lei = i - _n
        su = S.sig_user(ctx, i, last_exit_i=_lei)
        # 「不带冷却」的同一口径：只用来判断**出池是因为冷却还是因为条件不满足**。
        # ⚠️ 必须在**这里**算并存下来。出池标注那段（`for code, cur in pools.items()`）
        #   拿不到本标的的 ctx —— 那里的 `ctx` 是上一个循环残留的最后一只标的的
        #   （与 2026-11-26 修过的「涨跌停价串用」是同一类作用域陷阱）。
        #   若在那边现算，会用错标的的数据得出错误结论。
        _su_bare = su if su is not None else S.sig_user(ctx, i)
        _BARE_SIG[code] = _su_bare
        # 冷却期剩余根数也要在这里算：`_lei` 是循环局部变量，循环结束后保留的是
        # **最后一只标的**的值 → 出池标注那段若直接用 `_lei`，会算到别的票头上。
        if _lei is not None:
            _CD_LEFT[code] = max(0, S.USER_COOLDOWN_BARS - (i - _lei))
        else:
            _CD_LEFT[code] = 0
        ss2 = S.sig_s2(ctx, i, last_exit_i=_lei)   # 策略2（2026-12-27 新策略2：5日线防贴顶+ATR止损）
        st3 = S.sig_third(ctx, i)          # 策略3（60min，内部键 third）
        _lei4 = None                       # 策略4 用自己的上次卖出时刻计算冷却（不用 user 的）
        _le_dt4 = _LAST_EXIT.get((code, "fourth"))
        if _le_dt4:
            _n4 = span_bars(ctx["m30"], _le_dt4, bar_dt) if bar_dt else None
            if _n4 is not None:
                _lei4 = i - _n4
        sf4 = S.sig_fourth(ctx, i, last_exit_i=_lei4)   # 策略4 · 资金流CMF-Pro（内部键 fourth）
        if bar_dt is None:
            bar_dt = ctx["m30"][i]["dt"][:16]      # 信号基于哪根已收盘 bar
        # 涨跌幅：tx_api.quotes 的字段名是 "chg"（腾讯 88 段第 32 位）。
        # 早先误写成 "change_pct" → 永远取到默认值 0，首页涨跌全变 +0.00%。
        qrow = q.get(code) or {}
        chg = qrow.get("chg")
        if chg is None:
            chg = qrow.get("change_pct")
        # 信号持续时长：状态变化的**那一刻**记下 bar 时间，之后不再动。
        # 与趋势强度不同，这是一个"能持续看到"的量 —— 用户关心「这个信号站了多久」，
        # 而不是「现在强不强」。持续越久，越不可能是盘中噪音。
        _prev_sigs = (prev.get(code) or {}).get("pools") or {}
        _prev_since = (prev.get(code) or {}).get("sig_since") or {}
        _prev_clam = (prev.get(code) or {}).get("sig_clamped") or {}
        sig_since: dict[str, str] = {}
        sig_clam: dict[str, bool] = {}
        sig_n: dict[str, int | None] = {}
        # 回溯用的 bar 时间 → 下标
        _idx = {b["dt"][:16]: k for k, b in enumerate(ctx["m30"])}
        _sigfn = {
            "user": lambda cc, j, _l=_lei: S.sig_user(cc, j, last_exit_i=_l),
            "s2": lambda cc, j, _l=_lei: S.sig_s2(cc, j, last_exit_i=_l),
            "third": lambda cc, j: S.sig_third(cc, j),
            "fourth": lambda cc, j, _l=_lei4: S.sig_fourth(cc, j, last_exit_i=_l),
        }
        _sig_map_now = {"user": su, "s2": ss2, "third": st3, "fourth": sf4}
        for _st in ("user", "s2", "third", "fourth"):
            _old = _prev_sigs.get(_st)
            _now = _sig_map_now[_st]
            if _old == _now and _prev_since.get(_st):
                sig_since[_st] = _prev_since[_st]
                sig_clam[_st] = bool(_prev_clam.get(_st))     # 哨兵标记要一起继承
            else:
                sig_since[_st] = bar_dt or ""
                sig_clam[_st] = False
            # ===== 修正被错误重置的 sig_since（2026-11-26）=====
            # 原实现靠「与上一轮状态比较」来决定是否重置起点，一旦某一轮没看到
            # 中间那根 bar（数据源延迟 / 服务重启 / 抓取失败），状态就会从
            # buy 变成"非buy"再变回来 → sig_since 被错误推到当前 bar，
            # 「持续根数」永远从 0 重新数，于是该满足 confirm 的永远不满足。
            #   实测：生益科技 11-26 14:30 首现、15:00 连续第2根，
            #   但 14:30 那轮服务没拿到该 bar → 15:00 被判成"新 buy" → 0 根。
            # 修法：检查 sig_since **前一根**是否也是同一信号；是则说明起点更早
            #   （因为"起点"的定义就是"前一根不是该信号"）→ 往回回溯到真正起点。
            # 这样 sig_since 只依赖 K 线本身，与轮询时序无关，也与回测/重建同口径。
            if _now in ("buy", "sell") and sig_since[_st]:
                _si = _idx.get(sig_since[_st])
                if _si is not None and _si > 0:
                    try:
                        _psig = _sigfn[_st](ctx, _si - 1)
                    except Exception:                     # noqa: BLE001
                        _psig = None
                    if _psig == _now:
                        _j = _si - 1
                        while _j > 0 and (_si - _j) < 80:
                            try:
                                if _sigfn[_st](ctx, _j - 1) != _now:
                                    break
                            except Exception:             # noqa: BLE001
                                break
                            _j -= 1
                        sig_since[_st] = ctx["m30"][_j]["dt"][:16]
                        sig_clam[_st] = False
            # 只有「在池里」的状态才谈持续时长（空状态没有意义）
            # inclusive=True：首根就算 1 根，与回测 bt_tranche 的 persist 一致
            sig_n[_st] = (span_bars(ctx["m30"], sig_since[_st], bar_dt,
                                    inclusive=True)
                          if _now in ("buy", "sell") else None)
        _M30_DT[code] = [b["dt"][:16] for b in ctx["m30"]]
        # ⚠️ 涨跌停价**必须随标的存下来**，不能到下单循环再回头用 `ctx` 去取 ——
        # `ctx` 是上面循环的最后一个值，会被下一个标的覆盖，
        # 到下单循环时它已经是"最后一只标的"的 ctx 了。
        # 2026-11-26 踩到的严重 bug 就是这么来的：
        #   奥比中光(90.15) 用深南电路(最后一只)的 lim_dn=186.75 判断跌停
        #   → 90.15 <= 186.75 → 误判跌停 → 卖不出去，sell_pending 一直挂着。
        #   影响面：**所有价格低于"最后一只标的跌停价"的票全都卖不出去**。
        # ⚠️⚠️ 必须把本标的的 (ctx, i) 存下来（2026-11-30 事故后新增）
        # 第二个循环（`for code, cur in pools.items()`，做实际下单）里**没有**
        # 本标的的 ctx —— 那里的 `ctx` 是上面这个循环残留的**最后一只标的**的。
        # 2026-11-30 因此出过一次严重事故：
        #   旧版曾因在下单循环误用残留的最后一只标的 ctx 导致批量误清仓：
        #   + 各票自己的 cost」组合，dd 与 60min 死叉全部失真 →
        #   **一轮内 37 只 both 仓位被一次性清仓**（含浮盈 +34%/+20% 的仓），
        #   而按重建口径只有 7 只该卖。实盘账本被污染，只能用 rebuild 回滚。
        # 这是「跨循环复用裸变量」第 4 次复发（前三次：涨跌停价、_lei 冷却、
        # sig_bars 的 bar 序列）。教训：**循环之间绝不共享裸变量**，
        # 要用就以 `[code]` 为键显式带过去。
        _CTX_OF[code] = (ctx, i)
        # 当天每根 bar 的信号时刻（首页「信号触发时间」列，2026-12-10 用户要求）
        # 只在这一轮真的拿到今天的 bar 时才有内容；盘前/停牌自动是空列表。
        _today = (bar_dt or "")[:10]
        _st_today = (day_sig_times(ctx, code, _today, _LAST_EXIT.get((code, "user")),
                                   _LAST_EXIT.get((code, "fourth")))
                     if _today and any(b["dt"][:10] == _today for b in ctx["m30"])
                     else {k: {"buy": [], "sell": []} for k in ("user", "s2", "third", "fourth")})
        pools[code] = {"code": code, "name": s_["name"], "price": round(px, 3),
                       # kind：stock / etf —— 页面用来分组与标注（2026-11-28 加入 ETF）
                       "kind": s_.get("kind", "stock"),
                       "sig_since": sig_since, "sig_bars": sig_n,
                       "sig_clamped": sig_clam,
                       # 当天所有信号时刻，如 {"user": {"buy": ["13:30","14:00"], "sell": []}}
                       "sig_today": _st_today,
                       "chg": round(chg, 2) if isinstance(chg, (int, float)) else None,
                       "pools": {"user": su, "s2": ss2, "third": st3, "fourth": sf4},
                       "lim_up": (ctx.get("lim_up") or [None])[i],
                       "lim_dn": (ctx.get("lim_dn") or [None])[i],
                       # 同理：当日均价也随标的存。当前 ENTRY_TIMING 已无 require_vwap
                       # （VWAP 移进 sig_user 了），这里传错也不影响结果 ——
                       # 但留着 `ctx` 那个错值就是定时炸弹，一并修掉。
                       "vwap": (ctx.get("day_vwap") or [None])[i]}
        HEALTH["last_tick"] = time.time()       # 有进展 → 喂狗

    HEALTH["stale"] = stale_n
    if stale_n:
        log(f"⚠ {stale_n} 只用了旧 K 线缓存（抓取失败），本轮信号可能滞后")

    # ---------- 数据可信度：决定这一轮能不能下单 ----------
    # 2026-11-23 踩到的真实事故：新浪全天抓不到 → 每只都用旧缓存；其中两轮又因超时
    # 只处理了 1~2 只就把 pools.json 覆盖成 1~2 只 → 下一轮 prev 里几乎全是"新标的"，
    # 于是 100+ 只同时被判定为「首次进入」，日志刷出满屏假的池子变化。
    # 当时三个买入信号恰好都是已持仓标的才没成交，纯属运气。
    n_want = len(stocks)
    coverage = len(pools) / n_want if n_want else 0
    stale_ratio = stale_n / len(pools) if pools else 1.0
    # 覆盖率阈值 0.9 → 0.98（2026-11-28）
    # 0.9 太宽松：63 只缺 6 只（正好 90.5%）仍被判"可信"，
    # 于是页面少 6 行、而日志没有任何异常 —— 正是最难发现的那种残缺。
    # 收盘后一轮本来就应该拿到全部标的；拿不全说明数据源有问题，该报警。
    trusted = (coverage >= 0.98 and stale_ratio <= 0.10 and not HEALTH["aborted"])
    prev_trusted = bool(prev_meta.get("trusted", True))
    if not trusted:
        why = (f"覆盖 {len(pools)}/{n_want}、旧缓存 {stale_n} 只、"
               f"中止原因 {HEALTH['aborted'] or '无'}")
        HEALTH["note"] = f"数据不可信（{why}），本轮只更新展示不交易"
        log(f"⏸ {HEALTH['note']}")
        if not prev_trusted:
            log("   上一轮同样不可信 → 快照基线已失效，本轮不下单")

    # ---------- 「报价全都没变」护栏：休市/接口停更时别乱下单 ----------
    old_px = {c: x.get("price") for c, x in prev.items()}
    if pools and old_px:
        moved = sum(1 for c, v in pools.items()
                    if old_px.get(c) is not None and abs(v["price"] - old_px[c]) > 1e-9)
        if moved == 0:
            HEALTH["quiet"] += 1
        else:
            HEALTH["quiet"] = 0
        now_t = datetime.now().time()
        quiet_gate = (now_t >= dtime(*QUIET_AFTER))
        if HEALTH["quiet"] >= QUIET_MIN_ROUNDS and quiet_gate:
            HEALTH["note"] = "行情无变化，疑似非交易日"
            log(f"⏸ 连续 {HEALTH['quiet']} 轮全部标的报价无变化，判定非交易/接口停更，"
                f"本轮不做买卖判断")
            return {"ok": True, "skip": "quiet", "n": len(pools)}

    # ---------- 出池去抖：池子状态加入最小保持时间 ----------
    # 用户诉求（2026-11-23）：指标照旧实时（不滞后），但池子别「早上在、下午掉」。
    # 规则：**入池立即**（保证不滞后）；**出池需连续 3 根不同 30min bar 都确认**。
    # 买卖反向（买↔卖）也立即切换，因为那是强信号。
    # ---- bar_dt 单调性保护 ----
    # 数据源偶发把最后一根 bar 退化成上一根（本该 10:30 却返回 10:00）。
    # 这种回退会让去抖误以为「又过了一根不同 bar」→ 累积够 N 根就假出池，
    # 下一轮 bar 恢复又立即入池 → 池子反复进出、持续时长被反复清零。
    global _LAST_BAR_DT
    _bar_regressed = False
    if bar_dt:
        if (_LAST_BAR_DT and bar_dt < _LAST_BAR_DT
                and bar_dt[:10] == _LAST_BAR_DT[:10]):
            _bar_regressed = True
            log(f"⚠ 30min bar 回退（{_LAST_BAR_DT} → {bar_dt}）：数据源疑似滞后，"
                f"本轮不更新池子状态与持续时长，避免假出池")
        else:
            _LAST_BAR_DT = bar_dt

    if _bar_regressed:
        # 本轮数据不可信 → 池子相关字段整组沿用上一轮快照（不要用 raw 值，
        # 否则页面会在"去抖状态"和"原始状态"之间闪动）。
        for code, cur in pools.items():
            _pp = prev.get(code) or {}
            for _f in ("pools", "sig_since", "sig_bars", "sig_hold"):
                if _pp.get(_f):
                    cur[_f] = dict(_pp[_f])

    # ⚠️ 这个循环**不能**用 `POOL_EXIT_DEBOUNCE > 1` 作为开关。
    # 它不只做去抖，还负责算 sig_bars（按池子状态）、sig_hold、both、刚转弱记录。
    # 2026-11-25 踩到：把阈值改成 1（关闭去抖）后整个循环被跳过，
    # sig_bars 退回用 raw 信号算、both 不更新、刚转弱不记录 —— 全是静默失效。
    # 正确做法：循环始终执行，N=1 时 `len(bars) >= 1` 第一根就切换，天然等价"即时"。
    if not _bar_regressed:
        for code, cur in pools.items():
            cur["sig_hold"] = {}          # 每轮重算，避免上一轮的标记残留
            for strat in ("user", "s2", "third", "fourth"):
                raw_sig = cur["pools"][strat]
                st = _POOL_STATE.get((code, strat))
                if st is None:
                    # 首次见到（服务刚启动 / 新标的进池）。
                    # ⚠️ since 必须**承接上一轮快照**的值，不能直接置成 bar_dt ——
                    # 否则每次重启都会把全池的持续时长清零，用户会以为"信号刚成立"。
                    # cur["sig_since"] 此时已被 prev 继承逻辑填好（状态没变则沿用旧起点）。
                    _since0 = (cur["sig_since"].get(strat) or bar_dt or "")
                    # 池子状态也从 prev 快照恢复（prev 里存的就是**去抖后**的状态）。
                    # 若直接用 raw_sig，服务重启那一次会把去抖重置 ——
                    # 正在被"保持"的标的会立刻掉出池子，等于绕过出池确认。
                    _prev_pool = ((prev.get(code) or {}).get("pools") or {})
                    # ⚠️ 去抖关闭（N<=1）时**不能继承 prev 的池子状态**。
                    # 那时池子的定义就是"即时信号"，继承旧状态会让脏数据一直留着：
                    # 2026-11-25 实测，重启前快照里若有标的是 buy（其实已不满足条件），
                    # 重启后初始化继续继承 buy，页面就一直显示"在池但不可买"。
                    # 只在真有去抖（N>1）时才需要继承，因为那时 cur 是"去抖后"的状态、
                    # 与 raw 本就不同。
                    if POOL_EXIT_DEBOUNCE > 1:
                        _cur0 = _prev_pool.get(strat, raw_sig)
                    else:
                        _cur0 = raw_sig
                    _POOL_STATE[(code, strat)] = {"cur": _cur0, "cand": None,
                                                  "bars": set(), "since": _since0}
                    # ⚠️ 必须把池子状态也写回去（_cur0 可能来自 prev，与 raw 不同）。
                    # 漏这行会出这个 bug：重启后第一轮 cur 仍是 raw，
                    # 正在被"去抖保持"的标的会立刻掉出池子 → 表现为重启一次洗一次池。
                    cur["pools"][strat] = _cur0
                    if _cur0 in ("buy", "sell") and _since0:
                        # ⚠️ 口径必须与主计算一致：**含起点**（inclusive=True）。
                        # 这里曾用 `_since0 < d`（不含起点），会在服务重启后的
                        # 第一轮把全池 sig_bars 统统减 1 → 该满足 confirm 的又买不进
                        # （2026-11-26 实测：生益科技 sig_since=14:30 却显示 1 根）。
                        cur["sig_bars"][strat] = span_bars_dt(
                            _M30_DT.get(code) or [], _since0, bar_dt,
                            inclusive=True)
                    elif _cur0 not in ("buy", "sell"):
                        cur["sig_bars"][strat] = None
                    continue
                _prev_cur = st["cur"]
                # ⚠️ 不再用 `continue` 提前跳过「raw == cur」的情况 ——
                # 那样会保留上面**按即时信号**算出的 sig_bars，与池子状态口径不一致
                # （池子一直 buy、但 raw 中途抖过一次，按 raw 算就会偏小）。
                if raw_sig == st["cur"]:
                    st["cand"], st["bars"] = None, set()
                # 入池 / 买卖反向 → 立即切换，不去抖
                elif st["cur"] is None or raw_sig in ("buy", "sell"):
                    st["cur"], st["cand"], st["bars"] = raw_sig, None, set()
                else:
                    # 出池（→ None）：要连续 N 根不同 bar 都成立
                    if raw_sig == st["cand"]:
                        if bar_dt:
                            st["bars"].add(bar_dt)
                    else:
                        st["cand"] = raw_sig
                        st["bars"] = {bar_dt} if bar_dt else set()
                    if len(st["bars"]) >= POOL_EXIT_DEBOUNCE:
                        st["cur"], st["cand"], st["bars"] = raw_sig, None, set()
                # 「池子状态」自己变了 → 重置它的起点（与 raw 信号的起点是两回事）
                if st["cur"] != _prev_cur:
                    st["since"] = bar_dt
                    if st["cur"] not in ("buy", "sell"):
                        # 刚出池 → 记下最后一次在池的 bar，供页面标注「N 根前在池」
                        if _prev_cur in ("buy", "sell") and bar_dt:
                            _LAST_IN_POOL[(code, strat)] = bar_dt
                cur["pools"][strat] = st["cur"]

                # ===== 持续时长必须按**池子状态**算，不能按即时信号算 =====
                # 2026-11-25 用户指出：买入池里不少标的「持续」显示为空（—）。
                # 根因：sig_bars 在上面是按 **raw（即时）信号** 算的，而去抖会把
                # 池子状态保持成 buy。于是「即时已跌破 VWAP → raw=None → sig_bars=None」，
                # 但页面池子仍显示 buy → 出现「在买入池却没有持续时长」。
                # 用户要看的是「这个标的在池子里站了多久」，那本来就该按池子状态算。
                # ⚠️ 这也是 2026-11-24 把 VWAP 并进 sig_user 之后才大量出现的：
                #    价格在均价上下抖动会让 raw 频繁 buy↔None 切换。
                _dts = _M30_DT.get(code) or []
                if st["cur"] in ("buy", "sell") and st["since"]:
                    cur["sig_since"][strat] = st["since"]
                    # 同上：含起点。三处都必须是同一个口径，否则重启/去抖
                    # 会让"持续根数"前后不一致。
                    cur["sig_bars"][strat] = span_bars_dt(
                        _M30_DT.get(code) or [], st["since"], bar_dt,
                        inclusive=True)
                    # 池子状态与即时信号不一致 → 打标记（页面显示「保持」）
                    cur["sig_hold"] = {**(cur.get("sig_hold") or {}),
                                       strat: (raw_sig != st["cur"])}
                else:
                    cur["sig_since"][strat] = st["since"] or ""
                    cur["sig_bars"][strat] = None
            # 刚出池标注：不在池、但最近 3 根内在过 → 页面显示「N 根前在池」
            _ex = {}
            _dts_all = _M30_DT.get(code) or []
            for _st2 in ("user", "s2", "third", "fourth"):
                if cur["pools"][_st2] in ("buy", "sell"):
                    continue
                _ldt = _LAST_IN_POOL.get((code, _st2))
                if not _ldt:
                    continue
                _n = sum(1 for d in _dts_all if _ldt < d <= (bar_dt or ""))
                if _n <= 3:
                    # ===== 出池原因（2026-11-26 补）=====
                    # 页面原先写死「已不满足条件、刚移出」，但出池有三种成因：
                    #   ① 条件不满足
                    #   ② **冷却期**（条件全满足，但距上次卖出不足 N 根）
                    #   ③ 建仓时机未到（进的是观察池，本不该在这里）
                    # 用户 2026-11-26 问「中际旭创条件都符合为啥不在池里」——
                    # 就是被 ② 拦的，而页面说是 ①，属误导。
                    # 判据：用**不带冷却**的 sig 重算。若它是 buy，说明条件本来就满足。
                    _why2, _cdl = "条件不满足", None
                    if _st2 == "user":
                        _bare = _BARE_SIG.get(code)     # 主循环里算好的，别在这里现算
                        if _bare == "buy":
                            _left = _CD_LEFT.get(code) or 0
                            if _left > 0:
                                _why2 = "冷却期"
                                _cdl = _left
                            else:
                                _why2 = "时机未到"
                    _ex[_st2] = {"bars": _n, "was": "buy",
                                 "why": _why2, "cd_left": _cdl}
            if _ex:
                cur["pool_exit"] = _ex
    # ⚠️ 数据不可信时**不能把信号状态写进快照**。
    # 2026-11-23 踩到：15:09 定稿轮用了旧缓存（stale=106 → not trusted），
    # 池子仍被更新成 20 只但不交易；15:10 用真实收盘数据重跑时 prev 已是 20 只
    # → 判定"无池子变化"→ 9 只本该买入的票永远补不上。
    # 与 T+1 同一类错误：**该做的动作没做，就必须把状态回退**，否则下一轮看不出差异。
    # 2026-12-28 修：回退池状态仅在「交易轮（allow_trade 为 True）」执行（保留原防漏单语义）；
    # 在只读刷新（allow_trade=False，如启动对齐/非交易时段刷新）时不回退到上一轮快照，
    # 使被旧预挂伪 bar 污染的 prev 快照能立即按清洗后的真实缓存恢复正确展示。
    if not trusted and prev and allow_trade is not False:
        for _c, _cur in pools.items():
            _old = prev.get(_c) or {}
            if _old.get("pools"):
                _cur["pools"] = dict(_old["pools"])
        log("   已把信号状态回退到上一轮（本轮数据不可信，避免漏单）")

    accs = {k: AC.init_if_needed(k, len(stocks)) for k in AC.ACCOUNTS}

    events = []
    t1_blocked: list[str] = []
    limit_blocked: list[str] = []
    entry_wait: list[str] = []        # 满足"在买入池"但未满足建仓时机的标的
    # 没有上一轮快照 → 无法判断「首次进入」，这一轮只建立快照、不交易。
    # 场景：全新部署，或 pools.json 曾被写坏（2026-11-20 就发生过 n=0）。
    # 不这么做的话，prev 为空会让所有 buy 信号都被当成"首次进入"→ 一次性乱建仓。
    if not prev:
        log(f"⚠ 没有上一轮池子快照，本轮只记录 {len(pools)} 只、不产生买卖"
            f"{'（疑似 pools.json 被清空）' if accs['user'].get('trades') else ''}")
    can_trade = bool(prev) and trusted and prev_trusted and allow_trade
    if allow_trade is False:
        log("⏸ 非交易时段：只更新数据与展示，不下单")
    for code, cur in (pools.items() if can_trade else []):
        old = prev.get(code, {}).get("pools", {})
        px = cur["price"]
        name = cur["name"]
        # 本标的的 ctx / i —— 由上一个循环按 code 显式带过来（见 _CTX_OF 的说明）
        _cv = _CTX_OF.get(code)
        if _cv is None:
            log(f"⚠ {name} 缺少上下文，本轮跳过交易（应不会发生，请查数据完整性）")
            continue
        ctx, i = _cv
        # 涨跌停：涨停买不进、跌停卖不出（与回测同一口径）。
        # ⚠️ 必须用 **cur 自己的** 涨跌停价（算信号时随标的存下的）。
        # 绝不能用 `ctx.get("lim_up")` —— 那个 ctx 是上一个循环的最后一只标的，
        # 用它会把所有票的涨跌停判断串成"最后一只票的价位"，见 cur 构造处的说明。
        _up = cur.get("lim_up")
        _dn = cur.get("lim_dn")
        blocked_buy = LIM.at_limit_up(px, _up)
        blocked_sell = LIM.at_limit_dn(px, _dn)
        cur["blocked_buy"] = blocked_buy      # 供后面的分批补仓复用

        # 🔴 收盘 bar（15:00）**只出信号、不成交**（2026-12-03 用户指定）
        #    14:30–15:00 这根 bar 只有 15:00 收完才完整，而 15:00 后连续竞价已结束
        #    —— 以它的收盘价成交实盘做不到。所以：
        #      · 池子/信号照常算（页面要显示「该卖了」）
        #      · 账本一律不动；次日首根 bar 按**那时的信号**重新判断
        #    ⚠️ 实盘原来只靠 `allow_trade = in_session()` 拦，而 `in_session()`
        #       在 15:00 那一刻仍为 True（时段是 9:25–11:32 / 12:57–15:02）
        #       → 15:00:04 那轮照样会下单。必须用 bar 时刻显式判断。
        NO_TRADE = str(bar_dt or "")[11:16] == "15:00"
        if NO_TRADE:
            HEALTH["note"] = "收盘 bar：只出信号不成交（次日按新信号重判）"

        # 欠着的卖单优先结清：跌停时挂起，一旦能卖立刻卖。
        # 必须显式记住，因为部分卖出信号是**一次性事件**（如 60min 由红转绿），
        # 被跌停挡过后不会自己再触发，不重试就会一直挂着该卖的仓位。
        if not blocked_sell and not NO_TRADE:
            for _k in AC.ACCOUNTS:
                _pos = accs[_k]["positions"].get(code)
                if _pos and _pos.get("sell_pending"):
                    # ⚠️ 补卖前必须确认「卖出理由是否还在」。
                    # 欠单可能挂了一整天，期间的信号早就变了（例如从 sell 转回 buy）。
                    # 不检查就会出现「同一根 bar 先卖后立刻买回」—— 白付一轮佣金+印花税。
                    # 2026-11-24 实测踩到：mine 的深南电路/利通电子各往返一次，共 89 元。
                    if _k in ("s2", "fourth"):
                        # s2 / fourth 持仓欠单用带成本的信号复核（s2 含 ATR 止损，fourth 含 8% 硬止损）
                        _pos_s2 = accs[_k]["positions"].get(code) or {}
                        if _k == "fourth":
                            _still_sell = (S.sig_fourth(ctx, i, cost=_pos_s2.get("cost")) == "sell")
                        else:
                            _still_sell = (S.sig_s2(ctx, i, cost=_pos_s2.get("cost"),
                                                    entry_atr=_pos_s2.get("entry_atr")) == "sell")
                    else:
                        _still_sell = (cur["pools"][_k] == "sell")
                    if not _still_sell:
                        _pos.pop("sell_pending", None)
                        events.append(f"{name} → {_k} 欠单取消（信号已不再卖出）")
                        continue
                    # ⚠️ sell 的签名是 (acc, code, price, ts, reason) —— **没有 name**。
                    # 多传 name 会让 price 位置收到字符串 → 佣金计算 `qty*price` 抛
                    # TypeError: can't multiply sequence by non-int of type 'float'。
                    # 这个 bug 只在「跌停打开补卖」这条路径触发（有欠卖单时才走到），
                    # 2026-11-24 盘中因昨天重建留下 3 只欠卖单才暴露出来。
                    # 文案用中性的「挂起卖单补卖」：这条路径不只"跌停打开"会走到
                    # （2026-11-26 修复涨跌停价串用 bug 后，5 只误判跌停的仓位
                    #   也是走这里补卖的，写"跌停打开"会误导溯源）。
                    _r = AC.sell(accs[_k], code, px, ts, "挂起卖单，补卖")
                    if isinstance(_r, dict) and _r.get("blocked") == "t1":
                        continue                      # T+1 仍锁，保持 pending
                    _pos.pop("sell_pending", None)
                    # ⚠️ 补卖也必须记冷却期，否则「刚补卖完就立刻买回」。
                    # 正常卖出路径（下面 strat 循环里）记了，这条漏了 ——
                    # 补卖也必须记冷却期（三个策略均统一记录）
                    _LAST_EXIT[(code, _k)] = bar_dt or ""
                    # 当天不再买回（见 _BLOCK_BUY 的说明）
                    _BLOCK_BUY[(code, _k)] = (ts or "")[:10]
                    events.append(f"{name} → {_k} 挂起卖单补卖")
        for strat, key in (("user", "user"), ("s2", "s2"), ("third", "third"), ("fourth", "fourth")):
            now_sig = cur["pools"][strat]
            _timing = S.entry_timing(strat)

            # ============ 买入 ============
            if now_sig == "buy":
                # ⚠️ 必须「每轮都尝试」，**不能**依赖"状态刚变化"（_first）。
                #
                # 2026-11-26 用户发现：策略2 的宁波东力一直在观察池、状态"待建仓"，
                # 但信号成立（连续 10 根）、未涨停、现金够、策略2 又没时机约束，
                # 就是买不进。日志里连一条记录都没有 —— 被静默跳过了。
                #
                # 根因：原先无时机策略写成 `elif not _first: continue`。
                #   11-25 15:13 收盘定稿时宁波东力首次进池 → _first=True，但那时
                #   can_trade=False，整个下单块根本没执行，**状态却已写成 buy**。
                #   次日开盘 old_sig==now_sig=='buy' → _first=False → 永远跳过。
                #   → **凡是收盘后/非交易时段首次进池的标的，次日都永远不会被买。**
                #
                # 修正：只要在买入池且未持仓，每轮都尝试。
                # 幂等性由 `if code in positions: continue` 保证（买过就不再买），
                # 所以不会重复建仓。这样也自然覆盖了"涨停打开后自动补买"。
                if code in accs[key]["positions"]:
                    continue                       # 已持仓 → 不重复买
                # 当天刚补卖过 → 不再买回（防"卖了立刻买回"白付费用，见 _BLOCK_BUY）
                if _BLOCK_BUY.get((code, strat)) == (ts or "")[:10]:
                    entry_wait.append(f"{name}({strat}:当日补卖过，不追买)")
                    continue
                # 同一根 bar 内刚卖过 → 不买回（回测口径：卖出那根 bar 不会再买）
                if bar_dt and _BLOCK_BUY_BAR.get((code, strat)) == bar_dt:
                    entry_wait.append(f"{name}({strat}:本bar已卖出，不买回)")
                    continue
                if blocked_buy:
                    # 涨停封板抢不到。不回退状态（回退会让页面在 buy/None 之间闪），
                    # 下一轮仍会进来重试 —— 涨停打开就能买。
                    limit_blocked.append(f"{name}({strat}涨停)")
                    continue
                # ---- 建仓时机三条件（只拦买入，卖出在下面独立处理）----
                _vwap = cur.get("vwap")          # 用本标的自己的（原因同上）
                _ok, _why = S.entry_ok(strat, bar_dt,
                                       cur.get("sig_bars", {}).get(strat),
                                       px, _vwap, now=ts)
                if not _ok:
                    # 不回退状态：pool 里保持真实 "buy"，避免页面显示错（明明在池里却显示空）
                    entry_wait.append(f"{name}({strat}:{_why})")
                    continue
                _tf = AC.tranche_frac(strat)
                amt = AC.AMOUNT * (1 - _tf) if _tf > 0 else None
                if NO_TRADE:
                    continue        # 收盘 bar 不建仓（次日按新信号重判）
                _eatr = ((ctx.get("m_atr") or [None] * len(ctx["m30"]))[i]
                         if strat == "s2" else None)
                AC.buy(accs[key], code, name, px, ts, f"{strat} 进买入池",
                       amount=amt, strategy=strat, entry_atr=_eatr)
                # 入场这根 bar 不计入「持续确认」→ 从下一根不同 bar 才开始计数，
                # 否则会少等一根（实测差一格：need=2 却只用 1 根就补满）
                _p = accs[key]["positions"].get(code)
                if _p and _p.get("pending"):
                    _p["pending"]["last_bar"] = bar_dt
                events.append(f"{name} → {strat} 买入池（买{'首批半仓' if amt else ''}）")
                continue

            # ============ 硬止损（2026-11-26 上线）============
            # ⚠️ 它是**独立于池子信号**的：即使 now_sig 仍是 buy/None，只要
            #   浮亏达到阈值就必须卖。所以放在 `if now_sig == "sell"` **之前**。
            #
            # 为什么需要：策略1 的卖出是 8 条件 AND，**不含任何亏损幅度判断** ——
            #   实测 382 笔里 ≤2 天持仓 115 笔（30%）、胜率 0%，坏单平均亏 −4.82%
            #   才被扫出。加一条独立价格线，让"买错"的仓位早点止血。
            #
            # 只作用于策略1（user）：实验结论仅覆盖它。策略2 自带
            #   ATR 风控与盈利保护，硬套 −3% 会打乱它自己的逻辑，未做验证不得启用。
            # 策略2 若要启用，必须先跑 test_whipsaw.py 的 mine 版本。
            #
            # ⚠️ T+1：当天买当天卖不掉，AC.sell 会返回 blocked=="t1"。
            #    这时**必须保持持仓**、下轮重试（不能 pop），否则仓位凭空消失。
            #    若一直 T+1 挡住，次日首轮会立刻卖（现价仍低于 −3% 线时）。
            _hs_pct = S.USER_HARD_STOP if strat == "user" else 0.0
            if _hs_pct > 0:
                _hp = accs[key]["positions"].get(code)
                _hcost = (_hp or {}).get("cost") or 0
                # ① 价格触发 → 只挂标记（不在这里卖，统一走 ②）
                if _hp and _hcost > 0 and px <= _hcost * (1 - _hs_pct):
                    # ⚠️ 用**独立标记** hs_pending，不能复用 sell_pending ——
                    #   下面的「欠单补卖」会在 `pools != sell` 时把 sell_pending
                    #   清掉（那是为"信号已反转、不该再卖"设计的）；而硬止损是
                    #   **价格**条件、与信号无关，共用标记会让止损单被静默取消。
                    _hp["hs_pending"] = True
                # ② 有标记就尝试卖（跌停 / T+1 挡住则保留标记，下轮重试）
                if _hp and _hp.get("hs_pending"):
                    if blocked_sell:
                        limit_blocked.append(f"{name}({strat}止损·跌停)")
                        continue
                    if NO_TRADE:
                        # 收盘 bar 不成交 → hs_pending 保留，次日首根重试
                        limit_blocked.append(f"{name}({strat}止损·收盘bar)")
                        continue
                    _hr = AC.sell(accs[key], code, px, ts,
                                  f"{strat} 硬止损 −{_hs_pct*100:.0f}%")
                    if isinstance(_hr, dict) and _hr.get("blocked") == "t1":
                        # T+1：当天买当天不能卖 → 保留标记，次日首轮补卖
                        t1_blocked.append(f"{name}({strat}止损)")
                        continue
                    _LAST_EXIT[(code, strat)] = bar_dt or ""
                    _BLOCK_BUY[(code, strat)] = (ts or "")[:10]
                    events.append(
                        f"{name} → {strat} 硬止损（亏 {(px/_hcost-1)*100:.2f}%）")
                    continue

            # ============ 卖出 ============
            # ⚠️ 卖出**不受建仓时机任何影响** —— 急跌必须能随时离场，等不到尾盘。
            # 2026-11-24 曾把时机判断写在分支最外层，导致 sell 被 continue 吞掉。
            #
            # ===== 持仓卖出用「带 cost」的信号（2026-12-01，方案 A）=====
            # 原先直接用池子状态 `now_sig == "sell"`，而池子状态来自

            # **完全跳过成本型风控**（止损 / 盈利保护）。
            #
            # 后果：策略2 的「盈利保护」是 2026-11-23 最重要的一次改进
            # （浮盈过 5% 后把出场从 30min 死叉放宽到 60min 死叉或 12% trail，
            #  实测收益 5.76% → 9.40%、盈利单最好 +48% → +110%），
            # 但它在实盘**从未生效** —— 只有回测（bt_tranche 传 cost）跑了它。
            #
            # 现在与 bt_tranche 完全对齐：
            #   · 持仓时 → 带成本口径（策略2 的 sig_s2 含 ATR 止损）
            #   · 空仓时 → 仍用池子状态（决定"能不能买"，不能被持仓风控污染，
            #     这是 2026-11-24 补仓那个 bug 的教训）
            #
            # ⚠️ 池子状态 `now_sig` 保持原样（不带 cost）：
            #   它决定页面「买入/卖出池」的展示，语义是"策略对这只票的看法"，
            #   不该因为持仓成本而改变。只有**实际下单**用带 cost 的口径。
            # 策略1/策略3 都是纯状态口径（无成本型风控）：状态 sell 即持仓卖出条件；
            # 策略3 的卖出侧 = 60min 绿柱或跌破 60min BOLL 中轨（与买入条件互斥）。
            if strat in ("s2", "fourth") and code in accs[key]["positions"]:
                # 策略2（ATR止损）/ 策略4（8%硬止损+双共振）持仓出场：带成本调持仓信号
                _ps2 = accs[key]["positions"][code]
                if strat == "fourth":
                    _sell_now = (S.sig_fourth(ctx, i, cost=_ps2.get("cost"),
                                              peak=_ps2.get("peak")) == "sell")
                else:
                    _sell_now = (S.sig_s2(ctx, i, cost=_ps2.get("cost"),
                                          peak=_ps2.get("peak"),
                                          entry_atr=_ps2.get("entry_atr")) == "sell")
            else:
                _sell_now = (now_sig == "sell")
            if _sell_now:
                # ⚠️ 同样**不能**依赖"刚进入卖出池"（原 `if not _first: continue`）。
                # 同一个 bug 的反面：若在**收盘后**首次进入卖出池，当晚状态写成 sell，
                # 次日 old_sig==now_sig=='sell' → _first=False → **永远不卖**。
                # 买入那侧只是错过机会，卖出那侧是"该止损却没止损"，风险更大。
                # 改成每轮检查：只要已持仓且信号是 sell 就卖。
                # 卖出后持仓消失 → 下轮 `code not in positions` 自动跳过，不会重复卖。
                if code not in accs[key]["positions"]:
                    continue        # 没持仓 → 无可卖，不记事件（否则清账首轮会刷上百条空卖）
                if blocked_sell:
                    # 跌停卖不出 → 标记待卖，任何一轮打开跌停就立刻卖。
                    # 不回退状态：页面显示「卖出信号」是对的（确实该卖、只是卖不出）。
                    accs[key]["positions"][code]["sell_pending"] = True
                    limit_blocked.append(f"{name}({strat}跌停)")
                    continue
                if NO_TRADE:
                    # 收盘 bar 不成交：挂成欠单，次日首根只要仍是 sell 就卖。
                    # ⚠️ 不挂 pending 的话，次日信号一变这笔该卖的仓位就永远漏掉。
                    accs[key]["positions"][code]["sell_pending"] = True
                    log(f"⏳ {name}（{strat}）收盘 bar 卖出信号 → 顺延到次日")
                    continue
                if strat == "s2":
                    _sreason = "s2 ATR止损/破位"
                elif strat == "fourth":
                    _psell = accs[key]["positions"].get(code) or {}
                    _sreason = S.fourth_exit_reason(ctx, i, _psell.get("cost"))
                else:
                    _sreason = f"{strat} 进卖出池"
                r = AC.sell(accs[key], code, px, ts, _sreason)
                if isinstance(r, dict) and r.get("blocked") == "t1":
                    # A 股 T+1：当天买的当天不能卖。
                    # 现在卖出是"每轮检查"，所以**不需要回退状态** ——
                    # 下一轮仍在卖出池、仍持仓 → 会再次尝试。状态保持 sell 也更准确
                    # （页面显示"卖出信号"是对的，只是被 T+1 锁住）。
                    t1_blocked.append(f"{name}({strat})")
                    continue
                _LAST_EXIT[(code, strat)] = bar_dt or ""
                # 同一根 bar 内不再买回（与回测口径对齐，见 _BLOCK_BUY_BAR 说明）
                if bar_dt:
                    _BLOCK_BUY_BAR[(code, strat)] = bar_dt
                events.append(f"{name} → {strat} 卖出池（卖）")


    _flush_cache()          # 轮末统一落盘（内存缓存 → 17MB 文件只写一次）

    # ---------- 分批建仓：推进第二批 ----------
    # 按策略各自判断：策略2 已关闭分批（见 account.TRANCHE2_FRAC_BY 的说明），
    # 它不会有 pending 标记，所以这里的循环对它是空转。
    if (can_trade and not NO_TRADE
            and any(AC.tranche_frac(x) > 0 for x in ("user", "s2", "third", "fourth"))):
        for code, cur in pools.items():
            _b2 = bool(cur.get("blocked_buy"))
            for strat, key in (("user", "user"), ("s2", "s2"), ("third", "third"), ("fourth", "fourth")):
                if code not in accs[key]["positions"]:
                    continue
                r = AC.step_tranche(accs[key], code, cur["price"], ts,
                                    bar_dt, cur["pools"][strat], can_buy=not _b2)
                if r:
                    events.append(f"{cur['name']} → {strat} 补仓至满仓")

    if entry_wait:
        log(f"⏳ 等待建仓时机（未买入）：{'、'.join(entry_wait[:8])}"
            f"{f' 等 {len(entry_wait)} 只' if len(entry_wait) > 8 else ''}")
    if limit_blocked:
        log(f"🔒 涨跌停无法成交（已挂起重试）：{'、'.join(limit_blocked)}")
    if t1_blocked:
        log(f"⏳ T+1 锁定（当天买入不可当天卖，下一轮自动重试）：{'、'.join(t1_blocked)}")
        HEALTH["note"] = f"{len(t1_blocked)} 只被 T+1 锁定，下一轮重试卖出"

    # ---------- 建仓时机判定（区分「买入池」与「观察池」）----------
    # 用户诉求（2026-11-25）：策略1 增加「观察池」，记录**已出现买入信号、
    # 但尚未满足 2 根确认 或 尚未到 14:00** 的标的，操作状态仍标「待建仓」。
    #
    # 为什么需要：买入池原来混装两种东西 ——
    #   「此刻就能买」和「有信号但在等时机」。用户看池子会以为前者，
    #   于是又出现「在买入池却不能买」的困惑（与 2026-11-24 VWAP 那次同类）。
    # 现在按 `S.entry_ok()` 切开：
    #   买入池 = 信号 + 时机全满足（下一次轮询就会下单）
    #   观察池 = 有信号但时机未到（附原因，让用户知道还要等什么）
    #
    # ⚠️ 只影响**展示**，不改交易逻辑 —— 下单处自己会再调一次 entry_ok。
    for code, cur in pools.items():
        _ent = {}
        for _st in ("user", "s2", "third", "fourth"):
            if cur["pools"][_st] != "buy":
                continue
            # vwap 传 None：ENTRY_TIMING 里已无 require_vwap（VWAP 移进 sig_user 了），
            # 所以这一项恒为「通过」。保留参数是为了以后若要把别的条件放回时机层。
            _ok2, _why2 = S.entry_ok(_st, bar_dt,
                                     (cur.get("sig_bars") or {}).get(_st),
                                     cur.get("price"), None, now=ts)
            _ent[_st] = {"ok": bool(_ok2), "why": _why2}
        if _ent:
            cur["entry"] = _ent

    # ---------- 当前操作 + 信号持续时长（展示用） ----------
    # 每只标的「该策略的最后一笔成交时间」：op 的**操作时间**就用它
    # （2026-12-03 用户要求「已建仓 / 已卖出下方加上具体的操作时间」）
    _last_tr = {}
    for _k in AC.ACCOUNTS:
        _strat_of = _k          # 账户 key 与策略名一致：user / s2 / third / fourth
        for _t in (accs[_k].get("trades") or []):
            _c = str(_t.get("code") or "")
            if _c:
                _last_tr[(_c, _strat_of)] = {
                    "ts": _t.get("ts"), "side": _t.get("side"),
                    "px": _t.get("price"), "qty": _t.get("qty"),
                    "pnl": _t.get("pnl")}

    def _cost_sig(code_: str, strat_: str) -> str | None:
        """带成本持仓信号（与持仓卖出判断同口径，用于 15:00 待卖标注复核）。"""
        _p = accs[strat_]["positions"].get(code_)
        _ci = _CTX_OF.get(code_)
        if not _p or not _ci:
            return None
        _c, _i = _ci
        try:
            if strat_ == "s2":
                return S.sig_s2(_c, _i, cost=_p.get("cost") or 0,
                                peak=_p.get("peak"), entry_atr=_p.get("entry_atr"))
            if strat_ == "fourth":
                return S.sig_fourth(_c, _i, cost=_p.get("cost") or 0)
            return "sell"
        except Exception:        # noqa: BLE001
            return "sell"

    for code, cur in pools.items():
        ops = {}
        op_ts = {}
        for strat, key in (("user", "user"), ("s2", "s2"), ("third", "third"), ("fourth", "fourth")):
            pos = accs[key]["positions"].get(code)
            sig = cur["pools"][strat]
            if pos:
                if pos.get("oneshot"):
                    ops[strat] = "一次性建仓"
                elif pos.get("hs_pending"):
                    # 硬止损欠单（跌停 / T+1 挡住）→ 与 sell_pending 一样属于"待卖出"，
                    # 但成因不同（价格而非信号）。页面上要能看出来，
                    # 否则用户会以为"明明亏了 5% 却不卖"（2026-11-26 上线硬止损）。
                    _t1h = (pos.get("entry_ts") or "")[:10] == bar_dt[:10]
                    ops[strat] = "止损待卖·T+1" if _t1h else "止损待卖"
                elif pos.get("sell_pending"):
                    # ⚠️ 必须在"已建仓"之前判断。
                    # 原先 pending 卖单的仓位仍显示「已建仓」→ 用户看到
                    # 「明明有卖出信号、状态却是已建仓」，会以为系统漏执行。
                    # 2026-11-26 用户提出「该卖的没卖」时正是被这个显示误导。
                    # 现在明确区分：能否当天卖（T+1）也标出来。
                    _t1 = (pos.get("entry_ts") or "")[:10] == bar_dt[:10]
                    if _t1:
                        ops[strat] = "待卖出·T+1"
                    elif str(bar_dt or "")[11:16] == "15:00":
                        # 收盘 bar 不成交（2026-12-03）→ 明确写「次日」
                        ops[strat] = "待卖出·次日"
                    else:
                        ops[strat] = "待卖出"
                elif pos.get("pending"):
                    ops[strat] = "待补仓"
                elif (str(bar_dt or "")[11:16] == "15:00" and sig == "sell"
                      and _cost_sig(code, strat) == "sell"):
                    # 收盘 bar 的卖出信号不成交（2026-12-03 规则）：
                    # 即使这一轮没走到挂单（例如非交易时段只算展示），
                    # 也要明确写「待卖出·次日」—— 否则显示「已建仓」，
                    # 用户看到「明明在卖出池却还说已建仓」会以为漏单。
                    # 🔴 2026-12-10 加条件「带成本信号也是 sell」：
                    #   否则一只被风控长期持有、根本不会卖的票，每天 15:00
                    #   都会被写成「待卖出·次日」，页面天天说"明天卖"却永远不卖
                    #   （胜宏科技 300476 实测）。
                    ops[strat] = "待卖出·次日"
                else:
                    ops[strat] = "已建仓"
            elif sig == "buy":
                # 区分「今天还会买」与「今天不买了」：
                #   窗口未到（如早盘 10:30）→ 待建仓（当天会买）
                #   窗口已过（如 15:00 才成立）→ 待明日建仓（当天不再买）
                # 原先一律叫「待建仓」，用户看到会以为"马上要买"，
                # 结果等到收盘也没买 → 以为系统坏了（2026-11-26 用户提问）。
                _t = S.entry_timing(strat) or {}
                _wins = _t.get("windows") or []
                _cur_hhmm = (bar_dt or "")[11:16]
                if _wins and _cur_hhmm and _cur_hhmm > _wins[0][1]:
                    ops[strat] = "待明日建仓"
                else:
                    ops[strat] = "待建仓"
            elif sig == "sell":
                # 卖出池但**没有持仓** → 无仓可卖，只有信号。
                # 🔴 2026-12-10 改：不再用「最后一笔是卖出」判「已卖出」。
                #   那个判据不看日期，一只 11-12 就清仓的票（浙江荣泰 603119）
                #   在今天发出新的卖出信号时会被写成「已卖出」，读起来像今天卖的。
                #   现在统一写「触发卖出信号」，真实清仓时刻由页面按
                #   `trades` 里**当天**那笔卖出单独显示（`sold_today`）。
                ops[strat] = "触发卖出信号"
                _lt = _last_tr.get((code, strat)) or {}
                if _lt.get("ts"):
                    op_ts[strat] = _lt.get("ts")
            else:
                ops[strat] = ""
            # 操作时间：
            #   · 「待卖出*」= 还没成交 → 显示**信号确认时刻**（bar 时刻），
            #     不能显示最近一次买入时间（那会被误读成"卖在这个价"）。
            #   · 其余（已建仓/已卖出/待建仓…）→ 最近一次成交时刻。
            if str(ops.get(strat) or "").startswith("待卖出"):
                op_ts[strat] = bar_dt
            elif strat not in op_ts:
                _lt2 = _last_tr.get((code, strat)) or {}
                if _lt2.get("ts"):
                    op_ts[strat] = _lt2.get("ts")
        # 「池里说卖、账本却还拿着」→ 用 veto 标出原因，否则用户会以为系统漏单。
        # 当前四策略口径（2026-12-28 起）：池子状态（pools[strat]）为方向信号；
        #   · user / third：持仓出场条件与池子卖出方向一致，池子 sell 即视为可卖（veto 置空）；
        #   · s2（策略2 防贴顶+ATR止损）：_cost_sig 用持仓 cost/peak/entry_atr 调 sig_s2
        #     持仓出场分支（含 ATR 自适应止损 + 破位卖出）复核，若持仓出场口径仍不成立则记入 veto。
        # 🔴 2026-12-10 改判据：不再看 `ops` 标签，直接比「带成本信号」。
        #   原判据 `ops in ("已建仓",…)` 会被 15:00 的「待卖出·次日」绕过 →
        #   胜宏科技被风控持有了两周，页面却一直显示"明天就卖"。
        veto = {}
        for strat in ("user", "s2", "third", "fourth"):
            _sig = cur["pools"].get(strat)
            if _sig != "sell":
                continue
            if not accs[strat]["positions"].get(code):
                continue          # 空仓 → 没有"该卖没卖"，不是否决
            if _cost_sig(code, strat) != "sell":
                veto[strat] = "池已卖出信号 · 成本型风控仍持有"
        cur["op"] = ops
        cur["op_ts"] = op_ts
        cur["veto"] = veto

    # 估值 + 落盘（非交易刷新按最后已收盘 bar 时间估值，同 ts 覆盖不新增周末净值点）
    _mark_ts = (str(bar_dt)[:16] if (not allow_trade and bar_dt) else ts)
    for k, acc in accs.items():
        AC.mark(acc, price_map, _mark_ts)
        AC.save(k, acc)

    payload = {
        "meta": {"updated": ts, "n": len(pools), "interval": INTERVAL,
                 # 信号**自身**的时刻（秒级）。页面原来只有「数据更新」（分钟级、
                 # 且刷新页面也会变），看不出信号是本轮算的还是上一轮的。
                 "sig_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 "next_at": _next_sig_at(),
                 # 🔴 「信号数据的时间 + 本周期到了没」——用户 2026-12-10 要求页面
                 #    明确区分「信号数据更新时间」与「页面刷新时间」，并能看出
                 #    当轮信号是否已更新。expect_bar 是本周期应到的 bar，
                 #    bar_ok = 实际 bar_dt 已达 expect_bar。
                 "expect_bar": _expected_bar(),
                 "bar_ok": None,          # 下面统一算（要看 bar_dt）
                 "retry": HEALTH.get("retry", 0),
                 "in_session": in_session(),
                 "session": CAL.session_state()[0],
                 "stale": stale_n, "aborted": HEALTH["aborted"],
                 "trusted": trusted, "coverage": round(coverage, 3),
                 "t1_blocked": len(t1_blocked), "bar_dt": bar_dt,
                 "live_bar": USE_LIVE_BAR,
                 "elapsed": round(time.time() - t0, 1)},
        "stocks": sorted(pools.values(),
                         key=lambda x: -(x.get("chg") or 0)),
        "events": events,
    }
    # 冷却期状态随快照落盘（按 code → {strat: bar_dt} 聚合，读起来直观）
    _le: dict[str, dict[str, str]] = {}
    for (_c, _st), _dt in _LAST_EXIT.items():
        if _dt:
            _le.setdefault(_c, {})[_st] = _dt
    payload["meta"]["last_exit"] = _le
    # 「最后在池」也落盘，重启后仍能标注「刚转弱」
    _lip = {f"{c}|{st}": dt for (c, st), dt in _LAST_IN_POOL.items() if dt}
    payload["meta"]["last_in_pool"] = _lip
    # 当日禁买也落盘（重启后仍需生效，否则重启就绕过了保护）
    payload["meta"]["block_buy"] = {f"{c}|{st}": d
                                    for (c, st), d in _BLOCK_BUY.items() if d}
    # bar_ok 必须在这里算：要拿 payload 里真正的 bar_dt 去比 expect_bar
    _exp = payload["meta"].get("expect_bar") or ""
    _bd = str(payload["meta"].get("bar_dt") or "")
    payload["meta"]["bar_ok"] = (not _exp) or (bool(_bd) and _bd[:16] >= _exp)
    POOLS.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    # 三大指数分时抓取已于 2026-12-02 移除 —— 首页不再展示指数图，
    # 这段只服务那个图、不参与任何信号计算，每轮白跑 3 次 HTTP。

    HEALTH["rounds"] += 1
    HEALTH["last_tick"] = time.time()

    if events:
        log("池子变化：" + "；".join(events))
    else:
        log(f"更新 {len(pools)} 只，无池子变化（{time.time()-t0:.0f}s）")

    if rebuild:
        rebuild_page()
    return {"ok": True, "n": len(pools), "events": events}


# 子进程建页在本机 daemon 里实测会以 rc=1 + 只有 "<no Python frame>" 的 stderr 直接死掉
# （2026-11-20 踩坑：涨跌修正已生效、pools.json 也更新了，但 index.html 停在旧版，
#  且日志一片正常 —— 因为原代码只看异常、不看 rc）。见 _USE_BUILD_SUBPROC。
# 2026-11-23：默认**就地渲染**。这台机器上子进程必然失败（下面注释记录的 rc=1 + 空堆栈，
# 每次都往日志刷十几行 Python 崩溃栈，重启一次刷一次）；就地渲染只要 ~40ms，完全够用。
# 代价：改了 build.py 需要重启服务才生效（本来数据/缓存改动也需要重启，可接受）。
# 若将来换到子进程可用的环境，把这里改回 True 即可。
_USE_BUILD_SUBPROC = False


def rebuild_page() -> None:
    """重建 index.html。

    优先用子进程跑 build.py（好处：改了 build.py 不必重启服务，下一轮就生效）。
    子进程一旦失败就永久切到「就地渲染」，不再每轮都白试一次。
    """
    global _USE_BUILD_SUBPROC
    if _USE_BUILD_SUBPROC:
        try:
            r = subprocess.run([sys.executable, str(HERE / "build.py")],
                               cwd=HERE, capture_output=True, timeout=120)
            if r.returncode == 0:
                return
            err = r.stderr.decode("utf-8", "replace").strip()
            log(f"⚠ 建页子进程失败 rc={r.returncode}：{err[-200:] or '无 stderr'}　→ 改用就地渲染")
        except Exception as e:                  # noqa: BLE001
            log(f"⚠ 建页子进程异常：{type(e).__name__} {e}　→ 改用就地渲染")
        _USE_BUILD_SUBPROC = False

    try:
        import build as B                        # 延迟导入：与 build.py 共用同一份渲染逻辑
        B.OUT.write_text(B.render(), encoding="utf-8")
    except Exception as e:                      # noqa: BLE001
        log(f"⚠ 页面重建失败（就地渲染）：{type(e).__name__} {e}")


# ---------------------------------------------------------------------------
# 守护进程
# ---------------------------------------------------------------------------
def _alive(pid: int) -> bool:
    # 跨平台：Windows 上 os.kill(pid, 0) 会真的杀进程，见 core/procs.py
    return procs.alive(pid)


def _write_pid(pid: int) -> None:
    PID.parent.mkdir(parents=True, exist_ok=True)
    PID.write_text(str(pid))


def _spawn() -> int | None:
    """起一个后台服务进程；已在跑返回 None（幂等）"""
    if PID.exists():
        try:
            if _alive(int(PID.read_text().strip())):
                return None
        except Exception:                       # noqa: BLE001
            pass
        PID.unlink(missing_ok=True)
    env = dict(os.environ)
    for k in ("PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME"):
        env.pop(k, None)
    p = subprocess.Popen(
        [sys.executable, str(HERE / "service.py"), "_loop"],
        cwd=str(HERE), env=env, start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _write_pid(p.pid)
    return p.pid


def start(force: bool = False) -> None:
    """启动追踪（单进程：一轮同时刷行情与算信号）"""
    if force:
        stop()

    # 启动前体检：代理端口若已失效，先明确告诉用户，免得"启动了但一直失败"
    ok_px, px_msg = net_check()
    if not ok_px:
        print(f"⚠ 出网体检：{px_msg}")
        print("  不建议现在启动 —— 建议先确认代理，或重启 WorkBuddy 后再启动。")
    else:
        print(f"出网体检：{px_msg}")

    pid = _spawn()
    print(f"追踪服务：{'已启动 pid=%d' % pid if pid else '已在运行'}"
          f"　{INTERVAL//60} 分钟/轮")
    _legacy_quote_kill()
    st = CAL.session_state()
    print(f"当前 {st[1]}"
          + ("" if st[0] == "open" else f"（待机中，下次开盘 {CAL.next_session_text()}）"))


def _legacy_quote_kill() -> None:
    """清掉 2026-12-04 之前拆分出来的行情进程（quote.pid）。

    旧版残留的行情进程会继续写 live.json / 重建页面，与新单进程抢同一份产物
    （页面上价格忽新忽旧、账本价与显示价打架），必须收掉。
    """
    legacy = DATA / "run" / "quote.pid"
    if not legacy.exists():
        return
    try:
        pid = int(legacy.read_text().strip())
        if _alive(pid):
            procs.terminate(pid)
            print(f"已停止遗留的行情服务 pid={pid}（双进程已合并）")
    except Exception:                           # noqa: BLE001
        pass
    legacy.unlink(missing_ok=True)


def _kill(label: str) -> None:
    if not PID.exists():
        print(f"{label}未运行")
        return
    try:
        pid = int(PID.read_text().strip())
    except Exception:                          # noqa: BLE001
        PID.unlink(missing_ok=True)
        return
    if not _alive(pid):
        PID.unlink(missing_ok=True)
        print(f"{label}已不在（清理残留 pid）")
        return
    procs.terminate(pid)
    for _ in range(50):                        # 最多等 5s
        if not _alive(pid):
            break
        time.sleep(0.1)
    if _alive(pid):
        procs.terminate(pid, force=True)
        print(f"{label}已强制结束 pid={pid}")
    else:
        print(f"{label}已停止 pid={pid}")
    PID.unlink(missing_ok=True)


def stop() -> None:
    """停止追踪"""
    _kill("追踪服务")
    _legacy_quote_kill()


def _remote_status() -> dict:
    """从守护进程的 HTTP 端点读真实状态（CLI 进程自己的 HEALTH 是空的）"""
    import urllib.request
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{HTTP_PORT}/status", timeout=3) as r:
            return json.loads(r.read().decode())
    except Exception:                           # noqa: BLE001
        return {}


def status() -> None:
    if not PID.exists():
        print("服务未运行（页面上的「立即刷新」不会生效）")
    else:
        pid = PID.read_text().strip()
        print(f"追踪服务：{'运行中' if _alive(int(pid)) else '进程已退出（pid 残留）'}"
              f" pid={pid}　{INTERVAL//60} 分钟/轮")
    _lv = load_live()
    if _lv:
        print(f"行情快照 {_lv.get('at')}　{len(_lv.get('quotes') or {})} 只")
    j = _remote_status()
    code, label = CAL.session_state()
    print(f"当前时段：{label}（{code}）"
          + ("" if code == "open" else f"　下次开盘 {CAL.next_session_text()}"))
    if j:
        lo, rounds = j.get("last_ok"), j.get("rounds", 0)
        if lo:
            try:
                mins = (j["now_ts"] - j["last_ok_ts"]) / 60
                print(f"健康：上次成功取数 {lo}（{mins:.0f} 分钟前）　累计 {rounds} 轮")
            except Exception:                   # noqa: BLE001
                print(f"健康：上次成功取数 {lo}　累计 {rounds} 轮")
        else:
            print(f"健康：尚未成功跑过一轮　累计 {rounds} 轮")
        if j.get("aborted"):
            print(f"  ⚠ 上一轮中止：{j['aborted']}")
        if j.get("stale"):
            print(f"  ⚠ 上一轮有 {j['stale']} 只用的旧 K 线缓存")
        if j.get("note"):
            print(f"  ⚠ {j['note']}")
    else:
        print("健康：读不到本地端点（进程可能已挂，建议 stop 后重新 start）")
    print(f"手动刷新端点 http://127.0.0.1:{HTTP_PORT}/refresh")
    if POOLS.exists():
        m = json.loads(POOLS.read_text(encoding="utf-8")).get("meta", {})
        print(f"页面数据时刻 {m.get('updated', '—')}　标的 {m.get('n')} 只")
        print(f"信号时刻 {m.get('sig_at', '—')}　依据 {m.get('bar_dt', '—')} 30min"
              f"　下一轮 {m.get('next_at') or '—'}")
    if LOG.exists():
        tail = LOG.read_text(encoding="utf-8").strip().splitlines()[-3:]
        for t in tail:
            print("  " + t)


_DETAIL_MOD = None


def _detail_data():
    """按路径加载共享详情数据模块（不 import 兄弟模块，避免同名模块撞车）。"""
    global _DETAIL_MOD
    if _DETAIL_MOD is None:
        import importlib.util
        p = ROOT / "stock-detail" / "detail_data.py"
        spec = importlib.util.spec_from_file_location("stock_detail_data", p)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _DETAIL_MOD = m
    return _DETAIL_MOD


# ---------------------------------------------------------------------------
# 手动刷新端点（页面上的「立即刷新」按钮调用）
# ---------------------------------------------------------------------------
def start_http() -> None:
    """本地 HTTP 端点：/refresh 立即跑一轮，/status 返回状态与健康信息"""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlparse

    class H(BaseHTTPRequestHandler):
        def _send(self, obj: dict, code: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_page(self, page: Path | None = None) -> None:
            """直接吐 index.html —— 让 http://127.0.0.1:8775/ 成为**实时**页面。
            2026-12-29：也用它吐 stock-detail/index.html（页面经 http://8775 打开时相对链接也能用）。"""
            try:
                body = (page or (HERE / "index.html")).read_bytes()
            except Exception as e:                # noqa: BLE001
                self._send({"ok": False, "err": f"读取页面失败：{e}"}, 500)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self) -> None:                 # noqa: N802
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()

        def do_GET(self) -> None:                     # noqa: N802
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                self._send_page()
            elif path.endswith("/stock-detail/index.html"):
                self._send_page(ROOT / "stock-detail" / "index.html")
            elif path == "/refresh":
                try:
                    # 🔴 三种情形必须分开（2026-12-11 修）：
                    #   ① 盘中          → 正常一轮（刷行情 + 算信号）
                    #   ② 盘后但**今天还没定稿** → 手动催一次定稿轮
                    #   ③ 盘后且今天已定稿       → 只重建页面，不发任何行情请求
                    # 旧实现把 ②③ 并成一条（`not need_finalize()`），于是 **15:03~15:10
                    # 这 7 分钟**（收盘后、`FINAL_AFTER=15:10` 前）点「立即刷新」
                    # 会掉进 ③：只重建页面、什么都不抓，用户看到「刷新了但没变」。
                    # 而这 7 分钟恰恰是页面显示「应到 15:00 那根还没到」的时段 ——
                    # 最需要手动催的时候按了没反应，是最容易让人以为服务坏了的地方。
                    # ⚠️ 定稿轮 `allow_trade = in_session() = False` → 不会误成交。
                    _tdy = datetime.now().strftime("%Y-%m-%d")
                    if FINAL_STATE["day"] is None:
                        _load_final_state()
                    if in_session():
                        r = round_once()      # 刷行情 + 算信号，与定时轮同一条路径
                    elif FINAL_STATE["day"] != _tdy:
                        # 盘后未定稿：手动催定稿。判据与主循环的定稿轮**完全一致**
                        # （两条都过才算成），否则只是抓到残片就标记定稿，
                        # 15:10 那轮就不会再来纠正了 —— 必须防这个。
                        r = signal_once(final=True)
                        _px_ok, _px_msg = _final_px_ok()
                        if r.get("ok") and _cur_bar_ready() and _px_ok:
                            _save_final_state(_tdy)
                            log(f"✅ 手动定稿完成（{_px_msg}）")
                        elif r.get("ok"):
                            log(f"⚠ 手动定稿未完成：{_px_msg}（不标记定稿，"
                                f"等 15:10 自动轮继续重试）")
                    else:
                        # 已收盘定稿：行情不会再变，只拿现有 pools.json 重建页面，
                        # **不发任何行情请求**（否则盘后每次手动刷新都会白打数据源）
                        rebuild_page()
                        r = {"ok": True, "offline": True}
                    self._send(r)
                    log("手动刷新" + ("" if r.get("ok") else f"失败：{r.get('err')}"))
                except Exception as e:                # noqa: BLE001
                    self._send({"ok": False, "err": f"{type(e).__name__}: {e}"}, 500)
            elif path == "/pools":
                # 2026-12-23：给根页「实时追踪」汇总 Tab 读现有 pools.json（只读，不触发轮询/交易）
                try:
                    _pd = json.loads(POOLS.read_text(encoding="utf-8")) if POOLS.exists() else {}
                except Exception:                     # noqa: BLE001
                    _pd = {}
                # 2026-12-23：对齐原页面「当前状态 / 今日操作」列，附带三本模拟仓账本（只读）
                try:
                    _pd = dict(_pd or {})
                    _ac = {}
                    for _k in AC.ACCOUNTS:
                        _f = DATA / f"account_{_k}.json"
                        if _f.exists():
                            _ac[_k] = json.loads(_f.read_text(encoding="utf-8"))
                    _pd["accounts"] = _ac
                except Exception:                     # noqa: BLE001
                    pass
                self._send(_pd)
            elif path == "/detail":
                # 2026-12-29：指标详情页数据（只读抓腾讯分时+日线，不触发轮询/调仓/交易）
                from urllib.parse import parse_qs
                _qs = parse_qs(urlparse(self.path).query)
                _code = (_qs.get("code") or [""])[0].strip()
                _force = (_qs.get("force") or ["0"])[0] in ("1", "true", "yes")
                _wl = {str(x.get("code")): x for x in FK.load_watchlist()}
                _info = _wl.get(_code)
                if not _info:
                    self._send({"ok": False, "err": f"未知标的：{_code}"}, 404)
                else:
                    try:
                        _dd = _detail_data()
                        _pl = _dd.get_detail(_code, _info.get("name") or _code,
                                             _info.get("kind") or "stock", "point", force=_force)
                        _pl["interval"] = INTERVAL
                        _pl["final_after"] = FINAL_AFTER.strftime("%H:%M")
                        _pl["next_refresh_ts"] = _dd.next_refresh_ms(
                            INTERVAL, BAR_SETTLE, (FINAL_AFTER.hour, FINAL_AFTER.minute),
                            CAL.is_trading_day, CAL.in_session, CAL.next_session_start)
                        self._send(_pl)
                    except Exception as e:        # noqa: BLE001
                        self._send({"ok": False, "err": f"{type(e).__name__}: {e}"}, 500)
            elif path == "/status":
                meta, built = {}, None
                if POOLS.exists():
                    meta = json.loads(POOLS.read_text(encoding="utf-8")).get("meta", {})
                if (HERE / "index.html").exists():     # 页面文件本身的写盘时刻
                    built = datetime.fromtimestamp(
                        (HERE / "index.html").stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                code, label = CAL.session_state()
                # 「行情新鲜度」看 live.json 的 at —— 合并后它和信号轮同轮写，
                # 所以 last_ok_ts 就等于「上一次成功跑完一轮的时刻」。
                _lv = load_live()                    # 跨日自动作废
                _lv_ts = live_at_ts(_lv)
                _ok_ts = _lv_ts or HEALTH["last_ok"]
                _net_ok = _lv.get("ok") if _lv else None
                if _net_ok is None:
                    _net_ok = _NET[0]
                _net_msg = (_lv.get("err") if _lv else "") or _NET[1]
                self._send({
                    "ok": True, "meta": meta, "interval": INTERVAL,
                    "in_session": in_session(), "session": code, "session_label": label,
                    "next_open": CAL.next_session_text(),
                    "page_built": built,
                    "last_ok": (datetime.fromtimestamp(_ok_ts).strftime("%Y-%m-%d %H:%M:%S")
                                if _ok_ts else None),
                    "last_ok_ts": _ok_ts, "now_ts": time.time(),
                    "live_at": _lv.get("at") if _lv else None,
                    "rounds": HEALTH["rounds"], "stale": HEALTH["stale"],
                    "aborted": HEALTH["aborted"], "note": HEALTH["note"],
                    "retry": HEALTH.get("retry", 0),
                    "expect_bar": _expected_bar(),
                    "bar_dt": meta.get("bar_dt"),
                    "bar_ok": meta.get("bar_ok"),
                    # 「今天收盘定稿了没」—— 页面上必须能区分这两件事（2026-12-11）：
                    #   · 盘中数据迟到（真的在补抓，`retry` 会涨）
                    #   · 收盘后等定稿窗口（15:00~15:10 服务**故意**什么都不做，
                    #     `retry` 恒为 0，`expect_bar` 却是 15:00 → 旧文案会误导成故障）
                    "final_day": FINAL_STATE["day"],
                    "final_after": FINAL_AFTER.strftime("%H:%M"),
                    "today": datetime.now().strftime("%Y-%m-%d"),
                    "stall_limit": HEALTH.get("stall_limit", STALL_LIMIT),
                    "pid_alive": True,
                    "net_ok": _net_ok, "net_msg": _net_msg,
                    "use_proxy": use_proxy(),
                    "started_ts": START_TS,
                    "uptime": round(time.time() - START_TS),
                })
            else:
                self._send({"ok": False, "err": "unknown path"}, 404)

        def log_message(self, *a) -> None:             # 静默，日志走自己的 log()
            pass

    try:
        srv = ThreadingHTTPServer(("127.0.0.1", HTTP_PORT), H)
    except OSError as e:
        log(f"⚠ 手动刷新端口 {HTTP_PORT} 不可用（{e}），按钮将无法生效")
        return
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    log(f"手动刷新端点已监听 http://127.0.0.1:{HTTP_PORT}/refresh")


# ---------------------------------------------------------------------------
# 主循环 + 看门狗
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 收盘定稿：15:00 之后必须再跑一轮，把当日数据"定死"
#
# 2026-11-23 事故：`AFTERNOON` 结束于 15:02，服务随即待机，于是最后一轮 K 线
# 是**收盘前**抓的（15:00 那根 bar 残缺：天孚通信缓存里 C=101.49，真实收盘 116.30），
# 而实时接口的现价是完整收盘价 → 两者混用，第④条（30m MA5≥MA20）全算错，
# 4 只本该入池的票（有研新材/天孚通信/胜宏科技/风华高科）全部漏掉。
# 新浪的 30min 数据在 15:05 之后才落定，所以定稿时间放在 15:10。
# ---------------------------------------------------------------------------
FINAL_AFTER = dtime(15, 10)
FINAL_FLAG = DATA / "run" / "finalized.json"      # 持久化：避免服务重启后又白跑一次 50s 定稿
FINAL_STATE: dict[str, str | None] = {"day": None}


def _load_final_state() -> None:
    try:
        FINAL_STATE["day"] = json.loads(FINAL_FLAG.read_text(encoding="utf-8")).get("day")
    except Exception:                       # noqa: BLE001
        FINAL_STATE["day"] = None


def _save_final_state(day: str) -> None:
    FINAL_STATE["day"] = day
    try:
        FINAL_FLAG.parent.mkdir(parents=True, exist_ok=True)
        FINAL_FLAG.write_text(json.dumps({"day": day}), encoding="utf-8")
    except Exception:                       # noqa: BLE001
        pass


def need_finalize(now: datetime | None = None) -> bool:
    """今天是否需要补一次收盘定稿轮"""
    now = now or datetime.now()
    if not CAL.is_trading_day(now):
        return False
    today = now.strftime("%Y-%m-%d")
    if FINAL_STATE["day"] is None:
        _load_final_state()
    if FINAL_STATE["day"] == today:
        return False
    return now.time() >= FINAL_AFTER


def _expected_bar(now: datetime | None = None) -> str:
    """此刻**应该**已经有哪根 30min bar（`YYYY-MM-DD HH:MM`），没有则返回 ""。

    与 `_cur_bar_ready()` 的分工：
      · `_cur_bar_ready()` 是**布尔判据**（要不要继续重试），内部用整点对齐；
      · 本函数是**给页面看的答案**（「本周期该到哪根」），必须避开午休/盘前那种
        「12:30 应该有 bar」的假期望 —— 否则页面会一整个午休都显示「未更新」。

    口径：取「结束时刻 + BAR_READY_DELAY 分钟已经过去」的最后一根。于是
      09:25 → ""（今天还没有 bar 该到，别报警）
      10:03 → 10:00
      12:57 → 11:30（不是 12:30 —— 那个时刻根本没有 bar）
      15:03 → 15:00
    """
    now = now or datetime.now()
    if not CAL.is_trading_day(now):
        return ""
    hhmm = now.strftime("%H:%M")
    last = ""
    for s in BAR_SLOTS:
        h, m = (int(x) for x in s.split(":"))
        ready_h, ready_m = h, m + BAR_READY_DELAY
        if ready_m >= 60:
            ready_h, ready_m = ready_h + 1, ready_m - 60
        if hhmm >= f"{ready_h:02d}:{ready_m:02d}":
            last = s
    return f"{now:%Y-%m-%d} {last}" if last else ""


def _bar_status() -> dict:
    """「新一轮的 bar 到了没」—— 给页面/S指标用的一组字段。

    用户 2026-12-10 的要求：页面必须能一眼看出**当轮信号是否已更新**，
    而且那个时刻必须是「信号数据的时间」，不是页面刷新时间。
    所以这里同时给：本周期应到的 bar（expect）、信号实际基于哪根（bar_dt）、
    这两者是否一致（ok）、本轮已重试几次（retry）。
    """
    now = datetime.now()
    expect = _expected_bar(now)
    try:
        meta = json.loads(POOLS.read_text(encoding="utf-8")).get("meta", {}) \
            if POOLS.exists() else {}
    except Exception:                            # noqa: BLE001
        meta = {}
    bar_dt = str(meta.get("bar_dt") or "")
    ok = (not expect) or (bool(bar_dt) and bar_dt[:16] >= expect)
    return {"expect_bar": expect, "bar_dt": bar_dt, "bar_ok": ok,
            "retry": HEALTH.get("retry", 0),
            "retry_gap": RETRY_GAP, "retry_max": RETRY_MAX}


def _final_px_ok(tol: float = 0.003) -> tuple[bool, str]:
    """**收盘定稿的收盘价对账**：15:00 那根 bar 的 close 必须等于当日收盘价。

    🔴 为什么必须有这道判据（2026-12-11 发现，差点让账本用错收盘价）：
       新浪会在 **14:30 刚过就返回一根标着 `15:00` 的残片**（只含 14:30~14:37
       那几分钟的成交）。`_cur_bar_ready()` 只比 `dt`，被它骗过 →
       「已就绪」立刻成立 → 定稿轮**重试 0 次就收工**。
       实测当日：新易盛 15:00 残片 close=185.02，真实收盘 180.00（**差 2.8%**）。
       15:10 那次侥幸重抓到的是完整 bar（31/31 与实时价一致），但**没有任何东西
       保证它完整** —— 数据源慢一天，账本就按残片结账。
       这与 2026-11-23 那次事故（天孚通信 C=101.49 vs 真实 116.30）是同一个坑，
       只是那次是「没跑定稿轮」，这次是「跑了但判据被残片骗过」。

    判据来源：**收盘后 bar.close 与实时价恒等**（两者都是当日收盘价）。
       实时价缺失（停牌/行情源故障）的那只跳过，不因此判失败 ——
       宁可漏检，不能用「拿不到价」把定稿永久卡死。

    ⚠️ 只在定稿轮调用（盘后）。盘中 bar.close ≠ 实时价是常态，不能搬去盘中。
    """
    expect = _expected_bar()
    if not expect:
        return True, ""
    # 价格来源优先级：**本轮刚抓的** > live.json
    # （定稿轮/手动催定稿都不写 live.json，见 `_LAST_PX` 处的说明）
    px_src: dict = {}
    if _LAST_PX and time.time() - _LAST_PX_TS < 300:
        px_src = dict(_LAST_PX)
    if not px_src:
        px_src = {c: (v or {}).get("price")
                  for c, v in (((load_live() or {}).get("quotes")) or {}).items()}
    if not px_src:
        return True, ""                 # 没有实时价可比 → 不拦
    cache = _read_cache()
    bad: list[str] = []
    checked = 0
    for code, c in cache.items():
        bars = (c or {}).get("bars") or []
        px = px_src.get(code)
        if not bars or not px or px <= 0:
            continue                    # 停牌 / 缺价 → 跳过
        last = bars[-1]
        if last["dt"][:16] < expect:
            bad.append(f"{code} 末根停在 {last['dt'][11:16]}")
            continue
        checked += 1
        dev = (last["close"] - px) / px
        if abs(dev) > tol:
            bad.append(f"{code} bar 收盘 {last['close']:.2f} vs 实时 {px:.2f} "
                       f"差 {dev * 100:+.2f}%")
    if bad:
        return False, f"{len(bad)} 只收盘价未对齐（{bad[0]}）"
    return True, f"{checked} 只已对齐"


def _cur_bar_ready() -> bool:
    """K 线缓存里是否已有「本周期刚收盘的那根 bar」。

    新浪的 30min bar 收盘后常要 **5~8 分钟**才出现在接口里（BAR_GRACE=180 只是
    "残片不再被改写"的门槛，不等于数据已生成）。实测 2026-12-08：14:30 收盘，
    14:33:17 抓不到、14:38 才有。所以整点+195s 那一轮可能扑空 → 需要补抓一次。

    🔴 两个 bug 已于 2026-12-09 修：
     ① **丢了日期**：原来取 `dt[11:16]`（"15:00"）跟 `want`（"11:00"）比字符串。
        `"15:00" >= "11:00"` 恒为 True → 只要缓存里有**昨日收盘 bar**，就判「已就绪」。
        实测 12-09 11:19：17 只末根是 12-08 15:00，全部被当成"本周期已到" → 永不补抓。
        改为比较**完整 dt**（含日期），昨日 bar 一律不算。
     ② **「任意一只」太宽松**：31 只里只要有 1 只到了新 bar 就算就绪，
        其余 30 只还停在上一根 → 信号用半新半旧的数据算。改为「过半就绪」才算。

    🔴 **已知局限（2026-12-11）：收盘后会误判就绪**。
       本函数只比 `dt`、不看数据完整性；而新浪在 14:30 刚过就给出标着 `15:00`
       的**残片**，收盘时 `slot=15:00`、`want="… 15:00"` → 残片 `dt` 恰好命中
       → 返回 True（实测 31/31 全命中，而那根只有正常 1/5 的成交量）。
       盘中不会踩到这一点（`want` 取的是「当前 slot」，残片的 `dt` 永远大于它）；
       只有收盘那一刻的 slot 会和残片撞上。
       **兜底在 `_final_px_ok()`**（比较 bar.close 与实时价）——定稿轮必须两个
       判据同时成立，别只信这一个。不要试图在这里加时间窗来修：`BAR_GRACE`
       只能排除「时间戳在未来」的残片，收盘时残片的时间戳已经合法了。
    """
    try:
        now = datetime.now()
        slot = now.replace(minute=(now.minute // (INTERVAL // 60)) * (INTERVAL // 60),
                           second=0, microsecond=0)
        want = slot.strftime("%Y-%m-%d %H:%M")     # 带日期，昨日 bar 不可能命中
        cache = _read_cache()
        tot = hit = 0
        for c in cache.values():
            bars = (c or {}).get("bars") or []
            if not bars:
                continue
            tot += 1
            _b_ts = _bar_end_ts(bars[-1].get("dt") or "")
            # 2026-12-28 修：不仅看最后一根 dt 标签 >= want，还要求这份缓存是在该 bar 收盘之后才抓取的
            # （09:26 抓回的缓存里不可能有 10:00 的真实收盘数据，哪怕预挂了 dt=10:00 标签）。
            _fetch_t = (c or {}).get("t")
            _fresh_fetch = (_fetch_t is None or _b_ts is None or _fetch_t >= _b_ts)
            if bars[-1]["dt"][:16] >= want and _fresh_fetch:
                hit += 1
        if not tot:
            return True
        return hit * 2 > tot            # 过半就绪
    except Exception:                           # noqa: BLE001
        return True                             # 出错就不补抓，避免死循环


def _sleep_wall(seconds: float) -> None:
    """按**墙上时钟**睡，分段检查。

    为什么要分段：机器休眠后 time.sleep 的剩余时长行为依赖 monotonic 时钟，
    醒来后可能还在睡（最长要等满一个 INTERVAL）。分段 + 比墙上时间，
    醒来后最多 20s 就会继续，不会"睡过头"。
    """
    end = time.time() + seconds
    while True:
        left = end - time.time()
        if left <= 0:
            return
        time.sleep(min(20.0, left))


def _restart_self(reason: str) -> None:
    log(f"♻ 自动重启进程：{reason}")
    try:
        sys.stdout.flush()
    except Exception:                           # noqa: BLE001
        pass
    os.execv(sys.executable, [sys.executable, str(HERE / "service.py"), "_loop"])


def watchdog() -> None:
    """盘中主循环停滞（休眠/网络卡死/线程挂了）→ 原地重启进程自愈。

    只在交易时段动手：收盘后本来就该安静，不能把"没在跑"误判成"卡死"。

    ⚠ 阈值必须跟着**当前阶段**走（HEALTH["stall_limit"]）：30 分钟一轮，
    睡眠期间 last_tick 本来就不动，用固定 15 分钟会把正常等待误判成卡死
    （2026-12-04 就是这么每小时误重启两次的）。
    """
    while True:
        time.sleep(30)
        try:
            gap = time.time() - HEALTH["last_tick"]
            lim = HEALTH.get("stall_limit") or STALL_LIMIT
            if in_session() and gap > lim:
                _restart_self(f"主循环 {gap/60:.0f} 分钟无进展（上限 {lim/60:.0f} 分钟）")
        except Exception as e:                  # noqa: BLE001
            log(f"⚠ 看门狗异常：{type(e).__name__} {e}")


def loop() -> None:
    """**追踪服务**：一轮 = 刷行情 + 算信号 → 调仓 → 落账本（30 分钟一轮）"""
    _write_pid(os.getpid())
    code, label = CAL.session_state()
    log(f"追踪服务启动（盘中每 {INTERVAL//60} 分钟一轮；当前 {label}；"
        f"非交易时段只待机） pid={os.getpid()}")
    start_http()
    # 启动对齐刷新（2026-12-27）：无论盘中或休市，启动即先做一次 allow_trade=False 的
    # 纯展示刷新，使 pools.json / index.html 立即对应当前策略代码与账本结构（user/s2/third），
    # 杜绝周末/盘前重启后仍展示含 mine/both 等旧键的历史快照。
    # 安全性：can_trade=False 时下单循环遍历空列表，不会产生任何买卖成交。
    try:
        log("启动对齐：执行一次只读刷新（allow_trade=False，不下单）……")
        r0 = poll_once(rebuild=True, final=False, allow_trade=False, net=False)
        log(f"启动对齐刷新完成：ok={r0.get('ok')}，标数={r0.get('n')}")
    except Exception as e:                  # noqa: BLE001
        log(f"⚠ 启动对齐刷新异常（忽略并继续主循环）：{type(e).__name__} {e}")
    threading.Thread(target=watchdog, daemon=True).start()
    while True:
        HEALTH["last_tick"] = time.time()
        HEALTH["stall_limit"] = STALL_LIMIT        # 执行阶段：900s 不动就算卡死
        if in_session():
            try:
                r = round_once()               # 刷行情 + 算信号（同一条路径）
                if not r.get("ok") and r.get("err") != "上一轮仍在进行中":
                    log(f"⚠ 本轮未完成：{r.get('err')}")
                # ===== 数据源延迟补抓（2026-12-10 按用户要求重写）=====
                # 旧实现：`if 未就绪 → 睡 120s → 重跑一次`。只补一次，若那时 bar
                # 还没生成，信号就要干等一整个 30 分钟周期。实测新浪 30min bar
                # 收盘后 5~8 分钟才出现在接口里，而本轮的整点+195s（3 分 15 秒）
                # 常常扑空 —— 换句话说旧实现几乎注定「补一次也补不到」。
                # 新实现：**每 60s 重试一次，直到本周期 bar 就绪**（上限 RETRY_MAX 次，
                # 且不越过下一个整点 —— 那是下一轮该跑的时刻，不能在这里抢跑）。
                # 每轮都要重算信号（round_once 是幂等的：它按当前缓存重算池子，
                # 已成交的不再成交），所以补抓轮不只是"补数据"，也会把信号推进。
                HEALTH["retry"] = 0
                tries = 0
                while in_session() and not _cur_bar_ready():
                    _next_slot = (math.floor(time.time() / INTERVAL) + 1) * INTERVAL
                    if tries >= RETRY_MAX:
                        log(f"⚠ 本周期 bar 重试 {tries} 次仍未生成，放弃，等下一整点"
                            f"（数据源可能异常，请留意）")
                        break
                    if time.time() + RETRY_GAP >= _next_slot + BAR_SETTLE:
                        # 再等下去就撞进下一轮的时段了 —— 让主循环去跑下一轮
                        break
                    tries += 1
                    HEALTH["retry"] = tries
                    _bs = _bar_status()
                    log(f"⏳ 信号数据未就绪：应到 {_bs['expect_bar'] or '—'}，"
                        f"缓存停在 {_bs['bar_dt'] or '—'}；"
                        f"{RETRY_GAP}s 后第 {tries}/{RETRY_MAX} 次重试")
                    HEALTH["stall_limit"] = RETRY_GAP + STALL_SLACK
                    _sleep_wall(RETRY_GAP)
                    if not in_session():
                        break
                    r2 = round_once()
                    if not r2.get("ok") and r2.get("err") != "上一轮仍在进行中":
                        log(f"⚠ 补抓轮未完成：{r2.get('err')}")
                    elif r2.get("ok") and _cur_bar_ready():
                        log(f"✓ 补抓完成（第 {tries} 次）：新 bar 已到，"
                            f"信号基于 {_expected_bar() or '—'}")
                        break
            except Exception as e:              # noqa: BLE001
                log(f"⚠ 轮询异常：{type(e).__name__} {e}")
            HEALTH["last_tick"] = time.time()
            # **对齐到 INTERVAL 整点**开始下一轮（而不是"跑完再等 1800s"）。
            # 旧写法 `INTERVAL - elapsed` 看着对，实测会累积漂移：一轮实际 3s
            # 但 elapsed 记成 2s（取整）→ 每轮少睡 1s，几分钟就漂成 :57、:54…
            # 改成 ceil(now/INTERVAL)*INTERVAL 后，每轮都落在整分钟，永不漂移；
            # 若某轮耗时超过 INTERVAL，ceil 自然跳到下个整分钟，也不会堆积。
            # 对齐到「整点 + BAR_SETTLE」而不是整点 —— 30min bar 在 :00/:30 收完，
            # 但新浪的 bar 要**约 180 秒后才定稿**（见 BAR_GRACE 的实测记录）。
            # 整点就跑的话会抓到残片、被 `_cut` 丢弃 → 信号只能等下一轮（整 30 分钟后）才更新。
            # 改成整点 + 195s 后：bar 已定稿，信号延迟从 30 分钟降到约 3 分钟。
            _next = (math.floor(time.time() / INTERVAL)) * INTERVAL + BAR_SETTLE
            if _next <= time.time():
                _next += INTERVAL
            _sleep = max(1.0, _next - time.time())
            HEALTH["stall_limit"] = _sleep + STALL_SLACK   # 等待阶段：睡完再宽限 10 分钟
            _sleep_wall(_sleep)
        else:
            # 收盘后补跑一次定稿轮（只跑一次/天），否则当日 K 线永远停在收盘前
            if need_finalize():
                today = datetime.now().strftime("%Y-%m-%d")
                try:
                    # 定稿轮同样要「等 15:00 那根 bar 真的生成」（2026-12-10）：
                    # 收盘后 15:00 的 bar 实测也要 5~8 分钟才在接口里出现，
                    # 只跑一次会拿到残片（日志里成片的「日线疑似盘中快照」就是它）。
                    tries = 0
                    while True:
                        r = signal_once(final=True)
                        # 「跑完了」≠「数据到了」。定稿轮（2026-12-11 起）要**两条同时成立**：
                        #   ① `_cur_bar_ready()`：15:00 那根已进缓存（防「压根没抓到」）；
                        #   ② `_final_px_ok()`：那根的 close 与实时价对齐（防「抓到的是残片」）。
                        # 只判 ① 会被提前出现的 `15:00` 残片骗过 → 实测重试 0 次就收工，
                        # 而残片 close 与真实收盘能差 2.8%（新易盛 185.02 vs 180.00）。
                        if r.get("ok"):
                            _px_ok, _px_msg = _final_px_ok()
                            if _cur_bar_ready() and _px_ok:
                                _save_final_state(today)
                                log(f"✅ {today} 收盘定稿完成（{r.get('n', 0)} 只，"
                                    f"重试 {tries} 次；{_px_msg}）")
                                break
                            _why = _px_msg if not _px_ok else "15:00 那根还没到"
                        else:
                            _why = r.get("err") or "本轮失败"
                        if tries >= RETRY_MAX:
                            log(f"⚠ 收盘定稿重试 {tries} 次仍未完成（{_why}），"
                                f"放弃，等人工处理")
                            break
                        tries += 1
                        HEALTH["retry"] = tries
                        _bs = _bar_status()
                        log(f"⏳ 收盘定稿未就绪：{_why}；应到 {_bs['expect_bar'] or '—'}，"
                            f"信号停在 {_bs['bar_dt'] or '—'}；"
                            f"{RETRY_GAP}s 后第 {tries}/{RETRY_MAX} 次重试")
                        HEALTH["stall_limit"] = RETRY_GAP + STALL_SLACK
                        _sleep_wall(RETRY_GAP)
                except Exception as e:          # noqa: BLE001
                    log(f"⚠ 收盘定稿异常：{type(e).__name__} {e}")
                HEALTH["retry"] = 0
            HEALTH["stall_limit"] = IDLE_CHECK + STALL_SLACK
            _sleep_wall(IDLE_CHECK)


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "start":
        start(force="--force" in sys.argv or "-f" in sys.argv)
    elif cmd == "stop":
        stop()
    elif cmd == "status":
        status()
    elif cmd == "once":
        print(json.dumps(round_once(), ensure_ascii=False))
    elif cmd == "_loop":
        loop()
    elif cmd == "signal-once":
        print(json.dumps(signal_once(), ensure_ascii=False))
    elif cmd == "quote-once":
        print(json.dumps(quote_once(), ensure_ascii=False))
    elif cmd == "restart":
        stop()
        time.sleep(0.5)
        start()
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
