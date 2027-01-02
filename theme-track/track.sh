#!/bin/sh
# theme-track · 实时信号与模拟仓后台定时调度封装（无 HTTP 端口，不影响 8777/8775）
#
# 用法：
#   ./track.sh start     # 后台启动定时调度（交易日 09:25 起每 30 分钟一档刷新正式信号并驱动模拟仓，收盘后不刷新）
#   ./track.sh stop      # 停止定时调度（只停 theme-track/rt_service.py）
#   ./track.sh restart   # 重启定时调度
#   ./track.sh status    # 查看运行状态、下一刷新时点、模拟仓概况
#   ./track.sh preview   # 立即刷新一次行情预览与模拟仓估值（不交易）
#   ./track.sh run-now   # 盘中未执行档位窗口内立即按正式信号执行一次；否则只刷新预览
set -e
cd "$(dirname "$0")"

. "$(dirname "$0")/../scripts/pyfind.sh"
PY=$(find_python) || {
  echo "找不到装了 requests 的 python3。可显式指定：STOCK_PY=/path/to/python3 ./track.sh ..." >&2
  exit 1
}

exec "$PY" rt_service.py "$@"
