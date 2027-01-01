# 变更日志 (Changelog)

本项目所有重要变更均记录于此。

## [1.5.5] - 2027-01-01

### 生产故障修复
- **并发自动建槽空文件夹菜单（退出码 13）**：两路 MCP `dispatch` 间隔约 2 秒时，复用失败后会先释放 `dispatch.lock` 再自动建槽，兄弟进程的 `conv-status` / 派发可能插入改窗。同时文件夹菜单只要出现 `performAction` 就被当成已填充，路径项尚未写入时会误报「菜单为空」。现在复用失败后的自动建槽与空菜单重试都留在同一把派发锁内；菜单必须出现已授权路径才算就绪，未就绪则关闭菜单、退避后重开。拿到锁后若兄弟进程刚做过 UI 操作，会先短暂等待窗口安定。
- **`new_menu` 建槽漏报模型**：显式文件夹菜单派发路径原先不切换、不回读模型，任务状态里 `model_readable=false` 且 `model_tier` 为空。该路径现在与复用派发一样切换并回读模型；若 helper 仍未带回档位，CLI 会在持锁期间再跑一次 `read-model`。`read-model` 与派发读档对选择器做短重试；按钮自身无文案时再读子节点 `AXStaticText`。未改未知的新控件标签。

## [1.5.4] - 2027-01-01

### 编译修复
- **Swift 6.4 `JSONResult` 参数顺序**：`window-ready` 两处成员初始化把 `window_title` 放在 `gemini_running` 之后、把 `window_ready` / `window_hidden` 放在锁屏诊断字段之后，导致 `ax_helper.swift` 编译失败、每次调用退出码 15。已按结构体字段声明顺序重排，并新增 Linux 可跑的回归测试，在 macOS CI 不可用时也能拦住同类错误。

## [1.5.3] - 2026-12-31

### 生产故障修复
- **退出码 13 自动建槽**：目录已落在已连接父目录内、但没有空闲可复用会话时，默认自动建槽并重试 1 次，无人值守 `gappne` / `gappcar` 不必先手工 `prepare-pool`。`GEMINIDOCK_AUTO_SLOT=0` 可恢复仅预热池。目录确实未连接时，错误信息直接给出 `geminidock connect-folder --dir <父目录>` 与 `geminidock setup-roots`。
- **降低 dismiss-backup 锁争用**：备份上限检查改为全局冷却（默认 20 秒，可用 `GEMINIDOCK_DISMISS_BACKUP_COOLDOWN_SEC` 调整）；仅在检测到横幅或冷却到期时才抢 AX 锁。`pool-read` 不再在持锁期间做 App 重启，`pool-status` 改为只读池文件，避免堵住 `followup-dispatch`。
- **预防重启主窗口就绪**：重新拉起 Gemini.app 后按递增退避等待最多 30 秒，必要时恢复窗口可见性，确认主窗口就绪后才记 `last_restart_ok`；失败时输出窗口/锁屏诊断。
- **退出码 17 自动授权覆盖与日志**：补齐中英文文件夹/工具确认按钮与弹窗句式；只要看到确认弹窗就写结构化诊断日志（批准或跳过及原因）。
- 完整保留本分叉的 `gapp` / `gappne` / `gappcar` / `gapphy`、`--model ne|car|hy`、Clavue 45 秒等待上限、Grok 接入、`geminidock restore`、v1.4.5 唤醒/防休眠，以及 v1.5.2 侧栏展开与 followup 护栏。

## [1.5.2] - 2026-12-30

### 无人值守可靠性
- **按目录匹配的安全自动授权**：派发/等待期间若出现文件夹访问或工具权限确认，先核对弹窗文本与当前托管任务的目标目录名/路径（或已授权任务上下文），仅在匹配时后台点击「允许 / Allow」。无关弹窗一律不点。每次决策写入任务诊断日志。托管任务默认开启，可用 `GEMINIDOCK_AUTO_APPROVE=0` 关闭。
- **侧栏分组自动展开**：`ax_helper.swift` 在「全部 / All」会话分组收起或动画未完成时后台展开，并在槽位发现前复核侧栏读取结果，失败则重试后再报错。
- **降低 AX 争用**：`status` 轮询若任务输出文件在 90 秒内刚更新，且文件状态已能确认任务仍在运行，则跳过 AX 锁。轮询进程自己刷新的 `.alive` 不计入该窗口。可用 `GEMINI_APP_STATUS_AX_SKIP_SEC` 调整窗口。
- **followup 槽位复用冲突**：追问前核对该 `conv_id` 是否已被更新任务占用；若已复用则返回明确冲突说明，提示改用最新 `task_id` 或重新 `dispatch`。
- 完整保留本分叉的 `gapp` / `gappne` / `gappcar` / `gapphy`、`--model ne|car|hy`、Clavue 45 秒等待上限、Grok 接入、`geminidock restore`，以及 v1.4.5 唤醒/防休眠诊断。

