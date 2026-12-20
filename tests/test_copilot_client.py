"""Copilot payloads reach the gate under the key the server reads (task:894b0c66)."""
from __future__ import annotations

import argparse

from hooks.copilot_client import _build_tool_payload
from hooks.gates import GateContext, check


def _args(command: str) -> argparse.Namespace:
    return argparse.Namespace(session_id="copilot-test", tool_name="Bash", cwd="/tmp",
                              tool_args={"command": command})


def test_tool_payload_carries_tool_input_not_tool_args():
    payload = _build_tool_payload(_args("git commit -m x"), "PreToolUse")
    assert payload["tool_input"] == {"command": "git commit -m x"}
    assert "tool_args" not in payload


def test_copilot_commit_without_task_id_is_denied_by_the_gate():
    payload = _build_tool_payload(_args("git commit -m no-id"), "PreToolUse")
    deny, reason = check("Bash", GateContext(tool_name="Bash", tool_input=payload["tool_input"], prompt_id="p1"))
    assert deny
    assert "task:<id>" in reason
