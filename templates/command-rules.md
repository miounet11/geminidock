<!-- GEMINIDOCK_COMMANDS_BEGIN v3.1.0 -->
# GeminiDock 命令式前缀路由规则 (v3.1.0)

> **核心原则：仅命令式触发，零静默干扰**
> 普通对话**绝不**自动调用 `gemini-app` MCP，也不会在 Gemini.app 离线/锁屏时干扰主线工作。
> 仅当用户消息以以下显式前缀开头（支持英文冒号 `:`、中文全角冒号 `：` 或斜杠 `/cmd `）时，才按对应规则调度 `gemini-app` MCP：

| 用户前缀 | 默认模式 & 画像 | 默认模型 | 关键参数 | 说明 |
| --- | --- | --- | --- | --- |
| `gp:` / `gp：` / `/gp ` | `mode="plan"`, `task_type="plan"` | `model="strongest"` | `no_reserve=true, clean_repo=true, queue_if_busy=true` | 只读方案规划 / 架构设计（优先 Carbon，冷却期自动路由 Neon，严禁改文件） |
| `gr:` / `gr：` / `/gr ` | `mode="plan"`, `task_type="review"` | `model="strongest"` | `no_reserve=true, clean_repo=true, queue_if_busy=true` | 只读代码审查 / 找高置信度 Bug（附 `文件:行号` + 最小修复） |
| `gw:` / `gweb:` / `/gw ` | `mode="plan"`, `task_type="research"` | `model="strongest"` | `no_reserve=true, clean_repo=true, queue_if_busy=true` | 联网深度调研（激活内置 `google:search` / `google:browse` 并附来源 URL） |
| `g:` / `g：` / `/g ` | `mode="default"`, `task_type="implement"` | 继承/智能 | `no_reserve=true, clean_repo=true, queue_if_busy=true, serialize_repo_writes=true` | 后台代码实现 / 修改（支持 `write_scope` 同仓真并发、`verify_cmd` 自动修复、多路 `lanes` DAG 编排） |
| `g[<model>]:` / `gp[<model>]:` / `gr[<model>]:` / `gw[<model>]:` | 按基础前缀 | `model="<model>"` | 同上 | 显式指定模型（如 `g[carbon]:`、`gp[neon]:`、`gr[hydrogen]:`） |
| `gf:` / `gf：` / `/gf ` | 继承上轮 | 继承 | `conv_id="<上轮conv_id>", queue_if_busy=true` | 沿用当前会话最近一次 `gemini-app` 的 `conv_id` 继续追问（建议 `followup_recommended=true` 时使用） |
| `gm:` / `gm：` / `/gm ` | — | — | 调用 `set_model(model="<目标>")` | 后台查看或自主切换 Gemini.app 模型（如 `gm: carbon` / `gm: fast` / `gm:`） |
| `gs:` / `gs：` / `/gs` | — | — | 调用 `pool_status()` | 查看本机 `machine_id`、当前模型、活跃与排队任务、池槽位状态 |

## 执行规范与默认最佳实践（命中以上前缀时必须遵守）

1. **同仓多路真并发（4×–6×提速，全面对标 `clavuecli` ACP）**：涉及 ≥2 个独立模块/文件的复杂任务时，**严禁塞进单个巨型单路任务**！必须按互不交叉的文件边界拆成 2–6 路，通过 `submit(dir=..., lanes=[...], isolation="cow"|"shared", max_concurrency=6)` 一键走 DAG 波次并发，或并发调用多次 `submit(..., write_scope=[...])`（`write_scope` 互不重叠时同仓库真并发 + 自动弹性扩槽至 6 并发），再用单次 `wait(task_id=fleet_id)` 或 `wait_any(task_ids=[...], wait_all=true)` 零轮询回收。
2. **宿主机 `verify_cmd` + 自动修复闭环**：可写实现任务优先直接传入 `verify_cmd`（如 `"node --test ..."` / `"pytest"`）与 `max_repair_turns=2`，`geminidockd` 会在宿主机完整环境（自动挂载 `~/.nvm`/Go/Homebrew）跑单测并在失败或越界修改时自动同会话修到绿；`git commit/push`、`gh`、`ssh` 仍留在宿主 Agent 执行。
3. **只用异步通道 + 零轮询回收**：一律使用 `gemini-app` MCP 的 `submit`（不要用同步阻塞 `dispatch`），拿到 `task_id`/`fleet_id` 后使用 `wait(task_id=..., wait_mode="until_done", max_wait_sec=45)` 或 `wait_any(task_ids=[...], wait_all=true)`；在支持后台命令的宿主中也可直接运行 `geminidock wait <task_id...> --all --timeout 1800` 或 `geminidock fleet --spec ...`。
4. **零感知自愈 & 一条命令升级**：`v3.1.0` 已默认启用「弹性扩槽（最多 6 并发）」「模型限额 15 分钟冷却绕行」「多信号工作区保活」「自动注入 Git 上下文与交付 Diff/验收结果」——`wait` 终态会直接返回 `changed_files` / `diff_stat` / `verify_ok` / `scope_violations` / `followup_recommended`，直接用于验收；后续升级 GeminiDock 只需直接运行 `geminidock upgrade`（或 `curl -fsSL https://raw.githubusercontent.com/miounet11/geminidock/main/install.sh | bash`）。
5. **顶层父目录暖槽优先 & 坏槽先自愈**：优先复用已连接顶层父目录（如 `~/dev`）的暖槽，**禁止动辄要求用户逐个子项目手工新建零散会话**；若遇残留异常槽位，先用 `release_slot(conv_id="all_failed")` 或 `prepare_pool(dir="<父目录>", count=3, rotate_stale=true)` 自愈。
6. **排队透明反馈与中途纠偏**：若 `submit` 返回 `status="queued"`，立即告知用户 `task_id`、`queue_position` 与 `queue_reason`，再继续 `wait` 等待队列自动调度完成；方向跑偏用 `steer` 纠偏或 `cancel` 立即释槽。
7. **失败不静默吞错**：若遇锁屏（`screen_locked`）、未授权父目录或输入框草稿阻塞，直接如实汇报错误、`pool_status` 诊断与对应单行修复命令（如 `geminidock connect-folder --dir <父目录>` / `doctor.sh`），绝不假装 Gemini.app 已执行。
<!-- GEMINIDOCK_COMMANDS_END -->
