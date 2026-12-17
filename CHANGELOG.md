# 变更日志 (Changelog)

本项目所有重要变更均记录于此。

## [3.3.1] - 2026-12-17

### 修复 `submit` 后宿主 Agent 干等无响应（自动唤醒契约 + `fleet wait` 支持）
- **后台自动唤醒契约 (`geminidockd.py` / `fleet_engine.py` / `mcp_server.py` / `templates/command-rules.md` / `skills/gemini-app/SKILL.md`)**：
  - `submit_task`（`running` 与 `queued`）及 `fleet_run` 返回字典新增 `auto_push_notification: false`、`wait_command` 与 `next_action_required`，明确告知宿主 Agent「MCP `submit` 不会主动推送完成通知，严禁结束回合干等」；
  - 加固 `mcp_server.py` 中 `submit` / `wait` / `wait_any` 描述及 6 大宿主全局规则：有终端的宿主拿到 `task_id` 后必须立即通过后台命令运行 `geminidock wait <task_id...> --all --timeout 1800` 等待自动唤醒，无终端宿主则循环调用 `wait(..., wait_mode="until_done", max_wait_sec=45)` 直至 `done=true`。
- **`wait_any` 与 `geminidock wait` 支持 `fleet_*` 与完整回传 (`geminidockd.py` / `fleet_engine.py` / `gemini-app-run`)**：
  - `geminidockd._task_snapshot_result` 识别 `fleet_` 前缀并路由至 `self.fleet.fleet_status`；`fleet_engine._run_fleet_coord` 结束时通知 `self.daemon._any_done_cond` 实现零延迟唤醒；
  - `cmd_wait` 非 `--json` 输出补全 `conv_id`、`model`、`changed_files`、`verify_ok`、`error` 与完整 `result.md` 正文（支持 `all_passed` / `wall_sec`），并每 60s 向 stderr 打印保活心跳。

## [3.3.0] - 2026-12-17

### 一键纯净升级与历史污染彻底清除
- **新增守护进程 `clean_state` RPC (`geminidockd.py`)**：
  - 严格保留活跃 `busy` 槽位与活跃 `fleet` 工作区，自动剔除 `stale`、失败/冷却/错配、跨机、`mount_dir` 失效、嵌套子挂载重复槽以及 v3.2 前未记录 `last_project_dir` 的跨项目历史脏槽；
  - 同时修复 `_try_dispatch_record` 中 `turns > 0` 且缺少 `last_project_dir` 时未触发跨项目新建洁净槽的漏网分支；
  - 自动清理孤儿 `.geminidock-workspaces/` APFS CoW 目录、过期/损坏 `tasks/*.json` 与 `.geminidock-tasks/*`、临时 `.tmp` / `draft-backup-*` / 死进程 `lock_queue/*`，并重置陈旧 `helper_metrics.jsonl` / `lock_hold.jsonl` 与内存冷却缓存；
  - 在空闲、未锁屏且 `composer_has_draft == False` 的安全条件下，自动将模型校准为 `strongest`（`Neon xhigh` 优先）并在最宽已授权父目录补齐全新 `turns=0` 暖槽。
- **新增 `geminidock clean` CLI（别名 `doctor-fix` / `repair`，快捷命令 `gclean` / `gfix`）**：
  - 支持 `--dry-run`、`--deep`、`--no-optimize`、`--keep-days`、`--warm-slots`、`--json`；
  - 清理错放 `~/.gemini/config/skills/gemini-app`、`$INSTALL_DIR/__pycache__` / `*.pyc` / `*.tmp`、失效或旧 `gemini-app-kit` 软链、非规范位置误放规则片段（`~/.gemini/GEMINI.md`、`~/.claude/CLAUDE.md`、`~/.cursorrules`、`~/.grok/GROK.md`，100% 保留用户原有规则）、白名单 `.bak`（`--deep` 或超过 7 天），并去重 `~/.zshrc` 等 shell 配置中的重复 PATH 与快捷脚本引用；
  - 精确识别滞留旧版 `mcp_server.py` 对应的父宿主应用名（如 `Cursor.app`）。
