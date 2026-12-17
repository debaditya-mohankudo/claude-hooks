"""SessionStart file hashing (task:76cde450): first run, unchanged, changed, missing, restored,
the symlink de-dupe, the mid-session flag, and fail-open."""
import os

import pytest

from src.tools import file_hash, tool_audit


@pytest.fixture
def env(tmp_path):
    home, repo = tmp_path / "home", tmp_path / "repo"
    (home / ".claude").mkdir(parents=True)
    (repo / "hooks").mkdir(parents=True)
    (repo / "src" / "tools").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text('{"a": 1}')
    (repo / "hooks" / "x.py").write_text("x = 1")
    (repo / "src" / "tools" / "foo_audit.py").write_text("y = 1")
    (repo / "src" / "tools" / "other.py").write_text("not watched")
    return {"home": home, "repo": repo, "db": tmp_path / "t.sqlite"}


def snap(e):
    return file_hash.snapshot(db=e["db"], home=e["home"], repo=e["repo"])


def kinds(e):
    return [(r["path"].rsplit("/", 1)[1], r["kind"]) for r in file_hash.handle_find(db=e["db"])["rows"][::-1]]


def test_first_run_writes_a_baseline_row_per_file(env):
    res = snap(env)
    assert res["checked"] == 3 and {c["kind"] for c in res["changed"]} == {"first"}
    assert sorted(n for n, _ in kinds(env)) == ["foo_audit.py", "settings.json", "x.py"]


def test_unchanged_writes_nothing(env):
    snap(env)
    assert snap(env)["changed"] == []
    assert file_hash.handle_find(db=env["db"])["count"] == 3


def test_changed_records_old_and_new_hash_but_never_content(env):
    snap(env)
    (env["repo"] / "hooks" / "x.py").write_text("x = 2  # SECRET-BODY")
    assert snap(env)["changed"][0]["kind"] == "changed"
    row = file_hash.handle_find(db=env["db"], kind="changed")["rows"][0]
    assert row["old_sha256"] and row["sha256"] and row["old_sha256"] != row["sha256"]
    conn = file_hash.connect(env["db"])
    assert "SECRET-BODY" not in repr(conn.execute("SELECT * FROM file_hash").fetchall())


def test_missing_then_restored(env):
    snap(env)
    f = env["home"] / ".claude" / "settings.json"
    f.unlink()
    assert snap(env)["changed"] == [{"path": str(f.resolve()), "kind": "missing"}]
    assert snap(env)["changed"] == []          # still missing: not a new change
    f.write_text('{"a": 1}')
    assert snap(env)["changed"][0]["kind"] == "restored"


def test_a_file_missing_on_the_first_run_is_a_missing_row(env):
    f = env["home"] / ".claude" / "settings.local.json"
    res = file_hash.snapshot([f], db=env["db"])
    assert res["changed"][0]["kind"] == "first"
    assert file_hash.handle_find(db=env["db"])["rows"][0]["sha256"] is None


def test_symlinked_hooks_dir_is_not_listed_twice(env, tmp_path):
    link = env["home"] / ".claude" / "hooks"
    os.symlink(env["repo"] / "hooks", link)
    assert len(file_hash.watched_files(env["home"], env["repo"])) == 3


def test_snapshot_never_raises_when_db_is_unwritable(env, tmp_path):
    res = file_hash.snapshot(db=tmp_path / "no" / "dir" / "t.sqlite", home=env["home"], repo=env["repo"])
    assert "error" in res


def test_find_since_and_path_filters(env):
    snap(env)
    assert file_hash.handle_find(db=env["db"], path="x.py")["count"] == 1
    assert file_hash.handle_find(db=env["db"], since="2999-01-01")["count"] == 0
    assert "error" in file_hash.handle_find(db=env["db"], since="garbage")


def flag(env, tool, inp):
    return file_hash.touches_watched(tool, inp, env["home"], env["repo"])


def test_edit_flag_is_exact_on_the_watched_set(env):
    assert flag(env, "Edit", {"file_path": str(env["home"] / ".claude" / "settings.local.json")}) == 1
    assert flag(env, "Write", {"file_path": str(env["repo"] / "hooks" / "new.py")}) == 1
    assert flag(env, "Edit", {"file_path": str(env["repo"] / "src" / "tools" / "foo_audit.py")}) == 1
    assert flag(env, "Edit", {"file_path": str(env["repo"] / "src" / "tools" / "other.py")}) == 0
    assert flag(env, "Edit", {"file_path": str(env["repo"] / "hooks" / "sub" / "a.py")}) == 0
    assert flag(env, "Read", {"file_path": str(env["repo"] / "hooks" / "x.py")}) == 0


def test_bash_flags_writes_not_reads(env):
    s = f"{env['home']}/.claude/settings.json"
    assert flag(env, "Bash", {"command": f"cat {s}"}) == 0
    assert flag(env, "Bash", {"command": f"cat {s} 2>&1 | jq ."}) == 0
    assert flag(env, "Bash", {"command": f"grep -n hooks ~/.claude/settings.json"}) == 0
    assert flag(env, "Bash", {"command": f"echo '{{}}' > {s}"}) == 1
    assert flag(env, "Bash", {"command": "sed -i '' s/a/b/ ~/.claude/settings.local.json"}) == 1
    assert flag(env, "Bash", {"command": f"mv /tmp/x {env['repo']}/hooks/x.py"}) == 1
    assert flag(env, "Bash", {"command": "echo hi > /tmp/out"}) == 0


def test_flag_never_raises_on_odd_input(env):
    assert flag(env, "Bash", None) == 0
    assert flag(env, "Edit", {"file_path": None}) == 0


def test_flag_is_stored_and_filterable_and_never_a_decision(tmp_path):
    db = tmp_path / "a.sqlite"
    tool_audit.record("s1", "Write", {"file_path": "/x"}, "u1", db=db, watched=1)
    tool_audit.record("s1", "Write", {"file_path": "/y"}, "u2", db=db)
    assert tool_audit.handle_find(db=db, watched=True)["count"] == 1
    assert {r["decision"] for r in tool_audit.handle_find(db=db)["rows"]} == {"none"}


def test_old_audit_table_gains_the_watched_column(tmp_path):
    import sqlite3
    db = tmp_path / "old.sqlite"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE tool_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TIMESTAMP, session_id TEXT, "
              "tool_use_id TEXT, tool TEXT, input_json TEXT, cwd TEXT, blocked INTEGER DEFAULT 0, reason TEXT)")
    c.commit(); c.close()
    assert tool_audit.record("s1", "Write", {}, "u", db=db, watched=1) is not None


def test_session_start_handler_snapshots_and_skips_test_sessions(env, monkeypatch):
    from hooks import dispatcher
    monkeypatch.setattr(file_hash, "default_db", lambda: env["db"])
    monkeypatch.setattr(file_hash, "watched_files", lambda *a, **k: [env["repo"] / "hooks" / "x.py"])
    dispatcher._handle_session_start({"session_id": "pytest-1"})
    assert not env["db"].exists() or file_hash.handle_find(db=env["db"])["count"] == 0
    dispatcher._handle_session_start({"session_id": "real-session-1"})
    assert file_hash.handle_find(db=env["db"])["count"] == 1


def test_session_start_survives_a_failing_snapshot(monkeypatch):
    from hooks import dispatcher
    monkeypatch.setattr(file_hash, "snapshot", lambda *a, **k: {"error": "boom"})
    assert dispatcher._handle_session_start({"session_id": "real-session-2"}) is None
