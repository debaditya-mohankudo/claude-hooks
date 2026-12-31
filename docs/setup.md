---
tags: project setup, installation, dependencies, uv, venv, hook registration, settings.json, FastAPI server, environment variables, prerequisites, first-time setup, clone, install
---
# Project Setup Guide

How to get claude-hooks running from scratch on a new machine or when sharing the project with someone.

---

## Prerequisites

- macOS with [Claude Code](https://claude.ai/code) installed
- [uv](https://docs.astral.sh/uv/) installed (`curl -LsSf https://astral.sh/uv/install.sh | sh`)

Memory injection is BM25 and needs nothing else. (Ollama and the embedding scripts were removed: task:b336fc90, task:c239f888.)

---

## 1. Clone and install dependencies

```bash
git clone https://github.com/debaditya-mohankudo/claude-hooks ~/workspace/claude-hooks
cd ~/workspace/claude-hooks
uv sync
```

---

## 2. Create the databases

All databases are auto-created on first use — nothing to create manually.

| Database | Location | Created by |
| --- | --- | --- |
| `MEMORY.sqlite` | `~/.claude/MEMORY.sqlite` | First `memory__add` MCP call |
| `tool_hints.sqlite` | `~/.claude/tool_hints.sqlite` | First `post_tool_use` hook run |
| `claude_hooks.sqlite` | `~/.claude/claude_hooks.sqlite` | First hook run |
| `server_memory.sqlite` | `~/.claude/server_memory.sqlite` | First hook run (rolling cross-session event log) |

### Configuring your projects

There is nothing to register per repo. CWD→domain mapping (`CWD_DOMAIN_MAP`, `cwd_domains.json`) and the `cwd_domain_detect` node were removed, and memories no longer carry a domain column — scoping is by `tags` and slug words (BM25). To make a memory surface for a project, give it tags that match how you talk about that project (see §7).

---

## 3. Start the FastAPI hook server

The hook server is a persistent FastAPI process that handles the hook events (`UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`, and `SessionStart`/`SessionEnd`). It must be running before Claude Code fires any hooks.

```bash
cd ~/workspace/claude-hooks
scripts/install_server.sh   # installs the launchd plist and starts the server
```

This registers `hooks.server` as a `launchd` user agent that starts automatically on login. The server listens on `http://127.0.0.1:8766`.

**Manual start (without launchd):**

```bash
uv run uvicorn hooks.server:app --host 127.0.0.1 --port 8766
```

> Do not use `--reload` — it restarts the worker on every file save, wiping the
> in-process session store (session context). `scripts/deploy.sh` restarts
> the server explicitly via launchctl (`--restart-only` for a restart without the tests).

**Verify the server is up:**

```bash
curl http://127.0.0.1:8766/health
# → {"status":"ok"}
```

---

## 4. Register the hooks in `~/.claude/settings.json`

Every event except `SessionStart` is an `http` hook that POSTs straight to the FastAPI server, with the session's kitty and dashboard variables as headers (see the `PostToolUse` entry below; `UserPromptSubmit`, `Stop`, `SessionEnd` and `Notification` use the same `headers` and `allowedEnvVars`). `SessionStart` does not fire as an http hook (tested 2026-12-02), so it stays a `command` hook calling `client.py`, a thin HTTP wrapper (stdlib urllib, no curl/jq needed) that also does the local work (kitty tab, dashboard files, last response) before posting. Add the following to your global Claude Code settings (`~/.claude/settings.json`). Replace the path if you cloned to a different location.

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "http",
            "url": "http://127.0.0.1:8766/hook/UserPromptSubmit",
            "timeout": 2,
            "headers": { "X-Hooks-Local-Effects": "1", "X-Kitty-Window-Id": "$KITTY_WINDOW_ID" },
            "allowedEnvVars": ["KITTY_WINDOW_ID"]
          }
        ]
      }
    ],
    "PreToolUse": [
      {
        "hooks": [
          {
            "type": "http",
            "url": "http://127.0.0.1:8766/hook/PreToolUse",
            "timeout": 2
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "hooks": [
          {
            "type": "http",
            "url": "http://127.0.0.1:8766/hook/PostToolUse",
            "timeout": 2,
            "headers": {
              "X-Hooks-Local-Effects": "1",
              "X-Kitty-Window-Id": "$KITTY_WINDOW_ID",
              "X-Kitty-Listen-On": "$KITTY_LISTEN_ON",
              "X-Taskfw-Task-Id": "$TASKFW_TASK_ID",
              "X-Claude-Kitty-Status": "$CLAUDE_KITTY_STATUS",
              "X-Claude-Dashboard-Plan": "$CLAUDE_DASHBOARD_PLAN"
            },
            "allowedEnvVars": [
              "KITTY_WINDOW_ID",
              "KITTY_LISTEN_ON",
              "TASKFW_TASK_ID",
              "CLAUDE_KITTY_STATUS",
              "CLAUDE_DASHBOARD_PLAN"
            ]
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "http",
            "url": "http://127.0.0.1:8766/hook/Stop",
            "timeout": 2,
            "headers": { "X-Hooks-Local-Effects": "1", "X-Kitty-Window-Id": "$KITTY_WINDOW_ID" },
            "allowedEnvVars": ["KITTY_WINDOW_ID"]
          }
        ]
      }
    ]
  }
}
```

The JSON examples above show only `KITTY_WINDOW_ID`; the full set is the eight variables in `HEADER_ENV` (`hooks/effects.py`), and an unlisted one just reaches the server empty. `client.py` (now `SessionStart` only) enriches the payload with `CLAUDE_CWD` and POSTs it to the server; the `http` hooks get the same fallback from an `X-Claude-Cwd` header. If the server is unreachable, times out (2 s) or errors, `client.py` prints `{}` and exits 0: the call is allowed and nothing is injected. The exception is `SessionStart` with the server unreachable, which prints a `systemMessage` saying the hook server is down. There is no subprocess fallback. The `http` hooks fail open the same way (connection refused or non-2xx never blocks the call), but the failure shows only in `claude --debug` output, not in `hook_logs`. If you move the server off port 8766, change both URLs too: `CLAUDE_HOOKS_SERVER` affects only `client.py`. The headers carry the session's kitty and dashboard variables, so the server (through the generic `hooks/effects.py` wrapper that every hook route goes through) can paint the tab, mirror the plan and the turn, and save the last response; without `X-Hooks-Local-Effects: 1` it does none of that. The server also links a Bash `git commit` to its `task:<id>`s by running `taskfw-backfill` (`hooks/commit_link.py`; override the path with `CLAUDE_HOOKS_BACKFILL_BIN`), so no separate commit hook is registered.

---

## 5. Environment variables

All variables are optional. Set them in `~/.claude/.env` or export in your shell.

| Variable | Default | Purpose |
| --- | --- | --- |
| `CLAUDE_HOOKS_CLAUDE_DB_DIR` | `~/.claude` | Override the dir holding `tool_hints.sqlite` + `claude_hooks.sqlite` (default `~/.claude`) |
| `CLAUDE_HOOKS_MEMORY_DB` | `~/.claude/MEMORY.sqlite` | Override memory DB path |
| `LC_DEV_MODE` | `false` | Set `true` to surface hook errors inline in Claude Code (exit 2 on exception). Use during development only. |
| `LC_TOP_K` | `7` | Max number of scored memories returned per prompt |

---

## 6. Verify the setup

Start a new Claude Code session and check the system prompt for `## Injected memories`. If the block appears, the `UserPromptSubmit` hook is running correctly.

