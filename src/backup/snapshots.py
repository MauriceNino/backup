"""Snapshots as the CLI shows them: parsing restic's JSON, the path mapping stored in the tags, and choosing a snapshot
by id, `latest` or time. No restic and no Docker in here."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, cast
from urllib.parse import quote, unquote

from backup.ownership import Ownership

JOB_PREFIX = "job:"
SOURCE_PREFIX = "src:"
STDIN_PREFIX = "stdin:"
OWNER_PREFIX = "owner:"
FOLDER_OWNER_PREFIX = "folder-owner:"
# Marks a snapshot of files. Snapshots from before it was added have no such tag, but no stdin tag either.
FILES_TAG = "files"
_SAFE = "/ _.-+@:~"


class SnapshotError(ValueError):
    """A snapshot can't be chosen, the message says why."""


def _encode(text: str) -> str:
    """Tags are split at commas by restic, and we split ours at `=`, so those (and `%`) are escaped."""
    return quote(text, safe=_SAFE)


def source_tag(local_path: str, target_path: str) -> str:
    """Tells where the data of a snapshot came from: `local_path` is where the backup container saw it (and where
    the snapshot has it), `target_path` where the container that was backed up saw it. This is what makes restores and
    `backup files` show familiar paths without the container being there."""
    return f"{SOURCE_PREFIX}{_encode(local_path)}={_encode(target_path)}"


def stdin_tag(kind: str) -> str:
    """Marks a snapshot that holds a stdin backup (`mariadb`, `mysql`, `postgres`, `sqlite` or `command`)."""
    return f"{STDIN_PREFIX}{kind}"


def owner_tags(database: Ownership, folder: Ownership) -> tuple[str, str]:
    """Who a SQLite database and the folder around it belong to. The dump of it doesn't have that."""
    return f"{OWNER_PREFIX}{database}", f"{FOLDER_OWNER_PREFIX}{folder}"


def parse_source_tag(tag: str) -> tuple[str, str] | None:
    """`(target_path, local_path)` or None for other tags."""
    if not tag.startswith(SOURCE_PREFIX):
        return None
    local, sep, target = tag[len(SOURCE_PREFIX) :].partition("=")
    if not sep or not local or not target:
        return None
    return unquote(target), unquote(local)


@dataclass(frozen=True)
class SnapshotInfo:
    id: str
    time: datetime
    tags: tuple[str, ...]
    paths: tuple[str, ...]
    size: int | None
    location: str

    @property
    def short_id(self) -> str:
        return self.id[:8]

    @property
    def job(self) -> str | None:
        return next((tag[len(JOB_PREFIX) :] for tag in self.tags if tag.startswith(JOB_PREFIX)), None)

    @property
    def stdin(self) -> str | None:
        """What kind of stdin backup the snapshot holds, None for a snapshot of files."""
        return next((tag[len(STDIN_PREFIX) :] for tag in self.tags if tag.startswith(STDIN_PREFIX)), None)

    @property
    def kind(self) -> str:
        """`files`, or the kind of stdin backup."""
        return self.stdin or FILES_TAG

    @property
    def owner(self) -> Ownership | None:
        """Of the SQLite database it holds. Snapshots from before it was recorded don't have it."""
        return self._ownership(OWNER_PREFIX)

    @property
    def folder_owner(self) -> Ownership | None:
        """Of the folder the SQLite database was in."""
        return self._ownership(FOLDER_OWNER_PREFIX)

    def _ownership(self, prefix: str) -> Ownership | None:
        return next((Ownership.parse(tag[len(prefix) :]) for tag in self.tags if tag.startswith(prefix)), None)

    @property
    def sources(self) -> tuple[tuple[str, str], ...]:
        """`(target_path, local_path)` for everything in the snapshot. Snapshots without our tags (made by something
        else) have their paths as they are."""
        found = [pair for tag in self.tags if (pair := parse_source_tag(tag))]
        return tuple(found) if found else tuple((path, path) for path in self.paths)


