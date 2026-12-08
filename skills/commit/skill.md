---
name: commit
description: Commit changes with a task:<id> citation — the gate, the message shape, and what must be true before committing. Global skill; the suite and ontology steps apply only in repos that have them, and the model re-stamp only in repos with tests/test_model_provenance.py. Use when the user says /commit or asks to commit work.
user-invocable: true
---

## Intent

The commit is read later by someone with no memory of this session, who will believe it. It must say only what actually landed and was checked: name any step skipped or failed, and cite nothing you cannot support.

Commit procedure, available in every repo.
The `task:<id>` citation, the message shape and the commit link apply wherever
taskfw runs. The suite command and the ontology carve-out are task-framework's
own: in another repo, run that repo's full suite instead and skip any step
whose files it does not have. The two-commit `models/*.sysml` flow applies only
to a repo that has `tests/test_model_provenance.py`.

## Simplify first

Review the pending diff for reuse, simplification, efficiency and altitude
before anything below, so any fix lands in the same commit. How depends on
the diff:

- **Small or simple** (a single-purpose change, docs, config): read it
  yourself against those four angles and say that you did. No agents.
- **Complex** (large, or spanning several modules): invoke the `simplify`
  skill and run its four review agents in sequence, not in parallel, to save
  budget.

Skip only if this exact diff was already reviewed this way earlier in the
session with nothing left uncommitted since.

Simplify means simplify, not "simplify unless it breaks something": any
change it applies must not introduce a regression or break an existing test.
If a proposed simplification would do either, skip that specific change
rather than applying it — the rest of the diff still gets simplified. Verify
this against the suite run below, not by inspection alone.

## Before anything is staged

Run the repo's full suite (task-framework: `uv run pytest -q`). Not a subset, and not "the tests I think I touched" — the
coverage tests bind modules to concepts and the model, so an unrelated-looking
change can break them.

```bash
uv run pytest -q
```

**If it fails, say so and stop.** Do not commit, and do not describe the failure
as a pre-existing condition without checking whether it is. A summary that
overstates what landed is worse than no summary, because it will be believed.

Then check that the repo's concept edits are in git:

```python
concept__store_status(repo="<absolute repo path>")
```

`concept__upsert` writes `concept_store/` but nothing stages it, so a task's
concept edits can be ticked done while living only in the working copy. If the
result has a `warning`, show it to the user verbatim before committing, and
stage the store with this commit when its changes belong to this task. The
warning is advisory: it never stops the commit. No `warning` (clean, absent,
ignored, or not a git checkout) means say nothing.

If `concept__store_status` is unavailable — not in your tool list, ToolSearch
finds no match, or the call fails as an unknown tool — run the same check with
git, from the repo root:

```bash
git -C <absolute repo path> status --porcelain --untracked-files=all -- concept_store/
```

Treat any output line exactly like the tool's `warning`: show it to the user
and stage the store with this commit when those edits belong to this task. It
is just as advisory — it never stops the commit. Empty output (clean, ignored,
or no store) or a git error (not a checkout) means say nothing. If
`tasks__active` reports `stale: true`, the taskfw server predates the tool;
mention that a restart would bring it back.

One carve-out, task-framework only: if the diff touches **only `ontology/task-domain.json`** and no
`.py` file, run just `uv run pytest -q tests/test_ontology.py` instead. The
ontology JSON is inert data with no importers — the coverage tests that justify
the full run bind to *code* modules, and the one test an ontology-only edit can
break is `test_ontology.py` (file-exists + symbol-substring check). Any diff
that also touches a `.py` file gets the full suite.

## Every commit cites a task

```
task:<id> Subject
```

at the very start of the first line, before the subject text. This is not decoration — the commit→task
edge is how `tasks__context` reassembles what happened later, and a commit with
no task is invisible to the loop that is supposed to learn from it.

Get the id from `tasks__active`. If there is no active task, ask which task this
belongs to. **Never invent an id, and never cite a task the work does not belong
to** — a false edge is worse than a missing one, because the missing one is
visible as missing.

## Message shape

Build it with `tasks__format_commit_message`, not by hand:

```python
tasks__format_commit_message(
    task_id="<id>",
    subject="Subject — the claim, in one line",
    body=(
        "Why this exists. What was true before that made it necessary, and what is true "
        "now. State failures directly rather than by reference to whatever they replaced; "
        "prose that explains a rule by naming what it replaced stops being legible to a "
        "reader who never saw the thing replaced.\n\n"
        "Design points that are load-bearing, especially anything that would look "
        "arbitrary to someone changing it later."
    ),
)
```

