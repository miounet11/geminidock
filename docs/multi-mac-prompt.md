# 多机一键安装 / 原地升级 GeminiDock v2.4.0 提示词（通用 Agent）

将下面整段提示词直接粘贴到另一台 Mac（无论是全新安装，还是已安装旧版需要原地升级）的 Agent 对话框中执行：

```text
在这台 Mac 上安装或原地升级 GeminiDock 到最新 v2.4.0（包含零槽位自动建槽、模型限额 15 分钟冷却自动绕行、空闲静默轮换老化槽位、任务画像 `task_type` 与 `gw:` 联网调研、自动注入 Git 上下文与交付 `changed_files`/`diff_stat`，以及全部防卡死/AX 稳定性修复与 4 层默认最佳实践）：

1. 获取最新 v2.4.0 源码（注意 `~/.local/share/geminidock` 是安装目录，不是 git 仓库）：
   - 先检查 `~/.local/src/geminidock` 或本机已有的 `miounet11/geminidock` git 仓库目录；
   - 若已有该仓库目录，先备份/stash 本地未提交改动（如有），然后执行：
     `git fetch --tags origin && git checkout main && git pull --ff-only origin main`
   - 若本机尚未克隆过，执行：
     `mkdir -p ~/.local/src && git clone https://github.com/miounet11/geminidock.git ~/.local/src/geminidock`
   - 确认 `cat VERSION` 输出 `2.4.0`（或 `git describe --tags --exact-match` 为 `v2.4.0`）。

2. 编译原生 Swift AX Helper 并原地安装（会自动停掉旧版 `geminidockd`、编译 `~/.local/share/geminidock/gemini-ax-helper`、预启动新版守护进程并跑 `gemini-app-run check`）：
   - 在源码目录执行：`bash install.sh`
   - 校验 `cat ~/.local/share/geminidock/VERSION` 输出 `2.4.0`。

3. 幂等更新全部已安装宿主的 MCP / ACP / Codex 超时配置 / Skill / v2.4.0 默认最佳实践全局规则（跑完后这台 Mac 上所有现有与未来项目都会自动按最佳实践运行）：
   - 执行：`bash ~/.local/share/geminidock/scripts/setup-agent.sh --agent all`

4. 清理历史坏槽并做全套体检与实时自检：
   - 执行：
     `~/.local/bin/geminidock release-slot --all-failed`
     `~/.local/bin/geminidock gc`
     `bash ~/.local/share/geminidock/scripts/doctor.sh`
   - 跑一次只读实时 AX & 守护进程健康检查：
     `~/.local/share/geminidock/gemini-ax-helper check`
     `~/.local/share/geminidock/gemini-ax-helper read-model`
     `~/.local/share/geminidock/gemini-ax-helper composer-ready --include-draft`
     `python3 -c 'import sys, json; sys.path.insert(0, "'"$HOME"'/.local/share/geminidock"); from geminidockd import DaemonClient; print(json.dumps(DaemonClient().call("health"), ensure_ascii=False))'`
   - 确认 `version` 为 `"2.4.0"`、`ok` 为 `true`，且 `doctor.sh` 未提示全局规则版本落后。

5. 冒烟验证（在源码目录）：
   - 运行 `python3 -m unittest test_geminidock_v2_acp_daemon.py` 与 `python3 -m unittest test_gemini_app_run.py`，确认全部通过。
   - 提醒我重启已打开的宿主应用（Antigravity / Codex / Claude Code / Cursor / Clavue）以加载新版 `mcp_server.py` 与全局规则。

完成后给我一份简明结果报告（`VERSION`、daemon `health` 版本与 `machine_id`、已更新的宿主列表、`doctor.sh` 与单测结果，以及是否需要补充 macOS 辅助功能授权或重启宿主）。
```
