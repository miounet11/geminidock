**简体中文** | [English](README.en.md)

# GeminiDock

[![macOS CI](https://github.com/miounet11/geminidock/actions/workflows/ci.yml/badge.svg)](https://github.com/miounet11/geminidock/actions/workflows/ci.yml)
[![Platform: macOS 15+ Apple Silicon](https://img.shields.io/badge/macOS-15%2B%20(Apple%20Silicon)-000000?logo=apple&logoColor=white)](docs/setup.md)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B%20(零第三方依赖)-3776AB?logo=python&logoColor=white)](docs/setup.md)
[![Swift AX Helper](https://img.shields.io/badge/Swift-原生%20AX%20API-F05138?logo=swift&logoColor=white)](docs/reference.md)
[![MCP Ready](https://img.shields.io/badge/MCP-Stdio%20Server-10B981)](docs/agents.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

把 macOS 本机原生 **`/Applications/Gemini.app`（任务 / Task 模式）** 封装成纯后台、零弹窗的命令行工具与标准 MCP 子代理服务——让你的 **Antigravity**、**Codex（CLI 与 ChatGPT 桌面端）**、**Claude Code**、**Cursor** 或 **OpenClaw** 可以直接在后台把编码、写测试、文档与仓内调研等独立任务派给 Gemini App 执行，自动回收 `result.md` 并在同一对话内追问，全程不抢前台、不盖窗口、不动鼠标键盘。

> [!IMPORTANT]
> **平台限制**：本项目强依赖 Google 官方 macOS 原生客户端 `/Applications/Gemini.app`，因此**仅支持 Apple Silicon（M1–M4+ `arm64`）与 macOS 15 (Sequoia)+**，不支持 Intel x86 Mac，暂不支持 Windows（Windows 用户可考虑基于 Gemini 网页端的同类方案，如 [GemLatch](https://github.com/DicSeek/gemlatch)）。

---

## v3.3.1 修复 `submit` 后宿主干等无响应（后台自动唤醒契约 + `fleet wait` 完整回传）

- **彻底解决派活后“等待完成通知”干等死锁**：`geminidockd`（`submit_task` / `fleet_run`）返回显式 `auto_push_notification: false`、`wait_command` 与 `next_action_required`，并在 MCP `submit` / `wait` / `wait_any` 描述及全局规则中明确规定：**拿到 `task_id` 后严禁直接结束回合干等**，有终端的宿主必须立刻后台运行 `geminidock wait <task_id...> --all --timeout 1800`（完成时自动唤醒宿主并一步带回完整结果），无终端宿主则循环调用 `wait(..., wait_mode="until_done", max_wait_sec=45)`。
- **增强 `geminidock wait` 与 `wait_any`**：`wait_any` 与 `geminidock wait` 现已原生支持 `fleet_*` ID（并在 `fleet` 结束时立即唤醒等待者）；`geminidock wait` 输出包含 `conv_id`、`model`、`changed_files`、`verify_ok`、`error` 与完整 `result.md` 正文，且每 60s 输出保活心跳防止宿主误判僵死。

---

## v3.3.0 一键纯净升级与历史污染彻底清除

- **升级即净化（`geminidock upgrade` / `install.sh` 默认自动清理优化）**：每次升级自动完成 6 维历史错误清理，绝不把旧版脏状态带入新版本：
  1. **会话池净化**：自动剔除 `stale` 老化槽、失败/冷却/错配槽、跨机槽、失效路径槽、嵌套子目录重复槽，以及 v3.2 之前未记录 `last_project_dir` 的跨项目污染脏槽（严格保留活跃 `busy` 槽）；
  2. **工作区与临时状态清理**：清除孤儿 `.geminidock-workspaces/` APFS CoW 克隆（保留活跃 fleet）、过期/损坏 `tasks/*.json`、临时 `.tmp` / `draft-backup-*` / 死进程 `lock_queue/*`，并重置陈旧 `helper_metrics.jsonl` / `lock_hold.jsonl` 与冷却缓存；
  3. **宿主规则与环境去重**：清理错放 `~/.gemini/config/skills/gemini-app`、非规范路径（`~/.gemini/GEMINI.md`、`~/.claude/CLAUDE.md`、`~/.cursorrules`、`~/.grok/GROK.md`）残留 GeminiDock 片段、`__pycache__`、失效/旧 `gemini-app-kit` 软链，并自动去重 `~/.zshrc` 等 shell 配置中的重复 PATH 与快捷脚本行；
  4. **安全实时优化（仅空闲、未锁屏、无草稿时）**：自动将 Gemini.app 模型校准为 `strongest`（**Neon xhigh** 优先），并在最宽已授权父目录（如 `~/dev`）补齐全新 `turns=0` 暖槽；
  5. **精准宿主机提示**：若发现升级前启动的 `mcp_server.py` 进程，直接精确报出所属宿主应用名（如 `Cursor.app`）。
- **独立一键清理命令 `geminidock clean`（别名 `doctor-fix` / `repair`，快捷命令 `gclean` / `gfix`）**：随时支持 `geminidock clean --dry-run` 预览、`geminidock clean --deep` 深度清理（含白名单 `.bak` 与旧安装目录 `~/.local/share/gemini-app-kit`）、`--no-optimize` 仅清理不触碰 Gemini.app 与 `--json` 结构化输出。

---

## v3.2.0 最高质量工程引擎（默认 Neon xhigh 编码 / 并发防互删 / 跨项目洁净新槽）

- **全任务默认最强模型（`strongest` -> **Neon xhigh** 优先）**：修复 `g:` / `implement` 此前静默使用低档位或 `Carbon` 排在 `Neon` 之前的问题；`ax_helper.swift` 现已完整识别并优先选中 `Neon xhigh` / `Neon 超高` / `Neon 高` / `Neon` 最高思考等级（限额冷却自动路由 Carbon 最高档）；去掉“坚持最小改动”与错误 `research` 分类，要求完整高质量实现，严禁留 TODO/占位/空壳。
- **彻底修复 `shared` 并发互删与抢跑验收**：`audit_write_scope` 自动排除同仓并发队友的 `write_scope`（不再把队友文件当越界并触发自动回滚），有并发写队友在跑时自动延后全仓 `verify_cmd`，`git status --porcelain -uall` 精确追踪未跟踪新文件；`cow` 隔离通过真实快照 diff 回落，绝不覆盖未改动文件，并支持 `fleet` 波次结束后统一 `post_verify_cmd`。
- **跨项目洁净新槽 & 质量优先规则**：记录 `last_project_dir` 亲和性、收紧 `max_turns=6`，跨项目写任务自动优先启用全新 `turns=0` 槽位；全局规则改为「`gp:` 定契约 → `g:` 完整上下文高质量实现 → 宿主机集成验收 → `gf:` 修复」黄金闭环，禁止把高耦合任务强行切碎。
- **180s 智能空结果提醒 & 零泄漏升级**：空 `result.md` 窗口调整为 180s 并带温和落盘提醒，解决 600s 假死；修复测试泄漏守护进程并在 `install.sh` 自动清理；v3.1.0 机器跑 `geminidock upgrade` 即可**免重启宿主热升级生效**。

---

## v3.1.0 真·一条命令安装 / 内置 `geminidock upgrade` 自升级 + 历史残留自愈

- **远程一行安装（新机/旧机直接切换，无需提示词）**：
  `curl -fsSL https://raw.githubusercontent.com/miounet11/geminidock/main/install.sh | bash`
  自动克隆或同步官方源码至 `~/.local/share/geminidock/src`、本机编译 `gemini-ax-helper`、重启守护进程并自动幂等接入全部已安装宿主。
- **永久一条命令自升级（`geminidock upgrade` / `geminidock version`）**：后续每次迭代升级只需运行 `geminidock upgrade`（支持 `--check`、`--ref`、`--dry-run`），自动拉取新版、更新宿主配置、清理失败槽位与旧记录并跑 `doctor.sh`。
- **历史错误升级自愈**：自动清理错放的 `~/.gemini/config/skills/gemini-app`、去重宿主规则中的重复块与遗留无版本旧片段、去重 `~/.codex/config.toml` 重复表项、备份重置损坏的 `conv_pool.json`、清孤儿进程与 `~/.local/share/geminidock/.git`。
- **智能免重启（`cmp -s`）**：`mcp_server.py` 与 `ax_helper.swift` 内容未变更时保留原文件与签名，不触发 macOS TCC 重授权也不误报重启宿主。

---

## v3.0.0 Clavue-ACP 同级高并发 Fleet 引擎（4×–6×提速 + 自动验收修复）

- **同仓多路真并发（`write_scope` + 弹性扩槽至 6 并发）**：同一仓库多任务只要 `write_scope` 互不重叠即可**真正并发执行**，槽满自动弹性建槽（上限 6 并发），彻底告别 25 分钟单路瓶颈。
- **原生 DAG 多路编排 + APFS CoW 隔离（`fleet_engine.py`）**：`submit(dir=..., lanes=[...], isolation="cow"|"shared")` 与 `geminidock fleet --spec ...` 支持拓扑波次并行、`<mount>/.geminidock-workspaces/` APFS 极速零拷贝隔离克隆与按 `write_scope` 原子回落。
- **宿主机 `verify_cmd` + 自动修复闭环**：`geminidockd` 自动发现 `~/.nvm`/Go/Homebrew PATH 并在宿主机跑单测，失败或越界修改自动带报错同会话修到绿（最多 `max_repair_turns=2` 轮）。
- **多信号工作区保活 & 根治 exit 16 / 老化槽叠加（Closes #4, #5）**：`result.md` 尚未生成或为空时默认提供 `600s` 开场静默窗口（`GEMINI_DOCK_EMPTY_RESULT_QUIET_SEC`），绝不在 30s 误发续跑打断思考；超过 `max_turns` / `backup_mb` 的 `stale` 槽位在 `conv_pool.json` 显式持久化标记并彻底排除出候选，不再把新任务叠到长对话上。

---

## v2.4.0 零感知高效率迭代（零槽位自愈 / 模型冷却路由 / 画像协议 / 交付直读）

- **零感知池自愈**：无可用复用槽位时自动在最宽已授权父目录建槽（`auto_prepare`）并立即派发；`_select_candidates` 优先选择新鲜祖先暖槽而非高轮次老化槽；空闲后台每 10 分钟静默轮换 1 个 `stale` 旧槽（有输入框草稿时自动跳过）并自动 `gc`。
- **模型限额智能冷却路由**：记录 Carbon/Neon 限额时间并在冷却期（默认 15 分钟）内自动将 `strongest` / `carbon` 请求直达路由到 `neon` / `hydrogen`，免去每轮撞限额重试延迟，并在 `health.model_cooldowns` 透明展示。
- **任务画像 + 自动 Git 上下文 + 交付 Diff**：支持 `task_type`（`plan` / `review` / `implement` / `research`）与 `gw:` / `gweb` 联网深度调研前缀；自动注入当前分支/最近提交/脏文件上下文；空闲仅写 `DONE` 空正文自动纠偏重跑 1 轮；`wait` / `dispatch` 终态直接返回 `changed_files`、`diff_stat`、`slot_turns` 与 `followup_recommended`。

---

## v2.3.2 默认最佳实践固化一览（跨全项目自动生效）

- **4 层默认机制**：通过全局规则（[templates/command-rules.md](templates/command-rules.md)）、全局 Skill（[skills/gemini-app/SKILL.md](skills/gemini-app/SKILL.md)）、MCP 工具默认契约（[mcp_server.py](mcp_server.py)）与体检自纠（[scripts/doctor.sh](scripts/doctor.sh)），跑一次 `setup-agent.sh --agent all` 后，本机所有现有与未来项目默认按最佳实践执行。
- **核心默认行为**：顶层父目录暖槽优先 + `release_slot(all_failed)` / `prepare_pool(rotate_stale=true)` 先自愈；`gp:` → `g:` → 宿主机单测/编译 → `gf:` 回灌黄金闭环；`doctor.sh` 自动检测 `stale`/`failed` 槽位与宿主规则版本漂移。详见 [docs/best-practices.md](docs/best-practices.md)。

---

## v2.3.1 稳定性修复一览（防卡死 / 沙箱自愈 / 对齐上游 v1.3.1）

- **沙箱边界自愈**：当槽位实际挂载目录窄于项目目录时，自动将 `task_dir` 迁回 `<project_dir>/.gemini-task/<task_id>`，彻底解决 `../` 越界导致无法写入 `result.md` 的问题，并在复用 `conv_id` 时校验挂载一致性。
- **防误杀轮询 & 坏槽隔离**：`DEFAULT_IDLE_CONTINUE_SEC` 提至 `30s`、`in_progress=True` 重置 `no_progress_continues`、exit 16 前实时复核、`batch-poll` 瞬时超时不降级、`conv_not_found` 120s 收敛 `lost`；新增 `mount_mismatch` 失格隔离与 `preferredBusyCount`，不再被坏槽或 `excludedConvIds` 卡死在 `queued(pool_busy)`。
- **AX 稳定性与上游 v1.1.2–v1.3.1 同步**：移除 `"AXUnknown"` 叶子黑名单、双端正文扫描（最新 8 组 + 最旧 4 组）、收紧 `tab_stop_model_selector` 显式匹配、取消发送二次 `axPress` 并引入 `MAYBE_SENT` 保护、增加输入框草稿备份（`composer-ready --include-draft`）及文件夹三态诊断（`menu_empty`/`menu_mismatch`/`unconnected`）。
- **宿主配置增强**：`setup-agent.sh` 校验可用 `python3` 并为 Codex 写入 `tool_timeout_sec = 3600`；`mcp_server.py`/`acp_server.py` 回传终态 `conv_id` 与实际 `result_path`。

---

## v2.3.0 新能力一览（零轮询 `wait`/`wait_any` + 锁拆分 + Gemini 1.153 建槽修复 + 槽位治理）

- **统一数据面 & `pool.lock` / `ax_ui.lock` 锁拆分**：`gemini-app-run` 默认路由至 `geminidockd`（消除双轨分脑），纯非 UI RPC（`pool_status`/`health`/`resolve-mount`）免排队毫秒级返回。
- **零轮询等待协议**：新增 `geminidock wait <task_id...> [--any|--all] [--timeout 1800]` 与 MCP 第 12 工具 `wait_any`，`wait` 默认 `wait_mode="until_done"` 不再因微增量频繁唤醒宿主。
- **Gemini 1.153 兼容 & AX 性能优化**：`ServeSessionCache`（槽位验证缓存 + 25s 备份卡片负缓存）、自底向上 $O(1)$ `axFind`、排除「附加」工具菜单并优先复用已挂载 chip、`AXError -25205` 重试、修复 `--skip-post-wait` 校验与模型 `:highest` 后缀静默降级。
- **槽位自动轮换 & 工程卫生**：支持 `GEMINI_DOCK_MAX_SLOT_TURNS`（默认 8）与 `GEMINI_DOCK_MAX_SLOT_BACKUP_MB`（200MB）`stale` 标记、`prepare-pool --rotate-stale`、`geminidock gc --keep-days 7`、`mode="plan"` 默认 `no_reserve=true` 与 `.git/info/exclude` 兜底。

---

## v2.2.0 能力一览（命令前缀路由 + 10 任务异步排队 + 多 Mac 同账号隔离 + 两段式切模型）

- **命令式前缀路由（零静默干扰）**：仅当消息以 `gp:`（只读规划）、`gr:`（只读审查）、`g:`（可写实现）、`g[carbon]:`（指定模型）、`gf:`（同会话追问）或 `gs:`（查池状态）开头时才调度 Gemini.app；`setup-agent.sh` 自动写入各大宿主全局规则，`scripts/shell-shortcuts.sh` 提供终端 `gp`/`gr`/`gd`/`gs`/`gmodel` 快捷命令。
- **10 任务异步排队 + 同仓写串行**：`submit` 槽位全忙时秒返 `status="queued"` 与 `queue_position`，后台 `_dispatch_scheduler_loop` 在释槽后按优先级自动接续；同仓库写任务默认串行防覆盖，只读 `mode="plan"` 与其他仓库并发不阻塞。
- **多 Mac 同账号 `machine_id` 隔离**：自动用本机 `machine_id` 标记 `[host=<machine_id>]`、侧栏 `gd:<machine_id>#N` 与 `conv_pool.json`，绝不误抢其他 Mac 的云端同步槽位，并自动处理「要发起新对话串吗？」跨设备提示。

- **纯后台模型读取与切换（`set_model` / `--model` / `[重]`/`[方案]` 自动选最强）**：通过 `tab_stop_model_selector` 读取当前模型并用原生菜单栏「下一个模型」纯后台轮询切换 `Carbon` / `Neon` / `Hydrogen` / `Auto` / `strongest`（无浮窗、不抢焦点）；任务书含 `[重]`/`[方案]` 时自动切最强模型。
- **常驻守护进程 `geminidockd` + `batch-poll` + 3 级优先级**：持久维护 `gemini-ax-helper serve`（崩溃自动重拉）、Unix Socket（`daemon.sock`）、集中单趟 `batch-poll` 巡检与 `URGENT > DISPATCH > POLL` 优先级调度，大幅降低队列拥堵与 `AXError -25202`。
- **原生 ACP v1 Peer（`geminidock-acp`）**：完整支持 `initialize`、`_clavue/health`、`session/new|prompt|steer|cancel|close`、`session/set_config_option`（含 `model`）与流式 `session/update`，自动接入 Clavue（`~/.clavue/acp-peers/gemini-desktop.json`）及轻量级 ACP 编排器。
- **异步并发 MCP v2（11 工具）**：在 `submit`（非阻塞 ~1.7s 返回 `task_id`，支持 `no_reserve`、`model`、`wait_for_slot_sec`）、`wait`、`steer`、`cancel`、`pool_status`（含 `active_tasks_detail` 与 `pool_summary`）、`prepare_pool` 基础上新增 `set_model` 与 `release_slot`（支持 `all_failed` / `c_xxx` 短 ID），彻底避开客户端 60s MCP 超时。
- **祖先暖槽降级 + `.geminidock-tasks/` 零污染 + 槽位自愈**：子仓库（如 `~/dev/myapp`）可直接复用已连接父目录（如 `~/dev`）的空闲暖槽，并通过 `--task-root mount` 把任务交接目录放到 `~/dev/.geminidock-tasks/`，完全不弄脏目标 Git 仓；支持软抢占、`--no-reserve`、`release-slot --all-failed` 与冷却期自动回池。

---

## 工作原理与风控说明

很多人第一次看到这类工具会担心是不是反向代理或抓包转发。**都不是**：

- **零反代、零抓包、零注入**：GeminiDock 不劫持网络流量、不提取 Cookie/Token、不转发第三方 API 请求，也不绕过任何官方限流。
- **纯本机官方客户端自动化**：底层通过 macOS 官方辅助功能 API（`AXUIElement`）在本机已登录的 `/Applications/Gemini.app` 后台会话槽位中投递任务提示词，任务全程由 Gemini App 自己读写你授权过的本地目录并把结果写入 `<项目>/.gemini-task/<id>/result.md`。
- **风控与合规建议**：
  - 请把订阅额度当作正常使用上限，**不要通过多开账号绕过限流或进行异常高频刷量**；
  - 仅适用于已开通桌面端「任务（Task）模式」的合规个人账号（具体以本机 Gemini.app 界面中是否出现任务模式开关为准，目前主要在 Ultra 等高档位订阅可用）；
  - **免责声明**：本工具仅作为本地操作辅助，无法对第三方服务商未来的政策、额度或风控规则变化作出担保，请结合自身账号情况理性使用。

---

## 模型能力边界与推荐分工

Gemini.app 的任务（Task）模式目前**不支持单独调节思考强度（effort）**，且受系统提示词与沙箱工具链差异影响，在大型复杂工程上的表现弱于 Antigravity / Codex / Claude Code 主力环境。用对分工体验很好，用错定位会很折磨：

| 适合派给 GeminiDock（分担主力额度） | 建议留在主力 Agent（Antigravity / Codex / Claude Code） |
| :--- | :--- |
| 单文件或明确指定几处文件的局部修改、逻辑补充、Bug 修复 | 跨多文件大型重构、新建完整模块、复杂架构设计 |
| 补齐单元测试、类型标注、注释与项目文档 | 需要高思考强度（High / XHigh effort）的复杂排障 |
| 仓内代码阅读、日志梳理、结构分析 | 宿主机联网与鉴权命令（`npm install` / `git push` / `gh` / `ssh`） |
| 联网查资料、读公开网页（内置 `google:search` / `google:browse`） | 需要强上下文连续性与精细人工审批的主线开发 |

---

## 核心特性

- **真后台、零弹窗、零打断**：通过原生 Swift 辅助功能助手（`AXUIElement`）配合预建的 **复用会话池（`conv_pool.json`）** 驱动 Gemini App——绝不抬升窗口（无 `AXRaise` / `activate`）、不弹 `ConnectedFolderNSMenu`、不动鼠标键盘、不改系统剪贴板。
- **四重防串话护栏**：
  1. `dispatch.lock` 下原子租用 `conv_id` 并绑定存活进程 PID，异常退出自动回收。
  2. 实时检查侧边栏「进行中 / 需要注意」状态与正文 `stop_button`，绝不打断在跑任务或借用用户私聊。
  3. 完整规范路径消歧，区分同名目录（如 `~/work` 与 `~/Projects/work`）。
  4. 独立 `.gemini-task/<task_id>/` 交接目录 + 强制新任务隔离声明。
- **多账号隔离支持**：自动读取 `~/Library/Application Support/com.google.GeminiMacOS/account_config` 中当前激活的账号别名（`user1` / `user2` / `user3`），严格只读当前账号已连接目录，不串读其他账号书签；也支持 `GEMINI_APP_RUN_USER_ALIAS` 显式覆盖。
- **多件并发与长任务自愈**：仅 UI 投递瞬间串行持锁，发完即刻释放并在服务端并发运行；自动点击标准工具确认卡（`要运行吗` / `Do you want to run`）；对话提前停止无 `DONE` 时自动续跑；响应明显变慢时自动重启恢复。
- **开箱即用的 macOS 兼容**：
  - 原生兼容 **macOS 系统自带 `/usr/bin/python3`（3.9+）** 与 Homebrew Python 3.10–3.15，**零第三方 Python 依赖**。
  - 本机 `swiftc` 原子编译 `gemini-ax-helper`，彻底规避下载包 Gatekeeper 拦截。
  - 同时兼容 **简体中文** 与 **英文** 界面语言的 Gemini App。
  - 内置配置脚本（`scripts/setup-agent.sh`）与环境自检脚本（`scripts/doctor.sh`）。

---

## 环境前提

| 条件 | 说明 |
| :--- | :--- |
| **硬件** | **Apple Silicon Mac（M1–M4+ `arm64`）**，不支持 Intel x86 Mac |
| **系统** | **macOS 15 (Sequoia) 及以上**（对齐官方 `/Applications/Gemini.app` 最低系统要求） |
| **Gemini 桌面版** | 已安装并登录 `/Applications/Gemini.app`，且账号已开通 **任务（Task）模式** |
| **Python** | macOS 自带 `/usr/bin/python3`（3.9+）或 Homebrew Python 3，无需安装任何 pip 包 |
| **Xcode CLI Tools** | 强烈建议安装（`xcode-select --install`），本机编译可彻底避免 Gatekeeper 拦截 |
| **Node.js 18+** | 可选，仅在需要配置本地 `desktop-commander` HTTP MCP 网关（`setup-mcp.sh`）时需要 |

---

## 四步快速上手

### 第 1 步：一条命令安装或原地升级到最新版（推荐）

```bash
# 新机或任意旧机，直接运行这一条命令（自动安装、接好全部宿主并修复历史升级残留）：
curl -fsSL https://raw.githubusercontent.com/miounet11/geminidock/main/install.sh | bash

# 以后每次迭代升级，永久只需这一条命令：
geminidock upgrade
```

> [!TIP]
> - 也可手动克隆安装：`git clone https://github.com/miounet11/geminidock.git && cd geminidock && bash install.sh --add-path --with-agents`。
> - 只读检查是否有新版：`geminidock upgrade --check`；查看当前版本与来源：`geminidock version`。
> - 仍习惯发提示词给远程 Agent 代劳？见 [docs/multi-mac-prompt.md](docs/multi-mac-prompt.md)。
> - `install.sh` 会将核心文件安装到 `~/.local/share/geminidock`，使用本机 `swiftc` 干净编译 `gemini-ax-helper`（无 Gatekeeper 隔离），并创建 `geminidock`、`gemini-app-run`、`geminidock-acp`、`geminidockd` 软链到 `~/.local/bin`。

### 第 2 步：一键接入你的宿主 Agent

一条命令完成 MCP 配置、Skill 安装与规则写入（修改已有配置文件前自动生成 `.bak` 备份，支持重复幂等执行）：

```bash
# 自动检测并一次性接入本机所有已安装宿主（Antigravity / Codex / Claude Code / Cursor / Clavue / Grok Build）：
bash scripts/setup-agent.sh --agent all

# 或按需单独接入：
bash scripts/setup-agent.sh --agent antigravity
bash scripts/setup-agent.sh --agent codex
bash scripts/setup-agent.sh --agent claude
bash scripts/setup-agent.sh --agent cursor
bash scripts/setup-agent.sh --agent clavue
bash scripts/setup-agent.sh --agent grok
```

> [!NOTE]
> - 执行完成后，**按 `⌘Q` 完全退出并重新打开**对应的宿主应用（Antigravity / ChatGPT 桌面端 / Cursor），让新的 `gemini-app` MCP 生效。
> - `setup-agent.sh` 会把通用 Skill 装到 `~/.agents/skills/gemini-app/SKILL.md`（并为 Codex 建软链），**刻意不放入 `~/.gemini/config/skills/`**——避免 Gemini App 自己误读「派活给自己」的 Skill。
> - **OpenClaw** 等支持标准 stdio MCP 或 CLI 的 Agent 也可直接接入 `python3 ~/.local/share/geminidock/mcp_server.py` 或调用 `geminidock` 命令。

### 第 3 步：授予 macOS 辅助功能权限（仅需一次）

打开 **系统设置 → 隐私与安全性 → 辅助功能**（或在终端直接运行 `open "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"`），添加并开启以下开关：

1. **`~/.local/share/geminidock/gemini-ax-helper`**
   *快捷技巧*：终端运行 `open -R ~/.local/share/geminidock/gemini-ax-helper`，直接把 Finder 里选中的文件拖进「辅助功能」列表即可。
2. **实际发起调用的宿主应用**（用到哪个勾哪个）：
   - **Antigravity**：`/Applications/Antigravity.app`
   - **Codex（ChatGPT 桌面端）**：`/Applications/ChatGPT.app`
   - **终端里跑 Codex CLI / Claude Code / OpenClaw**：`Warp.app` / `iTerm.app` / `Terminal.app` / `Visual Studio Code.app`
   - **Cursor**：`/Applications/Cursor.app`

> [!IMPORTANT]
> **高发踩坑（应用更新后旧签名失效）**：如果宿主应用（如 `Antigravity.app`）本来就在「辅助功能」列表里且开关已打开，但体检仍报退出码 `10`，这是因为应用升级后代码签名变化导致 macOS TCC 拒绝了旧记录。请选中该应用点左下角 **`-` 删除**，再点 **`+` 重新添加**并打开开关，立刻生效。

### 第 4 步：连接项目父目录、预建槽位并自检

1. 任选以下 1 种方式把你的顶层项目父目录（例如 `~/dev`、`~/projects` 或 `~/work`）授权给 Gemini.app（连一次父目录后，下面所有子仓库都会自动命中）：
   - **半自动引导（推荐）**：运行 `geminidock connect-folder --dir ~/dev`，会自动唤起官方「添加新文件夹」选择框，只需选中目录点「选择」→「允许」；
   - **最省事**：直接从 Finder 把 `~/dev` **拖入 Gemini.app 主窗口**并点「允许」；
   - **手动入口**：在 Gemini.app 新建对话切到「任务」模式 → 点左下角「文件夹 → 添加新文件夹…」，或按 `⌘,` 先在「常规」确认任务模式总开关已开，再搜索「关联的文件夹」添加。
2. 预建 2 个后台复用会话槽位，并运行环境自检：

```bash
gemini-app-run prepare-pool --dir ~/projects --count 2
bash scripts/doctor.sh
```

看到 **`体检汇总: PASS=... WARN=0 FAIL=0`** 即表示全部配置就绪！

---

## 日常使用

### 方式 A：通过异步并发 MCP v2 指挥（推荐）

直接把任务交给主 Agent，主 Agent 会优先使用异步非阻塞工具流：**`submit`（秒级返回 `task_id`）→ `wait(max_wait_sec=45)` / `status` →（需要时）`steer` / `cancel`**，也可在长任务期间并发查询 `pool_status`。

`gemini-app` MCP v2 共暴露 **11 个工具**：

| MCP 工具 | 参数 | 用途 |
| :--- | :--- | :--- |
| `submit` | `dir`, `brief_text`, `mode`, `clean_repo`, `no_reserve`, `model`, `wait_for_slot_sec`, `conv_id`, `timeout` | 非阻塞派发或追问，毫秒~秒级返回 `{ ok, task_id, conv_id }` |
| `wait` | `task_id`, `max_wait_sec`（默认 `45`） | 等待任务完成并回收结果（避免 60s MCP 客户端超时，未完可再调一次） |
| `steer` | `task_id`, `message` | 中途向运行中任务改派/纠偏 |
| `cancel` | `task_id` | 停止运行中任务并释放槽位（干净停下时不污染槽位） |
| `pool_status` | `dir`（可选） | 毫秒级查看所有挂载槽位忙闲、`pool_summary`、`active_tasks_detail` 与 `queue_waiting` |
| `prepare_pool` | `dir`, `count` | 后台预热指定父目录复用槽位 |
| `set_model` | `model`（可选） | 纯后台读取或切换当前模型（`carbon`/`neon`/`hydrogen`/`auto`/`strongest`） |
| `release_slot` | `conv_id` | 立即释放或重置槽位（支持 `c_xxx`、`all_failed`、`all_reserved`） |
| `dispatch` | `dir`, `brief_text`, `timeout`, `model`, `no_reserve` | 兼容旧版同步派发并等待完成 |
| `followup` | `conv_id`, `dir`, `text`, `timeout`, `model`, `no_reserve` | 兼容旧版同会话同步追问 |
| `status` | `task_id` / `all` | 查看指定任务或全部任务状态 |

### 方式 B：通过原生 ACP v1（Clavue / 编排器直连）

`setup-agent.sh --agent clavue`（或 `--agent all`）会自动写入 `~/.clavue/acp-peers/gemini-desktop.json`，直接通过标准 ACP v1 stdio（`geminidock-acp`）流式双向联调：

```bash
clavue peers list --json | grep -A 5 gemini-desktop
clavue acp-fleet probe --peer gemini-desktop --cwd ~/dev/my-app --timeout 90s --json
```

### 方式 C：通过 CLI 直接调用（`geminidock` / `gemini-app-run`）

```bash
# 1. 派一件活并把交接目录放到父挂载根目录 .geminidock-tasks（不污染目标 Git 仓）
geminidock --dir ~/dev/my-app --brief examples/brief-template.md --task-root mount --no-reserve --timeout 20

# 2. 在同一对话里追问
geminidock --dir ~/dev/my-app --conv-id <conv_id> --brief /tmp/followup.md

# 3. 查状态 / 查槽位 / 立即释槽 / 环境自检
geminidock status --all
geminidock pool-status
geminidock release-slot --conv-id <conv_id>
geminidock resolve-mount --dir ~/dev/my-app
geminidock check
```

---

## 联网与宿主机命令（可选）

- **联网检索与读网页**：Gemini App 任务模式已默认自带 `google:search` 与 `google:browse`，做资料调研无需额外配置即可直接联网。
- **本机 `desktop-commander` HTTP MCP 网关**：如需在宿主机常驻一个 `http://127.0.0.1:18765/mcp` 网关（已内置 17 工具 Schema 清洗，修复 Gemini App `RegisterDevice code=13`，并自动生成 `dc-bridge.sh` stdio 桥接脚本），运行：

```bash
bash setup-mcp.sh
```

> [!NOTE]
> 关于 Gemini App v1.153+ 任务模式下自定义本地 MCP 的实测边界（`enableLocalMcpDirectTools`）以及主/子代理分工说明，请查看 [docs/network-mcp.md](docs/network-mcp.md)。

---

## 常见使用问题（FAQ）

1. **Mac 合盖或休眠导致长任务中断怎么办？**
   - 先在 Gemini.app **设置 → 任务** 中打开自带开关 **「让此 Mac 保持唤醒状态以运行任务」**；
   - 如果需要跑长时间批处理，在接通电源且散热良好的前提下，可在终端另开一个窗口运行 `caffeinate -dimsu` 保持系统不休眠（任务结束后按 `Ctrl+C` 恢复默认睡眠；注意不要在密闭包内合盖运行）。
2. **Gemini App 登录了多个账号，需要切号或退出其他账号吗？**
   - 不需要。GeminiDock 会自动解析 `~/Library/Application Support/com.google.GeminiMacOS/account_config` 中当前激活的账号（如 `user1` / `user2` / `user3`），严格只读取当前激活账号的已连接目录；如需显式指定，可设置环境变量 `GEMINI_APP_RUN_USER_ALIAS=user2`。
3. **派活时用的是 Gemini 的哪个模型？可以切换吗？**
   - 支持程序纯后台读取与切换（`set_model(model="carbon")`、`geminidock set-model --model carbon` 或 `submit(..., model="strongest")`），也可在任务书首行加 `[重]`/`[方案]` 自动切到当前可用最强模型（优先 `Carbon`，降级 `Neon`）。当前任务（Task）模式仍不支持单独调节思考强度（effort）。
4. **为什么手动用 Gemini App 时总弹命令授权？用 GeminiDock 也会卡住吗？**
   - 后台派活期间，GeminiDock 会自动识别并点击标准工具运行确认卡（`要运行吗` / `Do you want to run`），不会乱点其他系统弹窗；若命令涉及外网访问权限提示，仍会保留给人工确认以保证安全。
5. **同时派多个任务本机扛得住吗？走代理会不会掉授权？**
   - 推荐每个父目录预建 2–3 个复用槽位（默认单父目录上限 `MAX_IDLE_CONVS_PER_MOUNT=3`）。并发派发时仅投递瞬间串行排队，发出后多件任务在 Gemini 服务端并行跑，槽位全忙时会自动排队等待释放；
   - 代理环境建议给 Google / Gemini 域名固定稳定节点，避免频繁跨区切换 IP 触发登录态失效或重新验证。

---

## 故障排查速查表

| 现象 / 退出码 | 根因 | 解决方法 |
| :--- | :--- | :--- |
| **提示非 Apple Silicon 或 macOS < 15** | 官方 `/Applications/Gemini.app` 仅支持 M 系列芯片与 macOS 15+ | 无法在 Intel Mac 或旧系统运行；Windows / 其他平台可参考基于网页端的方案（如 [GemLatch](https://github.com/DicSeek/gemlatch)）。 |
| **退出码 `10`**（缺少辅助功能权限） | 宿主应用或 `gemini-ax-helper` 未获 macOS TCC 授权，或宿主升级后旧授权失效 | 运行 `bash scripts/doctor.sh` 查看当前宿主应用名，在「辅助功能」里添加；若已在列表里请先点 **`-` 删除再重加**，必要时 `⌘Q` 重启宿主应用。 |
| **系统弹窗「Apple 无法验证 gemini-ax-helper」** | 下载的压缩包预编译副本带 `com.apple.quarantine` 标记 | 运行 `xcode-select --install` 后重跑 `bash install.sh`，本机 `swiftc` 全新编译即可彻底消除。 |
| **退出码 `11` / `screen_locked: true`** | macOS 处于锁屏状态或 Gemini.app 未打开主窗口 | 若提示 `CGSSessionScreenIsLocked=1`，解锁 Mac 屏幕后重试即可；否则确认已登录 `/Applications/Gemini.app` |
| **退出码 `13`**（目录未连 / 无空闲槽位） | 项目目录不在当前账号已连接父目录内，或尚未预建槽位 | 先运行 `geminidock connect-folder --dir <父目录>`（或从 Finder 拖入 Gemini 窗口 / 在 `⌘,` 搜索「关联的文件夹」），再运行 `gemini-app-run prepare-pool --dir <父目录> --count 2`；多账号用户可跑 `geminidock check` 确认当前激活账号。 |
| **退出码 `15`**（助手编译/运行失败） | 未装 `swiftc` 或二进制损坏 | 执行 `xcode-select --install` 后重跑 `bash install.sh`。 |
| **GUI 宿主拉不起 `gemini-app` MCP** | GUI 应用默认最小 `PATH` 找不到 Python 或 CLI | 重新执行 `bash scripts/setup-agent.sh --agent <宿主>` 并 `⌘Q` 重启宿主应用。 |
| **关联 `desktop-commander` 后日志报 `RegisterDevice code=13`** | 原始 25 工具（55KB）含 `$schema`/`anyOf`/空 `{}` 触发服务端校验报错 | 使用最新 `bash setup-mcp.sh`（清洗为 17 个标准工具、~9.6KB），在 Gemini App「自定义 → 连接器」移除旧项后重新关联即可。 |
| **退出码 `16` / `17` / `124`**（未写完 / 超时） | 对话提前停止无 `DONE` 或超过 `--timeout` | 先读已生成的 `result.md`，通过 `geminidock status --all` 拿到 `conv_id` 后用 `--conv-id` 追问续跑。 |
| **跑久了 App 变慢** | 侧边栏对话过多或长会话内存积累 | `gemini-app-run` 会在耗时明显升高时自动重启恢复；平时也可手动重启 Gemini App 并清理旧对话。 |

---

## 安全与隐私边界

- **纯本地运行**：无遥测、不上传配置、不外传密钥。运行时状态仅保存在 `/tmp/gemini-app-run-state` 与 `<项目>/.gemini-task/`。
- **尊重 macOS 系统边界**：绝不绕过 macOS TCC 权限或 Gemini App 的 Security-Scoped Bookmark，辅助功能授权与文件夹连接均须用户本人在系统/App 界面中显式批准。
- **限定范围的自动确认**：仅在已租用的自动化任务会话中自动点击标准工具运行确认卡（`要运行吗` / `Do you want to run`），不会乱点其他系统弹窗或无关按钮。
- **仅限回环监听**：可选 `desktop-commander` 网关严格监听 `127.0.0.1`，并受 `0600` 权限的 32 字节随机 Bearer Key 保护。

---

## 详细文档导航

- [docs/best-practices.md](docs/best-practices.md) — **最佳实践手册**（4 层默认生效机制、顶层父目录暖槽、黄金闭环与避坑清单）
- [docs/setup.md](docs/setup.md) — macOS 安装手册（Apple Silicon / macOS 15+、Gatekeeper、各宿主 TCC 权限矩阵、升级与卸载）
- [docs/agents.md](docs/agents.md) — Antigravity、Codex（CLI & ChatGPT 桌面端）、Claude Code、Cursor 接入指南
- [docs/network-mcp.md](docs/network-mcp.md) — 联网能力、`desktop-commander` 网关、Schema 清洗与 Gemini App v1.153+ 说明
- [docs/reference.md](docs/reference.md) — 全部 CLI 子命令、退出码、环境变量、MCP Schema 与零弹窗架构原理
- [examples/](examples/) — 开箱即用的任务书模板与各宿主 MCP 配置示例
- [CHANGELOG.md](CHANGELOG.md) — 版本变更日志

## 卸载

```bash
bash uninstall.sh          # 卸载核心程序、软链与可选 LaunchAgent
bash uninstall.sh --all    # 同时清理各宿主 Agent 中的 gemini-app MCP 与 Skill 配置
```

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
