#!/usr/bin/env python3
"""Concurrent async stdio MCP v2 server for GeminiDock (Python 3.9+, zero third-party deps)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from geminidockd import DaemonClient  # noqa: E402

_DEFAULT_BIN = SCRIPT_DIR / "gemini-app-run"
CLI_BIN = Path(os.environ.get("GEMINI_APP_RUN_BIN") or (str(_DEFAULT_BIN) if _DEFAULT_BIN.exists() else (shutil.which("gemini-app-run") or str(_DEFAULT_BIN))))
STATE_DIR = Path(os.environ.get("GEMINI_APP_RUN_STATE_DIR", "/tmp/gemini-app-run-state"))

_STANDARD_PATHS = [
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
    str(Path.home() / ".local" / "bin"),
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
]

_STDOUT_LOCK = threading.Lock()


def _send_json(obj: dict[str, Any]) -> None:
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with _STDOUT_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    cur = [p for p in env.get("PATH", "").split(":") if p]
    for p in _STANDARD_PATHS:
        if p not in cur:
            cur.append(p)
    env["PATH"] = ":".join(cur)
    return env


def _read_version() -> str:
    vf = SCRIPT_DIR / "VERSION"
    try:
        if vf.is_file():
            v = vf.read_text(encoding="utf-8", errors="ignore").strip()
            if v:
                return v
    except OSError:
        pass
    return "3.3.1"


SERVER_INFO = {"name": "gemini-app", "version": _read_version()}
PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "submit",
        "description": "⚠️ MCP submit 不会自动推送完成通知！拿到 task_id 后严禁直接结束回合干等，必须立刻用后台命令执行 `geminidock wait <task_id...> --all --timeout 1800`（触发宿主自动唤醒并带回完整结果），或在无终端宿主中循环调用 `wait(..., wait_mode=\"until_done\", max_wait_sec=45)` 直至 `done=true`。异步非阻塞向本机 Gemini App 任务模式派发新任务或追问（约 1~2 秒返回 task_id 与 conv_id），优先复用已连接父目录暖槽（clean_repo=true 隔离交接目录与沙箱）；仅同任务短追问（<=3~4轮）传 conv_id。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dir": {"type": "string", "description": "目标项目文件夹绝对路径"},
                "brief_text": {"type": "string", "description": "任务书正文内容（传入 lanes 时可留空）"},
                "conv_id": {"type": "string", "description": "可选：已有会话 ID（支持 c_xxx 短格式或 sidebar.conversation.c_xxx 全格式，传入则在同一对话追问）", "default": ""},
                "timeout": {"type": "number", "description": "任务总超时时间（分钟），默认 15", "default": 15},
                "timeout_min": {"type": "number", "description": "timeout 的分钟别名"},
                "mode": {"type": "string", "description": "default（可编辑）或 plan（只读规划/审查）", "default": "default"},
                "clean_repo": {"type": "boolean", "description": "父目录挂载时把交接目录放到父挂载根 .geminidock-tasks 避免污染 Git 仓，默认 true", "default": True},
                "no_reserve": {"type": "boolean", "description": "一次性任务设为 true，完成后立即释放槽位回池，不保留 5 分钟", "default": False},
                "model": {"type": "string", "description": "可选：目标模型档位（carbon / neon / hydrogen / auto / strongest / fast），留空则沿用当前或按 [重]/[方案] 自动选最强", "default": ""},
                "wait_for_slot_sec": {"type": "number", "description": "当槽位全忙时最多等待秒数（默认 15，上限 45 以避开 60s MCP 超时）", "default": 15},
                "allow_folder_menu": {"type": "boolean", "description": "无空闲槽位时是否允许后台新建对话并点选文件夹菜单建槽（默认 false）", "default": False},
                "queue_if_busy": {"type": "boolean", "description": "当槽位全忙或同仓库写任务进行中时进入异步队列返回 status=queued 与 queue_position，而非直接报错", "default": True},
                "priority": {"type": "integer", "description": "队列调度优先级（1-10，默认 5，越小越先调度）", "default": 5},
                "serialize_repo_writes": {"type": "boolean", "description": "同项目目录可写任务自动串行防覆盖，只读 mode=plan 与其他项目照常并发", "default": True},
                "task_type": {"type": "string", "enum": ["auto", "plan", "review", "implement", "research"], "description": "任务画像：auto（自动识别）/ plan（只读架构规划）/ review（高置信度代码审查）/ implement（工程编码实现）/ research（激活内置 google:search/google:browse 联网深度调研）", "default": "auto"},
                "auto_context": {"type": "boolean", "description": "自动注入轻量 Git 分支/状态上下文与画像质量协议，默认 true", "default": True},
                "quality_gate": {"type": "boolean", "description": "启用严格五段式与验收证据自检（最多自动追问 2 轮），默认 false", "default": False},
                "auto_prepare": {"type": "boolean", "description": "无可用复用槽位时自动在最宽已授权父目录建槽并立即派发（默认 true）"},
                "auto_scale": {"type": "boolean", "description": "并发槽位全忙时自动弹性扩槽（最高 6 并发），实现真并发零排队（默认 true）"},
                "write_scope": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：允许修改的文件或目录范围列表；同仓库多个任务只要 write_scope 互不重叠即可真并发，且交付时自动审计越界修改",
                },
                "verify_cmd": {"type": "string", "description": "可选：宿主机验收命令（如 npm test / pytest），自动注入完整 Node/nvm/Go/Homebrew PATH；失败自动同会话修复"},
                "max_repair_turns": {"type": "integer", "description": "verify_cmd 失败或越界修改时最大自动修复轮数（默认 2）", "default": 2},
                "lanes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "prompt": {"type": "string"},
                            "write_scope": {"type": "array", "items": {"type": "string"}},
                            "verify_cmd": {"type": "string"},
                            "depends_on": {"type": "array", "items": {"type": "string"}},
                            "read_only": {"type": "boolean"},
                            "model": {"type": "string"},
                        },
                    },
                    "description": "可选：多路 DAG 并行编排（Clavue-ACP 同款 Fleet 模式），传入后返回 fleet_id 作为 task_id，按波次高并发执行并支持 CoW 隔离",
                },
                "isolation": {"type": "string", "enum": ["shared", "cow"], "description": "lanes 编排隔离模式：shared（共享工作区，要求写范围不重叠）或 cow（APFS Copy-on-Write 隔离克隆后原子回落）", "default": "shared"},
                "max_concurrency": {"type": "integer", "description": "lanes 编排最大并发数（默认 6）", "default": 6},
                "title": {"type": "string", "description": "可选任务标题", "default": ""},
            },
            "required": ["dir"],
        },
    },
    {
        "name": "wait",
        "description": "等待任务完成（同时支持普通 task_id 与 fleet_id）或流式拉取产出。默认 wait_mode=\"until_done\" 满等至终态或 max_wait_sec 到期；若返回 done=false 必须继续调用 wait 或改用后台命令 `geminidock wait <task_id...> --all --timeout 1800` 等待宿主自动唤醒，严禁干等。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "submit 返回的任务 ID（与 task_ids 二选一）"},
                "task_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：并发任务 ID 列表；传入时等价于 wait_any",
                },
                "max_wait_sec": {"type": "number", "description": "单次等待上限（秒，默认 45，建议 <= 50 以避开 60s MCP 超时）", "default": 45},
                "from_offset": {"type": "number", "description": "上次返回的 next_offset（用于 stream 模式增量拉取），默认 0", "default": 0},
                "wait_mode": {"type": "string", "enum": ["until_done", "stream"], "description": "等待模式：until_done（默认，满等至终态或超时）或 stream（有新增量立即返回）", "default": "until_done"},
                "wait_for_done": {"type": "boolean", "description": "wait_mode 的布尔兼容项，默认 true（等价于 until_done）", "default": True},
                "coalesce_ms": {"type": "integer", "description": "stream 模式增量聚合窗口（毫秒），默认 0", "default": 0},
            },
            "required": [],
        },
    },
    {
        "name": "wait_any",
        "description": "多任务并发回收（同时支持普通 task_id 与 fleet_id）：阻塞等待 task_ids 中任一任务完成（或设 wait_all=true 等全部完成）直到 max_wait_sec 到期；若仍有 pending 未完成请继续调用或挂后台 `geminidock wait`。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_ids": {"type": "array", "items": {"type": "string"}, "description": "要等待的 task_id 列表"},
                "max_wait_sec": {"type": "number", "description": "单次等待上限（秒，默认 45）", "default": 45},
                "wait_all": {"type": "boolean", "description": "是否等全部完成才返回（默认 false，任一完成即返回）", "default": False},
            },
            "required": ["task_ids"],
        },
    },
    {
        "name": "steer",
        "description": "向运行中的 Gemini App 任务中途发送改派/纠偏指令。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "正在运行的任务 ID"},
                "message": {"type": "string", "description": "新的纠偏/改派指令"},
            },
            "required": ["task_id", "message"],
        },
    },
    {
        "name": "cancel",
        "description": "停止正在运行的 Gemini App 任务并立即释放会话槽位。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "要停止的任务 ID"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "pool_status",
        "description": "查看 geminidockd 健康状态、Gemini App 已连接目录及复用会话池槽位（idle/busy/reserved）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dir": {"type": "string", "description": "可选：同时解析该目录的挂载匹配情况", "default": ""},
            },
        },
    },
    {
        "name": "prepare_pool",
        "description": "在已连接的顶层父目录（如 ~/dev，建议 count=2~3）预建后台复用会话暖槽，供所有子仓库复用；支持 rotate_stale=true 先摘除高轮次/大备份旧槽再重建。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dir": {"type": "string", "description": "已连接的父目录或项目绝对路径"},
                "count": {"type": "number", "description": "预建槽位数量，默认 2", "default": 2},
                "rotate_stale": {"type": "boolean", "description": "是否先摘除目标挂载下已标为 stale 的空闲旧槽再重建，默认 false", "default": False},
            },
            "required": ["dir"],
        },
    },
    {
        "name": "set_model",
        "description": "纯后台读取或切换 Gemini.app 当前模型档位（carbon / neon / hydrogen / auto / strongest / fast）；不传 model 时仅读取当前模型。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "model": {"type": "string", "description": "目标模型名或档位（如 carbon / neon / hydrogen / auto / strongest），留空则只读查询", "default": ""},
            },
        },
    },
    {
        "name": "release_slot",
        "description": "立即释放或重置复用会话槽位回空闲池（遇到坏槽/错配时优先传 conv_id=\"all_failed\" 自愈，支持 c_xxx / sidebar.conversation.c_xxx / all_failed / all_reserved）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conv_id": {"type": "string", "description": "会话 ID（如 c_xxx 或 sidebar.conversation.c_xxx），或 all_failed / all_reserved"},
            },
            "required": ["conv_id"],
        },
    },
    {
        "name": "dispatch",
        "description": "向本机 Gemini App 任务模式派发一件新任务并等待 result.md 完成（长任务建议改用 submit + wait 避免宿主 60s 超时）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dir": {"type": "string", "description": "目标项目文件夹绝对路径"},
                "brief_text": {"type": "string", "description": "任务书正文内容"},
                "timeout": {"type": "number", "description": "超时时间（分钟），默认 15", "default": 15},
                "timeout_min": {"type": "number", "description": "timeout 的分钟别名"},
                "mode": {"type": "string", "description": "default 或 plan（只读）", "default": "default"},
                "clean_repo": {"type": "boolean", "description": "父目录挂载时避免污染目标 Git 仓，默认 true", "default": True},
                "no_reserve": {"type": "boolean", "description": "完成后立即释槽", "default": False},
                "model": {"type": "string", "description": "可选：目标模型档位", "default": ""},
                "queue_if_busy": {"type": "boolean", "description": "槽位忙时是否自动排队等待释槽", "default": True},
                "priority": {"type": "integer", "description": "队列调度优先级（1-10，默认 5）", "default": 5},
                "serialize_repo_writes": {"type": "boolean", "description": "同项目目录写任务自动串行", "default": True},
                "background": {"type": "boolean", "description": "设为 true 时立即返回 task_id，不阻塞等待完成", "default": False},
                "wait_seconds": {"type": "number", "description": "可选：最多等待秒数，超时不杀进程直接返回 running 状态与 task_id"},
                "task_type": {"type": "string", "enum": ["auto", "plan", "review", "implement", "research"], "description": "任务画像：auto / plan / review / implement / research", "default": "auto"},
                "auto_context": {"type": "boolean", "description": "自动注入轻量 Git 上下文与画像质量协议，默认 true", "default": True},
                "quality_gate": {"type": "boolean", "description": "启用严格五段式与验收证据自检，默认 false", "default": False},
                "auto_prepare": {"type": "boolean", "description": "无可用复用槽位时自动建槽并派发（默认 true）"},
                "write_scope": {"type": "array", "items": {"type": "string"}, "description": "可选：允许修改的文件或目录范围列表"},
                "verify_cmd": {"type": "string", "description": "可选：宿主机验收命令（失败自动同会话修复）"},
                "max_repair_turns": {"type": "integer", "description": "最大自动修复轮数（默认 2）", "default": 2},
            },
            "required": ["dir", "brief_text"],
        },
    },
    {
        "name": "followup",
        "description": "在已有 Gemini App 对话（conv_id）中继续追问并等待结果。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conv_id": {"type": "string", "description": "要追问的会话 ID（支持 c_xxx 或 sidebar.conversation.c_xxx）"},
                "dir": {"type": "string", "description": "目标项目文件夹绝对路径"},
                "text": {"type": "string", "description": "追问内容"},
                "timeout": {"type": "number", "description": "超时时间（分钟），默认 15", "default": 15},
                "timeout_min": {"type": "number", "description": "timeout 的分钟别名"},
                "clean_repo": {"type": "boolean", "description": "父目录挂载时避免污染目标 Git 仓，默认 true", "default": True},
                "no_reserve": {"type": "boolean", "description": "完成后立即释槽", "default": False},
                "model": {"type": "string", "description": "可选：目标模型档位", "default": ""},
                "queue_if_busy": {"type": "boolean", "description": "槽位忙时是否自动排队等待释槽", "default": True},
                "priority": {"type": "integer", "description": "队列调度优先级（1-10，默认 5）", "default": 5},
                "serialize_repo_writes": {"type": "boolean", "description": "同项目目录写任务自动串行", "default": True},
                "background": {"type": "boolean", "description": "设为 true 时立即返回 task_id，不阻塞等待完成", "default": False},
                "wait_seconds": {"type": "number", "description": "可选：最多等待秒数，超时不杀进程直接返回 running 状态与 task_id"},
            },
            "required": ["conv_id", "dir", "text"],
        },
    },
    {
        "name": "status",
        "description": "查看 gemini-app-run 当前在跑和最近的任务状态。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "all": {"type": "boolean", "description": "是否包含全部历史任务", "default": False},
                "task_id": {"type": "string", "description": "可选：按 task_id 查询单个任务结构化状态与最新 result.md", "default": ""},
            },
        },
    },
]


def _use_daemon() -> bool:
    return os.environ.get("GEMINI_APP_RUN_NO_DAEMON", "0") != "1"


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _find_conv_id_for_result(result_path: str) -> str:
    tasks_dir = STATE_DIR / "tasks"
    if not tasks_dir.is_dir():
        return ""
    for path in sorted(tasks_dir.glob("*.json"), key=_safe_mtime, reverse=True)[:40]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("result_path") == result_path and data.get("conv_id"):
                return str(data["conv_id"])
        except Exception:
            continue
    return ""


def _run_dispatch_cli(project_dir: str, brief_text: str, timeout: float, conv_id: str = "") -> dict[str, Any]:
    with tempfile.NamedTemporaryFile("w", suffix=".md", prefix="mcp-brief-", delete=False, encoding="utf-8") as tf:
        tf.write(brief_text)
        brief_path = tf.name
    try:
        cmd = [str(CLI_BIN), "--dir", project_dir, "--brief", brief_path, "--timeout", str(timeout)]
        if conv_id:
            cmd.extend(["--conv-id", conv_id])
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                env=_subprocess_env(),
                timeout=max(60.0, float(timeout) * 60.0 + 30.0),
            )
        except subprocess.TimeoutExpired:
            return {"isError": True, "content": [{"type": "text", "text": "执行超时: gemini-app-run CLI 未在预期时间内返回"}]}
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            return {"isError": True, "content": [{"type": "text", "text": f"执行失败 (exit {proc.returncode}): {err}"}]}
        result_path = (proc.stdout or "").strip().splitlines()[-1] if (proc.stdout or "").strip() else ""
        result_text = ""
        if result_path and Path(result_path).is_file():
            result_text = Path(result_path).read_text(encoding="utf-8", errors="replace")
        found_cid = conv_id or (_find_conv_id_for_result(result_path) if result_path else "")
        payload = {"result_path": result_path, "conv_id": found_cid, "result": result_text}
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]}
    finally:
        try:
            os.unlink(brief_path)
        except OSError:
            pass


def _json_result(payload: dict[str, Any], is_error: bool = False) -> dict[str, Any]:
    return {
        "isError": is_error,
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
    }


def _run_daemon_dispatch(
    project_dir: str,
    brief_text: str,
    timeout: float,
    conv_id: str = "",
    mode: str = "default",
    clean_repo: bool = True,
    no_reserve: bool = False,
    model: str = "",
    queue_if_busy: bool = True,
    priority: int = 5,
    serialize_repo_writes: bool = True,
    progress_token: Any = None,
    background: bool = False,
    wait_seconds: float | None = None,
    task_type: str = "auto",
    auto_context: bool = True,
    quality_gate: bool = False,
    auto_prepare: bool | None = None,
    write_scope: list[str] | None = None,
    verify_cmd: str = "",
    max_repair_turns: int = 2,
) -> dict[str, Any]:
    if not _use_daemon():
        return _run_dispatch_cli(project_dir, brief_text, timeout, conv_id=conv_id)
    client = DaemonClient(STATE_DIR)
    sub_payload: dict[str, Any] = {
        "dir": project_dir,
        "brief_text": brief_text,
        "conv_id": conv_id,
        "timeout": timeout,
        "mode": mode,
        "clean_repo": clean_repo,
        "no_reserve": no_reserve,
        "model": model,
        "queue_if_busy": queue_if_busy,
        "priority": priority,
        "serialize_repo_writes": serialize_repo_writes,
        "task_type": task_type,
        "auto_context": auto_context,
        "quality_gate": quality_gate,
        "write_scope": list(write_scope or []),
        "verify_cmd": verify_cmd,
        "max_repair_turns": max_repair_turns,
    }
    if auto_prepare is not None:
        sub_payload["auto_prepare"] = auto_prepare
    sub = client.call(
        "submit_task",
        sub_payload,
        timeout_sec=180.0,
    )
    if not sub.get("ok"):
        return _json_result({"ok": False, "error": sub.get("error"), "code": sub.get("code")}, is_error=True)

    task_id = str(sub["task_id"])
    if background:
        return _json_result({
            "ok": True,
            "task_id": task_id,
            "conv_id": sub.get("conv_id") or "",
            "status": sub.get("status") or "running",
            "result_path": sub.get("result_path") or "",
            "mount_dir": sub.get("mount_dir") or "",
            "queue_position": sub.get("queue_position"),
            "queue_reason": sub.get("queue_reason"),
        })

    if wait_seconds is not None and float(wait_seconds) > 0:
        w_res = client.call(
            "wait_task",
            {"task_id": task_id, "wait_mode": "until_done", "max_wait_sec": float(wait_seconds)},
            timeout_sec=float(wait_seconds) + 15.0,
        )
        if not w_res.get("done"):
            return _json_result({
                "ok": True,
                "task_id": task_id,
                "conv_id": w_res.get("conv_id") or sub.get("conv_id") or "",
                "status": w_res.get("status") or sub.get("status") or "running",
                "result_path": w_res.get("result_path") or sub.get("result_path") or "",
                "elapsed_sec": w_res.get("elapsed_sec"),
            })
        if w_res.get("status") == "done":
            return _json_result({
                "task_id": task_id,
                "status": "done",
                "result_path": w_res.get("result_path") or sub.get("result_path"),
                "conv_id": w_res.get("conv_id") or sub.get("conv_id"),
                "dispatch_sec": sub.get("dispatch_sec"),
                "elapsed_sec": w_res.get("elapsed_sec"),
                "model_name": w_res.get("model_name") or sub.get("model_name") or "",
                "task_type": w_res.get("task_type") or sub.get("task_type") or "",
                "changed_files": w_res.get("changed_files") or [],
                "diff_stat": w_res.get("diff_stat") or "",
                "slot_turns": w_res.get("slot_turns", 0),
                "followup_recommended": w_res.get("followup_recommended", True),
                "result": w_res.get("result") or "",
            })
        return _json_result(
            {
                "ok": False,
                "task_id": task_id,
                "conv_id": w_res.get("conv_id") or sub.get("conv_id"),
                "result_path": w_res.get("result_path") or sub.get("result_path"),
                "exit_code": w_res.get("exit_code"),
                "error": w_res.get("error") or "task failed or cancelled",
            },
            is_error=True,
        )

    final_ev: dict[str, Any] = {}
    step = 0

    def on_ev(ev: dict[str, Any]) -> None:
        nonlocal final_ev, step
        etype = ev.get("event")
        if progress_token is not None and etype in ("delta", "tool_allowed", "progress", "heartbeat"):
            step += 1
            _send_json({
                "jsonrpc": "2.0",
                "method": "notifications/progress",
                "params": {
                    "progressToken": progress_token,
                    "progress": step,
                    "message": str(ev.get("text") or ev.get("tool") or ev.get("message") or etype)[:200],
                },
            })
        if etype in ("done", "error", "cancelled"):
            final_ev = ev

    client.subscribe_task(task_id, on_ev)
    if final_ev.get("event") == "done":
        return _json_result({
            "task_id": task_id,
            "result_path": final_ev.get("result_path") or sub.get("result_path"),
            "conv_id": final_ev.get("conv_id") or sub.get("conv_id"),
            "dispatch_sec": sub.get("dispatch_sec"),
            "elapsed_sec": final_ev.get("elapsed_sec"),
            "model_name": final_ev.get("model_name") or sub.get("model_name") or "",
            "task_type": final_ev.get("task_type") or sub.get("task_type") or "",
            "changed_files": final_ev.get("changed_files") or [],
            "diff_stat": final_ev.get("diff_stat") or "",
            "slot_turns": final_ev.get("slot_turns", 0),
            "followup_recommended": final_ev.get("followup_recommended", True),
            "result": final_ev.get("result") or "",
        })
    return _json_result(
        {
            "ok": False,
            "task_id": task_id,
            "conv_id": final_ev.get("conv_id") or sub.get("conv_id"),
            "result_path": final_ev.get("result_path") or sub.get("result_path"),
            "exit_code": final_ev.get("exit_code"),
            "error": final_ev.get("error") or "task failed or cancelled",
        },
        is_error=True,
    )


def _run_status(show_all: bool = False, task_id: str = "") -> dict[str, Any]:
    tid = (task_id or "").strip()
    if tid and _use_daemon():
        client = DaemonClient(STATE_DIR)
        st = client.call("task_status", {"task_id": tid}, timeout_sec=15.0)
        if not st.get("ok"):
            return _json_result(st, is_error=True)
        rp = str(st.get("result_path") or "")
        if "result" not in st:
            if rp and Path(rp).is_file():
                try:
                    st["result"] = Path(rp).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    st["result"] = ""
            else:
                st["result"] = ""
        return _json_result(st, is_error=False)
    cmd = [str(CLI_BIN), "status"]
    if show_all:
        cmd.append("--all")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, env=_subprocess_env(), timeout=30.0)
    except subprocess.TimeoutExpired:
        return {"isError": True, "content": [{"type": "text", "text": "执行超时: gemini-app-run status 超时 (30s)"}]}
    text = (proc.stdout or proc.stderr or "").strip()
    return {
        "isError": proc.returncode != 0,
        "content": [{"type": "text", "text": text or f"exit {proc.returncode}"}],
    }


def handle_request(req: dict[str, Any]) -> None:
    req_id = req.get("id") if isinstance(req, dict) else None
    try:
        _handle_request_inner(req)
    except Exception as exc:
        if req_id is not None:
            _send_json({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": f"Internal error: {exc}"}})


def _handle_request_inner(req: dict[str, Any]) -> None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "notifications/initialized" or req_id is None:
        return

    if method == "initialize":
        _send_json({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        })
        return
    if method == "ping":
        _send_json({"jsonrpc": "2.0", "id": req_id, "result": {}})
        return
    if method == "tools/list":
        _send_json({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        return
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        progress_token = (params.get("_meta") or {}).get("progressToken") if isinstance(params.get("_meta"), dict) else None
        try:
            client = DaemonClient(STATE_DIR)
            if name == "submit":
                if isinstance(args.get("lanes"), list) and args.get("lanes"):
                    fleet_payload: dict[str, Any] = {
                        "dir": args["dir"],
                        "lanes": list(args["lanes"]),
                        "isolation": str(args.get("isolation") or "shared"),
                        "max_concurrency": int(args.get("max_concurrency") or 6),
                        "model": str(args.get("model") or ""),
                        "timeout_min": float(args.get("timeout_min") if args.get("timeout_min") is not None else args.get("timeout", 15)),
                        "max_repair_turns": int(args.get("max_repair_turns") if args.get("max_repair_turns") is not None else 2),
                    }
                    res_obj = client.call("fleet_run", fleet_payload, timeout_sec=55.0)
                    res = _json_result(res_obj, is_error=not bool(res_obj.get("ok")))
                else:
                    brief_val = str(args.get("brief_text") or "")
                    if not brief_val.strip():
                        res = _json_result({"ok": False, "code": 2, "error": "brief_text or lanes is required"}, is_error=True)
                    else:
                        wait_slot = max(0.0, min(45.0, float(args.get("wait_for_slot_sec", 15))))
                        mode_val = str(args.get("mode", "default"))
                        wscope_arg = list(args.get("write_scope") or []) if isinstance(args.get("write_scope"), list) else []
                        no_res_val = bool(args["no_reserve"]) if "no_reserve" in args else (mode_val == "plan" or bool(wscope_arg))
                        sub_rpc_payload: dict[str, Any] = {
                            "dir": args["dir"],
                            "brief_text": brief_val,
                            "conv_id": str(args.get("conv_id") or ""),
                            "timeout": float(args.get("timeout_min") if args.get("timeout_min") is not None else args.get("timeout", 15)),
                            "mode": mode_val,
                            "clean_repo": bool(args.get("clean_repo", True)),
                            "no_reserve": no_res_val,
                            "model": str(args.get("model") or ""),
                            "wait_for_slot_sec": wait_slot,
                            "allow_folder_menu": bool(args.get("allow_folder_menu", False)),
                            "queue_if_busy": bool(args.get("queue_if_busy", True)),
                            "priority": int(args.get("priority", 5)),
                            "serialize_repo_writes": bool(args.get("serialize_repo_writes", True)),
                            "task_type": str(args.get("task_type") or "auto"),
                            "auto_context": bool(args.get("auto_context", True)),
                            "quality_gate": bool(args.get("quality_gate", False)),
                            "write_scope": wscope_arg,
                            "verify_cmd": str(args.get("verify_cmd") or ""),
                            "max_repair_turns": int(args.get("max_repair_turns") if args.get("max_repair_turns") is not None else 2),
                            "title": str(args.get("title") or ""),
                        }
                        if "auto_prepare" in args and args["auto_prepare"] is not None:
                            sub_rpc_payload["auto_prepare"] = bool(args["auto_prepare"])
                        if "auto_scale" in args and args["auto_scale"] is not None:
                            sub_rpc_payload["auto_scale"] = bool(args["auto_scale"])
                        res_obj = client.call("submit_task", sub_rpc_payload, timeout_sec=55.0)
                        res = _json_result(res_obj, is_error=not bool(res_obj.get("ok")))
            elif name == "wait":
                max_w = float(args.get("max_wait_sec", 45))
                if args.get("task_ids"):
                    res_obj = client.call(
                        "wait_any",
                        {
                            "task_ids": list(args["task_ids"]),
                            "max_wait_sec": max_w,
                            "wait_all": bool(args.get("wait_all", False)),
                        },
                        timeout_sec=max_w + 15.0,
                    )
                elif args.get("task_id"):
                    wait_payload: dict[str, Any] = {
                        "task_id": args["task_id"],
                        "max_wait_sec": max_w,
                        "from_offset": int(args.get("from_offset", 0)),
                        "coalesce_ms": int(args.get("coalesce_ms", 0)),
                    }
                    if "wait_mode" in args:
                        wait_payload["wait_mode"] = str(args["wait_mode"])
                    if "wait_for_done" in args:
                        wait_payload["wait_for_done"] = bool(args["wait_for_done"])
                    res_obj = client.call("wait_task", wait_payload, timeout_sec=max_w + 15.0)
                else:
                    res_obj = {"ok": False, "code": 2, "error": "task_id or task_ids is required"}
                res = _json_result(res_obj, is_error=not bool(res_obj.get("ok")))
            elif name == "wait_any":
                max_w = float(args.get("max_wait_sec", 45))
                res_obj = client.call(
                    "wait_any",
                    {
                        "task_ids": list(args.get("task_ids") or []),
                        "max_wait_sec": max_w,
                        "wait_all": bool(args.get("wait_all", False)),
                    },
                    timeout_sec=max_w + 15.0,
                )
                res = _json_result(res_obj, is_error=not bool(res_obj.get("ok")))
            elif name == "steer":
                res_obj = client.call(
                    "steer_task",
                    {"task_id": args["task_id"], "message": args["message"]},
                    timeout_sec=30.0,
                )
                res = _json_result(res_obj, is_error=not bool(res_obj.get("ok")))
            elif name == "cancel":
                res_obj = client.call("cancel_task", {"task_id": args["task_id"]}, timeout_sec=15.0)
                res = _json_result(res_obj, is_error=not bool(res_obj.get("ok")))
            elif name == "pool_status":
                req_dir = str(args.get("dir") or "").strip()
                rpc_params: dict[str, Any] = {"include_health": True}
                if req_dir:
                    rpc_params["dir"] = req_dir
                pool = client.call("pool_status", rpc_params, timeout_sec=15.0)
                health = pool.get("health") if isinstance(pool.get("health"), dict) else client.call("health", {}, timeout_sec=15.0)
                out: dict[str, Any] = {
                    "ok": bool(health.get("ok")),
                    "machine_id": pool.get("machine_id") or health.get("machine_id") or "",
                    "health": health,
                    "pool": pool.get("conversations", {}),
                    "pool_summary": pool.get("pool_summary") or health.get("pool_summary") or {},
                    "active_tasks_detail": pool.get("active_tasks_detail") or health.get("active_tasks_detail") or [],
                    "queued_tasks_detail": pool.get("queued_tasks_detail") or health.get("queued_tasks_detail") or [],
                    "queued_count": pool.get("queued_count", health.get("queued_count", 0)),
                    "queue_waiting": pool.get("queue_waiting", health.get("queue_waiting", 0)),
                }
                if req_dir:
                    out["resolve_mount"] = (
                        pool.get("resolve_mount")
                        if isinstance(pool.get("resolve_mount"), dict)
                        else client.call("resolve_mount", {"dir": req_dir}, timeout_sec=15.0)
                    )
                res = _json_result(out)
            elif name == "prepare_pool":
                res_obj = client.call(
                    "prepare_pool",
                    {
                        "dir": args["dir"],
                        "count": int(args.get("count", 2)),
                        "rotate_stale": bool(args.get("rotate_stale", False)),
                    },
                    timeout_sec=120.0,
                )
                res = _json_result(res_obj, is_error=not bool(res_obj.get("ok")))
            elif name == "set_model":
                target_model = str(args.get("model") or "").strip()
                if not target_model:
                    res_obj = client.call("read_model", {}, timeout_sec=10.0)
                else:
                    res_obj = client.call("set_model", {"model": target_model}, timeout_sec=25.0)
                res = _json_result(res_obj, is_error=not bool(res_obj.get("ok")))
            elif name == "release_slot":
                res_obj = client.call("release_slot", {"conv_id": str(args["conv_id"])}, timeout_sec=10.0)
                res = _json_result(res_obj, is_error=not bool(res_obj.get("ok")))
            elif name == "dispatch":
                mode_val = str(args.get("mode", "default"))
                no_res_val = bool(args["no_reserve"]) if "no_reserve" in args else (mode_val == "plan")
                t_val = float(args.get("timeout_min") if args.get("timeout_min") is not None else args.get("timeout", 15))
                w_sec = float(args["wait_seconds"]) if args.get("wait_seconds") is not None else None
                res = _run_daemon_dispatch(
                    args["dir"],
                    args["brief_text"],
                    t_val,
                    mode=mode_val,
                    clean_repo=bool(args.get("clean_repo", True)),
                    no_reserve=no_res_val,
                    model=str(args.get("model") or ""),
                    queue_if_busy=bool(args.get("queue_if_busy", True)),
                    priority=int(args.get("priority", 5)),
                    serialize_repo_writes=bool(args.get("serialize_repo_writes", True)),
                    progress_token=progress_token,
                    background=bool(args.get("background", False)),
                    wait_seconds=w_sec,
                    task_type=str(args.get("task_type") or "auto"),
                    auto_context=bool(args.get("auto_context", True)),
                    quality_gate=bool(args.get("quality_gate", False)),
                    auto_prepare=(bool(args["auto_prepare"]) if "auto_prepare" in args and args["auto_prepare"] is not None else None),
                    write_scope=(list(args.get("write_scope") or []) if isinstance(args.get("write_scope"), list) else None),
                    verify_cmd=str(args.get("verify_cmd") or ""),
                    max_repair_turns=int(args.get("max_repair_turns") if args.get("max_repair_turns") is not None else 2),
                )
            elif name == "followup":
                t_val = float(args.get("timeout_min") if args.get("timeout_min") is not None else args.get("timeout", 15))
                w_sec = float(args["wait_seconds"]) if args.get("wait_seconds") is not None else None
                res = _run_daemon_dispatch(
                    args["dir"],
                    args["text"],
                    t_val,
                    conv_id=args["conv_id"],
                    clean_repo=bool(args.get("clean_repo", True)),
                    no_reserve=bool(args.get("no_reserve", False)),
                    model=str(args.get("model") or ""),
                    queue_if_busy=bool(args.get("queue_if_busy", True)),
                    priority=int(args.get("priority", 5)),
                    serialize_repo_writes=bool(args.get("serialize_repo_writes", True)),
                    progress_token=progress_token,
                    background=bool(args.get("background", False)),
                    wait_seconds=w_sec,
                )
            elif name == "status":
                res = _run_status(bool(args.get("all", False)), task_id=str(args.get("task_id") or ""))
            else:
                _send_json({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {name}"}})
                return
            _send_json({"jsonrpc": "2.0", "id": req_id, "result": res})
        except Exception as exc:
            _send_json({"jsonrpc": "2.0", "id": req_id, "result": _json_result({"ok": False, "error": str(exc)}, is_error=True)})
        return

    _send_json({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})


def main() -> int:
    pool = ThreadPoolExecutor(max_workers=16)
    futures = []
    try:
        while True:
            raw = sys.stdin.readline()
            if not raw:
                break
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                _send_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}})
                continue
            if not isinstance(req, dict):
                _send_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: expected JSON object"}})
                continue
            futures = [f for f in futures if not f.done()]
            futures.append(pool.submit(handle_request, req))
        for fut in futures:
            try:
                fut.result()
            except Exception:
                pass
    finally:
        pool.shutdown(wait=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
