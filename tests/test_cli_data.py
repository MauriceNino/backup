import argparse
import threading
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from backup import cli_data
from backup.cli import build_parser, main
from backup.cli_data import (
    CommandFailedError,
    RestoreArguments,
    _rerun_command,  # pyright: ignore[reportPrivateUsage]
    default_locations,
    job_locations,
    pick_location,
    run_data_command,
)
from backup.config.loader import load_global_config
from backup.config.model import GlobalConfig
from backup.discovery import Discovery
from backup.mounts import Source
from backup.restore.plan import RestorePlan, plan_restore
from backup.snapshots import SnapshotInfo, source_tag
from backup.targets import Mount
from tests.conftest import ConfigFactory

LOCATION_A = "a:\n  repository: /a\n  password: x\n"
LOCATION_B = "b:\n  repository: /b\n  password: x\n"
JOB_DEFAULTS = "defaults:\n  schedule: '@daily'\n"
ENV = {"BACKUP_LOCATIONS": LOCATION_A + LOCATION_B, "BACKUP_JOBS": JOB_DEFAULTS}


class TestLocations:
    def test_requested_location_has_to_exist(self) -> None:
        config = load_global_config(ENV)

        assert pick_location(config, None, "b") == "b"
        with pytest.raises(CommandFailedError, match=r"Unknown location 'nope'. Locations: a, b"):
            pick_location(config, None, "nope")

    def test_no_job_and_several_locations_needs_a_choice(self) -> None:
        config = load_global_config(ENV)

        with pytest.raises(CommandFailedError, match="Name it with --location"):
            pick_location(config, None, None)
        assert default_locations(config) == []

    def test_defaults_and_a_single_location(self) -> None:
        single = load_global_config({**ENV, "BACKUP_LOCATIONS": LOCATION_A})
        listed = load_global_config({**ENV, "BACKUP_JOBS": JOB_DEFAULTS + "  locations: [b, a]\n"})

        assert pick_location(single, None, None) == "a"
        assert pick_location(listed, None, None) == "b"
        assert job_locations(listed, None) == ["b", "a"]


def namespace(**kwargs: object) -> argparse.Namespace:
    return argparse.Namespace(**kwargs)


class TestParser:
    def test_restore_options(self) -> None:
        args = build_parser().parse_args(
            ["restore", "shop", "yesterday 04:00", "--path", "/a", "--path", "/b", "--in-place", "--yes", "--no-keep"]
        )

        assert (args.job, args.snapshot, args.path, args.in_place, args.to) == (
            "shop",
            "yesterday 04:00",
            ["/a", "/b"],
            True,
            None,
        )
        assert args.yes
        assert args.no_keep

    def test_stopping_and_starting_can_be_turned_off(self) -> None:
        args = build_parser().parse_args(["restore", "shop", "--in-place", "--no-stop", "--no-start"])
        default = build_parser().parse_args(["restore", "shop", "--in-place"])

        assert (args.no_stop, args.no_start) == (True, True)
        assert (default.no_stop, default.no_start) == (False, False)

    def test_snapshot_defaults_to_latest(self) -> None:
        assert build_parser().parse_args(["restore", "shop"]).snapshot == "latest"
        assert build_parser().parse_args(["files", "shop"]).snapshot == "latest"

    def test_to_and_in_place_exclude_each_other(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit):
            build_parser().parse_args(["restore", "shop", "--to", "/x", "--in-place"])

        assert "not allowed with" in capsys.readouterr().err

    def test_restic_passthrough(self) -> None:
        args = build_parser().parse_args(["restic", "local", "--", "snapshots", "--compact"])

        assert (args.location, args.args) == ("local", ["snapshots", "--compact"])


SNAPSHOT = SnapshotInfo(
    "a" * 64,
    datetime(2026, 11, 30, 4, 0, tzinfo=UTC),
    ("job:shop", source_tag("/sources/up", "/var/www/up"), source_tag("/sources/data/f.json", "/app/f.json")),
    ("/sources/up", "/sources/data/f.json"),
    1,
    "local",
)


