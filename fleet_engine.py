#!/usr/bin/env python3
"""
fleet_engine.py: Multi-lane DAG fleet orchestrator, disjoint write_scope engine,
APFS Copy-on-Write workspace isolation, and host-side verification runner
for GeminiDock v3.0.0 (Clavue-ACP Parity).
Zero third-party dependencies (Python 3.9+).
"""

from __future__ import annotations

import datetime
import fnmatch
import json
import os
import platform
import re
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any


def _sanitize_slug(raw: str, max_len: int = 40) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (raw or "").strip()).strip("-._")
    return (cleaned or "lane")[:max_len]


def normalize_scope_entry(raw: str) -> str:
    s = (raw or "").strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    s = s.lstrip("/")
    while s.endswith("/**") or s.endswith("/*"):
        if s.endswith("/**"):
            s = s[:-3]
        elif s.endswith("/*"):
            s = s[:-2]
    s = s.rstrip("/")
    return s


def normalize_write_scope(scope: Any) -> list[str]:
    if not scope:
        return []
    if isinstance(scope, str):
        items = [x.strip() for x in scope.split(",") if x.strip()]
    elif isinstance(scope, (list, tuple, set)):
        items = [str(x).strip() for x in scope if str(x).strip()]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        norm = normalize_scope_entry(it)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def scope_matches_path(rel_path: str, scope_entry: str) -> bool:
    rp = normalize_scope_entry(rel_path)
    sc = normalize_scope_entry(scope_entry)
    if not rp or not sc:
        return False
    if rp == sc or rp.startswith(sc + "/"):
        return True
    return fnmatch.fnmatch(rp, sc)


def write_scopes_conflict(scope_a: list[str], scope_b: list[str]) -> bool:
    """Return True if two write_scopes may overlap (empty scope = whole-repo = conflicts)."""
    if not scope_a or not scope_b:
        return True
    for a in scope_a:
        for b in scope_b:
            if a == b or a.startswith(b + "/") or b.startswith(a + "/"):
                return True
            if scope_matches_path(a, b) or scope_matches_path(b, a):
                return True
    return False


def audit_write_scope(changed_files: list[str], write_scope: list[str]) -> list[str]:
    """Return sorted changed_files outside write_scope (ignoring handoff dirs)."""
    if not write_scope:
        return []
    violations: list[str] = []
    for raw_p in changed_files or []:
        p = normalize_scope_entry(str(raw_p))
        if not p:
            continue
        if (
            p.startswith(".gemini-task/")
            or p == ".gemini-task"
            or p.startswith(".geminidock-tasks/")
            or p == ".geminidock-tasks"
            or p.startswith(".geminidock-workspaces/")
            or p == ".geminidock-workspaces"
        ):
            continue
        if not any(scope_matches_path(p, sc) for sc in write_scope):
            violations.append(p)
    return sorted(set(violations))


def _semver_key(name: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", name)
    return tuple(int(n) for n in nums) if nums else (0,)


def build_host_verify_env() -> dict[str, str]:
    env = os.environ.copy()
    home = Path.home()
    candidates: list[str] = []

    nvm_dir = home / ".nvm" / "versions" / "node"
    if nvm_dir.is_dir():
        versions = sorted(
            [d for d in nvm_dir.iterdir() if d.is_dir() and (d / "bin").is_dir()],
            key=lambda p: _semver_key(p.name),
            reverse=True,
        )
        for v in versions:
            candidates.append(str(v / "bin"))

    for rel in (
        home / ".volta" / "bin",
        home / ".fnm" / "current" / "bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
        home / "go" / "bin",
        home / ".cargo" / "bin",
        home / ".local" / "bin",
        Path("/usr/bin"),
        Path("/bin"),
        Path("/usr/sbin"),
        Path("/sbin"),
    ):
        if rel.is_dir():
            candidates.append(str(rel))

    cur = [p for p in env.get("PATH", "").split(":") if p]
    merged: list[str] = []
    seen: set[str] = set()
    for p in candidates + cur:
        if p not in seen:
            seen.add(p)
            merged.append(p)
    env["PATH"] = ":".join(merged)
    return env


def run_host_verify(cwd: Path, verify_cmd: str, timeout_sec: float = 180.0) -> dict[str, Any]:
    cmd = (verify_cmd or "").strip()
    if not cmd:
        return {"ok": True, "exit_code": 0, "output_tail": "", "duration_sec": 0.0}
    shell_bin = "/bin/zsh" if Path("/bin/zsh").exists() else "/bin/bash"
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            [shell_bin, "-c", cmd],
            cwd=str(cwd),
            env=build_host_verify_env(),
            capture_output=True,
            text=True,
            timeout=max(1.0, float(timeout_sec)),
        )
        elapsed = round(time.monotonic() - t0, 2)
        combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "output_tail": combined[-4000:],
            "duration_sec": elapsed,
        }
    except subprocess.TimeoutExpired as exc:
        elapsed = round(time.monotonic() - t0, 2)
        out_s = (exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""))
        err_s = (exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or ""))
        combined = (out_s + "\n" + err_s + f"\nverify_cmd timed out after {timeout_sec:.0f}s").strip()
        return {
            "ok": False,
            "exit_code": 124,
            "output_tail": combined[-4000:],
            "duration_sec": elapsed,
        }
    except Exception as exc:
        return {
            "ok": False,
            "exit_code": 1,
            "output_tail": str(exc)[-4000:],
            "duration_sec": round(time.monotonic() - t0, 2),
        }


