"""hooks/effects.py: the generic wrapper for the local work client.py used to do."""
import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).parent.parent
for _p in (str(_ROOT), str(_ROOT / "hooks")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from hooks import effects  # noqa: E402

H = {"x-hooks-local-effects": "1"}


def test_no_header_means_no_env():
    assert effects.session_env({"x-kitty-window-id": "3"}) is None


def test_empty_header_is_an_unset_var():
    env = effects.session_env({**H, "x-kitty-window-id": "3", "x-taskfw-task-id": ""})
    assert env == {"KITTY_WINDOW_ID": "3"}


def test_cwd_fallback_only_when_payload_has_none():
    env = {"CLAUDE_CWD": "/fallback"}
    assert effects.prepare({}, env)["cwd"] == "/fallback"
    assert effects.prepare({"cwd": "/real"}, env)["cwd"] == "/real"
    assert "cwd" not in effects.prepare({}, None)


def test_run_without_env_does_nothing(monkeypatch):
    calls = []
    monkeypatch.setattr(effects, "_effects", lambda: (type("E", (), {"update": lambda *a: calls.append(a)}),))
    effects.run("Stop", {}, None)
    assert calls == []


@pytest.mark.parametrize("event", ["UserPromptSubmit", "Stop", "SessionEnd", "Notification", "PostToolUse"])
def test_run_reaches_every_effect_with_the_session_env(event, monkeypatch):
    seen = []

    class Fake:
        @staticmethod
        def update(ev, payload, env):
            seen.append((ev, env))

    monkeypatch.setattr(effects, "_effects", lambda: (Fake, Fake))
    effects.run(event, {"x": 1}, {"KITTY_WINDOW_ID": "9"})
    assert seen == [(event, {"KITTY_WINDOW_ID": "9"})] * 2


def test_stop_writes_turn_and_last_response_from_session_env(tmp_path):
    turn, last = tmp_path / "turn.json", tmp_path / "last.md"
    env = {"CLAUDE_DASHBOARD_TURN": str(turn), "CLAUDE_LAST_RESPONSE": str(last),
           "CLAUDE_KITTY_STATUS": "0", "CLAUDE_DASHBOARD_PLAN": "0"}
    effects.run("UserPromptSubmit", {"prompt": "hi"}, env)
    assert json.loads(turn.read_text()) == {"prompt": "hi", "summary": ""}
    effects.run("Stop", {"last_assistant_message": "done"}, env)
    assert json.loads(turn.read_text())["summary"] == "done"
    assert last.read_text() == "done\n"
