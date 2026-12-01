"""Audit of every Bash command Claude Code asks to run (task:1d90c2be).

PreToolUse calls record() before the command runs, so failed and gate-denied
commands are kept too. `blocked` means a claude-hooks gate denied it; a refusal
at Claude Code's permission prompt is not visible to this hook. Rows live in
tool_hints.sqlite's bash_audit table and are never pruned.

`mac hooks bash_audit` reads them through handle_find().
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from src.db.schema import BASH_AUDIT_DDL

TEST_PREFIXES = ("test-", "pytest-", "api-test-")
MASK = "***"
MAX_LIMIT = 1000

# A quoted string or a bare word. A value starting with $ is a variable reference, not a secret.
_VALUE = r"""(?!["']?\$)("[^"]*"|'[^']*'|[^\s"';|&]+)"""
_NAME = r"(?:token|secret|passw(?:or)?d|passwd|api[_-]?key|access[_-]?key|private[_-]?key)"

# Best effort: obvious shapes only. group(1) is kept, the rest is replaced.
_MASKS = tuple(re.compile(p, re.IGNORECASE) for p in (
    rf"([\w-]*{_NAME}[\w-]*=){_VALUE}",              # API_TOKEN=x, --password=x, ?access_token=x
    rf"(--[\w-]*{_NAME}\s+){_VALUE}",                # --password x
    r"""(authorization:\s*(?:bearer\s+|basic\s+|token\s+)?)[^\s"']+""",
    r"""((?:x-api-key|x-auth-token|cookie):\s*)[^"'\n]+""",
    r"(\w+://[^/\s:@]+:)[^/\s@]+(?=@)",              # scheme://user:pass@host
    r"""(\bcurl\b[^\n|;&]*?\s(?:-u|--user)\s+["']?[^\s:"']+:)[^\s"']+""",
    r"()\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})",
))


def mask(command: str) -> str:
    for pattern in _MASKS:
        command = pattern.sub(lambda m: m.group(1) + MASK, command)
    return command


def default_db() -> Path:
    from src.config import config
    return config.tool_hints_db


def connect(db: Path | str | None = None) -> sqlite3.Connection:
    # 1 s: the PreToolUse http hook gives the whole request 2 s.
    conn = sqlite3.connect(str(db or default_db()), timeout=1)
    conn.execute(BASH_AUDIT_DDL)
    if "cwd" not in {r[1] for r in conn.execute("PRAGMA table_info(bash_audit)")}:
        conn.execute("ALTER TABLE bash_audit ADD COLUMN cwd TEXT")
    return conn


def record(session_id: str, command: str, cwd: str = "", blocked: bool = False,
           reason: str = "", db=None) -> int | None:
    """Store one Bash command. Returns the row id, or None if skipped or failed. Never raises."""
    if not command or session_id.startswith(TEST_PREFIXES):
        return None
    try:
        conn = connect(db)
        try:
            with conn:
                cur = conn.execute(
                    "INSERT INTO bash_audit (session_id, command, blocked, reason, cwd) VALUES (?, ?, ?, ?, ?)",
                    (session_id, mask(command), int(blocked), mask(reason or ""), cwd))
            return cur.lastrowid
        finally:
            conn.close()
    except Exception as exc:
        from src.logger import get_logger
        get_logger(__name__).warning("bash_audit: record failed: %s", exc)
        return None


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def handle_find(search: str = "", since: str = "", session: str = "", blocked: bool = False,
                limit: int = 50, db=None) -> dict:
    """Audited Bash commands, newest first.

    Args:
        search:  Substring of the command.
        since:   Local date or time, "YYYY-MM-DD[ HH:MM[:SS]]".
        session: Session id, or its first characters.
        blocked: Only commands a hook gate denied.
        limit:   Max rows (default 50, max 1000).
    """
    clauses, params = [], []
    if search:
        clauses.append("command LIKE ? ESCAPE '\\'")
        params.append(_like(search))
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
            "SELECT id, datetime(ts, 'localtime') AS ts, session_id, cwd, command, blocked, reason "
            f"FROM bash_audit {where} ORDER BY id DESC LIMIT ?",
            (*params, max(0, min(int(limit), MAX_LIMIT)))).fetchall()
    finally:
        conn.close()
    return {"count": len(rows), "rows": [dict(r) for r in rows]}
