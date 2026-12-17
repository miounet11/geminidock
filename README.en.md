[简体中文](README.md) | **English**

# GeminiDock

[![macOS CI](https://github.com/miounet11/geminidock/actions/workflows/ci.yml/badge.svg)](https://github.com/miounet11/geminidock/actions/workflows/ci.yml)
[![Platform: macOS 15+ Apple Silicon](https://img.shields.io/badge/macOS-15%2B%20(Apple%20Silicon)-000000?logo=apple&logoColor=white)](docs/setup.md)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B%20(Zero%20Deps)-3776AB?logo=python&logoColor=white)](docs/setup.md)
[![Swift AX Helper](https://img.shields.io/badge/Swift-Native%20AX%20API-F05138?logo=swift&logoColor=white)](docs/reference.md)
[![MCP Ready](https://img.shields.io/badge/MCP-Stdio%20Server-10B981)](docs/agents.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Turn the native macOS **`/Applications/Gemini.app` (Task Mode)** into a zero-popup background CLI, persistent Unix-socket daemon (`geminidockd`), **native ACP v1 server (`geminidock-acp`)**, and **async 12-tool MCP v2** subagent — so **Antigravity**, **Codex (CLI & ChatGPT Desktop)**, **Claude Code**, **Cursor**, **Clavue**, **Grok Build**, or **OpenClaw** can delegate coding, testing, docs, and repo research to Gemini App in the background, switch models (`Carbon`/`Neon`/`Hydrogen`/`strongest`), stream progress, and follow up inside the same conversation without stealing focus.

> [!IMPORTANT]
> **Platform Requirements**: Because Google's official `/Applications/Gemini.app` is an `arm64`-only macOS 15+ app, GeminiDock **only supports Apple Silicon Macs (M1–M4+) running macOS 15 (Sequoia)+**. Intel Macs and Windows are not supported (Windows users can look at Gemini Web-based workflows such as [GemLatch](https://github.com/DicSeek/gemlatch)).

---

## How It Works & Risk Notes

- **Not a reverse proxy / no traffic interception**: GeminiDock never intercepts traffic, extracts cookies/tokens, forwards API calls, or bypasses rate limits. It strictly uses macOS Accessibility APIs (`AXUIElement`) to submit prompts into pre-warmed background conversations in your locally signed-in `/Applications/Gemini.app` and polls `<project>/.gemini-task/<id>/result.md`.
- **Responsible usage**: Treat your subscription quota as a normal ceiling — do not rotate multiple accounts to evade limits or run abusive burst scripts. No automation tool can guarantee future vendor policy changes; use at your own discretion.
- **Model capability & recommended split**: Gemini.app Task Mode currently does **not** allow adjusting thinking effort. It works best for focused single-file or localized edits, unit tests, documentation, codebase exploration, and web lookup (`google:search` / `google:browse`). Keep large cross-file refactors, architecture design, high-effort debugging, and host network commands (`git push`, `npm install`) in your primary agent.
- **Multi-account safe**: Automatically reads `active_user_alias` from `~/Library/Application Support/com.google.GeminiMacOS/account_config` (or `GEMINI_APP_RUN_USER_ALIAS`) and strictly isolates connected folders per account.

---

## Quick Start (One-Command Install & Self-Upgrade)

```bash
# One-command remote install or legacy repair (Apple Silicon + macOS 15+, auto-wires all detected host agents)
curl -fsSL https://raw.githubusercontent.com/miounet11/geminidock/main/install.sh | bash

# All future upgrades on any Mac (includes automatic clean-upgrade hygiene):
geminidock upgrade
# Standalone one-click cleanup & slot/model optimization anytime:
geminidock clean [--dry-run] [--deep] [--no-optimize]
# Check for updates without modifying anything:
geminidock upgrade --check
```

Or clone manually:
```bash
git clone https://github.com/miounet11/geminidock.git
cd geminidock
bash install.sh --add-path --with-agents
```

Then finish first-time macOS permissions & parent folder mount:
```bash
# 1. Grant Accessibility permission in System Settings -> Privacy & Security -> Accessibility
#    Add ~/.local/share/geminidock/gemini-ax-helper AND your host app(s):
#    Antigravity.app / ChatGPT.app (Codex) / Warp.app / Terminal.app / Cursor.app
#    (If a host app was updated, remove it with '-' and re-add with '+')

# 2. Connect your parent folder (e.g. ~/dev) and pre-warm 3 slots:
geminidock connect-folder --dir ~/dev
geminidock prepare-pool --dir ~/dev --count 3
bash ~/.local/share/geminidock/scripts/doctor.sh
```

In v3.3.1+, `submit` explicitly returns `auto_push_notification: false` and `wait_command: "geminidock wait <id> --all --timeout 1800"` so host agents never hang waiting for a non-existent MCP push callback; `wait_any` and `geminidock wait` also support `fleet_*` IDs and print full `result.md` output on wakeup. `g:` coding tasks default to `strongest` (**Neon xhigh**-first with thinking-level scoring and cooldown fallback to Carbon), cross-project coding tasks prefer pristine `turns=0` slots, `shared` concurrent `write_scope` never reverts teammate edits, and `geminidock upgrade` / `geminidock clean` automatically eliminate historical pollution (stale/failed/legacy-unscoped/nested slots, orphan `.geminidock-workspaces`, stale metrics, misplaced skills/rules, duplicate shell RC PATH lines), safely optimize an idle unlocked Gemini.app back to `strongest` (`Neon xhigh`), replenish fresh `turns=0` warm slots, and run `doctor.sh`. It only asks you to restart host apps when `mcp_server.py` actually changed (naming the exact host `.app`).

---

## Documentation

- [README.md](README.md) — 简体中文完整指南（默认，含风控说明、分工表与完整 FAQ）
- [docs/setup.md](docs/setup.md) — macOS 安装、Gatekeeper、TCC 权限矩阵与卸载指南
- [docs/agents.md](docs/agents.md) — Antigravity、Codex、Claude Code、Cursor 接入指南
- [docs/network-mcp.md](docs/network-mcp.md) — 联网能力、`desktop-commander` 网关与 Gemini App v1.153+ 说明
- [docs/reference.md](docs/reference.md) — CLI 命令、退出码、MCP Schema 与零弹窗架构原理
- [examples/](examples/) — 任务书模板与各宿主配置示例

## License

Released under the [MIT License](LICENSE).
