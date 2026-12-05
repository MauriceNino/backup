import re
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import ClassVar

import pytest

from backup.commands import CommandResult
from backup.config.model import GlobalConfig, Location
from backup.config.resolve import JobLocation
from backup.config.types import Retention
from backup.jobs import Job, build_jobs
from backup.locks import LocationLocks
from backup.notify import PingKind, Reporter, Summary
from backup.restic import BackupOutcome, Repo, ResticError
from backup.run import JobRunner, make_plan
from backup.state import StateStore
from backup.targets import Mount, Target
from tests.conftest import ConfigFactory

YAML = """
jobs:
  defaults:
    schedule: '@daily'
    locations: [local, copy1, direct1]
    retention: {daily: 3}
locations:
  local: {repository: /r/local, password: x}
  copy1: {repository: /r/copy1, password: x, retention: {daily: 7}}
  direct1: {repository: /r/direct1, password: x, mode: direct, on_error: warn}
  copy2: {repository: /r/copy2, password: x, on_error: warn}
  late: {repository: /r/late, password: x, mode: direct, schedule: '@weekly'}
  latecopy: {repository: /r/latecopy, password: x, schedule: '@weekly'}
"""
UPLOADS = Mount("volume", "/var/www/uploads", "", "uploads", False)
OWN = Target("own", "backup", {}, True, (Mount("volume", "/sources/uploads", "", "uploads", True),))


class Log:
    """Everything that happens in a run, in order."""

    def __init__(self) -> None:
        self.events: list[str] = []
        # "exec <command>", "backup:<location>", "copy:<location>", "forget:<location>", "prune:<location>", ...
        self.failing: set[str] = set()
        self.incomplete: set[str] = set()
        self.missing: set[str] = set()
        self.envs: dict[str, Mapping[str, str]] = {}
        self.backups: dict[str, tuple[list[str], list[str], list[str]]] = {}
        self.dumps: dict[str, tuple[list[str], str, list[str], dict[str, str]]] = {}
        # The helper container a backup was told to use, and the environment for starting it
        self.helpers: dict[str, tuple[str | None, dict[str, str] | None]] = {}
        # What the fake Docker knows
        self.running: set[str] = {"shop-db-1", "shop-app-1"}
        self.services: dict[str, str] = {"app": "shop-app-1", "db": "shop-db-1"}
        self.unhealthy: set[str] = set()
        self.stop_fails: set[str] = set()
        self.during_backup: list[object] = []
        self.stopped_dir: Path | None = None


