#!/usr/bin/env bash
set -euo pipefail

AGENT=""
DRY_RUN=0
NO_AGENTS_MD=0
INSTALL_DIR="${GEMINIDOCK_DIR:-${GEMINI_APP_KIT_DIR:-$HOME/.local/share/geminidock}}"

usage() {
  cat <<'EOF'
用法 / Usage: bash scripts/setup-agent.sh --agent <target> [OPTIONS]

一键把 GeminiDock 的 MCP 服务、Skill 与规则片段幂等接入宿主 AI Agent（修改前自动备份 .bak）。

目标 / Targets (--agent):
  antigravity   接入 Antigravity（~/.gemini/config/mcp_config.json + ~/.agents/skills/gemini-app）
  codex         接入 Codex CLI / ChatGPT 桌面端（~/.codex/config.toml + ~/.codex/skills/gemini-app + AGENTS.md）
  claude        接入 Claude Code（~/.claude/skills/gemini-app + claude mcp add）
  cursor        接入 Cursor（~/.cursor/mcp.json）
  clavue        接入 Clavue CLI（~/.clavue/mcp.json + ~/.clavue/skills/gemini-app）
  grok          接入 Grok（~/.grok/config.toml + ~/.grok/rules/gapp.md）
  all           自动检测本机已安装的宿主并一次性全部接入

选项 / Options:
  --dry-run        仅打印将要修改的文件与内容，不写入磁盘
  --no-agents-md   配置 codex 时不向 ~/.codex/AGENTS.md 追加规则片段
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
    --no-agents-md) NO_AGENTS_MD=1; shift ;;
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
  SKILL_SRC="$INSTALL_DIR/skills/gemini-app"
  SNIPPET_SRC="$INSTALL_DIR/AGENTS-snippet.md"
else
  MCP_SERVER_PATH="$REPO_DIR/mcp_server.py"
  SKILL_SRC="$REPO_DIR/skills/gemini-app"
  SNIPPET_SRC="$REPO_DIR/AGENTS-snippet.md"
fi

# 选择最合适的 python3 绝对路径（避免 GUI 应用默认最小 PATH 找不到 Homebrew Python）
resolve_python3() {
  for p in "/opt/homebrew/bin/python3" "/usr/local/bin/python3" "$(command -v python3 2>/dev/null || true)" "/usr/bin/python3"; do
    if [[ -n "$p" && -x "$p" ]] && "${p}" --version >/dev/null 2>&1; then
      echo "$p"
      return 0
    fi
  done
  echo "错误：未找到可用的 python3" >&2
  exit 1
}

PYTHON_BIN="$(resolve_python3)"
MCP_PATH_ENV="$(dirname "${PYTHON_BIN}"):/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

echo "=== GeminiDock 宿主 Agent 接入 ==="
echo "Python: $PYTHON_BIN"
echo "MCP Server: $MCP_SERVER_PATH"

install_shared_skill() {
  local dest="$HOME/.agents/skills/gemini-app"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将安装 Skill 到 ${dest}（供 Antigravity 与 Codex 共用；刻意不放入 ~/.gemini/config/skills/ 以防 Gemini App 套娃）"
    return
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
if cfg_path.is_file():
    shutil.copy2(cfg_path, cfg_path.with_suffix(".json.bak"))
    raw = cfg_path.read_text(encoding="utf-8").strip()
    if raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"错误：配置文件不是有效 JSON，原文件已备份至 {cfg_path.with_suffix('.json.bak')}: {exc}")
    if not isinstance(data, dict):
        data = {}
servers = data.setdefault("mcpServers", {})
servers["gemini-app"] = {
    "command": py_bin,
    "args": [srv_path],
    "env": {"PATH": env_path},
}
cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
  echo "✓ 已写入 Antigravity MCP: ${cfg}（重启 Antigravity 生效）"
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
    if [[ "$NO_AGENTS_MD" -eq 0 ]]; then
      echo "[dry-run] 若未包含则追加 AGENTS-snippet.md 到 $agents_md"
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
    shutil.copy2(cfg_path, cfg_path.with_suffix(".toml.bak"))
    text = cfg_path.read_text(encoding="utf-8")
else:
    text = ""

pattern = re.compile(r"(?ms)^\[mcp_servers\.gemini-app\]\s*\n.*?(?=^\[|\Z)")
if pattern.search(text):
    new_text = pattern.sub(block + "\n", text, count=1)
else:
    sep = "\n\n" if text and not text.endswith("\n\n") else ("\n" if text and not text.endswith("\n") else "")
    new_text = text + sep + block

