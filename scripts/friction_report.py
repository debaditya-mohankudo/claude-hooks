#!/usr/bin/env python3
"""Friction report from Claude Code transcripts (task:22b903da).

Failed and refused tool calls grouped by cause, the change against the previous
run, and what each Bash command costs in output.

Contract:
- Reads every transcript under ~/.claude/projects, subagent files included.
- A call is counted once by tool_use id: resumed and forked sessions copy
  earlier lines into new files.
- WebSearch answers served by the cache hook arrive flagged as errors; they are
  listed apart and are not friction.
- Only calls flagged is_error are failures. A command that fails inside a
  compound command which still exits 0 is not seen.
- Output is credited to a command only when the Bash call ran that command
  alone; anything chained or piped goes to "(compound)". For those the report
  only counts how many compound calls name each mac command.
- A repeat is the next call in the same transcript running the same command.
- Each run saves a snapshot under --out and is compared with the newest earlier
  one that ends before its window, or failing that the newest earlier one. --no-save reads and writes nothing under --out except the comparison.
"""
import argparse
import collections
import glob
import json
import os
import re
import shlex
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hooks.core.mac_command import parse_bash  # noqa: E402

PROJECTS = '~/.claude/projects'
OUT = '~/.claude/friction'
NOT_FRICTION = 'cache answered (not friction)'
COMPOUND = '(compound)'
SUBCOMMANDS = {'git': 1, 'mac': 2, 'gh': 2, 'uv': 1, 'launchctl': 1, 'claude': 1}

# First match wins. Matched against the whole error text.
CAUSES = [
    (NOT_FRICTION, r'CACHED WebSearch result|NOT AN ERROR AND NOT A REFUSAL'),
    ('refused: user rejected', r"user doesn't want to proceed"),
    ('refused: auto mode gave no verdict', r'classifier gave no verdict|not a judgement against'),
    ('refused: auto mode blocked', r'denied by the Claude Code auto mode'),
    ('artifact: identical content resent', r'identical content already refused'),
    ('artifact: live version not read', r"hadn't viewed the live version"),
    ('gate: commit without task id', r'git commit is missing a task:'),
    ('gate: other hook denial', r'PreToolUse:\S+ hook error'),
    ('invalid tool arguments', r'validation errors? for|InputValidationError'),
    ('foreground sleep blocked', r'Blocked: sleep'),
    ('edit: file not read or changed', r'has not been read yet|modified since read'),
    ('edit: old_string not matched', r'String to replace not found|matches of the string to replace'),
    ('internal: result missing', r'Tool result missing'),
    ('zsh: unmatched glob', r'no matches found'),
    ('zsh: = expansion', r'\(eval\):\d+: \S* ?not found'),
    ('command not found', r'command not found'),
    ('mac: unknown area or verb', r'"code": "unknown_|invalid choice'),
    ('mac: refused', r'"code": "refused"'),
    ('mac: tool error', r'"code": "'),
    ('python: missing module', r'ModuleNotFoundError'),
    ('python: wrong data shape', r'\b(KeyError|AttributeError|TypeError|IndexError|JSONDecodeError)\b'),
    ('python: other exception', r'Traceback \(most recent call last\)'),
    ('missing file or directory', r'No such file or directory|File does not exist|does not exist\.|not a git repository'),
    ('bad command options', r'illegal option|invalid option|unrecognized (option|arguments)|illegal \w+ count|^usage:'),
    ('timeout', r'timed out|Timeout'),
    ('tests failed', r'\d+ failed'),
    ('safari or applescript', r'execution error'),
    ('exit non-zero, no message', r'\AExit code \d+\s*\Z'),
    ('exit non-zero, no recognised error', r'\AExit code \d+'),
]


def _time(text):
    t = datetime.fromisoformat(text)
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def cause(text, denial_kind=None):
    for name, pattern in CAUSES:
        if re.search(pattern, text, re.M):
            return name
    return f'refused: {denial_kind}' if denial_kind else 'other'