def _snapshot_dir_meta(root: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    skip_dirs = {".git", ".gemini-task", ".geminidock-tasks", ".geminidock-workspaces", "node_modules"}
    if not root.is_dir():
        return snap
    for r, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        rp = Path(r)
        for fn in files:
            fp = rp / fn
            try:
                st = fp.lstat()
                rel = str(fp.relative_to(root)).replace("\\", "/")
                snap[rel] = (st.st_mtime_ns, st.st_size)
            except OSError:
                pass
    return snap


def _diff_dir_meta(root: Path, before: dict[str, tuple[int, int]]) -> list[str]:
    after = _snapshot_dir_meta(root)
    changed = [p for p, meta in after.items() if before.get(p) != meta]
    changed.extend(p for p in before if p not in after)
    return sorted(set(changed))


def create_cow_workspace(repo_dir: Path, mount_dir: Path, fleet_id: str, lane_id: str) -> tuple[Path, str]:
    """Create an APFS CoW clone of repo_dir under mount_dir/.geminidock-workspaces/."""
    mount_canon = Path(os.path.realpath(str(mount_dir)))
    repo_canon = Path(os.path.realpath(str(repo_dir)))
    lane_dir = mount_canon / ".geminidock-workspaces" / _sanitize_slug(fleet_id) / _sanitize_slug(lane_id)
    if lane_dir.exists():
        shutil.rmtree(lane_dir, ignore_errors=True)
    lane_dir.mkdir(parents=True, exist_ok=True)

    skip_names = {".geminidock-tasks", ".geminidock-workspaces", ".gemini-task"}
    backend = "apfs_cow" if platform.system() == "Darwin" else "copy"
    for entry in repo_canon.iterdir():
        if entry.name in skip_names:
            continue
        dst = lane_dir / entry.name
        if backend == "apfs_cow":
            p = subprocess.run(["cp", "-cR", str(entry), str(dst)], capture_output=True, text=True)
            if p.returncode == 0:
                continue
            backend = "copy"
        if entry.is_symlink():
            os.symlink(os.readlink(entry), dst)
        elif entry.is_dir():
            shutil.copytree(entry, dst, symlinks=True)
        else:
            shutil.copy2(entry, dst)
    return lane_dir, backend


def land_cow_workspace(
    lane_dir: Path,
    repo_dir: Path,
    write_scope: list[str],
    changed_files: list[str],
) -> tuple[list[str], list[str]]:
    """Copy in-scope changed_files from lane_dir back to repo_dir; skip out-of-scope edits."""
    landed: list[str] = []
    violations: list[str] = []
    for raw_rel in changed_files or []:
        rel = normalize_scope_entry(str(raw_rel))
        if not rel:
            continue
        if (
            rel.startswith(".gemini-task/")
            or rel.startswith(".geminidock-tasks/")
            or rel.startswith(".geminidock-workspaces/")
        ):
            continue
        if write_scope and audit_write_scope([rel], write_scope):
            violations.append(rel)
            continue
        src = lane_dir / rel
        dst = repo_dir / rel
        if src.is_symlink():
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists() or dst.is_symlink():
                dst.unlink()
            os.symlink(os.readlink(src), dst)
            landed.append(rel)
        elif src.is_dir():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
            landed.append(rel)
        elif src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            landed.append(rel)
        elif dst.exists() or dst.is_symlink():
            if dst.is_dir() and not dst.is_symlink():
                shutil.rmtree(dst, ignore_errors=True)
            else:
                dst.unlink()
            landed.append(rel)
    return sorted(set(landed)), sorted(set(violations))


def cleanup_cow_workspace(lane_dir: Path) -> None:
    try:
        shutil.rmtree(lane_dir, ignore_errors=True)
        parent = lane_dir.parent
        if parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        pass


def normalize_and_validate_fleet(spec: dict[str, Any]) -> tuple[dict[str, int], list[dict[str, Any]]]:
    if not isinstance(spec, dict):
        raise ValueError("fleet spec must be a JSON object")
    repo_dir = str(spec.get("repo_dir") or spec.get("repoDir") or spec.get("dir") or "").strip()
    if not repo_dir:
        raise ValueError("fleet spec requires dir / repo_dir")
    isolation = str(spec.get("isolation") or "shared").strip().lower()
    if isolation not in ("shared", "cow"):
        raise ValueError(f"unsupported isolation {isolation!r} (want shared|cow)")
    raw_lanes = spec.get("lanes")
    if not isinstance(raw_lanes, list) or not raw_lanes:
        raise ValueError("fleet spec requires non-empty lanes list")

    default_model = str(spec.get("model") or "").strip()
    default_timeout = float(spec.get("timeout_min") or spec.get("timeout") or 15.0)
    default_repair = max(0, min(5, int(spec.get("max_repair_turns") if spec.get("max_repair_turns") is not None else 2)))

    lanes: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for idx, raw in enumerate(raw_lanes):
        if not isinstance(raw, dict):
            raise ValueError(f"lane[{idx}] must be an object")
        lid = str(raw.get("id") or f"lane-{idx + 1}").strip()
        if not lid or lid in by_id:
            raise ValueError(f"duplicate or empty lane id: {lid!r}")
        prompt = str(raw.get("prompt") or raw.get("brief_text") or "").strip()
        if not prompt:
            raise ValueError(f"lane {lid!r} requires prompt or brief_text")
        read_only = bool(raw.get("read_only") if raw.get("read_only") is not None else raw.get("readOnly", False))
        if str(raw.get("mode") or "").strip() == "plan":
            read_only = True
        wscope = normalize_write_scope(raw.get("write_scope") if raw.get("write_scope") is not None else raw.get("writeScope"))
        vcmd = str(raw.get("verify_cmd") or raw.get("verifyCmd") or "").strip()
        deps = [str(d).strip() for d in (raw.get("depends_on") if raw.get("depends_on") is not None else (raw.get("dependsOn") or [])) if str(d).strip()]
        explicit_wave = int(raw.get("wave") or 0)
        lane_norm = {
            "id": lid,
            "prompt": prompt,
            "read_only": read_only,
            "write_scope": wscope,
            "verify_cmd": vcmd,
            "max_repair_turns": max(0, min(5, int(raw.get("max_repair_turns") if raw.get("max_repair_turns") is not None else (raw.get("maxRepairTurns") if raw.get("maxRepairTurns") is not None else default_repair)))),
            "depends_on": deps,
            "explicit_wave": explicit_wave,
            "model": str(raw.get("model") or default_model).strip(),
            "task_type": str(raw.get("task_type") or raw.get("taskType") or ("plan" if read_only else "implement")).strip(),
            "timeout_min": max(0.1, float(raw.get("timeout_min") or raw.get("timeout") or default_timeout)),
        }
        lanes.append(lane_norm)
        by_id[lid] = lane_norm

    for lane in lanes:
        for dep in lane["depends_on"]:
            if dep not in by_id:
                raise ValueError(f"lane {lane['id']!r} depends on unknown lane {dep!r}")
            if dep == lane["id"]:
                raise ValueError(f"lane {lane['id']!r} cannot depend on itself")

    waves: dict[str, int] = {}
    visiting: set[str] = set()

    def compute_wave(lid: str) -> int:
        if lid in waves:
            return waves[lid]
        if lid in visiting:
            raise ValueError(f"cycle detected in lane dependencies involving {lid!r}")
        visiting.add(lid)
        lane = by_id[lid]
        dep_max = max((compute_wave(d) for d in lane["depends_on"]), default=0)
        visiting.remove(lid)
        w = max(1, lane["explicit_wave"], dep_max + 1 if lane["depends_on"] else 1)
        waves[lid] = w
        return w

    for lane in lanes:
        compute_wave(lane["id"])

    if isolation == "shared":
        by_wave: dict[int, list[dict[str, Any]]] = {}
        for lane in lanes:
            if not lane["read_only"]:
                by_wave.setdefault(waves[lane["id"]], []).append(lane)
        for w, wlanes in by_wave.items():
            for i in range(len(wlanes)):
                for j in range(i + 1, len(wlanes)):
                    la, lb = wlanes[i], wlanes[j]
                    if write_scopes_conflict(la["write_scope"], lb["write_scope"]):
                        raise ValueError(
                            f"shared isolation wave {w} write_scope conflict between {la['id']!r} ({la['write_scope']}) "
                            f"and {lb['id']!r} ({lb['write_scope']}); specify disjoint write_scope or use isolation='cow'"
                        )
    return waves, lanes


class FleetRecord:
    def __init__(
        self,
        fleet_id: str,
        repo_dir: Path,
        mount_dir: str,
        isolation: str,
        max_concurrency: int,
        waves: dict[str, int],
        lanes: list[dict[str, Any]],
        state_file: Path,
        post_verify_cmd: str = "",
    ):
        self.fleet_id = fleet_id
        self.repo_dir = repo_dir
        self.mount_dir = mount_dir
        self.isolation = isolation
        self.max_concurrency = max_concurrency
        self.waves = waves
        self.lanes = lanes
        self.state_file = state_file
        self.post_verify_cmd = post_verify_cmd

        self.started_ts = time.time()
        self.finished_ts = 0.0
        self.status = "running"
        self.cancelled = False
        self.peak_concurrency = 0
        self.active_lane_tasks: dict[str, str] = {}
        self.lane_reports: dict[str, dict[str, Any]] = {}
        self.post_verify_ok: bool | None = None
        self.post_verify_exit_code: int | None = None
        self.post_verify_output_tail: str = ""
        self._cond = threading.Condition()

    def to_report_dict(self) -> dict[str, Any]:
        done = self.status in ("done", "failed", "cancelled")
        ordered = [self.lane_reports[l["id"]] for l in self.lanes if l["id"] in self.lane_reports]
        passed = sum(1 for r in ordered if r.get("status") in ("passed", "repaired"))
        failed = sum(1 for r in ordered if r.get("status") not in ("passed", "repaired", "skipped", "running", "pending"))
        wall_sec = round((self.finished_ts or time.time()) - self.started_ts, 2)
        verify_passed = (self.post_verify_ok is not False)
        all_passed = bool(done and not self.cancelled and len(ordered) == len(self.lanes) and passed == len(self.lanes) and verify_passed)
        summary_lines = [
            f"Fleet {self.fleet_id}: status={self.status}, passed={passed}/{len(self.lanes)}, wall={wall_sec}s, peak_conc={self.peak_concurrency}"
        ]
        for r in ordered:
            summary_lines.append(
                f"- [{r.get('status')}] {r.get('id')} (wave {r.get('wave')}, {r.get('elapsed_sec', 0)}s, model={r.get('model_name') or '-'}, files={len(r.get('changed_files') or [])})"
            )
        return {
            "ok": True,
            "fleet_id": self.fleet_id,
            "task_id": self.fleet_id,
            "status": self.status,
            "done": done,
            "repo_dir": str(self.repo_dir),
            "mount_dir": self.mount_dir,
            "isolation": self.isolation,
            "total": len(self.lanes),
            "passed": passed,
            "failed": failed,
            "all_passed": all_passed,
            "wall_sec": wall_sec,
            "peak_concurrency": self.peak_concurrency,
            "post_verify_ok": self.post_verify_ok,
            "post_verify_exit_code": self.post_verify_exit_code,
            "post_verify_output_tail": self.post_verify_output_tail,
            "lanes": ordered,
            "result": "\n".join(summary_lines),
        }


class FleetOrchestrator:
    def __init__(self, daemon: Any):
        self.daemon = daemon
        self._lock = threading.Lock()
        self._fleets: dict[str, FleetRecord] = {}
        self._land_lock = threading.Lock()

    def _save_fleet(self, rec: FleetRecord) -> None:
        try:
            tmp = rec.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(rec.to_report_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(rec.state_file)
        except OSError:
            pass

    def start_fleet(self, spec: dict[str, Any]) -> dict[str, Any]:
        try:
            waves, lanes = normalize_and_validate_fleet(spec)
        except ValueError as exc:
            return {"ok": False, "code": 2, "error": str(exc)}

        raw_dir = str(spec.get("repo_dir") or spec.get("repoDir") or spec.get("dir") or "")
        repo_dir = Path(raw_dir).expanduser().resolve()
        if not repo_dir.is_dir():
            return {"ok": False, "code": 2, "error": f"project directory does not exist: {repo_dir}"}

        rm_code, rm_data = self.daemon._resolve_mount_cached(str(repo_dir))
        mount_mode = rm_data.get("folder_mode", "unconnected") if rm_code == 0 and rm_data.get("ok") else "unconnected"
        if mount_mode == "unconnected":
            return {
                "ok": False,
                "code": 13,
                "error": f"目标目录 {repo_dir} 不在任何已连接父目录内，请先运行 `geminidock connect-folder --dir {repo_dir.parent}`。",
            }
        mount_dir = os.path.realpath(rm_data.get("mount_dir") or str(repo_dir))
        isolation = str(spec.get("isolation") or "shared").strip().lower()
        max_conc = max(1, min(16, int(spec.get("max_concurrency") or spec.get("maxConcurrency") or 6)))

        post_verify_cmd = str(spec.get("post_verify_cmd") or spec.get("verify_cmd") or spec.get("verifyCmd") or "").strip()
        fleet_id = f"fleet_{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        state_file = self.daemon.tasks_dir / f"{fleet_id}-fleet.json"
        rec = FleetRecord(
            fleet_id=fleet_id,
            repo_dir=repo_dir,
            mount_dir=mount_dir,
            isolation=isolation,
            max_concurrency=max_conc,
            waves=waves,
            lanes=lanes,
            state_file=state_file,
            post_verify_cmd=post_verify_cmd,
        )
        with self._lock:
            self._fleets[fleet_id] = rec
        self._save_fleet(rec)

        t = threading.Thread(target=self._run_fleet_coord, args=(rec,), daemon=True)
        t.start()

        return {
            "ok": True,
            "fleet_id": fleet_id,
            "task_id": fleet_id,
            "status": "running",
            "repo_dir": str(repo_dir),
            "mount_dir": mount_dir,
            "isolation": isolation,
            "total_lanes": len(lanes),
            "waves": max(waves.values()) if waves else 1,
            "lanes": [{"id": l["id"], "wave": waves[l["id"]], "read_only": l["read_only"], "write_scope": l["write_scope"]} for l in lanes],
            "auto_push_notification": False,
            "wait_command": f"geminidock wait {fleet_id} --all --timeout 1800",
            "next_action_required": (
                f"MCP submit(lanes=...) 不会自动推送完成通知！严禁现在直接结束回合干等。"
                f"请立即用后台终端命令运行 `geminidock wait {fleet_id} --all --timeout 1800`"
                f"（完成后宿主会自动唤醒并带回完整结果），"
                f"或在无终端宿主中循环调用 MCP `wait(task_id='{fleet_id}', wait_mode='until_done', max_wait_sec=45)` 直至 `done=true`。"
            ),
        }

    def _run_lane(self, rec: FleetRecord, lane: dict[str, Any], wave: int, cur_conc_lock: threading.Lock, active_counter: list[int]) -> dict[str, Any]:
        lid = lane["id"]
        t0 = time.monotonic()
        with rec._cond:
            for dep in lane["depends_on"]:
                dr = rec.lane_reports.get(dep) or {}
                if dr.get("status") not in ("passed", "repaired"):
                    return {
                        "id": lid,
                        "wave": wave,
                        "status": "skipped",
                        "elapsed_sec": 0.0,
                        "error": f"dependency {dep!r} did not pass (status={dr.get('status')})",
                    }
            if rec.cancelled:
                return {"id": lid, "wave": wave, "status": "skipped", "elapsed_sec": 0.0, "error": "fleet cancelled"}

        with cur_conc_lock:
            active_counter[0] += 1
            if active_counter[0] > rec.peak_concurrency:
                rec.peak_concurrency = active_counter[0]

        cow_dir: Path | None = None
        cow_before: dict[str, tuple[int, int]] | None = None
        try:
            lane_dir = rec.repo_dir
            if rec.isolation == "cow" and not lane["read_only"]:
                cow_dir, _backend = create_cow_workspace(rec.repo_dir, Path(rec.mount_dir), rec.fleet_id, lid)
                cow_before = _snapshot_dir_meta(cow_dir)
                lane_dir = cow_dir

            sub_params: dict[str, Any] = {
                "dir": str(lane_dir),
                "brief_text": lane["prompt"],
                "mode": "plan" if lane["read_only"] else "default",
                "task_type": lane["task_type"],
                "timeout": lane["timeout_min"],
                "no_reserve": True,
                "clean_repo": True,
                "queue_if_busy": True,
                "serialize_repo_writes": (rec.isolation == "shared"),
                "write_scope": lane["write_scope"],
                "verify_cmd": lane["verify_cmd"],
                "max_repair_turns": lane["max_repair_turns"],
                "auto_prepare": True,
                "auto_scale": True,
            }
            if lane["model"]:
                sub_params["model"] = lane["model"]

            sub = self.daemon._submit_task(sub_params)
            if not sub.get("ok"):
                return {
                    "id": lid,
                    "wave": wave,
                    "status": "error",
                    "elapsed_sec": round(time.monotonic() - t0, 2),
                    "error": sub.get("error") or "lane submit failed",
                }
            tid = str(sub["task_id"])
            with rec._cond:
                rec.active_lane_tasks[lid] = tid

            w_res: dict[str, Any] = {}
            while not rec.cancelled:
                w_res = self.daemon.handle_rpc("wait_task", {"task_id": tid, "wait_mode": "until_done", "max_wait_sec": 30.0})
                if w_res.get("done"):
                    break
            if rec.cancelled and not w_res.get("done"):
                self.daemon.handle_rpc("cancel_task", {"task_id": tid})
                return {
                    "id": lid,
                    "wave": wave,
                    "status": "error",
                    "task_id": tid,
                    "elapsed_sec": round(time.monotonic() - t0, 2),
                    "error": "fleet cancelled",
                }

            changed_files = list(w_res.get("changed_files") or [])
            scope_violations = list(w_res.get("scope_violations") or [])
            if cow_dir is not None and not changed_files and cow_before is not None:
                changed_files = _diff_dir_meta(cow_dir, cow_before)
            if cow_dir is not None and changed_files and w_res.get("status") == "done" and not scope_violations and (w_res.get("verify_ok") is not False):
                with self._land_lock:
                    landed, cow_viols = land_cow_workspace(cow_dir, rec.repo_dir, lane["write_scope"], changed_files)
                changed_files = landed
                if cow_viols:
                    scope_violations = cow_viols

            raw_status = str(w_res.get("status") or "")
            lane_status = str(w_res.get("lane_status") or "")
            if scope_violations:
                final_status = "scope_violation"
            elif raw_status == "timeout":
                final_status = "timed_out"
            elif raw_status != "done":
                final_status = "error"
            elif lane_status in ("passed", "repaired", "verify_failed", "scope_violation"):
                final_status = lane_status
            elif w_res.get("verify_ok") is False:
                final_status = "verify_failed"
            elif int(w_res.get("repair_turns") or 0) > 0:
                final_status = "repaired"
            else:
                final_status = "passed"

            return {
                "id": lid,
                "wave": wave,
                "status": final_status,
                "task_id": tid,
                "conv_id": w_res.get("conv_id") or sub.get("conv_id") or "",
                "model_name": w_res.get("model_name") or sub.get("model_name") or "",
                "elapsed_sec": round(time.monotonic() - t0, 2),
                "repair_turns": int(w_res.get("repair_turns") or 0),
                "changed_files": changed_files,
                "scope_violations": scope_violations,
                "verify_exit_code": w_res.get("verify_exit_code"),
                "verify_output_tail": w_res.get("verify_output_tail") or "",
                "result_path": w_res.get("result_path") or sub.get("result_path") or "",
                "result_preview": str(w_res.get("result") or "")[:400],
                "error": w_res.get("error") or "",
            }
        finally:
            if cow_dir is not None:
                cleanup_cow_workspace(cow_dir)
            with cur_conc_lock:
                active_counter[0] = max(0, active_counter[0] - 1)
            with rec._cond:
                rec.active_lane_tasks.pop(lid, None)

    def _run_fleet_coord(self, rec: FleetRecord) -> None:
        max_wave = max(rec.waves.values()) if rec.waves else 1
        cur_conc_lock = threading.Lock()
        active_counter = [0]
        try:
            for w in range(1, max_wave + 1):
                if rec.cancelled:
                    break
                wlanes = [l for l in rec.lanes if rec.waves[l["id"]] == w]
                if not wlanes:
                    continue
                with ThreadPoolExecutor(max_workers=min(rec.max_concurrency, len(wlanes))) as pool:
                    futs = {pool.submit(self._run_lane, rec, lane, w, cur_conc_lock, active_counter): lane for lane in wlanes}
                    for fut, lane in futs.items():
                        try:
                            rep = fut.result()
                        except Exception as exc:
                            rep = {"id": lane["id"], "wave": w, "status": "error", "elapsed_sec": 0.0, "error": str(exc)}
                        with rec._cond:
                            rec.lane_reports[lane["id"]] = rep
                            self._save_fleet(rec)
                            rec._cond.notify_all()
            all_lanes_ok = (not rec.cancelled) and all((rec.lane_reports.get(l["id"]) or {}).get("status") in ("passed", "repaired") for l in rec.lanes)
            if all_lanes_ok and rec.post_verify_cmd:
                pv = run_host_verify(rec.repo_dir, rec.post_verify_cmd)
                rec.post_verify_ok = bool(pv.get("ok"))
                rec.post_verify_exit_code = int(pv.get("exit_code") or 0)
                rec.post_verify_output_tail = str(pv.get("output_tail") or "")
            with rec._cond:
                if rec.cancelled:
                    rec.status = "cancelled"
                else:
                    all_ok = all((rec.lane_reports.get(l["id"]) or {}).get("status") in ("passed", "repaired") for l in rec.lanes) and (rec.post_verify_ok is not False)
                    rec.status = "done" if all_ok else "failed"
                rec.finished_ts = time.time()
                self._save_fleet(rec)
                rec._cond.notify_all()
        except Exception:
            with rec._cond:
                rec.status = "failed"
                rec.finished_ts = time.time()
                self._save_fleet(rec)
                rec._cond.notify_all()
        finally:
            with self.daemon._any_done_cond:
                self.daemon._any_done_cond.notify_all()

    def wait_fleet(self, fleet_id: str, max_wait_sec: float = 45.0) -> dict[str, Any]:
        with self._lock:
            rec = self._fleets.get(fleet_id)
        if rec is None:
            return self.fleet_status(fleet_id)
        deadline = time.monotonic() + max(0.05, min(300.0, float(max_wait_sec)))
        with rec._cond:
            while rec.status == "running":
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                rec._cond.wait(timeout=rem)
            return rec.to_report_dict()

    def fleet_status(self, fleet_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._fleets.get(fleet_id)
        if rec is not None:
            with rec._cond:
                return rec.to_report_dict()
        sf = self.daemon.tasks_dir / f"{fleet_id}-fleet.json"
        if sf.is_file():
            try:
                return json.loads(sf.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {"ok": False, "code": 2, "error": f"fleet {fleet_id} not found"}

    def cancel_fleet(self, fleet_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._fleets.get(fleet_id)
        if rec is None:
            return {"ok": False, "code": 2, "error": f"fleet {fleet_id} not found"}
        with rec._cond:
            rec.cancelled = True
            tids = list(rec.active_lane_tasks.values())
            rec._cond.notify_all()
        for tid in tids:
            try:
                self.daemon.handle_rpc("cancel_task", {"task_id": tid})
            except Exception:
                pass
        return {"ok": True, "fleet_id": fleet_id, "cancelled_tasks": tids}