- **`geminidock upgrade` & `install.sh` 默认升级即净化**：升级完成后自动执行 `geminidock clean --upgrade-mode`（支持 `--no-clean` / `--deep` / `--no-optimize`），升级与体检一次到位；`mcp_server.py` 与 `ax_helper.swift` 保持零改动，继续支持零重启热生效与免重授 macOS TCC 权限。

## [3.2.0] - 2026-12-17

### 最高质量工程引擎（默认 Neon xhigh 编码 / 并发防互删 / 跨项目洁净新槽）
- **编码与规划统一默认最强模型 `strongest`（Neon xhigh 优先）**：`ax_helper.swift` 新增 `parseModelAndEffort` 与思考等级评分（步数上限扩至 `24`），`strongest` 优先选中 `Neon xhigh` / `Neon 超高` / `Neon 高` / `Neon`（支持空格与冒号后缀，如 `Neon xhigh` / `neon:xhigh` / `neon:medium`）；`detect_brief_model_request` 在 `mode="default"` 下默认返回 `strongest`，限额冷却自动路由至 `carbon:xhigh`。
- **修复 `shared` 并发 `write_scope` 互删代码与抢跑 `verify_cmd`**：
  - `geminidockd._git_status_snapshot` 改用 `git status --porcelain -uall` 展开未跟踪目录文件；
  - 新增 `_peer_write_scopes_for_repo`，自动从 `changed_files` 中排除同仓并发队友 `write_scope` 内文件，并在仍有活跃同仓写队友时自动延迟全仓 `verify_cmd`，杜绝误判越界与触发相互回滚；
  - `fleet_engine.py` 移除 `cow` 模式下无改动时的盲目文件回写，改为基于真实前后快照 `_snapshot_dir_meta` / `_diff_dir_meta` 精准回落，并支持 `fleet` 顶层集成 `post_verify_cmd`。
- **消除跨项目上下文污染**：`conv_pool.json` 记录 `last_project_dir` 亲和性（`turns==0` 优先 > 同项目 > 跨项目），`DEFAULT_MAX_SLOT_TURNS` 收紧至 `6`，跨项目可写任务在槽位未满时自动启用全新 `turns=0` 槽位。
- **净化任务分类与高质量 Prompt 协议**：收紧 `_detect_task_type` 对 `research` 的触发条件防止普通 `gp:` 误判联网；移除 `implement` 协议中诱导敷衍的「坚持最小改动」，替换为完整生产级实现要求；过滤 `.tmp-*` / `.bak` 噪音文件并消除 `acp_server.py` 与 `geminidockd.py` 的提示词冲突。
- **180s 智能空结果提醒 & 泄漏守护进程清理**：`DEFAULT_EMPTY_RESULT_QUIET_SEC` 调整为 `180s` 且结合 `last_activity_ts` 动态保护，超时后发送温和 `result.md` 落盘提醒；`install.sh` 尊重 `GEMINI_APP_RUN_USE_DAEMON=0` 并自动清理已失效临时 `--state-dir` 的泄漏守护进程。
- **质量优先全局规则重构**：更新 `templates/command-rules.md` / `SKILL.md` / `AGENTS-snippet.md`，取消“≥2 文件强拆多路”的硬性规定，回归「`gp:` 定契约 → `g:` 完整上下文高质量实现 → 宿主机集成验收 → `gf:` 修复」黄金闭环；`mcp_server.py` 保持不变，v3.1.0 机器跑 `geminidock upgrade` 可**零重启热升级**。

## [3.1.0] - 2026-12-16

