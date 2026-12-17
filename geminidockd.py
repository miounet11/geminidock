#!/usr/bin/env python3
"""
geminidockd: Persistent local daemon for GeminiDock.

Manages a single long-lived `gemini-ax-helper serve` process, serializes AX
operations with priority scheduling, streams incremental `result.md` deltas,
and serves NDJSON RPC over a Unix domain socket (`daemon.sock`).
Zero third-party dependencies (Python 3.9+).
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import heapq
import itertools
import json
import os
import re
import select
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from fleet_engine import (  # noqa: E402
    FleetOrchestrator,
    _sanitize_slug,
    audit_write_scope,
    normalize_write_scope,
    run_host_verify,
    scope_matches_path,
    write_scopes_conflict,
)

DEFAULT_HELPER_BIN = SCRIPT_DIR / "gemini-ax-helper"

PRIORITY_URGENT = 0
PRIORITY_DISPATCH = 1
PRIORITY_POLL = 2
PRIORITY_HIGH = PRIORITY_URGENT
PRIORITY_LOW = PRIORITY_DISPATCH

DEFAULT_RESERVE_SEC = 60.0
DEFAULT_POLL_FILE_SEC = 0.3
DEFAULT_POLL_TICK_SEC = 4.0
DEFAULT_IDLE_CONTINUE_SEC = 30.0
DEFAULT_EMPTY_RESULT_QUIET_SEC = 180.0
DEFAULT_NEEDS_ATTENTION_SEC = 300.0
DEFAULT_HELPER_TIMEOUT_SEC = 150.0
DEFAULT_DISPATCH_TIMEOUT_SEC = 480.0
DEFAULT_MAX_POOL_BUSY_RETRIES = 3
DEFAULT_POOL_BUSY_RETRY_WAIT_SECS = 10.0
DEFAULT_CONV_LOST_SEC = 120.0
FAILED_SLOT_COOLDOWN_SEC = 180.0
MAX_CONTINUE_COUNT = 2
MAX_TOTAL_CONTINUE_COUNT = 12
MAX_CONTINUE_SEND_FAILS = 3
DEFAULT_EXTEND_STEP_SEC = 300.0
DEFAULT_EXTEND_ACTIVE_WINDOW_SEC = 600.0
DEFAULT_MAX_SLOT_TURNS = 6
DEFAULT_MAX_SLOT_BACKUP_MB = 200.0
DEFAULT_BACKUP_STALL_SEC = 15.0
DEFAULT_TASK_MEM_TTL_SEC = 1800.0
DEFAULT_MAX_IDLE_CONVS_PER_MOUNT = 6
HELPER_METRICS_MAX_LINES = 200
HELPER_METRICS_KEEP_LINES = 100
LOCK_HOLD_MAX_LINES = 1000
LOCK_HOLD_KEEP_LINES = 500
SLOW_CONV_STATUS_WINDOW = 5
SLOW_CONV_STATUS_MEDIAN_SEC = 15.0
SLOW_DISPATCH_TIMEOUT_STREAK = 2
APP_RESTART_COOLDOWN_SEC = 1800.0
APP_MAX_UPTIME_SEC = 72000.0
APP_QUIT_CMD_TIMEOUT_SEC = 10.0
APP_QUIT_WAIT_SEC = 20.0
APP_KILL_WAIT_SEC = 5.0
APP_LAUNCH_WAIT_SEC = 30.0
APP_RESTART_POLL_SEC = 0.5
APP_POST_RESTART_PROBE_TIMEOUT_SEC = 20.0
MAX_QUALITY_FOLLOWUPS = 2
QUALITY_REQUIRED_SECTIONS = ("结果", "改动", "验证", "没做完", "要我接手")
MODEL_TIER_HEAVY_MARKERS = ("[重]", "[方案]", "[审查]", "[架构]", "[规划]", "[review]", "[plan]")
MODEL_TIER_FAST_MARKERS = ("[快]", "[轻]", "[fast]", "[quick]")
DEFAULT_MODEL_COOLDOWN_SEC = 900.0
DEFAULT_IDLE_ROTATE_INTERVAL_SEC = 600.0
DEFAULT_IDLE_GC_INTERVAL_SEC = 21600.0
DEFAULT_TARGET_WARM_SLOTS = 4
DEFAULT_MAX_CONCURRENT_SLOTS = 6
DEFAULT_MAX_REPAIR_TURNS = 2


def _read_daemon_version() -> str:
    vf = SCRIPT_DIR / "VERSION"
    try:
        if vf.is_file():
            v = vf.read_text(encoding="utf-8", errors="ignore").strip()
            if v:
                return v
    except OSError:
        pass
    return "3.3.1"


DAEMON_VERSION = _read_daemon_version()


def _compute_code_mtime(helper_bin: Path | None = None) -> float:
    mtimes: list[float] = []
    for p in (Path(__file__).resolve(), helper_bin or DEFAULT_HELPER_BIN):
        try:
            if p.exists():
                mtimes.append(p.stat().st_mtime)
        except OSError:
            pass
    return round(max(mtimes), 3) if mtimes else 0.0


def _rotate_log_if_needed(log_path: Path, max_bytes: int = 5 * 1024 * 1024) -> None:
    try:
        if log_path.is_file() and log_path.stat().st_size >= max_bytes:
            backup = log_path.with_name(log_path.name + ".1")
            if backup.exists():
                backup.unlink()
            log_path.replace(backup)
    except OSError:
        pass


def _daemon_log(state_dir: Path, message: str) -> None:
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        log_path = state_dir / "daemon.log"
        _rotate_log_if_needed(log_path)
        line = f"[{_now_iso()}] {message}\n"
        with log_path.open("a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def _record_jsonl_capped(path: Path, entry: dict[str, Any], max_lines: int, keep_lines: int) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        lines = path.read_text(encoding="utf-8").splitlines()
        if len(lines) > max_lines:
            tmp = path.with_suffix(".tmp")
            tmp.write_text("\n".join(lines[-keep_lines:]) + "\n", encoding="utf-8")
            tmp.replace(path)
    except OSError:
        pass


def _ensure_git_info_exclude(project_dir: Path, pattern: str = ".gemini-task/") -> bool:
    """Ensure `.git/info/exclude` ignores `pattern` without touching tracked `.gitignore`."""
    try:
        cur = project_dir.resolve()
        git_entry: Path | None = None
        for parent in [cur, *cur.parents]:
            cand = parent / ".git"
            if cand.exists():
                git_entry = cand
                break
        if git_entry is None:
            return False
        if git_entry.is_dir():
            git_dir = git_entry
        elif git_entry.is_file():
            raw = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
            if not raw.lower().startswith("gitdir:"):
                return False
            gd_raw = raw.split(":", 1)[1].strip()
            gd_path = Path(gd_raw)
            git_dir = gd_path if gd_path.is_absolute() else (git_entry.parent / gd_raw).resolve()
        else:
            return False
        exclude_file = git_dir / "info" / "exclude"
        exclude_file.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude_file.read_text(encoding="utf-8", errors="ignore") if exclude_file.is_file() else ""
        lines = [ln.strip() for ln in existing.splitlines()]
        if pattern in lines or pattern.rstrip("/") in lines:
            return True
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        with exclude_file.open("a", encoding="utf-8") as f:
            f.write(f"{prefix}{pattern}\n")
        return True
    except OSError:
        return False


def normalize_conv_id(cid: str) -> str:
    s = (cid or "").strip()
    if s.startswith("c_") and not s.startswith("sidebar.conversation."):
        return "sidebar.conversation." + s
    return s


def detect_brief_model_request(brief_text: str, explicit_model: str = "", mode: str = "default") -> str:
    explicit = (explicit_model or "").strip()
    if explicit.lower() in ("keep", "current", "none"):
        return ""
    if explicit:
        return explicit
    lines = (brief_text or "").splitlines()
    candidates: list[str] = []
    for ln in lines:
        s = ln.strip()
        if s:
            candidates.append(s)
            break
    for idx, ln in enumerate(lines):
        if ln.strip() in ("---", "## 任务书", "## 任务"):
            for nxt in lines[idx + 1:]:
                if nxt.strip():
                    candidates.append(nxt.strip())
                    break
    for c in candidates:
        if any(m in c for m in MODEL_TIER_HEAVY_MARKERS):
            return "strongest"
    for c in candidates:
        if any(m in c.lower() for m in MODEL_TIER_FAST_MARKERS):
            return "fast"
    if mode == "plan":
        return os.environ.get("GEMINI_DOCK_DEFAULT_PLAN_MODEL", "strongest").strip()
    return os.environ.get("GEMINI_DOCK_DEFAULT_MODEL", "strongest").strip()


def _now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _is_path_under(target: str, root: str) -> bool:
    if not target or not root:
        return False
    tc = os.path.realpath(target)
    rc = os.path.realpath(root)
    if rc in ("/", "/Users", "/Volumes", "/tmp", "/private/tmp"):
        return False
    if tc == rc:
        return True
    prefix = rc if rc.endswith("/") else (rc + "/")
    return tc.startswith(prefix)


def _is_maybe_sent(resp: Any) -> bool:
    return isinstance(resp, dict) and "MAYBE_SENT" in str(resp.get("error") or "")


def _text_has_done(text: str) -> bool:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    return lines[-1].strip("`*_ \t\r") == "DONE"


def _check_result_done(result_path: Path) -> tuple[bool, str]:
    if not result_path.exists() or not result_path.is_file():
        return False, "result.md 尚未生成"
    try:
        text = result_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, f"读取 result.md 失败：{exc}"
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False, "result.md 已创建但内容为空"
    last = lines[-1]
    cleaned = last.strip("`*_ \t\r")
    if cleaned == "DONE":
        return True, "DONE"
    return False, f"result.md 已生成但尚未写完（当前末行：{last[:60]}）"


def _clean_final_result(text: str) -> str:
    lines = text.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and lines[-1].strip().strip("`*_ \t\r") == "DONE":
        lines.pop()
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines) + ("\n" if lines else "")


class AXWorker:
    """Priority-scheduled persistent `gemini-ax-helper serve` manager with one-shot fallback."""

    _PURE_NON_UI_CMDS = frozenset({
        "resolve-mount",
        "plan-desktop-restore",
        "self-test-allow-button",
        "self-test-rename-fixture",
        "self-test-model-match",
        "self-test-machine-filter",
        "self-test-folder-button",
        "self-test-folder-menu-error",
        "self-test-skip-post-wait-verify",
    })
    _NON_UI_CMDS = _PURE_NON_UI_CMDS | frozenset({"check"})

    def __init__(self, helper_bin: Path, lock_file: Path | None = None, state_dir: Path | None = None):
        self.helper_bin = helper_bin
        self.lock_file = lock_file
        self.state_dir = state_dir or (lock_file.parent if lock_file is not None else None)
        self._cond = threading.Condition()
        self._waiters: list[tuple[int, int, threading.Event]] = []
        self._seq = itertools.count()
        self._busy = False
        self._waiting_count = 0
        self._serve_proc: subprocess.Popen[bytes] | None = None
        self._serve_buf = bytearray()
        self._serve_supported = True
        self._serve_ever_succeeded = False
        self._poll_tick_supported = True
        self._batch_poll_supported = True
        self._req_id = itertools.count(1)
        self._metrics: list[dict[str, Any]] = []

    def is_busy(self) -> bool:
        with self._cond:
            return self._busy

    def waiting_count(self) -> int:
        with self._cond:
            return self._waiting_count

    def avg_ms(self) -> float:
        with self._cond:
            if not self._metrics:
                return 0.0
            return round(sum(m["ms"] for m in self._metrics) / len(self._metrics), 1)

    def _record_metric(self, cmd: str, elapsed_ms: float, ok: bool, timeout: bool = False, code: int = 0) -> None:
        with self._cond:
            self._metrics.append({"cmd": cmd, "ms": round(elapsed_ms, 1), "ok": ok})
            if len(self._metrics) > 50:
                del self._metrics[:-50]
        if self.state_dir is not None and cmd in ("conv-status", "batch-poll", "poll-tick", "dispatch", "continue-conv"):
            _record_jsonl_capped(
                self.state_dir / "helper_metrics.jsonl",
                {
                    "ts": round(time.time(), 4),
                    "subcmd": cmd,
                    "duration_sec": round(max(0.0, elapsed_ms / 1000.0), 4),
                    "ok": bool(ok),
                    "timeout": bool(timeout),
                    "code": int(code),
                },
                HELPER_METRICS_MAX_LINES,
                HELPER_METRICS_KEEP_LINES,
            )

    def is_serve_alive(self) -> bool:
        return self._serve_proc is not None and self._serve_proc.poll() is None

    def close(self) -> None:
        with self._cond:
            self._kill_serve_unlocked()

    def _kill_serve_unlocked(self) -> None:
        proc = self._serve_proc
        self._serve_proc = None
        if proc is not None:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass

    def _ensure_serve_unlocked(self) -> subprocess.Popen[bytes] | None:
        if not self._serve_supported:
            return None
        if self._serve_proc is not None and self._serve_proc.poll() is None:
            return self._serve_proc
        self._kill_serve_unlocked()
        self._serve_buf.clear()
        try:
            proc = subprocess.Popen(
                [str(self.helper_bin), "serve"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            self._serve_proc = proc
            return proc
        except OSError:
            self._serve_supported = False
            return None

    def _run_oneshot_unlocked(self, argv: list[str], timeout_sec: float) -> tuple[int, dict[str, Any]]:
        try:
            proc = subprocess.run(
                [str(self.helper_bin), *argv],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
            )
        except subprocess.TimeoutExpired:
            return 124, {"ok": False, "code": 124, "timeout": True, "error": f"helper timeout ({timeout_sec}s)"}
        except OSError as exc:
            return 15, {"ok": False, "code": 15, "error": f"helper exec failed: {exc}"}
        raw = (proc.stdout or "").strip()
        if not raw:
            return proc.returncode, {
                "ok": proc.returncode == 0,
                "code": proc.returncode,
                "error": (proc.stderr or "").strip() or f"helper exit {proc.returncode}",
            }
        try:
            data = json.loads(raw.splitlines()[-1])
            if isinstance(data, dict):
                return proc.returncode, data
        except json.JSONDecodeError:
            pass
        return proc.returncode, {"ok": False, "code": proc.returncode or 15, "error": raw[:300]}

    def _call_serve_unlocked(self, argv: list[str], timeout_sec: float) -> tuple[int, dict[str, Any]] | None:
        proc = self._ensure_serve_unlocked()
        if proc is None or proc.stdin is None or proc.stdout is None:
            return None
        rid = next(self._req_id)
        payload = (json.dumps({"id": rid, "argv": argv}, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
        except OSError:
            self._kill_serve_unlocked()
            return None

        deadline = time.monotonic() + timeout_sec
        fd = proc.stdout.fileno()
        while True:
            nl_idx = self._serve_buf.find(b"\n")
            if nl_idx >= 0:
                raw_line = bytes(self._serve_buf[:nl_idx])
                del self._serve_buf[:nl_idx + 1]
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("id") == rid and isinstance(obj.get("result"), dict):
                    res = obj["result"]
                    return int(res.get("code", 0)), res
                continue

            rem = deadline - time.monotonic()
            if rem <= 0:
                self._kill_serve_unlocked()
                return 124, {"ok": False, "code": 124, "timeout": True, "error": f"helper serve timeout ({timeout_sec}s)"}
            rlist, _, _ = select.select([fd], [], [], min(rem, 0.5))
            if not rlist:
                if proc.poll() is not None:
                    self._kill_serve_unlocked()
                    return None
                continue
            chunk = os.read(fd, 4096)
            if not chunk:
                self._kill_serve_unlocked()
                return None
            self._serve_buf.extend(chunk)

    def _acquire_cross_process_lock(self, timeout_sec: float) -> Any:
        if self.lock_file is None:
            return None
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        lf = self.lock_file.open("a+", encoding="utf-8")
        deadline = time.monotonic() + max(0.2, timeout_sec)
        while True:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return lf
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    lf.close()
                    return False
                time.sleep(0.05)

    def call(
        self,
        argv: list[str],
        priority: int = PRIORITY_DISPATCH,
        timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if timeout_sec is None:
            timeout_sec = float(os.environ.get("GEMINI_APP_HELPER_TIMEOUT_SEC", DEFAULT_HELPER_TIMEOUT_SEC))
        cmd = argv[0] if argv else ""
        t0 = time.monotonic()

        # Non-UI commands bypass AXWorker queue & dispatch.lock when UI worker is busy;
        # when idle, they run via warm `serve` for <1ms latency and crash-respawn parity.
        if cmd in self._NON_UI_CMDS and self.is_busy():
            call_argv = ([*argv, "--no-ui"] if cmd == "check" and "--no-ui" not in argv else argv)
            res = self._run_oneshot_unlocked(call_argv, timeout_sec)
            self._record_metric(cmd, (time.monotonic() - t0) * 1000.0, res[0] == 0 and bool(res[1].get("ok")), bool(res[1].get("timeout")), res[0])
            return res

        ev = threading.Event()
        ticket = (priority, next(self._seq), ev)
        with self._cond:
            if not self._busy and not self._waiters:
                self._busy = True
            else:
                self._waiting_count += 1
                heapq.heappush(self._waiters, ticket)
                try:
                    while self._busy or self._waiters[0][2] is not ev:
                        self._cond.wait(timeout=0.5)
                    heapq.heappop(self._waiters)
                    self._busy = True
                finally:
                    self._waiting_count -= 1

        lf = None
        lock_acq_ts = 0.0
        lock_wait_sec = 0.0
        try:
            if cmd not in self._NON_UI_CMDS and self.lock_file is not None:
                rem = max(0.5, timeout_sec - (time.monotonic() - t0))
                lf = self._acquire_cross_process_lock(rem)
                lock_acq_ts = time.monotonic()
                lock_wait_sec = max(0.0, lock_acq_ts - t0)
                if lf is False:
                    res = (13, {"ok": False, "code": 13, "timeout": True, "error": f"ax_ui.lock busy timeout ({timeout_sec}s)"})
                    self._record_metric(cmd, (time.monotonic() - t0) * 1000.0, False, True, 13)
                    return res

            rem_call = max(1.0, timeout_sec - (time.monotonic() - t0))
            if self._serve_supported:
                res = self._call_serve_unlocked(argv, rem_call)
                if res is None and self._serve_ever_succeeded:
                    # serve crashed mid-session: respawn once and retry
                    if self.state_dir is not None:
                        _daemon_log(self.state_dir, f"gemini-ax-helper serve crashed during {cmd}; respawning")
                    rem_retry = max(1.0, timeout_sec - (time.monotonic() - t0))
                    res = self._call_serve_unlocked(argv, rem_retry)
                if res is not None:
                    self._serve_ever_succeeded = True
                    self._record_metric(cmd, (time.monotonic() - t0) * 1000.0, res[0] == 0 and bool(res[1].get("ok")), bool(res[1].get("timeout")), res[0])
                    return res
                if not self._serve_ever_succeeded:
                    # First failure on serve -> fall back to one-shot (e.g., fake helper in tests)
                    self._serve_supported = False
            res = self._run_oneshot_unlocked(argv, max(1.0, timeout_sec - (time.monotonic() - t0)))
            self._record_metric(cmd, (time.monotonic() - t0) * 1000.0, res[0] == 0 and bool(res[1].get("ok")), bool(res[1].get("timeout")), res[0])
            return res
        finally:
            if lf and lf is not False:
                hold_sec = max(0.0, time.monotonic() - lock_acq_ts) if lock_acq_ts else 0.0
                try:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    lf.close()
                except OSError:
                    pass
                if self.state_dir is not None:
                    _record_jsonl_capped(
                        self.state_dir / "lock_hold.jsonl",
                        {
                            "ts": round(time.time(), 4),
                            "pid": os.getpid(),
                            "action": f"ax-ui:{cmd}",
                            "priority": priority,
                            "wait_sec": round(lock_wait_sec, 4),
                            "hold_sec": round(hold_sec, 4),
                        },
                        LOCK_HOLD_MAX_LINES,
                        LOCK_HOLD_KEEP_LINES,
                    )
            with self._cond:
                self._busy = False
                self._cond.notify_all()


def sanitize_machine_id(raw: str) -> str:
    s = (raw or "").strip().lower()
    if s.endswith(".local"):
        s = s[:-6]
    cleaned = "".join(ch if (ch.isalnum() or ch in "-_") else "-" for ch in s).strip("-_")
    return cleaned[:32]


def resolve_machine_id(state_dir: Path | None = None) -> str:
    env_mid = sanitize_machine_id(os.environ.get("GEMINI_DOCK_MACHINE_ID", ""))
    if env_mid:
        return env_mid
    if state_dir is not None:
        mid_file = state_dir / ".machine_id"
        try:
            if mid_file.is_file():
                saved = sanitize_machine_id(mid_file.read_text(encoding="utf-8", errors="ignore"))
                if saved:
                    return saved
        except OSError:
            pass
    detected = ""
    try:
        res = subprocess.run(
            ["/usr/sbin/scutil", "--get", "LocalHostName"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if res.returncode == 0:
            detected = sanitize_machine_id(res.stdout)
    except Exception:
        pass
    if not detected:
        detected = sanitize_machine_id(socket.gethostname()) or "mac-local"
    if state_dir is not None:
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / ".machine_id").write_text(detected + "\n", encoding="utf-8")
        except OSError:
            pass
    return detected


class TaskRecord:
    """In-memory state and subscriber hub for a single Gemini task."""

    def __init__(
        self,
        task_id: str,
        project_dir: Path,
        mount_dir: str,
        task_dir: Path,
        brief_path: Path,
        result_path: Path,
        conv_id: str,
        mode: str,
        timeout_min: float,
        no_reserve: bool,
        state_file: Path,
    ):
        self.task_id = task_id
        self.project_dir = project_dir
        self.mount_dir = mount_dir
        self.task_dir = task_dir
        self.brief_path = brief_path
        self.result_path = result_path
        self.conv_id = conv_id
        self.mode = mode
        self.timeout_min = timeout_min
        self.no_reserve = no_reserve
        self.state_file = state_file

        self.started_ts = time.time()
        self.last_growth_ts = self.started_ts
        self.last_result_growth_ts = self.started_ts
        self.last_activity_ts = self.started_ts
        self.last_continue_attempt_ts = 0.0
        self.continue_send_fails = 0
        self.last_backup_check_ts = 0.0
        self.finished_ts = 0.0
        self.deadline_ts = self.started_ts + timeout_min * 60.0
        self.max_deadline_ts = self.started_ts + timeout_min * 60.0 * 3.0
        self.status = "running"
        self.app_state = "working"
        self.exit_code: int | None = None
        self.error = ""
        self.dispatch_sec = 0.0
        self.queue_wait_sec = 0.0
        self.elapsed_sec = 0.0
        self.continue_count = 0
        self.no_progress_continues = 0
        self.needs_att_since: float | None = None
        self.steered = 0
        self.extended = 0
        self.backup_skipped_count = 0
        self.cancelled = False
        self.model_tier = ""
        self.model_name = ""
        self.model_requested = ""
        self.model_switched = False
        self.model_warning = ""
        self.priority = 5
        self.next_retry_ts = 0.0
        self.retry_backoff_sec = 0.0
        self.last_pool_version = -1
        self.serialize_repo_writes = True
        self.allow_folder_menu = False
        self.clean_repo = True
        self.task_root = ""
        self.extra_constraints = ""
        self.brief_text = ""
        self.requested_model = ""
        self.strict_model = False
        self.requested_conv_id = ""
        self.connected_folders: list[str] = []
        self.base_effective_mount = mount_dir
        self.queued_ts = 0.0
        self.queue_reason = ""
        self.quality_gate = False
        self.quality_followups = 0
        self.quality_downgraded = False
        self.conv_title = ""
        self.app_tag = ""
        self.conv_not_found_since: float | None = None
        self.external_busy_retries = 0
        self.gemini_was_running_at_queue = False
        self.task_type = "implement"
        self.auto_prepare: bool | None = None
        self.auto_prepare_attempted = False
        self.auto_prepared_slot = False
        self.delivery_check = True
        self.empty_result_retries = 0
        self.pre_git_status: dict[str, str] | None = None
        self.changed_files: list[str] = []
        self.diff_stat = ""
        self.slot_turns = 0
        self.followup_recommended = True
        self.model_routed_from = ""
        self.write_scope: list[str] = []
        self.verify_cmd = ""
        self.max_repair_turns = DEFAULT_MAX_REPAIR_TURNS
        self.repair_turns = 0
        self.verify_ok: bool | None = None
        self.verify_exit_code: int | None = None
        self.verify_output_tail = ""
        self.scope_violations: list[str] = []
        self.lane_status = ""
        self.auto_scale: bool | None = None
        self.live_changed_files: list[str] = []
        self.last_workspace_probe_ts = 0.0
        self.last_gemini_task_mtime = 0.0

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._on_finish_cb: Any = None
        self._events: list[dict[str, Any]] = []
        self._emitted_char_len = 0
        self._raw_text = ""

    def emit(self, event: dict[str, Any]) -> None:
        with self._cond:
            event.setdefault("ts", time.time())
            event.setdefault("task_id", self.task_id)
            event.setdefault("conv_id", self.conv_id)
            self._events.append(event)
            self._cond.notify_all()

    def finish(
        self,
        status: str,
        app_state: str,
        exit_code: int,
        error: str,
        event: dict[str, Any],
    ) -> bool:
        with self._cond:
            if self.status in ("done", "failed", "cancelled", "timeout"):
                return False
            now = time.time()
            self.status = status
            self.app_state = app_state
            self.exit_code = exit_code
            self.error = error
            self.finished_ts = now
            self.elapsed_sec = round(now - self.started_ts, 2)
            event.setdefault("ts", now)
            event.setdefault("task_id", self.task_id)
            event.setdefault("conv_id", self.conv_id)
            self._events.append(event)
            if self._on_finish_cb is not None:
                try:
                    self._on_finish_cb(self)
                except Exception:
                    pass
            self._cond.notify_all()
        return True

    def snapshot_events(self, from_idx: int) -> tuple[list[dict[str, Any]], bool]:
        with self._cond:
            terminal = self.status in ("done", "failed", "cancelled", "timeout")
            return list(self._events[from_idx:]), terminal

    def wait_events(self, from_idx: int, timeout_sec: float) -> tuple[list[dict[str, Any]], bool]:
        deadline = time.monotonic() + timeout_sec
        with self._cond:
            while len(self._events) <= from_idx and self.status not in ("done", "failed", "cancelled", "timeout"):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cond.wait(timeout=rem)
            terminal = self.status in ("done", "failed", "cancelled", "timeout")
            return list(self._events[from_idx:]), terminal

    def to_state_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "pid": os.getpid(),
            "daemon": True,
            "status": self.status,
            "app_state": self.app_state,
            "conv_id": self.conv_id,
            "dir": str(self.project_dir),
            "mount_dir": self.mount_dir,
            "brief_copy": str(self.brief_path),
            "result_path": str(self.result_path),
            "mode": self.mode,
            "timeout_min": self.timeout_min,
            "started_ts": self.started_ts,
            "started_at": datetime.datetime.fromtimestamp(self.started_ts).isoformat(timespec="seconds"),
            "dispatch_seconds": self.dispatch_sec,
            "queue_wait_sec": self.queue_wait_sec,
            "queue_wait_seconds": self.queue_wait_sec,
            "elapsed_sec": round(self.elapsed_sec or (time.time() - self.started_ts), 2),
            "continue_count": self.continue_count,
            "steered": self.steered,
            "extended": self.extended,
            "backup_skipped_count": self.backup_skipped_count,
            "quality_followups": self.quality_followups,
            "quality_downgraded": self.quality_downgraded,
            "conv_title": self.conv_title,
            "app_tag": self.app_tag,
            "model_tier": self.model_tier,
            "model_name": self.model_name,
            "model_requested": self.model_requested,
            "model_switched": self.model_switched,
            "model_warning": self.model_warning,
            "priority": self.priority,
            "queue_reason": self.queue_reason,
            "task_type": self.task_type,
            "auto_prepared_slot": self.auto_prepared_slot,
            "changed_files": list(self.changed_files),
            "diff_stat": self.diff_stat,
            "slot_turns": self.slot_turns,
            "followup_recommended": self.followup_recommended,
            "model_routed_from": self.model_routed_from,
            "write_scope": list(self.write_scope),
            "verify_cmd": self.verify_cmd,
            "repair_turns": self.repair_turns,
            "verify_ok": self.verify_ok,
            "verify_exit_code": self.verify_exit_code,
            "verify_output_tail": self.verify_output_tail,
            "scope_violations": list(self.scope_violations),
            "lane_status": self.lane_status,
            "live_changed_files": list(self.live_changed_files),
            "exit_code": self.exit_code,
            "error": self.error,
        }


def _detect_task_type(brief_text: str, mode: str, explicit_task_type: str = "") -> str:
    exp = (explicit_task_type or "").strip().lower()
    if exp in ("plan", "review", "implement", "research"):
        return exp
    if mode == "plan":
        if re.search(r"(【联网调研】|google:search|google:browse|联网检索|联网调研|联网搜索|联网查|在线查最新|浏览.*https?://|研读.*https?://)", brief_text or "", re.IGNORECASE):
            return "research"
        if re.search(r"(审查|review|diff|audit|找\s*bug|隐患|漏洞)", brief_text or "", re.IGNORECASE):
            return "review"
        return "plan"
    return "implement"


def _git_workspace_context(project_dir: Path) -> str:
    try:
        chk = subprocess.run(
            ["git", "-C", str(project_dir), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=1.5,
        )
        if chk.returncode != 0 or chk.stdout.strip().lower() != "true":
            return ""
        br = subprocess.run(
            ["git", "-C", str(project_dir), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=1.5,
        )
        lg = subprocess.run(
            ["git", "-C", str(project_dir), "log", "-n", "3", "--oneline"],
            capture_output=True, text=True, timeout=1.5,
        )
        st = subprocess.run(
            ["git", "-C", str(project_dir), "status", "--short"],
            capture_output=True, text=True, timeout=1.5,
        )
    except Exception:
        return ""
    lines: list[str] = []
    branch = br.stdout.strip() if br.returncode == 0 else ""
    if branch:
        lines.append(f"- 当前分支: {branch}")
    commits = [ln.strip() for ln in (lg.stdout.splitlines() if lg.returncode == 0 else []) if ln.strip()][:3]
    if commits:
        lines.append(f"- 最近提交: {' | '.join(commits)}")
    dirty_raw = [ln.rstrip() for ln in (st.stdout.splitlines() if st.returncode == 0 else []) if ln.strip()]
    dirty = [
        ln for ln in dirty_raw
        if not any(tok in ln for tok in (".tmp-", ".DS_Store", ".gemini-task", ".geminidock-tasks", ".geminidock-workspaces"))
        and not ln.endswith(".bak")
    ][:15]
    if dirty:
        lines.append(f"- 当前工作区改动 ({len(dirty)} 项): " + "; ".join(dirty[:8]) + (" ..." if len(dirty) > 8 else ""))
    else:
        lines.append("- 当前工作区改动: clean")
    return "\n".join(lines)


def _git_status_snapshot(project_dir: Path) -> dict[str, str] | None:
    try:
        chk = subprocess.run(
            ["git", "-C", str(project_dir), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=1.5,
        )
        if chk.returncode != 0 or chk.stdout.strip().lower() != "true":
            return None
        st = subprocess.run(
            ["git", "-C", str(project_dir), "status", "--porcelain", "-uall"],
            capture_output=True, text=True, timeout=1.5,
        )
        if st.returncode != 0:
            return None
        snap: dict[str, str] = {}
        for ln in st.stdout.splitlines():
            if len(ln) >= 4:
                xy = ln[:2]
                path = ln[3:].strip()
                if " -> " in path:
                    path = path.split(" -> ", 1)[1].strip()
                snap[path] = xy
        return snap
    except Exception:
        return None


def _git_delivery_diff(project_dir: Path, before: dict[str, str] | None) -> tuple[list[str], str]:
    if before is None:
        return [], ""
    after = _git_status_snapshot(project_dir)
    if after is None:
        return [], ""
    changed = sorted(
        [p for p, st in after.items() if before.get(p) != st]
        + [p for p in before if p not in after]
    )[:40]
    diff_stat = ""
    try:
        ds = subprocess.run(
            ["git", "-C", str(project_dir), "diff", "--shortstat"],
            capture_output=True, text=True, timeout=1.5,
        )
        if ds.returncode == 0:
            diff_stat = ds.stdout.strip()
    except Exception:
        pass
    return changed, diff_stat


def _compose_enhanced_brief(
    brief_text: str,
    *,
    mode: str,
    task_type: str,
    project_dir: Path,
    extra_constraints: str = "",
    auto_context: bool = True,
    is_followup: bool = False,
    write_scope: list[str] | None = None,
) -> str:
    header_lines: list[str] = []
    if mode == "plan":
        header_lines.append("【只读规划/审查模式】严禁修改、新建或删除任何项目源码/配置文件，仅允许读取分析并把结论写入本次 result.md。")
    if write_scope and mode != "plan":
        header_lines.append("【写入边界 write_scope】严禁修改以下路径之外的任何文件：" + ", ".join(write_scope))
    if extra_constraints:
        header_lines.append(extra_constraints)
    if auto_context and not is_followup:
        protocols = {
            "plan": "【执行协议·深度架构规划】先通读相关真实源码与调用链，再做系统级方案设计；输出「现状与根因 / 完整改动方案（精确到文件路径、函数签名与边界处理）/ 风险与回滚 / 宿主机验收标准」，关键结论附 文件路径:行号；严禁改文件，分阶段更新 result.md。",
            "review": "【执行协议·深度代码审查】先通读目标源码与最新 diff；聚焦高置信度真实缺陷（逻辑/并发竞态/数据一致性/边界/安全/回归），每条附 文件路径:行号、触发路径与完整修复方案；严禁改文件。",
            "research": "【执行协议·联网深度调研】主动使用内置 google:search 与 google:browse 查最新一手官方文档与仓库源码，核实版本与 API 细节，所有关键结论附真实来源 URL，严禁凭旧记忆编造，严禁改代码。",
            "implement": "【执行协议·高质量工程实现】先通读目标模块、上下游调用方与邻近测试，彻底理解约定与边界后再动手；追求完整、健壮、可维护的生产级实现，严禁偷工减料、严禁留 TODO/占位/空壳代码；保持类型、错误处理与测试覆盖完整；严禁执行 git commit/push、gh、ssh 及依赖宿主机 nvm/代理的命令；每完成一阶段增量写入 result.md，最终包含「改动文件清单 / 关键实现与设计要点 / 自检或待宿主机验证项 / 遗留风险」。",
        }
        proto = protocols.get(task_type)
        if proto:
            header_lines.append(proto)
        git_ctx = _git_workspace_context(project_dir)
        if git_ctx:
            header_lines.append("【项目实时上下文】\n" + git_ctx)
    return ("\n".join(header_lines) + "\n\n" + brief_text) if header_lines else brief_text


def _check_result_quality(result_path: Path, brief_path: Path, project_dir: Path) -> tuple[bool, list[str]]:
    issues: list[str] = []
    try:
        text = result_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, [f"无法读取 result.md：{exc}"]
    non_empty = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not non_empty:
        return False, ["result.md 内容为空"]
    first_line = non_empty[0]
    if not re.match(r"^(?:[#>*\-\s]*)状态\s*[:：]\s*(ok|partial|blocked|完成|部分完成|停下|关卡|没做成)\b", first_line, re.IGNORECASE):
        issues.append(f"首行缺少规范状态（需为「状态: ok|partial|blocked」，当前首行：{first_line[:50]}）")
    missing_sections = [
        sec for sec in QUALITY_REQUIRED_SECTIONS
        if not re.search(rf"(?m)^\s*(?:#{{1,4}}\s*|\*\*|[-*]\s*)?{re.escape(sec)}(?:\*\*|\s*[:：]|\s*$)", text)
    ]
    if missing_sections:
        issues.append(f"缺少五段式章节：{'、'.join(missing_sections)}")
    try:
        brief_text = brief_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        brief_text = ""
    if brief_text:
        m = re.search(r"(?ms)^##\s*(?:怎么算过|验收标准|验收)\s*$(.*?)(?:^##\s+|\Z)", brief_text)
        if m:
            criteria = m.group(1)
            checked_files: set[str] = set()
            for rel in re.findall(r"`([A-Za-z0-9_./-]+\.(?:txt|diff|json|csv|md|py|sh|swift|yaml|yml|toml))`", criteria):
                if rel in checked_files or rel.startswith("/") or ".." in rel or "*" in rel:
                    continue
                if os.path.basename(rel) in ("brief.md", "result.md"):
                    continue
                checked_files.add(rel)
                if not (project_dir / rel).exists():
                    issues.append(f"验收要求的文件不存在：{rel}")
            if re.search(r"(测试|单测|pytest|test|通过)", criteria, re.IGNORECASE):
                ver_m = re.search(r"(?ms)^\s*(?:#{1,4}\s*|\*\*|[-*]\s*)?验证(?:\*\*|\s*[:：]|\s*$)(.*?)(?:^\s*(?:#{1,4}\s*|\*\*|[-*]\s*)?(?:没做完|要我接手)(?:\*\*|\s*[:：]|\s*$)|\Z)", text)
                ver_body = ver_m.group(1) if ver_m else text
                if not re.search(r"\d+", ver_body):
                    issues.append("「验证」段缺少具体数字/命令验证证据")
    return len(issues) == 0, issues


def _strip_trailing_done(result_path: Path) -> None:
    try:
        lines = result_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and lines[-1].strip().strip("`*_ \t\r") == "DONE":
        lines.pop()
    try:
        result_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    except OSError:
        pass


def _downgrade_result_to_partial(result_path: Path, issues: list[str]) -> None:
    try:
        text = result_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    lines = text.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and lines[-1].strip().strip("`*_ \t\r") == "DONE":
        lines.pop()
    first_idx = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if first_idx is not None and re.match(r"^(?:[#>*\-\s]*)状态\s*[:：]", lines[first_idx].strip()):
        lines[first_idx] = "状态: partial"
    else:
        lines.insert(0, "状态: partial")
    lines.append("")
    lines.append(f"[自动自检降级] 追问 {MAX_QUALITY_FOLLOWUPS} 轮后仍未满足：{'；'.join(issues)}")
    lines.append("DONE")
    try:
        result_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


def _parse_ps_etime_sec(etime_str: str) -> float:
    s = (etime_str or "").strip()
    if not s:
        return 0.0
    days = 0
    if "-" in s:
        d_part, s = s.split("-", 1)
        try:
            days = int(d_part)
        except ValueError:
            return 0.0
    try:
        nums = [int(p) for p in s.split(":")]
    except ValueError:
        return 0.0
    if len(nums) == 2:
        return float(days * 86400 + nums[0] * 60 + nums[1])
    if len(nums) == 3:
        return float(days * 86400 + nums[0] * 3600 + nums[1] * 60 + nums[2])
    return 0.0


def _get_gemini_app_pids() -> list[tuple[int, float]]:
    fake_pids_file = os.environ.get("GEMINI_APP_RUN_FAKE_PIDS_FILE", "").strip()
    if fake_pids_file:
        p = Path(fake_pids_file)
        if not p.is_file():
            return []
        fake_out: list[tuple[int, float]] = []
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if not s:
                continue
            try:
                fake_out.append((int(s), 60.0))
            except ValueError:
                continue
        return fake_out
    try:
        res = subprocess.run(["ps", "-eo", "pid=,etime=,comm="], capture_output=True, text=True, timeout=5)
        if res.returncode != 0:
            return []
    except Exception:
        return []
    out: list[tuple[int, float]] = []
    for line in res.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[2].strip() == "/Applications/Gemini.app/Contents/MacOS/Gemini":
            try:
                out.append((int(parts[0]), _parse_ps_etime_sec(parts[1])))
            except ValueError:
                continue
    return out


class GeminiDockDaemon:
    """Core state, pool lease manager, and task runner for geminidockd."""

    def __init__(self, state_dir: Path, helper_bin: Path):
        self.state_dir = state_dir
        self.tasks_dir = state_dir / "tasks"
        self.pool_file = state_dir / "conv_pool.json"
        self.pool_lock_file = state_dir / "pool.lock"
        self.ax_ui_lock_file = state_dir / "dispatch.lock"
        self.lock_file = self.ax_ui_lock_file
        self.sock_path = state_dir / "daemon.sock"
        self.pid_path = state_dir / "daemon.pid"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.tasks_dir.mkdir(parents=True, exist_ok=True)

        self.ax = AXWorker(helper_bin, lock_file=self.ax_ui_lock_file, state_dir=self.state_dir)
        self._tasks_lock = threading.Lock()
        self._tasks: dict[str, TaskRecord] = {}
        self._pool_lock = threading.Lock()
        self._dispatch_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._poller_started = False
        self._poller_lock = threading.Lock()
        self._queue_cond = threading.Condition()
        self._pool_version = 0
        self._any_done_cond = threading.Condition()
        self._last_model_info: dict[str, Any] = {}
        self._last_model_ts: float = 0.0
        self._resolve_mount_cache: dict[str, tuple[str, float, int, dict[str, Any]]] = {}
        self._check_cache: tuple[str, float, int, dict[str, Any]] | None = None
        self._backup_size_cache: dict[str, tuple[float, float]] = {}
        self._last_maint_ts: float = 0.0
        self._model_cooldown_until: dict[str, float] = {}
        self._last_idle_rotate_ts: float = 0.0
        self._last_idle_gc_ts: float = 0.0
        self.machine_id = resolve_machine_id(self.state_dir)
        self.fleet = FleetOrchestrator(self)

    @contextlib.contextmanager
    def _locked_pool(self):
        t0 = time.monotonic()
        with self._pool_lock:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            with self.pool_lock_file.open("a+", encoding="utf-8") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                acq_ts = time.monotonic()
                try:
                    pool = self._load_pool_unlocked()
                    yield pool
                finally:
                    hold_sec = max(0.0, time.monotonic() - acq_ts)
                    wait_sec = max(0.0, acq_ts - t0)
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                    if wait_sec >= 0.05 or hold_sec >= 0.05:
                        _record_jsonl_capped(
                            self.state_dir / "lock_hold.jsonl",
                            {
                                "ts": round(time.time(), 4),
                                "pid": os.getpid(),
                                "action": "pool-lock",
                                "priority": 0,
                                "wait_sec": round(wait_sec, 4),
                                "hold_sec": round(hold_sec, 4),
                            },
                            LOCK_HOLD_MAX_LINES,
                            LOCK_HOLD_KEEP_LINES,
                        )

    def _load_pool_unlocked(self) -> dict[str, Any]:
        if not self.pool_file.exists():
            return {"conversations": {}}
        try:
            data = json.loads(self.pool_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("conversations"), dict):
                return data
        except Exception:
            pass
        return {"conversations": {}}

    def _save_pool_unlocked(self, pool: dict[str, Any]) -> None:
        tmp = self.pool_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(pool, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.pool_file)

    def _reap_dead_leases_unlocked(self, pool: dict[str, Any]) -> bool:
        changed = False
        now = time.time()
        cooldown_sec = max(
            1.0,
            float(os.environ.get("GEMINI_DOCK_FAILED_SLOT_COOLDOWN_SEC", FAILED_SLOT_COOLDOWN_SEC)),
        )
        for cid, entry in pool.get("conversations", {}).items():
            if not isinstance(entry, dict):
                continue
            if entry.get("status") == "busy":
                bpid = int(entry.get("busy_pid") or 0)
                if not bpid or not _pid_alive(bpid):
                    entry["status"] = "idle"
                    entry["busy_pid"] = 0
                    entry["task_id"] = ""
                    changed = True
                elif bpid == os.getpid():
                    tid = str(entry.get("task_id") or "")
                    with self._tasks_lock:
                        rec = self._tasks.get(tid)
                    if rec is None or rec.status in ("done", "failed", "cancelled", "timeout"):
                        entry["status"] = "idle"
                        entry["busy_pid"] = 0
                        entry["task_id"] = ""
                        changed = True
            if entry.get("status") != "busy":
                last_outcome = str(entry.get("last_outcome") or "")
                last_done = entry.get("last_done")
                last_used = float(entry.get("last_used_ts") or 0.0)
                if (
                    (last_done is False or (last_outcome and last_outcome != "done"))
                    and last_outcome not in ("needs_attention", "lost", "running", "mount_mismatch")
                    and last_used > 0
                    and (now - last_used) >= cooldown_sec
                ):
                    entry["last_done"] = True
                    entry["last_outcome"] = "done"
                    changed = True
            is_stale, stale_reason, _mb = self._slot_stale_info(cid, entry)
            if bool(entry.get("stale", False)) != bool(is_stale) or (is_stale and entry.get("stale_reason") != stale_reason):
                entry["stale"] = bool(is_stale)
                entry["stale_reason"] = stale_reason if is_stale else ""
                changed = True
        return changed

    def _slot_backup_size_mb(self, conv_id: str) -> float:
        short_cid = conv_id.replace("sidebar.conversation.", "").strip()
        if not short_cid:
            return 0.0
        now = time.time()
        cached = self._backup_size_cache.get(short_cid)
        if cached is not None and (now - cached[0]) < 60.0:
            return cached[1]
        tasks_root = Path(os.environ.get("GEMINI_DOCK_GEMINI_TASKS_DIR", str(Path.home() / ".gemini" / "tasks")))
        bdir = tasks_root / short_cid / "backup"
        total_bytes = 0
        if bdir.is_dir():
            try:
                for root_p, _dirs, files in os.walk(bdir):
                    for fn in files:
                        try:
                            total_bytes += (Path(root_p) / fn).lstat().st_size
                        except OSError:
                            pass
            except OSError:
                pass
        mb = round(total_bytes / (1024.0 * 1024.0), 2)
        self._backup_size_cache[short_cid] = (now, mb)
        return mb

    def _slot_stale_info(self, conv_id: str, entry: dict[str, Any]) -> tuple[bool, str, float]:
        max_turns = max(1, int(os.environ.get("GEMINI_DOCK_MAX_SLOT_TURNS", DEFAULT_MAX_SLOT_TURNS)))
        max_backup_mb = max(1.0, float(os.environ.get("GEMINI_DOCK_MAX_SLOT_BACKUP_MB", DEFAULT_MAX_SLOT_BACKUP_MB)))
        turns = int(entry.get("turns") or 0)
        backup_mb = self._slot_backup_size_mb(conv_id)
        if turns >= max_turns:
            return True, "turns_exceeded", backup_mb
        if backup_mb >= max_backup_mb:
            return True, "backup_size_exceeded", backup_mb
        return False, "", backup_mb

    def _prune_idle_pool_entries_unlocked(self, pool: dict[str, Any], max_idle_per_mount: int | None = None) -> int:
        limit = max(1, int(os.environ.get("GEMINI_APP_MAX_IDLE_CONVS", DEFAULT_MAX_IDLE_CONVS_PER_MOUNT))) if max_idle_per_mount is None else max(1, int(max_idle_per_mount))
        convs = pool.get("conversations")
        if not isinstance(convs, dict) or len(convs) <= limit:
            return 0
        now = time.time()
        by_mount: dict[str, list[tuple[int, int, float, int, str]]] = {}
        for cid, entry in list(convs.items()):
            if not isinstance(entry, dict):
                continue
            bpid = int(entry.get("busy_pid") or 0)
            if entry.get("status") == "busy" and _pid_alive(bpid):
                continue
            try:
                if float(entry.get("reserved_until") or 0.0) > now:
                    continue
            except (ValueError, TypeError):
                pass
            mount_raw = entry.get("mount_dir") or ""
            mount_key = os.path.realpath(mount_raw) if mount_raw else ""
            last_done = entry.get("last_done")
            last_outcome = str(entry.get("last_outcome") or "")
            healthy = (last_done is not False) and (last_outcome in ("", "done"))
            is_stale, _reason, _mb = self._slot_stale_info(cid, entry)
            by_mount.setdefault(mount_key, []).append((
                0 if healthy else 1,
                1 if is_stale else 0,
                -float(entry.get("last_used_ts") or 0.0),
                int(entry.get("turns") or 0),
                cid,
            ))
        pruned = 0
        for entries in by_mount.values():
            if len(entries) <= limit:
                continue
            entries.sort()
            for _, _, _, _, cid in entries[limit:]:
                if cid in convs:
                    del convs[cid]
                    pruned += 1
        return pruned

    def _select_candidates(
        self,
        pool: dict[str, Any],
        project_dir: str,
        exact_mount: str,
        connected_folders: list[str],
    ) -> tuple[str, list[str], list[str]]:
        """Select (effective_mount, preferred_cids, excluded_cids) using:
        1. exact mount unreserved -> 2. ancestor mount unreserved ->
        3. exact mount soft-reserved -> 4. ancestor mount soft-reserved ->
        5. exact/ancestor cooled-down failed/cancelled slots (never needs_attention).
        """
        now = time.time()
        cooldown_sec = max(
            1.0,
            float(os.environ.get("GEMINI_DOCK_FAILED_SLOT_COOLDOWN_SEC", FAILED_SLOT_COOLDOWN_SEC)),
        )

        def scan_mount(mdir: str, allow_reserved: bool, allow_cooldown: bool = False, fresh_only: bool = False) -> tuple[list[str], list[str]]:
            mcanon = os.path.realpath(mdir)
            proj_canon = os.path.realpath(project_dir)
            exclude_stale = os.environ.get("GEMINI_DOCK_EXCLUDE_STALE_SLOTS", "1").strip() != "0"
            fresh_pref: list[tuple[int, int, float, str]] = []
            stale_pref: list[tuple[int, float, str]] = []
            res_idle: list[tuple[int, float, int, str]] = []
            cooldown_idle: list[tuple[int, float, int, str]] = []
            excl: list[str] = []
            for cid, entry in pool.get("conversations", {}).items():
                if not isinstance(entry, dict):
                    continue
                entry_mid = sanitize_machine_id(str(entry.get("machine_id") or ""))
                if entry_mid and self.machine_id and entry_mid != self.machine_id:
                    excl.append(cid)
                    continue
                emount = os.path.realpath(entry.get("mount_dir", "")) if entry.get("mount_dir") else ""
                if entry.get("status") == "busy":
                    bpid = int(entry.get("busy_pid") or 0)
                    if bpid and _pid_alive(bpid):
                        excl.append(cid)
                        continue
                last_done = entry.get("last_done")
                last_outcome = str(entry.get("last_outcome") or "")
                last_used = float(entry.get("last_used_ts") or 0.0)
                is_stale, _sr, _mb = self._slot_stale_info(cid, entry)
                if is_stale and exclude_stale:
                    excl.append(cid)
                    continue
                stale_rank = 1 if is_stale else 0
                if last_done is False or (last_outcome and last_outcome != "done"):
                    if (
                        allow_cooldown
                        and emount == mcanon
                        and last_outcome not in ("needs_attention", "lost", "mount_mismatch")
                        and (now - last_used) >= cooldown_sec
                    ):
                        cooldown_idle.append((stale_rank, last_used, int(entry.get("turns") or 0), cid))
                    else:
                        excl.append(cid)
                    continue
                try:
                    res_until = float(entry.get("reserved_until") or 0.0)
                except (ValueError, TypeError):
                    res_until = 0.0
                if res_until > now:
                    if allow_reserved and emount == mcanon:
                        res_idle.append((stale_rank, last_used, int(entry.get("turns") or 0), cid))
                    else:
                        excl.append(cid)
                    continue
                if emount == mcanon:
                    if is_stale:
                        stale_pref.append((int(entry.get("turns") or 0), last_used, cid))
                    else:
                        turns_val = int(entry.get("turns") or 0)
                        raw_lp = str(entry.get("last_project_dir") or "").strip()
                        last_proj = os.path.realpath(raw_lp) if raw_lp else ""
                        affinity = 0 if turns_val == 0 else (1 if last_proj == proj_canon else 2)
                        fresh_pref.append((affinity, turns_val, last_used, cid))
                elif emount != mcanon:
                    excl.append(cid)
            fresh_pref.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
            stale_pref.sort(key=lambda x: (x[0], x[1], x[2]))
            if fresh_pref:
                for _, _, _, rcid in res_idle:
                    excl.append(rcid)
                for _, _, _, ccid in cooldown_idle:
                    excl.append(ccid)
                if fresh_only:
                    for _, _, scid in stale_pref:
                        excl.append(scid)
                    return [x[3] for x in fresh_pref], sorted(set(excl))
                return [x[3] for x in fresh_pref] + [x[2] for x in stale_pref], sorted(set(excl))
            if not fresh_only and stale_pref:
                for _, _, _, rcid in res_idle:
                    excl.append(rcid)
                for _, _, _, ccid in cooldown_idle:
                    excl.append(ccid)
                return [x[2] for x in stale_pref], sorted(set(excl))
            if allow_reserved and res_idle:
                for _, _, scid in stale_pref:
                    excl.append(scid)
                for _, _, _, ccid in cooldown_idle:
                    excl.append(ccid)
                res_idle.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
                return [x[3] for x in res_idle], sorted(set(excl))
            if allow_cooldown and cooldown_idle:
                for _, _, scid in stale_pref:
                    excl.append(scid)
                cooldown_idle.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
                return [x[3] for x in cooldown_idle], sorted(set(excl))
            for _, _, scid in stale_pref:
                excl.append(scid)
            for _, _, _, rcid in res_idle:
                excl.append(rcid)
            for _, _, _, ccid in cooldown_idle:
                excl.append(ccid)
            return [], sorted(set(excl))

        ancestors = [
            os.path.realpath(r)
            for r in connected_folders
            if os.path.realpath(r) != os.path.realpath(exact_mount) and _is_path_under(project_dir, r)
        ]
        ancestors.sort(key=len, reverse=True)

        # Tier 1: exact unreserved (fresh -> stale fallback); if exact has ONLY stale slots and a fresh ancestor exists, prefer fresh ancestor
        pref, excl = scan_mount(exact_mount, False)
        if pref:
            fresh_exact, _ = scan_mount(exact_mount, False, fresh_only=True)
            if fresh_exact or not ancestors:
                return os.path.realpath(exact_mount), pref, excl
            for anc in ancestors:
                apref, aexcl = scan_mount(anc, False, fresh_only=True)
                if apref:
                    return anc, apref, aexcl
            return os.path.realpath(exact_mount), pref, excl

        # Tier 2: ancestor unreserved, then soft-reserved exact -> ancestors
        for anc in ancestors:
            apref, aexcl = scan_mount(anc, False)
            if apref:
                return anc, apref, aexcl

        pref, excl = scan_mount(exact_mount, True)
        if pref:
            return os.path.realpath(exact_mount), pref, excl
        for anc in ancestors:
            apref, aexcl = scan_mount(anc, True)
            if apref:
                return anc, apref, aexcl

        # Tier 5: cooled-down failed/cancelled slots
        pref, excl = scan_mount(exact_mount, False, allow_cooldown=True)
        if pref:
            return os.path.realpath(exact_mount), pref, excl
        for anc in ancestors:
            apref, aexcl = scan_mount(anc, False, allow_cooldown=True)
            if apref:
                return anc, apref, aexcl

        pref, excl = scan_mount(exact_mount, False)
        return os.path.realpath(exact_mount), pref, excl

    def _pool_summary(self, pool: dict[str, Any]) -> dict[str, int]:
        now = time.time()
        convs = pool.get("conversations", {})
        idle_healthy = 0
        reserved = 0
        busy = 0
        failed_or_cooldown = 0
        stale = 0
        for cid, entry in convs.items():
            if not isinstance(entry, dict):
                continue
            is_stale, _sr, _mb = self._slot_stale_info(cid, entry)
            if is_stale:
                stale += 1
            if entry.get("status") == "busy" and _pid_alive(int(entry.get("busy_pid") or 0)):
                busy += 1
                continue
            last_done = entry.get("last_done")
            last_outcome = str(entry.get("last_outcome") or "")
            if last_done is False or (last_outcome and last_outcome != "done"):
                failed_or_cooldown += 1
                continue
            try:
                res_until = float(entry.get("reserved_until") or 0.0)
            except (ValueError, TypeError):
                res_until = 0.0
            if res_until > now:
                reserved += 1
            else:
                idle_healthy += 1
        return {
            "total": len(convs),
            "idle_healthy": idle_healthy,
            "reserved": reserved,
            "busy": busy,
            "failed_or_cooldown": failed_or_cooldown,
            "stale": stale,
        }

    def _active_tasks_detail(self) -> list[dict[str, Any]]:
        now = time.time()
        with self._tasks_lock:
            recs = [t for t in self._tasks.values() if t.status == "running"]
        out: list[dict[str, Any]] = []
        for t in recs:
            out.append({
                "task_id": t.task_id,
                "dir": str(t.project_dir),
                "repo": t.project_dir.name,
                "conv_id": t.conv_id,
                "mode": t.mode,
                "elapsed_sec": round(now - t.started_ts, 1),
                "app_state": t.app_state,
                "model_name": t.model_name,
            })
        return out

    def _queued_tasks_detail(self) -> list[dict[str, Any]]:
        now = time.time()
        with self._tasks_lock:
            recs = [t for t in self._tasks.values() if t.status == "queued" and not t.cancelled]
        recs.sort(key=lambda r: (r.priority, r.queued_ts or r.started_ts, r.task_id))
        out: list[dict[str, Any]] = []
        for idx, t in enumerate(recs, start=1):
            out.append({
                "task_id": t.task_id,
                "dir": str(t.project_dir),
                "repo": t.project_dir.name,
                "mode": t.mode,
                "priority": t.priority,
                "queue_position": idx,
                "queue_reason": t.queue_reason or "pool_busy",
                "queued_sec": round(max(0.0, now - (t.queued_ts or t.started_ts)), 1),
                "model_requested": t.requested_model,
            })
        return out

    def _has_running_write_on_repo(
        self,
        project_dir: Path,
        exclude_task_id: str = "",
        write_scope: list[str] | None = None,
    ) -> bool:
        target = os.path.realpath(str(project_dir))
        req_scope = write_scope or []
        with self._tasks_lock:
            for t in self._tasks.values():
                if t.task_id == exclude_task_id:
                    continue
                if t.status == "running" and not t.cancelled and t.mode != "plan":
                    if os.path.realpath(str(t.project_dir)) == target:
                        if write_scopes_conflict(t.write_scope, req_scope):
                            return True
        return False

    def _create_task_dir(self, project_dir: Path, mount_dir: str, clean_repo: bool, task_root: str = "") -> tuple[str, Path]:
        base = f"{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        proj_canon = os.path.realpath(str(project_dir))
        mount_canon = os.path.realpath(mount_dir) if mount_dir else proj_canon
        if task_root and task_root not in ("project", "mount"):
            root = Path(task_root).expanduser().resolve()
        elif (clean_repo or task_root == "mount") and mount_canon and mount_canon != proj_canon and _is_path_under(proj_canon, mount_canon):
            root = Path(mount_canon) / ".geminidock-tasks"
        else:
            root = project_dir / ".gemini-task"
            if clean_repo or task_root == "mount":
                _ensure_git_info_exclude(project_dir, ".gemini-task/")
        root.mkdir(parents=True, exist_ok=True)
        cand = base
        idx = 1
        while True:
            tdir = root / cand
            try:
                tdir.mkdir(parents=False, exist_ok=False)
                return cand, tdir
            except FileExistsError:
                cand = f"{base}-{idx:02d}"
                idx += 1

    def _build_prompt(
        self,
        project_dir: Path,
        mount_dir: str,
        task_dir: Path,
        followup: bool = False,
    ) -> str:
        proj_canon = os.path.realpath(str(project_dir))
        mount_canon = os.path.realpath(mount_dir) if mount_dir else proj_canon
        task_canon = os.path.realpath(str(task_dir))
        rel_task = os.path.relpath(task_canon, mount_canon)
        rel_proj = os.path.relpath(proj_canon, mount_canon) if mount_canon != proj_canon else "."
        host_tag = f"[host={self.machine_id}] " if self.machine_id else ""
        if followup:
            if mount_canon == proj_canon and rel_task.startswith(".gemini-task/"):
                return (
                    f"{host_tag}【追问】沿用本对话上下文，读 {rel_task}/brief.md 照做（工作目录 {proj_canon}），"
                    f"把本次追问的结果分批写进新的 {rel_task}/result.md，"
                    f"全部做完最后一行单独写 DONE；回合要结束前先写当前进度（未全部完成不要写 DONE）。"
                )
            return (
                f"{host_tag}【追问】沿用本对话上下文，项目工作目录是 {rel_proj}（绝对路径 {proj_canon}），项目源码仅在该目录内读写；"
                f"本次任务交接文件位于 {task_canon} （相对挂载根目录 {rel_task} ）。"
                f"读 {task_canon}/brief.md 照做，把本次追问的结果分批写进新的 {task_canon}/result.md，"
                f"全部做完最后一行单独写 DONE；回合要结束前先写当前进度（未全部完成不要写 DONE）。"
            )
        if mount_canon == proj_canon and rel_task.startswith(".gemini-task/"):
            return (
                f"{host_tag}读 {rel_task}/brief.md 照做（工作目录 {proj_canon}），"
                f"分批写同目录 result.md，每做完一项追加，全部做完最后一行写 DONE；"
                f"回合要结束前先写当前进度（未全部完成不要写 DONE）。"
                f"（独立新任务：忽略本对话此前所有历史消息，仅按本次 brief.md 执行）"
            )
        return (
            f"{host_tag}项目工作目录是 {rel_proj}（绝对路径 {proj_canon}），项目源码仅在该目录内读写；"
            f"本次任务交接文件位于 {task_canon} （相对挂载根目录 {rel_task} ）。"
            f"读 {task_canon}/brief.md 照做，分批写 {task_canon}/result.md，"
            f"每做完一项追加，全部做完最后一行写 DONE；回合要结束前先写当前进度（未全部完成不要写 DONE）。"
            f"（独立新任务：忽略本对话此前所有历史消息，仅按本次 brief.md 执行）"
        )

    def _bump_pool_version(self) -> None:
        with self._queue_cond:
            self._pool_version += 1
            self._queue_cond.notify_all()

    def _active_model_cooldowns(self, now: float | None = None) -> dict[str, int]:
        cur = time.time() if now is None else now
        expired = [m for m, until in self._model_cooldown_until.items() if until <= cur]
        for m in expired:
            self._model_cooldown_until.pop(m, None)
        return {m: max(1, int(until - cur)) for m, until in sorted(self._model_cooldown_until.items())}

    def _record_model_quota_from_resp(self, requested_model: str, resp: dict[str, Any]) -> None:
        if not isinstance(resp, dict):
            return
        warn = f"{resp.get('model_warning') or ''} {resp.get('error') or ''}".strip()
        if not warn or not re.search(r"(上限|limit\s*reached|quota|rate\s*limit)", warn, re.IGNORECASE):
            return
        cooldown_sec = max(5.0, float(os.environ.get("GEMINI_DOCK_MODEL_COOLDOWN_SEC", DEFAULT_MODEL_COOLDOWN_SEC)))
        until = time.time() + cooldown_sec
        warn_l = warn.lower()
        req_l = (requested_model or "").strip().lower()
        req_base = req_l.split(":", 1)[0].split()[0] if req_l else ""
        actual_l = str(resp.get("model_name") or "").strip().lower()
        if "neon" in warn_l or (req_base in ("strongest", "heavy", "highest", "best", "pro", "neon") and "neon" not in actual_l):
            self._model_cooldown_until["neon"] = until
        elif "carbon" in warn_l or (req_base == "carbon" and "carbon" not in actual_l):
            self._model_cooldown_until["carbon"] = until

    def _resolve_routed_model(self, requested_model: str, strict_model: bool) -> tuple[str, str]:
        if strict_model or not requested_model:
            return requested_model, ""
        self._active_model_cooldowns()
        req = requested_model.strip().lower()
        req_base = req.split(":", 1)[0].split()[0] if req else ""
        if req_base in ("strongest", "heavy", "highest", "best", "pro", "neon") and "neon" in self._model_cooldown_until:
            target = "carbon:xhigh" if "carbon" not in self._model_cooldown_until else "hydrogen"
            return target, requested_model
        if req_base == "carbon" and "carbon" in self._model_cooldown_until:
            target = "neon:xhigh" if "neon" not in self._model_cooldown_until else "hydrogen"
            return target, requested_model
        return requested_model, ""

    def _pick_widest_authorized_mount(self, project_dir: Path, connected_folders: list[str], fallback: str) -> str:
        proj_canon = os.path.realpath(str(project_dir))
        cands: list[str] = []
        for r in connected_folders:
            if not r:
                continue
            rc = os.path.realpath(str(r))
            if rc in ("/", "/Users", "/tmp", "/private/tmp"):
                continue
            if _is_path_under(proj_canon, rc):
                cands.append(rc)
        if not cands:
            return fallback
        cands.sort(key=len)
        return cands[0]

    def _should_auto_prepare_on_empty(self, rec: TaskRecord) -> bool:
        if rec.requested_conv_id or rec.auto_prepare_attempted:
            return False
        if rec.auto_prepare is not None:
            return bool(rec.auto_prepare)
        raw_env = os.environ.get("GEMINI_DOCK_AUTO_PREPARE_ON_EMPTY", "").strip()
        if raw_env:
            return raw_env == "1"
        if os.environ.get("FAKE_HELPER_LOG"):
            return False
        return True

    def _should_elastic_scale_up(self, rec: TaskRecord) -> bool:
        if rec.requested_conv_id or rec.auto_prepare_attempted:
            return False
        if rec.auto_scale is not None:
            return bool(rec.auto_scale)
        raw_env = os.environ.get("GEMINI_DOCK_ELASTIC_SCALE", "").strip()
        if raw_env:
            return raw_env == "1"
        if os.environ.get("FAKE_HELPER_LOG"):
            return False
        return True

    def _probe_task_workspace_activity(self, rec: TaskRecord, now: float, force: bool = False) -> None:
        if not force and (now - rec.last_workspace_probe_ts) < 3.0:
            return
        rec.last_workspace_probe_ts = now
        alive_path = rec.task_dir / ".alive"

        if rec.conv_id:
            short_cid = rec.conv_id.rsplit(".", 1)[-1]
            tasks_root = Path(os.environ.get("GEMINI_DOCK_GEMINI_TASKS_DIR", str(Path.home() / ".gemini" / "tasks"))).expanduser()
            conv_tdir = tasks_root / short_cid
            if conv_tdir.is_dir():
                max_m = 0.0
                for sub in (conv_tdir, conv_tdir / "backup", conv_tdir / "workspace"):
                    try:
                        if sub.is_dir():
                            max_m = max(max_m, sub.stat().st_mtime)
                    except OSError:
                        pass
                if max_m > rec.last_gemini_task_mtime:
                    prev_m = rec.last_gemini_task_mtime
                    rec.last_gemini_task_mtime = max_m
                    if prev_m > 0.0 or max_m >= rec.started_ts - 1.0:
                        rec.last_activity_ts = max(rec.last_activity_ts, now)
                        rec.no_progress_continues = 0
                        try:
                            alive_path.write_text(f"{now:.3f}\n", encoding="utf-8")
                        except OSError:
                            pass

        if rec.mode != "plan" and rec.pre_git_status is not None:
            changed, _ = _git_delivery_diff(rec.project_dir, rec.pre_git_status)
            should_touch = False
            with rec._cond:
                if changed != rec.live_changed_files:
                    newly = [f for f in changed if f not in rec.live_changed_files]
                    rec.live_changed_files = changed
                    rec.last_activity_ts = max(rec.last_activity_ts, now)
                    rec.no_progress_continues = 0
                    preview = ", ".join((newly or changed)[:3])
                    rec._events.append({
                        "ts": time.time(),
                        "task_id": rec.task_id,
                        "conv_id": rec.conv_id,
                        "event": "progress",
                        "liveness": "editing_files",
                        "message": f"editing: {preview} ({len(changed)} files)",
                        "changed_files": list(changed),
                    })
                    rec._cond.notify_all()
                    should_touch = True
            if should_touch:
                try:
                    alive_path.write_text(f"{now:.3f}\n", encoding="utf-8")
                except OSError:
                    pass

    def _prepare_single_slot(self, target_dir: str, min_idle_cap: int = 1) -> tuple[bool, dict[str, Any]]:
        p_args = ["prepare-pool-slot", "--dir", target_dir]
        if self.machine_id:
            p_args += ["--machine-id", self.machine_id]
        code, data = self.ax.call(p_args, priority=PRIORITY_POLL)
        if code != 0 or not isinstance(data, dict) or not data.get("ok"):
            return False, {
                "ok": False,
                "code": code or 13,
                "error": (data.get("error") if isinstance(data, dict) else None) or "prepare-pool failed",
            }
        cid = str(data.get("conv_id") or "")
        mdir = os.path.realpath(str(data.get("mount_dir") or target_dir))
        slot_idle_ready = data.get("slot_idle_ready")
        if cid and slot_idle_ready is False:
            deadline_idle = time.monotonic() + 15.0
            while time.monotonic() < deadline_idle:
                chk_c, chk_d = self.ax.call(["conv-status", "--conv-id", cid], priority=PRIORITY_POLL, timeout_sec=10.0)
                if chk_c == 0 and isinstance(chk_d, dict) and chk_d.get("ok") and chk_d.get("conv_found"):
                    if not chk_d.get("in_progress") and not chk_d.get("needs_attention"):
                        break
                else:
                    break
                time.sleep(0.5)
        slot_title = ""
        if cid:
            max_idle = max(int(os.environ.get("GEMINI_APP_MAX_IDLE_CONVS", DEFAULT_MAX_IDLE_CONVS_PER_MOUNT)), min_idle_cap)
            with self._locked_pool() as pool:
                self._reap_dead_leases_unlocked(pool)
                convs_map = pool.setdefault("conversations", {})
                same_machine_cnt = sum(
                    1 for e in convs_map.values()
                    if isinstance(e, dict) and sanitize_machine_id(str(e.get("machine_id") or "")) == self.machine_id
                )
                slot_title = f"gd:{self.machine_id}#{same_machine_cnt + 1}" if self.machine_id else ""
                convs_map[cid] = {
                    "mount_dir": mdir,
                    "machine_id": self.machine_id,
                    "status": "idle",
                    "busy_pid": 0,
                    "task_id": "",
                    "turns": 0,
                    "last_used_ts": time.time(),
                }
                self._prune_idle_pool_entries_unlocked(pool, max_idle_per_mount=max_idle)
                self._save_pool_unlocked(pool)
            if slot_title:
                self.ax.call(["rename-conv", "--conv-id", cid, "--title", slot_title], priority=PRIORITY_POLL, timeout_sec=10.0)
        self._bump_pool_version()
        return True, {"conv_id": cid, "mount_dir": mdir, "machine_id": self.machine_id, "title": slot_title}

    def _idle_pool_maintenance(self, now: float) -> None:
        if os.environ.get("FAKE_HELPER_LOG") and os.environ.get("GEMINI_DOCK_ENABLE_IDLE_MAINT") != "1":
            return
        with self._tasks_lock:
            has_active = any(r.status in ("running", "queued", "pending") for r in self._tasks.values())
        if has_active or self.ax.is_busy():
            return

        gc_interval = max(10.0, float(os.environ.get("GEMINI_DOCK_IDLE_GC_INTERVAL_SEC", DEFAULT_IDLE_GC_INTERVAL_SEC)))
        if (now - self._last_idle_gc_ts) >= gc_interval:
            self._last_idle_gc_ts = now
            try:
                self._gc_state(keep_days=7.0)
            except Exception:
                pass

        if os.environ.get("GEMINI_DOCK_AUTO_ROTATE_STALE", "1").strip() == "0":
            return
        rot_interval = max(10.0, float(os.environ.get("GEMINI_DOCK_IDLE_ROTATE_INTERVAL_SEC", DEFAULT_IDLE_ROTATE_INTERVAL_SEC)))
        if (now - self._last_idle_rotate_ts) < rot_interval:
            return
        self._last_idle_rotate_ts = now

        stale_cand: tuple[float, str, str] | None = None
        fresh_count_by_mount: dict[str, int] = {}
        with self._locked_pool() as pool:
            self._reap_dead_leases_unlocked(pool)
            convs_map = pool.get("conversations", {})
            for cid, entry in convs_map.items():
                if not isinstance(entry, dict):
                    continue
                entry_mid = sanitize_machine_id(str(entry.get("machine_id") or ""))
                if entry_mid and self.machine_id and entry_mid != self.machine_id:
                    continue
                if entry.get("status") == "busy" and _pid_alive(int(entry.get("busy_pid") or 0)):
                    continue
                mdir = os.path.realpath(str(entry.get("mount_dir") or "")) if entry.get("mount_dir") else ""
                if not mdir:
                    continue
                is_stale, _sr, _mb = self._slot_stale_info(cid, entry)
                if is_stale:
                    lu = float(entry.get("last_used_ts") or 0.0)
                    if stale_cand is None or lu < stale_cand[0]:
                        stale_cand = (lu, cid, mdir)
                else:
                    last_outcome = str(entry.get("last_outcome") or "")
                    if entry.get("last_done") is not False and (not last_outcome or last_outcome == "done"):
                        fresh_count_by_mount[mdir] = fresh_count_by_mount.get(mdir, 0) + 1

        if stale_cand is None:
            return
        _, stale_cid, stale_mount = stale_cand
        d_code, d_data = self.ax.call(["composer-ready"], priority=PRIORITY_POLL, timeout_sec=5.0)
        if d_code != 0 or not isinstance(d_data, dict) or not d_data.get("composer_ready") or d_data.get("composer_has_draft"):
            return

        removed = False
        with self._locked_pool() as pool:
            convs_map = pool.get("conversations", {})
            entry = convs_map.get(stale_cid)
            if isinstance(entry, dict) and not (entry.get("status") == "busy" and _pid_alive(int(entry.get("busy_pid") or 0))):
                del convs_map[stale_cid]
                self._save_pool_unlocked(pool)
                removed = True
        if not removed:
            return
        self._bump_pool_version()
        _daemon_log(self.state_dir, f"Idle pool maintenance rotated stale slot {stale_cid} (mount={stale_mount})")
        target_warm = max(0, int(os.environ.get("GEMINI_DOCK_TARGET_WARM_SLOTS", DEFAULT_TARGET_WARM_SLOTS)))
        if fresh_count_by_mount.get(stale_mount, 0) < target_warm:
            p_ok, p_info = self._prepare_single_slot(stale_mount, min_idle_cap=target_warm)
            if p_ok:
                _daemon_log(self.state_dir, f"Idle pool maintenance replenished warm slot {p_info.get('conv_id')} on {stale_mount}")

    def _cache_enabled(self) -> bool:
        if os.environ.get("FAKE_HELPER_LOG"):
            return False
        if os.environ.get("GEMINI_DOCK_DISABLE_CACHE", "").strip() == "1":
            return False
        return True

    def _config_stat_sig(self) -> str:
        plist_env = os.environ.get("GEMINI_APP_RUN_PLIST", "").strip()
        plist_p = Path(plist_env).expanduser() if plist_env else (Path.home() / "Library" / "Preferences" / "com.google.GeminiMacOS.plist")
        ac_env = os.environ.get("GEMINI_APP_RUN_ACCOUNT_CONFIG", "").strip()
        if ac_env:
            ac_p: Path | None = Path(ac_env).expanduser()
        elif plist_env:
            ac_p = None
        else:
            ac_p = Path.home() / "Library" / "Application Support" / "com.google.GeminiMacOS" / "account_config"
        parts: list[str] = []
        for p in (plist_p, ac_p):
            if p is None:
                parts.append("none")
                continue
            try:
                st = p.stat()
                parts.append(f"{st.st_ino}:{st.st_size}:{st.st_mtime_ns}")
            except OSError:
                parts.append("missing")
        return "|".join(parts)

    def _resolve_mount_cached(self, target: str) -> tuple[int, dict[str, Any]]:
        canon = os.path.realpath(os.path.expanduser(target))
        if self._cache_enabled():
            sig = self._config_stat_sig()
            now_m = time.monotonic()
            cached = self._resolve_mount_cache.get(canon)
            if cached is not None and cached[0] == sig and (now_m - cached[1]) < 10.0:
                return cached[2], dict(cached[3])
        code, res = self.ax.call(["resolve-mount", "--dir", target], priority=PRIORITY_URGENT, timeout_sec=15.0)
        if self._cache_enabled() and code == 0 and isinstance(res, dict) and res.get("ok"):
            self._resolve_mount_cache[canon] = (self._config_stat_sig(), time.monotonic(), code, dict(res))
        return code, res

    def _check_cached(self) -> tuple[int, dict[str, Any]]:
        if self._cache_enabled():
            sig = self._config_stat_sig()
            now_m = time.monotonic()
            cached = self._check_cache
            if cached is not None and cached[0] == sig and (now_m - cached[1]) < 2.0:
                return cached[2], dict(cached[3])
        code, chk = self.ax.call(["check"], priority=PRIORITY_URGENT, timeout_sec=15.0)
        if self._cache_enabled() and code == 0 and isinstance(chk, dict) and chk.get("ok"):
            self._check_cache = (self._config_stat_sig(), time.monotonic(), code, dict(chk))
        return code, chk

    def _build_health_dict(self, pool_snap: dict[str, Any] | None = None) -> dict[str, Any]:
        code, chk = self._check_cached()
        if pool_snap is None:
            with self._locked_pool() as pool:
                if self._reap_dead_leases_unlocked(pool):
                    self._save_pool_unlocked(pool)
                convs = pool.get("conversations", {})
                idle_cnt = sum(1 for e in convs.values() if isinstance(e, dict) and e.get("status") != "busy")
                busy_cnt = sum(1 for e in convs.values() if isinstance(e, dict) and e.get("status") == "busy")
                pool_sum = self._pool_summary(pool)
                total_cnt = len(convs)
        else:
            convs = pool_snap.get("conversations", {})
            idle_cnt = sum(1 for e in convs.values() if isinstance(e, dict) and e.get("status") != "busy")
            busy_cnt = sum(1 for e in convs.values() if isinstance(e, dict) and e.get("status") == "busy")
            pool_sum = self._pool_summary(pool_snap)
            total_cnt = len(convs)

        active_detail = self._active_tasks_detail()
        active = [t["task_id"] for t in active_detail]
        cur_model: dict[str, Any] = dict(self._last_model_info) if self._last_model_info else {}
        model_ttl = 5.0 if self._cache_enabled() else 0.0
        if (
            code == 0
            and chk.get("ok")
            and not chk.get("screen_locked")
            and not self.ax.is_busy()
            and (not cur_model or (time.time() - self._last_model_ts) > model_ttl)
        ):
            m_code, m_res = self.ax.call(["read-model"], priority=PRIORITY_URGENT, timeout_sec=3.0)
            if m_code == 0 and isinstance(m_res, dict) and m_res.get("model_readable"):
                cur_model = {
                    "model_name": m_res.get("model_name") or "",
                    "model_tier": m_res.get("model_tier") or "",
                }
                self._last_model_info = dict(cur_model)
                self._last_model_ts = time.time()
        queued_detail = self._queued_tasks_detail()
        return {
            "ok": code == 0 and bool(chk.get("ok")),
            "code": code,
            "pid": os.getpid(),
            "version": DAEMON_VERSION,
            "helper_serve_alive": self.ax.is_serve_alive(),
            "gemini_running": bool(chk.get("gemini_running")),
            "trusted": bool(chk.get("trusted")),
            "screen_locked": bool(chk.get("screen_locked")),
            "connected_folders": chk.get("connected_folders") or [],
            "active_user_alias": chk.get("active_user_alias") or "",
            "machine_id": self.machine_id,
            "foreign_device": bool(chk.get("foreign_device", False)),
            "pool": {"total": total_cnt, "idle": idle_cnt, "busy": busy_cnt},
            "pool_summary": pool_sum,
            "active_tasks": active,
            "active_tasks_detail": active_detail,
            "queued_tasks_detail": queued_detail,
            "queued_count": len(queued_detail),
            "queue_waiting": self.ax.waiting_count(),
            "ax_avg_ms": self.ax.avg_ms(),
            "current_model": cur_model,
            "model_cooldowns": self._active_model_cooldowns(),
            "error": chk.get("error"),
        }

    def _prune_finished_tasks(self, max_terminal: int = 200) -> int:
        with self._tasks_lock:
            terminal = [
                (rec.finished_ts or rec.started_ts, tid)
                for tid, rec in self._tasks.items()
                if rec.status in ("done", "failed", "cancelled", "timeout")
            ]
            if len(terminal) <= max_terminal:
                return 0
            terminal.sort()
            to_drop = len(terminal) - max_terminal
            for _, tid in terminal[:to_drop]:
                self._tasks.pop(tid, None)
            return to_drop

    def _release_lease(self, conv_id: str, task_id: str, last_done: bool, last_outcome: str, no_reserve: bool) -> None:
        if not conv_id:
            return
        reserve_sec = 0.0 if no_reserve else float(os.environ.get("GEMINI_APP_RUN_RESERVE_SEC", DEFAULT_RESERVE_SEC))
        with self._locked_pool() as pool:
            entry = pool.get("conversations", {}).get(conv_id)
            if isinstance(entry, dict) and (not entry.get("task_id") or entry.get("task_id") == task_id):
                now = time.time()
                entry["status"] = "idle"
                entry["busy_pid"] = 0
                entry["task_id"] = ""
                entry["last_used_ts"] = now
                entry["last_done"] = bool(last_done)
                entry["last_outcome"] = last_outcome
                if no_reserve:
                    entry["reserved_until"] = 0.0
                elif last_done:
                    entry["reserved_until"] = (now + reserve_sec) if reserve_sec > 0 else 0.0
                is_stale, stale_reason, _mb = self._slot_stale_info(conv_id, entry)
                entry["stale"] = bool(is_stale)
                entry["stale_reason"] = stale_reason if is_stale else ""
                self._prune_idle_pool_entries_unlocked(pool)
                self._save_pool_unlocked(pool)
        self._bump_pool_version()

    def _mark_slots_mount_mismatch(self, conv_ids: list[str]) -> None:
        cleaned = [str(c).strip() for c in conv_ids if str(c).strip()]
        if not cleaned:
            return
        changed = False
        with self._locked_pool() as pool:
            convs = pool.get("conversations", {})
            for cid in cleaned:
                entry = convs.get(cid)
                if not isinstance(entry, dict):
                    continue
                if entry.get("status") == "busy" and _pid_alive(int(entry.get("busy_pid") or 0)):
                    continue
                entry["status"] = "idle"
                entry["busy_pid"] = 0
                entry["task_id"] = ""
                entry["reserved_until"] = 0.0
                entry["last_done"] = False
                entry["last_outcome"] = "mount_mismatch"
                changed = True
            if changed:
                self._save_pool_unlocked(pool)
        if changed:
            self._bump_pool_version()

    def _ensure_task_dir_under_mount(self, rec: TaskRecord, effective_mount: str) -> None:
        proj_canon = os.path.realpath(str(rec.project_dir))
        mount_canon = os.path.realpath(effective_mount) if effective_mount else proj_canon
        relocate_to_mount = (
            (rec.clean_repo or rec.task_root == "mount")
            and not rec.task_root.startswith("/")
            and mount_canon != proj_canon
            and _is_path_under(proj_canon, mount_canon)
            and _is_path_under(str(rec.task_dir), os.path.join(proj_canon, ".gemini-task"))
        )
        if not relocate_to_mount and _is_path_under(str(rec.task_dir), mount_canon):
            return
        if relocate_to_mount:
            new_root = Path(mount_canon) / ".geminidock-tasks"
        else:
            new_root = Path(proj_canon) / ".gemini-task"
            if rec.clean_repo:
                _ensure_git_info_exclude(rec.project_dir, ".gemini-task/")
        new_root.mkdir(parents=True, exist_ok=True)
        cand = rec.task_id
        idx = 1
        while True:
            new_dir = new_root / cand
            try:
                new_dir.mkdir(parents=False, exist_ok=False)
                break
            except FileExistsError:
                cand = f"{rec.task_id}-{idx:02d}"
                idx += 1
        new_brief = new_dir / "brief.md"
        new_result = new_dir / "result.md"
        try:
            if rec.brief_path.is_file():
                shutil.copy2(rec.brief_path, new_brief)
        except OSError:
            pass
        old_dir = rec.task_dir
        if old_dir.is_dir() and not (old_dir / "result.md").exists():
            shutil.rmtree(old_dir, ignore_errors=True)
        with rec._cond:
            rec.task_dir = new_dir
            rec.brief_path = new_brief
            rec.result_path = new_result
            rec.mount_dir = mount_canon
        self._save_task_state(rec)

    def _save_task_state(self, rec: TaskRecord) -> None:
        try:
            tmp = rec.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(rec.to_state_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(rec.state_file)
        except OSError:
            pass

    def _on_task_finished(self, rec: TaskRecord) -> None:
        self._save_task_state(rec)
        self._prune_finished_tasks()
        with self._any_done_cond:
            self._any_done_cond.notify_all()

    def _task_snapshot_result(self, task_id: str, from_offset: int = 0) -> dict[str, Any]:
        if task_id.startswith("fleet_"):
            return self.fleet.fleet_status(task_id)
        with self._tasks_lock:
            rec = self._tasks.get(task_id)
        if rec is None:
            return self._fallback_task_status(task_id, from_offset)
        with rec._cond:
            text_now = rec._raw_text
            clean = _clean_final_result(text_now) if rec.status == "done" else text_now
            delta = clean[from_offset:]
            next_off = len(clean)
            done = rec.status in ("done", "failed", "cancelled", "timeout")
            return {
                "ok": True,
                "task_id": rec.task_id,
                "conv_id": rec.conv_id,
                "status": rec.status,
                "app_state": rec.app_state,
                "done": done,
                "delta": delta,
                "next_offset": next_off,
                "result": clean if done else "",
                "result_path": str(rec.result_path),
                "elapsed_sec": round(rec.elapsed_sec or (time.time() - rec.started_ts), 2),
                "model_name": rec.model_name,
                "model_tier": rec.model_tier,
                "model_switched": rec.model_switched,
                "model_warning": rec.model_warning,
                "model_routed_from": rec.model_routed_from,
                "task_type": rec.task_type,
                "auto_prepared_slot": rec.auto_prepared_slot,
                "changed_files": list(rec.changed_files),
                "diff_stat": rec.diff_stat,
                "slot_turns": rec.slot_turns,
                "followup_recommended": rec.followup_recommended,
                "write_scope": list(rec.write_scope),
                "repair_turns": rec.repair_turns,
                "verify_ok": rec.verify_ok,
                "verify_exit_code": rec.verify_exit_code,
                "verify_output_tail": rec.verify_output_tail,
                "scope_violations": list(rec.scope_violations),
                "lane_status": rec.lane_status,
                "live_changed_files": list(rec.live_changed_files),
                "exit_code": rec.exit_code,
                "error": rec.error,
            }

    def _handle_wait_any(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_ids = params.get("task_ids") or []
        task_ids = [str(tid).strip() for tid in raw_ids if str(tid).strip()]
        if not task_ids:
            return {"ok": False, "code": 2, "error": "task_ids must be a non-empty list"}
        max_wait = max(0.05, min(300.0, float(params.get("max_wait_sec") or 45.0)))
        wait_all = bool(params.get("wait_all", False))
        deadline = time.monotonic() + max_wait

        while True:
            completed: list[dict[str, Any]] = []
            pending: list[str] = []
            for tid in task_ids:
                snap = self._task_snapshot_result(tid, 0)
                if snap.get("done") or not snap.get("ok"):
                    completed.append(snap)
                else:
                    pending.append(tid)
            if (wait_all and not pending) or (not wait_all and completed):
                return {
                    "ok": True,
                    "completed": completed,
                    "pending": pending,
                    "any_done": bool(completed),
                    "all_done": len(pending) == 0,
                    "first_completed": completed[0] if completed else None,
                }
            rem = deadline - time.monotonic()
            if rem <= 0:
                return {
                    "ok": True,
                    "completed": completed,
                    "pending": pending,
                    "any_done": bool(completed),
                    "all_done": len(pending) == 0,
                    "first_completed": completed[0] if completed else None,
                }
            with self._any_done_cond:
                self._any_done_cond.wait(timeout=min(rem, 1.0))

    def _gc_state(self, keep_days: float = 7.0, target_dir: str = "", dry_run: bool = False) -> dict[str, Any]:
        cutoff = time.time() - max(0.0, keep_days) * 86400.0
        removed_files: list[str] = []
        removed_dirs: list[str] = []
        with self._tasks_lock:
            active_ids = {
                tid for tid, r in self._tasks.items()
                if r.status in ("running", "queued", "pending")
            }

        for sf in sorted(self.tasks_dir.glob("*.json")):
            try:
                st = json.loads(sf.read_text(encoding="utf-8"))
            except Exception:
                st = {}
            tid = str(st.get("task_id") or "")
            if tid in active_ids or st.get("status") in ("running", "queued", "pending"):
                continue
            try:
                if sf.stat().st_mtime < cutoff:
                    removed_files.append(str(sf))
                    if not dry_run:
                        sf.unlink()
            except OSError:
                pass

        scan_roots: set[Path] = set()
        if target_dir:
            p = Path(target_dir).expanduser().resolve()
            if p.is_dir():
                scan_roots.add(p / ".gemini-task")
                scan_roots.add(p / ".geminidock-tasks")
        with self._locked_pool() as pool:
            for entry in pool.get("conversations", {}).values():
                if isinstance(entry, dict) and entry.get("mount_dir"):
                    mp = Path(str(entry["mount_dir"]))
                    if mp.is_dir():
                        scan_roots.add(mp / ".geminidock-tasks")

        for root in sorted(scan_roots):
            if not root.is_dir():
                continue
            for sub in sorted(root.iterdir()):
                if not sub.is_dir():
                    continue
                if sub.name in active_ids:
                    continue
                try:
                    if sub.stat().st_mtime < cutoff:
                        removed_dirs.append(str(sub))
                        if not dry_run:
                            shutil.rmtree(sub, ignore_errors=True)
                except OSError:
                    pass

        return {
            "ok": True,
            "dry_run": dry_run,
            "keep_days": keep_days,
            "removed_task_files": len(removed_files),
            "removed_task_dirs": len(removed_dirs),
            "files": removed_files[:50],
            "dirs": removed_dirs[:50],
        }

    def _clean_state(self, params: dict[str, Any]) -> dict[str, Any]:
        dry_run = bool(params.get("dry_run", False))
        deep = bool(params.get("deep", False))
        raw_keep_days = params.get("keep_days")
        if raw_keep_days is None:
            keep_days = 1.0 if deep else 3.0
        else:
            keep_days = max(0.0, float(raw_keep_days))
        target_dir = str(params.get("dir") or "").strip()
        purge_legacy_slots = bool(params.get("purge_legacy_slots", True))
        prune_nested_mounts = bool(params.get("prune_nested_mounts", True))
        reset_metrics = bool(params.get("reset_metrics", True))
        optimize_live = bool(params.get("optimize_live", True))
        warm_slots = max(0, min(6, int(params.get("warm_slots") if params.get("warm_slots") is not None else 2)))
        target_model = str(params.get("target_model") if params.get("target_model") is not None else "strongest").strip()

        warnings: list[str] = []
        now = time.time()

        # Sub-phase A: Reset stale caches & resolve mount topology
        if reset_metrics and not dry_run:
            self._model_cooldown_until.clear()
            self._backup_size_cache.clear()
            self._resolve_mount_cache.clear()
            self._check_cache = None
            self._last_model_info = {}
            self._last_model_ts = 0.0

        chk_code, chk = self._check_cached()
        raw_connected = chk.get("connected_folders") if isinstance(chk, dict) else None
        connected_folders: list[str] = []
        seen_cf: set[str] = set()
        for cf in (raw_connected or []):
            if not cf:
                continue
            rc = os.path.realpath(str(cf))
            if os.path.isdir(rc) and rc not in seen_cf:
                seen_cf.add(rc)
                connected_folders.append(rc)

        top_mounts: list[str] = []
        nested_connected_folders: list[dict[str, str]] = []
        for c in sorted(connected_folders, key=len):
            parent_match = next(
                (p for p in top_mounts if p != c and _is_path_under(c, p)),
                None,
            )
            if parent_match:
                nested_connected_folders.append({"parent": parent_match, "child": c})
            else:
                top_mounts.append(c)

        # Sub-phase B: Purify conv_pool.json
        removed_slots: list[dict[str, Any]] = []
        kept_mounts: set[str] = set()
        with self._locked_pool() as pool:
            pool_changed = self._reap_dead_leases_unlocked(pool)
            convs = pool.get("conversations", {})
            if not isinstance(convs, dict):
                convs = {}
                pool["conversations"] = convs
                pool_changed = True
            for cid in list(convs.keys()):
                entry = convs.get(cid)
                if not isinstance(entry, dict):
                    removed_slots.append({"conv_id": cid, "reason": "corrupt_entry"})
                    if not dry_run:
                        del convs[cid]
                        pool_changed = True
                    continue

                bpid = int(entry.get("busy_pid") or 0)
                if entry.get("status") == "busy" and _pid_alive(bpid):
                    if bpid == os.getpid():
                        tid = str(entry.get("task_id") or "")
                        with self._tasks_lock:
                            rec = self._tasks.get(tid)
                        if rec is not None and rec.status not in ("done", "failed", "cancelled", "timeout"):
                            if entry.get("mount_dir"):
                                kept_mounts.add(os.path.realpath(str(entry["mount_dir"])))
                            continue
                    else:
                        if entry.get("mount_dir"):
                            kept_mounts.add(os.path.realpath(str(entry["mount_dir"])))
                        continue

                reason = ""
                entry_mid = sanitize_machine_id(str(entry.get("machine_id") or ""))
                raw_mount = str(entry.get("mount_dir") or "").strip()
                emount = os.path.realpath(raw_mount) if raw_mount else ""
                is_stale, stale_reason, _mb = self._slot_stale_info(cid, entry)
                last_done = entry.get("last_done")
                last_outcome = str(entry.get("last_outcome") or "")
                turns_val = int(entry.get("turns") or 0)
                last_proj = str(entry.get("last_project_dir") or "").strip()

                if entry_mid and self.machine_id and entry_mid != self.machine_id:
                    reason = "foreign_machine"
                elif not emount or not os.path.isdir(emount):
                    reason = "missing_mount_dir"
                elif is_stale:
                    reason = f"stale:{stale_reason or 'limit'}"
                elif last_done is False or (last_outcome and last_outcome != "done"):
                    reason = f"failed_or_cooldown:{last_outcome or 'failed'}"
                elif prune_nested_mounts and any(emount != tm and _is_path_under(emount, tm) for tm in top_mounts):
                    reason = "nested_child_mount"
                elif purge_legacy_slots and turns_val > 0 and not last_proj:
                    reason = "legacy_unscoped_slot"

                if reason:
                    removed_slots.append({"conv_id": cid, "mount_dir": emount, "turns": turns_val, "reason": reason})
                    if not dry_run:
                        del convs[cid]
                        pool_changed = True
                elif emount:
                    kept_mounts.add(emount)

            if not dry_run and pool_changed:
                self._save_pool_unlocked(pool)
        if not dry_run and removed_slots:
            self._bump_pool_version()

        # Sub-phase C: Clean orphan .geminidock-workspaces/
        active_fleet_slugs: set[str] = set()
        with self.fleet._lock:
            for fid, frec in self.fleet._fleets.items():
                if frec.status not in ("done", "failed", "cancelled"):
                    active_fleet_slugs.add(fid)
                    active_fleet_slugs.add(_sanitize_slug(fid))

        scan_bases: set[Path] = set()
        for mp in list(connected_folders) + list(kept_mounts):
            p = Path(mp)
            if p.is_dir():
                scan_bases.add(p)
        if target_dir:
            tp = Path(target_dir).expanduser().resolve()
            if tp.is_dir():
                scan_bases.add(tp)

        cleaned_workspaces: list[str] = []
        for base in sorted(scan_bases):
            ws_root = base / ".geminidock-workspaces"
            if not ws_root.is_dir():
                continue
            for sub in sorted(ws_root.iterdir()):
                if not sub.is_dir():
                    continue
                if sub.name in active_fleet_slugs:
                    continue
                cleaned_workspaces.append(str(sub))
                if not dry_run:
                    shutil.rmtree(sub, ignore_errors=True)

        # Sub-phase D: Clean expired/corrupt task files, task dirs, temp/corrupt state files, and stale metrics
        gc_res = self._gc_state(keep_days=keep_days, target_dir=target_dir, dry_run=dry_run)
        removed_task_files = int(gc_res.get("removed_task_files") or 0)
        removed_task_dirs = int(gc_res.get("removed_task_dirs") or 0)
        counted_dirs = {os.path.realpath(d) for d in (gc_res.get("dirs") or [])}

        with self._tasks_lock:
            active_task_ids = {
                tid for tid, r in self._tasks.items()
                if r.status in ("running", "queued", "pending")
            }

        cutoff = now - max(0.0, keep_days) * 86400.0
        for base in sorted(scan_bases):
            td_root = base / ".geminidock-tasks"
            if not td_root.is_dir():
                continue
            for sub in sorted(td_root.iterdir()):
                if not sub.is_dir() or sub.name in active_task_ids:
                    continue
                if os.path.realpath(str(sub)) in counted_dirs:
                    continue
                try:
                    if sub.stat().st_mtime < cutoff:
                        removed_task_dirs += 1
                        if not dry_run:
                            shutil.rmtree(sub, ignore_errors=True)
                except OSError:
                    pass

        if self.tasks_dir.is_dir():
            for tf in sorted(self.tasks_dir.iterdir()):
                if not tf.is_file():
                    continue
                if tf.suffix == ".tmp":
                    if not dry_run:
                        try:
                            tf.unlink()
                        except OSError:
                            pass
                    removed_task_files += 1
                    continue
                if tf.suffix == ".json":
                    try:
                        json.loads(tf.read_text(encoding="utf-8"))
                    except Exception:
                        removed_task_files += 1
                        if not dry_run:
                            try:
                                tf.unlink()
                            except OSError:
                                pass

        cleaned_state_files: list[str] = []
        if self.state_dir.is_dir():
            for item in sorted(self.state_dir.iterdir()):
                name = item.name
                if not item.is_file():
                    continue
                is_corrupt_bak = name.startswith("conv_pool.json.corrupt.")
                is_temp = name.endswith(".tmp") or name.startswith("draft-backup-")
                if is_temp:
                    cleaned_state_files.append(str(item))
                    if not dry_run:
                        try:
                            item.unlink()
                        except OSError:
                            pass
                elif is_corrupt_bak:
                    try:
                        age_sec = now - item.stat().st_mtime
                    except OSError:
                        age_sec = 0.0
                    if deep or age_sec >= 86400.0:
                        cleaned_state_files.append(str(item))
                        if not dry_run:
                            try:
                                item.unlink()
                            except OSError:
                                pass

            lq_dir = self.state_dir / "lock_queue"
            if lq_dir.is_dir():
                for qf in sorted(lq_dir.iterdir()):
                    if not qf.is_file():
                        continue
                    stale_ticket = False
                    pid_m = re.search(r"(\d+)", qf.name)
                    if pid_m:
                        try:
                            if not _pid_alive(int(pid_m.group(1))):
                                stale_ticket = True
                        except ValueError:
                            pass
                    if not stale_ticket:
                        try:
                            if (now - qf.stat().st_mtime) >= 300.0:
                                stale_ticket = True
                        except OSError:
                            stale_ticket = True
                    if stale_ticket:
                        cleaned_state_files.append(str(qf))
                        if not dry_run:
                            try:
                                qf.unlink()
                            except OSError:
                                pass

        metrics_reset: list[str] = []
        if reset_metrics and self.state_dir.is_dir():
            for mf_name in ("helper_metrics.jsonl", "lock_hold.jsonl"):
                mf = self.state_dir / mf_name
                if mf.is_file():
                    metrics_reset.append(mf_name)
                    if not dry_run:
                        try:
                            mf.unlink()
                        except OSError:
                            pass
            ah = self.state_dir / "app_health.json"
            if ah.is_file():
                ah_bad = False
                try:
                    json.loads(ah.read_text(encoding="utf-8"))
                except Exception:
                    ah_bad = True
                if deep or ah_bad:
                    metrics_reset.append("app_health.json")
                    if not dry_run:
                        try:
                            ah.unlink()
                        except OSError:
                            pass

        # Sub-phase E: Safe live optimization (only when idle, unlocked, and no composer draft)
        model_optimized: dict[str, Any] | None = None
        replenished_slots: list[dict[str, Any]] = []
        optimize_skipped_reason = ""
        if optimize_live and not dry_run:
            if os.environ.get("FAKE_HELPER_LOG") and os.environ.get("GEMINI_DOCK_ALLOW_LIVE_OPTIMIZE") != "1":
                optimize_skipped_reason = "fake_helper_env"
            else:
                with self._tasks_lock:
                    has_active = any(r.status in ("running", "queued", "pending") for r in self._tasks.values())
                if has_active:
                    optimize_skipped_reason = "active_tasks_running"
                else:
                    live_code, live_chk = self.ax.call(["check"], priority=PRIORITY_URGENT, timeout_sec=10.0)
                    if live_code != 0 or not isinstance(live_chk, dict) or not live_chk.get("ok"):
                        optimize_skipped_reason = "check_failed"
                    elif not live_chk.get("gemini_running"):
                        optimize_skipped_reason = "gemini_not_running"
                    elif not live_chk.get("trusted"):
                        optimize_skipped_reason = "not_trusted"
                    elif live_chk.get("screen_locked"):
                        optimize_skipped_reason = "screen_locked"
                    else:
                        d_code, d_data = self.ax.call(["composer-ready"], priority=PRIORITY_POLL, timeout_sec=5.0)
                        if d_code != 0 or not isinstance(d_data, dict) or not d_data.get("composer_ready"):
                            optimize_skipped_reason = "composer_not_ready"
                        elif d_data.get("composer_has_draft"):
                            optimize_skipped_reason = "composer_has_draft"
                        else:
                            if target_model and target_model.lower() not in ("keep", "none"):
                                _rm_c, rm_before = self.ax.call(["read-model"], priority=PRIORITY_URGENT, timeout_sec=8.0)
                                before_name = str(rm_before.get("model_name") or "") if isinstance(rm_before, dict) else ""
                                s_code, s_res = self.ax.call(
                                    ["set-model", "--model", target_model],
                                    priority=PRIORITY_DISPATCH,
                                    timeout_sec=25.0,
                                )
                                after_name = str(s_res.get("model_name") or "") if isinstance(s_res, dict) else ""
                                after_tier = str(s_res.get("model_tier") or "") if isinstance(s_res, dict) else ""
                                if s_code == 0 and isinstance(s_res, dict) and s_res.get("ok") and after_name:
                                    self._last_model_info = {"model_name": after_name, "model_tier": after_tier}
                                    self._last_model_ts = time.time()
                                model_optimized = {
                                    "ok": bool(s_code == 0 and isinstance(s_res, dict) and s_res.get("ok")),
                                    "requested": target_model,
                                    "before": before_name,
                                    "after": after_name,
                                    "switched": bool(s_res.get("model_switched")) if isinstance(s_res, dict) else False,
                                    "warning": str(s_res.get("model_warning") or s_res.get("error") or "") if isinstance(s_res, dict) else "",
                                }
                            if warm_slots > 0 and top_mounts:
                                for mount_dir in top_mounts[:2]:
                                    with self._locked_pool() as pool:
                                        convs_map = pool.get("conversations", {})
                                        fresh_cnt = 0
                                        for cid_e, entry_e in convs_map.items():
                                            if not isinstance(entry_e, dict):
                                                continue
                                            e_mid = sanitize_machine_id(str(entry_e.get("machine_id") or ""))
                                            if e_mid and self.machine_id and e_mid != self.machine_id:
                                                continue
                                            em = os.path.realpath(str(entry_e.get("mount_dir") or "")) if entry_e.get("mount_dir") else ""
                                            if em != mount_dir:
                                                continue
                                            if entry_e.get("status") == "busy" and _pid_alive(int(entry_e.get("busy_pid") or 0)):
                                                continue
                                            e_stale, _sr, _mb = self._slot_stale_info(cid_e, entry_e)
                                            if e_stale:
                                                continue
                                            lo = str(entry_e.get("last_outcome") or "")
                                            if entry_e.get("last_done") is False or (lo and lo != "done"):
                                                continue
                                            try:
                                                if float(entry_e.get("reserved_until") or 0.0) > time.time():
                                                    continue
                                            except (ValueError, TypeError):
                                                pass
                                            if int(entry_e.get("turns") or 0) == 0:
                                                fresh_cnt += 1
                                    needed = max(0, warm_slots - fresh_cnt)
                                    for _ in range(needed):
                                        p_ok, p_info = self._prepare_single_slot(
                                            mount_dir,
                                            min_idle_cap=max(warm_slots, DEFAULT_TARGET_WARM_SLOTS),
                                        )
                                        if p_ok:
                                            replenished_slots.append(p_info)
                                        else:
                                            warnings.append(f"补建暖槽失败 ({mount_dir}): {p_info.get('error') or 'unknown'}")
                                            break

        with self._locked_pool() as pool:
            pool_summary = self._pool_summary(pool)

        return {
            "ok": True,
            "dry_run": dry_run,
            "deep": deep,
            "keep_days": keep_days,
            "removed_slots": removed_slots,
            "removed_slots_count": len(removed_slots),
            "cleaned_workspaces": cleaned_workspaces,
            "removed_task_files": removed_task_files,
            "removed_task_dirs": removed_task_dirs,
            "cleaned_state_files": cleaned_state_files,
            "metrics_reset": metrics_reset,
            "model_optimized": model_optimized,
            "replenished_slots": replenished_slots,
            "optimize_skipped_reason": optimize_skipped_reason,
            "nested_connected_folders": nested_connected_folders,
            "pool_summary": pool_summary,
            "warnings": warnings,
        }

    def handle_rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "ping":
            with self._tasks_lock:
                active_cnt = sum(1 for r in self._tasks.values() if r.status == "running")
                queued_cnt = sum(1 for r in self._tasks.values() if r.status == "queued" and not r.cancelled)
            return {
                "ok": True,
                "pid": os.getpid(),
                "version": DAEMON_VERSION,
                "code_mtime": _compute_code_mtime(self.ax.helper_bin),
                "serve_alive": self.ax.is_serve_alive(),
                "active_count": active_cnt,
                "queued_count": queued_cnt,
            }

        if method == "health":
            return self._build_health_dict()

        if method == "resolve_mount":
            target = str(params.get("dir") or "")
            if not target:
                return {"ok": False, "code": 2, "error": "dir is required"}
            _code, res = self._resolve_mount_cached(target)
            return res

        if method == "read_model":
            code, res = self.ax.call(["read-model"], priority=PRIORITY_URGENT, timeout_sec=10.0)
            if code == 0 and isinstance(res, dict) and res.get("model_readable"):
                self._last_model_info = {
                    "model_name": res.get("model_name") or "",
                    "model_tier": res.get("model_tier") or "",
                }
                self._last_model_ts = time.time()
            return res

        if method == "set_model":
            target_model = str(params.get("model") or "").strip()
            if not target_model:
                code, res = self.ax.call(["read-model"], priority=PRIORITY_URGENT, timeout_sec=10.0)
                return res
            s_args = ["set-model", "--model", target_model]
            if params.get("strict_model"):
                s_args.append("--strict-model")
            code, res = self.ax.call(s_args, priority=PRIORITY_DISPATCH, timeout_sec=20.0)
            if isinstance(res, dict):
                self._record_model_quota_from_resp(target_model, res)
            if code == 0 and isinstance(res, dict) and res.get("ok") and res.get("model_name"):
                self._last_model_info = {
                    "model_name": res.get("model_name") or "",
                    "model_tier": res.get("model_tier") or "",
                }
                self._last_model_ts = time.time()
            return res

        if method == "pool_status":
            include_health = bool(params.get("include_health", False))
            req_dir = str(params.get("dir") or "").strip()
            with self._locked_pool() as pool:
                if self._reap_dead_leases_unlocked(pool):
                    self._save_pool_unlocked(pool)
                pool_sum = self._pool_summary(pool)
                raw_convs = pool.get("conversations", {})
                convs: dict[str, Any] = {}
                for cid, entry in raw_convs.items():
                    if isinstance(entry, dict):
                        ecopy = dict(entry)
                        is_stale, stale_reason, backup_mb = self._slot_stale_info(cid, entry)
                        ecopy["stale"] = is_stale
                        ecopy["stale_reason"] = stale_reason
                        ecopy["backup_mb"] = backup_mb
                        convs[cid] = ecopy
                    else:
                        convs[cid] = entry
                pool_copy = {"conversations": raw_convs}
            queued_detail = self._queued_tasks_detail()
            out: dict[str, Any] = {
                "ok": True,
                "machine_id": self.machine_id,
                "conversations": convs,
                "pool_summary": pool_sum,
                "active_tasks_detail": self._active_tasks_detail(),
                "queued_tasks_detail": queued_detail,
                "queued_count": len(queued_detail),
                "queue_waiting": self.ax.waiting_count(),
            }
            if include_health:
                health_dict = self._build_health_dict(pool_snap=pool_copy)
                out["health"] = health_dict
                out["ok"] = bool(health_dict.get("ok"))
            if req_dir:
                _rm_code, rm_res = self._resolve_mount_cached(req_dir)
                out["resolve_mount"] = rm_res
            return out

        if method == "release_slot":
            raw_cid = str(params.get("conv_id") or "").strip()
            if not raw_cid:
                return {"ok": False, "code": 2, "error": "conv_id is required"}
            if raw_cid in ("all_failed", "all_reserved"):
                released_ids: list[str] = []
                with self._locked_pool() as pool:
                    self._reap_dead_leases_unlocked(pool)
                    for cid, entry in pool.get("conversations", {}).items():
                        if not isinstance(entry, dict):
                            continue
                        if entry.get("status") == "busy" and _pid_alive(int(entry.get("busy_pid") or 0)):
                            continue
                        if raw_cid == "all_failed":
                            if entry.get("last_done") is False or (entry.get("last_outcome") and entry.get("last_outcome") != "done"):
                                entry["status"] = "idle"
                                entry["busy_pid"] = 0
                                entry["task_id"] = ""
                                entry["reserved_until"] = 0.0
                                entry["last_done"] = True
                                entry["last_outcome"] = "done"
                                released_ids.append(cid)
                        elif raw_cid == "all_reserved":
                            if float(entry.get("reserved_until") or 0.0) > 0.0:
                                entry["reserved_until"] = 0.0
                                released_ids.append(cid)
                    if released_ids:
                        self._save_pool_unlocked(pool)
                if released_ids:
                    self._bump_pool_version()
                return {"ok": True, "conv_id": raw_cid, "released_count": len(released_ids), "released_ids": released_ids}

            cid = normalize_conv_id(raw_cid)
            released = False
            with self._locked_pool() as pool:
                entry = pool.get("conversations", {}).get(cid)
                if isinstance(entry, dict):
                    entry["status"] = "idle"
                    entry["busy_pid"] = 0
                    entry["task_id"] = ""
                    entry["reserved_until"] = 0.0
                    entry["last_done"] = True
                    entry["last_outcome"] = "done"
                    self._save_pool_unlocked(pool)
                    released = True
            if released:
                self._bump_pool_version()
            return {"ok": released, "conv_id": cid}

        if method == "prepare_pool":
            target_dir = str(params.get("dir") or "")
            count = max(1, int(params.get("count") or 1))
            rotate_stale = bool(params.get("rotate_stale", False))
            if not target_dir:
                return {"ok": False, "code": 2, "error": "dir is required"}
            rotated_ids: list[str] = []
            if rotate_stale:
                target_canon = os.path.realpath(target_dir)
                with self._locked_pool() as pool:
                    self._reap_dead_leases_unlocked(pool)
                    convs_map = pool.get("conversations", {})
                    for cid in list(convs_map.keys()):
                        entry = convs_map.get(cid)
                        if not isinstance(entry, dict):
                            continue
                        if entry.get("status") == "busy" and _pid_alive(int(entry.get("busy_pid") or 0)):
                            continue
                        emount = os.path.realpath(str(entry.get("mount_dir") or "")) if entry.get("mount_dir") else ""
                        if emount != target_canon:
                            continue
                        is_stale, _sr, _mb = self._slot_stale_info(cid, entry)
                        if is_stale:
                            del convs_map[cid]
                            rotated_ids.append(cid)
                    if rotated_ids:
                        self._save_pool_unlocked(pool)
            created = []
            for _ in range(count):
                p_ok, p_info = self._prepare_single_slot(target_dir, min_idle_cap=count)
                if not p_ok:
                    return {"ok": False, "code": int(p_info.get("code") or 13), "created": created, "rotated_ids": rotated_ids, "error": p_info.get("error") or "prepare-pool failed"}
                created.append(p_info)
            return {"ok": True, "created": created, "rotated_ids": rotated_ids, "machine_id": self.machine_id}

        if method == "submit_task":
            return self._submit_task(params)

        if method == "fleet_run":
            return self.fleet.start_fleet(params)

        if method == "fleet_status":
            return self.fleet.fleet_status(str(params.get("fleet_id") or params.get("task_id") or ""))

        if method == "wait_fleet":
            fid = str(params.get("fleet_id") or params.get("task_id") or "")
            return self.fleet.wait_fleet(fid, float(params.get("max_wait_sec") or 45.0))

        if method == "cancel_fleet":
            return self.fleet.cancel_fleet(str(params.get("fleet_id") or params.get("task_id") or ""))

        if method == "wait_any":
            return self._handle_wait_any(params)

        if method == "gc_state":
            keep_days = float(params.get("keep_days", 7.0))
            target_dir = str(params.get("dir") or "")
            dry_run = bool(params.get("dry_run", False))
            return self._gc_state(keep_days=keep_days, target_dir=target_dir, dry_run=dry_run)

        if method == "clean_state":
            return self._clean_state(params)

        if method == "wait_task":
            if isinstance(params.get("task_ids"), list) and params.get("task_ids"):
                return self._handle_wait_any(params)
            task_id = str(params.get("task_id") or "")
            if task_id.startswith("fleet_"):
                return self.fleet.wait_fleet(task_id, float(params.get("max_wait_sec") or 45.0))
            max_wait = max(0.05, min(300.0, float(params.get("max_wait_sec") or 45.0)))
            from_offset = max(0, int(params.get("from_offset") or 0))
            raw_mode = str(params.get("wait_mode") or "").strip().lower()
            if raw_mode in ("until_done", "stream"):
                wait_mode = raw_mode
            else:
                wait_for_done = params.get("wait_for_done")
                wait_mode = "until_done" if (wait_for_done is None or bool(wait_for_done)) else "stream"
            coalesce_sec = max(0.0, min(5.0, float(params.get("coalesce_ms") or 0) / 1000.0))

            with self._tasks_lock:
                rec = self._tasks.get(task_id)
            if rec is None:
                return self._fallback_task_status(task_id, from_offset)
            deadline = time.monotonic() + max_wait
            with rec._cond:
                if wait_mode == "until_done":
                    while rec.status in ("running", "queued", "pending"):
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            break
                        rec._cond.wait(timeout=rem)
                else:
                    while len(rec._raw_text) <= from_offset and rec.status in ("running", "queued", "pending"):
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            break
                        rec._cond.wait(timeout=rem)
                    if coalesce_sec > 0.0 and rec.status in ("running", "queued", "pending"):
                        c_deadline = min(deadline, time.monotonic() + coalesce_sec)
                        while rec.status in ("running", "queued", "pending"):
                            rem_c = c_deadline - time.monotonic()
                            if rem_c <= 0:
                                break
                            rec._cond.wait(timeout=rem_c)
                text_now = rec._raw_text
                if rec.status == "done":
                    clean = _clean_final_result(text_now)
                else:
                    clean = text_now
                delta = clean[from_offset:]
                next_off = len(clean)
                done = rec.status in ("done", "failed", "cancelled", "timeout")
                return {
                    "ok": True,
                    "task_id": rec.task_id,
                    "conv_id": rec.conv_id,
                    "status": rec.status,
                    "app_state": rec.app_state,
                    "done": done,
                    "delta": delta,
                    "next_offset": next_off,
                    "result": clean if done else "",
                    "result_path": str(rec.result_path),
                    "elapsed_sec": round(rec.elapsed_sec or (time.time() - rec.started_ts), 2),
                    "model_name": rec.model_name,
                    "model_tier": rec.model_tier,
                    "model_switched": rec.model_switched,
                    "model_warning": rec.model_warning,
                    "model_routed_from": rec.model_routed_from,
                    "task_type": rec.task_type,
                    "auto_prepared_slot": rec.auto_prepared_slot,
                    "changed_files": list(rec.changed_files),
                    "diff_stat": rec.diff_stat,
                    "slot_turns": rec.slot_turns,
                    "followup_recommended": rec.followup_recommended,
                    "write_scope": list(rec.write_scope),
                    "repair_turns": rec.repair_turns,
                    "verify_ok": rec.verify_ok,
                    "verify_exit_code": rec.verify_exit_code,
                    "verify_output_tail": rec.verify_output_tail,
                    "scope_violations": list(rec.scope_violations),
                    "lane_status": rec.lane_status,
                    "live_changed_files": list(rec.live_changed_files),
                    "exit_code": rec.exit_code,
                    "error": rec.error,
                }

        if method == "steer_task":
            task_id = str(params.get("task_id") or "")
            msg = str(params.get("message") or "").strip()
            if not task_id or not msg:
                return {"ok": False, "code": 2, "error": "task_id and message are required"}
            with self._tasks_lock:
                rec = self._tasks.get(task_id)
            if rec is None or not rec.conv_id:
                return {"ok": False, "code": 13, "error": f"active task {task_id} not found"}
            rel_task = os.path.relpath(os.path.realpath(str(rec.task_dir)), os.path.realpath(rec.mount_dir))
            host_tag = f"[host={self.machine_id}] " if self.machine_id else ""
            steer_prompt = (
                f"{host_tag}停下手上的,改做（项目工作目录 {rec.project_dir}）：\n{msg}\n\n"
                f"请按新指令继续执行，把最终结果写进 {rel_task}/result.md（绝对路径 {rec.result_path}），全部做完最后一行单独写 DONE。"
            )
            st_code, st_data = self.ax.call(["conv-status", "--conv-id", rec.conv_id], priority=PRIORITY_URGENT)
            if st_code == 0 and st_data.get("in_progress"):
                self.ax.call(["stop-conv", "--conv-id", rec.conv_id], priority=PRIORITY_URGENT, timeout_sec=10.0)
            c_args = [
                "continue-conv", "--conv-id", rec.conv_id, "--mount-dir", rec.mount_dir,
                "--prompt", steer_prompt, "--skip-post-wait",
            ]
            if self.machine_id:
                c_args += ["--machine-id", self.machine_id]
            if rec.requested_model:
                c_args += ["--model", rec.requested_model]
            if rec.strict_model:
                c_args.append("--strict-model")
            c_code, c_data = self.ax.call(c_args, priority=PRIORITY_DISPATCH)
            if c_code == 0 and c_data.get("ok") and c_data.get("continued"):
                rec.steered += 1
                rec.emit({"event": "progress", "liveness": "streaming", "message": f"steered ({rec.steered})"})
                self._save_task_state(rec)
                return {"ok": True, "task_id": task_id, "conv_id": rec.conv_id, "steered": rec.steered}
            return {"ok": False, "code": c_code or 14, "error": c_data.get("error") or "steer failed"}

        if method == "cancel_task":
            task_id = str(params.get("task_id") or "")
            if task_id.startswith("fleet_"):
                return self.fleet.cancel_fleet(task_id)
            with self._tasks_lock:
                rec = self._tasks.get(task_id)
            if rec is None:
                return {"ok": False, "code": 13, "error": f"task {task_id} not found"}
            rec.cancelled = True
            stopped_clean = False
            if rec.status == "queued" and not rec.conv_id:
                rec.finish("cancelled", "cancelled", 130, "cancelled", {"event": "cancelled", "exit_code": 130})
                self._save_task_state(rec)
                self._bump_pool_version()
                return {"ok": True, "task_id": task_id, "conv_id": "", "status": "cancelled", "slot_clean": True}
            if rec.conv_id:
                s_code, s_data = self.ax.call(["stop-conv", "--conv-id", rec.conv_id], priority=PRIORITY_URGENT, timeout_sec=10.0)
                stopped_clean = (s_code == 0 and bool(s_data.get("stopped")))
            if stopped_clean:
                self._release_lease(rec.conv_id, rec.task_id, True, "done", True)
            else:
                self._release_lease(rec.conv_id, rec.task_id, False, "cancelled", True)
            rec.finish("cancelled", "cancelled", 130, "cancelled", {"event": "cancelled", "exit_code": 130})
            self._save_task_state(rec)
            self._bump_pool_version()
            return {"ok": True, "task_id": task_id, "conv_id": rec.conv_id, "status": "cancelled", "slot_clean": stopped_clean}

        if method == "task_status":
            task_id = str(params.get("task_id") or "")
            if task_id.startswith("fleet_"):
                return self.fleet.fleet_status(task_id)
            with self._tasks_lock:
                rec = self._tasks.get(task_id)
            if rec is not None:
                return {"ok": True, **rec.to_state_dict()}
            return self._fallback_task_status(task_id, 0)

        if method == "shutdown":
            self._stop_event.set()
            return {"ok": True, "message": "shutting down"}

        return {"ok": False, "code": 2, "error": f"unknown method: {method}"}

    def _fallback_task_status(self, task_id: str, from_offset: int) -> dict[str, Any]:
        for f in sorted(self.tasks_dir.glob(f"{task_id}*.json"), reverse=True):
            try:
                st = json.loads(f.read_text(encoding="utf-8"))
                rp = Path(str(st.get("result_path") or ""))
                txt = _clean_final_result(rp.read_text(encoding="utf-8", errors="replace")) if rp.is_file() else ""
                done = st.get("status") in ("done", "failed", "cancelled", "timeout")
                return {
                    "ok": True,
                    "task_id": task_id,
                    "conv_id": st.get("conv_id") or "",
                    "status": st.get("status") or "unknown",
                    "app_state": st.get("app_state") or "unknown",
                    "done": done,
                    "delta": txt[from_offset:],
                    "next_offset": len(txt),
                    "result": txt if done else "",
                    "result_path": str(rp),
                    "elapsed_sec": st.get("elapsed_sec") or 0.0,
                    "exit_code": st.get("exit_code"),
                    "error": st.get("error") or "",
                }
            except Exception:
                continue
        return {"ok": False, "code": 2, "error": f"task {task_id} not found"}

    def _ensure_poller_started(self) -> None:
        with self._poller_lock:
            if self._poller_started:
                return
            self._poller_started = True
            t = threading.Thread(target=self._batch_poll_loop, daemon=True)
            t.start()
            s = threading.Thread(target=self._dispatch_scheduler_loop, daemon=True)
            s.start()

    def _try_dispatch_record(self, rec: TaskRecord, lock_timeout_sec: float = 10.0) -> tuple[bool, bool, int, dict[str, Any]]:
        if rec.cancelled:
            return False, False, 130, {"error": "cancelled"}
        if rec.serialize_repo_writes and rec.mode != "plan" and self._has_running_write_on_repo(rec.project_dir, exclude_task_id=rec.task_id, write_scope=rec.write_scope):
            return False, True, 13, {"error": "同仓库已有写任务正在运行，排队等待串行执行", "pool_all_busy": True, "queue_reason": "same_repo_write_busy"}
        acquired = self._dispatch_lock.acquire(timeout=lock_timeout_sec)
        if not acquired:
            return False, True, 13, {"error": "geminidockd 派发锁忙", "pool_all_busy": True, "queue_reason": "dispatch_lock_busy"}
        try:
            if rec.cancelled:
                return False, False, 130, {"error": "cancelled"}
            if rec.serialize_repo_writes and rec.mode != "plan" and self._has_running_write_on_repo(rec.project_dir, exclude_task_id=rec.task_id, write_scope=rec.write_scope):
                return False, True, 13, {"error": "同仓库已有写任务正在运行，排队等待串行执行", "pool_all_busy": True, "queue_reason": "same_repo_write_busy"}

            effective_mount = rec.base_effective_mount
            preferred_convs: list[str] = []
            excluded_convs: list[str] = []
            need_elastic_scale = False
            scale_max_conc = 0
            stale_only_for_mount = False
            need_fresh_cross_project = False
            cross_max_conc = 0
            with self._locked_pool() as pool:
                if self._reap_dead_leases_unlocked(pool):
                    self._save_pool_unlocked(pool)
                if rec.requested_conv_id:
                    entry = pool.get("conversations", {}).get(rec.requested_conv_id) or {}
                    entry_mid = sanitize_machine_id(str(entry.get("machine_id") or ""))
                    if entry_mid and self.machine_id and entry_mid != self.machine_id:
                        return False, False, 13, {"error": f"conversation {rec.requested_conv_id} belongs to foreign machine {entry_mid}"}
                    if entry.get("status") == "busy" and _pid_alive(int(entry.get("busy_pid") or 0)):
                        return False, True, 14, {"error": f"conversation {rec.requested_conv_id} is currently busy", "pool_all_busy": True, "queue_reason": "conv_busy"}
                    pool_mount = str(entry.get("mount_dir") or "").strip()
                    if pool_mount and _is_path_under(str(rec.project_dir), pool_mount):
                        effective_mount = os.path.realpath(pool_mount)
                else:
                    effective_mount, preferred_convs, excluded_convs = self._select_candidates(
                        pool, str(rec.project_dir), effective_mount, rec.connected_folders
                    )
                    if (
                        preferred_convs
                        and rec.mode != "plan"
                        and os.environ.get("GEMINI_DOCK_FRESH_SLOT_ON_CROSS_PROJECT", "1").strip() != "0"
                        and self._should_auto_prepare_on_empty(rec)
                    ):
                        top_entry = pool.get("conversations", {}).get(preferred_convs[0]) or {}
                        top_turns = int(top_entry.get("turns") or 0)
                        raw_lp = str(top_entry.get("last_project_dir") or "").strip()
                        top_last_proj = os.path.realpath(raw_lp) if raw_lp else ""
                        proj_canon = os.path.realpath(str(rec.project_dir))
                        if top_turns > 0 and (not top_last_proj or top_last_proj != proj_canon):
                            non_stale_mount_cnt = 0
                            for cid_e, e in pool.get("conversations", {}).items():
                                if not isinstance(e, dict):
                                    continue
                                e_mid = sanitize_machine_id(str(e.get("machine_id") or ""))
                                if e_mid and self.machine_id and e_mid != self.machine_id:
                                    continue
                                e_stale, _sr, _mb = self._slot_stale_info(cid_e, e)
                                if not e_stale:
                                    non_stale_mount_cnt += 1
                            max_conc = max(1, int(os.environ.get("GEMINI_DOCK_MAX_CONCURRENT_SLOTS", DEFAULT_MAX_CONCURRENT_SLOTS)))
                            if non_stale_mount_cnt < max_conc:
                                need_fresh_cross_project = True
                                cross_max_conc = max_conc
                    if not preferred_convs and not rec.allow_folder_menu:
                        now_chk = time.time()
                        has_busy_or_reserved_for_mount = False
                        has_stale_for_mount = False
                        non_stale_mount_cnt = 0
                        for cid_e, e in pool.get("conversations", {}).items():
                            if not isinstance(e, dict):
                                continue
                            e_mid = sanitize_machine_id(str(e.get("machine_id") or ""))
                            if e_mid and self.machine_id and e_mid != self.machine_id:
                                continue
                            em = os.path.realpath(e.get("mount_dir", "")) if e.get("mount_dir") else ""
                            if em != effective_mount and not (e.get("mount_dir") and _is_path_under(str(rec.project_dir), str(e.get("mount_dir")))):
                                continue
                            e_stale, _sr, _mb = self._slot_stale_info(cid_e, e)
                            if e_stale:
                                has_stale_for_mount = True
                                continue
                            non_stale_mount_cnt += 1
                            is_busy = e.get("status") == "busy" and _pid_alive(int(e.get("busy_pid") or 0))
                            try:
                                is_reserved = float(e.get("reserved_until") or 0.0) > now_chk
                            except (ValueError, TypeError):
                                is_reserved = False
                            if is_busy or is_reserved:
                                has_busy_or_reserved_for_mount = True
                        if has_busy_or_reserved_for_mount:
                            max_conc = max(1, int(os.environ.get("GEMINI_DOCK_MAX_CONCURRENT_SLOTS", DEFAULT_MAX_CONCURRENT_SLOTS)))
                            if self._should_elastic_scale_up(rec) and non_stale_mount_cnt < max_conc:
                                need_elastic_scale = True
                                scale_max_conc = max_conc
                            else:
                                return False, True, 13, {"error": "当前挂载槽位全部忙碌，已进入队列等待", "pool_all_busy": True, "queue_reason": "pool_busy"}
                        elif has_stale_for_mount:
                            stale_only_for_mount = True

            if need_elastic_scale:
                rec.auto_prepare_attempted = True
                boot_mount = self._pick_widest_authorized_mount(rec.project_dir, rec.connected_folders, effective_mount)
                p_ok, p_info = self._prepare_single_slot(boot_mount, min_idle_cap=scale_max_conc)
                new_cid = str(p_info.get("conv_id") or "")
                if p_ok and new_cid:
                    effective_mount = str(p_info.get("mount_dir") or boot_mount)
                    preferred_convs = [new_cid]
                    rec.auto_prepared_slot = True
                else:
                    return False, True, 13, {"error": "当前挂载槽位全部忙碌，已进入队列等待", "pool_all_busy": True, "queue_reason": "pool_busy"}
            elif stale_only_for_mount and not preferred_convs and not rec.allow_folder_menu:
                boot_mount = self._pick_widest_authorized_mount(rec.project_dir, rec.connected_folders, effective_mount)
                if self._should_auto_prepare_on_empty(rec):
                    rec.auto_prepare_attempted = True
                    p_ok, p_info = self._prepare_single_slot(boot_mount)
                    new_cid = str(p_info.get("conv_id") or "")
                    if p_ok and new_cid:
                        effective_mount = str(p_info.get("mount_dir") or boot_mount)
                        preferred_convs = [new_cid]
                        rec.auto_prepared_slot = True
                    else:
                        return False, False, 13, {
                            "error": f"当前挂载 {effective_mount} 下仅剩超过轮次/备份上限的老化槽位 (stale)，自动建新槽失败，请运行 `geminidock prepare-pool --dir {boot_mount} --count 2 --rotate-stale`。",
                            "stale_only": True,
                        }
                else:
                    return False, False, 13, {
                        "error": f"当前挂载 {effective_mount} 下仅剩超过轮次/备份上限的老化槽位 (stale)，已拒绝继续叠加，请运行 `geminidock prepare-pool --dir {boot_mount} --count 2 --rotate-stale`。",
                        "stale_only": True,
                    }
            elif need_fresh_cross_project:
                rec.auto_prepare_attempted = True
                boot_mount = self._pick_widest_authorized_mount(rec.project_dir, rec.connected_folders, effective_mount)
                p_ok, p_info = self._prepare_single_slot(boot_mount, min_idle_cap=cross_max_conc)
                new_cid = str(p_info.get("conv_id") or "")
                if p_ok and new_cid:
                    effective_mount = str(p_info.get("mount_dir") or boot_mount)
                    preferred_convs = [new_cid] + preferred_convs
                    rec.auto_prepared_slot = True

            self._ensure_task_dir_under_mount(rec, effective_mount)
            t_disp_start = time.time()
            prompt = self._build_prompt(rec.project_dir, effective_mount, rec.task_dir, followup=bool(rec.requested_conv_id))
            dispatch_model, routed_from = self._resolve_routed_model(rec.requested_model, rec.strict_model)
            if routed_from:
                rec.model_routed_from = routed_from
            d_code = 13
            d_resp: dict[str, Any] = {}
            ok = False
            used_cid = ""
            if rec.requested_conv_id:
                for attempt in range(4):
                    h_args = [
                        "continue-conv", "--conv-id", rec.requested_conv_id, "--mount-dir", effective_mount,
                        "--prompt", prompt, "--skip-post-wait",
                    ]
                    if self.machine_id:
                        h_args += ["--machine-id", self.machine_id]
                    if dispatch_model:
                        h_args += ["--model", dispatch_model]
                    if rec.strict_model:
                        h_args.append("--strict-model")
                    d_code, d_resp = self.ax.call(h_args, priority=PRIORITY_DISPATCH)
                    self._record_model_quota_from_resp(dispatch_model or rec.requested_model, d_resp)
                    ok = (d_code == 0 and bool(d_resp.get("ok")) and bool(d_resp.get("continued")))
                    if ok:
                        break
                    if _is_maybe_sent(d_resp):
                        break
                    err_txt = str(d_resp.get("error") or d_resp.get("message") or "")
                    if "防串话护栏拦截" in err_txt or "目录标签不匹配" in err_txt:
                        self._mark_slots_mount_mismatch([rec.requested_conv_id])
                        break
                    if ("仍在进行中" in err_txt or "AXError -25202" in err_txt or "AXError -25204" in err_txt or "AXError -25205" in err_txt or "AXError -25206" in err_txt) and attempt < 3:
                        time.sleep(1.0 if "仍在进行中" in err_txt else 0.4)
                        continue
                    break
                if not ok and d_resp.get("in_progress"):
                    return False, True, 14, {
                        "error": d_resp.get("error") or f"conversation {rec.requested_conv_id} is currently busy",
                        "pool_all_busy": True,
                        "queue_reason": "conv_busy",
                    }
                used_cid = rec.requested_conv_id if ok else ""
            else:
                def _build_fresh_helper_args(mdir: str, pref_list: list[str], excl_list: list[str]) -> list[str]:
                    hargs = [
                        "dispatch", "--dir", str(rec.project_dir), "--mount-dir", mdir,
                        "--prompt", prompt, "--skip-post-wait",
                    ]
                    if self.machine_id:
                        hargs += ["--machine-id", self.machine_id]
                    if dispatch_model:
                        hargs += ["--model", dispatch_model]
                    if rec.strict_model:
                        hargs.append("--strict-model")
                    for c in pref_list:
                        hargs += ["--preferred-conv", c]
                    for c in excl_list:
                        hargs += ["--exclude-conv", c]
                    if rec.allow_folder_menu:
                        hargs.append("--allow-folder-menu")
                    return hargs

                helper_args = _build_fresh_helper_args(effective_mount, preferred_convs, excluded_convs)
                d_code, d_resp = self.ax.call(helper_args, priority=PRIORITY_DISPATCH)
                self._record_model_quota_from_resp(dispatch_model or rec.requested_model, d_resp)
                ok = (d_code == 0 and bool(d_resp.get("ok")))
                if not ok and not _is_maybe_sent(d_resp):
                    err_txt = str(d_resp.get("error") or "")
                    if ("AXError -25202" in err_txt or "AXError -25204" in err_txt or "AXError -25205" in err_txt or "AXError -25206" in err_txt):
                        time.sleep(0.4)
                        d_code, d_resp = self.ax.call(helper_args, priority=PRIORITY_DISPATCH)
                        self._record_model_quota_from_resp(dispatch_model or rec.requested_model, d_resp)
                        ok = (d_code == 0 and bool(d_resp.get("ok")))
                if not ok and d_resp.get("invalid_convs"):
                    self._mark_slots_mount_mismatch([str(c) for c in (d_resp.get("invalid_convs") or []) if c])
                if (
                    not ok
                    and not _is_maybe_sent(d_resp)
                    and not d_resp.get("pool_all_busy")
                    and not d_resp.get("screen_locked")
                    and not d_resp.get("foreign_device")
                    and d_code == 13
                    and d_resp.get("folder_mode") != "unconnected"
                    and self._should_auto_prepare_on_empty(rec)
                ):
                    rec.auto_prepare_attempted = True
                    boot_mount = self._pick_widest_authorized_mount(rec.project_dir, rec.connected_folders, effective_mount)
                    p_ok, p_info = self._prepare_single_slot(boot_mount)
                    new_cid = str(p_info.get("conv_id") or "")
                    if p_ok and new_cid:
                        effective_mount = str(p_info.get("mount_dir") or boot_mount)
                        self._ensure_task_dir_under_mount(rec, effective_mount)
                        prompt = self._build_prompt(rec.project_dir, effective_mount, rec.task_dir, followup=False)
                        helper_args = _build_fresh_helper_args(effective_mount, [new_cid], [])
                        d_code, d_resp = self.ax.call(helper_args, priority=PRIORITY_DISPATCH)
                        self._record_model_quota_from_resp(dispatch_model or rec.requested_model, d_resp)
                        ok = (d_code == 0 and bool(d_resp.get("ok")))
                        if ok:
                            rec.auto_prepared_slot = True
                used_cid = str(d_resp.get("conv_id") or "")
                if not ok and d_resp.get("pool_all_busy"):
                    with self._tasks_lock:
                        has_internal = any(
                            t.task_id != rec.task_id and t.status == "running" and not t.cancelled
                            and (
                                os.path.realpath(t.mount_dir or str(t.project_dir)) == effective_mount
                                or _is_path_under(str(rec.project_dir), t.mount_dir or str(t.project_dir))
                            )
                            for t in self._tasks.values()
                        )
                    out_resp = dict(d_resp)
                    out_resp["queue_reason"] = "pool_busy" if has_internal else "external_pool_busy"
                    return False, True, d_code, out_resp

            if ok and used_cid:
                actual_mount = os.path.realpath(str(d_resp.get("mount_dir") or effective_mount))
                now = time.time()
                disp_sec = round(max(0.0, now - t_disp_start), 2)
                q_wait_sec = round(max(0.0, t_disp_start - rec.queued_ts), 2) if rec.queued_ts > 0 else 0.0
                with rec._cond:
                    rec.conv_id = used_cid
                    rec.mount_dir = actual_mount
                    rec.status = "running"
                    rec.app_state = "working"
                    rec.queue_reason = ""
                    rec.dispatch_sec = disp_sec
                    rec.queue_wait_sec = q_wait_sec
                    rec.started_ts = now
                    rec.last_growth_ts = now
                    rec.last_result_growth_ts = now
                    rec.last_activity_ts = now
                    rec.deadline_ts = now + rec.timeout_min * 60.0
                    rec.max_deadline_ts = now + rec.timeout_min * 60.0 * 3.0
                    rec.model_tier = str(d_resp.get("model_tier") or "")
                    rec.model_name = str(d_resp.get("model_name") or "")
                    rec.model_switched = bool(d_resp.get("model_switched", False))
                    rec.model_warning = str(d_resp.get("model_warning") or "")
                    rec._cond.notify_all()
                if rec.model_name:
                    self._last_model_info = {"model_name": rec.model_name, "model_tier": rec.model_tier}
                    self._last_model_ts = now
                with self._tasks_lock:
                    self._tasks[rec.task_id] = rec
                with self._locked_pool() as pool:
                    convs = pool.setdefault("conversations", {})
                    prev_entry = convs.get(used_cid) or {}
                    prev_turns = int(prev_entry.get("turns") or 0)
                    convs[used_cid] = {
                        "mount_dir": actual_mount,
                        "machine_id": self.machine_id,
                        "last_project_dir": os.path.realpath(str(rec.project_dir)),
                        "status": "busy",
                        "busy_pid": os.getpid(),
                        "task_id": rec.task_id,
                        "turns": prev_turns + 1,
                        "last_used_ts": now,
                        "last_done": False,
                        "last_outcome": "running",
                    }
                    if rec.conv_title:
                        convs[used_cid]["conv_title"] = rec.conv_title
                    if rec.app_tag:
                        convs[used_cid]["app_tag"] = rec.app_tag
                    self._save_pool_unlocked(pool)
                if rec.conv_title:
                    self.ax.call(["rename-conv", "--conv-id", used_cid, "--title", rec.conv_title[:28]], priority=PRIORITY_POLL, timeout_sec=10.0)
                self._save_task_state(rec)
                rec.emit({"event": "dispatched", "liveness": "waiting_first_byte", "dispatch_sec": rec.dispatch_sec, "queue_wait_sec": rec.queue_wait_sec})
                t = threading.Thread(target=self._watch_task, args=(rec,), daemon=True)
                t.start()
                return True, False, 0, d_resp

            return False, False, d_code or 14, d_resp
        finally:
            self._dispatch_lock.release()

    def _dispatch_scheduler_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._tasks_lock:
                queued = [r for r in self._tasks.values() if r.status == "queued" and not r.cancelled]
            if not queued:
                with self._queue_cond:
                    self._queue_cond.wait(timeout=1.0)
                continue

            now_mono = time.monotonic()
            with self._queue_cond:
                cur_ver = self._pool_version
                eligible = [
                    r for r in queued
                    if r.last_pool_version != cur_ver or now_mono >= r.next_retry_ts
                ]
                if not eligible:
                    soonest = min(r.next_retry_ts for r in queued)
                    wait_sec = max(0.05, min(soonest - now_mono, 1.0))
                    self._queue_cond.wait(timeout=wait_sec)
                    continue

            eligible.sort(key=lambda r: (r.priority, r.queued_ts or r.started_ts, r.task_id))
            for rec in eligible:
                if self._stop_event.is_set() or rec.cancelled or rec.status != "queued":
                    continue
                if rec.queue_reason == "external_pool_busy":
                    if rec.gemini_was_running_at_queue and not _get_gemini_app_pids():
                        err_msg = "检测到 Gemini.app 已被手动关闭，主动停止派发重试并避免强制拉起。"
                        if rec.finish("failed", "failed", 13, err_msg, {"event": "error", "status": "failed", "exit_code": 13, "error": err_msg}):
                            self._save_task_state(rec)
                        continue
                ok, should_retry, d_code, d_resp = self._try_dispatch_record(rec, lock_timeout_sec=1.0)
                if not ok and not should_retry:
                    err_msg = str(d_resp.get("error") or d_resp.get("message") or f"queued dispatch failed (code {d_code})")
                    if rec.finish("failed", "failed", d_code or 14, err_msg, {"event": "error", "status": "failed", "exit_code": d_code or 14, "error": err_msg}):
                        self._save_task_state(rec)
                elif not ok and should_retry:
                    reason = str(d_resp.get("queue_reason") or rec.queue_reason or "pool_busy")
                    rec.queue_reason = reason
                    rec.last_pool_version = cur_ver
                    if reason == "external_pool_busy":
                        if _get_gemini_app_pids():
                            rec.gemini_was_running_at_queue = True
                        rec.external_busy_retries += 1
                        max_ext = max(0, int(os.environ.get("GEMINI_APP_MAX_POOL_BUSY_RETRIES", DEFAULT_MAX_POOL_BUSY_RETRIES)))
                        if rec.external_busy_retries > max_ext:
                            err_msg = (
                                f"派发中止：连续 {rec.external_busy_retries} 次扫描未找到可用空闲复用槽位（pool_all_busy），"
                                f"已停止重试避免持续切换侧边栏。可等待当前任务完成后重试，或执行 "
                                f"`gemini-app-run prepare-pool --dir {rec.mount_dir or rec.project_dir}` 补充槽位。"
                            )
                            if rec.finish("failed", "failed", 13, err_msg, {"event": "error", "status": "failed", "exit_code": 13, "error": err_msg}):
                                self._save_task_state(rec)
                            continue
                        rec.retry_backoff_sec = max(0.1, float(os.environ.get("GEMINI_APP_POOL_BUSY_RETRY_WAIT_SECS", DEFAULT_POOL_BUSY_RETRY_WAIT_SECS)))
                    elif reason == "dispatch_lock_busy":
                        rec.retry_backoff_sec = 0.3
                    else:
                        rec.retry_backoff_sec = 1.5 if rec.retry_backoff_sec <= 0.0 else min(10.0, rec.retry_backoff_sec * 2.0)
                    rec.next_retry_ts = time.monotonic() + rec.retry_backoff_sec

    def _submit_task(self, params: dict[str, Any]) -> dict[str, Any]:
        t0 = time.time()
        self._ensure_poller_started()
        raw_dir = str(params.get("dir") or "")
        brief_text = str(params.get("brief_text") or "")
        conv_id = normalize_conv_id(str(params.get("conv_id") or ""))
        timeout_min = max(0.1, float(params.get("timeout") or 15.0))
        mode = str(params.get("mode") or "default").strip()
        clean_repo = bool(params.get("clean_repo", True))
        task_root = str(params.get("task_root") or "").strip()
        raw_no_reserve = params.get("no_reserve")
        no_reserve = (mode == "plan") if raw_no_reserve is None else bool(raw_no_reserve)
        allow_folder_menu = bool(params.get("allow_folder_menu", False))
        extra_constraints = str(params.get("extra_constraints") or "").strip()
        task_type = _detect_task_type(brief_text, mode, str(params.get("task_type") or ""))
        eff_model_mode = "plan" if task_type in ("plan", "review", "research") else mode
        requested_model = detect_brief_model_request(brief_text, str(params.get("model") or ""), mode=eff_model_mode)
        strict_model = bool(params.get("strict_model", False))
        auto_context = bool(params.get("auto_context", True)) and os.environ.get("GEMINI_DOCK_AUTO_CONTEXT", "1").strip() != "0"
        raw_auto_prepare = params.get("auto_prepare")
        auto_prepare: bool | None = None if raw_auto_prepare is None else bool(raw_auto_prepare)
        raw_auto_scale = params.get("auto_scale")
        auto_scale: bool | None = None if raw_auto_scale is None else bool(raw_auto_scale)
        write_scope = normalize_write_scope(params.get("write_scope") if params.get("write_scope") is not None else params.get("writeScope"))
        verify_cmd = str(params.get("verify_cmd") or params.get("verifyCmd") or "").strip()
        try:
            max_repair_turns = max(0, min(5, int(params.get("max_repair_turns") if params.get("max_repair_turns") is not None else DEFAULT_MAX_REPAIR_TURNS)))
        except (ValueError, TypeError):
            max_repair_turns = DEFAULT_MAX_REPAIR_TURNS
        delivery_check = bool(params.get("delivery_check", True)) and os.environ.get("GEMINI_DOCK_DELIVERY_CHECK", "1").strip() != "0"
        queue_if_busy = bool(params.get("queue_if_busy", True))
        try:
            priority = max(1, min(10, int(params.get("priority") or 5)))
        except (ValueError, TypeError):
            priority = 5
        serialize_repo_writes = bool(params.get("serialize_repo_writes", True))
        try:
            wait_for_slot_sec = max(0.0, min(45.0, float(params.get("wait_for_slot_sec", 15.0))))
        except (ValueError, TypeError):
            wait_for_slot_sec = 15.0

        if not raw_dir or not brief_text:
            return {"ok": False, "code": 2, "error": "dir and brief_text are required"}
        project_dir = Path(raw_dir).expanduser().resolve()
        if not project_dir.is_dir():
            return {"ok": False, "code": 2, "error": f"project directory does not exist: {project_dir}"}

        rm_code, rm_data = self._resolve_mount_cached(str(project_dir))
        mount_mode = rm_data.get("folder_mode", "unconnected") if rm_code == 0 and rm_data.get("ok") else "unconnected"
        mount_dir = rm_data.get("mount_dir", "") if mount_mode in ("exact", "parent") else ""
        connected_folders = list(rm_data.get("connected_folders") or [])
        if mount_mode == "unconnected":
            return {
                "ok": False,
                "code": 13,
                "error": f"目标目录 {project_dir} 不在任何已连接父目录内，请先运行 `geminidock connect-folder --dir {project_dir.parent}`（或从 Finder 拖入 Gemini 窗口 / 在 ⌘, 搜索「关联的文件夹」）完成一次授权。",
            }

        base_effective_mount = os.path.realpath(mount_dir or str(project_dir))
        initial_task_mount = base_effective_mount
        if conv_id:
            with self._locked_pool() as pool_peek:
                entry_peek = pool_peek.get("conversations", {}).get(conv_id) or {}
                pm = str(entry_peek.get("mount_dir") or "").strip()
                if pm and _is_path_under(str(project_dir), pm):
                    initial_task_mount = os.path.realpath(pm)
        elif clean_repo and base_effective_mount == os.path.realpath(str(project_dir)):
            with self._locked_pool() as pool_peek:
                peeked_mount, _, _ = self._select_candidates(
                    pool_peek, str(project_dir), base_effective_mount, connected_folders
                )
                if peeked_mount:
                    initial_task_mount = os.path.realpath(peeked_mount)
        task_id, task_dir = self._create_task_dir(project_dir, initial_task_mount, clean_repo=clean_repo, task_root=task_root)
        brief_path = task_dir / "brief.md"
        result_path = task_dir / "result.md"
        full_brief = _compose_enhanced_brief(
            brief_text,
            mode=mode,
            task_type=task_type,
            project_dir=project_dir,
            extra_constraints=extra_constraints,
            auto_context=auto_context,
            is_followup=bool(conv_id),
            write_scope=write_scope,
        )
        brief_path.write_text(full_brief, encoding="utf-8")

        state_file = self.tasks_dir / f"{task_id}-daemon.json"
        rec = TaskRecord(
            task_id=task_id,
            project_dir=project_dir,
            mount_dir=base_effective_mount,
            task_dir=task_dir,
            brief_path=brief_path,
            result_path=result_path,
            conv_id="",
            mode=mode,
            timeout_min=timeout_min,
            no_reserve=no_reserve,
            state_file=state_file,
        )
        rec._on_finish_cb = self._on_task_finished
        rec.status = "pending"
        rec.app_state = "pending"
        rec.priority = priority
        rec.serialize_repo_writes = serialize_repo_writes
        rec.allow_folder_menu = allow_folder_menu
        rec.clean_repo = clean_repo
        rec.task_root = task_root
        rec.extra_constraints = extra_constraints
        rec.brief_text = brief_text
        rec.requested_model = requested_model
        rec.model_requested = requested_model
        rec.strict_model = strict_model
        rec.requested_conv_id = conv_id
        rec.connected_folders = connected_folders
        rec.base_effective_mount = base_effective_mount
        rec.task_type = task_type
        rec.auto_prepare = auto_prepare
        rec.auto_scale = auto_scale
        rec.write_scope = write_scope
        rec.verify_cmd = verify_cmd
        rec.max_repair_turns = max_repair_turns
        rec.delivery_check = delivery_check
        if mode != "plan":
            rec.pre_git_status = _git_status_snapshot(project_dir)
        rec.quality_gate = bool(params.get("quality_gate", False)) or ("状态: ok|partial|blocked" in brief_text)
        rec.conv_title = str(params.get("conv_title") or params.get("title") or "").strip()[:28]
        rec.app_tag = str(params.get("app_tag") or "").strip()

        slot_deadline = t0 + wait_for_slot_sec
        d_code = 13
        d_resp: dict[str, Any] = {}
        while True:
            rem_lock = 0.2 if queue_if_busy else max(0.5, min(45.0, max(slot_deadline, t0 + 5.0) - time.time()))
            ok, should_retry, d_code, d_resp = self._try_dispatch_record(rec, lock_timeout_sec=rem_lock)
            if ok:
                with self._tasks_lock:
                    self._tasks[task_id] = rec
                self._save_task_state(rec)
                return {
                    "ok": True,
                    "task_id": task_id,
                    "conv_id": rec.conv_id,
                    "mount_dir": rec.mount_dir,
                    "task_dir": str(task_dir),
                    "result_path": str(result_path),
                    "status": "running",
                    "dispatch_sec": rec.dispatch_sec,
                    "model_tier": rec.model_tier,
                    "model_name": rec.model_name,
                    "model_requested": rec.model_requested,
                    "model_switched": rec.model_switched,
                    "model_warning": rec.model_warning,
                    "model_routed_from": rec.model_routed_from,
                    "task_type": rec.task_type,
                    "write_scope": list(rec.write_scope),
                    "auto_prepared_slot": rec.auto_prepared_slot,
                    "machine_id": self.machine_id,
                    "auto_push_notification": False,
                    "wait_command": f"geminidock wait {task_id} --all --timeout 1800",
                    "next_action_required": (
                        f"MCP submit 不会自动推送完成通知！严禁现在直接结束回合干等。"
                        f"请立即用后台终端命令运行 `geminidock wait {task_id} --all --timeout 1800`"
                        f"（完成后宿主会自动唤醒并带回完整结果），"
                        f"或在无终端宿主中循环调用 MCP `wait(task_id='{task_id}', wait_mode='until_done', max_wait_sec=45)` 直至 `done=true`。"
                    ),
                }
            if should_retry and queue_if_busy:
                rec.status = "queued"
                rec.app_state = "queued"
                rec.queued_ts = time.time()
                rec.queue_reason = str(d_resp.get("queue_reason") or "pool_busy")
                rec.gemini_was_running_at_queue = bool(_get_gemini_app_pids())
                with self._queue_cond:
                    rec.last_pool_version = self._pool_version
                if rec.queue_reason == "external_pool_busy":
                    rec.external_busy_retries = 1
                    rec.retry_backoff_sec = max(0.1, float(os.environ.get("GEMINI_APP_POOL_BUSY_RETRY_WAIT_SECS", DEFAULT_POOL_BUSY_RETRY_WAIT_SECS)))
                else:
                    rec.retry_backoff_sec = 0.3 if rec.queue_reason == "dispatch_lock_busy" else 1.5
                rec.next_retry_ts = time.monotonic() + rec.retry_backoff_sec
                with self._tasks_lock:
                    self._tasks[task_id] = rec
                self._save_task_state(rec)
                with self._queue_cond:
                    self._queue_cond.notify_all()
                q_detail = self._queued_tasks_detail()
                q_pos = next((item["queue_position"] for item in q_detail if item["task_id"] == task_id), len(q_detail) or 1)
                rec.emit({"event": "progress", "liveness": "queued", "message": f"queued (position={q_pos}, reason={rec.queue_reason})"})
                return {
                    "ok": True,
                    "task_id": task_id,
                    "conv_id": "",
                    "mount_dir": rec.mount_dir,
                    "task_dir": str(task_dir),
                    "result_path": str(result_path),
                    "status": "queued",
                    "queue_position": q_pos,
                    "queue_reason": rec.queue_reason,
                    "model_requested": rec.model_requested,
                    "task_type": rec.task_type,
                    "write_scope": list(rec.write_scope),
                    "machine_id": self.machine_id,
                    "auto_push_notification": False,
                    "wait_command": f"geminidock wait {task_id} --all --timeout 1800",
                    "next_action_required": (
                        f"MCP submit 不会自动推送完成通知！严禁现在直接结束回合干等。"
                        f"请立即用后台终端命令运行 `geminidock wait {task_id} --all --timeout 1800`"
                        f"（完成后宿主会自动唤醒并带回完整结果），"
                        f"或在无终端宿主中循环调用 MCP `wait(task_id='{task_id}', wait_mode='until_done', max_wait_sec=45)` 直至 `done=true`。"
                    ),
                }
            if should_retry and not queue_if_busy and time.time() < slot_deadline:
                time.sleep(min(1.0, max(0.1, slot_deadline - time.time())))
                continue

            with self._locked_pool() as pool_snap:
                ps = self._pool_summary(pool_snap)
            return {
                "ok": False,
                "code": d_code or 14,
                "retryable": bool(d_resp.get("pool_all_busy")),
                "error": d_resp.get("error") or d_resp.get("message") or f"dispatch failed (code {d_code})",
                "task_id": task_id,
                "active_tasks_detail": self._active_tasks_detail(),
                "pool_summary": ps,
            }

    def _process_poll_result(
        self,
        rec: TaskRecord,
        t_data: dict[str, Any],
        now: float,
        idle_continue_sec: float,
        needs_att_limit: float,
    ) -> None:
        if rec.status != "running" or rec.cancelled:
            return
        rec.conv_not_found_since = None
        alive_path = rec.task_dir / ".alive"
        if t_data.get("backup_skipped"):
            rec.backup_skipped_count += 1
            rec.last_activity_ts = now
            try:
                alive_path.write_text(f"{now:.3f}\n", encoding="utf-8")
            except OSError:
                pass
            rec.emit({"event": "progress", "liveness": "streaming", "message": "backup_prompt_dismissed"})
        if t_data.get("tool_allowed"):
            rec.needs_att_since = None
            rec.continue_send_fails = 0
            rec.no_progress_continues = 0
            rec.last_growth_ts = now
            rec.last_activity_ts = now
            try:
                alive_path.write_text(f"{now:.3f}\n", encoding="utf-8")
            except OSError:
                pass
            rec.emit({"event": "tool_allowed", "tool": t_data["tool_allowed"], "liveness": "running_tool"})
        elif t_data.get("needs_attention"):
            if rec.needs_att_since is None:
                rec.needs_att_since = now
                rec.emit({"event": "progress", "liveness": "waiting_permission", "message": "needs_attention"})
            elif now - rec.needs_att_since >= needs_att_limit:
                self.ax.call(["stop-conv", "--conv-id", rec.conv_id], priority=PRIORITY_URGENT, timeout_sec=8.0)
                err_msg = f"needs_attention timeout on {rec.conv_id}"
                self._release_lease(rec.conv_id, rec.task_id, False, "needs_attention", rec.no_reserve)
                if rec.finish("failed", "needs_attention", 17, err_msg, {"event": "error", "status": "failed", "exit_code": 17, "error": err_msg}):
                    self._save_task_state(rec)
        elif t_data.get("in_progress"):
            rec.needs_att_since = None
            rec.continue_send_fails = 0
            rec.no_progress_continues = 0
            rec.last_activity_ts = now
            try:
                alive_path.write_text(f"{now:.3f}\n", encoding="utf-8")
            except OSError:
                pass
        else:
            done_now, _ = _check_result_done(rec.result_path)
            if done_now:
                return
            try:
                dir_mtimes = [p.stat().st_mtime for p in rec.task_dir.iterdir() if p.name != ".alive"]
                if dir_mtimes and max(dir_mtimes) > max(rec.last_activity_ts, rec.last_result_growth_ts):
                    rec.last_activity_ts = max(dir_mtimes)
                    return
            except OSError:
                pass
            quiet_sec = max(0.0, float(os.environ.get("GEMINI_DOCK_EMPTY_RESULT_QUIET_SEC", DEFAULT_EMPTY_RESULT_QUIET_SEC)))
            has_content = False
            try:
                has_content = rec.result_path.is_file() and bool(rec.result_path.read_text(encoding="utf-8", errors="replace").strip())
            except OSError:
                has_content = False
            if quiet_sec > 0.0 and not has_content and (now - max(rec.started_ts, rec.last_activity_ts)) < quiet_sec:
                return
            last_seen = max(rec.last_activity_ts, rec.last_result_growth_ts, rec.last_continue_attempt_ts)
            if (now - last_seen) >= idle_continue_sec:
                if rec.no_progress_continues < MAX_CONTINUE_COUNT and rec.continue_count < MAX_TOTAL_CONTINUE_COUNT:
                    rel_task = os.path.relpath(os.path.realpath(str(rec.task_dir)), os.path.realpath(rec.mount_dir))
                    host_tag = f"[host={self.machine_id}] " if self.machine_id else ""
                    if not has_content:
                        cont_prompt = (
                            f"{host_tag}提醒：请把当前分析或实现结果写入 {rel_task}/result.md（绝对路径 {rec.result_path}，项目工作目录 {rec.project_dir}）；"
                            f"若已完成请在最后一行单独写 DONE，若仍在推进请先写入当前阶段进度。"
                        )
                    else:
                        cont_prompt = (
                            f"{host_tag}继续按 {rel_task}/brief.md（绝对路径 {rec.brief_path}，项目工作目录 {rec.project_dir}）做完剩下的项，"
                            f"接着往 {rel_task}/result.md（绝对路径 {rec.result_path}）追加，全部做完最后一行单独写 DONE。"
                        )
                    c_args = [
                        "continue-conv", "--conv-id", rec.conv_id, "--mount-dir", rec.mount_dir,
                        "--prompt", cont_prompt, "--skip-post-wait",
                    ]
                    if self.machine_id:
                        c_args += ["--machine-id", self.machine_id]
                    if rec.requested_model:
                        c_args += ["--model", rec.requested_model]
                    if rec.strict_model:
                        c_args.append("--strict-model")
                    c_code, c_data = self.ax.call(c_args, priority=PRIORITY_DISPATCH)
                    c_now = time.time()
                    if c_data.get("backup_skipped"):
                        rec.backup_skipped_count += 1
                        rec.last_activity_ts = c_now
                        try:
                            alive_path.write_text(f"{c_now:.3f}\n", encoding="utf-8")
                        except OSError:
                            pass
                        rec.emit({"event": "progress", "liveness": "streaming", "message": "backup_prompt_dismissed"})
                    elif c_code == 0 and c_data.get("ok") and c_data.get("needs_attention"):
                        rec.last_continue_attempt_ts = c_now
                        if rec.needs_att_since is None:
                            rec.needs_att_since = c_now
                        rec.app_state = "needs_attention"
                        rec.emit({"event": "progress", "liveness": "waiting_permission", "message": "needs_attention"})
                    elif c_code == 0 and c_data.get("ok") and c_data.get("in_progress"):
                        rec.continue_send_fails = 0
                        rec.no_progress_continues = 0
                        rec.last_activity_ts = c_now
                        try:
                            alive_path.write_text(f"{c_now:.3f}\n", encoding="utf-8")
                        except OSError:
                            pass
                    elif (c_code == 0 and c_data.get("ok") and c_data.get("continued")) or _is_maybe_sent(c_data):
                        rec.continue_send_fails = 0
                        rec.no_progress_continues += 1
                        rec.continue_count += 1
                        rec.last_growth_ts = c_now
                        rec.last_activity_ts = c_now
                        rec.last_continue_attempt_ts = c_now
                        try:
                            alive_path.write_text(f"{c_now:.3f}\n", encoding="utf-8")
                        except OSError:
                            pass
                        msg_tag = "auto_continue_maybe_sent" if _is_maybe_sent(c_data) else f"auto_continue ({rec.continue_count})"
                        rec.emit({"event": "progress", "liveness": "streaming", "message": msg_tag})
                    elif c_code == 11 and (c_now - rec.last_activity_ts) < 180.0:
                        rec.last_continue_attempt_ts = c_now
                        rec.emit({"event": "progress", "liveness": "screen_locked", "message": "screen_locked_workspace_active"})
                    else:
                        rec.continue_send_fails += 1
                        rec.last_continue_attempt_ts = c_now
                        if rec.continue_send_fails >= MAX_CONTINUE_SEND_FAILS:
                            err_msg = str(c_data.get("error") or f"continue-conv failed {rec.continue_send_fails} times (code {c_code})")
                            self._release_lease(rec.conv_id, rec.task_id, False, "continue_exhausted", rec.no_reserve)
                            if rec.finish("failed", "failed", c_code or 14, err_msg, {"event": "error", "status": "failed", "exit_code": c_code or 14, "error": err_msg}):
                                self._save_task_state(rec)
                else:
                    done_recheck, detail_recheck = _check_result_done(rec.result_path)
                    if done_recheck:
                        return
                    chk_cmd = "poll-tick" if self.ax._poll_tick_supported else "conv-status"
                    chk_argv = [chk_cmd, "--conv-id", rec.conv_id, "--allow-tool-confirmation"]
                    if chk_cmd == "poll-tick":
                        chk_argv.append("--dismiss-backup")
                    v_code, v_data = self.ax.call(chk_argv, priority=PRIORITY_POLL, timeout_sec=15.0)
                    if v_code == 2 and chk_cmd == "poll-tick":
                        self.ax._poll_tick_supported = False
                        v_code, v_data = self.ax.call(
                            ["conv-status", "--conv-id", rec.conv_id, "--allow-tool-confirmation"],
                            priority=PRIORITY_POLL,
                            timeout_sec=15.0,
                        )
                    if v_code == 0 and isinstance(v_data, dict) and v_data.get("conv_found"):
                        if v_data.get("in_progress") or v_data.get("tool_allowed") or v_data.get("backup_skipped"):
                            rec.no_progress_continues = 0
                            rec.last_activity_ts = time.time()
                            try:
                                alive_path.write_text(f"{rec.last_activity_ts:.3f}\n", encoding="utf-8")
                            except OSError:
                                pass
                            return
                        if v_data.get("needs_attention"):
                            if rec.needs_att_since is None:
                                rec.needs_att_since = time.time()
                            rec.app_state = "needs_attention"
                            rec.emit({"event": "progress", "liveness": "waiting_permission", "message": "needs_attention"})
                            return
                    err_msg = (
                        f"conversation {rec.conv_id} stopped without DONE after {rec.no_progress_continues} continues"
                        f" ({detail_recheck}; mount_dir={rec.mount_dir}; task_dir={rec.task_dir})"
                    )
                    self._release_lease(rec.conv_id, rec.task_id, False, "continue_exhausted", rec.no_reserve)
                    if rec.finish("failed", "failed", 16, err_msg, {"event": "error", "status": "failed", "exit_code": 16, "error": err_msg}):
                        self._save_task_state(rec)

    def _maintenance_tick(self, now: float) -> None:
        ttl_sec = max(1.0, float(os.environ.get("GEMINI_DOCK_TASK_MEM_TTL_SEC", DEFAULT_TASK_MEM_TTL_SEC)))
        with self._tasks_lock:
            stale_ids = [
                tid for tid, rec in self._tasks.items()
                if rec.status in ("done", "failed", "cancelled", "timeout")
                and rec.finished_ts > 0.0
                and (now - rec.finished_ts) >= ttl_sec
            ]
            for tid in stale_ids:
                del self._tasks[tid]
        self._prune_finished_tasks()
        if (now - self._last_maint_ts) >= 300.0:
            self._last_maint_ts = now
            self._maybe_auto_restart_gemini_app(now)
        self._idle_pool_maintenance(now)

    def _evaluate_app_slow_metrics(self, since_ts: float) -> tuple[bool, str]:
        metrics_file = self.state_dir / "helper_metrics.jsonl"
        if not metrics_file.is_file():
            return False, ""
        samples: list[dict[str, Any]] = []
        try:
            for ln in metrics_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    item = json.loads(ln)
                    if isinstance(item, dict) and float(item.get("ts") or 0.0) > since_ts:
                        samples.append(item)
                except json.JSONDecodeError:
                    continue
        except OSError:
            return False, ""
        cs_samples = [
            float(m.get("duration_sec") or 0.0)
            for m in samples
            if m.get("subcmd") in ("conv-status", "batch-poll", "poll-tick")
        ][-SLOW_CONV_STATUS_WINDOW:]
        if len(cs_samples) >= SLOW_CONV_STATUS_WINDOW:
            med = statistics.median(cs_samples)
            if med > SLOW_CONV_STATUS_MEDIAN_SEC:
                return True, f"slow_poll_median_{med:.1f}s"
        dp_samples = [m for m in samples if m.get("subcmd") == "dispatch"][-SLOW_DISPATCH_TIMEOUT_STREAK:]
        if len(dp_samples) >= SLOW_DISPATCH_TIMEOUT_STREAK and all(bool(m.get("timeout")) for m in dp_samples):
            return True, f"dispatch_timeout_streak_{len(dp_samples)}"
        return False, ""

    def _maybe_auto_restart_gemini_app(self, now: float) -> None:
        if os.environ.get("GEMINI_APP_RUN_DISABLE_AUTO_RESTART", "").strip() == "1":
            return
        if os.environ.get("GEMINI_APP_RUN_HELPER_BIN", "").strip() and os.environ.get("GEMINI_APP_RUN_ENABLE_AUTO_RESTART", "").strip() != "1":
            return
        with self._tasks_lock:
            has_active = any(r.status in ("running", "queued", "pending") for r in self._tasks.values())
        if has_active:
            return
        health_file = self.state_dir / "app_health.json"
        health: dict[str, Any] = {}
        try:
            if health_file.is_file():
                health = json.loads(health_file.read_text(encoding="utf-8"))
        except Exception:
            health = {}
        last_ts = float(health.get("last_restart_ts") or 0.0)
        cooldown = float(os.environ.get("GEMINI_APP_RESTART_COOLDOWN_SEC", APP_RESTART_COOLDOWN_SEC))
        if last_ts > 0.0 and (now - last_ts) < cooldown:
            return
        pids = _get_gemini_app_pids()
        if not pids:
            return
        is_slow, slow_reason = self._evaluate_app_slow_metrics(last_ts)
        max_up = float(os.environ.get("GEMINI_APP_MAX_UPTIME_SEC", APP_MAX_UPTIME_SEC))
        uptime = max(up for _, up in pids)
        if not is_slow and uptime < max_up:
            return
        d_code, d_data = self.ax.call(["composer-ready", "--include-draft"] if is_slow else ["composer-ready"], priority=PRIORITY_URGENT, timeout_sec=5.0)
        has_draft = (d_code == 0 and isinstance(d_data, dict) and bool(d_data.get("composer_has_draft")))
        if not is_slow and has_draft:
            _daemon_log(self.state_dir, f"Skipped preventive Gemini.app restart: composer has unsent draft ({d_data.get('composer_draft_len', 0)} chars)")
            return
        if is_slow and has_draft:
            draft_txt = str(d_data.get("composer_draft_text") or "")
            if draft_txt.strip():
                try:
                    ts_str = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
                    bpath = self.state_dir / f"draft-backup-{ts_str}-{os.getpid()}.txt"
                    fd = os.open(str(bpath), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as bf:
                        bf.write(draft_txt)
                    _daemon_log(self.state_dir, f"Backed up unsent composer draft before slow restart: {bpath}")
                except OSError:
                    pass
        reason = slow_reason if is_slow else f"preventive_uptime_{int(uptime)}s"
        _daemon_log(self.state_dir, f"Gemini.app restart triggered ({reason}, uptime={uptime:.0f}s)")
        self.ax.close()
        try:
            subprocess.run(["osascript", "-e", 'tell application "Gemini" to quit'], capture_output=True, timeout=APP_QUIT_CMD_TIMEOUT_SEC)
        except Exception:
            pass
        deadline = time.monotonic() + APP_QUIT_WAIT_SEC
        while time.monotonic() < deadline and _get_gemini_app_pids():
            time.sleep(APP_RESTART_POLL_SEC)
        for pid, _ in _get_gemini_app_pids():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            subprocess.run(["open", "-g", "-j", "-a", "/Applications/Gemini.app"], capture_output=True, timeout=APP_QUIT_CMD_TIMEOUT_SEC)
        except Exception:
            pass
        health["last_restart_ts"] = round(time.time(), 4)
        health["last_restart_at"] = _now_iso()
        health["last_restart_reason"] = reason
        health["restart_count"] = int(health.get("restart_count") or 0) + 1
        try:
            tmp = health_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(health, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(health_file)
        except OSError:
            pass

    def _batch_poll_loop(self) -> None:
        last_mem_gc_ts = 0.0
        while not self._stop_event.is_set():
            poll_tick_sec = max(0.2, float(os.environ.get("GEMINI_DOCK_POLL_TICK_SEC", DEFAULT_POLL_TICK_SEC)))
            idle_continue_sec = max(0.5, float(os.environ.get("GEMINI_DOCK_IDLE_CONTINUE_SEC", DEFAULT_IDLE_CONTINUE_SEC)))
            needs_att_limit = max(0.5, float(os.environ.get("GEMINI_APP_RUN_NEEDS_ATTENTION_SEC", DEFAULT_NEEDS_ATTENTION_SEC)))
            backup_stall_sec = max(1.0, float(os.environ.get("GEMINI_DOCK_BACKUP_STALL_SEC", DEFAULT_BACKUP_STALL_SEC)))

            now = time.time()
            if (now - last_mem_gc_ts) >= 60.0:
                last_mem_gc_ts = now
                self._maintenance_tick(now)

            with self._tasks_lock:
                active = [r for r in self._tasks.values() if r.status == "running" and not r.cancelled and r.conv_id]

            if not active:
                self._stop_event.wait(timeout=min(poll_tick_sec, 0.5))
                continue

            stalled_backup_cids: list[str] = []
            for r in active:
                if (now - max(r.last_result_growth_ts, r.started_ts)) >= backup_stall_sec and (now - r.last_backup_check_ts) >= 25.0:
                    stalled_backup_cids.append(r.conv_id)
                    r.last_backup_check_ts = now

            did_batch = False
            conv_lost_sec = max(1.0, float(os.environ.get("GEMINI_APP_RUN_CONV_LOST_SEC", DEFAULT_CONV_LOST_SEC)))
            if self.ax._batch_poll_supported:
                argv = ["batch-poll"]
                for r in active:
                    argv += ["--conv-id", r.conv_id]
                argv.append("--allow-tool-confirmation")
                if stalled_backup_cids:
                    argv.append("--dismiss-backup")
                    for scid in stalled_backup_cids:
                        argv += ["--check-backup-conv", scid]
                b_code, b_data = self.ax.call(argv, priority=PRIORITY_POLL, timeout_sec=25.0)
                if b_code == 0 and isinstance(b_data.get("batch_results"), dict):
                    did_batch = True
                    bmap = b_data["batch_results"]
                    msg_b = str(b_data.get("message") or "")
                    for r in active:
                        item = bmap.get(r.conv_id)
                        if not isinstance(item, dict):
                            continue
                        if item.get("conv_found"):
                            self._process_poll_result(r, item, now, idle_continue_sec, needs_att_limit)
                        elif b_data.get("gemini_running") and "未能读取 Gemini 主窗口或侧边栏" not in msg_b:
                            if r.conv_not_found_since is None:
                                r.conv_not_found_since = now
                            elif (now - r.conv_not_found_since) >= conv_lost_sec and (now - max(r.last_activity_ts, r.last_result_growth_ts)) >= conv_lost_sec:
                                err_msg = f"conversation {r.conv_id} lost from sidebar for {conv_lost_sec:.0f}s"
                                self._release_lease(r.conv_id, r.task_id, False, "lost", r.no_reserve)
                                if r.finish("failed", "lost", 15, err_msg, {"event": "error", "status": "failed", "exit_code": 15, "error": err_msg}):
                                    self._save_task_state(r)
                elif b_code == 2 or (b_code == 0 and not b_data.get("timeout") and not isinstance(b_data.get("batch_results"), dict)):
                    self.ax._batch_poll_supported = False

            if not did_batch:
                for r in active:
                    if r.status != "running" or r.cancelled:
                        continue
                    cmd_name = "poll-tick" if self.ax._poll_tick_supported else "conv-status"
                    argv = [cmd_name, "--conv-id", r.conv_id, "--allow-tool-confirmation"]
                    if cmd_name == "poll-tick" and r.conv_id in stalled_backup_cids:
                        argv.append("--dismiss-backup")
                    t_code, t_data = self.ax.call(argv, priority=PRIORITY_POLL, timeout_sec=20.0)
                    if t_code == 2 and cmd_name == "poll-tick":
                        self.ax._poll_tick_supported = False
                        t_code, t_data = self.ax.call(
                            ["conv-status", "--conv-id", r.conv_id, "--allow-tool-confirmation"],
                            priority=PRIORITY_POLL,
                            timeout_sec=20.0,
                        )
                    if t_code == 0 and t_data.get("ok"):
                        if t_data.get("conv_found"):
                            self._process_poll_result(r, t_data, time.time(), idle_continue_sec, needs_att_limit)
                        elif t_data.get("gemini_running") and "未能读取 Gemini 主窗口或侧边栏" not in str(t_data.get("message") or ""):
                            t_now = time.time()
                            if r.conv_not_found_since is None:
                                r.conv_not_found_since = t_now
                            elif (t_now - r.conv_not_found_since) >= conv_lost_sec and (t_now - max(r.last_activity_ts, r.last_result_growth_ts)) >= conv_lost_sec:
                                err_msg = f"conversation {r.conv_id} lost from sidebar for {conv_lost_sec:.0f}s"
                                self._release_lease(r.conv_id, r.task_id, False, "lost", r.no_reserve)
                                if r.finish("failed", "lost", 15, err_msg, {"event": "error", "status": "failed", "exit_code": 15, "error": err_msg}):
                                    self._save_task_state(r)

            all_streaming = (
                poll_tick_sec >= 2.0
                and all(
                    r.last_result_growth_ts > r.started_ts and (time.time() - r.last_result_growth_ts) < 10.0
                    for r in active
                )
            )
            sleep_sec = min(10.0, poll_tick_sec * 2.5) if all_streaming else poll_tick_sec
            self._stop_event.wait(timeout=sleep_sec)

    def _peer_write_scopes_for_repo(self, rec: TaskRecord) -> tuple[list[str], bool]:
        target_repo = os.path.realpath(str(rec.project_dir))
        peer_scopes: list[str] = []
        has_active_peer_writer = False
        with self._tasks_lock:
            for t in self._tasks.values():
                if t.task_id == rec.task_id or t.mode == "plan" or t.cancelled:
                    continue
                if os.path.realpath(str(t.project_dir)) != target_repo:
                    continue
                is_active = t.status in ("running", "queued", "pending")
                overlapped = is_active or (t.finished_ts >= rec.started_ts - 2.0)
                if not overlapped:
                    continue
                if is_active:
                    has_active_peer_writer = True
                if t.write_scope:
                    peer_scopes.extend(t.write_scope)
        return peer_scopes, has_active_peer_writer

    def _watch_task(self, rec: TaskRecord) -> None:
        poll_file_sec = max(0.1, float(os.environ.get("GEMINI_DOCK_POLL_FILE_SEC", DEFAULT_POLL_FILE_SEC)))
        extend_step_sec = max(0.1, float(os.environ.get("GEMINI_DOCK_EXTEND_STEP_SEC", os.environ.get("GEMINI_APP_EXTEND_STEP_SECS", DEFAULT_EXTEND_STEP_SEC))))
        extend_active_window_sec = max(0.2, float(os.environ.get("GEMINI_APP_ACTIVE_WINDOW_SECS", DEFAULT_EXTEND_ACTIVE_WINDOW_SEC)))
        emitted_text = ""
        last_stat_key: tuple[int, int] | None = None

        try:
            while not self._stop_event.is_set() and not rec.cancelled and rec.status == "running":
                now = time.time()
                self._probe_task_workspace_activity(rec, now)

                # 1. Incremental result.md tail (stat-guarded single read + in-memory DONE check)
                try:
                    st = rec.result_path.stat()
                    stat_key = (st.st_mtime_ns, st.st_size)
                except OSError:
                    stat_key = None
                if stat_key is not None and stat_key != last_stat_key:
                    last_stat_key = stat_key
                    try:
                        txt = rec.result_path.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        txt = ""
                    if txt != rec._raw_text:
                        rec.last_growth_ts = now
                        rec.last_result_growth_ts = now
                        rec.last_activity_ts = now
                        rec.no_progress_continues = 0
                        delta = ""
                        with rec._cond:
                            rec._raw_text = txt
                            safe_end = txt.rfind("\n") + 1
                            if safe_end > rec._emitted_char_len:
                                chunk = txt[rec._emitted_char_len:safe_end]
                                rec._emitted_char_len = safe_end
                                filtered_lines = [
                                    ln for ln in chunk.splitlines(keepends=True)
                                    if ln.strip().strip("`*_ \t\r") != "DONE"
                                ]
                                delta = "".join(filtered_lines)
                                if delta:
                                    emitted_text += delta
                            rec._cond.notify_all()
                        if delta:
                            rec.emit({"event": "delta", "text": delta, "liveness": "streaming"})

                    if _text_has_done(txt):
                        time.sleep(0.25)
                        done2, _ = _check_result_done(rec.result_path)
                        if done2:
                            if not rec.quality_gate and rec.delivery_check and rec.empty_result_retries < 1 and rec.conv_id:
                                try:
                                    body_chk = _clean_final_result(rec.result_path.read_text(encoding="utf-8", errors="replace")).strip()
                                except OSError:
                                    body_chk = ""
                                if not body_chk:
                                    rec.empty_result_retries += 1
                                    _strip_trailing_done(rec.result_path)
                                    last_stat_key = None
                                    rel_task = os.path.relpath(os.path.realpath(str(rec.task_dir)), os.path.realpath(rec.mount_dir))
                                    host_tag = f"[host={self.machine_id}] " if self.machine_id else ""
                                    e_prompt = (
                                        f"{host_tag}【交付自检补全】检测到 {rel_task}/result.md 仅写了 DONE 但正文为空。"
                                        f"请对照 {rel_task}/brief.md（绝对路径 {rec.brief_path}）把完整的结论、改动或调研内容写入 {rel_task}/result.md（绝对路径 {rec.result_path}），写完后再在最后一行写 DONE。"
                                    )
                                    e_args = ["continue-conv", "--conv-id", rec.conv_id, "--mount-dir", rec.mount_dir, "--prompt", e_prompt, "--skip-post-wait"]
                                    if self.machine_id:
                                        e_args += ["--machine-id", self.machine_id]
                                    e_code, e_data = self.ax.call(e_args, priority=PRIORITY_DISPATCH)
                                    if (e_code == 0 and isinstance(e_data, dict) and e_data.get("ok") and e_data.get("continued")) or _is_maybe_sent(e_data):
                                        rec.last_activity_ts = time.time()
                                        rec.emit({"event": "progress", "liveness": "streaming", "message": "empty_result_recovery"})
                                        self._save_task_state(rec)
                                        time.sleep(poll_file_sec)
                                        continue
                            if rec.quality_gate:
                                q_ok, q_issues = _check_result_quality(rec.result_path, rec.brief_path, rec.project_dir)
                                if not q_ok:
                                    if rec.quality_followups < MAX_QUALITY_FOLLOWUPS and rec.conv_id:
                                        rec.quality_followups += 1
                                        _strip_trailing_done(rec.result_path)
                                        last_stat_key = None
                                        rel_task = os.path.relpath(os.path.realpath(str(rec.task_dir)), os.path.realpath(rec.mount_dir))
                                        host_tag = f"[host={self.machine_id}] " if self.machine_id else ""
                                        q_prompt = (
                                            f"{host_tag}【交回自检未过·第 {rec.quality_followups}/{MAX_QUALITY_FOLLOWUPS} 轮追问】"
                                            f"请对照 {rel_task}/brief.md（绝对路径 {rec.brief_path}，项目工作目录 {rec.project_dir}）修复以下缺失项：{'；'.join(q_issues)}。"
                                            f"请更新 {rel_task}/result.md（绝对路径 {rec.result_path}；首行必须为「状态: ok|partial|blocked」，含「结果 / 改动 / 验证 / 没做完 / 要我接手」五段），"
                                            f"补全后最后一行单独写 DONE。"
                                        )
                                        q_args = ["continue-conv", "--conv-id", rec.conv_id, "--mount-dir", rec.mount_dir, "--prompt", q_prompt, "--skip-post-wait"]
                                        if self.machine_id:
                                            q_args += ["--machine-id", self.machine_id]
                                        q_code, q_data = self.ax.call(q_args, priority=PRIORITY_DISPATCH)
                                        if q_code == 0 and q_data.get("ok") and q_data.get("continued"):
                                            rec.last_activity_ts = time.time()
                                            rec.emit({"event": "progress", "liveness": "streaming", "message": f"quality_followup ({rec.quality_followups})"})
                                            self._save_task_state(rec)
                                            time.sleep(poll_file_sec)
                                            continue
                                    _downgrade_result_to_partial(rec.result_path, q_issues)
                                    rec.quality_downgraded = True
                            final_raw = rec.result_path.read_text(encoding="utf-8", errors="replace")
                            clean_final = _clean_final_result(final_raw)
                            if not emitted_text:
                                rem_delta = clean_final
                            elif clean_final.startswith(emitted_text):
                                rem_delta = clean_final[len(emitted_text):]
                            else:
                                rem_delta = ""
                            with rec._cond:
                                rec._raw_text = final_raw
                                rec._emitted_char_len = len(clean_final)
                            if rem_delta:
                                rec.emit({"event": "delta", "text": rem_delta, "liveness": "streaming"})
                            if rec.mode != "plan" and rec.pre_git_status is not None:
                                raw_changed, rec.diff_stat = _git_delivery_diff(rec.project_dir, rec.pre_git_status)
                                peer_scopes, has_active_peer_writer = self._peer_write_scopes_for_repo(rec)
                                if peer_scopes:
                                    filtered_changed: list[str] = []
                                    for p in raw_changed:
                                        in_own = bool(rec.write_scope) and any(scope_matches_path(p, sc) for sc in rec.write_scope)
                                        in_peer = any(scope_matches_path(p, ps) for ps in peer_scopes)
                                        if not in_own and in_peer:
                                            continue
                                        filtered_changed.append(p)
                                    rec.changed_files = filtered_changed
                                else:
                                    rec.changed_files = raw_changed
                            else:
                                _peer_scopes, has_active_peer_writer = self._peer_write_scopes_for_repo(rec)
                            violations = audit_write_scope(rec.changed_files, rec.write_scope) if rec.write_scope else []
                            if rec.verify_cmd:
                                if has_active_peer_writer:
                                    rec.verify_ok = None
                                    rec.verify_exit_code = None
                                    rec.verify_output_tail = "deferred: concurrent peer writer active on same repo; run host verify after all lanes complete"
                                else:
                                    v_res = run_host_verify(rec.project_dir, rec.verify_cmd)
                                    rec.verify_ok = bool(v_res.get("ok"))
                                    rec.verify_exit_code = int(v_res.get("exit_code") or 0)
                                    rec.verify_output_tail = str(v_res.get("output_tail") or "")
                            if violations or (rec.verify_cmd and rec.verify_ok is False):
                                if rec.repair_turns < rec.max_repair_turns and rec.conv_id:
                                    rec.repair_turns += 1
                                    _strip_trailing_done(rec.result_path)
                                    last_stat_key = None
                                    rel_task = os.path.relpath(os.path.realpath(str(rec.task_dir)), os.path.realpath(rec.mount_dir))
                                    host_tag = f"[host={self.machine_id}] " if self.machine_id else ""
                                    repair_parts: list[str] = []
                                    if violations:
                                        repair_parts.append(
                                            f"1) 检测到越界修改了 write_scope ({', '.join(rec.write_scope)}) 之外的文件：{', '.join(violations)}，请立即恢复这些越界文件。"
                                        )
                                    if rec.verify_cmd and rec.verify_ok is False:
                                        repair_parts.append(
                                            f"2) 宿主机验收命令 `{rec.verify_cmd}` 失败 (exit {rec.verify_exit_code})，报错输出尾部：\n```\n{rec.verify_output_tail[-1800:]}\n```\n请根据真实报错修复源码。"
                                        )
                                    r_prompt = (
                                        f"{host_tag}【自动验收修复·第 {rec.repair_turns}/{rec.max_repair_turns} 轮】\n"
                                        + "\n".join(repair_parts)
                                        + f"\n修复后更新 {rel_task}/result.md（绝对路径 {rec.result_path}），完成后最后一行单独写 DONE。"
                                    )
                                    r_args = ["continue-conv", "--conv-id", rec.conv_id, "--mount-dir", rec.mount_dir, "--prompt", r_prompt, "--skip-post-wait"]
                                    if self.machine_id:
                                        r_args += ["--machine-id", self.machine_id]
                                    if rec.requested_model:
                                        r_args += ["--model", rec.requested_model]
                                    r_code, r_data = self.ax.call(r_args, priority=PRIORITY_DISPATCH)
                                    if (r_code == 0 and isinstance(r_data, dict) and r_data.get("ok") and r_data.get("continued")) or _is_maybe_sent(r_data):
                                        rec.last_activity_ts = time.time()
                                        rec.emit({"event": "progress", "liveness": "repairing", "message": f"auto_repair ({rec.repair_turns}/{rec.max_repair_turns})"})
                                        self._save_task_state(rec)
                                        time.sleep(poll_file_sec)
                                        continue
                                rec.scope_violations = violations
                                rec.lane_status = "scope_violation" if violations else "verify_failed"
                            else:
                                rec.scope_violations = []
                                rec.lane_status = "repaired" if rec.repair_turns > 0 else "passed"
                            slot_turns_val = 0
                            slot_is_stale = False
                            if rec.conv_id:
                                with self._locked_pool() as pool_meta:
                                    p_ent = pool_meta.get("conversations", {}).get(rec.conv_id)
                                    if isinstance(p_ent, dict):
                                        slot_turns_val = int(p_ent.get("turns") or 0)
                                        slot_is_stale, _sr, _mb = self._slot_stale_info(rec.conv_id, p_ent)
                            rec.slot_turns = slot_turns_val
                            rec.followup_recommended = bool(slot_turns_val < 3 and not slot_is_stale)
                            self._release_lease(rec.conv_id, rec.task_id, True, "done", rec.no_reserve)
                            if rec.finish(
                                "done",
                                "done",
                                0,
                                "",
                                {
                                    "event": "done",
                                    "exit_code": 0,
                                    "result": clean_final,
                                    "result_path": str(rec.result_path),
                                    "elapsed_sec": round(time.time() - rec.started_ts, 2),
                                    "model_name": rec.model_name,
                                    "task_type": rec.task_type,
                                    "changed_files": list(rec.changed_files),
                                    "diff_stat": rec.diff_stat,
                                    "slot_turns": rec.slot_turns,
                                    "followup_recommended": rec.followup_recommended,
                                    "auto_prepared_slot": rec.auto_prepared_slot,
                                    "repair_turns": rec.repair_turns,
                                    "verify_ok": rec.verify_ok,
                                    "verify_exit_code": rec.verify_exit_code,
                                    "verify_output_tail": rec.verify_output_tail,
                                    "scope_violations": list(rec.scope_violations),
                                    "lane_status": rec.lane_status,
                                },
                            ):
                                self._save_task_state(rec)
                            return

                # 2. Timeout check (with pre-timeout DONE & workspace activity recheck)
                if now >= rec.deadline_ts:
                    done_last, _ = _check_result_done(rec.result_path)
                    if done_last:
                        last_stat_key = None
                        continue
                    self._probe_task_workspace_activity(rec, now, force=True)
                    alive_mtime = 0.0
                    try:
                        ap = rec.task_dir / ".alive"
                        if ap.is_file():
                            alive_mtime = ap.stat().st_mtime
                    except OSError:
                        pass
                    recent_ts = max(rec.last_activity_ts, rec.last_result_growth_ts, rec.last_growth_ts, alive_mtime)
                    if (now - recent_ts) <= extend_active_window_sec and rec.deadline_ts < rec.max_deadline_ts - 1e-6:
                        rec.deadline_ts = min(rec.max_deadline_ts, rec.deadline_ts + extend_step_sec)
                        rec.extended += 1
                        self._save_task_state(rec)
                        rec.emit({"event": "progress", "liveness": "streaming", "message": f"extended ({rec.extended})"})
                    else:
                        self.ax.call(["stop-conv", "--conv-id", rec.conv_id], priority=PRIORITY_URGENT, timeout_sec=8.0)
                        err_msg = f"timeout after {rec.timeout_min} min"
                        self._release_lease(rec.conv_id, rec.task_id, False, "timeout", rec.no_reserve)
                        if rec.finish("timeout", "failed", 124, err_msg, {"event": "error", "status": "timeout", "exit_code": 124, "error": err_msg}):
                            self._save_task_state(rec)
                        return

                time.sleep(poll_file_sec)
        except Exception as exc:
            err_msg = f"watcher exception: {exc}"
            _daemon_log(self.state_dir, f"Task {rec.task_id} watcher exception: {exc}")
            self._release_lease(rec.conv_id, rec.task_id, False, "failed", rec.no_reserve)
            if rec.finish("failed", "failed", 15, err_msg, {"event": "error", "status": "failed", "exit_code": 15, "error": err_msg}):
                self._save_task_state(rec)

    def serve_forever(self) -> int:
        self._ensure_poller_started()
        if self.sock_path.exists():
            try:
                self.sock_path.unlink()
            except OSError:
                pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.sock_path))
        os.chmod(self.sock_path, 0o600)
        srv.listen(64)
        srv.settimeout(0.5)
        self.pid_path.write_text(str(os.getpid()), encoding="utf-8")

        def _on_sig(_signum, _frame):
            self._stop_event.set()

        signal.signal(signal.SIGTERM, _on_sig)
        signal.signal(signal.SIGINT, _on_sig)

        try:
            while not self._stop_event.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                t = threading.Thread(target=self._handle_client, args=(conn,), daemon=True)
                t.start()
        finally:
            self.ax.close()
            try:
                srv.close()
            except OSError:
                pass
            for p in (self.sock_path, self.pid_path):
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass
        return 0

    def _handle_client(self, conn: socket.socket) -> None:
        with conn:
            f = conn.makefile("r", encoding="utf-8", errors="replace")
            wlock = threading.Lock()

            def send_obj(obj: dict[str, Any]) -> bool:
                data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
                with wlock:
                    try:
                        conn.sendall(data)
                        return True
                    except OSError:
                        return False

            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line)
                except json.JSONDecodeError as exc:
                    send_obj({"id": None, "result": {"ok": False, "code": 2, "error": f"bad json: {exc}"}})
                    continue
                rid = req.get("id")
                method = str(req.get("method") or "")
                params = req.get("params") or {}
                if method == "subscribe_task":
                    task_id = str(params.get("task_id") or "")
                    with self._tasks_lock:
                        rec = self._tasks.get(task_id)
                    if rec is None:
                        send_obj({"id": rid, "result": {"ok": False, "code": 2, "error": f"task {task_id} not found"}})
                        continue
                    send_obj({"id": rid, "result": {"ok": True, "subscribed": True, "task_id": task_id}})
                    idx = 0
                    while not self._stop_event.is_set():
                        evs, terminal = rec.wait_events(idx, timeout_sec=5.0)
                        for ev in evs:
                            if not send_obj({"id": rid, "event": ev}):
                                return
                        idx += len(evs)
                        if terminal:
                            return
                        if not evs:
                            if not send_obj({"id": rid, "event": {"event": "heartbeat", "task_id": task_id, "conv_id": rec.conv_id, "ts": time.time()}}):
                                return
                    return

                res = self.handle_rpc(method, params)
                send_obj({"id": rid, "result": res})
                if method == "shutdown":
                    return


class DaemonClient:
    """Lightweight client used by acp_server.py and mcp_server.py to talk to geminidockd."""

    def __init__(self, state_dir: Path | None = None):
        self.state_dir = state_dir or Path(os.environ.get("GEMINI_APP_RUN_STATE_DIR", "/tmp/gemini-app-run-state"))
        self.sock_path = self.state_dir / "daemon.sock"

    def ensure_running(self, timeout_sec: float = 5.0) -> None:
        ping_info = self._ping_info()
        if ping_info is not None:
            if not self._needs_upgrade_restart(ping_info):
                return
        self.state_dir.mkdir(parents=True, exist_ok=True)
        start_lock = self.state_dir / "daemon.start.lock"
        with start_lock.open("a+", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                ping_info = self._ping_info()
                if ping_info is not None:
                    if not self._needs_upgrade_restart(ping_info):
                        return
                    try:
                        self.call("shutdown", {}, timeout_sec=2.0, auto_start=False)
                    except Exception:
                        pass
                    wait_down = time.monotonic() + 3.0
                    while time.monotonic() < wait_down:
                        if self._ping_info() is None:
                            break
                        time.sleep(0.08)
                daemon_py = SCRIPT_DIR / "geminidockd.py"
                env = os.environ.copy()
                env["GEMINI_APP_RUN_STATE_DIR"] = str(self.state_dir)
                log_path = self.state_dir / "daemon.log"
                _rotate_log_if_needed(log_path)
                log_f = log_path.open("a", encoding="utf-8")
                try:
                    log_f.write(f"[{_now_iso()}] Starting geminidockd v{DAEMON_VERSION}\n")
                    log_f.flush()
                    subprocess.Popen(
                        [sys.executable, str(daemon_py), "--state-dir", str(self.state_dir)],
                        stdin=subprocess.DEVNULL,
                        stdout=log_f,
                        stderr=log_f,
                        start_new_session=True,
                        env=env,
                    )
                finally:
                    log_f.close()
                deadline = time.monotonic() + timeout_sec
                while time.monotonic() < deadline:
                    if self._ping():
                        return
                    time.sleep(0.08)
                raise RuntimeError(f"geminidockd failed to start on {self.sock_path}")
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def _ping_info(self) -> dict[str, Any] | None:
        if not self.sock_path.exists():
            return None
        try:
            res = self.call("ping", {}, timeout_sec=1.5, auto_start=False)
            if res.get("ok"):
                return res
            return None
        except Exception:
            return None

    def _needs_upgrade_restart(self, ping_info: dict[str, Any]) -> bool:
        if int(ping_info.get("active_count") or 0) > 0 or int(ping_info.get("queued_count") or 0) > 0:
            return False
        running_ver = str(ping_info.get("version") or "")
        if running_ver != DAEMON_VERSION:
            return True
        running_mtime = float(ping_info.get("code_mtime") or 0.0)
        helper_env = os.environ.get("GEMINI_APP_RUN_HELPER_BIN", "")
        expected_mtime = _compute_code_mtime(Path(helper_env) if helper_env else DEFAULT_HELPER_BIN)
        return expected_mtime > 0.0 and running_mtime > 0.0 and running_mtime < (expected_mtime - 0.5)

    def _ping(self) -> bool:
        return self._ping_info() is not None

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout_sec: float = 30.0,
        auto_start: bool = True,
    ) -> dict[str, Any]:
        if auto_start:
            self.ensure_running()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout_sec)
            sock.connect(str(self.sock_path))
            req = {"id": 1, "method": method, "params": params or {}}
            sock.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
            f = sock.makefile("r", encoding="utf-8", errors="replace")
            line = f.readline()
            if not line:
                raise RuntimeError(f"geminidockd closed connection on {method}")
            obj = json.loads(line)
            return obj.get("result") or {}

    def subscribe_task(
        self,
        task_id: str,
        on_event: Any,
        auto_start: bool = True,
    ) -> None:
        if auto_start:
            self.ensure_running()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(30.0)
            sock.connect(str(self.sock_path))
            req = {"id": 1, "method": "subscribe_task", "params": {"task_id": task_id}}
            sock.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
            f = sock.makefile("r", encoding="utf-8", errors="replace")
            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if "result" in obj:
                    res = obj["result"]
                    if not res.get("ok"):
                        raise RuntimeError(res.get("error") or "subscribe failed")
                    continue
                if "event" in obj:
                    ev = obj["event"]
                    on_event(ev)
                    if ev.get("event") in ("done", "error", "cancelled"):
                        return


def main() -> int:
    parser = argparse.ArgumentParser(prog="geminidockd", description="GeminiDock persistent local daemon")
    parser.add_argument("--state-dir", default="", help="Override state directory")
    parser.add_argument("--helper-bin", default="", help="Override gemini-ax-helper binary")
    args = parser.parse_args()

    state_dir = Path(args.state_dir or os.environ.get("GEMINI_APP_RUN_STATE_DIR", "/tmp/gemini-app-run-state"))
    helper_bin = Path(args.helper_bin or os.environ.get("GEMINI_APP_RUN_HELPER_BIN", str(DEFAULT_HELPER_BIN)))
    daemon = GeminiDockDaemon(state_dir=state_dir, helper_bin=helper_bin)
    return daemon.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
