---
tags: skills, /add-memory, /commit, /deploy, /pause, /onboarding, /what-am-i-working-on, skill index, slash commands, workflow skills
---
# Claude-hooks Skills

Skills live in `skills/<name>` and are synced to `~/.claude/skills/<name>` after every change. Invoke with `/<name>` in any Claude session.

> Task-lifecycle skills (`/task-framework`, `/task-create`, `/task-grooming`, `/task-implementation`, `/task-introspection`, `/task-log-decision`) have moved to the separate [task-framework](https://github.com/debaditya-mohankudo/Lite-Task-Framework) project.

## Skills index

| Skill | Invoke | Purpose |
| --- | --- | --- |
| `/commit` | `/commit` | Commit with a `task:<id>` citation; the server links it to the task. Deployed copy is `~/.claude/skills/commit/SKILL.md` |
| `/pause` | `/pause` | Finish current action, save pending intent (to the active task, if one exists), wait for user input |
| `/deploy` | `/deploy` | Run the unit gate, restart the hook server via launchd, run the full suite against it |
| `/onboarding` | `/onboarding` | Interactive setup guide — walks a new teammate through full claude-hooks setup step by step |
| `/add-memory` | `/add-memory` | Save to MEMORY.sqlite the right way — search first, pick type/slug/tags/links, write via `mac memory add`, verify |
| `/what-am-i-working-on` | `/what-am-i-working-on` | Cold-start orientation — recent prompts, tool calls, and task activations across sessions |

---

## Skill details

Full step-by-step instructions live in each skill file — these are what Claude reads at runtime. The notes below summarise when and why to use each skill.

### /pause

Finishes any in-flight tool call, saves pending intent (to the active task via `mcp__taskfw__tasks__update`, if [task-framework](https://github.com/debaditya-mohankudo/Lite-Task-Framework) is installed and a task is active), then waits for user input. Task stays active; history continues when the user resumes.

→ `skills/pause/skill.md`

---

### /what-am-i-working-on

Calls `hooks__server_memory(n_events=50)` and presents the returned timeline — recent prompts, tool calls, and task activations across sessions. Use at the start of a fresh session for quick orientation.

→ `skills/what-am-i-working-on/skill.md`

---

### /add-memory

Think-first writer for `MEMORY.sqlite`: is it worth saving, new vs update, slug and BM25 tags, typed links, then `mac memory add` and a read-back. Guards the re-add traps (omitted `--related` wipes links; placeholder body overwrites the real one). Deployed copy is `~/.claude/skills/add-memory/SKILL.md`.

→ `skills/add-memory/skill.md`

---

### /deploy

Runs the concept audit, commits to `main`, then `scripts/deploy.sh`: unit gate → launchctl restart → `/health` → unit then integration suites against the live server. `scripts/deploy.sh --restart-only` skips both test steps and only restarts and health-checks.

→ `skills/deploy/skill.md` · `scripts/deploy.sh`

---

### /onboarding

Interactive setup guide for a new teammate. Steps: OS detection → prerequisites → clone/deps → hook registration → MCP server → smoke test. Goes one step at a time waiting for confirmation.

→ `skills/onboarding/skill.md` · reference: `docs/setup.md`

---

## Syncing skills to ~/.claude

After editing any skill file in `skills/`, sync it:

```bash
cp skills/<name>/skill.md ~/.claude/skills/<name>/SKILL.md
```

The repo is the source of truth — `~/.claude/skills/` is the deployed copy.

---

## Behaviour evals

`scripts/skill_evals.py` runs a real prompt headless and asserts which skill loads and which Bash commands are attempted. It is on demand, not part of pytest: every run costs API money and counts against the usage limit (about $0.06 per case on 2026-11-30).

```bash
uv run python scripts/skill_evals.py                          # the one case: add-memory
uv run python scripts/skill_evals.py add-memory --runs 3      # check a suspected flake
uv run python scripts/skill_evals.py add-memory --cut ' --detail slim'   # proves the eval fails without the rule
```

Run it after editing that skill. It tests the deployed copy in `~/.claude/skills`, so sync first.

- Nothing real runs: a stub hook rewrites each stubbed command to canned output and denies the rest.
- The child loads no user hooks, user `CLAUDE.md`, injected context or MCP servers, so a pass says nothing about behaviour that depends on them.
- A rule the model follows anyway cannot be tested this way: cutting "search first" from `add-memory` changed nothing. Assert a detail it would not supply itself.
- A model can word a command differently between runs; rerun with `--runs` before treating one failure as a regression.

---

## Skill-tagged memories

Tag a memory `skill-<name>` (e.g. `skill-stock-tracker`) and it is injected, by exact tag match, when the
Skill tool runs `<name>` or you type `/<name>` (max 3, newest first, superseded ones dropped). Add
`only-repo:<name>` (e.g. `only-repo:cli-graph`) to limit it to sessions whose cwd is inside a directory of that
name; pass that tag again on a re-add, which keeps only `skill-*` tags. A skill that saves memories should say
in its SKILL.md to pass that tag in `--tags`. Saving a memory after a skill ran without a `skill-*` tag draws a
reminder; re-adding a slug keeps its stored `skill-*` tags. Plugin prefixes are dropped (`plugin:pdf` -> `skill-pdf`).

---

← [Architecture](ARCHITECTURE.md) · [Setup](setup.md)
