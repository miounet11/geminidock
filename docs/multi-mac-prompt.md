# 多机一键安装 / 一键纯净自升级 GeminiDock v3.3.1

从 **v3.1.0** 起，不再需要给 Agent 发送长段提示词来“找目录 → pull → install → setup-agent → doctor”。直接在终端运行一条原生命令即可：

## 方式 A：纯命令一键安装 / 升级（推荐）

### 1. 新机安装或旧机一次性切换
```bash
curl -fsSL https://raw.githubusercontent.com/miounet11/geminidock/main/install.sh | bash
```
- 自动同步官方最新源码到 `~/.local/share/geminidock/src`（无 `git` 时自动回退下载 GitHub Archive）；
- 自动清理历史错误安装残留（错放的 `~/.gemini/config/skills/gemini-app`、重复规则块、遗留无版本片段、损坏的 `conv_pool.json`、孤儿进程等）；
- 自动本机编译 `gemini-ax-helper`（源码未变更时跳过重编以保留 macOS TCC 辅助功能权限）；
- 自动重启最新版 `geminidockd`、幂等更新本机所有已安装宿主配置，并自动执行 `geminidock clean --upgrade-mode` 清除历史脏槽/孤儿工作区/误放规则/重复 PATH、校准 `Neon xhigh` 并补齐全新 `turns=0` 暖槽。

### 2. 以后每次迭代升级（永久只需这一条命令）
```bash
geminidock upgrade
```
- 仅检查是否有新版本：`geminidock upgrade --check`
- 随时一键纯净清理历史污染与优化槽位/模型：`geminidock clean`（支持 `--dry-run` / `--deep` / `--no-optimize`）
- 查看当前安装版本与来源：`geminidock version`

---

## 方式 B：仍希望发给另一台 Mac 的 Agent 代劳（可选极简提示词）

```text
请在这台 Mac 上直接运行以下命令把 GeminiDock 安装或升级到最新 v3.3.1 并一键清除历史污染：

1. 若本机已有 `geminidock upgrade` 子命令，直接执行：
   `geminidock upgrade`
2. 若当前版本还没有 `upgrade` 子命令（或全新安装），直接执行官方一键安装/升级命令：
   `curl -fsSL https://raw.githubusercontent.com/miounet11/geminidock/main/install.sh | bash`
3. 然后运行 `bash ~/.local/share/geminidock/scripts/doctor.sh` 与 `geminidock version --json`，确认输出 `version` 为 `"3.3.1"` 且 `FAIL=0`。若提示检测到升级前启动的 `mcp_server.py` 进程，提醒我重启对应宿主应用；若提示 `MCP 接口未变更，无需重启宿主应用`，则无需重启。
```
