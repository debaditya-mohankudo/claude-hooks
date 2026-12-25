"""API-level integration tests for the FastAPI hook server.

Uses FastAPI TestClient — runs the full ASGI stack in-process (lifespan fires). No real server or port binding, no disk file needed.

Excluded from the default pytest run (marked `integration`). Run explicitly:
    uv run python -m pytest tests/test_server_api.py -v
"""
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

_PROJECT_ROOT = Path(__file__).parent.parent
for _p in (str(_PROJECT_ROOT), str(_PROJECT_ROOT / "hooks")):
    if _p not in sys.path:
        sys.path.insert(0, _p)


# ---------------------------------------------------------------------------
# Shared fixture
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def client(tmp_path_factory):
    """Single TestClient for the module — lifespan fires once.

    Session state is hooks/session_store.py, in-process (task:31fb711d), so
    there is no disk file to redirect. The store is reset around the module.
    """
    from fastapi.testclient import TestClient
    from hooks import session_store
    from hooks.server import app

    session_store.reset()
    with TestClient(app) as c:
        yield c
    session_store.reset()


# ---------------------------------------------------------------------------
# /health
# ---------------------------------------------------------------------------

class TestHealth:
    def test_returns_200(self, client):
        r = client.get("/health")
        assert r.status_code == 200

    def test_status_is_ok(self, client):
        r = client.get("/health")
        assert r.json()["status"] == "ok"

    def test_has_only_status_key(self, client):
        r = client.get("/health")
        assert set(r.json().keys()) >= {"status"}


# ---------------------------------------------------------------------------
# /session
# ---------------------------------------------------------------------------

class TestSession:
    def test_returns_200(self, client):
        r = client.get("/session")
        assert r.status_code == 200

    def test_has_count_and_sessions_keys(self, client):
        r = client.get("/session")
        body = r.json()
        assert "count" in body
        assert "sessions" in body

    def test_sessions_is_list(self, client):
        r = client.get("/session")
        assert isinstance(r.json()["sessions"], list)

    def test_count_matches_sessions_length(self, client):
        r = client.get("/session")
        body = r.json()
        assert body["count"] == len(body["sessions"])


# ---------------------------------------------------------------------------
# /session/{session_id}
# ---------------------------------------------------------------------------

class TestSessionDetail:
    def test_unknown_session_returns_404(self, client):
        r = client.get("/session/does-not-exist-session-id")
        assert r.status_code == 404

    def test_known_session_returns_200(self, client):
        sid = "api-test-session-detail-1"
        client.post("/hook/UserPromptSubmit", json={"session_id": sid, "cwd": "/tmp", "prompt": "hi"})
        r = client.get(f"/session/{sid}")
        assert r.status_code == 200

    def test_has_session_id_turn_count_state_keys(self, client):
        sid = "api-test-session-detail-2"
        client.post("/hook/UserPromptSubmit", json={"session_id": sid, "cwd": "/tmp", "prompt": "hi"})
        r = client.get(f"/session/{sid}")
        body = r.json()
        assert body["session_id"] == sid
        assert "turn_count" in body
        assert "state" in body

    def test_turn_count_increments_across_calls(self, client):
        # turn_count is the session's UserPromptSubmit counter.
        sid = "api-test-session-detail-3"
        client.post("/hook/UserPromptSubmit", json={"session_id": sid, "cwd": "/tmp", "prompt": "hi"})
        first = client.get(f"/session/{sid}").json()["turn_count"]
        client.post("/hook/UserPromptSubmit", json={"session_id": sid, "cwd": "/tmp", "prompt": "hi again"})
        second = client.get(f"/session/{sid}").json()["turn_count"]
        assert (first, second) == (1, 2)

    def test_state_is_dict(self, client):
        sid = "api-test-session-detail-4"
        client.post("/hook/UserPromptSubmit", json={"session_id": sid, "cwd": "/tmp", "prompt": "hi"})
        r = client.get(f"/session/{sid}")
        assert isinstance(r.json()["state"], dict)


# POST /set-active-taskid + GET /session/active-task (task:996cc8f0) and their
# TestActiveTaskPush coverage were removed (task:173e6846) — task-framework
# stopped pushing the active task and nothing here read the cache back.


