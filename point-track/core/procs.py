#!/usr/bin/env python3
"""跨平台进程探活 / 终止（macOS · Linux · Windows）

🔴 **为什么需要这个文件**（2026-12-03，为「换电脑也能跑」而加）：

`os.kill(pid, 0)` 在 POSIX 上是「探活」，但 **Windows 上会真的把进程杀掉** ——
CPython 的 Windows 实现里，除了 `CTRL_C_EVENT` / `CTRL_BREAK_EVENT`，
其余任何 sig 值都走 `TerminateProcess(handle, sig)`。
也就是说在 Windows 上跑 `python service.py status`，会把正在跑的服务**直接终止**。
这条在 macOS 上永远测不出来，只能靠预先隔离。

用法（四个模块的 service.py 都只调这三个）：
    import procs
    procs.alive(pid)                # → bool
    procs.terminate(pid)            # 温和终止（POSIX: SIGTERM；Windows: TerminateProcess）
    procs.terminate(pid, force=True)# 强杀（POSIX: SIGKILL；Windows 同 TerminateProcess）

⚠️ 本文件在 t-track / daily-track / point-track 各有一份**内容相同**的副本
（与 `calendar_cn.py` 同一套约定：模块之间不互相 import，保持可独立拷走）。
改一处请同步三份；三份的 sha256 应当一致，可自查（`doctor.py` 也会校验）。
"""
from __future__ import annotations

import errno
import os
import subprocess
import sys

_IS_WIN = sys.platform.startswith("win")


# --------------------------------------------------------------------------- 探活
def _alive_posix(pid: int) -> bool:
    try:
        os.kill(pid, 0)                     # 只发信号 0 = 不投递，仅做权限/存在性检查
    except OSError as e:
        # EPERM：进程存在但属于别的用户 → 视为活着（我们只关心「有没有人在跑」）
        return e.errno == errno.EPERM
    except Exception:                        # noqa: BLE001
        return False
    return True


def _alive_win(pid: int) -> bool:
    """Windows：OpenProcess + WaitForSingleObject 判断，绝不调用 TerminateProcess"""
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
            return False                     # 打不开 = 不存在（或已退出）
        try:
            return k32.WaitForSingleObject(wintypes.HANDLE(h), 0) == WAIT_TIMEOUT
        finally:
            k32.CloseHandle(wintypes.HANDLE(h))
    except Exception:                        # noqa: BLE001
        # 兜底：用 tasklist（不依赖 ctypes 细节，慢但可靠）
        try:
            out = subprocess.run(["tasklist", "/FI", f"PID eq {int(pid)}", "/NH"],
                                 capture_output=True, text=True, timeout=10)
            return str(int(pid)) in (out.stdout or "")
        except Exception:                    # noqa: BLE001
            return False


def _reap_if_child(pid: int) -> None:
    """若这是自己的子进程，顺手回收。

    ⚠️ **僵尸进程的坑**（2026-12-03 实测）：子进程已退出但还没被 reap 时，
       `os.kill(pid, 0)` **仍然返回成功** → `stop` 之后 `status` 还说「运行中」、
       `wait_gone` 永远等不到。
       解法只用 `os.waitpid(WNOHANG)`（不依赖外部 `ps`，沙箱里 `ps` 是被禁的）：
       先尝试回收，回收成功说明它确实已经退出。
    """
    if _IS_WIN:
        return
    try:
        os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, OSError):
        pass                                    # 不是我的子进程 / 还没退 → 忽略


def alive(pid: int | str | None) -> bool:
    """进程是否**真的**还在跑（僵尸算已退出）。pid 非法/为 None/0 → False。"""
    try:
        p = int(pid)                          # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if p <= 0:
        return False
    if _IS_WIN:
        return _alive_win(p)
    if not _alive_posix(p):
        return False
    _reap_if_child(p)          # 若是自己的子进程且已退出 → 回收掉
    return _alive_posix(p)     # 回收之后再判一次：僵尸此时会返回 False


# --------------------------------------------------------------------------- 终止
def terminate(pid: int | str | None, force: bool = False) -> bool:
    """终止进程。成功/已不存在都返回 True（幂等）。"""
    try:
        p = int(pid)                          # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if p <= 0:
        return False
    if not alive(p):
        return True
    try:
        if _IS_WIN:
            # Windows：os.kill 的 sig 会被当成退出码交给 TerminateProcess，
            # force 与否没有区别（没有 SIGTERM 语义）。
            os.kill(p, 9)
            return wait_gone(p, 5.0)
        import signal
        os.kill(p, signal.SIGKILL if force else signal.SIGTERM)
        # 温和终止先等 3 秒；没走就强杀（服务的 stop 曾经"假成功"：
        # 发出 SIGTERM 就打印已停止，实际进程还在跑下一轮）
        if wait_gone(p, 3.0):
            return True
        os.kill(p, signal.SIGKILL)
        return wait_gone(p, 3.0)
    except ProcessLookupError:
        return True                           # 已经没了
    except Exception:                         # noqa: BLE001
        return False


def wait_gone(pid: int | str | None, timeout: float = 5.0) -> bool:
    """等进程退出（最多 timeout 秒，僵尸算已退出）。返回是否已退出。"""
    import time
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not alive(pid):
            return True
        time.sleep(0.15)
    return not alive(pid)
