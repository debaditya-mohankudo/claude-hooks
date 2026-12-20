"""Send-gate policy — lookup-before-send enforcement.

Single source of truth for which tools are gated and what prerequisites they
require. Completely independent of DB state — operates purely on GateContext (in-memory dataclass).

Adding a gate: add a Gate subclass below + register it in GATES. Gates for
other repos' MCP tools live with those tools, not here.

Anti-hallucination principle: Claude cannot be trusted to remember whether it
already verified something. Only what the hook infrastructure records (not the
model's claims) counts as fact. Gates enforce this.
"""
from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from src.logger import get_logger

_log = get_logger(__name__)


# ---------------------------------------------------------------------------
# GateContext — prepared once by dispatcher._gate_check, passed to every gate
# ---------------------------------------------------------------------------

@dataclass
class GateContext:
    """Prepared view of session state passed to every gate's verify().

    Built once by dispatcher._gate_check; each gate uses what it needs.

    ToolCall and the history this used to carry — current_calls,
    session_tools, session_prompt_ids, prompt_text, recent_prompt_texts and
    the called_this_session / called_recently / prev_tools / prompt_texts
    helpers — were removed (task:84dbcf14). They served lookup-before-send
    gates that now live with their tools in other repos; the two gates left
    read only tool_input, and keeping the history fed an O(n²) per-session
    memory leak. A gate that needs history should add the one bounded field
    it reads. cwd is one such field (task:4aaf74bd): the directory the call runs
    in, which the commit gate needs to find the repository. "" when unknown.
    """
    tool_name: str
    tool_input: dict
    prompt_id: str = ""
    cwd: str = ""


# ---------------------------------------------------------------------------
# Base Gate ABC
# ---------------------------------------------------------------------------

class Gate(ABC):
    """Abstract base for all gate types.

    Each subclass encapsulates its own verification logic — prereq checks,
    input validation, state checks — and owns its deny message.

    Subclasses implement verify(ctx) -> tuple[bool, str]:
        (True, reason)  → deny the tool call
        (False, "")     → allow

    Logging is handled automatically: the base class wraps verify() at
    instantiation time so subclasses never need to import or call _log.
    """

    tool_name: str

    @abstractmethod
    def verify(self, ctx: GateContext) -> tuple[bool, str]:
        """Return (deny, reason). deny=True blocks the tool call."""

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        _original = cls.__dict__.get("verify")
        if _original is None:
            return

        def _logged_verify(self: Gate, ctx: GateContext) -> tuple[bool, str]:
            tag = f"[{self.tool_name}] prompt={ctx.prompt_id[:8] if ctx.prompt_id else '?'}"
            deny, reason = _original(self, ctx)
            if deny:
                _log.warning("%s DENY reason=%s", tag, reason.split(".")[0])
            else:
                _log.info("%s ALLOW", tag)
            return deny, reason

        cls.verify = _logged_verify


# ---------------------------------------------------------------------------
# Concrete gate classes
# ---------------------------------------------------------------------------

import re as _re
import subprocess as _subprocess

from hooks.core.shell_command import GitCall, expand_path as _expand_path, git_calls

_TASK_ID_RE = _re.compile(r'task:[a-f0-9]{6,}')

# Commit detection asks a question about each simple command's COMMAND WORD, not
# about whether "git" and "commit" both appear somewhere in the blob. The
# previous regex — git\s+(?:(?!commit\b)\S+\s+)*commit\b — bridged any distance
# between a `git` token and a later `commit` token, so `git status` followed by
# `echo "nothing to commit"` was denied (task:e247268e).
#
# Removed (task:894b0c66): the per-segment splitter and shlex reader this module
# used to carry (_SEGMENT_SPLIT_RE, _segment_is_git_commit, _is_git_commit), the
# private wrapper list and the shlex import. Splitting on ; && | ( before reading
# quotes denied calls that only contained commit text in a quoted string or
# heredoc. Detection now lives in hooks/core/shell_command.py, shared with the
# commit linker, the skill reminder and the timeline.


# `git commit -F <path>` / `--file <path>` — the form task-framework's own
# /commit skill recommends for multi-paragraph messages, since heredocs and
# -m chains mangle them. The task id then lives in the file, not the command.
#
# Removed (task:d56ab5db): _FILE_FLAG_RE, a regex over the raw command. It read
# `-F msg.txt; next` as the path "msg.txt;" and never saw `-qF msg.txt`, so both
# denied valid commits. Read the path from the parsed words instead.

