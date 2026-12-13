---
name: gemini-app
description: 把代码编写、重构、只读规划、代码审查、联网调研或排查任务派给本机 Gemini 桌面版（Task 模式）在后台并发执行，支持异步 submit/wait/steer/cancel、ACP v1 协议与同对话追问。
---

# 用本机 Gemini App 当后台并行子代理（v2 + ACP）

当需要把任务分派给本机 `/Applications/Gemini.app` 的 Task 模式处理时，优先使用 **`gemini-app` MCP v2（异步并发）** 或 **`clavue` 原生 ACP Peer（`gemini-desktop`）**，也可直接调用 `gemini-app-run` CLI。

## 适用与分工建议
- **主动让 Gemini 桌面端参与的 5 类高频场景**：
  1. **只读架构规划（Planner）**：设 `mode="plan"`，只读源码产出实施计划，不改仓内文件。
  2. **双脑代码审查 / Diff 验收（Inspector / Critic）**：设 `mode="plan"` 审查改动与测试，宿主机跑完测试后把实测结果同会话回灌。
  3. **独立子模块编码 / 补单测 / 写文档**：可同时 `submit` 2~3 个槽位并行执行。
  4. **联网检索与公开网页调研**：Task 模式内置 `google:search` / `google:browse`，无需额外联网网关。
  5. **中途 `steer` 纠偏与多轮同会话 `followup`**。
- **不适用 / 留给宿主机主力 Agent**：
  - 需要宿主机钥匙串/外网 `curl`/`npm install`/`git push`/`gh`/`ssh` 的命令，或受 Gemini 沙盒权限限制（如 `~/.nvm` Node）的验收测试——**由宿主机运行测试并将结果通过 `followup` / `session/prompt` 回灌 Gemini 桌面端**。

## 推荐用法 1：MCP v2 异步并发（防 60s 超时 + 不阻塞主线）
1. **查槽位与挂载**：`pool_status(dir="/path/to/project")`（父目录 `~/dev` 的暖槽可自动复用）。
2. **异步派发**（1~2 秒即返回 `task_id` 与 `conv_id`，默认 `clean_repo=true` 把交接文件放到父挂载根 `.geminidock-tasks/` 不污染 Git 仓）：
   ```json
   submit(dir="/path/to/project", brief_text="...", mode="plan", clean_repo=true)
   ```
   可连续调用 `submit` 并发起多个任务，主 Agent 继续干自己的活。
3. **增量等待 / 回收**：每次调用 `wait(task_id="...", max_wait_sec=45, from_offset=0)`（避开 60s MCP 硬超时，返回增量 `delta` 与终态 `result`）。
4. **中途纠偏 / 停止 / 追问**：
   - 运行中改派：`steer(task_id="...", message="先别改 X，只看 Y")`
   - 立即停止并释槽：`cancel(task_id="...")`
   - 同一对话续问：`submit(dir="...", brief_text="...", conv_id="<conv_id>")` 或 `followup(conv_id, dir, text)`。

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
