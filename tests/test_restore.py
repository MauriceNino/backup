import os
import shutil
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from backup.mounts import Source
from backup.restore.plan import RestoreError, RestorePlan, escape_glob, not_writable, plan_restore, select_parts
from backup.restore.run import describe_plan, existing, restore_to_directory
from backup.restore.swap import restore_in_place
from backup.snapshots import SnapshotInfo, source_tag
from backup.targets import Mount

SOURCES = [("/var/www/uploads", "/sources/uploads"), ("/etc/app", "/sources/config")]
SNAPSHOT = SnapshotInfo(
    "a" * 64,
    datetime(2026, 11, 30, 4, 0, tzinfo=UTC),
    ("job:shop", *(source_tag(local, target) for target, local in SOURCES)),
    ("/sources/uploads", "/sources/config"),
    1,
    "local",
)


def dirs(_folder: str) -> str:
    return "dir"


class TestSelectParts:
    def test_everything(self) -> None:
        assert select_parts(SOURCES, []) == {"/var/www/uploads": ["/"], "/etc/app": ["/"]}

    def test_paths_inside_and_above(self) -> None:
        assert select_parts(SOURCES, ["/var/www/uploads/img/", "/var/www/uploads/a.txt", "/etc"]) == {
            "/var/www/uploads": ["/a.txt", "/img"],
            "/etc/app": ["/"],
        }

    def test_the_whole_source_wins_over_parts(self) -> None:
        assert select_parts(SOURCES, ["/var/www/uploads/a", "/var/www/uploads"]) == {"/var/www/uploads": ["/"]}

    def test_not_in_the_snapshot(self) -> None:
        with pytest.raises(
            RestoreError, match="/etc/other isn't part of this snapshot, which has: /var/www/uploads, /etc/app"
        ):
            select_parts(SOURCES, ["/etc/other"])
        with pytest.raises(RestoreError, match="isn't an absolute path"):
            select_parts(SOURCES, ["uploads"])

    def test_a_sibling_with_the_same_prefix_is_not_inside(self) -> None:
        with pytest.raises(RestoreError, match="isn't part of"):
            select_parts(SOURCES, ["/var/www/uploads-old/x"])


def test_escape_glob() -> None:
    assert escape_glob("/a[1]/b*?\\c") == "/a\\[1\\]/b\\*\\?\\\\c"


class TestPlanToDirectory:
    def test_paths_of_the_container_below_the_directory(self) -> None:
        plan = plan_restore(SNAPSHOT, [], stamp="s", node_type=dirs, directory="/restore")

        assert [(i.target_path, i.folder, i.destination, i.whole) for i in plan.items] == [
            ("/var/www/uploads", "/sources/uploads", "/restore/var/www/uploads", True),
            ("/etc/app", "/sources/config", "/restore/etc/app", True),
        ]
        assert not plan.in_place

    def test_a_part_is_an_include_relative_to_the_folder(self) -> None:
        [item] = plan_restore(SNAPSHOT, ["/var/www/uploads/img [1]"], stamp="s", node_type=dirs, directory="/r").items

        assert item.parts == ("/img [1]",)
        assert item.includes == ("/img \\[1\\]",)
        assert item.destination == "/r/var/www/uploads"

    def test_a_single_file_source_is_restored_from_its_folder(self) -> None:
        snapshot = SnapshotInfo(
            "b" * 64,
            SNAPSHOT.time,
            ("job:x", source_tag("/sources/conf.json", "/app/conf.json")),
            ("/sources/conf.json",),
            1,
            "l",
        )

        [item] = plan_restore(snapshot, [], stamp="s", node_type=lambda _f: "file", directory="/r").items

        assert (item.target_path, item.folder, item.parts, item.destination) == (
            "/app",
            "/sources",
            ("/conf.json",),
            "/r/app",
        )
        assert item.shown("/conf.json") == "/app/conf.json"

    def test_a_source_that_is_not_in_the_snapshot(self) -> None:
        with pytest.raises(RestoreError, match=r"/sources/uploads isn't in snapshot aaaaaaaa"):
            plan_restore(SNAPSHOT, [], stamp="s", node_type=lambda _f: None, directory="/r")

    def test_either_a_directory_or_in_place(self) -> None:
        with pytest.raises(ValueError, match="either"):
            plan_restore(SNAPSHOT, [], stamp="s", node_type=dirs)

    def test_snapshots_without_our_tags(self) -> None:
        foreign = SnapshotInfo("c" * 64, SNAPSHOT.time, ("job:x",), ("/data",), 1, "l")

        [item] = plan_restore(foreign, [], stamp="s", node_type=dirs, directory="/r").items

        assert (item.target_path, item.folder, item.destination) == ("/data", "/data", "/r/data")


