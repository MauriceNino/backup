"""Restoring files: what to restore from where to where (`plan_restore`), and doing it (`restore_to_directory`,
`restore_in_place`). This module doesn't know Docker: stopping and starting the container is up to the caller.

Snapshots hold the data as the backup container saw it (`/sources/uploads/...`), and say in their tags which path of the
container that was (`/var/www/uploads`). A restore works folder by folder: each source is restored from
`snapshot:folder` into the matching place, so the result has the paths of the container.
"""

import json
import logging
import os
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from backup.helper import helper_argv
from backup.mounts import Source
from backup.snapshots import SnapshotInfo

log = logging.getLogger("backup")

_GLOB = re.compile(r"([*?\[\]\\])")
_PROGRESS = re.compile(r"\s*\d+%\s*")
KEPT_PREFIX = ".before-restore-"
STAGING_PREFIX = ".restore-"
DATABASE_COMPANIONS = ("-wal", "-shm", "-journal")
# What `backup _apply_restore` prints in front of the reason when the restore in a helper container fails
RESTORE_ERROR = "RESTORE-ERROR: "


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


def describe_plan(
    plan: RestorePlan,
    container: str | None,
    location: str,
    will_stop: bool,
    running: bool = False,
    will_start: bool = True,
    footer: bool = True,
) -> list[str]:
    """What the restore does. Without `footer`, leaves out what happens to the container and the old data, for all but
    the last of several plans that are restored together."""
    snapshot = plan.snapshot
    when = snapshot.time.astimezone().strftime("%Y-%m-%d %H:%M")
    lines = [f"Restoring snapshot {snapshot.short_id} of {snapshot.job or '?'} ({when}) from {location}:"]
    for item in plan.items:
        for part in item.parts:
            where = item.destination if part == "/" else posixpath.join(item.destination, part.lstrip("/"))
            lines.append(f"  {item.shown(part)}  ->  {where}")
    if plan.in_place and footer:
        if will_stop:
            lines.append(
                f"  stop {container}, and start it again when the data is back"
                if will_start
                else f"  stop {container}, and leave it stopped when the data is back"
            )
        elif running and container:
            lines.append(f"  {container} keeps running while the data is replaced")
        elif container:
            lines.append(f"  {container} isn't running")
        lines.append(
            "  what is there now is "
            + (f"moved aside, to {KEPT_PREFIX}{plan.stamp} next to or inside it" if plan.keep else "DELETED")
        )
    return lines


def existing(plan: RestorePlan) -> list[str]:
    """Where a restore into a directory would overwrite something."""
    found: list[str] = []
    for item in plan.items:
        for part in item.parts:
            path = item.destination if part == "/" else posixpath.join(item.destination, part.lstrip("/"))
            if (os.path.isdir(path) and os.listdir(path)) or os.path.isfile(path):
                found.append(path)
    return found


RestoreFunction = Callable[[str, str, str, Sequence[str]], int]


def restore_to_directory(plan: RestorePlan, restore: RestoreFunction) -> int:
    """`restore(snapshot id, folder, target, includes)` is restic's restore. Returns the number of files."""
    total = 0
    for item in plan.items:
        os.makedirs(item.destination, exist_ok=True)
        total += restore(plan.snapshot.id, item.folder, item.destination, item.includes)
    return total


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


def plan_to_json(plan: RestorePlan) -> str:
    """What `restore_in_place` needs of a plan, for running it in a helper container."""
    return json.dumps(
        {
            "snapshot": plan.snapshot.id,
            "stamp": plan.stamp,
            "keep": plan.keep,
            "items": [
                {
                    "target_path": item.target_path,
                    "folder": item.folder,
                    "parts": list(item.parts),
                    "destination": item.destination,
                    "database": item.database,
                }
                for item in plan.items
            ],
        }
    )


def plan_from_json(text: str) -> RestorePlan:
    """The plan `plan_to_json` made, in place and without the details of the snapshot that only the caller needs."""
    data = json.loads(text)
    snapshot = SnapshotInfo(str(data["snapshot"]), datetime.now().astimezone(), (), (), None, "")
    items = tuple(
        RestoreItem(
            str(item["target_path"]),
            str(item["folder"]),
            tuple(str(part) for part in item["parts"]),
            str(item["destination"]),
            None,
            bool(item["database"]),
        )
        for item in data["items"]
    )
    return RestorePlan(snapshot, items, True, str(data["stamp"]), bool(data["keep"]))


def restore_in_helper(plan: RestorePlan, helper: str, env: Mapping[str, str], cancel: threading.Event) -> int:
    """`restore_in_place`, run in a helper container that has the (writable) mounts of the container `helper`. The
    destinations of the plan are paths of that container, which is where the helper sees them. `env` is the environment
    of the process that starts the helper: the credentials of the repository, and how to reach Docker."""
    argv = [
        *helper_argv(helper, forward_env=True, writable=True),
        sys.executable,
        "-m",
        "backup",
        "_apply_restore",
        plan_to_json(plan),
    ]
    try:
        process = subprocess.Popen(  # noqa: S603
            argv,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
        )
    except OSError as error:
        raise RestoreError(f"can't start the helper container: {error.strerror}") from None
    assert process.stdout is not None
    assert process.stderr is not None
    reasons: list[str] = []
    others: list[str] = []
    counts: list[str] = []

    def read_stdout() -> None:
        assert process.stdout is not None
        counts.extend(line.strip() for line in process.stdout if line.strip())

    def read_stderr() -> None:
        assert process.stderr is not None
        for raw in process.stderr:
            line = raw.rstrip("\n")
            if line.startswith(RESTORE_ERROR):
                reasons.append(line[len(RESTORE_ERROR) :])
            elif _PROGRESS.fullmatch(line):
                sys.stderr.write(line + "\n")
                sys.stderr.flush()
            elif line.strip():
                others.append(line.strip())

    readers = [threading.Thread(target=read_stdout, daemon=True), threading.Thread(target=read_stderr, daemon=True)]
    for reader in readers:
        reader.start()
    interrupted = False
    while True:
        try:
            code = process.wait(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            if cancel.is_set() and not interrupted:
                interrupted = True
                process.send_signal(signal.SIGINT)
    for reader in readers:
        reader.join()
    if code != 0:
        raise RestoreError(
            reasons[-1] if reasons else "; ".join(others[-3:]) or f"the helper container failed ({code})"
        )
    return int(counts[-1]) if counts and counts[-1].isdigit() else 0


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