def test_a_job_with_a_stdin_backup_and_files_restores_both_or_one_of_them() -> None:
    def make(id_: str, hour: int, *tags: str) -> SnapshotInfo:
        return SnapshotInfo(id_ * 64, datetime(2026, 11, 30, hour, tzinfo=UTC), ("job:shop", *tags), (), 1, "local")

    dump, files = make("a", 4, "stdin:sqlite"), make("b", 3, "files")
    old_files = make("c", 2)  # from before files snapshots were tagged
    repo = cli_data.Repository("local", load_global_config(ENV).locations["a"].location)
    snapshots = [old_files, files, dump]

    def parts(spec: str, only: str | None = None, given: list[SnapshotInfo] | None = None) -> list[SnapshotInfo]:
        restore_parts = cli_data._restore_parts  # pyright: ignore[reportPrivateUsage]
        return restore_parts(given or snapshots, spec, only, repo, "shop", None)

    # The files first, so a database file restored in place isn't moved aside with the folder around it
    assert parts("latest") == [files, dump]
    assert parts("latest", "files") == [files]
    assert parts("latest", "stdin") == [dump]
    # An id is that snapshot alone
    assert parts("aaaa") == [dump]
    with pytest.raises(CommandFailedError, match="is a sqlite backup, leave out --only-files"):
        parts("aaaa", "files")
    with pytest.raises(CommandFailedError, match="has no stdin backups"):
        parts("latest", "stdin", [files])
    # Browsing and comparing look at the files
    assert cli_data._choose(snapshots, "latest", repo, "shop") == files  # pyright: ignore[reportPrivateUsage]


def test_rerun_command_mounts_the_data_again_somewhere_writable(tmp_path: Path) -> None:
    ro_volume = Mount("volume", "/sources/up", "", "shop_up", True)
    ro_bind = Mount("bind", "/sources/data", "/srv/my data", None, True)
    current = {
        "/var/www/up": Source("/var/www/up", "/sources/up", ro_volume, writable=False),
        "/app/f.json": Source("/app/f.json", "/sources/data/f.json", ro_bind, writable=False),
    }
    plan: RestorePlan = plan_restore(
        SNAPSHOT, [], stamp="s", node_type=lambda f: "file" if f.endswith(".json") else "dir", current=current
    )
    args = RestoreArguments("shop", "latest", "s3", ["/var/www/up"], None, True, False, False, True)

    command = _rerun_command(plan, args)

    assert command == (
        "docker compose run --rm --use-aliases -v shop_up:/writable/up:rw -v '/srv/my data:/writable/data:rw' "
        "backup restore shop latest --in-place --location s3 --path /var/www/up --no-keep"
    )


def test_rerun_command_passes_on_no_stop_and_no_start() -> None:
    volume = Mount("volume", "/sources/up", "", "shop_up", True)
    plan: RestorePlan = plan_restore(
        SNAPSHOT,
        ["/var/www/up"],
        stamp="s",
        node_type=lambda _f: "dir",
        current={"/var/www/up": Source("/var/www/up", "/sources/up", volume, writable=False)},
    )
    args = RestoreArguments("shop", "latest", None, [], None, True, False, False, False, True, True)

    assert _rerun_command(plan, args, "backup").endswith("--in-place --no-stop --no-start")


