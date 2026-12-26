"""skill_runs: typed and tool skill starts, find and backfill (task:68f1ed2b)."""
import json

import pytest

from hooks import dispatcher, skill_reminder as sr
from src.tools import skill_runs


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude" / "skills" / "lastresponse").mkdir(parents=True)
    (home / ".claude" / "skills" / "lastresponse" / "SKILL.md").write_text("x")
    db = tmp_path / "hints.sqlite"
    monkeypatch.setattr(sr.Path, "home", lambda: home)
    monkeypatch.setattr(skill_runs, "default_db", lambda: db)
    monkeypatch.setattr(dispatcher, "_gate_check", lambda *a: (False, ""))
    sr._LOADED.clear()
    return home, db


def rows(db):
    return skill_runs.handle_find(db=db)["rows"]


def test_typed_existing_skill_is_recorded_with_args(env):
    home, db = env
    sr.note_prompt("sess-aaaa1", "/lastresponse full", "")
    r = rows(db)
    assert [(x["skill"], x["source"], x["args"]) for x in r] == [("lastresponse", "typed", "full")]


def test_typed_builtin_without_skill_file_is_not_counted(env):
    home, db = env
    sr.note_prompt("sess-aaaa1", "/clear", "")
    sr.note_prompt("sess-aaaa1", "/model opus", "")
    assert rows(db) == []


def test_tool_route_records_without_file_check(env):
    home, db = env
    dispatcher._handle_post_tool_use({"tool_name": "Skill", "session_id": "sess-bbbb2", "cwd": "",
                                      "tool_input": {"skill": "anthropic-skills:docs", "args": "draft"}})
    r = rows(db)
    assert [(x["skill"], x["source"], x["args"]) for x in r] == [("docs", "tool", "draft")]


def test_test_sessions_and_no_name_are_skipped(env):
    home, db = env
    assert not skill_runs.record("test-1", "lastresponse", "", "typed", "", db=db, home=home)
    assert not skill_runs.record("sess-x", "/", "", "typed", "", db=db, home=home)
    assert rows(db) == []


def test_args_are_masked_and_cut(env):
    home, db = env
    skill_runs.record("sess-cccc3", "lastresponse", "api_key=sk-secret123 " + "y" * 600,
                      "tool", "", db=db, home=home)
    args = rows(db)[0]["args"]
    assert "sk-secret123" not in args and len(args) <= skill_runs.MAX_ARGS


def test_find_filters_and_rejects_bad_source(env):
    home, db = env
    skill_runs.record("sess-dddd4", "docs", "", "tool", "", db=db, home=home)
    skill_runs.record("sess-eeee5", "lastresponse", "", "typed", "", db=db, home=home)
    assert skill_runs.handle_find(skill="docs", db=db)["count"] == 1
    assert skill_runs.handle_find(session="sess-eeee", db=db)["rows"][0]["skill"] == "lastresponse"
    assert "error" in skill_runs.handle_find(source="bogus", db=db)


def test_backfill_adds_typed_runs_once(env, tmp_path):
    home, db = env
    projects = tmp_path / "projects" / "proj"
    projects.mkdir(parents=True)
    lines = [
        {"type": "user", "timestamp": "2026-12-26T21:21:23.123Z", "cwd": str(home),
         "message": {"content": "<command-name>/lastresponse</command-name>\n<command-args>full</command-args>"}},
        {"type": "user", "timestamp": "2026-12-26T21:30:00.000Z", "cwd": str(home),
         "message": {"content": "/lastresponse"}},
        {"type": "user", "timestamp": "2026-12-26T21:31:00.000Z", "cwd": str(home),
         "message": {"content": "/clear"}},
        {"type": "assistant", "timestamp": "2026-12-26T21:32:00.000Z", "message": {"content": "/lastresponse"}},
    ]
    (projects / "sess-ffff6.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    first = skill_runs.handle_backfill(projects=tmp_path / "projects", db=db, home=home)
    assert first == {"typed_runs_seen": 2, "added": 2}
    assert second_ok(projects, db, home)


def second_ok(projects, db, home):
    again = skill_runs.handle_backfill(projects=projects.parent, db=db, home=home)
    return again == {"typed_runs_seen": 2, "added": 0}
