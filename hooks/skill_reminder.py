"""One advisory note when a skill's action runs without the skill (task:df16e538).

`git add`/`git commit` without /commit and `mac memory add` without /add-memory
each earn one note per session (no note for `mac vault` writes). The note
never blocks or approves a call. What a session has loaded is kept here, apart
from `_skill_memories._SKILLS_RUN`: that list drives the skill-tag nudge, which
typed slash commands must not change.

Both records are in memory only, so a server restart can repeat a note once.
"""
from __future__ import annotations

import re
from collections import OrderedDict
from pathlib import Path

from hooks.core.mac_command import parse_bash
from hooks.core.shell_command import drop_heredoc_bodies, git_calls
from src.tools import skill_runs
from langchain_learning.nodes._skill_memories import TAG_PREFIX, skill_tag
from src.logger import get_logger

_log = get_logger(__name__)

_MAX_SESSIONS = 200
# session -> {skill name: whether its SKILL.md prescribes a vault write}
_LOADED: OrderedDict[str, dict[str, bool]] = OrderedDict()
_SHOWN: OrderedDict[str, set[str]] = OrderedDict()

_MAC_SKILL = {
    "mac memory add": "add-memory",
    "mac memory add_batch": "add-memory",
}
_VAULT_WRITE = re.compile(r"mac vault (write|append)\b")
_NO_EFFECT_FLAGS = {"--help", "-h", "--dry-run"}

_NOTES = {
    "commit": "`git add`/`git commit` is running and /commit is not loaded in this session.",
    "add-memory": "`mac memory add` is running and /add-memory is not loaded in this session.",
}


def _bucket(d: OrderedDict, session_id: str, empty):
    value = d.setdefault(session_id, empty())
    d.move_to_end(session_id)
    while len(d) > _MAX_SESSIONS:
        d.popitem(last=False)
    return value


def _prescribes_vault_write(name: str, cwd: str) -> bool:
    roots = [Path.home()]
    if cwd:
        roots += [Path(cwd), *Path(cwd).parents]
    for root in roots:
        try:
            text = (root / ".claude" / "skills" / name / "SKILL.md").read_text(errors="ignore")
        except OSError:
            continue
        if _VAULT_WRITE.search(text):
            return True
    return False


def note_loaded(session_id: str, skill: str, cwd: str = "", args: str = "",
                source: str = "tool") -> None:
    """Record a skill loaded by a Skill call or a typed command. Never raises.

    The start is also written to skill_runs (task:68f1ed2b); source is 'tool' or 'typed'.
    """
    try:
        name = skill_tag(skill).removeprefix(TAG_PREFIX)
        # A "/" left over means the prompt began with a file path, not a command.
        if not session_id or not name or "/" in name:
            return
        _bucket(_LOADED, session_id, dict)[name] = _prescribes_vault_write(name, cwd)
        skill_runs.record(session_id, skill, args, source, cwd)
    except Exception as exc:
        _log.warning("skill reminder: recording %r failed: %s", skill, exc)


def note_prompt(session_id: str, prompt: str, cwd: str = "") -> None:
    """A prompt starting `/name` loads that skill without any Skill tool call."""
    words = (prompt or "").split(maxsplit=1)
    if words and words[0].startswith("/"):
        args = words[1] if len(words) > 1 else ""
        note_loaded(session_id, words[0], cwd, args, source="typed")


def _wanted(command: str) -> list[str]:
    """The skills whose action this command line performs, in a stable order."""
    # Bodies go first: inside "$(cat <<'EOF' ...)" an odd quote in the text
    # otherwise unbalances the line and hides the command from both splitters.
    if "git" not in command and "mac" not in command:
        return []
    command = drop_heredoc_bodies(command)
    wanted = set()
    # Git's own rules are in git_calls (task:894b0c66). A --help, -h or --dry-run
    # run does nothing, so it earns no note.
    if any(call.subcommand in ("add", "commit") and not _NO_EFFECT_FLAGS.intersection(call.args)
           for call in git_calls(command)):
        wanted.add("commit")
    for call in parse_bash(command):
        if call.id in _MAC_SKILL and not _NO_EFFECT_FLAGS.intersection(call.args):
            wanted.add(_MAC_SKILL[call.id])
    return [s for s in _NOTES if s in wanted]


def reminder(session_id: str, command: str) -> str:
    """The note this Bash command earns, or "". Marks it shown. Never raises."""
    try:
        if not session_id:
            return ""
        loaded = _LOADED.get(session_id, {})
        shown = _SHOWN.get(session_id, set())
        due = [s for s in _wanted(command)
               if s not in loaded and s not in shown
               and not (s == "vault-save" and any(loaded.values()))]
        if not due:
            return ""
        _bucket(_SHOWN, session_id, set).update(due)
        _log.info("skill reminder: session=%s skills=%s", session_id[:8], due)
        return "\n".join(
            f"{_NOTES[s]} Load the `{s}` skill now and apply its steps; if the command has "
            "already run, check its result against them. Ignore this if skipping it was deliberate."
            for s in due)
    except Exception as exc:
        _log.warning("skill reminder failed: %s", exc)
        return ""
