"""Reads a Bash command line for the programs it runs (task:894b0c66).

Every detector that asks "which program does this call run?" goes through this
module, so the commit gate, the commit linker, the skill reminder and the
timeline cannot disagree about where a simple command starts.

Not a shell parser. It finds simple commands and their words:

* quoted strings, including $'...' with backslash escapes, stay one word;
* comments, heredoc bodies and redirect targets are dropped;
* a wrapper or shell keyword in front of a program (sudo, nice, if, ...) is
  skipped by the callers' readers, never treated as the program.

Known limits, pinned in tests/test_shell_command.py: text inside $(...) that
sits in double quotes is one word, so `echo "$(git commit)"` runs no detected
commit; a heredoc body is never read, so `bash <<EOF` with a commit inside is
not seen; wrappers with their own flags (`nice -n 10`, `sudo -u bob`) and
`bash -c` are not unwrapped.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

#: git global flags that consume the FOLLOWING token as their value. The `--x=y`
#: spellings need no entry — the value rides along in the same token.
GIT_VALUE_FLAGS = frozenset({"-C", "-c", "--git-dir", "--work-tree",
                             "--exec-path", "--namespace"})

#: Words that may precede a program without changing what is run: wrappers, and
#: the shell keywords that introduce a simple command.
PREFIX_WORDS = frozenset({"sudo", "nohup", "time", "env", "nice", "exec", "command",
                          "if", "then", "else", "do", "while", "until", "!", "{"})

_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

# A whole heredoc: `<<EOF`, the rest of that line, the body, the closing line.
_HEREDOC = re.compile(
    r"(?<!<)<<-?[ \t]*\\?(['\"]?)([A-Za-z_][\w.-]*)(?![\w.-])\1([^\n]*)\n(?:.*?\n)??[ \t]*\2[ \t]*(?=\n|$)",
    re.S)
_HEREDOC_OPEN = re.compile(r"<<-?[ \t]*\\?(['\"]?)((?!\d)[\w.-]+)\1")


def expand_path(raw: str) -> str:
    """Expand ~ and environment variables in a path the hook was handed.

    The hook reads the command string BEFORE the shell runs it, so a path
    written as $VAR/msg.txt arrives literally. Expanding here recovers the file
    the command would actually have opened. Anything still unexpanded (a shell
    variable this process does not have, or a $(...) substitution) is left as
    it is and will fail to open — reported, not silently skipped.
    """
    return os.path.expanduser(os.path.expandvars(raw))


def drop_heredoc_bodies(command: str) -> str:
    """Replace each whole heredoc with the rest of its opening line.

    Run before anything else reads the text: a quote inside a heredoc body can
    otherwise unbalance the line and hide the real command from the splitter.
    """
    return _HEREDOC.sub(r"\3", command)


def shell_commands(command: str) -> list[list[str]]:
    """Split a shell command line into simple commands, each a list of words.

    A quoted string stays one word; comments, heredoc bodies and redirect targets
    are dropped. Never raises: an unbalanced quote just runs to the end of the line.
    """
    command = drop_heredoc_bodies(command)
    commands: list[list[str]] = []
    words: list[str] = []
    heredocs: list[str] = []
    word, drop_next, i, n = None, False, 0, len(command)

    def end_word():
        nonlocal word, drop_next
        if word is not None:
            if not drop_next:
                words.append(word)
            word, drop_next = None, False

    def end_command():
        nonlocal words, drop_next
        end_word()
        if words:
            commands.append(words)
        words, drop_next = [], False

    while i < n:
        c = command[i]
        if c == "\\":
            if command[i + 1:i + 2] != "\n":
                word = (word or "") + command[i + 1:i + 2]
            i += 2
        elif c == "$" and command[i + 1:i + 2] == "'":
            # ANSI-C string: a backslash escapes the next character, so \' does
            # not end it. Escapes are removed only for the quote and backslash,
            # which is all a program name or subcommand can plausibly contain.
            j = i + 2
            while j < n and command[j] != "'":
                j += 2 if command[j] == "\\" else 1
            raw = command[i + 2:j]
            word = (word or "") + re.sub(r"\\([\\'])", r"\1", raw)
            i = j + 1
        elif c in "'\"":
            j = i + 1
            while j < n and command[j] != c:
                j += 2 if c == '"' and command[j] == "\\" else 1
            word = (word or "") + command[i + 1:j]
            i = j + 1
        elif c == "#" and word is None:
            j = command.find("\n", i)
            i = n if j < 0 else j
        elif command.startswith("<<", i) and not command.startswith("<<<", i):
            end_word()
            m = _HEREDOC_OPEN.match(command, i)
            if m:
                heredocs.append(m.group(2))
            i = m.end() if m else i + 2
        elif c in "<>" or command.startswith("&>", i):
            if word is not None and word.isdigit():
                word = None  # the fd of "2>"
            end_word()
            while i < n and command[i] in "<>&":
                i += 1
            drop_next = True
        elif c == "\n":
            end_command()
            i += 1
            while heredocs and i < n:
                j = command.find("\n", i)
                j = n if j < 0 else j
                if command[i:j].strip() == heredocs[0]:
                    heredocs.pop(0)
                i = j + 1
        elif c in ";&|()`":
            end_command()
            i += 1
        elif c in " \t\r":
            end_word()
            i += 1
        else:
            word = (word or "") + c
            i += 1
    end_command()
    return commands


def _program_index(words: list[str]) -> int:
    """Index of the program word, past any VAR=value assignments and prefix words."""
    i = 0
    while i < len(words) and (_ASSIGNMENT.match(words[i]) or words[i] in PREFIX_WORDS):
        i += 1
    return i


def _resolve(raw: str, base: str | None) -> str:
    path = expand_path(raw)
    return path if base is None else os.path.normpath(os.path.join(base, path))


@dataclass(frozen=True)
class GitCall:
    """One simple command that runs git.

    `subcommand` is lower-cased and "" never appears (a bare `git` is no call).
    `args` are the words after the subcommand, as written.
    `repo` is the `git -C` target, else the directory a preceding `cd` left us
    in, resolved against the `cwd` given to git_calls; None when neither is known.
    """
    subcommand: str
    args: tuple[str, ...]
    repo: str | None


def git_calls(command: str, cwd: str | None = None) -> list[GitCall]:
    """Every simple command in `command` that runs git, in order.

    The command word and the subcommand are matched case-insensitively and by
    basename, so `echo "git commit"` and `git-commit-msg.sh` are not git calls.
    """
    if "git" not in command.lower():
        return []
    here = cwd
    calls: list[GitCall] = []
    for words in shell_commands(command):
        i = _program_index(words)
        if i >= len(words):
            continue
        program = words[i].rsplit("/", 1)[-1].lower()
        if program == "cd":
            if i + 1 < len(words):
                here = _resolve(words[i + 1], here)
            continue
        if program != "git":
            continue
        repo, j = here, i + 1
        while j < len(words):
            token = words[j]
            if token in GIT_VALUE_FLAGS:
                if token == "-C" and j + 1 < len(words):
                    repo = _resolve(words[j + 1], repo)
                j += 2
            elif token.startswith("-"):
                j += 1
            else:
                calls.append(GitCall(token.lower(), tuple(words[j + 1:]), repo))
                break
    return calls
