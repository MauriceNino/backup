"""Runs tasks on their schedules. A small loop of our own: once a second, start what is due.

The tasks are:

- a **job** on its schedule: the primary location, and every other location without a schedule of its own
- a **location of a job** that has a schedule of its own (`backup.schedule.s3`, or `schedule` on the location)
- **prune** and **check** of a location, on the schedules of the location
- a **trigger**: a run of a job to its primary location that somebody asked for over the API

Tasks of the same job never overlap. One that comes due while another of its job is running waits for it, and is skipped
with a warning when its next time has come as well.
"""

import logging
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import Executor, Future
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from backup.config.model import GlobalConfig
from backup.config.types import Schedule
from backup.jobs import Job
from backup.logs import align
from backup.state import JobState, StateStore

log = logging.getLogger("backup")

REDISCOVER_EVERY = 300.0
# Events come in bursts (a Compose project starting is dozens of them)
EVENT_DEBOUNCE = 2.0


@dataclass(frozen=True)
class Task:
    kind: Literal["job", "location", "trigger", "prune", "check"]
    # The job, or the location for prune and check
    name: str
    # The location a `location` task serves
    location: str | None = None

    @property
    def guard(self) -> str:
        """Tasks with the same guard don't run at the same time."""
        return f"job:{self.name}" if self.kind in ("job", "location", "trigger") else f"{self.kind}:{self.name}"

    def __str__(self) -> str:
        if self.kind == "job":
            return f"job {self.name}"
        if self.kind == "trigger":
            return f"job {self.name} (started over the API)"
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
        # Every job found, the ones with problems too
        self._found: dict[str, Job] = {}
        self._running: set[str] = set()
        # The task and future of what runs for a guard, and the trigger that waits for it to be done
        self._current: dict[str, tuple[Task, Future[object]]] = {}
        self._queued: dict[str, tuple[Task, Job, Future[object]]] = {}
        # Reentrant: an executor that runs the task in the thread that submits it takes the lock again
        self._lock = threading.RLock()
        self._last_discovery: float | None = None

    def refresh(self, now: datetime) -> None:
        """Look at the containers again and plan the tasks."""
        try:
            jobs = self._discover()
        except Exception as error:  # the Docker API being down for a moment must not end the scheduler
            log.error("Can't discover the jobs, keeping the last known ones: %s", error)
            return
        self._jobs = {job.name: job for job in jobs if job.ok}
        self._found = {job.name: job for job in jobs}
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
            with self._lock:
                self._start(task, job)
            started.append(task)
        return started

    def _start(self, task: Task, job: Job | None) -> Future[object]:
        """Run the task on the executor. The caller holds the lock and has put the guard in `_running`."""
        future = self._executor.submit(self._work, task, job)
        # An executor that runs the task right away has finished it (and the guard is free) when it returns
        if task.guard in self._running:
            self._current[task.guard] = (task, future)
        return future

    def _work(self, task: Task, job: Job | None) -> object:
        try:
            return self._run(task, job)
        except Exception:
            log.exception("%s crashed", str(task).capitalize())
            return None
        finally:
            with self._lock:
                self._current.pop(task.guard, None)
                queued = self._queued.pop(task.guard, None)
                if queued is None:
                    self._running.discard(task.guard)
                elif self._stop.is_set() or not queued[2].set_running_or_notify_cancel():
                    # Shutting down: the trigger that waits is cancelled. Or the one who waits for it gave up.
                    queued[2].cancel()
                    self._running.discard(task.guard)
                else:
                    # The guard stays taken: the run somebody asked for is next
                    waiting = queued[2]
                    self._start(queued[0], queued[1]).add_done_callback(lambda done: waiting.set_result(done.result()))

    def job(self, name: str) -> Job | None:
        """A job found on the last look at the containers, one with problems too."""
        return self._found.get(name)

    def running(self, name: str) -> bool:
        """Whether a run of the job (or the upload to one of its locations) is going, or about to start."""
        with self._lock:
            return Task("job", name).guard in self._running

    def last_state(self, name: str) -> JobState:
        return self._state.get(name)

    def trigger(
        self, name: str, *, force: bool = False
    ) -> tuple[Future[object], Literal["started", "joined", "queued"]]:
        """Start a run of the job to its primary location, for somebody who waits for it.

        When the job is running (a full run of it) the trigger joins that run: it ends with the same result, and no
        second run starts. With `force`, or when what runs is only the upload to one location, a run is queued to start
        when the current one is done, and the future is the one of that run. Triggers that come while a run is queued
        share it. The result of the future is whatever the run function returned: None when it crashed.
        """
        job = self._jobs.get(name)
        if job is None:
            raise KeyError(name)
        task = Task("trigger", name)
        with self._lock:
            if task.guard not in self._running:
                self._running.add(task.guard)
                return self._start(task, job), "started"
            current_task, current = self._current.get(task.guard, (None, None))
            if not force and current_task is not None and current is not None and current_task.kind != "location":
                return current, "joined"
            if task.guard not in self._queued:
                self._queued[task.guard] = (task, job, Future())
            return self._queued[task.guard][2], "queued"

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
