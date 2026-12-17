#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="${GEMINIDOCK_DIR:-${GEMINI_APP_KIT_DIR:-$HOME/.local/share/geminidock}}"
PORT="${GEMINI_APP_DC_PORT:-18765}"
PASS=0
WARN=0
FAIL=0

ok()   { PASS=$((PASS+1)); printf "  [OK]   %s\n" "$1"; }
warn() { WARN=$((WARN+1)); printf "  [WARN] %s\n" "$1"; }
fail() { FAIL=$((FAIL+1)); printf "  [FAIL] %s\n" "$1"; }

VER_STR="unknown"
if [[ -f "${INSTALL_DIR}/VERSION" ]]; then
  VER_STR="$(tr -d ' \t\r\n' < "${INSTALL_DIR}/VERSION" 2>/dev/null || echo 'unknown')"
fi
echo "================================================================"
echo "  GeminiDock 环境检查 (doctor) [v${VER_STR}]"
echo "================================================================"

echo ""
echo "1. 系统与运行环境"
OS_NAME="$(uname -s)"
ARCH_NAME="$(uname -m)"
if [[ "$OS_NAME" == "Darwin" ]]; then
  MACOS_VER="$(sw_vers -productVersion 2>/dev/null || echo 'unknown')"
  MACOS_MAJOR="${MACOS_VER%%.*}"
  if [[ "$ARCH_NAME" != "arm64" ]]; then
    fail "检测到 Intel (${ARCH_NAME}) Mac：官方 /Applications/Gemini.app 仅支持 Apple Silicon (arm64)"
  elif [[ "$MACOS_MAJOR" =~ ^[0-9]+$ && "$MACOS_MAJOR" -lt 15 ]]; then
    fail "当前 macOS ${MACOS_VER} 低于 15.0：官方 /Applications/Gemini.app 最低要求 macOS 15 (Sequoia)"
  else
    ok "macOS ${MACOS_VER} (${ARCH_NAME})"
  fi
else
  fail "非 macOS 系统 (${OS_NAME})"
fi

if command -v python3 >/dev/null 2>&1; then
  PY_BIN="$(command -v python3)"
  PY_VER="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")')"
  ok "Python ${PY_VER} (${PY_BIN})"
else
  fail "未找到 python3"
fi

if command -v swiftc >/dev/null 2>&1; then
  ok "swiftc 可用 ($(swiftc --version 2>&1 | head -n 1))"
else
  warn "未检测到 swiftc（建议运行 xcode-select --install 以便本机编译避开 Gatekeeper 拦截）"
fi

echo ""
echo "2. 安装目录与二进制完整性"
if [[ -x "$INSTALL_DIR/gemini-app-run" ]]; then
  ok "主入口就绪: $INSTALL_DIR/gemini-app-run"
else
  fail "未安装 $INSTALL_DIR/gemini-app-run（请先运行 bash install.sh）"
fi
if [[ -f "$INSTALL_DIR/fleet_engine.py" ]]; then
  ok "Fleet 编排引擎就绪: $INSTALL_DIR/fleet_engine.py"
else
  fail "缺少 $INSTALL_DIR/fleet_engine.py（运行 geminidock upgrade 修复）"
fi
if [[ -f "$INSTALL_DIR/.install-meta.json" ]]; then
  META_INFO="$(python3 - "$INSTALL_DIR/.install-meta.json" <<'PY' 2>/dev/null || true
import json, sys
from pathlib import Path
try:
    d = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    print(f"mode={d.get('bootstrap_mode','?')},ref={d.get('repo_ref','?')},commit={d.get('git_commit') or '-'}")
except Exception:
    pass
PY
)"
  if [[ -n "$META_INFO" ]]; then
    ok "安装来源元信息: ${META_INFO}"
  fi
fi

if [[ -d "$HOME/.local/share/gemini-app-kit" && "$INSTALL_DIR" != "$HOME/.local/share/gemini-app-kit" ]]; then
  warn "检测到旧版安装目录 ~/.local/share/gemini-app-kit（建议运行 geminidock clean --deep 清理）"
fi

if [[ -L "$HOME/.local/bin/geminidock" && -L "$HOME/.local/bin/gemini-app-run" ]]; then
  ok "CLI 软链就绪: geminidock & gemini-app-run (~/.local/bin)"
