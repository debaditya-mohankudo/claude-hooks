"""Audit of every tool call Claude Code makes (task:d9935ce0).

PreToolUse calls record() before any early return, so Read, Edit, Write, MCP and
WebSearch calls are kept as well as Bash. If a gate then denies the call,
mark_blocked() flags the row. Rows live in tool_hints.sqlite's tool_audit table and
are never pruned. input_json is masked with bash_audit.mask and cut to MAX_INPUT
characters, since Write/Edit inputs carry whole files; each string is cut to MAX_VALUE
first because mask() slows sharply on long inputs (task:d9935ce0).

`mac hooks tool_audit` reads them through handle_find().
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from src.db.schema import TOOL_AUDIT_DDL, TOOL_AUDIT_INDEX
from src.tools.bash_audit import _NAME, MASK, MAX_LIMIT, TEST_PREFIXES, _like, mask

MAX_INPUT = 4096
MAX_VALUE = 256     # per string; mask() is super-linear on long word runs, so cut before masking


def default_db() -> Path:
    from src.config import config
    return config.tool_hints_db


def connect(db: Path | str | None = None) -> sqlite3.Connection:
    # 1 s: the PreToolUse http hook gives the whole request 2 s.
    conn = sqlite3.connect(str(db or default_db()), timeout=1)
    conn.execute(TOOL_AUDIT_DDL)
    conn.execute(TOOL_AUDIT_INDEX)
    return conn


# bash_audit.mask knows KEY=value and header shapes, not JSON. A dict key that names a secret
# loses its value outright; JSON text inside a string value ("api_key": "x") is caught by _JSON.
_SECRET_KEY = re.compile(_NAME, re.IGNORECASE)
_JSON = re.compile(rf'(\\*"[\w-]*{_NAME}[\w-]*\\*"\s*:\s*\\*")[^"\\]*', re.IGNORECASE)


def _shorten(value):
    if isinstance(value, str):
        return value if len(value) <= MAX_VALUE else f"{value[:MAX_VALUE]}...[{len(value)} chars]"
    if isinstance(value, dict):
        return {k: (MASK if _SECRET_KEY.search(str(k)) and isinstance(v, str) else _shorten(v))
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_shorten(v) for v in value]
    return value


def _input_text(tool_input) -> str:
    try:
        text = json.dumps(_shorten(tool_input), ensure_ascii=False, default=str)
    except Exception:
        text = str(tool_input)
    text = mask(_JSON.sub(lambda m: m.group(1) + MASK, text))
    return text if len(text) <= MAX_INPUT else text[:MAX_INPUT] + "...[truncated]"


def record(session_id: str, tool: str, tool_input=None, tool_use_id: str = "", cwd: str = "",
           db=None) -> int | None:
    """Store one tool call. Returns the row id, or None if skipped or failed. Never raises."""
    if not tool or not session_id or session_id.startswith(TEST_PREFIXES):
        return None
    try:
        conn = connect(db)
        try:
            with conn:
                cur = conn.execute(
                    "INSERT INTO tool_audit (session_id, tool_use_id, tool, input_json, cwd) VALUES (?, ?, ?, ?, ?)",
                    (session_id, tool_use_id or "", tool, _input_text(tool_input), cwd or ""))
            return cur.lastrowid
        finally:
            conn.close()
    except Exception as exc:
        from src.logger import get_logger
        get_logger(__name__).warning("tool_audit: record failed: %s", exc)
        return None


def mark_blocked(row_id: int | None, reason: str = "", db=None) -> None:
    """Flag a recorded call as denied by a gate. Never raises."""
    if row_id is None:
        return
    try:
        conn = connect(db)
        try:
            with conn:
                conn.execute("UPDATE tool_audit SET blocked = 1, reason = ? WHERE id = ?",
                             (mask(reason or ""), row_id))
        finally:
            conn.close()
    except Exception as exc:
        from src.logger import get_logger
        get_logger(__name__).warning("tool_audit: mark_blocked failed: %s", exc)


def handle_find(search: str = "", tool: str = "", since: str = "", session: str = "",
                blocked: bool = False, limit: int = 50, db=None) -> dict:
    """Audited tool calls, newest first.

    Args:
        search:  Substring of the (masked) tool input.
        tool:    Tool name, exact (e.g. Edit, mcp__x__y).
        since:   Local date or time, "YYYY-MM-DD[ HH:MM[:SS]]".
        session: Session id, or its first characters.
        blocked: Only calls a hook gate denied.
        limit:   Max rows (default 50, max 1000).
    """
    clauses, params = [], []
    if search:
        clauses.append("input_json LIKE ? ESCAPE '\\'")
        params.append(_like(search))
    if tool:
        clauses.append("tool = ?")
        params.append(tool)
    if since:
        clauses.append("ts >= datetime(?, 'utc')")      # ts is stored in UTC
        params.append(since)
    if session:
        clauses.append("session_id LIKE ? ESCAPE '\\'")
        params.append(_like(session)[1:])
    if blocked:
        clauses.append("blocked = 1")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = connect(db)
    try:
        conn.row_factory = sqlite3.Row
        if since and conn.execute("SELECT datetime(?)", (since,)).fetchone()[0] is None:
            return {"error": f"unreadable --since {since!r}; use YYYY-MM-DD[ HH:MM[:SS]]"}
        rows = conn.execute(
            "SELECT id, datetime(ts, 'localtime') AS ts, session_id, tool_use_id, tool, cwd, input_json, "
            f"blocked, reason FROM tool_audit {where} ORDER BY id DESC LIMIT ?",
            (*params, max(0, min(int(limit), MAX_LIMIT)))).fetchall()
    finally:
        conn.close()
    return {"count": len(rows), "rows": [dict(r) for r in rows]}
