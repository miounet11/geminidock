## 使用 Gemini App 当后台并行子代理（v3.1.0 Clavue-ACP 同级高并发 Fleet + 一键自升级）

**核心原则：仅命令式触发（零静默干扰）** — 普通对话绝不自动调用 `gemini-app` MCP；仅当用户消息以 `gp:`、`gr:`、`gw:`、`g:`、`g[<model>]:`、`gf:`、`gm:`、`gs:`（或全角冒号 `：` / `/gp ` 等）开头时才按规则调度：

1. **前缀路由**：`gp:`（只读规划）、`gr:`（只读审查）、`gw:`/`gweb:`（联网调研 `google:search`/`google:browse`）、`g:`（可写实现）、`g[<model>]:`（指定模型）、`gf:`（同任务短追问 ≤3–4 轮）、`gm:`（切模型）、`gs:`（查池/队列）。
2. **同仓多路真并发（4×–6×提速）**：涉及 ≥2 个独立模块/文件的复杂任务，**严禁塞进单个巨型单路任务**！用 `submit(dir=..., lanes=[...], isolation="cow"|"shared", max_concurrency=6)` 一键跑 DAG 多路并行，或并发多次 `submit(..., write_scope=[...])`（互不重叠的 `write_scope` 同仓真并发 + 自动弹性扩槽至 6 并发），再用 `wait` / `wait_any` 零轮询回收。
3. **宿主机 `verify_cmd` + 自动修复闭环**：可写任务直接传 `verify_cmd`（自动加载 `~/.nvm`/Go/Homebrew PATH）与 `max_repair_turns=2`，失败或越界修改时 `geminidockd` 自动同会话修复到绿；`git commit/push`、`gh`、`ssh` 留给宿主 Agent。
4. **Clavue 原生 ACP & CLI 兜底**：`gemini-desktop` ACP Peer 自动透传 `writeScope`/`verifyCmd`/`maxRepairTurns` 并实时推送 `file_activity`；CLI 支持 `geminidock upgrade`（永久一条命令自升级与残留自愈）、`geminidock fleet --spec ...`、`geminidock wait`、`geminidock gc`（或 `scripts/shell-shortcuts.sh` 的 `gupgrade`/`gfleet`/`gp`/`gr`/`gweb`/`gd`/`gf`/`gw`/`gfix`/`gs`/`gmodel`）。
