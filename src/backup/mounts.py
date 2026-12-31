"""Match the mounts of a target to the mounts of the backup container, so the backup can read the data.

The backup container can mount the data of its targets itself, read-only, anywhere it likes (`/sources/<anything>` is
only a convention). A target mount belongs to one of its own mounts when it is the same volume, or the same directory on
the host, or a directory inside a bind mount of a parent directory.

Without those mounts (and unless `BACKUP_MOUNTS=manual`), the data is read in a helper container that has the mounts of
the target. It has them below `/backup-data` (`/var/www/uploads` of the target is
`/backup-data/var/www/uploads` there), so no path of a target can clash with a mount of the backup container. restic
runs from `/backup-data` with relative paths, so snapshots hold the paths of the target.
"""

import posixpath
from collections.abc import Sequence
from dataclasses import dataclass

from backup.helper import HELPER_DATA, helper_path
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
    # Read in a helper container
    in_helper: bool = False

    @property
    def snapshot_path(self) -> str:
        """The path of the data inside a snapshot."""
        return self.target_path if self.in_helper else self.local_path


@dataclass(frozen=True)
class MountPlan:
    sources: tuple[Source, ...]
    problems: tuple[str, ...]
    # The container whose mounts a helper container takes over to read the data. None when the backup container reads
    # the data through its own mounts.
    helper: str | None = None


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
            # Either side may mount only a folder of the volume (a subpath)
            inside = _within("/" + target_mount.subpath, "/" + mount.subpath)
            if inside is None:
                continue
            rank, local = (0, not mount.read_only), posixpath.normpath(posixpath.join(mount.destination, inside))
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


def _through_helper(
    requests: Sequence[tuple[str, Mount]],
    own_mounts: Sequence[Mount],
    problems: list[str],
    helper: str,
) -> MountPlan:
    # The helper container has the mounts of the backup container too
    taken = [
        own.destination
        for own in own_mounts
        if _within(own.destination, HELPER_DATA) is not None or _within(HELPER_DATA, own.destination) is not None
    ]
    if taken:
        problems.append(
            f"the backup container has a mount at {', '.join(taken)}, but {HELPER_DATA} is where a helper container "
            "has the data it reads. Mount it somewhere else"
        )
        return MountPlan((), tuple(problems))
    sources = tuple(
        Source(path, helper_path(path), mount, not mount.read_only, target_read_only=mount.read_only, in_helper=True)
        for path, mount in requests
    )
    return MountPlan(sources, tuple(problems), helper)


def plan_mounts(
    target_mounts: Sequence[Mount],
    own_mounts: Sequence[Mount],
    paths: Sequence[str] | None,
    helper: str | None = None,
) -> MountPlan:
    """`paths` are paths inside the target. None selects the root of every mount of the target.

    `helper` is the container whose mounts a helper container takes over (the target). With it, data that the backup
    container doesn't mount itself is read that way, without it that is a problem (`BACKUP_MOUNTS=manual`). When the
    backup container mounts all of the data, it is read through those mounts either way."""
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

    located = [(path, target_mount, _find_local(target_mount, own_mounts)) for path, target_mount in requests]
    if helper is not None and any(found is None for _, _, found in located):
        return _through_helper(requests, own_mounts, problems, helper)

    missing: set[str] = set()
    for path, target_mount, found in located:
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