def command_key(command):
    """The one command a Bash call ran ("mac calendar list_events"), or COMPOUND."""
    text = re.sub(r'\\\n', ' ', command).strip()
    # Redirecting stderr keeps the command single; any other operator does not.
    text = re.sub(r'(?<!\S)2>&1(?!\S)', '', text).strip()
    if '\n' in text or '$(' in text or '`' in text:
        return COMPOUND
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        words = list(lex)
    except ValueError:
        return COMPOUND
    if words[:1] == ['cd'] and words[2:3] == ['&&']:
        words = words[3:]
    if any(w and set(w) <= set('();<>|&') for w in words):
        return COMPOUND
    kept = list(words)
    while kept and re.match(r'\w+=', kept[0]):
        kept.pop(0)
    if not kept:
        return COMPOUND
    name = os.path.basename(kept[0])
    parts = [name]
    rest = iter(kept[1:])
    for word in rest:
        if len(parts) > SUBCOMMANDS.get(name, 0):
            break
        if word in ('-C', '-c'):
            next(rest, None)
        elif not word.startswith('-'):
            parts.append(word)
    return ' '.join(parts)


def _text(content):
    if isinstance(content, str):
        return content
    return ' '.join(b.get('text', '') for b in content or [] if isinstance(b, dict))


def read_calls(paths):
    """{tool_use id: call}, one per id, from the transcripts."""
    calls = {}
    for path in sorted(paths):
        previous = None  # key of the last Bash call in this file
        for line in open(path, errors='ignore'):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            content = (e.get('message') or {}).get('content') if isinstance(e, dict) else None
            if not isinstance(content, list):
                continue
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get('type') == 'tool_use':
                    key, mentions = None, []
                    if b.get('name') == 'Bash':
                        command = (b.get('input') or {}).get('command', '')
                        key = command_key(command)
                        if key == COMPOUND:
                            mentions = sorted({c.id for c in parse_bash(command)})
                    call = calls.setdefault(b['id'], {
                        'tool': b.get('name', '?'), 'key': key, 'at': None, 'subagent': '/subagents/' in path,
                        'repeat': key not in (None, COMPOUND) and key == previous,
                        'chars': None, 'error': None, 'mentions': mentions,
                    })
                    if call['at'] is None and e.get('timestamp'):
                        call['at'] = _time(e['timestamp'])
                    previous = key
                elif b.get('type') == 'tool_result':
                    call = calls.get(b.get('tool_use_id'))
                    if call is None or call['chars'] is not None:
                        continue
                    text = _text(b.get('content'))
                    call['chars'] = len(text)
                    if b.get('is_error'):
                        call['error'] = cause(text, e.get('toolDenialKind'))
    return calls


def summarise(calls, since, until):
    window = [c for c in calls.values() if c['at'] and since <= c['at'] < until]
    causes = collections.defaultdict(collections.Counter)
    commands = {}
    mentions = collections.Counter()
    for c in window:
        mentions.update(c['mentions'])
        if c['error']:
            causes[c['error']][c['tool']] += 1
        if c['key'] and c['chars'] is not None:
            row = commands.setdefault(c['key'], {'calls': 0, 'chars': 0, 'repeats': 0})
            row['calls'] += 1
            row['chars'] += c['chars']
            row['repeats'] += c['repeat']
    return {
        'since': since.isoformat(), 'until': until.isoformat(),
        'calls': len(window), 'subagent_calls': sum(c['subagent'] for c in window),
        'causes': {k: dict(v) for k, v in causes.items()},
        'commands': commands,
        'in_compound': dict(mentions),
    }


def _total(snapshot, name):
    return sum(snapshot['causes'].get(name, {}).values())


def _days(snapshot):
    return (_time(snapshot['until']) - _time(snapshot['since'])).total_seconds() / 86400