## [1.5.1] - 2026-12-29

### 合并上游 v1.4.5
- 合并 [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock) `v1.4.5`（`e0f7c71`），纳入 v1.4.3–v1.4.5 稳定性修复，同时完整保留本分叉的 gapp 口令、Clavue / Grok 接入与 `geminidock restore`。
- **MCP 参数与状态**：后台进程已退出时 `status` 回报 `exited`；可选参数显式 `null` 回退默认值；非法参数返回 JSON-RPC `-32602`。Clavue 的 `GEMINI_APP_MCP_MAX_WAIT_SECONDS=45` 同步等待上限继续生效。
- **安装与辅助功能**：`install.sh` 支持在安装目录内安全原地重跑；收窄 Accessibility 扫描范围，降低 macOS 27.3 上的 stderr 噪音（`ax_helper.swift`、`install.sh`、`setup-mcp.sh`）。
- **空 MCP 配置**：空文件按 `{}` 处理；损坏 JSON 先备份再明确报错。Clavue 的 `~/.clavue/mcp.json` 使用同一套规则。
- **锁屏与唤醒**：免密屏保/熄屏宽限期内可安全唤醒，真密码锁屏则停止；修复 exit 11 唤醒竞态；长命令期间防二次息屏；失败时保留锁屏/休眠诊断。

## [1.5.0] - 2026-12-18

### 新增
- **gapp 口令**：`gapp` 沿用当前模型，`gappne` = Neon，`gappcar` = Carbon，`gapphy` = Hydrogen。CLI 与 MCP 的 `--model ne` / `car` / `hy` 在调用助手前换成菜单全名。
- **Clavue CLI 与 Grok 接入**：`setup-agent.sh --agent clavue|grok|all` 写入官方 `dispatch` / `followup` / `status`。Clavue 同步等待压到 45 秒，避免 60 秒调用上限掐掉 `task_id`。
- **`geminidock restore`**：清掉旧版命令前缀规则和工具缓存后，按官方用法重新接入宿主。

## [1.4.0] - 2026-12-16

### 新增
- **Google Colab 无头 GPU 运行模式（双模式升级）**：
  - `setup-colab.sh` 在独立隔离环境（`.cli-venv`）中安装官方 `googlecolab/google-colab-cli` 并创建 `~/.local/bin/colab` 软链（与浏览器版 `.venv` 依赖彻底隔离，新增 `--headless-only` 参数）；一次终端 `colab whoami` 授权存入系统钥匙串后，全程纯后台无头运行、无需打开浏览器标签页。
  - `colab_mcp_bridge.py` 升级为并发双模式 MCP 服务，保留原有浏览器 Notebook 工具并新增 6 个无头 GPU 工具：`colab_headless_status`、`colab_gpu_run`（`colab run` 一次性执行完自动释放 VM）、`colab_session_new`、`colab_session_exec`、`colab_session_stop` 与 `colab_file_op`（`ls` / `upload` / `download` / `rm` / `install`）；严格校验合法 GPU/TPU 型号防止静默回退 A100，未登录时快速返回清晰授权引导不卡死。
  - 更新 `skills/colab-gpu/SKILL.md`、`scripts/doctor.sh`（第 8 项同步检查无头 CLI 与登录态）、`uninstall.sh`、`docs/colab-mcp.md`、`README.md` 与 `test_colab_mcp_bridge.py`（扩充至 7 项双模式单测）。

## [1.3.1] - 2026-12-15

### 修复
- **防重复发送与重派（#9）**：移除 `inputAndSendPromptBackground` 发送未确认时的二次点击，延长单次确认窗口并在未确认时标记 `MAYBE_SENT`；`gemini-app-run` 遇到 `MAYBE_SENT` 时不再换新对话重派，避免同一任务重复发进两个对话。
- **修复 `pool_all_busy` 死循环狂点侧边栏与强拉起已关闭客户端（#10）**：
  - `ax_helper.swift` 精准区分「已登记槽位真实忙碌」与「已排除/目录不匹配的失效槽位」，新增 `invalid_convs` 回传失效槽位，不再把无关会话或坏槽位误判成 `pool_all_busy: true`。
  - `gemini-app-run` 对 `invalid_convs` 与 `followup` 命中防串话护栏的目录不匹配槽位自动标脏（`mount_mismatch`）踢出复用候选；为 `pool_all_busy` 增加最大重试次数（`GEMINI_APP_MAX_POOL_BUSY_RETRIES`，默认 `3`）与退避间隔（`GEMINI_APP_POOL_BUSY_RETRY_WAIT_SECS`，默认 `10s`）。
  - 重试循环与退避等待期间持续检查 `Gemini.app` 存活状态，用户手动关闭客户端后立即中止退出，不再强行拉起。

