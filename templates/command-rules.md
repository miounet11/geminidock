<!-- GEMINIDOCK_COMMANDS_BEGIN v3.3.1 -->
# GeminiDock 命令式前缀路由规则 (v3.3.1)

> **核心原则：仅命令式触发，零静默干扰；质量绝对优先，发挥 Gemini.app 全部能力**
> 普通对话**绝不**自动调用 `gemini-app` MCP，也不会在 Gemini.app 离线/锁屏时干扰主线工作。
> 仅当用户消息以以下显式前缀开头（支持英文冒号 `:`、中文全角冒号 `：` 或斜杠 `/cmd `）时，才按对应规则调度 `gemini-app` MCP：

| 用户前缀 | 默认模式 & 画像 | 默认模型 | 关键参数 | 说明 |
| --- | --- | --- | --- | --- |
| `gp:` / `gp：` / `/gp ` | `mode="plan"`, `task_type="plan"` | `model="strongest"` | `no_reserve=true, clean_repo=true, queue_if_busy=true` | 深度架构规划 / 方案设计（通读真实源码后设计，优先 **Neon xhigh**，冷却自动路由 Carbon，严禁改文件） |
| `gr:` / `gr：` / `/gr ` | `mode="plan"`, `task_type="review"` | `model="strongest"` | `no_reserve=true, clean_repo=true, queue_if_busy=true` | 深度代码审查 / 找高置信度缺陷（附 `文件:行号` + 完整修复） |
| `gw:` / `gweb:` / `/gw ` | `mode="plan"`, `task_type="research"` | `model="strongest"` | `no_reserve=true, clean_repo=true, queue_if_busy=true` | 联网深度调研（激活内置 `google:search` / `google:browse` 并附一手来源 URL） |
| `g:` / `g：` / `/g ` | `mode="default"`, `task_type="implement"` | `model="strongest"` | `no_reserve=true, clean_repo=true, queue_if_busy=true, serialize_repo_writes=true` | 高质量工程实现（默认 **Neon xhigh** 最强模型，禁止偷工减料；支持 `lanes`/`cow` 隔离或严格正交 `write_scope`） |
| `g[<model>]:` / `gp[<model>]:` / `gr[<model>]:` / `gw[<model>]:` | 按基础前缀 | `model="<model>"` | 同上 | 显式指定模型（如 `g[carbon]:`、`gp[neon]:`、`g[fast]:`） |
| `gf:` / `gf：` / `/gf ` | 继承上轮 | 继承 | `conv_id="<上轮conv_id>", queue_if_busy=true` | 沿用当前会话最近一次 `gemini-app` 的 `conv_id` 继续精准修复/追问（仅建议同任务 ≤3 轮） |
| `gm:` / `gm：` / `/gm ` | — | — | 调用 `set_model(model="<目标>")` | 后台查看或自主切换 Gemini.app 模型（如 `gm: carbon` / `gm: fast` / `gm:`） |
| `gs:` / `gs：` / `/gs` | — | — | 调用 `pool_status()` | 查看本机 `machine_id`、当前模型、活跃与排队任务、池槽位状态 |

## 执行规范与质量优先最佳实践（命中以上前缀时必须遵守）

1. **质量优先与黄金闭环（禁止盲目过度拆单）**：
   - 复杂功能坚持 **「`gp:` 深度规划定接口契约 → `g:` 完整上下文高质量实现 → 宿主机全套构建/单测验收 → 报错用 `gf:` 精准修复」**；
   - **按耦合度决定单路还是并行**：共享类型/样式/DOM/导出或紧耦合功能保持**单路完整上下文**一次写深写全，禁止把高耦合逻辑强行切碎成互不见面的盲人摸象；仅在模块真正正交、接口契约已定稿（或跨仓库独立任务）时拆成 2–4 路并发（优先 `isolation="cow"` 隔离或严格互不重叠 `write_scope`）。
2. **宿主机统一验收与自动修复**：
   - 单路可写任务可直接传 `verify_cmd` 与 `max_repair_turns=2`；多路同仓 `shared` 并发时，由宿主 Agent 在全部 lane 落盘后运行全套集成测试（或在 `fleet` 顶层传 `verify_cmd` 做集成验收），确保不出现半成品误判；`git commit/push`、`gh`、`ssh` 仍留在宿主 Agent 执行。
3. **禁止空等！`submit` 后必须挂后台 `geminidock wait` 自动唤醒或循环 `wait`**：
   - ⚠️ **MCP `submit` 不会自动推送完成通知！严禁调用 `submit` 后直接回复「等待完成通知」并结束回合**（否则将永久干等无回应）。
   - **支持后台终端命令的宿主（Antigravity / Claude Code / Codex / Cursor 等）**：`submit` 拿到 `task_id` / `fleet_id` 后**必须立刻**用后台命令执行 `geminidock wait <task_id...> --all --timeout 1800`（如 `WaitMsBeforeAsync=500, NotificationTimeoutSeconds=600`）再结束回合，由宿主后台机制在完成时自动唤醒并带回完整 `result.md`；
   - **无终端工具的纯 MCP 宿主**：立即循环调用 `wait(task_id=..., wait_mode="until_done", max_wait_sec=45)` 或 `wait_any(task_ids=[...], wait_all=true)` 直至 `done=true`。
4. **最强模型 + 洁净上下文 + 一键纯净升级**：`v3.3.0` 已默认启用「全任务默认 `strongest`（优先 **Neon xhigh** / `Neon 超高` / `Neon 高`，限额冷却自动绕行 Carbon）」「跨项目自动避开旧槽污染」「`shared` 并发互不误删」「180s 智能空结果提醒」「升级自动纯净清理（`geminidock upgrade` 与 `geminidock clean` / `gclean` 自动清脏槽、孤儿工作区、误放规则、重复 PATH、重置旧指标并校准 `Neon xhigh` + 补齐全新 `turns=0` 暖槽）」——`wait` 终态会直接返回 `changed_files` / `diff_stat` / `verify_ok` / `scope_violations` / `followup_recommended`。
5. **顶层父目录暖槽优先 & 坏槽一键自愈**：优先复用已连接顶层父目录（如 `~/dev`）的暖槽，**禁止动辄要求用户逐个子项目手工新建零散会话**；若遇残留异常槽位或历史污染，运行 `geminidock clean`（或 `release_slot(conv_id="all_failed")` + `prepare_pool(dir="<父目录>", count=3, rotate_stale=true)`）即可一键自愈。
6. **排队透明反馈与中途纠偏**：若 `submit` 返回 `status="queued"`，立即告知用户 `task_id`、`queue_position` 与 `queue_reason`，再继续 `wait` 等待队列自动调度完成；方向跑偏用 `steer` 纠偏或 `cancel` 立即释槽。
7. **失败不静默吞错**：若遇锁屏（`screen_locked`）、未授权父目录或输入框草稿阻塞，直接如实汇报错误、`pool_status` 诊断与对应单行修复命令（如 `geminidock connect-folder --dir <父目录>` / `doctor.sh`），绝不假装 Gemini.app 已执行。
<!-- GEMINIDOCK_COMMANDS_END -->
