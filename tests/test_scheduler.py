import threading
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from backup.config.model import GlobalConfig
from backup.config.types import Schedule
from backup.jobs import Job, build_jobs
from backup.scheduler import Plan, Scheduler, Task, desired_tasks, interval_seconds
from backup.state import StateStore
from backup.targets import Mount, Target
from tests.conftest import ConfigFactory

UTC = UTC
T0 = datetime(2026, 11, 30, 12, 30, tzinfo=UTC)
UPLOADS = Mount("volume", "/up", "", "uploads", False)
OWN = Target("own", "backup", {}, True, (Mount("volume", "/sources/up", "", "uploads", True),))

YAML = """
jobs:
  defaults:
    locations: [local]
locations:
  local: {repository: /r/local, password: x}
  s3: {repository: /r/s3, password: x, schedule: '0 3 * * *'}
  b2: {repository: /r/b2, password: x, check_schedule: '@weekly', prune_schedule: '@monthly'}
"""


def jobs_for(config: GlobalConfig, *schedules: str, extra: dict[str, str] | None = None) -> list[Job]:
    targets = [
        Target(f"id{i}", f"c{i}", {"backup.enable": "true", "backup.schedule": s, **(extra or {})}, True, (UPLOADS,))
        for i, s in enumerate(schedules)
    ]
    return build_jobs(config, targets, OWN, None, lambda _: None)


def job_task(name: str) -> Task:
    return Task("job", name)


class TestDesiredTasks:
    def test_job_and_maintenance_of_the_locations_it_uses(self, make_config: ConfigFactory) -> None:
        config = make_config(YAML)

        tasks = desired_tasks(jobs_for(config, "@hourly"), config)

        assert set(tasks) == {job_task("c0"), Task("prune", "local")}
        assert tasks[Task("prune", "local")] == Schedule.parse("@weekly")

    def test_locations_with_their_own_schedule_and_check_schedules(self, make_config: ConfigFactory) -> None:
        config = make_config(YAML)

        tasks = desired_tasks(jobs_for(config, "@hourly", extra={"backup.locations": "local,s3,b2"}), config)

        assert set(tasks) == {
            job_task("c0"),
            Task("location", "c0", "s3"),
            Task("prune", "local"),
            Task("prune", "s3"),
            Task("prune", "b2"),
            Task("check", "b2"),
        }
        assert tasks[Task("location", "c0", "s3")] == Schedule.parse("0 3 * * *")
        assert tasks[Task("prune", "b2")] == Schedule.parse("@monthly")
        assert tasks[Task("check", "b2")] == Schedule.parse("@weekly")

    def test_the_schedule_of_a_location_can_come_from_the_job(self, make_config: ConfigFactory) -> None:
        config = make_config(YAML)

        tasks = desired_tasks(
            jobs_for(config, "@hourly", extra={"backup.locations": "local,b2", "backup.schedule.b2": "@daily"}), config
        )

        assert tasks[Task("location", "c0", "b2")] == Schedule.parse("@daily")

    def test_broken_jobs_schedule_nothing(self, make_config: ConfigFactory) -> None:
        config = make_config(YAML)

        assert desired_tasks(jobs_for(config, "@hourly", extra={"backup.nope": "1"}), config) == {}


