#!/usr/bin/env python3
"""Linux 可跑的无人值守可靠性单测：不依赖 Swift / macOS GUI。"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

WORK_DIR = Path(__file__).resolve().parent
CLI_BIN = WORK_DIR / "gemini-app-run"


def load_cli(state_dir: Path):
    loader = importlib.machinery.SourceFileLoader("gemini_app_run_unattended", str(CLI_BIN))
    spec = importlib.util.spec_from_loader("gemini_app_run_unattended", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    mod.STATE_DIR = state_dir
    mod.TASKS_DIR = state_dir / "tasks"
    mod.LOCK_FILE = state_dir / "dispatch.lock"
    mod.LOCK_QUEUE_DIR = state_dir / "lock_queue"
    mod.LOCK_HOLD_LOG_FILE = state_dir / "lock_hold.jsonl"
    mod.POOL_FILE = state_dir / "conv_pool.json"
    mod.ensure_state_dirs()
    return mod


FAKE_HELPER = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
cmd = args[0] if args else ""
log_file = Path(os.environ["FAKE_HELPER_LOG"])

def arg_val(flag, default=""):
    if flag in args:
        i = args.index(flag)
        if i + 1 < len(args):
            return args[i + 1]
    return default

with log_file.open("a", encoding="utf-8") as f:
    f.write(json.dumps({"cmd": cmd, "args": args, "t": __import__("time").time()}, ensure_ascii=False) + "\n")

if cmd == "resolve-mount":
    target = os.path.realpath(arg_val("--dir"))
    print(json.dumps({
        "ok": True, "code": 0, "folder_mode": "exact",
        "mount_dir": target, "target_dir": target,
        "connected_folders": [target],
    }, ensure_ascii=False))
    sys.exit(0)

if cmd == "conv-status":
    print(json.dumps({
        "ok": True, "code": 0, "gemini_running": True,
        "conv_id": arg_val("--conv-id"), "conv_found": True,
        "in_progress": False, "needs_attention": False,
    }, ensure_ascii=False))
    sys.exit(0)

if cmd == "continue-conv":
    print(json.dumps({
        "ok": True, "code": 0, "continued": True,
        "conv_id": arg_val("--conv-id"),
        "mount_dir": arg_val("--mount-dir"),
    }, ensure_ascii=False))
    sys.exit(0)

if cmd == "dispatch":
    target = os.path.realpath(arg_val("--dir"))
    mount = arg_val("--mount-dir") or target
    allow_folder_menu = "--allow-folder-menu" in args
    preferred = [args[i + 1] for i in range(len(args) - 1) if args[i] == "--preferred-conv"]
    if os.environ.get("FAKE_SIMULATE_NEW_MENU") == "1" and not preferred:
        if not allow_folder_menu:
            print(json.dumps({
                "ok": False, "code": 13,
                "error": f"no free reusable session mounted on {mount}",
                "dispatch_mode": "reuse_failed",
                "pool_all_busy": False,
                "mount_dir": mount,
            }, ensure_ascii=False))
            sys.exit(13)
        empty_fails = int(os.environ.get("FAKE_NEW_MENU_EMPTY_FAILS", "0") or "0")
        if empty_fails > 0:
            cnt_f = log_file.with_suffix(".menu_empty_count")
            seen = int(cnt_f.read_text(encoding="utf-8").strip()) if cnt_f.exists() else 0
            if seen < empty_fails:
                cnt_f.write_text(str(seen + 1), encoding="utf-8")
                print(json.dumps({
                    "ok": False, "code": 13,
                    "error": f"目标目录 {mount} 已在 Gemini 授权列表中，但文件夹菜单为空（菜单未就绪）",
                    "folder_mode": "menu_empty",
                    "dispatch_mode": "new_menu",
                    "mount_dir": mount,
                }, ensure_ascii=False))
                sys.exit(13)
        conv_id = "sidebar.conversation.c_auto001"
        task_root = Path(target) / ".gemini-task"
        if task_root.is_dir():
            for sub in sorted(task_root.iterdir()):
                if sub.is_dir() and (sub / "brief.md").is_file() and not (sub / "result.md").exists():
                    (sub / "result.md").write_text("auto_slot\nDONE\n", encoding="utf-8")
        req_model = arg_val("--model")
        out = {
            "ok": True, "code": 0, "folder_mode": "parent",
            "mount_dir": mount, "target_dir": target,
            "conv_id": conv_id, "dispatch_mode": "new_menu",
            "foreground_sec": 0.0, "backup_skipped": False,
        }
        if req_model and os.environ.get("FAKE_NEW_MENU_OMIT_MODEL") != "1":
            out["model_tier"] = req_model
            out["model_readable"] = True
        print(json.dumps(out, ensure_ascii=False))
        sys.exit(0)
    print(json.dumps({"ok": False, "code": 2, "error": "dispatch needs FAKE_SIMULATE_NEW_MENU"}))
    sys.exit(2)

if cmd == "read-model":
    readable = os.environ.get("FAKE_MODEL_READABLE", "0") == "1"
    tier = os.environ.get("FAKE_MODEL_TIER", "")
    print(json.dumps({
        "ok": True, "code": 0,
        "model_readable": readable,
        "model_tier": tier,
        "message": "readable" if readable else "unreadable",
    }, ensure_ascii=False))
    sys.exit(0)

if cmd == "dismiss-backup-prompt":
    print(json.dumps({"ok": True, "code": 0, "backup_skipped": False}, ensure_ascii=False))
    sys.exit(0)

if cmd == "window-ready":
    print(json.dumps({"ok": True, "code": 0, "window_ready": True}, ensure_ascii=False))
    sys.exit(0)

print(json.dumps({"ok": False, "code": 2, "error": f"unknown {cmd}"}))
sys.exit(2)
'''


class TestUnattendedReliability(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="gapp-unattended-")
        self.root = Path(self.tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        self.mod = load_cli(self.state_dir)
        self.project = self.root / "sandbox1"
        self.project.mkdir()
        self.log_file = self.root / "helper.jsonl"
        self.fake_helper = self.root / "fake-helper"
        self.fake_helper.write_text(FAKE_HELPER, encoding="utf-8")
        self.fake_helper.chmod(0o755)
        self.brief = self.root / "follow.md"
        self.brief.write_text("继续补充测试\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_permission_prompt_matches_target_directory(self):
        ok, reason = self.mod.permission_prompt_matches_task(
            "Gemini 想要访问“sandbox1”的文件夹访问权限",
            str(self.project),
        )
        self.assertTrue(ok, reason)
        self.assertIn("sandbox1", reason)

        ok_path, reason_path = self.mod.permission_prompt_matches_task(
            f'Allow access to "{self.project}"?',
            str(self.project),
        )
        self.assertTrue(ok_path, reason_path)

        refused, refuse_reason = self.mod.permission_prompt_matches_task(
            "Gemini 想要访问“other-project”的文件夹访问权限",
            str(self.project),
        )
        self.assertFalse(refused, refuse_reason)
        self.assertTrue(
            refuse_reason.startswith("dialog_mentions_other_dir")
            or refuse_reason == "folder_prompt_missing_target_dir",
            refuse_reason,
        )

    def test_auto_approve_opt_out_and_authorized_tool_context(self):
        denied = self.mod.decide_auto_approve(
            "Gemini 想要访问“sandbox1”的文件夹访问权限",
            str(self.project),
            enabled=False,
        )
        self.assertFalse(denied["approved"])
        self.assertEqual(denied["reason"], "opt_out")

        tool_ok = self.mod.decide_auto_approve(
            "要运行 “Start Process” 吗？",
            str(self.project),
            authorized_context=True,
            enabled=True,
        )
        self.assertTrue(tool_ok["approved"], tool_ok)
        self.assertEqual(tool_ok["kind"], "tool")

        tool_no_ctx = self.mod.decide_auto_approve(
            "要运行 “Start Process” 吗？",
            str(self.project),
            authorized_context=False,
            enabled=True,
        )
        self.assertFalse(tool_no_ctx["approved"])

        unrelated = self.mod.decide_auto_approve(
            "是否删除此对话？",
            str(self.project),
            authorized_context=True,
            enabled=True,
        )
        self.assertFalse(unrelated["approved"])

        old = os.environ.get("GEMINIDOCK_AUTO_APPROVE")
        os.environ["GEMINIDOCK_AUTO_APPROVE"] = "0"
        try:
            self.assertFalse(self.mod.auto_approve_enabled())
            env_denied = self.mod.decide_auto_approve(
                "Gemini 想要访问“sandbox1”的文件夹访问权限",
                str(self.project),
            )
            self.assertEqual(env_denied["reason"], "opt_out")
        finally:
            if old is None:
                os.environ.pop("GEMINIDOCK_AUTO_APPROVE", None)
            else:
                os.environ["GEMINIDOCK_AUTO_APPROVE"] = old

    def test_followup_slot_reuse_conflict_detection(self):
        cid = "sidebar.conversation.c_reuse001"
        old_task = "20261230-old"
        new_task = "20261230-new"
        tasks = self.state_dir / "tasks"
        tasks.mkdir(exist_ok=True)
        (tasks / f"{old_task}.json").write_text(json.dumps({
            "task_id": old_task,
            "conv_id": cid,
            "started_ts": time.time() - 30,
            "status": "done",
            "dir": str(self.project),
        }), encoding="utf-8")
        (tasks / f"{new_task}.json").write_text(json.dumps({
            "task_id": new_task,
            "conv_id": cid,
            "started_ts": time.time() - 5,
            "status": "done",
            "dir": str(self.project),
        }), encoding="utf-8")
        pool = {
            "conversations": {
                cid: {
                    "mount_dir": str(self.project),
                    "status": "idle",
                    "busy_pid": 0,
                    "task_id": "",
                    "last_task_id": new_task,
                    "turns": 2,
                    "last_done": True,
                }
            }
        }
        reused, msg, info = self.mod.followup_slot_reuse_conflict(cid, old_task, pool)
        self.assertTrue(reused, info)
        self.assertIn(new_task, msg)
        self.assertIn("重新 dispatch", msg)

        ok, empty, _ = self.mod.followup_slot_reuse_conflict(cid, new_task, pool)
        self.assertFalse(ok, empty)

        env = dict(os.environ)
        env["GEMINI_APP_RUN_STATE_DIR"] = str(self.state_dir)
        env["GEMINI_APP_RUN_HELPER_BIN"] = str(self.fake_helper)
        env["FAKE_HELPER_LOG"] = str(self.log_file)
        env["GEMINI_APP_STATUS_AX_SKIP_SEC"] = "0"
        (self.state_dir / "conv_pool.json").write_text(json.dumps(pool), encoding="utf-8")
        proc = subprocess.run(
            [
                str(CLI_BIN), "--dir", str(self.project), "--brief", str(self.brief),
                "--conv-id", cid, "--task-id", old_task, "--timeout", "0.2", "--poll", "0.2",
            ],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 18, (proc.stdout, proc.stderr))
        self.assertIn("已被更新的任务", proc.stderr)
        self.assertIn(new_task, proc.stderr)

    def test_active_file_ax_skip_logic(self):
        task_dir = self.project / ".gemini-task" / "t-active"
        task_dir.mkdir(parents=True)
        brief = task_dir / "brief.md"
        brief.write_text("brief\n", encoding="utf-8")
        result = task_dir / "result.md"
        state = {
            "status": "running",
            "result_path": str(result),
            "task_id": "t-active",
        }
        self.assertFalse(self.mod.should_skip_ax_for_status(state), "仅有 brief.md 时不应跳过 AX")

        result.write_text("working\n", encoding="utf-8")
        self.assertTrue(self.mod.is_task_locally_active(task_dir, result, window_sec=90))
        self.assertTrue(self.mod.should_skip_ax_for_status(state))

        stale = time.time() - 120
        os.utime(result, (stale, stale))
        alive = task_dir / ".alive"
        alive.write_text("alive\n", encoding="utf-8")
        self.assertFalse(
            self.mod.is_task_locally_active(task_dir, result, window_sec=90, now=time.time()),
            "轮询进程刷新的 .alive 不能单独让 status 跳过 AX",
        )
        self.assertFalse(self.mod.should_skip_ax_for_status(state, now=time.time()))

        result.write_text("working again\nDONE\n", encoding="utf-8")
        self.assertFalse(self.mod.should_skip_ax_for_status(state), "已完成任务不应再按 running 跳过 AX")

        env = dict(os.environ)
        env["GEMINI_APP_RUN_STATE_DIR"] = str(self.state_dir)
        env["GEMINI_APP_RUN_HELPER_BIN"] = str(self.fake_helper)
        env["FAKE_HELPER_LOG"] = str(self.log_file)
        env["GEMINI_APP_STATUS_AX_SKIP_SEC"] = "90"
        tasks = self.state_dir / "tasks"
        tasks.mkdir(exist_ok=True)
        live_result = task_dir / "result.md"
        live_result.write_text("still writing\n", encoding="utf-8")
        (tasks / "t-active.json").write_text(json.dumps({
            "task_id": "t-active",
            "pid": os.getpid(),
            "status": "running",
            "dir": str(self.project),
            "result_path": str(live_result),
            "started_ts": time.time(),
            "timeout_min": 15,
        }), encoding="utf-8")
        proc = subprocess.run(
            [str(CLI_BIN), "status", "--task-id", "t-active", "--json"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        payload = json.loads(proc.stdout)
        self.assertTrue(payload.get("bypass_ax"), payload)
        helper_cmds = []
        if self.log_file.exists():
            helper_cmds = [json.loads(line)["cmd"] for line in self.log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertNotIn("conv-status", helper_cmds)

    def test_auto_slot_fallback_creates_session_when_pool_empty(self):
        env = dict(os.environ)
        env["GEMINI_APP_RUN_STATE_DIR"] = str(self.state_dir)
        env["GEMINI_APP_RUN_HELPER_BIN"] = str(self.fake_helper)
        env["FAKE_HELPER_LOG"] = str(self.log_file)
        env["FAKE_SIMULATE_NEW_MENU"] = "1"
        env["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.project)])
        env.pop("GEMINIDOCK_AUTO_SLOT", None)
        env["GEMINIDOCK_AUTO_SLOT_RETRY_WAIT_SEC"] = "0"
        env["GEMINIDOCK_UI_SETTLE_AFTER_SIBLING_SEC"] = "0"
        proc = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.project), "--brief", str(self.brief), "--timeout", "0.3", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assertIn("自动建槽", proc.stderr)
        logs = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        dispatches = [r for r in logs if r["cmd"] == "dispatch"]
        self.assertGreaterEqual(len(dispatches), 2, dispatches)
        self.assertNotIn("--allow-folder-menu", dispatches[0]["args"])
        self.assertIn("--allow-folder-menu", dispatches[-1]["args"])

    def test_auto_slot_opt_out_keeps_exit_13(self):
        env = dict(os.environ)
        env["GEMINI_APP_RUN_STATE_DIR"] = str(self.state_dir)
        env["GEMINI_APP_RUN_HELPER_BIN"] = str(self.fake_helper)
        env["FAKE_HELPER_LOG"] = str(self.log_file)
        env["FAKE_SIMULATE_NEW_MENU"] = "1"
        env["GEMINIDOCK_AUTO_SLOT"] = "0"
        env["GEMINIDOCK_AUTO_SLOT_RETRY_WAIT_SEC"] = "0"
        env["GEMINIDOCK_UI_SETTLE_AFTER_SIBLING_SEC"] = "0"
        proc = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.project), "--brief", str(self.brief), "--timeout", "0.3", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 13, (proc.stdout, proc.stderr))
        self.assertIn("GEMINIDOCK_AUTO_SLOT=0", proc.stderr)
        self.assertIn("prepare-pool", proc.stderr)
        logs = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        dispatches = [r for r in logs if r["cmd"] == "dispatch"]
        self.assertEqual(len(dispatches), 1, dispatches)
        self.assertNotIn("--allow-folder-menu", dispatches[0]["args"])

    def test_unconnected_dir_error_names_connect_folder_and_setup_roots(self):
        msg = self.mod.unconnected_dir_error(self.project, 0)
        self.assertIn("geminidock connect-folder --dir", msg)
        self.assertIn("geminidock setup-roots", msg)
        self.assertIn(str(self.project), msg)
        self.assertTrue(self.mod.is_no_free_reusable_session(13, {
            "dispatch_mode": "reuse_failed",
            "error": f"no free reusable session mounted on {self.project}",
        }))
        self.assertFalse(self.mod.is_no_free_reusable_session(13, {"pool_all_busy": True, "error": "busy"}))
        self.assertTrue(self.mod.is_unready_folder_menu_failure(13, {
            "folder_mode": "menu_empty",
            "error": "目标目录已授权，但文件夹菜单为空",
        }))
        self.assertTrue(self.mod.is_auto_slot_retryable_failure(13, {
            "dispatch_mode": "new_menu",
            "folder_mode": "menu_empty",
            "error": "文件夹菜单为空",
        }))
        self.assertFalse(self.mod.is_unready_folder_menu_failure(13, {
            "folder_mode": "menu_mismatch",
            "error": "当前文件夹菜单未出现匹配项",
        }))

    def _auto_slot_env(self, extra=None):
        env = dict(os.environ)
        env["GEMINI_APP_RUN_STATE_DIR"] = str(self.state_dir)
        env["GEMINI_APP_RUN_HELPER_BIN"] = str(self.fake_helper)
        env["FAKE_HELPER_LOG"] = str(self.log_file)
        env["FAKE_SIMULATE_NEW_MENU"] = "1"
        env["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.project)])
        env["GEMINIDOCK_AUTO_SLOT_RETRY_WAIT_SEC"] = "0"
        env["GEMINIDOCK_UI_SETTLE_AFTER_SIBLING_SEC"] = "0"
        env.pop("GEMINIDOCK_AUTO_SLOT", None)
        if extra:
            env.update(extra)
        return env

    def test_auto_slot_retries_empty_folder_menu_then_succeeds(self):
        env = self._auto_slot_env({"FAKE_NEW_MENU_EMPTY_FAILS": "1"})
        proc = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.project), "--brief", str(self.brief), "--timeout", "0.3", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assertIn("文件夹菜单尚未就绪", proc.stderr)
        logs = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        dispatches = [r for r in logs if r["cmd"] == "dispatch"]
        self.assertGreaterEqual(len(dispatches), 3, dispatches)
        self.assertNotIn("--allow-folder-menu", dispatches[0]["args"])
        self.assertIn("--allow-folder-menu", dispatches[1]["args"])
        self.assertIn("--allow-folder-menu", dispatches[2]["args"])

    def test_auto_slot_empty_menu_exhausts_retries_with_exit_13(self):
        env = self._auto_slot_env({"FAKE_NEW_MENU_EMPTY_FAILS": "9"})
        proc = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.project), "--brief", str(self.brief), "--timeout", "0.3", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 13, (proc.stdout, proc.stderr))
        self.assertIn("文件夹菜单为空", proc.stderr)
        logs = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        folder_menu_dispatches = [
            r for r in logs if r["cmd"] == "dispatch" and "--allow-folder-menu" in r["args"]
        ]
        self.assertEqual(len(folder_menu_dispatches), 2, folder_menu_dispatches)

    def test_concurrent_auto_slot_serializes_and_recovers_from_empty_menu(self):
        env = self._auto_slot_env({"FAKE_NEW_MENU_EMPTY_FAILS": "1"})
        procs = [
            subprocess.Popen(
                [str(CLI_BIN), "--dir", str(self.project), "--brief", str(self.brief), "--timeout", "0.4", "--poll", "0.2"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for _ in range(2)
        ]
        results = []
        try:
            for pr in procs:
                out, err = pr.communicate(timeout=20)
                results.append((pr.returncode, out, err))
        finally:
            for pr in procs:
                if pr.poll() is None:
                    pr.kill()
        self.assertTrue(all(rc == 0 for rc, _o, _e in results), results)
        logs = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        dispatches = [r for r in logs if r["cmd"] == "dispatch"]
        self.assertGreaterEqual(len(dispatches), 3, dispatches)
        hold_path = self.state_dir / "lock_hold.jsonl"
        self.assertTrue(hold_path.is_file(), "并发派发应写入 lock_hold.jsonl")
        holds = [json.loads(line) for line in hold_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        dispatch_holds = [h for h in holds if h.get("action") == "dispatch"]
        self.assertGreaterEqual(len(dispatch_holds), 2, dispatch_holds)

    def test_sibling_ui_settle_detects_foreign_dispatch_hold(self):
        hold_path = self.state_dir / "lock_hold.jsonl"
        now = time.time()
        hold_path.write_text(json.dumps({
            "ts": now - 0.2,
            "pid": os.getpid() + 99999,
            "action": "dispatch",
            "priority": 1,
            "wait_sec": 0.0,
            "hold_sec": 1.5,
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        self.assertTrue(self.mod.recent_foreign_ui_lock_hold(now_ts=now, within_sec=3.0, my_pid=os.getpid()))
        old_settle = os.environ.get("GEMINIDOCK_UI_SETTLE_AFTER_SIBLING_SEC")
        os.environ.pop("GEMINIDOCK_UI_SETTLE_AFTER_SIBLING_SEC", None)
        slept = []
        try:
            waited = self.mod.maybe_settle_ui_after_sibling(sleep_fn=lambda sec: slept.append(sec))
        finally:
            if old_settle is None:
                os.environ.pop("GEMINIDOCK_UI_SETTLE_AFTER_SIBLING_SEC", None)
            else:
                os.environ["GEMINIDOCK_UI_SETTLE_AFTER_SIBLING_SEC"] = old_settle
        self.assertGreater(waited, 0.0)
        self.assertEqual(slept, [self.mod.UI_SETTLE_AFTER_SIBLING_SEC])

        hold_path.write_text(json.dumps({
            "ts": now - 30.0,
            "pid": os.getpid() + 99999,
            "action": "dispatch",
            "priority": 1,
            "wait_sec": 0.0,
            "hold_sec": 1.5,
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        self.assertFalse(self.mod.recent_foreign_ui_lock_hold(now_ts=now, within_sec=3.0, my_pid=os.getpid()))

    def test_new_menu_dispatch_falls_back_to_read_model_when_helper_omits_tier(self):
        env = self._auto_slot_env({
            "FAKE_NEW_MENU_OMIT_MODEL": "1",
            "FAKE_MODEL_READABLE": "1",
            "FAKE_MODEL_TIER": "Neon",
        })
        proc = subprocess.run(
            [
                str(CLI_BIN), "--dir", str(self.project), "--brief", str(self.brief),
                "--model", "Neon", "--timeout", "0.3", "--poll", "0.2",
            ],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        st = json.loads(next((self.state_dir / "tasks").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(st.get("requested_model_tier"), "Neon", st)
        self.assertEqual(st.get("model_tier"), "Neon", st)
        self.assertTrue(st.get("model_readable"), st)
        logs = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertTrue(any(r["cmd"] == "read-model" for r in logs), logs)

    def test_ax_helper_retries_unready_folder_menu_and_reads_model_on_new_menu(self):
        src = (WORK_DIR / "ax_helper.swift").read_text(encoding="utf-8")
        self.assertIn("folderMenuLooksPopulated", src)
        self.assertIn("kFolderMenuOpenMaxAttempts", src)
        self.assertIn("connectFolderViaMenuOnce", src)
        self.assertIn("readCurrentModelNameWithRetry", src)
        new_menu_idx = src.index('dispatchMode = "new_menu"')
        new_menu_block = src[new_menu_idx:src.index("} else {", new_menu_idx)]
        self.assertIn("selectModelIfNeeded", new_menu_block)
        self.assertIn("model_tier:", new_menu_block)
        self.assertIn("model_readable:", new_menu_block)
        self.assertIn("仅有 performAction", src)

    def test_dismiss_backup_lock_throttling(self):
        old = os.environ.get("GEMINIDOCK_DISMISS_BACKUP_COOLDOWN_SEC")
        os.environ["GEMINIDOCK_DISMISS_BACKUP_COOLDOWN_SEC"] = "20"
        try:
            self.mod.DISMISS_BACKUP_STATE_FILE = self.state_dir / "dismiss_backup.json"
            due, reason = self.mod.should_attempt_dismiss_backup(now_ts=1000.0)
            self.assertTrue(due, reason)
            self.mod.mark_dismiss_backup_checked(skipped=False, now_ts=1000.0)
            due2, reason2 = self.mod.should_attempt_dismiss_backup(now_ts=1005.0)
            self.assertFalse(due2)
            self.assertEqual(reason2, "cooldown")
            due_banner, reason_banner = self.mod.should_attempt_dismiss_backup(now_ts=1005.0, banner_detected=True)
            self.assertTrue(due_banner, reason_banner)
            due3, _ = self.mod.should_attempt_dismiss_backup(now_ts=1021.0)
            self.assertTrue(due3)
        finally:
            if old is None:
                os.environ.pop("GEMINIDOCK_DISMISS_BACKUP_COOLDOWN_SEC", None)
            else:
                os.environ["GEMINIDOCK_DISMISS_BACKUP_COOLDOWN_SEC"] = old

        helper_calls = {"n": 0}

        def fake_helper(args, timeout_sec=None):
            helper_calls["n"] += 1
            return 0, {"ok": True, "backup_skipped": False}

        self.mod.run_helper_json = fake_helper
        os.environ["GEMINIDOCK_DISMISS_BACKUP_COOLDOWN_SEC"] = "30"
        try:
            self.mod.mark_dismiss_backup_checked(skipped=False, now_ts=time.time())
            skipped, info = self.mod.try_dismiss_backup_prompt_nonblocking()
            self.assertFalse(skipped)
            self.assertTrue(info.get("throttled"), info)
            self.assertEqual(helper_calls["n"], 0)
        finally:
            if old is None:
                os.environ.pop("GEMINIDOCK_DISMISS_BACKUP_COOLDOWN_SEC", None)
            else:
                os.environ["GEMINIDOCK_DISMISS_BACKUP_COOLDOWN_SEC"] = old

    def test_pool_read_source_skips_restart_and_pool_status_avoids_high_lock(self):
        src = CLI_BIN.read_text(encoding="utf-8")
        pool_read_idx = src.index('fair_lock("pool-read"')
        dispatch_idx = src.index('fair_lock("dispatch"', pool_read_idx)
        pool_read_block = src[pool_read_idx:dispatch_idx]
        self.assertNotIn("maybe_auto_restart_gemini_app_locked", pool_read_block)
        status_idx = src.index("def cmd_pool_status")
        status_block = src[status_idx:src.index("def cmd_pool_free")]
        self.assertNotIn("LOCK_PRIORITY_HIGH", status_block)
        self.assertNotIn("fair_lock(", status_block)

    def test_preventive_restart_readiness_retry_logic(self):
        probes = {"n": 0}
        restores = {"n": 0}
        sleeps = []

        def probe():
            probes["n"] += 1
            if probes["n"] < 3:
                return False, {"error": "主窗口未就绪", "window_unavailable_reason": "no_window"}
            return True, {"window_ready": True}

        def restore():
            restores["n"] += 1

        ok, reason, diag = self.mod.wait_for_restart_window_ready(
            probe_fn=probe,
            restore_visibility_fn=restore,
            timeout_sec=8.0,
            sleep_fn=lambda sec: sleeps.append(sec),
            monotonic_fn=lambda: 0.0 if not sleeps else min(8.0, sum(sleeps)),
            pids_fn=lambda: [(123, 10.0)],
        )
        self.assertTrue(ok, (reason, diag))
        self.assertGreaterEqual(probes["n"], 3)
        self.assertGreaterEqual(restores["n"], 1)
        self.assertTrue(sleeps)
        self.assertGreater(self.mod.next_restart_backoff_sec(3), self.mod.next_restart_backoff_sec(0))

        fail_probes = {"n": 0}

        def always_fail():
            fail_probes["n"] += 1
            return False, {"error": "主窗口未就绪", "window_unavailable_reason": "no_window"}

        clock = {"t": 0.0}

        def mono():
            return clock["t"]

        def sleeper(sec):
            clock["t"] += sec

        ok2, reason2, diag2 = self.mod.wait_for_restart_window_ready(
            probe_fn=always_fail,
            restore_visibility_fn=lambda: None,
            timeout_sec=1.2,
            sleep_fn=sleeper,
            monotonic_fn=mono,
            pids_fn=lambda: [(123, 10.0)],
        )
        self.assertFalse(ok2)
        self.assertEqual(reason2, "window_not_ready")
        self.assertGreaterEqual(diag2.get("attempts", 0), 1)
        self.assertIn("window_unavailable_reason", diag2)

    def test_exit17_confirmation_prompt_matching_and_button_labels(self):
        ok, reason = self.mod.permission_prompt_matches_task(
            "Gemini wants to access sandbox1 folder",
            str(self.project),
        )
        self.assertTrue(ok, reason)

        zh_ok, zh_reason = self.mod.permission_prompt_matches_task(
            "Gemini 想要访问 sandbox1 的文件夹访问权限",
            str(self.project),
        )
        self.assertTrue(zh_ok, zh_reason)

        self.assertTrue(self.mod.is_allow_confirmation_button_label("Allow Access"))
        self.assertTrue(self.mod.is_allow_confirmation_button_label("允许一次"))
        self.assertTrue(self.mod.is_allow_confirmation_button_label("允许，键盘快捷键为 Return"))
        self.assertFalse(self.mod.is_allow_confirmation_button_label("Allow always"))
        self.assertFalse(self.mod.is_allow_confirmation_button_label("始终允许"))
        self.assertFalse(self.mod.is_allow_confirmation_button_label("Always Allow"))
        self.assertFalse(self.mod.is_allow_confirmation_button_label("拒绝"))

        self.assertTrue(self.mod.is_tool_confirmation_prompt("是否允许运行 “Start Process” 吗？"))
        self.assertTrue(self.mod.is_tool_confirmation_prompt('Allow Gemini to run "Start Process"?'))

        approved = self.mod.decide_auto_approve(
            "Gemini wants to access sandbox1 folder",
            str(self.project),
            enabled=True,
        )
        self.assertTrue(approved["approved"], approved)

        skipped = self.mod.decide_auto_approve(
            "是否删除此对话？",
            str(self.project),
            authorized_context=True,
            enabled=True,
        )
        self.assertFalse(skipped["approved"])
        self.assertTrue(skipped["reason"])

        log_line = (
            f"确认弹窗 decision={'approved' if approved['approved'] else 'skipped'} "
            f"reason={approved['reason']} dir={self.project}"
        )
        self.assertIn("decision=approved", log_line)
        self.assertIn("reason=", log_line)


HELPER_SRC = WORK_DIR / "ax_helper.swift"


def _strip_swift_comments(src: str) -> str:
    """去掉 Swift 行注释与块注释，保留字符串内容，便于静态解析调用点。"""
    out = []
    i = 0
    n = len(src)
    while i < n:
        if src.startswith('"""', i):
            j = src.find('"""', i + 3)
            if j < 0:
                out.append(src[i:])
                break
            out.append(src[i : j + 3])
            i = j + 3
            continue
        if src[i] == "#":
            hashes = 0
            while i + hashes < n and src[i + hashes] == "#":
                hashes += 1
            if i + hashes < n and src[i + hashes] == '"':
                end_tok = '"' + ("#" * hashes)
                j = src.find(end_tok, i + hashes + 1)
                if j < 0:
                    out.append(src[i:])
                    break
                out.append(src[i : j + len(end_tok)])
                i = j + len(end_tok)
                continue
        if src[i] == '"':
            j = i + 1
            while j < n:
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == '"':
                    j += 1
                    break
                j += 1
            out.append(src[i:j])
            i = j
            continue
        if src.startswith("//", i):
            while i < n and src[i] != "\n":
                i += 1
            continue
        if src.startswith("/*", i):
            j = src.find("*/", i + 2)
            chunk = src[i:] if j < 0 else src[i : j + 2]
            out.append("\n" * chunk.count("\n"))
            i = n if j < 0 else j + 2
            continue
        out.append(src[i])
        i += 1
    return "".join(out)


