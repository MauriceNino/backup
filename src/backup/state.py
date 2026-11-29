"""What the backup container remembers between runs: one small JSON file per job in the state directory.

Files are replaced atomically and there are no lock files, so a crashed run never blocks later ones. Every process (the
scheduler and `backup run`) writes only the files of the jobs it touches.
"""

import json
import logging
import os
from collections.abc import Iterable
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path
from typing import Any, cast

log = logging.getLogger("backup")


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
        known = {f.name for f in fields(JobState)}
        return JobState(**{k: v for k, v in data.items() if k in known})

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

    def sync(self, jobs: Iterable[tuple[str, float | None]], now: datetime) -> None:
        """Record the jobs that exist now and forget the ones that don't: a removed container is not overdue."""
        current = dict(jobs)
        for name in self.names():
            if name not in current:
                self._path(name).unlink(missing_ok=True)
        for name, interval in current.items():
            state = self.get(name)
            if state.since is None or state.interval != interval:
                state.since = state.since or now.isoformat()
                state.interval = interval
                self.put(name, state)