This returns the exact shape below — `task:<id> subject`, blank, body —
so the shape is produced once, correctly, instead of re-assembled from this
prose by hand every time. The tool only formats: it validates the task exists,
rejects an empty or multi-line subject, and strips a trailing period. It does
not touch the filesystem or git.

```
task:<id> Subject — the claim, in one line

Why this exists. ...

Design points that are load-bearing...
```

Subject uses an em-dash, present tense, no trailing period. It states what
became true, not what was done.

The body is for **why**. The diff already says what changed, and restating it in
prose produces a message that goes stale the moment the code moves.

## Write the message to a file

Append the co-author trailer to the tool's returned `message`, then write the
result to a file in the scratchpad. Use the attribution trailer the session
supplies (it names the current model); do not copy a model name from here:

```
<tool's returned message>

Co-Authored-By: <the session's attribution trailer>
```

```bash
git commit -F <path>
```

Heredocs and `-m` chains mangle multi-paragraph bodies, and a pasted block of
shell can end up as the message itself — that is what the file and `-F` avoid.

## Link the commit to its task

The claude-hooks server does this for you (`hooks/commit_link.py`). After a
Bash `git commit` it runs `taskfw-backfill` on the new HEAD, which links it to
every task its message cites as `task:<id>`. Check that it happened with
`tasks__context(task_id)` → `commits`. If the sha is missing (the commit was
made outside a Claude session, the server was down, or the call failed and
logged a warning), link it by hand:

```python
sha = <output of git rev-parse HEAD>
tasks__add_commit(task_id="<id>", sha=sha, repo="<absolute repo path>")
```

The call is idempotent, so making it when the hook already linked the commit
is harmless. A link that is missing is still recoverable:
`python -m taskfw.backfill` re-derives every link from git history.

## Two commits when the diff touches modelled code

Only in a repo that has `tests/test_model_provenance.py`. Without that file,
skip this whole section: `.sysml` edits go in the one commit with the code.

Do not predict the commit hash and do not amend. Commit in two passes, using
the real hash of the first as the input to the second.

A stamp goes stale when a commit touches any path in a package's
`modelledPaths`, whether or not a `.sysml` file changed. Don't work out the
overlap by hand: `tests/test_model_provenance.py` compares each stamp against
the last *commit* that touched the paths, not the working tree, so it passes
before the commit and fails only after it. Run it after commit 1. Its failures
show which packages need commit 2.

### Commit 1 — everything except `models/*.sysml`

```bash
git add -A
git restore --staged models/        # hold every .sysml change back for commit 2
git commit -F <path>                # message built + task-cited as above
git rev-parse HEAD                   # → SHA, the input to commit 2
uv run pytest -q tests/test_model_provenance.py
```

This is the commit that actually touches the modelled code, so it is the one
every `@ModelProvenance` stamp must point at.

If the provenance test passes and nothing under `models/` is left unstaged,
stop here: it is one commit. Otherwise every package it names as stale goes
into commit 2, along with any `.sysml` edits held back above.

### Commit 2 — the models

Re-read each affected package's text against what commit 1 changed (per
`tests/test_model_provenance.py`'s own instructions — accurate-or-not is a
judgment call, not a skip). Fix any prose that drifted. Then set every
affected package's stamp to commit 1's hash:

```
    derivedFromCommit = "<SHA from git rev-parse above>";
    derivedAt         = "<today, YYYY-MM-DD>";
```

```python
tasks__format_commit_message(
    task_id="<id>",
    subject="Re-stamp <packages> after <short description of commit 1>",
    body="Which packages, why the stamp moved, and confirmation each package's text was re-read and still holds (or what was fixed if it didn't).",
)
```

```bash
git add -- models/
git commit -F <path>
```

`models/*.sysml` files are never in their own `modelledPaths`, so commit 2
touches no modelled path — `git log`'s "last commit touching modelledPaths"
stays at commit 1, which is exactly what commit 2's stamp now names. No
circularity, no prediction: commit, read the hash, use it.

Both commits cite the same task, and **both** must appear in the task's `commits` (the hook links each one; check for both).

### After commit 2

```bash
uv run pytest -q tests/test_sysml.py tests/test_model_provenance.py
```

Report the number. This is the check that the stamp and the model text both
landed correctly.

## Splitting

Prefer one commit per idea. But `tests/test_concepts.py` binds each module to a
concept entry and the model to the concepts, so a split that separates a new
module from its concept produces a commit whose own tests fail.

**A green intermediate commit beats a tidy split.** If a boundary cannot be made
to pass, commit the coupled work together and say in the body why it was not
split.

## What never goes in

- Anything under a scratchpad path
- Generated artifacts, caches, `.venv`
- Deployed copies of files whose source lives in another repo — fix the source

## After

Report what landed: the subject, the files, and the test result as a number.
If something was left out of the commit, say what and why.
