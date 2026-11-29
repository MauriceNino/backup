"""Database dumps: what to run in the container, and how a snapshot of a dump is made and restored.

The dump command runs in the container of the database, as `docker exec`, and reads the credentials from the
environment of that container, so the backup container never sees them. Its output is the backup: it is streamed into
`restic backup --stdin-from-command`, so there are no temporary files, and the exit code of the dump decides whether
a snapshot is made at all. The command restic runs is `backup _exec`, our own helper that streams a `docker exec`.
"""

import posixpath
import sys
from dataclasses import dataclass

from backup.errors import ConfigError
from backup.restic import job_tag
from backup.snapshots import dump_tag, source_tag

SQL_PRESETS = ("mariadb", "mysql", "postgres")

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
class DumpPlan:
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


def plan_dump(
    job: str, container: str | None, dump: str | None, command: str | None, sqlite_local: str | None
) -> DumpPlan:
    """`dump` is the preset (`mariadb`, `postgres`, `sqlite:<path>`), `command` the custom dump command. For sqlite,
    `sqlite_local` is where the backup container sees the database."""
    tags = [job_tag(job)]
    if command is not None:
        if container is None:
            raise ConfigError("a dump command runs in the container, which isn't there")
        return DumpPlan("command", exec_argv(container, command), f"/{job}.sql", (*tags, dump_tag("command")))
    assert dump is not None
    kind = preset_of(dump)
    if kind == "sqlite":
        target = dump.split(":", 1)[1]
        if sqlite_local is None:
            raise ConfigError(f"{target} isn't mounted into the backup container")
        # Stored under its own name, so that restoring it puts it back where it was
        filename = f"/{posixpath.basename(target)}"
        return DumpPlan(
            "sqlite",
            (sys.executable, "-m", "backup", "_sqlite", sqlite_local),
            filename,
            (*tags, dump_tag("sqlite"), source_tag(filename, target)),
        )
    if container is None:
        raise ConfigError("a database dump runs in the container, which isn't there")
    return DumpPlan(kind, exec_argv(container, _DUMP[kind]), f"/{job}.sql", (*tags, dump_tag(kind)))


def restore_shell(kind: str, custom: str | None) -> str | None:
    """The command that reads a dump on stdin, for the preset or `backup.dump.restore`. None if there is none."""
    if kind in _RESTORE:
        return _RESTORE[kind]
    if kind == "command":
        return custom
    return None
