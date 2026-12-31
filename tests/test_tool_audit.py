"""PreToolUse audit of every tool (task:d9935ce0)."""
import sqlite3

import pytest

from src.tools import bash_audit, tool_audit


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "ta.sqlite"
    monkeypatch.setattr(tool_audit, "default_db", lambda: path)
    monkeypatch.setattr(bash_audit, "default_db", lambda: tmp_path / "ba.sqlite")
    return path


def test_record_masks_and_truncates(db):
    import time
    t0 = time.monotonic()
    tool_audit.record("s1", "Write", {"file_path": "/a", "content": '{"api_key": "hunter2"} ' + "x" * 100_000},
                      "toolu_1", "/w")
    assert time.monotonic() - t0 < 0.5      # hook timeout is 2 s
    row = tool_audit.handle_find()["rows"][0]
    assert "hunter2" not in row["input_json"]
    assert len(row["input_json"]) < tool_audit.MAX_INPUT + 50
    assert "100" in row["input_json"] and "chars]" in row["input_json"]
    assert (row["tool"], row["tool_use_id"], row["cwd"]) == ("Write", "toolu_1", "/w")


def test_masks_command_style_secret(db):
    tool_audit.record("s1", "Bash", {"command": "API_TOKEN=hunter2 run"})
    assert "hunter2" not in tool_audit.handle_find()["rows"][0]["input_json"]


def test_skips_test_sessions_and_empty(db):
    assert tool_audit.record("pytest-1", "Read", {}) is None
    assert tool_audit.record("", "Read", {}) is None
    assert tool_audit.record("s1", "", {}) is None
    assert not db.exists()


def test_record_never_raises_on_missing_dir_or_lock(tmp_path):
    assert tool_audit.record("s1", "Read", {}, db=tmp_path / "missing" / "x.sqlite") is None
    path = tmp_path / "locked.sqlite"
    tool_audit.connect(path).close()
    holder = sqlite3.connect(path)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        conn_timeout = tool_audit.sqlite3.connect
        tool_audit.sqlite3.connect = lambda p, timeout=1: conn_timeout(p, timeout=0.05)
        assert tool_audit.record("s1", "Read", {}, db=path) is None
        tool_audit.mark_blocked(1, "x", db=path)
    finally:
        tool_audit.sqlite3.connect = conn_timeout
        holder.close()


def test_find_filters(db):
    tool_audit.record("sess-aaa", "Read", {"file_path": "/x/a_b.py"})
    rid = tool_audit.record("sess-bbb", "Edit", {"file_path": "/y"})
    tool_audit.mark_blocked(rid, "nope")
    assert tool_audit.handle_find(tool="Edit")["count"] == 1
    assert tool_audit.handle_find(blocked=True)["rows"][0]["reason"] == "nope"
    assert tool_audit.handle_find(search="a_b")["count"] == 1
    assert tool_audit.handle_find(search="a%b")["count"] == 0
    assert tool_audit.handle_find(session="sess-a")["count"] == 1
    assert "error" in tool_audit.handle_find(since="soon")


@pytest.mark.parametrize("tool", ["Read", "Grep", "WebSearch", "Edit", "mcp__srv__thing", "mcp__srv__memory__get"])
def test_dispatcher_records_every_tool(db, tool):
    from hooks import dispatcher
    dispatcher._handle_pre_tool_use({"tool_name": tool, "session_id": "real-1", "tool_use_id": "toolu_9",
                                     "cwd": "/w", "tool_input": {"k": "v"}})
    rows = tool_audit.handle_find()["rows"]
    assert [(r["tool"], r["tool_use_id"]) for r in rows] == [(tool, "toolu_9")]


def test_dispatcher_flags_denied_bash(db):
    from hooks import dispatcher
    dispatcher._handle_pre_tool_use({"tool_name": "Bash", "session_id": "real-1", "tool_use_id": "t1",
                                     "tool_input": {"command": "git commit -m nope"}})
    row = tool_audit.handle_find()["rows"][0]
    assert row["blocked"] == 1 and row["reason"]