To check hook logs:

```text
mac hooks read_logs_sqlite
```

To test manually:

```bash
cd ~/workspace/claude-hooks
echo '{"session_id":"test","prompt":"test prompt","cwd":"/tmp"}' | \
  uv run python3 hooks/dispatcher.py UserPromptSubmit
```

A successful run exits 0 and emits JSON with `additionalContext`.

---

## 7. Seed initial memories (optional but recommended)

The system works without any memories, but seeding a few facts immediately improves context quality. All memories — project architecture facts, cross-cutting mission notes, feedback, reference — live in the single global `MEMORY.sqlite` store, scored per-turn by BM25 over each memory's tags and slug words (a slug-word match ranks above the same match in tags; `mac memory audit mark --id N --noise <slug>` raises `mismatch_count`, which lowers that memory's score):

```bash
mac memory add <repo>-arch --type project \
    --tags "<repo>,architecture,files,stack" \
    --files "<file1>, <file2>" --body-file arch.md
mac memory add <repo>-goals --type project \
    --tags "<repo>,goals,mission,direction" --body-file goals.md
```

`arch.md`:

```text
Stack: <language, frameworks>

Key files:
- <file1> — <purpose>
- <file2> — <purpose>

Databases / external deps:
- <db or service> — <purpose>
```

`goals.md`:

```text
Most important goal: <one-line mission statement>

<project description, current direction, key constraints>

What recency pull looks like for this project — recognise and resist:
- <distraction pattern 1>
- <distraction pattern 2>

The test: at the end of a session, did the work move the mission forward?
```

Add further memories (feedback, reference) as the project evolves.

---

## Troubleshooting

**Hooks not firing** — check that `~/.claude/settings.json` has the correct absolute path to the repo and that `uv` is on PATH (`which uv`). Use the full path `/Users/<you>/.local/bin/uv` if needed.

**Silent failures** — set `LC_DEV_MODE=true` in `~/.claude/.env` to make hook errors surface inline in Claude Code.

---

← [Architecture](ARCHITECTURE.md)
