# 多机一键安装 / 原地升级 GeminiDock v2.2.0 提示词（Grok Build / 通用 Agent）

将下面整段提示词直接粘贴到另一台 Mac（无论是全新安装，还是已安装 v1.x / v2.0.x / v2.1.0 需要原地升级）的 **Grok Build**（或 Antigravity / Clavue / Cursor）中执行一次，即可完成 `v2.2.0` 升级、多机 `machine_id` 隔离、命令前缀全局规则与全宿主接入：

```text
在这台 Mac 上安装或原地升级 GeminiDock 到最新 v2.2.0（https://github.com/miounet11/geminidock.git，含命令前缀全局规则 gp:/gr:/g:/gf:/gs:、10 任务异步排队与同仓写串行、多 Mac 同账号 machine_id 槽位隔离、两段式纯后台模型切换 set_model、常驻引擎 geminidockd、ACP v1 服务端 geminidock-acp 与异步并发 11 工具 MCP v2），并自动配置/更新本机已有的 Cursor、clavue、agy（Antigravity）、Grok Build（以及 Codex / Claude Code，如已安装）。完成后告诉我版本号、machine_id、已接好的宿主、自检结果以及还需要我手动点哪两下。

前置检查（不满足就停下来告诉我缺什么）：
- 必须是 Apple Silicon (arm64) + macOS 15 或更高版本
- 已安装并登录 /Applications/Gemini.app
- 已安装 python3 与 swiftc（不要运行 setup-mcp.sh，不要安装 desktop-commander）

安装 / 原地升级步骤：
1. 获取最新 v2.2.0 代码：
   - 如果本地已有 geminidock 仓库（例如 /tmp/geminidock-v2 或 ~/dev/geminicli 且 remote 为 miounet11/geminidock），先 `git fetch --tags origin && git checkout main && git pull --ff-only origin main`（若本地有冲突或非干净仓库，直接重新 `git clone https://github.com/miounet11/geminidock.git /tmp/geminidock-v2`）。
   - 如果没有本地仓库，执行：`git clone https://github.com/miounet11/geminidock.git /tmp/geminidock-v2`
2. 进入仓库目录执行安装/原地升级（会自动优雅停止旧版 geminidockd、用本机 swiftc 无警告重编 gemini-ax-helper、更新 ~/.local/share/geminidock 与 ~/.local/bin 软链）：
   cd <geminidock仓库目录>
   bash install.sh --add-path
   确认 `cat ~/.local/share/geminidock/VERSION` 输出 `2.2.0`，且 `~/.local/bin/{geminidock,gemini-app-run,geminidock-acp,geminidockd}` 均存在。
3. 一键幂等更新全部已安装宿主的 MCP v2（11 工具）、ACP Peer、Skill 与命令前缀全局规则（自动备份 .bak）：
   bash scripts/setup-agent.sh --agent all
   注意：绝不要把 gemini-app skill 放到 ~/.gemini/config/skills/（防止 Gemini App 套娃）。
4. 运行体检并确认 FAIL=0：
   bash ~/.local/share/geminidock/scripts/doctor.sh
5. 自动引导装载项目父目录 $HOME/dev 并预建暖槽（不乱连别的目录）：
   - 先运行 `geminidock resolve-mount --dir "$HOME/dev"`：
     - 如果还不是 `exact` 或 `parent`，直接运行 `geminidock connect-folder --dir "$HOME/dev" --wait-sec 120`（它会自动唤起 Gemini 官方文件夹选择框并等待我授权，并提示我：只要在弹框选中 `$HOME/dev` 点「选择」→「允许」，或者直接从 Finder 把 `$HOME/dev` 拖进 Gemini.app 窗口即可）。
     - 如果 `connect-folder` 返回退出码 12，提示我打开 `Gemini.app → ⌘, → 常规` 打开任务模式 / Mac 本地操作总开关，或直接从 Finder 把 `$HOME/dev` 拖入 Gemini.app 主窗口。
   - 一旦 `resolve-mount` 或 `connect-folder` 成功（退出码 0），紧接着自动检查 `gemini-app-run pool-status`：若 `$HOME/dev` 下空闲槽位不足 2 个，自动执行：
     `gemini-app-run prepare-pool --dir "$HOME/dev" --count 3`
6. 权限与连通性实测：
   - 若 `check` 或 `doctor.sh` 报退出码 10（辅助功能未授权）：执行 `open -R ~/.local/share/geminidock/gemini-ax-helper`，提醒我在「系统设置 → 隐私与安全性 → 辅助功能」开启 `gemini-ax-helper` 与对应宿主应用/终端（若升级过请先点 `-` 删除旧项再点 `+` 重加）。
   - 若报 `screen_locked: true`，提醒我解锁 Mac 屏幕后重试。
   - 如果本机装了 `clavue` 且 `$HOME/dev` 已挂载且未锁屏，运行：
     `clavue peers list --json | grep -A 5 gemini-desktop || true`
     `clavue acp-fleet probe --peer gemini-desktop --cwd "$HOME/dev" --timeout 90s --json`

最后用简短几行告诉我：
1. 安装后的 VERSION 与 git commit、`doctor.sh` 的 PASS/WARN/FAIL；
2. 哪些宿主已升级/接入成功（提醒我把 Cursor / Antigravity / Grok Build 等宿主 `⌘Q` 完全退出重开以加载新版 9 工具 MCP v2）；
3. `$HOME/dev` 挂载与暖槽数量、`clavue acp-fleet probe` 是否返回 `ok: true` / `PONG`（若未测则说明原因）；
4. 日常新对话怎么用（异步 MCP `submit` + `wait(max_wait_sec=45)`、Clavue 原生 ACP `gemini-desktop`、以及 CLI `--task-root mount` 保持仓库干净）。
```
