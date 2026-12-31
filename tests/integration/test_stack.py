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

    for job in (
        APP,
        "bkint-bad",
        "bkint-soft",
        "bkint-files",
        "bkint-clash",
        "bkint-nested",
        "bkint-sqlite",
        "bkint-pg",
    ):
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


@pytest.mark.parametrize("keep", [True, False])
def test_a_single_mounted_file_is_restored_in_place(stack: Stack, keep: bool) -> None:
    stack.exec("single", "echo v1 > /acme.json && chown 1000:1000 /acme.json && chmod 600 /acme.json")
    assert finished(stack.backup("run", "bkint-single"), "bkint-single", "success")
    stack.exec("single", "echo v2 > /acme.json && chown 0:0 /acme.json && chmod 644 /acme.json")
    stack.exec("backup", "rm -rf /state/before-restore")

    stack.backup("restore", "bkint-single", "--in-place", "--yes", *([] if keep else ["--no-keep"]))

    assert stack.exec("single", "cat /acme.json").strip() == "v1"
    details = (stack.directory / "acme.json").stat()
    assert (details.st_uid, details.st_gid, details.st_mode & 0o777) == (1000, 1000, 0o600)
    kept = "find /state/before-restore -type f -exec cat {} + 2>/dev/null || true"
    assert stack.exec("backup", kept).strip() == ("v2" if keep else "")


@pytest.mark.parametrize("keep", [True, False])
def test_mounts_inside_a_restored_folder_get_their_own_data_and_owners(stack: Stack, keep: bool) -> None:
    folders = "/data /data/plugins /data/plugins/schematics"
    # Not in the container: one of the volumes is read-only there
    volumes = ["-v", "bkint_nested-outer:/o", "-v", "bkint_nested-inner:/i", "-v", "bkint_nested-fixed:/f"]
    stack.exec(
        "nested",
        f"rm -rf /data/.before* /data/plugins/schematics/.before* && chown 1000:1001 {folders} && chmod 2750 {folders}",
    )
    _docker_sh(volumes, "echo old | tee /o/a /o/plugins/a /i/a /f/a")
    assert finished(stack.backup("run", "bkint-nested"), "bkint-nested", "success")
    stack.exec("nested", f"chown 0:0 {folders} && chmod 755 {folders}")
    _docker_sh(volumes, "echo new | tee /o/a /o/plugins/a /i/a /f/a")

    restore = stack.backup("restore", "bkint-nested", "--in-place", "--yes", *([] if keep else ["--no-keep"]))

    assert "/data/plugins/fixed is left as it is, as it is read-only" in restore.stdout + restore.stderr
    assert _docker_sh(volumes, "cat /o/a /o/plugins/a /i/a /f/a").split() == ["old", "old", "old", "new"]
    # Nothing is hidden below the mount points
    assert _docker_sh(volumes, "ls -A /o/plugins/schematics /o/plugins/fixed | grep -v : || true").strip() == ""
    kept = _docker_sh(volumes, "cat /o/.before-restore-*/a /o/.before-restore-*/plugins/a /i/.before-*/a || true")
    assert kept.split() == (["new"] * 3 if keep else [])
    assert _owners(stack, "nested", folders) == ["1000:1001:2750"] * 3


@pytest.mark.parametrize("paths", [[], ["--path", "/data/plugins"]])
def test_each_folder_on_the_way_to_a_mount_gets_its_own_owner(stack: Stack, paths: list[str]) -> None:
    folders = "/data /data/plugins /data/plugins/schematics"
    # Nothing but mounts in /data/plugins, and another owner and mode for each folder
    stack.exec(
        "nested", "rm -rf /data/.b* /data/plugins/.b* /data/plugins/a /data/plugins.b* /data/plugins/schematics/.b*"
    )
    stack.exec("nested", "chown 11:21 /data && chown 12:22 /data/plugins && chown 13:23 /data/plugins/schematics")
    stack.exec("nested", "chmod 2751 /data && chmod 1770 /data/plugins && chmod 700 /data/plugins/schematics")
    assert finished(stack.backup("run", "bkint-nested"), "bkint-nested", "success")
    stack.exec("nested", f"chown 0:0 {folders} && chmod 755 {folders}")

    stack.backup("restore", "bkint-nested", "--in-place", "--yes", *paths)

    # With a path, the folder around it is left alone
    assert _owners(stack, "nested", folders) == ["0:0:755" if paths else "11:21:2751", "12:22:1770", "13:23:700"]