def parse_json_result_fields(src: str) -> list:
    """从 ax_helper.swift 解析 struct JSONResult 的存储字段声明顺序。"""
    code = _strip_swift_comments(src)
    match = re.search(r"struct\s+JSONResult\b[^{]*\{", code)
    if not match:
        raise AssertionError("ax_helper.swift 缺少 struct JSONResult")
    start = match.end()
    depth = 1
    i = start
    while i < len(code) and depth:
        if code[i] == "{":
            depth += 1
        elif code[i] == "}":
            depth -= 1
        i += 1
    body = code[start : i - 1]
    fields = []
    for line in body.splitlines():
        field = re.match(r"\s*(?:var|let)\s+([A-Za-z_][A-Za-z0-9_]*)\s*:", line)
        if not field:
            continue
        # 跳过计算属性：`var foo: T {`
        if "{" in line.split(":", 1)[-1]:
            continue
        fields.append(field.group(1))
    if not fields:
        raise AssertionError("未能从 struct JSONResult 解析到任何字段")
    return fields


def _scan_swift_string_end(src: str, i: int) -> int:
    n = len(src)
    if src.startswith('"""', i):
        j = src.find('"""', i + 3)
        return n if j < 0 else j + 3
    if src[i] == "#":
        hashes = 0
        while i + hashes < n and src[i + hashes] == "#":
            hashes += 1
        if i + hashes < n and src[i + hashes] == '"':
            end_tok = '"' + ("#" * hashes)
            j = src.find(end_tok, i + hashes + 1)
            return n if j < 0 else j + len(end_tok)
    if src[i] == '"':
        j = i + 1
        while j < n:
            if src[j] == "\\":
                j += 2
                continue
            if src[j] == '"':
                return j + 1
            j += 1
        return n
    return i