cfg_path.write_text(new_text, encoding="utf-8")
PY
  echo "✓ 已写入 Codex MCP: ${cfg}（重启 Codex / ChatGPT 桌面端生效）"

  if [[ "$NO_AGENTS_MD" -eq 0 && -f "$SNIPPET_SRC" ]]; then
    if [[ -f "$agents_md" ]] && grep -Fq "gappne" "$agents_md"; then
      echo "✓ $agents_md 已包含 gapp 口令（跳过重复追加）"
    else
      if [[ -f "$agents_md" ]]; then
        cp -p "$agents_md" "${agents_md}.bak"
        printf '\n\n' >> "$agents_md"
      fi
      cat "$SNIPPET_SRC" >> "$agents_md"
      echo "✓ 已追加规则片段到 $agents_md"
    fi
  fi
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
}

setup_cursor() {
  echo ""
  echo "--- 配置 Cursor ---"
  local cfg="$HOME/.cursor/mcp.json"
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
if cfg_path.is_file():
    shutil.copy2(cfg_path, cfg_path.with_suffix(".json.bak"))
    raw = cfg_path.read_text(encoding="utf-8").strip()
    if raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"错误：配置文件不是有效 JSON，原文件已备份至 {cfg_path.with_suffix('.json.bak')}: {exc}")
    if not isinstance(data, dict):
        data = {}
servers = data.setdefault("mcpServers", {})
servers["gemini-app"] = {
    "command": py_bin,
    "args": [srv_path],
    "env": {"PATH": env_path},
}
cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
  echo "✓ 已写入 Cursor MCP: ${cfg}（重启 Cursor 生效）"
}

setup_clavue() {
  echo ""
  echo "--- 配置 Clavue CLI ---"
  local cfg="$HOME/.clavue/mcp.json"
  local dest="$HOME/.clavue/skills/gemini-app"
  local marker="<!-- clavue-mcp-wait -->"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将合并写入 $cfg -> mcpServers.gemini-app（GEMINI_APP_MCP_MAX_WAIT_SECONDS=45）"
    echo "[dry-run] 将安装 Skill 到 ${dest}，并附上 Clavue 60 秒调用上限说明"
    return
  fi
  mkdir -p "$(dirname "$cfg")" "$dest"
  "$PYTHON_BIN" - "$cfg" "$PYTHON_BIN" "$MCP_SERVER_PATH" "$MCP_PATH_ENV" <<'PY'
import json, shutil, sys
from pathlib import Path
cfg_path, py_bin, srv_path, env_path = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
data = {}
if cfg_path.is_file():
    shutil.copy2(cfg_path, cfg_path.with_suffix(".json.bak"))
    raw = cfg_path.read_text(encoding="utf-8").strip()
    if raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"错误：配置文件不是有效 JSON，原文件已备份至 {cfg_path.with_suffix('.json.bak')}: {exc}")
    if not isinstance(data, dict):
        data = {}
servers = data.setdefault("mcpServers", {})
env = {"PATH": env_path, "GEMINI_APP_MCP_MAX_WAIT_SECONDS": "45"}
servers["gemini-app"] = {
    "command": py_bin,
    "args": [srv_path],
    "env": env,
}
cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
  echo "✓ 已写入 Clavue MCP: ${cfg}"
  cp -R "$SKILL_SRC/." "$dest/"
  if ! grep -Fq "$marker" "$dest/SKILL.md"; then
    cat >> "$dest/SKILL.md" <<'EOF'

<!-- clavue-mcp-wait -->
## Clavue CLI

Clavue 单次 MCP 调用大约 60 秒就会断开。本机 `~/.clavue/mcp.json` 已设置 `GEMINI_APP_MCP_MAX_WAIT_SECONDS=45`，所以 `dispatch` / `followup` 最迟约 45 秒返回，不会被宿主掐掉后再丢失 `task_id`。

- 返回 `status: "done"`：直接读结果。
- 返回 `status: "running"` 和 `task_id`：不要重派。接着调用 `status(task_id=...)` 直到完成。
- 也可以传 `background=true`，大约 2.5 秒拿到 `task_id`。
- 只用 `dispatch`、`followup`、`status`。
EOF
  fi
  echo "✓ 已安装 Clavue Skill: $dest/SKILL.md（新开 clavue 会话后生效）"
}

setup_grok() {
  echo ""
  echo "--- 配置 Grok ---"
  local cfg="$HOME/.grok/config.toml"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将幂等写入 [mcp_servers.gemini-app] 到 $cfg"
    return
  fi
  if [[ ! -d "$HOME/.grok" ]]; then
    echo "提示：未找到 ~/.grok，跳过 Grok MCP"
    return
  fi
  mkdir -p "$HOME/.grok"
  if [[ -f "$cfg" ]]; then
    cp -p "$cfg" "${cfg}.bak"
  fi
  "$PYTHON_BIN" - "$cfg" "$PYTHON_BIN" "$MCP_SERVER_PATH" "$MCP_PATH_ENV" <<'PY'
import re, sys
from pathlib import Path
cfg_path, py_bin, srv_path, env_path = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
text = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
text = re.sub(r"(?ms)^\[mcp_servers\.gemini-app\.env\]\s*\n.*?(?=^\[|\Z)", "", text)
text = re.sub(r"(?ms)^\[mcp_servers\.gemini-app\]\s*\n.*?(?=^\[|\Z)", "", text)
block = (
    "[mcp_servers.gemini-app]\n"
    f'command = "{py_bin}"\n'
    f'args = ["{srv_path}"]\n'
    "enabled = true\n"
    "\n"
    "[mcp_servers.gemini-app.env]\n"
    f'PATH = "{env_path}"\n'
)
cfg_path.write_text(text.rstrip() + "\n\n" + block, encoding="utf-8")
PY
  echo "✓ 已写入 Grok MCP: ${cfg}（新开 Grok 会话后生效）"
}

