# The Docker SDK has no type information
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportMissingTypeStubs=false
# pyright: reportUnknownArgumentType=false
"""The calls to the Docker API. Everything the tool needs from Docker goes through here, and only these endpoints are
used:

- `GET /version` (the SDK detects the API version with it)
- `GET /containers/json`
- `GET /containers/{id}/json`
- `GET /events`
- `POST /containers/{id}/exec`, `POST /exec/{id}/start` and `GET /exec/{id}/json`, to run hook commands
- `POST /containers/{id}/stop` and `POST /containers/{id}/start`, to stop containers during a backup or a restore

Reading the data of a container in a helper container (`BACKUP_MOUNTS=auto`) also needs:

- `POST /containers/create`, `POST /containers/{id}/attach`, `POST /containers/{id}/start` and
  `POST /containers/{id}/wait`, to run restic in it and read what it prints
- `POST /containers/{id}/kill`, to stop it when the run is interrupted
- `DELETE /containers/{id}`, to remove it afterwards
"""

import contextlib
import logging
import os
import queue
import socket
import struct
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, BinaryIO, cast

import docker
from docker.errors import DockerException, NotFound
from docker.types import Mount as DockerMount

from backup.commands import CommandResult, truncate
from backup.docker.convert import (
    COMPOSE_PROJECT,
    COMPOSE_SERVICE,
    own_container_ids,
    target_from_inspect,
    target_from_summary,
)
from backup.helper import helper_path
from backup.targets import Target

LABEL_ENABLE = "backup.enable"
# On the helper containers, with the name of the backup container that started them
LABEL_HELPER = "backup.helper"
# What changes the list of jobs or their labels and mounts
WATCHED_EVENTS = ["create", "start", "die", "destroy", "rename", "update"]

log = logging.getLogger("backup")


class DockerUnavailableError(Exception):
    """The Docker API can't be reached, or refuses what we ask."""


