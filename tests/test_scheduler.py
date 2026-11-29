import threading
from concurrent.futures import Executor, Future
from datetime import UTC, datetime, timedelta
from typing import Any

from backup.config.types import Schedule
from backup.jobs import Job, build_jobs
from backup.run import RunOutcome
from backup.scheduler import Plan, Scheduler, interval_seconds
from backup.state import StateStore
from backup.targets import Mount, Target
from tests.conftest import ConfigFactory

UTC = UTC
T0 = datetime(2026, 11, 30, 12, 30, tzinfo=UTC)
UPLOADS = Mount("volume", "/up", "", "uploads", False)
OWN = Target("own", "backup", {}, True, (Mount("volume", "/sources/up", "", "uploads", True),))


def jobs_for(make_config: ConfigFactory, *schedules: str) -> list[Job]:
    targets = [
        Target(
            f"id{i}",
            f"c{i}",
            {"backup.enable": "true", "backup.schedule": s, "backup.locations": "local"},
            True,
            (UPLOADS,),
        )
        for i, s in enumerate(schedules)
    ]
    return build_jobs(make_config(), targets, OWN, None, lambda _: None)


def test_plan_does_not_run_at_startup(make_config: ConfigFactory) -> None:
    plan = Plan()

    added, removed = plan.update(jobs_for(make_config, "@hourly", "@every 10m"), T0)

    assert (added, removed) == (["c0", "c1"], [])
    assert plan.due(T0) == []
    assert plan.next_run("c0") == datetime(2026, 11, 30, 13, 0, tzinfo=UTC)
    assert plan.next_run("c1") == T0 + timedelta(minutes=10)


def test_plan_due_and_advance(make_config: ConfigFactory) -> None:
    plan = Plan()
    plan.update(jobs_for(make_config, "@hourly"), T0)
    now = datetime(2026, 11, 30, 13, 0, 1, tzinfo=UTC)

    assert plan.due(now) == ["c0"]
    plan.advance("c0", now)

    assert plan.due(now) == []
    assert plan.next_run("c0") == datetime(2026, 11, 30, 14, 0, tzinfo=UTC)


def test_plan_keeps_times_when_nothing_changed_and_replans_changes(make_config: ConfigFactory) -> None:
    plan = Plan()
    plan.update(jobs_for(make_config, "@hourly", "@daily"), T0)
    later = T0 + timedelta(minutes=10)

    added, removed = plan.update(jobs_for(make_config, "@hourly", "@every 5m"), later)

    assert (added, removed) == ([], [])
    assert plan.next_run("c0") == datetime(2026, 11, 30, 13, 0, tzinfo=UTC)
    assert plan.next_run("c1") == later + timedelta(minutes=5)


def test_plan_removes_jobs_and_ignores_broken_ones(make_config: ConfigFactory) -> None:
    plan = Plan()
    plan.update(jobs_for(make_config, "@hourly", "@daily"), T0)
    targets = [
        Target("x", "c0", {"backup.enable": "true", "backup.schedule": "@hourly", "backup.nope": "1"}, True, (UPLOADS,))
    ]
    broken = build_jobs(make_config(), targets, OWN, None, lambda _: None)

    _, removed = plan.update(broken, T0)

    assert removed == ["c0", "c1"]
    assert plan.due(T0 + timedelta(days=2)) == []


def test_interval_seconds() -> None:
    assert interval_seconds(Schedule.parse("@every 6h"), T0) == 6 * 3600
    assert interval_seconds(Schedule.parse("@hourly"), T0) == 3600
    assert interval_seconds(Schedule.parse("0 4 * * *"), T0) == 86400


class Inline(Executor):
    """Runs work right away, or holds it back so a job looks like it is still running."""

    def __init__(self) -> None:
        self.held: list[Any] = []
        self.hold = False

    def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Future[None]:  # pyright: ignore[reportIncompatibleMethodOverride]
        future: Future[None] = Future()
        if self.hold:
            self.held.append((fn, args, future))
        else:
            fn(*args, **kwargs)
            future.set_result(None)
        return future

    def release(self) -> None:
        for fn, args, future in self.held:
            fn(*args)
            future.set_result(None)
        self.held.clear()


def outcome(job: Job) -> RunOutcome:
    return RunOutcome(job.name, "success", T0, T0)


def test_scheduler_starts_due_jobs_and_skips_overlaps(make_config: ConfigFactory, tmp_path: Any) -> None:
    jobs = jobs_for(make_config, "@hourly")
    ran: list[str] = []
    executor = Inline()
    scheduler = Scheduler(
        StateStore(tmp_path),
        lambda: jobs,
        lambda job: ran.append(job.name) or outcome(job),
        executor,
        threading.Event(),
        threading.Event(),
    )
    scheduler.refresh(T0)
    executor.hold = True

    assert scheduler.tick(T0) == []
    assert scheduler.tick(datetime(2026, 11, 30, 13, 0, 1, tzinfo=UTC)) == ["c0"]
    # the next hour comes round while the first run hasn't finished
    assert scheduler.tick(datetime(2026, 11, 30, 14, 0, 1, tzinfo=UTC)) == []
    executor.release()
    assert ran == ["c0"]
    # and it runs again once it is free
    assert scheduler.tick(datetime(2026, 11, 30, 15, 0, 1, tzinfo=UTC)) == ["c0"]


def test_scheduler_records_jobs_in_the_state(make_config: ConfigFactory, tmp_path: Any) -> None:
    store = StateStore(tmp_path)
    jobs = jobs_for(make_config, "@hourly", "@daily")
    scheduler = Scheduler(store, lambda: jobs, outcome, Inline(), threading.Event(), threading.Event())

    scheduler.refresh(T0)

    assert store.get("c0").interval == 3600
    assert store.get("c1").interval == 86400
    assert store.get("c0").since == T0.isoformat()


def test_scheduler_survives_a_failing_discovery(make_config: ConfigFactory, tmp_path: Any) -> None:
    jobs = jobs_for(make_config, "@hourly")
    calls = {"n": 0}

    def discover() -> list[Job]:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("docker is down")
        return jobs

    scheduler = Scheduler(StateStore(tmp_path), discover, outcome, Inline(), threading.Event(), threading.Event())
    scheduler.refresh(T0)
    scheduler.refresh(T0)

    assert scheduler.tick(datetime(2026, 11, 30, 13, 0, 1, tzinfo=UTC)) == ["c0"]


def test_a_crashing_job_does_not_stop_the_scheduler(make_config: ConfigFactory, tmp_path: Any) -> None:
    jobs = jobs_for(make_config, "@hourly")

    def crash(job: Job) -> RunOutcome:
        raise RuntimeError(job.name)

    scheduler = Scheduler(StateStore(tmp_path), lambda: jobs, crash, Inline(), threading.Event(), threading.Event())
    scheduler.refresh(T0)

    assert scheduler.tick(datetime(2026, 11, 30, 13, 0, 1, tzinfo=UTC)) == ["c0"]
    assert scheduler.tick(datetime(2026, 11, 30, 14, 0, 1, tzinfo=UTC)) == ["c0"]
