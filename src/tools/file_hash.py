"""Change log for the files that decide what the hooks do (task:76cde450).

SessionStart hashes ~/.claude/settings*.json, hooks/*.py and src/tools/*_audit.py and
compares each with that path's latest row. A row is written only when the state differs
(first sight, changed, missing, back again), so the table *is* the change log and an
unchanged file costs nothing. Rows hold sha256 hashes and mtimes, never file content:
settings.json carries secrets.

Paths are stored resolved: ~/.claude/hooks is a symlink to this repo's hooks/, and the
unresolved spelling would list every hook file twice.

`mac hooks file_hash` reads the rows through handle_find(). touches_watched() is the
mid-session half: PreToolUse stores its answer in tool_audit.watched, a heuristic flag
that never changes a decision.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path

from src.db.schema import FILE_HASH_DDL, FILE_HASH_INDEX

REPO = Path(__file__).resolve().parents[2]
MAX_LIMIT = 1000

# A write indicator on the command line. `2>&1` and `&>` are not writes; `>` after a digit or & is skipped.
_WRITES = re.compile(
    r"(?<![0-9&])>|\bsed\b[^|;&]*\s-[a-zA-Z]*i|\bperl\b[^|;&]*\s-[a-zA-Z]*i|\btee\b|\bmv\b|\bcp\b|\brm\b"
    r"|\bchmod\b|\btruncate\b|\bln\b|\bdd\b|\binstall\b|\bgit\s+(checkout|restore|reset|stash)\b")
WRITE_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")


def default_db() -> Path:
    from src.config import config
    return config.tool_hints_db


def _home() -> Path:
    return Path.home()


def watched_files(home: Path | None = None, repo: Path | None = None) -> list[Path]:
    """The files hashed at SessionStart, resolved and de-duplicated, in a stable order."""
    home, repo = home or _home(), repo or REPO
    found = [*sorted((home / ".claude").glob("settings*.json")),
             *sorted((repo / "hooks").glob("*.py")),
             *sorted((repo / "src" / "tools").glob("*_audit.py"))]
    return sorted({p.resolve() for p in found}, key=str)


def is_watched(path: str | Path, home: Path | None = None, repo: Path | None = None) -> bool:
    """Whether `path` is one watched_files() would hash, even if it does not exist yet."""
    home, repo = home or _home(), repo or REPO
    try:
        p = Path(path).expanduser().resolve()
    except Exception:
        return False
    if p.parent == (home / ".claude").resolve():
        return p.name.startswith("settings") and p.suffix == ".json"
    if p.parent == (repo / "hooks").resolve():
        return p.suffix == ".py"
    return p.parent == (repo / "src" / "tools").resolve() and p.name.endswith("_audit.py")


def touches_watched(tool: str, tool_input, home: Path | None = None, repo: Path | None = None) -> int:
    """1 when a call looks like it writes a watched file, else 0. Never raises.

    Edit/Write/MultiEdit/NotebookEdit: the target path is exact. Bash: the command must
    name a watched file *and* contain a write indicator, so `cat settings.json` is not
    flagged. That is a string heuristic, not a parse: it misses a path built at runtime
    and flags a write that merely mentions a watched path in a message.
    """
    try:
        if not isinstance(tool_input, dict):
            return 0
        if tool in WRITE_TOOLS:
            return int(is_watched(tool_input.get("file_path") or tool_input.get("notebook_path") or "",
                                  home, repo))
        if tool != "Bash":
            return 0
        cmd = tool_input.get("command") or ""
        home, repo = home or _home(), repo or REPO
        needles = [".claude/settings", f"{repo}/hooks/", f"{repo}/src/tools/", "hooks/", "src/tools/"]
        names = [p.name for p in watched_files(home, repo)]
        if not any(n in cmd for n in needles[:3]) and not any(
                n in cmd for n in [f"hooks/{x}" for x in names] + [f"tools/{x}" for x in names]):
            return 0
        return int(bool(_WRITES.search(cmd)))
    except Exception:
        return 0


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def connect(db: Path | str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db or default_db()), timeout=1)
    conn.execute(FILE_HASH_DDL)
    conn.execute(FILE_HASH_INDEX)
    return conn


def _state(path: Path) -> tuple[str | None, float | None]:
    """(sha256, mtime), or (None, None) for a file that is missing or unreadable."""
    try:
        return _sha256(path), path.stat().st_mtime
    except OSError:
        return None, None


def snapshot(files: list[Path] | None = None, db: Path | str | None = None,
             home: Path | None = None, repo: Path | None = None) -> dict:
    """Compare every watched file with its latest row and write one row per difference.

    Returns {"checked", "changed": [{path, kind}]}. Never raises: an unreadable file is a
    'missing' row, and a db that cannot be written is logged and returns {"error": ...}.
    A file that vanished since the last snapshot is looked up from the table, so deleted
    files stay in view even though watched_files() no longer lists them.
    """
    try:
        conn = connect(db)
    except Exception as exc:
        _warn("connect", exc)
        return {"error": str(exc)}
    try:
        files = list(files) if files is not None else watched_files(home, repo)
        known = {r[0] for r in conn.execute("SELECT DISTINCT path FROM file_hash")}
        paths = sorted({str(p) for p in files} | known)
        changed = []
        with conn:
            for path in paths:
                sha, mtime = _state(Path(path))
                prev = conn.execute("SELECT sha256 FROM file_hash WHERE path = ? ORDER BY id DESC LIMIT 1",
                                    (path,)).fetchone()
                if prev is not None and prev[0] == sha:
                    continue
                kind = ("first" if prev is None else "missing" if sha is None else
                        "restored" if prev[0] is None else "changed")
                conn.execute("INSERT INTO file_hash (path, sha256, old_sha256, mtime, kind) VALUES (?,?,?,?,?)",
                             (path, sha, prev[0] if prev else None, mtime, kind))
                changed.append({"path": path, "kind": kind})
        return {"checked": len(paths), "changed": changed}
    except Exception as exc:
        _warn("snapshot", exc)
        return {"error": str(exc)}
    finally:
        conn.close()


def _warn(op: str, exc: Exception) -> None:
    try:
        from src.logger import get_logger
        get_logger(__name__).warning("file_hash: %s failed: %s", op, exc)
    except Exception:
        pass


def handle_find(since: str = "", path: str = "", kind: str = "", limit: int = 50, db=None) -> dict:
    """Recorded file changes, newest first.

    Args:
        since: Local date or time, "YYYY-MM-DD[ HH:MM[:SS]]".
        path:  Substring of the resolved path.
        kind:  first, changed, missing or restored. `first` rows are the baseline, not changes.
        limit: Max rows (default 50, max 1000).
    """
    clauses, params = [], []
    if since:
        clauses.append("seen_at >= datetime(?, 'utc')")      # seen_at is stored in UTC
        params.append(since)
    if path:
        clauses.append("path LIKE ? ESCAPE '\\'")
        params.append("%" + path.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    if kind:
        clauses.append("kind = ?")
        params.append(kind)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = connect(db)
    try:
        conn.row_factory = sqlite3.Row
        if since and conn.execute("SELECT datetime(?)", (since,)).fetchone()[0] is None:
            return {"error": f"unreadable --since {since!r}; use YYYY-MM-DD[ HH:MM[:SS]]"}
        rows = conn.execute(
            "SELECT id, datetime(seen_at, 'localtime') AS seen_at, path, kind, old_sha256, sha256, mtime "
            f"FROM file_hash {where} ORDER BY id DESC LIMIT ?",
            (*params, max(0, min(int(limit), MAX_LIMIT)))).fetchall()
    finally:
        conn.close()
    return {"count": len(rows), "rows": [dict(r) for r in rows]}
