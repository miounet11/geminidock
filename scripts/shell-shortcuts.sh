#!/usr/bin/env bash
# GeminiDock v3.3.0 终端快捷命令（兼容 Bash 3.2+ 与 zsh）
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
  model="${2:-strongest}"
  dir="$(pwd)"
  if [ -z "${prompt}" ]; then
    echo "用法: gp \"规划目标\" [model，默认 strongest]"
    return 2
  fi
  "${bin}" --dir "${dir}" --mode plan --model "${model}" --task-root mount --no-reserve --brief-text "${prompt}"
}

# 只读审查：gr "审查目标" [模型]
gr() {
  local bin prompt model dir
  bin="$(_geminidock_bin)"
  prompt="${1:-}"
  model="${2:-strongest}"
  dir="$(pwd)"
  if [ -z "${prompt}" ]; then
    echo "用法: gr \"审查目标\" [model，默认 strongest]"
    return 2
  fi
  "${bin}" --dir "${dir}" --mode plan --model "${model}" --task-root mount --no-reserve --brief-text "请只读审查以下目标，最多列 3 个高置信度问题，每条附 文件路径:行号 与最小修复方案：${prompt}"
}

# 联网深度调研：gweb "调研问题" [模型]
gweb() {
  local bin prompt model dir
  bin="$(_geminidock_bin)"
  prompt="${1:-}"
  model="${2:-strongest}"
  dir="$(pwd)"
  if [ -z "${prompt}" ]; then
    echo "用法: gweb \"调研问题\" [model，默认 strongest]"
    return 2
  fi
  "${bin}" --dir "${dir}" --mode plan --model "${model}" --task-root mount --no-reserve --brief-text "【联网调研】请使用内置 google:search 与 google:browse 检索最新一手官方文档，结论附真实来源 URL：${prompt}"
}

gresearch() {
  gweb "$@"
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

# 同会话追问：gf "追问内容" [conv_id]
gf() {
  local bin prompt cid dir
  bin="$(_geminidock_bin)"
  prompt="${1:-}"
  cid="${2:-}"
  dir="$(pwd)"
  if [ -z "${prompt}" ]; then
    echo "用法: gf \"追问内容\" [可选 conv_id，留空自动取当前目录最近一次会话]"
    return 2
  fi
  if [ -z "${cid}" ]; then
    cid="$(python3 - "${dir}" <<'PY'
import json, os, sys
from pathlib import Path
cur_dir = os.path.realpath(sys.argv[1])
tdir = Path(os.environ.get("GEMINI_APP_RUN_STATE_DIR", "/tmp/gemini-app-run-state")) / "tasks"
if not tdir.is_dir():
    sys.exit(0)
files = sorted(tdir.glob("*.json"), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
fallback = ""
for p in files[:60]:
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        continue
    c = str(d.get("conv_id") or "").strip()
    if not c:
        continue
    if not fallback:
        fallback = c
    pdir = str(d.get("dir") or "")
    if pdir and os.path.realpath(pdir) == cur_dir:
        print(c)
        sys.exit(0)
if fallback:
    print(fallback)
PY
)"
  fi
  if [ -z "${cid}" ]; then
    echo "未找到可追问的历史 conv_id，请先用 gp/gd 发起任务或显式传入 conv_id"
    return 2
  fi
  "${bin}" --dir "${dir}" --conv-id "${cid}" --task-root mount --no-reserve --brief-text "${prompt}"
}

# 等待多个任务完成：gw <task_id...>
gw() {
  local bin
  bin="$(_geminidock_bin)"
  if [ "$#" -eq 0 ]; then
    echo "用法: gw <task_id1> [task_id2 ...]"
    return 2
  fi
  "${bin}" wait "$@" --all --timeout 1800
}

# 一键多路 DAG 并发：gfleet <spec.json> [shared|cow]
gfleet() {
  local bin spec iso
  bin="$(_geminidock_bin)"
  spec="${1:-}"
  iso="${2:-}"
  if [ -z "${spec}" ]; then
    echo "用法: gfleet <fleet-spec.json> [shared|cow]"
    return 2
  fi
  if [ -n "${iso}" ]; then
    "${bin}" fleet --spec "${spec}" --isolation "${iso}"
  else
    "${bin}" fleet --spec "${spec}"
  fi
}

# 一键清理历史污染与自愈优化：gclean [--dry-run] [--deep] [--no-optimize]
gclean() {
  local bin
  bin="$(_geminidock_bin)"
  "${bin}" clean "$@"
}

# 一键自愈：gfix [父目录或 clean 参数]
gfix() {
  local bin
  bin="$(_geminidock_bin)"
  if [ "$#" -ge 1 ] && [ "${1#-}" = "${1}" ] && [ -d "${1}" ]; then
    local target_dir="${1}"
    shift
    "${bin}" clean --dir "${target_dir}" "$@"
  else
    "${bin}" clean "$@"
  fi
}

# 查看状态：gs
gs() {
  local bin
  bin="$(_geminidock_bin)"
  "${bin}" pool-status
}

# 一键迭代升级：gupgrade [--check]
gupgrade() {
  local bin
  bin="$(_geminidock_bin)"
  "${bin}" upgrade "$@"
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
