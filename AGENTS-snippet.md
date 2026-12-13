## 使用 Gemini App 当后台并行子代理（v2 + ACP）

需要把规划、代码审查、编码、测试、联网调研交给本机 `/Applications/Gemini.app`（Task 模式）时：

1. **优先异步并发 MCP（永不撞 60s 超时）**：
   - 派发：`submit(dir, brief_text, mode="default"|"plan", clean_repo=true)`（秒返 `task_id` + `conv_id`，自动复用父目录 `~/dev` 暖槽且不污染 Git 仓）。
   - 等待：`wait(task_id, max_wait_sec=45, from_offset=0)` 循环增量回收。
   - 控制：`steer(task_id, message)` 中途改派，`cancel(task_id)` 停止并释槽，`pool_status(dir)` 查槽位。
2. **Clavue 原生 ACP 通道**：
   已注册 `gemini-desktop` ACP Peer（`geminidock-acp`），可直接 `clavue peers run gemini-desktop`、`clavue acp-fleet probe --peer gemini-desktop` 或在 `FleetRun` 中用 `peer="gemini-desktop", isolation="shared"`。
3. **沙盒测试闭环**：若项目测试依赖宿主机工具链（如 `~/.nvm`），由宿主跑完测试后把实测结果通过 `submit(..., conv_id=...)` 或 ACP 同会话回灌 Gemini App 完成终审。
4. **CLI 兜底**：`gemini-app-run --dir <项目> --brief <任务书.md> --task-root mount --no-reserve`。