#: `git commit` short options whose value is the rest of the word or the next word.
_SHORT_WITH_VALUE = "mFCct"
#: ...and those whose optional value can only be the rest of the word.
_SHORT_WITH_ATTACHED_VALUE = "uS"
#: Long options whose value is the next word when not given as --name=value.
_LONG_WITH_VALUE = frozenset({
    "--message", "--file", "--reuse-message", "--reedit-message", "--template", "--author",
    "--date", "--cleanup", "--fixup", "--squash", "--trailer", "--pathspec-from-file"})

_FILE_OPTIONS = frozenset({"-F", "--file"})
_MESSAGE_OPTIONS = _FILE_OPTIONS | {"-m", "--message"}


def _commit_options(call: GitCall) -> list[tuple[str, str]]:
    """The (name, value) options of one `git commit`, in order; pathspecs are left out.

    A value is as written but without quotes, and "" when there is none.
    """
    options: list[tuple[str, str]] = []
    args = iter(call.args)
    for arg in args:
        if arg == "--":
            break
        if arg.startswith("--"):
            name, has_value, value = arg.partition("=")
            if not has_value and name in _LONG_WITH_VALUE:
                value = next(args, "")
            options.append((name, value))
        elif arg.startswith("-"):
            for i, flag in enumerate(arg[1:], start=2):
                if flag in _SHORT_WITH_VALUE:
                    options.append((f"-{flag}", arg[i:] or next(args, "")))
                    break
                options.append((f"-{flag}", ""))
                if flag in _SHORT_WITH_ATTACHED_VALUE:
                    break
    return options


def _message_files(call: GitCall) -> list[str]:
    """The -F/--file paths of one `git commit`."""
    return [value for name, value in _commit_options(call) if name in _FILE_OPTIONS and value]


def _keeps_head_message(call: GitCall) -> bool:
    """True for an --amend that brings no -m or -F message of its own."""
    names = {name for name, _ in _commit_options(call)}
    return "--amend" in names and not names & _MESSAGE_OPTIONS


# Removed (task:4aaf74bd): _AMEND_RE, _DASH_C_RE, _repo_dir_from_command and
# _strip_quotes, regexes over the raw command. They took --amend inside a message
# for the option and saw only `git -C <dir>`, so for `cd <dir> &&` or a plain
# amend the gate read HEAD of this server's own repo, which always has an id.
# The repository is GitCall.repo; never fall back to the server's directory.


def _head_commit_message(repo_dir: str | None) -> str:
    """HEAD's full commit message, or '' if it cannot be read.

    A missing or relative repo_dir is unreadable: git would resolve it against
    the hook server's directory and answer for the wrong repository.

    Fails open by design: this only ever ADDS a reason to allow. A repo with no
    commits, a bad path, or a missing git binary all return '' and leave the
    deny decision exactly where it was.
    """
    if not repo_dir or not os.path.isabs(repo_dir):
        return ""
    try:
        args = ["git", "-C", repo_dir, "log", "-1", "--format=%B"]
        result = _subprocess.run(args, capture_output=True, timeout=5, check=False)
        return result.stdout.decode(errors="replace") if result.returncode == 0 else ""
    except Exception:
        return ""