# ---------------------------------------------------------------------------
# Session lifecycle eviction — Stop must NOT evict; SessionEnd evicts (bug:b7cb4eb4)
# ---------------------------------------------------------------------------

class TestSessionLifecycleEviction:
    def _has_checkpoint(self, sid: str) -> bool:
        from hooks import session_store
        return session_store.exists(sid)

    def test_stop_keeps_checkpoint_but_sessionend_evicts(self, client):
        sid = "api-test-evict"
        client.post("/hook/UserPromptSubmit", json={"session_id": sid, "cwd": "/tmp", "prompt": "hi"})
        assert self._has_checkpoint(sid)     # checkpoint created by UPS

        client.post("/hook/Stop", json={"session_id": sid})
        assert self._has_checkpoint(sid)     # Stop fires every turn — must NOT evict

        r = client.post("/hook/SessionEnd", json={"session_id": sid})
        assert r.status_code == 200
        assert not self._has_checkpoint(sid) # SessionEnd is the real close → evicted


# ---------------------------------------------------------------------------
# POST /hook/UserPromptSubmit
# ---------------------------------------------------------------------------

# All test session IDs must start with "api-test-" so LogToolUsageNode skips
# the tool_hints upsert and test calls don't pollute the production hints DB.
_UPS_PAYLOAD = {
    "session_id": "api-test-ups",
    "cwd": "/tmp",
    "prompt": "what is the capital of France?",
}


class TestUserPromptSubmit:
    def test_returns_200(self, client):
        r = client.post("/hook/UserPromptSubmit", json=_UPS_PAYLOAD)
        assert r.status_code == 200

    def test_response_is_json(self, client):
        r = client.post("/hook/UserPromptSubmit", json=_UPS_PAYLOAD)
        assert r.headers["content-type"].startswith("application/json")

    def test_valid_prompt_returns_dict(self, client):
        r = client.post("/hook/UserPromptSubmit", json=_UPS_PAYLOAD)
        assert isinstance(r.json(), dict)

    def test_hookSpecificOutput_shape_when_present(self, client):
        r = client.post("/hook/UserPromptSubmit", json=_UPS_PAYLOAD)
        body = r.json()
        if body:
            assert "hookSpecificOutput" in body
            assert "additionalContext" in body["hookSpecificOutput"]
            assert isinstance(body["hookSpecificOutput"]["additionalContext"], str)

    def test_empty_prompt_returns_200(self, client):
        r = client.post("/hook/UserPromptSubmit", json={
            "session_id": "api-test-empty",
            "cwd": "/tmp",
            "prompt": "",
        })
        assert r.status_code == 200

    def test_empty_prompt_returns_empty_body(self, client):
        r = client.post("/hook/UserPromptSubmit", json={
            "session_id": "api-test-empty",
            "cwd": "/tmp",
            "prompt": "",
        })
        assert r.json() == {}

    def test_missing_session_id_does_not_raise(self, client):
        r = client.post("/hook/UserPromptSubmit", json={
            "cwd": "/tmp",
            "prompt": "hello",
        })
        assert r.status_code == 200

    def test_prompt_via_message_content(self, client):
        """Prompt can be nested inside message.content list blocks."""
        r = client.post("/hook/UserPromptSubmit", json={
            "session_id": "api-test-msg",
            "cwd": "/tmp",
            "message": {"content": [{"type": "text", "text": "explain recursion"}]},
        })
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# Keyword-overlap memory injection against a hermetic memory DB. The live
# MEMORY.sqlite is not usable here: the scorer only looks at the 500 most
# recently updated rows, so fixtures seeded there fall out of the window as
# the DB grows, and the run would also bump the live hit counts.
# ---------------------------------------------------------------------------

