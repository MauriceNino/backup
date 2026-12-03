"""What the backup container remembers between runs: one small JSON file per job in the state directory.

Files are replaced atomically, so a crashed run never blocks later ones. Every process (the scheduler and `backup run`)
writes only the files of the jobs it touches. The one lock is the one that keeps a second scheduler out: the system
releases it when its process ends, however it ended.
"""

import fcntl
import json
import logging
import os
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import IO, Any, cast

log = logging.getLogger("backup")


@dataclass
class PartState:
    """The last result of a part of a job (a location of it), or of maintenance (prune, check) of a location."""

    since: str | None = None
    # Seconds between runs when it has a schedule of its own, for the overdue check
    interval: float | None = None
    last_finished: str | None = None
    last_result: str | None = None
    last_error: str | None = None
    last_success: str | None = None


def _part(data: object) -> PartState:
    known = {f.name for f in fields(PartState)}
    items = cast("dict[str, Any]", data) if isinstance(data, dict) else {}
    return PartState(**{k: v for k, v in items.items() if k in known})


@dataclass
class JobState:
    # When the scheduler first saw the job, for the overdue check of jobs that never succeeded
    since: str | None = None
    # Seconds between two scheduled runs, so the health check needs neither Docker nor the schedule
    interval: float | None = None
    last_started: str | None = None
    last_finished: str | None = None
    last_result: str | None = None
    last_error: str | None = None
    last_snapshot: str | None = None
    last_success: str | None = None
    last_duration: float | None = None
    last_added: int | None = None
    # By location name, for the locations the job has touched
    locations: dict[str, PartState] = field(default_factory=lambda: {})


class StateStore:
    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory) / "jobs"

    def _path(self, job: str) -> Path:
        return self.directory / f"{job}.json"

    def get(self, job: str) -> JobState:
        try:
            data = cast("dict[str, Any]", json.loads(self._path(job).read_text(encoding="utf-8")))
        except FileNotFoundError:
            return JobState()
        except (OSError, ValueError) as error:
            log.warning("Ignoring the unreadable state of %s: %s", job, error)
            return JobState()
        known = {f.name for f in fields(JobState)} - {"locations"}
        state = JobState(**{k: v for k, v in data.items() if k in known})
        raw = data.get("locations")
        if isinstance(raw, dict):
            state.locations = {str(k): _part(v) for k, v in cast("dict[object, object]", raw).items()}
        return state

    def put(self, job: str, state: JobState) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            temporary = self._path(job).with_suffix(f".{os.getpid()}.tmp")
            temporary.write_text(json.dumps(asdict(state), indent=2) + "\n", encoding="utf-8")
            temporary.replace(self._path(job))
        except OSError as error:
            # A full or read-only state volume must not fail the backup that just succeeded
            log.error("Can't save the state of %s in %s: %s", job, self.directory, error.strerror)

    def names(self) -> list[str]:
        if not self.directory.is_dir():
            return []
        return sorted(p.stem for p in self.directory.glob("*.json"))

    def all(self) -> dict[str, JobState]:
        return {name: self.get(name) for name in self.names()}

    def sync(self, jobs: Iterable[tuple[str, float | None, Mapping[str, float | None]]], now: datetime) -> None:
        """Record the jobs that exist now, with the interval of the job and, for each of its locations, the interval if
        it has a schedule of its own. Jobs that don't exist and locations a job doesn't use any more are forgotten: a
        removed container is not overdue, and a location that was taken out can't keep the container unhealthy."""
        current = {name: (interval, dict(locations)) for name, interval, locations in jobs}
        for name in self.names():
            if name not in current:
                self._path(name).unlink(missing_ok=True)
        for name, (interval, locations) in current.items():
            state = self.get(name)
            changed = state.since is None or state.interval != interval
            state.since = state.since or now.isoformat()
            state.interval = interval
            for location in [name for name in state.locations if name not in locations]:
                del state.locations[location]
                changed = True
            for location, location_interval in locations.items():
                part = state.locations.setdefault(location, PartState())
                if part.since is None or part.interval != location_interval:
                    changed = True
                    part.since = part.since or now.isoformat()
                    part.interval = location_interval
            if changed:
                self.put(name, state)

    # Prune and check belong to a location, not to a job

    def _maintenance_path(self, location: str) -> Path:
        return self.directory.parent / "locations" / f"{location}.json"

    def get_maintenance(self, location: str) -> dict[str, PartState]:
        try:
            data = cast("dict[str, Any]", json.loads(self._maintenance_path(location).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return {}
        return {str(kind): _part(value) for kind, value in data.items()}

    def put_maintenance(self, location: str, parts: Mapping[str, PartState]) -> None:
        path = self._maintenance_path(location)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(f".{os.getpid()}.tmp")
            temporary.write_text(
                json.dumps({k: asdict(v) for k, v in parts.items()}, indent=2) + "\n", encoding="utf-8"
            )
            temporary.replace(path)
        except OSError as error:
            log.error("Can't save the state of %s in %s: %s", location, path.parent, error.strerror)

    def all_maintenance(self) -> dict[str, dict[str, PartState]]:
        directory = self.directory.parent / "locations"
        if not directory.is_dir():
            return {}
        return {p.stem: self.get_maintenance(p.stem) for p in sorted(directory.glob("*.json"))}

    def sync_maintenance(self, scheduled: Mapping[str, Mapping[str, float]], now: datetime) -> None:
        """`scheduled` is the interval of each maintenance task (`prune`, `check`) by location. Tasks that are no longer
        scheduled can't be overdue and are forgotten."""
        for location in self.all_maintenance():
            if location not in scheduled:
                self._maintenance_path(location).unlink(missing_ok=True)
        for location, tasks in scheduled.items():
            parts = self.get_maintenance(location)
            for kind in [k for k in parts if k not in tasks]:
                del parts[kind]
            for kind, interval in tasks.items():
                part = parts.setdefault(kind, PartState())
                part.since = part.since or now.isoformat()
                part.interval = interval
            self.put_maintenance(location, parts)


def lock_scheduler(directory: str | Path) -> IO[str] | None:
    """Claim the state directory for this scheduler: the open file while it is ours (keep it open as long as the
    scheduler runs), None when another `backup serve` holds it. A directory that can't be written to is no reason to
    refuse, so then the claim is skipped."""
    path = Path(directory) / "serve.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+", encoding="utf-8")
    except OSError as error:
        log.warning("Can't check for another scheduler, %s isn't writable: %s", path.parent, error.strerror)
        return open(os.devnull, encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle
