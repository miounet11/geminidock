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
    model_req = arg_val("--model")
    machine_id_req = arg_val("--machine-id")
    pref = [args[i + 1] for i in range(len(args) - 1) if args[i] == "--preferred-conv"]
    excl = [args[i + 1] for i in range(len(args) - 1) if args[i] == "--exclude-conv"]
    cid = arg_val("--conv-id") or (pref[0] if pref else "sidebar.conversation.c_v2_default")
    skip_post_wait = "--skip-post-wait" in args
    log({"cmd": cmd, "conv_id": cid, "mount_dir": mount_dir, "model": model_req, "machine_id": machine_id_req, "excluded": excl, "prompt": prompt, "skip_post_wait": skip_post_wait})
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
    out_obj = {"ok": True, "code": 0, "conv_id": cid, "mount_dir": mount_dir}
    if model_req:
        out_obj.update({"model_name": model_req, "model_tier": f"{model_req}，选择模型", "model_switched": True})
    if cmd == "dispatch":
        out_obj["dispatch_mode"] = "reuse"
    else:
        out_obj["continued"] = True
    print(json.dumps(out_obj))
    sys.exit(0)

if cmd == "read-model":
    log({"cmd": "read-model"})
    print(json.dumps({"ok": True, "code": 0, "model_readable": True, "model_tier": "Neon，选择模型", "model_name": "Neon"}))
    sys.exit(0)

if cmd == "set-model":
    mreq = arg_val("--model")
    log({"cmd": "set-model", "model": mreq})
    print(json.dumps({"ok": True, "code": 0, "model_readable": True, "model_tier": f"{mreq}，选择模型", "model_name": mreq, "model_requested": mreq, "model_switched": True}))
    sys.exit(0)

