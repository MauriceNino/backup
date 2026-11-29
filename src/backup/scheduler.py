"""Runs jobs on their schedules. A small loop of our own: once a second, start what is due.

A run that comes due while the previous run of the same job is still going is skipped with a warning, so runs of one job
never overlap and never pile up.
"""

import logging
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import Executor
from datetime import datetime

from backup.config.types import Schedule
from backup.jobs import Job
from backup.run import RunOutcome
from backup.state import StateStore

log = logging.getLogger("backup")

REDISCOVER_EVERY = 300.0
# Events come in bursts (a Compose project starting is dozens of them)
EVENT_DEBOUNCE = 2.0


def interval_seconds(schedule: Schedule, now: datetime) -> float:
    """The time between two runs, for the overdue check. Cron expressions are not regular, so this is the gap that
    follows the next run."""
    if schedule.interval:
        return schedule.interval.total_seconds()
    first = schedule.next_after(now)
    return (schedule.next_after(first) - first).total_seconds()


class Plan:
    """When each job is next due. A job that is new, or whose schedule changed, is planned from now on, and a job
    never runs just because the backup container started."""

    def __init__(self) -> None:
        self._schedules: dict[str, Schedule] = {}
        self._next: dict[str, datetime] = {}

    def update(self, jobs: Iterable[Job], now: datetime) -> tuple[list[str], list[str]]:
        """Returns the names of the jobs that were added and removed."""
        current = {job.name: job.settings.schedule.value for job in jobs if job.settings and job.ok}
        removed = [name for name in self._schedules if name not in current]
        added = [name for name in current if name not in self._schedules]
        for name in removed:
            del self._schedules[name], self._next[name]
        for name, schedule in current.items():
            if self._schedules.get(name) != schedule:
                self._schedules[name] = schedule
                self._next[name] = schedule.next_after(now)
        return added, removed

    def due(self, now: datetime) -> list[str]:
        return sorted(name for name, when in self._next.items() if when <= now)

    def advance(self, name: str, now: datetime) -> None:
        self._next[name] = self._schedules[name].next_after(now)

    def next_run(self, name: str) -> datetime | None:
        return self._next.get(name)

    def schedule(self, name: str) -> Schedule | None:
        return self._schedules.get(name)


class Scheduler:
    def __init__(
        self,
        state: StateStore,
        discover: Callable[[], list[Job]],
        run: Callable[[Job], RunOutcome],
        executor: Executor,
        stop: threading.Event,
        wake: threading.Event,
    ) -> None:
        self._state = state
        self._discover = discover
        self._run = run
        self._executor = executor
        self._stop = stop
        self._wake = wake
        self._plan = Plan()
        self._jobs: dict[str, Job] = {}
        self._running: set[str] = set()
        self._lock = threading.Lock()
        self._last_discovery: float | None = None

    def refresh(self, now: datetime) -> None:
        """Look at the containers again and plan the jobs."""
        try:
            jobs = self._discover()
        except Exception as error:  # the Docker API being down for a moment must not end the scheduler
            log.error("Can't discover the jobs, keeping the last known ones: %s", error)
            return
        self._jobs = {job.name: job for job in jobs if job.ok}
        for job in jobs:
            if not job.ok:
                log.error("Job %s has problems and isn't scheduled: %s", job.name, "; ".join(job.problems))
        added, removed = self._plan.update(jobs, now)
        for name in added:
            schedule = self._plan.schedule(name)
            next_run = self._plan.next_run(name)
            log.info(
                "Job %s: schedule %s, next run %s",
                name,
                schedule,
                next_run.strftime("%Y-%m-%d %H:%M") if next_run else "-",
            )
        for name in removed:
            log.info("Job %s is gone", name)
        self._state.sync(
            ((name, interval_seconds(schedule, now)) for name in self._jobs if (schedule := self._plan.schedule(name))),
            now,
        )

    def tick(self, now: datetime) -> list[str]:
        """Start the jobs that are due. Returns their names."""
        started: list[str] = []
        for name in self._plan.due(now):
            self._plan.advance(name, now)
            job = self._jobs.get(name)
            if job is None:
                continue
            with self._lock:
                if name in self._running:
                    log.warning("Job %s is due but its previous run is still going, skipping this one", name)
                    continue
                self._running.add(name)
            self._executor.submit(self._work, job)
            started.append(name)
        return started

    def _work(self, job: Job) -> None:
        try:
            self._run(job)
        except Exception:
            log.exception("Job %s crashed", job.name)
        finally:
            with self._lock:
                self._running.discard(job.name)

    def serve(self, clock: Callable[[], datetime], monotonic: Callable[[], float]) -> None:
        while not self._stop.is_set():
            if (
                self._wake.is_set()
                or self._last_discovery is None
                or monotonic() - self._last_discovery > REDISCOVER_EVERY
            ):
                if self._wake.is_set():
                    self._stop.wait(EVENT_DEBOUNCE)
                    self._wake.clear()
                self.refresh(clock())
                self._last_discovery = monotonic()
            self.tick(clock())
            self._stop.wait(1.0)