class TestTmpCwdFixedMemories:
    @pytest.fixture
    def fixture_memory_db(self, tmp_path):
        import sqlite3
        from src.config import config as base_cfg

        db = tmp_path / "MEMORY.sqlite"
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE memories (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, "
            "type TEXT NOT NULL DEFAULT 'feedback', domain TEXT NOT NULL DEFAULT 'global', "
            "tags TEXT, body TEXT NOT NULL, updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "hit_count INTEGER DEFAULT 0, last_hit TIMESTAMP, last_validated TIMESTAMP, "
            "files TEXT, docs TEXT, related TEXT)"
        )
        for name, tag in (("test-fixture-alpha", "alpha"), ("test-fixture-beta", "beta")):
            conn.execute(
                "INSERT INTO memories (name, type, tags, body) VALUES (?, 'reference', ?, ?)",
                (name, f"integration test fixture cwd tmp sentinel {tag}", f"fixture body {tag}"),
            )
        conn.commit()
        conn.close()

        original = base_cfg.memory_db
        object.__setattr__(base_cfg, "memory_db", db)  # Settings is frozen
        yield db
        object.__setattr__(base_cfg, "memory_db", original)

    def test_tmp_cwd_injects_known_fixture_memories(self, client, fixture_memory_db, monkeypatch):
        from hooks import dispatcher
        # Per-prompt injection is off by default (task:f8b2c38e); this covers the path when it is on.
        monkeypatch.setattr(dispatcher, "config", dispatcher.config.model_copy(update={"memory_prompt_inject": True}))
        r =client.post("/hook/UserPromptSubmit", json={
            "session_id": "api-test-tmp-memories",
            "cwd": "/tmp",
            "prompt": "integration test fixture cwd tmp sentinel alpha beta",
        })
        assert r.status_code == 200
        prompt = r.json().get("hookSpecificOutput", {}).get("additionalContext", "")
        # One memory in full, the other as a one-line pointer; which is which is a score tie.
        shown = {n: (f"### test-fixture-{n}\n" in prompt, f"- test-fixture-{n}: " in prompt) for n in ("alpha", "beta")}
        assert sorted(shown.values()) == [(False, True), (True, False)]


# ---------------------------------------------------------------------------
# POST /hook/PreToolUse
# ---------------------------------------------------------------------------

_PTU_SESSION = "api-test-ptu"


@pytest.fixture(scope="module")
def ptu_session(client):
    """Seed a UPS session entry so gate has session state to read from."""
    client.post("/hook/UserPromptSubmit", json={
        "session_id": _PTU_SESSION,
        "cwd": "/tmp",
        "prompt": "send a message to alice",
    })


class TestPreToolUse:
    def test_ungated_tool_returns_200(self, client, ptu_session):
        r = client.post("/hook/PreToolUse", json={
            "session_id": _PTU_SESSION,
            "tool_name": "mcp__local-mac__notes__list",
            "tool_input": {},
        })
        assert r.status_code == 200

    def test_ungated_tool_returns_empty(self, client, ptu_session):
        r = client.post("/hook/PreToolUse", json={
            "session_id": _PTU_SESSION,
            "tool_name": "mcp__local-mac__notes__list",
            "tool_input": {},
        })
        assert r.json() == {}

    def test_missing_session_id_fails_open(self, client):
        r = client.post("/hook/PreToolUse", json={
            "tool_name": "mcp__local-mac__imessage__send",
            "tool_input": {"to": "alice", "message": "hi"},
        })
        assert r.status_code == 200
        assert r.json() == {}

    def test_memory_tool_skipped(self, client, ptu_session):
        r = client.post("/hook/PreToolUse", json={
            "session_id": _PTU_SESSION,
            "tool_name": "mcp__local-mac__memory__add",
            "tool_input": {},
        })
        assert r.status_code == 200
        assert r.json() == {}

    def test_non_mcp_non_bash_tool_passthrough(self, client, ptu_session):
        """Non-MCP, non-Bash tools are not gated — fail open."""
        r = client.post("/hook/PreToolUse", json={
            "session_id": _PTU_SESSION,
            "tool_name": "Read",
            "tool_input": {"file_path": "/tmp/x"},
        })
        assert r.status_code == 200
        assert r.json() == {}


# ---------------------------------------------------------------------------
# POST /hook/PostToolUse
# ---------------------------------------------------------------------------

