"""Skill-tagged memories: lookup, injection, nudge, tag merge (task:85801ef4)."""
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from tools import memory as mem
from langchain_learning.nodes import _skill_memories as sm
from src.db.schema import MEMORIES_DDL, migrate_memory_db


@pytest.fixture
def db():
    tmp = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
    path = Path(tmp.name)
    con = sqlite3.connect(path)
    con.executescript(MEMORIES_DDL)
    migrate_memory_db(con)
    con.close()
    sm._PROMPT_INJECTED.clear()
    sm._SKILLS_RUN.clear()
    with patch.object(mem, "MEMORY_DB", path):
        yield path
    path.unlink()


def _add(name, tags, **kw):
    return mem.handle_add(name=name, type="feedback", body=f"body {name}", tags=tags, **kw)


def _lookup(db, tag="skill-stock-tracker", **kw):
    con = sqlite3.connect(db)
    try:
        return sm.lookup(con, tag, **kw)
    finally:
        con.close()


def test_skill_tag_strips_plugin_prefix_and_slash():
    assert sm.skill_tag("stock-tracker") == "skill-stock-tracker"
    assert sm.skill_tag("anthropic-skills:pdf") == "skill-pdf"
    assert sm.skill_tag("/Commit") == "skill-commit"
    assert sm.skill_tag("") == ""


def test_exact_tag_match_not_substring(db):
    _add("a", "x, skill-stock-tracker")
    _add("b", "skill-stock-tracker-extra")
    _add("c", "unrelated")
    assert [m["name"] for m in _lookup(db)] == ["a"]


def test_cap_and_skip(db):
    for i in range(5):
        _add(f"m{i}", "skill-stock-tracker")
    assert len(_lookup(db)) == 3
    assert "m0" not in [m["name"] for m in _lookup(db, skip={"m0"}, cap=10)]


def test_superseded_excluded_and_conflicts_marked(db):
    _add("old", "skill-stock-tracker")
    _add("new", "skill-stock-tracker", links=[{"to": "old", "type": "supersedes"}])
    assert [m["name"] for m in _lookup(db)] == ["new"]
    _add("x", "skill-stock-tracker", links=[{"to": "new", "type": "contradicts"}])
    by = {m["name"]: m for m in _lookup(db)}
    assert by["x"]["conflicts_with"] == ["new"]


def test_no_tagged_memories_returns_none(db):
    with patch("langchain_learning.config.config") as cfg:
        cfg.memory_db = db
        with patch("src.encdb.open_db", lambda p, readonly=False: sqlite3.connect(p)):
            assert sm.inject_for_skill("s1", "stock-tracker") is None
    assert sm.last_skill_tag("s1") == "skill-stock-tracker"   # run still recorded


def test_inject_skips_prompt_injected_and_audits(db, tmp_path):
    _add("a", "skill-stock-tracker")
    _add("b", "skill-stock-tracker")
    sm.note_prompt_injected("s1", ["a"])
    audit = tmp_path / "audit.sqlite"
    from langchain_learning.nodes import _memory_audit as ma
    real = ma.record
    with patch("langchain_learning.config.config") as cfg, \
         patch("src.encdb.open_db", lambda p, readonly=False: sqlite3.connect(p)), \
         patch.object(ma, "record", lambda *a, **k: real(*a, path=audit, **k)), \
         patch("langchain_learning.nodes._memory_scoring.record_memory_hits"):
        cfg.memory_db = db
        out = sm.inject_for_skill("s1", "stock-tracker")
    text = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "### b" in text and "### a" not in text
    assert ma.recent(5, path=audit)[0]["injected"] == ["b"]


def test_nudge_only_after_skill_and_untagged(db):
    ids = ["mac memory add"]
    assert sm.tag_nudge("s1", ids, "mac memory add x") is None            # no skill ran
    sm.note_skill_run("s1", "skill-stock-tracker")
    assert "skill-stock-tracker" in sm.tag_nudge("s1", ids, "mac memory add x")["hookSpecificOutput"]["additionalContext"]
    assert sm.tag_nudge("s1", ids, "mac memory add x --tags skill-stock-tracker") is None
    assert sm.tag_nudge("s1", ["mac memory search"], "mac memory search q") is None
    assert sm.tag_nudge("s2", ids, "mac memory add x") is None            # other session


def test_readd_keeps_skill_tags_but_replaces_others(db):
    _add("m", "keep-me, skill-stock-tracker")
    _add("m", "fresh")
    tags = mem.handle_get("m")["tags"]
    assert "skill-stock-tracker" in tags and "fresh" in tags and "keep-me" not in tags