class TestRunDataCommand:
    def run(self, command: str, config: GlobalConfig, **kwargs: object) -> int:
        args = namespace(**kwargs)
        return run_data_command(command, args, config, {}, threading.Event())

    def test_unknown_location_for_restic_and_missing_arguments(self, capsys: pytest.CaptureFixture[str]) -> None:
        config = load_global_config(ENV)

        assert self.run("restic", config, location="zz", args=["--", "snapshots"]) == 1
        assert "Unknown location 'zz'" in capsys.readouterr().err
        assert self.run("restic", config, location="a", args=["--"]) == 1
        assert "Say what restic should do" in capsys.readouterr().err

    def test_to_and_in_place_together(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(cli_data, "try_discover", lambda _c, _e: Discovery(None, None, "no docker"))
        config = load_global_config(ENV)

        code = self.run(
            "restore", config, job="x", snapshot="latest", location="a", path=[], to="/r", in_place=True,
            yes=False, dry_run=False, no_keep=False, no_stop=False, no_start=False, only_files=False, only_stdin=False,
        )  # fmt: skip

        assert code == 1
        assert "either --to or --in-place" in capsys.readouterr().err

    def test_in_place_without_the_job_says_why(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], make_config: ConfigFactory
    ) -> None:
        monkeypatch.setattr(cli_data, "try_discover", lambda _c, _e: Discovery(None, None, "no docker"))
        monkeypatch.setattr(cli_data.Repository, "snapshots", lambda self, job=None: [SNAPSHOT])  # pyright: ignore[reportUnknownLambdaType]
        config = load_global_config(ENV)

        code = self.run(
            "restore", config, job="shop", snapshot="latest", location="a", path=[], to=None, in_place=True,
            yes=True, dry_run=False, no_keep=False, no_stop=False, no_start=False, only_files=False, only_stdin=False,
        )  # fmt: skip

        assert code == 1
        assert (
            "Can't restore in place: no docker. Restore into a directory with --to instead." in capsys.readouterr().err
        )


def test_cli_wires_the_data_commands(capsys: pytest.CaptureFixture[str]) -> None:
    env: Mapping[str, str] = {**ENV, "BACKUP_CONFIG": "/nonexistent.yml"}

    assert main(["restic", "zz", "--", "snapshots"], {**ENV}) == 1
    assert "Unknown location 'zz'" in capsys.readouterr().err
    assert main(["snapshots"], env) == 1
    assert "The configuration is invalid" in capsys.readouterr().err


def test_rerun_command_uses_the_service_and_keeps_folder_names_apart() -> None:
    first = Mount("volume", "/sources/data", "", "a_data", True)
    second = Mount("bind", "/mnt/other/data", "/srv/data", None, True)
    snapshot = SnapshotInfo(
        "b" * 64,
        datetime(2026, 11, 30, 4, 0, tzinfo=UTC),
        ("job:shop", source_tag("/sources/data", "/a"), source_tag("/mnt/other/data/x", "/b")),
        ("/sources/data", "/mnt/other/data/x"),
        1,
        "local",
    )
    current = {
        "/a": Source("/a", "/sources/data", first, writable=False),
        "/b": Source("/b", "/mnt/other/data/x", second, writable=False),
    }
    plan = plan_restore(snapshot, [], stamp="s", node_type=lambda _f: "dir", current=current)
    args = RestoreArguments("shop", "latest", None, [], None, True, False, False, False)

    command = _rerun_command(plan, args, "backups")

    assert "-v a_data:/writable/data:rw -v /srv/data:/writable/data-2:rw backups restore shop" in command


