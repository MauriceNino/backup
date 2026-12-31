"""What to restore from where to where (`plan_restore`).

Snapshots hold the data as the backup container saw it (`/sources/uploads/...`), and say in their tags which path of the
container that was (`/var/www/uploads`). A restore works folder by folder: each source is restored from
`snapshot:folder` into the matching place, so the result has the paths of the container.

A container can have a mount inside another one (`/app` and `/app/uploads`). In place, each of them is restored on its
own file system, so the outer one leaves the inner one out.
"""

import posixpath
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace

from backup.helper import helper_path
from backup.mounts import Source
from backup.ownership import Ownership
from backup.snapshots import SnapshotInfo
from backup.targets import Mount

KEPT_PREFIX = ".before-restore-"

_GLOB = re.compile(r"([*?\[\]\\])")

# (snapshot id, folder, target, includes, excludes)
RestoreFunction = Callable[[str, str, str, Sequence[str], Sequence[str]], int]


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
    # Mounts inside the folder, as paths below it: they aren't part of this restore and are left where they are
    mounted: tuple[str, ...] = ()
    # A file that is a mount of its own: it can't be renamed, so its content is overwritten
    file_mount: bool = False
    # Where the old content of that file is saved
    kept: str = ""
    # The owner and mode in the snapshot of the folders that restic restores into, by the part (`/` is the folder
    # itself). It only sets those of what is below them
    folders: tuple[tuple[str, Ownership], ...] = ()

    @property
    def whole(self) -> bool:
        return "/" in self.parts

    @property
    def includes(self) -> tuple[str, ...]:
        return () if self.whole else tuple(escape_glob(part) for part in self.parts)

    def mounted_in(self, part: str) -> tuple[str, ...]:
        """The mounts inside a part, as paths below that part."""
        return tuple(inside for path in self.mounted if (inside := _below(path, part)) not in (None, "/"))

    def shown(self, part: str) -> str:
        return self.target_path if part == "/" else posixpath.join(self.target_path, part.lstrip("/"))


@dataclass(frozen=True)
class RestorePlan:
    snapshot: SnapshotInfo
    items: tuple[RestoreItem, ...]
    in_place: bool
    stamp: str
    keep: bool = True
    # Mounts whose data was asked for, but that no item restores: their container path and why
    left: tuple[tuple[str, str], ...] = ()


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


def folders_above(path: str) -> tuple[str, ...]:
    """The folders above a path, without `/`: `/a` and `/a/b` for `/a/b/c`."""
    names = path.strip("/").split("/")[:-1]
    return tuple("/" + "/".join(names[: count + 1]) for count in range(len(names)))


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


def _inside(folder: str, mounts: Sequence[str]) -> tuple[str, ...]:
    """The mounts inside a folder of the container, as paths below it. Only the outermost ones count."""
    below = sorted(inside for mount in mounts if (inside := _below(mount, folder)) not in (None, "/"))
    return tuple(path for path in below if not any(_below(path, other) not in (None, "/") for other in below))


def _contains(folder: str, path: str) -> bool:
    """Whether `path` is inside `folder`, and not the folder itself."""
    return _below(path, folder) not in (None, "/")


def _missing(snapshot: SnapshotInfo, folder: str) -> RestoreError:
    return RestoreError(f"{folder} isn't in snapshot {snapshot.short_id}, which has: {', '.join(snapshot.paths)}")


def _as_part(target: str, folder: str, parts: Sequence[str]) -> tuple[str, str, Sequence[str]]:
    """A single file is restored from its folder, as a part of it."""
    return posixpath.dirname(target), posixpath.dirname(folder), ("/" + posixpath.basename(target),)


def _split_at_mounts(parts: Sequence[str], mounted: Sequence[str]) -> tuple[list[str], dict[str, set[str]]]:
    """Split what is asked of a folder into the parts that are its own, and what each mount inside it is asked for."""
    own: list[str] = []
    of_mounts: dict[str, set[str]] = {}
    for part in parts:
        holding = next((mount for mount in mounted if _below(part, mount) is not None), None)
        if holding is not None:
            of_mounts.setdefault(holding, set()).add(_below(part, holding) or "/")
            continue
        own.append(part)
        for mount in mounted:
            if _below(mount, part) is not None:
                of_mounts.setdefault(mount, set()).add("/")
    return own, of_mounts


