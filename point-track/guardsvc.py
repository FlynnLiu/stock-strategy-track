#!/usr/bin/env python3
"""point-track · 外部看门狗（2026-11-30 新增）

## 为什么需要「外部」看门狗

`service.py` 里已经有一个 `watchdog()` 线程，但它救不了自己：

- 它是 **daemon 线程**，主进程被 SIGKILL / 被系统回收时，它随进程一起消失
- 它只能发现「主循环卡住」（`last_tick` 停滞），发现不了「进程不存在」

2026-11-27 与 11-30 两次事故都是**进程静默消失**：
日志最后一条正常，之后没有任何「服务已停止」记录 —— 说明是被 SIGKILL
（无法捕获、无法写日志）。而当时**没有任何外部机制把它拉起来**，
结果 11-30 整个早盘（09:30–10:32）没在跑，只能靠用户自己发现"图不动了"。

## 它做什么

每 `CHECK_SEC` 秒做三件事：

1. **进程存活**：读 `data/run/service.pid`，`kill -0` 探测
2. **端点健康**：HTTP 请求 `/status`，确认服务不是"活着但僵死"
3. 不健康 → 调 `track.sh start`（内部会处理残留 pid）

只在**交易时段**动手（`market_calendar.in_session`）：
- 盘后/周末服务本来就该安静，拉起它没有意义，还会干扰人工改代码
- 但**开盘前 `PREOPEN_MIN` 分钟**也要检查 —— 这正是用户踩坑的场景：
  周末挂掉后，周一开盘前没人拉起，开盘就漏。

## 与 `track.sh` 的关系

- `track.sh start` → 先起 service，再起本守护（`--detach` 后台化）
- `track.sh stop`  → 两者一起停（否则守护会立刻把服务拉回来，`stop` 失效）
- `track.sh guard-status` → 看守护是否在跑、最近几次动作

## 为什么不用 launchd

本机沙箱禁止 `launchctl load`（实测 `Input/output error`），
所以只能"进程级"守护 —— 它自己也可能被杀，故另配 `recover.sh` 与
WorkBuddy 定时任务作为二、三道保险。

用法：
    python guardsvc.py --detach    # 后台启动（track.sh 调这个）
    python guardsvc.py --once      # 只检查一次（调试 / 被 cron 调）
    python guardsvc.py --status    # 看运行状态
    python guardsvc.py --stop      # 停掉
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "core"))

import procs                                                # noqa: E402  （跨平台探活/终止）
import market_calendar as CAL                               # noqa: E402

RUN = HERE / "data" / "run"
SVC_PID = RUN / "service.pid"
GUARD_PID = RUN / "guard.pid"
GUARD_LOG = RUN / "guard.log"
GUARD_STATE = RUN / "guard_state.json"

CHECK_SEC = 60          # 检查间隔
PREOPEN_MIN = 20        # 开盘前多少分钟开始值守（9:10 起就检查）
HTTP_PORT = int(os.environ.get("PT_PORT", "8775"))
# 连续失败多少次才动手 —— 避免把"某一轮刚好在重启"误判成死
FAIL_BEFORE_ACT = 2
# 两次自动拉起的最小间隔（秒）：防止"拉起来就崩"死循环刷日志
RESTART_COOLDOWN = 300


def log(msg: str) -> None:
    RUN.mkdir(parents=True, exist_ok=True)
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    with open(GUARD_LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    print(line, flush=True)


def _pid_alive(pid: int) -> bool:
    """跨平台探活（Windows 上 os.kill(pid, 0) 会真的杀进程，见 core/procs.py）"""
    return procs.alive(pid)


def _read_pid(p: Path) -> int | None:
    try:
        return int(p.read_text().strip())
    except Exception:                                       # noqa: BLE001
        return None


def _http_ok(timeout: float = 5.0) -> bool:
    """端点是否响应 —— 用来区分"进程活着但僵死" """
    import urllib.request
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{HTTP_PORT}/status", timeout=timeout) as r:
            return r.status == 200
    except Exception:                                       # noqa: BLE001
        return False


def _should_watch(now: datetime | None = None) -> tuple[bool, str]:
    """是否该值守 → (bool, 原因)

    覆盖四种场景：
      ① 盘中（open）
      ② **午间休市**（lunch）—— 2026-11-30 补：午休挂掉后 13:00 开盘就没人跑，
         而用户很难在午休期间察觉。原先没覆盖，实测 kill 掉后守护不动。
      ③ 开盘前 PREOPEN_MIN 分钟（周末挂掉后，周一开盘前必须拉起来）
      ④ 收盘后 10 分钟内（补一次定稿轮的机会）

    不值守：15:10 之后到次日 09:10 —— 这是留给人工改代码/重建账本的窗口，
    守护此时插手会把 `track.sh stop` 变成"停不掉"。
    """
    now = now or datetime.now()
    if CAL.in_session(now):
        return True, "盘中"
    if CAL.session_state(now)[0] == "lunch":
        return True, "午间休市"
    # 开盘前窗口
    try:
        nxt = CAL.next_session_start(now)
        if nxt:
            delta = (nxt - now).total_seconds()
            if 0 < delta <= PREOPEN_MIN * 60:
                return True, f"开盘前 {int(delta/60)} 分钟"
    except Exception:                                       # noqa: BLE001
        pass
    # 收盘后 10 分钟
    hhmm = now.hour * 60 + now.minute
    if CAL.is_trading_day(now) and 15 * 60 <= hhmm <= 15 * 60 + 10:
        return True, "收盘后定稿窗口"
    return False, "非值守时段"


def _state() -> dict:
    try:
        return json.loads(GUARD_STATE.read_text(encoding="utf-8"))
    except Exception:                                       # noqa: BLE001
        return {}


def _save_state(d: dict) -> None:
    RUN.mkdir(parents=True, exist_ok=True)
    GUARD_STATE.write_text(json.dumps(d, ensure_ascii=False, indent=1),
                           encoding="utf-8")


def check_once(act: bool = True) -> dict:
    """检查一次 → 结果字典（act=False 只观测不动作，用于 --once 调试）"""
    svc_pid = _read_pid(SVC_PID)
    alive = bool(svc_pid and _pid_alive(svc_pid))
    http = _http_ok() if alive else False
    ok = alive and http

    st = _state()
    st["last_check"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    st["service_pid"] = svc_pid
    st["alive"] = alive
    st["http"] = http
    st["fail_streak"] = 0 if ok else int(st.get("fail_streak", 0)) + 1

    res = {"ok": ok, "alive": alive, "http": http, "pid": svc_pid,
           "streak": st["fail_streak"], "acted": False}

    if not ok and act and st["fail_streak"] >= FAIL_BEFORE_ACT:
        # 冷却：刚拉过就别马上再拉
        last = st.get("last_restart_ts", 0)
        if time.time() - last < RESTART_COOLDOWN:
            res["skipped"] = f"冷却中（{int(RESTART_COOLDOWN-(time.time()-last))}s）"
        else:
            why = "进程不存在" if not alive else "进程在但端点无响应"
            log(f"🔧 检测到服务异常（{why}，pid={svc_pid}，连续 {st['fail_streak']} 次）→ 拉起")
            try:
                # PT_FROM_GUARD=1 → track.sh 不会再去起第二个看门狗（防递归）
                _env = dict(os.environ, PT_FROM_GUARD="1")
                r = subprocess.run([str(HERE / "track.sh"), "start", "--force"],
                                   cwd=str(HERE), capture_output=True,
                                   text=True, timeout=180, env=_env)
                out = (r.stdout or "").strip().splitlines()
                log(f"   track.sh start → rc={r.returncode}　{out[-1] if out else ''}")
                res["acted"] = True
                st["last_restart_ts"] = time.time()
                st["last_restart_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                st["restarts"] = int(st.get("restarts", 0)) + 1
                st["fail_streak"] = 0
            except Exception as e:                          # noqa: BLE001
                log(f"   ✗ 拉起失败：{type(e).__name__}: {e}")
                res["error"] = str(e)

    _save_state(st)
    res["state"] = st
    return res


def loop() -> None:
    RUN.mkdir(parents=True, exist_ok=True)
    GUARD_PID.write_text(str(os.getpid()), encoding="utf-8")
    log(f"看门狗启动 pid={os.getpid()}（每 {CHECK_SEC}s 检查，"
        f"开盘前 {PREOPEN_MIN} 分钟起值守）")
    while True:
        try:
            watch, why = _should_watch()
            if watch:
                r = check_once(act=True)
                if not r["ok"] and not r.get("acted"):
                    log(f"⚠ 服务异常（{why}）：{json.dumps({k: r[k] for k in ('alive','http','streak')}, ensure_ascii=False)}")
            else:
                # 非值守时段只维护心跳，不做任何动作
                st = _state()
                st["last_idle"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                _save_state(st)
        except Exception as e:                              # noqa: BLE001
            log(f"⚠ 看门狗自身异常：{type(e).__name__}: {e}")
        time.sleep(CHECK_SEC)


def detach() -> None:
    """后台化：脱离当前会话，stdout 进日志"""
    if GUARD_PID.exists():
        old = _read_pid(GUARD_PID)
        if old and _pid_alive(old):
            print(f"看门狗已在运行 pid={old}")
            return
        GUARD_PID.unlink(missing_ok=True)
    RUN.mkdir(parents=True, exist_ok=True)
    p = subprocess.Popen(
        [sys.executable, str(HERE / "guardsvc.py"), "_loop"],
        cwd=str(HERE), start_new_session=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    GUARD_PID.write_text(str(p.pid), encoding="utf-8")
    print(f"看门狗已启动 pid={p.pid}")


def stop() -> None:
    pid = _read_pid(GUARD_PID)
    if not pid or not _pid_alive(pid):
        GUARD_PID.unlink(missing_ok=True)
        print("看门狗未运行")
        return
    try:
        procs.terminate(pid)
        for _ in range(20):
            if not _pid_alive(pid):
                break
            time.sleep(0.2)
        print(f"看门狗已停止 pid={pid}")
    except Exception as e:                                  # noqa: BLE001
        print(f"停止失败：{e}")
    GUARD_PID.unlink(missing_ok=True)


def status() -> None:
    pid = _read_pid(GUARD_PID)
    alive = bool(pid and _pid_alive(pid))
    print(f"看门狗：{'运行中 pid=%d' % pid if alive else '未运行'}")
    st = _state()
    if st:
        print(f"  最近检查 {st.get('last_check','—')}"
              f"｜服务 pid={st.get('service_pid')}"
              f"｜存活={st.get('alive')}｜端点={st.get('http')}")
        print(f"  累计自动拉起 {st.get('restarts', 0)} 次"
              f"｜上次 {st.get('last_restart_at','—')}")
    watch, why = _should_watch()
    print(f"  当前{'值守中' if watch else '不值守'}（{why}）")


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "--status"
    if cmd == "--detach":
        detach()
    elif cmd == "--stop":
        stop()
    elif cmd == "--status":
        status()
    elif cmd == "--once":
        r = check_once(act="--act" in sys.argv)
        print(json.dumps({k: v for k, v in r.items() if k != "state"},
                         ensure_ascii=False, indent=1))
    elif cmd == "_loop":
        loop()
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