def test_masks_json_shaped_secrets(db):
    tool_audit.record("s1", "mcp__x__call", {"api_key": "hunter2", "nested": {"password": "hunter2"},
                                              "body": '{"access_token": "hunter2"}', "path": "/ok"})
    text = tool_audit.handle_find()["rows"][0]["input_json"]
    assert "hunter2" not in text and "/ok" in text


def test_result_pairs_and_unpaired_query(db):
    tool_audit.record("s1", "Bash", {"command": "ls"}, "t1")
    tool_audit.record("s1", "Bash", {"command": "false"}, "t2")
    tool_audit.record("s1", "Read", {"file_path": "/x"}, "t3")
    tool_audit.mark_blocked(3, "denied", db)
    assert tool_audit.record_result("s1", "Bash", {"stdout": "a.txt", "interrupted": False}, "t1")
    ids = [r["tool_use_id"] for r in tool_audit.handle_find(unpaired=True)["rows"]]
    assert ids == ["t2"]            # t1 paired, t3 blocked by a gate
    conn = sqlite3.connect(db)
    sha, size, err = conn.execute(
        "SELECT output_sha256, output_bytes, is_error FROM tool_audit_result WHERE tool_use_id='t1'").fetchone()
    assert len(sha) == 64 and size > 0 and err is None


def test_result_stores_no_body_and_flags_error(db):
    tool_audit.record_result("s1", "Bash", {"stdout": "SECRETBODY", "is_error": True}, "t1")
    conn = sqlite3.connect(db)
    assert "SECRETBODY" not in " ".join(str(v) for row in conn.execute("SELECT * FROM tool_audit_result") for v in row)
    assert conn.execute("SELECT is_error FROM tool_audit_result").fetchone()[0] == 1


def test_result_without_tool_use_id_or_test_session_is_skipped(db):
    assert tool_audit.record_result("s1", "Bash", {}, "") is False
    assert tool_audit.record_result("pytest-1", "Bash", {}, "t1") is False
    assert not db.exists()


def test_result_never_raises_and_is_idempotent(db):
    class Bad:
        def __str__(self): raise RuntimeError("x")
    assert tool_audit.record_result("s1", "Bash", "plain string", "t1") is True
    assert tool_audit.record_result("s1", "Bash", "plain string", "t1") is False
    tool_audit.record_result("s1", "Bash", Bad(), "t2")      # must not raise
    assert tool_audit.record_result("s1", "Bash", {}, "t3", db="/nonexistent/dir/x.sqlite") is False


def test_failure_writes_is_error_row_and_leaves_unpaired(db):
    tool_audit.record("s1", "Read", {"file_path": "/nope"}, "t1")
    assert tool_audit.handle_find(unpaired=True)["rows"]
    assert tool_audit.record_failure("s1", "Read", "File does not exist: SECRETPATH", "t1")
    assert tool_audit.handle_find(unpaired=True)["rows"] == []
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT is_error FROM tool_audit_result WHERE tool_use_id='t1'").fetchone()[0] == 1
    assert "SECRETPATH" not in " ".join(str(v) for r in conn.execute("SELECT * FROM tool_audit_result") for v in r)


def test_failure_upgrades_a_null_row_but_keeps_other_flags(db):
    tool_audit.record_result("s1", "Bash", {"stdout": "x"}, "t1")           # is_error NULL
    tool_audit.record_result("s1", "Bash", {"is_error": False}, "t2")       # is_error 0
    assert tool_audit.record_failure("s1", "Bash", "boom", "t1") is True
    assert tool_audit.record_failure("s1", "Bash", "boom", "t2") is False
    assert tool_audit.record_failure("s1", "Bash", "boom", "t1") is False   # already 1
    conn = sqlite3.connect(db)
    flags = dict(conn.execute("SELECT tool_use_id, is_error FROM tool_audit_result"))
    assert flags == {"t1": 1, "t2": 0}


