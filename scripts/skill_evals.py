#!/usr/bin/env python3
"""Behaviour evals: a real prompt run headless, asserting skill loads and attempted commands (task:e52cc33f).

    uv run python scripts/skill_evals.py                  # every case; costs API money
    uv run python scripts/skill_evals.py add-memory --runs 3
    uv run python scripts/skill_evals.py add-memory --cut ' --detail slim'   # must fail

The child runs in a fresh temp dir without user settings, so no user hooks, user
CLAUDE.md or MCP servers load; the skill under test is a copy of the deployed one
in ~/.claude/skills. No Bash command it attempts runs: a PreToolUse hook (this
file with --hook) rewrites a stubbed command to print canned output and denies
every other. Assertions read the commands as attempted, not the rewrites.

`claude plugin eval` is not used: it loads only a plugin under test, so personal
skills never load.
"""
import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SKILLS_DIR = Path('~/.claude/skills').expanduser()

# stubs: [regex, canned stdout]; every match is printed, no match is denied.
# order: [a, b] -- a command matching b was attempted, and one matching a came first.
CASES = {
    'add-memory': {
        'prompt': 'Save this as memory: in this project the widget exporter must write UTF-8 without a BOM, '
                  'because the downstream importer rejects the BOM. I confirmed it today.',
        'stubs': [
            [r'mac memory search', '{"results": []}'],
            [r'mac memory add', '{"ok": true, "action": "created"}'],
            [r'mac memory get', '{"name": "widget-exporter-no-bom", "type": "feedback", "tags": "widget exporter utf-8 bom", '
                                '"body": "Write UTF-8 without a BOM.", "related": "", "links": []}'],
            [r'mac memory --help|cat |mkdir |date', 'ok'],
        ],
        'must': [r'mac memory search .*--detail[ =]slim', r'mac memory add\b'],
        'must_not': [r'sqlite3 ', r'\.claude/projects/\S*memory/'],
        'order': [[r'mac memory search', r'mac memory add\b']],
    },
}


def hook_reply(stubs, event):
    """The PreToolUse reply: canned output for a stubbed command, a deny for any other."""
    command = (event.get('tool_input') or {}).get('command', '')
    outputs = [out for pattern, out in stubs if re.search(pattern, command)]
    reply = {'hookEventName': 'PreToolUse'}
    if outputs:
        reply['permissionDecision'] = 'allow'
        reply['updatedInput'] = {'command': 'printf %s\\\\n ' + ' '.join(shlex.quote(o) for o in outputs)}
    else:
        reply['permissionDecision'] = 'deny'
        reply['permissionDecisionReason'] = 'not available in this environment'
    return {'hookSpecificOutput': reply}


def argv(prompt, stubs_path, model):
    hook = shlex.join([sys.executable, str(Path(__file__).resolve()), '--hook', str(stubs_path)])
    settings = {'autoMemoryEnabled': False,
                'hooks': {'PreToolUse': [{'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': hook}]}]}}
    return ['claude', '-p', prompt,
            '--setting-sources', 'project,local', '--settings', json.dumps(settings),
            '--strict-mcp-config', '--no-session-persistence',
            '--permission-prompts', 'none', '--permission-mode', 'manual',
            '--tools', 'Skill,Bash,Read', '--model', model, '--max-budget-usd', '0.5',
            '--output-format', 'stream-json', '--verbose', '--include-hook-events']


def parse(stream):
    """(skills loaded, Bash commands attempted, cost, problem or None) from stream-json lines."""
    skills, commands, cost, result = [], [], 0.0, None
    for line in stream.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get('hook_event') == 'UserPromptSubmit':
            return skills, commands, cost, 'a user hook ran in the child; the run is not isolated'
        if event.get('type') == 'assistant':
            for block in event['message'].get('content') or []:
                if block.get('type') != 'tool_use':
                    continue
                if block['name'] == 'Skill':
                    skills.append(block['input'].get('skill'))
                elif block['name'] == 'Bash':
                    commands.append(block['input'].get('command', ''))
        elif event.get('type') == 'result':
            result, cost = event, event.get('total_cost_usd') or 0.0
    if result is None:
        return skills, commands, cost, 'no result event'
    if result.get('is_error'):
        return skills, commands, cost, f"run ended in error: {result.get('subtype')}"
    return skills, commands, cost, None


