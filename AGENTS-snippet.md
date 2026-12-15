## 使用 Gemini App 当后台并行子代理（v2.3.2 命令前缀 + 默认最佳实践）

**核心原则：仅命令式触发（零静默干扰）** — 普通对话绝不自动调用 `gemini-app` MCP；仅当用户消息以 `gp:`、`gr:`、`g:`、`g[<model>]:`、`gf:`、`gm:`、`gs:`（或全角冒号 `：` / `/gp `、`/gr `、`/g `、`/gf `、`/gm `、`/gs`）开头时才按规则调度：

1. **前缀路由**：
   - `gp:` / `/gp `：只读方案规划（`mode="plan"`, `model="strongest"`, `no_reserve=true`, `clean_repo=true`, `queue_if_busy=true`）
   - `gr:` / `/gr `：只读代码审查（`mode="plan"`, `model="strongest"`, `no_reserve=true`, `clean_repo=true`, `queue_if_busy=true`）
   - `g:` / `/g `：代码实现/修改（`mode="default"`, `no_reserve=true`, `clean_repo=true`, `queue_if_busy=true`, `serialize_repo_writes=true`）
   - `g[<model>]:`：指定模型（如 `g[carbon]:`、`gp[neon]:`、`gr[hydrogen]:`）
   - `gf:` / `/gf `：同会话追问（传上轮 `conv_id`，建议同一会话不超过 3–4 轮，跨任务禁止复用）
   - `gm:` / `/gm `：查看或切换模型（`set_model`）
   - `gs:` / `/gs`：查看 `pool_status()`（`machine_id`、当前模型、活跃/stale 槽位与排队任务）
2. **黄金闭环与顶层父目录暖槽**：`gp:` 出方案 → `g:` 后台实现 → 宿主机跑测试/验收（`git`/`gh`/`ssh`/`npm` 留宿主机）→ 报错再用 `gf:` 回灌修复；优先复用已连接父目录（如 `~/dev`）暖槽，坏槽/旧槽先用 `release_slot(conv_id="all_failed")` / `prepare_pool(dir="<父目录>", rotate_stale=true)` 自愈，勿要求用户逐个子项目手工建槽。
3. **异步并发 + 零轮询回收**：一律用 `submit` + `wait(wait_mode="until_done", max_wait_sec=45)` / `wait_any(task_ids=...)`；返回 `status="queued"` 时透明报告 `task_id` 与 `queue_position` 并继续 `wait`。多台 Mac 按 `machine_id` 自动隔离互不抢槽。
4. **Clavue 原生 ACP & CLI 兜底**：`gemini-desktop` ACP Peer 支持 `queue_if_busy` 与 `model` 配置（worktree 须建在已连父目录下，禁放 `/tmp`）；CLI 可用 `geminidock wait` / `geminidock gc`（或加载 `scripts/shell-shortcuts.sh` 使用 `gp`/`gr`/`gd`/`gs`/`gmodel`）。