if cmd == "batch-poll":
    if os.environ.get("FAKE_DISABLE_BATCH_POLL") == "1":
        print(json.dumps({"ok": False, "code": 2, "error": "batch-poll disabled"}))
        sys.exit(2)
    cids = [args[i + 1] for i in range(len(args) - 1) if args[i] == "--conv-id"]
    log({"cmd": "batch-poll", "conv_ids": cids})
    busy = os.environ.get("FAKE_HOLD_DISPATCH") == "1"
    bmap = {
        c: {"conv_found": True, "in_progress": busy, "needs_attention": False, "sidebar_busy": busy, "has_stop_button": busy, "backup_skipped": False}
        for c in cids
    }
    print(json.dumps({"ok": True, "code": 0, "gemini_running": True, "batch_results": bmap}))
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
        pid_path = self.state_dir / "daemon.pid"
        dpid = None
        if pid_path.exists():
            try:
                dpid = int(pid_path.read_text(encoding="utf-8").strip())
            except Exception:
                dpid = None
        if sock_path.exists():
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(1.5)
                    s.connect(str(sock_path))
                    s.sendall((json.dumps({"id": 1, "method": "shutdown", "params": {}}) + "\n").encode())
                    s.recv(4096)
            except Exception:
                pass
        if dpid:
            try:
                os.kill(dpid, 15)
            except OSError:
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
            self.assertTrue({"submit", "wait", "steer", "cancel", "pool_status", "prepare_pool", "set_model", "release_slot", "dispatch", "followup", "status"}.issubset(tool_names))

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

    def test_normalize_conv_id_short_c_prefix(self):
        """normalize_conv_id 将 c_xxx 自动补全为 sidebar.conversation.c_xxx。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        self.assertEqual(geminidockd.normalize_conv_id("c_22f42a353615fd60"), "sidebar.conversation.c_22f42a353615fd60")
        self.assertEqual(geminidockd.normalize_conv_id("sidebar.conversation.c_22f42a353615fd60"), "sidebar.conversation.c_22f42a353615fd60")
        self.assertEqual(geminidockd.normalize_conv_id("  c_abc "), "sidebar.conversation.c_abc")

    def test_mcp_v2_forwards_no_reserve_model_wait_for_slot_and_new_tools(self):
        """mcp_server.py v2 透传 no_reserve / model / wait_for_slot_sec，并支持 set_model 与 release_slot。"""
        cid = "sidebar.conversation.c_mcp_v21"
        self._write_pool({
            cid: {
                "mount_dir": str(self.parent_dev.resolve()),
                "status": "idle",
                "busy_pid": 0,
                "task_id": "",
                "turns": 0,
                "last_used_ts": 1.0,
                "reserved_until": time.time() + 1800,
            }
        })
        env = self._env([self.parent_dev])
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

            r_rel = call_mcp(1, "tools/call", {"name": "release_slot", "arguments": {"conv_id": "c_mcp_v21"}})
            rel_data = json.loads(r_rel["result"]["content"][0]["text"])
            self.assertTrue(rel_data["ok"])
            self.assertEqual(rel_data["conv_id"], cid)

            r_set = call_mcp(2, "tools/call", {"name": "set_model", "arguments": {"model": "carbon"}})
            set_data = json.loads(r_set["result"]["content"][0]["text"])
            self.assertTrue(set_data["ok"])
            self.assertEqual(set_data["model_name"], "carbon")

            r_sub = call_mcp(3, "tools/call", {
                "name": "submit",
                "arguments": {
                    "dir": str(self.proj_app),
                    "brief_text": "Check repo",
                    "no_reserve": True,
                    "model": "carbon",
                    "wait_for_slot_sec": 5,
                },
            })
            sub_data = json.loads(r_sub["result"]["content"][0]["text"])
            self.assertTrue(sub_data["ok"], sub_data)
            self.assertEqual(sub_data["model_name"], "carbon")

            wait_data = {}
            offset = 0
            for _ in range(5):
                r_wait = call_mcp(4, "tools/call", {"name": "wait", "arguments": {"task_id": sub_data["task_id"], "max_wait_sec": 5, "from_offset": offset}})
                wait_data = json.loads(r_wait["result"]["content"][0]["text"])
                if wait_data["done"]:
                    break
                offset = wait_data["next_offset"]
            self.assertTrue(wait_data["done"], wait_data)

            pool = json.loads((self.state_dir / "conv_pool.json").read_text(encoding="utf-8"))
            self.assertEqual(pool["conversations"][cid]["reserved_until"], 0.0)

            r_ps = call_mcp(5, "tools/call", {"name": "pool_status", "arguments": {"dir": str(self.proj_app)}})
            ps_data = json.loads(r_ps["result"]["content"][0]["text"])
            self.assertIn("pool_summary", ps_data)
            self.assertIn("active_tasks_detail", ps_data)
            self.assertIn("queue_waiting", ps_data)
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)

    def test_heavy_marker_auto_passes_model_strongest_in_daemon(self):
        """[重][方案] 任务书自动在 geminidockd 中透传 --model strongest 给 helper。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid = "sidebar.conversation.c_heavy_01"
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
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub = daemon.handle_rpc("submit_task", {
                "dir": str(self.proj_app),
                "brief_text": "[重][方案] 架构设计",
                "mode": "plan",
                "no_reserve": True,
            })
            self.assertTrue(sub["ok"], sub)
            self.assertEqual(sub["model_requested"], "strongest")
            w = {}
            offset = 0
            for _ in range(5):
                w = daemon.handle_rpc("wait_task", {"task_id": sub["task_id"], "max_wait_sec": 5, "from_offset": offset})
                if w["done"]:
                    break
                offset = w["next_offset"]
            self.assertTrue(w["done"], w)
            logs = [json.loads(ln) for ln in self.log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            disp_logs = [x for x in logs if x.get("cmd") == "dispatch"]
            self.assertEqual(disp_logs[0]["model"], "strongest")
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_cancel_clean_stop_does_not_poison_and_cooldown_recovers_failed_slot(self):
        """cancel_task 干净停止时槽位保持可复用；失败槽位过冷却期后可自动恢复复用。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid_clean = "sidebar.conversation.c_clean_01"
        cid_cool = "sidebar.conversation.c_cool_01"
        self._write_pool({
            cid_clean: {
                "mount_dir": str(self.parent_dev.resolve()),
                "status": "idle",
                "busy_pid": 0,
                "task_id": "",
                "turns": 0,
                "last_used_ts": 1.0,
            }
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH", "GEMINI_DOCK_FAILED_SLOT_COOLDOWN_SEC")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        os.environ["GEMINI_DOCK_FAILED_SLOT_COOLDOWN_SEC"] = "1.0"
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Hold task"})
            self.assertTrue(sub["ok"], sub)
            can = daemon.handle_rpc("cancel_task", {"task_id": sub["task_id"]})
            self.assertTrue(can["ok"])
            self.assertTrue(can["slot_clean"])
            pool = json.loads((self.state_dir / "conv_pool.json").read_text(encoding="utf-8"))
            self.assertTrue(pool["conversations"][cid_clean]["last_done"])
            self.assertEqual(pool["conversations"][cid_clean]["last_outcome"], "done")

            # Cooldown recovery test on _select_candidates
            pool_cool = {
                "conversations": {
                    cid_cool: {
                        "mount_dir": str(self.parent_dev.resolve()),
                        "status": "idle",
                        "busy_pid": 0,
                        "task_id": "",
                        "turns": 1,
                        "last_used_ts": time.time() - 5.0,
                        "last_done": False,
                        "last_outcome": "cancelled",
                    }
                }
            }
            eff_mount, pref, excl = daemon._select_candidates(
                pool_cool, str(self.proj_app), str(self.parent_dev.resolve()), [str(self.parent_dev.resolve())]
            )
            self.assertIn(cid_cool, pref)
            self.assertNotIn(cid_cool, excl)
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_batch_poll_multi_task_and_fallback(self):
        """集中 _batch_poll_loop 批量轮询多个并发任务，且当 helper 不支持 batch-poll 时自动降级。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        c1, c2 = "sidebar.conversation.c_bp_01", "sidebar.conversation.c_bp_02"
        self._write_pool({
            c1: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
            c2: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 2.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH", "GEMINI_DOCK_POLL_TICK_SEC")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        os.environ["GEMINI_DOCK_POLL_TICK_SEC"] = "0.2"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            s1 = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Task 1"})
            s2 = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Task 2"})
            self.assertTrue(s1["ok"] and s2["ok"])
            time.sleep(0.5)
            logs = [json.loads(ln) for ln in self.log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            bp_logs = [x for x in logs if x.get("cmd") == "batch-poll"]
            self.assertTrue(any(len(x.get("conv_ids", [])) >= 1 for x in bp_logs), logs)
            daemon.handle_rpc("cancel_task", {"task_id": s1["task_id"]})
            daemon.handle_rpc("cancel_task", {"task_id": s2["task_id"]})
        finally:
            if daemon is not None:
                daemon._stop_event.set()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_ax_worker_priority_order_and_serve_crash_respawn(self):
        """AXWorker 保持 URGENT < DISPATCH < POLL 优先级，且 serve 崩溃后自动重启恢复。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        crash_helper = self.tmp / "crash_serve_helper.py"
        crash_helper.write_text(r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
cnt_file = Path(os.environ["CRASH_CNT_FILE"])
cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "serve":
    n = int(cnt_file.read_text()) if cnt_file.exists() else 0
    for line in sys.stdin:
        req = json.loads(line)
        n += 1
        cnt_file.write_text(str(n))
        if n == 2:
            sys.exit(1)
        print(json.dumps({"id": req["id"], "result": {"ok": True, "code": 0, "n": n}}), flush=True)
    sys.exit(0)
print(json.dumps({"ok": True, "code": 0, "oneshot": True}))
''', encoding="utf-8")
        crash_helper.chmod(0o755)
        cnt_file = self.tmp / "crash_cnt.txt"
        old_cnt = os.environ.get("CRASH_CNT_FILE")
        os.environ["CRASH_CNT_FILE"] = str(cnt_file)
        try:
            self.assertLess(geminidockd.PRIORITY_URGENT, geminidockd.PRIORITY_DISPATCH)
            self.assertLess(geminidockd.PRIORITY_DISPATCH, geminidockd.PRIORITY_POLL)
            w = geminidockd.AXWorker(crash_helper)
            c1, r1 = w.call(["check"], priority=geminidockd.PRIORITY_URGENT)
            self.assertEqual(c1, 0)
            self.assertTrue(r1["ok"])
            # 2nd call crashes serve -> AXWorker respawns serve automatically and succeeds on retry
            c2, r2 = w.call(["check"], priority=geminidockd.PRIORITY_URGENT)
            self.assertEqual(c2, 0)
            self.assertTrue(r2["ok"])
            self.assertTrue(w._serve_supported)
            w.close()
        finally:
            if old_cnt is None:
                os.environ.pop("CRASH_CNT_FILE", None)
            else:
                os.environ["CRASH_CNT_FILE"] = old_cnt

    def test_swift_helper_model_match_and_extract(self):
        """已编译 gemini-ax-helper self-test-model-match 正确提取模型名并按最强优先级匹配。"""
        helper_bin = WORK_DIR / "gemini-ax-helper"
        if not helper_bin.exists():
            self.skipTest("gemini-ax-helper binary not built")
        p1 = subprocess.run([str(helper_bin), "self-test-model-match", "--label", "Neon，选择模型"], capture_output=True, text=True, timeout=5)
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertEqual(json.loads(p1.stdout).get("model_name"), "Neon")

        p2 = subprocess.run([str(helper_bin), "self-test-model-match", "--label", "Carbon, Choose model"], capture_output=True, text=True, timeout=5)
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertEqual(json.loads(p2.stdout).get("model_name"), "Carbon")

        p3 = subprocess.run([str(helper_bin), "self-test-model-match", "--target", "strongest", "--candidates", "Hydrogen,Neon,Carbon"], capture_output=True, text=True, timeout=5)
        self.assertEqual(p3.returncode, 0, p3.stderr)
        self.assertEqual(json.loads(p3.stdout).get("model_name"), "Carbon")

        p4 = subprocess.run([str(helper_bin), "self-test-model-match", "--target", "strongest", "--candidates", "Hydrogen,Neon"], capture_output=True, text=True, timeout=5)
        self.assertEqual(p4.returncode, 0, p4.stderr)
        self.assertEqual(json.loads(p4.stdout).get("model_name"), "Neon")

    def test_acp_set_config_option_model_and_short_session_load(self):
        """acp_server.py 支持 session/set_config_option model 与短格式 c_xxx session/load。"""
        cid = "sidebar.conversation.c_acp_model"
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0}
        })
        env = self._env([self.parent_dev])
        proc = subprocess.Popen(
            [sys.executable, str(ACP_BIN)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        try:
            def send(obj):
                proc.stdin.write(json.dumps(obj) + "\n")
                proc.stdin.flush()

            def recv_until(req_id):
                while True:
                    line = proc.stdout.readline()
                    self.assertTrue(line)
                    msg = json.loads(line)
                    if msg.get("id") == req_id:
                        return msg

            send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
            recv_until(1)
            send({"jsonrpc": "2.0", "id": 2, "method": "session/load", "params": {"sessionId": "c_acp_model", "cwd": str(self.proj_app)}})
            r2 = recv_until(2)
            self.assertEqual(r2["result"]["sessionId"], "c_acp_model")
            send({"jsonrpc": "2.0", "id": 3, "method": "session/set_config_option", "params": {"sessionId": "c_acp_model", "configId": "model", "value": "carbon"}})
            r3 = recv_until(3)
            model_opt = [o for o in r3["result"]["configOptions"] if o["id"] == "model"][0]
            self.assertEqual(model_opt["currentValue"], "carbon")
            send({"jsonrpc": "2.0", "id": 4, "method": "session/prompt", "params": {"sessionId": "c_acp_model", "prompt": [{"type": "text", "text": "Hi"}]}})
            r4 = recv_until(4)
            self.assertEqual(r4["result"]["_meta"]["conv_id"], cid)
            self.assertEqual(r4["result"]["_meta"]["model_name"], "carbon")
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)

    def test_burst_queue_6_tasks_drain_across_2_slots(self):
        """2 个暖槽并发接收 6 个任务：前 2 个 running，后 4 个进入 queued 并按序排空完成。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        repos = []
        for idx in range(3):
            rp = self.parent_dev / f"repo_burst_{idx}"
            rp.mkdir(parents=True, exist_ok=True)
            repos.append(rp)
        self._write_pool({
            "sidebar.conversation.c_q_1": {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
            "sidebar.conversation.c_q_2": {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 2.0},
        })
        env_keys = ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH", "GEMINI_DOCK_POLL_FILE_SEC", "GEMINI_DOCK_POLL_TICK_SEC")
        old_env = {k: os.environ.get(k) for k in env_keys}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        os.environ["GEMINI_DOCK_POLL_FILE_SEC"] = "0.08"
        os.environ["GEMINI_DOCK_POLL_TICK_SEC"] = "0.2"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            subs = []
            for i in range(6):
                res = daemon.handle_rpc("submit_task", {
                    "dir": str(repos[i % len(repos)]),
                    "brief_text": f"Burst task {i}",
                    "no_reserve": True,
                    "queue_if_busy": True,
                    "serialize_repo_writes": False,
                })
                self.assertTrue(res["ok"], res)
                subs.append(res)
            self.assertEqual([s["status"] for s in subs[:2]], ["running", "running"])
            self.assertEqual([s["status"] for s in subs[2:]], ["queued"] * 4)
            self.assertEqual([s["queue_position"] for s in subs[2:]], [1, 2, 3, 4])

            pstat = daemon.handle_rpc("pool_status", {})
            self.assertEqual(pstat["queued_count"], 4)
            self.assertEqual(len(pstat["queued_tasks_detail"]), 4)

            deadline = time.time() + 15.0
            while time.time() < deadline:
                all_done = True
                for s in subs:
                    st = daemon.handle_rpc("task_status", {"task_id": s["task_id"]})
                    if st["status"] == "running":
                        Path(s["result_path"]).write_text(f"Finished {s['task_id']}\nDONE\n", encoding="utf-8")
                        all_done = False
                    elif st["status"] != "done":
                        all_done = False
                if all_done:
                    break
                time.sleep(0.1)
            for s in subs:
                st = daemon.handle_rpc("task_status", {"task_id": s["task_id"]})
                self.assertEqual(st["status"], "done", st)
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_same_repo_write_serialization_vs_parallel_plan_and_other_repo(self):
        """同仓库可写任务自动串行防覆盖，只读 mode=plan 可绕过排队在空闲槽并发。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        self._write_pool({
            "sidebar.conversation.c_ser_1": {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
            "sidebar.conversation.c_ser_2": {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 2.0},
        })
        env_keys = ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH", "GEMINI_DOCK_POLL_FILE_SEC", "GEMINI_DOCK_POLL_TICK_SEC")
        old_env = {k: os.environ.get(k) for k in env_keys}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        os.environ["GEMINI_DOCK_POLL_FILE_SEC"] = "0.08"
        os.environ["GEMINI_DOCK_POLL_TICK_SEC"] = "0.2"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            a1 = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Write A1", "mode": "default", "no_reserve": True})
            self.assertEqual(a1["status"], "running", a1)

            a2 = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Write A2", "mode": "default", "no_reserve": True, "serialize_repo_writes": True})
            self.assertEqual(a2["status"], "queued", a2)
            self.assertEqual(a2["queue_reason"], "same_repo_write_busy")

            a3 = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Plan A3", "mode": "plan", "no_reserve": True})
            self.assertEqual(a3["status"], "running", a3)

            Path(a1["result_path"]).write_text("A1 ok\nDONE\n", encoding="utf-8")
            Path(a3["result_path"]).write_text("A3 ok\nDONE\n", encoding="utf-8")

            deadline = time.time() + 10.0
            while time.time() < deadline:
                st2 = daemon.handle_rpc("task_status", {"task_id": a2["task_id"]})
                if st2["status"] == "running":
                    Path(a2["result_path"]).write_text("A2 ok\nDONE\n", encoding="utf-8")
                    break
                time.sleep(0.08)
            w2 = {}
            offset2 = 0
            for _ in range(10):
                w2 = daemon.handle_rpc("wait_task", {"task_id": a2["task_id"], "max_wait_sec": 3, "from_offset": offset2})
                if w2["done"]:
                    break
                offset2 = w2["next_offset"]
            self.assertTrue(w2["done"], w2)
            self.assertEqual(w2["status"], "done")
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_cancel_queued_task(self):
        """取消处于 queued 状态的任务直接置为 cancelled，不影响在跑任务。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        self._write_pool({
            "sidebar.conversation.c_can_1": {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        env_keys = ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH", "GEMINI_DOCK_POLL_FILE_SEC", "GEMINI_DOCK_POLL_TICK_SEC")
        old_env = {k: os.environ.get(k) for k in env_keys}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        os.environ["GEMINI_DOCK_POLL_FILE_SEC"] = "0.08"
        os.environ["GEMINI_DOCK_POLL_TICK_SEC"] = "0.2"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            t1 = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "T1 hold", "no_reserve": True})
            self.assertEqual(t1["status"], "running")
            t2 = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "T2 queued", "no_reserve": True})
            self.assertEqual(t2["status"], "queued")

            can = daemon.handle_rpc("cancel_task", {"task_id": t2["task_id"]})
            self.assertTrue(can["ok"])
            self.assertEqual(can["status"], "cancelled")
            self.assertTrue(can["slot_clean"])

            Path(t1["result_path"]).write_text("T1 ok\nDONE\n", encoding="utf-8")
            w1 = {}
            offset1 = 0
            for _ in range(10):
                w1 = daemon.handle_rpc("wait_task", {"task_id": t1["task_id"], "max_wait_sec": 3, "from_offset": offset1})
                if w1["done"]:
                    break
                offset1 = w1["next_offset"]
            self.assertEqual(w1["status"], "done")
            st2 = daemon.handle_rpc("task_status", {"task_id": t2["task_id"]})
            self.assertEqual(st2["status"], "cancelled")
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_swift_self_test_machine_filter(self):
        """已编译 gemini-ax-helper self-test-machine-filter 正确拦截外机侧栏与外机正文标签。"""
        helper_bin = WORK_DIR / "gemini-ax-helper"
        if not helper_bin.exists():
            self.skipTest("gemini-ax-helper binary not built")
        cases = [
            (["--machine-id", "mac-a", "--sidebar-desc", "gd:mac-b#1"], False),
            (["--machine-id", "mac-a", "--sidebar-desc", "gd:mac-a#1", "--body", "[host=mac-b] task"], False),
            (["--machine-id", "mac-a", "--sidebar-desc", "gd:mac-a#1", "--body", "[host=mac-a] task"], True),
            (["--machine-id", "mac-a", "--sidebar-desc", "legacy title", "--body", "no host tag"], True),
        ]
        for extra_args, expected in cases:
            p = subprocess.run([str(helper_bin), "self-test-machine-filter", *extra_args], capture_output=True, text=True, timeout=5)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(p.stdout).get("conv_found"), expected, extra_args)

    def test_daemon_foreign_machine_isolation_and_steer_model_pinning(self):
        """daemon 严格排除外机槽位，打上 [host=machine_id]，并在 steer 时持续钉住请求模型。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid_foreign = "sidebar.conversation.c_foreign_mac"
        cid_local = "sidebar.conversation.c_local_mac"
        self._write_pool({
            cid_foreign: {"mount_dir": str(self.parent_dev.resolve()), "machine_id": "mac-beta", "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
            cid_local: {"mount_dir": str(self.parent_dev.resolve()), "machine_id": "mac-alpha", "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 2.0},
        })
        env_keys = ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH", "GEMINI_DOCK_MACHINE_ID")
        old_env = {k: os.environ.get(k) for k in env_keys}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        os.environ["GEMINI_DOCK_MACHINE_ID"] = "mac-alpha"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Test isolation", "model": "carbon", "no_reserve": True})
            self.assertTrue(sub["ok"], sub)
            self.assertEqual(sub["conv_id"], cid_local)
            self.assertEqual(sub["machine_id"], "mac-alpha")

            st_res = daemon.handle_rpc("steer_task", {"task_id": sub["task_id"], "message": "switch focus"})
            self.assertTrue(st_res["ok"], st_res)

            logs = [json.loads(ln) for ln in self.log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            disp = [x for x in logs if x.get("cmd") == "dispatch"][0]
            cont = [x for x in logs if x.get("cmd") == "continue-conv"][0]
            self.assertEqual(disp["machine_id"], "mac-alpha")
            self.assertIn(cid_foreign, disp["excluded"])
            self.assertIn("[host=mac-alpha]", disp["prompt"])
            self.assertEqual(disp["model"], "carbon")
            self.assertEqual(cont["machine_id"], "mac-alpha")
            self.assertEqual(cont["model"], "carbon")
            daemon.handle_rpc("cancel_task", {"task_id": sub["task_id"]})
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_swift_model_quota_fallback(self):
        """self-test-model-match 在 --allow-fallback 下当 Carbon 不可用/达上限时自动降级 Neon，严格模式拒绝降级。"""
        helper_bin = WORK_DIR / "gemini-ax-helper"
        if not helper_bin.exists():
            self.skipTest("gemini-ax-helper binary not built")
        p_fb = subprocess.run(
            [str(helper_bin), "self-test-model-match", "--target", "carbon", "--candidates", "Hydrogen,Neon", "--allow-fallback"],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(p_fb.returncode, 0, p_fb.stderr)
        d_fb = json.loads(p_fb.stdout)
        self.assertTrue(d_fb["ok"], d_fb)
        self.assertEqual(d_fb["model_name"], "Neon")
        self.assertEqual(d_fb.get("model_warning"), "fallback")

        p_strict = subprocess.run(
            [str(helper_bin), "self-test-model-match", "--target", "carbon", "--candidates", "Hydrogen,Neon"],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(p_strict.returncode, 0, p_strict.stderr)
        d_strict = json.loads(p_strict.stdout)
        self.assertFalse(d_strict["ok"], d_strict)

    def test_daemon_autonomous_model_routing(self):
        """mode=plan 默认自动切 strongest，[快] 标记切 fast，model=keep 保持当前模型不切换。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        self.assertEqual(geminidockd.detect_brief_model_request("普通规划", "", mode="plan"), "strongest")
        self.assertEqual(geminidockd.detect_brief_model_request("[快] 简单检查", "", mode="default"), "fast")
        self.assertEqual(geminidockd.detect_brief_model_request("[重] 复杂设计", "keep", mode="plan"), "")
        self._write_pool({
            "sidebar.conversation.c_route_1": {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Inspect arch", "mode": "plan", "no_reserve": True})
            self.assertTrue(sub["ok"], sub)
            self.assertEqual(sub["model_requested"], "strongest")
            w = {}
            off = 0
            for _ in range(10):
                w = daemon.handle_rpc("wait_task", {"task_id": sub["task_id"], "max_wait_sec": 3, "from_offset": off})
                if w["done"]:
                    break
                off = w["next_offset"]
            self.assertTrue(w["done"], w)
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