## [1.3.0] - 2026-12-14

### 新增与修复
- **MCP 并发非阻塞派发、防 3 分钟超时与按 ID 回收**（#6、#5）：
  - `dispatch` / `followup` 新增 `background`、`wait_seconds`（默认 `145s`，超时不杀进程平滑转 `running` 返回 `task_id` / `conv_id` / `pid`）与显式分钟参数别名 `timeout_min`；`status` 新增 `task_id` 参数直接返回结构化状态与最新 `result.md`。
  - `mcp_server.py` 改为并发工作线程处理 `tools/call`，同一 stdio 连接在长任务等待期间 `status` / `ping` 立即响应；分离 `stdout`/`stderr` 防日志干扰 `result_path`，使用全局递增序列 + UUID 命名防并发覆盖，并自动回收后台子进程杜绝僵尸进程。
- **零弹窗模型读取修复与后台切模型**（#7）：
  - 修复 `read-model` 用宽泛关键词误将 `project` 目录芯片识别为模型的问题，改为精准定位 `AXIdentifier == "tab_stop_model_selector"`。
  - 新增 `--model`、`GEMINI_APP_DEFAULT_MODEL` 与 MCP `model` 参数，通过 Gemini.app 菜单栏「下一个模型 / Next Model」零弹窗后台切换；目标不可用时自动恢复原模型并列出可选模型。
- **Codex MCP 长任务超时修复与幽灵槽位清理**（#8）：
  - `scripts/setup-agent.sh` 与 `examples/codex-config.toml` 默认写入 `tool_timeout_sec = 3600`，避免 Codex 默认 60s 切断长任务。
  - 预检（`filter_preferred_convs_live` / `cmd_run`）跳过侧边栏已删除的幽灵槽位（`gemini_running=true && conv_found=false`，同时保留主窗口暂时不可读的边界保护）。
- **Apple Silicon 遗留 Intel Python 兼容修复**（#4、#3）：
  - `scripts/setup-agent.sh` 与 `setup-colab.sh` 的 `resolve_python3()` 增加 `--version` 可运行校验，跳过 `Bad CPU type` 的旧 Intel `python3` 并将选中目录前置进 `PATH`。

## [1.2.0] - 2026-12-14

### 新增
- **Google Colab GPU 算力扩展（可选）**：基于 Google 官方 `googlecolab/colab-mcp` 新增一键安装脚本 `setup-colab.sh`、通用 stdio 桥接层 `colab_mcp_bridge.py`、`colab-gpu` Skill 与说明文档 `docs/colab-mcp.md`。
  - 使用 `uv` 在 `~/.local/share/geminidock/colab-mcp/.venv` 隔离安装 Python 3.13 运行时，避免 GUI 宿主找不到 `uvx` 与冷启动超时。
  - 透传官方原生工具及 `notifications/tools/list_changed`，同时静态暴露 `colab_connect`、`colab_status`、`colab_list_tools`、`colab_call_tool`，兼容不支持动态工具刷新的宿主（Antigravity / Codex / Cursor 等）。
  - `scripts/doctor.sh` 新增第 8 项可选 Colab GPU 扩展健康检查，`install.sh` / `uninstall.sh` 与 CI 同步集成并补充单元测试 `test_colab_mcp_bridge.py`。

## [1.1.2] - 2026-12-13

### 修复与改进
- **主动预防重启保护输入框草稿**：扩展 `composer-ready` 只读检测输入框未发送文本（不激活窗口、不碰剪贴板）；触发 20h 主动预防重启前若检测到草稿则直接跳过；慢速故障强制重启前将草稿自动落盘备份至 `/tmp/gemini-app-run-state/draft-backup-*.txt`（`0600` 权限）。
- **修复 `prepare-pool` 建槽后立即派活误判「进行中」与串话回退**：`prepare-pool-slot` 新增初始化完成后等待槽位真正进入空闲状态（最长 `25s`，可用 `GEMINI_APP_RUN_PREPARE_IDLE_WAIT_SEC` 调整），`cmd_prepare_pool` 同步兜底轮询；同时加固 `selectReusableMountedConversation`，切会话前严格等待目标侧栏项选中且未登记候选必须满足正文含完整挂载路径（与 `continue-conv` 防串话护栏一致）。
- **细化首次建槽文件夹菜单报错**：明确区分「目录已授权但菜单为空（Gemini.app 冷启动/窗口未唤醒）」「目录已授权但菜单不匹配」与「目录未授权」三种失败原因，减少误导。