def iter_json_result_calls(src: str):
    """产出 (1-based 行号, 调用参数文本) 。"""
    code = _strip_swift_comments(src)
    token = "JSONResult("
    i = 0
    n = len(code)
    while i < n:
        if code[i] in '"#' or code.startswith('"""', i):
            nxt = _scan_swift_string_end(code, i)
            if nxt > i:
                i = nxt
                continue
        if code.startswith(token, i) and not (i > 0 and (code[i - 1].isalnum() or code[i - 1] == "_")):
            k = i + len(token)
            depth = 1
            while k < n and depth:
                if code[k] in '"#' or code.startswith('"""', k):
                    nxt = _scan_swift_string_end(code, k)
                    if nxt > k:
                        k = nxt
                        continue
                if code[k] == "(":
                    depth += 1
                elif code[k] == ")":
                    depth -= 1
                k += 1
            inner = code[i + len(token) : k - 1]
            line = code[:i].count("\n") + 1
            yield line, inner
            i = k
            continue
        i += 1


def split_call_args(inner: str) -> list:
    args = []
    buf = []
    depth_paren = 0
    depth_brack = 0
    depth_brace = 0
    i = 0
    n = len(inner)
    while i < n:
        if inner[i] in '"#' or inner.startswith('"""', i):
            nxt = _scan_swift_string_end(inner, i)
            if nxt > i:
                buf.append(inner[i:nxt])
                i = nxt
                continue
        c = inner[i]
        if c == "(":
            depth_paren += 1
        elif c == ")":
            depth_paren -= 1
        elif c == "[":
            depth_brack += 1
        elif c == "]":
            depth_brack -= 1
        elif c == "{":
            depth_brace += 1
        elif c == "}":
            depth_brace -= 1
        elif c == "," and depth_paren == 0 and depth_brack == 0 and depth_brace == 0:
            arg = "".join(buf).strip()
            if arg:
                args.append(arg)
            buf = []
            i += 1
            continue
        buf.append(c)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        args.append(tail)
    return args


