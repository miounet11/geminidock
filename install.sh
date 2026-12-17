#!/usr/bin/env bash
set -euo pipefail

main() {
  local DRY_RUN=0
  local SKIP_CHECK=0
  local NO_COMPILE=0
  local FORCE_COMPILE=0
  local ADD_PATH=0
  local WITH_AGENTS=-1
  local REPAIR_MODE=0
  local NO_CLEAN=0
  local DEEP_CLEAN=0
  local NO_OPTIMIZE=0
  local INSTALL_DIR="${GEMINIDOCK_DIR:-${GEMINI_APP_KIT_DIR:-$HOME/.local/share/geminidock}}"
  local REPO_URL="${GEMINIDOCK_REPO_URL:-https://github.com/miounet11/geminidock.git}"
  local REPO_REF="${GEMINIDOCK_REF:-main}"

  usage() {
    cat <<'EOF'
用法 / Usage: bash install.sh [OPTIONS]
或远程一行安装:
  curl -fsSL https://raw.githubusercontent.com/miounet11/geminidock/main/install.sh | bash

将 GeminiDock 安装/升级到 ~/.local/share/geminidock，并创建 ~/.local/bin/geminidock 与 ~/.local/bin/gemini-app-run 软链。
运行前提：Apple Silicon Mac (arm64) + macOS 15 (Sequoia)+ + /Applications/Gemini.app，兼容系统自带 Python 3.9+。

选项 / Options:
  --dry-run        仅演练并打印将执行的操作，不写入磁盘、不触碰 Gemini.app
  --skip-check     安装结束后跳过 gemini-app-run check 自检
  --no-compile     即使检测到 swiftc 也跳过重编（仅限 arm64）
  --force-compile  即使 ax_helper.swift 未变更也强制重新编译 gemini-ax-helper
  --add-path       若 ~/.local/bin 不在 PATH 中，自动追加到当前 shell 配置文件
  --with-agents    安装后自动幂等运行 setup-agent.sh --agent all 同步宿主配置
  --no-agents      跳过自动同步宿主配置
  --repair         显式启用历史安装残留自愈修复（默认在真实安装/升级时自动执行）
  --no-clean       跳过安装/升级后自动运行 geminidock clean 清理历史污染与优化槽位
  --deep-clean     深度清理模式（同时清理白名单 .bak、旧安装备份并收紧任务保留期至 1 天）
  --no-optimize    清理历史污染但跳过自动切模型（strongest）与补建全新 turns=0 暖槽
  --repo <url>     自定义源码 Git 仓库地址（默认 https://github.com/miounet11/geminidock.git）
  --ref <ref>      自定义分支 / Tag / Commit（默认 main）
  --prefix <dir>   自定义安装目录（默认 ~/.local/share/geminidock）
  -h, --help       显示帮助
EOF
  }

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dry-run) DRY_RUN=1; shift ;;
      --skip-check) SKIP_CHECK=1; shift ;;
      --no-compile) NO_COMPILE=1; shift ;;
      --force-compile) FORCE_COMPILE=1; shift ;;
      --add-path) ADD_PATH=1; shift ;;
      --with-agents) WITH_AGENTS=1; shift ;;
      --no-agents) WITH_AGENTS=0; shift ;;
      --repair) REPAIR_MODE=1; shift ;;
      --no-clean) NO_CLEAN=1; shift ;;
      --deep-clean) DEEP_CLEAN=1; shift ;;
      --no-optimize) NO_OPTIMIZE=1; shift ;;
      --repo)
        if [[ $# -lt 2 ]]; then
          echo "错误：--repo 需要指定仓库地址" >&2
          exit 2
        fi
        REPO_URL="$2"
        shift 2
        ;;
      --ref)
        if [[ $# -lt 2 ]]; then
          echo "错误：--ref 需要指定分支或 Tag" >&2
          exit 2
        fi
        REPO_REF="$2"
        shift 2
        ;;
      --prefix)
        if [[ $# -lt 2 ]]; then
          echo "错误：--prefix 需要指定目录路径" >&2
          exit 2
        fi
        INSTALL_DIR="$2"
        shift 2
        ;;
      -h|--help) usage; exit 0 ;;
      *)
        echo "未知参数: $1（使用 --help 查看用法）" >&2
        exit 2
        ;;
    esac
  done

  # 0. 检测是否为远程管道模式（curl | bash），若是则自动同步源码到托管目录并接力执行
  local RAW_SELF="${BASH_SOURCE[0]:-}"
  local SCRIPT_DIR=""
  local IS_REMOTE_BOOTSTRAP=0
  if [[ -z "$RAW_SELF" || ! -f "$RAW_SELF" ]]; then
    IS_REMOTE_BOOTSTRAP=1
  else
    SCRIPT_DIR="$(cd "$(dirname "$RAW_SELF")" && pwd)"
    if [[ ! -f "$SCRIPT_DIR/gemini-app-run" || ! -f "$SCRIPT_DIR/geminidockd.py" ]]; then
      IS_REMOTE_BOOTSTRAP=1
    fi
  fi

  if [[ "$IS_REMOTE_BOOTSTRAP" -eq 1 ]]; then
    local MANAGED_SRC_DIR="${GEMINIDOCK_SRC_DIR:-$INSTALL_DIR/src}"
    if [[ "$DRY_RUN" -eq 1 ]]; then
      echo "[dry-run] 远程一键安装模式：将从 ${REPO_URL} (${REPO_REF}) 同步到 ${MANAGED_SRC_DIR} 并执行安装与宿主接入"
      exit 0
    fi
    echo "=== GeminiDock 远程一键安装/升级 (${REPO_REF}) ==="
    mkdir -p "$(dirname "$MANAGED_SRC_DIR")"
    local SYNC_OK=0
    if command -v git >/dev/null 2>&1; then
      if [[ -d "$MANAGED_SRC_DIR/.git" ]]; then
        echo "正在更新托管源码仓库: ${MANAGED_SRC_DIR}..."
        if git -C "$MANAGED_SRC_DIR" remote set-url origin "$REPO_URL" 2>/dev/null && \
           git -C "$MANAGED_SRC_DIR" fetch --tags --prune origin; then
          local TARGET_COMMIT=""
          TARGET_COMMIT="$(git -C "$MANAGED_SRC_DIR" rev-parse --verify "refs/remotes/origin/${REPO_REF}^{commit}" 2>/dev/null || \
                           git -C "$MANAGED_SRC_DIR" rev-parse --verify "${REPO_REF}^{commit}" 2>/dev/null || \
                           git -C "$MANAGED_SRC_DIR" rev-parse --verify "FETCH_HEAD^{commit}" 2>/dev/null || true)"
          if [[ -n "$TARGET_COMMIT" ]] && \
             git -C "$MANAGED_SRC_DIR" checkout --force "$TARGET_COMMIT" >/dev/null 2>&1 && \
             git -C "$MANAGED_SRC_DIR" clean -fd >/dev/null 2>&1; then
            SYNC_OK=1
          fi
        fi
      else
        echo "正在克隆官方源码到托管目录: ${MANAGED_SRC_DIR}..."
        rm -rf "$MANAGED_SRC_DIR"
        if git clone --depth 1 --branch "$REPO_REF" "$REPO_URL" "$MANAGED_SRC_DIR" >/dev/null 2>&1; then
          SYNC_OK=1
        else
          rm -rf "$MANAGED_SRC_DIR"
          if git clone "$REPO_URL" "$MANAGED_SRC_DIR" >/dev/null 2>&1 && \
             git -C "$MANAGED_SRC_DIR" checkout --force "$REPO_REF" >/dev/null 2>&1; then
            SYNC_OK=1
          fi
        fi
      fi
    fi

    if [[ "$SYNC_OK" -eq 0 ]]; then
      if [[ "$REPO_URL" =~ ^https://github\.com/([^/]+)/([^/]+?)(\.git)?/?$ ]]; then
        local GH_OWNER="${BASH_REMATCH[1]}"
        local GH_REPO="${BASH_REMATCH[2]}"
        local TAR_URL="https://github.com/${GH_OWNER}/${GH_REPO}/archive/${REPO_REF}.tar.gz"
        local TMP_TAR_DIR
        TMP_TAR_DIR="$(mktemp -d "${TMPDIR:-/tmp}/geminidock-bootstrap.XXXXXX")"
        echo "正在通过 GitHub Archive 下载源码 (${TAR_URL})..."
        if curl -fsSL "$TAR_URL" -o "$TMP_TAR_DIR/src.tar.gz" && \
           tar -xzf "$TMP_TAR_DIR/src.tar.gz" -C "$TMP_TAR_DIR"; then
          local EXTRACTED_DIR
          EXTRACTED_DIR="$(find "$TMP_TAR_DIR" -mindepth 1 -maxdepth 1 -type d | head -n 1 || true)"
          if [[ -n "$EXTRACTED_DIR" && -f "$EXTRACTED_DIR/install.sh" ]]; then
            rm -rf "$MANAGED_SRC_DIR"
            mv "$EXTRACTED_DIR" "$MANAGED_SRC_DIR"
            SYNC_OK=1
          fi
        fi
        rm -rf "$TMP_TAR_DIR"
      fi
    fi

    if [[ "$SYNC_OK" -ne 1 || ! -f "$MANAGED_SRC_DIR/install.sh" ]]; then
      echo "错误：无法从 ${REPO_URL} (${REPO_REF}) 获取 GeminiDock 源码。" >&2
      exit 1
    fi

    local FWD_ARGS=("--add-path" "--prefix" "$INSTALL_DIR" "--repo" "$REPO_URL" "--ref" "$REPO_REF")
    if [[ "$WITH_AGENTS" -eq 0 ]]; then
      FWD_ARGS+=("--no-agents")
    else
      FWD_ARGS+=("--with-agents")
    fi
    if [[ "$SKIP_CHECK" -eq 1 ]]; then FWD_ARGS+=("--skip-check"); fi
    if [[ "$NO_COMPILE" -eq 1 ]]; then FWD_ARGS+=("--no-compile"); fi
    if [[ "$FORCE_COMPILE" -eq 1 ]]; then FWD_ARGS+=("--force-compile"); fi
    if [[ "$REPAIR_MODE" -eq 1 ]]; then FWD_ARGS+=("--repair"); fi
    if [[ "$NO_CLEAN" -eq 1 ]]; then FWD_ARGS+=("--no-clean"); fi
    if [[ "$DEEP_CLEAN" -eq 1 ]]; then FWD_ARGS+=("--deep-clean"); fi
    if [[ "$NO_OPTIMIZE" -eq 1 ]]; then FWD_ARGS+=("--no-optimize"); fi
    exec env GEMINIDOCK_BOOTSTRAPPED=1 bash "$MANAGED_SRC_DIR/install.sh" ${FWD_ARGS[@]+"${FWD_ARGS[@]}"}
  fi

  local INSTALL_VERSION="3.3.1"
  if [[ -f "$SCRIPT_DIR/VERSION" ]]; then
    INSTALL_VERSION="$(tr -d ' \t\r\n' < "$SCRIPT_DIR/VERSION" 2>/dev/null || echo '3.3.1')"
  fi

  local BIN_DIR="$HOME/.local/bin"
  local BIN_LINK="$BIN_DIR/gemini-app-run"
  local DOCK_LINK="$BIN_DIR/geminidock"

  echo "=== GeminiDock v${INSTALL_VERSION} 安装/升级 ==="

  # 1. 系统与架构检查（macOS 15+ & Apple Silicon arm64，对齐官方 Gemini.app 最低要求）
  local OS_NAME ARCH_NAME MACOS_VER MACOS_MAJOR
  OS_NAME="$(uname -s)"
  ARCH_NAME="$(uname -m)"
  MACOS_VER="$(sw_vers -productVersion 2>/dev/null || echo 'unknown')"
  MACOS_MAJOR="${MACOS_VER%%.*}"

  if [[ "$OS_NAME" != "Darwin" ]]; then
    echo "错误：本工具仅支持 macOS（当前: ${OS_NAME}）" >&2
    exit 1
  fi
  if [[ "$ARCH_NAME" != "arm64" ]]; then
    if [[ "$DRY_RUN" -eq 1 ]]; then
      echo "[dry-run] 警告：检测到非 Apple Silicon 架构 (${ARCH_NAME})。官方 /Applications/Gemini.app 仅支持 Apple Silicon (M 系列芯片)，不支持 Intel Mac。"
    else
      echo "错误：检测到非 Apple Silicon 架构 (${ARCH_NAME})。" >&2
      echo "官方 /Applications/Gemini.app 仅支持 Apple Silicon (M1/M2/M3/M4+)，不支持 Intel x86 Mac。" >&2
      exit 1
    fi
  fi
  if [[ "$MACOS_MAJOR" =~ ^[0-9]+$ && "$MACOS_MAJOR" -lt 15 ]]; then
    if [[ "$DRY_RUN" -eq 1 ]]; then
      echo "[dry-run] 警告：当前 macOS ${MACOS_VER} 低于 15.0，官方 /Applications/Gemini.app 最低要求 macOS 15 (Sequoia)。"
    else
      echo "错误：当前 macOS 版本为 ${MACOS_VER}，官方 /Applications/Gemini.app 最低要求 macOS 15 (Sequoia) 及以上。" >&2
      exit 1
    fi
  fi
  echo "✓ 检测到 macOS ${MACOS_VER} (${ARCH_NAME})"

  if ! command -v python3 >/dev/null 2>&1; then
    echo "错误：未检测到 python3。请安装 Xcode Command Line Tools（xcode-select --install）或 Homebrew Python。" >&2
    exit 1
  fi
  local PY_VER
  PY_VER="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")' 2>/dev/null || echo 'unknown')"
  echo "✓ 检测到 Python ${PY_VER} ($(command -v python3))"

  if [[ ! -d "/Applications/Gemini.app" ]]; then
    if [[ "$DRY_RUN" -eq 1 ]]; then
      echo "[dry-run] 提示：未检测到 /Applications/Gemini.app（正式使用前请安装 Gemini 桌面版）。"
    else
      echo "错误：未找到 /Applications/Gemini.app，请先安装并登录 Gemini 桌面版。" >&2
      exit 1
    fi
  else
    local GEMINI_VER
    GEMINI_VER="$(defaults read /Applications/Gemini.app/Contents/Info.plist CFBundleShortVersionString 2>/dev/null || echo 'unknown')"
    echo "✓ 已检测到 /Applications/Gemini.app (v${GEMINI_VER})"
  fi

  # 2. 复制核心文件与脚本到 ${INSTALL_DIR}（含原地自检与 cmp -s 免无效覆盖）
  local FILES_TO_COPY=(
    "VERSION"
    "gemini-app-run"
    "ax_helper.swift"
    "run_status.py"
    "geminidockd.py"
    "fleet_engine.py"
    "acp_server.py"
    "mcp_server.py"
    "setup-mcp.sh"
    "install.sh"
    "uninstall.sh"
    "README.md"
    "README.en.md"
    "README.txt"
    "MAIN-USE.md"
    "AGENTS-snippet.md"
    "LICENSE"
  )

  local MCP_CHANGED=1
  local HELPER_SRC_CHANGED=1
  local STATE_DIR="${GEMINI_APP_RUN_STATE_DIR:-/tmp/gemini-app-run-state}"

  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将创建目录: $INSTALL_DIR 和 $BIN_DIR"
    echo "[dry-run] 将复制核心文件、skills/ 与 scripts/ 到: ${INSTALL_DIR}（mcp_server.py 与 ax_helper.swift 未变更时保留原时间戳）"
    echo "[dry-run] 将执行历史安装残留自愈修复（旧版守护进程 / 孤儿进程 / 错放 skill / 损坏 conv_pool.json）"
  else
    mkdir -p "$INSTALL_DIR" "$BIN_DIR"
    local REAL_SCRIPT_DIR REAL_INSTALL_DIR
    REAL_SCRIPT_DIR="$(cd "$SCRIPT_DIR" && pwd -P)"
    REAL_INSTALL_DIR="$(cd "$INSTALL_DIR" && pwd -P)"

    # 若旧版曾把整个 git 仓库错误克隆进 ${INSTALL_DIR}，安全迁出 .git
    if [[ "$REAL_SCRIPT_DIR" != "$REAL_INSTALL_DIR" && -d "$INSTALL_DIR/.git" ]]; then
      local LEGACY_GIT_BAK
      LEGACY_GIT_BAK="$INSTALL_DIR/.git.legacy.bak.$(date +%Y%m%d%H%M%S)"
      mv "$INSTALL_DIR/.git" "$LEGACY_GIT_BAK"
      echo "✓ 已修复历史错误：将误置于安装目录内的 .git 备份迁至 ${LEGACY_GIT_BAK}"
    fi

    # 优雅停止旧版 geminidockd 并清理残留状态/孤儿进程
    if [[ -S "$STATE_DIR/daemon.sock" ]]; then
      python3 - "$STATE_DIR/daemon.sock" <<'PY' >/dev/null 2>&1 || true
import json, socket, sys
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
    s.settimeout(2.0)
    s.connect(sys.argv[1])
    s.sendall((json.dumps({"id": 1, "method": "shutdown", "params": {}}) + "\n").encode())
    s.recv(4096)
PY
    fi
    if [[ -f "$STATE_DIR/daemon.pid" ]]; then
      local OLD_DPID
      OLD_DPID="$(cat "$STATE_DIR/daemon.pid" 2>/dev/null || true)"
      if [[ -n "$OLD_DPID" ]]; then
        local WAIT_I=0
        while kill -0 "$OLD_DPID" 2>/dev/null && [[ "$WAIT_I" -lt 25 ]]; do
          sleep 0.1
          WAIT_I=$((WAIT_I + 1))
        done
        if kill -0 "$OLD_DPID" 2>/dev/null; then
          kill "$OLD_DPID" 2>/dev/null || true
          sleep 0.2
        fi
      fi
    fi
    # 兜底清理绑定同一 STATE_DIR 的滞留守护进程、已不存在临时目录的泄漏测试守护进程及真正的孤儿（PPID=1）进程（绝不误杀宿主应用挂载中的 mcp_server.py）
    python3 - "$STATE_DIR" "$INSTALL_DIR" <<'PY' >/dev/null 2>&1 || true
import os, re, signal, subprocess, sys
state_dir = sys.argv[1]
install_dir = sys.argv[2]
p = subprocess.run(["ps", "-eo", "pid=,ppid=,args="], capture_output=True, text=True, timeout=5)
leaked_daemon_pids = set()
rows = []
for ln in p.stdout.splitlines():
    parts = ln.strip().split(None, 2)
    if len(parts) < 3:
        continue
    try:
        pid = int(parts[0])
        ppid = int(parts[1])
    except ValueError:
        continue
    args = parts[2]
    if pid == os.getpid():
        continue
    rows.append((pid, ppid, args))
    if "geminidockd.py" in args:
        if state_dir in args:
            leaked_daemon_pids.add(pid)
        else:
            m = re.search(r"--state-dir\s+(\S+)", args)
            if m and not os.path.isdir(m.group(1)):
                leaked_daemon_pids.add(pid)

for pid, ppid, args in rows:
    kill_it = False
    if pid in leaked_daemon_pids:
        kill_it = True
    elif "gemini-ax-helper serve" in args and (ppid in leaked_daemon_pids or (ppid == 1 and not os.path.exists(args.split()[0])) or (ppid == 1 and f"{install_dir}/gemini-ax-helper serve" in args)):
        kill_it = True
    elif ppid == 1 and f"{install_dir}/mcp_server.py" in args:
        kill_it = True
    if kill_it:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
PY
    rm -f "$STATE_DIR/daemon.sock" "$STATE_DIR/daemon.pid"

    # 修复损坏的 conv_pool.json（保留有效 JSON，仅在无法解析时备份重置）
    if [[ -f "$STATE_DIR/conv_pool.json" ]]; then
      python3 - "$STATE_DIR/conv_pool.json" <<'PY' || true
import json, shutil, sys, time
from pathlib import Path
p = Path(sys.argv[1])
try:
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("not dict")
except Exception:
    bak = p.with_name(f"conv_pool.json.corrupt.{int(time.time())}")
    shutil.copy2(p, bak)
    p.write_text("{}\n", encoding="utf-8")
    print(f"✓ 检测到损坏的 conv_pool.json，已备份到 {bak.name} 并自动重置")
PY
    fi

    # 清理历史错放的 ~/.gemini/config/skills/gemini-app（防 Gemini.app 误读套娃）
    if [[ -e "$HOME/.gemini/config/skills/gemini-app" || -L "$HOME/.gemini/config/skills/gemini-app" ]]; then
      rm -rf "$HOME/.gemini/config/skills/gemini-app"
      echo "✓ 已清理历史错放目录 ~/.gemini/config/skills/gemini-app"
    fi

    if [[ -d "$HOME/.local/share/gemini-app-kit" && "$INSTALL_DIR" != "$HOME/.local/share/gemini-app-kit" ]]; then
      echo "提示：检测到旧版安装目录 ~/.local/share/gemini-app-kit（已切换为 ~/.local/share/geminidock，如不再需要可自行删除）。"
    fi

    if [[ "$REAL_SCRIPT_DIR" == "$REAL_INSTALL_DIR" ]]; then
      MCP_CHANGED=0
      HELPER_SRC_CHANGED=0
      echo "✓ 检测到在安装目录原地执行，跳过自我覆盖并保留现有 skills/scripts/templates"
    else
      if [[ -f "$INSTALL_DIR/mcp_server.py" ]] && cmp -s "$SCRIPT_DIR/mcp_server.py" "$INSTALL_DIR/mcp_server.py"; then
        MCP_CHANGED=0
      fi
      if [[ -f "$INSTALL_DIR/ax_helper.swift" ]] && cmp -s "$SCRIPT_DIR/ax_helper.swift" "$INSTALL_DIR/ax_helper.swift"; then
        HELPER_SRC_CHANGED=0
      fi
      for f in "${FILES_TO_COPY[@]}"; do
        if [[ -e "$SCRIPT_DIR/$f" ]]; then
          if [[ "$f" == "mcp_server.py" && "$MCP_CHANGED" -eq 0 ]]; then
            continue
          fi
          if [[ "$f" == "ax_helper.swift" && "$HELPER_SRC_CHANGED" -eq 0 ]]; then
            continue
          fi
          cp -f "$SCRIPT_DIR/$f" "$INSTALL_DIR/$f"
        fi
      done
      rm -rf "$INSTALL_DIR/__pycache__"
      for d in skills scripts templates examples docs; do
        if [[ -d "$SCRIPT_DIR/$d" ]]; then
          rm -rf "$INSTALL_DIR/$d"
          cp -R "$SCRIPT_DIR/$d" "$INSTALL_DIR/$d"
        fi
      done
    fi

    chmod +x "$INSTALL_DIR/gemini-app-run"
    [[ -f "$INSTALL_DIR/geminidockd.py" ]] && chmod +x "$INSTALL_DIR/geminidockd.py"
    [[ -f "$INSTALL_DIR/acp_server.py" ]] && chmod +x "$INSTALL_DIR/acp_server.py"
    [[ -f "$INSTALL_DIR/setup-mcp.sh" ]] && chmod +x "$INSTALL_DIR/setup-mcp.sh"
    [[ -f "$INSTALL_DIR/install.sh" ]] && chmod +x "$INSTALL_DIR/install.sh"
    [[ -f "$INSTALL_DIR/uninstall.sh" ]] && chmod +x "$INSTALL_DIR/uninstall.sh"
    [[ -f "$INSTALL_DIR/mcp_server.py" ]] && chmod +x "$INSTALL_DIR/mcp_server.py"
    if [[ -d "$INSTALL_DIR/scripts" ]]; then
      chmod +x "$INSTALL_DIR/scripts/"*.sh 2>/dev/null || true
    fi
  fi

  # 3. 编译或智能复用 gemini-ax-helper（源码未变且签名正常时跳过重编，保留 macOS TCC 权限）
  local HAS_SWIFTC=0
  if command -v swiftc >/dev/null 2>&1; then
    HAS_SWIFTC=1
  fi

  if [[ "$ARCH_NAME" != "arm64" && "$NO_COMPILE" -eq 1 ]]; then
    echo "警告：非 arm64 架构 ($ARCH_NAME) 不兼容包内预编译二进制，自动忽略 --no-compile。" >&2
    NO_COMPILE=0
  fi

  local CAN_REUSE_HELPER=0
  if [[ "$DRY_RUN" -eq 0 && "$FORCE_COMPILE" -eq 0 && "$HELPER_SRC_CHANGED" -eq 0 && -x "$INSTALL_DIR/gemini-ax-helper" ]]; then
    local CUR_ARCHS
    CUR_ARCHS="$(lipo -archs "$INSTALL_DIR/gemini-ax-helper" 2>/dev/null || echo '')"
    if [[ "$CUR_ARCHS" == *"$ARCH_NAME"* ]] && ! xattr -p com.apple.quarantine "$INSTALL_DIR/gemini-ax-helper" >/dev/null 2>&1; then
      CAN_REUSE_HELPER=1
    fi
  fi

  if [[ "$CAN_REUSE_HELPER" -eq 1 ]]; then
    echo "✓ ax_helper.swift 未变更，复用现有本机编译的 gemini-ax-helper (${ARCH_NAME})（保留 macOS 辅助功能签名，免重授 TCC）"
  elif [[ "$HAS_SWIFTC" -eq 1 && "$NO_COMPILE" -eq 0 ]]; then
    if [[ "$DRY_RUN" -eq 1 ]]; then
      echo "[dry-run] 检测到 swiftc，将从 ax_helper.swift 为 $ARCH_NAME 干净编译 $INSTALL_DIR/gemini-ax-helper（无隔离标记）"
    else
      echo "检测到 swiftc，正在为 ${ARCH_NAME} 从源码编译 gemini-ax-helper..."
      local TMP_HELPER="$INSTALL_DIR/.gemini-ax-helper.tmp.$$"
      rm -f "$TMP_HELPER"
      swiftc -O -framework Cocoa -framework ApplicationServices \
        "$INSTALL_DIR/ax_helper.swift" -o "$TMP_HELPER"
      chmod +x "$TMP_HELPER"
      rm -f "$INSTALL_DIR/gemini-ax-helper"
      mv -f "$TMP_HELPER" "$INSTALL_DIR/gemini-ax-helper"
      echo "✓ gemini-ax-helper (${ARCH_NAME}) 编译完成（本机干净构建，无 Gatekeeper 拦截）"
    fi
  else
    if [[ "$ARCH_NAME" != "arm64" ]]; then
      if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "[dry-run] 警告：Intel Mac ($ARCH_NAME) 必须安装 Xcode Command Line Tools (xcode-select --install) 才能编译 gemini-ax-helper。"
      else
        echo "错误：当前为 Intel Mac ($ARCH_NAME)，未检测到 swiftc，无法使用 arm64 预编译二进制。" >&2
        echo "请先运行：xcode-select --install，安装完成后重新运行 bash install.sh。" >&2
        exit 1
      fi
    else
      if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "[dry-run] 未检测到 swiftc，将复用包内预编译的 arm64 gemini-ax-helper"
      else
        if [[ ! -f "$SCRIPT_DIR/gemini-ax-helper" ]]; then
          echo "错误：未检测到 swiftc 且目录中不存在预编译 gemini-ax-helper。请运行 xcode-select --install 后重试。" >&2
          exit 1
        fi
        rm -f "$INSTALL_DIR/gemini-ax-helper"
        cp "$SCRIPT_DIR/gemini-ax-helper" "$INSTALL_DIR/gemini-ax-helper"
        chmod +x "$INSTALL_DIR/gemini-ax-helper"
        xattr -d com.apple.quarantine "$INSTALL_DIR/gemini-ax-helper" >/dev/null 2>&1 || true
        echo "未检测到 swiftc，已复用包内预编译的 gemini-ax-helper (arm64)"
        if xattr -p com.apple.quarantine "$INSTALL_DIR/gemini-ax-helper" >/dev/null 2>&1; then
          echo "提示：检测到预编译二进制带有 macOS 下载隔离标记（可能弹出「Apple 无法验证」拦截）。"
          echo "      推荐安装 Xcode Command Line Tools（xcode-select --install）后重新运行 bash install.sh 本机编译。"
        fi
      fi
    fi
  fi

  # 4. 创建软链 ~/.local/bin/* 并检测 PATH
  detect_shell_rc() {
    local sh_name
    sh_name="$(basename "${SHELL:-/bin/zsh}")"
    case "$sh_name" in
      zsh) echo "$HOME/.zshrc" ;;
      bash)
        if [[ -f "$HOME/.bash_profile" ]]; then
          echo "$HOME/.bash_profile"
        else
          echo "$HOME/.bashrc"
        fi
        ;;
      fish) echo "$HOME/.config/fish/config.fish" ;;
      *) echo "$HOME/.profile" ;;
    esac
  }

  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将创建软链: $DOCK_LINK 与 $BIN_LINK -> $INSTALL_DIR/gemini-app-run"
    echo "[dry-run] 验证命令行入口: $SCRIPT_DIR/gemini-app-run --help"
    "$SCRIPT_DIR/gemini-app-run" --help >/dev/null
    echo "✓ [dry-run] gemini-app-run --help 正常"
  else
    ln -sf "$INSTALL_DIR/gemini-app-run" "$BIN_LINK"
    ln -sf "$INSTALL_DIR/gemini-app-run" "$DOCK_LINK"
    [[ -f "$INSTALL_DIR/acp_server.py" ]] && ln -sf "$INSTALL_DIR/acp_server.py" "$BIN_DIR/geminidock-acp"
    [[ -f "$INSTALL_DIR/geminidockd.py" ]] && ln -sf "$INSTALL_DIR/geminidockd.py" "$BIN_DIR/geminidockd"
    echo "✓ 已安装命令软链: $DOCK_LINK, $BIN_LINK, $BIN_DIR/geminidock-acp, $BIN_DIR/geminidockd"
    if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
      local SHELL_RC SH_NAME PATH_LINE
      SHELL_RC="$(detect_shell_rc)"
      SH_NAME="$(basename "${SHELL:-/bin/zsh}")"
      if [[ "$SH_NAME" == "fish" ]]; then
        PATH_LINE='fish_add_path $HOME/.local/bin'
      else
        PATH_LINE='export PATH="$HOME/.local/bin:$PATH"'
      fi
      if [[ "$ADD_PATH" -eq 1 ]]; then
        mkdir -p "$(dirname "$SHELL_RC")"
        if ! grep -Fq "$BIN_DIR" "$SHELL_RC" 2>/dev/null && ! grep -Fq '.local/bin' "$SHELL_RC" 2>/dev/null; then
          printf '\n# GeminiDock\n%s\n' "$PATH_LINE" >> "$SHELL_RC"
          echo "✓ 已将 ~/.local/bin 写入 ${SHELL_RC}（重启终端或执行 source ${SHELL_RC} 生效）"
        fi
      else
        echo ""
        echo "提示：${BIN_DIR} 当前不在 PATH 中，请将下面这行加入 ${SHELL_RC}（或加 --add-path 重跑）："
        echo "  $PATH_LINE"
      fi
    fi

    # 写入安装元信息，供 geminidock version / upgrade / doctor 追踪来源
    python3 - "$INSTALL_DIR" "$SCRIPT_DIR" "$INSTALL_VERSION" "$REPO_URL" "$REPO_REF" "${GEMINIDOCK_BOOTSTRAPPED:-0}" <<'PY' || true
