# 技术参考手册（CLI / 退出码 / MCP / 零弹窗架构）

[← 返回中文 README](../README.md) | [English README](../README.en.md)

---

## 1. CLI 子命令一览（`gemini-app-run`）

```bash
# 派发新任务（支持 --task-root mount 将交接目录放父挂载根 .geminidock-tasks 保持目标仓干净）
gemini-app-run --dir <项目目录> --brief <任务书.md> [--task-root project|mount] [--no-reserve] [--model carbon|neon|strongest] [--timeout 15] [--poll 2] [--allow-folder-menu]

# 在已有 Gemini App 对话中追问续做（支持 c_xxx 短 ID）
gemini-app-run --dir <项目目录> --conv-id <conv_id> --brief <追问.md> [--task-root project|mount] [--no-reserve] [--model carbon|neon|strongest] [--timeout 15]

# 会话复用池与目录挂载管理
gemini-app-run prepare-pool --dir <父目录> [--count 2] [--rotate-stale]
gemini-app-run pool-status
gemini-app-run pool-free --dir <项目目录> [--json]
gemini-app-run release-slot --conv-id <conv_id>    # 或 --all-failed / --all-reserved
gemini-app-run set-model [--model carbon|neon|strongest]
gemini-app-run read-model
gemini-app-run resolve-mount --dir <项目目录> [--json]
gemini-app-run setup-roots [父目录 ...]
gemini-app-run connect-folder --dir <父目录>

# 零轮询阻塞等待与状态清理（v2.3.0）
geminidock wait <task_id...> [--any|--all] [--timeout 1800] [--json]
geminidock gc [--keep-days 7] [--dir <目录>] [--dry-run] [--json]

# 常驻守护进程与原生 ACP v1 服务
geminidockd [--state-dir /tmp/gemini-app-run-state]
geminidock-acp

# 状态观测与排查
gemini-app-run status [--all]
gemini-app-run check
gemini-app-run dump
gemini-app-run dismiss-backup-prompt
```

### 配套脚本一览

```bash
bash install.sh [--dry-run] [--add-path] [--skip-check] [--no-compile] [--prefix <目录>]
bash scripts/setup-agent.sh --agent <antigravity|codex|claude|cursor|clavue|grok|all> [--dry-run] [--no-agents-md]
bash scripts/doctor.sh
bash setup-mcp.sh [--port 18765] [--dry-run] [--uninstall]
bash uninstall.sh [--dry-run] [--all]
```

---

## 2. 退出码对照表

| 退出码 | 含义 | 常见原因与处理 |
| :---: | :--- | :--- |
| `0` | 成功 | `result.md` 最后一条非空行为 `DONE`；stdout 末行打印 `result.md` 绝对路径 |
| `2` | 参数错误 | 缺少 `--dir` / `--brief` 或路径不存在 |
| `10` | 缺少辅助功能权限 | 在「系统设置 → 隐私与安全性 → 辅助功能」勾选宿主应用与 `gemini-ax-helper`（升级过的应用先 `-` 删再 `+` 加） |
| `11` | Gemini.app 不可用 | 未安装 `/Applications/Gemini.app` 或无法打开主窗口 |
| `12` | 会话或任务模式异常 | 无法新建对话或切换任务模式 |
| `13` | 目录未连或无空闲槽位 | 先运行 `geminidock connect-folder --dir <父目录>`（或从 Finder 拖入 Gemini 窗口 / 在 `⌘,` 搜索「关联的文件夹」），再运行 `gemini-app-run prepare-pool --dir <父目录> --count 2` |
| `14` | 发送提示词失败 | 后台写入 `AXValue` 或点击发送按钮失败 |
| `15` | 助手编译或运行失败 | 执行 `xcode-select --install` 后重跑 `bash install.sh` |
| `16` | 对话提前停顿无 `DONE` | 先读已生成的 `result.md`，拿到 `conv_id` 后用 `--conv-id` 追问续做 |
| `17` | 等待人工确认超时 | 检查对应 Gemini App 对话是否存在未自动放行的确认卡片 |
| `124` | 总超时 | 调大 `--timeout`，或读 `result.md` 后用 `--conv-id` 续跑 |
| `130` | 中断退出 | 收到 `SIGINT` / `SIGTERM` |

---

## 3. MCP Server 说明（`mcp_server.py` v2.3.0，12 工具）

并发异步 JSON-RPC 2.0 stdio MCP 服务（`protocolVersion: "2024-11-05"`，兼容 Python 3.9+，零第三方依赖）。

### 暴露工具

