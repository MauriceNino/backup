import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from backup.cli_helpers import _with_absolute_paths, run_entry  # pyright: ignore[reportPrivateUsage]
from backup.helper import decode_payload, encode_payload, forwarded_env, helper_argv
from backup.restic import Repository
from backup.restore.plan import RestoreItem, RestorePlan
from backup.restore.run import plan_from_json, plan_to_json
from backup.snapshots import SnapshotInfo


def test_the_command_line_is_ours_with_the_container_in_front_of_the_double_dash() -> None:
    assert helper_argv("abc") == (sys.executable, "-m", "backup", "_helper", "abc", "--")
    assert helper_argv("abc", forward_env=True, writable=True) == (
        sys.executable,
        "-m",
        "backup",
        "_helper",
        "--forward-env",
        "--writable",
        "abc",
        "--",
    )


def test_the_payload_is_one_line_that_decodes_to_what_was_put_in() -> None:
    line = encode_payload(["restic", "backup", "--", "/data"], {"RESTIC_PASSWORD": "secret"})

    assert line.count(b"\n") == 1
    assert decode_payload(line) == (["restic", "backup", "--", "/data"], {"RESTIC_PASSWORD": "secret"})


@pytest.mark.parametrize("line", [b"", b"nonsense\n", b"{}\n", b'{"argv": [], "env": {}}\n', b'{"argv": "x"}\n'])
def test_a_payload_without_a_command_is_refused(line: bytes) -> None:
    with pytest.raises(ValueError, match="no command to run"):
        decode_payload(line)


def test_the_environment_of_the_helper_is_left_alone_and_the_docker_variables_stay_behind() -> None:
    environ = {
        "PATH": "/usr/bin",
        "HOME": "/root",
        "TMPDIR": "/scratch",
        "DOCKER_HOST": "tcp://proxy:2375",
        "RESTIC_REPOSITORY": "s3:bucket",
        "AWS_SECRET_ACCESS_KEY": "x",
    }

    assert forwarded_env(environ) == {"RESTIC_REPOSITORY": "s3:bucket", "AWS_SECRET_ACCESS_KEY": "x"}


def test_the_entry_point_runs_the_command_with_the_environment_it_was_sent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io
    import os

    class Stdin:
        buffer = io.BytesIO(encode_payload(["restic", "version"], {"RESTIC_PASSWORD": "pw"}))

    called: list[tuple[str, list[str], dict[str, str]]] = []

    def fake_exec(file: str, argv: list[str], env: dict[str, str]) -> None:
        called.append((file, argv, env))

    monkeypatch.setattr(sys, "stdin", Stdin)
    monkeypatch.setattr(os, "execvpe", fake_exec)
    monkeypatch.setenv("PATH", "/opt/venv/bin")

    run_entry()

    [(file, argv, env)] = called
    assert (file, argv) == ("restic", ["restic", "version"])
    assert env["RESTIC_PASSWORD"] == "pw"
    assert env["PATH"] == "/opt/venv/bin"


@pytest.mark.parametrize(("command", "folders"), [("restic", ["/backup-data"]), ("python", [])])
def test_only_restic_starts_in_the_data_folder(
    monkeypatch: pytest.MonkeyPatch, command: str, folders: list[str]
) -> None:
    import io
    import os

    class Stdin:
        buffer = io.BytesIO(encode_payload([command], {}))

    changed: list[str] = []
    monkeypatch.setattr(sys, "stdin", Stdin)
    monkeypatch.setattr(os, "execvpe", lambda *_: None)
    monkeypatch.setattr(os.path, "isdir", lambda _: True)
    monkeypatch.setattr(os, "chdir", changed.append)

    run_entry()

    assert changed == folders