@dataclass
class _InPlacePlanner:
    """Plans the items of an in-place restore. A mount inside another one gets an item of its own."""

    snapshot: SnapshotInfo
    current: Mapping[str, Source]
    mounts: Mapping[str, Mount]
    node_type: Callable[[str], str | None]
    has_content: Callable[[str], bool]
    helper: bool
    stamp: str
    keep: bool
    database: bool
    spare: str
    owners: Callable[[Sequence[str]], Mapping[str, Ownership]]
    # The folder of each source in the snapshot, by container path
    local_of: dict[str, str] = field(init=False)
    # What is still to plan, by container path: the parts and the folder in the snapshot
    pending: dict[str, tuple[Sequence[str], str]] = field(
        init=False, default_factory=dict[str, tuple[Sequence[str], str]]
    )
    selected: tuple[str, ...] = field(init=False, default=())
    left: dict[str, str] = field(init=False, default_factory=dict[str, str])

    def __post_init__(self) -> None:
        self.local_of = dict(self.snapshot.sources)

    def plan(self, selected: Mapping[str, Sequence[str]]) -> tuple[list[RestoreItem], dict[str, str]]:
        """The items, and the mounts that are left as they are, with why."""
        self.pending = {target: (parts, self.local_of[target]) for target, parts in selected.items()}
        self.selected = tuple(selected)
        items: list[RestoreItem] = []
        while self.pending:
            # Outer before inner, so all that is asked of a mount is known when it is its turn
            target = next(t for t in self.pending if not any(_contains(other, t) for other in self.pending))
            parts, folder = self.pending.pop(target)
            if item := self._item(target, parts, folder):
                items.append(self._with_folders(item))
        return items, self.left

    def _with_folders(self, item: RestoreItem) -> RestoreItem:
        # The dump of a database is at the root of its snapshot, and has no folder
        if item.folder == "/":
            return item
        tops = ("/", *(part for part in item.parts if item.mounted_in(part)))
        folders = {part: posixpath.join(item.folder, part.lstrip("/")).rstrip("/") for part in tops}
        found = self.owners(tuple(folders.values()))
        return replace(item, folders=tuple((part, found[path]) for part, path in folders.items() if path in found))

    def _extra_source(self, target: str) -> Source:
        """A mount that isn't backed up on its own. Only a helper container gets to restore those."""
        return Source(target, helper_path(target), self.mounts[target], writable=True, in_helper=True)

    def _item(self, target: str, parts: Sequence[str], folder: str) -> RestoreItem | None:
        # A mount that isn't a source of the snapshot, found inside one that is
        extra = target not in self.local_of
        kind = self.node_type(folder)
        if extra and (kind is None or (kind == "dir" and not self.has_content(folder))):
            self.left[target] = "the snapshot has nothing of it"
            return None
        if kind is None:
            raise _missing(self.snapshot, folder)
        source = self._extra_source(target) if extra else self.current.get(target)
        if source is None:
            raise RestoreError(
                f"{target} isn't mounted in the container any more, so it can't be restored in place. "
                "Restore it into a directory with --to instead"
            )
        if kind != "dir":
            return self._file_item(target, folder, source)

        # For a mount that isn't a source, the sources inside it are restored by their own items
        mounted = _inside(target, [*self.mounts, *(self.selected if extra else ())])
        own, of_mounts = _split_at_mounts(parts, mounted)
        for below, asked in of_mounts.items():
            self._hand_down(posixpath.join(target, below.lstrip("/")), asked, posixpath.join(folder, below.lstrip("/")))
        if not own:
            return None
        return RestoreItem(target, folder, tuple(own), source.local_path, source, self.database, mounted)

    def _hand_down(self, path: str, asked: set[str], folder: str) -> None:
        """What an outer folder leaves to a mount inside it: plan it, or note why it is left."""
        # A source of its own is restored by itself, and what isn't a mount belongs to one further out
        if path in self.local_of or path not in self.mounts:
            return
        if not self.helper:
            self.left[path] = "it isn't backed up on its own"
        elif self.mounts[path].read_only:
            self.left[path] = "it is read-only"
        else:
            wanted = {*self.pending.get(path, ((), ""))[0], *asked}
            self.pending[path] = (["/"] if "/" in wanted else sorted(wanted), folder)

    def _file_item(self, target: str, folder: str, source: Source) -> RestoreItem | None:
        target_folder, folder, parts = _as_part(target, folder, ())
        nested = any(_contains(path, target) for path in self.mounts)
        file_mount = target in self.mounts
        if file_mount and nested and source.target_read_only:
            self.left[target] = "it is a read-only file"
            return None
        kept = self._old_file_path(target, nested) if file_mount and self.keep else ""
        return RestoreItem(
            target_folder,
            folder,
            tuple(parts),
            posixpath.dirname(source.local_path),
            source,
            self.database,
            file_mount=file_mount,
            kept=kept,
        )

    def _old_file_path(self, target: str, nested: bool) -> str:
        """Where the old content of a mounted file goes: next to it when that is in another mount, which lasts, and into
        `spare` when the folder around it is the container's own file system."""
        suffix = f"{KEPT_PREFIX}{self.stamp}"
        if nested and self.helper:
            # A helper container sees the file in the mount around it, like the container does
            return (self.current[target].local_path if target in self.current else helper_path(target)) + suffix
        around = max((path for path in self.current if _contains(path, target)), key=len, default=None)
        if around is not None:
            return posixpath.join(self.current[around].local_path, posixpath.relpath(target, around)) + suffix
        return posixpath.join(self.spare, target.lstrip("/"))


