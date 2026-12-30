#!/bin/sh
# point-track · 一键恢复（早盘发现断线时用）
#
# 场景：早上打开页面发现大盘图不动 / 买卖池不更新 / 服务挂了。
# 目标：一条命令在 1~2 分钟内恢复到可用状态，并明确告诉你"期间丢没丢东西"。
#
# 用法：
#   ./recover.sh              # 标准恢复：体检 → 清理残留 → 重启 → 跑一轮验证
#   ./recover.sh --check      # 只体检，不做任何改动（先看问题在哪）
#   ./recover.sh --no-guard   # 只起服务，不起看门狗
#   ./recover.sh --rebuild    # 恢复后重建账本（仅当确认账本被污染时用，会清空流水）
#
# ⚠️ 默认 **不碰账户**。账本是否需要重建，由本脚本的"分叉检测"提示，
#    由人决定加 --rebuild。自动回滚比漏交易危险得多。
set -e
cd "$(dirname "$0")"

. "$(dirname "$0")/../scripts/pyfind.sh"
PY=$(find_python) || {
  echo "找不到装了 requests 的 python3。" >&2
  echo "装依赖： python3 -m pip install -r requirements.txt" >&2
  exit 1
}


MODE="recover"
case "$1" in
  --check)   MODE="check" ;;
  --rebuild) MODE="rebuild" ;;
  --no-guard) MODE="noguard" ;;
esac

echo "=============================================================="
echo " point-track 一键恢复　模式=$MODE　$(date '+%Y-%m-%d %H:%M:%S')"
echo "=============================================================="

# ---------------- ① 体检 ----------------
"$PY" preflight.py || true

if [ "$MODE" = "check" ]; then
  echo
  echo "（--check 模式：以上仅为体检结果，未做任何改动）"
  echo "  确认要恢复请运行：./recover.sh"
  exit 0
fi

# ---------------- ② 清理残留 ----------------
echo
echo "② 清理并重启"
./track.sh stop >/dev/null 2>&1 || true
# quote.pid 是 2026-12-04 双进程合并前的遗留（现已单进程），start 时会自动收掉旧进程并清文件
rm -f data/run/service.pid data/run/quote.pid 2>/dev/null || true
echo "   已停止旧进程并清理 pid 残留"

# ---------------- ③ 启动 ----------------
if [ "$MODE" = "noguard" ]; then
  ./track.sh start --force 2>&1 | sed 's/^/   /'
else
  ./track.sh start --force 2>&1 | sed 's/^/   /'
fi

# ---------------- ④ 跑一轮验证 ----------------
echo
echo "④ 触发一轮并验证（最多等 150s）"
"$PY" - "$@" <<'PYEOF'
import json, sys, time, urllib.request
from pathlib import Path
D = Path("data")
def get(path, timeout=10):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:8775{path}", timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        return {"_err": f"{type(e).__name__}: {e}"}

# 等服务把端点起来
for _ in range(20):
    if "_err" not in get("/status", 3):
        break
    time.sleep(2)

before = get("/status", 5)
r0 = (before.get("rounds") or 0)
print(f"   端点已响应，当前累计 {r0} 轮 → 触发 /refresh")
get("/refresh", 180)          # 阻塞式跑完一轮
time.sleep(2)
after = get("/status", 5)

ok = False
for _ in range(30):           # 最多等 60s 让轮次计数 +1
    if (after.get("rounds") or 0) > r0:
        ok = True; break
    time.sleep(2)
    after = get("/status", 5)

print()
if ok:
    print("   ✅ 服务已恢复：本轮跑通，轮次 %s → %s" % (r0, after.get("rounds")))
else:
    print("   ⚠️ 服务起来了，但轮次未推进（可能仍在取数或被预算截断）")
    print("      建议看日志：tail -30 data/run/service.log")

for k, lab in (("bar_dt", "信号基准 bar"), ("note", "健康提示")):
    if after.get(k):
        print(f"   {lab}：{after[k]}")
PYEOF

# ---------------- ⑤ 分叉检测 ----------------
echo
echo "⑤ 分叉检测（实盘账本 vs 同口径重建，只读对比）"
"$PY" diverge_check.py || true

# ---------------- ⑥ 账本重建（仅显式要求）----------------
if [ "$MODE" = "rebuild" ]; then
  echo
  echo "⑥ 重建账本（--rebuild 已确认）"
  ./track.sh stop >/dev/null 2>&1 || true
  "$PY" rebuild_accounts.py 2>&1 | sed 's/^/   /'
  ./track.sh start --force 2>&1 | sed 's/^/   /'
  echo "   账本已重建，服务已重启"
fi

echo
echo "=============================================================="
echo " 恢复完成　$(date '+%H:%M:%S')"
echo " 后续：./track.sh status ｜ ./track.sh guard-status"
echo "=============================================================="
