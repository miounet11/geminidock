---
name: gemini-app
description: 把代码编写、重构、只读规划、代码审查、联网调研或排查任务派给本机 Gemini 桌面版（Task 模式）在后台并发执行，支持异步 submit/wait/steer/cancel、ACP v1 协议与同对话追问。
---

# 用本机 Gemini App 当后台并行子代理（v3.3.1 最高质量工程引擎 + 自动唤醒等待 + 一键纯净升级）

当需要把任务分派给本机 `/Applications/Gemini.app` 的 Task 模式处理时，优先使用 **`gemini-app` MCP v2（异步并发 + 自动排队）** 或 **`clavue` 原生 ACP Peer（`gemini-desktop`）**，也可直接调用 `gemini-app-run` CLI。

> **命令式触发原则**：普通对话绝不自动触发 `gemini-app` MCP，仅在用户消息以 `gp:` / `gr:` / `gw:` / `g:` / `g[<model>]:` / `gf:` / `gs:`（或全角 `：` / `/gp ` 等）开头时按对应模式派发；Gemini.app 不可用时如实汇报，不干扰主线。

## 默认最佳实践（所有项目通用 SOP，详见 `docs/best-practices.md`）
1. **质量优先 + 黄金闭环（不盲目拆碎）**：复杂需求优先 **「`gp:` 深度规划定接口契约 → `g:` 完整上下文高质量实现（默认 `strongest` / **Neon xhigh**）→ 宿主机全套测试验收 → `gf:` 精准修复」**；强耦合功能保持**单路完整上下文**一次写深写全，仅接口定稿、严格正交的模块才拆 2–4 路并发（优先 `isolation="cow"` 或严格互不重叠 `write_scope`）。
2. **宿主机 `verify_cmd` + 自动修复闭环**：单路可写任务传入 `verify_cmd` 与 `max_repair_turns=2`，`geminidockd` 自动挂载完整 Node/nvm/Go/Homebrew PATH 跑验证，失败或越界 `write_scope` 时自动同会话修到绿；`shared` 并发自动排除队友文件且不抢跑全仓验收。
3. **洁净上下文 & 顶层父目录暖槽**：只连顶层工作目录（`geminidock connect-folder --dir ~/dev`）并预建 3–4 个暖槽；`v3.2.0` 支持跨项目自动优先全新洁净槽（`last_project_dir` 亲和 + 6 轮轮换）、180s 智能空结果提醒、多信号工作区保活与空闲静默轮换老化槽。**禁止要求用户为单个子项目手工新建零散会话。**
4. **联网深度调研（`gw:` / `task_type="research"`）**：激活 Gemini.app 原生 `google:search` / `google:browse` 查最新一手官方文档并返回真实来源 URL。
5. **一键纯净清理 & 自升级**：日常遇到历史脏槽、孤儿工作区或残留规则直接运行 `geminidock clean`（或 `--deep` / `gclean`），自动清除全部历史污染并安全校准 `Neon xhigh` + 补齐全新 `turns=0` 暖槽；本机升级直接运行 `geminidock upgrade` 自动完成源码更新、宿主同步、纯净清理与体检（新机一行安装：`curl -fsSL https://raw.githubusercontent.com/miounet11/geminidock/main/install.sh | bash`）。

## 适用与分工建议
- **主动让 Gemini 桌面端参与的 5 类高频场景**：
  1. **只读架构规划（Planner）**：设 `mode="plan"`，只读源码产出实施计划，不改仓内文件。
  2. **双脑代码审查 / Diff 验收（Inspector / Critic）**：设 `mode="plan"` 审查改动与测试，宿主机跑完测试后把实测结果同会话回灌。
  3. **独立子模块编码 / 补单测 / 写文档**：可同时 `submit` 2~3 个槽位并行执行。
  4. **联网检索与公开网页调研**：Task 模式内置 `google:search` / `google:browse`，无需额外联网网关。
  5. **中途 `steer` 纠偏与多轮同会话 `followup`**。
- **不适用 / 留给宿主机主力 Agent**：
  - 需要宿主机钥匙串/外网 `curl`/`npm install`/`git push`/`gh`/`ssh` 的命令，或受 Gemini 沙盒权限限制（如 `~/.nvm` Node）的验收测试——**由宿主机运行测试并将结果通过 `followup` / `session/prompt` 回灌 Gemini 桌面端**。

