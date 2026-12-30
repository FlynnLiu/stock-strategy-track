#!/bin/sh
# point-track · 启动追踪（一条命令完成：恢复 + 回溯）
#
# 场景：电脑休眠 / 跨周末后，服务断了。要的是**一条命令回到可用状态**，
# 并且把断线期间的行情补上、账本重放到最新 —— 而不是"起了个服务但账本是旧的"。
#
# 用法：
#   ./start_track.sh            # 完整：体检 → 补数据 → 回溯账本 → 起服务 → 验证
#   ./start_track.sh --quick    # 快速：只体检 + 起服务（不回溯，账本保持现状）
#   ./start_track.sh --no-rebuild  # 补数据但不动账本（想知道差异时用）
#
# ⚠️ 为什么默认要回溯：
#   断线期间（尤其周末）漏掉的 bar，如果只"起服务"，账本会停在断线那一刻，
#   之后新信号是叠加在旧状态上的 → 买卖点全错。回溯 = 从 START 重放到最新
#   已收盘 bar，让账本与规则重新对齐。
#
# ⚠️ 回溯会清空流水并归档旧账（data/archive/），这是**设计如此**：
#   模拟仓的价值在于"按规则应该是什么样"，而不是"我曾经记过什么"。
#   旧账有归档，随时可查。
set -e
cd "$(dirname "$0")"

. "$(dirname "$0")/../scripts/pyfind.sh"
PY=$(find_python) || {
  echo "找不到装了 requests 的 python3。" >&2
  echo "装依赖： python3 -m pip install -r requirements.txt" >&2
  exit 1
}


MODE="full"
case "$1" in
  --quick)      MODE="quick" ;;
  --no-rebuild) MODE="norebuild" ;;
esac

line() { printf '%s\n' "--------------------------------------------------------------"; }

echo "=============================================================="
echo " point-track 启动追踪　模式=$MODE"
echo " $(date '+%Y-%m-%d %H:%M:%S')　$(date '+%A')"
echo "=============================================================="

# ---------------- ① 体检 ----------------
echo
echo "① 体检（只读）"
"$PY" preflight.py || true

if [ "$MODE" = "quick" ]; then
  echo
  echo "② 快速模式：直接起服务（不补数据、不回溯）"
  ./track.sh start --force 2>&1 | sed 's/^/   /'
  line
  echo " 完成。账本未回溯 —— 若需要对齐，再跑：./start_track.sh"
  exit 0
fi

# ---------------- ② 停服务（回溯前必须停）----------------
echo
echo "② 停止服务（回溯前必须停，否则内存缓存会覆盖重建结果）"
./track.sh stop >/dev/null 2>&1 || true
sleep 1
echo "   已停止"

# ---------------- ③ 补数据 ----------------
echo
echo "③ 补齐行情（断线期间漏的 bar 在这一步补上，约 1~2 分钟）"
echo "   3.1 30min + 日线"
"$PY" get-data/fetch_kline.py 2>&1 | tail -6 | sed 's/^/   /'
echo "   3.2 60min（回测/校验共用，必须同步）"
"$PY" fetch_m60.py --all 2>&1 | tail -3 | sed 's/^/   /'

# ---------------- ④ 回溯账本 ----------------
if [ "$MODE" = "norebuild" ]; then
  echo
  echo "④ 跳过回溯（--no-rebuild）"
else
  echo
  echo "④ 回溯账本（从 2026-12-07 10:00 起重放 user/s2/third 三策略账，旧账本与流水自动移动归档至 data/archive/）"
  "$PY" rebuild_accounts.py 2>&1 | tail -14 | sed 's/^/   /'
fi

# ---------------- ⑤ 起服务 ----------------
echo
echo "⑤ 启动服务 + 看门狗"
./track.sh start --force 2>&1 | sed 's/^/   /'

# ---------------- ⑥ 验证 ----------------
echo
echo "⑥ 验证（触发一轮，确认真的跑通）"
"$PY" - <<'PYEOF'
import json, time, urllib.request
def get(path, timeout=10):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:8775{path}", timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        return {"_err": f"{type(e).__name__}"}

for _ in range(20):
    if "_err" not in get("/status", 3):
        break
    time.sleep(2)

b = get("/status", 5)
r0 = b.get("rounds") or 0
print(f"   端点已响应（累计 {r0} 轮）→ 触发一轮")
get("/refresh", 220)
ok = False
a = b
for _ in range(40):
    a = get("/status", 5)
    if (a.get("rounds") or 0) > r0:
        ok = True; break
    time.sleep(2)
print()
if ok:
    print(f"   ✅ 跑通：轮次 {r0} → {a.get('rounds')}")
else:
    print("   ⚠️ 轮次未推进（可能取数被预算截断），看：tail -20 data/run/service.log")
if a.get("bar_dt"):
    print(f"   信号基准 bar：{a['bar_dt']}")
if a.get("note"):
    print(f"   健康提示：{a['note']}")
PYEOF

# ---------------- ⑦ 分叉校验 ----------------
echo
echo "⑦ 账本与规则一致性（结构级对比，只读）"
"$PY" diverge_check.py || true

# ---------------- ⑧ 收尾 ----------------
echo
"$PY" check_consistency.py 2>&1 | tail -3 | sed 's/^/   /'

echo
echo "=============================================================="
echo " 启动追踪完成　$(date '+%H:%M:%S')"
echo " 页面：http://localhost:8775/"
echo " 状态：./track.sh status"
echo "=============================================================="