elif [[ -L "$HOME/.local/bin/gemini-app-run" ]]; then
  ok "CLI 软链就绪: $HOME/.local/bin/gemini-app-run"
else
  warn "缺少软链 $HOME/.local/bin/geminidock / gemini-app-run"
fi

if [[ ":$PATH:" == *":$HOME/.local/bin:"* ]]; then
  ok "\$HOME/.local/bin 已在 PATH 中"
else
  warn "\$HOME/.local/bin 不在当前 PATH 中"
fi

HELPER_BIN="$INSTALL_DIR/gemini-ax-helper"
if [[ -x "$HELPER_BIN" ]]; then
  ARCHS="$(lipo -archs "$HELPER_BIN" 2>/dev/null || echo 'unknown')"
  if [[ "$ARCHS" == *"$ARCH_NAME"* ]]; then
    ok "gemini-ax-helper 架构匹配 (${ARCHS})"
  else
    fail "gemini-ax-helper 架构 (${ARCHS}) 与当前 Mac (${ARCH_NAME}) 不匹配，请运行 bash install.sh 重编"
  fi
  if xattr -p com.apple.quarantine "$HELPER_BIN" >/dev/null 2>&1; then
    warn "gemini-ax-helper 带有 com.apple.quarantine 隔离标记，可能触发 Gatekeeper 拦截（建议用 swiftc 重跑 bash install.sh）"
  else
    ok "gemini-ax-helper 无 Gatekeeper 隔离标记"
  fi
else
  fail "缺少 $HELPER_BIN"
fi

echo ""
echo "3. Gemini.app 状态"
if [[ -d "/Applications/Gemini.app" ]]; then
  GVER="$(defaults read /Applications/Gemini.app/Contents/Info.plist CFBundleShortVersionString 2>/dev/null || echo 'unknown')"
  ok "/Applications/Gemini.app 已安装 (v${GVER})"
  if pgrep -x "Gemini" >/dev/null 2>&1; then
    ok "Gemini.app 正在运行"
  else
    warn "Gemini.app 当前未运行（首次派活会自动后台拉起，也可手动先打开）"
  fi
else
  fail "未找到 /Applications/Gemini.app"
fi

echo ""
echo "4. macOS 辅助功能权限 (TCC) 与宿主进程识别"
HOST_CHAIN=""
p=$$
while [[ "$p" -gt 1 ]] 2>/dev/null; do
  comm="$(ps -o comm= -p "$p" 2>/dev/null | sed 's/^[[:space:]]*//' || true)"
  if [[ "$comm" == *".app/"* ]]; then
    app_name="$(echo "$comm" | sed -E 's#.*/([^/]+\.app)/.*#\1#')"
    HOST_CHAIN="$app_name"
  fi
  p="$(ps -o ppid= -p "$p" 2>/dev/null | tr -d ' ' || echo 1)"
done
if [[ -n "$HOST_CHAIN" ]]; then
  ok "检测到当前宿主应用: ${HOST_CHAIN}"
fi

if [[ -x "$HELPER_BIN" ]]; then
  set +e
  CHECK_OUT="$("$INSTALL_DIR/gemini-app-run" check 2>&1)"
  CHECK_RC=$?
  set -e
  if [[ "${CHECK_RC}" -eq 0 ]]; then
    ok "辅助功能权限与 Gemini.app 状态自检通过"
  else
    fail "gemini-app-run check 返回退出码 ${CHECK_RC}"
    echo "         详情: $(echo "$CHECK_OUT" | head -n 2 | tr '\n' ' ')"
    if [[ "${CHECK_RC}" -eq 10 ]]; then
      echo "         修复：打开「系统设置 → 隐私与安全性 → 辅助功能」，勾选 ${HOST_CHAIN:-当前终端/宿主应用} 与 $HELPER_BIN"
      echo "               若应用曾升级版本且开关已亮，请先「-」删除后重新「+」添加。"
    fi
  fi
fi

echo ""
echo "5. 已连接文件夹与会话复用池"
if [[ -d "$HOME/.gemini/tasks" ]]; then
  python3 - "$HOME/.gemini/tasks" <<'PY' || true
