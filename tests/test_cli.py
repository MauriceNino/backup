from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

import pytest

from backup import cli, get_version
from backup.cli import build_parser, main, select_runs
from backup.config.loader import load_global_config
from backup.config.model import GlobalConfig
from backup.config.types import Schedule
from backup.jobs import Job, build_jobs
from backup.render import next_run_text
from backup.snapshots import SnapshotInfo
from backup.state import JobState, PartState, StateStore, lock_scheduler
from backup.targets import Target

ENV = {
    "BACKUP_LOCATIONS": "local:\n  repository: /repos/local\n  password: pw\n",
    "BACKUP_JOBS": "defaults:\n  schedule: '@daily'\n",
}
DUMP_LABELS = {"backup.enable": "true", "backup.stdin.preset": "postgres"}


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
    env = {**ENV, "BACKUP_JOBS": "defaults:\n  schedule: oops\n  retention: daily=x\n"}

    assert main(["jobs"], env) == 1

    err = capsys.readouterr().err
    assert "The configuration is invalid" in err
    assert "env BACKUP_JOBS defaults.schedule: invalid schedule" in err
    assert "env BACKUP_JOBS defaults.retention: daily has to be a whole number" in err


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
    assert "(env BACKUP_LOCATIONS local.password)" in out
    assert "pw " not in out
    assert "****" in out


def test_config_file_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    path = tmp_path / "b.yml"
    path.write_text("jobs:\n  defaults:\n    schedule: '@hourly'\n", encoding="utf-8")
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


