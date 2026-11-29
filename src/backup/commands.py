"""Running commands: in the backup container here, in other containers through the `ContainerExec` the Docker module
provides. The core only knows these two shapes."""

import os
import signal
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

MAX_OUTPUT = 64 * 1024


@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None
    output: str = ""
    timed_out: bool = False
    # Why the command couldn't run at all (missing binary, container gone, ...)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and self.error is None

    def describe(self, timeout: timedelta) -> str:
        if self.error:
            return self.error
        if self.timed_out:
            return f"timed out after {timeout.total_seconds():g}s"
        return f"exit code {self.exit_code}"


class ContainerExec(Protocol):
    def __call__(
        self, container: str, argv: Sequence[str], *, user: str | None, env: Mapping[str, str], timeout: timedelta
    ) -> CommandResult: ...


def truncate(text: str) -> str:
    return text if len(text) <= MAX_OUTPUT else "... (output cut)\n" + text[-MAX_OUTPUT:]


def run_local(
    argv: Sequence[str], *, env: Mapping[str, str], timeout: timedelta, user: str | None = None
) -> CommandResult:
    """Run in the backup container. The whole process group is killed on a timeout, so `sh -c` children don't linger."""
    del user
    try:
        process = subprocess.Popen(  # noqa: S603
            list(argv),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=dict(env),
            start_new_session=True,
        )
    except OSError as error:
        return CommandResult(None, error=f"can't run {argv[0]}: {error.strerror}")
    try:
        output, _ = process.communicate(timeout=timeout.total_seconds())
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        output, _ = process.communicate()
        return CommandResult(None, truncate(output.decode(errors="replace")), timed_out=True)
    return CommandResult(process.returncode, truncate(output.decode(errors="replace")))
