# 多机一键安装 / 原地升级 GeminiDock v2.3.0 提示词（Grok Build / 通用 Agent）

将下面整段提示词直接粘贴到另一台 Mac（无论是全新安装，还是已安装 v1.x / v2.0.x / v2.1.0 / v2.2.0 需要原地升级）的 Agent 对话框中执行：

```text
在这台 Mac 上安装或原地升级 GeminiDock 到最新 v2.3.0（包含：双锁分离 AXWorker、Gemini 1.153 文件夹菜单适配与 chip 短路、O(1) 侧边栏/Backup Limit 查找、任务活动续期与无限阻塞修复、wait(until_done) / wait_any、stale 槽位自动轮换与 failed 冷却自愈、geminidock wait / gc、异步并发 12 工具 MCP v2 与 ACP v1 协议）：

1. 获取最新 v2.3.0 代码：
   - 如果 `~/.local/share/geminidock` 已存在，先备份本地旧配置（如有本地改动请 stash），然后 `git -C ~/.local/share/geminidock fetch --all && git -C ~/.local/share/geminidock checkout main && git -C ~/.local/share/geminidock pull --ff-only`；
   - 如果不存在，执行：
     `git clone https://github.com/miounet11/geminidock.git ~/.local/share/geminidock`
   - 若 GitHub 连接慢，再配置代理后重试。
2. 重新编译原生 Swift AX Helper 并安装 CLI + Daemon + ACP + MCP + 通用规则：
   `cd ~/.local/share/geminidock && ./install.sh`
   确认 `cat ~/.local/share/geminidock/VERSION` 输出 `2.3.0`，且 `~/.local/bin/gemini-ax-helper` 为最新编译产物（如果之前跑着旧版 `geminidockd` 守护进程，重新运行一次 `geminidock pool-status` 或让它按 VERSION 自动热重启，必要时执行 `geminidock daemon-stop` 后再 `geminidock pool-status`）。
3. 一键幂等更新全部已安装宿主的 MCP v2（12 工具）与命令规则（会自动按需合并/写入 Antigravity、Claude Code、Codex、Cursor、Clavue、OpenClaw，并覆盖旧版 v1/v2.0/v2.1/v2.2 规则块）：
   `~/.local/share/geminidock/scripts/install-command-rules.sh --all`
   `~/.local/share/geminidock/scripts/install-mcp.sh`
   同时确保 shell 启动文件（`~/.zshrc`）加载了 `scripts/shell-shortcuts.sh`，若已有旧版 source 行则无需重复追加。
4. 清理旧版遗留脏状态并做全套体检：
   - 如果此前有卡死的 failed/stale 槽位，执行：
     `geminidock release-slot --all-failed`
     `geminidock prepare-pool --rotate-stale`
     `geminidock gc`
   - 执行 `~/.local/share/geminidock/scripts/doctor.sh`，逐项检查：
     - macOS 辅助功能（Accessibility）权限是否已授权给终端与 `gemini-ax-helper`
     - `/Applications/Gemini.app` 是否存在且已登录、未锁屏（如果刚升级过 Gemini.app，建议 `⌘Q` 完整重启一次）
     - `~/.local/bin/geminidock`、`geminidockd`、`geminidock-acp`、`geminidock-mcp` 是否在 `PATH` 中且可执行
     - `geminidock pool-status` 是否返回本机独立 `machine_id` 与正常槽位
     - 各宿主（Antigravity / Codex / Claude Code / Cursor / Clavue / OpenClaw）的 MCP 与规则是否已更新到 `v2.3.0`
5. 冒烟验证：
   - 运行 `python3 -m unittest discover -s ~/.local/share/geminidock -p "test_*.py"` 确认全部测试通过
   - 运行 `~/.local/share/geminidock/scripts/install-mcp.sh --dry-run` 确认 12 工具 MCP 配置健康
   - 提醒我需要重启或重新打开的宿主客户端（如 Antigravity / Cursor / Claude Code / Codex）以加载新版 12 工具 MCP v2。

完成后给我一份简明结果报告（版本号、已更新的宿主列表、machine_id、doctor.sh 结果、测试结果、以及是否需要补充 macOS 辅助功能授权或重启宿主）。
```

升级完成后，这台新机器即可与你其他 Mac 共享同一套仓库和命令前缀（`gp:` / `gr:` / `g:` / `gf:` / `gm:` / `gs:`），通过异步 MCP `submit` + `wait(wait_mode="until_done")` / `wait_any` 自动队列、按 `machine_id` 隔离，互不抢槽。