def test_healthcheck_reports_a_failed_prune(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    env = {**ENV, "BACKUP_STATE_DIR": str(tmp_path)}
    StateStore(tmp_path).put_maintenance("local", {"prune": PartState(last_result="failure", last_error="locked")})

    assert main(["healthcheck"], env) == 1
    assert "prune of local: the last run failed (locked)" in capsys.readouterr().err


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
                "BACKUP_JOBS": "defaults:\n  schedule: '@daily'\n",
                "BACKUP_LOCATIONS": "a:\n  repository: /a\n  password: x\nb:\n  repository: /b\n  password: x\n",
            }
        )
        targets = [
            Target("1", "one", {"backup.enable": "true", "backup.locations": "a,b"}, True, ()),
            Target(
                "2",
                "two",
                {"backup.enable": "true", "backup.locations": "a", "backup.stdin.preset": "postgres"},
                True,
                (),
            ),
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


def test_check_reports_every_part(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fake_docker(monkeypatch, [{"backup.enable": "true", "backup.nope": "1"}])
    StateStore(tmp_path).put("shop-db", JobState(last_result="failure", last_error="disk full"))

    assert main(["check", "--no-repos"], {**ENV, "BACKUP_STATE_DIR": str(tmp_path)}) == 1

    out = capsys.readouterr().out
    assert "unknown key 'nope'" in out
    assert "shop-db: the last run failed (disk full)" in out
    assert "Repositories" not in out


def test_check_all_good(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    fake_docker(monkeypatch, [DUMP_LABELS])

    assert main(["check", "--no-repos"], {**ENV, "BACKUP_STATE_DIR": str(tmp_path)}) == 0

    out = capsys.readouterr().out
    assert "1 job" in out
    assert "no failed or overdue runs" in out


def test_check_without_docker_fails(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    fake_docker(monkeypatch, [], error="connection refused")

    assert main(["check", "--no-repos"], ENV) == 1
    assert "can't reach Docker: connection refused" in capsys.readouterr().out


def test_check_unknown_location(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["check", "--location", "nope"], ENV) == 2
    assert "Unknown location 'nope'" in capsys.readouterr().err


def test_locations(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    fake_docker(monkeypatch, [DUMP_LABELS])
    StateStore(tmp_path).put_maintenance(
        "local", {"check": PartState(last_result="failure", last_finished="2026-11-30T04:00:00+00:00")}
    )

    assert main(["locations"], {**ENV, "BACKUP_STATE_DIR": str(tmp_path)}) == 0

    out = capsys.readouterr().out
    assert "LOCATION" in out
    assert "/repos/local" in out
    assert "FAILED 2026-11-30" in out
    assert "c0" in out


def test_hidden_commands_stay_out_of_the_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--help"], ENV)
    out = capsys.readouterr().out
    assert "_apply_restore" not in out
    assert "SUPPRESS" not in out
    assert "serve" in out

    with pytest.raises(SystemExit):
        main(["--help"], {**ENV, "BACKUP_IN_CONTAINER": "1"})
    assert "serve" not in capsys.readouterr().out

    with pytest.raises(SystemExit):
        main(["nope"], ENV)
    assert "_exec" not in capsys.readouterr().err

    assert build_parser({"BACKUP_IN_CONTAINER": "1"}).parse_args(["serve"]).command == "serve"


def test_a_second_serve_is_refused(tmp_path: Path) -> None:
    first = lock_scheduler(tmp_path)
    assert first is not None
    assert lock_scheduler(tmp_path) is None

    first.close()
    second = lock_scheduler(tmp_path)
    assert second is not None
    second.close()


def test_check_notify_tests_every_url(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fake_docker(monkeypatch, [DUMP_LABELS])
    monkeypatch.setattr(cli, "send_test_notifications", lambda urls: ["sent", "failed", "invalid"][: len(urls)])
    env = {
        **ENV,
        "BACKUP_STATE_DIR": str(tmp_path),
        "BACKUP_NOTIFICATIONS": "urls:\n  - json://one/token\n  - json://two/token\n  - nope://x/token\n",
    }

    assert main(["check", "--no-repos", "--notify"], env) == 1

    out = capsys.readouterr().out
    assert "URL 1 (json://****): test notification sent" in out
    assert "URL 2 (json://****): couldn't be reached" in out
    assert "URL 3 (nope://****): isn't a URL Apprise understands" in out
    assert "token" not in out


def test_check_notify_without_urls_is_not_a_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fake_docker(monkeypatch, [DUMP_LABELS])

    assert main(["check", "--no-repos", "--notify"], {**ENV, "BACKUP_STATE_DIR": str(tmp_path)}) == 0
    assert "nothing to test" in capsys.readouterr().out


def test_run_result_shows_a_small_backup_in_its_own_unit() -> None:
    now = datetime(2026, 1, 1)
    small = cli.RunOutcome("shop", "success", now, now, data_added=2048)
    none = cli.RunOutcome("shop", "success", now, now)

    assert cli._describe(small) == "shop: success, 2.0 KiB added"  # pyright: ignore[reportPrivateUsage]
    assert "added" not in cli._describe(none)  # pyright: ignore[reportPrivateUsage]


def test_check_lists_the_dangling_backups(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fake_docker(monkeypatch, [DUMP_LABELS])
    when = datetime(2026, 11, 1, 12, 0).astimezone()
    snapshots = [
        SnapshotInfo("a1", when, ("job:c0",), ("/x",), 1, "local"),
        SnapshotInfo("b1", when, ("job:old-app",), ("/x",), 1, "local"),
        SnapshotInfo("b2", when, ("job:old-app",), ("/x",), 1, "local"),
    ]
    monkeypatch.setattr(cli.Repository, "snapshots", lambda self, job=None: snapshots)
    monkeypatch.setattr(cli.JobRunner, "maintain", lambda self, kind, name: cli.RunOutcome(name, "success", when, when))

    assert main(["check"], {**ENV, "BACKUP_STATE_DIR": str(tmp_path)}) == 0

    out = capsys.readouterr().out
    assert "Dangling backups" in out
    assert "old-app in local: 2 snapshots, newest 2026-11-01, the job is gone" in out
    assert "cli forget-job old-app" in out
    assert "c0 in" not in out