class TestPlan:
    def test_does_not_run_at_startup(self) -> None:
        plan = Plan()

        added, removed = plan.update(
            {job_task("a"): Schedule.parse("@hourly"), job_task("b"): Schedule.parse("@every 10m")}, T0
        )

        assert (added, removed) == ([job_task("a"), job_task("b")], [])
        assert plan.due(T0) == []
        assert plan.next_run(job_task("a")) == datetime(2026, 11, 30, 13, 0, tzinfo=UTC)
        assert plan.next_run(job_task("b")) == T0 + timedelta(minutes=10)

    def test_due_and_advance(self) -> None:
        plan = Plan()
        plan.update({job_task("a"): Schedule.parse("@hourly")}, T0)
        now = datetime(2026, 11, 30, 13, 0, 1, tzinfo=UTC)

        assert plan.due(now) == [job_task("a")]
        plan.advance(job_task("a"), now)

        assert plan.due(now) == []
        assert plan.next_run(job_task("a")) == datetime(2026, 11, 30, 14, 0, tzinfo=UTC)

    def test_keeps_times_when_nothing_changed_and_replans_changes(self) -> None:
        plan = Plan()
        plan.update({job_task("a"): Schedule.parse("@hourly"), job_task("b"): Schedule.parse("@daily")}, T0)
        later = T0 + timedelta(minutes=10)

        added, removed = plan.update(
            {job_task("a"): Schedule.parse("@hourly"), job_task("b"): Schedule.parse("@every 5m")}, later
        )

        assert (added, removed) == ([], [])
        assert plan.next_run(job_task("a")) == datetime(2026, 11, 30, 13, 0, tzinfo=UTC)
        assert plan.next_run(job_task("b")) == later + timedelta(minutes=5)

    def test_removes_tasks(self) -> None:
        plan = Plan()
        plan.update({job_task("a"): Schedule.parse("@hourly"), job_task("b"): Schedule.parse("@daily")}, T0)

        _, removed = plan.update({job_task("a"): Schedule.parse("@hourly")}, T0)

        assert removed == [job_task("b")]
        assert plan.due(T0 + timedelta(days=2)) == [job_task("a")]

    def test_missed_next(self) -> None:
        plan = Plan()
        plan.update({job_task("a"): Schedule.parse("@hourly")}, T0)

        assert not plan.missed_next(job_task("a"), datetime(2026, 11, 30, 13, 59, tzinfo=UTC))
        assert plan.missed_next(job_task("a"), datetime(2026, 11, 30, 14, 0, tzinfo=UTC))


def test_interval_seconds() -> None:
    assert interval_seconds(Schedule.parse("@every 6h"), T0) == 6 * 3600
    assert interval_seconds(Schedule.parse("@hourly"), T0) == 3600
    assert interval_seconds(Schedule.parse("0 4 * * *"), T0) == 86400


class Inline(Executor):
    """Runs work right away, or holds it back so a task looks like it is still running."""

    def __init__(self) -> None:
        self.held: list[Any] = []
        self.hold = False

    def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Future[Any]:  # pyright: ignore[reportIncompatibleMethodOverride]
        future: Future[Any] = Future()
        if self.hold:
            self.held.append((fn, args, future))
        else:
            future.set_result(fn(*args, **kwargs))
        return future

    def release(self) -> None:
        for fn, args, future in self.held:
            future.set_result(fn(*args))
        self.held.clear()


def make_scheduler(
    config: GlobalConfig, tmp_path: Path, jobs: list[Job], ran: list[str], executor: Executor | None = None
) -> Scheduler:
    def run(task: Task, job: Job | None) -> None:
        del job
        ran.append(str(task))

    return Scheduler(
        config, StateStore(tmp_path), lambda: jobs, run, executor or Inline(), threading.Event(), threading.Event()
    )


def at(hour: int, minute: int = 0, second: int = 1) -> datetime:
    return datetime(2026, 11, 30, hour, minute, second, tzinfo=UTC)


