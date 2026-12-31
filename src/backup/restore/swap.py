"""Doing an in-place restore that `plan` planned: restoring into a staging folder and swapping it with the live data.
This runs in the backup container or in a helper container, wherever the data is mounted."""

import os
import shutil

from backup.restore.plan import KEPT_PREFIX, RestoreError, RestoreFunction, RestoreItem, RestorePlan

STAGING_PREFIX = ".restore-"

DATABASE_COMPANIONS = ("-wal", "-shm", "-journal")


def _discard(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def _swap_whole(item: RestoreItem, staging: str, plan: RestorePlan) -> None:
    """All of the folder is replaced: what is there goes aside (into a folder inside it, as the folder itself may be
    a mount point), and what was restored takes its place."""
    destination = item.destination
    staging_name = os.path.basename(staging)
    kept = os.path.join(destination, f"{KEPT_PREFIX}{plan.stamp}")
    old = [name for name in os.listdir(destination) if name != staging_name]
    if plan.keep and old:
        os.makedirs(kept)
    for name in old:
        path = os.path.join(destination, name)
        if plan.keep:
            os.rename(path, os.path.join(kept, name))
        else:
            _discard(path)
    for name in os.listdir(staging):
        os.rename(os.path.join(staging, name), os.path.join(destination, name))


def _swap_part(item: RestoreItem, part: str, staging: str, plan: RestorePlan) -> None:
    relative = part.lstrip("/")
    live = os.path.join(item.destination, relative)
    new = os.path.join(staging, relative)
    if not os.path.lexists(new):
        raise RestoreError(f"{item.shown(part)} isn't in snapshot {plan.snapshot.short_id}")
    if os.path.lexists(live):
        if plan.keep:
            os.rename(live, f"{live}{KEPT_PREFIX}{plan.stamp}")
        else:
            _discard(live)
    if item.database:
        # The write-ahead log and the shared memory of the old database don't fit the restored file
        for suffix in DATABASE_COMPANIONS:
            companion = live + suffix
            if os.path.lexists(companion):
                if plan.keep:
                    os.rename(companion, f"{companion}{KEPT_PREFIX}{plan.stamp}")
                else:
                    _discard(companion)
    os.makedirs(os.path.dirname(live), exist_ok=True)
    os.rename(new, live)


def restore_in_place(plan: RestorePlan, restore: RestoreFunction) -> int:
    """For each folder: restore into a staging folder next to the live data (the same file system, so the swap is a
    rename), and only when that worked move what is there aside and the restored data in. A restore that fails halfway
    leaves the live data as it was. The caller has stopped the container."""
    total = 0
    for item in plan.items:
        os.makedirs(item.destination, exist_ok=True)
        staging = os.path.join(item.destination, f"{STAGING_PREFIX}{plan.stamp}")
        os.makedirs(staging)
        try:
            total += restore(plan.snapshot.id, item.folder, staging, item.includes)
            if item.whole:
                _swap_whole(item, staging, plan)
            else:
                for part in item.parts:
                    _swap_part(item, part, staging, plan)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    return total
