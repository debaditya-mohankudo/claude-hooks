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

import hashlib
import json
import re
import sqlite3
from pathlib import Path

from src.db.schema import TOOL_AUDIT_DDL, TOOL_AUDIT_INDEX, TOOL_AUDIT_NEW_COLUMNS, TOOL_AUDIT_RESULT_DDL
from src.tools.bash_audit import _NAME, MASK, MAX_LIMIT, TEST_PREFIXES, _like, mask

MAX_INPUT = 4096
UNREVIEWED_MODES = ("bypassPermissions", "dontAsk", "acceptEdits")
MAX_VALUE = 256     # per string; mask() is super-linear on long word runs, so cut before masking


def default_db() -> Path:
    from src.config import config
    return config.tool_hints_db


def connect(db: Path | str | None = None) -> sqlite3.Connection:
    # 1 s: the PreToolUse http hook gives the whole request 2 s.
    conn = sqlite3.connect(str(db or default_db()), timeout=1)
    conn.execute(TOOL_AUDIT_DDL)
    have = {r[1] for r in conn.execute("PRAGMA table_info(tool_audit)")}
    for col, decl in TOOL_AUDIT_NEW_COLUMNS:
        if col not in have:
            conn.execute(f"ALTER TABLE tool_audit ADD COLUMN {col} {decl}")
    conn.execute(TOOL_AUDIT_INDEX)
    conn.execute(TOOL_AUDIT_RESULT_DDL)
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
           db=None, permission_mode: str = "") -> int | None:
    """Store one tool call. Returns the row id, or None if skipped or failed. Never raises."""
    if not tool or not session_id or session_id.startswith(TEST_PREFIXES):
        return None
    try:
        conn = connect(db)
        try:
            with conn:
                cur = conn.execute(
                    "INSERT INTO tool_audit (session_id, tool_use_id, tool, input_json, cwd, permission_mode) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (session_id, tool_use_id or "", tool, _input_text(tool_input), cwd or "",
                     permission_mode or ""))
            return cur.lastrowid
        finally:
            conn.close()
    except Exception as exc:
        from src.logger import get_logger
        get_logger(__name__).warning("tool_audit: record failed: %s", exc)
        return None


def _error_flag(response) -> int | None:
    """1/0 when the response says so, None when it carries no signal."""
    if isinstance(response, dict):
        if response.get("is_error") or response.get("isError") or response.get("error") \
                or response.get("interrupted"):
            return 1
        if "is_error" in response or "isError" in response:
            return 0
    return None


def _digest(response) -> tuple[str, int]:
    try:
        text = response if isinstance(response, str) else json.dumps(
            response, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        text = str(response)
    raw = text.encode("utf-8", "replace")
    return hashlib.sha256(raw).hexdigest(), len(raw)


def record_result(session_id: str, tool: str, tool_response=None, tool_use_id: str = "",
                  db=None) -> bool:
    """Store the PostToolUse outcome paired to the Pre row by tool_use_id. Never raises.

    No body is kept: sha256 and byte length only. Without a tool_use_id nothing can be
    paired, so nothing is written. A repeated (session, tool_use_id) is ignored.
    """
    if not tool or not session_id or session_id.startswith(TEST_PREFIXES):
        return False
    if not tool_use_id:
        from src.logger import get_logger
        get_logger(__name__).warning("tool_audit: result for %s has no tool_use_id; not recorded", tool)
        return False
    try:
        sha, size = _digest(tool_response)
        conn = connect(db)
        try:
            with conn:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO tool_audit_result "
                    "(session_id, tool_use_id, tool, is_error, output_sha256, output_bytes) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (session_id, tool_use_id, tool, _error_flag(tool_response), sha, size))
            return cur.rowcount > 0
        finally:
            conn.close()
    except Exception as exc:
        from src.logger import get_logger
        get_logger(__name__).warning("tool_audit: record_result failed: %s", exc)
        return False


def record_failure(session_id: str, tool: str, error=None, tool_use_id: str = "", db=None) -> bool:
    """Store a PostToolUseFailure outcome: the same tool_audit_result row, is_error=1. Never raises.

    PostToolUse does not fire for a failed call, so without this the call stays unpaired.
    Only the sha256 and byte length of the `error` string are kept, no body. If a row for
    the same (session, tool_use_id) already exists with is_error NULL it is upgraded to 1;
    an existing row is otherwise left alone. A user cancel fires neither hook, so it stays
    unpaired (task:da9151fc).
    """
    if not tool or not session_id or session_id.startswith(TEST_PREFIXES):
        return False
    if not tool_use_id:
        from src.logger import get_logger
        get_logger(__name__).warning("tool_audit: failure for %s has no tool_use_id; not recorded", tool)
        return False
    try:
        sha, size = _digest(error)
        conn = connect(db)
        try:
            with conn:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO tool_audit_result "
                    "(session_id, tool_use_id, tool, is_error, output_sha256, output_bytes) "
                    "VALUES (?, ?, ?, 1, ?, ?)",
                    (session_id, tool_use_id, tool, sha, size))
                if cur.rowcount > 0:
                    return True
                cur = conn.execute(
                    "UPDATE tool_audit_result SET is_error = 1 "
                    "WHERE session_id = ? AND tool_use_id = ? AND is_error IS NULL",
                    (session_id, tool_use_id))
            return cur.rowcount > 0
        finally:
            conn.close()
    except Exception as exc:
        from src.logger import get_logger
        get_logger(__name__).warning("tool_audit: record_failure failed: %s", exc)
        return False