def test_failure_skips_missing_id_and_test_session_and_never_raises(db):
    assert tool_audit.record_failure("s1", "Bash", "e", "") is False
    assert tool_audit.record_failure("pytest-1", "Bash", "e", "t1") is False
    assert not db.exists()
    assert tool_audit.record_failure("s1", "Bash", "e", "t1", db="/nonexistent/dir/x.sqlite") is False


# --- gate / decision / permission_mode (task:5b7e94cb) ---

def _pre(tool, **kw):
    from hooks import dispatcher
    base = {"tool_name": tool, "session_id": "real-1", "tool_use_id": "t1", "tool_input": {}}
    return dispatcher._handle_pre_tool_use({**base, **kw})


def _row():
    return tool_audit.handle_find()["rows"][0]


def test_old_schema_db_migrates_and_still_records(db):
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE tool_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TIMESTAMP DEFAULT (datetime('now')), "
              "session_id TEXT, tool_use_id TEXT, tool TEXT, input_json TEXT, cwd TEXT, blocked INTEGER DEFAULT 0, reason TEXT)")
    c.execute("INSERT INTO tool_audit (session_id, tool) VALUES ('old', 'Read')")
    c.commit(); c.close()
    assert tool_audit.record("real-1", "Read", {}, permission_mode="auto") is not None
    rows = tool_audit.handle_find()["rows"]
    assert rows[0]["permission_mode"] == "auto" and rows[0]["decision"] == "none"
    assert rows[1]["decision"] == "none" and rows[1]["permission_mode"] == ""


def test_decision_per_path(db):
    _pre("Read", permission_mode="auto")
    assert (_row()["decision"], _row()["gate"], _row()["permission_mode"]) == ("none", "", "auto")
    _pre("Bash", tool_input={"command": "ls"})
    assert (_row()["decision"], _row()["gate"], _row()["blocked"]) == ("allow", "GitCommitGate", 0)
    _pre("Bash", tool_input={"command": "git commit -m nope"})
    assert (_row()["decision"], _row()["blocked"]) == ("deny", 1)


def test_missing_permission_mode_stored_empty(db):
    _pre("Read")
    assert _row()["permission_mode"] == ""


def test_raising_gate_is_error_not_none(db, monkeypatch):
    from hooks import dispatcher

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(dispatcher, "_gate_check", boom)
    with pytest.raises(RuntimeError):
        _pre("Bash", tool_input={"command": "ls"})
    assert _row()["decision"] == "error"


def test_websearch_cache_hit_marked_denied(db, monkeypatch):
    from src.tools import web_search_cache
    monkeypatch.setattr(web_search_cache, "cached_hit_output",
                        lambda *a, **k: {"permissionDecisionReason": "cached", "systemMessage": "m"})
    _pre("WebSearch", tool_input={"query": "q"})
    r = _row()
    assert (r["decision"], r["gate"], r["blocked"]) == ("deny", "web_search_cache", 1)


def test_unreviewed_filter(db):
    tool_audit.record("real-1", "Read", {}, permission_mode="auto")
    tool_audit.record("real-1", "Read", {}, permission_mode="dontAsk")
    rid = tool_audit.record("real-1", "Bash", {}, permission_mode="dontAsk")
    tool_audit.mark_decision(rid, "GitCommitGate", "allow")
    rows = tool_audit.handle_find(unreviewed=True)["rows"]
    assert [r["permission_mode"] for r in rows] == ["dontAsk"] and rows[0]["tool"] == "Read"
    assert tool_audit.handle_find(unreviewed=True, mode="auto")["count"] == 1


def test_server_route_hands_the_body_to_the_handler(db):
    """A swapped body/timings pair in hooks.server once gave every handler the timings dict."""
    from fastapi.testclient import TestClient
    import hooks.server as server
    with TestClient(server.app) as c:
        c.post("/hook/PreToolUse", json={"tool_name": "Read", "session_id": "real-1", "tool_use_id": "t9",
                                         "permission_mode": "auto", "tool_input": {}})
    r = _row()
    assert (r["tool"], r["permission_mode"]) == ("Read", "auto")


