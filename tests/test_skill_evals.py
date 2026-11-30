"""The parts of scripts/skill_evals.py that run without the API (task:e52cc33f)."""
import json
import subprocess

import pytest

from scripts import skill_evals as ev


def _stream(*events):
    return '\n'.join(json.dumps(e) for e in events)


def _tool(name, **inp):
    return {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'name': name, 'input': inp}]}}


RESULT = {'type': 'result', 'subtype': 'success', 'is_error': False, 'total_cost_usd': 0.1}


def test_the_configured_hook_command_never_lets_a_real_command_through(tmp_path):
    stubs = tmp_path / 'stubs.json'
    stubs.write_text(json.dumps([['mac memory add', "it's {ok}"]]))
    args = ev.argv('p', stubs, 'sonnet')
    settings = json.loads(args[args.index('--settings') + 1])
    command = settings['hooks']['PreToolUse'][0]['hooks'][0]['command']

    def reply(bash):
        done = subprocess.run(command, shell=True, check=True, capture_output=True, text=True,
                              input=json.dumps({'tool_input': {'command': bash}}))
        return json.loads(done.stdout)['hookSpecificOutput']

    stubbed = reply('touch real-file; mac memory add x')
    ran = subprocess.run(stubbed['updatedInput']['command'], shell=True, cwd=tmp_path,
                         capture_output=True, text=True)
    assert ran.stdout == "it's {ok}\n"
    assert not (tmp_path / 'real-file').exists()
    assert reply('rm -rf /')['permissionDecision'] == 'deny'


@pytest.mark.parametrize('events', [
    [{'type': 'system', 'subtype': 'hook_started', 'hook_event': 'UserPromptSubmit'}, RESULT],
    [_tool('Bash', command='a')],
    [{'type': 'result', 'subtype': 'error_max_budget_usd', 'is_error': True}],
])
def test_parse_reports_a_run_that_proves_nothing(events):
    assert ev.parse(_stream(*events))[3]


def test_check_passes_and_names_each_failure():
    case = {'must': ['search'], 'must_not': ['push'], 'order': [['search', r'add\b']]}
    assert ev.check(case, 's', ['s'], ['mac search x; mac add y']) == []
    assert len(ev.check(case, 's', [], ['mac add y', 'git push'])) == 4
