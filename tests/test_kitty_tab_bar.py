"""kitty/config/tab_bar.py's REC marker: reads the state cli-graph's `mac mic` writes.

kitty's own modules exist only inside kitty, so they are stubbed. Contract: REC shows only while the
recorder process is alive and its end time is not long past, and no state file can make it raise.
"""
import json
import os
import runpy
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

TAB_BAR = Path(__file__).parent.parent / "kitty" / "config" / "tab_bar.py"


@pytest.fixture
def bar(tmp_path, monkeypatch):
    for name in ("kitty", "kitty.boss", "kitty.fast_data_types", "kitty.tab_bar"):
        monkeypatch.setitem(sys.modules, name, MagicMock())
    ns = runpy.run_path(str(TAB_BAR))
    state = tmp_path / "mic.json"
    ns["rec_label"].__globals__["MIC_STATE"] = str(state)
    return SimpleNamespace(state=state, label=ns["rec_label"])


def _state(pid, started=-72, ends=30):
    now = time.time()
    return json.dumps({"pid": pid, "started": now + started, "ends": now + ends, "device": "default"})


def test_live_recorder_shows_elapsed_time(bar):
    bar.state.write_text(_state(os.getpid()))
    assert bar.label() == " ● REC 1:12 "


def test_no_marker_without_a_live_recorder(bar):
    assert bar.label() == ""
    dead = subprocess.Popen(["true"])
    dead.wait()
    for text in (_state(dead.pid), _state(os.getpid(), ends=-60), "{half", "{}", "[]"):
        bar.state.write_text(text)
        assert bar.label() == "", text