def source(tmp_path: Path, name: str, target: str, *, writable: bool = True) -> Source:
    return Source(
        target, str(tmp_path / name), Mount("volume", f"/sources/{name}", "", f"vol_{name}", not writable), writable
    )


class TestPlanInPlace:
    def test_the_destination_is_where_the_backup_container_sees_the_data_now(self, tmp_path: Path) -> None:
        current = {
            "/var/www/uploads": source(tmp_path, "up", "/var/www/uploads"),
            "/etc/app": source(tmp_path, "cfg", "/etc/app"),
        }

        plan = plan_restore(SNAPSHOT, ["/etc/app"], stamp="s", node_type=dirs, current=current)

        assert plan.in_place
        assert [(i.folder, i.destination) for i in plan.items] == [("/sources/config", str(tmp_path / "cfg"))]

    def test_a_source_that_is_not_mounted_any_more(self, tmp_path: Path) -> None:
        with pytest.raises(RestoreError, match="/etc/app isn't mounted in the container any more"):
            plan_restore(
                SNAPSHOT,
                [],
                stamp="s",
                node_type=dirs,
                current={"/var/www/uploads": source(tmp_path, "up", "/var/www/uploads")},
            )

    def test_read_only_sources_are_reported(self, tmp_path: Path) -> None:
        current = {
            "/var/www/uploads": source(tmp_path, "up", "/var/www/uploads", writable=False),
            "/etc/app": source(tmp_path, "cfg", "/etc/app"),
        }

        plan = plan_restore(SNAPSHOT, [], stamp="s", node_type=dirs, current=current)

        assert [s.local_mount.name for s in not_writable(plan)] == ["vol_up"]

    def test_describe(self, tmp_path: Path) -> None:
        current = {"/var/www/uploads": source(tmp_path, "up", "/var/www/uploads")}
        plan = plan_restore(SNAPSHOT, ["/var/www/uploads/a.txt"], stamp="s", node_type=dirs, current=current)

        text = "\n".join(describe_plan(plan, "shop-web-1", "local", will_stop=True))

        assert "Restoring snapshot aaaaaaaa of shop" in text
        assert f"/var/www/uploads/a.txt  ->  {tmp_path}/up/a.txt" in text
        assert "stop shop-web-1, and start it again" in text
        assert "moved aside" in text
        assert "DELETED" in "\n".join(
            describe_plan(RestorePlan(plan.snapshot, plan.items, True, "s", False), None, "l", False)
        )