## [1.1.1] - 2026-12-12

### 修复与改进
- **多账号已连接目录隔离**（PR #1）：无依赖解析 Gemini.app `account_config`（protobuf field 4 `active_user_alias`），按当前激活账号严格隔离读取 `<user_alias>_connected_folders_bookmarks`，支持 `GEMINI_APP_RUN_USER_ALIAS` / `GEMINI_APP_RUN_ACCOUNT_CONFIG` 环境变量覆盖，并在 `check`、`resolve-mount`、`doctor.sh` 中展示当前账号。
- **修正硬件与系统最低要求**：对齐官方 `/Applications/Gemini.app` 限制，明确仅支持 Apple Silicon (`arm64`) 与 macOS 15 (Sequoia)+；在 `install.sh` 与 `doctor.sh` 中加入架构与系统版本强校验。
- **补全核心文档与 FAQ**：在 `README.md` 与 `README.en.md` 新增工作原理与风控合规说明（明确非反代、不抓包）、模型思考强度限制与推荐分工表，并补齐合盖保活、多账号、默认模型切换、命令自动授权、并发与代理等高频 FAQ。
- **CI 稳定性与仓库卫生**：放宽 `test_conv_not_found_marks_app_state_lost_after_threshold` 的总超时窗口消除云端 Runner 抖动；将本地 `input/` 加入 `.gitignore`。

## [1.1.0] - 2026-12-12

### 新增
- **Agent 配置脚本**（`scripts/setup-agent.sh`）：自动配置 Antigravity、Codex（CLI & ChatGPT 桌面端）、Claude Code 与 Cursor，修改前自动备份 `.bak` 并锁定绝对路径 `python3` 与完整 `PATH`。
- **环境检查脚本**（`scripts/doctor.sh`）：检查 macOS 版本、CPU 架构、Python/`swiftc`、Gatekeeper 隔离属性、Gemini.app 状态、当前宿主应用 TCC 权限、已连目录、会话复用池、各宿主 MCP 实时握手以及可选 `desktop-commander` 网关。
- **一键干净卸载脚本**（`uninstall.sh`）：支持 `--dry-run` 与 `--all`。
- **GitHub Actions macOS CI**（`.github/workflows/ci.yml`）：自动校验 Swift 编译、Shell 语法与 Bash 3.2 UTF-8 安全、系统 Python 3.9 MCP 握手与全量单元测试。
- **完整中文优先文档体系**：默认中文 `README.md`、英文 `README.en.md`、四篇专题手册（`docs/setup.md`、`docs/agents.md`、`docs/network-mcp.md`、`docs/reference.md`）及 `examples/`。

### 修复
- **兼容 macOS 系统自带 Python 3.9**：为 `gemini-app-run`、`mcp_server.py`、`run_status.py` 补充 `from __future__ import annotations`，解决系统 `/usr/bin/python3`（3.9.6）报 `TypeError` 的问题。
- **修复 GUI 宿主极简 `PATH` 问题**：`mcp_server.py` 子进程自动补齐 `/opt/homebrew/bin`、`/usr/local/bin` 与 `~/.local/bin`。
- **跨架构（Apple Silicon / Intel）与 Gatekeeper 兼容**：`install.sh` 与 `gemini-app-run` 新增 `lipo -archs` 架构校验与临时文件原子重编，彻底规避下载包继承 `com.apple.quarantine` 弹窗。
- **修复 `ax_helper.swift` macOS 14+ 废弃警告**，实现 0 警告编译。
- **修复 macOS Bash 3.2 `set -u` 隐患**：修复 `install.sh` 中 `$CHECK_RC` 紧跟中文标点触发 `unbound variable` 的问题，并全量加固所有 Shell 脚本。
- **修复 `desktop-commander` 触发 `RegisterDevice code=13`**：在 `setup-mcp.sh` 内置 Schema 清洗包装器（17 核心工具、~9.6KB）并生成 `dc-bridge.sh`。

## [1.0.0] - 2026-12-11

### 新增
- 初始版本：零弹窗复用会话池派发引擎（`gemini-app-run`）、原生 Swift 辅助功能助手（`ax_helper.swift`）、stdio MCP 服务（`mcp_server.py`）、安装脚本（`install.sh`）与 `desktop-commander` 网关脚本（`setup-mcp.sh`）。
