# GeminiDock 使用说明

本机 Gemini App 叫做 **gapp**。当前分叉版本是 **v1.5.3**：在 v1.5.2 之上修复无人值守退出码 13（已连接目录自动建槽）、dismiss-backup 锁争用、预防重启主窗口未就绪，以及退出码 17 确认弹窗覆盖与诊断日志，并继续保留 gapp 口令、Clavue / Grok 接入和 `geminidock restore`。日常派活按下面的最佳实践。文件夹连接、联网网关和规则放哪里，见后文。

合并升级后，在仓库目录重跑 `bash install.sh --add-path`，再执行 `geminidock restore`，然后完全退出并重开宿主。

> 网关原理与 Gemini App v1.153+ 的 Task 模式边界见 [docs/network-mcp.md](docs/network-mcp.md)。任务书模板见 [examples/brief-template.md](examples/brief-template.md)。

---

## 最佳实践

### 1. 用口令指定模型和目录

新开一个宿主会话后再说口令。`gapp` 沿用 Gemini App 当前模型。

| 口令 | 模型 | CLI / MCP |
| --- | --- | --- |
| `gapp` | 当前模型 | 不传 `model` |
| `gappne` | Neon | `--model ne` |
| `gappcar` | Carbon | `--model car` |
| `gapphy` | Hydrogen | `--model hy` |

写代码、补测试、改一个明确范围时用 `gappne`。要换一档就直接说 `gappcar` 或 `gapphy`。全名 Neon、Carbon、Hydrogen 同样有效。

标准说法要带绝对路径、要改的文件、验收命令和交付方式：

```text
gappne /Users/me/projects/my-app 给 src/parser.py 补齐单元测试并跑通，做完给我总结
```

这句等于 `dispatch(dir=/Users/me/projects/my-app, model=Neon, brief_text=给 src/parser.py 补齐单元测试并跑通，做完给我总结)`。长句也可用：「让 Gemini App 用 Neon 模型去 `/Users/me/projects/my-app` 给 `src/parser.py` 补齐单元测试并跑通，做完给我总结」。

### 2. 一次只派一件边界清楚的活

- 目录用绝对路径，并且落在已经关联的父目录里面。不确定时先跑 `geminidock resolve-mount --dir <项目目录>`。
- 一件任务只做一个结果：补这一组测试、改这一个模块、或查清这一个失败。
- 任务书写清三件事：允许改哪些文件、禁止改哪些文件、用哪条命令验收。
- 要求把文件清单、实测输出写进 `result.md`，全部通过后最后一行单独写 `DONE`。
- 父目录连一次即可，子仓库不用逐个再连。父目录上预建两个槽位：`geminidock prepare-pool --dir <父目录> --count 2`。

### 3. 派出去之后只回收，不重派

只用 `dispatch`、`followup`、`status`。

| 返回 | 下一步 |
| --- | --- |
| `status: "done"` | 读 `result.md`，核对验收命令的实测输出 |
| `status: "running"` 且带 `task_id` | 继续 `status(task_id=...)`，直到完成 |
| 同一件事要补改 | 用这次的 `conv_id` 调 `followup`，不要另开 `dispatch` |
| 退出码 `0` | 读 CLI 末行给出的 `result.md` |
| 退出码 `10` | 给宿主应用和 `gemini-ax-helper` 打开辅助功能。升级过的应用先删再加 |
| 退出码 `13` | 先看目录是否已连接：未连接就跑 `geminidock connect-folder --dir <父目录>` 或 `geminidock setup-roots`。已连接但无空闲槽时，默认会自动建槽；若设置了 `GEMINIDOCK_AUTO_SLOT=0`，再跑 `prepare-pool` |
| 退出码 `14` | 先看原对话是否已经收到任务，再决定追问 |
| 退出码 `16` / `17` / `124` | 先读已有的 `result.md`，再用 `conv_id` 追问 |

Clavue 单次调用大约 60 秒就会断开。接入时已把同步等待压到 45 秒，时间到了会带回 `task_id`，接着用 `status` 取结果。宿主超时更短时，`dispatch` 传 `background=true`，大约 2.5 秒拿到 `task_id`。

### 4. 把活分给合适的一边