# --- audit_gaps (task:d1ec0221) -------------------------------------------------------------

import json as _json
from datetime import datetime, timezone


def _transcript(root, session, ids, sidechain=False, stamp=None):
    d = root / "proj"
    d.mkdir(parents=True, exist_ok=True)
    ts = stamp or datetime.now(timezone.utc).isoformat()
    lines = [_json.dumps({"type": "assistant", "timestamp": ts, "isSidechain": sidechain,
                          "message": {"content": [{"type": "tool_use", "id": i, "name": "Read"}]}}) for i in ids]
    (d / f"{session}.jsonl").write_text("\n".join(lines) + "\n")


def _day(report):
    return report["days"][0] if report["days"] else {}


def test_write_failure_is_counted_when_connect_raises(db, monkeypatch):
    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(tool_audit, "connect", boom)
    assert tool_audit.record("s1", "Read", {}, "toolu_1") is None
    assert tool_audit.record_result("s1", "Read", {}, "toolu_1") is False
    monkeypatch.undo()
    monkeypatch.setattr(tool_audit, "default_db", lambda: db)
    r = tool_audit.handle_gaps(projects_dir=str(db.parent / "none"), db=db)
    assert _day(r)["write_failures"] == 2
    line = (db.parent / tool_audit.FAILURE_LOG).read_text().splitlines()[0].split("\t")
    assert line[1:4] == ["record", "s1", "toolu_1"] and "locked" in line[4]


def test_write_failures_are_counted_under_the_local_day(db, monkeypatch):
    import time
    (db.parent / tool_audit.FAILURE_LOG).write_text(
        "2026-12-25 18:29:59\trecord\ts1\tt1\tlocked\n"      # 23:59 IST on the 25th
        "2026-12-25 18:30:00\trecord\ts1\tt2\tlocked\n"      # 00:00 IST on the 26th
        "not a stamp\n")
    try:
        with monkeypatch.context() as m:
            m.setenv("TZ", "Asia/Kolkata")
            time.tzset()
            def count(since):
                r = tool_audit.handle_gaps(since=since, projects_dir=str(db.parent / "none"), db=db)
                return {d["day"]: d["write_failures"] for d in r["days"]}
            assert count("2026-12-26") == {"2026-12-26": 1}
            assert count("2026-12-25") == {"2026-12-26": 1, "2026-12-25": 1}
    finally:
        time.tzset()


def test_unbounded_failure_note_never_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(tool_audit, "default_db", lambda: tmp_path / "missing_dir" / "x.sqlite")
    tool_audit._note_failure("record", RuntimeError("x"))     # unwritable location: swallowed


def test_unpaired_sessions_use_the_find_definition(db, tmp_path):
    for i in range(3):
        tool_audit.record("busy", "Read", {}, f"toolu_{i}")
    tool_audit.record("busy", "Read", {}, "toolu_ok")
    tool_audit.record_result("busy", "Read", {}, "toolu_ok")
    tool_audit.record("calm", "Read", {}, "toolu_c")
    r = tool_audit.handle_gaps(min_unpaired=3, projects_dir=str(tmp_path / "none"), db=db)
    d = _day(r)
    assert d["unpaired"] == 4 == tool_audit.handle_find(unpaired=True)["count"]
    assert d["unpaired_sessions"] == {"busy": 3}


def test_missing_calls_are_transcript_ids_without_a_pre_row(db, tmp_path):
    tool_audit.record("s1", "Read", {}, "toolu_seen")
    _transcript(tmp_path / "p", "s1", ["toolu_seen", "toolu_lost1", "toolu_lost2"])
    d = _day(tool_audit.handle_gaps(projects_dir=str(tmp_path / "p"), db=db))
    assert d["missing"] == 2 and d["missing_sessions"] == {"s1": 2}


