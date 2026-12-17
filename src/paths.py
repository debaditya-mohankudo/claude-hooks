"""Import-light path defaults for the `mac memory` child process.

src/config.py builds a pydantic BaseSettings, whose import costs ~150 ms. The
memory tools and the logger need only three paths, so they resolve them here
from the same CLAUDE_HOOKS_* env vars and defaults config.py uses. A `.env`
file is not read here; set the env var instead. Keep in step with config.py.
"""
import os
from pathlib import Path


def claude_db_dir() -> Path:
    return Path(os.environ.get("CLAUDE_HOOKS_CLAUDE_DB_DIR") or Path.home() / ".claude")


def memory_db_path() -> Path:
    env = os.environ.get("CLAUDE_HOOKS_MEMORY_DB")
    return Path(env) if env else Path.home() / ".claude" / "MEMORY.sqlite"
