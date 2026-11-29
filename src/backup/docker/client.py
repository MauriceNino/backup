# The Docker SDK has no type information
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportMissingTypeStubs=false
# pyright: reportUnknownArgumentType=false
"""The calls to the Docker API. Everything the tool needs from Docker goes through here, and only these endpoints are
used, which is what the socket proxy allowlist in the docs permits:

- `GET /version` (the SDK detects the API version with it)
- `GET /containers/json`
- `GET /containers/{id}/json`
- `GET /events`
"""

import os
import socket
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import docker
from docker.errors import DockerException, NotFound

from backup.docker.convert import own_container_ids, target_from_inspect, target_from_summary
from backup.targets import Target

LABEL_ENABLE = "backup.enable"


class DockerUnavailableError(Exception):
    """The Docker API can't be reached, or the proxy doesn't allow what we ask."""


class DockerSource:
    def __init__(self, env: Mapping[str, str] | None = None) -> None:
        try:
            self._client = docker.from_env(environment=dict(env) if env is not None else None, version="auto")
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

    def close(self) -> None:
        self._client.close()


def _explain(error: Exception) -> str:
    text = str(error)
    if "403" in text:
        return f"{text} (the Docker socket proxy denies the request, check its allowlist)"
    return text
