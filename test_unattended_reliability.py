#!/usr/bin/env python3
"""Linux 可跑的 v1.5.2 无人值守可靠性单测：不依赖 Swift / macOS GUI。"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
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


if __name__ == "__main__":
    unittest.main()
