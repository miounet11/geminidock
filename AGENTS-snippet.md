## 使用 Gemini App 当后台并行子代理（v3.3.0 最高质量工程引擎 + 一键纯净升级）

**核心原则：仅命令式触发（零静默干扰）；质量绝对优先** — 普通对话绝不自动调用 `gemini-app` MCP；仅当用户消息以 `gp:`、`gr:`、`gw:`、`g:`、`g[<model>]:`、`gf:`、`gm:`、`gs:`（或全角冒号 `：` / `/gp ` 等）开头时才按规则调度：

1. **前缀路由（默认最强模型 Neon xhigh）**：`gp:`（深度架构规划）、`gr:`（深度代码审查）、`gw:`/`gweb:`（联网调研 `google:search`/`google:browse`）、`g:`（高质量工程实现，默认 `strongest` 优先 **Neon xhigh**）、`g[<model>]:`（指定模型）、`gf:`（同任务短追问 ≤3 轮）、`gm:`（切模型）、`gs:`（查池/队列）。
2. **质量优先，合理拆单**：复杂需求优先走 **「`gp:` 定契约 → `g:` 完整上下文高质量实现 → 宿主机统一集成验收 → `gf:` 精准修复」**。共享类型/样式/DOM 或强耦合功能保持**单路完整上下文**一次写透，禁止强行切碎；仅接口契约已定稿的真正正交模块才拆 2–4 路并发（`isolation="cow"` 或严格互不重叠 `write_scope`）。
3. **宿主机 `verify_cmd` + 自动修复闭环**：单路可写任务直接传 `verify_cmd`（自动加载 `~/.nvm`/Go/Homebrew PATH）与 `max_repair_turns=2`；`fleet` 多路在全部波次落盘后统一验收；`git commit/push`、`gh`、`ssh` 留给宿主 Agent。
4. **Clavue 原生 ACP & CLI 兜底**：`gemini-desktop` ACP Peer 自动透传 `writeScope`/`verifyCmd`/`maxRepairTurns` 并实时推送 `file_activity`；CLI 支持 `geminidock upgrade`（永久一条命令自升级并自动执行纯净清理与优化）、`geminidock clean [--dry-run] [--deep]`（随时一键清除历史脏槽/孤儿工作区/误放规则/旧指标并校准 `Neon xhigh` + 补齐全新 `turns=0` 暖槽）、`geminidock fleet --spec ...`、`geminidock wait`、`geminidock gc`（或 `scripts/shell-shortcuts.sh` 的 `gupgrade`/`gclean`/`gfleet`/`gp`/`gr`/`gweb`/`gd`/`gf`/`gw`/`gfix`/`gs`/`gmodel`）。