def test_gaps_ignore_test_sessions_and_sidechains(db, tmp_path):
    root = tmp_path / "p"
    _transcript(root, "pytest-abc", ["toolu_t"])
    _transcript(root, "real", ["toolu_side"], sidechain=True)
    r = tool_audit.handle_gaps(projects_dir=str(root), db=db)
    assert all(d["missing"] == 0 for d in r["days"])


def test_gaps_reject_a_bad_date(db):
    assert "error" in tool_audit.handle_gaps(since="yesterday", db=db)


def test_calls_before_the_first_audit_row_are_not_gaps(db, tmp_path):
    tool_audit.record("s1", "Read", {}, "toolu_first")
    _transcript(tmp_path / "p", "s1", ["toolu_old"], stamp="2020-01-01T00:00:00+00:00")
    r = tool_audit.handle_gaps(since="2020-01-01", projects_dir=str(tmp_path / "p"), db=db)
    assert all(d["missing"] == 0 for d in r["days"])


# ── Interrupt / StopFailure (task:09bba222) ───────────────────────────────────

def _turn_rows(path):
    import sqlite3
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT event, reason, tool_use_id, payload_keys FROM turn_event ORDER BY id").fetchall()
    finally:
        c.close()


def test_interrupt_and_stop_failure_write_one_row_each(tmp_path):
    path = tmp_path / "t.sqlite"
    assert tool_audit.record_turn_event("Interrupt", {"session_id": "s1", "reason": "stop"}, db=path)
    assert tool_audit.record_turn_event("StopFailure", {"session_id": "s1", "error_type": "rate_limit",
                                                         "last_assistant_message": "SECRET BODY"}, db=path)
    rows = _turn_rows(path)
    assert [r[:2] for r in rows] == [("Interrupt", "stop"), ("StopFailure", "rate_limit")]
    assert "SECRET BODY" not in str(rows)           # key names only, never bodies
    assert "last_assistant_message" in rows[1][3]


def test_turn_event_ignores_other_events_tests_and_garbage(tmp_path):
    path = tmp_path / "t.sqlite"
    assert not tool_audit.record_turn_event("Stop", {"session_id": "s1"}, db=path)
    assert not tool_audit.record_turn_event("Interrupt", {"session_id": "test-x"}, db=path)
    assert not tool_audit.record_turn_event("Interrupt", {}, db=path)
    assert not tool_audit.record_turn_event("Interrupt", None, db=path)


def test_turn_event_fails_open_when_the_db_is_unreachable(tmp_path):
    assert tool_audit.record_turn_event(
        "Interrupt", {"session_id": "s1"}, db=tmp_path / "missing" / "x.sqlite") is False


def test_handlers_return_nothing_so_they_cannot_block(monkeypatch):
    import hooks.dispatcher as d
    seen = []
    monkeypatch.setattr(tool_audit, "record_turn_event", lambda ev, body, db=None: seen.append(ev))
    assert d._handle_interrupt({"session_id": "s1"}) is None
    assert d._handle_stop_failure({"session_id": "s1"}) is None
    assert seen == ["Interrupt", "StopFailure"]
    assert {"Interrupt", "StopFailure"} <= set(d._HANDLERS)


def test_settings_registers_both_events():
    import json
    from pathlib import Path
    hooks = json.loads((Path.home() / ".claude" / "settings.json").read_text())["hooks"]
    for ev in ("Interrupt", "StopFailure"):
        urls = [h.get("url", "") for g in hooks.get(ev, []) for h in g["hooks"]]
        assert any(u.endswith(f"/hook/{ev}") for u in urls), f"{ev} not registered in settings.json"


# --- warnings about missed calls (task:03557abd) ---------------------------------------------

@pytest.fixture
def fresh_warnings(monkeypatch):
    monkeypatch.setattr(tool_audit, "_last_warned", {})
    monkeypatch.setattr(tool_audit, "_last_gap_warning", "")