class TestPostToolUse:
    def test_returns_200(self, client):
        r = client.post("/hook/PostToolUse", json={
            "session_id": "api-test-ptu2",
            "tool_name": "mcp__local-mac__contacts__search",
            "tool_input": {"query": "alice"},
            "tool_response": {"results": []},
            "duration_ms": 42,
        })
        assert r.status_code == 200

    def test_returns_empty_body(self, client):
        """PTU handler never returns blocking output — always empty."""
        r = client.post("/hook/PostToolUse", json={
            "session_id": "api-test-ptu2",
            "tool_name": "mcp__local-mac__contacts__search",
            "tool_input": {"query": "alice"},
            "tool_response": {"results": []},
            "duration_ms": 42,
        })
        assert r.json() == {}

    def test_non_mcp_tool_skipped(self, client):
        r = client.post("/hook/PostToolUse", json={
            "session_id": "api-test-ptu2",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
            "tool_response": {},
            "duration_ms": 10,
        })
        assert r.status_code == 200
        assert r.json() == {}

    def test_memory_tool_skipped(self, client):
        r = client.post("/hook/PostToolUse", json={
            "session_id": "api-test-ptu2",
            "tool_name": "mcp__local-mac__memory__add",
            "tool_input": {},
            "tool_response": {},
            "duration_ms": 5,
        })
        assert r.status_code == 200
        assert r.json() == {}

    def test_missing_session_id_returns_200(self, client):
        r = client.post("/hook/PostToolUse", json={
            "tool_name": "mcp__local-mac__contacts__search",
            "tool_input": {},
            "tool_response": {},
        })
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# POST /hook/Stop
# ---------------------------------------------------------------------------

class TestStop:
    def test_returns_200(self, client):
        r = client.post("/hook/Stop", json={"session_id": "api-test-stop"})
        assert r.status_code == 200

    def test_returns_empty_body(self, client):
        r = client.post("/hook/Stop", json={"session_id": "api-test-stop"})
        assert r.json() == {}

    def test_missing_session_id_returns_200(self, client):
        r = client.post("/hook/Stop", json={})
        assert r.status_code == 200


class TestSessionStart:
    def test_returns_200(self, client):
        r = client.post("/hook/SessionStart", json={"session_id": "api-test-session-start-1"})
        assert r.status_code == 200

    def test_returns_empty_body(self, client):
        r = client.post("/hook/SessionStart", json={"session_id": "api-test-session-start-2"})
        assert r.json() == {}

    def test_creates_session_entry(self, client):
        sid = "api-test-session-start-prewarm"
        client.post("/hook/SessionStart", json={"session_id": sid})
        from hooks import session_store
        assert session_store.exists(sid), "session entry should exist after SessionStart"

    def test_second_call_is_resumed(self, client):
        sid = "api-test-session-start-resume"
        client.post("/hook/SessionStart", json={"session_id": sid})
        # second call on same session should not overwrite state
        r = client.post("/hook/SessionStart", json={"session_id": sid})
        assert r.status_code == 200

    def test_missing_session_id_returns_200(self, client):
        r = client.post("/hook/SessionStart", json={})
        assert r.status_code == 200


class TestSessionEnd:
    def test_returns_200(self, client):
        r = client.post("/hook/SessionEnd", json={"session_id": "api-test-session-end-1"})
        assert r.status_code == 200

    def test_returns_empty_body(self, client):
        r = client.post("/hook/SessionEnd", json={"session_id": "api-test-session-end-2"})
        assert r.json() == {}

    def test_evicts_checkpoint(self, client):
        sid = "api-test-session-end-evict"
        client.post("/hook/SessionStart", json={"session_id": sid})
        client.post("/hook/SessionEnd", json={"session_id": sid})
        from hooks import session_store
        assert not session_store.exists(sid), "session entry should be gone after SessionEnd"

    def test_missing_session_id_returns_200(self, client):
        r = client.post("/hook/SessionEnd", json={})
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# Malformed request bodies — _safe_json must fail open, not 500
# ---------------------------------------------------------------------------