import os, sys
from pathlib import Path
root = Path(sys.argv[1])
big = []
total_b = 0
for d in sorted(root.iterdir()):
    bdir = d / "backup"
    if not bdir.is_dir():
        continue
    sz = 0
    for r, _dirs, files in os.walk(bdir):
        for fn in files:
            try:
                sz += (Path(r) / fn).lstat().st_size
            except OSError:
                pass
    total_b += sz
    mb = sz / (1024 * 1024)
    if mb >= 200:
        big.append((mb, d.name))
total_mb = total_b / (1024 * 1024)
if big:
    items = ", ".join(f"{name}({mb:.0f}MB)" for mb, name in big[:5])
    print(f"  [WARN] ~/.gemini/tasks 存在超大备份目录: {items}（建议运行 geminidock prepare-pool --rotate-stale 轮换或清理旧槽）")
elif total_mb >= 1024:
    print(f"  [WARN] ~/.gemini/tasks 备份总计 {total_mb:.0f}MB >= 1GB（建议定期清理旧任务槽位）")
else:
    print(f"  [OK]   ~/.gemini/tasks 备份体积正常（总计 {total_mb:.1f}MB）")
PY
fi

if [[ -x "$HELPER_BIN" ]]; then
  MOUNT_JSON="$("$HELPER_BIN" resolve-mount --dir "$HOME" 2>/dev/null || true)"
  python3 - "$MOUNT_JSON" <<'PY' || true
import json, os, sys
try:
    d = json.loads(sys.argv[1])
except Exception:
    print("  [WARN] 无法解析 Gemini.app 已连接文件夹")
    sys.exit(0)
folders = [os.path.realpath(p) for p in (d.get("connected_folders") or [])]
alias = d.get("active_user_alias") or ""
acct_tag = f"（账号 {alias}）" if alias else ""
if folders:
    print(f"  [OK]   Gemini.app{acct_tag} 已连接 {len(folders)} 个目录: {', '.join(folders)}")
    nested = []
    for i, a in enumerate(folders):
        pa = a if a.endswith("/") else a + "/"
        for b in folders:
            if a != b and b.startswith(pa):
                nested.append((a, b))
    if nested:
        pairs = ", ".join(f"{a} -> {b}" for a, b in nested[:3])
        print(f"  [WARN] 检测到嵌套重复连接目录 ({pairs})：子目录 exact 匹配可能绕过父挂载 .geminidock-tasks 隔离")
else:
    print(f"  [WARN] Gemini.app{acct_tag} 尚未连接任何项目父目录（运行 `geminidock connect-folder --dir ~/dev` 或将目录拖入 Gemini 窗口添加）")
PY
fi

if [[ -x "$INSTALL_DIR/gemini-app-run" ]]; then
  POOL_OUT="$("$INSTALL_DIR/gemini-app-run" pool-status 2>&1 || true)"
  if [[ "$POOL_OUT" == *"状态=idle"* ]]; then
    IDLE_CNT="$(echo "$POOL_OUT" | grep -c "状态=idle" || true)"
    ok "会话复用池存在 ${IDLE_CNT} 个空闲槽位"
  else
    warn "会话复用池暂无空闲槽位（运行 gemini-app-run prepare-pool --dir <已连父目录> --count 2）"
  fi
fi

if [[ -f "$INSTALL_DIR/geminidockd.py" ]]; then
  python3 - "$INSTALL_DIR" <<'PY' || true
import sys
sys.path.insert(0, sys.argv[1])
try:
    from geminidockd import DaemonClient
    h = DaemonClient().call("health", timeout_sec=3.0)
except Exception:
    sys.exit(0)
