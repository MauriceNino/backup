"""Match the mounts of a target to the mounts of the backup container, so the backup can read the data.

The backup container mounts the data of its targets read-only, anywhere it likes (`/sources/<anything>` is only a
convention). A target mount belongs to one of its own mounts when it is the same volume, or the same directory on the
host, or a directory inside a bind mount of a parent directory.
"""

import posixpath
from collections.abc import Sequence
from dataclasses import dataclass

from backup.targets import Mount


@dataclass(frozen=True)
class Source:
    """A path of the target and where the backup container sees it."""

    target_path: str
    local_path: str
    # The mount of the backup container it is read from
    local_mount: Mount
    # Writable in both, which an in-place restore needs
    writable: bool
    # The container itself mounts it read-only: no mount of the backup container can change that
    target_read_only: bool = False


@dataclass(frozen=True)
class MountPlan:
    sources: tuple[Source, ...]
    problems: tuple[str, ...]


def _within(path: str, base: str) -> str | None:
    """The part of `path` below `base`, '' for the same path, or None when it isn't inside."""
    if base == "/":
        return path.lstrip("/")
    if path == base:
        return ""
    if path.startswith(base + "/"):
        return path[len(base) + 1 :]
    return None


def _find_local(target_mount: Mount, own: Sequence[Mount]) -> tuple[Mount, str] | None:
    """The own mount that shows the data of `target_mount`, with the path of the data inside it. When the same data is
    mounted more than once, a writable mount wins over a read-only one: that is how a restore in place gets its way
    (see `backup restore`), without changing anything for backups."""
    best: tuple[Mount, str] | None = None
    best_rank: tuple[int, bool] = (-1, False)
    for mount in own:
        if target_mount.kind == "volume":
            if mount.kind != "volume" or mount.name != target_mount.name:
                continue
            rank, local = (0, not mount.read_only), mount.destination
        else:
            if mount.kind != "bind":
                continue
            inside = _within(target_mount.source, mount.source)
            if inside is None:
                continue
            # The most specific bind mount wins
            rank = (len(mount.source), not mount.read_only)
            local = posixpath.join(mount.destination, inside) if inside else mount.destination
        if rank > best_rank:
            best, best_rank = (mount, local), rank
    return best


def suggest_mount(target_mount: Mount) -> str:
    """The line to add to the `volumes:` of the backup container in the Compose file."""
    if target_mount.kind == "volume":
        return f"- {target_mount.name}:/sources/{target_mount.name}:ro"
    folder = posixpath.basename(target_mount.source.rstrip("/")) or "root"
    return f"- {target_mount.source}:/sources/{folder}:ro"


def plan_mounts(target_mounts: Sequence[Mount], own_mounts: Sequence[Mount], paths: Sequence[str] | None) -> MountPlan:
    """`paths` are paths inside the target. None selects the root of every mount of the target."""
    sources: list[Source] = []
    problems: list[str] = []

    requests: list[tuple[str, Mount]] = []
    if paths is None:
        requests = [(m.destination, m) for m in target_mounts]
        if not requests:
            problems.append("the container has no volumes or bind mounts, there is nothing to back up")
    else:
        for path in paths:
            covering = [m for m in target_mounts if _within(path, m.destination) is not None]
            if not covering:
                problems.append(
                    f"{path} isn't inside a volume or bind mount of the container, "
                    "only mounted data can be backed up (not the container's own file system)"
                )
                continue
            requests.append((path, max(covering, key=lambda m: len(m.destination))))

    missing: set[str] = set()
    for path, target_mount in requests:
        found = _find_local(target_mount, own_mounts)
        if found is None:
            line = suggest_mount(target_mount)
            if line not in missing:
                missing.add(line)
                what = f"volume {target_mount.name}" if target_mount.kind == "volume" else target_mount.source
                problems.append(
                    f"{path} is {what}, which the backup container doesn't mount. "
                    f"Add this to its volumes (or limit what is backed up with backup.paths): {line}"
                )
            continue
        local_mount, base = found
        inside = _within(path, target_mount.destination) or ""
        local_path = posixpath.join(base, inside) if inside else base
        sources.append(
            Source(
                path,
                local_path,
                local_mount,
                writable=not local_mount.read_only and not target_mount.read_only,
                target_read_only=target_mount.read_only,
            )
        )
    return MountPlan(tuple(sources), tuple(problems))