### 真·一条命令安装、内置 `geminidock upgrade` 自升级与历史残留自愈
- **远程一行安装（`curl -fsSL .../install.sh | bash`）**：`install.sh` 整包封装为 `main()` 并内置管道自举，无本地源码时自动将仓库同步至 `~/.local/share/geminidock/src`（支持 GitHub Archive tarball 无 `git` 兜底），安装完成后自动幂等运行 `setup-agent.sh --agent all --allow-none`。
- **内置 `geminidock upgrade` / `update` / `version`**：在 `gemini-app-run` 与 `scripts/shell-shortcuts.sh`（`gupgrade`）新增原生自升级子命令，支持 `--check`、`--ref`、`--repo`、`--source-dir`、`--dry-run`、`--no-agents`、`--skip-doctor`、`--force-compile` 与 `--json`；从 `.install-meta.json` 追踪安装来源，永远不污染用户的开发仓库。
- **历史错误升级自愈**：
  - `install.sh` 新增同路径防自我覆盖保护、迁出误置安装目录的 `.git`、优雅停旧版 `geminidockd`、仅清理 `PPID=1` 真正孤儿进程（绝不误杀宿主应用活跃 MCP）、自动备份重置损坏的 `conv_pool.json`、清理历史错放 `~/.gemini/config/skills/gemini-app`。
  - `scripts/setup-agent.sh` 自动去重全局规则中重复的 `GEMINIDOCK_COMMANDS_BEGIN...END` 块与遗留无版本旧片段、去重 `~/.codex/config.toml` 中重复的 `[mcp_servers.gemini-app]` 表项、仅在内容变化时才写 `.bak` 备份。
  - `scripts/doctor.sh` 新增 `fleet_engine.py` 校验、`.install-meta.json` 展示与重复规则块检测。
- **智能免重启与 TCC 签名保护**：`install.sh` 通过 `cmp -s` 比对 `mcp_server.py` 与 `ax_helper.swift`——内容未变更时保留原文件时间戳并复用本机已编译的 `gemini-ax-helper`，既避免破坏 macOS 辅助功能签名，也避免每次升级误报“必须重启宿主”；`mcp_server.py` / `acp_server.py` / `geminidockd.py` 统一从 `VERSION` 动态读取版本号。

## [3.0.0] - 2026-12-16

### Clavue-ACP 同级高并发 Fleet 引擎与自动验收修复
- **新增 [fleet_engine.py](fleet_engine.py)（零第三方依赖）**：实现 DAG 波次拓扑校验、`write_scope` 冲突检测与越界审计、APFS Copy-on-Write (`cp -cR`) 隔离工作区（建在 `<mount>/.geminidock-workspaces/` 授权沙箱内）及原子回落，以及自动挂载 `~/.nvm`/Go/Homebrew PATH 的宿主机 `run_host_verify`。
- **同仓 `write_scope` 真并发 & 弹性扩槽**：`_has_running_write_on_repo` 基于 `write_scopes_conflict` 判断互斥，互不重叠写任务同仓真并发；槽位全忙时自动弹性建槽（默认上限 `6` 并发，暖槽目标 `4`、空闲上限 `6`）。
- **宿主机 `verify_cmd` + 自动修复闭环**：`_watch_task` 在交付 `DONE` 后自动执行 `write_scope` 越界审计与宿主机 `verify_cmd`，未通过时自动带报错或越界清单同会话发起 `continue-conv` 修复（默认最多 `2` 轮），返回结构化 `lane_status` / `repair_turns` / `verify_ok` / `scope_violations`。
- **多信号工作区保活（防误杀，Closes #4）**：`_probe_task_workspace_activity` 周期探测 `~/.gemini/tasks/<short_cid>` 与 Git 实时改动文件，自动刷新活动时间戳并推送 `editing_files` / `file_activity` 实时进度；针对 `result.md` 尚未生成或正文为空的开场深度思考阶段，在 `geminidockd.py` 与 `gemini-app-run` 同步引入默认 `600s` 开场静默窗口（`GEMINI_DOCK_EMPTY_RESULT_QUIET_SEC`），窗口内绝不误发 `continue-conv` 打断思考或误判 exit 16；锁屏期间工作区持续活跃不计入 `continue_send_fails`，超时前先复核 `DONE`。
- **老化槽位彻底剔除与自动轮换（Closes #5）**：`_select_candidates`（daemon）与 `pool_candidates_for_mount`（CLI）将超过 `max_turns`（默认 8）或 `backup_mb`（默认 200MB）的 `stale` 槽位彻底排除出 `preferred` 候选并在 `conv_pool.json` 持久化 `stale`/`stale_reason` 字段；只剩老化槽时拒绝叠加新任务，自动触发 `auto_prepare` 建新槽（或返回明确提示）。
- **全协议打通**：`acp_server.py` 透传 `writeScope`/`verifyCmd`/`maxRepairTurns` 并推送实时文件活动；`mcp_server.py`（保持 12 工具契约不变）为 `submit` 新增 `lanes`/`isolation`/`max_concurrency`/`write_scope`/`verify_cmd`/`auto_scale`；`gemini-app-run` 新增 `fleet` 子命令与 `--write-scope`/`--verify-cmd`；`scripts/shell-shortcuts.sh` 新增 `gfleet`；`install.sh` 同步部署 `fleet_engine.py`。