def parse_snapshots(data: object, location: str) -> list[SnapshotInfo]:
    """From `restic snapshots --json`."""
    result: list[SnapshotInfo] = []
    for item in cast("list[Mapping[str, Any]]", data if isinstance(data, list) else []):
        summary = item.get("summary")
        size = cast("Mapping[str, Any]", summary).get("total_bytes_processed") if isinstance(summary, dict) else None
        result.append(
            SnapshotInfo(
                id=str(item["id"]),
                time=datetime.fromisoformat(str(item["time"])),
                tags=tuple(str(t) for t in cast("Sequence[object]", item.get("tags") or [])),
                paths=tuple(str(p) for p in cast("Sequence[object]", item.get("paths") or [])),
                size=size if isinstance(size, int) else None,
                location=location,
            )
        )
    return sorted(result, key=lambda s: s.time)


_UNITS = {"minute": 60, "hour": 3600, "day": 86400, "week": 7 * 86400}
_AGO = re.compile(r"(\d+)\s*(minute|hour|day|week)s?\s+ago")
_CLOCK = re.compile(r"(\d{1,2}):(\d{2})(?::(\d{2}))?")


def _clock(text: str) -> time:
    match = _CLOCK.fullmatch(text.strip())
    if not match:
        raise ValueError
    return time(int(match[1]), int(match[2]), int(match[3] or 0))


def _end_of(day: datetime) -> datetime:
    return day.replace(hour=23, minute=59, second=59, microsecond=999999)


def parse_when(text: str, now: datetime) -> datetime:
    """A point in time, in the time zone of `now`. A day without a time means the end of it, so `2026-11-29` picks the
    state at the end of that day.

    Accepted: `2026-11-29`, `2026-11-29 04:00`, `2026-11-29T04:00:30`, `today`, `yesterday`, `yesterday 04:00`,
    `today 12:30`, `now`, `3 days ago`, `2 hours ago`.
    """
    raw = " ".join(text.strip().lower().split())
    try:
        if raw == "now":
            return now
        if match := _AGO.fullmatch(raw):
            return now - timedelta(seconds=int(match[1]) * _UNITS[match[2]])
        word, _, rest = raw.partition(" ")
        if word in ("today", "yesterday"):
            day = now - timedelta(days=1) if word == "yesterday" else now
            if not rest:
                return now if word == "today" else _end_of(day)
            return datetime.combine(day.date(), _clock(rest), tzinfo=now.tzinfo)
        normalized = raw.replace("t", " ", 1) if re.match(r"\d{4}-\d{2}-\d{2}t", raw) else raw
        date_part, _, clock_part = normalized.partition(" ")
        day = datetime.fromisoformat(date_part)
        if not clock_part:
            return _end_of(day.replace(tzinfo=now.tzinfo))
        return datetime.combine(day.date(), _clock(clock_part), tzinfo=now.tzinfo)
    except ValueError:
        raise ValueError(
            f"can't read {text!r} as a time. Use a snapshot id, latest, a date (2026-11-29), a date and time "
            "(2026-11-29 04:00), today or yesterday with a time (yesterday 04:00), or 3 days ago"
        ) from None


def resolve_snapshot(snapshots: Sequence[SnapshotInfo], spec: str, now: datetime) -> SnapshotInfo:
    """`spec` is an id (or the start of one), `latest`, or a time, which picks the newest snapshot at or before it.
    `snapshots` are the ones of one job in one location."""
    if not snapshots:
        raise SnapshotError("there are no snapshots")
    ordered = sorted(snapshots, key=lambda s: s.time)
    if spec == "latest":
        return ordered[-1]
    if re.fullmatch(r"[0-9a-f]{4,64}", spec.lower()):
        matches = [s for s in ordered if s.id.startswith(spec.lower())]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise SnapshotError(f"{spec} matches {len(matches)} snapshots, use more of the id")
    try:
        when = parse_when(spec, now)
    except ValueError as error:
        if re.fullmatch(r"[0-9a-f]{4,64}", spec.lower()):
            raise SnapshotError(f"no snapshot has the id {spec}") from None
        raise SnapshotError(str(error)) from None
    chosen = [s for s in ordered if s.time <= when]
    if not chosen:
        oldest = ordered[0].time.astimezone(now.tzinfo).strftime("%Y-%m-%d %H:%M")
        raise SnapshotError(f"there is no snapshot from before {spec} (the oldest is from {oldest})")
    return chosen[-1]
