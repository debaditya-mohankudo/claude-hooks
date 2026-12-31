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

from src.db.schema import TOOL_AUDIT_DDL, TOOL_AUDIT_INDEX, TOOL_AUDIT_NEW_COLUMNS, TOOL_AUDIT_RESULT_DDL, TURN_EVENT_DDL
from src.tools.bash_audit import _NAME, MASK, MAX_LIMIT, TEST_PREFIXES, _like, mask

MAX_INPUT = 4096
UNREVIEWED_MODES = ("bypassPermissions", "dontAsk", "acceptEdits")
MAX_VALUE = 256     # per string; mask() is super-linear on long word runs, so cut before masking


def default_db() -> Path:
    from src.config import config
    return config.tool_hints_db


FAILURE_LOG = "tool_audit_failures.log"


def _note_failure(op: str, exc: Exception, session_id: str = "", tool_use_id: str = "", db=None) -> None:
    """Append one line to a file beside the audit db and log a warning. Never raises.

    A failed audit write cannot be counted in the audit db: the failure is usually the db
    (locked, corrupt, unreachable). An append-only text file needs no sqlite, so the count
    survives; `audit_gaps` reads it back (task:d1ec0221).
    """
    try:
        from src.logger import get_logger
        get_logger(__name__).warning("tool_audit: %s failed: %s", op, exc)
    except Exception:
        pass
    try:
        from datetime import datetime, timezone
        base = Path(db).parent if db else default_db().parent
        line = "\t".join((datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), op, session_id,
                          tool_use_id, " ".join(str(exc).split())[:200]))
        with open(base / FAILURE_LOG, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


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
    conn.execute(TURN_EVENT_DDL)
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
           db=None, permission_mode: str = "", watched: int = 0) -> int | None:
    """Store one tool call. Returns the row id, or None if skipped or failed. Never raises."""
    if not tool or not session_id or session_id.startswith(TEST_PREFIXES):
        return None
    try:
        conn = connect(db)
        try:
            with conn:
                cur = conn.execute(
                    "INSERT INTO tool_audit (session_id, tool_use_id, tool, input_json, cwd, permission_mode, watched) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (session_id, tool_use_id or "", tool, _input_text(tool_input), cwd or "",
                     permission_mode or "", int(bool(watched))))
            return cur.lastrowid
        finally:
            conn.close()
    except Exception as exc:
        _note_failure("record", exc, session_id, tool_use_id, db)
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
        _note_failure("record_result", exc, session_id, tool_use_id, db)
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
        _note_failure("record_failure", exc, session_id, tool_use_id, db)
        return False


TURN_EVENTS = ("Interrupt", "StopFailure")
_REASON_KEYS = ("reason", "error_type", "error", "matcher")


def record_turn_event(event: str, hook_input: dict, db=None) -> bool:
    """Store an Interrupt or StopFailure event in turn_event. Never raises, never blocks.

    Only the reason (first of reason/error_type/error/matcher, cut to 80 chars), the
    tool_use_id if present and the payload's key names are kept; no message body. The
    Esc-cancel gap (a cancelled call leaves no outcome row, task:da9151fc) is closed by
    reading these rows beside --unpaired, not by writing a fake outcome (task:09bba222).
    """
    session_id = hook_input.get("session_id", "") if isinstance(hook_input, dict) else ""
    if event not in TURN_EVENTS or not session_id or session_id.startswith(TEST_PREFIXES):
        return False
    try:
        reason = next((str(hook_input[k]) for k in _REASON_KEYS if hook_input.get(k)), "")[:80]
        conn = connect(db)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO turn_event (session_id, event, reason, tool_use_id, payload_keys) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (session_id, event, reason, str(hook_input.get("tool_use_id", "")),
                     ",".join(sorted(hook_input))))
            return True
        finally:
            conn.close()
    except Exception as exc:
        _note_failure("record_turn_event", exc, session_id, "", db)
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
        _note_failure("mark_decision", exc, db=db)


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
        _note_failure("mark_blocked", exc, db=db)


# One definition of "unpaired", shared by handle_find and handle_gaps (task:d1ec0221).
UNPAIRED_SQL = ("blocked = 0 AND NOT EXISTS (SELECT 1 FROM tool_audit_result r "
                "WHERE r.session_id = tool_audit.session_id AND r.tool_use_id = tool_audit.tool_use_id)")