@pytest.mark.parametrize("prefix", ["", "local:"])
def test_a_relative_repository_and_password_file_become_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    (tmp_path / "repo").mkdir()
    monkeypatch.chdir(tmp_path)

    env = _with_absolute_paths(
        {"RESTIC_REPOSITORY": f"{prefix}repo", "RESTIC_PASSWORD_FILE": "pw", "RESTIC_PASSWORD": "repo"}
    )

    assert env == {
        "RESTIC_REPOSITORY": f"{tmp_path}/repo",
        "RESTIC_PASSWORD_FILE": f"{tmp_path}/pw",
        "RESTIC_PASSWORD": "repo",
    }


def test_a_remote_repository_stays_as_it_is() -> None:
    env = {"RESTIC_REPOSITORY": "s3:https://s3.example.com/bucket"}

    assert _with_absolute_paths(env) == env


def test_the_entry_point_without_a_command_fails_and_says_so(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io

    class Stdin:
        buffer = io.BytesIO(b"")

    monkeypatch.setattr(sys, "stdin", Stdin)

    assert run_entry() == 125
    assert "no command to run" in capsys.readouterr().err


def test_restic_runs_behind_the_wrapper_with_the_environment_of_the_location(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backup.config.model import Location

    started: list[tuple[list[str], dict[str, str]]] = []

    class Process:
        def __init__(self, argv: list[str], env: dict[str, str], **_: object) -> None:
            started.append((argv, env))
            self.stdout: list[str] = []
            self.stderr: list[str] = []

        def wait(self, timeout: float | None = None) -> int:
            return 0

    monkeypatch.setattr("backup.restic.subprocess.Popen", Process)
    repo = Repository("local", Location(repository="/repo", password="pw"))

    repo.backup_paths(["/backup-data/srv/data"], [], ["job:x"], helper="abc", env={"DOCKER_HOST": "tcp://proxy:2375"})

    [(argv, env)] = started
    assert argv[: len(helper_argv("abc", forward_env=True))] == list(helper_argv("abc", forward_env=True))
    assert argv[len(helper_argv("abc", forward_env=True)) :][:2] == ["restic", "backup"]
    # Relative to the data folder, so the snapshot holds the paths of the container
    assert argv[-2:] == ["--", "srv/data"]
    assert env["RESTIC_PASSWORD"] == "pw"
    assert env["DOCKER_HOST"] == "tcp://proxy:2375"
    # The credentials are in the environment of the process, never in the command line
    assert "pw" not in " ".join(argv)


def test_a_backup_without_a_helper_runs_restic_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    from backup.config.model import Location

    started: list[list[str]] = []

    class Process:
        def __init__(self, argv: list[str], **_: object) -> None:
            started.append(argv)
            self.stdout: list[str] = []
            self.stderr: list[str] = []

        def wait(self, timeout: float | None = None) -> int:
            return 0

    monkeypatch.setattr("backup.restic.subprocess.Popen", Process)

    Repository("local", Location(repository="/repo", password="pw")).backup_paths(["/data"], [], [])

    assert started[0][0] == "restic"


def test_a_restore_plan_survives_the_trip_into_the_helper() -> None:
    snapshot = SnapshotInfo("a" * 64, datetime(2026, 11, 30, tzinfo=UTC), ("job:shop",), ("/var/www/up",), 1, "local")
    items = (
        RestoreItem("/var/www/up", "/var/www/up", ("/",), "/var/www/up", None, False),
        RestoreItem("/data", "/data", ("/db.sqlite3", "/other"), "/data", None, True),
    )
    plan = RestorePlan(snapshot, items, True, "20261130-040000", False)

    again = plan_from_json(plan_to_json(plan))

    assert again.snapshot.id == snapshot.id
    assert (again.stamp, again.keep, again.in_place) == ("20261130-040000", False, True)
    assert again.items == items


def test_the_plan_for_the_helper_holds_no_secrets() -> None:
    snapshot = SnapshotInfo("a" * 64, datetime(2026, 11, 30, tzinfo=UTC), (), (), None, "local")
    plan = RestorePlan(snapshot, (RestoreItem("/d", "/d", ("/",), "/d"),), True, "s")

    assert set(json.loads(plan_to_json(plan))) == {"snapshot", "tags", "stamp", "keep", "items"}
