"""Docker API JSON to the neutral `Target`."""

import posixpath
import re
from collections.abc import Mapping
from typing import Any, cast

from backup.targets import Mount, Target

COMPOSE_PROJECT = "com.docker.compose.project"
COMPOSE_SERVICE = "com.docker.compose.service"


def _subpaths(host_config: object) -> dict[str, str]:
    """The volume subpaths by destination. Only what the container was created with has them."""
    mounts = cast("Mapping[str, Any]", host_config or {}).get("Mounts")
    found: dict[str, str] = {}
    for item in cast("list[Mapping[str, Any]]", mounts or []):
        options = cast("Mapping[str, Any]", item.get("VolumeOptions") or {})
        subpath = str(options.get("Subpath") or "")
        if subpath:
            found[posixpath.normpath(str(item["Target"]))] = posixpath.normpath(subpath).strip("/")
    return found


def _mounts(raw: object, subpaths: Mapping[str, str] | None = None) -> tuple[Mount, ...]:
    """Volumes and bind mounts. tmpfs and other kinds hold nothing to back up."""
    mounts: list[Mount] = []
    for item in cast("list[Mapping[str, Any]]", raw or []):
        kind = item.get("Type")
        if kind not in ("bind", "volume"):
            continue
        mounts.append(
            Mount(
                kind=kind,
                destination=str(item["Destination"]),
                source=str(item.get("Source") or "") if kind == "bind" else "",
                name=str(item["Name"]) if kind == "volume" else None,
                read_only=not item.get("RW", True),
                subpath=(subpaths or {}).get(str(item["Destination"]), ""),
            )
        )
    return tuple(sorted(mounts, key=lambda m: m.destination))


def target_from_inspect(data: Mapping[str, Any]) -> Target:
    """From `GET /containers/{id}/json`."""
    config = cast("Mapping[str, Any]", data.get("Config") or {})
    state = cast("Mapping[str, Any]", data.get("State") or {})
    labels = cast("dict[str, str]", config.get("Labels") or {})
    return Target(
        id=str(data["Id"]),
        name=str(data["Name"]).lstrip("/"),
        labels=labels,
        running=bool(state.get("Running")),
        mounts=_mounts(data.get("Mounts"), _subpaths(data.get("HostConfig"))),
        project=labels.get(COMPOSE_PROJECT),
        service=labels.get(COMPOSE_SERVICE),
    )


def target_from_summary(data: Mapping[str, Any]) -> Target:
    """From an entry of `GET /containers/json`, which has the labels and mounts too, but no volume subpaths."""
    labels = cast("dict[str, str]", data.get("Labels") or {})
    names = cast("list[str]", data.get("Names") or [])
    return Target(
        id=str(data["Id"]),
        name=names[0].lstrip("/") if names else str(data["Id"])[:12],
        labels=labels,
        running=data.get("State") == "running",
        mounts=_mounts(data.get("Mounts")),
        project=labels.get(COMPOSE_PROJECT),
        service=labels.get(COMPOSE_SERVICE),
    )


_CONTAINER_ID = re.compile(r"/containers/([0-9a-f]{64})/")


def own_container_ids(mountinfo: str, hostname: str) -> list[str]:
    """Candidates for the id of the container we run in, best first.

    Docker bind-mounts `/etc/hostname` and `/etc/resolv.conf` from `/var/lib/docker/containers/<id>/`, which shows in
    `/proc/self/mountinfo` whatever the cgroup layout or the `hostname:` of the container. The hostname is the short id
    by default, and the last resort.
    """
    ids = _CONTAINER_ID.findall(mountinfo)
    candidates = list(dict.fromkeys(ids))
    if hostname and hostname not in candidates:
        candidates.append(hostname)
    return candidates
