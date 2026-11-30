"""Runs tasks on their schedules. A small loop of our own: once a second, start what is due.

The tasks are:

- a **job** on its schedule: the primary location, and every other location without a schedule of its own
- a **location of a job** that has a schedule of its own (`backup.schedule.s3`, or `schedule` on the location)
- **prune** and **check** of a location, on the schedules of the location

Tasks of the same job never overlap. One that comes due while another of its job is running waits for it, and is skipped
with a warning when its next time has come as well.
"""

import logging
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import Executor
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from backup.config.model import GlobalConfig
from backup.config.types import Schedule
from backup.jobs import Job
from backup.logs import align
from backup.state import StateStore

log = logging.getLogger("backup")

REDISCOVER_EVERY = 300.0
# Events come in bursts (a Compose project starting is dozens of them)
EVENT_DEBOUNCE = 2.0


@dataclass(frozen=True)
class Task:
    kind: Literal["job", "location", "prune", "check"]
    # The job, or the location for prune and check
    name: str
    # The location a `location` task serves
    location: str | None = None

    @property
    def guard(self) -> str:
        """Tasks with the same guard don't run at the same time."""
        return f"job:{self.name}" if self.kind in ("job", "location") else f"{self.kind}:{self.name}"

    def __str__(self) -> str:
        if self.kind == "job":
            return f"job {self.name}"
        if self.kind == "location":
            return f"job {self.name} to {self.location}"
        return f"{self.kind} of {self.name}"


def interval_seconds(schedule: Schedule, now: datetime) -> float:
    """The time between two runs, for the overdue check. Cron expressions are not regular, so this is the gap that
    follows the next run."""
    if schedule.interval:
        return schedule.interval.total_seconds()
    first = schedule.next_after(now)
    return (schedule.next_after(first) - first).total_seconds()


def desired_tasks(jobs: list[Job], config: GlobalConfig) -> dict[Task, Schedule]:
    """Every task and its schedule, for the jobs that can run."""
    tasks: dict[Task, Schedule] = {}
    used: set[str] = set()
    for job in jobs:
        if job.settings is None or not job.ok:
            continue
        tasks[Task("job", job.name)] = job.settings.schedule.value
        for location in job.settings.locations:
            used.add(location.name)
            if location.own_schedule is not None:
                tasks[Task("location", job.name, location.name)] = location.own_schedule.value
    # Locations nobody uses have nothing to prune or check
    for name in sorted(used):
        location = config.locations[name].location
        tasks[Task("prune", name)] = location.prune_schedule
        if location.check_schedule is not None:
            tasks[Task("check", name)] = location.check_schedule
    return tasks


class Plan:
    """When each task is next due. A task that is new, or whose schedule changed, is planned from now on, and nothing
    runs just because the backup container started."""

    def __init__(self) -> None:
        self._schedules: dict[Task, Schedule] = {}
        self._next: dict[Task, datetime] = {}

    def update(self, tasks: Mapping[Task, Schedule], now: datetime) -> tuple[list[Task], list[Task]]:
        """Returns the tasks that were added and removed."""
        removed = [task for task in self._schedules if task not in tasks]
        added = [task for task in tasks if task not in self._schedules]
        for task in removed:
            del self._schedules[task], self._next[task]
        for task, schedule in tasks.items():
            if self._schedules.get(task) != schedule:
                self._schedules[task] = schedule
                self._next[task] = schedule.next_after(now)
        return added, removed

    def due(self, now: datetime) -> list[Task]:
        return sorted((task for task, when in self._next.items() if when <= now), key=str)

    def advance(self, task: Task, now: datetime) -> None:
        self._next[task] = self._schedules[task].next_after(now)

    def missed_next(self, task: Task, now: datetime) -> bool:
        """Whether the time after the one that is due has come as well."""
        return self._schedules[task].next_after(self._next[task]) <= now

    def next_run(self, task: Task) -> datetime | None:
        return self._next.get(task)

    def schedule(self, task: Task) -> Schedule | None:
        return self._schedules.get(task)


