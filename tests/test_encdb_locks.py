"""Vendored copy of cli-graph tests/test_encdb_locks.py, plus memory_connection().

Opening a database again must not drop the locks this process already holds on it (task:675629ed).

POSIX locks belong to the process: closing any descriptor on the file releases the locks SQLite
holds for every other connection. The next process to close then deletes the WAL, and later writes
return ok but never reach disk. Both effects are only visible from a separate process.
"""
import sqlite3
import subprocess
import sys

import pytest

from langchain_learning.memory_conn import memory_connection
from src import encdb

KEY = "ab" * 32

WRITE_AND_CLOSE = """
import sqlite3, sys
con = sqlite3.connect(sys.argv[1])
con.execute("INSERT INTO t VALUES ('other')")
con.commit()
con.close()
"""
COUNT_HELD = """
import sqlite3, sys
print(sqlite3.connect(sys.argv[1]).execute("SELECT count(*) FROM t WHERE x='held'").fetchone()[0])
"""
# SQLite's shared-lock byte range; an exclusive lock on it succeeds only when nobody holds it.
SHARED_LOCK = """
import fcntl, sys
with open(sys.argv[1], "r+b") as f:
    try:
        fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB, 510, 0x40000002)
        print("free")
    except OSError:
        print("held")
"""


def _run(code, path):
    return subprocess.run([sys.executable, "-c", code, str(path)],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def plain(tmp_path):
    path = tmp_path / "plain.sqlite"
    held = sqlite3.connect(path)
    held.execute("PRAGMA journal_mode=WAL")
    held.execute("CREATE TABLE t (x)")
    held.commit()
    yield path, held
    held.close()


@pytest.fixture
def ciphertext(tmp_path, monkeypatch):
    apsw = pytest.importorskip("apsw")
    keyfile = tmp_path / "memory.key"
    keyfile.write_text(KEY)
    monkeypatch.setattr(encdb, "KEY_FILE", keyfile)
    monkeypatch.setattr(encdb, "DERIVED_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(encdb, "_key_cache", {})
    path = tmp_path / "enc.sqlite"
    raw = apsw.Connection(str(path))
    raw.pragma("cipher", "sqlcipher")
    raw.pragma("hexkey", KEY)
    raw.execute("PRAGMA journal_mode=WAL").fetchall()
    raw.execute("CREATE TABLE t (x)").fetchall()
    raw.close()
    held = encdb.open_db(path)
    held.execute("INSERT INTO t VALUES ('first')")
    held.commit()
    yield path, held
    held.close()


@pytest.mark.parametrize("readonly", [False, True])
def test_a_plain_write_reaches_disk_after_a_second_open(plain, readonly):
    path, held = plain
    encdb.open_db(path, readonly=readonly).close()
    _run(WRITE_AND_CLOSE, path)
    held.execute("INSERT INTO t VALUES ('held')")
    held.commit()
    assert _run(COUNT_HELD, path) == "1"


@pytest.mark.parametrize("cached_key", [False, True])
def test_ciphertext_keeps_its_lock_and_wal_after_a_second_open(ciphertext, cached_key):
    """Asserts the lock: apsw 3.54 leaves the WAL alone when it closes, so a write is not lost there."""
    path, held = ciphertext
    if not cached_key:
        for entry in encdb.DERIVED_CACHE_DIR.iterdir():
            entry.unlink()
    wal = path.with_name(path.name + "-wal")
    before = wal.stat().st_ino
    assert _run(SHARED_LOCK, path) == "held"
    second = encdb.open_db(path)
    second.execute("SELECT * FROM t").fetchall()
    second.close()
    assert _run(SHARED_LOCK, path) == "held"
    assert wal.stat().st_ino == before
    held.execute("INSERT INTO t VALUES ('held')")
    held.commit()
    fresh = encdb.open_db(path, readonly=True)
    assert fresh.execute("SELECT count(*) FROM t WHERE x='held'").fetchone() == (1,)
    fresh.close()


def test_a_header_change_and_a_replaced_file_are_seen(tmp_path):
    """The descriptor is kept, the bytes are not: an empty file that gains a schema, or a path
    that now names another file, must be judged by what is there now."""
    path = tmp_path / "a.sqlite"
    path.touch()
    assert encdb.is_plain(path)
    path.write_bytes(b"\x01" * 32)
    assert not encdb.is_plain(path)
    other = tmp_path / "b.sqlite"
    other.write_bytes(encdb.PLAIN_HEADER)
    other.replace(path)
    assert encdb.is_plain(path)


def test_overlapping_memory_connections_keep_the_outer_write(plain):
    """Two hook requests on MEMORY.sqlite at once: the second must not cost the first its write."""
    path, setup = plain
    setup.close()
    with memory_connection(path) as outer:
        outer.execute("SELECT count(*) FROM t").fetchone()
        with memory_connection(path) as inner:
            inner.execute("SELECT count(*) FROM t").fetchone()
        _run(WRITE_AND_CLOSE, path)
        outer.execute("INSERT INTO t VALUES ('held')")
        outer.commit()
        assert _run(COUNT_HELD, path) == "1"


def test_memory_connection_does_not_read_the_file_to_choose_a_path(plain, monkeypatch):
    path, _ = plain
    calls = []
    real = encdb.is_plain
    monkeypatch.setattr(encdb, "is_plain", lambda p: calls.append(p) or real(p))
    with memory_connection(path) as conn:
        conn.execute("SELECT count(*) FROM t").fetchone()
    assert len(calls) == 1  # open_db's own check, through the kept descriptor