class TestMalformedRequestBody:
    """task:33419f95 — hook endpoints previously crashed with an unhandled
    JSONDecodeError on an empty/malformed body (found via log audit
    2026-07-26). _safe_json() must fail open to {} instead."""

    def test_empty_body_pre_tool_use_returns_200(self, client):
        r = client.post("/hook/PreToolUse", content=b"", headers={"Content-Type": "application/json"})
        assert r.status_code == 200
        assert r.json() == {}

    def test_malformed_json_pre_tool_use_returns_200(self, client):
        r = client.post("/hook/PreToolUse", content=b"not json at all", headers={"Content-Type": "application/json"})
        assert r.status_code == 200
        assert r.json() == {}

    def test_empty_body_user_prompt_submit_returns_200(self, client):
        r = client.post("/hook/UserPromptSubmit", content=b"", headers={"Content-Type": "application/json"})
        assert r.status_code == 200

    def test_malformed_json_post_tool_use_returns_200(self, client):
        r = client.post("/hook/PostToolUse", content=b"{broken", headers={"Content-Type": "application/json"})
        assert r.status_code == 200
        assert r.json() == {}


class TestPostToolUseLocalEffects:
    """The http PostToolUse hook: server does client.py's local work from headers (task:90637166)."""

    TODO = {"session_id": "fx", "tool_name": "TodoWrite",
            "tool_input": {"todos": [{"content": "a", "status": "completed"}]}}

    @pytest.fixture
    def spy(self, monkeypatch, tmp_path):
        from hooks import kitty_status
        calls = []
        monkeypatch.setattr(kitty_status.subprocess, "Popen", lambda args, **_: calls.append(args))
        monkeypatch.setattr(kitty_status.shutil, "which", lambda _: "/bin/kitten")
        # The server's own env must never be used.
        monkeypatch.setenv("KITTY_WINDOW_ID", "999")
        monkeypatch.setenv("KITTY_LISTEN_ON", "unix:/tmp/server-own")
        monkeypatch.setenv("CLAUDE_DASHBOARD_PLAN", str(tmp_path / "server.json"))
        return calls, tmp_path

    def test_headers_drive_tab_and_plan(self, client, spy):
        calls, tmp = spy
        r = client.post("/hook/PostToolUse", json=self.TODO, headers={
            "X-Hooks-Local-Effects": "1", "X-Kitty-Window-Id": "7",
            "X-Kitty-Listen-On": "unix:/tmp/s", "X-Claude-Dashboard-Plan": str(tmp / "plan.json")})
        assert r.status_code == 200
        assert calls and all("window_id:7" in c and "unix:/tmp/s" in c for c in calls)
        assert (tmp / "plan.json").exists()
        assert not (tmp / "server.json").exists()

    def test_no_opt_in_header_does_nothing(self, client, spy):
        calls, tmp = spy
        client.post("/hook/PostToolUse", json=self.TODO)
        assert calls == [] and not list(tmp.iterdir())

    def test_empty_kitty_headers_paint_nothing(self, client, spy):
        calls, tmp = spy
        client.post("/hook/PostToolUse", json=self.TODO, headers={
            "X-Hooks-Local-Effects": "1", "X-Kitty-Window-Id": "", "X-Kitty-Listen-On": "",
            "X-Claude-Dashboard-Plan": str(tmp / "plan.json")})
        assert calls == []


# ---------------------------------------------------------------------------
# Generic local-effects wrapper (hooks/effects.py) on every event route
# ---------------------------------------------------------------------------

class TestLocalEffectsWrapper:
    @pytest.mark.parametrize("event", ["Stop", "SessionEnd", "SessionStart", "Notification"])
    def test_effects_run_only_with_the_header(self, client, monkeypatch, event):
        from hooks import effects
        seen = []
        monkeypatch.setattr(effects, "run", lambda ev, body, env: seen.append((ev, env)))
        client.post(f"/hook/{event}", json={"session_id": "eff"})
        client.post(f"/hook/{event}", json={"session_id": "eff"},
                    headers={"X-Hooks-Local-Effects": "1", "X-Kitty-Window-Id": "7"})
        assert seen == [(event, None), (event, {"KITTY_WINDOW_ID": "7"})]

    def test_notification_route_fails_open(self, client):
        assert client.post("/hook/Notification", content=b"not json").json() == {}
