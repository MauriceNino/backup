"""restic as a subprocess. Credentials only travel through the environment of the process, never the command line."""

import json
import logging
import os
import posixpath
import re
import shlex
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from backup.config.model import Location
from backup.config.types import Retention
from backup.helper import HELPER_DATA, helper_argv
from backup.ownership import Ownership
from backup.snapshots import FILES_TAG, SnapshotInfo, parse_snapshots, stdin_tag

log = logging.getLogger("backup")

# Snapshots are made on behalf of the backup container whatever its hostname is, so they group and restore the same
# after the container is recreated or moved
HOST = "backup"
EXIT_INCOMPLETE = 3
EXIT_NO_REPOSITORY = 10
# restic retries an unreachable backend for about 15 minutes. That is right in the middle of a long backup, but a quick
# look at whether the repository is there (the first thing every run does) shouldn't hold up hooks and the other
# locations for that long.
PROBE_TIMEOUT = 60.0
# S3 backends treat a missing bucket as an error to retry, so restic never says "no repository" for it. `init` creates
# the bucket, so this means the same as exit code 10.
_NO_BUCKET = "bucket does not exist"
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


_PASSWORD_VARIABLES = {
    "RESTIC_PASSWORD": "RESTIC_FROM_PASSWORD",
    "RESTIC_PASSWORD_FILE": "RESTIC_FROM_PASSWORD_FILE",
    "RESTIC_PASSWORD_COMMAND": "RESTIC_FROM_PASSWORD_COMMAND",
}


def source_env(location: Location) -> dict[str, str]:
    """What restic needs to read a repository as the source of `copy` (or of `init --copy-chunker-params`): the
    repository and its password as the `RESTIC_FROM_*` variables, plus its backend credentials, which restic has no
    separate variables for."""
    env = {_PASSWORD_VARIABLES.get(key, key): value for key, value in location.env.items()}
    env["RESTIC_FROM_REPOSITORY"] = location.repository
    if location.password_file:
        env["RESTIC_FROM_PASSWORD_FILE"] = location.password_file
    elif location.password:
        env["RESTIC_FROM_PASSWORD"] = location.password
    return env


def copy_conflicts(source: Location, destination: Location) -> list[str]:
    """The variables that both locations set to different values. restic copy reads both repositories with one set of
    backend credentials, so these can't work together (two S3 buckets with different keys, for example)."""

    def backend(location: Location) -> dict[str, str]:
        return {k: v for k, v in location.env.items() if not k.startswith("RESTIC_PASSWORD")}

    one, other = backend(source), backend(destination)
    return sorted(key for key in one.keys() & other.keys() if one[key] != other[key])


def literal_exclude(path: str) -> str:
    """An exclude pattern that matches exactly this path."""
    return _GLOB.sub(lambda match: "\\" + match.group(1), path)


def translate_excludes(patterns: Sequence[str], roots: Sequence[str], below: str | None = None) -> list[str]:
    """`backup.exclude` patterns are relative to the backed-up paths, restic matches them against whole paths.

    A pattern without a `/` (`*.jar`, `cache`) matches at any depth in both, so it stays. A pattern with one
    (`plugins/*.jar`) is anchored at the backed-up path, so it is written out for each root. `!` re-includes keep their
    place in the order, which is what makes `*.jar` followed by `!plugins/*.jar` work.

    `below` is a folder the data is in only for us (the one of a helper container): a pattern without a `/` is limited
    to what is inside it, or `backup*` would match the folder itself and leave everything out.
    """
    result: list[str] = []
    for pattern in patterns:
        negate = pattern.startswith("!")
        body = pattern[1:] if negate else pattern
        if "/" not in body.rstrip("/"):
            result.append(pattern if below is None else f"{'!' if negate else ''}{below}/**/{body}")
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
    timed_out: bool = False
    # Stopped on purpose because its output said what we wanted to know
    stopped: bool = False
    stdout: list[str] = field(default_factory=lambda: [])
    stderr: str = ""


def _log_command(args: Sequence[str], helper: bool = False) -> None:
    """The command line of restic at debug level. Credentials are in its environment, never in the arguments."""
    if log.isEnabledFor(logging.DEBUG):
        log.debug(
            "%srestic %s", "(in a helper container) " if helper else "", shlex.join(args), extra={"command": True}
        )