if isinstance(h, dict) and h.get("ok"):
    ps = h.get("pool_summary") or {}
    stale_cnt = int(ps.get("stale") or 0)
    failed_cnt = int(ps.get("failed_or_cooldown") or 0)
    if failed_cnt > 0:
        print(f"  [WARN] 检测到 {failed_cnt} 个失败/冷却/错配槽位，建议运行: geminidock clean")
    if stale_cnt > 0:
        print(f"  [WARN] 检测到 {stale_cnt} 个老化槽位 (stale)，建议运行: geminidock clean")
    try:
        pool_res = DaemonClient().call("pool_status", {}, timeout_sec=3.0)
    except Exception:
        pool_res = {}
    if isinstance(pool_res, dict):
        import os
        from pathlib import Path
        legacy_unscoped = 0
        ws_orphans = 0
        seen_mounts = set()
        for _cid, entry in (pool_res.get("conversations") or {}).items():
            if not isinstance(entry, dict):
                continue
            if int(entry.get("turns") or 0) > 0 and not str(entry.get("last_project_dir") or "").strip():
                legacy_unscoped += 1
            mdir = str(entry.get("mount_dir") or "").strip()
            if mdir:
                seen_mounts.add(os.path.realpath(mdir))
        for cf in (h.get("connected_folders") or []):
            if cf:
                seen_mounts.add(os.path.realpath(str(cf)))
        for mp in seen_mounts:
            ws = Path(mp) / ".geminidock-workspaces"
            if ws.is_dir():
                ws_orphans += sum(1 for x in ws.iterdir() if x.is_dir())
        if legacy_unscoped > 0:
            print(f"  [WARN] 检测到 {legacy_unscoped} 个跨项目历史未标记脏槽，建议运行: geminidock clean")
        if ws_orphans > 0 and not (h.get("active_tasks") or []):
            print(f"  [WARN] 检测到 {ws_orphans} 个残留 .geminidock-workspaces 临时工作区，建议运行: geminidock clean")
PY
fi

echo ""
echo "6. 宿主 Agent 集成与 MCP 握手实测"
if [[ -f "$HOME/.gemini/config/mcp_config.json" ]] && grep -q '"gemini-app"' "$HOME/.gemini/config/mcp_config.json"; then
  ok "Antigravity MCP 已配置 (~/.gemini/config/mcp_config.json)"
else
  warn "Antigravity MCP 未配置（运行 bash scripts/setup-agent.sh --agent antigravity）"
fi

if [[ -f "$HOME/.agents/skills/gemini-app/SKILL.md" ]]; then
  ok "通用 Skill 已安装 (~/.agents/skills/gemini-app/SKILL.md)"
else
  warn "通用 Skill 未安装"
fi

if [[ -d "$HOME/.gemini/config/skills/gemini-app" ]]; then
  warn "检测到 ~/.gemini/config/skills/gemini-app（可能导致 Gemini App 误读，建议移至 ~/.agents/skills/gemini-app）"
fi

if [[ -f "$HOME/.codex/config.toml" ]] && grep -q '\[mcp_servers\.gemini-app\]' "$HOME/.codex/config.toml"; then
  ok "Codex MCP 已配置 (~/.codex/config.toml)"
else
  warn "Codex MCP 未配置（运行 bash scripts/setup-agent.sh --agent codex）"
fi

if [[ -f "$INSTALL_DIR/mcp_server.py" ]]; then
  set +e
  MCP_TEST="$(python3 - "$INSTALL_DIR/mcp_server.py" <<'PY' 2>&1
import json, subprocess, sys
reqs = [
    {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"doctor","version":"1.0"}}},
    {"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}},
]
p = subprocess.run([sys.executable, sys.argv[1]], input="\n".join(json.dumps(r) for r in reqs)+"\n", text=True, capture_output=True, timeout=10)
if p.returncode != 0:
    print(p.stderr.strip()); sys.exit(1)
resps = [json.loads(l) for l in p.stdout.strip().splitlines()]
tools = [t["name"] for t in resps[1]["result"]["tools"]]
print(",".join(tools))
PY
)"
  MCP_RC=$?
  set -e
  if [[ "${MCP_RC}" -eq 0 ]]; then
    ok "mcp_server.py stdio 握手通过，暴露工具: ${MCP_TEST}"
  else
    fail "mcp_server.py 握手失败: ${MCP_TEST}"
  fi
fi

if [[ -f "$HOME/.clavue/acp-peers/gemini-desktop.json" ]]; then
  ok "Clavue 原生 ACP Peer 已配置 (~/.clavue/acp-peers/gemini-desktop.json)"
else
  warn "Clavue 原生 ACP Peer 未配置（运行 bash scripts/setup-agent.sh --agent clavue）"
