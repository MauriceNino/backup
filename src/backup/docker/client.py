# The Docker SDK has no type information
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportMissingTypeStubs=false
# pyright: reportUnknownArgumentType=false
"""The calls to the Docker API. Everything the tool needs from Docker goes through here, and only these endpoints are
used, which is what the socket proxy allowlist in the docs permits:

- `GET /version` (the SDK detects the API version with it)
- `GET /containers/json`
- `GET /containers/{id}/json`
- `GET /events`
- `POST /containers/{id}/exec`, `POST /exec/{id}/start` and `GET /exec/{id}/json`, to run hook commands
- `POST /containers/{id}/stop` and `POST /containers/{id}/start`, to restore in place
"""

import logging
import os
import queue
import socket
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import docker
from docker.errors import DockerException, NotFound

from backup.commands import CommandResult, truncate
from backup.docker.convert import own_container_ids, target_from_inspect, target_from_summary
from backup.targets import Target

LABEL_ENABLE = "backup.enable"
# What changes the list of jobs or their labels and mounts
WATCHED_EVENTS = ["create", "start", "die", "destroy", "rename", "update"]

log = logging.getLogger("backup")


class DockerUnavailableError(Exception):
    """The Docker API can't be reached, or the proxy doesn't allow what we ask."""


class ContainerActionError(Exception):
    """Docker refused to stop or start a container."""


# docker-py gives up on a request after 60 seconds by default. Waiting for a hook command or for a container to stop
# can take longer than that, and our own timeouts decide when to stop waiting.
REQUEST_TIMEOUT = 24 * 3600


class DockerSource:
    def __init__(self, env: Mapping[str, str] | None = None) -> None:
        try:
            self._client = docker.from_env(
                environment=dict(env) if env is not None else None, version="auto", timeout=REQUEST_TIMEOUT
            )
        except DockerException as error:
            raise DockerUnavailableError(_explain(error)) from error

    def labelled(self, *, include_stopped: bool) -> list[Target]:
        """The containers with a `backup.enable` label, with their labels and mounts."""
        try:
            summaries = cast(
                "list[dict[str, Any]]",
                self._client.api.containers(all=include_stopped, filters={"label": [LABEL_ENABLE]}),
            )
        except DockerException as error:
            raise DockerUnavailableError(_explain(error)) from error
        return [target_from_summary(s) for s in summaries]

    def find(self, name_or_id: str) -> Target | None:
        try:
            return target_from_inspect(cast("dict[str, Any]", self._client.api.inspect_container(name_or_id)))
        except NotFound:
            return None
        except DockerException as error:
            raise DockerUnavailableError(_explain(error)) from error

    def own(self) -> tuple[Target | None, str | None]:
        """The backup container itself, or the reason it can't be found."""
        try:
            mountinfo = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
        except OSError:
            mountinfo = ""
        candidates = own_container_ids(mountinfo, os.environ.get("HOSTNAME") or socket.gethostname())
        for candidate in candidates:
            if (target := self.find(candidate)) is not None:
                return target, None
        return None, (
            "this process doesn't run in a container Docker knows (run it as the backup container, "
            f"tried {', '.join(candidates) or 'nothing'})"
        )

    def exec(
        self, container: str, argv: Sequence[str], *, user: str | None, env: Mapping[str, str], timeout: timedelta
    ) -> CommandResult:
        """Run a command in a container and wait for it. After the timeout we stop waiting: the Docker API has no way
        to kill an exec, so the command itself may keep running in the container."""
        results: queue.Queue[CommandResult] = queue.Queue(maxsize=1)

        def work() -> None:
            try:
                created = self._client.api.exec_create(
                    container,
                    list(argv),
                    environment=[f"{k}={v}" for k, v in env.items()],
                    user=user or "",
                    stdout=True,
                    stderr=True,
                    stdin=False,
                    tty=False,
                )
                exec_id = str(created["Id"])
                raw = self._client.api.exec_start(exec_id, stream=False, demux=False)
                output = bytes(raw).decode(errors="replace")
                code = self._client.api.exec_inspect(exec_id).get("ExitCode")
                results.put(CommandResult(code if isinstance(code, int) else None, truncate(output)))
            except Exception as error:
                results.put(CommandResult(None, error=_explain(error)))

        threading.Thread(target=work, daemon=True).start()
        try:
            return results.get(timeout=timeout.total_seconds())
        except queue.Empty:
            return CommandResult(None, timed_out=True)

    def stop(self, container: str) -> None:
        """Stop a container, waiting as long as its own stop timeout says before it is killed."""
        try:
            self._client.api.stop(container)
        except Exception as error:
            raise ContainerActionError(f"can't stop {container}: {_explain(error)}") from error

    def start(self, container: str) -> None:
        try:
            self._client.api.start(container)
        except Exception as error:
            raise ContainerActionError(f"can't start {container}: {_explain(error)}") from error

    def watch(self, on_change: Callable[[], None], stop: threading.Event) -> None:
        """Call `on_change` when containers are created, started, stopped or removed. Reconnects when the stream drops.
        Blocks until `stop` is set, run it in a thread."""
        delay = 1.0
        while not stop.is_set():
            try:
                for event in self._client.events(decode=True, filters={"type": ["container"], "event": WATCHED_EVENTS}):
                    delay = 1.0
                    if stop.is_set():
                        return
                    if event:
                        on_change()
            except Exception as error:
                if stop.is_set():
                    return
                log.warning("The Docker event stream broke (%s), reconnecting in %.0fs", _explain(error), delay)
            stop.wait(delay)
            delay = min(delay * 2, 60.0)

    def close(self) -> None:
        self._client.close()


def _explain(error: Exception) -> str:
    text = str(error)
    if "403 Client Error" in text or "405 Client Error" in text:
        return f"{text} (the Docker socket proxy denies the request, check its allowlist)"
    return text
