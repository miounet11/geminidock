## 使用 Gemini App 当后台并行子代理（v2.2.0 命令前缀 + 异步队列 + 多机隔离）

**核心原则：仅命令式触发（零静默干扰）** — 普通对话绝不自动调用 `gemini-app` MCP；仅当用户消息以 `gp:`、`gr:`、`g:`、`g[<model>]:`、`gf:`、`gs:`（或全角冒号 `：` / `/gp `、`/gr `、`/g `、`/gf `、`/gs`）开头时才按规则调度：

1. **前缀路由**：
   - `gp:` / `/gp `：只读方案规划（`mode="plan"`, `model="carbon"`, `no_reserve=true`, `clean_repo=true`, `queue_if_busy=true`）
   - `gr:` / `/gr `：只读代码审查（`mode="plan"`, `model="carbon"`, `no_reserve=true`, `clean_repo=true`, `queue_if_busy=true`）
   - `g:` / `/g `：代码实现/修改（`mode="default"`, `no_reserve=true`, `clean_repo=true`, `queue_if_busy=true`, `serialize_repo_writes=true`）
   - `g[<model>]:`：指定模型（如 `g[carbon]:`、`gp[neon]:`、`gr[hydrogen]:`）
   - `gf:` / `/gf `：同会话追问（传上轮 `conv_id`）
   - `gs:` / `/gs`：查看 `pool_status()`（`machine_id`、当前模型、活跃与排队任务）
2. **异步并发 + 10 任务排队防撞**：一律用 `submit` + `wait(max_wait_sec=45)` 循环；若返回 `status="queued"`，报告 `task_id` 与 `queue_position` 后继续 `wait`。同仓库可写任务自动串行，只读 `plan` 与其他仓库并行，多台 Mac 同账号按 `machine_id` 自动隔离互不抢槽。
3. **Clavue 原生 ACP 通道**：`gemini-desktop` ACP Peer（`geminidock-acp`）同样支持 `queue_if_busy` 与 `model` 配置。
4. **CLI 兜底**：`geminidock --dir <项目> --brief <任务书.md> --task-root mount --no-reserve`（或加载 `scripts/shell-shortcuts.sh` 后直接用 `gp` / `gr` / `gd` / `gs` / `gmodel`）。