class TestScheduler:
    def test_starts_due_tasks(self, make_config: ConfigFactory, tmp_path: Path) -> None:
        config = make_config(YAML)
        ran: list[str] = []
        scheduler = make_scheduler(config, tmp_path, jobs_for(config, "@hourly"), ran)
        scheduler.refresh(T0)

        assert scheduler.tick(T0) == []
        assert scheduler.tick(at(13)) == [job_task("c0")]
        assert ran == ["job c0"]

    def test_a_due_task_waits_for_the_running_one_and_is_skipped_when_the_next_time_comes(
        self, make_config: ConfigFactory, tmp_path: Path
    ) -> None:
        config = make_config(YAML)
        ran: list[str] = []
        executor = Inline()
        scheduler = make_scheduler(config, tmp_path, jobs_for(config, "@hourly"), ran, executor)
        scheduler.refresh(T0)
        executor.hold = True

        assert scheduler.tick(at(13)) == [job_task("c0")]
        # 14:00 comes while the 13:00 run is going: it waits, 15:00 skips it
        assert scheduler.tick(at(14)) == []
        assert scheduler.tick(at(14, 30)) == []
        assert scheduler.tick(at(15)) == []
        executor.release()
        assert ran == ["job c0"]
        assert scheduler.tick(at(15, 0, 2)) == []
        assert scheduler.tick(at(16)) == [job_task("c0")]

    def test_a_waiting_task_starts_as_soon_as_the_running_one_is_done(
        self, make_config: ConfigFactory, tmp_path: Path
    ) -> None:
        config = make_config(YAML)
        ran: list[str] = []
        executor = Inline()
        scheduler = make_scheduler(
            config, tmp_path, jobs_for(config, "@hourly", extra={"backup.locations": "local,s3"}), ran, executor
        )
        scheduler.refresh(T0)
        executor.hold = True

        # the job and the nightly upload of the same job are due together
        assert scheduler.tick(at(3, 0, 1).replace(day=1, month=12)) == [Task("job", "c0")]
        assert scheduler.tick(at(3, 0, 2).replace(day=1, month=12)) == []
        executor.release()
        assert scheduler.tick(at(3, 0, 3).replace(day=1, month=12)) == [Task("location", "c0", "s3")]
        executor.release()
        assert ran == ["job c0", "job c0 to s3"]

    def test_tasks_of_different_jobs_and_locations_run_side_by_side(
        self, make_config: ConfigFactory, tmp_path: Path
    ) -> None:
        config = make_config(YAML)
        ran: list[str] = []
        executor = Inline()
        scheduler = make_scheduler(config, tmp_path, jobs_for(config, "@hourly", "@hourly"), ran, executor)
        scheduler.refresh(T0)
        executor.hold = True

        assert scheduler.tick(at(13)) == [job_task("c0"), job_task("c1")]

    def test_maintenance(self, make_config: ConfigFactory, tmp_path: Path) -> None:
        config = make_config(YAML)
        ran: list[str] = []
        scheduler = make_scheduler(config, tmp_path, jobs_for(config, "@daily", extra={"backup.locations": "b2"}), ran)
        scheduler.refresh(T0)

        # the first of the month: the job (daily) and the monthly prune
        assert set(scheduler.tick(datetime(2026, 12, 1, 0, 0, 1, tzinfo=UTC))) == {job_task("c0"), Task("prune", "b2")}
        # the weekly check comes on the Sunday, and the prune not again before the next month
        started = scheduler.tick(datetime(2026, 12, 7, 0, 0, 1, tzinfo=UTC))
        assert Task("check", "b2") in started
        assert Task("prune", "b2") not in started
        assert Task("prune", "b2") in scheduler.tick(datetime(2027, 1, 1, 0, 0, 1, tzinfo=UTC))

    def test_announces_every_location_under_headings(
        self, make_config: ConfigFactory, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        config = make_config(YAML)
        jobs = jobs_for(config, "@daily", extra={"backup.locations": "local,s3,b2"})
        scheduler = make_scheduler(config, tmp_path, jobs, [])
        with caplog.at_level("INFO", logger="backup"):
            scheduler.refresh(T0)

        messages = [record.getMessage() for record in caplog.records]
        assert messages[0] == "Scheduled backups"
        # a line per location in the order of the job, the ones without a schedule of their own on the job's
        assert messages[1].splitlines() == [
            "[c0]",
            "to local   @daily      next Tue 2026-12-01 00:00",
            "to s3      0 3 * * *   next Tue 2026-12-01 03:00",
            "to b2      @daily      next Tue 2026-12-01 00:00",
        ]
        assert messages[2] == "Scheduled maintenance"
        assert messages[3].splitlines() == [
            "[b2]",
            "check   @weekly    next Sun 2026-12-06 00:00",
            "prune   @monthly   next Tue 2026-12-01 00:00",
        ]

    def test_state_gets_the_intervals(self, make_config: ConfigFactory, tmp_path: Path) -> None:
        config = make_config(YAML)
        store = StateStore(tmp_path)
        jobs = jobs_for(config, "@hourly", "@daily", extra={"backup.locations": "local,s3"})
        scheduler = make_scheduler(config, tmp_path, jobs, [])

        scheduler.refresh(T0)

        assert store.get("c0").interval == 3600
        assert store.get("c1").interval == 86400
        assert store.get("c0").locations["s3"].interval == 86400
        assert store.get("c0").since == T0.isoformat()
        assert store.get_maintenance("local")["prune"].interval == 7 * 86400
        assert store.get_maintenance("s3")["prune"].interval == 7 * 86400

    def test_survives_a_failing_discovery(self, make_config: ConfigFactory, tmp_path: Path) -> None:
        config = make_config(YAML)
        jobs = jobs_for(config, "@hourly")
        calls = {"n": 0}

        def discover() -> list[Job]:
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("docker is down")
            return jobs

        ran: list[str] = []
        scheduler = Scheduler(
            config,
            StateStore(tmp_path),
            discover,
            lambda task, _job: ran.append(str(task)),
            Inline(),
            threading.Event(),
            threading.Event(),
        )
        scheduler.refresh(T0)
        scheduler.refresh(T0)

        assert scheduler.tick(at(13)) == [job_task("c0")]

    def test_a_crashing_task_does_not_stop_the_scheduler(self, make_config: ConfigFactory, tmp_path: Path) -> None:
        config = make_config(YAML)
        jobs = jobs_for(config, "@hourly")

        def crash(task: Task, job: Job | None) -> None:
            raise RuntimeError(str(task))

        scheduler = Scheduler(
            config, StateStore(tmp_path), lambda: jobs, crash, Inline(), threading.Event(), threading.Event()
        )
        scheduler.refresh(T0)

        assert scheduler.tick(at(13)) == [job_task("c0")]
        assert scheduler.tick(at(14)) == [job_task("c0")]


class TestTrigger:
    """A run somebody asks for over the API."""

    def scheduler(
        self,
        make_config: ConfigFactory,
        tmp_path: Path,
        ran: list[str],
        executor: Inline,
        *,
        stop: threading.Event | None = None,
        **extra: str,
    ) -> Scheduler:
        config = make_config(YAML)
        jobs = jobs_for(config, "@hourly", extra={"backup.allow-api": "true", **extra})

        def run(task: Task, job: Job | None) -> str:
            del job
            ran.append(str(task))
            return f"done {task}"

        scheduler = Scheduler(
            config, StateStore(tmp_path), lambda: jobs, run, executor, stop or threading.Event(), threading.Event()
        )
        scheduler.refresh(T0)
        return scheduler

    def test_runs_the_job_to_the_primary_location(self, make_config: ConfigFactory, tmp_path: Path) -> None:
        ran: list[str] = []
        scheduler = self.scheduler(make_config, tmp_path, ran, Inline())

        future, status = scheduler.trigger("c0")

        assert status == "started"
        assert future.result() == "done job c0 (started over the API)"
        assert ran == ["job c0 (started over the API)"]

    def test_the_guard_is_free_again_afterwards(self, make_config: ConfigFactory, tmp_path: Path) -> None:
        ran: list[str] = []
        scheduler = self.scheduler(make_config, tmp_path, ran, Inline())

        scheduler.trigger("c0")
        _future, status = scheduler.trigger("c0")

        assert status == "started"
        assert scheduler.tick(at(13)) == [job_task("c0")]

    def test_unknown_jobs_and_jobs_with_problems(self, make_config: ConfigFactory, tmp_path: Path) -> None:
        scheduler = self.scheduler(make_config, tmp_path, [], Inline(), **{"backup.locations": "nowhere"})

        with pytest.raises(KeyError):
            scheduler.trigger("c0")
        with pytest.raises(KeyError):
            scheduler.trigger("other")
        broken = scheduler.job("c0")
        assert broken is not None
        assert not broken.ok

    def test_joins_the_run_that_is_going(self, make_config: ConfigFactory, tmp_path: Path) -> None:
        ran: list[str] = []
        executor = Inline()
        scheduler = self.scheduler(make_config, tmp_path, ran, executor)
        executor.hold = True
        scheduler.tick(at(13))

        future, status = scheduler.trigger("c0")
        again, _ = scheduler.trigger("c0")
        executor.release()

        assert status == "joined"
        assert again is future
        assert future.result() == "done job c0"
        assert ran == ["job c0"]

    def test_joins_a_trigger_that_is_going_too(self, make_config: ConfigFactory, tmp_path: Path) -> None:
        ran: list[str] = []
        executor = Inline()
        scheduler = self.scheduler(make_config, tmp_path, ran, executor)
        executor.hold = True

        first, _ = scheduler.trigger("c0")
        second, status = scheduler.trigger("c0")
        executor.release()

        assert status == "joined"
        assert second is first
        assert ran == ["job c0 (started over the API)"]

    def test_force_waits_for_the_run_that_is_going_and_then_runs_again(
        self, make_config: ConfigFactory, tmp_path: Path
    ) -> None:
        ran: list[str] = []
        executor = Inline()
        scheduler = self.scheduler(make_config, tmp_path, ran, executor)
        executor.hold = True
        scheduler.tick(at(13))

        future, status = scheduler.trigger("c0", force=True)
        also, also_status = scheduler.trigger("c0", force=True)

        assert (status, also_status) == ("queued", "queued")
        # one run for everybody who forces while one is queued
        assert also is future
        assert not future.done()
        assert ran == []

        executor.release()

        assert ran == ["job c0", "job c0 (started over the API)"]
        assert future.done()
        assert not future.cancelled()

    def test_nothing_else_of_the_job_starts_between_the_run_and_the_queued_one(
        self, make_config: ConfigFactory, tmp_path: Path
    ) -> None:
        ran: list[str] = []
        executor = Inline()
        scheduler = self.scheduler(make_config, tmp_path, ran, executor)
        executor.hold = True
        scheduler.tick(at(13))
        scheduler.trigger("c0", force=True)

        # the next hourly run is due, and the job's guard is taken the whole time
        assert scheduler.tick(at(14)) == []

    def test_the_upload_to_a_location_is_not_a_backup_to_join(self, make_config: ConfigFactory, tmp_path: Path) -> None:
        ran: list[str] = []
        executor = Inline()
        scheduler = self.scheduler(make_config, tmp_path, ran, executor, **{"backup.locations": "local,s3"})
        # the job and the nightly upload to s3 are due together: the upload waits for the job
        night = at(3, 0, 1).replace(day=1, month=12)
        executor.hold = True
        assert scheduler.tick(night) == [Task("job", "c0")]
        executor.release()
        assert scheduler.tick(night.replace(second=3)) == [Task("location", "c0", "s3")]

        _future, status = scheduler.trigger("c0")

        assert status == "queued"

    def test_shutting_down_cancels_the_queued_run(self, make_config: ConfigFactory, tmp_path: Path) -> None:
        ran: list[str] = []
        executor = Inline()
        stop = threading.Event()
        scheduler = self.scheduler(make_config, tmp_path, ran, executor, stop=stop)
        executor.hold = True
        scheduler.tick(at(13))
        future, _ = scheduler.trigger("c0", force=True)

        stop.set()
        executor.release()

        assert future.cancelled()
        assert ran == ["job c0"]
        # and the job can run again
        executor.hold = False
        _next, status = scheduler.trigger("c0")
        assert status == "started"

    def test_a_crash_ends_the_waiting_with_none(self, make_config: ConfigFactory, tmp_path: Path) -> None:
        config = make_config(YAML)
        jobs = jobs_for(config, "@hourly", extra={"backup.allow-api": "true"})

        def crash(task: Task, job: Job | None) -> None:
            raise RuntimeError(str(task))

        scheduler = Scheduler(
            config, StateStore(tmp_path), lambda: jobs, crash, Inline(), threading.Event(), threading.Event()
        )
        scheduler.refresh(T0)

        future, _ = scheduler.trigger("c0")

        assert future.result() is None

    def test_with_real_threads_a_forced_run_follows_the_one_that_is_going(
        self, make_config: ConfigFactory, tmp_path: Path
    ) -> None:
        config = make_config(YAML)
        jobs = jobs_for(config, "@hourly", extra={"backup.allow-api": "true"})
        release = threading.Event()
        started: list[str] = []

        def run(task: Task, job: Job | None) -> str:
            del job
            started.append(str(task))
            assert release.wait(5)
            return f"done {len(started)}"

        with ThreadPoolExecutor(max_workers=2) as executor:
            scheduler = Scheduler(
                config, StateStore(tmp_path), lambda: jobs, run, executor, threading.Event(), threading.Event()
            )
            scheduler.refresh(T0)

            first, first_status = scheduler.trigger("c0")
            joined, joined_status = scheduler.trigger("c0")
            queued, queued_status = scheduler.trigger("c0", force=True)
            release.set()

            assert (first_status, joined_status, queued_status) == ("started", "joined", "queued")
            assert joined is first
            assert first.result(5) == "done 1"
            assert queued.result(5) == "done 2"
            assert started == ["job c0 (started over the API)"] * 2
            # nothing is left over
            _again, status = scheduler.trigger("c0")
            assert status == "started"

    def test_running_and_last_state(self, make_config: ConfigFactory, tmp_path: Path) -> None:
        ran: list[str] = []
        executor = Inline()
        scheduler = self.scheduler(make_config, tmp_path, ran, executor)
        store = StateStore(tmp_path)
        assert not scheduler.running("c0")
        assert scheduler.last_state("c0") == store.get("c0")

        executor.hold = True
        scheduler.trigger("c0")
        assert scheduler.running("c0")
        assert not scheduler.running("other")

        executor.release()
        assert not scheduler.running("c0")