def test_readd_does_not_duplicate_skill_tag(db):
    _add("m", "skill-stock-tracker")
    _add("m", "skill-stock-tracker, other")
    assert mem.handle_get("m")["tags"].count("skill-stock-tracker") == 1


def test_batch_readd_keeps_skill_tags(db):
    _add("m", "skill-stock-tracker")
    mem.handle_add_batch([{"name": "m", "type": "feedback", "body": "b", "tags": "fresh"}])
    assert "skill-stock-tracker" in mem.handle_get("m")["tags"]


def test_dispatcher_routes_skill_and_memory_nudge(db):
    from hooks import dispatcher
    with patch.object(sm, "inject_for_skill", return_value={"x": 1}) as inj:
        out = dispatcher._handle_post_tool_use(
            {"tool_name": "Skill", "session_id": "s9", "cwd": "/w/r", "tool_input": {"skill": "stock-tracker"}})
    assert out == {"x": 1}
    inj.assert_called_once_with("s9", "stock-tracker", "/w/r")
    sm.note_skill_run("s9", "skill-stock-tracker")
    out = dispatcher._handle_post_tool_use(
        {"tool_name": "Bash", "session_id": "s9", "tool_input": {"command": "mac memory add foo --type feedback"}})
    assert "skill-stock-tracker" in out["hookSpecificOutput"]["additionalContext"]


# --- typed /name prompts and the only-repo limit (task:f4bbe2e8) ---

@pytest.fixture
def live(db, tmp_path):
    """Injection against the temp store; yields the audit rows' reader."""
    audit = tmp_path / "audit.sqlite"
    from langchain_learning.nodes import _memory_audit as ma
    real = ma.record
    with patch("langchain_learning.config.config") as cfg, \
         patch("src.encdb.open_db", lambda p, readonly=False: sqlite3.connect(p)), \
         patch.object(ma, "record", lambda *a, **k: real(*a, path=audit, **k)), \
         patch("langchain_learning.nodes._memory_scoring.record_memory_hits"):
        cfg.memory_db = db
        yield lambda: ma.recent(10, path=audit)


def test_typed_skill_prompt_injects_once_and_audits(live):
    _add("a", "skill-stock-tracker")
    assert "### a" in sm.inject_for_prompt("s1", "/stock-tracker bosch")
    assert sm.inject_for_skill("s1", "stock-tracker") is None      # same turn: not repeated
    assert [r["injected"] for r in live()] == [["a"]]
    assert sm.inject_for_prompt("s1", "go on") == ""               # next prompt resets the record
    assert sm.inject_for_skill("s1", "stock-tracker") is not None


def test_typed_plugin_name_matches_and_does_not_drive_the_nudge(live):
    _add("a", "skill-stock-tracker")
    assert "### a" in sm.inject_for_prompt("s1", "/stock-tracker:stock-tracker")
    assert sm.last_skill_tag("s1") == ""


@pytest.mark.parametrize("prompt", ["", "/", "/clear", "/Users/x/stock-tracker", "run /stock-tracker", "stock-tracker"])
def test_other_prompts_inject_nothing(live, prompt):
    _add("a", "skill-stock-tracker")
    assert sm.inject_for_prompt("s1", prompt) == ""
    assert live() == []


def test_typed_skill_skips_memories_already_in_the_prompt(live):
    _add("a", "skill-stock-tracker")
    assert sm.inject_for_prompt("s1", "/stock-tracker", already=["a"]) == ""


def test_only_repo_limits_by_cwd(db):
    _add("limited", "skill-stock-tracker, only-repo:cli-graph")
    _add("free", "skill-stock-tracker, repo-rate")
    names = lambda cwd: sorted(m["name"] for m in _lookup(db, cwd=cwd))
    assert names("/w/cli-graph") == names("/w/cli-graph/find_cli") == ["free", "limited"]
    assert names("/w/stock-tracker-mcp") == names("/w/cli-graph-old") == names("") == ["free"]


def test_dispatcher_adds_typed_skill_block_after_the_turn_state(live):
    from hooks import dispatcher
    _add("a", "skill-stock-tracker")
    out = dispatcher._handle_user_prompt_submit(
        {"prompt": "/stock-tracker bosch", "session_id": "s7", "cwd": "/w/r"})
    text = out["hookSpecificOutput"]["additionalContext"]
    assert text.index("## Turn state") < text.index("## Memories for skill-stock-tracker")