## [2.4.0] - 2026-12-15

### 零感知高效率 & 最大化发挥 Gemini.app 能力
- **零槽位自动建槽 & 后台静默养池**：`_try_dispatch_record` 在无可用复用槽位时自动挑选最宽已授权父目录（如 `~/dev`）调用 `_prepare_single_slot` 建槽并立即派发（`auto_prepare`）；`_select_candidates` 优先选择新鲜祖先暖槽而非 `stale` 精确挂载旧槽；`_maintenance_tick` 新增 `_idle_pool_maintenance`，在空闲且无输入框草稿时静默轮换老化槽位并补充暖槽、定期执行 `gc`。
- **模型限额 15 分钟冷却路由**：`geminidockd` 记录触发限额/Quota 警告的模型并在冷却期（默认 `900s`，可由 `GEMINI_DOCK_MODEL_COOLDOWN_SEC` 配置）内直接将 `strongest`/`carbon` 路由到 `neon` 或 `hydrogen`，避免重复撞限额耗时，并在 `health.model_cooldowns` 展示。
- **任务画像引擎 + 自动 Git 上下文 + 交付闭环**：新增 `task_type`（`auto` / `plan` / `review` / `implement` / `research`）与 `gw:` / `gweb` 联网调研前缀（激活 `google:search` / `google:browse`）；自动注入当前分支、最近 3 次提交与工作区改动；捕获派发前/交付后 Git 变更，在 `wait` / `dispatch` 终态直接返回 `changed_files`、`diff_stat`、`slot_turns` 与 `followup_recommended`；遇到空正文只写 `DONE` 自动纠偏重试 1 轮。
- **MCP & 终端快捷命令升级**：`mcp_server.py`（保持 12 工具契约不变）为 `submit` / `dispatch` 新增 `task_type` / `auto_context` / `quality_gate` / `auto_prepare` 参数；`scripts/shell-shortcuts.sh` 新增 `gweb` / `gf` / `gw` / `gfix` 并将 `gp`/`gr` 默认模型设为 `strongest`。

## [2.3.2] - 2026-12-15

### 默认最佳实践固化（4 层跨全项目自动生效）
- **全局规则层升级**：更新 `templates/command-rules.md` 与 `AGENTS-snippet.md` 至 `v2.3.2`，将「顶层父目录暖槽优先 + 坏槽先自愈（禁止动辄要求逐项目手工建槽）」「`gp:` → `g:` → 宿主机测试 → `gf:` 回灌黄金闭环」「同任务短追问 ≤3–4 轮」「失败不静默吞错」固化为全部 6 大宿主全局默认规则。
- **全局 Skill 与 MCP 工具契约增强**：更新 `skills/gemini-app/SKILL.md` 纳入 6 大默认最佳实践 SOP，并在 `mcp_server.py` 的 `submit`/`wait`/`prepare_pool`/`release_slot` schema 描述中内置父目录暖槽与防坑约束。
- **体检自纠与独立手册**：`scripts/doctor.sh` 新增 `daemon` `stale`/`failed_or_cooldown` 槽位积压巡检与各宿主全局规则版本漂移检测（落后于 `VERSION` 时直接提示 `setup-agent.sh --agent all` 修复）；新增 `docs/best-practices.md` 最佳实践手册并更新 `README.md` 与 `docs/multi-mac-prompt.md`。

