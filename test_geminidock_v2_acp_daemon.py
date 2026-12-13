#!/usr/bin/env python3
"""
Unit & integration tests for GeminiDock v2:
- gemini-app-run: ancestor mount fallback, soft-reserve fallback, release-slot, --task-root mount
- geminidockd.py: Unix socket RPC, incremental result.md streaming, wait_task, steer_task, cancel_task
- acp_server.py: ACP v1 handshake, _clavue/health, session/new, multi-turn session/prompt, steer/cancel/close
- mcp_server.py v2: concurrent async submit, immediate non-blocking status, bounded wait
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

WORK_DIR = Path(__file__).resolve().parent
CLI_BIN = WORK_DIR / "gemini-app-run"
DAEMON_BIN = WORK_DIR / "geminidockd.py"
ACP_BIN = WORK_DIR / "acp_server.py"
MCP_BIN = WORK_DIR / "mcp_server.py"

FAKE_HELPER_V2 = r'''#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path

args = sys.argv[1:]
cmd = args[0] if args else ""
log_file = Path(os.environ["FAKE_HELPER_LOG"])
connected = json.loads(os.environ.get("FAKE_CONNECTED_FOLDERS", "[]"))

def canon(p):
    return os.path.realpath(os.path.expanduser(p))

def best_root(target):
    tc = canon(target)
    best = ""
    for r in connected:
        rc = canon(r)
        if rc in ("/", "/Users", "/tmp", "/private/tmp"):
            continue
        if tc == rc or tc.startswith(rc + "/"):
            if len(rc) > len(best):
                best = rc
    return best

def arg_val(flag, default=""):
    if flag in args:
        i = args.index(flag)
        if i + 1 < len(args):
            return args[i + 1]
    return default

def log(rec):
    with log_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")

if cmd == "check":
    print(json.dumps({
        "ok": True,
        "code": 0,
        "trusted": True,
        "gemini_running": True,
        "gemini_installed": True,
        "connected_folders": [canon(c) for c in connected],
        "active_user_alias": "user1",
    }))
    sys.exit(0)

if cmd == "resolve-mount":
    target = canon(arg_val("--dir"))
    best = best_root(target)
    mode = "exact" if best == target and best else ("parent" if best else "unconnected")
    print(json.dumps({
        "ok": True,
        "code": 0,
        "folder_mode": mode,
        "mount_dir": best,
        "target_dir": target,
        "connected_folders": [canon(c) for c in connected],
    }))
    sys.exit(0)

if cmd in ("dispatch", "continue-conv"):
    prompt = arg_val("--prompt")
    mount_dir = canon(arg_val("--mount-dir") or arg_val("--dir"))
    pref = [args[i + 1] for i in range(len(args) - 1) if args[i] == "--preferred-conv"]
    cid = arg_val("--conv-id") or (pref[0] if pref else "sidebar.conversation.c_v2_default")
    skip_post_wait = "--skip-post-wait" in args
    log({"cmd": cmd, "conv_id": cid, "mount_dir": mount_dir, "prompt": prompt, "skip_post_wait": skip_post_wait})
    m = re.search(r"((?:\.geminidock-tasks|\.gemini-task)/[^\s/]+)", prompt)
    if m:
        res_path = Path(mount_dir) / m.group(1) / "result.md"
        if os.environ.get("FAKE_STREAM_SLOW") == "1" and cmd == "dispatch":
            res_path.write_text("Line 1\n", encoding="utf-8")
        elif os.environ.get("FAKE_HOLD_DISPATCH") == "1" and cmd == "dispatch":
            res_path.write_text("Working...\n", encoding="utf-8")
        else:
            tag = "Turn 2" if "追问" in prompt else "Turn 1"
            res_path.write_text(f"Result {tag}\nDONE\n", encoding="utf-8")
    if cmd == "dispatch":
        print(json.dumps({"ok": True, "code": 0, "conv_id": cid, "mount_dir": mount_dir, "dispatch_mode": "reuse"}))
    else:
        print(json.dumps({"ok": True, "code": 0, "conv_id": cid, "mount_dir": mount_dir, "continued": True}))
    sys.exit(0)

if cmd == "conv-status":
    cid = arg_val("--conv-id")
    busy = os.environ.get("FAKE_HOLD_DISPATCH") == "1"
    print(json.dumps({"ok": True, "code": 0, "conv_id": cid, "conv_found": True, "in_progress": busy, "needs_attention": False}))
    sys.exit(0)

if cmd == "poll-tick":
    cid = arg_val("--conv-id")
    print(json.dumps({"ok": True, "code": 0, "conv_id": cid, "conv_found": True, "in_progress": True, "needs_attention": False}))
    sys.exit(0)

if cmd == "connect-folder":
    target = canon(arg_val("--dir"))
    wait_sec = arg_val("--wait-sec", "")
    check_only = "--check-only" in args
    log({"cmd": cmd, "dir": target, "wait_sec": wait_sec, "check_only": check_only})
    if target in [canon(c) for c in connected]:
        print(json.dumps({"ok": True, "code": 0, "folder_mode": "already_connected", "mount_dir": target, "foreground_sec": 0.0}))
        sys.exit(0)
    if check_only:
        print(json.dumps({"ok": False, "code": 13, "folder_mode": "unconnected", "error": "unconnected"}))
        sys.exit(13)
    print(json.dumps({"ok": True, "code": 0, "folder_mode": "added", "mount_dir": target, "foreground_sec": 0.0}))
    sys.exit(0)

if cmd == "stop-conv":
    cid = arg_val("--conv-id")
    log({"cmd": cmd, "conv_id": cid})
    print(json.dumps({"ok": True, "code": 0, "conv_id": cid, "stopped": True}))
    sys.exit(0)

print(json.dumps({"ok": True, "code": 0}))
'''


class TestGeminiDockV2(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gd-v2-test-"))
        self.parent_dev = self.tmp / "dev"
        self.proj_app = self.parent_dev / "myapp"
        self.proj_app.mkdir(parents=True)
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir(parents=True)
        self.helper = self.tmp / "fake_helper.py"
        self.helper.write_text(FAKE_HELPER_V2, encoding="utf-8")
        self.helper.chmod(0o755)
        self.log_file = self.tmp / "helper.log"
        self.brief = self.tmp / "brief.md"
        self.brief.write_text("Check repo\n", encoding="utf-8")

    def tearDown(self):
        sock_path = self.state_dir / "daemon.sock"
        if sock_path.exists():
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(1.5)
                    s.connect(str(sock_path))
                    s.sendall((json.dumps({"id": 1, "method": "shutdown", "params": {}}) + "\n").encode())
                    s.recv(4096)
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _env(self, connected, extra=None):
        env = os.environ.copy()
        env.update({
            "GEMINI_APP_RUN_HELPER_BIN": str(self.helper),
            "GEMINI_APP_RUN_STATE_DIR": str(self.state_dir),
            "FAKE_HELPER_LOG": str(self.log_file),
            "FAKE_CONNECTED_FOLDERS": json.dumps([str(p) for p in connected]),
            "GEMINI_DOCK_POLL_FILE_SEC": "0.1",
            "GEMINI_DOCK_POLL_TICK_SEC": "0.2",
        })
        if extra:
            env.update(extra)
        return env

    def _write_pool(self, convs):
        (self.state_dir / "conv_pool.json").write_text(
            json.dumps({"conversations": convs}, ensure_ascii=False),
            encoding="utf-8",
        )

    def test_cli_ancestor_mount_soft_reserve_clean_repo_and_release_slot(self):
        """exact mount 无空槽时自动降级复用 ~/dev 暖槽，软抢占 reserved 槽，并写入 .geminidock-tasks 不污染目标仓。"""
        anc_cid = "sidebar.conversation.c_anc_dev"
        self._write_pool({
            anc_cid: {
                "mount_dir": str(self.parent_dev.resolve()),
                "status": "idle",
                "busy_pid": 0,
                "task_id": "",
                "turns": 1,
                "last_used_ts": time.time() - 50,
                "last_done": True,
                "last_outcome": "done",
                "reserved_until": time.time() + 3600,
            }
        })
        env = self._env([self.parent_dev, self.proj_app])
        p = subprocess.run(
            [
                str(CLI_BIN),
                "--dir", str(self.proj_app),
                "--brief", str(self.brief),
                "--task-root", "mount",
                "--no-reserve",
                "--timeout", "1",
                "--poll", "0.2",
            ],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        res_path = Path(p.stdout.strip().splitlines()[-1])
        self.assertIn(".geminidock-tasks", str(res_path))
        self.assertFalse((self.proj_app / ".gemini-task").exists(), "clean_repo 不应在目标仓建 .gemini-task")

        pool = json.loads((self.state_dir / "conv_pool.json").read_text(encoding="utf-8"))
        self.assertEqual(pool["conversations"][anc_cid]["reserved_until"], 0.0)

        # release-slot 子命令可立即清零保留期
        pool["conversations"][anc_cid]["reserved_until"] = time.time() + 999
        self._write_pool(pool["conversations"])
        rel = subprocess.run([str(CLI_BIN), "release-slot", "--conv-id", anc_cid], env=env, capture_output=True, text=True)
        self.assertEqual(rel.returncode, 0, rel.stderr)
        pool2 = json.loads((self.state_dir / "conv_pool.json").read_text(encoding="utf-8"))
        self.assertEqual(pool2["conversations"][anc_cid]["reserved_until"], 0.0)

    def test_acp_server_full_lifecycle_multiturn_and_close_releases_slot(self):
        """acp_server.py 完成 initialize / _clavue/health / session/new / 2轮 prompt / session/close 立即释槽。"""
        cid = "sidebar.conversation.c_acp_01"
        self._write_pool({
            cid: {
                "mount_dir": str(self.parent_dev.resolve()),
                "status": "idle",
                "busy_pid": 0,
                "task_id": "",
                "turns": 0,
                "last_used_ts": 1.0,
            }
        })
        env = self._env([self.parent_dev])
        proc = subprocess.Popen(
            [sys.executable, str(ACP_BIN)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            def send(obj):
                proc.stdin.write(json.dumps(obj) + "\n")
                proc.stdin.flush()

            def recv_until(req_id):
                notifs = []
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        self.fail(f"EOF waiting id={req_id}; stderr={proc.stderr.read()}")
                    msg = json.loads(line)
                    if msg.get("id") == req_id:
                        return msg, notifs
                    notifs.append(msg)

            send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
            r1, _ = recv_until(1)
            self.assertEqual(r1["result"]["protocolVersion"], 1)
            send({"jsonrpc": "2.0", "method": "initialized", "params": {}})

            send({"jsonrpc": "2.0", "id": 2, "method": "_clavue/health", "params": {}})
            r2, _ = recv_until(2)
            self.assertTrue(r2["result"]["ok"], r2)

            send({"jsonrpc": "2.0", "id": 3, "method": "session/new", "params": {"cwd": str(self.proj_app), "_meta": {"mode": "plan"}}})
            r3, _ = recv_until(3)
            sid = r3["result"]["sessionId"]
            self.assertTrue(sid.startswith("gd_"))

            send({"jsonrpc": "2.0", "id": 4, "method": "session/prompt", "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Review code"}]}})
            r4, notifs4 = recv_until(4)
            self.assertEqual(r4["result"]["stopReason"], "end_turn")
            self.assertEqual(r4["result"]["_meta"]["conv_id"], cid)
            self.assertTrue(any(n.get("method") == "session/update" for n in notifs4))
            self.assertTrue(any(n.get("method") == "_clavue/progress" for n in notifs4))

            # Turn 2 in same session should reuse same conv_id via continue-conv
            send({"jsonrpc": "2.0", "id": 5, "method": "session/prompt", "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Followup check"}]}})
            r5, _ = recv_until(5)
            self.assertEqual(r5["result"]["_meta"]["conv_id"], cid)

            send({"jsonrpc": "2.0", "id": 6, "method": "session/close", "params": {"sessionId": sid}})
            r6, _ = recv_until(6)
            self.assertTrue(r6["result"]["closed"])

            pool = json.loads((self.state_dir / "conv_pool.json").read_text(encoding="utf-8"))
            self.assertEqual(pool["conversations"][cid]["reserved_until"], 0.0)
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)

    def test_mcp_v2_async_submit_nonblocking_status_and_wait(self):
        """mcp_server.py v2 支持并发 submit -> 非阻塞 pool_status/steer -> cancel。"""
        cid = "sidebar.conversation.c_mcp_01"
        self._write_pool({
            cid: {
                "mount_dir": str(self.parent_dev.resolve()),
                "status": "idle",
                "busy_pid": 0,
                "task_id": "",
                "turns": 0,
                "last_used_ts": 1.0,
            }
        })
        env = self._env([self.parent_dev], extra={"FAKE_HOLD_DISPATCH": "1"})
        proc = subprocess.Popen(
            [sys.executable, str(MCP_BIN)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            def call_mcp(rid, method, params):
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n")
                proc.stdin.flush()
                while True:
                    line = proc.stdout.readline()
                    self.assertTrue(line)
                    obj = json.loads(line)
                    if obj.get("id") == rid:
                        return obj

            r_list = call_mcp(1, "tools/list", {})
            tool_names = {t["name"] for t in r_list["result"]["tools"]}
            self.assertTrue({"submit", "wait", "steer", "cancel", "pool_status", "prepare_pool", "dispatch", "followup", "status"}.issubset(tool_names))

            t0 = time.time()
            r_sub = call_mcp(2, "tools/call", {"name": "submit", "arguments": {"dir": str(self.proj_app), "brief_text": "Long running task"}})
            sub_data = json.loads(r_sub["result"]["content"][0]["text"])
            self.assertTrue(sub_data["ok"], sub_data)
            self.assertLess(time.time() - t0, 5.0)
            tid = sub_data["task_id"]

            r_ps = call_mcp(3, "tools/call", {"name": "pool_status", "arguments": {"dir": str(self.proj_app)}})
            ps_data = json.loads(r_ps["result"]["content"][0]["text"])
            self.assertIn(tid, ps_data["health"]["active_tasks"])

            r_steer = call_mcp(4, "tools/call", {"name": "steer", "arguments": {"task_id": tid, "message": "Switch focus"}})
            steer_data = json.loads(r_steer["result"]["content"][0]["text"])
            self.assertTrue(steer_data["ok"], steer_data)

            r_can = call_mcp(5, "tools/call", {"name": "cancel", "arguments": {"task_id": tid}})
            can_data = json.loads(r_can["result"]["content"][0]["text"])
            self.assertEqual(can_data["status"], "cancelled")

            r_wait = call_mcp(6, "tools/call", {"name": "wait", "arguments": {"task_id": tid, "max_wait_sec": 2}})
            wait_data = json.loads(r_wait["result"]["content"][0]["text"])
            self.assertTrue(wait_data["done"])
            self.assertEqual(wait_data["status"], "cancelled")
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)

    def test_connect_folder_forwards_wait_sec_and_check_only(self):
        """connect-folder 透传 --wait-sec 与 --check-only 给 helper 并正确返回 0/13。"""
        env = self._env([self.parent_dev])
        ok_p = subprocess.run(
            [str(CLI_BIN), "connect-folder", "--dir", str(self.parent_dev), "--wait-sec", "45", "--check-only"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(ok_p.returncode, 0, ok_p.stderr)
        self.assertIn("mode=already_connected", ok_p.stdout)

        unconn_dir = self.tmp / "other_unconn"
        unconn_dir.mkdir()
        err_p = subprocess.run(
            [str(CLI_BIN), "connect-folder", "--dir", str(unconn_dir), "--wait-sec", "45", "--check-only"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(err_p.returncode, 13, (err_p.stdout, err_p.stderr))
        logs = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        cf_logs = [x for x in logs if x.get("cmd") == "connect-folder"]
        self.assertEqual(len(cf_logs), 2)
        self.assertEqual(cf_logs[0]["wait_sec"], "45.0")
        self.assertTrue(cf_logs[0]["check_only"])
        self.assertTrue(cf_logs[1]["check_only"])


if __name__ == "__main__":
    unittest.main()