install_gapp_aliases() {
  local alias_src="$SKILL_SRC/gapp-alias.md"
  if [[ ! -f "$alias_src" ]]; then
    alias_src="$REPO_DIR/skills/gemini-app/gapp-alias.md"
  fi
  if [[ ! -f "$alias_src" ]]; then
    echo "提示：未找到 gapp-alias.md，跳过口令规则"
    return 0
  fi
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将安装 gapp / gappne / gappcar / gapphy 口令到已存在的宿主规则目录"
    return 0
  fi

  if [[ -d "$HOME/.grok" ]]; then
    mkdir -p "$HOME/.grok/rules" "$HOME/.grok/skills/gemini-app"
    cp -f "$alias_src" "$HOME/.grok/rules/gapp.md"
    if [[ -d "$SKILL_SRC" ]]; then
      cp -R "$SKILL_SRC/." "$HOME/.grok/skills/gemini-app/"
    fi
    echo "✓ 已写入 Grok 口令: $HOME/.grok/rules/gapp.md"
  fi

  if [[ -d "$HOME/.claude" ]]; then
    mkdir -p "$HOME/.claude/rules"
    cp -f "$alias_src" "$HOME/.claude/rules/gapp.md"
    echo "✓ 已写入 Claude 口令: $HOME/.claude/rules/gapp.md"
  fi

  if [[ -d "$HOME/.cursor" ]]; then
    mkdir -p "$HOME/.cursor/rules"
    {
      printf '%s\n' "---" "description: gapp 是本机 Gemini App。gappne 用 Neon，gappcar 用 Carbon，gapphy 用 Hydrogen。" "alwaysApply: true" "---" ""
      cat "$alias_src"
    } > "$HOME/.cursor/rules/gapp.mdc"
    echo "✓ 已写入 Cursor 口令: $HOME/.cursor/rules/gapp.mdc"
  fi

  if [[ "$NO_AGENTS_MD" -eq 0 && -d "$HOME/.codex" ]]; then
    "$PYTHON_BIN" - "$HOME/.codex/AGENTS.md" "$alias_src" <<'PY'
import sys
from pathlib import Path
path, src = Path(sys.argv[1]), Path(sys.argv[2])
block = src.read_text(encoding="utf-8").strip() + "\n"
begin, end = "<!-- GAPP_ALIAS_BEGIN -->", "<!-- GAPP_ALIAS_END -->"
text = path.read_text(encoding="utf-8") if path.is_file() else ""
if begin in text and end in text:
    pre, rest = text.split(begin, 1)
    _, post = rest.split(end, 1)
    text = pre.rstrip() + "\n\n" + block + post.lstrip("\n")
    if not text.endswith("\n"):
        text += "\n"
else:
    if text and not text.endswith("\n"):
        text += "\n"
    text = text + ("\n" if text else "") + block
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(text, encoding="utf-8")
PY
    echo "✓ 已写入 Codex 口令: $HOME/.codex/AGENTS.md"
  fi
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
    if [[ -d "/Applications/Antigravity.app" || -d "$HOME/.gemini/config" ]]; then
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
    if [[ -d "$HOME/.clavue" ]] || command -v clavue >/dev/null 2>&1 || command -v clavue-v1 >/dev/null 2>&1; then
      setup_clavue; FOUND=1
    fi
    if [[ -d "$HOME/.grok" ]] || command -v grok >/dev/null 2>&1; then
      setup_grok; FOUND=1
    fi
    if [[ "$FOUND" -eq 0 ]]; then
      echo "未自动检测到 Antigravity / Codex / Claude Code / Cursor / Clavue / Grok，请显式指定 --agent <target>。" >&2
      exit 1
    fi
    ;;
  *)
    echo "错误：不支持的 --agent 值 '$AGENT'（可选：antigravity | codex | claude | cursor | clavue | grok | all）" >&2
    exit 2
    ;;
esac

install_gapp_aliases

echo ""
echo "=== 接入完成 ==="
echo "口令：gapp 沿用当前模型，gappne = Neon，gappcar = Carbon，gapphy = Hydrogen。"
echo "提示：请重启对应宿主应用以加载新的 MCP 工具，并确保该宿主应用已勾选在「系统设置 → 隐私与安全性 → 辅助功能」中。"