def render(now, before=None, top=15):
    out = [f"# Friction report {now['until'][:10]}", '',
           f"Window {now['since'][:16]} .. {now['until'][:16]} UTC. {now['calls']} tool calls, "
           f"{now['subagent_calls']} of them from subagents (subagent transcripts are included).", '']
    if before:
        out.append(f"Compared with the run of {before['until'][:16]} ({before['calls']} calls).")
        if abs(_days(now) - _days(before)) > 0.01:
            out.append(f"Window lengths differ ({_days(now):g} vs {_days(before):g} days): changes are not like for like.")
        if _time(before['until']) > _time(now['since']) + timedelta(days=1):
            out.append('The two windows overlap: part of each count is the same calls.')
    else:
        out.append('No earlier run to compare with.')
    names = set(now['causes']) | set(before['causes'] if before else ())
    totals = {n: _total(now, n) for n in names}
    ordered = sorted(names, key=lambda n: (n == NOT_FRICTION, -totals[n], n))
    friction = sum(v for n, v in totals.items() if n != NOT_FRICTION)
    out += ['', f'## Failed and refused calls: {friction}', '', '| Cause | Count | Change | By tool |', '|---|---|---|---|']
    for name in ordered:
        n = totals[name]
        change = f'{n - _total(before, name):+d}' if before else '-'
        tools = ', '.join(f'{t} {v}' for t, v in sorted(now['causes'].get(name, {}).items(), key=lambda x: -x[1]))
        out.append(f'| {name} | {n} | {change} | {tools} |')
    rows = now['commands']
    all_chars = sum(r['chars'] for r in rows.values()) or 1
    compound = rows.get(COMPOUND, {'calls': 0, 'chars': 0})
    out += ['', '## Bash output by single command', '',
            f"Compound or piped calls: {compound['calls']} calls, {compound['chars']} characters "
            f"({100 * compound['chars'] // all_chars}% of Bash output), credited to no command.", '',
            '| Command | Calls | Characters | Per call | Repeats |', '|---|---|---|---|---|']
    single = sorted(((k, r) for k, r in rows.items() if k != COMPOUND), key=lambda x: -x[1]['chars'])
    for key, r in single[:top]:
        shown = key.replace('|', '\\|')
        out.append(f"| {shown} | {r['calls']} | {r['chars']} | {r['chars'] // r['calls']} | {r['repeats']} |")
    mentioned = sorted(now['in_compound'].items(), key=lambda x: (-x[1], x[0]))[:top]
    if mentioned:
        out += ['', '## mac commands named inside compound calls', '', '| Command | Compound calls |', '|---|---|']
        out += [f'| {key} | {n} |' for key, n in mentioned]
    return '\n'.join(out) + '\n'


def previous_snapshot(out_dir, since, until):
    """The run to compare with: the newest one ending before this window, else the newest earlier one.

    A day of slack lets last week's run count even when it started seconds late,
    and an extra run made by hand mid-week does not displace it.
    """
    earlier = []
    for path in glob.glob(os.path.join(out_dir, 'snapshot-*.json')):
        with open(path) as f:
            snapshot = json.load(f)
        if _time(snapshot['until']) < until:
            earlier.append(snapshot)
    apart = [s for s in earlier if _time(s['until']) <= since + timedelta(days=1)]
    return max(apart or earlier, key=lambda s: _time(s['until']), default=None)


def run(projects, out_dir, since, until, save=True):
    paths = glob.glob(os.path.join(projects, '**', '*.jsonl'), recursive=True)
    paths = [p for p in paths if os.path.getmtime(p) >= since.timestamp()]
    now = summarise(read_calls(paths), since, until)
    report = render(now, previous_snapshot(out_dir, since, until))
    if save:
        os.makedirs(out_dir, exist_ok=True)
        with open(os.path.join(out_dir, f"snapshot-{until:%Y%m%dT%H%M%SZ}.json"), 'w') as f:
            json.dump(now, f)
        with open(os.path.join(out_dir, 'report.md'), 'w') as f:
            f.write(report)
    return report


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--days', type=float, default=7)
    ap.add_argument('--until', type=_time, default=datetime.now(timezone.utc), help='ISO time; default now')
    ap.add_argument('--out', default=OUT, help='where snapshots and report.md live')
    ap.add_argument('--no-save', action='store_true')
    a = ap.parse_args()
    until = a.until.astimezone(timezone.utc)
    print(run(os.path.expanduser(PROJECTS), os.path.expanduser(a.out), until - timedelta(days=a.days), until,
              save=not a.no_save), end='')


if __name__ == '__main__':
    main()
