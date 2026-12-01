"""Commands that restic runs to get the data of a stdin backup (`--stdin-from-command`). Not for people: they write the
data to stdout, and their exit code decides whether there is a snapshot."""

import argparse
import sqlite3
import sys
from collections.abc import Mapping
from urllib.parse import quote

from backup.docker.client import DockerSource, DockerUnavailableError

EXEC_FAILED = 125


def add_parsers(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:  # pyright: ignore[reportPrivateUsage]
    run = commands.add_parser("_exec", help=argparse.SUPPRESS)
    run.add_argument("container")
    run.add_argument("--user")
    run.add_argument("argv", nargs=argparse.REMAINDER)
    database = commands.add_parser("_sqlite", help=argparse.SUPPRESS)
    database.add_argument("path")


def run_exec(container: str, user: str | None, command: list[str], env: Mapping[str, str]) -> int:
    """Run a command in a container, with its output as ours."""
    argv = command[1:] if command and command[0] == "--" else command
    if not argv:
        sys.stderr.write("no command to run\n")
        return EXEC_FAILED
    try:
        source = DockerSource(env)
        try:
            return source.exec_stream(container, argv, user=user, out=sys.stdout.buffer, err=sys.stderr.buffer)
        finally:
            source.close()
    except DockerUnavailableError as error:
        sys.stderr.write(f"can't reach Docker: {error}\n")
    except BrokenPipeError:
        sys.stderr.write("the backup was stopped\n")
    except Exception as error:
        sys.stderr.write(f"can't run the command in {container}: {error}\n")
    return EXEC_FAILED


def run_sqlite(path: str) -> int:
    """A consistent copy of a SQLite database, as a database file. It is read through SQLite's backup API (which is safe
    while the app writes, also in WAL mode, and works on a read-only mount), and held in memory while it is sent."""
    try:
        source = sqlite3.connect(f"file:{quote(path)}?mode=ro", uri=True, timeout=30)
        try:
            copy = sqlite3.connect(":memory:")
            source.backup(copy)
            data = copy.serialize()
            copy.close()
        finally:
            source.close()
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    except sqlite3.Error as error:
        sys.stderr.write(f"can't read the database {path}: {error}\n")
        return 1
    except BrokenPipeError:
        sys.stderr.write("the backup was stopped\n")
        return 1
    return 0
