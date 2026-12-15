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
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_HELPER_BIN = SCRIPT_DIR / "gemini-ax-helper"

PRIORITY_URGENT = 0
PRIORITY_DISPATCH = 1
PRIORITY_POLL = 2
PRIORITY_HIGH = PRIORITY_URGENT
PRIORITY_LOW = PRIORITY_DISPATCH

DEFAULT_RESERVE_SEC = 300.0
DEFAULT_POLL_FILE_SEC = 0.3
DEFAULT_POLL_TICK_SEC = 4.0
DEFAULT_IDLE_CONTINUE_SEC = 15.0
DEFAULT_NEEDS_ATTENTION_SEC = 300.0
DEFAULT_HELPER_TIMEOUT_SEC = 150.0
DEFAULT_DISPATCH_TIMEOUT_SEC = 480.0
FAILED_SLOT_COOLDOWN_SEC = 180.0
MAX_CONTINUE_COUNT = 2
MAX_TOTAL_CONTINUE_COUNT = 12
MODEL_TIER_HEAVY_MARKERS = ("[重]", "[方案]", "[审查]", "[架构]", "[规划]", "[review]", "[plan]")
MODEL_TIER_FAST_MARKERS = ("[快]", "[轻]", "[fast]", "[quick]")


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
    return os.environ.get("GEMINI_DOCK_DEFAULT_MODEL", "").strip()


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

    _NON_UI_CMDS = frozenset({
        "check",
        "resolve-mount",
        "plan-desktop-restore",
        "self-test-allow-button",
        "self-test-rename-fixture",
        "self-test-model-match",
    })

    def __init__(self, helper_bin: Path, lock_file: Path | None = None):
        self.helper_bin = helper_bin
        self.lock_file = lock_file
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

    def waiting_count(self) -> int:
        with self._cond:
            return self._waiting_count

    def avg_ms(self) -> float:
        with self._cond:
            if not self._metrics:
                return 0.0
            return round(sum(m["ms"] for m in self._metrics) / len(self._metrics), 1)

    def _record_metric(self, cmd: str, elapsed_ms: float, ok: bool) -> None:
        with self._cond:
            self._metrics.append({"cmd": cmd, "ms": round(elapsed_ms, 1), "ok": ok})
            if len(self._metrics) > 50:
                del self._metrics[:-50]

    def is_serve_alive(self) -> bool:
        return self._serve_proc is not None and self._serve_proc.poll() is None

    def close(self) -> None:
        with self._cond:
            self._kill_serve_unlocked()

    def _kill_serve_unlocked(self) -> None:
        proc = self._serve_proc
        self._serve_proc = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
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
        try:
            if cmd not in self._NON_UI_CMDS and self.lock_file is not None:
                rem = max(0.5, timeout_sec - (time.monotonic() - t0))
                lf = self._acquire_cross_process_lock(rem)
                if lf is False:
                    res = (13, {"ok": False, "code": 13, "timeout": True, "error": f"dispatch.lock busy timeout ({timeout_sec}s)"})
                    self._record_metric(cmd, (time.monotonic() - t0) * 1000.0, False)
                    return res

            rem_call = max(1.0, timeout_sec - (time.monotonic() - t0))
            if self._serve_supported:
                res = self._call_serve_unlocked(argv, rem_call)
                if res is None and self._serve_ever_succeeded:
                    # serve crashed mid-session: respawn once and retry
                    rem_retry = max(1.0, timeout_sec - (time.monotonic() - t0))
                    res = self._call_serve_unlocked(argv, rem_retry)
                if res is not None:
                    self._serve_ever_succeeded = True
                    self._record_metric(cmd, (time.monotonic() - t0) * 1000.0, res[0] == 0 and bool(res[1].get("ok")))
                    return res
                if not self._serve_ever_succeeded:
                    # First failure on serve -> fall back to one-shot (e.g., fake helper in tests)
                    self._serve_supported = False
            res = self._run_oneshot_unlocked(argv, max(1.0, timeout_sec - (time.monotonic() - t0)))
            self._record_metric(cmd, (time.monotonic() - t0) * 1000.0, res[0] == 0 and bool(res[1].get("ok")))
            return res
        finally:
            if lf and lf is not False:
                try:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    lf.close()
                except OSError:
                    pass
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
        self.deadline_ts = self.started_ts + timeout_min * 60.0
        self.max_deadline_ts = self.started_ts + timeout_min * 60.0 * 3.0
        self.status = "running"
        self.app_state = "working"
        self.exit_code: int | None = None
        self.error = ""
        self.dispatch_sec = 0.0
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
        self.serialize_repo_writes = True
        self.allow_folder_menu = False
        self.clean_repo = True
        self.extra_constraints = ""
        self.brief_text = ""
        self.requested_model = ""
        self.strict_model = False
        self.requested_conv_id = ""
        self.connected_folders: list[str] = []
        self.base_effective_mount = mount_dir
        self.queued_ts = 0.0
        self.queue_reason = ""

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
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
            self.status = status
            self.app_state = app_state
            self.exit_code = exit_code
            self.error = error
            self.elapsed_sec = round(time.time() - self.started_ts, 2)
            event.setdefault("ts", time.time())
            event.setdefault("task_id", self.task_id)
            event.setdefault("conv_id", self.conv_id)
            self._events.append(event)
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
            "elapsed_sec": round(self.elapsed_sec or (time.time() - self.started_ts), 2),
            "continue_count": self.continue_count,
            "steered": self.steered,
            "extended": self.extended,
            "backup_skipped_count": self.backup_skipped_count,
            "model_tier": self.model_tier,
            "model_name": self.model_name,
            "model_requested": self.model_requested,
            "model_switched": self.model_switched,
            "model_warning": self.model_warning,
            "priority": self.priority,
            "queue_reason": self.queue_reason,
            "exit_code": self.exit_code,
            "error": self.error,
        }