class TestReadOnlyRestore:
    def restore(
        self, monkeypatch: pytest.MonkeyPatch, source: Source, *, dry_run: bool, capsys: pytest.CaptureFixture[str]
    ) -> tuple[int, str]:
        from types import SimpleNamespace

        monkeypatch.setattr(cli_data.Repository, "snapshots", lambda self, job=None: [SNAPSHOT])  # pyright: ignore[reportUnknownLambdaType]
        monkeypatch.setattr(cli_data.Repository, "node_type", lambda self, snapshot, path: "dir")  # pyright: ignore[reportUnknownLambdaType]
        monkeypatch.setattr(cli_data.Repository, "owners", lambda self, snapshot, folders: {})  # pyright: ignore[reportUnknownLambdaType]
        fake = SimpleNamespace(
            name="shop",
            target=SimpleNamespace(name="shop-app-1", running=True, mounts=()),
            problems=(),
            mounts=SimpleNamespace(sources=(source,), helper=None),
            settings=object(),
        )
        monkeypatch.setattr(cli_data, "_own_service", lambda _d: "backups")
        discovery = Discovery(None, [fake])  # pyright: ignore[reportArgumentType]
        monkeypatch.setattr(cli_data, "try_discover", lambda _c, _e: discovery)
        code = TestRunDataCommand().run(
            "restore", load_global_config(ENV), job="shop", snapshot="latest", location="a", path=["/var/www/up"],
            to=None, in_place=True, yes=True, dry_run=dry_run, no_keep=False, no_stop=False, no_start=False,
            only_files=False, only_stdin=False,
        )  # fmt: skip
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    def test_a_read_only_mount_prints_the_one_off_command_also_for_a_dry_run(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = Source("/var/www/up", "/sources/up", Mount("volume", "/sources/up", "", "shop_up", True), False)

        for dry_run in (False, True):
            code, text = self.restore(monkeypatch, source, dry_run=dry_run, capsys=capsys)

            assert code == 1
            assert "mounts /sources/up read-only" in text
            assert "docker compose run --rm --use-aliases -v shop_up:/writable/up:rw backups restore shop" in text
            assert "Dry run, nothing was changed" not in text

    def test_a_mount_the_container_itself_has_read_only_is_not_worked_around(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        mount = Mount("volume", "/sources/up", "", "shop_up", False)
        source = Source("/var/www/up", "/sources/up", mount, writable=False, target_read_only=True)

        code, text = self.restore(monkeypatch, source, dry_run=False, capsys=capsys)

        assert code == 1
        assert "/var/www/up read-only itself" in text
        assert "docker compose run" not in text


def test_in_place_restores_the_files_and_then_the_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from types import SimpleNamespace

    data = tmp_path / "data"
    data.mkdir()
    (data / "config.yml").write_text("now")
    (data / "app.db").write_text("now")
    (data / "app.db-wal").write_text("now")
    when = datetime(2026, 11, 30, 4, 0, tzinfo=UTC)
    files = SnapshotInfo("b" * 64, when, ("job:shop", "files", source_tag(str(data), "/data")), (str(data),), 1, "a")
    dump = SnapshotInfo(
        "a" * 64, when, ("job:shop", "stdin:sqlite", source_tag("/app.db", "/data/app.db")), ("/app.db",), 1, "a"
    )
    restored: list[str] = []

    def restore(_repo: object, snapshot: str, folder: str, target: str, includes: object, *_: object) -> int:
        del includes
        restored.append(snapshot[0])
        if snapshot == files.id:
            (Path(target) / "config.yml").write_text("then")
        else:
            (Path(target) / "app.db").write_text("then")
        assert folder in (str(data), "/")
        return 1

    monkeypatch.setattr(cli_data.Repository, "snapshots", lambda self, job=None: [files, dump])  # pyright: ignore[reportUnknownLambdaType]
    monkeypatch.setattr(cli_data.Repository, "node_type", lambda self, s, path: "file" if path == "/app.db" else "dir")  # pyright: ignore[reportUnknownLambdaType]
    monkeypatch.setattr(cli_data.Repository, "owners", lambda self, s, folders: {})  # pyright: ignore[reportUnknownLambdaType]
    monkeypatch.setattr(cli_data.Repository, "restore", restore)
    mount = Mount("volume", "/sources/data", "", "shop_data", False)
    fake = SimpleNamespace(
        name="shop",
        target=SimpleNamespace(name="shop-app-1", running=True, mounts=()),
        problems=(),
        mounts=SimpleNamespace(
            sources=(
                Source("/data", str(data), mount, writable=True),
                Source("/data/app.db", str(data / "app.db"), mount, writable=True),
            ),
            helper=None,
        ),
        settings=SimpleNamespace(is_stdin=True, with_files=True),
    )
    discovery = Discovery(None, [fake])  # pyright: ignore[reportArgumentType]
    monkeypatch.setattr(cli_data, "try_discover", lambda _c, _e: discovery)

    code = TestRunDataCommand().run(
        "restore", load_global_config(ENV), job="shop", snapshot="latest", location="a", path=[], to=None,
        in_place=True, yes=True, dry_run=False, no_keep=True, no_stop=True, no_start=False,
        only_files=False, only_stdin=False,
    )  # fmt: skip

    assert code == 0, capsys.readouterr().err
    # The files first: restoring their folder clears it, the database file in it too
    assert restored == ["b", "a"]
    assert sorted(p.name for p in data.iterdir()) == ["app.db", "config.yml"]
    assert (data / "config.yml").read_text() == "then"
    assert (data / "app.db").read_text() == "then"


class TestForgetJob:
    def snapshots(self, job: str, days_ago: int, location: str) -> SnapshotInfo:
        when = datetime.now(UTC) - timedelta(days=days_ago)
        return SnapshotInfo(f"{job}{days_ago}".ljust(8, "0"), when, (f"job:{job}",), ("/s",), 1, location)

    def run(
        self, monkeypatch: pytest.MonkeyPatch, existing: list[str] | None, **kwargs: object
    ) -> tuple[int, list[tuple[str, list[str]]], list[str]]:
        forgotten: list[tuple[str, list[str]]] = []
        pruned: list[str] = []
        data = {
            "a": [self.snapshots("gone", 40, "a"), self.snapshots("gone", 50, "a"), self.snapshots("live", 90, "a")],
            "b": [self.snapshots("gone", 40, "b")],
        }
        monkeypatch.setattr(cli_data.Repository, "snapshots", lambda repo, job=None: data[repo.name])  # pyright: ignore[reportUnknownLambdaType]
        monkeypatch.setattr(
            cli_data.Repository, "forget_snapshots", lambda repo, ids: forgotten.append((repo.name, list(ids)))
        )
        monkeypatch.setattr(cli_data.Repository, "prune", lambda repo: pruned.append(repo.name))
        jobs = None if existing is None else [type("J", (), {"name": name})() for name in existing]
        discovery = Discovery(None, jobs, None if jobs is not None else "no docker")  # pyright: ignore[reportArgumentType]
        monkeypatch.setattr(cli_data, "try_discover", lambda _c, _e: discovery)
        options: dict[str, object] = dict(jobs=[], unseen_for=None, location=None, prune=False, force=False,
                                          dry_run=False, yes=True)  # fmt: skip
        code = run_data_command(
            "forget-job", namespace(**{**options, **kwargs}), load_global_config(ENV), {}, threading.Event()
        )
        return code, forgotten, pruned

    def test_named_job_is_forgotten_everywhere(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, forgotten, pruned = self.run(monkeypatch, ["live"], jobs=["gone"])

        assert code == 0
        assert [(name, len(ids)) for name, ids in forgotten] == [("a", 2), ("b", 1)]
        assert pruned == []
        assert "Forgot 2 snapshots of gone in a" in capsys.readouterr().out

    def test_unseen_for_leaves_existing_and_recent_jobs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        code, forgotten, _ = self.run(monkeypatch, ["live"], unseen_for=45)

        assert code == 0
        # `gone` has a snapshot from 40 days ago, so it isn't 45 days gone yet
        assert forgotten == []

        code, forgotten, _ = self.run(monkeypatch, ["live"], unseen_for=30)

        assert [name for name, _ in forgotten] == ["a", "b"]

    def test_dry_run_and_location_and_prune(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, forgotten, _ = self.run(monkeypatch, [], jobs=["gone"], dry_run=True)

        assert (code, forgotten) == (0, [])
        assert "Dry run" in capsys.readouterr().out

        code, forgotten, pruned = self.run(monkeypatch, [], jobs=["gone"], location="b", prune=True)

        assert [name for name, _ in forgotten] == ["b"]
        assert pruned == ["b"]

    def test_existing_job_is_refused_and_unknown_location_too(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, forgotten, _ = self.run(monkeypatch, ["live"], jobs=["live"])

        assert (code, forgotten) == (1, [])
        assert "still exists" in capsys.readouterr().err
        code, _, _ = self.run(monkeypatch, [], jobs=["gone"], location="zz")
        assert code == 1
        assert "Unknown location 'zz'" in capsys.readouterr().err

    def test_without_docker_only_named_jobs(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert self.run(monkeypatch, None, unseen_for=30)[0] == 1
        assert "Docker" in capsys.readouterr().err
        code, forgotten, _ = self.run(monkeypatch, None, jobs=["gone"])
        assert code == 0
        assert len(forgotten) == 2
        assert "wasn't checked" in capsys.readouterr().out

    def test_parser(self) -> None:
        args = build_parser().parse_args(["forget-job", "a", "b", "--unseen-for", "30", "--prune"])

        assert (args.jobs, args.unseen_for, args.prune) == (["a", "b"], 30, True)