def test_a_folder_gets_its_owner_back_on_a_new_host(stack: Stack) -> None:
    stack.exec("clash", "mkdir -p /cache/sub/deep && echo one > /cache/sub/deep/f && echo two > /cache/g")
    stack.exec("clash", "chown -R 1000:1000 /cache && chmod 750 /cache /cache/sub")
    assert finished(stack.backup("run", "bkint-clash"), "bkint-clash", "success")
    wipe = "rm -rf /cache/* /cache/.b* && chown 0:0 /cache && chmod 755 /cache"

    stack.exec("clash", wipe)
    stack.backup("restore", "bkint-clash", "--in-place", "--yes")
    assert _owners(stack, "clash", "/cache /cache/sub /cache/sub/deep") == ["1000:1000:750"] * 2 + ["1000:1000:755"]
    assert _docker_sh(["-u", "1000:1000", "-v", "bkint_clash-cache:/c"], "touch /c/new && echo ok").strip() == "ok"

    # One path: the folders made for it are as they were, the one that is there isn't touched
    stack.exec("clash", wipe)
    stack.backup("restore", "bkint-clash", "--in-place", "--yes", "--path", "/cache/sub/deep/f")
    assert _owners(stack, "clash", "/cache /cache/sub /cache/sub/deep") == [
        "0:0:755",
        "1000:1000:750",
        "1000:1000:755",
    ]


def test_a_sqlite_database_can_be_written_by_the_app_after_a_restore(stack: Stack) -> None:
    write = (
        "import sqlite3; c = sqlite3.connect('/data/app.db'); c.execute('create table if not exists t (n)'); "
        "c.execute('insert into t values (1)'); c.commit(); print(c.execute('select count(*) from t').fetchone()[0])"
    )

    def app_writes() -> str:
        return stack.compose("exec", "-T", "-u", "1000:1000", "sqlite", "python", "-c", write).stdout.strip()

    stack.exec("sqlite", "chown 1000:1000 /data && chmod 750 /data")
    assert app_writes() == "1"
    stack.exec("sqlite", "chmod 600 /data/app.db")
    assert finished(stack.backup("run", "bkint-sqlite"), "bkint-sqlite", "success")

    # Over the database that is there
    assert app_writes() == "2"
    stack.backup("restore", "bkint-sqlite", "--in-place", "--yes", "--only-stdin")
    assert _owners(stack, "sqlite", "/data /data/app.db") == ["1000:1000:750", "1000:1000:600"]
    assert app_writes() == "2"

    # Into the empty folder of a new host
    stack.exec("sqlite", "rm -rf /data/* /data/.b* && chown 0:0 /data && chmod 755 /data")
    stack.backup("restore", "bkint-sqlite", "--in-place", "--yes", "--only-stdin")
    assert _owners(stack, "sqlite", "/data /data/app.db") == ["1000:1000:750", "1000:1000:600"]
    assert app_writes() == "2"

    # Together with the files, over what is there and into an empty folder
    for before in ("true", "rm -rf /data/* /data/.b* && chown 0:0 /data && chmod 755 /data"):
        stack.exec("sqlite", before)
        stack.backup("restore", "bkint-sqlite", "--in-place", "--yes")
        assert _owners(stack, "sqlite", "/data /data/app.db") == ["1000:1000:750", "1000:1000:600"]
        assert app_writes() == "2"


def _owners(stack: Stack, service: str, paths: str) -> list[str]:
    return stack.exec(service, f"stat -c %u:%g:%a {paths}").split()


def _docker_sh(options: list[str], command: str) -> str:
    """Run a command in a container of its own, to see volumes without the mounts of the service on top of them."""
    return subprocess.run(
        ["docker", "run", "--rm", *options, "alpine", "sh", "-c", command], capture_output=True, text=True, check=True
    ).stdout


def _started_at(stack: Stack, service: str) -> str:
    container = stack.compose("ps", "-q", service).stdout.strip()
    return subprocess.run(
        ["docker", "inspect", "--format", "{{.State.StartedAt}} {{.State.Running}}", container],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
