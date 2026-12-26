"""Skill starts, typed and called (task:68f1ed2b).

A typed `/name` never makes a Skill tool call, so tool_audit cannot see it, and
server_memory's timeline rolls off after about 1000 events. Both routes pass through
hooks/skill_reminder.note_loaded, which calls record(): source 'typed' for a prompt
that begins `/name`, source 'tool' for a Skill tool call. A row says a skill STARTED;
it does not say the run finished or worked.

A typed name counts only when a SKILL.md for it exists (in ~/.claude/skills or a
.claude/skills of the cwd or its parents), so /clear and /model are not counted. A
Skill tool call is counted without the check: Claude could only call a skill that
exists. Plugin skills typed as `/plugin:name` are stored under `name`, and as typed
they have no file in those roots, so they are not counted.

Rows live in tool_hints.sqlite's skill_runs table, never pruned. `mac hooks skill_runs`
reads them through handle_find(); `mac hooks skill_runs_backfill` reads typed runs from
the session transcripts through handle_backfill().
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from src.db.schema import SKILL_RUNS_DDL, SKILL_RUNS_INDEX
from src.tools.bash_audit import MAX_LIMIT, TEST_PREFIXES, _like, mask

MAX_ARGS = 256
_COMMAND_NAME = re.compile(r"<command-name>\s*/?([^<\s]+)\s*</command-name>")
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)


def default_db() -> Path:
    from src.config import config
    return config.tool_hints_db


def connect(db: Path | str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db or default_db()), timeout=1)
    conn.execute(SKILL_RUNS_DDL)
    conn.execute(SKILL_RUNS_INDEX)
    return conn


def _name(skill: str) -> str:
    return (skill or "").strip().lstrip("/").rsplit(":", 1)[-1].lower()


def skill_file_exists(name: str, cwd: str = "", home: Path | None = None) -> bool:
    roots = [home or Path.home()]
    if cwd:
        roots += [Path(cwd), *Path(cwd).parents]
    return any((root / ".claude" / "skills" / name / "SKILL.md").is_file() for root in roots)


def _args(args: str) -> str:
    text = " ".join((args or "").split())
    return mask(text[:MAX_ARGS])


def record(session_id: str, skill: str, args: str = "", source: str = "tool", cwd: str = "",
           db=None, home: Path | None = None) -> bool:
    """Store one skill start. Returns True if a row was written. Never raises."""
    name = _name(skill)
    if not name or "/" in name or not session_id or session_id.startswith(TEST_PREFIXES):
        return False
    if source == "typed" and not skill_file_exists(name, cwd, home):
        return False
    try:
        conn = connect(db)
        try:
            with conn:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO skill_runs (session_id, skill, args, source, cwd) VALUES (?, ?, ?, ?, ?)",
                    (session_id, name, _args(args), source, cwd or ""))
            return cur.rowcount == 1
        finally:
            conn.close()
    except Exception:
        return False


def handle_find(skill: str = "", since: str = "", session: str = "", source: str = "",
                limit: int = 50, db=None) -> dict:
    """Skill starts, newest first.

    Args:
        skill:   Skill name, exact (plugin prefix dropped), e.g. lastresponse.
        since:   Local date or time, "YYYY-MM-DD[ HH:MM[:SS]]".
        session: Session id, or its first characters.
        source:  'typed' or 'tool'.
        limit:   Max rows (default 50, max 1000).
    """
    clauses, params = [], []
    if skill:
        clauses.append("skill = ?")
        params.append(_name(skill))
    if since:
        clauses.append("ts >= datetime(?, 'utc')")
        params.append(since)
    if session:
        clauses.append("session_id LIKE ? ESCAPE '\\'")
        params.append(_like(session)[1:])
    if source:
        if source not in ("typed", "tool"):
            return {"error": f"unknown source {source!r}; use typed or tool"}
        clauses.append("source = ?")
        params.append(source)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = connect(db)
    try:
        conn.row_factory = sqlite3.Row
        if since and conn.execute("SELECT datetime(?)", (since,)).fetchone()[0] is None:
            return {"error": f"unreadable --since {since!r}; use YYYY-MM-DD[ HH:MM[:SS]]"}
        rows = conn.execute(
            "SELECT id, datetime(ts, 'localtime') AS ts, session_id, skill, source, args, cwd "
            f"FROM skill_runs {where} ORDER BY id DESC LIMIT ?",
            (*params, max(0, min(int(limit), MAX_LIMIT)))).fetchall()
    finally:
        conn.close()
    return {"count": len(rows), "rows": [dict(r) for r in rows]}


def _utc(stamp: str) -> str:
    """ISO transcript stamp (e.g. 2026-12-26T21:21:23.123Z) as stored 'YYYY-MM-DD HH:MM:SS' UTC."""
    dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _typed_from_entry(entry: dict):
    """(skill, args) when a user transcript line is a typed `/name`, else None."""
    if entry.get("type") != "user":
        return None
    content = (entry.get("message") or {}).get("content")
    if not isinstance(content, str):
        return None
    found = _COMMAND_NAME.search(content)
    if found:
        args = _COMMAND_ARGS.search(content)
        return found.group(1), (args.group(1).strip() if args else "")
    words = content.strip().split(maxsplit=1)
    if words and words[0].startswith("/") and len(words[0]) > 1:
        return words[0][1:], (words[1] if len(words) > 1 else "")
    return None


def handle_backfill(projects: Path | None = None, db=None, home: Path | None = None,
             tolerance_s: int = 60) -> dict:
    """Add typed runs found in session transcripts that skill_runs does not hold yet.

    A transcript run counts as already logged when a 'typed' row for the same session and
    skill lies within tolerance_s seconds. Re-running adds nothing new. Subagent transcripts
    are skipped, as in tool_audit.
    """
    projects = projects or (Path.home() / ".claude" / "projects")
    added = seen = 0
    conn = connect(db)
    try:
        for f in sorted(projects.glob("*/*.jsonl")):
            if f.stem.startswith(TEST_PREFIXES):
                continue
            with open(f, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    typed = _typed_from_entry(entry)
                    if not typed or not entry.get("timestamp"):
                        continue
                    name, args = _name(typed[0]), typed[1]
                    cwd = entry.get("cwd") or ""
                    if not name or "/" in name or not skill_file_exists(name, cwd, home):
                        continue
                    seen += 1
                    ts = _utc(entry["timestamp"])
                    near = conn.execute(
                        "SELECT 1 FROM skill_runs WHERE session_id = ? AND skill = ? AND source = 'typed' "
                        "AND abs(strftime('%s', ts) - strftime('%s', ?)) <= ?",
                        (f.stem, name, ts, tolerance_s)).fetchone()
                    if near:
                        continue
                    with conn:
                        cur = conn.execute(
                            "INSERT OR IGNORE INTO skill_runs (ts, session_id, skill, args, source, cwd) "
                            "VALUES (?, ?, ?, ?, 'typed', ?)",
                            (ts, f.stem, name, _args(args), cwd))
                    added += cur.rowcount
    finally:
        conn.close()
    return {"typed_runs_seen": seen, "added": added}