class FakeRestic:
    """restic restore of a folder of a snapshot: copies the folder (or the includes) from `repo`."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.calls: list[tuple[str, str, Sequence[str]]] = []
        self.fail = False

    def __call__(self, snapshot: str, folder: str, target: str, includes: Sequence[str]) -> int:
        self.calls.append((folder, target, includes))
        if self.fail:
            raise RuntimeError("boom")
        base = self.repo / folder.lstrip("/")
        count = 0
        for path in sorted(base.rglob("*")):
            relative = "/" + str(path.relative_to(base))
            if includes and not any(
                relative == i or relative.startswith(i + "/") or i.startswith(relative + "/") for i in includes
            ):
                continue
            destination = Path(target) / relative.lstrip("/")
            if path.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, destination)
                count += 1
        return count


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "sources/uploads/img").mkdir(parents=True)
    (root / "sources/uploads/a.txt").write_text("old a")
    (root / "sources/uploads/img/p.png").write_text("old p")
    (root / "sources/config").mkdir(parents=True)
    (root / "sources/config/app.conf").write_text("old conf")
    return root


class TestToDirectory:
    def test_restores_below_the_directory(self, tmp_path: Path, repo: Path) -> None:
        out = tmp_path / "out"
        plan = plan_restore(SNAPSHOT, [], stamp="s", node_type=dirs, directory=str(out))

        files = restore_to_directory(plan, FakeRestic(repo))

        assert files == 3
        assert (out / "var/www/uploads/img/p.png").read_text() == "old p"
        assert (out / "etc/app/app.conf").read_text() == "old conf"

    def test_existing_things_are_found(self, tmp_path: Path, repo: Path) -> None:
        out = tmp_path / "out"
        plan = plan_restore(
            SNAPSHOT, ["/var/www/uploads/a.txt", "/etc/app"], stamp="s", node_type=dirs, directory=str(out)
        )
        assert existing(plan) == []

        (out / "var/www/uploads").mkdir(parents=True)
        (out / "var/www/uploads/a.txt").write_text("x")
        (out / "etc/app").mkdir(parents=True)
        assert existing(plan) == [str(out / "var/www/uploads/a.txt")]

        (out / "etc/app/other").write_text("x")
        assert len(existing(plan)) == 2


class TestInPlace:
    def live(self, tmp_path: Path) -> tuple[Path, Path]:
        uploads, config = tmp_path / "up", tmp_path / "cfg"
        uploads.mkdir()
        config.mkdir()
        (uploads / "a.txt").write_text("new a")
        (uploads / "extra.txt").write_text("only live")
        (uploads / ".hidden").write_text("dot")
        (config / "app.conf").write_text("new conf")
        return uploads, config

    def plan(self, tmp_path: Path, paths: Sequence[str], *, keep: bool = True) -> RestorePlan:
        current = {
            "/var/www/uploads": source(tmp_path, "up", "/var/www/uploads"),
            "/etc/app": source(tmp_path, "cfg", "/etc/app"),
        }
        return plan_restore(SNAPSHOT, paths, stamp="S", node_type=dirs, current=current, keep=keep)

    def test_whole_folder_old_data_moves_into_a_folder_inside_it(self, tmp_path: Path, repo: Path) -> None:
        uploads, config = self.live(tmp_path)

        files = restore_in_place(self.plan(tmp_path, ["/var/www/uploads"]), FakeRestic(repo))

        assert files == 2
        assert sorted(p.name for p in uploads.iterdir()) == [".before-restore-S", "a.txt", "img"]
        assert (uploads / "a.txt").read_text() == "old a"
        kept = uploads / ".before-restore-S"
        assert sorted(p.name for p in kept.iterdir()) == [".hidden", "a.txt", "extra.txt"]
        assert (kept / "a.txt").read_text() == "new a"
        # the other folder is untouched and no staging is left behind
        assert (config / "app.conf").read_text() == "new conf"
        assert not any(p.name.startswith(".restore-") for p in uploads.iterdir())

    def test_no_keep_deletes_the_old_data(self, tmp_path: Path, repo: Path) -> None:
        uploads, _ = self.live(tmp_path)

        restore_in_place(self.plan(tmp_path, ["/var/www/uploads"], keep=False), FakeRestic(repo))

        assert sorted(p.name for p in uploads.iterdir()) == ["a.txt", "img"]

    def test_a_part_replaces_only_that_part_and_keeps_it_next_to_it(self, tmp_path: Path, repo: Path) -> None:
        uploads, _ = self.live(tmp_path)

        restore_in_place(self.plan(tmp_path, ["/var/www/uploads/a.txt", "/var/www/uploads/img"]), FakeRestic(repo))

        assert (uploads / "a.txt").read_text() == "old a"
        assert (uploads / "a.txt.before-restore-S").read_text() == "new a"
        assert (uploads / "img/p.png").read_text() == "old p"
        assert (uploads / "extra.txt").read_text() == "only live"
        assert not (uploads / "img.before-restore-S").exists()

    def test_a_part_that_is_not_there_yet_is_just_restored(self, tmp_path: Path, repo: Path) -> None:
        uploads, _ = self.live(tmp_path)
        (uploads / "a.txt").unlink()

        restore_in_place(self.plan(tmp_path, ["/var/www/uploads/a.txt"]), FakeRestic(repo))

        assert (uploads / "a.txt").read_text() == "old a"
        assert not (uploads / "a.txt.before-restore-S").exists()

    def test_a_failing_restore_leaves_the_data_alone(self, tmp_path: Path, repo: Path) -> None:
        uploads, _ = self.live(tmp_path)
        restic = FakeRestic(repo)
        restic.fail = True

        with pytest.raises(RuntimeError, match="boom"):
            restore_in_place(self.plan(tmp_path, ["/var/www/uploads"]), restic)

        assert sorted(p.name for p in uploads.iterdir()) == [".hidden", "a.txt", "extra.txt"]
        assert (uploads / "a.txt").read_text() == "new a"

    def test_a_part_that_the_snapshot_lacks_is_an_error_and_changes_nothing(self, tmp_path: Path, repo: Path) -> None:
        uploads, _ = self.live(tmp_path)

        with pytest.raises(RestoreError, match="/var/www/uploads/nope isn't in snapshot"):
            restore_in_place(self.plan(tmp_path, ["/var/www/uploads/nope"]), FakeRestic(repo))

        assert (uploads / "a.txt").read_text() == "new a"
        assert os.listdir(uploads).count(".restore-S") == 0


class TestDatabaseFile:
    SQLITE = SnapshotInfo(
        "d" * 64,
        SNAPSHOT.time,
        ("job:vault", "stdin:sqlite", source_tag("/db.sqlite3", "/data/db.sqlite3")),
        ("/db.sqlite3",),
        1,
        "local",
    )

    def test_the_file_goes_back_where_the_database_was(self, tmp_path: Path) -> None:
        plan = plan_restore(
            self.SQLITE, [], stamp="s", node_type=lambda _f: "file", directory=str(tmp_path / "out"), database=True
        )

        [item] = plan.items
        assert (item.target_path, item.folder, item.parts) == ("/data", "/", ("/db.sqlite3",))
        assert item.destination == str(tmp_path / "out/data")

    def test_in_place_the_write_ahead_log_of_the_old_database_goes_aside_too(self, tmp_path: Path) -> None:
        live = tmp_path / "vw"
        live.mkdir()
        for name in ("db.sqlite3", "db.sqlite3-wal", "db.sqlite3-shm", "other.txt"):
            (live / name).write_text(name, encoding="utf-8")
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "db.sqlite3").write_text("restored", encoding="utf-8")
        current = {
            "/data/db.sqlite3": Source(
                "/data/db.sqlite3",
                str(live / "db.sqlite3"),
                Mount("bind", "/sources/vw", "/srv/vw", None, False),
                writable=True,
            )
        }
        plan = plan_restore(self.SQLITE, [], stamp="S", node_type=lambda _f: "file", current=current, database=True)

        restore_in_place(plan, FakeRestic(repo))

        assert sorted(p.name for p in live.iterdir()) == [
            "db.sqlite3",
            "db.sqlite3-shm.before-restore-S",
            "db.sqlite3-wal.before-restore-S",
            "db.sqlite3.before-restore-S",
            "other.txt",
        ]
        assert (live / "db.sqlite3").read_text() == "restored"
        assert (live / "db.sqlite3.before-restore-S").read_text() == "db.sqlite3"