fi

if [[ -f "$INSTALL_DIR/acp_server.py" && -f "$INSTALL_DIR/geminidockd.py" ]]; then
  set +e
  ACP_TEST="$(python3 - "$INSTALL_DIR/acp_server.py" <<'PY' 2>&1
import json, subprocess, sys
reqs = [
    {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":1,"clientInfo":{"name":"doctor","version":"2.0"}}},
    {"jsonrpc":"2.0","method":"initialized","params":{}},
    {"jsonrpc":"2.0","id":2,"method":"_clavue/health","params":{}},
]
p = subprocess.run([sys.executable, sys.argv[1]], input="\n".join(json.dumps(r) for r in reqs)+"\n", text=True, capture_output=True, timeout=30)
if p.returncode != 0:
    print(p.stderr.strip()); sys.exit(1)
resps = [json.loads(l) for l in p.stdout.strip().splitlines() if l.strip()]
by_id = {r.get("id"): r for r in resps}
init = by_id[1]["result"]
health = by_id[2]["result"]
assert init["protocolVersion"] == 1
assert health.get("ok") is True, health
mid = health.get("machine_id") or ""
print(f"proto={init['protocolVersion']},engine={health.get('engine')},machine_id={mid},pool_total={health.get('pool',{}).get('total')},queued={health.get('queued_count',0)}")
PY
)"
  ACP_RC=$?
  set -e
  if [[ "${ACP_RC}" -eq 0 ]]; then
    ok "geminidockd + acp_server.py ACP v1 握手与健康检查通过 (${ACP_TEST})"
  else
    fail "acp_server.py / geminidockd 检查失败: ${ACP_TEST}"
  fi
fi

if [[ -f "$INSTALL_DIR/mcp_server.py" ]]; then
  python3 - "$INSTALL_DIR/mcp_server.py" <<'PY' || true
import datetime, os, re, subprocess, sys
from pathlib import Path
mcp_path = Path(sys.argv[1])
if not mcp_path.is_file():
    sys.exit(0)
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

stale_desc = []
orphan_pids = []
for pid, ppid, lstart_str, args_str in rows:
    if str(mcp_path) not in args_str and "mcp_server.py" not in args_str:
        continue
    if ppid == "1":
        orphan_pids.append(pid)
    try:
        dt = datetime.datetime.strptime(lstart_str, "%a %b %d %H:%M:%S %Y")
        if dt.timestamp() < mtime - 2.0:
            stale_desc.append(f"{pid}({resolve_app(ppid)})")
    except Exception:
        pass
if orphan_pids:
    print(f"  [WARN] 检测到孤儿 mcp_server.py 进程 (PPID=1): PID={','.join(orphan_pids)}（运行 geminidock clean 自动清理）")
if stale_desc:
    print(f"  [WARN] 检测到升级前滞留的旧版 mcp_server.py 进程: {', '.join(stale_desc)}（请重启对应宿主应用以加载新版 12 工具）")
if not orphan_pids and not stale_desc:
    print("  [OK]   未发现滞留旧版或孤儿 mcp_server.py 进程")
PY
fi

if [[ -f "$INSTALL_DIR/templates/command-rules.md" ]]; then
  ok "命令前缀规则模板就绪: $INSTALL_DIR/templates/command-rules.md"
else
  warn "未找到命令前缀规则模板 ($INSTALL_DIR/templates/command-rules.md)"
fi

EXPECTED_VER=""
if [[ -f "$INSTALL_DIR/VERSION" ]]; then
  EXPECTED_VER="$(tr -d ' \r\n' < "$INSTALL_DIR/VERSION" 2>/dev/null || true)"
fi
RULES_FOUND=0
OUTDATED_RULES=""
DUP_RULES=""
for rf in \
  "$HOME/.gemini/config/AGENTS.md" \
  "$HOME/.cursor/rules/geminidock-commands.mdc" \
  "$HOME/.grok/rules/geminidock-commands.md" \
  "$HOME/.clavue/CLAUDE.md" \
  "$HOME/.codex/AGENTS.md" \
  "$HOME/.claude/rules/geminidock-commands.md"
