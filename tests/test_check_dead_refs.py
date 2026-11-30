"""scripts/check_dead_refs.py: one planted dead reference per kind, and no writes (task:8756ff7d)."""
import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

from src.db.schema import MEMORIES_DDL

_spec = importlib.util.spec_from_file_location(
    "check_dead_refs", Path(__file__).resolve().parents[1] / "scripts" / "check_dead_refs.py")
c = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = c  # dataclass looks its module up here
_spec.loader.exec_module(c)


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "real dir").mkdir()
    (tmp_path / "real dir" / "a.txt").write_text("x")
    return tmp_path


def _known():
    return c.Known(
        slugs={"good-slug"}, notes={"a note"}, verbs={("memory", "search")},
        servers={"taskfw": {"tasks__get"}, "opaque": None}, scoped={"repo-only": ["/r"]},
    )


def _found(text, where="memory:m"):
    return {(f.section, f.kind, f.name) for f in c.check_text(text, where, _known())}


@pytest.mark.parametrize("text,expected", [
    ("see [[no-such-slug]]", ("dead", "link", "no-such-slug")),
    ("see [[Good_Slug]]", ("variant", "link", "Good_Slug")),
    ("read ~/nowhere/x.py:12 first", ("dead", "path", "~/nowhere/x.py")),
    ("read `~/no dir/b.txt` first", ("dead", "path", "~/no dir/b.txt")),
    ("`~/old.db` is legacy", ("unverified", "path", "~/old.db")),
    ("there is no ~/old.yaml any more", ("unverified", "path", "~/old.yaml")),
    ("run `mac safari open`", ("dead", "verb", "mac safari open")),
    ("run `mac safari *`", ("dead", "verb", "mac safari *")),
    ("```\nmac memory nope\n```", ("dead", "verb", "mac memory nope")),
    ("use mcp__gone__thing", ("dead", "mcp", "mcp__gone__")),
    ("use mcp__taskfw__tasks__nope", ("dead", "mcp", "mcp__taskfw__tasks__nope")),
    ("use mcp__opaque__x", ("unverified", "mcp", "mcp__opaque__x")),
    ("use mcp__claude-in-chrome__navigate", ("unverified", "mcp", "mcp__claude-in-chrome__navigate")),
    ("use mcp__repo-only__x", ("dead", "mcp", "mcp__repo-only__")),
])
def test_planted_reference_is_reported(text, expected):
    assert _found(text) == {expected}


@pytest.mark.parametrize("text", [
    "see [[good-slug]], [[A Note|alias]] and `[[inside-code]]`",
    "read ~/real dir/a.txt now",
    "read `~/real dir/a.txt --flag`",
    "glob ~/x/*.py, placeholder ~/x/<slug>.json, prefix ~/.claude/skills/market-intel-",
    "run `mac memory search foo` and `mac <area> <verb>`; the mac daemon or whatever",
    "use mcp__taskfw__tasks__get, mcp__taskfw__* and mcp__taskfw__tasks__*",
])
def test_live_or_undecidable_text_is_silent(text):
    assert _found(text) == set()


def test_repo_only_server_is_live_inside_its_repo():
    assert _found("mcp__repo-only__x", where="/r/CLAUDE.md") == set()


def test_unlistable_cli_is_unverified_not_dead():
    known = _known()
    known.verbs = None
    assert [f.section for f in c.check_verbs("`mac safari open`", "d", known)] == ["unverified"]


def test_scan_covers_columns_and_docs_and_writes_nothing(home):
    db = home / "m.sqlite"
    con = sqlite3.connect(db)
    con.execute(MEMORIES_DDL)
    con.execute("INSERT INTO memories (name, type, body, related, files) VALUES "
                "('m', 'project', '[[gone-body]]', 'm, gone-related', '~/gone-file.py, notes.py')")
    con.commit()
    con.close()
    doc = home / "CLAUDE.md"
    doc.write_text("[[gone-doc]]")
    def snapshot():
        return {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}

    before = snapshot()

    found = c.scan(db, [doc], c.Known(verbs=set()))

    assert {(f.kind, f.name) for f in found} == {
        ("link", "gone-body"), ("related", "gone-related"), ("path", "~/gone-file.py"), ("link", "gone-doc")}
    assert before == snapshot()


def test_report_lists_each_dead_name_once():
    out = c.render([c.Finding("dead", "path", "~/x", "memory:a"), c.Finding("dead", "path", "~/x", "memory:b")])
    assert "## dead: 1" in out and "memory:a, memory:b" in out


def test_intentional_entry_covers_only_its_listed_location(tmp_path):
    listed = tmp_path / "ok.tsv"
    listed.write_text("# comment\nverb\tmac a b\tmemory:m\twhy\n")
    found = [c.Finding("dead", "verb", "mac a b", w) for w in ("memory:m", "memory:m2")]
    marked = c.mark_intentional(found, c.load_intentional(listed))
    assert [f.section for f in marked] == ["intentional", "dead"]
