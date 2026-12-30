#!/bin/sh
# ============================================================================
# pyfind.sh · 「找一个装了依赖的 python3」的共用片段（被 source，不单独执行）
#
# 为什么需要：本机常见多个 python3（系统自带的没装 requests/pandas，
# Homebrew 的装了，pyenv/虚拟环境又可能是另一套）。直接写 `python3 service.py`
# 会在某些 shell 里解析到系统那个 → ModuleNotFoundError。
#
# 优先顺序（都可被环境变量覆盖）：
#   ① $STOCK_PY              手动指定，最高优先（换机/CI 时最省事）
#   ② PATH 里的 python3      正常装好依赖的情况走这条
#   ③ 常见 Homebrew / pyenv / venv 位置
#   ④ 模块内 .venv/bin/python3（如果按文档建了虚拟环境）
#
# 判定标准：能 `import $_need`（默认 requests，两个盘中追踪服务的底线依赖）。
# 策略追踪研究脚本若要 pandas/numpy/scipy，可先用 STOCK_PY 指定装有科学计算栈的解释器。
#
# 用法（在脚本里）：
#   . "$(dirname "$0")/../scripts/pyfind.sh"      # 或把本文件拷到模块目录
#   PY=$(find_python) || exit 1
# ============================================================================

find_python() {
  _need="${1:-requests}"

  _try() {
    # $1 = 解释器路径/命令名
    [ -n "$1" ] || return 1
    if command -v "$1" >/dev/null 2>&1; then
      if "$1" -c "import $_need" >/dev/null 2>&1; then
        command -v "$1"
        return 0
      fi
    fi
    return 1
  }

  # ① 显式指定
  if [ -n "${STOCK_PY:-}" ]; then
    if _try "$STOCK_PY"; then return 0; fi
    echo "⚠ STOCK_PY=$STOCK_PY 不可用或缺少 $_need" >&2
  fi

  # ② PATH
  if _try python3; then return 0; fi

  # ③④ 常见位置（含模块内 venv）
  for _p in \
    ./.venv/bin/python3 \
    "$(dirname "$0")/.venv/bin/python3" \
    /opt/homebrew/bin/python3 \
    /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 \
    /usr/local/bin/python3 \
    "$HOME/.pyenv/shims/python3" \
    /usr/bin/python3
  do
    if _try "$_p"; then return 0; fi
  done
  return 1
}