def _run(
    args: Sequence[str],
    env: Mapping[str, str],
    cancel: threading.Event | None,
    timeout: float | None = None,
    stop_on: str | None = None,
    on_status: Callable[[dict[str, Any]], None] | None = None,
    wrapper: Sequence[str] = (),
) -> _Completed:
    """`wrapper` is a command line that runs restic for us, like `helper_argv`: it then runs in a helper container."""
    _log_command(args, bool(wrapper))
    try:
        process = subprocess.Popen(  # noqa: S603
            [*wrapper, "restic", *args],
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
            if '"message_type":"status"' in line:
                if on_status is not None:
                    for message in _messages([line]):
                        on_status(message)
            else:
                done.stdout.append(line.rstrip("\n"))

    def read_stderr() -> None:
        assert process.stderr is not None
        lines: list[str] = []
        for line in process.stderr:
            lines.append(line)
            done.stderr = "".join(lines)
            if stop_on and stop_on in line.lower() and not done.stopped:
                done.stopped = True
                process.send_signal(signal.SIGINT)

    readers = [threading.Thread(target=read_stdout, daemon=True), threading.Thread(target=read_stderr, daemon=True)]
    for reader in readers:
        reader.start()
    interrupted = False
    deadline = time.monotonic() + timeout if timeout is not None else None
    while True:
        try:
            done.code = process.wait(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            cancelled = cancel is not None and cancel.is_set()
            expired = deadline is not None and time.monotonic() > deadline
            if (cancelled or expired) and not interrupted:
                interrupted = True
                done.timed_out = expired and not cancelled
                # Like Ctrl-C: restic stops cleanly and removes its lock
                process.send_signal(signal.SIGINT)
    for reader in readers:
        reader.join()
    return done


def _stream(args: Sequence[str], env: Mapping[str, str]) -> Iterator[str]:
    """The lines restic prints, as it prints them: a listing can have millions of them. Raises ResticError when it
    fails, and stops restic when the caller stops reading."""
    _log_command(args)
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
    assert process.stdout is not None
    assert process.stderr is not None
    errors: list[str] = []
    drain = threading.Thread(target=lambda: errors.append(process.stderr.read()), daemon=True)  # pyright: ignore[reportOptionalMemberAccess]
    drain.start()
    finished = False
    try:
        for line in process.stdout:
            yield line.rstrip("\n")
        finished = True
    finally:
        if not finished:
            process.send_signal(signal.SIGINT)
        process.stdout.close()
        code = process.wait()
        drain.join()
    if code != 0:
        text = "".join(errors).strip() or f"exit code {code}"
        raise ResticError(text if len(text) < 800 else text[:800] + "...")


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


def _last_line(done: _Completed) -> str:
    lines = [line for line in done.stderr.strip().splitlines() if line.strip()]
    return lines[-1][:300] if lines else "no message"


def _problem(done: _Completed) -> str:
    """What restic complained about: its JSON errors, and the plain lines, which for a backup of a command are what the
    command itself printed (restic puts `subprocess <command>: ` in front of them)."""
    found: list[str] = []
    plain: list[str] = []
    for line in [*done.stdout, *done.stderr.splitlines()]:
        messages = _messages([line])
        if not messages:
            if line.strip():
                plain.append(line.strip())
            continue
        message = messages[0]
        kind = message.get("message_type")
        if kind == "exit_error":
            found.append(str(message.get("message", "")))
        elif kind == "error":
            error = message.get("error")
            found.append(str(cast("dict[str, Any]", error).get("message", "")) if isinstance(error, dict) else "")
    # The command's own words first, they are what tells why it failed
    command_lines = [re.sub(r"^subprocess \S+: ", "", line) for line in plain if line.startswith("subprocess ")]
    others = [line for line in plain if not line.startswith("subprocess ")]
    parts = [*command_lines[-5:], *dict.fromkeys(m for m in found if m)] or others[-5:]
    text = "; ".join(parts) or "no message"
    return text if len(text) < 800 else text[:800] + "..."


class Repo(Protocol):
    """What a run needs from a location. `Repository` is the real one, tests bring their own."""

    name: str
    location: Location

    def exists(self) -> bool: ...
    def ensure(self, copy_from: "Repo | None" = None) -> None: ...
    def backup_paths(
        self,
        paths: Sequence[str],
        excludes: Sequence[str],
        tags: Sequence[str],
        helper: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> BackupOutcome: ...
    def backup_command(
        self, argv: Sequence[str], filename: str, tags: Sequence[str], env: Mapping[str, str]
    ) -> BackupOutcome: ...
    def copy_from(self, source: "Repo", job: str) -> None: ...
    def forget(self, job: str, retention: Retention, by_part: bool = False) -> None: ...
    def prune(self) -> None: ...
    def check(self, read_data_subset: str | None = None) -> None: ...


class Repository:
    """One location, for one process. All restic calls of a run go through it."""

    def __init__(self, name: str, location: Location, cancel: threading.Event | None = None) -> None:
        self.name = name
        self.location = location
        self._env = restic_env(location)
        self._cancel = cancel

    def _call(
        self,
        *args: str,
        extra_env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        stop_on: str | None = None,
        wrapper: Sequence[str] = (),
    ) -> _Completed:
        return _run(args, {**self._env, **(extra_env or {})}, self._cancel, timeout, stop_on, wrapper=wrapper)

    def exists(self) -> bool:
        done = self._call("cat", "config", "--quiet", timeout=PROBE_TIMEOUT, stop_on=_NO_BUCKET)
        if done.code == 0:
            return True
        if done.stopped:
            return False
        if done.timed_out:
            raise ResticError(
                f"can't reach the repository of {self.name}: no answer within {PROBE_TIMEOUT:g}s ({_last_line(done)})"
            )
        if done.code == EXIT_NO_REPOSITORY:
            return False
        raise ResticError(f"can't open the repository of {self.name}: {_problem(done)}")

    def ensure(self, copy_from: Repo | None = None) -> None:
        """Create the repository on first use. As the target of copies it gets the chunker parameters of the source,
        so both deduplicate the same way."""
        if self.exists():
            return
        log.info("Creating the repository of %s", self.name)
        if copy_from is None:
            init = self._call("init", "--quiet")
        else:
            init = self._call("init", "--quiet", "--copy-chunker-params", extra_env=source_env(copy_from.location))
        if init.code != 0:
            raise ResticError(f"can't create the repository of {self.name}: {_problem(init)}")

    def backup_paths(
        self,
        paths: Sequence[str],
        excludes: Sequence[str],
        tags: Sequence[str],
        helper: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> BackupOutcome:
        """Back up paths. With `helper` (a container), restic runs in a helper container that has its mounts, so the
        paths are below `HELPER_DATA`. `env` is for the process that starts it (how to reach Docker)."""
        args = ["backup", "--json", "--host", HOST]
        for tag in tags:
            args += ["--tag", tag]
        args += [f"--exclude={pattern}" for pattern in excludes]
        # restic runs in `HELPER_DATA` there: given relative paths, it stores them without that folder
        args += ["--", *(posixpath.relpath(path, HELPER_DATA) if helper else path for path in paths)]
        wrapper = helper_argv(helper, forward_env=True) if helper else ()
        done = self._call(*args, extra_env=env, wrapper=wrapper)
        return self._outcome(done, "backup")

    def backup_command(
        self, argv: Sequence[str], filename: str, tags: Sequence[str], env: Mapping[str, str]
    ) -> BackupOutcome:
        """Back up the output of a command as a file called `filename`. If the command fails there is no snapshot."""
        args = ["backup", "--json", "--host", HOST]
        for tag in tags:
            args += ["--tag", tag]
        args += ["--stdin-from-command", "--stdin-filename", filename, "--", *argv]
        done = self._call(*args, extra_env=env)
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

    def copy_from(self, source: Repo, job: str) -> None:
        """Copy the snapshots of a job that this repository doesn't have yet. After a failed copy the next one catches
        up, because every missing snapshot is copied."""
        conflicts = copy_conflicts(source.location, self.location)
        if conflicts:
            raise ResticError(
                f"can't copy from {source.name} to {self.name}: both set {', '.join(conflicts)} to different values"
            )
        done = self._call("copy", "--tag", job_tag(job), extra_env=source_env(source.location))
        if done.code != 0:
            raise ResticError(f"restic copy from {source.name} failed: {_problem(done)}")

    def forget(self, job: str, retention: Retention, by_part: bool = False) -> None:
        """Apply the retention of this job here. The tag limits it to the snapshots of the job, so jobs don't touch each
        other's. All of those are one group: grouping by tags would split a job whose mounts changed (the tags say where
        the data came from) into groups that each keep their own.

        A job that makes a stdin backup and one of files applies it `by_part`, so each keeps as many as it says: once to
        its dumps, of whatever kind (the dumps of a preset it used before age out with the new ones), and once to its
        files. Snapshots of files from before they were tagged `files` get the tag first, or no part would ever forget
        them."""
        if retention.is_empty:
            return
        if not by_part:
            self._forget([job_tag(job)], retention)
            return
        snapshots = self.snapshots(job)
        untagged = [s.id for s in snapshots if s.stdin is None and FILES_TAG not in s.tags]
        for start in range(0, len(untagged), 100):
            done = self._call("tag", "--add", FILES_TAG, "--quiet", *untagged[start : start + 100])
            if done.code != 0:
                raise ResticError(f"restic tag failed: {_problem(done)}")
        kinds = sorted({s.stdin for s in snapshots if s.stdin})
        if kinds:
            self._forget([f"{job_tag(job)},{stdin_tag(kind)}" for kind in kinds], retention)
        self._forget([f"{job_tag(job)},{FILES_TAG}"], retention)

    def _forget(self, filters: Sequence[str], retention: Retention) -> None:
        """Several filters pick the snapshots that match any of them, and still make one group."""
        tags = [arg for tag in filters for arg in ("--tag", tag)]
        done = self._call("forget", *tags, "--group-by", "", *retention.restic_args(), "--quiet")
        if done.code != 0:
            raise ResticError(f"restic forget failed: {_problem(done)}")

    def forget_snapshots(self, ids: Sequence[str]) -> None:
        """Forget these snapshots, whatever job or retention. Their data stays until the next prune."""
        for start in range(0, len(ids), 100):
            done = self._call("forget", "--quiet", *ids[start : start + 100])
            if done.code != 0:
                raise ResticError(f"restic forget failed: {_problem(done)}")

    def prune(self) -> None:
        done = self._call("prune", "--quiet")
        if done.code != 0:
            raise ResticError(f"restic prune failed: {_problem(done)}")

    def check(self, read_data_subset: str | None = None) -> None:
        args = ["check", "--quiet"]
        if read_data_subset:
            args.append(f"--read-data-subset={read_data_subset}")
        done = self._call(*args)
        if done.code != 0:
            raise ResticError(f"restic check failed: {_problem(done)}")

    # Reading

    def snapshots(self, job: str | None = None) -> list[SnapshotInfo]:
        """The snapshots of one job, or of all jobs, oldest first."""
        if not self.exists():
            return []
        args = ["snapshots", "--json", "--group-by", ""]
        if job is not None:
            args += ["--tag", job_tag(job)]
        done = self._call(*args)
        if done.code != 0:
            raise ResticError(f"restic snapshots failed on {self.name}: {_problem(done)}")
        found = parse_snapshots(json.loads("".join(done.stdout) or "[]"), self.name)
        return found if job is not None else [s for s in found if s.job is not None]

    def node_type(self, snapshot: str, path: str) -> str | None:
        """`dir`, `file`, ... for a path in a snapshot, None if it isn't there."""
        # Reads all of the (non-recursive, so short) output instead of stopping at the match: interrupting restic
        # while it works can leave its lock behind, which then blocks the next command that needs an exclusive one
        found: str | None = None
        for line in _stream(["ls", snapshot, "--json", "--", path], self._env):
            for message in _messages([line]):
                if found is None and message.get("struct_type") == "node" and message.get("path") == path:
                    found = str(message.get("type"))
        return found

    def has_content(self, snapshot: str, folder: str) -> bool:
        """Whether a folder of a snapshot has anything in it."""
        # All of the output is read, as in `node_type`
        found = False
        for line in _stream(["ls", snapshot, "--json", "--", folder], self._env):
            for message in _messages([line]):
                if message.get("struct_type") == "node" and str(message.get("path", "")).startswith(folder + "/"):
                    found = True
        return found

    def owners(self, snapshot: str, folders: Sequence[str]) -> dict[str, Ownership]:
        """The owner and mode of folders of a snapshot, without the ones it doesn't have."""
        wanted = set(folders)
        found: dict[str, Ownership] = {}
        if not wanted:
            return found
        # All of the output is read, as in `node_type`
        for line in _stream(["ls", snapshot, "--json", "--", *sorted(wanted)], self._env):
            for message in _messages([line]):
                path = str(message.get("path"))
                if message.get("type") == "dir" and path in wanted and (owner := Ownership.from_node(message)):
                    found[path] = owner
        return found

    def ls(self, snapshot: str, subfolder: str, path: str = "/") -> Iterator[dict[str, Any]]:
        """Everything below `path` in a folder of a snapshot, as restic's nodes (paths relative to the folder)."""
        args = ["ls", f"{snapshot}:{subfolder}", "--json", "--recursive", "--", path]
        for line in _stream(args, self._env):
            for message in _messages([line]):
                if message.get("struct_type") == "node":
                    yield message

    def diff(self, first: str, second: str) -> Iterator[dict[str, Any]]:
        """The changes between two snapshots, and a final `statistics` message."""
        for line in _stream(["diff", "--json", first, second], self._env):
            yield from _messages([line])

    def restore(
        self,
        snapshot: str,
        subfolder: str,
        target: str,
        includes: Sequence[str] = (),
        on_progress: Callable[[float], None] | None = None,
        excludes: Sequence[str] = (),
    ) -> int:
        """Restore a folder of a snapshot (or parts of it, `includes` and `excludes` are relative to it) into
        `target`. Returns the number of files and folders restored."""
        return restic_restore(self._env, self._cancel, snapshot, subfolder, target, includes, on_progress, excludes)


def restic_restore(
    env: Mapping[str, str],
    cancel: threading.Event | None,
    snapshot: str,
    subfolder: str,
    target: str,
    includes: Sequence[str] = (),
    on_progress: Callable[[float], None] | None = None,
    excludes: Sequence[str] = (),
) -> int:
    """`restic restore` with this environment. Returns the number of files and folders restored."""

    def status(message: dict[str, Any]) -> None:
        percent = message.get("percent_done")
        if on_progress is not None and isinstance(percent, (int, float)):
            on_progress(float(percent))

    args = ["restore", f"{snapshot}:{subfolder}", "--target", target, "--json"]
    for include in includes:
        args.append(f"--include={include}")
    for exclude in excludes:
        args.append(f"--exclude={exclude}")
    done = _run(args, env, cancel, on_status=status)
    if done.code != 0:
        raise ResticError(f"restic restore failed: {_problem(done)}")
    summaries = [m for m in _messages(done.stdout) if m.get("message_type") == "summary"]
    restored = summaries[-1].get("files_restored") if summaries else None
    return restored if isinstance(restored, int) else 0


def stream_file(location: Location, snapshot: str, path: str) -> Iterator[bytes]:
    """The content of a file of a snapshot (`restic dump`), in chunks. Raises ResticError when restic fails, also
    after some of it was read."""
    _log_command(["dump", snapshot, path])
    try:
        process = subprocess.Popen(  # noqa: S603
            ["restic", "dump", snapshot, path],  # noqa: S607
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            env=restic_env(location),
        )
    except OSError as error:
        raise ResticError(f"can't run restic: {error.strerror}") from None
    assert process.stdout is not None
    assert process.stderr is not None
    errors: list[bytes] = []
    stderr = process.stderr
    drain = threading.Thread(target=lambda: errors.append(stderr.read()), daemon=True)
    drain.start()
    finished = False
    try:
        while chunk := process.stdout.read(1 << 16):
            yield chunk
        finished = True
    finally:
        if not finished:
            process.send_signal(signal.SIGINT)
        process.stdout.close()
        code = process.wait()
        drain.join()
    if code != 0:
        text = b"".join(errors).decode(errors="replace").strip() or f"exit code {code}"
        raise ResticError(f"restic dump failed: {text[:800]}")


def run_raw(location: Location, args: Sequence[str]) -> int:
    """restic with the credentials of a location and the terminal of the caller. Returns its exit code."""
    _log_command(args)
    try:
        return subprocess.run(["restic", *args], env=restic_env(location), check=False).returncode  # noqa: S603, S607
    except OSError as error:
        raise ResticError(f"can't run restic: {error.strerror}") from None