class Scheduler:
    def __init__(
        self,
        config: GlobalConfig,
        state: StateStore,
        discover: Callable[[], list[Job]],
        run: Callable[[Task, Job | None], object],
        executor: Executor,
        stop: threading.Event,
        wake: threading.Event,
    ) -> None:
        self._config = config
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
        """Look at the containers again and plan the tasks."""
        try:
            jobs = self._discover()
        except Exception as error:  # the Docker API being down for a moment must not end the scheduler
            log.error("Can't discover the jobs, keeping the last known ones: %s", error)
            return
        self._jobs = {job.name: job for job in jobs if job.ok}
        for job in jobs:
            if not job.ok:
                log.error("Job %s has problems and isn't scheduled: %s", job.name, "; ".join(job.problems))
        tasks = desired_tasks(jobs, self._config)
        added, removed = self._plan.update(tasks, now)
        self._announce(added)
        for task in removed:
            log.info("%s is no longer scheduled", str(task).capitalize())
        self._sync_state(tasks, now)

    def _row(self, what: str, task: Task) -> tuple[str, str, str]:
        schedule = self._plan.schedule(task)
        text = str(schedule) if schedule else "-"
        if schedule is not None and schedule.interval:
            text = f"every {text.removeprefix('@every').strip()}"
        next_run = self._plan.next_run(task)
        return what, text, f"next {next_run.strftime('%a %Y-%m-%d %H:%M') if next_run else '-'}"

    def _announce(self, added: list[Task]) -> None:
        """Log the new tasks under a heading per section: a line for each job (or location), with a line under it for
        every location it backs up to (or every schedule it has)."""
        new = set(added)
        backups = sorted({task.name for task in added if task.kind in ("job", "location")})
        if backups:
            log.info("Scheduled backups", extra={"heading": True})
        for name in backups:
            job = self._jobs.get(name)
            locations = job.settings.locations if job and job.settings else ()
            rows: list[tuple[str, str, str]] = []
            # In the order of the locations of the job, the ones the job's own schedule covers too
            for location in locations:
                task = Task("location", name, location.name) if location.own_schedule else Task("job", name)
                if task in new:
                    rows.append(self._row(f"to {location.name}", task))
            if rows:
                log.info("%s", "\n".join([f"[{name}]", *align(rows)]), extra={"rows": rows})
        maintenance = sorted({task.name for task in added if task.kind in ("prune", "check")})
        if maintenance:
            log.info("Scheduled maintenance", extra={"heading": True})
        for name in maintenance:
            rows = [
                self._row(t.kind, t) for t in sorted(added, key=str) if t.name == name and t.kind in ("prune", "check")
            ]
            log.info("%s", "\n".join([f"[{name}]", *align(rows)]), extra={"rows": rows})

    def _sync_state(self, tasks: Mapping[Task, Schedule], now: datetime) -> None:
        intervals = {task: interval_seconds(schedule, now) for task, schedule in tasks.items()}
        self._state.sync(
            (
                (name, intervals.get(Task("job", name)), self._location_intervals(job, intervals))
                for name, job in self._jobs.items()
            ),
            now,
        )
        maintenance: dict[str, dict[str, float]] = {}
        for task, interval in intervals.items():
            if task.kind in ("prune", "check"):
                maintenance.setdefault(task.name, {})[task.kind] = interval
        self._state.sync_maintenance(maintenance, now)

    @staticmethod
    def _location_intervals(job: Job, intervals: Mapping[Task, float]) -> dict[str, float | None]:
        """Every location of the job, with the interval of the ones that have a schedule of their own."""
        if job.settings is None:
            return {}
        return {loc.name: intervals.get(Task("location", job.name, loc.name)) for loc in job.settings.locations}

    def tick(self, now: datetime) -> list[Task]:
        """Start the tasks that are due. Returns them."""
        started: list[Task] = []
        for task in self._plan.due(now):
            job = self._jobs.get(task.name) if task.kind in ("job", "location") else None
            if task.kind in ("job", "location") and job is None:
                self._plan.advance(task, now)
                continue
            with self._lock:
                busy = task.guard in self._running
                if not busy:
                    self._running.add(task.guard)
            if busy:
                if self._plan.missed_next(task, now):
                    log.warning(
                        "%s is due but the previous run is still going, skipping this one", str(task).capitalize()
                    )
                    self._plan.advance(task, now)
                # Otherwise it stays due and starts when the one before it is done
                continue
            self._plan.advance(task, now)
            self._executor.submit(self._work, task, job)
            started.append(task)
        return started

    def _work(self, task: Task, job: Job | None) -> None:
        try:
            self._run(task, job)
        except Exception:
            log.exception("%s crashed", str(task).capitalize())
        finally:
            with self._lock:
                self._running.discard(task.guard)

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
