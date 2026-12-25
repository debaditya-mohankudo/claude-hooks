"""Central DB path config for claude-hooks.

All database paths live here. Other configs import from this module.

Environment variables (all optional, prefix CLAUDE_HOOKS_):
    CLAUDE_HOOKS_CLAUDE_DB_DIR   override ~/.claude DB directory (tool_hints, log)
    CLAUDE_HOOKS_ICLOUD_DB_DIR   override iCloud Databases directory (JSON stores only)
    CLAUDE_HOOKS_MEMORY_DB       override MEMORY.sqlite path
"""
from pathlib import Path

from pydantic import Field, computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict

_ICLOUD_DEFAULT = Path.home() / "Library/Mobile Documents/com~apple~CloudDocs/Databases"
_CLAUDE_DIR_DEFAULT = Path.home() / ".claude"


class _Config(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CLAUDE_HOOKS_",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        frozen=True,
    )

    icloud_db_dir: Path = Field(default=_ICLOUD_DEFAULT)
    claude_db_dir: Path = Field(default=_CLAUDE_DIR_DEFAULT)
    memory_db: Path = Field(default=_CLAUDE_DIR_DEFAULT / "MEMORY.sqlite")

    # Per-prompt memory retrieval on UserPromptSubmit, for prompts over five words (load_memories.skip_reason).
    # Off 2026-12-05 to 12-25 for its context cost; back on because sessions rarely searched unprompted (task:8ee9410f).
    # Turn off with CLAUDE_HOOKS_MEMORY_PROMPT_INJECT=0 (or flip this) and restart the hook server.
    memory_prompt_inject: bool = Field(default=True)

    # One-line pointers listed after the top note, which alone is injected in full; prompts of five words
    # or fewer get pointers only (task:4890cabe). 0 restores memory_top_n full notes and nothing for short
    # prompts: set CLAUDE_HOOKS_MEMORY_POINTERS=0 and restart the hook server.
    memory_pointers: int = Field(default=9, ge=0)

    # Memory scoring tunables (override via CLAUDE_HOOKS_MEMORY_* env vars)
    memory_top_n: int = Field(default=3)
    memory_tag_weight: float = Field(default=3.0)
    memory_slug_weight: float = Field(default=0.5)
    memory_mismatch_decay: float = Field(default=0.8)
    memory_mismatch_floor: float = Field(default=0.4)
    memory_body_weight: float = Field(default=1.0)
    memory_recency_boost: float = Field(default=1.2)
    memory_recency_penalty: float = Field(default=0.8)
    memory_recency_boost_days: int = Field(default=30)
    memory_recency_penalty_days: int = Field(default=180)
    memory_min_keyword_score: float = Field(default=0.2)

    @computed_field
    @property
    def tool_hints_db(self) -> Path:
        # task:62ea0ea5 moved this off iCloud — a hot-path SQLite file under
        # iCloud sync is a known source of transient read locks / EDEADLK.
        return self.claude_db_dir / "tool_hints.sqlite"

    @computed_field
    @property
    def log_db(self) -> Path:
        # task:62ea0ea5 moved this off iCloud (row written on every log line).
        return self.claude_db_dir / "claude_hooks.sqlite"

    @computed_field
    @property
    def memory_scoring_json(self) -> Path:
        # Stays on iCloud: JSON, not a hot SQLite file, and cross-machine sync
        # of the scoring tunables is still wanted (task:62ea0ea5).
        return self.icloud_db_dir / "memory_scoring.json"

    @property
    def memory_valid_types(self) -> list[str]:
        return ["feedback", "user", "project", "reference"]


config = _Config()
