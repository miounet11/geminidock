# GeminiDock 最佳实践手册（默认跨全项目生效）

[← 返回中文 README](../README.md) | [多机升级提示词](multi-mac-prompt.md)

GeminiDock 从 **v3.0.0–v3.3.1** 起兼具 Clavue-ACP 多路编排速度、**Neon xhigh 最强模型质量优先引擎**、**后台自动唤醒等待（`geminidock wait`）** 与 **一键纯净升级/清理（`geminidock clean`）**：支持全任务默认 `strongest`（**Neon xhigh** / 最高思考等级优先）、跨项目自动洁净新槽、`shared` 并发队友边界隔离、原生 DAG `lanes` + APFS CoW 隔离（`<mount>/.geminidock-workspaces/`）、宿主机 `verify_cmd` 自动修复闭环、升级自动清除历史脏槽/孤儿工作区/误放规则/旧指标与内置 `geminidock upgrade` 自升级。只需在每台 Mac 跑一次安装，以后日常直接运行 `geminidock upgrade`（或随时 `geminidock clean`）即可保持本机所有项目与全部宿主配置处于最新、最洁净的最佳实践：

1. **全局规则层**（[templates/command-rules.md](../templates/command-rules.md)）：`setup-agent.sh` 自动注入 Antigravity、Codex、Claude Code、Cursor、Clavue、Grok Build 的全局规则文件。
2. **全局 Skill 层**（[skills/gemini-app/SKILL.md](../skills/gemini-app/SKILL.md)）：写入 `~/.agents/skills/gemini-app/` 等宿主目录（避开 `~/.gemini/config/skills/` 防套娃）。
3. **MCP 工具契约层**（[mcp_server.py](../mcp_server.py)）：硬默认 `clean_repo=true`、`queue_if_busy=true`、`serialize_repo_writes=true`、`wait_mode="until_done"` 与沙箱自动迁回，并在工具描述中内置防坑约束。
4. **体检自纠层**（[scripts/doctor.sh](../scripts/doctor.sh)）：自动检查 `failed`/`stale` 槽位积压与各宿主全局规则版本漂移，直接给出单行修复命令。

---

## 六大核心最佳实践

### 1. 只连顶层父目录 + 预热 2–3 个暖槽
- 使用 `geminidock connect-folder --dir ~/dev`（或 `~/Dev`）授权顶层工作目录，下面所有子仓库自动命中复用，**不要**把零散子项目逐个单独挂载。
- 预建 2–3 个暖槽：`geminidock prepare-pool --dir ~/dev --count 3`。
- 使用 Clavue `FleetRun` 时，worktree 必须建在已连接的父目录下，**不要**放到 `/tmp`。

### 2. 命令前缀与模型分层
| 前缀 | 默认行为 | 适用场景 |
| --- | --- | --- |
| `gp:` / `/gp ` | `mode="plan"`, `model="strongest"`, `no_reserve=true` | 架构规划、方案设计（只读不改文件，用完即还槽） |
| `gr:` / `/gr ` | `mode="plan"`, `model="strongest"`, `no_reserve=true` | 代码审查、Diff 找高置信度 Bug |
| `gw:` / `gweb:` / `/gw ` | `mode="plan"`, `task_type="research"` | 联网深度调研（激活原生 `google:search`/`google:browse` 并附来源 URL） |
| `g:` / `/g ` | `mode="default"`, `serialize_repo_writes=true` | 后台编码实现、重构、补单测（同仓写任务自动串行，自动注入 Git 上下文） |
| `g[neon]:` 等 | 显式指定模型 | 需要指定 `carbon` / `neon` / `hydrogen` 时使用 |
| `gf:` / `/gf ` | 继承上轮 `conv_id` | **仅限同任务 ≤3–4 轮短追问**；换新任务务必新开 |
| `gs:` / `gm:` | `pool_status()` / `set_model()` | 查看本机 `machine_id`、队列/槽位健康度、切换模型 |

### 3. 宿主 Agent 与 Gemini.app 黄金闭环
- **Gemini.app 负责**：只读规划（`gp:`）、独立子模块编码/重构/单测（`g:`）、代码审查（`gr:`）、内置 `google:search` / `google:browse` 网页检索。
- **宿主 Agent 负责**：`git commit/push`、`gh`、`ssh`、`npm/pip install` 以及依赖 `~/.nvm`、本机代理或钥匙串的编译与真机验收测试。
- **推荐闭环**：`gp:` 出方案 → `g:` 后台实现 → 宿主机跑编译与测试 → 如有报错用 `gf:` 回灌日志修复 → 宿主机验收提交。

### 4. 高命中率任务书四要素
1. **明确范围**：写清项目绝对路径与允许读/改的目录或文件；
2. **明确禁令**：不执行 `git commit/push`，不跑宿主机环境命令；
3. **明确输出格式**：例如审查要求「只列高置信度问题并附 `文件路径:行号` + 最小修复」；
4. **并行拆边界**：同时派 2–3 个 `g:` 任务时拆成互不修改同一文件的模块（同仓写任务会自动串行排队）。

### 5. 异步排队 + 零轮询回收
- 始终使用 `submit` + `wait(wait_mode="until_done", max_wait_sec=45)` 或 `wait_any(task_ids=[...])`（终端支持后台命令时可用 `geminidock wait <id...> --all --timeout 1800`）。
- 槽位全忙时 `submit` 返回 `status="queued"` 与 `queue_position`，**直接继续 `wait` 即可，勿重复提交**；方向跑偏用 `steer` 纠偏或 `cancel` 立即释槽。

### 6. 日常槽位治理与多 Mac / 锁屏防坑
- 定期轮换高轮次/大备份老化槽位：`geminidock prepare-pool --dir ~/dev --count 2 --rotate-stale && geminidock gc`。
- 遇失败或错配槽位先自愈：`geminidock release-slot --all-failed`，再跑 `bash ~/.local/share/geminidock/scripts/doctor.sh`。
- **多 Mac 同账号**：每台 Mac 按 `machine_id` 隔离，各自跑一次 `prepare-pool`；
- **防锁屏与草稿**：长任务期间可开 `caffeinate -di` 防锁屏；若提示输入框有未发送草稿，发送或清空后即可恢复自动维护。
