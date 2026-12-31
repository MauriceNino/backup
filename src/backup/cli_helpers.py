"""Commands that other commands run: restic runs some to get the data of a stdin backup (`--stdin-from-command`), and
the helper containers that read data run others. Not for people: they write the data to stdout, and their exit code
decides whether there is a snapshot."""

import argparse
import os
import signal
import sqlite3
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from types import FrameType
from urllib.parse import quote

from backup.docker.client import DockerSource, DockerUnavailableError
from backup.helper import HELPER_DATA, decode_payload, encode_payload, forwarded_env
from backup.ownership import Ownership
from backup.restic import ResticError, restic_restore
from backup.restore.plan import RestoreError
from backup.restore.run import RESTORE_ERROR, plan_from_json
from backup.restore.swap import restore_in_place

EXEC_FAILED = 125


def add_parsers(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:  # pyright: ignore[reportPrivateUsage]
    run = commands.add_parser("_exec", help=argparse.SUPPRESS)
    run.add_argument("container")
    run.add_argument("--user")
    run.add_argument("argv", nargs=argparse.REMAINDER)
    database = commands.add_parser("_sqlite", help=argparse.SUPPRESS)
    database.add_argument("path")
    owner = commands.add_parser("_owner", help=argparse.SUPPRESS)
    owner.add_argument("path")
    helper = commands.add_parser("_helper", help=argparse.SUPPRESS)
    helper.add_argument("--forward-env", action="store_true")
    helper.add_argument("--writable", action="store_true")
    helper.add_argument("container")
    helper.add_argument("argv", nargs=argparse.REMAINDER)
    commands.add_parser("_entry", help=argparse.SUPPRESS)
    apply = commands.add_parser("_apply_restore", help=argparse.SUPPRESS)
    apply.add_argument("plan")


def run_helper(container: str, command: list[str], *, forward_env: bool, writable: bool, env: Mapping[str, str]) -> int:
    """Run a command in a helper container that has the mounts of `container`, with its output and exit code as ours.
    The container is removed afterwards. Where the environment goes, see `backup.helper`."""
    argv = command[1:] if command and command[0] == "--" else command
    if not argv:
        sys.stderr.write("no command to run\n")
        return EXEC_FAILED
    payload = encode_payload(argv, forwarded_env(env) if forward_env else {})
    try:
        source = DockerSource(env)
    except DockerUnavailableError as error:
        sys.stderr.write(f"can't reach Docker: {error}\n")
        return EXEC_FAILED
    created: list[str] = []
    interrupted = threading.Event()

    def stop_it() -> None:
        # Like Ctrl-C: restic stops cleanly and removes its lock
        try:
            source.signal_helper(created[0], "SIGINT")
        except Exception as error:
            sys.stderr.write(f"can't stop the helper container: {error}\n")

    def interrupt(_signum: int, _frame: FrameType | None) -> None:
        interrupted.set()
        if created:
            stop_it()

    def on_created(identifier: str) -> None:
        created.append(identifier)
        if interrupted.is_set():
            stop_it()

    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    try:
        return source.run_helper(
            container, payload, sys.stdout.buffer, sys.stderr.buffer, on_created, writable=writable
        )
    except BrokenPipeError:
        sys.stderr.write("the backup was stopped\n")
        if created:
            stop_it()
    except Exception as error:
        sys.stderr.write(f"can't run the command in a helper container for {container}: {error}\n")
    finally:
        source.close()
    return EXEC_FAILED


def _with_absolute_paths(env: Mapping[str, str]) -> dict[str, str]:
    """`env` with the repository and the password file as absolute paths, so restic can start in another folder."""
    result = dict(env)
    if repository := result.get("RESTIC_REPOSITORY"):
        path = repository.removeprefix("local:")
        # Only what exists is a path, `s3:…` and the like stay
        if os.path.exists(path):
            result["RESTIC_REPOSITORY"] = os.path.abspath(path)
    if password_file := result.get("RESTIC_PASSWORD_FILE"):
        result["RESTIC_PASSWORD_FILE"] = os.path.abspath(password_file)
    return result


def run_entry() -> int:
    """The start of a helper container: reads the command and its environment from the first line of stdin and becomes
    that command, so it is the main process of the container and gets its signals."""
    try:
        argv, extra = decode_payload(sys.stdin.buffer.readline())
    except ValueError as error:
        sys.stderr.write(f"{error}\n")
        return EXEC_FAILED
    try:
        # A backup names its paths relative to the data folder. Only restic starts in there: Python would import modules
        # from the folder it starts in.
        env = {**os.environ, **extra}
        if argv[0] == "restic" and os.path.isdir(HELPER_DATA):
            env = _with_absolute_paths(env)
            os.chdir(HELPER_DATA)
        os.execvpe(argv[0], argv, env)  # noqa: S606
    except OSError as error:
        sys.stderr.write(f"can't run {argv[0]}: {error.strerror}\n")
    return EXEC_FAILED


def run_apply_restore(plan: str) -> int:
    """Restore in place, in a helper container: restic restores into a staging folder, and when that worked the data is
    swapped. Prints the number of files restored. The reason of a failure follows `RESTORE_ERROR`."""
    last = [0.0]

    def progress(fraction: float) -> None:
        # About every 10 seconds, so a long restore shows it is alive
        if time.monotonic() - last[0] >= 10:
            last[0] = time.monotonic()
            sys.stderr.write(f"  {fraction * 100:.0f}%\n")
            sys.stderr.flush()

    def restore(snapshot: str, folder: str, target: str, includes: Sequence[str], excludes: Sequence[str]) -> int:
        return restic_restore(os.environ, None, snapshot, folder, target, includes, progress, excludes)

    try:
        files = restore_in_place(plan_from_json(plan), restore)
    except (ResticError, RestoreError, OSError, ValueError, KeyError) as error:
        sys.stderr.write(f"{RESTORE_ERROR}{error}\n")
        return 1
    sys.stdout.write(f"{files}\n")
    return 0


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


def run_owner(path: str) -> int:
    """Prints who a file and the folder around it belong to, for `stdin.database_owner_tags`."""
    try:
        sys.stdout.write(f"{Ownership.of(path)} {Ownership.of(os.path.dirname(path))}\n")
    except OSError as error:
        sys.stderr.write(f"can't read the owner of {path}: {error.strerror}\n")
        return 1
    return 0
