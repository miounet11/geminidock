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
import json, os, re, sys, time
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
    delay = float(os.environ.get("FAKE_DISPATCH_DELAY", "0"))
    if cmd == "dispatch" and delay > 0:
        time.sleep(delay)
    prompt = arg_val("--prompt")
    mount_dir = canon(arg_val("--mount-dir") or arg_val("--dir"))
    model_req = arg_val("--model")
    machine_id_req = arg_val("--machine-id")
    pref = [args[i + 1] for i in range(len(args) - 1) if args[i] == "--preferred-conv"]
    excl = [args[i + 1] for i in range(len(args) - 1) if args[i] == "--exclude-conv"]
    cid = arg_val("--conv-id") or (pref[0] if pref else "sidebar.conversation.c_v2_default")
    skip_post_wait = "--skip-post-wait" in args
    log({"cmd": cmd, "conv_id": cid, "mount_dir": mount_dir, "model": model_req, "machine_id": machine_id_req, "excluded": excl, "prompt": prompt, "skip_post_wait": skip_post_wait})
    if cmd == "dispatch" and os.environ.get("FAKE_DISPATCH_MAYBE_SENT") == "1":
        print(json.dumps({"ok": False, "code": 14, "conv_id": cid, "error": "后台点击发送按钮后输入框未清空，任务可能已发出（MAYBE_SENT），为避免重复发送不再重试"}))
        sys.exit(14)
    if cmd == "dispatch" and os.environ.get("FAKE_DISPATCH_EMPTY_ONCE") == "1":
        emp_flag = log_file.with_suffix(".disp_empty_once")
        if not emp_flag.exists():
            emp_flag.write_text("1", encoding="utf-8")
            print(json.dumps({"ok": False, "code": 13, "dispatch_mode": "reuse_failed", "pool_all_busy": False, "error": "no idle slot found"}))
            sys.exit(13)
    if cmd == "dispatch" and os.environ.get("FAKE_DISPATCH_INVALID_CONVS"):
        inv = json.loads(os.environ["FAKE_DISPATCH_INVALID_CONVS"])
        print(json.dumps({"ok": False, "code": 13, "dispatch_mode": "reuse_failed", "pool_all_busy": False, "invalid_convs": inv, "error": "已登记槽位目录不匹配"}))
        sys.exit(13)
    if cmd == "continue-conv" and os.environ.get("FAKE_CONTINUE_MAYBE_SENT") == "1":
        print(json.dumps({"ok": False, "code": 14, "conv_id": cid, "continued": False, "error": "后台点击发送按钮后输入框未清空，任务可能已发出（MAYBE_SENT），为避免重复发送不再重试"}))
        sys.exit(14)
    if cmd == "continue-conv" and os.environ.get("FAKE_CONTINUE_FAIL") == "1":
        print(json.dumps({"ok": False, "code": 14, "conv_id": cid, "continued": False, "error": "simulated continue failure"}))
        sys.exit(14)
    m = re.search(r"((?:\.geminidock-tasks|\.gemini-task)/[^\s/]+)", prompt)
    if m:
        res_path = Path(mount_dir) / m.group(1) / "result.md"
        if os.environ.get("FAKE_REPAIR_TARGET_FILE") and cmd == "continue-conv" and "自动验收修复" in prompt:
            Path(os.environ["FAKE_REPAIR_TARGET_FILE"]).write_text("ok = True\n", encoding="utf-8")
        if os.environ.get("FAKE_COW_WRITE_MARKER") == "1" and cmd == "dispatch":
            mp = re.search(r"项目工作目录是\s+\S+（绝对路径\s+([^）]+)）", prompt)
            brief_f = res_path.parent / "brief.md"
            brief_txt = brief_f.read_text(encoding="utf-8", errors="replace") if brief_f.is_file() else ""
            ws_m = re.search(r"写入边界 write_scope】严禁修改以下路径之外的任何文件：([^\n]+)", brief_txt)
            if mp and ws_m:
                wdir = Path(mp.group(1).strip())
                rel_t = ws_m.group(1).split(",")[0].strip()
                tgt = wdir / rel_t
                tgt.parent.mkdir(parents=True, exist_ok=True)
                tgt.write_text(f"written by {cid}\n", encoding="utf-8")
        if os.environ.get("FAKE_BARE_DONE_ONCE") == "1" and cmd == "dispatch":
            res_path.write_text("DONE\n", encoding="utf-8")
        elif os.environ.get("FAKE_STREAM_SLOW") == "1" and cmd == "dispatch":
            res_path.write_text("Line 1\n", encoding="utf-8")
        elif os.environ.get("FAKE_HOLD_DISPATCH") == "1" and cmd == "dispatch":
            res_path.write_text("Working...\n", encoding="utf-8")
        else:
            tag = "Turn 2" if ("追问" in prompt or "交付自检补全" in prompt) else "Turn 1"
            res_path.write_text(f"Result {tag}\nDONE\n", encoding="utf-8")
    out_obj = {"ok": True, "code": 0, "conv_id": cid, "mount_dir": mount_dir}
    if model_req:
        if os.environ.get("FAKE_DISPATCH_QUOTA_FALLBACK") == "1" and model_req.lower().split(":")[0].split()[0] in ("neon", "strongest"):
            out_obj.update({"model_name": "Carbon", "model_tier": "Carbon，选择模型", "model_switched": True, "model_warning": "Neon 已达到上限，已自动降级为 Carbon"})
        else:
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
    bp_to_flag = log_file.with_suffix(".bp_to_once")
    if os.environ.get("FAKE_BATCH_POLL_TIMEOUT_ONCE") == "1" and not bp_to_flag.exists():
        bp_to_flag.write_text("1", encoding="utf-8")
        log({"cmd": "batch-poll", "timeout_once": True})
        print(json.dumps({"ok": False, "code": 124, "timeout": True, "error": "transient timeout"}))
        sys.exit(124)
    cids = [args[i + 1] for i in range(len(args) - 1) if args[i] == "--conv-id"]
    log({"cmd": "batch-poll", "conv_ids": cids})
    seq_raw = os.environ.get("FAKE_POLL_IN_PROGRESS_SEQ", "")
    if seq_raw:
        seq_list = json.loads(seq_raw)
        cnt_f = log_file.with_suffix(".bp_seq_idx")
        idx = int(cnt_f.read_text(encoding="utf-8").strip()) if cnt_f.exists() else 0
        busy = bool(seq_list[min(idx, len(seq_list) - 1)])
        cnt_f.write_text(str(idx + 1), encoding="utf-8")
    else:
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
    busy = os.environ.get("FAKE_FINAL_POLL_TICK_BUSY", "1") == "1"
    log({"cmd": "poll-tick", "conv_id": cid, "in_progress": busy})
    print(json.dumps({"ok": True, "code": 0, "gemini_running": True, "conv_id": cid, "conv_found": True, "in_progress": busy, "needs_attention": False}))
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

if cmd == "prepare-pool-slot":
    target = canon(arg_val("--dir"))
    cnt_f = log_file.with_suffix(".prep_count")
    cnt = int(cnt_f.read_text(encoding="utf-8").strip()) if cnt_f.exists() else 0
    cnt += 1
    cnt_f.write_text(str(cnt), encoding="utf-8")
    cid = f"sidebar.conversation.c_newslot_{cnt:03d}"
    log({"cmd": cmd, "dir": target, "conv_id": cid})
    print(json.dumps({"ok": True, "code": 0, "mount_dir": target, "target_dir": target, "conv_id": cid, "dispatch_mode": "prepare_pool"}))
    sys.exit(0)

