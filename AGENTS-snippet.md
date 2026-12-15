## 使用 Gemini App 当后台并行子代理（v2.4.0 零感知提速 + 默认最佳实践）

**核心原则：仅命令式触发（零静默干扰）** — 普通对话绝不自动调用 `gemini-app` MCP；仅当用户消息以 `gp:`、`gr:`、`gw:`、`g:`、`g[<model>]:`、`gf:`、`gm:`、`gs:`（或全角冒号 `：` / `/gp `、`/gr `、`/gw `、`/g `、`/gf `、`/gm `、`/gs`）开头时才按规则调度：

1. **前缀路由（带任务画像 `task_type`）**：
   - `gp:` / `/gp `：只读方案规划（`mode="plan"`, `task_type="plan"`, `model="strongest"`, `no_reserve=true`, `clean_repo=true`, `queue_if_busy=true`）
   - `gr:` / `/gr `：只读代码审查（`mode="plan"`, `task_type="review"`, `model="strongest"`, `no_reserve=true`, `clean_repo=true`, `queue_if_busy=true`）
   - `gw:` / `gweb:` / `/gw `：联网深度调研（`mode="plan"`, `task_type="research"`, `model="strongest"`，激活内置 `google:search`/`google:browse` 并附来源 URL）
   - `g:` / `/g `：代码实现/修改（`mode="default"`, `task_type="implement"`, `no_reserve=true`, `clean_repo=true`, `queue_if_busy=true`, `serialize_repo_writes=true`）
   - `g[<model>]:`：指定模型（如 `g[carbon]:`、`gp[neon]:`、`gr[hydrogen]:`）
   - `gf:` / `/gf `：同会话追问（传上轮 `conv_id`，建议 `followup_recommended=true` 且同一会话 ≤3–4 轮，跨任务禁止复用）
   - `gm:` / `/gm `：查看或切换模型（`set_model`）
   - `gs:` / `/gs`：查看 `pool_status()`（`machine_id`、当前模型、活跃/stale 槽位与排队任务）
2. **多倍效率并行拆单 + 黄金闭环**：独立模块/仓库/审查维度主动拆成 2–3 个 `submit` 并发派发并用 `wait_any(..., wait_all=true)` 回收；`gp:` 出方案 → `g:` 后台实现 → 宿主机跑测试/验收（`git`/`gh`/`ssh`/`npm` 留宿主机）→ 报错再用 `gf:` 回灌修复。
3. **零感知自愈 & 交付直读**：支持零槽位最宽父目录自动建槽、模型限额 15 分钟冷却自动绕行、自动注入 Git 上下文及 `wait` 直返 `changed_files` / `diff_stat` / `followup_recommended`；优先复用父目录暖槽，勿要求用户逐个子项目手工建槽。
4. **Clavue 原生 ACP & CLI 兜底**：`gemini-desktop` ACP Peer 支持 `queue_if_busy` 与 `model` 配置（worktree 须建在已连父目录下，禁放 `/tmp`）；CLI 支持 `geminidock wait` / `geminidock gc`（或 `scripts/shell-shortcuts.sh` 的 `gp`/`gr`/`gweb`/`gd`/`gf`/`gw`/`gfix`/`gs`/`gmodel`）。
