#!/usr/bin/env bash
# 把旧版 GeminiDock 写进宿主的错误规则、技能和工具缓存清掉，
# 再按上游 hejingzhouai/geminidock 重新接入：MCP 只有 dispatch / followup / status。
set -euo pipefail

DRY_RUN=0
case "${1:-}" in
  "") ;;
  --dry-run) DRY_RUN=1 ;;
  -h|--help)
    cat <<'EOF'
用法: geminidock restore [--dry-run]

纠正本机被旧版 GeminiDock 改错的宿主配置，并按上游用法重新接入。

会处理:
  - 删除命令前缀规则块（GEMINIDOCK_COMMANDS_BEGIN ... END）
  - 删除旧规则文件、ACP peer、geminidockd / geminidock-acp 软链、shell 快捷方式
  - 删除仍描述 submit / geminidockd 的 MCP 工具缓存
  - 重新运行 scripts/setup-agent.sh --agent all
  - 把官方 gemini-app Skill 装回 ~/.grok/skills（Grok 不在上游 setup-agent 列表里）

不改聊天记录、日志、数据库，也不改其它项目源码。
EOF
    exit 0
    ;;
  *)
    echo "未知参数: $1（可用 --dry-run 或 --help）" >&2
    exit 2
    ;;
esac

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
export RESTORE_DRY_RUN="$DRY_RUN"
export RESTORE_INSTALL_DIR="$INSTALL_DIR"

python3 - <<'PY'
import os, re, shutil, sys
from pathlib import Path

dry = os.environ.get("RESTORE_DRY_RUN") == "1"
home = Path.home()
block_re = re.compile(
    r"(?ms)<!--\s*GEMINIDOCK_COMMANDS_BEGIN.*?<!--\s*GEMINIDOCK_COMMANDS_END\s*-->\s*"
)
legacy_re = re.compile(
    r"(?ms)^## 使用 Gemini App 当后台并行子代理[^\n]*\n(?:(?!^##\s).*\n?)*"
)
shortcut_re = re.compile(r"geminidock/scripts/shell-shortcuts\.sh")
text_suffixes = {".md", ".mdc", ".txt", ".toml", ".json", ".zsh", ".sh", ".bash"}
text_names = {"AGENTS.md", "CLAUDE.md", ".zshrc", ".zprofile", ".bashrc", ".bash_profile"}
skip_dirs = {
    ".git", "node_modules", "projects", "sessions", "logs", "log",
    "Cache", "Caches", "mcps", "conversations", "history",
}
actions = []

def note(msg: str) -> None:
    actions.append(msg)
    print(("would " if dry else "") + msg)

def strip_text(text: str) -> str:
    text = block_re.sub("", text)
    text = legacy_re.sub("", text)
    lines = []
    for line in text.splitlines(True):
        if shortcut_re.search(line) or line.strip() == "# GeminiDock shell shortcuts":
            continue
        lines.append(line)
    return "".join(lines)

def rewrite(path: Path) -> None:
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 1_500_000:
            return
        original = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return
    if "GEMINIDOCK_COMMANDS_BEGIN" not in original and "使用 Gemini App 当后台并行子代理" not in original and "shell-shortcuts.sh" not in original:
        return
    updated = strip_text(original)
    if updated == original:
        return
    if not updated.strip():
        note(f"delete {path} (only old GeminiDock rules)")
        if not dry:
            path.unlink()
        return
    note(f"strip old GeminiDock rules from {path}")
    if not dry:
        path.write_text(updated, encoding="utf-8")

def walk_config(root: Path) -> None:
    if not root.exists():
        return
    if root.is_file():
        rewrite(root)
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs and not d.startswith(".")]
        if len(Path(dirpath).relative_to(root).parts) > 5:
            dirnames.clear()
        for name in filenames:
            path = Path(dirpath) / name
            if path.suffix in text_suffixes or path.suffix == ".bak" or path.name in text_names or "geminidock-commands" in path.name:
                rewrite(path)

config_roots = [
    home / ".grok" / "rules",
    home / ".grok" / "skills",
    home / ".claude",
    home / ".cursor" / "rules",
    home / ".codex",
    home / ".gemini" / "config",
    home / ".agents",
    home / ".clavue",
    home / ".zshrc",
    home / ".zprofile",
    home / ".bashrc",
    home / ".bash_profile",
]
for root in config_roots:
    walk_config(root)

