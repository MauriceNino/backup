import sqlite3
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from backup.docker.client import read_frames


class Socket:
    def __init__(self, data: bytes, chunk: int) -> None:
        self.data, self.chunk = data, chunk

    def recv(self, count: int) -> bytes:
        taken, self.data = self.data[: min(count, self.chunk)], self.data[min(count, self.chunk) :]
        return taken


def frame(stream: int, payload: bytes) -> bytes:
    return struct.pack(">BxxxL", stream, len(payload)) + payload


def test_frames_are_read_across_any_split_of_the_data() -> None:
    data = frame(1, b"hello ") + frame(2, b"oops") + frame(1, b"") + frame(1, b"x" * 70000)

    for chunk in (1, 7, 8, 100000):
        frames = list(read_frames(Socket(data, chunk)))
        assert [(s, len(p)) for s, p in frames] == [(1, 6), (2, 4), (1, 0), (1, 70000)]
        assert frames[0][1] == b"hello "


def test_a_cut_off_frame_ends_the_stream() -> None:
    assert list(read_frames(Socket(frame(1, b"abcdef")[:11], 100))) == [(1, b"abc")]
    assert list(read_frames(Socket(b"\x01\x00", 100))) == []


def run_sqlite(path: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run([sys.executable, "-m", "backup", "_sqlite", str(path)], capture_output=True, check=False)


def test_sqlite_helper_writes_a_consistent_copy_of_a_live_wal_database(tmp_path: Path) -> None:
    path = tmp_path / "app.db"
    writer = sqlite3.connect(path)
    writer.execute("pragma journal_mode=wal")
    writer.execute("create table t(i integer, s text)")
    writer.executemany("insert into t values (?, ?)", [(i, "x" * 50) for i in range(500)])
    writer.commit()
    writer.execute("insert into t values (999, 'uncommitted')")  # in the log, not committed

    done = run_sqlite(path)

    assert done.returncode == 0, done.stderr
    # the copy keeps the journal mode of the original (WAL), so it is opened as a file
    (tmp_path / "copy.db").write_bytes(done.stdout)
    copy = sqlite3.connect(tmp_path / "copy.db")
    assert copy.execute("select count(*) from t").fetchone() == (500,)
    assert copy.execute("pragma integrity_check").fetchone() == ("ok",)
    assert copy.execute("pragma journal_mode").fetchone() == ("wal",)
    copy.close()
    writer.close()


def test_sqlite_helper_does_not_change_the_database(tmp_path: Path) -> None:
    path = tmp_path / "app.db"
    connection = sqlite3.connect(path)
    connection.execute("create table t(i)")
    connection.commit()
    connection.close()
    before = path.read_bytes()

    run_sqlite(path)

    assert path.read_bytes() == before


def test_sqlite_helper_fails_for_a_missing_or_foreign_file(tmp_path: Path) -> None:
    missing = run_sqlite(tmp_path / "nope.db")
    (tmp_path / "text.db").write_text(
        "this is not a database, but it is long enough to look at" * 100, encoding="utf-8"
    )
    foreign = run_sqlite(tmp_path / "text.db")

    for done in (missing, foreign):
        assert done.returncode == 1
        assert done.stdout == b""
        assert b"can't read the database" in done.stderr


def test_the_helper_commands_are_dispatched(monkeypatch: pytest.MonkeyPatch) -> None:
    from backup import cli_helpers
    from backup.cli import main
    from backup.stdin import exec_argv

    seen: list[tuple[str, str | None, list[str]]] = []

    def fake(container: str, user: str | None, argv: list[str], env: object) -> int:
        del env
        seen.append((container, user, argv))
        return 7

    monkeypatch.setattr(cli_helpers, "run_exec", fake)

    # the command line that the dump runs, as restic starts it
    assert main(list(exec_argv("shop-db-1", "echo hi", user="root")[3:]), {}) == 7
    assert seen == [("shop-db-1", "root", ["sh", "-c", "echo hi"])]
