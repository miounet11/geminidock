<!-- GEMINIDOCK_COMMANDS_BEGIN v2.4.0 -->
# GeminiDock 命令式前缀路由规则 (v2.4.0)

> **核心原则：仅命令式触发，零静默干扰**
> 普通对话**绝不**自动调用 `gemini-app` MCP，也不会在 Gemini.app 离线/锁屏时干扰主线工作。
> 仅当用户消息以以下显式前缀开头（支持英文冒号 `:`、中文全角冒号 `：` 或斜杠 `/cmd `）时，才按对应规则调度 `gemini-app` MCP：

| 用户前缀 | 默认模式 & 画像 | 默认模型 | 关键参数 | 说明 |
| --- | --- | --- | --- | --- |
| `gp:` / `gp：` / `/gp ` | `mode="plan"`, `task_type="plan"` | `model="strongest"` | `no_reserve=true, clean_repo=true, queue_if_busy=true` | 只读方案规划 / 架构设计（优先 Carbon，冷却期自动路由 Neon，严禁改文件） |
| `gr:` / `gr：` / `/gr ` | `mode="plan"`, `task_type="review"` | `model="strongest"` | `no_reserve=true, clean_repo=true, queue_if_busy=true` | 只读代码审查 / 找高置信度 Bug（附 `文件:行号` + 最小修复） |
| `gw:` / `gweb:` / `/gw ` | `mode="plan"`, `task_type="research"` | `model="strongest"` | `no_reserve=true, clean_repo=true, queue_if_busy=true` | 联网深度调研（激活内置 `google:search` / `google:browse` 并附来源 URL） |
| `g:` / `g：` / `/g ` | `mode="default"`, `task_type="implement"` | 继承/智能 | `no_reserve=true, clean_repo=true, queue_if_busy=true, serialize_repo_writes=true` | 后台代码实现 / 修改（同仓写任务自动串行防冲突，自动注入 Git 上下文） |
| `g[<model>]:` / `gp[<model>]:` / `gr[<model>]:` / `gw[<model>]:` | 按基础前缀 | `model="<model>"` | 同上 | 显式指定模型（如 `g[carbon]:`、`gp[neon]:`、`gr[hydrogen]:`） |
| `gf:` / `gf：` / `/gf ` | 继承上轮 | 继承 | `conv_id="<上轮conv_id>", queue_if_busy=true` | 沿用当前会话最近一次 `gemini-app` 的 `conv_id` 继续追问（建议 `followup_recommended=true` 时使用） |
| `gm:` / `gm：` / `/gm ` | — | — | 调用 `set_model(model="<目标>")` | 后台查看或自主切换 Gemini.app 模型（如 `gm: carbon` / `gm: fast` / `gm:`） |
| `gs:` / `gs：` / `/gs` | — | — | 调用 `pool_status()` | 查看本机 `machine_id`、当前模型、活跃与排队任务、池槽位状态 |

## 执行规范与默认最佳实践（命中以上前缀时必须遵守）

1. **只用异步通道 + 零轮询回收**：一律使用 `gemini-app` MCP 的 `submit`（不要用同步阻塞 `dispatch`），拿到 `task_id` 后优先使用 `wait(task_id=..., wait_mode="until_done", max_wait_sec=45)` 或 `wait_any(task_ids=[...], wait_all=true)`；在支持后台命令的宿主中也可直接运行 `geminidock wait <task_id...> --all --timeout 1800` 单次零轮询回收。
2. **多倍效率并行拆单（Fan-out）**：复杂任务涉及多个独立模块、仓库或审查角度时，主动拆成 2–3 个互不修改同一文件的 `submit` 并发派发（同一仓库的 `implement` 自动串行，只读 `plan`/`review`/`research` 与跨仓库任务真并发），再用单次 `wait_any(..., wait_all=true)` 一次性回收。
3. **黄金闭环与宿主分工**：优先 `gp:`（规划）→ `g:`（后台实现）→ 宿主机跑编译/单测/真机验收 → 报错再用 `gf:` 同会话回灌修复；`git commit/push`、`gh`、`ssh`、`npm/pip` 以及依赖 `~/.nvm`/本机代理/钥匙串的命令一律留在宿主 Agent 执行。
4. **零感知自愈 & 交付直读**：`v2.4.0` 已默认启用「零槽位自动建槽」「模型限额 15 分钟冷却自动绕行」「自动注入 Git 上下文与交付 Diff」——`wait` 终态会直接返回 `changed_files` / `diff_stat` / `followup_recommended`，直接用于验收（无需额外查池/手工重挂槽位）；仅在 `followup_recommended=true` 且同任务 ≤3–4 轮时用 `gf:`，跨独立任务禁止复用旧 `conv_id`。
5. **顶层父目录暖槽优先 & 坏槽先自愈**：优先复用已连接顶层父目录（如 `~/dev`）的暖槽，**禁止动辄要求用户逐个子项目手工新建零散会话**；若遇残留异常槽位，先用 `release_slot(conv_id="all_failed")` 或 `prepare_pool(dir="<父目录>", count=2, rotate_stale=true)` 自愈。
6. **排队透明反馈与中途纠偏**：若 `submit` 返回 `status="queued"`，立即告知用户 `task_id`、`queue_position` 与 `queue_reason`，再继续 `wait` 等待队列自动调度完成，无需重复提交；方向跑偏用 `steer` 纠偏或 `cancel` 立即释槽。
7. **失败不静默吞错**：若遇锁屏（`screen_locked`）、未授权父目录或输入框草稿阻塞，直接如实汇报错误、`pool_status` 诊断与对应单行修复命令（如 `geminidock connect-folder --dir <父目录>` / `doctor.sh`），绝不假装 Gemini.app 已执行。
<!-- GEMINIDOCK_COMMANDS_END -->