do
  if [[ -f "$rf" ]] && grep -Fq "GEMINIDOCK_COMMANDS_BEGIN" "$rf" 2>/dev/null; then
    RULES_FOUND=$((RULES_FOUND + 1))
    BEGIN_CNT="$(grep -c "GEMINIDOCK_COMMANDS_BEGIN" "$rf" 2>/dev/null || echo 0)"
    if [[ "$BEGIN_CNT" -gt 1 ]]; then
      DUP_RULES="${DUP_RULES} ${rf}"
    fi
    if [[ -n "$EXPECTED_VER" ]] && ! grep -Fq "GEMINIDOCK_COMMANDS_BEGIN v${EXPECTED_VER}" "$rf" 2>/dev/null; then
      OUTDATED_RULES="${OUTDATED_RULES} ${rf}"
    fi
  fi
done
if [[ "$RULES_FOUND" -gt 0 ]]; then
  ok "已在 ${RULES_FOUND} 个宿主全局规则文件中启用命令前缀规则 (gp:/gr:/g:/gf:/gs:)"
  if [[ -n "${DUP_RULES// /}" ]]; then
    warn "以下宿主全局规则存在重复的 GEMINIDOCK 规则块:${DUP_RULES}（运行 geminidock upgrade 自动去重修复）"
  fi
  if [[ -n "${OUTDATED_RULES// /}" ]]; then
    warn "以下宿主全局规则版本落后于 v${EXPECTED_VER}:${OUTDATED_RULES}（请运行 geminidock upgrade 或 bash ${INSTALL_DIR}/scripts/setup-agent.sh --agent all 同步）"
  fi
else
  warn "尚未在任何宿主全局规则中安装命令前缀规则（运行 bash scripts/setup-agent.sh --agent all）"
fi

STRAY_RULES=""
for sf in "$HOME/.gemini/GEMINI.md" "$HOME/.claude/CLAUDE.md" "$HOME/.cursorrules" "$HOME/.grok/GROK.md"; do
  if [[ -f "$sf" ]] && grep -qE "GEMINIDOCK_COMMANDS_BEGIN|使用 Gemini App 当后台并行子代理" "$sf" 2>/dev/null; then
    STRAY_RULES="${STRAY_RULES} ${sf}"
  fi
done
if [[ -n "${STRAY_RULES// /}" ]]; then
  warn "检测到非规范位置残留 GeminiDock 规则块:${STRAY_RULES}（运行 geminidock clean 自动清理）"
fi

echo ""
echo "7. 可选联网网关 (desktop-commander)"
if launchctl list "com.gemini-app.mcp-gateway" >/dev/null 2>&1; then
  ok "LaunchAgent com.gemini-app.mcp-gateway 运行中"
  KEY_FILE="$INSTALL_DIR/mcp-gateway/apikey"
  if [[ -f "$KEY_FILE" ]]; then
    KEY="$(tr -d '\r\n' < "$KEY_FILE")"
    if python3 - "$PORT" "$KEY" <<'PY' >/dev/null 2>&1
import json, sys, urllib.request
req = urllib.request.Request(
    f"http://127.0.0.1:{sys.argv[1]}/mcp",
    data=json.dumps({"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"doctor","version":"1.0"}}}).encode(),
    headers={"Authorization": f"Bearer {sys.argv[2]}", "Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
    method="POST",
)
with urllib.request.urlopen(req, timeout=5) as r:
    assert r.status == 200
PY
    then
      ok "desktop-commander HTTP 网关 127.0.0.1:${PORT}/mcp 握手通过 (HTTP 200)"
    else
      warn "desktop-commander 网关端口 127.0.0.1:${PORT} 未响应 HTTP 200"
    fi
  fi
  if [[ -x "$INSTALL_DIR/mcp-gateway/dc-bridge.sh" ]]; then
    ok "Gemini App 本地 MCP stdio 桥接就绪: $INSTALL_DIR/mcp-gateway/dc-bridge.sh"
  fi
else
  warn "未安装可选 desktop-commander 网关（如需宿主机联网命令可运行 bash setup-mcp.sh）"
fi

echo ""
echo "================================================================"
echo "  体检汇总: PASS=${PASS}  WARN=${WARN}  FAIL=${FAIL}"
echo "================================================================"
if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
exit 0
