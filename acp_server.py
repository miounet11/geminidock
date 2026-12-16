#!/usr/bin/env python3
"""
acp_server.py (geminidock-acp): Standard ACP v1 NDJSON stdio server for Gemini Desktop.

Bridges ACP clients (clavue peers/acp-fleet/FleetRun, lulumina, etc.) to the
persistent local `geminidockd` daemon driving `/Applications/Gemini.app`.
Zero third-party dependencies (Python 3.9+).
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from geminidockd import DaemonClient, normalize_conv_id  # noqa: E402

def _read_version() -> str:
    vf = SCRIPT_DIR / "VERSION"
    try:
        if vf.is_file():
            v = vf.read_text(encoding="utf-8", errors="ignore").strip()
            if v:
                return v
    except OSError:
        pass
    return "3.1.0"


ACP_PROTOCOL_VERSION = 1
SERVER_VERSION = _read_version()

_STDOUT_LOCK = threading.Lock()


def _send_json(obj: dict[str, Any]) -> None:
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with _STDOUT_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def _send_result(req_id: Any, result: Any) -> None:
    if req_id is None:
        return
    _send_json({"jsonrpc": "2.0", "id": req_id, "result": result})


def _send_error(req_id: Any, code: int, message: str, data: Any = None, allow_null_id: bool = False) -> None:
    if req_id is None and not allow_null_id:
        return
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    _send_json({"jsonrpc": "2.0", "id": req_id, "error": err})


def _notify(method: str, params: dict[str, Any]) -> None:
    _send_json({"jsonrpc": "2.0", "method": method, "params": params})


def _iso_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _git_status_map(cwd: str) -> dict[str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        if proc.returncode != 0:
            return {}
        out: dict[str, str] = {}
        for ln in proc.stdout.splitlines():
            if len(ln) >= 4:
                out[ln[3:].strip()] = ln[:2]
        return out
    except Exception:
        return {}


def _diff_git_changed_files(before: dict[str, str], after: dict[str, str]) -> list[str]:
    changed = []
    for path, st in after.items():
        if before.get(path) != st:
            changed.append(path)
    return sorted(changed)


def _extract_prompt_text(blocks: Any) -> str:
    if isinstance(blocks, str):
        return blocks
    if not isinstance(blocks, list):
        return ""
    parts: list[str] = []
    for blk in blocks:
        if isinstance(blk, str):
            parts.append(blk)
        elif isinstance(blk, dict):
            btype = blk.get("type", "")
            if btype == "text" and isinstance(blk.get("text"), str):
                parts.append(blk["text"])
            elif isinstance(blk.get("resource"), dict) and isinstance(blk["resource"].get("text"), str):
                uri = blk["resource"].get("uri") or blk.get("uri") or ""
                prefix = f"[Resource: {uri}]\n" if uri else ""
                parts.append(prefix + blk["resource"]["text"])
    return "\n\n".join(p for p in parts if p)


class ACPSession:
    def __init__(
        self,
        session_id: str,
        cwd: str,
        mount_dir: str,
        mode: str = "default",
        conv_id: str = "",
        timeout_min: float = 15.0,
        clean_repo: bool = True,
        model: str = "",
        meta: dict[str, Any] | None = None,
    ):
        self.session_id = session_id
        self.cwd = cwd
        self.mount_dir = mount_dir
        self.mode = mode
        self.conv_id = conv_id
        self.timeout_min = timeout_min
        self.clean_repo = clean_repo
        self.model = model
        self.meta = meta or {}
        self.active_task_id = ""
        self.turns = 0
        self.lock = threading.Lock()


class ACPServer:
    def __init__(self, daemon: DaemonClient | None = None):
        self.daemon = daemon or DaemonClient()
        self._sessions_lock = threading.Lock()
        self._sessions: dict[str, ACPSession] = {}

    def _config_options(self, sess: ACPSession) -> list[dict[str, Any]]:
        return [
            {
                "id": "mode",
                "name": "Mode",
                "category": "mode",
                "type": "select",
                "currentValue": sess.mode,
                "options": [
                    {"value": "default", "name": "Workspace Write", "description": "Read and write files in workspace"},
                    {"value": "plan", "name": "Read-Only Plan & Review", "description": "Analyze and plan without editing repo files"},
                ],
            },
            {
                "id": "timeout_min",
                "name": "Timeout (minutes)",
                "category": "timeout",
                "type": "select",
                "currentValue": str(int(sess.timeout_min)),
                "options": [
                    {"value": "5", "name": "5 min"},
                    {"value": "15", "name": "15 min"},
                    {"value": "30", "name": "30 min"},
                ],
            },
            {
                "id": "clean_repo",
                "name": "Clean Repo Handoff",
                "category": "isolation",
                "type": "select",
                "currentValue": "true" if sess.clean_repo else "false",
                "options": [
                    {"value": "true", "name": "Mount root .geminidock-tasks (no git dirt)"},
                    {"value": "false", "name": "Project .gemini-task"},
                ],
            },
            {
                "id": "model",
                "name": "Model Tier",
                "category": "model",
                "type": "select",
                "currentValue": sess.model or "auto",
                "options": [
                    {"value": "", "name": "Keep Current / Auto ([重]/[方案] -> Strongest)"},
                    {"value": "strongest", "name": "Strongest (Carbon / Neon)"},
                    {"value": "carbon", "name": "Carbon"},
                    {"value": "neon", "name": "Neon"},
                    {"value": "hydrogen", "name": "Hydrogen"},
                    {"value": "auto", "name": "Auto"},
                ],
            },
        ]

    def handle(self, req: dict[str, Any]) -> None:
        req_id = req.get("id")
        try:
            self._handle_inner(req)
        except Exception as exc:
            _send_error(req_id, -32603, f"Internal error: {exc}")

    def _handle_inner(self, req: dict[str, Any]) -> None:
        method = str(req.get("method") or "")
        req_id = req.get("id")
        params = req.get("params") or {}

        if method in ("initialized", "notifications/initialized"):
            return

        if method == "initialize":
            _send_result(req_id, {
                "protocolVersion": ACP_PROTOCOL_VERSION,
                "agentInfo": {
                    "name": "geminidock-acp",
                    "title": "Gemini Desktop (ACP)",
                    "version": SERVER_VERSION,
                },
                "agentCapabilities": {
                    "loadSession": True,
                    "promptCapabilities": {
                        "image": False,
                        "audio": False,
                        "embeddedContext": True,
                    },
                    "sessionCapabilities": {
                        "list": {},
                        "load": {},
                        "resume": {},
                        "close": {},
                        "additionalDirectories": {},
                    },
                    "_meta": {
                        "steering": True,
                        "engine": "gemini-desktop",
                    },
                },
                "authMethods": [],
            })
            return

        if method == "ping":
            _send_result(req_id, {})
            return

        if method == "_clavue/health":
            try:
                h = self.daemon.call("health", {}, timeout_sec=15.0)
                h["engine"] = "gemini-desktop"
                _send_result(req_id, h)
            except Exception as exc:
                _send_error(req_id, -32603, f"geminidockd health failed: {exc}")
            return

        if method == "session/new":
            cwd = str(params.get("cwd") or os.getcwd())
            meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
            try:
                rm = self.daemon.call("resolve_mount", {"dir": cwd}, timeout_sec=15.0)
            except Exception as exc:
                _send_error(req_id, -32603, f"geminidockd resolve_mount failed: {exc}")
                return
            if not rm.get("ok") or rm.get("folder_mode") == "unconnected":
                _send_error(
                    req_id,
                    -32002,
                    f"目标目录 {cwd} 不在 Gemini.app 已连接文件夹内，请先运行 `geminidock connect-folder --dir {Path(cwd).parent}`（或从 Finder 拖入 Gemini 窗口 / 在 ⌘, 搜索「关联的文件夹」）完成一次授权。",
                )
                return

            mode = str(meta.get("mode") or "default")
            if mode not in ("default", "plan"):
                mode = "default"
            timeout_min = 15.0
            if meta.get("wallTimeoutMs"):
                try:
                    timeout_min = max(1.0, float(meta["wallTimeoutMs"]) / 60000.0)
                except (ValueError, TypeError):
                    pass
            elif meta.get("timeoutMs"):
                try:
                    timeout_min = max(1.0, float(meta["timeoutMs"]) / 60000.0)
                except (ValueError, TypeError):
                    pass
            clean_repo = bool(meta.get("cleanRepo", True))
            model = str(meta.get("model") or "").strip()

            sid = "gd_" + uuid.uuid4().hex[:12]
            mount_dir = str(rm.get("mount_dir") or cwd)
            sess = ACPSession(
                session_id=sid,
                cwd=os.path.realpath(cwd),
                mount_dir=mount_dir,
                mode=mode,
                timeout_min=timeout_min,
                clean_repo=clean_repo,
                model=model,
                meta=meta,
            )
            with self._sessions_lock:
                self._sessions[sid] = sess

            _send_result(req_id, {
                "sessionId": sid,
                "modes": {
                    "currentModeId": sess.mode,
                    "availableModes": [
                        {"id": "default", "name": "Workspace Write", "description": "Read and write files in workspace"},
                        {"id": "plan", "name": "Read-Only Plan & Review", "description": "Analyze and plan without editing repo files"},
                    ],
                },
                "configOptions": self._config_options(sess),
            })
            return

        if method in ("session/load", "session/resume"):
            sid = str(params.get("sessionId") or "").strip()
            if not sid:
                _send_error(req_id, -32602, "sessionId is required")
                return
            with self._sessions_lock:
                sess = self._sessions.get(sid)
            if sess is None:
                cwd = str(params.get("cwd") or os.getcwd())
                norm_sid = normalize_conv_id(sid)
                conv_id = norm_sid if norm_sid.startswith("sidebar.conversation.") else ""
                rm = self.daemon.call("resolve_mount", {"dir": cwd}, timeout_sec=15.0)
                if not rm.get("ok") or rm.get("folder_mode") == "unconnected":
                    _send_error(req_id, -32002, f"session {sid} not found and cwd {cwd} is unconnected")
                    return
                sess = ACPSession(
                    session_id=sid,
                    cwd=os.path.realpath(cwd),
                    mount_dir=str(rm.get("mount_dir") or cwd),
                    conv_id=conv_id,
                )
                with self._sessions_lock:
                    self._sessions[sid] = sess
            _send_result(req_id, {
                "sessionId": sess.session_id,
                "modes": {
                    "currentModeId": sess.mode,
                    "availableModes": [
                        {"id": "default", "name": "Workspace Write"},
                        {"id": "plan", "name": "Read-Only Plan & Review"},
                    ],
                },
                "configOptions": self._config_options(sess),
            })
            return

        if method == "session/list":
            with self._sessions_lock:
                items = [
                    {
                        "sessionId": s.session_id,
                        "cwd": s.cwd,
                        "convId": s.conv_id,
                        "mode": s.mode,
                        "turns": s.turns,
                    }
                    for s in self._sessions.values()
                ]
            _send_result(req_id, {"sessions": items})
            return

        if method == "session/set_mode":
            sid = str(params.get("sessionId") or "")
            mode_id = str(params.get("modeId") or "default")
            with self._sessions_lock:
                sess = self._sessions.get(sid)
            if sess is None:
                _send_error(req_id, -32002, f"session {sid} not found")
                return
            sess.mode = "plan" if mode_id == "plan" else "default"
            _notify("session/update", {
                "sessionId": sid,
                "update": {"sessionUpdate": "current_mode_update", "currentModeId": sess.mode},
            })
            _send_result(req_id, {})
            return

        if method == "session/set_config_option":
            sid = str(params.get("sessionId") or "")
            cid = str(params.get("configId") or "")
            val = str(params.get("value") or "")
            with self._sessions_lock:
                sess = self._sessions.get(sid)
            if sess is None:
                _send_error(req_id, -32002, f"session {sid} not found")
                return
            if cid == "mode":
                sess.mode = "plan" if val == "plan" else "default"
            elif cid == "timeout_min":
                try:
                    sess.timeout_min = max(1.0, float(val))
                except ValueError:
                    pass
            elif cid == "clean_repo":
                sess.clean_repo = val.lower() in ("1", "true", "yes")
            elif cid == "model":
                sess.model = "" if val.strip().lower() in ("", "keep") else val.strip()
                if sess.model:
                    try:
                        self.daemon.call("set_model", {"model": sess.model}, timeout_sec=20.0)
                    except Exception:
                        pass
            _send_result(req_id, {"configOptions": self._config_options(sess)})
            return

        if method == "session/prompt":
            self._handle_prompt(req_id, params)
            return

        if method in ("session/steer", "_clavue/steer"):
            sid = str(params.get("sessionId") or "")
            msg = str(params.get("message") or "").strip()
            with self._sessions_lock:
                sess = self._sessions.get(sid)
            if sess is None or not sess.active_task_id:
                _send_error(req_id, -32002, f"no active task for session {sid}")
                return
            res = self.daemon.call("steer_task", {"task_id": sess.active_task_id, "message": msg}, timeout_sec=30.0)
            if res.get("ok"):
                _send_result(req_id, res)
            else:
                _send_error(req_id, -32603, res.get("error") or "steer failed")
            return

        if method == "session/cancel":
            sid = str(params.get("sessionId") or "")
            with self._sessions_lock:
                sess = self._sessions.get(sid)
            if sess is None:
                _send_result(req_id, {"cancelled": False})
                return
            if sess.active_task_id:
                self.daemon.call("cancel_task", {"task_id": sess.active_task_id}, timeout_sec=15.0)
            _send_result(req_id, {"cancelled": True})
            return

        if method in ("session/status", "_clavue/session_status"):
            sid = str(params.get("sessionId") or "")
            with self._sessions_lock:
                sess = self._sessions.get(sid)
            if sess is None:
                _send_error(req_id, -32002, f"session {sid} not found")
                return
            _send_result(req_id, {
                "sessionId": sess.session_id,
                "convId": sess.conv_id,
                "activeTaskId": sess.active_task_id,
                "turns": sess.turns,
                "mode": sess.mode,
            })
            return

        if method == "session/close":
            sid = str(params.get("sessionId") or "")
            with self._sessions_lock:
                sess = self._sessions.pop(sid, None)
            if sess is not None:
                if sess.active_task_id:
                    try:
                        self.daemon.call("cancel_task", {"task_id": sess.active_task_id}, timeout_sec=10.0)
                    except Exception:
                        pass
                if sess.conv_id:
                    try:
                        self.daemon.call("release_slot", {"conv_id": sess.conv_id}, timeout_sec=10.0)
                    except Exception:
                        pass
            _send_result(req_id, {"closed": True})
            return

        _send_error(req_id, -32601, f"Method not found: {method}")

    def _handle_prompt(self, req_id: Any, params: dict[str, Any]) -> None:
        sid = str(params.get("sessionId") or "")
        with self._sessions_lock:
            sess = self._sessions.get(sid)
        if sess is None:
            _send_error(req_id, -32002, f"session {sid} not found")
            return

        prompt_text = _extract_prompt_text(params.get("prompt"))
        if not prompt_text.strip():
            _send_error(req_id, -32602, "prompt text is empty")
            return

        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        merged_meta = {**sess.meta, **meta}
        constraints: list[str] = []
        if merged_meta.get("readOnly") and sess.mode != "plan":
            constraints.append("【只读模式】严禁修改、新建或删除任何项目文件。")
        if merged_meta.get("forbidGitCommit"):
            constraints.append("禁止执行 git commit 或 git push。")
        if isinstance(merged_meta.get("writeScope"), list) and merged_meta["writeScope"]:
            constraints.append("允许修改范围（writeScope）：" + ", ".join(str(x) for x in merged_meta["writeScope"]))
        constraints.append(
            "重要交接要求：无论题目是否要求不调用工具，都必须将最终回复内容写入本任务目录的 result.md"
            "（只写最终回复正文，不加额外套话），并在最后一行单独写 DONE。"
        )

        timeout_min = sess.timeout_min
        if meta.get("wallTimeoutMs"):
            try:
                timeout_min = max(0.5, float(meta["wallTimeoutMs"]) / 60000.0)
            except (ValueError, TypeError):
                pass

        with sess.lock:
            git_before = _git_status_map(sess.cwd)
            write_scope = merged_meta.get("writeScope") if isinstance(merged_meta.get("writeScope"), list) else []
            verify_cmd = str(merged_meta.get("verifyCmd") or "").strip()
            try:
                max_repair_turns = max(0, min(5, int(merged_meta.get("maxRepairTurns") if merged_meta.get("maxRepairTurns") is not None else 2)))
            except (ValueError, TypeError):
                max_repair_turns = 2
            task_type = str(merged_meta.get("taskType") or "auto").strip()
            if "noReserve" in merged_meta:
                no_reserve = bool(merged_meta["noReserve"])
            else:
                no_reserve = bool(write_scope or merged_meta.get("readOnly") or sess.mode == "plan")
            sub_payload: dict[str, Any] = {
                "dir": sess.cwd,
                "brief_text": prompt_text,
                "conv_id": sess.conv_id,
                "timeout": timeout_min,
                "mode": sess.mode,
                "task_type": task_type,
                "clean_repo": sess.clean_repo,
                "no_reserve": no_reserve,
                "model": sess.model,
                "queue_if_busy": True,
                "serialize_repo_writes": True,
                "write_scope": write_scope,
                "verify_cmd": verify_cmd,
                "max_repair_turns": max_repair_turns,
                "auto_prepare": True,
                "auto_scale": True,
                "extra_constraints": "\n".join(constraints),
            }
            try:
                sub = self.daemon.call("submit_task", sub_payload, timeout_sec=180.0)
            except Exception as exc:
                _send_error(req_id, -32603, f"submit_task failed: {exc}")
                return

            if not sub.get("ok"):
                _send_error(req_id, -32603, sub.get("error") or "dispatch failed", {"code": sub.get("code")})
                return

            task_id = str(sub["task_id"])
            sess.conv_id = str(sub.get("conv_id") or sess.conv_id)
            sess.active_task_id = task_id

            seq = 0
            started = time.monotonic()
            ttfb_ms: int | None = None
            final_ev: dict[str, Any] = {}

            def send_progress(event_type: str, liveness: str) -> None:
                nonlocal seq
                seq += 1
                payload: dict[str, Any] = {
                    "schema_version": 1,
                    "sessionId": sid,
                    "seq": seq,
                    "ts": _iso_now(),
                    "eventType": event_type,
                    "liveness": liveness,
                    "waitingSeconds": int(time.monotonic() - started),
                }
                if ttfb_ms is not None:
                    payload["ttfbMs"] = ttfb_ms
                _notify("_clavue/progress", payload)

            if sub.get("status") == "queued":
                q_pos = sub.get("queue_position", 1)
                q_reason = str(sub.get("queue_reason") or "pool_busy")
                _notify("session/update", {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_thought_chunk",
                        "content": {"type": "text", "text": f"[geminidock] 任务已进入队列（第 {q_pos} 位，原因：{q_reason}）\n"},
                    },
                })
                send_progress("queued", "queued")
            else:
                send_progress("dispatched", "waiting_first_byte")

            def on_event(ev: dict[str, Any]) -> None:
                nonlocal ttfb_ms, final_ev
                if ev.get("conv_id"):
                    sess.conv_id = str(ev["conv_id"])
                etype = ev.get("event")
                if etype == "delta":
                    txt = str(ev.get("text") or "")
                    if txt:
                        if ttfb_ms is None:
                            ttfb_ms = max(1, int((time.monotonic() - started) * 1000))
                        _notify("session/update", {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": txt},
                            },
                        })
                        send_progress("delta", "streaming")
                elif etype == "tool_allowed":
                    tool_name = str(ev.get("tool") or "tool")
                    tc_id = f"tc_{uuid.uuid4().hex[:8]}"
                    _notify("session/update", {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": tc_id,
                            "title": tool_name,
                            "kind": "execute",
                            "status": "completed",
                        },
                    })
                    send_progress("tool_allowed", "running_tool")
                elif etype == "progress":
                    liveness = str(ev.get("liveness") or "streaming")
                    msg_txt = str(ev.get("message") or "progress")
                    if liveness in ("editing_files", "repairing"):
                        if ttfb_ms is None:
                            ttfb_ms = max(1, int((time.monotonic() - started) * 1000))
                        _notify("session/update", {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "agent_thought_chunk",
                                "content": {"type": "text", "text": f"[geminidock] {msg_txt}\n"},
                            },
                        })
                        ev_t = "file_activity" if liveness == "editing_files" else "repair"
                        send_progress(ev_t, "running_tool")
                    else:
                        send_progress(msg_txt, liveness)
                elif etype == "heartbeat":
                    send_progress("heartbeat", "waiting_first_byte" if ttfb_ms is None else "streaming")
                elif etype in ("done", "error", "cancelled"):
                    final_ev = ev

            try:
                self.daemon.subscribe_task(task_id, on_event)
            except Exception as exc:
                _send_error(req_id, -32603, f"subscribe_task failed: {exc}")
                sess.active_task_id = ""
                return

            sess.active_task_id = ""
            sess.turns += 1
            git_after = _git_status_map(sess.cwd)
            git_changed = _diff_git_changed_files(git_before, git_after)
            daemon_changed = list(final_ev.get("changed_files") or [])
            changed_files = sorted(set(git_changed) | set(daemon_changed))

            ftype = final_ev.get("event")
            if ftype == "done":
                send_progress("done", "done")
                _send_result(req_id, {
                    "stopReason": "end_turn",
                    "exitCode": 0,
                    "changedFiles": changed_files,
                    "_meta": {
                        "conv_id": sess.conv_id,
                        "task_id": task_id,
                        "result_path": final_ev.get("result_path") or sub.get("result_path"),
                        "dispatch_sec": sub.get("dispatch_sec"),
                        "elapsed_sec": final_ev.get("elapsed_sec"),
                        "model_name": final_ev.get("model_name") or sub.get("model_name") or "",
                        "model_switched": bool(sub.get("model_switched", False)),
                        "lane_status": final_ev.get("lane_status") or "",
                        "repair_turns": int(final_ev.get("repair_turns") or 0),
                        "scope_violations": list(final_ev.get("scope_violations") or []),
                        "verify_ok": final_ev.get("verify_ok"),
                        "verify_exit_code": final_ev.get("verify_exit_code"),
                        "verify_output_tail": final_ev.get("verify_output_tail") or "",
                    },
                })
                return
            if ftype == "cancelled":
                send_progress("cancelled", "cancelled")
                _send_result(req_id, {
                    "stopReason": "cancelled",
                    "exitCode": 130,
                    "exitReason": "cancelled",
                    "changedFiles": changed_files,
                    "_meta": {"conv_id": sess.conv_id, "task_id": task_id},
                })
                return

            _send_result(req_id, {
                "stopReason": "error",
                "exitCode": int(final_ev.get("exit_code") or 15),
                "exitReason": str(final_ev.get("error") or "task failed"),
                "changedFiles": changed_files,
                "_meta": {
                    "conv_id": sess.conv_id,
                    "task_id": task_id,
                    "result_path": final_ev.get("result_path") or sub.get("result_path"),
                },
            })


def main() -> int:
    server = ACPServer()
    pool = ThreadPoolExecutor(max_workers=12)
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
                _send_error(None, -32700, f"Parse error: {exc}", allow_null_id=True)
                continue
            if not isinstance(req, dict):
                _send_error(None, -32600, "Invalid Request: expected JSON object", allow_null_id=True)
                continue
            futures = [f for f in futures if not f.done()]
            futures.append(pool.submit(server.handle, req))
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