def handle_find(search: str = "", tool: str = "", since: str = "", session: str = "",
                blocked: bool = False, unpaired: bool = False, unreviewed: bool = False,
                mode: str = "", limit: int = 50, db=None, watched: bool = False) -> dict:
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
        watched: Only calls flagged as writing a settings or hook file (file_hash.touches_watched;
                 a heuristic, never a decision).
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
        clauses.append(UNPAIRED_SQL)
    if watched:
        clauses.append("watched = 1")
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
            f"blocked, reason, permission_mode, gate, decision, watched FROM tool_audit {where} ORDER BY id DESC LIMIT ?",
            (*params, max(0, min(int(limit), MAX_LIMIT)))).fetchall()
    finally:
        conn.close()
    return {"count": len(rows), "rows": [dict(r) for r in rows]}


# Tool results Claude Code writes for a call it never started, so no PreToolUse was due
# (task:03557abd): a bad tool name or unparseable input, and a call the user rejected or stopped.
_NEVER_RAN = ("<tool_use_error>", "The user doesn't want to ")


def _result_text(content) -> str:
    if isinstance(content, list):
        return next((str(b.get("text") or "") for b in content if isinstance(b, dict)), "")
    return str(content or "")


def _transcript_calls(projects: Path, since_epoch: float):
    """Yield (session_id, tool_use_id, local day, UTC 'YYYY-MM-DD HH:MM:SS', never_ran, entrypoint)
    for each main-thread tool_use in transcripts.

    Only top-level <project>/<session>.jsonl files are read: subagent transcripts live in a
    subdirectory and sidechain lines are skipped, since those calls need not reach PreToolUse
    under the parent session id (task:d1ec0221).
    """
    from datetime import datetime, timezone
    for f in projects.glob("*/*.jsonl"):
        calls, never_ran = [], set()
        try:
            if f.stat().st_mtime < since_epoch or f.stem.startswith(TEST_PREFIXES):
                continue
            with open(f, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    is_call = '"tool_use"' in line
                    if not is_call and not ('"tool_result"' in line and any(m in line for m in _NEVER_RAN)):
                        continue
                    try:
                        o = json.loads(line)
                    except ValueError:
                        continue
                    content = (o.get("message") or {}).get("content")
                    if not isinstance(content, list):
                        continue
                    for b in content:
                        if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("is_error") \
                                and _result_text(b.get("content")).startswith(_NEVER_RAN):
                            never_ran.add(b.get("tool_use_id"))
                    if o.get("isSidechain") or o.get("type") != "assistant":
                        continue
                    ts = str(o.get("timestamp") or "")
                    try:
                        when = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                    except ValueError:
                        continue
                    day, utc = when.astimezone().strftime("%Y-%m-%d"), when.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                    calls += [(b["id"], day, utc, o.get("entrypoint") or "") for b in content
                              if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id")]
        except OSError:
            pass
        for tid, day, utc, entrypoint in calls:
            yield f.stem, tid, day, utc, tid in never_ran, entrypoint


def handle_gaps(since: str = "", min_unpaired: int = 5, projects_dir: str = "", db=None) -> dict:
    """Where the audit is missing data, per local day (task:d1ec0221).

    Three gap types, each answering "did the hook server or an audit write fail?":

    unpaired:       Pre rows with no outcome row, via the same definition as `tool_audit --unpaired`
                    (cancelled and still-running calls count, so a few per session are normal).
                    `sessions` lists those with at least `min_unpaired`.
    write_failures: lines in tool_audit_failures.log, written when an audit write raised.
    missing:        tool_use ids in the session transcript with no Pre row, i.e. calls the audit
                    never saw (server down, hook timeout, write failure). Main-thread calls of
                    non-test sessions made after the audit's first row only.
    never_ran:      ids with no Pre row that Claude Code never started (rejected by the user, unknown
                    tool, unparseable input). Expected, not a fault (task:03557abd).
    unhooked:       ids from a session not started by the `claude` CLI (OpenCode, `claude -p`) with no
                    audited call at all: that client does not load these hooks, so no gate ran either.

    Args:
        since: Local date "YYYY-MM-DD" (default: today). Bounds the transcript scan.
        min_unpaired: Per-session unpaired count that earns a listing.
        projects_dir: Transcript root (default ~/.claude/projects).
    """
    from datetime import date, datetime, timezone
    since = since or date.today().isoformat()
    try:
        start = datetime.strptime(since[:10], "%Y-%m-%d")
    except ValueError:
        return {"error": f"unreadable --since {since!r}; use YYYY-MM-DD"}
    days: dict[str, dict] = {}

    def day(d):
        return days.setdefault(d, {"unpaired": 0, "unpaired_sessions": {}, "write_failures": 0,
                                   "missing": 0, "missing_sessions": {}, "never_ran": 0, "unhooked": 0})

    base = Path(db).parent if db else default_db().parent
    conn = connect(db)
    try:
        for d, sid, n in conn.execute(
                f"SELECT date(ts, 'localtime') d, session_id, COUNT(*) FROM tool_audit "
                f"WHERE ts >= datetime(?, 'utc') AND {UNPAIRED_SQL} GROUP BY d, session_id", (since[:10],)):
            day(d)["unpaired"] += n
            day(d)["unpaired_sessions"][sid] = n
        first = conn.execute("SELECT MIN(ts) FROM tool_audit").fetchone()[0] or "9999"
        audited: dict[str, set] = {}
        for sid, tid in conn.execute("SELECT session_id, tool_use_id FROM tool_audit WHERE ts >= datetime(?, 'utc', '-1 day')",
                                     (since[:10],)):
            audited.setdefault(sid, set()).add(tid)
    finally:
        conn.close()

    try:
        for line in open(base / FAILURE_LOG, encoding="utf-8", errors="replace"):
            try:   # stamps are UTC, report days are local
                when = datetime.strptime(line.split("\t", 1)[0], "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            d = when.replace(tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%d")
            if d >= since[:10]:
                day(d)["write_failures"] += 1
    except OSError:
        pass

    root = Path(projects_dir) if projects_dir else Path.home() / ".claude" / "projects"
    for sid, tid, d, utc, never_ran, entrypoint in _transcript_calls(root, start.timestamp()):
        # Calls made before the audit's first row predate the audit; they are not gaps.
        if d < since[:10] or utc < first or tid in audited.get(sid, ()):
            continue
        if never_ran:
            day(d)["never_ran"] += 1
        elif entrypoint not in ("", "cli") and sid not in audited:
            day(d)["unhooked"] += 1
        else:
            day(d)["missing"] += 1
            day(d)["missing_sessions"][sid] = day(d)["missing_sessions"].get(sid, 0) + 1

    out = []
    for d in sorted(days, reverse=True):
        r = days[d]
        out.append({"day": d, "unpaired": r["unpaired"], "write_failures": r["write_failures"], "missing": r["missing"],
                    "never_ran": r["never_ran"], "unhooked": r["unhooked"],
                    "unpaired_sessions": {k: v for k, v in r["unpaired_sessions"].items() if v >= min_unpaired},
                    "missing_sessions": r["missing_sessions"]})
    return {"since": since[:10], "days": out}


_WARN_EVERY_S = 600
_last_warned: dict[str, float] = {}      # session id -> monotonic time of its last missed_pre_warning
_last_gap_warning = ""


def missed_pre_warning(session_id: str, tool: str, tool_use_id: str, db=None) -> str:
    """A warning if a call that has finished has no Pre row, else "". Never raises.

    PostToolUse(Failure) fires only for a call that ran, so a missing row means PreToolUse timed
    out, hit a restarting server or could not write: no gate checked the call. At most one
    warning per session every _WARN_EVERY_S. While the server is down this cannot run;
    gap_warning() and client.py cover that (task:03557abd).
    """
    if not tool or not tool_use_id or not session_id or session_id.startswith(TEST_PREFIXES):
        return ""
    try:
        conn = connect(db)
        try:
            if conn.execute("SELECT 1 FROM tool_audit WHERE session_id = ? AND tool_use_id = ? LIMIT 1",
                            (session_id, tool_use_id)).fetchone():
                return ""
        finally:
            conn.close()
        from src.logger import get_logger
        get_logger(__name__).warning("tool_audit: %s %s ran without a Pre row, session=%s",
                                     tool, tool_use_id, session_id[:8])
        import time
        now = time.monotonic()
        if now - _last_warned.get(session_id, float("-inf")) < _WARN_EVERY_S:
            return ""
        _last_warned[session_id] = now
        return (f"claude-hooks: this {tool} call ran without its PreToolUse check, so it was not "
                "audited or gated. See `mac hooks audit_gaps`.")
    except Exception as exc:
        _note_failure("missed_pre_warning", exc, session_id, tool_use_id, db)
        return ""


def gap_warning(projects_dir: str = "", db=None) -> str:
    """A warning if calls since yesterday were missed or audit writes failed, else "". Never raises.

    The same totals are reported once per server process, not at every session start.
    """
    global _last_gap_warning
    try:
        from datetime import date, timedelta
        days = handle_gaps(since=(date.today() - timedelta(days=1)).isoformat(),
                           projects_dir=projects_dir, db=db)["days"]
        missing, failed = sum(d["missing"] for d in days), sum(d["write_failures"] for d in days)
        if not missing and not failed:
            return ""
        text = (f"claude-hooks: since yesterday {missing} tool call(s) ran without being audited or gated "
                f"and {failed} audit write(s) failed. See `mac hooks audit_gaps`.")
        if text == _last_gap_warning:
            return ""
        _last_gap_warning = text
        return text
    except Exception as exc:
        _note_failure("gap_warning", exc, db=db)
        return ""