if cmd == "composer-ready":
    has_draft = os.environ.get("FAKE_HAS_DRAFT") == "1"
    log({"cmd": cmd, "composer_has_draft": has_draft})
    print(json.dumps({"ok": True, "code": 0, "gemini_running": True, "composer_ready": True, "composer_has_draft": has_draft, "composer_draft_len": 12 if has_draft else 0}))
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
        self.assertEqual(json.loads(p3.stdout).get("model_name"), "Neon")

        p4 = subprocess.run([str(helper_bin), "self-test-model-match", "--target", "strongest", "--candidates", "Hydrogen,Carbon"], capture_output=True, text=True, timeout=5)
        self.assertEqual(p4.returncode, 0, p4.stderr)
        self.assertEqual(json.loads(p4.stdout).get("model_name"), "Carbon")

        # 思考等级精确匹配与最高档优先：Neon xhigh > Neon 超高 > Neon 高 > Neon 中 > Neon > Carbon 高
        effort_cases = [
            ("strongest", "Hydrogen,Hydrogen 高,Neon,Neon 中,Neon 高,Carbon,Carbon 高", False, "Neon 高"),
            ("strongest", "Hydrogen,Neon,Neon 中,Neon 高,Neon xhigh,Carbon 高", False, "Neon xhigh"),
            ("strongest", "Hydrogen,Neon,Neon 中,Neon 高,Neon 超高,Carbon 高", False, "Neon 超高"),
            ("neon:xhigh", "Hydrogen,Neon,Neon 高,Neon Extra", False, "Neon Extra"),
            ("neon:medium", "Neon,Neon 中,Neon 高", False, "Neon 中"),
            ("strongest", "Hydrogen,Carbon,Carbon 高", True, "Carbon 高"),
        ]
        for tgt, cands, allow_fb, expected in effort_cases:
            cmd = [str(helper_bin), "self-test-model-match", "--target", tgt, "--candidates", cands]
            if allow_fb:
                cmd.append("--allow-fallback")
            pr = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            self.assertEqual(pr.returncode, 0, pr.stderr)
            self.assertEqual(json.loads(pr.stdout).get("model_name"), expected, (tgt, cands, pr.stdout))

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


    def test_swift_model_alias_reasoning_suffix_no_silent_downgrade(self):
        """self-test-model-match 剥离 :highest/:high/:low 后缀，Carbon 可用时不静默降级为 Neon。"""
        helper_bin = WORK_DIR / "gemini-ax-helper"
        self.assertTrue(helper_bin.is_file(), f"缺少编译后的 {helper_bin}")
        for spec, expected in (("carbon:highest", "Carbon"), ("neon:high", "Neon"), ("hydrogen:low", "Hydrogen")):
            p = subprocess.run(
                [str(helper_bin), "self-test-model-match", "--target", spec, "--candidates", "Carbon,Neon,Hydrogen", "--allow-fallback"],
                capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            d = json.loads(p.stdout)
            self.assertEqual(d.get("model_name"), expected, d)
            self.assertIsNone(d.get("model_warning"), d)
        p_fb = subprocess.run(
            [str(helper_bin), "self-test-model-match", "--target", "neon:highest", "--candidates", "Carbon,Hydrogen", "--allow-fallback"],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(p_fb.returncode, 0, p_fb.stderr)
        d_fb = json.loads(p_fb.stdout)
        self.assertEqual(d_fb.get("model_name"), "Carbon", d_fb)
        self.assertEqual(d_fb.get("model_warning"), "fallback", d_fb)

    def test_swift_folder_button_excludes_attach_and_skip_post_wait_verify(self):
        """self-test-folder-button 拒绝「附加」工具按钮；self-test-skip-post-wait-verify 未提交返回 code=14。"""
        helper_bin = WORK_DIR / "gemini-ax-helper"
        self.assertTrue(helper_bin.is_file(), f"缺少编译后的 {helper_bin}")
        p_attach = subprocess.run(
            [str(helper_bin), "self-test-folder-button", "--desc", "附加", "--help", "添加文件和工具 (⌘U)"],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(p_attach.returncode, 0)
        self.assertEqual(json.loads(p_attach.stdout).get("message"), "not_matched")
        p_folder = subprocess.run(
            [str(helper_bin), "self-test-folder-button", "--desc", "文件夹"],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(p_folder.returncode, 0)
        self.assertEqual(json.loads(p_folder.stdout).get("message"), "matched")

        p_fail = subprocess.run(
            [str(helper_bin), "self-test-skip-post-wait-verify", "--first", "0", "--retry", "0"],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(p_fail.returncode, 14)
        self.assertFalse(json.loads(p_fail.stdout).get("ok"))

        p_ok = subprocess.run(
            [str(helper_bin), "self-test-skip-post-wait-verify", "--first", "0", "--retry", "1"],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(p_ok.returncode, 0)
        self.assertTrue(json.loads(p_ok.stdout).get("ok"))

    def test_lock_split_pool_and_health_nonblocking_during_slow_ax_dispatch(self):
        """慢 dispatch 占着 ax_ui.lock 时，pool_status / health / resolve_mount / release_slot 仍 <0.5s 返回。"""
        import threading
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        c1, c2 = "sidebar.conversation.c_lock_01", "sidebar.conversation.c_lock_02"
        self._write_pool({
            c1: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
            c2: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 2.0, "reserved_until": time.time() + 999},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_DISPATCH_DELAY")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_DISPATCH_DELAY"] = "1.5"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub_holder = {}
            t = threading.Thread(target=lambda: sub_holder.update(daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Slow dispatch"})))
            t.start()
            time.sleep(0.25)

            t0 = time.monotonic()
            ps = daemon.handle_rpc("pool_status", {})
            hl = daemon.handle_rpc("health", {})
            rm = daemon.handle_rpc("resolve_mount", {"dir": str(self.proj_app)})
            rel = daemon.handle_rpc("release_slot", {"conv_id": c2})
            elapsed = time.monotonic() - t0
            self.assertTrue(ps["ok"] and hl["ok"] and rm["ok"] and rel["ok"])
            self.assertLess(elapsed, 0.8, f"非 UI RPC 被 ax_ui.lock 阻塞过久: {elapsed:.2f}s")
            t.join(timeout=5.0)
            self.assertTrue(sub_holder.get("ok"), sub_holder)
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_active_in_progress_task_auto_extends_incrementally_and_continue_failure_bounds(self):
        """in_progress=True 刷新 last_activity_ts 按小步长渐进延时；continue-conv 连续失败 3 次后干净退出不死循环。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        c1, c2 = "sidebar.conversation.c_ext_01", "sidebar.conversation.c_cont_02"
        self._write_pool({
            c1: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
            c2: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 2.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH", "FAKE_CONTINUE_FAIL", "GEMINI_DOCK_EXTEND_STEP_SEC", "GEMINI_APP_ACTIVE_WINDOW_SECS", "GEMINI_DOCK_IDLE_CONTINUE_SEC", "GEMINI_DOCK_POLL_TICK_SEC", "GEMINI_DOCK_POLL_FILE_SEC")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        os.environ["GEMINI_DOCK_EXTEND_STEP_SEC"] = "0.6"
        os.environ["GEMINI_APP_ACTIVE_WINDOW_SECS"] = "2.0"
        os.environ["GEMINI_DOCK_POLL_TICK_SEC"] = "0.2"
        os.environ["GEMINI_DOCK_POLL_FILE_SEC"] = "0.1"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Long active", "timeout": 0.1})
            self.assertTrue(sub["ok"], sub)
            rec = daemon._tasks[sub["task_id"]]
            rec.deadline_ts = rec.started_ts + 0.35
            rec.max_deadline_ts = rec.started_ts + 2.5
            rec.last_result_growth_ts = rec.started_ts - 10.0
            rec.last_growth_ts = rec.started_ts - 10.0
            time.sleep(0.95)
            self.assertEqual(rec.status, "running")
            self.assertGreaterEqual(rec.extended, 1)
            self.assertLess(rec.deadline_ts - rec.started_ts, 2.0)
            daemon.handle_rpc("cancel_task", {"task_id": sub["task_id"]})

            os.environ["FAKE_HOLD_DISPATCH"] = "0"
            os.environ["FAKE_CONTINUE_FAIL"] = "1"
            os.environ["GEMINI_DOCK_IDLE_CONTINUE_SEC"] = "0.2"
            # Write partial result without DONE via FAKE_STREAM_SLOW
            os.environ["FAKE_STREAM_SLOW"] = "1"
            sub2 = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Continue fail"})
            self.assertTrue(sub2["ok"], sub2)
            w2 = daemon.handle_rpc("wait_task", {"task_id": sub2["task_id"], "max_wait_sec": 6.0})
            self.assertTrue(w2["done"], w2)
            self.assertEqual(w2["status"], "failed", w2)
        finally:
            os.environ.pop("FAKE_STREAM_SLOW", None)
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_queued_task_records_dispatch_seconds_and_queue_wait_sec(self):
        """排队任务出队成功时正确落盘 dispatch_seconds 与 queue_wait_sec。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid = "sidebar.conversation.c_qmetric_01"
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH", "FAKE_DISPATCH_DELAY")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            s1 = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Hold 1", "no_reserve": True})
            s2 = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Queued 2", "no_reserve": True, "queue_if_busy": True})
            self.assertEqual(s1["status"], "running")
            self.assertEqual(s2["status"], "queued")
            os.environ["FAKE_HOLD_DISPATCH"] = "0"
            os.environ["FAKE_DISPATCH_DELAY"] = "0.15"
            time.sleep(0.35)
            daemon.handle_rpc("cancel_task", {"task_id": s1["task_id"]})
            w2 = daemon.handle_rpc("wait_task", {"task_id": s2["task_id"], "max_wait_sec": 6.0})
            self.assertTrue(w2["done"], w2)
            st2 = json.loads((self.state_dir / "tasks" / f"{s2['task_id']}-daemon.json").read_text(encoding="utf-8"))
            self.assertGreater(st2.get("dispatch_seconds", 0.0), 0.0, st2)
            self.assertGreater(st2.get("queue_wait_sec", 0.0), 0.0, st2)
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_mcp_followup_forwards_queue_params_and_wait_until_done_and_wait_any(self):
        """MCP wait 默认 until_done 不被中间 delta 唤醒；wait_any 并发回收；followup 透传队列参数。"""
        c1, c2 = "sidebar.conversation.c_mcp_w1", "sidebar.conversation.c_mcp_w2"
        self._write_pool({
            c1: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
            c2: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 2.0},
        })
        env = self._env([self.parent_dev], extra={"FAKE_STREAM_SLOW": "1"})
        proc = subprocess.Popen(
            [sys.executable, str(MCP_BIN)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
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
            self.assertIn("wait_any", [t["name"] for t in r_list["result"]["tools"]])

            s1 = json.loads(call_mcp(2, "tools/call", {"name": "submit", "arguments": {"dir": str(self.proj_app), "brief_text": "Stream 1", "no_reserve": True}})["result"]["content"][0]["text"])
            s2 = json.loads(call_mcp(3, "tools/call", {"name": "submit", "arguments": {"dir": str(self.proj_app), "brief_text": "Stream 2", "no_reserve": True}})["result"]["content"][0]["text"])
            self.assertTrue(s1["ok"] and s2["ok"])

            # until_done should NOT wake up immediately on "Line 1\n", waits full max_wait_sec=0.4
            t0 = time.monotonic()
            w_until = json.loads(call_mcp(4, "tools/call", {"name": "wait", "arguments": {"task_id": s1["task_id"], "max_wait_sec": 0.4}})["result"]["content"][0]["text"])
            self.assertGreaterEqual(time.monotonic() - t0, 0.35)
            self.assertFalse(w_until["done"])

            # stream mode wakes up immediately with delta
            w_stream = json.loads(call_mcp(5, "tools/call", {"name": "wait", "arguments": {"task_id": s1["task_id"], "max_wait_sec": 2.0, "wait_mode": "stream"}})["result"]["content"][0]["text"])
            self.assertIn("Line 1", w_stream["delta"])

            # Finish s1 only -> wait_any returns s1 immediately
            Path(s1["result_path"]).write_text("Line 1\nDONE\n", encoding="utf-8")
            w_any = json.loads(call_mcp(6, "tools/call", {"name": "wait_any", "arguments": {"task_ids": [s1["task_id"], s2["task_id"]], "max_wait_sec": 3.0}})["result"]["content"][0]["text"])
            self.assertTrue(w_any["any_done"])
            self.assertEqual(w_any["first_completed"]["task_id"], s1["task_id"])

            call_mcp(7, "tools/call", {"name": "cancel", "arguments": {"task_id": s2["task_id"]}})

            # followup forwards queue_if_busy / priority / serialize_repo_writes
            r_fu = call_mcp(8, "tools/call", {
                "name": "followup",
                "arguments": {
                    "conv_id": c1, "dir": str(self.proj_app), "text": "Followup",
                    "queue_if_busy": True, "priority": 2, "serialize_repo_writes": False,
                },
            })
            self.assertFalse(r_fu["result"].get("isError"), r_fu)
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)

    def test_cli_wait_and_gc_and_direct_mode_preserves_machine_id(self):
        """geminidock wait / gc 子命令正常，且直连模式写回 conv_pool.json 保留 machine_id。"""
        cid = "sidebar.conversation.c_cli_wg_01"
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "machine_id": "mac-test-1", "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        env = self._env([self.parent_dev], extra={"GEMINI_DOCK_MACHINE_ID": "mac-test-1", "GEMINI_APP_RUN_NO_DAEMON": "1"})
        p_direct = subprocess.run(
            [str(CLI_BIN), "--dir", str(self.proj_app), "--brief", str(self.brief), "--task-root", "mount", "--no-reserve", "--timeout", "1", "--poll", "0.2"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p_direct.returncode, 0, p_direct.stderr)
        pool_after = json.loads((self.state_dir / "conv_pool.json").read_text(encoding="utf-8"))
        self.assertEqual(pool_after["conversations"][cid].get("machine_id"), "mac-test-1")

        # Daemon mode: submit + CLI `wait` + `gc`
        env_d = self._env([self.parent_dev], extra={"GEMINI_DOCK_MACHINE_ID": "mac-test-1"})
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        client = geminidockd.DaemonClient(self.state_dir)
        old_env = {k: os.environ.get(k) for k in ("GEMINI_APP_RUN_STATE_DIR", "GEMINI_APP_RUN_HELPER_BIN", "FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS")}
        os.environ.update({"GEMINI_APP_RUN_STATE_DIR": str(self.state_dir), "GEMINI_APP_RUN_HELPER_BIN": str(self.helper), "FAKE_HELPER_LOG": str(self.log_file), "FAKE_CONNECTED_FOLDERS": json.dumps([str(self.parent_dev)])})
        try:
            sub = client.call("submit_task", {"dir": str(self.proj_app), "brief_text": "CLI wait test", "no_reserve": True})
            self.assertTrue(sub["ok"], sub)
            p_wait = subprocess.run([str(CLI_BIN), "wait", sub["task_id"], "--timeout", "10", "--json"], env=env_d, capture_output=True, text=True)
            self.assertEqual(p_wait.returncode, 0, p_wait.stderr)
            self.assertEqual(json.loads(p_wait.stdout)["status"], "done")

            old_json = self.state_dir / "tasks" / "old-task.json"
            old_json.write_text(json.dumps({"task_id": "old-task", "status": "done"}), encoding="utf-8")
            old_ts = time.time() - 10 * 86400
            os.utime(old_json, (old_ts, old_ts))
            p_gc = subprocess.run([str(CLI_BIN), "gc", "--keep-days", "7", "--json"], env=env_d, capture_output=True, text=True)
            self.assertEqual(p_gc.returncode, 0, p_gc.stderr)
            self.assertGreaterEqual(json.loads(p_gc.stdout)["removed_task_files"], 1)
            self.assertFalse(old_json.exists())
        finally:
            try:
                client.call("shutdown", {}, timeout_sec=2.0, auto_start=False)
            except Exception:
                pass
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_slot_governance_max_turns_backup_mb_stale_and_cooldown_auto_heal(self):
        """超过 max_turns 或 backup_mb 标记 stale 降权；prepare-pool --rotate-stale 轮换；冷却失败槽自动恢复。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid_stale = "sidebar.conversation.c_stale_01"
        cid_fresh = "sidebar.conversation.c_fresh_02"
        cid_cool = "sidebar.conversation.c_cool_03"
        cid_big = "sidebar.conversation.c_big_04"
        gemini_tasks_dir = self.tmp / "gemini_tasks"
        big_backup = gemini_tasks_dir / "c_big_04" / "backup"
        big_backup.mkdir(parents=True)
        (big_backup / "huge.bin").write_bytes(b"x" * (2 * 1024 * 1024))
        self._write_pool({
            cid_stale: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 10, "last_used_ts": 1.0, "last_done": True, "last_outcome": "done"},
            cid_fresh: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 1, "last_used_ts": 2.0, "last_done": True, "last_outcome": "done"},
            cid_cool: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": time.time() - 10.0, "last_done": False, "last_outcome": "cancelled"},
            cid_big: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 3.0, "last_done": True, "last_outcome": "done"},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "GEMINI_DOCK_MAX_SLOT_TURNS", "GEMINI_DOCK_FAILED_SLOT_COOLDOWN_SEC", "GEMINI_DOCK_GEMINI_TASKS_DIR", "GEMINI_DOCK_MAX_SLOT_BACKUP_MB")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["GEMINI_DOCK_MAX_SLOT_TURNS"] = "8"
        os.environ["GEMINI_DOCK_FAILED_SLOT_COOLDOWN_SEC"] = "1.0"
        os.environ["GEMINI_DOCK_GEMINI_TASKS_DIR"] = str(gemini_tasks_dir)
        os.environ["GEMINI_DOCK_MAX_SLOT_BACKUP_MB"] = "1.0"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            ps = daemon.handle_rpc("pool_status", {})
            self.assertTrue(ps["conversations"][cid_stale]["stale"])
            self.assertTrue(ps["conversations"][cid_big]["stale"])
            self.assertEqual(ps["conversations"][cid_big]["stale_reason"], "backup_size_exceeded")
            self.assertFalse(ps["conversations"][cid_fresh]["stale"])
            # _reap_dead_leases_unlocked auto-healed cid_cool
            self.assertTrue(ps["conversations"][cid_cool]["last_done"])
            self.assertEqual(ps["conversations"][cid_cool]["last_outcome"], "done")

            with daemon._locked_pool() as p_snap:
                _m, pref, ex = daemon._select_candidates(p_snap, str(self.proj_app), str(self.parent_dev), [str(self.parent_dev)])
            self.assertIn(cid_fresh, pref)
            self.assertNotIn(cid_stale, pref)
            self.assertNotIn(cid_big, pref)
            self.assertIn(cid_stale, ex)
            self.assertIn(cid_big, ex)

            prep = daemon.handle_rpc("prepare_pool", {"dir": str(self.parent_dev), "count": 1, "rotate_stale": True})
            self.assertTrue(prep["ok"], prep)
            self.assertIn(cid_stale, prep["rotated_ids"])
            ps2 = daemon.handle_rpc("pool_status", {})
            self.assertNotIn(cid_stale, ps2["conversations"])
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_clean_repo_fallback_updates_git_info_exclude_not_gitignore(self):
        """exact mount 回落 .gemini-task/ 时幂等写入 .git/info/exclude 而不改 .gitignore。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        (self.proj_app / ".git" / "info").mkdir(parents=True)
        (self.proj_app / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
        daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
        daemon._create_task_dir(self.proj_app, str(self.proj_app), clean_repo=True)
        daemon._create_task_dir(self.proj_app, str(self.proj_app), clean_repo=True)
        excl = (self.proj_app / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        self.assertEqual(excl.splitlines().count(".gemini-task/"), 1)
        self.assertEqual((self.proj_app / ".gitignore").read_text(encoding="utf-8"), "node_modules/\n")

    def test_daemon_ping_version_mtime_log_and_task_mem_ttl(self):
        """ping 返回 version/code_mtime；daemon.log 持久化；终态任务过 TTL 从内存回收但磁盘仍可查。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid = "sidebar.conversation.c_ttl_01"
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "GEMINI_DOCK_TASK_MEM_TTL_SEC")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["GEMINI_DOCK_TASK_MEM_TTL_SEC"] = "1.0"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            p = daemon.handle_rpc("ping", {})
            self.assertEqual(p["version"], geminidockd.DAEMON_VERSION)
            self.assertGreater(p["code_mtime"], 0.0)

            sub = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "TTL test", "no_reserve": True})
            w = daemon.handle_rpc("wait_task", {"task_id": sub["task_id"], "max_wait_sec": 3.0})
            self.assertTrue(w["done"])
            daemon._tasks[sub["task_id"]].finished_ts = time.time() - 5.0
            daemon._maintenance_tick(time.time())
            self.assertNotIn(sub["task_id"], daemon._tasks)
            fb = daemon.handle_rpc("task_status", {"task_id": sub["task_id"]})
            self.assertTrue(fb["ok"])
            self.assertEqual(fb["status"], "done")
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        # Verify DaemonClient.ensure_running() creates non-empty daemon.log
        log_state = self.tmp / "log_state"
        log_state.mkdir()
        client = geminidockd.DaemonClient(log_state)
        old_env2 = {k: os.environ.get(k) for k in ("GEMINI_APP_RUN_STATE_DIR", "GEMINI_APP_RUN_HELPER_BIN", "FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS")}
        os.environ.update({"GEMINI_APP_RUN_STATE_DIR": str(log_state), "GEMINI_APP_RUN_HELPER_BIN": str(self.helper), "FAKE_HELPER_LOG": str(self.log_file), "FAKE_CONNECTED_FOLDERS": json.dumps([str(self.parent_dev)])})
        try:
            client.ensure_running()
            log_file_p = log_state / "daemon.log"
            self.assertTrue(log_file_p.is_file() and log_file_p.stat().st_size > 0)
        finally:
            try:
                client.call("shutdown", {}, timeout_sec=2.0, auto_start=False)
            except Exception:
                pass
            for k, v in old_env2.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_docs_and_ci_mcp_tool_contract(self):
        """mcp_server.TOOLS 全量工具名与 docs/reference.md 及 .github/workflows/ci.yml 保持一致。"""
        sys.path.insert(0, str(WORK_DIR))
        import mcp_server
        tool_names = [t["name"] for t in mcp_server.TOOLS]
        self.assertEqual(len(tool_names), 12)
        ref_doc = (WORK_DIR / "docs" / "reference.md").read_text(encoding="utf-8")
        ci_doc = (WORK_DIR / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        for name in tool_names:
            self.assertIn(name, ref_doc, f"docs/reference.md 缺少 MCP 工具 {name}")
            self.assertIn(f'"{name}"', ci_doc, f"ci.yml 缺少 MCP 工具 {name}")

    def test_ax_busy_pool_status_health_resolve_mount_under_half_sec(self):
        """AXWorker 忙碌时，pool_status(include_health+dir) / health / resolve_mount 均在 <0.5s 内返回。"""
        import threading
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        c1 = "sidebar.conversation.c_fast_01"
        self._write_pool({
            c1: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_DISPATCH_DELAY")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_DISPATCH_DELAY"] = "1.5"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub_holder = {}
            t = threading.Thread(target=lambda: sub_holder.update(daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Slow AX"})))
            t.start()
            for _ in range(50):
                if daemon.ax.is_busy():
                    break
                time.sleep(0.02)
            self.assertTrue(daemon.ax.is_busy(), "AXWorker 未进入忙碌状态")

            t0 = time.monotonic()
            ps = daemon.handle_rpc("pool_status", {"include_health": True, "dir": str(self.proj_app)})
            hl = daemon.handle_rpc("health", {})
            rm = daemon.handle_rpc("resolve_mount", {"dir": str(self.proj_app)})
            elapsed = time.monotonic() - t0

            self.assertTrue(ps["ok"] and isinstance(ps.get("health"), dict) and isinstance(ps.get("resolve_mount"), dict), ps)
            self.assertTrue(hl["ok"] and rm["ok"])
            self.assertLess(elapsed, 0.5, f"AX 忙碌时非 UI 查询总耗时 {elapsed:.3f}s >= 0.5s")
            t.join(timeout=5.0)
            self.assertTrue(sub_holder.get("ok"), sub_holder)
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_queue_backoff_no_spin_and_slot_release_wakes_immediately(self):
        """队列退避不空转（2.2s 内最多重试 <=2 次），释槽后立即唤醒派发 (<0.6s)。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid = "sidebar.conversation.c_backoff_01"
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH", "FAKE_DISPATCH_DELAY")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            s1 = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Hold slot", "no_reserve": True})
            self.assertEqual(s1["status"], "running", s1)

            dispatch_attempts = []
            orig_try = daemon._try_dispatch_record

            def spy_try(rec, lock_timeout_sec=10.0):
                res = orig_try(rec, lock_timeout_sec=lock_timeout_sec)
                if rec.brief_text == "Queued backoff":
                    dispatch_attempts.append((time.monotonic(), res[0], res[3].get("queue_reason")))
                return res

            daemon._try_dispatch_record = spy_try
            s2 = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Queued backoff", "no_reserve": True, "queue_if_busy": True})
            self.assertEqual(s2["status"], "queued", s2)
            rec2 = daemon._tasks[s2["task_id"]]
            self.assertGreaterEqual(rec2.retry_backoff_sec, 1.5)

            time.sleep(2.2)
            # 1 initial submit attempt + at most 1 backoff retry in 2.2s (no 1s spin storm)
            self.assertLessEqual(len(dispatch_attempts), 2, f"队列空转过多: {dispatch_attempts}")

            os.environ["FAKE_HOLD_DISPATCH"] = "0"
            t_rel = time.monotonic()
            daemon.handle_rpc("cancel_task", {"task_id": s1["task_id"]})
            deadline = time.monotonic() + 1.5
            while rec2.status == "queued" and time.monotonic() < deadline:
                time.sleep(0.02)
            wake_sec = time.monotonic() - t_rel
            self.assertNotEqual(rec2.status, "queued", "释槽后未唤醒排队任务")
            self.assertLess(wake_sec, 0.6, f"释槽后唤醒过慢: {wake_sec:.3f}s")
            w2 = daemon.handle_rpc("wait_task", {"task_id": s2["task_id"], "max_wait_sec": 5.0})
            self.assertTrue(w2["done"], w2)
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_clean_repo_task_dir_relocates_when_effective_mount_narrows(self):
        """当父目录与子目录同时已连接，且 conv_id 挂载在子目录时，task_dir 必须重定位到子目录 .gemini-task 下且 prompt 不含 ../。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid_child = "sidebar.conversation.c_child_01"
        self._write_pool({
            cid_child: {"mount_dir": str(self.proj_app.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev), str(self.proj_app)])
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            # 1) Explicit conv_id mounted at child while resolve_mount could pick parent/child
            s1 = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Child slot test", "conv_id": cid_child, "clean_repo": True})
            self.assertTrue(s1["ok"], s1)
            w1 = daemon.handle_rpc("wait_task", {"task_id": s1["task_id"], "max_wait_sec": 5.0})
            self.assertEqual(w1["status"], "done", w1)
            self.assertTrue(w1["result_path"].startswith(str(self.proj_app.resolve())), w1)

            # 2) Direct _ensure_task_dir_under_mount relocation from parent .geminidock-tasks to child .gemini-task
            old_dir = self.parent_dev / ".geminidock-tasks" / "t_reloc"
            old_dir.mkdir(parents=True, exist_ok=True)
            (old_dir / "brief.md").write_text("reloc brief", encoding="utf-8")
            rec = geminidockd.TaskRecord(
                "t_reloc", self.proj_app, str(self.parent_dev.resolve()),
                old_dir, old_dir / "brief.md", old_dir / "result.md",
                cid_child, "default", 5.0, True, self.state_dir / "tasks" / "t_reloc-daemon.json",
            )
            daemon._ensure_task_dir_under_mount(rec, str(self.proj_app.resolve()))
            self.assertTrue(os.path.realpath(str(rec.task_dir)).startswith(os.path.realpath(str(self.proj_app))), rec.task_dir)
            self.assertTrue((rec.task_dir / "brief.md").is_file())
            self.assertFalse(old_dir.exists())
            prompt = daemon._build_prompt(rec.project_dir, str(self.proj_app.resolve()), rec.task_dir, followup=False)
            self.assertNotIn("../", prompt)
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_daemon_in_progress_resets_no_progress_continues_and_final_verify_before_exit_16(self):
        """in_progress=True 重置 no_progress_continues；达到续跑上限前做最终实时复核，仍在运行则不误判 exit 16。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid = "sidebar.conversation.c_ip_reset"
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH", "FAKE_FINAL_POLL_TICK_BUSY", "GEMINI_DOCK_IDLE_CONTINUE_SEC", "GEMINI_DOCK_POLL_TICK_SEC", "GEMINI_DOCK_EMPTY_RESULT_QUIET_SEC")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        os.environ["FAKE_FINAL_POLL_TICK_BUSY"] = "1"
        os.environ["GEMINI_DOCK_IDLE_CONTINUE_SEC"] = "0.1"
        os.environ["GEMINI_DOCK_POLL_TICK_SEC"] = "0.1"
        os.environ["GEMINI_DOCK_EMPTY_RESULT_QUIET_SEC"] = "0"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Long thinking"})
            self.assertTrue(sub["ok"], sub)
            rec = daemon._tasks[sub["task_id"]]
            rec.no_progress_continues = 1
            daemon._process_poll_result(rec, {"conv_found": True, "in_progress": True, "needs_attention": False}, time.time(), 0.1, 300.0)
            self.assertEqual(rec.no_progress_continues, 0)

            rec.no_progress_continues = geminidockd.MAX_CONTINUE_COUNT
            base_t = time.time() + 1.0
            rec.last_activity_ts = base_t
            rec.last_result_growth_ts = base_t
            rec.last_continue_attempt_ts = base_t
            daemon._process_poll_result(rec, {"conv_found": True, "in_progress": False, "needs_attention": False}, base_t + 10.0, 0.1, 300.0)
            self.assertEqual(rec.status, "running", "最终实时复核为 in_progress 时不应误判 exit 16")
            self.assertEqual(rec.no_progress_continues, 0)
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

    def test_daemon_failed_or_mount_mismatch_slots_do_not_trap_queue_and_stay_disqualified(self):
        """池内只有 failed/mount_mismatch 槽位时，不卡死在 queued(pool_busy)，且 invalid_convs 标记 mount_mismatch 永久不自愈。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid = "sidebar.conversation.c_mm_01"
        self._write_pool({
            cid: {
                "mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "",
                "turns": 1, "last_used_ts": 1.0, "last_done": False, "last_outcome": "mount_mismatch",
            },
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_DISPATCH_INVALID_CONVS")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_DISPATCH_INVALID_CONVS"] = json.dumps([cid])
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            with daemon._locked_pool() as pool:
                self.assertFalse(daemon._reap_dead_leases_unlocked(pool))
                self.assertEqual(pool["conversations"][cid]["last_outcome"], "mount_mismatch")
                _, pref, _ = daemon._select_candidates(pool, str(self.proj_app), str(self.parent_dev.resolve()), [str(self.parent_dev)])
                self.assertEqual(pref, [])

            sub = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Should fail fast not queue", "queue_if_busy": True})
            self.assertFalse(sub["ok"], sub)
            self.assertNotEqual(sub.get("status"), "queued")
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_daemon_maybe_sent_never_retries_dispatch_or_increments_continue_fails(self):
        """daemon 遇到 MAYBE_SENT 时不重派也不累计 continue_send_fails。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid = "sidebar.conversation.c_ms_01"
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_DISPATCH_MAYBE_SENT", "FAKE_CONTINUE_MAYBE_SENT", "FAKE_HOLD_DISPATCH")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_DISPATCH_MAYBE_SENT"] = "1"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Maybe sent dispatch"})
            self.assertFalse(sub["ok"], sub)
            self.assertIn("MAYBE_SENT", sub["error"])
            logs = [json.loads(ln) for ln in self.log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len([x for x in logs if x.get("cmd") == "dispatch"]), 1)

            os.environ.pop("FAKE_DISPATCH_MAYBE_SENT", None)
            os.environ["FAKE_HOLD_DISPATCH"] = "1"
            os.environ["FAKE_CONTINUE_MAYBE_SENT"] = "1"
            sub2 = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Maybe sent continue"})
            self.assertTrue(sub2["ok"], sub2)
            rec2 = daemon._tasks[sub2["task_id"]]
            base_t2 = time.time() + 1.0
            rec2.last_activity_ts = base_t2
            rec2.last_result_growth_ts = base_t2
            rec2.last_continue_attempt_ts = base_t2
            daemon._process_poll_result(rec2, {"conv_found": True, "in_progress": False, "needs_attention": False}, base_t2 + 10.0, 0.1, 300.0)
            self.assertEqual(rec2.continue_send_fails, 0)
            self.assertEqual(rec2.continue_count, 1)
            daemon.handle_rpc("cancel_task", {"task_id": sub2["task_id"]})
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_daemon_batch_poll_transient_timeout_keeps_batch_poll_enabled(self):
        """batch-poll 偶发超时(code=124)不应永久禁用 _batch_poll_supported。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid = "sidebar.conversation.c_bp_to"
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH", "FAKE_BATCH_POLL_TIMEOUT_ONCE", "GEMINI_DOCK_POLL_TICK_SEC")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        os.environ["FAKE_BATCH_POLL_TIMEOUT_ONCE"] = "1"
        os.environ["GEMINI_DOCK_POLL_TICK_SEC"] = "0.15"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Timeout once"})
            self.assertTrue(sub["ok"], sub)
            time.sleep(0.5)
            self.assertTrue(daemon.ax._batch_poll_supported)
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

    def test_mcp_status_task_id_and_dispatch_wait_seconds_and_queued_conv_id(self):
        """mcp_server.py 支持 status(task_id=...)、dispatch(wait_seconds=...) 及排队任务完成后返回真实 conv_id。"""
        sys.path.insert(0, str(WORK_DIR))
        import mcp_server
        cid = "sidebar.conversation.c_mcp_q"
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        env = self._env([self.parent_dev], extra={"FAKE_HOLD_DISPATCH": "1"})
        old_env = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        mcp_server.STATE_DIR = self.state_dir
        try:
            d_res = mcp_server._run_daemon_dispatch(str(self.proj_app), "Hold in bg", 5.0, wait_seconds=0.3)
            self.assertFalse(d_res.get("isError"), d_res)
            d_obj = json.loads(d_res["content"][0]["text"])
            self.assertEqual(d_obj["status"], "running", d_obj)
            tid = d_obj["task_id"]

            st_res = mcp_server._run_status(task_id=tid)
            self.assertFalse(st_res.get("isError"), st_res)
            st_obj = json.loads(st_res["content"][0]["text"])
            self.assertEqual(st_obj["task_id"], tid)
            self.assertEqual(st_obj["conv_id"], cid)

            mcp_server.DaemonClient(self.state_dir).call("cancel_task", {"task_id": tid}, timeout_sec=5.0)
        finally:
            try:
                mcp_server.DaemonClient(self.state_dir).call("shutdown", {}, timeout_sec=2.0, auto_start=False)
            except Exception:
                pass
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_daemon_auto_prepare_on_empty_pool_uses_widest_ancestor_mount(self):
        """零槽位时 auto_prepare=True 自动挑选最宽已授权父目录建槽并完成派发。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        self._write_pool({})
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_DISPATCH_EMPTY_ONCE")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev), str(self.proj_app)])
        os.environ["FAKE_DISPATCH_EMPTY_ONCE"] = "1"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub = daemon.handle_rpc("submit_task", {
                "dir": str(self.proj_app),
                "brief_text": "Auto prepare test",
                "auto_prepare": True,
                "no_reserve": True,
            })
            self.assertTrue(sub.get("ok"), sub)
            self.assertTrue(sub.get("auto_prepared_slot"), sub)
            self.assertEqual(os.path.realpath(sub["mount_dir"]), str(self.parent_dev.resolve()))
            logs = [json.loads(ln) for ln in self.log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            prep_logs = [e for e in logs if e.get("cmd") == "prepare-pool-slot"]
            self.assertEqual(len(prep_logs), 1, logs)
            self.assertEqual(os.path.realpath(prep_logs[0]["dir"]), str(self.parent_dev.resolve()))
            daemon.handle_rpc("wait_task", {"task_id": sub["task_id"], "max_wait_sec": 5.0})
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_daemon_model_quota_cooldown_routes_strongest_to_neon(self):
        """Neon 触及限额后，冷却期内 strongest/neon 请求直接路由到 carbon:xhigh，免重复撞限额。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid = "sidebar.conversation.c_quota_01"
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_DISPATCH_QUOTA_FALLBACK", "GEMINI_DOCK_MODEL_COOLDOWN_SEC")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_DISPATCH_QUOTA_FALLBACK"] = "1"
        os.environ["GEMINI_DOCK_MODEL_COOLDOWN_SEC"] = "600"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            s1 = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Plan 1", "mode": "plan", "no_reserve": True})
            self.assertTrue(s1.get("ok"), s1)
            daemon.handle_rpc("wait_task", {"task_id": s1["task_id"], "max_wait_sec": 5.0})
            self.assertIn("neon", daemon._active_model_cooldowns())

            os.environ["FAKE_DISPATCH_QUOTA_FALLBACK"] = "0"
            s2 = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Plan 2", "mode": "plan", "no_reserve": True})
            self.assertTrue(s2.get("ok"), s2)
            self.assertEqual(s2.get("model_name"), "carbon:xhigh")
            self.assertEqual(s2.get("model_routed_from"), "strongest")
            daemon.handle_rpc("wait_task", {"task_id": s2["task_id"], "max_wait_sec": 5.0})
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_daemon_select_candidates_prefers_fresh_ancestor_over_stale_exact(self):
        """精确挂载槽位已老化(stale)时，优先选择新鲜(fresh)祖先父目录暖槽。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid_stale_exact = "sidebar.conversation.c_stale_exact"
        cid_fresh_anc = "sidebar.conversation.c_fresh_anc"
        self._write_pool({
            cid_stale_exact: {"mount_dir": str(self.proj_app.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 12, "last_used_ts": 1.0},
            cid_fresh_anc: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 1, "last_used_ts": 1.0},
        })
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            with daemon._locked_pool() as pool:
                eff_mount, pref, excl = daemon._select_candidates(
                    pool,
                    str(self.proj_app),
                    str(self.proj_app.resolve()),
                    [str(self.parent_dev), str(self.proj_app)],
                )
            self.assertEqual(eff_mount, str(self.parent_dev.resolve()))
            self.assertEqual(pref, [cid_fresh_anc])
            self.assertIn(cid_stale_exact, excl)
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()

    def test_daemon_task_profile_auto_context_and_git_delivery_summary(self):
        """自动注入画像协议与 Git 上下文，并在 wait_task 返回 changed_files / diff_stat / followup_recommended。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        subprocess.run(["git", "-C", str(self.proj_app), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_app), "config", "user.email", "t@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_app), "config", "user.name", "Tester"], check=True, capture_output=True)
        tracked = self.proj_app / "app.py"
        tracked.write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.proj_app), "add", "app.py"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_app), "commit", "-m", "init"], check=True, capture_output=True)

        cid = "sidebar.conversation.c_prof_01"
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub_res = daemon.handle_rpc("submit_task", {
                "dir": str(self.proj_app),
                "brief_text": "请联网检索并核实官方文档",
                "mode": "plan",
                "no_reserve": True,
            })
            self.assertEqual(sub_res.get("task_type"), "research")
            daemon.handle_rpc("cancel_task", {"task_id": sub_res["task_id"]})

            sub_imp = daemon.handle_rpc("submit_task", {
                "dir": str(self.proj_app),
                "brief_text": "修改 app.py",
                "mode": "default",
                "no_reserve": True,
            })
            self.assertEqual(sub_imp.get("task_type"), "implement")
            with daemon._tasks_lock:
                rec = daemon._tasks[sub_imp["task_id"]]
            brief_written = rec.brief_path.read_text(encoding="utf-8")
            self.assertIn("【执行协议·高质量工程实现】", brief_written)
            self.assertIn("【项目实时上下文】", brief_written)
            tracked.write_text("x = 2\n", encoding="utf-8")
            rec.result_path.write_text("已修改 app.py\nDONE\n", encoding="utf-8")
            w = daemon.handle_rpc("wait_task", {"task_id": sub_imp["task_id"], "max_wait_sec": 5.0})
            self.assertEqual(w.get("status"), "done", w)
            self.assertIn("app.py", w.get("changed_files") or [])
            self.assertIn("1 file changed", w.get("diff_stat") or "")
            self.assertTrue(w.get("followup_recommended"))
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_daemon_bare_done_triggers_single_empty_result_recovery(self):
        """result.md 仅写了 DONE 且正文为空时自动触发 1 轮交付自检补全。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid = "sidebar.conversation.c_bare_01"
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_BARE_DONE_ONCE", "GEMINI_DOCK_POLL_FILE_SEC")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_BARE_DONE_ONCE"] = "1"
        os.environ["GEMINI_DOCK_POLL_FILE_SEC"] = "0.1"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Bare done check", "no_reserve": True})
            self.assertTrue(sub.get("ok"), sub)
            w = daemon.handle_rpc("wait_task", {"task_id": sub["task_id"], "max_wait_sec": 8.0})
            self.assertEqual(w.get("status"), "done", w)
            self.assertIn("Result Turn 2", w.get("result") or "")
            logs = [json.loads(ln) for ln in self.log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            cont_logs = [e for e in logs if e.get("cmd") == "continue-conv"]
            self.assertEqual(len(cont_logs), 1, logs)
            self.assertIn("交付自检补全", cont_logs[0]["prompt"])
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_daemon_idle_maintenance_rotates_stale_slot_and_skips_draft(self):
        """空闲维护在无草稿时静默轮换老化槽位并补充暖槽，有草稿时跳过不破坏输入。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid_stale = "sidebar.conversation.c_idle_stale"
        self._write_pool({
            cid_stale: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 12, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HAS_DRAFT", "GEMINI_DOCK_ENABLE_IDLE_MAINT", "GEMINI_DOCK_IDLE_ROTATE_INTERVAL_SEC")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["GEMINI_DOCK_ENABLE_IDLE_MAINT"] = "1"
        os.environ["GEMINI_DOCK_IDLE_ROTATE_INTERVAL_SEC"] = "10"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            os.environ["FAKE_HAS_DRAFT"] = "1"
            daemon._idle_pool_maintenance(time.time() + 100.0)
            with daemon._locked_pool() as p1:
                self.assertIn(cid_stale, p1.get("conversations", {}))

            os.environ["FAKE_HAS_DRAFT"] = "0"
            daemon._idle_pool_maintenance(time.time() + 200.0)
            with daemon._locked_pool() as p2:
                self.assertNotIn(cid_stale, p2.get("conversations", {}))
                self.assertGreaterEqual(len(p2.get("conversations", {})), 1)
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_write_scope_disjoint_runs_same_repo_in_parallel_and_overlap_serializes(self):
        """同仓互不重叠 write_scope 写任务真并发，重叠 write_scope 自动串行排队。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        c1, c2, c3 = "sidebar.conversation.c_ws_1", "sidebar.conversation.c_ws_2", "sidebar.conversation.c_ws_3"
        self._write_pool({
            c1: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
            c2: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 2.0},
            c3: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 3.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            t1 = daemon.handle_rpc("submit_task", {
                "dir": str(self.proj_app), "brief_text": "Edit src/a.py", "write_scope": ["src/a.py"], "no_reserve": True,
            })
            t2 = daemon.handle_rpc("submit_task", {
                "dir": str(self.proj_app), "brief_text": "Edit src/b.py", "write_scope": ["src/b.py"], "no_reserve": True,
            })
            t3 = daemon.handle_rpc("submit_task", {
                "dir": str(self.proj_app), "brief_text": "Also edit src/a.py", "write_scope": ["src/a.py"], "no_reserve": True,
            })
            self.assertEqual(t1.get("status"), "running", t1)
            self.assertEqual(t2.get("status"), "running", t2)
            self.assertEqual(t3.get("status"), "queued", t3)
            self.assertEqual(t3.get("queue_reason"), "same_repo_write_busy", t3)
            for tid in (t1["task_id"], t2["task_id"], t3["task_id"]):
                daemon.handle_rpc("cancel_task", {"task_id": tid})
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_elastic_scale_up_expands_slots_for_parallel_lanes(self):
        """槽位全忙且开启 auto_scale=True 时自动弹性建槽，并发路无需排队等待。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        c1 = "sidebar.conversation.c_scale_1"
        self._write_pool({
            c1: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH", "GEMINI_DOCK_MAX_CONCURRENT_SLOTS")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        os.environ["GEMINI_DOCK_MAX_CONCURRENT_SLOTS"] = "4"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            s1 = daemon.handle_rpc("submit_task", {
                "dir": str(self.proj_app), "brief_text": "Lane 1", "write_scope": ["a.py"], "auto_scale": True, "no_reserve": True,
            })
            s2 = daemon.handle_rpc("submit_task", {
                "dir": str(self.proj_app), "brief_text": "Lane 2", "write_scope": ["b.py"], "auto_scale": True, "no_reserve": True,
            })
            self.assertEqual(s1.get("status"), "running", s1)
            self.assertEqual(s2.get("status"), "running", s2)
            self.assertTrue(s2.get("auto_prepared_slot"), s2)
            self.assertNotEqual(s1.get("conv_id"), s2.get("conv_id"))
            for tid in (s1["task_id"], s2["task_id"]):
                daemon.handle_rpc("cancel_task", {"task_id": tid})
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_host_verify_cmd_and_auto_repair_loop_passes_after_repair(self):
        """verify_cmd 首次失败后自动同会话修复，复验通过后返回 lane_status='repaired'。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        flag_py = self.proj_app / "flag.py"
        flag_py.write_text("ok = False\n", encoding="utf-8")
        cid = "sidebar.conversation.c_rep_01"
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_REPAIR_TARGET_FILE", "GEMINI_DOCK_POLL_FILE_SEC")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_REPAIR_TARGET_FILE"] = str(flag_py)
        os.environ["GEMINI_DOCK_POLL_FILE_SEC"] = "0.1"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub = daemon.handle_rpc("submit_task", {
                "dir": str(self.proj_app),
                "brief_text": "Fix flag.py",
                "verify_cmd": f"{sys.executable} -c 'import flag; assert flag.ok'",
                "max_repair_turns": 2,
                "no_reserve": True,
            })
            self.assertTrue(sub.get("ok"), sub)
            w = daemon.handle_rpc("wait_task", {"task_id": sub["task_id"], "max_wait_sec": 10.0})
            self.assertEqual(w.get("status"), "done", w)
            self.assertTrue(w.get("verify_ok"), w)
            self.assertEqual(w.get("repair_turns"), 1, w)
            self.assertEqual(w.get("lane_status"), "repaired", w)
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_write_scope_violation_detected_and_triggers_repair(self):
        """修改 write_scope 之外文件时自动检测越界并触发同会话修复。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        subprocess.run(["git", "-C", str(self.proj_app), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_app), "config", "user.email", "t@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_app), "config", "user.name", "Tester"], check=True, capture_output=True)
        (self.proj_app / "allowed.py").write_text("a = 1\n", encoding="utf-8")
        (self.proj_app / "forbidden.py").write_text("b = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.proj_app), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_app), "commit", "-m", "init"], check=True, capture_output=True)

        cid = "sidebar.conversation.c_viol_01"
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH", "GEMINI_DOCK_POLL_FILE_SEC")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        os.environ["GEMINI_DOCK_POLL_FILE_SEC"] = "0.1"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub = daemon.handle_rpc("submit_task", {
                "dir": str(self.proj_app),
                "brief_text": "Only touch allowed.py",
                "write_scope": ["allowed.py"],
                "max_repair_turns": 0,
                "no_reserve": True,
            })
            with daemon._tasks_lock:
                rec = daemon._tasks[sub["task_id"]]
            (self.proj_app / "forbidden.py").write_text("b = 999\n", encoding="utf-8")
            rec.result_path.write_text("done\nDONE\n", encoding="utf-8")
            w = daemon.handle_rpc("wait_task", {"task_id": sub["task_id"], "max_wait_sec": 8.0})
            self.assertEqual(w.get("lane_status"), "scope_violation", w)
            self.assertIn("forbidden.py", w.get("scope_violations") or [])
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_workspace_activity_liveness_prevents_premature_timeout_and_emits_progress(self):
        """工作区文件与 ~/.gemini/tasks 活动可刷新保活并实时推送 editing_files 进度。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        subprocess.run(["git", "-C", str(self.proj_app), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_app), "config", "user.email", "t@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_app), "config", "user.name", "Tester"], check=True, capture_output=True)
        (self.proj_app / "mod.py").write_text("v = 0\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.proj_app), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_app), "commit", "-m", "init"], check=True, capture_output=True)

        cid = "sidebar.conversation.c_live_01"
        gtasks = self.tmp / "gem_tasks"
        (gtasks / "c_live_01" / "workspace").mkdir(parents=True)
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH", "GEMINI_DOCK_GEMINI_TASKS_DIR")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        os.environ["GEMINI_DOCK_GEMINI_TASKS_DIR"] = str(gtasks)
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Live edit", "no_reserve": True})
            with daemon._tasks_lock:
                rec = daemon._tasks[sub["task_id"]]
            rec.last_activity_ts = time.time() - 50.0
            rec.no_progress_continues = 2
            (self.proj_app / "mod.py").write_text("v = 123456\n", encoding="utf-8")
            daemon._probe_task_workspace_activity(rec, time.time(), force=True)
            self.assertEqual(rec.no_progress_continues, 0)
            self.assertIn("mod.py", rec.live_changed_files)
            evs, _ = rec.snapshot_events(0)
            self.assertTrue(any(e.get("liveness") == "editing_files" for e in evs), evs)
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

    def test_fleet_run_dag_waves_cow_isolation_and_atomic_landing(self):
        """fleet_run 按波次并发执行 APFS CoW 隔离路，按 write_scope 原子回落并清理临时工作区。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        c1, c2 = "sidebar.conversation.c_fl_1", "sidebar.conversation.c_fl_2"
        self._write_pool({
            c1: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
            c2: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 2.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_COW_WRITE_MARKER", "GEMINI_DOCK_POLL_FILE_SEC")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_COW_WRITE_MARKER"] = "1"
        os.environ["GEMINI_DOCK_POLL_FILE_SEC"] = "0.1"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            res = daemon.handle_rpc("fleet_run", {
                "dir": str(self.proj_app),
                "isolation": "cow",
                "max_concurrency": 4,
                "lanes": [
                    {"id": "lane_a", "prompt": "Build A", "write_scope": ["mod_a.txt"]},
                    {"id": "lane_b", "prompt": "Build B", "write_scope": ["mod_b.txt"]},
                    {"id": "lane_review", "prompt": "Review all", "read_only": True, "depends_on": ["lane_a", "lane_b"]},
                ],
            })
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(res.get("waves"), 2, res)
            rep = daemon.handle_rpc("wait_fleet", {"fleet_id": res["fleet_id"], "max_wait_sec": 15.0})
            self.assertTrue(rep.get("done"), rep)
            self.assertTrue(rep.get("all_passed"), rep)
            self.assertTrue((self.proj_app / "mod_a.txt").is_file())
            self.assertTrue((self.proj_app / "mod_b.txt").is_file())
            ws_dir = self.parent_dev / ".geminidock-workspaces" / res["fleet_id"]
            self.assertFalse(ws_dir.exists())
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_acp_server_forwards_write_scope_verify_cmd_and_disjoint_parallel_lanes(self):
        """acp_server.py 透传 writeScope/verifyCmd/maxRepairTurns 并回传 lane_status/repair_turns。"""
        cid = "sidebar.conversation.c_acp_v3"
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        env = self._env([self.parent_dev])
        proc = subprocess.Popen(
            [sys.executable, str(ACP_BIN)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=env,
        )
        try:
            def send(obj):
                proc.stdin.write(json.dumps(obj) + "\n")
                proc.stdin.flush()

            def recv_until(target_id):
                while True:
                    ln = proc.stdout.readline()
                    self.assertTrue(ln, "ACP EOF")
                    msg = json.loads(ln)
                    if msg.get("id") == target_id:
                        return msg

            send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
            r1 = recv_until(1)
            self.assertEqual(r1["result"]["agentInfo"]["version"], "3.3.1")
            send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
            send({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(self.proj_app)}})
            sid = recv_until(2)["result"]["sessionId"]
            send({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {
                    "sessionId": sid,
                    "prompt": [{"type": "text", "text": "Implement module"}],
                    "_meta": {
                        "writeScope": ["src/"],
                        "verifyCmd": f"{sys.executable} -c 'print(123)'",
                        "maxRepairTurns": 1,
                    },
                },
            })
            r3 = recv_until(3)
            meta = r3["result"]["_meta"]
            self.assertEqual(meta["lane_status"], "passed", meta)
            self.assertEqual(meta["repair_turns"], 0, meta)
            self.assertTrue(meta["verify_ok"], meta)
            send({"jsonrpc": "2.0", "id": 4, "method": "session/close", "params": {"sessionId": sid}})
            recv_until(4)
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)

    def test_issue4_empty_result_quiet_window_blocks_continue_and_exit_16(self):
        """Issue #4: result.md 尚未生成或正文为空时，600s 静默窗口内不发 continue-conv 也不判 exit 16；有正文后恢复 30s 续跑。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid = "sidebar.conversation.c_issue4_01"
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH", "GEMINI_DOCK_IDLE_CONTINUE_SEC", "GEMINI_DOCK_EMPTY_RESULT_QUIET_SEC")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        os.environ["GEMINI_DOCK_IDLE_CONTINUE_SEC"] = "0.1"
        os.environ["GEMINI_DOCK_EMPTY_RESULT_QUIET_SEC"] = "600"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Deep thinking", "no_reserve": True})
            self.assertTrue(sub.get("ok"), sub)
            rec = daemon._tasks[sub["task_id"]]
            if rec.result_path.exists():
                rec.result_path.unlink()
            base_t = time.time() + 1.0
            rec.last_activity_ts = base_t - 50.0
            rec.last_result_growth_ts = base_t - 50.0
            daemon._process_poll_result(rec, {"conv_found": True, "in_progress": False, "needs_attention": False}, base_t, 0.1, 300.0)
            self.assertEqual(rec.status, "running")
            self.assertEqual(rec.no_progress_continues, 0)
            self.assertEqual(rec.continue_count, 0)

            rec.result_path.write_text("   \n\n", encoding="utf-8")
            daemon._process_poll_result(rec, {"conv_found": True, "in_progress": False, "needs_attention": False}, base_t + 1.0, 0.1, 300.0)
            self.assertEqual(rec.continue_count, 0)

            rec.result_path.write_text("已完成第 1 步分析\n", encoding="utf-8")
            os.utime(rec.result_path, (base_t - 50.0, base_t - 50.0))
            os.utime(rec.brief_path, (base_t - 50.0, base_t - 50.0))
            rec.last_activity_ts = base_t - 50.0
            rec.last_result_growth_ts = base_t - 50.0
            daemon._process_poll_result(rec, {"conv_found": True, "in_progress": False, "needs_attention": False}, base_t + 2.0, 0.1, 300.0)
            self.assertEqual(rec.continue_count, 1)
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

    def test_issue5_stale_slots_hard_excluded_and_auto_prepare_creates_fresh_slot(self):
        """Issue #5: 超过 max_turns/backup_mb 的旧槽彻底剔除出 preferred，auto_prepare=False 时拒绝叠加，auto_prepare=True 时自动建新槽。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid_stale = "sidebar.conversation.c_issue5_stale"
        self._write_pool({
            cid_stale: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 21, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            with daemon._locked_pool() as p_snap:
                _m, pref, excl = daemon._select_candidates(p_snap, str(self.proj_app), str(self.parent_dev), [str(self.parent_dev)])
            self.assertEqual(pref, [])
            self.assertIn(cid_stale, excl)

            fail_sub = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "No stale reuse", "auto_prepare": False})
            self.assertFalse(fail_sub.get("ok"), fail_sub)
            self.assertIn("老化槽位", fail_sub.get("error") or "")

            ok_sub = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Auto build fresh slot", "auto_prepare": True, "no_reserve": True})
            self.assertTrue(ok_sub.get("ok"), ok_sub)
            self.assertTrue(ok_sub.get("auto_prepared_slot"), ok_sub)
            self.assertNotEqual(ok_sub.get("conv_id"), cid_stale)
            daemon.handle_rpc("wait_task", {"task_id": ok_sub["task_id"], "max_wait_sec": 5.0})
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_v32_default_implement_uses_strongest_model_and_keep_still_works(self):
        """v3.2.0: implement (mode=default) 默认使用 strongest，[快] 用 fast，keep 保持不切换。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        self.assertEqual(geminidockd.detect_brief_model_request("普通编码任务", "", mode="default"), "strongest")
        self.assertEqual(geminidockd.detect_brief_model_request("普通规划任务", "", mode="plan"), "strongest")
        self.assertEqual(geminidockd.detect_brief_model_request("[快] 简单检查", "", mode="default"), "fast")
        self.assertEqual(geminidockd.detect_brief_model_request("编码任务", "keep", mode="default"), "")

    def test_v32_shared_concurrent_write_scope_excludes_peer_edits_and_defers_verify(self):
        """v3.2.0: shared 同仓并发时排除队友 write_scope 文件避免误判越界互删，且有并发写队友时不抢跑 verify_cmd。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        subprocess.run(["git", "-C", str(self.proj_app), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_app), "config", "user.email", "t@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_app), "config", "user.name", "Tester"], check=True, capture_output=True)
        (self.proj_app / "a.py").write_text("a = 1\n", encoding="utf-8")
        (self.proj_app / "b.py").write_text("b = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.proj_app), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_app), "commit", "-m", "init"], check=True, capture_output=True)

        self._write_pool({
            "sidebar.conversation.c_p1": {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
            "sidebar.conversation.c_p2": {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 2.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH", "GEMINI_DOCK_POLL_FILE_SEC")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        os.environ["GEMINI_DOCK_POLL_FILE_SEC"] = "0.08"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub_a = daemon.handle_rpc("submit_task", {
                "dir": str(self.proj_app),
                "brief_text": "Implement a.py",
                "write_scope": ["a.py"],
                "verify_cmd": f"{sys.executable} -c 'import sys; sys.exit(1)'",
                "no_reserve": True,
            })
            sub_b = daemon.handle_rpc("submit_task", {
                "dir": str(self.proj_app),
                "brief_text": "Implement b.py",
                "write_scope": ["b.py"],
                "no_reserve": True,
            })
            self.assertEqual(sub_a["status"], "running", sub_a)
            self.assertEqual(sub_b["status"], "running", sub_b)
            # 模拟两个并发队友各自改了自己的文件（甚至在 untracked 新目录里）
            (self.proj_app / "a.py").write_text("a = 2\n", encoding="utf-8")
            (self.proj_app / "b.py").write_text("b = 2\n", encoding="utf-8")
            Path(sub_a["result_path"]).write_text("updated a.py\nDONE\n", encoding="utf-8")
            wa = daemon.handle_rpc("wait_task", {"task_id": sub_a["task_id"], "max_wait_sec": 5.0})
            self.assertEqual(wa.get("status"), "done", wa)
            self.assertEqual(wa.get("scope_violations"), [], wa)
            self.assertEqual(wa.get("repair_turns"), 0, wa)
            self.assertEqual(wa.get("changed_files"), ["a.py"], wa)
            self.assertIsNone(wa.get("verify_ok"), wa)
            self.assertIn("deferred", wa.get("verify_output_tail") or "")
            daemon.handle_rpc("cancel_task", {"task_id": sub_b["task_id"]})
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_v32_cross_project_slot_affinity_and_fresh_slot_creation(self):
        """v3.2.0: 优先选同项目或全新 turns=0 槽位；跨项目可写任务遇旧项目已用槽时自动建新槽。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        proj_other = self.parent_dev / "other_repo"
        proj_other.mkdir(exist_ok=True)
        cid_other = "sidebar.conversation.c_aff_other"
        cid_same = "sidebar.conversation.c_aff_same"
        cid_fresh = "sidebar.conversation.c_aff_fresh"
        self._write_pool({
            cid_other: {"mount_dir": str(self.parent_dev.resolve()), "last_project_dir": str(proj_other.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 1, "last_used_ts": 1.0},
            cid_same: {"mount_dir": str(self.parent_dev.resolve()), "last_project_dir": str(self.proj_app.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 2, "last_used_ts": 2.0},
            cid_fresh: {"mount_dir": str(self.parent_dev.resolve()), "last_project_dir": str(proj_other.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 3.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            with daemon._locked_pool() as p_snap:
                _m, pref, _excl = daemon._select_candidates(p_snap, str(self.proj_app), str(self.parent_dev), [str(self.parent_dev)])
            # turns=0 绝对优先，其次同项目 c_aff_same，最后才是跨项目 c_aff_other
            self.assertEqual(pref, [cid_fresh, cid_same, cid_other])

            # 仅剩一个跨项目用过的槽位时，可写任务应自动新建洁净槽位
            self._write_pool({
                cid_other: {"mount_dir": str(self.parent_dev.resolve()), "last_project_dir": str(proj_other.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 2, "last_used_ts": 1.0},
            })
            sub = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "New project feature", "auto_prepare": True, "no_reserve": True})
            self.assertTrue(sub.get("ok"), sub)
            self.assertTrue(sub.get("auto_prepared_slot"), sub)
            self.assertNotEqual(sub.get("conv_id"), cid_other)
            daemon.handle_rpc("wait_task", {"task_id": sub["task_id"], "max_wait_sec": 5.0})
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_v32_task_type_no_false_research_and_high_quality_brief_protocol(self):
        """v3.2.0: 普通规划含文档/调研词不误判为 research，且 implement 协议不含最小改动敷衍诱导。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        self.assertEqual(geminidockd._detect_task_type("请阅读文档并做源码搜索与架构规划", "plan", ""), "plan")
        self.assertEqual(geminidockd._detect_task_type("【联网调研】查最新官方文档", "plan", ""), "research")
        brief = geminidockd._compose_enhanced_brief(
            "实现新模块",
            mode="default",
            task_type="implement",
            project_dir=self.proj_app,
            auto_context=True,
            is_followup=False,
        )
        self.assertIn("【执行协议·高质量工程实现】", brief)
        self.assertNotIn("坚持最小改动", brief)
        self.assertIn("严禁偷工减料", brief)

    def test_v32_cow_fleet_never_clobbers_unmodified_scope_and_runs_post_verify(self):
        """v3.2.0: cow 模式只回写实际修改过的文件（不覆盖未修改的 write_scope），并在全部波次完成后执行 post_verify_cmd。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        (self.proj_app / "mod_a.txt").write_text("existing-a\n", encoding="utf-8")
        (self.proj_app / "untouched.txt").write_text("original-untouched\n", encoding="utf-8")
        self._write_pool({
            "sidebar.conversation.c_cow_v32": {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            # 构造一个不做任何改动的 lane，验证不会盲目把旧文件盖回主仓，同时跑顶层 post_verify_cmd
            started = daemon.handle_rpc("fleet_run", {
                "dir": str(self.proj_app),
                "isolation": "cow",
                "verify_cmd": f"{sys.executable} -c 'import pathlib; assert pathlib.Path(\"untouched.txt\").read_text() == \"original-untouched\\n\"'",
                "lanes": [
                    {"id": "lane_noop", "prompt": "Check untouched", "write_scope": ["untouched.txt"]},
                ],
            })
            self.assertTrue(started.get("ok"), started)
            rep = {}
            for _ in range(15):
                rep = daemon.handle_rpc("wait_fleet", {"fleet_id": started["fleet_id"], "max_wait_sec": 3.0})
                if rep.get("done"):
                    break
            self.assertTrue(rep.get("done"), rep)
            self.assertTrue(rep.get("all_passed"), rep)
            self.assertTrue(rep.get("post_verify_ok"), rep)
            self.assertEqual(rep["lanes"][0]["changed_files"], [])
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_v32_empty_result_silence_window_recovers_with_gentle_prompt(self):
        """v3.2.0: 超过 180s 静默窗口且无工作区活动时发送温和落盘提醒（含 DONE 指引）。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd
        cid = "sidebar.conversation.c_quiet_v32"
        self._write_pool({
            cid: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "FAKE_HOLD_DISPATCH", "GEMINI_DOCK_IDLE_CONTINUE_SEC", "GEMINI_DOCK_EMPTY_RESULT_QUIET_SEC")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev)])
        os.environ["FAKE_HOLD_DISPATCH"] = "1"
        os.environ["GEMINI_DOCK_IDLE_CONTINUE_SEC"] = "0.1"
        os.environ["GEMINI_DOCK_EMPTY_RESULT_QUIET_SEC"] = "180"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            sub = daemon.handle_rpc("submit_task", {"dir": str(self.proj_app), "brief_text": "Gentle nudge", "no_reserve": True})
            rec = daemon._tasks[sub["task_id"]]
            if rec.result_path.exists():
                rec.result_path.unlink()
            now_t = time.time() + 250.0
            rec.last_activity_ts = now_t - 200.0
            rec.last_result_growth_ts = now_t - 200.0
            daemon._process_poll_result(rec, {"conv_found": True, "in_progress": False, "needs_attention": False}, now_t, 0.1, 300.0)
            self.assertEqual(rec.continue_count, 1)
            logs = [json.loads(ln) for ln in self.log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            conts = [x for x in logs if x.get("cmd") == "continue-conv"]
            self.assertTrue(conts, logs)
            self.assertIn("提醒：请把当前分析或实现结果写入", conts[-1]["prompt"])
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


    def test_v33_clean_state_prunes_polluted_slots_orphan_workspaces_and_preserves_busy(self):
        """v3.3.0: clean_state 清除 stale/failed/foreign/nested/legacy 脏槽、孤儿工作区与旧指标，严格保留活跃 busy 槽与活跃 fleet，并支持实时优化。"""
        sys.path.insert(0, str(WORK_DIR))
        import fleet_engine
        import geminidockd

        parent_real = os.path.realpath(str(self.parent_dev))
        app_real = os.path.realpath(str(self.proj_app))
        other_proj = self.parent_dev / "other_clean_proj"
        other_proj.mkdir(exist_ok=True)
        missing_dir = self.parent_dev / "deleted_proj"

        cid_busy = "sidebar.conversation.c_clean_busy"
        cid_fresh = "sidebar.conversation.c_clean_fresh"
        cid_stale = "sidebar.conversation.c_clean_stale"
        cid_failed = "sidebar.conversation.c_clean_failed"
        cid_foreign = "sidebar.conversation.c_clean_foreign"
        cid_nested = "sidebar.conversation.c_clean_nested"
        cid_legacy = "sidebar.conversation.c_clean_legacy"
        cid_missing = "sidebar.conversation.c_clean_missing"

        self._write_pool({
            cid_busy: {"mount_dir": parent_real, "last_project_dir": app_real, "status": "busy", "busy_pid": os.getpid(), "task_id": "t_live_busy", "turns": 1, "last_used_ts": 100.0},
            cid_fresh: {"mount_dir": parent_real, "last_project_dir": app_real, "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 90.0, "last_done": True, "last_outcome": "done"},
            cid_stale: {"mount_dir": parent_real, "last_project_dir": app_real, "status": "idle", "busy_pid": 0, "task_id": "", "turns": 12, "last_used_ts": 80.0, "last_done": True, "last_outcome": "done"},
            cid_failed: {"mount_dir": parent_real, "last_project_dir": app_real, "status": "idle", "busy_pid": 0, "task_id": "", "turns": 1, "last_used_ts": time.time(), "last_done": False, "last_outcome": "failed"},
            cid_foreign: {"mount_dir": parent_real, "machine_id": "other-mac", "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 70.0},
            cid_nested: {"mount_dir": app_real, "last_project_dir": app_real, "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 60.0},
            cid_legacy: {"mount_dir": parent_real, "status": "idle", "busy_pid": 0, "task_id": "", "turns": 2, "last_used_ts": 50.0, "last_done": True, "last_outcome": "done"},
            cid_missing: {"mount_dir": str(missing_dir), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 40.0},
        })

        ws_root = self.parent_dev / ".geminidock-workspaces"
        orphan_ws = ws_root / "fleet_dead_001"
        active_ws = ws_root / "fleet_alive_001"
        (orphan_ws / "lane-1").mkdir(parents=True, exist_ok=True)
        (active_ws / "lane-1").mkdir(parents=True, exist_ok=True)

        (self.state_dir / "helper_metrics.jsonl").write_text('{"ok":true}\n', encoding="utf-8")
        (self.state_dir / "lock_hold.jsonl").write_text('{"wait_sec":0.1}\n', encoding="utf-8")
        (self.state_dir / "stale.tmp").write_text("tmp", encoding="utf-8")
        old_task_json = self.state_dir / "tasks" / "old_task.json"
        old_task_json.parent.mkdir(parents=True, exist_ok=True)
        old_task_json.write_text('{"task_id":"old_task","status":"done"}', encoding="utf-8")
        old_ts = time.time() - 10 * 86400.0
        os.utime(old_task_json, (old_ts, old_ts))

        old_env = {k: os.environ.get(k) for k in ("FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS", "GEMINI_DOCK_ALLOW_LIVE_OPTIMIZE", "FAKE_MODEL_NAME")}
        os.environ["FAKE_HELPER_LOG"] = str(self.log_file)
        os.environ["FAKE_CONNECTED_FOLDERS"] = json.dumps([str(self.parent_dev), str(self.proj_app)])
        os.environ["FAKE_MODEL_NAME"] = "Hydrogen"
        daemon = None
        try:
            daemon = geminidockd.GeminiDockDaemon(self.state_dir, self.helper)
            # Mark t_live_busy as running in daemon._tasks & fleet_alive_001 as active fleet
            busy_rec = geminidockd.TaskRecord(
                task_id="t_live_busy",
                project_dir=self.proj_app,
                mount_dir=parent_real,
                task_dir=self.parent_dev / ".geminidock-tasks" / "t_live_busy",
                brief_path=self.parent_dev / ".geminidock-tasks" / "t_live_busy" / "brief.md",
                result_path=self.parent_dev / ".geminidock-tasks" / "t_live_busy" / "result.md",
                conv_id=cid_busy,
                mode="default",
                timeout_min=5.0,
                no_reserve=True,
                state_file=self.state_dir / "tasks" / "t_live_busy.json",
            )
            busy_rec.status = "running"
            daemon._tasks["t_live_busy"] = busy_rec

            frec = fleet_engine.FleetRecord(
                fleet_id="fleet_alive_001",
                repo_dir=self.proj_app,
                mount_dir=parent_real,
                isolation="cow",
                max_concurrency=2,
                waves={"lane-1": 1},
                lanes=[{"id": "lane-1"}],
                state_file=self.state_dir / "tasks" / "fleet_alive_001.json",
            )
            daemon.fleet._fleets["fleet_alive_001"] = frec

            # 1. dry_run should not modify anything
            dry = daemon.handle_rpc("clean_state", {"dry_run": True, "optimize_live": False})
            self.assertTrue(dry.get("ok"), dry)
            self.assertEqual(dry.get("removed_slots_count"), 6)
            self.assertEqual(dry.get("cleaned_workspaces"), [str(orphan_ws.resolve())])
            self.assertTrue(orphan_ws.exists())
            self.assertTrue((self.state_dir / "helper_metrics.jsonl").exists())

            # 2. real clean_state removes polluted slots & orphan ws, keeps busy & fresh & active fleet
            res = daemon.handle_rpc("clean_state", {"dry_run": False, "optimize_live": False})
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(res.get("removed_slots_count"), 6)
            self.assertFalse(orphan_ws.exists())
            self.assertTrue(active_ws.exists())
            self.assertFalse((self.state_dir / "helper_metrics.jsonl").exists())
            self.assertFalse((self.state_dir / "lock_hold.jsonl").exists())
            self.assertFalse((self.state_dir / "stale.tmp").exists())
            self.assertFalse(old_task_json.exists())

            pool_after = json.loads((self.state_dir / "conv_pool.json").read_text(encoding="utf-8"))["conversations"]
            self.assertEqual(set(pool_after.keys()), {cid_busy, cid_fresh})

            # 3. live optimize switches model to strongest and replenishes turns=0 warm slots to target=2
            daemon._tasks.pop("t_live_busy", None)
            self._write_pool({cid_fresh: pool_after[cid_fresh]})
            os.environ["GEMINI_DOCK_ALLOW_LIVE_OPTIMIZE"] = "1"
            opt_res = daemon.handle_rpc("clean_state", {"dry_run": False, "optimize_live": True, "warm_slots": 2})
            self.assertTrue(opt_res.get("ok"), opt_res)
            self.assertEqual(opt_res.get("optimize_skipped_reason"), "")
            self.assertTrue((opt_res.get("model_optimized") or {}).get("ok"), opt_res)
            self.assertEqual(len(opt_res.get("replenished_slots") or []), 1)
        finally:
            if daemon is not None:
                daemon._stop_event.set()
                daemon.ax.close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_v331_submit_wakeup_contract_and_wait_fleet_with_result_output(self):
        """v3.3.1: submit_task/fleet_run 明确返回 auto_push_notification=False 与 wait_command；wait_any 与 CLI wait 支持 fleet_id 并回传完整 result.md 正文。"""
        sys.path.insert(0, str(WORK_DIR))
        import geminidockd

        c1 = "sidebar.conversation.c_wup_01"
        self._write_pool({
            c1: {"mount_dir": str(self.parent_dev.resolve()), "status": "idle", "busy_pid": 0, "task_id": "", "turns": 0, "last_used_ts": 1.0},
        })
        env_d = self._env([self.parent_dev], extra={"GEMINI_DOCK_MACHINE_ID": "mac-wup-1"})
        client = geminidockd.DaemonClient(self.state_dir)
        old_env = {k: os.environ.get(k) for k in ("GEMINI_APP_RUN_STATE_DIR", "GEMINI_APP_RUN_HELPER_BIN", "FAKE_HELPER_LOG", "FAKE_CONNECTED_FOLDERS")}
        os.environ.update({
            "GEMINI_APP_RUN_STATE_DIR": str(self.state_dir),
            "GEMINI_APP_RUN_HELPER_BIN": str(self.helper),
            "FAKE_HELPER_LOG": str(self.log_file),
            "FAKE_CONNECTED_FOLDERS": json.dumps([str(self.parent_dev)]),
        })
        try:
            sub = client.call("submit_task", {"dir": str(self.proj_app), "brief_text": "Wakeup contract test", "no_reserve": True})
            self.assertTrue(sub.get("ok"), sub)
            self.assertIs(sub.get("auto_push_notification"), False)
            self.assertIn(sub["task_id"], str(sub.get("wait_command") or ""))
            self.assertIn("geminidock wait", str(sub.get("next_action_required") or ""))

            p_wait = subprocess.run([str(CLI_BIN), "wait", sub["task_id"], "--all", "--timeout", "15"], env=env_d, capture_output=True, text=True)
            self.assertEqual(p_wait.returncode, 0, p_wait.stderr)
            self.assertIn("status=done", p_wait.stdout)
            self.assertIn("conv_id=", p_wait.stdout)
            self.assertIn("--- RESULT ---", p_wait.stdout)
            self.assertIn("Result Turn 1", p_wait.stdout)

            # Fleet wakeup contract + wait_any / CLI wait support for fleet_*
            fl = client.call("fleet_run", {
                "dir": str(self.proj_app),
                "isolation": "shared",
                "lanes": [{"id": "lane-a", "prompt": "Check A", "read_only": True}],
            })
            self.assertTrue(fl.get("ok"), fl)
            self.assertIs(fl.get("auto_push_notification"), False)
            self.assertIn(fl["fleet_id"], str(fl.get("wait_command") or ""))
            self.assertIn("geminidock wait", str(fl.get("next_action_required") or ""))

            wa = client.call("wait_any", {"task_ids": [fl["fleet_id"]], "wait_all": True, "max_wait_sec": 15.0}, timeout_sec=20.0)
            self.assertTrue(wa.get("ok") and wa.get("all_done"), wa)
            self.assertEqual((wa.get("completed") or [{}])[0].get("fleet_id"), fl["fleet_id"])

            p_fw = subprocess.run([str(CLI_BIN), "wait", fl["fleet_id"], "--all", "--timeout", "15"], env=env_d, capture_output=True, text=True)
            self.assertEqual(p_fw.returncode, 0, p_fw.stderr)
            self.assertIn(fl["fleet_id"], p_fw.stdout)
            self.assertIn("--- RESULT ---", p_fw.stdout)
        finally:
            try:
                client.call("shutdown", {}, timeout_sec=2.0, auto_start=False)
            except Exception:
                pass
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
