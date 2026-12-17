"""live_claude_sessions bounds its ps call (task:7f8eb441).

subprocess.run(timeout=2) once cost a 9.7 s Stop because run() re-waits after the
kill. The Popen path must return [] within the limit and not wait on the child.
"""
import os
import signal
import subprocess
import time

from hooks import stop_effects


def _spawn_as(argv):
    real_popen = subprocess.Popen

    def fake(_ps_argv, **kwargs):
        return real_popen(argv, **kwargs)

    return fake


def test_hung_ps_returns_empty_within_limit(monkeypatch):
    spawned = []
    real_popen = subprocess.Popen

    def fake(_ps_argv, **kwargs):
        p = real_popen(["sleep", "30"], **kwargs)
        spawned.append(p)
        return p

    monkeypatch.setattr(stop_effects.subprocess, "Popen", fake)
    monkeypatch.setattr(stop_effects, "_PS_TIMEOUT_SECONDS", 0.3)
    t0 = time.perf_counter()
    try:
        assert stop_effects.live_claude_sessions() == []
        assert time.perf_counter() - t0 < 1.5
    finally:
        for p in spawned:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except Exception:
                p.kill()
            p.wait()


def test_ps_output_is_parsed(monkeypatch):
    monkeypatch.setattr(
        stop_effects.subprocess, "Popen",
        _spawn_as(["printf", "  11 01:02 /usr/bin/claude\n  12 00:05 /bin/zsh\n  13 3-01:00:00 claude\n"]),
    )
    assert stop_effects.live_claude_sessions() == [("11", "01:02"), ("13", "3-01:00:00")]
