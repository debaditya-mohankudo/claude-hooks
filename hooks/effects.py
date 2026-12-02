"""Generic wrapper for the local work a hook event used to do in client.py.

client.py ran the kitty tab, dashboard and last-response writers in the Claude Code
session's own process, because only that process has the session's KITTY_* and
TASKFW_* env, then forwarded the JSON. An "http" hook has no such process, so the hook
sends the env it needs as headers (listed in `allowedEnvVars`) and the server runs the
same writers here.

One interface covers every event: a LocalEffect is any module with
`update(event, payload, env)` that never raises and ignores the events it does not
handle. EFFECTS lists them; `prepare` and `run` are the only entry points the server
routes use, so a new event needs a route, not new glue.

Effects run only when the request carries `X-Hooks-Local-Effects: 1`: a client.py POST
has already done them in its own process, and an http hook without the header opts out.
The server never falls back to its own env.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

LOCAL_EFFECTS_HEADER = "x-hooks-local-effects"

# request header (lower-cased) -> session env var
HEADER_ENV = {
    "x-kitty-window-id": "KITTY_WINDOW_ID",
    "x-kitty-listen-on": "KITTY_LISTEN_ON",
    "x-taskfw-task-id": "TASKFW_TASK_ID",
    "x-claude-kitty-status": "CLAUDE_KITTY_STATUS",
    "x-claude-dashboard-plan": "CLAUDE_DASHBOARD_PLAN",
    "x-claude-dashboard-turn": "CLAUDE_DASHBOARD_TURN",
    "x-claude-last-response": "CLAUDE_LAST_RESPONSE",
    "x-claude-cwd": "CLAUDE_CWD",
}


class LocalEffect(Protocol):
    def update(self, event: str, payload: dict | None = None,
               env: Mapping[str, str] | None = None) -> None: ...


def _effects() -> tuple[LocalEffect, ...]:
    from hooks import dashboard_plan, dashboard_turn, kitty_status, last_response
    return (kitty_status, dashboard_plan, dashboard_turn, last_response)


def session_env(headers: Mapping[str, str]) -> dict[str, str] | None:
    """The session's env from the headers, or None if no local work was asked for.
    An empty header is an unset var, so it is left out."""
    if headers.get(LOCAL_EFFECTS_HEADER) != "1":
        return None
    return {var: v for header, var in HEADER_ENV.items() if (v := headers.get(header))}


def prepare(body: dict, env: dict[str, str] | None) -> dict:
    """client.py's cwd fallback: CLAUDE_CWD only when the payload has no cwd, never over it."""
    if env and not body.get("cwd") and env.get("CLAUDE_CWD"):
        body["cwd"] = env["CLAUDE_CWD"]
    return body


def run(event: str, body: dict, env: dict[str, str] | None) -> None:
    """Run every LocalEffect for the event; a no-op without the opt-in header."""
    if env is None:
        return
    for effect in _effects():
        effect.update(event, body, env)