def json_result_call_labels(inner: str) -> list:
    labels = []
    for arg in split_call_args(inner):
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:", arg)
        if not match:
            raise AssertionError(f"JSONResult 参数缺少标签: {arg[:80]!r}")
        labels.append(match.group(1))
    return labels


class TestJSONResultMemberwiseOrder(unittest.TestCase):
    """Linux 可跑：Swift 6.4 要求 JSONResult 成员初始化参数严格按字段声明顺序。"""

    def test_every_json_result_call_follows_struct_field_order(self):
        src = HELPER_SRC.read_text(encoding="utf-8")
        fields = parse_json_result_fields(src)
        order = {name: idx for idx, name in enumerate(fields)}
        self.assertIn("window_title", order)
        self.assertIn("gemini_running", order)
        self.assertLess(order["window_title"], order["gemini_running"])
        self.assertIn("window_ready", order)
        self.assertIn("screen_locked", order)
        self.assertLess(order["window_ready"], order["screen_locked"])

        calls = list(iter_json_result_calls(src))
        self.assertGreaterEqual(len(calls), 1, "ax_helper.swift 中未找到 JSONResult(...) 调用")

        problems = []
        for line, inner in calls:
            try:
                labels = json_result_call_labels(inner)
            except AssertionError as exc:
                problems.append(f"L{line}: {exc}")
                continue
            unknown = [lb for lb in labels if lb not in order]
            if unknown:
                problems.append(f"L{line}: 未知参数标签 {unknown}")
                continue
            if len(labels) != len(set(labels)):
                problems.append(f"L{line}: 重复参数标签 {labels}")
                continue
            last = -1
            for lb in labels:
                idx = order[lb]
                if idx <= last:
                    problems.append(
                        f"L{line}: 参数 '{lb}' 必须位于声明顺序中更靠后的字段之后；实际顺序 {labels}"
                    )
                    break
                last = idx
        self.assertEqual(problems, [], "JSONResult(...) 参数顺序不符合 struct 字段声明顺序:\n" + "\n".join(problems))


if __name__ == "__main__":
    unittest.main()
