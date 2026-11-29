"""restic as a subprocess. Credentials only travel through the environment of the process, never the command line."""

import json
import logging
import os
import re
import signal
import subprocess
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from backup.config.model import Location
from backup.config.types import Retention

log = logging.getLogger("backup")

# Snapshots are made on behalf of the backup container whatever its hostname is, so they group and restore the same
# after the container is recreated or moved
HOST = "backup"
EXIT_INCOMPLETE = 3
EXIT_NO_REPOSITORY = 10
_PASSTHROUGH = ("PATH", "HOME", "TMPDIR", "TZ", "LANG", "SSL_CERT_FILE", "SSL_CERT_DIR", "RESTIC_CACHE_DIR")
_GLOB = re.compile(r"([*?\[\]\\])")


class ResticError(Exception):
    """restic failed. The message is what it printed, without any secrets of ours."""


def job_tag(job: str) -> str:
    return f"job:{job}"


def restic_env(location: Location, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for one location: nothing from other locations, and none of the `BACKUP_*` settings."""
    environ = os.environ if environ is None else environ
    env = {key: environ[key] for key in _PASSTHROUGH if key in environ}
    env.update(location.env)
    env["RESTIC_REPOSITORY"] = location.repository
    if location.password_file:
        env["RESTIC_PASSWORD_FILE"] = location.password_file
    elif location.password:
        env["RESTIC_PASSWORD"] = location.password
    return env


def translate_excludes(patterns: Sequence[str], roots: Sequence[str]) -> list[str]:
    """`backup.exclude` patterns are relative to the backed-up paths, restic matches them against whole paths.

    A pattern without a `/` (`*.jar`, `cache`) matches at any depth in both, so it stays. A pattern with one
    (`plugins/*.jar`) is anchored at the backed-up path, so it is written out for each root. `!` re-includes keep their
    place in the order, which is what makes `*.jar` followed by `!plugins/*.jar` work.
    """
    result: list[str] = []
    for pattern in patterns:
        negate = pattern.startswith("!")
        body = pattern[1:] if negate else pattern
        if "/" not in body.rstrip("/"):
            result.append(pattern)
            continue
        for root in roots:
            escaped = _GLOB.sub(lambda match: "\\" + match.group(1), root.rstrip("/"))
            anchored = f"{escaped}/{body.lstrip('/')}"
            result.append(("!" if negate else "") + anchored)
    return result


@dataclass(frozen=True)
class BackupOutcome:
    snapshot_id: str | None
    data_added: int | None = None
    # Set when the snapshot is there but incomplete (some files couldn't be read)
    warning: str | None = None


@dataclass
class _Completed:
    code: int
    stdout: list[str] = field(default_factory=lambda: [])
    stderr: str = ""


def _run(args: Sequence[str], env: Mapping[str, str], cancel: threading.Event | None) -> _Completed:
    try:
        process = subprocess.Popen(  # noqa: S603
            ["restic", *args],  # noqa: S607
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            env=dict(env),
            text=True,
            errors="replace",
        )
    except OSError as error:
        raise ResticError(f"can't run restic: {error.strerror}") from None
    done = _Completed(0)
    assert process.stdout is not None
    assert process.stderr is not None

    def read_stdout() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            # Progress is a line per second, only the rest is of interest
            if '"message_type":"status"' not in line:
                done.stdout.append(line.rstrip("\n"))

    def read_stderr() -> None:
        assert process.stderr is not None
        done.stderr = process.stderr.read()

    readers = [threading.Thread(target=read_stdout, daemon=True), threading.Thread(target=read_stderr, daemon=True)]
    for reader in readers:
        reader.start()
    interrupted = False
    while True:
        try:
            done.code = process.wait(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            if cancel is not None and cancel.is_set() and not interrupted:
                interrupted = True
                # Like Ctrl-C: restic stops cleanly and removes its lock
                process.send_signal(signal.SIGINT)
    for reader in readers:
        reader.join()
    return done


def _messages(lines: Sequence[str]) -> list[dict[str, Any]]:
    """The JSON objects among the lines of restic's output."""
    messages: list[dict[str, Any]] = []
    for line in lines:
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict):
            messages.append(cast("dict[str, Any]", data))
    return messages


def _problem(done: _Completed) -> str:
    """What restic complained about, from its JSON errors or plain stderr."""
    found: list[str] = []
    for message in _messages(done.stdout):
        kind = message.get("message_type")
        if kind == "exit_error":
            found.append(str(message.get("message", "")))
        elif kind == "error":
            error = message.get("error")
            found.append(str(cast("dict[str, Any]", error).get("message", "")) if isinstance(error, dict) else "")
    text = "; ".join(m for m in found if m) or done.stderr.strip() or "no message"
    return text if len(text) < 800 else text[:800] + "..."


class Repository:
    """One location, for one process. All restic calls of a run go through it."""

    def __init__(self, name: str, location: Location, cancel: threading.Event | None = None) -> None:
        self.name = name
        self._env = restic_env(location)
        self._cancel = cancel

    def _call(self, *args: str) -> _Completed:
        return _run(args, self._env, self._cancel)

    def ensure(self) -> None:
        """Create the repository on first use."""
        done = self._call("cat", "config", "--quiet")
        if done.code == 0:
            return
        if done.code != EXIT_NO_REPOSITORY:
            raise ResticError(f"can't open the repository of {self.name}: {_problem(done)}")
        log.info("Creating the repository of %s", self.name)
        init = self._call("init", "--quiet")
        if init.code != 0:
            raise ResticError(f"can't create the repository of {self.name}: {_problem(init)}")

    def backup_paths(self, paths: Sequence[str], excludes: Sequence[str], tags: Sequence[str]) -> BackupOutcome:
        args = ["backup", "--json", "--host", HOST]
        for tag in tags:
            args += ["--tag", tag]
        args += [f"--exclude={pattern}" for pattern in excludes]
        args += ["--", *paths]
        done = self._call(*args)
        return self._outcome(done, "backup")

    def _outcome(self, done: _Completed, what: str) -> BackupOutcome:
        summaries = [m for m in _messages(done.stdout) if m.get("message_type") == "summary"]
        summary = summaries[-1] if summaries else {}
        snapshot, added = summary.get("snapshot_id"), summary.get("data_added")
        outcome = BackupOutcome(
            snapshot if isinstance(snapshot, str) else None, added if isinstance(added, int) else None
        )
        if done.code == 0:
            return outcome
        if done.code == EXIT_INCOMPLETE and outcome.snapshot_id:
            return BackupOutcome(outcome.snapshot_id, outcome.data_added, _problem(done))
        raise ResticError(f"restic {what} failed: {_problem(done)}")

    def forget(self, job: str, retention: Retention) -> None:
        """Apply the retention of this job here. Grouping by tags keeps jobs from touching each other's snapshots."""
        if retention.is_empty:
            return
        done = self._call("forget", "--tag", job_tag(job), "--group-by", "tags", *retention.restic_args(), "--quiet")
        if done.code != 0:
            raise ResticError(f"restic forget failed: {_problem(done)}")
