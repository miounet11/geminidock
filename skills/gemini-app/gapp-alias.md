<!-- GAPP_ALIAS_BEGIN -->
# gapp

本机 Gemini App 叫做 **gapp**。看到下面的口令，就用已接入的 `gemini-app` MCP 派发：新任务用 `dispatch`，同一对话追问用 `followup`，没完成用 `status(task_id=...)` 回收。不要调用旧的 `submit`、`wait`、`geminidockd`。

| 口令 | 传给 `model` |
| --- | --- |
| `gapp` | 不传，沿用当前模型 |
| `gappne` | `Neon` |
| `gappcar` | `Carbon` |
| `gapphy` | `Hydrogen` |

`gappne /Users/me/projects/my-app 给 src/parser.py 补齐单元测试并跑通，做完给我总结` 等于 `dispatch(dir=/Users/me/projects/my-app, model=Neon, brief_text=给 src/parser.py 补齐单元测试并跑通，做完给我总结)`。

CLI 里 `--model ne`、`--model car`、`--model hy` 同样会换成 Neon、Carbon、Hydrogen。
<!-- GAPP_ALIAS_END -->