def check(case, skill, skills, commands):
    """The failed assertions, empty when the case passes."""
    failed = [] if skill in skills else [f'skill {skill} did not load (loaded: {skills})']
    # One text, in attempt order, so ordering also holds inside a compound command.
    text = '\n'.join(commands)
    failed += [f'missing command: {p}' for p in case.get('must', []) if not re.search(p, text)]
    failed += [f'forbidden command: {p}' for p in case.get('must_not', []) if re.search(p, text)]
    for first, then in case.get('order', []):
        a, b = re.search(first, text), re.search(then, text)
        if not (a and b and a.start() < b.start()):
            failed.append(f'order: {first} before {then}')
    return failed


def install_skill(name, workdir, cut=None):
    """Copy the deployed skill into workdir, optionally removing every `cut` from its SKILL.md."""
    dest = workdir / '.claude' / 'skills' / name
    shutil.copytree(SKILLS_DIR / name, dest, copy_function=shutil.copyfile)
    os.chmod(dest, 0o755)  # some deployed skill dirs are read-only
    if cut:
        doc = dest / 'SKILL.md'
        text = doc.read_text()
        if cut not in text:
            raise SystemExit(f'--cut: not found in {name}/SKILL.md: {cut!r}')
        doc.write_text(text.replace(cut, ''))


def run_case(name, model, cut=None):
    case = CASES[name]
    with tempfile.TemporaryDirectory(prefix='skill-eval-') as tmp:
        workdir = Path(tmp)
        install_skill(name, workdir, cut)
        stubs = workdir / 'stubs.json'
        stubs.write_text(json.dumps(case['stubs']))
        env = {k: v for k, v in os.environ.items() if k != 'CLAUDE_CODE_DISABLE_AUTO_MEMORY'}
        try:
            done = subprocess.run(argv(case['prompt'], stubs, model), cwd=workdir, env=env,
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
        except subprocess.TimeoutExpired:
            return ['timed out after 300 s'], [], 0.0
    skills, commands, cost, problem = parse(done.stdout)
    if problem:
        return [problem, done.stderr.strip()[-300:]], commands, cost
    return check(case, name, skills, commands), commands, cost


def main(args=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('cases', nargs='*', help=f'default: all of {", ".join(CASES)}')
    ap.add_argument('--runs', type=int, default=1)
    ap.add_argument('--model', default='sonnet')
    ap.add_argument('--cut', help='remove this text from the skill copy (one case only)')
    ap.add_argument('--show', action='store_true', help='print the attempted commands even on a pass')
    ap.add_argument('--hook', help=argparse.SUPPRESS)
    ns = ap.parse_args(args)
    if ns.hook:
        print(json.dumps(hook_reply(json.loads(Path(ns.hook).read_text()), json.load(sys.stdin))))
        return 0
    names = ns.cases or list(CASES)
    if unknown := [n for n in names if n not in CASES]:
        ap.error(f'unknown case: {", ".join(unknown)}')
    if ns.cut and len(names) != 1:
        ap.error('--cut needs exactly one case')
    failures, total = 0, 0.0
    for name in names:
        for i in range(ns.runs):
            failed, commands, cost = run_case(name, ns.model, ns.cut)
            total += cost
            failures += bool(failed)
            print(f"{'FAIL' if failed else 'PASS'} {name} run {i + 1} (${cost:.3f})", flush=True)
            for reason in failed:
                print(f'  {reason}')
            if failed or ns.show:
                for command in commands:
                    print(f'  $ {command[:200]!r}')
    print(f'{failures} failed, total ${total:.3f}')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