def _data_mounts(details: Mapping[str, Any], writable: bool) -> list[DockerMount]:
    """The mounts of an inspected container, for a helper container that has them below `HELPER_DATA`. `volumes_from`
    can't move them there, so they are built from what the container was created with."""
    propagation = {
        str(item["Destination"]): str(item.get("Propagation") or "")
        for item in cast("list[Mapping[str, Any]]", details.get("Mounts") or [])
    }
    data: list[DockerMount] = []
    for mount in target_from_inspect(details).mounts:
        destination = mount.destination
        read_only = mount.read_only or not writable
        if mount.kind == "volume":
            # An empty volume would otherwise get the files the image of the helper has at that path
            volume = DockerMount(
                target=helper_path(destination),
                source=mount.name or "",
                type="volume",
                read_only=read_only,
                no_copy=True,
            )
            if mount.subpath:
                # The type stubs of the SDK don't know its `subpath` argument
                cast("dict[str, Any]", volume)["VolumeOptions"]["Subpath"] = mount.subpath
            data.append(volume)
        else:
            data.append(
                DockerMount(
                    target=helper_path(destination),
                    source=mount.source,
                    type="bind",
                    read_only=read_only,
                    propagation=propagation.get(destination) or None,
                )
            )
    return data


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
        targets: list[Target] = []
        for target in map(target_from_summary, summaries):
            if any(mount.kind == "volume" for mount in target.mounts):
                # Only inspecting a container tells the subpath of its volumes
                inspected = self.find(target.id)
                if inspected is None:
                    continue
                target = replace(target, mounts=inspected.mounts)
            targets.append(target)
        return targets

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

    def stop(self, name: str) -> None:
        """Stop a container, waiting as long as its own stop timeout says before it is killed."""
        try:
            self._client.api.stop(name)
        except Exception as error:
            raise ContainerActionError(_explain(error)) from error

    def start(self, name: str) -> None:
        try:
            self._client.api.start(name)
        except Exception as error:
            raise ContainerActionError(_explain(error)) from error

    def is_running(self, name: str) -> bool:
        target = self.find(name)
        return target is not None and target.running

    def wait_healthy(self, name: str, timeout: float) -> bool:
        """Until the container is running and, if it has a health check, healthy."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                state = cast("dict[str, Any]", self._client.api.inspect_container(name).get("State") or {})
            except Exception:
                state = {}
            health = cast("dict[str, Any]", state.get("Health") or {})
            if state.get("Running") and (not health or health.get("Status") == "healthy"):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(1.0)

    def service(self, project: str, service: str) -> str | None:
        """The container of a service of a Compose project, running or not."""
        try:
            found = cast(
                "list[dict[str, Any]]",
                self._client.api.containers(
                    all=True,
                    filters={"label": [f"{COMPOSE_PROJECT}={project}", f"{COMPOSE_SERVICE}={service}"]},
                ),
            )
        except DockerException as error:
            raise DockerUnavailableError(_explain(error)) from error
        return target_from_summary(found[0]).name if found else None

    def exec_stream(
        self, container: str, argv: Sequence[str], *, user: str | None, out: BinaryIO, err: BinaryIO
    ) -> int:
        """Run a command in a container and copy its output to `out` and `err` as it comes. Returns its exit code."""
        created = self._client.api.exec_create(
            container, list(argv), user=user or "", stdout=True, stderr=True, stdin=False, tty=False
        )
        exec_id = str(created["Id"])
        for stdout, stderr in self._client.api.exec_start(exec_id, stream=True, demux=True):
            if stdout:
                out.write(stdout)
                out.flush()
            if stderr:
                err.write(stderr)
                err.flush()
        return self._exit_code(exec_id)

    def _exit_code(self, exec_id: str) -> int:
        # The code is there a moment after the output ended
        for _ in range(50):
            info = self._client.api.exec_inspect(exec_id)
            code = info.get("ExitCode")
            if not info.get("Running") and isinstance(code, int):
                return code
            time.sleep(0.1)
        return 255

    def exec_stdin(
        self, container: str, argv: Sequence[str], chunks: Iterable[bytes], *, user: str | None
    ) -> CommandResult:
        """Run a command in a container with `chunks` as its input, and wait for it. The output is what it printed."""
        created = self._client.api.exec_create(
            container, list(argv), user=user or "", stdout=True, stderr=True, stdin=True, tty=False
        )
        exec_id = str(created["Id"])
        stream: Any = self._client.api.exec_start(exec_id, socket=True)
        raw = stream._sock  # the hijacked connection
        problem: list[str] = []

        def send() -> None:
            try:
                for chunk in chunks:
                    raw.sendall(chunk)
            except Exception as error:
                problem.append(str(error))
            finally:
                with contextlib.suppress(OSError):
                    raw.shutdown(socket.SHUT_WR)

        sender = threading.Thread(target=send, daemon=True)
        sender.start()
        output = bytearray()
        for _stream, payload in read_frames(raw):
            output += payload
            if len(output) > 4 * 65536:
                del output[: len(output) - 4 * 65536]
        sender.join()
        raw.close()
        if problem:
            return CommandResult(None, truncate(output.decode(errors="replace")), error=problem[0])
        return CommandResult(self._exit_code(exec_id), truncate(output.decode(errors="replace")))

    def run_helper(
        self,
        target: str,
        payload: bytes,
        out: BinaryIO,
        err: BinaryIO,
        on_created: Callable[[str], None],
        *,
        writable: bool = False,
    ) -> int:
        """Run what `payload` says (see `backup.helper`) in a helper container: the image of the backup container, its
        mounts (the state, the cache and local repositories) and its network (so a repository on another container is
        found), plus the mounts of `target`, read-only unless `writable`, below `HELPER_DATA`.

        The output goes to `out` and `err` as it comes, and the exit code is the one of the command. The container is
        removed at the end. `on_created` gets its id before it starts, to be able to stop it."""
        api = self._client.api
        own, reason = self.own()
        if own is None:
            raise DockerUnavailableError(reason or "the backup container can't be found")
        details = cast("dict[str, Any]", api.inspect_container(own.id))
        user = str(cast("dict[str, Any]", details.get("Config") or {}).get("User") or "")
        data = _data_mounts(cast("dict[str, Any]", api.inspect_container(target)), writable)
        host_config = api.create_host_config(volumes_from=[own.id], mounts=data, network_mode=f"container:{own.id}")
        created = api.create_container(
            str(details["Image"]),
            command=["_entry"],
            stdin_open=True,
            user=user or None,
            labels={LABEL_HELPER: own.name},
            healthcheck={"test": ["NONE"]},
            host_config=host_config,
        )
        identifier = str(created["Id"])
        try:
            on_created(identifier)
            # Attached before it starts, so none of the output is missed
            stream: Any = api.attach_socket(identifier, params={"stdin": 1, "stdout": 1, "stderr": 1, "stream": 1})
            raw = stream._sock  # the hijacked connection
            try:
                api.start(identifier)
                raw.sendall(payload)
                for kind, data in read_frames(raw):
                    sink = err if kind == 2 else out
                    sink.write(data)
                    sink.flush()
            finally:
                raw.close()
            code = cast("dict[str, Any]", api.wait(identifier)).get("StatusCode")
            return code if isinstance(code, int) else 255
        finally:
            with contextlib.suppress(Exception):
                api.remove_container(identifier, force=True)

    def signal_helper(self, identifier: str, name: str) -> None:
        """Send a signal to the command of a helper container."""
        self._client.api.kill(identifier, name)

    def remove_helpers(self) -> None:
        """Remove helper containers that an earlier run of this backup container left behind, because it ended while
        they ran."""
        own, _ = self.own()
        if own is None:
            return
        try:
            found = cast(
                "list[dict[str, Any]]",
                self._client.api.containers(all=True, filters={"label": [f"{LABEL_HELPER}={own.name}"]}),
            )
        except DockerException:
            return
        for container in found:
            log.warning("Removing the helper container %s that a run left behind", str(container["Id"])[:12])
            with contextlib.suppress(Exception):
                self._client.api.remove_container(container["Id"], force=True)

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


def read_frames(sock: Any) -> Iterable[tuple[int, bytes]]:
    """The frames of the output of an exec without a terminal: 8 bytes (stream, 3 zeros, size) and the data."""

    def read(count: int) -> bytes:
        data = b""
        while len(data) < count:
            chunk = sock.recv(count - len(data))
            if not chunk:
                return data
            data += chunk
        return data

    while header := read(8):
        if len(header) < 8:
            return
        stream, size = struct.unpack(">BxxxL", header)
        yield stream, read(size)


def _explain(error: Exception) -> str:
    text = str(error)
    if "403 Client Error" in text or "405 Client Error" in text:
        return f"{text} (the Docker API denies the request, a proxy in front of it may not allow it)"
    return text