import datetime, hashlib, json, subprocess, sys
from pathlib import Path

install_dir = Path(sys.argv[1])
src_dir = Path(sys.argv[2])
ver = sys.argv[3]
repo_url = sys.argv[4]
repo_ref = sys.argv[5]
bootstrapped = sys.argv[6] == "1"

def sha256(p: Path) -> str:
    if not p.is_file():
        return ""
    return hashlib.sha256(p.read_bytes()).hexdigest()

git_commit = ""
if (src_dir / ".git").exists():
    try:
        git_commit = subprocess.check_output(["git", "-C", str(src_dir), "rev-parse", "--short", "HEAD"], text=True, timeout=3).strip()
    except Exception:
        pass

meta = {
    "version": ver,
    "repo_url": repo_url,
    "repo_ref": repo_ref,
    "source_dir": str(src_dir),
    "managed_src_dir": str(install_dir / "src"),
    "git_commit": git_commit,
    "mcp_sha256": sha256(install_dir / "mcp_server.py"),
    "helper_swift_sha256": sha256(install_dir / "ax_helper.swift"),
    "installed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "bootstrap_mode": "pipe" if bootstrapped else "local",
}
(install_dir / ".install-meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
  fi

  # 5. 自动同步宿主配置（--with-agents / 管道模式 / 已接入过的宿主自动幂等刷新）
  local RUN_AGENTS=0
  if [[ "$WITH_AGENTS" -eq 1 ]]; then
    RUN_AGENTS=1
  elif [[ "$WITH_AGENTS" -eq 0 ]]; then
    RUN_AGENTS=0
  elif [[ "${GEMINIDOCK_BOOTSTRAPPED:-0}" == "1" ]]; then
    RUN_AGENTS=1
  else
    for probe_f in \
      "$HOME/.gemini/config/mcp_config.json" \
      "$HOME/.codex/config.toml" \
      "$HOME/.cursor/mcp.json" \
      "$HOME/.clavue/mcp.json" \
      "$HOME/.claude/rules/geminidock-commands.md" \
      "$HOME/.grok/rules/geminidock-commands.md"
    do
      if [[ -f "$probe_f" ]] && grep -qE "gemini-app|GEMINIDOCK_COMMANDS_BEGIN" "$probe_f" 2>/dev/null; then
        RUN_AGENTS=1
        break
      fi
    done
  fi

  if [[ "$DRY_RUN" -eq 0 && "$RUN_AGENTS" -eq 1 && -f "$INSTALL_DIR/scripts/setup-agent.sh" ]]; then
    echo ""
    echo "正在自动同步并修复宿主 Agent 配置..."
    bash "$INSTALL_DIR/scripts/setup-agent.sh" --agent all --allow-none --prefix "$INSTALL_DIR"
  fi

  # 6. 启动守护进程、清理坏槽并给出精准的 MCP 重启提示
  if [[ "$DRY_RUN" -eq 0 ]]; then
    if [[ "${GEMINI_APP_RUN_USE_DAEMON:-1}" != "0" && "${GEMINI_APP_RUN_NO_DAEMON:-0}" != "1" && -f "$INSTALL_DIR/geminidockd.py" ]]; then
      python3 - "$INSTALL_DIR" <<'PY' >/dev/null 2>&1 || true
import sys
sys.path.insert(0, sys.argv[1])
from geminidockd import DaemonClient
DaemonClient().ensure_running(timeout_sec=5.0)
PY
      echo "✓ 已预启动最新版 geminidockd 守护进程 (v${INSTALL_VERSION})"
    fi

    if [[ "$NO_CLEAN" -eq 0 ]]; then
      local CLEAN_ARGS=("clean" "--upgrade-mode")
      if [[ "$DEEP_CLEAN" -eq 1 ]]; then
        CLEAN_ARGS+=("--deep")
      fi
      if [[ "$NO_OPTIMIZE" -eq 1 || "${GEMINI_APP_RUN_USE_DAEMON:-1}" == "0" || "${GEMINI_APP_RUN_NO_DAEMON:-0}" == "1" ]]; then
        CLEAN_ARGS+=("--no-optimize")
      fi
      echo ""
      "$BIN_LINK" ${CLEAN_ARGS[@]+"${CLEAN_ARGS[@]}"} || true
    fi

    local STALE_MCP_DESC=""
    if [[ -f "$INSTALL_DIR/mcp_server.py" ]]; then
      STALE_MCP_DESC="$(python3 - "$INSTALL_DIR/mcp_server.py" <<'PY' 2>/dev/null || true
import datetime, os, re, subprocess, sys
from pathlib import Path
mcp_path = Path(sys.argv[1])
mtime = mcp_path.stat().st_mtime
p = subprocess.run(["ps", "-eo", "pid=,ppid=,lstart=,args="], capture_output=True, text=True, timeout=5)
pid_map = {}
rows = []
for ln in p.stdout.splitlines():
    parts = ln.strip().split(None, 7)
    if len(parts) < 8:
        continue
    pid, ppid, lstart_str, args_str = parts[0], parts[1], " ".join(parts[2:7]), parts[7]
    pid_map[pid] = (ppid, args_str)
    rows.append((pid, ppid, lstart_str, args_str))

def resolve_app(ppid):
    cur = ppid
    apps, agents, seen = [], [], set()
    for _ in range(8):
        if not cur or cur in ("0", "1") or cur in seen or cur not in pid_map:
            break
        seen.add(cur)
        nppid, cmd = pid_map[cur]
        m = re.search(r"/([^/]+\.app)/", cmd)
        if m and m.group(1) not in apps:
            apps.append(m.group(1))
        else:
            head = os.path.basename((cmd.split() or [""])[0])
            if head in ("agy", "codex", "claude", "grok-agents", "clavue", "clavue-go") and head not in agents:
                agents.append(head)
        cur = nppid
    if agents and apps:
        return f"{agents[0]} ({apps[0]})"
    return apps[0] if apps else (agents[0] if agents else "unknown")

stale = []
for pid, ppid, lstart_str, args_str in rows:
    if str(mcp_path) not in args_str:
        continue
    try:
        dt = datetime.datetime.strptime(lstart_str, "%a %b %d %H:%M:%S %Y")
        if dt.timestamp() < mtime - 2.0:
            stale.append(f"{pid}({resolve_app(ppid)})")
    except Exception:
        pass
print(", ".join(stale))
PY
)"
    fi
    if [[ -n "${STALE_MCP_DESC// /}" ]]; then
      echo "提示：检测到升级前启动的 mcp_server.py 进程 (${STALE_MCP_DESC})，如需加载新版 MCP 工具定义请重启对应宿主应用；守护进程与 CLI 修复已立即生效。"
    else
      echo "✓ MCP 接口未变更，守护进程已热重启生效，无需重启宿主应用。"
    fi
  fi

  # 7. 引导下一步配置
  echo ""
  echo "=== 下一步配置（首次使用必看） ==="
  echo "1. 以后每次迭代升级只需运行一条命令："
  echo "   geminidock upgrade"
  echo "   （或 geminidock upgrade --check 先检查新版本；首次单独接入宿主可跑 setup-agent.sh --agent all）"
  echo ""
  echo "2. 开启 macOS 辅助功能权限（系统设置 → 隐私与安全性 → 辅助功能）："
  echo "   勾选你的宿主应用（Antigravity / ChatGPT(Codex) / Warp / Terminal / iTerm2 / VS Code / Cursor）"
  echo "   以及 $INSTALL_DIR/gemini-ax-helper"
  echo "   小技巧：若宿主应用曾更新过版本，请先选中点「-」删除再重新添加。"
  echo ""
  echo "3. 授权项目父目录（如 ~/dev，连一次父目录即可）："
  echo "   geminidock connect-folder --dir ~/dev          # 自动唤起 Gemini 官方文件夹选择框并等待点「允许」"
  echo "   gemini-app-run prepare-pool --dir ~/dev --count 3"
  echo "   bash $INSTALL_DIR/scripts/doctor.sh"
  echo ""

  if [[ "$DRY_RUN" -eq 0 && "$SKIP_CHECK" -eq 0 ]]; then
    echo "4. 正在运行快速自检 (gemini-app-run check)..."
    set +e
    "$BIN_LINK" check
    local CHECK_RC=$?
    set -e
    if [[ "${CHECK_RC}" -ne 0 ]]; then
      echo ""
      echo "提示：check 返回退出码 ${CHECK_RC}（首次安装通常尚未开启辅助功能权限或未连接父目录，按上面第 2、3 步完成后再跑 doctor.sh 即可）。"
    fi
  fi

  echo ""
  echo "安装流程结束。"
}

main "$@"
