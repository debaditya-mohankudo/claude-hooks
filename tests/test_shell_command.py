"""The shared Bash-line reader (task:894b0c66).

Pins what counts as a git call. The gate, the commit linker, the skill reminder
and the timeline all read through this module, so one test here covers all four.
"""
from __future__ import annotations

import pytest

from hooks.core.shell_command import drop_heredoc_bodies, git_calls, shell_commands


# ---------------------------------------------------------------------------
# The splitter (moved from dispatcher._shell_commands)
# ---------------------------------------------------------------------------

def test_shell_commands_drops_quotes_comments_heredocs_and_redirects():
    command = "echo 'a; b' > out # c; d\ncat <<EOF\ngit add .\nEOF\nls && pwd"
    assert shell_commands(command) == [["echo", "a; b"], ["cat"], ["ls"], ["pwd"]]


def test_ansi_c_string_keeps_an_escaped_quote_inside_one_word():
    """$'it\\'s' must not end at the escaped quote, or the rest is misread."""
    assert shell_commands("git commit -m $'it\\'s done'") == [["git", "commit", "-m", "it's done"]]


def test_unbalanced_quote_never_raises():
    assert shell_commands('git commit -m "no end') == [["git", "commit", "-m", "no end"]]


def test_heredoc_body_with_a_quote_does_not_hide_the_next_command():
    command = "cat <<'EOF'\nit's a body\nEOF\ngit status"
    assert ["git", "status"] in shell_commands(command)


def test_drop_heredoc_bodies_keeps_the_rest_of_the_opening_line():
    assert drop_heredoc_bodies("cat <<'EOF' > f\nbody\nEOF\nls") == "cat  > f\nls"


# ---------------------------------------------------------------------------
# Detected as git calls
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("command", [
    "git commit -m x",
    "nice git commit -m x",
    "if git commit -m x; then echo ok; fi",
    "! git commit -m x",
    "{ git commit -m x; }",
    "git \\\n  commit -m x",
    "GIT Commit -m x",
    "/usr/bin/git commit -m x",
    "GIT_EDITOR=true git commit",
    "sudo git commit",
    "git --no-pager commit -m x",
    "git -C /r commit -m x",
    "git -c user.name=x commit -m y",
    "git log -1 && git commit -m x",
    "git commit -m $'it\\'s'",
])
def test_detected_as_a_commit(command):
    assert [c.subcommand for c in git_calls(command)] == (
        ["commit"] if "git log" not in command else ["log", "commit"])


# ---------------------------------------------------------------------------
# Not detected: the words sit inside text, not in command position
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("command", [
    'echo "git commit"',
    "python3 -c 'x = \"git commit -m x\"'",
    "git status\necho \"nothing to commit\"",
    "cat <<EOF\ngit commit -m x\nEOF",
    "# git commit later",
    "git-commit-msg.sh",
    "git",
    "git -C /r",
])
def test_not_detected_as_a_commit(command):
    assert not any(c.subcommand == "commit" for c in git_calls(command))


# ---------------------------------------------------------------------------
# Known limits, pinned so a change to them is a decision (task:894b0c66)
# ---------------------------------------------------------------------------

def test_known_limit_commit_inside_double_quoted_substitution_is_not_seen():
    assert not any(c.subcommand == "commit" for c in git_calls('echo "$(git commit -m x)"'))


def test_known_limit_heredoc_fed_to_a_shell_is_not_seen():
    assert not any(c.subcommand == "commit" for c in git_calls("bash <<EOF\ngit commit -m x\nEOF"))


@pytest.mark.parametrize("command", [
    "nice -n 10 git commit -m x",
    "sudo -u bob git commit -m x",
    "bash -c 'git commit -m x'",
])
def test_known_limit_wrapper_flags_and_bash_c_are_not_unwrapped(command):
    assert not any(c.subcommand == "commit" for c in git_calls(command))


# ---------------------------------------------------------------------------
# Repository tracking: cd and git -C, resolved against the working directory
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("command,repo", [
    ("git commit -m x", "/a"),
    ("cd sub && git commit -F m.txt", "/a/sub"),
    ("git -c user.name=x commit -m y", "/a"),
    ("git -C /b -c k=v commit", "/b"),
    ("cd sub && git -C ../other commit", "/a/other"),
])
def test_repo_is_resolved_against_cwd(command, repo):
    assert [c.repo for c in git_calls(command, "/a") if c.subcommand == "commit"] == [repo]


def test_repo_is_none_without_a_cwd_or_a_repo_flag():
    assert [c.repo for c in git_calls("git commit -m x")] == [None]


def test_args_are_the_words_after_the_subcommand():
    (call,) = git_calls("git commit --amend -m x")
    assert call.subcommand == "commit"
    assert call.args == ("--amend", "-m", "x")
