#!/usr/bin/env bash
# GeminiDock v2.3.0 终端快捷命令（兼容 Bash 3.2+ 与 zsh）
# 用法：在 ~/.zshrc 或 ~/.bashrc 中添加：
#   [ -f ~/.local/share/geminidock/scripts/shell-shortcuts.sh ] && source ~/.local/share/geminidock/scripts/shell-shortcuts.sh

_geminidock_bin() {
  if command -v geminidock >/dev/null 2>&1; then
    command -v geminidock
  elif [ -x "${HOME}/.local/bin/geminidock" ]; then
    printf '%s\n' "${HOME}/.local/bin/geminidock"
  else
    printf '%s\n' "${HOME}/.local/bin/gemini-app-run"
  fi
}

# 只读规划：gp "任务描述" [模型]
gp() {
  local bin prompt model dir
  bin="$(_geminidock_bin)"
  prompt="${1:-}"
  model="${2:-carbon}"
  dir="$(pwd)"
  if [ -z "${prompt}" ]; then
    echo "用法: gp \"规划目标\" [model，默认 carbon]"
    return 2
  fi
  "${bin}" --dir "${dir}" --mode plan --model "${model}" --task-root mount --no-reserve --brief-text "${prompt}"
}

# 只读审查：gr "审查目标" [模型]
gr() {
  local bin prompt model dir
  bin="$(_geminidock_bin)"
  prompt="${1:-}"
  model="${2:-carbon}"
  dir="$(pwd)"
  if [ -z "${prompt}" ]; then
    echo "用法: gr \"审查目标\" [model，默认 carbon]"
    return 2
  fi
  "${bin}" --dir "${dir}" --mode plan --model "${model}" --task-root mount --no-reserve --brief-text "请只读审查以下目标，最多列 3 个高置信度问题，每条附 文件路径:行号 与最小修复方案：${prompt}"
}

# 可写实现：gd "实现任务" [模型]
gd() {
  local bin prompt model dir
  bin="$(_geminidock_bin)"
  prompt="${1:-}"
  model="${2:-}"
  dir="$(pwd)"
  if [ -z "${prompt}" ]; then
    echo "用法: gd \"实现任务\" [可选 model]"
    return 2
  fi
  if [ -n "${model}" ]; then
    "${bin}" --dir "${dir}" --model "${model}" --task-root mount --no-reserve --brief-text "${prompt}"
  else
    "${bin}" --dir "${dir}" --task-root mount --no-reserve --brief-text "${prompt}"
  fi
}

# 查看状态：gs
gs() {
  local bin
  bin="$(_geminidock_bin)"
  "${bin}" pool-status
}

# 后台切模型：gmodel [carbon|neon|hydrogen]
gmodel() {
  local bin
  bin="$(_geminidock_bin)"
  if [ -n "${1:-}" ]; then
    "${bin}" set-model --model "${1}"
  else
    "${bin}" set-model
  fi
}