## 推荐用法 1：MCP v2 异步并发（12 工具，防 60s 超时 + 不阻塞主线）
1. **查槽位与队列**：`pool_status(dir="/path/to/project")`（父目录 `~/dev` 的暖槽可自动复用，返回 `active_tasks_detail`、`pool_summary` 与 `queue_waiting`）。
2. **异步派发与 10 任务排队**（1~2 秒即返回 `task_id`，默认 `clean_repo=true` 把交接文件放到父挂载根 `.geminidock-tasks/` 不污染 Git 仓，`queue_if_busy=true` 槽忙自动排队返回 `status="queued"` 与 `queue_position`）：
   ```json
   submit(dir="/path/to/project", brief_text="...", mode="plan", clean_repo=true, no_reserve=true, model="strongest", queue_if_busy=true, priority=5, serialize_repo_writes=true)
   ```
   - `mode="plan"` 默认启用 `no_reserve=true`；首行含 `[重]`/`[方案]` 或显式传 `model="carbon"` / `"neon"` / `"strongest"` 时纯后台自动切换模型（支持 `carbon:highest` 等后缀自动剥离）。
   - 同仓库可写任务（`serialize_repo_writes=true`）自动串行防冲突；只读 `mode="plan"` 与其他仓库任务不阻塞并发；多 Mac 同账号按 `machine_id` 自动隔离槽位。
   - 可连续调用 `submit` 并发起多个任务，主 Agent 继续干自己的活。
3. **禁止空等！`submit` 后必须挂后台 `geminidock wait` 唤醒或循环 `wait`**：
   - **重要铁律**：MCP `submit` 不会自动推送完成通知！拿到 `task_id` 后**严禁**直接输出“等待完成通知”并结束回合。
   - **支持后台终端命令的宿主（Antigravity / Claude Code / Codex / Cursor）**：立刻后台运行 `geminidock wait <task_id...> --all --timeout 1800`（完成后自动唤醒宿主并输出完整 `result.md`）。
   - **纯 MCP 宿主**：循环调用 `wait(task_id="...", wait_mode="until_done", max_wait_sec=45)` 或 `wait_any(task_ids=["t1", "t2"], max_wait_sec=45)` 直至 `done=true`。
4. **中途纠偏 / 停止 / 追问 / 释槽 / 切模型**：
   - 运行中改派：`steer(task_id="...", message="先别改 X，只看 Y")`
   - 立即停止并释槽：`cancel(task_id="...")`
   - 同一对话续问（仅限同任务 ≤3–4 轮短追问，跨任务勿复用旧 `conv_id`）：`submit(dir="...", brief_text="...", conv_id="<conv_id>")` 或 `followup(conv_id, dir, text)`（支持 `c_xxx` 短 ID）。
   - 手动释槽 / 清失败槽 / 轮换旧槽：`release_slot(conv_id="all_failed")`、`prepare_pool(dir="~/dev", count=2, rotate_stale=true)`。
   - 读取/切换模型：`set_model(model="carbon")` 或 `set_model()` 只读查询。

## 推荐用法 2：Clavue 原生 ACP Peer（`gemini-desktop`）
`~/.clavue/acp-peers/gemini-desktop.json` 已注册原生 ACP v1 通道（基于 `geminidock-acp` + `geminidockd`）：
- 单次运行：`clavue peers run gemini-desktop "<任务>" --cwd /Users/<你>/dev/<项目>`
- 探活：`clavue acp-fleet probe --peer gemini-desktop --cwd /Users/<你>/dev/<项目> --json`
- 编排（`FleetRun`）：务必使用 `isolation="shared"`（或把 worktree 放在已连接的 `~/dev` 下），勿放 `/tmp`。

## 推荐用法 3：CLI（`gemini-app-run`）
```bash
gemini-app-run --dir /path/to/project --brief /tmp/gemini-brief.md --task-root mount --no-reserve --timeout 20
gemini-app-run --dir /path/to/project --conv-id <conv_id> --brief /tmp/followup.md
gemini-app-run status --all
gemini-app-run pool-status
```