## [2.3.1] - 2026-12-15

### 修复与对齐上游（防卡死 / 沙箱自愈 / AX 稳定性）
- **任务交接目录沙箱自愈与挂载校验**：新增 `_ensure_task_dir_under_mount`（基于 `os.path.realpath` 自动将越出子目录挂载边界的 `task_dir` 迁移至 `<project_dir>/.gemini-task/<task_id>` 并重写 `brief.md`），避免 `../` 相对路径触发 Gemini.app 拒绝写入 `result.md`；并在 `submit` / `followup` / `selectReusableMountedConversation` / `continue-conv` 中严格校验复用 `conv_id` 与挂载目录匹配。
- **轮询防早死与状态收敛**：将 `DEFAULT_IDLE_CONTINUE_SEC` 提升至 `30.0s`；侧边栏 `in_progress=True` 时重置 `no_progress_continues = 0`；触发 exit 16 前增加最后一次实时 `poll-tick`/`conv-status` 复核；`batch-poll` 单次 `124` 超时不再永久禁用批量轮询；`conv_not_found` 持续 `120.0s` 后收敛为 `lost`（exit 15）；续传/追问提示词补齐 `[host=...]`、`项目工作目录` 与绝对/相对双路径。
- **池槽位隔离与防假死排队**：引入 `invalid_convs` → `mount_mismatch` 失格隔离，并将 `has_any_for_mount` 收紧为 `has_busy_or_reserved_for_mount`，防止坏槽卡死在 `queued(pool_busy)`；AX 侧新增 `preferredBusyCount` 不再将 `excludedConvIds` 计入 `pool_all_busy`；区分外部占用有限重试（最多 3 次）与用户手动关闭 Gemini.app；侧边栏切会话后校验选中态。
- **AX 稳定性与上游 `hejingzhouai/geminidock` v1.1.2–v1.3.1 同步**：移除 `"AXUnknown"` 叶子黑名单、恢复/扩展扫描深度（8/12）与正反双端正文扫描（最新 8 组 + 最旧 4 组）、收紧 `tab_stop_model_selector` 显式标签匹配（避免误点 `project` 目录芯片）、侧栏按钮缓存失效自愈、移除发送二次 `axPress` 并引入 `MAYBE_SENT` 保护；补齐 `composer-ready --include-draft`（自动重启前备份/保护输入框草稿）、`prepare-pool-slot` 空闲等待与 `menu_empty`/`menu_mismatch`/`unconnected` 文件夹三态诊断。
- **MCP/ACP/脚本与多机升级文档修复**：`mcp_server.py` 与 `acp_server.py` 保持 12 工具契约不变，补全 `timeout_min`/`background`/`wait_seconds`/`status(task_id)` 兼容参数并回传终态真实 `conv_id` 与重定向后 `result_path`；`scripts/setup-agent.sh` 校验 `python3 --version` 可用性并补充 Codex `tool_timeout_sec = 3600`；更新 `docs/multi-mac-prompt.md` 为真实源码克隆 + `bash install.sh` + `setup-agent.sh --agent all` + `doctor.sh` 升级路径。

## [2.3.0] - 2026-12-15

