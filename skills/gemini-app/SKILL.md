---
name: gemini-app
description: gapp 是本机 Gemini App。gappne 用 Neon，gappcar 用 Carbon，gapphy 用 Hydrogen。用 dispatch / followup / status 后台派发并回收结果。
---

# 用 gapp（本机 Gemini App）当子代理

<!-- GAPP_ALIAS_BEGIN -->
用户把 Gemini App 叫做 **gapp**。

| 口令 | 模型 |
| --- | --- |
| `gapp` | 当前模型 |
| `gappne` | Neon |
| `gappcar` | Carbon |
| `gapphy` | Hydrogen |

`gappne /Users/me/projects/my-app 给 src/parser.py 补齐单元测试并跑通，做完给我总结` 就是 `dispatch(dir=该路径, model=Neon, brief_text=其余要求)`。返回 `running` 时用 `status(task_id=...)` 回收，不要重派。
<!-- GAPP_ALIAS_END -->

当需要把一件独立的活（如实现功能、写测试、代码审查、仓内调研）分派给本机 `/Applications/Gemini.app` 的 Task 模式处理时，使用 `gemini-app-run`（或已配置的 `gemini-app` MCP 工具）。口令、回收和分工的最佳实践见仓库里的 `MAIN-USE.md`。

## 适用与限制
- **适用**：目标目录已关联到 Gemini App（或其父目录已预连，如 `~/work`），任务可独立在项目目录内读写文件并跑本地命令。
- **不适用**：
  - 目标目录不在任何已连接父目录内（先跑 `gemini-app-run resolve-mount --dir <目录>` 确认，或让用户在 Gemini App「设置 → 已连接的文件夹」添加父目录）。
  - 任务需要联网（`curl`、装包、`git push`）或本机钥匙串/登录态命令（`gh`、`ssh` 等），且尚未按 `MAIN-USE.md` 配置好 `desktop-commander` MCP。

## 怎么写任务书（brief.md）
把完整要求写进一个临时 `.md` 文件（例如 `/tmp/gemini-brief.md`），包含：
1. **目标与背景**：要改什么、解决什么问题。
2. **明确范围与约束**：允许改哪些文件/目录、禁止做什么。
3. **验收标准**：要求它跑哪些测试或检查，并把实测结果写进交付。
4. **交接约定**（`gemini-app-run` 开场词会自动补充，任务书里也可重申）：把结果写进任务目录的 `result.md`，全部完成后最后一行写 `DONE`。

## 怎么派活、读结果与追问
1. **派一件新活并等待结果**（默认超时 15 分钟，退出码 0 时 stdout 最后一行就是 `result.md` 绝对路径；可用 `--model` 指定模型）：
   ```bash
   gemini-app-run --dir /path/to/project --brief /tmp/gemini-brief.md --timeout 20 [--model Neon]
   ```
   拿到输出的 `result.md` 路径后直接读取内容验收。若使用 `gemini-app` MCP，直接调 `dispatch(dir, brief_text, timeout_min, model, background, wait_seconds)`；长任务若返回 `status: "running"` 与 `task_id`，**切勿重派**，稍后调用 `status(task_id=...)` 回收结果即可。

2. **在同一对话里继续追问**（补改、接着修测试、要求补充说明）：
   从 `gemini-app-run status --all` 或状态文件里拿到该任务的 `conv_id`，把追问写进新文件再调：
   ```bash
   gemini-app-run --dir /path/to/project --conv-id <conv_id> --task-id <原任务ID> --brief /tmp/followup.md
   ```
   或直接调 MCP 的 `followup(conv_id, dir, text, model, background, wait_seconds, task_id)`。若该 `conv_id` 已被更新任务复用，会返回冲突说明，应改用最新 `task_id` 或重新 `dispatch`。

3. **查运行状态与按 ID 回收结果**：
   ```bash
   gemini-app-run status --all
   ```
   MCP 下可调 `status(task_id="<task_id>")` 直接拿到结构化状态与最新 `result.md`。

## 常见退出码处理
- `0`：成功完成，读 stdout 返回的 `result.md`。
- `10`：缺少 macOS 辅助功能权限，提示用户到「系统设置 → 隐私与安全性 → 辅助功能」勾选终端和 `gemini-ax-helper`。
- `13`：目录未关联到 Gemini App，关闭自动建槽后仍无空闲槽，或自动建槽时文件夹菜单持续为空。未连接时运行 `geminidock connect-folder --dir <父目录>` 或 `geminidock setup-roots`；已连接目录默认自动建槽并在派发锁内重试空菜单，`GEMINIDOCK_AUTO_SLOT=0` 时再跑 `prepare-pool`。
- `16` / `17` / `124`：对话未写完 `DONE` / 等人工确认超时 / 总超时，可先读已生成的 `result.md` 看做到哪，再用 `--conv-id` 追问续跑。
