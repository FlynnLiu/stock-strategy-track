#!/bin/sh
# point-track · 买卖追踪服务的启动封装
#
# 为什么需要它：本机可能有多个 python3（系统自带的通常没装 requests），
# 直接 python3 service.py start 会 ModuleNotFoundError。这里通过 scripts/pyfind.sh 自动择优。
#
# ⚠️ Windows 不能跑 .sh —— 直接用：python service.py start（看门狗 guardsvc 可省）
#
# 用法：
#   ./track.sh start        # 启动服务 + 外部看门狗（后台常驻，盘中自动轮询）
#   ./track.sh stop         # 停止服务 + 看门狗
#   ./track.sh restart      # 重启两者
#   ./track.sh status       # 看状态（时段 / 上次成功取数 / 最后一轮日志）
#   ./track.sh guard-status # 只看门狗状态（是否值守、自动拉起几次）
#   ./track.sh once         # 只跑一轮（调试）
#   ./recover.sh            # 一键恢复（早盘发现断线时用，见该脚本说明）
set -e
cd "$(dirname "$0")"

. "$(dirname "$0")/../scripts/pyfind.sh"
PY=$(find_python) || {
  echo "找不到装了 requests 的 python3。" >&2
  echo "装依赖： python3 -m pip install -r requirements.txt" >&2
  echo "已装好但不在 PATH： STOCK_PY=/path/to/python3 ./track.sh ..." >&2
  exit 1
}

# ===== 出网路径自动择优（2026-11-28）=====
# 直连与走代理的耗时可能差 10~200 倍（实测过一次 90s vs 0.6s，DNS 卡住）。
# 服务每只票都要请求一次报价，52 只票一轮 → 慢的路径会让单轮预算（120s）
# 只够处理 3 只，pools.json 长期残缺（页面几乎空白，且不报错）。
# 这里在启动时用一次真实请求测两条路，把结论交给 service。
# ⚠️ 只在 start/restart 时探测；已在跑的服务不受影响。
if [ -z "${PT_USE_PROXY:-}" ] && [ "$1" != "status" ] && [ "$1" != "stop" ]; then
  _pp=$("$PY" net_probe.py 2>/dev/null | tail -1)
  if [ "$_pp" = "1" ]; then
    export PT_USE_PROXY=1
    echo "出网：走本地代理（探测显示快于直连）"
  else
    export PT_USE_PROXY=0
  fi
fi

case "$1" in
  start)
    "$PY" service.py "$@"
    # 起点成功后拉起外部看门狗（除自己是被看门狗调起来的，防递归）
    if [ "${PT_FROM_GUARD:-0}" != "1" ]; then
      "$PY" guardsvc.py --detach
    fi
    ;;
  stop)
    # ⚠️ 必须先停看门狗，否则它会在 60s 内把服务又拉回来，`stop` 形同虚设
    "$PY" guardsvc.py --stop || true
    exec "$PY" service.py "$@"
    ;;
  guard-status)
    exec "$PY" guardsvc.py --status
    ;;
  *)
    exec "$PY" service.py "$@"
    ;;
esac
