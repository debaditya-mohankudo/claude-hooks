"""scripts/friction_report.py: what it counts and what it refuses to credit (task:22b903da)."""
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "friction_report", Path(__file__).resolve().parents[1] / "scripts" / "friction_report.py")
f = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(f)

UNTIL = datetime(2026, 1, 20, tzinfo=timezone.utc)
SINCE = UNTIL - timedelta(days=7)


def _use(uid, command, day=15):
    return {"type": "assistant", "timestamp": f"2026-01-{day:02d}T00:00:00.000Z",
            "message": {"content": [{"type": "tool_use", "id": uid, "name": "Bash", "input": {"command": command}}]}}


def _result(uid, text="ok", error=False, **extra):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": uid, "content": text, "is_error": error}]}, **extra}


def _write(path, *events):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    return str(path)


def _summary(tmp_path, *events):
    return f.summarise(f.read_calls([_write(tmp_path / "s.jsonl", *events)]), SINCE, UNTIL)


@pytest.mark.parametrize("command,key", [
    ("mac memory search foo", "mac memory search"),
    ("cd /x && mac calendar list_events --days 7", "mac calendar list_events"),
    ("mac memory get slug 2>&1", "mac memory get"),
    ("git -C /r log --oneline", "git log"),
    ("mac vault read 'a | b; c'", "mac vault read"),
    ("mac memory search foo | head", f.COMPOUND),
    ("mac a b && mac c d", f.COMPOUND),
    ("ls; pwd", f.COMPOUND),
    ("echo $(date)", f.COMPOUND),
    ("cat <<'EOF'\nx\nEOF", f.COMPOUND),
    ("mac a b > out.txt", f.COMPOUND),
])
def test_command_key(command, key):
    assert f.command_key(command) == key


def test_call_copied_into_a_forked_transcript_counts_once(tmp_path):
    events = (_use("a", "ls /nope"), _result("a", "Exit code 1\nls: /nope: No such file or directory", True))
    paths = [_write(tmp_path / "one.jsonl", *events), _write(tmp_path / "two.jsonl", *events)]
    s = f.summarise(f.read_calls(paths), SINCE, UNTIL)
    assert s["calls"] == 1
    assert s["causes"] == {"missing file or directory": {"Bash": 1}}


def test_causes_and_cache_answers(tmp_path):
    s = _summary(
        tmp_path,
        _use("a", "x"), _result("a", "NOT AN ERROR AND NOT A REFUSAL", True),
        _use("b", "x"), _result("b", "something odd", True, toolDenialKind="user-rejected"),
        _use("c", "x"), _result("c", "Exit code 1\nsome listing", True),
    )
    assert set(s["causes"]) == {f.NOT_FRICTION, "refused: user-rejected", "exit non-zero, no recognised error"}
    assert "## Failed and refused calls: 2" in f.render(s)


def test_compound_output_is_credited_to_no_command(tmp_path):
    s = _summary(
        tmp_path,
        _use("a", "mac memory search x; mac memory get y"), _result("a", "z" * 100),
        _use("b", "mac memory get y"), _result("b", "zz"),
        _use("c", "mac memory get q"), _result("c", "zz"),
    )
    assert s["commands"][f.COMPOUND]["chars"] == 100
    assert s["commands"]["mac memory get"] == {"calls": 2, "chars": 4, "repeats": 1}
    assert "mac memory search" not in s["commands"]
    assert s["in_compound"] == {"mac memory search": 1, "mac memory get": 1}


def test_second_run_shows_the_change_and_includes_subagents(tmp_path):
    projects, out = tmp_path / "projects", tmp_path / "out"
    _write(projects / "p" / "s" / "subagents" / "agent.jsonl",
           _use("a", "x", day=10), _result("a", "command not found", True),
           _use("b", "x", day=15), _result("b", "command not found", True),
           _use("c", "x", day=16), _result("c", "command not found", True))
    first = f.run(str(projects), str(out), SINCE - timedelta(days=7), SINCE)
    second = f.run(str(projects), str(out), SINCE, UNTIL)
    assert "No earlier run" in first
    assert "| command not found | 2 | +1 | Bash 2 |" in second
    assert "2 of them from subagents" in second
    assert "not like for like" not in second
    assert (out / "report.md").read_text() == second


def test_no_save_writes_nothing(tmp_path):
    f.run(str(tmp_path), str(tmp_path / "out"), SINCE, UNTIL, save=False)
    assert not (tmp_path / "out").exists()


def test_a_midweek_run_does_not_displace_last_weeks(tmp_path):
    out = str(tmp_path / "out")
    for until in (SINCE, UNTIL - timedelta(days=2)):
        f.run(str(tmp_path), out, until - timedelta(days=7), until)
    assert f.previous_snapshot(out, SINCE, UNTIL)["until"] == SINCE.isoformat()