1. **`submit`**：异步非阻塞派发新任务或追问（~1–2s 返回 `task_id`、`status="running"|"queued"`、`queue_position`）。参数：`dir`, `brief_text`, `conv_id`, `timeout`, `mode`（`plan` 默认 `no_reserve=true`）, `clean_repo`, `no_reserve`, `model`, `wait_for_slot_sec`, `allow_folder_menu`, `queue_if_busy`, `priority`, `serialize_repo_writes`, `title`。
2. **`wait`**：等待任务完成或流式拉取（默认 `wait_mode="until_done"` / `wait_for_done=true` 满等至终态或 `max_wait_sec` 到期，避免中间增量频繁唤醒；支持 `wait_mode="stream"`、`coalesce_ms`、以及传 `task_ids` 并发回收）。
3. **`wait_any`**：多任务并发零轮询回收（参数 `task_ids`、`max_wait_sec`、`wait_all`），默认任一任务完成即返回。
4. **`steer`**：向运行中任务中途发送改派/纠偏指令（`task_id`, `message`）。
5. **`cancel`**：停止运行中或排队中的任务并立即释槽（`task_id`）。
6. **`pool_status`**：查看 `geminidockd` 健康状态、已连目录、槽位池（含 `stale` / `backup_mb`）、在跑与排队明细（可选 `dir`）。
7. **`prepare_pool`**：在已连接父目录下预建后台复用槽位（`dir`, `count`, `rotate_stale`）。
8. **`set_model`**：纯后台读取或切换模型（`carbon` / `neon` / `hydrogen` / `auto` / `strongest` / `fast`，留空只读）。
9. **`release_slot`**：立即释放或重置槽位回池（支持 `c_xxx` / `all_failed` / `all_reserved`）。
10. **`dispatch`**：同步等待派发（`dir`, `brief_text`, `timeout`, `mode`, `clean_repo`, `no_reserve`, `model`, `queue_if_busy`, `priority`, `serialize_repo_writes`）。
11. **`followup`**：在已有对话中继续追问并等待结果（`conv_id`, `dir`, `text`, `timeout`, `clean_repo`, `no_reserve`, `model`, `queue_if_busy`, `priority`, `serialize_repo_writes`）。
12. **`status`**：查看 `gemini-app-run` 当前在跑与最近任务状态（可选 `all`）。

---

## 4. 环境变量

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `GEMINIDOCK_DIR` | `~/.local/share/geminidock` | 安装根目录 |
| `GEMINI_APP_RUN_BIN` | `<脚本目录>/gemini-app-run` | 覆盖 `mcp_server.py` 调用的 CLI 路径 |
| `GEMINI_APP_RUN_STATE_DIR` | `/tmp/gemini-app-run-state` | 任务状态、派发公平锁（`dispatch.lock`）与槽位池（`conv_pool.json`）目录 |
| `GEMINI_APP_RUN_HELPER_BIN` | `<脚本目录>/gemini-ax-helper` | 覆盖原生 Swift 助手路径（测试用） |
| `GEMINI_APP_RUN_PLIST` | `~/Library/Preferences/com.google.GeminiMacOS.plist` | 覆盖 Gemini App 配置 plist 路径（测试用） |
| `GEMINI_APP_RUN_ACCOUNT_CONFIG` | `~/Library/Application Support/com.google.GeminiMacOS/account_config` | 覆盖 Gemini App 当前账号配置文件路径（多账号解析与测试用） |
| `GEMINI_APP_RUN_USER_ALIAS` | 自动从 `account_config` 读取 | 强制指定 Gemini App 账号别名（如 `user2`、`user3`），覆盖自动检测 |
| `GEMINI_APP_RUN_ALLOW_OPEN_PANEL` | `0` | 设为 `1` 允许未连目录时回退系统文件选择框 |
| `GEMINI_APP_DC_PORT` | `18765` | 可选 `desktop-commander` HTTP 网关监听端口 |
| `GEMINI_APP_RUN_NO_DAEMON` | `0` | 设为 `1` 时 CLI 退回直连模式而不经 `geminidockd` |
| `GEMINI_DOCK_MAX_SLOT_TURNS` | `8` | 单槽位软轮次上限，超过后标记 `stale` 并优先轮换 |
| `GEMINI_DOCK_MAX_SLOT_BACKUP_MB` | `200` | 单槽位 `~/.gemini/tasks/<id>/backup` 体积阈值 (MB) |
| `GEMINI_DOCK_EXTEND_STEP_SEC` | `300` | 活跃任务单次自动延时步长（秒） |

---

## 5. 零弹窗纯后台架构原理

### 为什么直接点「文件夹」会抢焦点？

每次新建对话点击文件夹按钮都会触发 `ConnectedFolderNSMenu`（`NSMenu.popUpMenuPositioningItem:atLocation:inView:`）：
- 主窗口在后台时，`NSMenu.popUp` 会执行 `orderFront` 直接把 Gemini 窗口顶到屏幕最顶层盖住用户正在看的窗口；
- 即使隐藏（`⌘H`）或最小化，菜单浮层（`layer=101`）仍会短暂弹出，内嵌搜索框会抢走键盘焦点。

### `GeminiDock` 如何实现 0 浮窗、0 升层、0 抢焦点？

- **零弹窗会话复用池（`conv_pool.json`）**：默认派发全程仅做侧边栏 `AXPress` 切换 → `AXValue` 写入提示词 → `AXPress(send_button)`，代码中彻底移除 `AXRaise` / `activate` / `unhide` 与不带 `-g` 的 `open`。
- **四重防串话护栏**：
  1. `fcntl.flock`（`dispatch.lock`）下原子租用 `conv_id` 并绑定存活进程 PID，进程退出自动回收；
  2. 实时检查侧边栏「进行中 / 需要注意」状态与正文 `stop_button`；
  3. 跳过侧边栏 `AXOutline` 检查正文精确 `mount_dir` 路径与自动化特征，防止混淆同名目录（如 `~/work` 与 `~/Projects/work`）并杜绝误用用户私聊；
  4. 每次派发独立生成 `<项目>/.gemini-task/<task_id>/` 目录，并在开场词附带「独立新任务：忽略本对话此前所有历史消息」隔离声明。
