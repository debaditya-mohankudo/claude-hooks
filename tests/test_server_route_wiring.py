"""Every hook route hands the posted request body to its dispatcher handler.

a2140a7 bound the timings dict where _with_effects expects the body, so every handler
received the timings dict. Handlers are unit-tested by calling the dispatcher directly,
so the 785-test suite stayed green while live gates and audit rows silently stopped
(fixed in 7f576a9). This drives each route through the real ASGI stack with the handler
stubbed, and is not marked `integration`, so it runs in the default suite.
"""
import pytest
from fastapi.testclient import TestClient

import hooks.dispatcher as dispatcher
import hooks.server as server
import hooks.server_memory as server_memory
from hooks import commit_link, effects

ROUTES = [
    ("UserPromptSubmit", "_handle_user_prompt_submit"),
    ("PreToolUse", "_handle_pre_tool_use"),
    ("PostToolUse", "_handle_post_tool_use"),
    ("PostToolUseFailure", "_handle_post_tool_use_failure"),
    ("Stop", "_handle_stop"),
    ("Interrupt", "_handle_interrupt"),
    ("StopFailure", "_handle_stop_failure"),
    ("SessionStart", "_handle_session_start"),
    ("SessionEnd", "_handle_session_end"),
]


@pytest.mark.parametrize("event,handler", ROUTES)
def test_route_hands_the_posted_body_to_the_handler(monkeypatch, event, handler):
    seen = []
    monkeypatch.setattr(dispatcher, handler, lambda body: seen.append(body) or {})
    monkeypatch.setattr(effects, "run", lambda *a, **k: None)
    monkeypatch.setattr(commit_link, "link", lambda body: None)
    for name in ("record_prompt", "record_tool_from_hook", "record_task_from_hook", "record_session_end"):
        monkeypatch.setattr(server_memory, name, lambda *a, **k: None)

    posted = {"session_id": "wiring-probe", "tool_name": "Read", "tool_use_id": "t1", "marker": event}
    with TestClient(server.app) as c:
        r = c.post(f"/hook/{event}", json=posted)

    assert r.status_code == 200
    assert len(seen) == 1
    assert seen[0].get("marker") == event and seen[0].get("session_id") == "wiring-probe", (
        f"{event} handler got {seen[0]!r}, not the posted body")


def test_notification_route_runs_effects_with_the_posted_body(monkeypatch):
    seen = []
    monkeypatch.setattr(effects, "run", lambda event, body, env: seen.append((event, body)))
    with TestClient(server.app) as c:
        r = c.post("/hook/Notification", json={"session_id": "wiring-probe", "marker": "n"})
    assert r.status_code == 200
    assert seen and seen[0][0] == "Notification" and seen[0][1].get("marker") == "n"
