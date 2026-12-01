"""PreToolUse Bash audit (task:1d90c2be)."""
import sqlite3

import pytest

from src.tools import bash_audit


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "tool_hints.sqlite"
    monkeypatch.setattr(bash_audit, "default_db", lambda: path)
    return path


@pytest.mark.parametrize("command", [
    "API_TOKEN=hunter2 run", "run --password hunter2", "run --api-key='hunter2'",
    'curl -H "Authorization: Bearer hunter2" https://x', 'curl -H "x-api-key: hunter2" https://x',
    "git clone https://bob:hunter2@host/r", "curl -u bob:hunter2 https://x",
])
def test_mask_hides_secret(command):
    assert "hunter2" not in bash_audit.mask(command)
    assert bash_audit.MASK in bash_audit.mask(command)


@pytest.mark.parametrize("command", [
    "ls -la", "API_TOKEN=$TOKEN run", 'git commit -m "task:abc123 token handling"', "grep -n password src/",
    "sort -u a:b",
])
def test_mask_leaves_ordinary_commands(command):
    assert bash_audit.mask(command) == command


def test_record_and_find(db):
    bash_audit.record("sess-aaa", "ls 100%", "/w")
    bash_audit.record("sess-bbb", "git commit -m x", "/w", True, "no task id")
    assert [r["command"] for r in bash_audit.handle_find()["rows"]] == ["git commit -m x", "ls 100%"]
    assert bash_audit.handle_find(search="0%")["count"] == 1
    assert bash_audit.handle_find(search="_")["count"] == 0
    assert bash_audit.handle_find(session="sess-a")["rows"][0]["cwd"] == "/w"
    assert bash_audit.handle_find(blocked=True)["rows"][0]["reason"] == "no task id"
    assert bash_audit.handle_find(since="2000-01-01")["count"] == 2
    assert bash_audit.handle_find(since="2999-01-01")["count"] == 0
    assert "error" in bash_audit.handle_find(since="yesterday-ish")


def test_old_table_gains_cwd(db):
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE bash_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, command TEXT, "
                     "blocked INTEGER DEFAULT 0, reason TEXT, ts TIMESTAMP DEFAULT (datetime('now')))")
    assert bash_audit.record("s1", "ls", "/w")


def test_record_never_raises(tmp_path):
    assert bash_audit.record("s1", "ls", db=tmp_path / "missing" / "x.sqlite") is None


def test_pre_tool_use_records_allowed_and_denied(db):
    from hooks import dispatcher
    for command in ("ls", "git commit -m nope"):
        dispatcher._handle_pre_tool_use({"tool_name": "Bash", "session_id": "real-1", "cwd": "/w",
                                         "tool_input": {"command": command}})
    rows = bash_audit.handle_find()["rows"]
    assert [(r["command"], r["blocked"]) for r in rows] == [("git commit -m nope", 1), ("ls", 0)]
