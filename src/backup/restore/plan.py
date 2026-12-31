"""What to restore from where to where (`plan_restore`).

Snapshots hold the data as the backup container saw it (`/sources/uploads/...`), and say in their tags which path of the
container that was (`/var/www/uploads`). A restore works folder by folder: each source is restored from
`snapshot:folder` into the matching place, so the result has the paths of the container.
"""

import posixpath
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from backup.mounts import Source
from backup.snapshots import SnapshotInfo

KEPT_PREFIX = ".before-restore-"

_GLOB = re.compile(r"([*?\[\]\\])")

RestoreFunction = Callable[[str, str, str, Sequence[str]], int]


class RestoreError(Exception):
    """The restore can't be planned or done, the message says why and what to do."""


def escape_glob(path: str) -> str:
    """restic's `--include` takes patterns, paths with `*`, `?` or `[` in them have to be escaped."""
    return _GLOB.sub(lambda match: "\\" + match.group(1), path)


@dataclass(frozen=True)
class RestoreItem:
    """One folder of the snapshot, or parts of it."""

    # The path in the container, of the folder that is restored
    target_path: str
    # The folder in the snapshot
    folder: str
    # What of the folder: paths below it, `/` is all of it
    parts: tuple[str, ...]
    # Where the folder goes: restic writes the parts below it
    destination: str
    # The mount of the backup container it is restored into, for in-place restores
    source: Source | None = None
    # A SQLite database: the files next to it (the write-ahead log) belong to the old one and have to go
    database: bool = False

    @property
    def whole(self) -> bool:
        return "/" in self.parts

    @property
    def includes(self) -> tuple[str, ...]:
        return () if self.whole else tuple(escape_glob(part) for part in self.parts)

    def shown(self, part: str) -> str:
        return self.target_path if part == "/" else posixpath.join(self.target_path, part.lstrip("/"))


@dataclass(frozen=True)
class RestorePlan:
    snapshot: SnapshotInfo
    items: tuple[RestoreItem, ...]
    in_place: bool
    stamp: str
    keep: bool = True


def _normal(path: str) -> str:
    if not path.startswith("/"):
        raise RestoreError(f"{path} isn't an absolute path. Paths are the ones of the container, like /var/www/uploads")
    return posixpath.normpath(path)


def _below(path: str, base: str) -> str | None:
    """`path` relative to `base` as `/a/b`, `/` for the same path, None when it is somewhere else."""
    if path == base:
        return "/"
    prefix = base.rstrip("/") + "/"
    return "/" + path[len(prefix) :] if path.startswith(prefix) else None


def select_parts(sources: Sequence[tuple[str, str]], paths: Sequence[str]) -> dict[str, list[str]]:
    """Which parts of which source (by container path) a list of requested paths means. No paths means everything. A
    path above sources takes them whole, a path inside a source takes that part."""
    chosen: dict[str, list[str]] = {}
    if not paths:
        return {target: ["/"] for target, _ in sources}
    known = ", ".join(target for target, _ in sources) or "nothing"
    for raw in paths:
        wanted = _normal(raw)
        matched = False
        for target, _ in sources:
            if (inside := _below(wanted, target)) is not None:
                chosen.setdefault(target, []).append(inside)
                matched = True
            elif _below(target, wanted) is not None:
                chosen.setdefault(target, []).append("/")
                matched = True
        if not matched:
            raise RestoreError(f"{raw} isn't part of this snapshot, which has: {known}")
    return {target: ["/"] if "/" in parts else sorted(set(parts)) for target, parts in chosen.items()}


def plan_restore(
    snapshot: SnapshotInfo,
    paths: Sequence[str],
    *,
    stamp: str,
    node_type: Callable[[str], str | None],
    directory: str | None = None,
    current: Mapping[str, Source] | None = None,
    keep: bool = True,
    database: bool = False,
) -> RestorePlan:
    """With `directory`, restore into it. With `current` (the sources of the container as the backup container sees
    them now, by container path), restore in place."""
    if (directory is None) == (current is None):
        raise ValueError("a restore goes either into a directory or in place")
    sources = snapshot.sources
    local_of = dict(sources)
    selected = select_parts(sources, paths)
    items: list[RestoreItem] = []
    for target, parts in selected.items():
        folder = local_of[target]
        kind = node_type(folder)
        if kind is None:
            raise RestoreError(
                f"{folder} isn't in snapshot {snapshot.short_id}, which has: {', '.join(snapshot.paths)}"
            )
        target_folder = target
        if kind != "dir":
            # A single file is restored from its folder, as a part of it
            target_folder, parts = posixpath.dirname(target), ("/" + posixpath.basename(target),)
            folder = posixpath.dirname(folder)
        source: Source | None = None
        if current is None:
            assert directory is not None
            destination = posixpath.join(directory, target_folder.lstrip("/"))
        else:
            source = current.get(target)
            if source is None:
                raise RestoreError(
                    f"{target} isn't mounted in the container any more, so it can't be restored in place. "
                    "Restore it into a directory with --to instead"
                )
            destination = source.local_path if kind == "dir" else posixpath.dirname(source.local_path)
        items.append(RestoreItem(target_folder, folder, tuple(parts), destination, source, database))
    return RestorePlan(snapshot, tuple(items), current is not None, stamp, keep)


def not_writable(plan: RestorePlan) -> list[Source]:
    """The sources of an in-place restore that the backup container may not write to."""
    return [item.source for item in plan.items if item.source is not None and not item.source.writable]