def _directory_items(
    snapshot: SnapshotInfo,
    selected: Mapping[str, Sequence[str]],
    directory: str,
    node_type: Callable[[str], str | None],
    database: bool,
) -> list[RestoreItem]:
    local_of = dict(snapshot.sources)
    items: list[RestoreItem] = []
    for target, parts in selected.items():
        folder = local_of[target]
        kind = node_type(folder)
        if kind is None:
            raise _missing(snapshot, folder)
        if kind != "dir":
            target, folder, parts = _as_part(target, folder, parts)
        destination = posixpath.join(directory, target.lstrip("/"))
        items.append(RestoreItem(target, folder, tuple(parts), destination, database=database))
    return items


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
    mounts: Sequence[Mount] = (),
    helper: bool = False,
    has_content: Callable[[str], bool] = lambda _folder: True,
    spare: str = "",
    owners: Callable[[Sequence[str]], Mapping[str, Ownership]] = lambda _folders: {},
) -> RestorePlan:
    """With `directory`, restore into it. With `current` (the sources of the container as the backup container sees
    them now, by container path), restore in place.

    `mounts` are the mounts of the container. With `helper`, a helper container reads and writes them, so a mount inside
    another one that isn't backed up on its own can be restored from the data of the outer one. `spare` is a lasting
    folder for the old content of a mounted file that has no other place. `owners` tells who folders of the snapshot
    belong to."""
    if (directory is None) == (current is None):
        raise ValueError("a restore goes either into a directory or in place")
    selected = select_parts(snapshot.sources, paths)
    if current is None:
        assert directory is not None
        items = _directory_items(snapshot, selected, directory, node_type, database)
        return RestorePlan(snapshot, tuple(items), False, stamp, keep)
    by_path = {mount.destination: mount for mount in mounts}
    planner = _InPlacePlanner(
        snapshot, current, by_path, node_type, has_content, helper, stamp, keep, database, spare, owners
    )
    items, left = planner.plan(selected)
    if not items:
        reasons = ", ".join(f"{path} ({why})" for path, why in sorted(left.items()))
        raise RestoreError(f"Nothing can be restored in place: {reasons}. Restore into a directory with --to instead")
    return RestorePlan(snapshot, tuple(items), True, stamp, keep, tuple(sorted(left.items())))


def not_writable(plan: RestorePlan) -> list[Source]:
    """The sources of an in-place restore that the backup container may not write to."""
    return [item.source for item in plan.items if item.source is not None and not item.source.writable]
