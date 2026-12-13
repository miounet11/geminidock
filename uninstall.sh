#!/usr/bin/env bash
set -euo pipefail

DRY_RUN=0
REMOVE_ALL=0
INSTALL_DIR="${GEMINIDOCK_DIR:-${GEMINI_APP_KIT_DIR:-$HOME/.local/share/geminidock}}"
BIN_LINK="$HOME/.local/bin/gemini-app-run"
DOCK_LINK="$HOME/.local/bin/geminidock"
ACP_LINK="$HOME/.local/bin/geminidock-acp"
DAEMON_LINK="$HOME/.local/bin/geminidockd"
PLIST_LABEL="com.gemini-app.mcp-gateway"
PLIST_PATH="$HOME/Library/LaunchAgents/$PLIST_LABEL.plist"

usage() {
  cat <<'EOF'
用法 / Usage: bash uninstall.sh [OPTIONS]

卸载 GeminiDock 主程序、CLI 软链以及可选的 desktop-commander LaunchAgent。

选项 / Options:
  --dry-run   仅打印将要删除的内容，不执行删除
  --all       同时清理 Antigravity / Codex / Claude Code / Cursor / Clavue / Grok 中的 gemini-app MCP、ACP Peer 与 Skill 配置
  -h, --help  显示帮助
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --all) REMOVE_ALL=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

echo "=== 卸载 GeminiDock ==="

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[dry-run] 将停止 geminidockd 守护进程并删除 LaunchAgent: ${PLIST_PATH}"
  echo "[dry-run] 将删除软链: ${DOCK_LINK}, ${BIN_LINK}, ${ACP_LINK}, ${DAEMON_LINK}"
  echo "[dry-run] 将删除目录: ${INSTALL_DIR}"
  if [[ "$REMOVE_ALL" -eq 1 ]]; then
    echo "[dry-run] 将清理 ~/.agents/skills/gemini-app、~/.codex/skills/gemini-app、~/.claude/skills/gemini-app、~/.cursor/skills/gemini-app、~/.clavue/skills/gemini-app、~/.grok/skills/gemini-app"
    echo "[dry-run] 将从 ~/.gemini/config/mcp_config.json、~/.codex/config.toml、~/.cursor/mcp.json、~/.clavue/mcp.json 移除 gemini-app，并删除 ~/.clavue/acp-peers/gemini-desktop.json"
  fi
  exit 0
fi

STATE_DIR="${GEMINI_APP_RUN_STATE_DIR:-/tmp/gemini-app-run-state}"
if [[ -S "${STATE_DIR}/daemon.sock" ]]; then
  python3 - "${STATE_DIR}/daemon.sock" <<'PY' >/dev/null 2>&1 || true
import json, socket, sys
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
    s.settimeout(2.0)
    s.connect(sys.argv[1])
    s.sendall((json.dumps({"id": 1, "method": "shutdown", "params": {}}) + "\n").encode())
    s.recv(4096)
PY
elif [[ -f "${STATE_DIR}/daemon.pid" ]]; then
  OLD_DPID="$(cat "${STATE_DIR}/daemon.pid" 2>/dev/null || true)"
  if [[ -n "$OLD_DPID" ]]; then
    kill "$OLD_DPID" 2>/dev/null || true
  fi
fi

launchctl bootout "gui/$(id -u)/$PLIST_LABEL" 2>/dev/null || launchctl unload "$PLIST_PATH" 2>/dev/null || true
rm -f "$PLIST_PATH"
rm -f "$BIN_LINK" "$DOCK_LINK" "$ACP_LINK" "$DAEMON_LINK"
rm -rf "$INSTALL_DIR"
echo "✓ 已删除主程序与软链"

if [[ "$REMOVE_ALL" -eq 1 ]]; then
  rm -rf "$HOME/.agents/skills/gemini-app" "$HOME/.codex/skills/gemini-app" "$HOME/.claude/skills/gemini-app" \
         "$HOME/.cursor/skills/gemini-app" "$HOME/.clavue/skills/gemini-app" "$HOME/.grok/skills/gemini-app" \
         "$HOME/.clavue/acp-peers/gemini-desktop.json"
  for jf in "$HOME/.gemini/config/mcp_config.json" "$HOME/.cursor/mcp.json" "$HOME/.clavue/mcp.json"; do
    if [[ -f "$jf" ]]; then
      python3 - "$jf" <<'PY'
import json, sys
from pathlib import Path
p = Path(sys.argv[1])
try:
    d = json.loads(p.read_text(encoding="utf-8"))
except Exception:
    sys.exit(0)
changed = False
for k in ("gemini-app", "desktop-commander"):
    if isinstance(d, dict) and isinstance(d.get("mcpServers"), dict) and k in d["mcpServers"]:
        del d["mcpServers"][k]
        changed = True
if changed:
    p.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
    fi
  done
  if [[ -f "$HOME/.codex/config.toml" ]]; then
    python3 - "$HOME/.codex/config.toml" <<'PY'
import re, sys
from pathlib import Path
p = Path(sys.argv[1])
t = p.read_text(encoding="utf-8")
nt = re.sub(r"(?ms)\n?\[mcp_servers\.gemini-app\]\s*\n.*?(?=^\[|\Z)", "", t)
if nt != t:
    p.write_text(nt.rstrip() + "\n", encoding="utf-8")
PY
  fi
  echo "✓ 已清理各宿主 Agent 中的 gemini-app Skill 与 MCP 配置"
else
  echo "提示：如需同时清理各宿主 Agent 的 MCP / Skill 配置，可加 --all 参数。"
fi