fixed_paths = [
    home / ".grok" / "rules" / "geminidock-commands.md",
    home / ".grok" / "rules" / "geminidock-commands.md.bak",
    home / ".claude" / "rules" / "geminidock-commands.md",
    home / ".claude" / "rules" / "geminidock-commands.md.bak",
    home / ".cursor" / "rules" / "geminidock-commands.mdc",
    home / ".cursor" / "rules" / "geminidock-commands.mdc.bak",
    home / ".clavue" / "acp-peers" / "gemini-desktop.json",
    home / ".local" / "bin" / "geminidockd",
    home / ".local" / "bin" / "geminidock-acp",
    home / "dev" / ".geminidock-tasks",
]
for path in fixed_paths:
    if path.exists() or path.is_symlink():
        note(f"delete {path}")
        if not dry:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()

nested_skill = home / ".gemini" / "config" / "skills" / "gemini-app"
if nested_skill.exists():
    note(f"delete {nested_skill} (upstream forbids this skill path)")
    if not dry:
        shutil.rmtree(nested_skill)

def stale_tool_cache(path: Path) -> bool:
    if not path.is_dir():
        return False
    jsons = list(path.glob("*.json")) + list(path.glob("tools/*.json"))
    names = {p.name for p in jsons}
    if names.intersection({"submit.json", "steer.json", "wait.json", "cancel.json"}):
        return True
    for child in jsons:
        try:
            if "geminidockd" in child.read_text(encoding="utf-8", errors="ignore"):
                return True
        except OSError:
            continue
    return False

cache_dirs = [home / ".gemini" / "antigravity-cli" / "mcp" / "gemini-app"]
cursor_projects = home / ".cursor" / "projects"
if cursor_projects.is_dir():
    for path in cursor_projects.glob("*/mcps/*gemini-app"):
        cache_dirs.append(path)
for path in cache_dirs:
    if stale_tool_cache(path):
        note(f"delete stale MCP tool cache {path}")
        if not dry:
            shutil.rmtree(path)

print(f"config fixes: {len(actions)}")
if not actions:
    print("no leftover v3 rule files or tool caches")
sys.exit(0)
PY

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[dry-run] 将运行: bash $INSTALL_DIR/scripts/setup-agent.sh --agent all"
  echo "[dry-run] 将用官方 Skill 覆盖 ~/.grok/skills/gemini-app"
  exit 0
fi

echo "=== 按上游重新接入宿主 ==="
bash "$INSTALL_DIR/scripts/setup-agent.sh" --agent all

if [[ -d "$INSTALL_DIR/skills/gemini-app" ]]; then
  rm -rf "$HOME/.grok/skills/gemini-app"
  mkdir -p "$HOME/.grok/skills/gemini-app"
  cp -R "$INSTALL_DIR/skills/gemini-app/." "$HOME/.grok/skills/gemini-app/"
  echo "✓ 已安装官方 Skill: $HOME/.grok/skills/gemini-app/SKILL.md"
fi

python3 - <<'PY'
import os
from pathlib import Path
home = Path.home()
roots = [
    home / ".grok" / "rules", home / ".claude", home / ".cursor" / "rules",
    home / ".codex", home / ".gemini" / "config", home / ".agents", home / ".clavue",
]
left = []
for root in roots:
    if not root.exists():
        continue
    if root.is_file():
        files = [root]
    else:
        files = [p for p in root.rglob("*") if p.is_file() and p.stat().st_size < 1_500_000 and "projects" not in p.parts and "sessions" not in p.parts]
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        if "GEMINIDOCK_COMMANDS_BEGIN" in text or "shell-shortcuts.sh" in text or "使用 Gemini App 当后台并行子代理" in text:
            left.append(str(path))
            continue
        for line in text.splitlines():
            if "geminidockd" in line and "不要" not in line:
                left.append(str(path))
                break
if left:
    print("仍有旧规则残留:")
    for item in left:
        print("  " + item)
    raise SystemExit(1)
print("✓ 宿主配置里只剩 gapp 口令。旧版命令前缀规则已经清掉。")
PY

echo ""
echo "恢复完成。请完全退出并重开 Antigravity、Codex、Cursor、Grok，让它们重新加载 MCP。"
echo "正确用法只有三个工具: dispatch、followup、status。长任务用 status(task_id=...) 回收，不要再调用 submit / wait / geminidockd。"
