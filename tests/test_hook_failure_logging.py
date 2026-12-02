"""Silent http-hook failures reach the 'server' log (the client fails open, so the server is the only witness)."""
import logging
from types import SimpleNamespace

from fastapi import HTTPException
from fastapi.testclient import TestClient

from hooks import server


def _client(monkeypatch, ticks):
    it = iter(ticks)
    monkeypatch.setattr(server, "time", SimpleNamespace(perf_counter=lambda: next(it)))
    return TestClient(server.app, raise_server_exceptions=False)


def test_slow_hook_logs_timeout_warning(monkeypatch, caplog):
    @server.app.get("/hook/_slow")
    async def _slow():
        return {}

    c = _client(monkeypatch, [0.0, 2.5])
    with caplog.at_level(logging.INFO, logger="server"):
        c.get("/hook/_slow")
    assert any(r.levelno == logging.WARNING and "HOOK TIMEOUT" in r.getMessage() for r in caplog.records)


def test_error_response_logs_warning(monkeypatch, caplog):
    @server.app.get("/hook/_bad")
    async def _bad():
        raise HTTPException(status_code=500, detail="x")

    c = _client(monkeypatch, [0.0, 0.01])
    with caplog.at_level(logging.INFO, logger="server"):
        c.get("/hook/_bad")
    assert any(r.levelno == logging.WARNING and "HOOK ERROR RESPONSE" in r.getMessage() for r in caplog.records)


def test_fast_ok_stays_info(monkeypatch, caplog):
    @server.app.get("/hook/_ok")
    async def _ok():
        return {}

    c = _client(monkeypatch, [0.0, 0.01])
    with caplog.at_level(logging.INFO, logger="server"):
        c.get("/hook/_ok")
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