### 新增与优化（对应 GitHub Issues #1, #2, #3）
- **统一数据面与锁拆分**：`gemini-app-run` 默认通过 `DaemonClient` 路由至 `geminidockd`（保留 `GEMINI_APP_RUN_NO_DAEMON=1` 直连兜底）；将原单一 `dispatch.lock` 拆分为毫秒级 `pool.lock`（保护 `conv_pool.json`）与 `ax_ui.lock`（仅保护真实 AX UI 操作），纯非 UI RPC（`resolve-mount` / `check --no-ui` / `pool_status` / `health`）免排队并发返回。
- **零轮询等待协议与 `wait_any`**：新增 `geminidock wait <task_id...> [--any|--all] [--timeout 1800]` 阻塞式 CLI 与 MCP 第 12 工具 `wait_any`；`wait` 默认启用 `wait_mode="until_done"`（不再因中间微增量频繁唤醒宿主 LLM），并支持 `coalesce_ms` 增量聚合。
- **Gemini.app v1.153 建槽兼容与 AX 性能消除 $O(N^2)$**：`ax_helper.swift` 新增 `ServeSessionCache`（槽位验证缓存、25s 备份卡片负缓存、5s 模型读缓存与配额缓存）；`axFind` 支持自底向上 `reverseChildren` 与跳过 `AXOutline`；`findBackupLimitContinueButton` 改为自底向上早退扫描且仅查 `AXScrollArea` 末尾节点；`isFolderMenuButton` 严格排除 `附加`/`Attach` 工具按钮并在 `connectFolderViaMenu`/`startNewTask` 优先复用已挂载目录 chip；`pressSidebarConversationWithRetry` 支持 `AXError -25205/-25206` 重试与父级容器回退。
- **状态机与可靠性修复**：修复 `--skip-post-wait` 静默丢弃 `verifySubmitted` 返回值导致的 60s 批量失败（未清空时自动补按复核或返回 `code=14`）；修复 `geminidockd` 活跃 `in_progress` 任务不更新 `last_activity_ts` 导致 15 分钟误杀、自动延时单次暴涨 1800s（改为 `+300s` 渐进延时）以及 `continue-conv` 失败死循环；补全 `followup` 队列参数透传与队列任务的 `dispatch_seconds`/`queue_wait_sec` 落盘；修复模型别名带 `:highest`/`:high` 等推理后缀时触发静默降级的问题。
- **槽位治理、升级自愈与工程卫生**：新增 `GEMINI_DOCK_MAX_SLOT_TURNS`（默认 8）与 `GEMINI_DOCK_MAX_SLOT_BACKUP_MB`（默认 200MB）`stale` 标记、`prepare-pool --rotate-stale`、`geminidock gc --keep-days 7`、`mode="plan"` 默认 `no_reserve=true`、`clean_repo=true` 回落 `.gemini-task/` 时自动写入 `.git/info/exclude`；`geminidockd` 支持 `daemon.log` 轮转日志、内存终态 TTL 清理、空闲预防性 App 重启与版本/mtime 变更自动优雅重启；`doctor.sh` 与 `install.sh` 增加备份体积、嵌套目录、旧版/孤儿 `mcp_server.py` 进程检测及 ACP 30s 超时放宽。

## [2.2.0] - 2026-12-15

