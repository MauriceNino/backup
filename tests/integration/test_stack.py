import re
import subprocess

import pytest

from tests.integration.conftest import Stack

pytestmark = pytest.mark.integration

APP = "bkint-app"
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def finished(run: "subprocess.CompletedProcess[str]", job: str, result: str) -> bool:
    """Whether the log of a run says `[job] finished: result`, the log is on stderr and colored."""
    return f"[{job}] finished: {result}" in _ANSI.sub("", run.stderr)


def test_every_job_is_valid(stack: Stack) -> None:
    result = stack.backup("jobs")

    for job in (APP, "bkint-bad", "bkint-soft", "bkint-files", "bkint-clash", "bkint-pg"):
        assert job in result.stdout
    assert "PROBLEM" not in result.stdout


def test_hooks_copies_and_restore_round_trip(stack: Stack) -> None:
    stack.exec("app", "mkdir -p /data/img && echo one > /data/a.txt && echo png > /data/img/p.png")

    run = stack.backup("run", APP)
    assert finished(run, APP, "success")

    # pre, then post (which saw the backup succeed), then final with the result of the whole run
    assert stack.exec("app", "cat /data/hook.log").splitlines()[-3:] == ["pre", "post success", "final success"]
    assert stack.exec("backup", "cat /state/final.txt").strip() == f"backup-side {APP} success"
    # the primary got the snapshot, the copy got it afterwards
    for location in ("local", "rest"):
        assert APP in stack.backup("snapshots", APP, "--location", location).stdout
    listing = stack.backup("files", APP).stdout
    assert "/data/a.txt" in listing
    assert "/data/img/p.png" in listing
    assert "/sources/uploads" not in listing

    # restore from the copy into a directory, with the paths of the container
    stack.backup("restore", APP, "--location", "rest", "--to", "/restore/rt", "--yes")
    assert stack.exec("backup", "cat /restore/rt/data/a.txt").strip() == "one"

    # in place: change the data, restore only one file through the command the tool prints
    stack.exec("app", "echo two > /data/a.txt")
    refused = stack.backup("restore", APP, "--in-place", "--path", "/data/a.txt", "--yes", check=False)
    assert refused.returncode == 1
    assert "read-only" in refused.stderr
    command = re.search(r"^\s+(docker compose run .*)$", refused.stderr, re.MULTILINE)
    assert command is not None
    # the printed command is for the user's own Compose file: run it in ours
    args = [*command.group(1).removeprefix("docker compose ").split(), "--yes"]
    stack.compose(*args)
    assert stack.exec("app", "cat /data/a.txt").strip() == "one"
    assert stack.exec("app", "ls /data").split().count("a.txt") == 1
    assert any(name.startswith("a.txt.before-restore-") for name in stack.exec("app", "ls /data").split())


def test_a_failing_pre_hook_still_runs_post_and_final(stack: Stack) -> None:
    run = stack.backup("run", "bkint-bad", check=False)

    assert run.returncode == 1
    log = stack.exec("bad", "cat /data/hook.log")
    assert "bad post failure" in log
    assert "bad final failure" in log
    assert "bkint-bad" not in stack.backup("snapshots").stdout


def test_a_failed_location_with_on_error_warn_is_only_a_warning(stack: Stack) -> None:
    run = stack.backup("run", "bkint-soft", check=False)

    assert run.returncode == 0
    assert finished(run, "bkint-soft", "warning")
    assert "soft warning" in stack.exec("soft", "cat /data/hook.log")
    assert "bkint-soft" in stack.backup("snapshots", "bkint-soft", "--location", "local").stdout


def test_database_dump_and_restore(stack: Stack, wait_until) -> None:  # noqa: ANN001
    psql = "psql -U shop -d postgres -v ON_ERROR_STOP=1 -tA -c"
    assert wait_until(lambda: "accepting" in stack.exec("pg", "pg_isready -U shop"), 60)
    stack.exec("pg", f"{psql} 'create table t (n int); insert into t values (1), (2)'")

    assert finished(stack.backup("run", "bkint-pg"), "bkint-pg", "success")
    snapshots = stack.backup("snapshots", "bkint-pg", "--location", "rest").stdout
    assert "bkint-pg" in snapshots
    assert "/bkint-pg.sql" in stack.backup("files", "bkint-pg").stdout

    stack.exec("pg", f"{psql} 'drop table t'")
    stack.backup("restore", "bkint-pg", "--yes")
    assert stack.exec("pg", f"{psql} 'select count(*) from t'").strip() == "2"


def test_stopping_a_container_for_its_backup(stack: Stack) -> None:
    started = stack.compose("ps", "-q", "files").stdout.strip()
    before = _started_at(stack, "files")

    run = stack.backup("run", "bkint-files")

    assert finished(run, "bkint-files", "success")
    assert stack.compose("ps", "-q", "files").stdout.strip() == started
    assert _started_at(stack, "files") != before
    assert stack.exec("backup", "ls /state/stopped | wc -l").strip() == "0"
    assert "/files/doc.txt" in stack.backup("files", "bkint-files").stdout


def test_volumes_at_the_paths_of_the_backup_container_are_backed_up_and_restored(stack: Stack) -> None:
    stack.exec("clash", "echo one > /cache/a.txt && echo conf > /config/app.conf && echo x > /cache/skip.tmp")

    assert finished(stack.backup("run", "bkint-clash"), "bkint-clash", "success")

    listing = stack.backup("files", "bkint-clash").stdout
    assert "/cache/a.txt" in listing
    assert "/config/app.conf" in listing
    assert "skip.tmp" not in listing
    # The data of the app, not what the backup container has there
    assert "backup.yml" not in listing
    assert "/backup-data" not in listing

    stack.exec("clash", "echo two > /cache/a.txt && rm /config/app.conf")
    restore = stack.backup("restore", "bkint-clash", "--in-place", "--yes")

    assert "/backup-data" not in restore.stdout + restore.stderr
    assert stack.exec("clash", "cat /cache/a.txt /config/app.conf").split() == ["one", "conf"]
    # The mounts of the backup container are as they were
    assert stack.exec("backup", "ls /config").split() == ["backup.yml"]
    assert "a.txt" not in stack.exec("backup", "ls /cache").split()


def _started_at(stack: Stack, service: str) -> str:
    container = stack.compose("ps", "-q", service).stdout.strip()
    return subprocess.run(
        ["docker", "inspect", "--format", "{{.State.StartedAt}} {{.State.Running}}", container],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
