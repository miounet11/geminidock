# 变更日志 (Changelog)

本项目所有重要变更均记录于此。

## [2.0.1] - 2026-12-13

### 新增与改进
- **半自动引导式目录授权（`geminidock connect-folder --dir <目录>`）**：当目标父目录尚未连接时，自动切到 Gemini.app 任务模式并点击「文件夹 → 添加新文件夹…」直接唤起官方 `NSOpenPanel` 目录选择框（支持 `--wait-sec` 轮询等待用户点击「选择 → 允许」以及 `--check-only` 静默检查）；若无法切入任务模式，返回退出码 `12` 并明确提示在 `Gemini.app → ⌘, → 常规` 开启任务模式开关或直接从 Finder 拖入目录。
- **对齐 Gemini.app v1.153+ 真实界面入口**：全面修正 `README.md`、`README.en.md`、`MAIN-USE.md`、`docs/setup.md`、`docs/reference.md`、`docs/multi-mac-prompt.md` 与报错文案，移除已不存在的「设置 → 任务 → 关联的文件夹」旧路径，改为 `geminidock connect-folder` / Finder 拖拽进主窗口 / 新建任务「文件夹 → 添加新文件夹…」/ `⌘,` 搜索「关联的文件夹」。

## [2.0.0] - 2026-12-13

### 新增
- **常驻守护进程 `geminidockd`（Unix Socket + Swift `serve` 常驻模式）**：`ax_helper.swift` 新增 `serve` NDJSON 常驻模式与 `poll-tick` 单次轮询；`geminidockd.py` 维护优先级 AX 队列、`result.md` 增量流式事件订阅与自动续跑，消除每轮冷启 Swift 进程开销。
- **原生 ACP v1 服务端（`acp_server.py` / `geminidock-acp`）**：完整支持 `initialize`、`_clavue/health`、`session/new|load|resume|list|set_mode|set_config_option|prompt|steer|cancel|status|close` 与流式 `session/update`（`agent_message_chunk`）+ `_clavue/progress`；`setup-agent.sh` 自动注册 `~/.clavue/acp-peers/gemini-desktop.json`。
- **异步并发 MCP v2（9 工具）**：`mcp_server.py` 升级为 `ThreadPoolExecutor(max_workers=16)` 并发架构，新增 `submit`（非阻塞 ~1.7s 返回 `task_id`）、`wait`、`steer`、`cancel`、`pool_status`、`prepare_pool`，并保留向后兼容的 `dispatch`、`followup`、`status`，彻底规避 60s MCP 调用超时。
- **祖先暖槽降级与零仓库污染**：`gemini-app-run` 支持子目录自动降级复用已连接祖先目录（如 `~/dev`）暖槽、软抢占 `reserved` 槽位、`--no-reserve`、`release-slot` 立即释槽、`--task-root mount`（任务目录放到 `<mount>/.geminidock-tasks/` 保持目标 Git 仓干净）以及 `continue-conv --skip-post-wait`。
- **全宿主接入与多机升级方案**：`setup-agent.sh` 新增 `clavue` 与 `grok`（Grok Build），`install.sh` 升级时自动优雅关闭旧 `geminidockd` 并重编原生助手；新增 `VERSION`、`docs/multi-mac-prompt.md` 与 `test_geminidock_v2_acp_daemon.py`。

### 修复与加固（真机联调实测）
- **修复 `AXSplitGroup` `AXSplitter` 误匹配**：`ax_helper.swift` 的 `findSplitGroupChildren()` 过滤 `AXSplitter`，解决 `findContentContainer()` 落到分隔条导致正文与芯片检测失败的问题。
- **修复 SwiftUI 虚拟化侧栏句柄回收**：`listSidebarConversations()` 改为单趟遍历抓取 `id`/`desc`，并为 `preferredConvIds` 增加 `findSidebarConversationWithScroll` 滚动回退。
- **修复后台输入框与新槽位判定**：移除后台窗口 `AXTextArea` `kAXEnabledAttribute == false` 误判；`isSidebarConversationAlreadySelected()` 补充 `hasExactFolderChip` 校验；`selectReusableMountedConversation()` 轮询等待目录芯片渲染（最多 `0.6s`）。
- **新增锁屏快速失败诊断**：`isScreenLocked()` 检测 `CGSSessionScreenIsLocked=1`，锁屏时 `<10ms` 返回 `screen_locked: true` 提示，不再空等 14s。
- **多轮续跑与并发竞态加固**：`geminidockd.py` 修复 `_submit_task` `TOCTOU` 双重租约竞态与 `DaemonClient.ensure_running` 多客户端并发自启竞态，并在 `continue-conv` 遇到「仍在进行中」时自动重试；`acp_server.py` 与 `mcp_server.py` 补全 `-32700`/`-32600`/`-32603` 异常兜底、`subprocess.run` 超时与 `_safe_mtime`。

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
