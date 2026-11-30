import argparse
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest

from backup import cli_data
from backup.cli import build_parser, main
from backup.cli_data import (
    CommandFailedError,
    RestoreArguments,
    _rerun_command,  # pyright: ignore[reportPrivateUsage]
    default_locations,
    human_size,
    job_locations,
    pick_location,
    run_data_command,
)
from backup.config.loader import load_global_config
from backup.config.model import GlobalConfig
from backup.discovery import Discovery
from backup.mounts import Source
from backup.restore import RestorePlan, plan_restore
from backup.snapshots import SnapshotInfo, source_tag
from backup.targets import Mount
from tests.conftest import ConfigFactory

ENV = {
    "BACKUP_SCHEDULE": "@daily",
    "BACKUP_LOCATION_A_REPOSITORY": "/a",
    "BACKUP_LOCATION_A_PASSWORD": "x",
    "BACKUP_LOCATION_B_REPOSITORY": "/b",
    "BACKUP_LOCATION_B_PASSWORD": "x",
}


def test_human_size() -> None:
    assert [human_size(n) for n in (None, 0, 999, 2048, 5 * 1024**2, 3 * 1024**4)] == [
        "-",
        "0 B",
        "999 B",
        "2.0 KiB",
        "5.0 MiB",
        "3.0 TiB",
    ]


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
        single = load_global_config({k: v for k, v in ENV.items() if "_B_" not in k})
        listed = load_global_config({**ENV, "BACKUP_LOCATIONS": "b,a"})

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
            yes=False, dry_run=False, no_keep=False,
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
            yes=True, dry_run=False, no_keep=False,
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
        fake = SimpleNamespace(
            name="shop",
            target=SimpleNamespace(name="shop-app-1", running=True),
            problems=(),
            mounts=SimpleNamespace(sources=(source,)),
            settings=object(),
        )
        monkeypatch.setattr(cli_data, "_own_service", lambda _d: "backups")
        discovery = Discovery(None, [fake])  # pyright: ignore[reportArgumentType]
        monkeypatch.setattr(cli_data, "try_discover", lambda _c, _e: discovery)
        code = TestRunDataCommand().run(
            "restore", load_global_config(ENV), job="shop", snapshot="latest", location="a", path=["/var/www/up"],
            to=None, in_place=True, yes=True, dry_run=dry_run, no_keep=False,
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