适合交给 gapp：单文件或范围明确的修改、补测试、类型和注释、仓内阅读、用内置 `google:search` / `google:browse` 查公开资料。

留在宿主自己做：跨很多文件的重构、新模块、架构设计、`npm install`、`git push`、`gh`、`ssh`。Task 模式不能调节思考强度，这类活留在宿主。

需要宿主机网络或钥匙串时，先按下面第二节装好 `desktop-commander`。没装之前，只派本地读写和离线测试。

### 5. 改完配置就重开宿主

`geminidock restore` 或 `setup-agent.sh --agent all` 写完后，完全退出并重开 Antigravity、Codex、Cursor、Grok、Claude，再新开 Clavue 会话。`~/.grok/rules/gapp.md`、`~/.claude/rules/gapp.md`、`~/.cursor/rules/gapp.mdc` 是这次装上的口令，要留着。

`gemini-app` 这个 Skill 放在 `~/.agents/skills/gemini-app/`，不要放进 `~/.gemini/config/skills/`，避免 Gemini App 读到以后自己再派给自己。

---

## 一、连本地文件夹（只能读写已连目录）

- **怎么连**：打开 `/Applications/Gemini.app` → **设置 → 任务 → 关联的文件夹**，添加你的顶层工作父目录（例如 `~/projects`、`~/work`）。
  - 验证命令：`gemini-app-run resolve-mount --dir ~/projects`
- **建议**：直接连顶级父目录，下面所有子仓库都会自动命中，不用逐个项目单独连。

---

## 二、联网检索与本机 `desktop-commander` 网关

- **默认已可联网检索**：Gemini App 任务模式内置 `google:search` 与 `google:browse`，做资料查询无需额外配置。
- **本机命令与联网网关（`setup-mcp.sh`）**：
  如需在宿主机通过 LaunchAgent 常驻 `http://127.0.0.1:18765/mcp` 网关（运行在你本人的 PATH、网络与钥匙串环境），装好 Node.js 18+ 后执行：
  ```bash
  bash setup-mcp.sh
  ```
  脚本会自动完成：
  1. 在 `~/.local/share/geminidock/mcp-gateway` 安装 `supergateway` 与 `@wonderwhy-er/desktop-commander`。
  2. 生成 `0600` 权限随机 Bearer Key（`apikey`）。
  3. 写入带 **JSON Schema 清洗** 的 `dc-nohint.mjs`（保留 17 个核心终端/文件工具、压缩至 ~9.6KB，剔除 `$schema` / `additionalProperties` / `anyOf` / 空 `{}`，彻底解决 Gemini App `RegisterDevice code=13` 报错）。
  4. 生成 `run-gateway.sh` 与 stdio 桥接脚本 `dc-bridge.sh`（可用于 Gemini App 主窗口「自定义 → 关联应用 → 连接器 → 自定义 → 本地 MCP」）。
  5. 注册常驻 LaunchAgent `~/Library/LaunchAgents/com.gemini-app.mcp-gateway.plist` 并自动做 HTTP 200 握手检查。
  6. 合并写入 `~/.gemini/config/mcp_config.json`（保留你原有的其他 MCP，自动留存 `.bak` 备份）。

> **重要实测说明（Gemini App v1.153+）**：即使 17 个工具注册成功（`Device registered successfully`），部分账号当前在 Task 模式下服务端开关 `enableLocalMcpDirectTools` 仍为 `false`，导致 Task 子代理暂不自动直出第三方本地 MCP。当前最稳的分工是：由 **Antigravity / Codex 主代理** 执行 `npm install` / `git push` / `gh` / `ssh` 等宿主机联网命令，把编码、重构、本地测试与网页搜索（`google:search`）派给 **Gemini App 子代理**。

---

## 三、规则与技能文件放哪里

- **给宿主 Agent（Antigravity / Codex）用的 `gemini-app` Skill**：放在 `~/.agents/skills/gemini-app/`（运行 `bash scripts/setup-agent.sh --agent all` 会自动处理），**不要**放到 `~/.gemini/config/skills/`，避免 Gemini App 自己误读导致套娃。
- **给 Gemini App 自己用的技能**：放 `~/.gemini/config/skills/`。
- **项目规则**：在具体项目根目录放 `GEMINI.md` 或 `AGENTS.md`。
