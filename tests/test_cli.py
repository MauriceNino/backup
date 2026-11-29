from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

import pytest

from backup import cli, get_version
from backup.cli import main, select_runs
from backup.config.loader import load_global_config
from backup.config.model import GlobalConfig
from backup.config.types import Schedule
from backup.jobs import Job, build_jobs
from backup.render import next_run_text
from backup.state import JobState, StateStore
from backup.targets import Target

ENV = {
    "BACKUP_LOCATION_LOCAL_REPOSITORY": "/repos/local",
    "BACKUP_LOCATION_LOCAL_PASSWORD": "pw",
    "BACKUP_SCHEDULE": "@daily",
}
DUMP_LABELS = {"backup.enable": "true", "backup.dump": "postgres"}


def fake_docker(monkeypatch: pytest.MonkeyPatch, labels: list[Mapping[str, str]], error: str | None = None) -> None:
    def discover(config: GlobalConfig, env: Mapping[str, str]) -> tuple[list[Job] | None, str | None]:
        del env
        if error:
            return None, error
        targets = [Target(f"id{i}", f"c{i}", lab, True, ()) for i, lab in enumerate(labels)]
        return build_jobs(config, targets, None, "no own container", lambda _: None), None

    monkeypatch.setattr(cli, "discover", discover)


def test_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])

    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"backup {get_version()}"


def test_no_command_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    assert "usage: backup" in capsys.readouterr().err


def test_jobs(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    fake_docker(monkeypatch, [DUMP_LABELS])

    assert main(["jobs"], ENV) == 0

    out = capsys.readouterr().out
    assert "c0" in out
    assert "postgres" in out


def test_jobs_with_a_problem_exits_1(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    fake_docker(monkeypatch, [{"backup.enable": "true", "backup.nope": "1"}])

    assert main(["jobs"], ENV) == 1

    assert "unknown key 'nope'" in capsys.readouterr().out


def test_invalid_configuration_lists_everything(capsys: pytest.CaptureFixture[str]) -> None:
    env = {**ENV, "BACKUP_SCHEDULE": "oops", "BACKUP_RETENTION": "daily=x"}

    assert main(["jobs"], env) == 1

    err = capsys.readouterr().err
    assert "The configuration is invalid" in err
    assert "BACKUP_SCHEDULE: invalid schedule" in err
    assert "BACKUP_RETENTION: daily has to be a whole number" in err


def test_docker_unreachable(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    fake_docker(monkeypatch, [], error="connection refused")

    assert main(["jobs"], ENV) == 1
    assert "Can't reach Docker: connection refused" in capsys.readouterr().err

    assert main(["config"], ENV) == 1
    out = capsys.readouterr().out
    assert "Locations" in out
    assert "not shown, can't reach Docker: connection refused" in out


def test_config_masks_the_password(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    fake_docker(monkeypatch, [DUMP_LABELS])

    assert main(["config"], ENV) == 0

    out = capsys.readouterr().out
    assert "(env BACKUP_LOCATION_LOCAL_PASSWORD)" in out
    assert "pw " not in out
    assert "****" in out


def test_config_file_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    path = tmp_path / "b.yml"
    path.write_text("defaults:\n  schedule: '@hourly'\n", encoding="utf-8")
    fake_docker(monkeypatch, [])

    assert main(["config"], {**ENV, "BACKUP_CONFIG": str(path)}) == 0

    assert f"Configuration file: {path}" in capsys.readouterr().out


def test_next_run_is_in_the_future() -> None:

    assert next_run_text(Schedule.parse("@hourly"), datetime(2026, 1, 1, 10, 30)) == "2026-01-01 11:00"
    assert next_run_text(Schedule.parse("@every 6h"), datetime(2026, 1, 1)) == "every 6h"


def test_healthcheck(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    env = {**ENV, "BACKUP_STATE_DIR": str(tmp_path)}
    assert main(["healthcheck"], env) == 0
    assert capsys.readouterr().out == "healthy\n"

    StateStore(tmp_path).put("shop-db", JobState(last_result="failure", last_error="disk full"))

    assert main(["healthcheck"], env) == 1
    assert "shop-db: the last run failed (disk full)" in capsys.readouterr().err


def test_healthcheck_with_an_invalid_configuration(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["healthcheck"], {**ENV, "BACKUP_OVERDUE_FACTOR": "0.5"}) == 1
    assert "overdue_factor has to be at least 1" in capsys.readouterr().err


def test_run_needs_jobs_or_all(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["run"], ENV) == 2
    assert "Name the jobs to run, or use --all" in capsys.readouterr().err
    assert main(["run", "a", "--all"], ENV) == 2


def test_jobs_shows_the_last_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fake_docker(monkeypatch, [DUMP_LABELS])
    StateStore(tmp_path).put("c0", JobState(last_result="failure", last_finished="2026-11-30T04:00:00+00:00"))

    assert main(["jobs"], {**ENV, "BACKUP_STATE_DIR": str(tmp_path)}) == 0

    assert "FAILED 2026-11-30" in capsys.readouterr().out


class TestSelectRuns:
    def jobs(self) -> list[Job]:
        config = load_global_config(
            {
                "BACKUP_SCHEDULE": "@daily",
                "BACKUP_LOCATION_A_REPOSITORY": "/a",
                "BACKUP_LOCATION_A_PASSWORD": "x",
                "BACKUP_LOCATION_B_REPOSITORY": "/b",
                "BACKUP_LOCATION_B_PASSWORD": "x",
            }
        )
        targets = [
            Target("1", "one", {"backup.enable": "true", "backup.locations": "a,b"}, True, ()),
            Target("2", "two", {"backup.enable": "true", "backup.locations": "a", "backup.dump": "postgres"}, True, ()),
        ]
        return build_jobs(config, targets, None, "x", lambda _: None)

    def test_without_a_location(self) -> None:
        jobs = self.jobs()

        assert select_runs(jobs, ["two"], False, None) == ([jobs[1]], [])
        assert select_runs(jobs, [], True, None) == (jobs, [])

    def test_with_a_location_only_jobs_that_use_it(self) -> None:
        jobs = self.jobs()

        assert select_runs(jobs, [], True, "b") == ([jobs[0]], [])
        assert select_runs(jobs, ["one", "two"], False, "b") == ([jobs[0]], ["two doesn't back up to b"])
        assert select_runs(jobs, ["two"], False, "a") == ([jobs[1]], [])