class GitCommitGate(Gate):
    """Gate for Bash tool calls that contain a git commit.

    Passes through all non-commit bash calls immediately. For commit calls,
    denies if no task:<id> pattern is found in the command string, in a file
    the command passes via `-F`/`--file`, or in the HEAD message an `--amend`
    keeps. This enforces traceability —
    every commit must reference an active task.
    """
    tool_name = "Bash"

    def verify(self, ctx: GateContext) -> tuple[bool, str]:
        command: str = ctx.tool_input.get("command", "")
        commits = [call for call in git_calls(command, ctx.cwd or None) if call.subcommand == "commit"]
        if not commits:
            _log.debug("[Bash] non-commit bash — allow")
            return False, ""
        if _TASK_ID_RE.search(command):
            _log.info("[Bash] git commit with task:<id> in command — allow")
            return False, ""

        # Paths the gate was told to read but could not. Reported in the deny
        # reason rather than swallowed: a -F file that fails to open looks
        # identical to a -F file with no task id, and only one of those is the
        # author's mistake (task:ad9cae1c).
        unreadable: list[str] = []

        for repo, raw in [(call.repo, raw) for call in commits for raw in _message_files(call)]:
            # git opens a relative path from the directory `cd` or -C left it in.
            path = os.path.join(repo or "", _expand_path(raw))
            try:
                text = Path(path).read_text()
            except OSError as exc:
                unreadable.append(f"{raw} ({exc.strerror or type(exc).__name__})")
                continue
            if _TASK_ID_RE.search(text):
                _log.info("[Bash] git commit with task:<id> in -F file %s — allow", path)
                return False, ""

        # --amend reuses the message already on HEAD when no new one is given,
        # so the id can be real and simply not present anywhere the gate can
        # see. Ask git for it rather than denying a compliant amend.
        head_unread = False
        for call in filter(_keeps_head_message, commits):
            existing = _head_commit_message(call.repo)
            if _TASK_ID_RE.search(existing):
                _log.info("[Bash] git commit --amend reusing HEAD message with task:<id> — allow")
                return False, ""
            head_unread = head_unread or not existing

        reason = (
            "Blocked: git commit is missing a task:<id> reference. "
            "Add 'task:<id>' to the commit message body (or the file passed via -F), "
            "or activate a task first with tasks__set_active."
        )
        if unreadable:
            # The gate reads the command as written, before the shell expands
            # it, so a -F path built from a shell variable is opened literally.
            reason += (
                " NOTE: could not read the file(s) passed via -F: "
                + "; ".join(unreadable)
                + ". The gate sees the command before the shell expands it, so"
                " pass -F a literal path rather than one built from a shell"
                " variable or command substitution."
            )
        if head_unread:
            reason += (
                " NOTE: could not read the HEAD message that --amend keeps."
                " Name the repository with a literal path:"
                " git -C <absolute path> commit --amend."
            )
        return True, reason


class GitCommitMcpGate(Gate):
    """Gate for git__commit MCP tool — requires non-empty task_id param.

    Cleaner than the Bash regex gate: task_id is a typed param so it
    can never be silently omitted or mangled by shell quoting.
    """
    tool_name = "git__commit"

    def verify(self, ctx: GateContext) -> tuple[bool, str]:
        task_id = (ctx.tool_input.get("task_id") or "").strip()
        if not task_id:
            return (
                True,
                "Blocked: git__commit requires a non-empty task_id for traceability. "
                "Pass the active task ID or activate a task first with tasks__set_active.",
            )
        _log.info("[git__commit] task_id=%s — allow", task_id)
        return False, ""


# Jira hierarchy validation retired here (task:87ec7876), with its sole caller
# handle_create_scaffolded — deleted along with src/tools/tasks.py. JiraHierarchyGate
# itself went earlier (task:6240c675): it registered under the bare name
# tasks__create, which more than one MCP server provides, so it enforced this
# repo's hierarchy rule over task-framework's, which owns a DIFFERENT one (an
# epic may not have a parent; a task needs none). Task hierarchy is
# task-framework's decision, not this repo's, and this repo no longer has any
# task hierarchy of its own left to validate.


# ---------------------------------------------------------------------------
# Gate registry
# ---------------------------------------------------------------------------

# The task lifecycle gates are gone. They enforced task-framework's state
# machine from here, reading this repo's open_tasks, which made a taskfw id
# look like a missing task and a taskfw rule look like this repo's to set.
# Both commit gates stay: neither touches a task store — one regexes the Bash
# command for task:<id>, the other checks a typed param — so traceability
# survives the extraction with no dependency on taskfw at all.
GATES: dict[str, Gate] = {g.tool_name: g for g in [
    GitCommitGate(),
    GitCommitMcpGate(),
]}


def check(tool_short_name: str, ctx: GateContext) -> tuple[bool, str]:
    """Dispatch to the gate for tool_short_name, if one exists.

    Returns (deny, reason):
        deny=False  → tool is allowed (not gated, or gate satisfied)
        deny=True   → tool must be blocked; reason is the message for Claude
    """
    gate = GATES.get(tool_short_name)
    if gate is None:
        _log.debug("[gates.check] tool=%s not_gated → allow", tool_short_name)
        return False, ""
    return gate.verify(ctx)


