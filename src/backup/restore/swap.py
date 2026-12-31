"""Doing an in-place restore that `plan` planned: restoring into a staging folder and swapping it with the
live data. This runs in the backup container or in a helper container, wherever the data is mounted.

A mount point can't be renamed or deleted. So the folders that lead to a mount inside another one stay where they are,
and only their content is replaced, and the content of a mounted file is overwritten.
"""

import contextlib
import os
import posixpath
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import replace

from backup.ownership import Ownership
from backup.restore.plan import (
    KEPT_PREFIX,
    RestoreError,
    RestoreFunction,
    RestoreItem,
    RestorePlan,
    escape_glob,
    folders_above,
)

STAGING_PREFIX = ".restore-"
DATABASE_COMPANIONS = ("-wal", "-shm", "-journal")


def _discard(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def _make_folders(path: str, owner: Ownership | None = None) -> None:
    """Make a folder and the missing ones above it. They belong to `owner`, or else to the owner of the folder they are
    in. A folder that is there stays as it is."""
    if os.path.isdir(path):
        return
    above = os.path.dirname(path)
    _make_folders(above)
    os.mkdir(path)
    (owner or replace(Ownership.of(above), mode=Ownership.of(path).mode)).apply(path)


def _move_aside(path: str, kept: str | None) -> None:
    """Move to `kept`, or delete when there is nothing to keep it in."""
    if kept is None:
        _discard(path)
    else:
        os.makedirs(os.path.dirname(kept), exist_ok=True)
        os.rename(path, kept)


def _check_mount_parents(new: str, mounted: Sequence[str], shown: str) -> None:
    """The folders that lead to a mount stay, so the snapshot can't have something else in their place."""
    for mount in mounted:
        path = new
        for name in mount.strip("/").split("/")[:-1]:
            path = os.path.join(path, name)
            if os.path.lexists(path) and (os.path.islink(path) or not os.path.isdir(path)):
                raise RestoreError(f"{shown}{mount} is a mount, but the snapshot has a file or link on the way to it")


def _swap_folder(live: str, new: str, kept: str | None, mounted: Sequence[str], skip: str = "") -> None:
    """Replace the content of `live` with that of `new`. Mount points (`mounted`, paths below `live`) can't be moved,
    and a folder that leads to one would take the mount with it, so those folders stay: only their content is replaced,
    and they get the owner and mode of the ones in `new`."""
    below: dict[str, list[str]] = {}
    for mount in mounted:
        name, _, rest = mount.strip("/").partition("/")
        below.setdefault(name, []).append(rest)
    for name in [name for name in os.listdir(live) if name != skip]:
        if name not in below:
            _move_aside(os.path.join(live, name), None if kept is None else os.path.join(kept, name))
    for name, rest in below.items():
        if "" not in rest and os.path.isdir(os.path.join(live, name)):
            _swap_folder(
                os.path.join(live, name),
                os.path.join(new, name),
                None if kept is None else os.path.join(kept, name),
                rest,
            )
            if os.path.isdir(os.path.join(new, name)):
                Ownership.of(os.path.join(new, name)).apply(os.path.join(live, name))
    for name in os.listdir(new) if os.path.isdir(new) else ():
        if name not in below:
            os.rename(os.path.join(new, name), os.path.join(live, name))


def _swap_whole(item: RestoreItem, staging: str, plan: RestorePlan) -> None:
    """All of the folder is replaced: what is there goes aside (into a folder inside it, as the folder itself may be
    a mount point), and what was restored takes its place."""
    destination = item.destination
    kept = os.path.join(destination, f"{KEPT_PREFIX}{plan.stamp}") if plan.keep else None
    _check_mount_parents(staging, item.mounted, item.target_path)
    _swap_folder(destination, staging, kept, item.mounted, skip=os.path.basename(staging))
    if owner := dict(item.folders).get("/"):
        owner.apply(destination)


def _copy_file(source: str, target: str) -> None:
    """Write the content of `source` into `target`, which stays the same file, with the owner and mode of `source`."""
    # Without O_CREAT for a file that is there: in a sticky folder, Linux refuses that for a file of another user
    flags = os.O_WRONLY | (os.O_TRUNC if os.path.exists(target) else os.O_CREAT | os.O_EXCL)
    with open(source, "rb") as reader, os.fdopen(os.open(target, flags, 0o600), "wb") as writer:
        shutil.copyfileobj(reader, writer)
    details = os.stat(source)
    # Only root may give a file away, and only the owner may change its mode
    with contextlib.suppress(PermissionError):
        os.chown(target, details.st_uid, details.st_gid)
    with contextlib.suppress(PermissionError):
        shutil.copystat(source, target)


def _overwrite(live: str, new: str, kept: str, shown: str) -> None:
    """Replace the content of a mounted file. Writing can fail halfway, so the old content is saved first (to `kept`, or
    only until this worked) and written back then."""
    if os.path.islink(new) or not os.path.isfile(new):
        raise RestoreError(f"{shown} is a mounted file, but not a file in the snapshot")
    saved = kept or f"{new}.old"
    os.makedirs(os.path.dirname(saved), mode=0o700, exist_ok=True)
    _copy_file(live, saved)
    try:
        _copy_file(new, live)
    except OSError as error:
        try:
            _copy_file(saved, live)
        except OSError:
            where = f", its old content is in {kept}" if kept else ""
            raise RestoreError(f"writing {shown} failed halfway ({error.strerror}){where}") from None
        raise RestoreError(f"writing {shown} failed ({error.strerror}), it has its old content again") from None


def _move_companions(live: str, plan: RestorePlan) -> None:
    """The write-ahead log and the shared memory of the old database don't fit the restored file."""
    for suffix in DATABASE_COMPANIONS:
        companion = live + suffix
        if os.path.lexists(companion):
            if plan.keep:
                os.rename(companion, f"{companion}{KEPT_PREFIX}{plan.stamp}")
            else:
                _discard(companion)


def _own_database(item: RestoreItem, live: str, new: str, plan: RestorePlan) -> None:
    """The dump of a database belongs to root, and the app couldn't write to it. It gets the owner and mode of the
    database it replaces, on a new host the recorded ones, and for a snapshot without them the owner of the folder."""
    if os.path.exists(live):
        Ownership.of(live).apply(new)
        return
    staging = f"{STAGING_PREFIX}{plan.stamp}"
    if plan.snapshot.folder_owner and all(name == staging for name in os.listdir(item.destination)):
        # An empty folder is a new one. The app has to write to it too: SQLite makes its journal there
        plan.snapshot.folder_owner.apply(item.destination)
    around = Ownership.of(item.destination)
    (plan.snapshot.owner or replace(around, mode=Ownership.of(new).mode)).apply(new)


def _swap_part(item: RestoreItem, part: str, staging: str, plan: RestorePlan) -> None:
    relative = part.lstrip("/")
    live = os.path.join(item.destination, relative)
    new = os.path.join(staging, relative)
    if not os.path.lexists(new):
        raise RestoreError(f"{item.shown(part)} isn't in snapshot {plan.snapshot.short_id}")
    if mounted := item.mounted_in(part):
        _check_mount_parents(new, mounted, item.shown(part))
        os.makedirs(live, exist_ok=True)
        _swap_folder(live, new, f"{live}{KEPT_PREFIX}{plan.stamp}" if plan.keep else None, mounted)
        if owner := dict(item.folders).get(part):
            owner.apply(live)
        return
    if item.database:
        _own_database(item, live, new, plan)
    if item.file_mount:
        if item.database:
            _move_companions(live, plan)
        _overwrite(live, new, item.kept, item.shown(part))
        return
    if os.path.lexists(live):
        _move_aside(live, f"{live}{KEPT_PREFIX}{plan.stamp}" if plan.keep else None)
    if item.database:
        _move_companions(live, plan)
    for above in folders_above(part):
        restored = Ownership.of(os.path.join(staging, above.lstrip("/")))
        _make_folders(os.path.join(item.destination, above.lstrip("/")), restored)
    os.rename(new, live)


def _restore_staging(item: RestoreItem, snapshot: str, staging: str, restore: RestoreFunction) -> int:
    """Restore an item into its staging folder, without the data of the mounts inside it. restic can't combine includes
    and excludes, so a part with a mount in it is restored by itself."""
    if item.whole:
        return restore(snapshot, item.folder, staging, (), tuple(escape_glob(path) for path in item.mounted))
    total = 0
    plain = tuple(escape_glob(part) for part in item.parts if not item.mounted_in(part))
    if plain:
        total += restore(snapshot, item.folder, staging, plain, ())
    for part in item.parts:
        if mounted := item.mounted_in(part):
            target = os.path.join(staging, part.lstrip("/"))
            os.makedirs(target, exist_ok=True)
            folder = posixpath.join(item.folder, part.lstrip("/"))
            total += restore(snapshot, folder, target, (), tuple(escape_glob(path) for path in mounted))
    return total


def restore_in_place(plan: RestorePlan, restore: RestoreFunction) -> int:
    """For each folder: restore into a staging folder next to the live data (the same file system, so the swap is a
    rename), and only when that worked move what is there aside and the restored data in. A restore that fails halfway
    leaves the live data as it was. A mounted file is restored into a temporary folder and written into the old one.
    The caller has stopped the container."""
    total = 0
    for item in plan.items:
        _make_folders(item.destination, dict(item.folders).get("/"))
        if item.file_mount:
            # Nothing is renamed, and the folder around the file may be on a disk that is too small for it
            staging = tempfile.mkdtemp(prefix="restore-")
        else:
            staging = os.path.join(item.destination, f"{STAGING_PREFIX}{plan.stamp}")
            os.makedirs(staging)
        try:
            total += _restore_staging(item, plan.snapshot.id, staging, restore)
            if item.whole:
                _swap_whole(item, staging, plan)
            else:
                for part in item.parts:
                    _swap_part(item, part, staging, plan)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    return total
