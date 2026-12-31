"""Stdin backups: what to run in the container, and how a snapshot of its output is made and restored.

The command runs in the container, as `docker exec`, and reads any credentials from the environment of that container,
so the backup container never sees them. Its output is the backup: it is streamed into
`restic backup --stdin-from-command`, so there are no temporary files, and the exit code of the command decides whether
a snapshot is made at all. The command restic runs is `backup _exec`, our own helper that streams a `docker exec`.
The presets (`mariadb`, `mysql`, `postgres`, `sqlite:<path>`) are ready-made commands for databases.
"""

import logging
import os
import posixpath
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass

from backup.errors import ConfigError
from backup.helper import helper_argv
from backup.ownership import Ownership
from backup.restic import job_tag
from backup.snapshots import owner_tags, source_tag, stdin_tag

log = logging.getLogger("backup")

SQL_PRESETS = ("mariadb", "mysql", "postgres")

# The extension of the file in the snapshot, unless `backup.stdin.file-extension` says otherwise
DEFAULT_EXTENSION = "bin"
PRESET_EXTENSIONS = {"mariadb": "sql", "mysql": "sql", "postgres": "sql"}

# Credentials from the environment of the container, as its image documents them. An empty password is tried too
# (the official images allow that, and then the local socket needs none).
_MYSQL_ENV = 'pw="${MARIADB_ROOT_PASSWORD:-$MYSQL_ROOT_PASSWORD}"; if [ -n "$pw" ]; then export MYSQL_PWD="$pw"; fi; '
_PG_ENV = 'if [ -n "$POSTGRES_PASSWORD" ]; then export PGPASSWORD="$POSTGRES_PASSWORD"; fi; '
_PG_USER = '"${POSTGRES_USER:-postgres}"'

_DUMP = {
    "mariadb": _MYSQL_ENV + "exec mariadb-dump -u root --all-databases --single-transaction --routines --events",
    "mysql": _MYSQL_ENV + "exec mysqldump -u root --all-databases --single-transaction --routines --events",
    "postgres": _PG_ENV + f"exec pg_dumpall -U {_PG_USER}",
}
_RESTORE = {
    "mariadb": _MYSQL_ENV + "exec mariadb -u root",
    "mysql": _MYSQL_ENV + "exec mysql -u root",
    # The dump creates the roles and databases, which exist when it is restored into the server it came from. psql
    # carries on after those errors, and the output of the statements isn't of interest.
    "postgres": _PG_ENV + f"exec psql -U {_PG_USER} -d postgres -q -o /dev/null",
}


@dataclass(frozen=True)
class StdinPlan:
    """What to run to make the dump, and how the snapshot of it is named and tagged."""

    kind: str
    # What restic runs: the helper of ours that produces the dump on its stdout
    argv: tuple[str, ...]
    # The name of the dump in the snapshot
    filename: str
    tags: tuple[str, ...]


def preset_of(value: str) -> str:
    """`sqlite:/data/app.db` is `sqlite`."""
    return value.split(":", 1)[0]


def exec_argv(container: str, shell_command: str, user: str | None = None) -> tuple[str, ...]:
    """`backup _exec`: runs a command in a container and writes its output to stdout, with its exit code."""
    user_args = ("--user", user) if user else ()
    return (sys.executable, "-m", "backup", "_exec", *user_args, container, "--", "sh", "-c", shell_command)


def plan_stdin(
    job: str,
    container: str | None,
    preset: str | None,
    command: str | None,
    sqlite_local: str | None,
    extension: str | None = None,
    helper: str | None = None,
) -> StdinPlan:
    """`preset` is `mariadb`, `postgres`, `sqlite:<path>` and so on, `command` the custom command. For sqlite,
    `sqlite_local` is where the backup container sees the database, or the container `helper` when the database is read
    in a helper container with its mounts. `extension` is the one the user set, if any."""
    tags = [job_tag(job)]
    if command is not None:
        if container is None:
            raise ConfigError("a stdin command runs in the container, which isn't there")
        filename = f"/{job}.{extension or DEFAULT_EXTENSION}"
        return StdinPlan("command", exec_argv(container, command), filename, (*tags, stdin_tag("command")))
    assert preset is not None
    kind = preset_of(preset)
    if kind == "sqlite":
        target = preset.split(":", 1)[1]
        if sqlite_local is None:
            raise ConfigError(f"{target} isn't mounted into the backup container")
        # Stored under its own name, so that restoring it puts it back where it was
        filename = f"/{posixpath.basename(target)}"
        reader = (sys.executable, "-m", "backup", "_sqlite", sqlite_local)
        return StdinPlan(
            "sqlite",
            (*helper_argv(helper), *reader) if helper else reader,
            filename,
            (*tags, stdin_tag("sqlite"), source_tag(filename, target)),
        )
    if container is None:
        raise ConfigError("a database preset runs in the container, which isn't there")
    filename = f"/{job}.{extension or PRESET_EXTENSIONS[kind]}"
    return StdinPlan(kind, exec_argv(container, _DUMP[kind]), filename, (*tags, stdin_tag(kind)))


def database_owner_tags(database: str, helper: str | None, env: Mapping[str, str]) -> tuple[str, ...]:
    """The tags that say who a SQLite database belongs to, for a restore on a new host. `database` is where the backup
    container sees it, or a helper container with the mounts of `helper`. Not knowing it doesn't stop the backup."""
    try:
        if helper is None:
            return owner_tags(Ownership.of(database), Ownership.of(os.path.dirname(database)))
        argv = [*helper_argv(helper), sys.executable, "-m", "backup", "_owner", database]
        own = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
        done = subprocess.run(  # noqa: S603
            argv, env={**own, **env}, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=False
        )
        problem = done.stderr.strip() or f"exit code {done.returncode}"
        owners = [owner for text in done.stdout.split() if (owner := Ownership.parse(text))]
        if done.returncode == 0 and len(owners) == 2:
            return owner_tags(owners[0], owners[1])
    except OSError as error:
        problem = str(error.strerror)
    except subprocess.TimeoutExpired:
        problem = "no answer within 60s"
    log.warning("The owner of the database isn't recorded in its snapshot: %s", problem)
    return ()


def restore_shell(kind: str, custom: str | None) -> str | None:
    """The command that reads the backup on stdin, for the preset or `backup.stdin.restore`. None if there is none."""
    if kind in _RESTORE:
        return _RESTORE[kind]
    if kind == "command":
        return custom
    return None