### 新增
- **命令式前缀路由与全局规则自动装配**：新增 `templates/command-rules.md`（`gp:`/`gr:`/`g:`/`g[<model>]:`/`gf:`/`gs:` 与 `/gp`..`/gs` 显式触发，绝不静默干扰普通对话），`scripts/setup-agent.sh` 自动幂等写入 Antigravity、Cursor、Grok Build、Clavue、Codex、Claude Code 全局规则（支持 `--no-rules` 跳过）；新增 `scripts/shell-shortcuts.sh` 提供 `gp`/`gr`/`gd`/`gs`/`gmodel` 终端快捷命令。
- **10 任务异步排队与同仓库写串行**：`geminidockd` 新增真实非阻塞 `status="queued"`、`queue_position` 与后台 `_dispatch_scheduler_loop`；`submit` / `dispatch` 新增 `queue_if_busy`（默认 `true`）、`priority`（1–10）与 `serialize_repo_writes`（默认 `true`）；同仓库写任务自动串行防覆盖，只读 `mode="plan"` 与其他仓库任务不阻塞并发；支持取消排队中任务（`cancel`）。
- **多 Mac 同账号 `machine_id` 强隔离**：`ax_helper.swift`、`geminidockd.py` 与 `gemini-app-run` 自动解析并持久化本机 `machine_id`，在 `conv_pool.json`、`[host=<machine_id>]` 正文标记、`gd:<machine_id>#N` 侧栏命名与 `dispatch`/`continue-conv` 阶段严格过滤外机槽位，并自动识别/确认 Gemini.app「要发起新对话串吗？」跨设备切换提示（`foreign_device`）。
- **两段式零人工后台切模型**：实测通过 Stage 1 原生菜单栏「下一个模型」后台切换 `Carbon`/`Neon`/`Hydrogen`；新增 Stage 2 `switchModelViaPopoverFallback`（自动跳过含「已达到上限」/`Limit reached` 或禁用项并恢复桌面快照），且 `auto_continue` 与 `steer_task` 全程钉住任务请求模型。

## [2.1.0] - 2026-12-15

### 新增
- **纯后台模型读取与切换（`set_model` / `--model` / `[重]`/`[方案]` 自动选最强档）**：通过 `tab_stop_model_selector` 按钮读取当前模型名，并利用原生菜单栏「下一个模型」（`Next Model`）纯后台轮询切换 `Carbon` / `Neon` / `Hydrogen` / `Auto` / `strongest`（不弹出选择器浮窗、不抢焦点）；任务书首行含 `[重]`/`[方案]` 时自动切最强模型（优先 `Carbon`，降级 `Neon`）。
- **MCP v2 升级至 11 工具 & 完整透传控制**：新增 `set_model` 与 `release_slot` 工具；`submit`、`dispatch`、`followup` 新增 `no_reserve`、`model`、`wait_for_slot_sec`（默认 15s、上限 45s 避开 60s MCP 超时）与 `allow_folder_menu` 参数，并支持短格式 `c_xxx` 会话 ID 自动补全。
- **集中 `batch-poll` + 3 级 AX 优先级调度**：`ax_helper.swift` 新增 `batch-poll` 单趟批量轮询全部在跑会话；`geminidockd.py` 拆分为 `URGENT > DISPATCH > POLL` 三级优先级队列、集中 `_batch_poll_loop` 巡检线程、跨进程 `dispatch.lock` 协同以及 `serve` 崩溃自动拉起。
- **`pool_status` / `health` 队列可视化**：返回 `active_tasks_detail`（含具体占槽仓库名、模式与已运行时长）、`pool_summary`（`idle_healthy` / `reserved` / `busy` / `failed_or_cooldown`）与 `queue_waiting`。

### 修复与加固
- **根治 `AXError -25202` 与 `dismissStaleDialogs` 1.5s 空转**：所有内容区检索限定在 `contentRoot()` 内并跳过 `AXOutline`；新增 `pressSidebarConversationWithRetry`（最多 3 次重定位重试）、`findSidebarConversationWithScroll` 滚动后句柄刷新、`stop-conv` 实时重读侧栏状态以及 `geminidockd` 瞬态 `-25202/-25204` 自动重试。
- **修复 `startNewTask`（`未能新建对话或切换到 Gemini 任务模式`）**：适配 Gemini.app v1.153+ `chat-input-mode-toggle` / `chat-input-mode-assign` 控件，按侧栏「发起新对话」→ 菜单栏 → `googlegemini://newchat` 三重策略建新对话并明确区分建对话/切模式失败原因。
- **修复槽位投毒与自愈**：`cancel_task` 成功停下会话后以健康空闲归还池中（不再误标失败）；`_select_candidates` 第 5 级在无健康槽位时自动复用冷却期（默认 180s）后的非 `needs_attention` 历史槽位；`geminidock release-slot` 支持 `--all-failed` / `--all-reserved`。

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