def _write_calls(root, session, calls, entrypoint="cli"):
    """calls: (tool_use_id, tool_result content or None)."""
    d = root / "proj"
    d.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).isoformat()
    lines = []
    for tid, result in calls:
        lines.append({"type": "assistant", "timestamp": ts, "entrypoint": entrypoint,
                      "message": {"content": [{"type": "tool_use", "id": tid, "name": "Read"}]}})
        if result is not None:
            lines.append({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": tid, "is_error": True, "content": result}]}})
    (d / f"{session}.jsonl").write_text("\n".join(map(_json.dumps, lines)) + "\n")


def test_calls_that_never_ran_are_not_missing(db, tmp_path):
    tool_audit.record("s1", "Read", {}, "seen")
    _write_calls(tmp_path / "p", "s1", [
        ("bad_name", "<tool_use_error>Error: No such tool available: bash.</tool_use_error>"),
        ("rejected", [{"type": "text", "text": "The user doesn't want to proceed with this tool use."}]),
        ("ran_and_failed", "Exit code 1")])
    d = _day(tool_audit.handle_gaps(projects_dir=str(tmp_path / "p"), db=db))
    assert (d["never_ran"], d["missing"]) == (2, 1)


def test_a_client_without_our_hooks_is_unhooked_not_missing(db, tmp_path):
    tool_audit.record("hooked", "Read", {}, "seen")
    _write_calls(tmp_path / "p", "oc", [("a", None)], entrypoint="opencode")
    _write_calls(tmp_path / "p", "hooked", [("b", None)], entrypoint="sdk-cli")   # hooks loaded: a real miss
    _write_calls(tmp_path / "p", "down", [("c", None)])                           # CLI, server down throughout
    d = _day(tool_audit.handle_gaps(projects_dir=str(tmp_path / "p"), db=db))
    assert d["unhooked"] == 1 and d["missing_sessions"] == {"hooked": 1, "down": 1}


def test_gap_warning_speaks_once_per_total(db, tmp_path, fresh_warnings):
    root = tmp_path / "p"
    tool_audit.record("s1", "Read", {}, "seen")
    assert tool_audit.gap_warning(str(root), db) == ""
    _write_calls(root, "s1", [("lost", None)])
    assert "1 tool call(s)" in tool_audit.gap_warning(str(root), db)
    assert tool_audit.gap_warning(str(root), db) == ""
    _write_calls(root, "s1", [("lost", None), ("lost2", None)])
    assert "2 tool call(s)" in tool_audit.gap_warning(str(root), db)


@pytest.mark.parametrize("event", ["PostToolUse", "PostToolUseFailure"])
def test_post_without_a_pre_row_warns_through_the_server(db, fresh_warnings, event):
    from fastapi.testclient import TestClient
    import hooks.server as server
    def body(tid):
        return {"tool_name": "Read", "session_id": "real-w", "tool_use_id": tid, "tool_input": {}}
    with TestClient(server.app) as c:
        c.post("/hook/PreToolUse", json=body("ok"))
        assert "systemMessage" not in c.post(f"/hook/{event}", json=body("ok")).json()
        assert "without its PreToolUse check" in c.post(f"/hook/{event}", json=body("lost")).json()["systemMessage"]
        assert "systemMessage" not in c.post(f"/hook/{event}", json=body("lost2")).json()     # rate limited


def test_missed_pre_warning_is_silent_when_the_db_fails(db, fresh_warnings, monkeypatch):
    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(tool_audit, "connect", boom)
    assert tool_audit.missed_pre_warning("s1", "Read", "t1") == ""


def test_session_start_route_returns_the_gap_warning(db, monkeypatch):
    from fastapi.testclient import TestClient
    import hooks.server as server
    from src.tools import file_hash
    monkeypatch.setattr(file_hash, "snapshot", lambda *a, **k: {})
    monkeypatch.setattr(tool_audit, "gap_warning", lambda *a, **k: "gap!")
    with TestClient(server.app) as c:
        assert c.post("/hook/SessionStart", json={"session_id": "real-s"}).json() == {"systemMessage": "gap!"}
