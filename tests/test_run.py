import threading
from collections.abc import Mapping, Sequence
from datetime import timedelta
from pathlib import Path

import pytest

from backup.commands import CommandResult
from backup.config.model import GlobalConfig, Location
from backup.config.types import Retention
from backup.jobs import Job, build_jobs
from backup.restic import BackupOutcome, ResticError
from backup.run import JobRunner, RunOutcome
from backup.state import StateStore
from backup.targets import Mount, Target
from tests.conftest import ConfigFactory

UPLOADS = Mount("volume", "/var/www/uploads", "", "uploads", False)
OWN = Target("own", "backup", {}, True, (Mount("volume", "/sources/uploads", "", "uploads", True),))


class Log:
    """Everything that happens in a run, in order."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.failing: set[str] = set()
        self.envs: dict[str, Mapping[str, str]] = {}


class FakeRepo:
    def __init__(self, log: Log, *, backup_error: str | None = None, warning: str | None = None) -> None:
        self.log = log
        self.backup_error = backup_error
        self.warning = warning
        self.backups: list[tuple[list[str], list[str], list[str]]] = []

    def ensure(self) -> None:
        self.log.events.append("ensure")

    def backup_paths(self, paths: Sequence[str], excludes: Sequence[str], tags: Sequence[str]) -> BackupOutcome:
        self.log.events.append("backup")
        self.backups.append((list(paths), list(excludes), list(tags)))
        if self.backup_error:
            raise ResticError(self.backup_error)
        return BackupOutcome("snap1234abcd", 1024, self.warning)

    def forget(self, job: str, retention: Retention) -> None:
        self.log.events.append(f"forget {job} {retention}")
        if "forget" in self.log.failing:
            raise ResticError("restic forget failed: locked")


def make_job(config: GlobalConfig, labels: Mapping[str, str]) -> Job:
    target = Target("t", "shop-db-1", {"backup.enable": "true", **labels}, True, (UPLOADS,), "shop", "db")
    [job] = build_jobs(config, [target], OWN, None, lambda _: None)
    assert job.ok, job.problems
    return job


@pytest.fixture
def log() -> Log:
    return Log()


@pytest.fixture
def runner_for(make_config: ConfigFactory, tmp_path: Path, log: Log):  # noqa: ANN201
    def factory(
        labels: Mapping[str, str], repo: FakeRepo | None = None, cancel: threading.Event | None = None
    ) -> tuple[JobRunner, Job, StateStore, FakeRepo]:
        config = make_config()
        repo = repo or FakeRepo(log)
        state = StateStore(tmp_path / "state")

        def in_container(
            container: str, argv: Sequence[str], *, user: str | None, env: Mapping[str, str], timeout: timedelta
        ) -> CommandResult:
            del container, user, timeout
            command = argv[-1]
            log.events.append(f"exec {command}")
            log.envs[command] = env
            return CommandResult(1 if command in log.failing else 0, "")

        def repos(name: str, location: Location) -> FakeRepo:
            del name, location
            return repo

        runner = JobRunner(
            config, state, in_container=in_container, cancel=cancel or threading.Event(), repo_factory=repos, environ={}
        )
        return runner, make_job(config, labels), state, repo

    return factory


def test_the_lifecycle_in_order(runner_for, log: Log) -> None:  # noqa: ANN001
    runner, job, _, repo = runner_for(
        {
            "backup.pre": "p1\np2",
            "backup.post": "q1",
            "backup.final": "f1",
            "backup.locations": "local",
            "backup.exclude": "*.jar,!plugins/*.jar",
        }
    )

    outcome = runner.run(job)

    assert outcome.result == "success"
    assert log.events == [
        "exec p1",
        "exec p2",
        "ensure",
        "backup",
        "exec q1",
        "forget shop-db daily=3,weekly=2",
        "exec f1",
    ]
    paths, excludes, tags = repo.backups[0]
    assert paths == ["/sources/uploads"]
    assert excludes == ["*.jar", "!/sources/uploads/plugins/*.jar"]
    assert tags == ["job:shop-db"]
    assert outcome.snapshot_id == "snap1234abcd"
    assert log.envs["f1"]["BACKUP_RESULT"] == "success"
    assert log.envs["f1"]["BACKUP_SNAPSHOT_ID"] == "snap1234abcd"
    assert "BACKUP_RESULT" not in log.envs["p1"]


def test_failing_pre_aborts_but_post_and_final_still_run(runner_for, log: Log) -> None:  # noqa: ANN001
    runner, job, _, _ = runner_for(
        {"backup.locations": "local", "backup.pre": "p1\np2", "backup.post": "q1", "backup.final": "f1"}
    )
    log.failing = {"p1"}

    outcome = runner.run(job)

    assert outcome.result == "failure"
    assert log.events == ["exec p1", "exec q1", "exec f1"]
    assert "pre command 'p1' failed" in (outcome.error or "")
    assert log.envs["q1"]["BACKUP_RESULT"] == "failure"
    assert "pre command" in log.envs["f1"]["BACKUP_ERROR"]


def test_backup_failure_runs_post_and_final_but_not_forget(runner_for, log: Log) -> None:  # noqa: ANN001
    repo = FakeRepo(log, backup_error="restic backup failed: disk full")
    runner, job, state, _ = runner_for(
        {"backup.locations": "local", "backup.post": "q1", "backup.final": "[when=failure] f1\n[when=success] f2"}, repo
    )

    outcome = runner.run(job)

    assert outcome.result == "failure"
    assert log.events == ["ensure", "backup", "exec q1", "exec f1"]
    saved = state.get("shop-db")
    assert saved.last_result == "failure"
    assert saved.last_error == "restic backup failed: disk full"
    assert saved.last_success is None


def test_post_when_sees_the_backup_but_final_sees_everything(runner_for, log: Log) -> None:  # noqa: ANN001
    runner, job, _, _ = runner_for(
        {
            "backup.locations": "local",
            "backup.post": "[when=success] on-success\n[when=failure] on-failure",
            "backup.final": "[when=failure] f-failure\n[when=success] f-success",
        },
    )
    log.failing = {"forget"}

    outcome = runner.run(job)

    # the backup worked, so post saw success. Forgetting failed afterwards, so final sees the failure
    assert outcome.result == "failure"
    assert [e for e in log.events if e.startswith("exec")] == ["exec on-success", "exec f-failure"]


def test_failing_post_command_fails_the_run(runner_for, log: Log) -> None:  # noqa: ANN001
    runner, job, state, _ = runner_for({"backup.locations": "local", "backup.post": "resume", "backup.final": "f"})
    log.failing = {"resume"}

    outcome = runner.run(job)

    assert outcome.result == "failure"
    assert "forget" not in " ".join(log.events)
    assert log.envs["f"]["BACKUP_RESULT"] == "failure"
    assert state.get("shop-db").last_result == "failure"


def test_failing_final_command_only_warns(runner_for, log: Log) -> None:  # noqa: ANN001
    runner, job, state, _ = runner_for({"backup.locations": "local", "backup.final": "notify"})
    log.failing = {"notify"}

    outcome = runner.run(job)

    assert outcome.result == "warning"
    assert state.get("shop-db").last_success is not None


def test_incomplete_snapshot_is_a_warning(runner_for, log: Log) -> None:  # noqa: ANN001
    repo = FakeRepo(log, warning="at least one source file could not be read")
    runner, job, _, _ = runner_for({"backup.locations": "local", "backup.post": "[when=warning] w"}, repo)

    outcome = runner.run(job)

    assert outcome.result == "warning"
    assert "exec w" in log.events
    assert any(e.startswith("forget") for e in log.events)
    assert "incomplete" in (outcome.error or "")


def test_interrupted_run_still_runs_post_and_final(runner_for, log: Log) -> None:  # noqa: ANN001
    cancel = threading.Event()
    repo = FakeRepo(log, backup_error="restic backup failed: interrupted by signal")

    def interrupt() -> None:
        cancel.set()

    runner, job, _, _ = runner_for(
        {"backup.locations": "local", "backup.post": "resume", "backup.final": "f"}, repo, cancel
    )
    original = repo.backup_paths

    def backup_then_interrupt(paths: Sequence[str], excludes: Sequence[str], tags: Sequence[str]) -> BackupOutcome:
        interrupt()
        return original(paths, excludes, tags)

    repo.backup_paths = backup_then_interrupt  # pyright: ignore[reportAttributeAccessIssue]

    outcome = runner.run(job)

    assert outcome.result == "failure"
    assert outcome.error == "interrupted"
    assert log.events == ["ensure", "backup", "exec resume", "exec f"]


def test_cancelled_before_the_start_runs_nothing_but_the_end(runner_for, log: Log) -> None:  # noqa: ANN001
    cancel = threading.Event()
    cancel.set()
    runner, job, _, _ = runner_for({"backup.locations": "local", "backup.pre": "p", "backup.post": "q"}, cancel=cancel)

    outcome = runner.run(job)

    assert outcome.result == "failure"
    assert log.events == ["exec q"]


def test_only_the_primary_location_is_used_for_now(runner_for, log: Log) -> None:  # noqa: ANN001
    runner, job, _, repo = runner_for({})

    outcome = runner.run(job)

    assert outcome.result == "success"
    assert len(repo.backups) == 1


def test_forget_uses_the_retention_of_the_primary(runner_for, log: Log) -> None:  # noqa: ANN001
    runner, job, _, _ = runner_for({"backup.locations": "s3,local", "backup.retention.s3": "last=5"})

    runner.run(job)

    assert "forget shop-db last=5" in log.events


def test_dump_and_stop_jobs_fail_clearly_for_now(runner_for, log: Log) -> None:  # noqa: ANN001
    runner, job, _, _ = runner_for({"backup.locations": "local", "backup.stop": "true", "backup.pre": "p"})

    outcome = runner.run(job)

    assert outcome.result == "failure"
    assert "can't be run yet" in (outcome.error or "")
    assert log.events == []


def test_a_job_with_problems_does_not_run(runner_for, log: Log, make_config: ConfigFactory) -> None:  # noqa: ANN001
    runner, _, _, _ = runner_for({})
    target = Target("t", "x", {"backup.enable": "true", "backup.nope": "1"}, True, ())
    [broken] = build_jobs(make_config(), [target], OWN, None, lambda _: None)

    outcome: RunOutcome = runner.run(broken)

    assert outcome.result == "failure"
    assert "has problems" in (outcome.error or "")
    assert log.events == []


def test_state_is_recorded(runner_for) -> None:  # noqa: ANN001
    runner, job, state, _ = runner_for({"backup.locations": "local"})

    runner.run(job)

    saved = state.get("shop-db")
    assert saved.last_result == "success"
    assert saved.last_snapshot == "snap1234abcd"
    assert saved.last_added == 1024
    assert saved.last_success == saved.last_finished