class GeminiDockDaemon:
    """Core state, pool lease manager, and task runner for geminidockd."""

    def __init__(self, state_dir: Path, helper_bin: Path):
        self.state_dir = state_dir
        self.tasks_dir = state_dir / "tasks"
        self.pool_file = state_dir / "conv_pool.json"
        self.lock_file = state_dir / "dispatch.lock"
        self.sock_path = state_dir / "daemon.sock"
        self.pid_path = state_dir / "daemon.pid"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.tasks_dir.mkdir(parents=True, exist_ok=True)

        self.ax = AXWorker(helper_bin, lock_file=self.lock_file)
        self._tasks_lock = threading.Lock()
        self._tasks: dict[str, TaskRecord] = {}
        self._pool_lock = threading.Lock()
        self._dispatch_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._poller_started = False
        self._poller_lock = threading.Lock()
        self._queue_cond = threading.Condition()
        self.machine_id = resolve_machine_id(self.state_dir)

    @contextlib.contextmanager
    def _locked_pool(self):
        with self._pool_lock:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            with self.lock_file.open("a+", encoding="utf-8") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                try:
                    pool = self._load_pool_unlocked()
                    yield pool
                finally:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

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
        for entry in pool.get("conversations", {}).values():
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
        return changed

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

        def scan_mount(mdir: str, allow_reserved: bool, allow_cooldown: bool = False) -> tuple[list[str], list[str]]:
            mcanon = os.path.realpath(mdir)
            pref: list[tuple[int, float, str]] = []
            res_idle: list[tuple[float, int, str]] = []
            cooldown_idle: list[tuple[float, int, str]] = []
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
                if last_done is False or (last_outcome and last_outcome != "done"):
                    if (
                        allow_cooldown
                        and emount == mcanon
                        and last_outcome != "needs_attention"
                        and (now - last_used) >= cooldown_sec
                    ):
                        cooldown_idle.append((last_used, int(entry.get("turns") or 0), cid))
                    else:
                        excl.append(cid)
                    continue
                try:
                    res_until = float(entry.get("reserved_until") or 0.0)
                except (ValueError, TypeError):
                    res_until = 0.0
                if res_until > now:
                    if allow_reserved and emount == mcanon:
                        res_idle.append((last_used, int(entry.get("turns") or 0), cid))
                    else:
                        excl.append(cid)
                    continue
                if emount == mcanon:
                    pref.append((int(entry.get("turns") or 0), last_used, cid))
                elif emount != mcanon:
                    excl.append(cid)
            pref.sort(key=lambda x: (x[0], x[1], x[2]))
            if pref:
                for _, _, rcid in res_idle:
                    excl.append(rcid)
                for _, _, ccid in cooldown_idle:
                    excl.append(ccid)
                return [x[2] for x in pref], sorted(set(excl))
            if allow_reserved and res_idle:
                for _, _, ccid in cooldown_idle:
                    excl.append(ccid)
                res_idle.sort(key=lambda x: (x[0], x[1], x[2]))
                return [x[2] for x in res_idle], sorted(set(excl))
            if allow_cooldown and cooldown_idle:
                cooldown_idle.sort(key=lambda x: (x[0], x[1], x[2]))
                return [x[2] for x in cooldown_idle], sorted(set(excl))
            for _, _, rcid in res_idle:
                excl.append(rcid)
            for _, _, ccid in cooldown_idle:
                excl.append(ccid)
            return [], sorted(set(excl))

        ancestors = [
            os.path.realpath(r)
            for r in connected_folders
            if os.path.realpath(r) != os.path.realpath(exact_mount) and _is_path_under(project_dir, r)
        ]
        ancestors.sort(key=len, reverse=True)

        for allow_res in (False, True):
            pref, excl = scan_mount(exact_mount, allow_res)
            if pref:
                return os.path.realpath(exact_mount), pref, excl
            for anc in ancestors:
                apref, aexcl = scan_mount(anc, allow_res)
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
        for entry in convs.values():
            if not isinstance(entry, dict):
                continue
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

    def _has_running_write_on_repo(self, project_dir: Path, exclude_task_id: str = "") -> bool:
        target = os.path.realpath(str(project_dir))
        with self._tasks_lock:
            for t in self._tasks.values():
                if t.task_id == exclude_task_id:
                    continue
                if t.status == "running" and not t.cancelled and t.mode != "plan":
                    if os.path.realpath(str(t.project_dir)) == target:
                        return True
        return False

    def _create_task_dir(self, project_dir: Path, mount_dir: str, clean_repo: bool) -> tuple[str, Path]:
        base = f"{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        proj_canon = os.path.realpath(str(project_dir))
        mount_canon = os.path.realpath(mount_dir) if mount_dir else proj_canon
        if clean_repo and mount_canon and mount_canon != proj_canon and _is_path_under(proj_canon, mount_canon):
            root = Path(mount_canon) / ".geminidock-tasks"
        else:
            root = project_dir / ".gemini-task"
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
                self._save_pool_unlocked(pool)
        with self._queue_cond:
            self._queue_cond.notify_all()

    def _save_task_state(self, rec: TaskRecord) -> None:
        try:
            tmp = rec.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(rec.to_state_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(rec.state_file)
        except OSError:
            pass

    def handle_rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "ping":
            return {"ok": True, "pid": os.getpid(), "serve_alive": self.ax.is_serve_alive()}

        if method == "health":
            code, chk = self.ax.call(["check"], priority=PRIORITY_URGENT, timeout_sec=15.0)
            with self._locked_pool() as pool:
                if self._reap_dead_leases_unlocked(pool):
                    self._save_pool_unlocked(pool)
                convs = pool.get("conversations", {})
                idle_cnt = sum(1 for e in convs.values() if isinstance(e, dict) and e.get("status") != "busy")
                busy_cnt = sum(1 for e in convs.values() if isinstance(e, dict) and e.get("status") == "busy")
                pool_sum = self._pool_summary(pool)
            active_detail = self._active_tasks_detail()
            active = [t["task_id"] for t in active_detail]
            cur_model: dict[str, Any] = {}
            if code == 0 and chk.get("ok") and not chk.get("screen_locked"):
                m_code, m_res = self.ax.call(["read-model"], priority=PRIORITY_URGENT, timeout_sec=5.0)
                if m_code == 0 and isinstance(m_res, dict) and m_res.get("model_readable"):
                    cur_model = {
                        "model_name": m_res.get("model_name") or "",
                        "model_tier": m_res.get("model_tier") or "",
                    }
            return {
                "ok": code == 0 and bool(chk.get("ok")),
                "code": code,
                "pid": os.getpid(),
                "helper_serve_alive": self.ax.is_serve_alive(),
                "gemini_running": bool(chk.get("gemini_running")),
                "trusted": bool(chk.get("trusted")),
                "screen_locked": bool(chk.get("screen_locked")),
                "connected_folders": chk.get("connected_folders") or [],
                "active_user_alias": chk.get("active_user_alias") or "",
                "machine_id": self.machine_id,
                "foreign_device": bool(chk.get("foreign_device", False)),
                "pool": {"total": len(convs), "idle": idle_cnt, "busy": busy_cnt},
                "pool_summary": pool_sum,
                "active_tasks": active,
                "active_tasks_detail": active_detail,
                "queued_tasks_detail": self._queued_tasks_detail(),
                "queued_count": len(self._queued_tasks_detail()),
                "queue_waiting": self.ax.waiting_count(),
                "ax_avg_ms": self.ax.avg_ms(),
                "current_model": cur_model,
                "error": chk.get("error"),
            }

        if method == "resolve_mount":
            target = str(params.get("dir") or "")
            if not target:
                return {"ok": False, "code": 2, "error": "dir is required"}
            code, res = self.ax.call(["resolve-mount", "--dir", target], priority=PRIORITY_URGENT, timeout_sec=15.0)
            return res

        if method == "read_model":
            code, res = self.ax.call(["read-model"], priority=PRIORITY_URGENT, timeout_sec=10.0)
            return res

        if method == "set_model":
            target_model = str(params.get("model") or "").strip()
            if not target_model:
                code, res = self.ax.call(["read-model"], priority=PRIORITY_URGENT, timeout_sec=10.0)
                return res
            code, res = self.ax.call(["set-model", "--model", target_model], priority=PRIORITY_DISPATCH, timeout_sec=20.0)
            return res

        if method == "pool_status":
            with self._locked_pool() as pool:
                if self._reap_dead_leases_unlocked(pool):
                    self._save_pool_unlocked(pool)
                pool_sum = self._pool_summary(pool)
                convs = pool.get("conversations", {})
            queued_detail = self._queued_tasks_detail()
            return {
                "ok": True,
                "machine_id": self.machine_id,
                "conversations": convs,
                "pool_summary": pool_sum,
                "active_tasks_detail": self._active_tasks_detail(),
                "queued_tasks_detail": queued_detail,
                "queued_count": len(queued_detail),
                "queue_waiting": self.ax.waiting_count(),
            }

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
                    with self._queue_cond:
                        self._queue_cond.notify_all()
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
                with self._queue_cond:
                    self._queue_cond.notify_all()
            return {"ok": released, "conv_id": cid}

        if method == "prepare_pool":
            target_dir = str(params.get("dir") or "")
            count = max(1, int(params.get("count") or 1))
            if not target_dir:
                return {"ok": False, "code": 2, "error": "dir is required"}
            created = []
            for _ in range(count):
                p_args = ["prepare-pool-slot", "--dir", target_dir]
                if self.machine_id:
                    p_args += ["--machine-id", self.machine_id]
                code, data = self.ax.call(p_args, priority=PRIORITY_POLL)
                if code != 0 or not data.get("ok"):
                    return {"ok": False, "code": code or 13, "created": created, "error": data.get("error") or "prepare-pool failed"}
                cid = str(data.get("conv_id") or "")
                mdir = os.path.realpath(str(data.get("mount_dir") or target_dir))
                slot_title = ""
                if cid:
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
                        self._save_pool_unlocked(pool)
                    if slot_title:
                        self.ax.call(["rename-conv", "--conv-id", cid, "--title", slot_title], priority=PRIORITY_POLL, timeout_sec=10.0)
                created.append({"conv_id": cid, "mount_dir": mdir, "machine_id": self.machine_id, "title": slot_title})
            with self._queue_cond:
                self._queue_cond.notify_all()
            return {"ok": True, "created": created, "machine_id": self.machine_id}

        if method == "submit_task":
            return self._submit_task(params)

        if method == "wait_task":
            task_id = str(params.get("task_id") or "")
            max_wait = max(0.05, min(300.0, float(params.get("max_wait_sec") or 45.0)))
            from_offset = max(0, int(params.get("from_offset") or 0))
            with self._tasks_lock:
                rec = self._tasks.get(task_id)
            if rec is None:
                return self._fallback_task_status(task_id, from_offset)
            deadline = time.monotonic() + max_wait
            with rec._cond:
                while len(rec._raw_text) <= from_offset and rec.status in ("running", "queued"):
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    rec._cond.wait(timeout=rem)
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
            steer_prompt = (
                f"停下手上的,改做:\n{msg}\n\n"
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
            with self._tasks_lock:
                rec = self._tasks.get(task_id)
            if rec is None:
                return {"ok": False, "code": 13, "error": f"task {task_id} not found"}
            rec.cancelled = True
            stopped_clean = False
            if rec.status == "queued" and not rec.conv_id:
                rec.finish("cancelled", "cancelled", 130, "cancelled", {"event": "cancelled", "exit_code": 130})
                self._save_task_state(rec)
                with self._queue_cond:
                    self._queue_cond.notify_all()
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
            with self._queue_cond:
                self._queue_cond.notify_all()
            return {"ok": True, "task_id": task_id, "conv_id": rec.conv_id, "status": "cancelled", "slot_clean": stopped_clean}

        if method == "task_status":
            task_id = str(params.get("task_id") or "")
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
        acquired = self._dispatch_lock.acquire(timeout=lock_timeout_sec)
        if not acquired:
            return False, True, 13, {"error": "geminidockd 派发锁忙", "pool_all_busy": True, "queue_reason": "dispatch_lock_busy"}
        try:
            if rec.cancelled:
                return False, False, 130, {"error": "cancelled"}
            if rec.serialize_repo_writes and rec.mode != "plan" and self._has_running_write_on_repo(rec.project_dir, exclude_task_id=rec.task_id):
                return False, True, 13, {"error": "同仓库已有写任务正在运行，排队等待串行执行", "pool_all_busy": True, "queue_reason": "same_repo_write_busy"}

            effective_mount = rec.base_effective_mount
            preferred_convs: list[str] = []
            excluded_convs: list[str] = []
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
                    if not preferred_convs and not rec.allow_folder_menu:
                        has_any_for_mount = any(
                            isinstance(e, dict)
                            and (not sanitize_machine_id(str(e.get("machine_id") or "")) or sanitize_machine_id(str(e.get("machine_id") or "")) == self.machine_id)
                            and (
                                os.path.realpath(e.get("mount_dir", "")) == effective_mount
                                or (e.get("mount_dir") and _is_path_under(str(rec.project_dir), str(e.get("mount_dir"))))
                            )
                            for e in pool.get("conversations", {}).values()
                        )
                        if has_any_for_mount:
                            return False, True, 13, {"error": "当前挂载槽位全部忙碌，已进入队列等待", "pool_all_busy": True, "queue_reason": "pool_busy"}

            prompt = self._build_prompt(rec.project_dir, effective_mount, rec.task_dir, followup=bool(rec.requested_conv_id))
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
                    if rec.requested_model:
                        h_args += ["--model", rec.requested_model]
                    if rec.strict_model:
                        h_args.append("--strict-model")
                    d_code, d_resp = self.ax.call(h_args, priority=PRIORITY_DISPATCH)
                    ok = (d_code == 0 and bool(d_resp.get("ok")) and bool(d_resp.get("continued")))
                    if ok:
                        break
                    err_txt = str(d_resp.get("error") or d_resp.get("message") or "")
                    if ("仍在进行中" in err_txt or "AXError -25202" in err_txt or "AXError -25204" in err_txt) and attempt < 3:
                        time.sleep(1.0 if "仍在进行中" in err_txt else 0.4)
                        continue
                    break
                used_cid = rec.requested_conv_id if ok else ""
            else:
                helper_args = [
                    "dispatch", "--dir", str(rec.project_dir), "--mount-dir", effective_mount,
                    "--prompt", prompt, "--skip-post-wait",
                ]
                if self.machine_id:
                    helper_args += ["--machine-id", self.machine_id]
                if rec.requested_model:
                    helper_args += ["--model", rec.requested_model]
                if rec.strict_model:
                    helper_args.append("--strict-model")
                for cid in preferred_convs:
                    helper_args += ["--preferred-conv", cid]
                for cid in excluded_convs:
                    helper_args += ["--exclude-conv", cid]
                if rec.allow_folder_menu:
                    helper_args.append("--allow-folder-menu")
                d_code, d_resp = self.ax.call(helper_args, priority=PRIORITY_DISPATCH)
                ok = (d_code == 0 and bool(d_resp.get("ok")))
                if not ok:
                    err_txt = str(d_resp.get("error") or "")
                    if ("AXError -25202" in err_txt or "AXError -25204" in err_txt):
                        time.sleep(0.4)
                        d_code, d_resp = self.ax.call(helper_args, priority=PRIORITY_DISPATCH)
                        ok = (d_code == 0 and bool(d_resp.get("ok")))
                used_cid = str(d_resp.get("conv_id") or "")
                if not ok and d_resp.get("pool_all_busy"):
                    return False, True, d_code, d_resp

            if ok and used_cid:
                actual_mount = os.path.realpath(str(d_resp.get("mount_dir") or effective_mount))
                now = time.time()
                with rec._cond:
                    rec.conv_id = used_cid
                    rec.mount_dir = actual_mount
                    rec.status = "running"
                    rec.app_state = "working"
                    rec.queue_reason = ""
                    rec.started_ts = now
                    rec.last_growth_ts = now
                    rec.deadline_ts = now + rec.timeout_min * 60.0
                    rec.max_deadline_ts = now + rec.timeout_min * 60.0 * 3.0
                    rec.model_tier = str(d_resp.get("model_tier") or "")
                    rec.model_name = str(d_resp.get("model_name") or "")
                    rec.model_switched = bool(d_resp.get("model_switched", False))
                    rec.model_warning = str(d_resp.get("model_warning") or "")
                    rec._cond.notify_all()
                with self._tasks_lock:
                    self._tasks[rec.task_id] = rec
                with self._locked_pool() as pool:
                    convs = pool.setdefault("conversations", {})
                    prev_turns = int((convs.get(used_cid) or {}).get("turns") or 0)
                    convs[used_cid] = {
                        "mount_dir": actual_mount,
                        "machine_id": self.machine_id,
                        "status": "busy",
                        "busy_pid": os.getpid(),
                        "task_id": rec.task_id,
                        "turns": prev_turns + 1,
                        "last_used_ts": now,
                        "last_done": False,
                        "last_outcome": "running",
                    }
                    self._save_pool_unlocked(pool)
                self._save_task_state(rec)
                rec.emit({"event": "dispatched", "liveness": "waiting_first_byte", "dispatch_sec": rec.dispatch_sec})
                t = threading.Thread(target=self._watch_task, args=(rec,), daemon=True)
                t.start()
                return True, False, 0, d_resp

            return False, False, d_code or 14, d_resp
        finally:
            self._dispatch_lock.release()

    def _dispatch_scheduler_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._queue_cond:
                self._queue_cond.wait(timeout=1.0)
            if self._stop_event.is_set():
                break
            with self._tasks_lock:
                queued = [r for r in self._tasks.values() if r.status == "queued" and not r.cancelled]
            if not queued:
                continue
            queued.sort(key=lambda r: (r.priority, r.queued_ts or r.started_ts, r.task_id))
            for rec in queued:
                if self._stop_event.is_set() or rec.cancelled or rec.status != "queued":
                    continue
                ok, should_retry, d_code, d_resp = self._try_dispatch_record(rec, lock_timeout_sec=2.0)
                if not ok and not should_retry:
                    err_msg = str(d_resp.get("error") or d_resp.get("message") or f"queued dispatch failed (code {d_code})")
                    if rec.finish("failed", "failed", d_code or 14, err_msg, {"event": "error", "status": "failed", "exit_code": d_code or 14, "error": err_msg}):
                        self._save_task_state(rec)
                elif not ok and should_retry:
                    rec.queue_reason = str(d_resp.get("queue_reason") or rec.queue_reason or "pool_busy")

    def _submit_task(self, params: dict[str, Any]) -> dict[str, Any]:
        t0 = time.time()
        self._ensure_poller_started()
        raw_dir = str(params.get("dir") or "")
        brief_text = str(params.get("brief_text") or "")
        conv_id = normalize_conv_id(str(params.get("conv_id") or ""))
        timeout_min = max(0.1, float(params.get("timeout") or 15.0))
        mode = str(params.get("mode") or "default").strip()
        clean_repo = bool(params.get("clean_repo", True))
        no_reserve = bool(params.get("no_reserve", False))
        allow_folder_menu = bool(params.get("allow_folder_menu", False))
        extra_constraints = str(params.get("extra_constraints") or "").strip()
        requested_model = detect_brief_model_request(brief_text, str(params.get("model") or ""), mode=mode)
        strict_model = bool(params.get("strict_model", False))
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

        rm_code, rm_data = self.ax.call(["resolve-mount", "--dir", str(project_dir)], priority=PRIORITY_URGENT, timeout_sec=15.0)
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
        if clean_repo and not conv_id and base_effective_mount == os.path.realpath(str(project_dir)):
            with self._locked_pool() as pool_peek:
                peeked_mount, _, _ = self._select_candidates(
                    pool_peek, str(project_dir), base_effective_mount, connected_folders
                )
                if peeked_mount:
                    initial_task_mount = os.path.realpath(peeked_mount)
        task_id, task_dir = self._create_task_dir(project_dir, initial_task_mount, clean_repo=clean_repo)
        brief_path = task_dir / "brief.md"
        result_path = task_dir / "result.md"
        header_lines: list[str] = []
        if mode == "plan":
            header_lines.append("【只读规划/审查模式】严禁修改、新建或删除任何项目源码/配置文件，仅允许读取分析并把结论写入本次 result.md。")
        if extra_constraints:
            header_lines.append(extra_constraints)
        full_brief = ("\n".join(header_lines) + "\n\n" + brief_text) if header_lines else brief_text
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
        rec.status = "pending"
        rec.app_state = "pending"
        rec.priority = priority
        rec.serialize_repo_writes = serialize_repo_writes
        rec.allow_folder_menu = allow_folder_menu
        rec.clean_repo = clean_repo
        rec.extra_constraints = extra_constraints
        rec.brief_text = brief_text
        rec.requested_model = requested_model
        rec.model_requested = requested_model
        rec.strict_model = strict_model
        rec.requested_conv_id = conv_id
        rec.connected_folders = connected_folders
        rec.base_effective_mount = base_effective_mount

        slot_deadline = t0 + wait_for_slot_sec
        d_code = 13
        d_resp: dict[str, Any] = {}
        while True:
            rem_lock = 5.0 if queue_if_busy else max(0.5, min(45.0, max(slot_deadline, t0 + 5.0) - time.time()))
            ok, should_retry, d_code, d_resp = self._try_dispatch_record(rec, lock_timeout_sec=rem_lock)
            if ok:
                rec.dispatch_sec = round(time.time() - t0, 2)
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
                    "machine_id": self.machine_id,
                }
            if should_retry and queue_if_busy:
                rec.status = "queued"
                rec.app_state = "queued"
                rec.queued_ts = time.time()
                rec.queue_reason = str(d_resp.get("queue_reason") or "pool_busy")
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
                    "machine_id": self.machine_id,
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
        alive_path = rec.task_dir / ".alive"
        if t_data.get("backup_skipped"):
            rec.backup_skipped_count += 1
            rec.emit({"event": "progress", "liveness": "streaming", "message": "backup_prompt_dismissed"})
        if t_data.get("tool_allowed"):
            rec.needs_att_since = None
            rec.last_growth_ts = now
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
            try:
                alive_path.write_text(f"{now:.3f}\n", encoding="utf-8")
            except OSError:
                pass
        else:
            if (now - rec.last_growth_ts) >= idle_continue_sec:
                if rec.no_progress_continues < MAX_CONTINUE_COUNT and rec.continue_count < MAX_TOTAL_CONTINUE_COUNT:
                    rel_task = os.path.relpath(os.path.realpath(str(rec.task_dir)), os.path.realpath(rec.mount_dir))
                    cont_prompt = (
                        f"继续按 {rel_task}/brief.md 做完剩下的项，"
                        f"接着往 {rel_task}/result.md 追加，全部做完最后一行写 DONE。"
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
                    if c_code == 0 and c_data.get("ok") and c_data.get("continued"):
                        rec.no_progress_continues += 1
                        rec.continue_count += 1
                        rec.last_growth_ts = time.time()
                        rec.emit({"event": "progress", "liveness": "streaming", "message": f"auto_continue ({rec.continue_count})"})
                else:
                    err_msg = f"conversation {rec.conv_id} stopped without DONE after {rec.no_progress_continues} continues"
                    self._release_lease(rec.conv_id, rec.task_id, False, "continue_exhausted", rec.no_reserve)
                    if rec.finish("failed", "failed", 16, err_msg, {"event": "error", "status": "failed", "exit_code": 16, "error": err_msg}):
                        self._save_task_state(rec)

    def _batch_poll_loop(self) -> None:
        while not self._stop_event.is_set():
            poll_tick_sec = max(0.2, float(os.environ.get("GEMINI_DOCK_POLL_TICK_SEC", DEFAULT_POLL_TICK_SEC)))
            idle_continue_sec = max(0.5, float(os.environ.get("GEMINI_DOCK_IDLE_CONTINUE_SEC", DEFAULT_IDLE_CONTINUE_SEC)))
            needs_att_limit = max(0.5, float(os.environ.get("GEMINI_APP_RUN_NEEDS_ATTENTION_SEC", DEFAULT_NEEDS_ATTENTION_SEC)))

            with self._tasks_lock:
                active = [r for r in self._tasks.values() if r.status == "running" and not r.cancelled and r.conv_id]

            if not active:
                self._stop_event.wait(timeout=min(poll_tick_sec, 0.5))
                continue

            now = time.time()
            did_batch = False
            if self.ax._batch_poll_supported:
                argv = ["batch-poll"]
                for r in active:
                    argv += ["--conv-id", r.conv_id]
                argv += ["--allow-tool-confirmation", "--dismiss-backup"]
                b_code, b_data = self.ax.call(argv, priority=PRIORITY_POLL, timeout_sec=25.0)
                if b_code == 0 and isinstance(b_data.get("batch_results"), dict):
                    did_batch = True
                    bmap = b_data["batch_results"]
                    for r in active:
                        item = bmap.get(r.conv_id)
                        if isinstance(item, dict) and item.get("conv_found"):
                            self._process_poll_result(r, item, now, idle_continue_sec, needs_att_limit)
                elif b_code == 2 or not isinstance(b_data.get("batch_results"), dict):
                    self.ax._batch_poll_supported = False

            if not did_batch:
                for r in active:
                    if r.status != "running" or r.cancelled:
                        continue
                    cmd_name = "poll-tick" if self.ax._poll_tick_supported else "conv-status"
                    argv = [cmd_name, "--conv-id", r.conv_id, "--allow-tool-confirmation"]
                    if cmd_name == "poll-tick":
                        argv.append("--dismiss-backup")
                    t_code, t_data = self.ax.call(argv, priority=PRIORITY_POLL, timeout_sec=20.0)
                    if t_code == 2 and cmd_name == "poll-tick":
                        self.ax._poll_tick_supported = False
                        t_code, t_data = self.ax.call(
                            ["conv-status", "--conv-id", r.conv_id, "--allow-tool-confirmation"],
                            priority=PRIORITY_POLL,
                            timeout_sec=20.0,
                        )
                    if t_code == 0 and t_data.get("ok") and t_data.get("conv_found"):
                        self._process_poll_result(r, t_data, time.time(), idle_continue_sec, needs_att_limit)

            self._stop_event.wait(timeout=poll_tick_sec)

    def _watch_task(self, rec: TaskRecord) -> None:
        poll_file_sec = max(0.1, float(os.environ.get("GEMINI_DOCK_POLL_FILE_SEC", DEFAULT_POLL_FILE_SEC)))
        emitted_text = ""

        try:
            while not self._stop_event.is_set() and not rec.cancelled and rec.status == "running":
                now = time.time()

                # 1. Incremental result.md tail
                if rec.result_path.is_file():
                    try:
                        txt = rec.result_path.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        txt = ""
                    if txt != rec._raw_text:
                        rec.last_growth_ts = now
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

                    done, _ = _check_result_done(rec.result_path)
                    if done:
                        time.sleep(0.25)
                        done2, _ = _check_result_done(rec.result_path)
                        if done2:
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
                                },
                            ):
                                self._save_task_state(rec)
                            return

                # 2. Timeout check (with auto-extend on recent growth)
                if now >= rec.deadline_ts:
                    if (now - rec.last_growth_ts) <= 600.0 and rec.deadline_ts < rec.max_deadline_ts - 1e-6:
                        rec.deadline_ts = min(rec.max_deadline_ts, rec.deadline_ts + 1800.0)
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
        if self._ping():
            return
        self.state_dir.mkdir(parents=True, exist_ok=True)
        start_lock = self.state_dir / "daemon.start.lock"
        with start_lock.open("a+", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                if self._ping():
                    return
                daemon_py = SCRIPT_DIR / "geminidockd.py"
                env = os.environ.copy()
                env["GEMINI_APP_RUN_STATE_DIR"] = str(self.state_dir)
                subprocess.Popen(
                    [sys.executable, str(daemon_py), "--state-dir", str(self.state_dir)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    env=env,
                )
                deadline = time.monotonic() + timeout_sec
                while time.monotonic() < deadline:
                    if self._ping():
                        return
                    time.sleep(0.08)
                raise RuntimeError(f"geminidockd failed to start on {self.sock_path}")
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def _ping(self) -> bool:
        if not self.sock_path.exists():
            return False
        try:
            res = self.call("ping", {}, timeout_sec=1.5, auto_start=False)
            return bool(res.get("ok"))
        except Exception:
            return False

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
