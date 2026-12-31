"""Showing a restore plan, restoring into a directory (`restore_to_directory`), and starting an in-place restore in a
helper container (`restore_in_helper`)."""

import json
import os
import posixpath
import re
import signal
import subprocess
import sys
import threading
from collections.abc import Mapping
from datetime import datetime

from backup.helper import HELPER_DATA, helper_argv
from backup.ownership import Ownership
from backup.restore.plan import KEPT_PREFIX, RestoreError, RestoreFunction, RestoreItem, RestorePlan
from backup.snapshots import SnapshotInfo

_PROGRESS = re.compile(r"\s*\d+%\s*")

# What `backup _apply_restore` prints in front of the reason when the restore in a helper container fails
RESTORE_ERROR = "RESTORE-ERROR: "


def shown_path(item: RestoreItem, path: str) -> str:
    """Where a file goes, as the user knows it: in a helper container that is the path of the container."""
    return path.removeprefix(HELPER_DATA) if item.source is not None and item.source.in_helper else path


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
            lines.append(f"  {item.shown(part)}  ->  {shown_path(item, where)}")
    for item in plan.items:
        if item.file_mount:
            old = f", the old content is saved to {shown_path(item, item.kept)}" if item.kept else ""
            lines.append(f"  {item.shown(item.parts[0])} is a mounted file and is overwritten{old}")
    for path, why in plan.left:
        lines.append(f"  {path} is left as it is, as {why}")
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
        if not plan.keep:
            lines.append("  what is there now is DELETED")
        elif not all(item.file_mount for item in plan.items):
            lines.append(f"  what is there now is moved aside, to {KEPT_PREFIX}{plan.stamp} next to or inside it")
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


def restore_to_directory(plan: RestorePlan, restore: RestoreFunction) -> int:
    """`restore` is restic's restore. Returns the number of files."""
    total = 0
    for item in plan.items:
        os.makedirs(item.destination, exist_ok=True)
        total += restore(plan.snapshot.id, item.folder, item.destination, item.includes, ())
    return total


def plan_to_json(plan: RestorePlan) -> str:
    """What `swap.restore_in_place` needs of a plan, for running it in a helper container."""
    return json.dumps(
        {
            "snapshot": plan.snapshot.id,
            "tags": list(plan.snapshot.tags),
            "stamp": plan.stamp,
            "keep": plan.keep,
            "items": [
                {
                    "target_path": item.target_path,
                    "folder": item.folder,
                    "parts": list(item.parts),
                    "destination": item.destination,
                    "database": item.database,
                    "mounted": list(item.mounted),
                    "file_mount": item.file_mount,
                    "kept": item.kept,
                    "folders": {path: str(owner) for path, owner in item.folders},
                }
                for item in plan.items
            ],
        }
    )


def plan_from_json(text: str) -> RestorePlan:
    """The plan `plan_to_json` made, in place and without the details of the snapshot that only the caller needs."""
    data = json.loads(text)
    tags = tuple(str(tag) for tag in data["tags"])
    snapshot = SnapshotInfo(str(data["snapshot"]), datetime.now().astimezone(), tags, (), None, "")
    items = tuple(
        RestoreItem(
            str(item["target_path"]),
            str(item["folder"]),
            tuple(str(part) for part in item["parts"]),
            str(item["destination"]),
            None,
            bool(item["database"]),
            tuple(str(path) for path in item["mounted"]),
            bool(item["file_mount"]),
            str(item["kept"]),
            tuple((path, owner) for path, text in item["folders"].items() if (owner := Ownership.parse(text))),
        )
        for item in data["items"]
    )
    return RestorePlan(snapshot, items, True, str(data["stamp"]), bool(data["keep"]))


def restore_in_helper(plan: RestorePlan, helper: str, env: Mapping[str, str], cancel: threading.Event) -> int:
    """`swap.restore_in_place`, run in a helper container that has the (writable) mounts of the container `helper`.
    The destinations of the plan are paths of the helper container (below `HELPER_DATA`). `env` is the environment of
    the process that starts the helper: the credentials of the repository, and how to reach Docker."""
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
