#!/usr/bin/env bash
set -euo pipefail

AGENT=""
DRY_RUN=0
NO_RULES=0
ALLOW_NONE=0
INSTALL_DIR="${GEMINIDOCK_DIR:-${GEMINI_APP_KIT_DIR:-$HOME/.local/share/geminidock}}"

usage() {
  cat <<'EOF'
用法 / Usage: bash scripts/setup-agent.sh --agent <target> [OPTIONS]

一键把 GeminiDock 的 MCP 服务、Skill 与规则片段幂等接入宿主 AI Agent（修改前自动备份 .bak）。

目标 / Targets (--agent):
  antigravity   接入 Antigravity（~/.gemini/config/mcp_config.json + ~/.agents/skills/gemini-app）
  codex         接入 Codex CLI / ChatGPT 桌面端（~/.codex/config.toml + ~/.codex/skills/gemini-app + AGENTS.md）
  claude        接入 Claude Code（~/.claude/skills/gemini-app + claude mcp add）
  cursor        接入 Cursor（~/.cursor/mcp.json + ~/.cursor/skills/gemini-app）
  clavue        接入 Clavue（~/.clavue/mcp.json + ~/.clavue/acp-peers/gemini-desktop.json + ~/.clavue/skills/gemini-app）
  grok          接入 Grok Build（~/.grok/config.toml + ~/.grok/skills/gemini-app）
  all           自动检测本机已安装的宿主并一次性全部接入

选项 / Options:
  --dry-run        仅打印将要修改的文件与内容，不写入磁盘
  --no-rules       不向全局规则文件写入命令前缀规则（--no-agents-md 为兼容别名）
  --no-agents-md   --no-rules 的兼容别名
  --allow-none     配合 --agent all 使用，未检测到任何宿主时提示后返回 0
  --prefix <dir>   指定 GeminiDock 安装目录（默认 ~/.local/share/geminidock）
  -h, --help       显示帮助
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --agent)
      if [[ $# -lt 2 ]]; then echo "错误：--agent 需要指定目标" >&2; exit 2; fi
      AGENT="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --no-rules|--no-agents-md) NO_RULES=1; shift ;;
    --allow-none) ALLOW_NONE=1; shift ;;
    --prefix)
      if [[ $# -lt 2 ]]; then echo "错误：--prefix 需要指定目录" >&2; exit 2; fi
      INSTALL_DIR="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数: $1（使用 --help 查看用法）" >&2; exit 2 ;;
  esac
done

if [[ -z "$AGENT" ]]; then
  usage >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

# 优先使用已安装目录中的 mcp_server.py，若尚未运行 install.sh 则回退仓库目录
if [[ -f "$INSTALL_DIR/mcp_server.py" ]]; then
  MCP_SERVER_PATH="$INSTALL_DIR/mcp_server.py"
  ACP_SERVER_PATH="$INSTALL_DIR/acp_server.py"
  SKILL_SRC="$INSTALL_DIR/skills/gemini-app"
  SNIPPET_SRC="$INSTALL_DIR/AGENTS-snippet.md"
  CMD_RULES_SRC="$INSTALL_DIR/templates/command-rules.md"
else
  MCP_SERVER_PATH="$REPO_DIR/mcp_server.py"
  ACP_SERVER_PATH="$REPO_DIR/acp_server.py"
  SKILL_SRC="$REPO_DIR/skills/gemini-app"
  SNIPPET_SRC="$REPO_DIR/AGENTS-snippet.md"
  CMD_RULES_SRC="$REPO_DIR/templates/command-rules.md"
fi
if [[ ! -f "$CMD_RULES_SRC" && -f "$REPO_DIR/templates/command-rules.md" ]]; then
  CMD_RULES_SRC="$REPO_DIR/templates/command-rules.md"
fi

# 选择最合适的 python3 绝对路径（跳过不可执行的旧 Intel python3，避免 GUI 应用默认最小 PATH 找不到 Homebrew Python）
resolve_python3() {
  for p in "/opt/homebrew/bin/python3" "/usr/local/bin/python3" "$(command -v python3 2>/dev/null || true)" "/usr/bin/python3"; do
    if [[ -n "$p" && -x "$p" ]] && "$p" --version >/dev/null 2>&1; then
      echo "$p"
      return 0
    fi
  done
  echo "错误：未找到可用的 python3" >&2
  exit 1
}

PYTHON_BIN="$(resolve_python3)"
PYTHON_DIR="$(dirname "$PYTHON_BIN")"
MCP_PATH_ENV="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
if [[ ":$MCP_PATH_ENV:" != *":$PYTHON_DIR:"* ]]; then
  MCP_PATH_ENV="${PYTHON_DIR}:${MCP_PATH_ENV}"
fi

echo "=== GeminiDock 宿主 Agent 接入 ==="
echo "Python: $PYTHON_BIN"
echo "MCP Server: $MCP_SERVER_PATH"

install_command_rules_block() {
  local dest="$1"
  local frontmatter="${2:-}"
  if [[ "$NO_RULES" -eq 1 || ! -f "$CMD_RULES_SRC" ]]; then
    return 0
  fi
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将幂等写入命令前缀规则到 ${dest}"
    return 0
  fi
  mkdir -p "$(dirname "$dest")"
  "$PYTHON_BIN" - "$dest" "$CMD_RULES_SRC" "$frontmatter" <<'PY'
import re, shutil, sys
from pathlib import Path

dest_path = Path(sys.argv[1])
rules_text = Path(sys.argv[2]).read_text(encoding="utf-8").strip()
frontmatter = sys.argv[3].strip()

if dest_path.is_file():
    existing = dest_path.read_text(encoding="utf-8")
else:
    existing = ""

pattern = re.compile(r"(?ms)<!--\s*GEMINIDOCK_COMMANDS_BEGIN.*?<!--\s*GEMINIDOCK_COMMANDS_END\s*-->\s*")
matches = list(pattern.finditer(existing))
if matches:
    # 替换首个标记块并去重多余的历史重复块
    pieces = []
    last = 0
    for idx, m in enumerate(matches):
        pieces.append(existing[last:m.start()])
        if idx == 0:
            pieces.append(rules_text + "\n")
        last = m.end()
    pieces.append(existing[last:])
    new_text = "".join(pieces)
elif existing.strip():
    new_text = existing.rstrip() + "\n\n" + rules_text + "\n"
else:
    if frontmatter:
        new_text = frontmatter + "\n\n" + rules_text + "\n"
    else:
        new_text = rules_text + "\n"

# 清理同文件内遗留的无版本标记旧片段（如历史 AGENTS-snippet 整段），保留用户其他自定义规则
legacy_snippet_re = re.compile(
    r"(?ms)^## 使用 Gemini App 当后台并行子代理[^\n]*\n(?:(?!^##\s)(?!<!--\s*GEMINIDOCK_COMMANDS_BEGIN).*\n?)*"
)
new_text = legacy_snippet_re.sub("", new_text)
new_text = re.sub(r"\n{3,}", "\n\n", new_text).strip() + "\n"

if new_text != existing:
    if dest_path.is_file():
        shutil.copy2(dest_path, dest_path.with_name(dest_path.name + ".bak"))
    dest_path.write_text(new_text, encoding="utf-8")
PY
  echo "✓ 已安装命令前缀规则: ${dest}"
}

clean_stray_rule_file() {
  local stray="$1"
  if [[ "$DRY_RUN" -eq 1 || ! -f "$stray" ]]; then
    return 0
  fi
  "$PYTHON_BIN" - "$stray" <<'PY'
import re, sys
from pathlib import Path

p = Path(sys.argv[1])
raw = p.read_text(encoding="utf-8", errors="replace")
block_re = re.compile(r"(?ms)<!--\s*GEMINIDOCK_COMMANDS_BEGIN.*?<!--\s*GEMINIDOCK_COMMANDS_END\s*-->\s*")
legacy_re = re.compile(
    r"(?ms)^## 使用 Gemini App 当后台并行子代理[^\n]*\n(?:(?!^##\s)(?!<!--\s*GEMINIDOCK_COMMANDS_BEGIN).*\n?)*"
)
updated = legacy_re.sub("", block_re.sub("", raw))
if updated != raw:
    updated = re.sub(r"\n{3,}", "\n\n", updated).strip()
    p.write_text((updated + "\n") if updated else "", encoding="utf-8")
PY
}

install_shared_skill() {
  local dest="$HOME/.agents/skills/gemini-app"
  local legacy_skill="$HOME/.gemini/config/skills/gemini-app"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将安装 Skill 到 ${dest}（供 Antigravity 与 Codex 共用；刻意不放入 ~/.gemini/config/skills/ 以防 Gemini App 套娃）"
    return
  fi
  if [[ -e "$legacy_skill" || -L "$legacy_skill" ]]; then
    rm -rf "$legacy_skill"
    echo "✓ 已清理历史错误路径 ~/.gemini/config/skills/gemini-app（防 Gemini.app 误读套娃）"
  fi
  mkdir -p "$dest"
  cp -R "$SKILL_SRC/." "$dest/"
  echo "✓ 已安装通用 Skill: $dest/SKILL.md"
}

setup_antigravity() {
  echo ""
  echo "--- 配置 Antigravity ---"
  install_shared_skill
  local cfg="$HOME/.gemini/config/mcp_config.json"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将合并写入 $cfg -> mcpServers.gemini-app"
    return
  fi
  mkdir -p "$(dirname "$cfg")"
  "$PYTHON_BIN" - "$cfg" "$PYTHON_BIN" "$MCP_SERVER_PATH" "$MCP_PATH_ENV" <<'PY'
import json, shutil, sys
from pathlib import Path
cfg_path, py_bin, srv_path, env_path = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
data = {}
old_text = ""
if cfg_path.is_file():
    old_text = cfg_path.read_text(encoding="utf-8")
    data = json.loads(old_text)
    if not isinstance(data, dict):
        data = {}
servers = data.setdefault("mcpServers", {})
servers["gemini-app"] = {
    "command": py_bin,
    "args": [srv_path],
    "env": {"PATH": env_path},
}
new_text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
if new_text != old_text:
    if cfg_path.is_file():
        shutil.copy2(cfg_path, cfg_path.with_suffix(".json.bak"))
    cfg_path.write_text(new_text, encoding="utf-8")
PY
  echo "✓ 已写入 Antigravity MCP: ${cfg}（重启 Antigravity 生效）"
  install_command_rules_block "$HOME/.gemini/config/AGENTS.md"
  clean_stray_rule_file "$HOME/.gemini/GEMINI.md"
}

setup_codex() {
  echo ""
  echo "--- 配置 Codex (CLI / ChatGPT Desktop) ---"
  install_shared_skill
  local cfg="$HOME/.codex/config.toml"
  local skill_link="$HOME/.codex/skills/gemini-app"
  local agents_md="$HOME/.codex/AGENTS.md"

  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将创建软链 $skill_link -> $HOME/.agents/skills/gemini-app"
    echo "[dry-run] 将幂等写入 [mcp_servers.gemini-app] 到 $cfg"
    if [[ "$NO_RULES" -eq 0 ]]; then
      echo "[dry-run] 将幂等写入命令前缀规则到 $agents_md"
    fi
    return
  fi

  mkdir -p "$HOME/.codex/skills"
  ln -sfn "$HOME/.agents/skills/gemini-app" "$skill_link"
  echo "✓ 已创建 Codex Skill 软链: $skill_link"

  "$PYTHON_BIN" - "$cfg" "$PYTHON_BIN" "$MCP_SERVER_PATH" "$MCP_PATH_ENV" <<'PY'
import re, shutil, sys
from pathlib import Path

cfg_path, py_bin, srv_path, env_path = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
block = (
    "[mcp_servers.gemini-app]\n"
    f'command = "{py_bin}"\n'
    f'args = ["{srv_path}"]\n'
    f'env = {{ PATH = "{env_path}" }}\n'
    "tool_timeout_sec = 3600\n"
)

if cfg_path.is_file():
    text = cfg_path.read_text(encoding="utf-8")
else:
    text = ""

pattern = re.compile(r"(?ms)^\[mcp_servers\.gemini-app\]\s*\n.*?(?=^\[|\Z)")
matches = list(pattern.finditer(text))
if matches:
    pieces = []
    last = 0
    for idx, m in enumerate(matches):
        pieces.append(text[last:m.start()])
        if idx == 0:
            pieces.append(block + "\n")
        last = m.end()
    pieces.append(text[last:])
    new_text = re.sub(r"\n{3,}", "\n\n", "".join(pieces)).rstrip() + "\n"
else:
    sep = "\n\n" if text and not text.endswith("\n\n") else ("\n" if text and not text.endswith("\n") else "")
    new_text = text + sep + block

if new_text != text:
    if cfg_path.is_file():
        shutil.copy2(cfg_path, cfg_path.with_suffix(".toml.bak"))
    cfg_path.write_text(new_text, encoding="utf-8")
PY
  echo "✓ 已写入 Codex MCP: ${cfg}（重启 Codex / ChatGPT 桌面端生效）"

  install_command_rules_block "$agents_md"
}

setup_claude() {
  echo ""
  echo "--- 配置 Claude Code ---"
  local dest="$HOME/.claude/skills/gemini-app"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将安装 Skill 到 $dest"
    echo "[dry-run] 将执行: claude mcp add -s user gemini-app -- $PYTHON_BIN $MCP_SERVER_PATH"
    return
  fi
  mkdir -p "$dest"
  cp -R "$SKILL_SRC/." "$dest/"
  echo "✓ 已安装 Claude Code Skill: $dest/SKILL.md"
  if command -v claude >/dev/null 2>&1; then
    claude mcp remove gemini-app >/dev/null 2>&1 || true
    claude mcp add -s user gemini-app -- "$PYTHON_BIN" "$MCP_SERVER_PATH"
    echo "✓ 已通过 claude CLI 注册 user 级 MCP: gemini-app"
  else
    echo "提示：未检测到 claude CLI，安装 Claude Code 后可运行："
    echo "  claude mcp add -s user gemini-app -- $PYTHON_BIN $MCP_SERVER_PATH"
  fi
  install_command_rules_block "$HOME/.claude/rules/geminidock-commands.md"
  clean_stray_rule_file "$HOME/.claude/CLAUDE.md"
}

setup_cursor() {
  echo ""
  echo "--- 配置 Cursor ---"
  local cfg="$HOME/.cursor/mcp.json"
  local skill_dest="$HOME/.cursor/skills/gemini-app"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将合并写入 $cfg -> mcpServers.gemini-app 并安装 Skill 到 $skill_dest"
    return
  fi
  mkdir -p "$(dirname "$cfg")" "$skill_dest"
  cp -R "$SKILL_SRC/." "$skill_dest/"
  echo "✓ 已安装 Cursor Skill: $skill_dest/SKILL.md"
  "$PYTHON_BIN" - "$cfg" "$PYTHON_BIN" "$MCP_SERVER_PATH" "$MCP_PATH_ENV" <<'PY'
import json, shutil, sys
from pathlib import Path
cfg_path, py_bin, srv_path, env_path = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
data = {}
old_text = ""
if cfg_path.is_file():
    old_text = cfg_path.read_text(encoding="utf-8")
    data = json.loads(old_text)
    if not isinstance(data, dict):
        data = {}
servers = data.setdefault("mcpServers", {})
servers["gemini-app"] = {
    "command": py_bin,
    "args": [srv_path],
    "env": {"PATH": env_path},
}
new_text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
if new_text != old_text:
    if cfg_path.is_file():
        shutil.copy2(cfg_path, cfg_path.with_suffix(".json.bak"))
    cfg_path.write_text(new_text, encoding="utf-8")
PY
  echo "✓ 已写入 Cursor MCP: ${cfg}（重启 Cursor 生效）"
  install_command_rules_block "$HOME/.cursor/rules/geminidock-commands.mdc" $'---\ndescription: GeminiDock command-prefix routing rules\nalwaysApply: true\n---'
}

setup_clavue() {
  echo ""
  echo "--- 配置 Clavue (MCP + 原生 ACP Peer) ---"
  local cfg="$HOME/.clavue/mcp.json"
  local peer_cfg="$HOME/.clavue/acp-peers/gemini-desktop.json"
  local skill_dest="$HOME/.clavue/skills/gemini-app"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将写入 ${cfg}、${peer_cfg} 与 ${skill_dest}"
    return
  fi
  mkdir -p "$(dirname "$cfg")" "$(dirname "$peer_cfg")" "$skill_dest"
  cp -R "$SKILL_SRC/." "$skill_dest/"
  echo "✓ 已安装 Clavue Skill: $skill_dest/SKILL.md"
  "$PYTHON_BIN" - "$cfg" "$PYTHON_BIN" "$MCP_SERVER_PATH" "$MCP_PATH_ENV" "$peer_cfg" "$ACP_SERVER_PATH" <<'PY'
import json, shutil, sys
from pathlib import Path
cfg_path, py_bin, srv_path, env_path, peer_path, acp_path = (
    Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4], Path(sys.argv[5]), sys.argv[6]
)
data = {}
old_text = ""
if cfg_path.is_file():
    old_text = cfg_path.read_text(encoding="utf-8")
    data = json.loads(old_text)
    if not isinstance(data, dict):
        data = {}
servers = data.setdefault("mcpServers", {})
servers["gemini-app"] = {
    "command": py_bin,
    "args": [srv_path],
    "env": {"PATH": env_path},
}
new_text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
if new_text != old_text:
    if cfg_path.is_file():
        shutil.copy2(cfg_path, cfg_path.with_suffix(".json.bak"))
    cfg_path.write_text(new_text, encoding="utf-8")

peer_doc = {
    "id": "gemini-desktop",
    "title": "Gemini Desktop (Task Mode via GeminiDock)",
    "kind": "native-acp-server",
    "argv": [py_bin, acp_path],
    "checkBinary": py_bin,
    "handshake": {
        "protocolVersion": 1,
        "sendInitialized": True,
        "initTimeoutMs": 10000,
        "sessionNewTimeoutMs": 10000,
    },
    "stripPrefixes": ["ANTHROPIC_", "OPENAI_", "XAI_"],
    "permissions": {"readOnlyMode": "plan", "defaultMode": "default"},
    "configMap": {
        "modelOptionId": "model",
        "modeOptionId": "mode",
        "steerMethod": "session/steer",
        "supportsClavueMeta": True,
    },
    "strengths": ["planning", "review", "research", "bounded_edit", "web_browse"],
}
peer_path.write_text(json.dumps(peer_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
  echo "✓ 已写入 Clavue MCP (${cfg}) 与原生 ACP Peer (${peer_cfg})"
  install_command_rules_block "$HOME/.clavue/CLAUDE.md"
}

setup_grok() {
  echo ""
  echo "--- 配置 Grok Build ---"
  local skill_dest="$HOME/.grok/skills/gemini-app"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将安装 Skill 到 $skill_dest 并注册 gemini-app MCP"
    return
  fi
  mkdir -p "$skill_dest"
  cp -R "$SKILL_SRC/." "$skill_dest/"
  echo "✓ 已安装 Grok Skill: $skill_dest/SKILL.md"
  local grok_bin=""
  if command -v grok >/dev/null 2>&1; then
    grok_bin="grok"
  elif command -v grobuild >/dev/null 2>&1; then
    grok_bin="grobuild"
  fi
  if [[ -n "$grok_bin" ]]; then
    "$grok_bin" mcp remove gemini-app >/dev/null 2>&1 || true
    "$grok_bin" mcp add --scope user -e "PATH=$MCP_PATH_ENV" gemini-app -- "$PYTHON_BIN" "$MCP_SERVER_PATH" >/dev/null 2>&1 || true
    echo "✓ 已通过 $grok_bin 注册 user 级 MCP: gemini-app"
  else
    echo "提示：未检测到 grok/grobuild CLI，跳过 Grok MCP 注册。"
  fi
  install_command_rules_block "$HOME/.grok/rules/geminidock-commands.md"
}

case "$AGENT" in
  antigravity) setup_antigravity ;;
  codex) setup_codex ;;
  claude) setup_claude ;;
  cursor) setup_cursor ;;
  clavue) setup_clavue ;;
  grok) setup_grok ;;
  all)
    FOUND=0
    if [[ -d "/Applications/Antigravity.app" || -d "$HOME/.gemini/config" || -d "$HOME/.gemini/antigravity-cli" ]]; then
      setup_antigravity; FOUND=1
    fi
    if [[ -d "$HOME/.codex" ]] || command -v codex >/dev/null 2>&1; then
      setup_codex; FOUND=1
    fi
    if [[ -d "$HOME/.claude" ]] || command -v claude >/dev/null 2>&1; then
      setup_claude; FOUND=1
    fi
    if [[ -d "/Applications/Cursor.app" || -d "$HOME/.cursor" ]]; then
      setup_cursor; FOUND=1
    fi
    if [[ -d "$HOME/.clavue" ]] || command -v clavue >/dev/null 2>&1 || command -v clavue-go >/dev/null 2>&1; then
      setup_clavue; FOUND=1
    fi
    if [[ -d "$HOME/.grok" ]] || command -v grok >/dev/null 2>&1 || command -v grobuild >/dev/null 2>&1; then
      setup_grok; FOUND=1
    fi
    if [[ "$FOUND" -eq 0 ]]; then
      if [[ "$ALLOW_NONE" -eq 1 ]]; then
        echo "提示：未自动检测到 Antigravity / Codex / Claude Code / Cursor / Clavue / Grok，跳过宿主自动接入。"
        exit 0
      fi
      echo "未自动检测到 Antigravity / Codex / Claude Code / Cursor / Clavue / Grok，请显式指定 --agent <target>。" >&2
      exit 1
    fi
    ;;
  *)
    echo "错误：不支持的 --agent 值 '$AGENT'（可选：antigravity | codex | claude | cursor | clavue | grok | all）" >&2
    exit 2
    ;;
esac

echo ""
echo "=== 接入完成 ==="
echo "提示：请重启对应宿主应用以加载新的 MCP 工具，并确保该宿主应用已勾选在「系统设置 → 隐私与安全性 → 辅助功能」中。"