def mark_decision(row_id: int | None, gate: str, decision: str, reason: str = "",
                  blocked: bool = False, db=None) -> None:
    """Record which hook gate ran and what it returned (allow/deny/error). Never raises.

    decision stays 'none' for calls no gate of this repo looked at. It says nothing about
    the harness's own permission decision, which hooks cannot see (task:5b7e94cb).
    """
    if row_id is None:
        return
    try:
        conn = connect(db)
        try:
            with conn:
                conn.execute("UPDATE tool_audit SET gate = ?, decision = ?, blocked = ?, reason = ? WHERE id = ?",
                             (gate, decision, int(blocked), mask(reason or ""), row_id))
        finally:
            conn.close()
    except Exception as exc:
        from src.logger import get_logger
        get_logger(__name__).warning("tool_audit: mark_decision failed: %s", exc)


def mark_blocked(row_id: int | None, reason: str = "", db=None, gate: str = "") -> None:
    """Flag a recorded call as denied by a gate. Never raises."""
    if row_id is None:
        return
    try:
        conn = connect(db)
        try:
            with conn:
                conn.execute("UPDATE tool_audit SET blocked = 1, reason = ?, gate = ?, decision = 'deny' WHERE id = ?",
                             (mask(reason or ""), gate, row_id))
        finally:
            conn.close()
    except Exception as exc:
        from src.logger import get_logger
        get_logger(__name__).warning("tool_audit: mark_blocked failed: %s", exc)


def handle_find(search: str = "", tool: str = "", since: str = "", session: str = "",
                blocked: bool = False, unpaired: bool = False, unreviewed: bool = False,
                mode: str = "", limit: int = 50, db=None) -> dict:
    """Audited tool calls, newest first.

    Args:
        search:  Substring of the (masked) tool input.
        tool:    Tool name, exact (e.g. Edit, mcp__x__y).
        since:   Local date or time, "YYYY-MM-DD[ HH:MM[:SS]]".
        session: Session id, or its first characters.
        blocked: Only calls a hook gate denied.
        unpaired: Only calls with no recorded outcome (not denied by a gate). A failed call
                  has an is_error=1 outcome (PostToolUseFailure); a call the user cancelled
                  is documented to fire neither hook (verified once on 2026-12-17: an Esc-cancelled
                  call leaves no outcome row) and so may still land here.
        unreviewed: Only calls no hook of this repo reviewed (decision none) made in a
                  permission mode where that matters: UNREVIEWED_MODES, or the comma-separated
                  `mode` override. In default/auto/plan the harness reviews, so they are baseline.
        mode:    Comma-separated permission modes for `unreviewed`.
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
    if unpaired:
        clauses.append("blocked = 0 AND NOT EXISTS (SELECT 1 FROM tool_audit_result r "
                       "WHERE r.session_id = tool_audit.session_id AND r.tool_use_id = tool_audit.tool_use_id)")
    if unreviewed:
        modes = [m.strip() for m in mode.split(",") if m.strip()] or list(UNREVIEWED_MODES)
        clauses.append(f"decision = 'none' AND permission_mode IN ({','.join('?' * len(modes))})")
        params.extend(modes)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = connect(db)
    try:
        conn.row_factory = sqlite3.Row
        if since and conn.execute("SELECT datetime(?)", (since,)).fetchone()[0] is None:
            return {"error": f"unreadable --since {since!r}; use YYYY-MM-DD[ HH:MM[:SS]]"}
        rows = conn.execute(
            "SELECT id, datetime(ts, 'localtime') AS ts, session_id, tool_use_id, tool, cwd, input_json, "
            f"blocked, reason, permission_mode, gate, decision FROM tool_audit {where} ORDER BY id DESC LIMIT ?",
            (*params, max(0, min(int(limit), MAX_LIMIT)))).fetchall()
    finally:
        conn.close()
    return {"count": len(rows), "rows": [dict(r) for r in rows]}
