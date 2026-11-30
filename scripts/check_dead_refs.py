#!/usr/bin/env python3
"""Dead references in memories, CLAUDE.md files and skills (task:8756ff7d).

    uv run python scripts/check_dead_refs.py [--strict] [--no-list-tools] [--db PATH] [--docs FILE ...]

Contract:
- Report only. The memory store is opened read-only and no file is written.
- Kinds: [[links]], `related` slugs, ~/ and /Users paths, `mac <area> <verb>`
  (only inside code spans or fences), mcp__server__tool names. The memories'
  files/docs columns are checked as paths, entries starting ~ or / only.
- Valid names come from the live sources: the memory table, vault note names,
  `mac --help --json`, the MCP configs and each stdio server's list_tools.
- Four sections. intentional: dead, but listed with its location and a reason in
  dead_refs_intentional.tsv; never counted by --strict. dead: does not resolve. variant: a link that differs from a
  slug only in case or _/-. unverified: cannot be decided here (harness server,
  unlistable server or CLI, path mentioned as removed).
- A server declared only in a repo's .mcp.json is live for docs under that repo.
- Each dead name is listed once with all its locations. Exit 0; with --strict,
  1 when anything is dead.

Tags: dead-references, rot, memory, skills
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import glob
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.config import config  # noqa: E402
from src.encdb import open_db  # noqa: E402
from src.tools.vault_index import _walk, vault_root  # noqa: E402

DOC_GLOBS = [
    "~/.claude/CLAUDE.md",
    "~/.claude/skills/**/SKILL.md",
    "~/workspace/*/CLAUDE.md",
    "~/workspace/*/*/CLAUDE.md",
    "~/workspace/*/skills/*/SKILL.md",
    "~/workspace/*/.claude/skills/*/SKILL.md",
]
# Servers the harness provides: a script has no way to list them.
HARNESS = re.compile(r"^(claude-in-chrome|remote-devices|Claude_Browser|computer-use|plugin_|claude_ai_|ccd_|easel|visualize)")
REMOVED = re.compile(r"\b(legacy|stale|removed|deleted|retired|renamed|moved|replaced|gone|no longer|any ?more|may not exist|superseded|dead|used to|obsolete|tombstone)\b", re.I)

FENCE = re.compile(r"^(```|~~~)[^\n]*\n.*?(?:^\1[ \t]*$|\Z)", re.M | re.S)
SPAN = re.compile(r"`[^`\n]+`")
LINK = re.compile(r"\[\[([^\[\]\s\"$-][^\[\]\n]*)\]\]")
MAC = re.compile(r"(?<![\w/.-])mac ([a-z][a-z0-9_]*) (\*|[a-z][a-z0-9_]*(?:/[a-z][a-z0-9_]*)*)(?![\w-])")
MCP = re.compile(r"\bmcp__([A-Za-z0-9_-]+?)__([A-Za-z0-9_-]*)")
PATH_START = re.compile(r"(?<![\w.$}/-])(~/|/Users/)")
PLACEHOLDER = re.compile(r"[<>{}$*?\[\]|]|\.\.\.|…|YYYY")


@dataclass
class Known:
    slugs: set[str] = field(default_factory=set)
    notes: set[str] = field(default_factory=set)        # lower-case stems and relative paths
    verbs: set[tuple[str, str]] | None = None           # None: CLI could not be listed
    servers: dict[str, set[str] | None] = field(default_factory=dict)  # tools; None: not listed
    scoped: dict[str, list[str]] = field(default_factory=dict)         # server -> repo dirs

    @cached_property
    def variants(self) -> dict[str, str]:
        """Normalised slug -> slug; set `slugs` before the first link check."""
        return {_norm(s): s for s in self.slugs}


@dataclass(frozen=True)
class Finding:
    section: str   # dead | variant | unverified
    kind: str      # link | related | path | verb | mcp
    name: str
    where: str
    note: str = ""


def _norm(slug: str) -> str:
    return slug.lower().replace("_", "-")


def check_links(text: str, where: str, known: Known):
    prose = SPAN.sub("", FENCE.sub("", text))
    for m in LINK.finditer(prose):
        target = m.group(1).split("|")[0].split("#")[0].strip()
        if not target or target in known.slugs or target.lower().removesuffix(".md") in known.notes:
            continue
        if _norm(target) in known.variants:
            yield Finding("variant", "link", target, where, f"slug is {known.variants[_norm(target)]}")
        else:
            yield Finding("dead", "link", target, where)


def _exists(path: str) -> bool:
    return os.path.exists(os.path.expanduser(path))


def _clean(path: str) -> str:
    path = re.sub(r"(:\d+(-\d+)?|::\w+|#[\w-]+)+$", "", path.rstrip(".,;:!)\"'"))
    return path.rstrip(".,;:!)\"'")


def missing_path(rest: str, quoted: bool) -> str | None:
    """The missing path starting `rest`, or None. Spaces: any word prefix that exists wins."""
    words = rest.split(" ")
    for n in range(1, min(len(words), 8) + 1):
        if _exists(_clean(" ".join(words[:n]))):
            return None
    name = words[0]
    # A quoted span whose later words still hold a slash is one path with spaces.
    if quoted and len(words) > 1 and "/" in words[1] and not words[1].startswith(("-", "~", "/")):
        name = re.split(r" (?=-|~|&|\|)", rest)[0]
    if PLACEHOLDER.search(name):
        return None
    name = _clean(name)
    if name.endswith(("-", "_")) or name.rstrip("/") in ("~", "/Users") or _exists(name):
        return None  # a prefix such as ~/.claude/skills/market-intel-
    return name


def check_paths(text: str, where: str):
    for line in text.splitlines():
        spans = [(m.start() + 1, m.end() - 1) for m in SPAN.finditer(line)]
        for m in PATH_START.finditer(line):
            end = next((b for a, b in spans if a <= m.start() < b), None)
            rest = re.split(r"[`\"']|\]\(|, ", line[m.start():end])[0].rstrip()
            name = missing_path(rest, quoted=end is not None)
            if name is None:
                continue
            section, note = ("unverified", "mentioned as removed") if REMOVED.search(line) else ("dead", "")
            yield Finding(section, "path", name, where, note)


def check_verbs(text: str, where: str, known: Known):
    code = [m.group(0) for m in FENCE.finditer(text)]
    code += SPAN.findall(FENCE.sub("", text))
    areas = {a for a, _ in known.verbs or ()}
    for chunk in code:
        for area, verbs in MAC.findall(chunk):
            for verb in verbs.split("/"):
                name = f"mac {area} {verb}"
                if known.verbs is None:
                    yield Finding("unverified", "verb", name, where, "mac --help --json failed")
                elif not (area in areas and verb == "*") and (area, verb) not in known.verbs:
                    yield Finding("dead", "verb", name, where)


def check_mcp(text: str, where: str, known: Known):
    for server, tool in MCP.findall(text):
        name = f"mcp__{server}__{tool}"
        if server in known.servers:
            tools = known.servers[server]
            # a trailing _ or an empty tool names a group, not one tool
            if not tool or tool.endswith("_"):
                continue
            if tools is None:
                yield Finding("unverified", "mcp", name, where, "server not listed")
            elif tool not in tools:
                yield Finding("dead", "mcp", name, where, "no such tool")
        elif HARNESS.match(server):
            yield Finding("unverified", "mcp", name, where, "harness server")
        elif not any(where.startswith(d + os.sep) for d in known.scoped.get(server, [])):
            yield Finding("dead", "mcp", f"mcp__{server}__", where, "server not configured")


def check_text(text: str, where: str, known: Known):
    yield from check_links(text, where, known)
    yield from check_paths(text, where)
    yield from check_verbs(text, where, known)
    yield from check_mcp(text, where, known)


def scan(db: Path, docs: list[Path], known: Known) -> list[Finding]:
    con = open_db(db, readonly=True)
    rows = con.execute("SELECT name, body, related, files, docs FROM memories").fetchall()
    con.close()
    known.slugs = {r[0] for r in rows}
    found: set[Finding] = set()
    for name, body, related, files, doc_col in rows:
        where = f"memory:{name}"
        found.update(check_text(body or "", where, known))
        for slug in filter(None, (s.strip() for s in (related or "").split(","))):
            if slug not in known.slugs:
                found.add(Finding("dead", "related", slug, where))
        for entry in f"{files or ''},{doc_col or ''}".split(","):
            entry = entry.strip()
            path = _clean(entry)
            if entry.startswith(("~/", "/")) and not PLACEHOLDER.search(entry) and not _exists(path):
                found.add(Finding("dead", "path", path, where))
    for doc in docs:
        found.update(check_text(doc.read_text(errors="replace"), str(doc), known))
    return sorted(found, key=lambda f: (f.section, f.kind, f.name, f.where))


INTENTIONAL = Path(__file__).with_name("dead_refs_intentional.tsv")


def load_intentional(path: Path = INTENTIONAL) -> list[tuple[str, str, str, str]]:
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return []
    return [tuple(line.split("\t")) for line in lines if line and not line.startswith("#")]


def mark_intentional(findings: list[Finding], entries: list[tuple[str, str, str, str]]) -> list[Finding]:
    """Move listed dead findings to `intentional`. A location ending in a slug matches that slug only."""
    def reason(f: Finding) -> str | None:
        for kind, name, where, why in entries:
            hit = f.where == where if where.startswith("memory:") else where in f.where
            if (f.section, f.kind, f.name) == ("dead", kind, name) and hit:
                return why
        return None

    return [f if (why := reason(f)) is None else Finding("intentional", f.kind, f.name, f.where, why)
            for f in findings]


def render(findings: list[Finding]) -> str:
    grouped = collections.defaultdict(list)
    for f in findings:
        grouped[(f.section, f.kind, f.name, f.note)].append(f.where)
    home = str(Path.home())
    out = []
    for section in ("dead", "variant", "unverified", "intentional"):
        keys = sorted(k for k in grouped if k[0] == section)
        out.append(f"## {section}: {len(keys)}")
        for key in keys:
            _, kind, name, note = key
            where = ", ".join(w.replace(home, "~") for w in grouped[key])
            out.append(f"{kind}\t{name}{f' ({note})' if note else ''}\t{where}")
        out.append("")
    return "\n".join(out)


# ── live sources ──────────────────────────────────────────────────────────────

def default_docs() -> list[Path]:
    seen = {}
    for pattern in DOC_GLOBS:
        for hit in sorted(glob.glob(os.path.expanduser(pattern), recursive=True)):
            seen.setdefault(os.path.realpath(hit), Path(hit))
    return sorted(seen.values())


def vault_notes(vault: Path) -> set[str]:
    names = set()
    for note in _walk(vault):
        rel = note[:-3].lower()
        names.update((rel, rel.rsplit("/", 1)[-1]))
    return names


def mac_verbs() -> set[tuple[str, str]] | None:
    try:
        out = subprocess.run(["mac", "--help", "--json"], capture_output=True, text=True, timeout=60, check=True)
        return {(v["area"], v["verb"]) for v in json.loads(out.stdout)} or None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


async def _list_tools(spec: dict) -> set[str]:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=spec["command"], args=spec.get("args", []), env=spec.get("env") or None)
    with open(os.devnull, "w") as quiet:
        async with stdio_client(params, errlog=quiet) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return {t.name for t in (await session.list_tools()).tools}


async def list_tools(specs: dict) -> dict[str, set[str] | None]:
    """All servers at once; None for one that cannot be listed."""
    async def one(spec: dict) -> set[str] | None:
        if "command" not in spec:
            return None
        try:
            return await asyncio.wait_for(_list_tools(spec), 30)
        except Exception:  # any failure means "cannot verify", never "dead"
            return None

    return dict(zip(specs, await asyncio.gather(*map(one, specs.values()))))


def mcp_servers(home: Path, listing: bool = True) -> tuple[dict, dict]:
    """(globally configured server -> tools, repo-only server -> repo dirs)."""
    config = _load(home / ".claude.json")
    specs = dict(config.get("mcpServers") or {})
    scoped: dict[str, list[str]] = collections.defaultdict(list)
    for repo, project in (config.get("projects") or {}).items():
        for name in project.get("mcpServers") or {}:
            scoped[name].append(repo)
    for path in (home / "workspace").glob("*/.mcp.json"):
        for name in _load(path).get("mcpServers") or {}:
            scoped[name].append(str(path.parent))
    return asyncio.run(list_tools(specs)) if listing else dict.fromkeys(specs), dict(scoped)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", type=Path, default=config.memory_db)
    ap.add_argument("--docs", type=Path, nargs="*", help="check these files instead of the default set")
    ap.add_argument("--vault", type=Path, default=vault_root())
    ap.add_argument("--no-list-tools", action="store_true", help="do not start MCP servers")
    ap.add_argument("--strict", action="store_true", help="exit 1 when anything is dead")
    a = ap.parse_args(argv)
    servers, scoped = mcp_servers(Path.home(), listing=not a.no_list_tools)
    known = Known(notes=vault_notes(a.vault), verbs=mac_verbs(), servers=servers, scoped=scoped)
    findings = mark_intentional(scan(a.db, default_docs() if a.docs is None else a.docs, known), load_intentional())
    print(render(findings))
    return 1 if a.strict and any(f.section == "dead" for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