class FakeRepo:
    def __init__(self, log: Log, name: str, location: Location) -> None:
        self.log = log
        self.name = name
        self.location = location

    def _maybe_fail(self, what: str) -> None:
        if f"{what}:{self.name}" in self.log.failing:
            raise ResticError(f"restic {what} failed on {self.name}")

    def exists(self) -> bool:
        return self.name not in self.log.missing

    def ensure(self, copy_from: Repo | None = None) -> None:
        self.log.events.append(f"ensure {self.name}" + (f" from {copy_from.name}" if copy_from else ""))

    def backup_paths(
        self,
        paths: Sequence[str],
        excludes: Sequence[str],
        tags: Sequence[str],
        helper: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> BackupOutcome:
        self.log.events.append(f"backup {self.name}")
        self.log.backups[self.name] = (list(paths), list(excludes), list(tags))
        self.log.helpers[self.name] = (helper, dict(env) if env is not None else None)
        self._maybe_fail("backup")
        warning = "some files couldn't be read" if self.name in self.log.incomplete else None
        return BackupOutcome(f"snap-{self.name}", 1024, warning)

    def backup_command(
        self, argv: Sequence[str], filename: str, tags: Sequence[str], env: Mapping[str, str]
    ) -> BackupOutcome:
        self.log.events.append(f"dump {self.name} {filename}")
        self.log.dumps[self.name] = (list(argv), filename, list(tags), dict(env))
        self.log.during_backup.append(
            sorted(p.name for p in self.log.stopped_dir.glob("*.json")) if self.log.stopped_dir else []
        )
        self._maybe_fail("backup")
        return BackupOutcome(f"snap-{self.name}", 2048, None)

    def copy_from(self, source: Repo, job: str) -> None:
        self.log.events.append(f"copy {self.name} <- {source.name} {job}")
        self._maybe_fail("copy")

    def forget(self, job: str, retention: Retention, by_part: bool = False) -> None:
        self.log.events.append(f"forget {self.name} {retention}" + (" by part" if by_part else ""))
        self._maybe_fail("forget")

    def prune(self) -> None:
        self.log.events.append(f"prune {self.name}")
        self._maybe_fail("prune")

    def check(self, read_data_subset: str | None = None) -> None:
        self.log.events.append(f"check {self.name} {read_data_subset}")
        self._maybe_fail("check")


class FakeContainers:
    def __init__(self, log: Log) -> None:
        self.log = log

    def stop(self, name: str) -> None:
        self.log.events.append(f"stop {name}")
        if name in self.log.stop_fails:
            raise RuntimeError("no way")
        self.log.running.discard(name)

    def start(self, name: str) -> None:
        self.log.events.append(f"start {name}")
        self.log.running.add(name)

    def is_running(self, name: str) -> bool:
        return name in self.log.running

    def wait_healthy(self, name: str, timeout: float) -> bool:
        del timeout
        return name not in self.log.unhealthy

    def service(self, project: str, service: str) -> str | None:
        assert project == "shop"
        return self.log.services.get(service)


def make_job(config: GlobalConfig, labels: Mapping[str, str]) -> Job:
    target = Target("t", "shop-db-1", {"backup.enable": "true", **labels}, True, (UPLOADS,), "shop", "db")
    [job] = build_jobs(config, [target], OWN, None, lambda _: None)
    assert job.ok, job.problems
    return job


@pytest.fixture
def log() -> Log:
    return Log()


class Setup:
    def __init__(self, runner: JobRunner, job: Job, state: StateStore, cancel: threading.Event) -> None:
        self.runner, self.job, self.state, self.cancel = runner, job, state, cancel

    def run(self, only: str | None = None, *, primary_only: bool = False):  # noqa: ANN201
        return self.runner.run(self.job, only=only, primary_only=primary_only)


SetupFactory = Callable[..., Setup]


@pytest.fixture
def setup_for(make_config: ConfigFactory, tmp_path: Path, log: Log) -> SetupFactory:
    def factory(
        labels: Mapping[str, str], cancel: threading.Event | None = None, reporter: Reporter | None = None
    ) -> Setup:
        config = make_config(YAML)
        state = StateStore(tmp_path / "state")
        cancel = cancel or threading.Event()

        def in_container(
            container: str, argv: Sequence[str], *, user: str | None, env: Mapping[str, str], timeout: timedelta
        ) -> CommandResult:
            del container, user, timeout
            command = argv[-1]
            log.events.append(f"exec {command}")
            log.envs[command] = env
            return CommandResult(1 if command in log.failing else 0, "")

        runner = JobRunner(
            config,
            state,
            in_container=in_container,
            cancel=cancel,
            containers=FakeContainers(log),
            reporter=reporter,
            repo_factory=lambda name, location: FakeRepo(log, name, location),
            environ={"DOCKER_HOST": "tcp://proxy:2375", "SECRET": "x"},
        )
        log.stopped_dir = tmp_path / "state" / "stopped"
        return Setup(runner, make_job(config, labels), state, cancel)

    return factory


def hook_lines(log: Log) -> list[str]:
    return [e for e in log.events if e.startswith("exec")]


class TestSingleLocation:
    """The lifecycle with one location, as before locations were several."""

    def test_the_lifecycle_in_order(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for(
            {
                "backup.pre": "p1\np2",
                "backup.post": "q1",
                "backup.final": "f1",
                "backup.locations": "local",
                "backup.exclude": "*.jar,!plugins/*.jar",
            }
        )

        outcome = s.run()

        assert outcome.result == "success"
        assert log.events == [
            "exec p1",
            "exec p2",
            "ensure local",
            "backup local",
            "exec q1",
            "forget local daily=3",
            "exec f1",
        ]
        paths, excludes, tags = log.backups["local"]
        assert paths == ["/sources/uploads"]
        assert excludes == ["*.jar", "!/sources/uploads/plugins/*.jar"]
        assert tags == ["job:shop-db", "files", "src:/sources/uploads=/var/www/uploads"]
        assert outcome.snapshot_id == "snap-local"
        assert log.envs["f1"]["BACKUP_RESULT"] == "success"
        assert log.envs["f1"]["BACKUP_SNAPSHOT_ID"] == "snap-local"
        assert "BACKUP_RESULT" not in log.envs["p1"]

    def test_failing_pre_aborts_but_post_and_final_still_run(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.locations": "local", "backup.pre": "p1\np2", "backup.post": "q1", "backup.final": "f1"})
        log.failing = {"p1"}

        outcome = s.run()

        assert outcome.result == "failure"
        assert log.events == ["exec p1", "exec q1", "exec f1"]
        assert "pre command 'p1' failed" in (outcome.error or "")
        assert log.envs["q1"]["BACKUP_RESULT"] == "failure"
        assert "pre command" in log.envs["f1"]["BACKUP_ERROR"]

    def test_backup_failure_runs_post_and_final_but_not_forget(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for(
            {"backup.locations": "local", "backup.post": "q1", "backup.final": "[when=failure] f1\n[when=success] f2"}
        )
        log.failing = {"backup:local"}

        outcome = s.run()

        assert outcome.result == "failure"
        assert log.events == ["ensure local", "backup local", "exec q1", "exec f1"]
        saved = s.state.get("shop-db")
        assert saved.last_result == "failure"
        assert saved.last_error == "restic backup failed on local"
        assert saved.last_success is None

    def test_post_when_sees_the_backup_but_final_sees_everything(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for(
            {
                "backup.locations": "local",
                "backup.post": "[when=success] on-success\n[when=failure] on-failure",
                "backup.final": "[when=failure] f-failure\n[when=success] f-success",
            }
        )
        log.failing = {"forget:local"}

        outcome = s.run()

        # the backup worked, so post saw success. Forgetting failed afterwards, so final sees the failure
        assert outcome.result == "failure"
        assert hook_lines(log) == ["exec on-success", "exec f-failure"]

    def test_failing_post_command_fails_the_run_but_retention_still_applies(
        self, setup_for: SetupFactory, log: Log
    ) -> None:
        s = setup_for({"backup.locations": "local", "backup.post": "resume", "backup.final": "f"})
        log.failing = {"resume"}

        outcome = s.run()

        assert outcome.result == "failure"
        assert "forget local daily=3" in log.events
        assert log.envs["f"]["BACKUP_RESULT"] == "failure"
        assert s.state.get("shop-db").last_result == "failure"

    def test_failing_final_command_only_warns(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.locations": "local", "backup.final": "notify"})
        log.failing = {"notify"}

        outcome = s.run()

        assert outcome.result == "warning"
        assert s.state.get("shop-db").last_success is not None

    def test_incomplete_snapshot_is_a_warning(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.locations": "local", "backup.post": "[when=warning] w"})
        log.incomplete = {"local"}

        outcome = s.run()

        assert outcome.result == "warning"
        assert "exec w" in log.events
        assert "forget local daily=3" in log.events
        assert "incomplete" in (outcome.error or "")

    def test_interrupted_run_still_runs_post_and_final(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.locations": "local", "backup.post": "resume", "backup.final": "f"})
        original = FakeRepo.backup_paths

        def backup_then_interrupt(  # noqa: ANN202
            self: FakeRepo, paths: Sequence[str], excludes: Sequence[str], tags: Sequence[str], **kwargs: object
        ):
            s.cancel.set()
            log.failing.add(f"backup:{self.name}")
            return original(self, paths, excludes, tags, **kwargs)  # pyright: ignore[reportArgumentType]

        FakeRepo.backup_paths = backup_then_interrupt  # pyright: ignore[reportAttributeAccessIssue]
        try:
            outcome = s.run()
        finally:
            FakeRepo.backup_paths = original

        assert outcome.result == "failure"
        assert outcome.error == "interrupted"
        assert log.events == ["ensure local", "backup local", "exec resume", "exec f"]

    def test_cancelled_before_the_start_runs_nothing_but_the_end(self, setup_for: SetupFactory, log: Log) -> None:
        cancel = threading.Event()
        cancel.set()
        s = setup_for({"backup.locations": "local", "backup.pre": "p", "backup.post": "q"}, cancel)

        outcome = s.run()

        assert outcome.result == "failure"
        assert log.events == ["exec q"]

    def test_a_job_with_problems_does_not_run(
        self, setup_for: SetupFactory, log: Log, make_config: ConfigFactory
    ) -> None:
        s = setup_for({})
        target = Target("t", "x", {"backup.enable": "true", "backup.nope": "1"}, True, ())
        [broken] = build_jobs(make_config(YAML), [target], OWN, None, lambda _: None)

        outcome = s.runner.run(broken)

        assert outcome.result == "failure"
        assert "has problems" in (outcome.error or "")
        assert log.events == []

    def test_state_is_recorded(self, setup_for: SetupFactory) -> None:
        s = setup_for({"backup.locations": "local"})

        s.run()

        saved = s.state.get("shop-db")
        assert saved.last_result == "success"
        assert saved.last_snapshot == "snap-local"
        assert saved.last_added == 1024
        assert saved.last_success == saved.last_finished
        assert saved.locations["local"].last_result == "success"


class TestSeveralLocations:
    def test_snapshots_inside_the_window_copies_after_it(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.pre": "p", "backup.post": "q", "backup.final": "f"})

        outcome = s.run()

        assert outcome.result == "success"
        assert log.events == [
            "exec p",
            "ensure local",
            "backup local",
            "ensure direct1",
            "backup direct1",
            "exec q",
            "ensure copy1 from local",
            "copy copy1 <- local shop-db",
            "forget local daily=3",
            "forget direct1 daily=3",
            "forget copy1 daily=7",
            "exec f",
        ]
        assert [(o.name, o.result) for o in outcome.locations] == [
            ("local", "success"),
            ("direct1", "success"),
            ("copy1", "success"),
        ]

    def test_retention_is_per_location(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.retention.local": "last=5", "backup.retention": "daily=1"})

        s.run()

        # the label for one location wins there, the location's own retention beats the job-wide label
        assert "forget local last=5" in log.events
        assert "forget copy1 daily=7" in log.events
        assert "forget direct1 daily=1" in log.events

    def test_a_failed_copy_fails_the_run_by_default(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.final": "[when=failure] on-failure"})
        log.failing = {"copy:copy1"}

        outcome = s.run()

        assert outcome.result == "failure"
        assert "copy1: restic copy failed on copy1" in (outcome.error or "")
        assert "exec on-failure" in log.events
        # what was saved is still kept in shape
        assert "forget local daily=3" in log.events
        assert "forget copy1 daily=7" not in log.events

    def test_a_failed_location_with_on_error_warn_only_warns(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for(
            {"backup.locations": "local,direct1,copy2", "backup.final": "[when=failure] bad\n[when=warning] soft"}
        )
        log.failing = {"backup:direct1", "copy:copy2"}

        outcome = s.run()

        assert outcome.result == "warning"
        assert hook_lines(log) == ["exec soft"]
        by_name = {o.name: o for o in outcome.locations}
        assert by_name["direct1"].result == "warning"
        assert not by_name["direct1"].saved
        assert by_name["local"].saved
        state = s.state.get("shop-db")
        assert state.last_result == "warning"
        assert state.last_success is not None
        assert state.locations["direct1"].last_result == "warning"
        assert state.locations["direct1"].last_success is None
        assert state.locations["local"].last_success is not None

    def test_on_error_can_be_set_per_job(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.on-error.copy1": "warn"})
        log.failing = {"copy:copy1"}

        assert s.run().result == "warning"

    def test_a_failed_direct_location_does_not_stop_the_others(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({})
        log.failing = {"backup:local"}

        outcome = s.run()

        assert outcome.result == "failure"
        assert "backup direct1" in log.events
        assert "forget direct1 daily=3" in log.events
        # without a snapshot of the primary there is nothing to copy
        assert not any(e.startswith("copy") for e in log.events)

    def test_a_failing_primary_is_never_a_warning(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.locations": "direct1,local", "backup.on-error.direct1": "warn"})
        log.failing = {"backup:direct1"}

        assert s.run().result == "failure"

    def test_the_primary_decides_what_is_copied(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.locations": "direct1,copy1", "backup.mode.copy1": "copy"})

        s.run()

        assert "copy copy1 <- direct1 shop-db" in log.events

    def test_mode_can_be_changed_per_job(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.locations": "local,copy1", "backup.mode.copy1": "direct"})

        s.run()

        assert "backup copy1" in log.events
        assert not any(e.startswith("copy ") for e in log.events)

    def test_locations_with_a_schedule_of_their_own_are_left_out(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.locations": "local,late,latecopy"})

        s.run()

        assert log.events == ["ensure local", "backup local", "forget local daily=3"]

    def test_copy_only_run(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for(
            {"backup.locations": "local,latecopy", "backup.pre": "p", "backup.post": "q", "backup.final": "f"}
        )

        outcome = s.run(only="latecopy")

        assert outcome.result == "success"
        # no hooks, nothing is read from the container, nothing is saved to the primary
        assert log.events == ["ensure latecopy from local", "copy latecopy <- local shop-db", "forget latecopy daily=3"]
        assert outcome.partial

    def test_direct_run_of_one_location_has_the_hooks(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.locations": "local,late", "backup.pre": "p", "backup.post": "q", "backup.final": "f"})

        outcome = s.run(only="late")

        assert outcome.result == "success"
        assert log.events == ["exec p", "ensure late", "backup late", "exec q", "forget late daily=3", "exec f"]

    def test_primary_only_is_a_full_run_that_stops_at_the_primary_location(
        self, setup_for: SetupFactory, log: Log
    ) -> None:
        s = setup_for(
            {"backup.locations": "local,copy1,direct1", "backup.pre": "p", "backup.post": "q", "backup.final": "f"}
        )

        outcome = s.run(primary_only=True)

        assert outcome.result == "success"
        assert outcome.snapshot_id == "snap-local"
        assert log.events == ["exec p", "ensure local", "backup local", "exec q", "forget local daily=3", "exec f"]
        assert not outcome.partial

    def test_primary_only_counts_as_the_last_run_of_the_job(self, setup_for: SetupFactory) -> None:
        s = setup_for({"backup.locations": "local,copy1"})

        s.run(primary_only=True)

        state = s.state.get("shop-db")
        assert state.last_result == "success"
        assert state.last_success is not None
        assert state.last_snapshot == "snap-local"
        assert state.locations["local"].last_result == "success"
        assert "copy1" not in state.locations

    def test_primary_only_failure_is_recorded_too(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.locations": "local,copy1"})
        log.failing = {"backup:local"}

        outcome = s.run(primary_only=True)

        assert outcome.result == "failure"
        assert s.state.get("shop-db").last_result == "failure"

    def test_partial_runs_leave_the_state_of_the_job_alone(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.locations": "local,latecopy"})
        s.run()
        before = s.state.get("shop-db")

        log.failing = {"copy:latecopy"}
        outcome = s.run(only="latecopy")

        after = s.state.get("shop-db")
        assert outcome.result == "failure"
        assert after.last_result == "success"
        assert after.last_finished == before.last_finished
        assert after.locations["latecopy"].last_result == "failure"
        assert after.locations["latecopy"].last_error == "restic copy failed on latecopy"
        assert after.locations["local"].last_result == "success"

    def test_only_has_to_name_a_location_of_the_job(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.locations": "local"})

        outcome = s.run(only="late")

        assert outcome.result == "failure"
        assert "'late' is not one of the locations of this job" in (outcome.error or "")
        assert log.events == []

    def test_locations_are_locked_for_the_run(self, setup_for: SetupFactory, log: Log, tmp_path: Path) -> None:
        s = setup_for({"backup.locations": "local,latecopy"})
        locks = LocationLocks()
        s.runner._locks = locks
        seen: list[bool] = []
        original = FakeRepo.copy_from

        def spy(self: FakeRepo, source: Repo, job: str) -> None:
            # while the run is going, prune of a location it uses has to wait
            done = threading.Event()

            def try_prune() -> None:
                with locks.exclusive("local", threading.Event()):
                    done.set()

            thread = threading.Thread(target=try_prune, daemon=True)
            thread.start()
            seen.append(done.wait(0.3))
            original(self, source, job)

        FakeRepo.copy_from = spy  # pyright: ignore[reportAttributeAccessIssue]
        try:
            s.run(only="latecopy")
        finally:
            FakeRepo.copy_from = original

        assert seen == [False]


class TestPlan:
    def locations(self, make_config: ConfigFactory, labels: Mapping[str, str]) -> tuple[JobLocation, ...]:
        job = make_job(make_config(YAML), labels)
        assert job.settings
        return job.settings.locations

    def test_main_plan(self, make_config: ConfigFactory) -> None:
        plan = make_plan(self.locations(make_config, {}), None)

        assert [loc.name for loc in plan.direct] == ["local", "direct1"]
        assert [loc.name for loc in plan.copies] == ["copy1"]
        assert plan.hooks

    def test_primary_with_a_schedule_is_still_on_the_job_schedule(self, make_config: ConfigFactory) -> None:
        plan = make_plan(self.locations(make_config, {"backup.locations": "late,local"}), None)

        assert [loc.name for loc in plan.direct] == ["late"]
        assert [loc.name for loc in plan.copies] == ["local"]

    def test_only_the_primary(self, make_config: ConfigFactory) -> None:
        plan = make_plan(self.locations(make_config, {}), "local")

        assert [loc.name for loc in plan.direct] == ["local"]
        assert plan.copies == ()
        assert plan.hooks


class TestMaintenance:
    def test_prune_and_check(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({})

        prune = s.runner.maintain("prune", "local")
        check = s.runner.maintain("check", "copy1")

        assert (prune.result, check.result) == ("success", "success")
        assert log.events == ["prune local", "check copy1 None"]
        parts = s.state.get_maintenance("local")
        assert parts["prune"].last_result == "success"
        assert parts["prune"].last_success is not None

    def test_check_reads_the_subset_of_the_location(self, make_config: ConfigFactory, tmp_path: Path, log: Log) -> None:
        config = make_config("locations:\n  a:\n    repository: /r\n    password: x\n    check_read_data_subset: 10%\n")
        runner = JobRunner(
            config,
            StateStore(tmp_path),
            in_container=lambda *a, **k: CommandResult(0),  # pyright: ignore[reportUnknownLambdaType]
            cancel=threading.Event(),
            repo_factory=lambda name, location: FakeRepo(log, name, location),
        )

        runner.maintain("check", "a")

        assert log.events == ["check a 10%"]

    def test_failure_is_recorded(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({})
        log.failing = {"check:local"}

        outcome = s.runner.maintain("check", "local")

        assert outcome.result == "failure"
        assert outcome.error == "restic check failed on local"
        part = s.state.get_maintenance("local")["check"]
        assert part.last_result == "failure"
        assert part.last_success is None

    def test_a_repository_that_does_not_exist_yet_is_skipped(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({})
        log.missing = {"copy1"}

        outcome = s.runner.maintain("prune", "copy1")

        assert outcome.result == "success"
        assert log.events == []
        assert s.state.get_maintenance("copy1") == {}

    def test_waits_for_running_jobs(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({})
        locks = s.runner._locks
        finished = threading.Event()

        with locks.shared(["copy1"], None):
            thread = threading.Thread(target=lambda: (s.runner.maintain("prune", "copy1"), finished.set()), daemon=True)
            thread.start()
            assert not finished.wait(0.3)
        assert finished.wait(5)
        assert log.events == ["prune copy1"]


class TestDumps:
    def test_a_postgres_dump_is_the_snapshot(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for(
            {"backup.locations": "local", "backup.stdin.preset": "postgres", "backup.post": "q", "backup.final": "f"}
        )

        outcome = s.run()

        assert outcome.result == "success"
        assert log.events == ["ensure local", "dump local /shop-db.sql", "exec q", "forget local daily=3", "exec f"]
        argv, filename, tags, env = log.dumps["local"]
        assert filename == "/shop-db.sql"
        assert tags == ["job:shop-db", "stdin:postgres"]
        assert argv[1:5] == ["-m", "backup", "_exec", "shop-db-1"]
        assert "pg_dumpall" in argv[-1]
        # the helper gets to Docker like we do, and nothing else of our environment
        assert env == {"DOCKER_HOST": "tcp://proxy:2375"}
        assert "backup local" not in log.events

    def test_a_failing_dump_fails_the_run_and_post_still_runs(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.locations": "local", "backup.stdin.preset": "mariadb", "backup.post": "q"})
        log.failing = {"backup:local"}

        outcome = s.run()

        assert outcome.result == "failure"
        assert log.events == ["ensure local", "dump local /shop-db.sql", "exec q"]

    def test_the_container_has_to_be_running(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.locations": "local", "backup.stdin.preset": "postgres"})
        object.__setattr__(s.job.target, "running", False)

        outcome = s.run()

        assert outcome.result == "failure"
        assert "isn't running, it can't be backed up" in (outcome.error or "")
        assert log.events == []

    def test_a_custom_command(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({"backup.locations": "local", "backup.stdin.command": "pg_dump -U app shop"})

        s.run()

        argv, filename, tags, _ = log.dumps["local"]
        assert argv[-1] == "pg_dump -U app shop"
        assert tags == ["job:shop-db", "stdin:command"]
        assert filename == "/shop-db.bin"

    def test_sqlite_is_read_from_the_mount_and_stored_under_its_own_name(
        self, setup_for: SetupFactory, log: Log
    ) -> None:
        s = setup_for({"backup.locations": "local", "backup.stdin.preset": "sqlite:/var/www/uploads/app.db"})

        outcome = s.run()

        assert outcome.result == "success"
        argv, filename, tags, _ = log.dumps["local"]
        assert argv[1:] == ["-m", "backup", "_sqlite", "/sources/uploads/app.db"]
        assert filename == "/app.db"
        assert tags == ["job:shop-db", "stdin:sqlite", "src:/app.db=/var/www/uploads/app.db"]

    def test_a_dump_with_files_makes_both_and_keeps_each_on_its_own(
        self, setup_for: SetupFactory, log: Log, caplog: pytest.LogCaptureFixture
    ) -> None:
        s = setup_for(
            {
                "backup.locations": "local",
                "backup.stdin.preset": "sqlite:/var/www/uploads/app.db",
                "backup.paths": "/var/www/uploads",
                "backup.exclude": "*.log",
            }
        )

        with caplog.at_level("INFO", logger="backup"):
            outcome = s.run()

        assert outcome.result == "success"
        finished = next(m for m in (r.getMessage() for r in caplog.records) if "finished" in m)
        assert re.search(r"snapshots \S+ \(sqlite\) \+ \S+ \(files\)", finished)
        assert log.events == [
            "ensure local",
            "dump local /app.db",
            "backup local",
            "forget local daily=3 by part",
        ]
        argv, _, dump_tags, _ = log.dumps["local"]
        assert argv[1:] == ["-m", "backup", "_sqlite", "/sources/uploads/app.db"]
        assert dump_tags == ["job:shop-db", "stdin:sqlite", "src:/app.db=/var/www/uploads/app.db"]
        paths, excludes, tags = log.backups["local"]
        assert paths == ["/sources/uploads"]
        # The live database is in the dump, not copied with the files
        assert excludes == [
            "*.log",
            "/sources/uploads/app.db",
            "/sources/uploads/app.db-wal",
            "/sources/uploads/app.db-shm",
            "/sources/uploads/app.db-journal",
        ]
        assert tags == ["job:shop-db", "files", "src:/sources/uploads=/var/www/uploads"]
        # Both snapshots count towards the data added
        assert outcome.data_added == 2048 + 1024

    def test_a_failing_dump_fails_the_location_even_with_files(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for(
            {"backup.locations": "local", "backup.stdin.preset": "postgres", "backup.paths": "/var/www/uploads"}
        )
        log.failing = {"backup:local"}

        outcome = s.run()

        assert outcome.result == "failure"
        assert not any(e.startswith("forget") for e in log.events)

    def test_a_dump_goes_to_every_direct_location_and_is_copied_to_the_others(
        self, setup_for: SetupFactory, log: Log
    ) -> None:
        s = setup_for({"backup.stdin.preset": "postgres"})

        s.run()

        assert [e for e in log.events if e.startswith(("dump", "copy"))] == [
            "dump local /shop-db.sql",
            "dump direct1 /shop-db.sql",
            "copy copy1 <- local shop-db",
        ]


class TestStopping:
    LABELS: ClassVar[dict[str, str]] = {"backup.locations": "local", "backup.stop": "true"}

    def test_stop_then_backup_then_start_before_the_post_hooks(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({**self.LABELS, "backup.stop.with": "app", "backup.pre": "p", "backup.post": "q"})

        outcome = s.run()

        assert outcome.result == "success"
        assert log.events == [
            "exec p",
            "stop shop-app-1",
            "stop shop-db-1",
            "ensure local",
            "backup local",
            "start shop-db-1",
            "start shop-app-1",
            "exec q",
            "forget local daily=3",
        ]

    def test_the_stopped_containers_are_recorded_while_they_are_stopped(
        self, setup_for: SetupFactory, log: Log, tmp_path: Path
    ) -> None:
        s = setup_for({**self.LABELS, "backup.stdin.preset": "sqlite:/var/www/uploads/app.db"})

        s.run()

        assert log.during_backup == [["shop-db.json"]]
        assert not list((tmp_path / "state" / "stopped").glob("*.json"))

    def test_a_backup_that_fails_still_starts_everything(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({**self.LABELS, "backup.stop.with": "app"})
        log.failing = {"backup:local"}

        outcome = s.run()

        assert outcome.result == "failure"
        assert log.events[-2:] == ["start shop-db-1", "start shop-app-1"]

    def test_containers_that_were_not_running_are_left_alone(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({**self.LABELS, "backup.stop.with": "app"})
        log.running = {"shop-db-1"}

        s.run()

        assert [e for e in log.events if e.startswith(("stop", "start"))] == ["stop shop-db-1", "start shop-db-1"]

    def test_a_container_that_cannot_be_stopped_is_a_failure_and_the_others_come_back(
        self, setup_for: SetupFactory, log: Log
    ) -> None:
        s = setup_for({**self.LABELS, "backup.stop.with": "app", "backup.post": "q", "backup.final": "f"})
        log.stop_fails = {"shop-db-1"}

        outcome = s.run()

        assert outcome.result == "failure"
        assert "can't stop shop-db-1: no way" in (outcome.error or "")
        assert log.events == ["stop shop-app-1", "stop shop-db-1", "start shop-app-1", "exec q", "exec f"]
        assert not list((s.state.directory.parent / "stopped").glob("*.json"))

    def test_a_service_without_a_container_stops_nothing(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({**self.LABELS, "backup.stop.with": "worker", "backup.post": "q"})

        outcome = s.run()

        assert outcome.result == "failure"
        assert "the service worker of the Compose project shop has no container" in (outcome.error or "")
        assert log.events == ["exec q"]

    def test_a_container_that_does_not_become_healthy_is_a_warning(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({**self.LABELS, "backup.final": "[when=warning] w"})
        log.unhealthy = {"shop-db-1"}

        outcome = s.run()

        assert outcome.result == "warning"
        assert "shop-db-1 is not healthy" in (outcome.error or "")
        assert "exec w" in log.events
        assert s.state.get("shop-db").last_success is not None

    def test_a_copy_only_run_does_not_stop_anything(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({**self.LABELS, "backup.locations": "local,latecopy"})

        s.run(only="latecopy")

        assert not any(e.startswith(("stop", "start")) for e in log.events)

    def test_a_direct_run_to_one_location_does_stop(self, setup_for: SetupFactory, log: Log) -> None:
        s = setup_for({**self.LABELS, "backup.locations": "local,late"})

        s.run(only="late")

        assert "stop shop-db-1" in log.events
        assert "start shop-db-1" in log.events


class Recorder:
    """Stands in for both the notifier and the pinger, and keeps what happened in order."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.summaries: list[Summary] = []

    def send(self, summary: Summary) -> bool:
        self.events.append(f"notify {summary.result}")
        self.summaries.append(summary)
        return True

    def ping(self, url: str, kind: PingKind, message: str = "") -> bool:
        self.events.append(f"ping {kind} {url}")
        return True


class TestReporting:
    def reporter(self, on: tuple[str, ...] = ("failure",)) -> tuple[Reporter, Recorder]:
        recorder = Recorder()
        return Reporter(recorder, on, recorder), recorder  # pyright: ignore[reportArgumentType]

    def test_ping_around_the_run_and_notify_on_failure_only_by_default(self, setup_for: SetupFactory, log: Log) -> None:
        reporter, recorder = self.reporter()
        s = setup_for({"backup.locations": "local", "backup.ping": "https://hc.example/uuid"}, reporter=reporter)

        s.run()
        log.failing = {"backup:local"}
        s.run()

        assert recorder.events == [
            "ping start https://hc.example/uuid",
            "ping success https://hc.example/uuid",
            "ping start https://hc.example/uuid",
            "ping fail https://hc.example/uuid",
            "notify failure",
        ]
        assert recorder.summaries[0].title == "[backup] shop-db: failure"
        assert "Locations: local (failure)" in recorder.summaries[0].body

    def test_warning_pings_success_and_notifies_when_asked(self, setup_for: SetupFactory, log: Log) -> None:
        reporter, recorder = self.reporter(("failure", "warning", "success"))
        s = setup_for({"backup.locations": "local", "backup.ping": "https://hc.example/u"}, reporter=reporter)
        log.incomplete = {"local"}

        s.run()

        assert recorder.events == [
            "ping start https://hc.example/u",
            "ping success https://hc.example/u",
            "notify warning",
        ]

    def test_a_run_of_one_location_does_not_ping(self, setup_for: SetupFactory) -> None:
        reporter, recorder = self.reporter(("success",))
        s = setup_for({"backup.locations": "local,latecopy", "backup.ping": "https://hc.example/u"}, reporter=reporter)

        s.run(only="latecopy")

        assert recorder.events == ["notify success"]

    def test_the_default_ping_comes_from_the_defaults(
        self, make_config: ConfigFactory, tmp_path: Path, log: Log
    ) -> None:
        recorder = Recorder()
        config = make_config(
            YAML,
            env={"BACKUP_JOBS": "defaults:\n  ping: https://hc.example/default\n"},
        )
        runner = JobRunner(
            config,
            StateStore(tmp_path / "state"),
            in_container=lambda *a, **k: CommandResult(0),  # pyright: ignore[reportUnknownLambdaType]
            cancel=threading.Event(),
            reporter=Reporter(None, (), recorder),  # pyright: ignore[reportArgumentType]
            repo_factory=lambda name, location: FakeRepo(log, name, location),
        )

        runner.run(make_job(config, {"backup.locations": "local"}))

        assert recorder.events[0] == "ping start https://hc.example/default"

    def test_maintenance_failures_notify(self, setup_for: SetupFactory, log: Log) -> None:
        reporter, recorder = self.reporter()
        s = setup_for({}, reporter=reporter)
        log.failing = {"check:local"}

        s.runner.maintain("prune", "local")
        s.runner.maintain("check", "local")

        assert recorder.events == ["notify failure"]
        assert recorder.summaries[0].title == "[backup] check of local: failure"

    def test_a_job_with_problems_is_reported_too(self, setup_for: SetupFactory, make_config: ConfigFactory) -> None:
        reporter, recorder = self.reporter()
        s = setup_for({}, reporter=reporter)
        target = Target("t", "x", {"backup.enable": "true", "backup.nope": "1"}, True, ())
        [broken] = build_jobs(make_config(YAML), [target], OWN, None, lambda _: None)

        s.runner.run(broken)

        assert recorder.events == ["notify failure"]
