import os
import shutil
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

import pytest

from backup.mounts import Source
from backup.ownership import Ownership
from backup.restore.plan import RestoreError, RestorePlan, escape_glob, not_writable, plan_restore, select_parts
from backup.restore.run import describe_plan, existing, plan_from_json, plan_to_json, restore_to_directory, shown_path
from backup.restore.swap import restore_in_place
from backup.snapshots import SnapshotInfo, owner_tags, source_tag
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

    def test_describe_shows_the_paths_of_the_container_for_a_restore_in_a_helper(self) -> None:
        mount = Mount("volume", "/var/www/uploads", "", "up", False)
        current = {
            "/var/www/uploads": Source("/var/www/uploads", "/backup-data/var/www/uploads", mount, True, in_helper=True)
        }
        plan = plan_restore(SNAPSHOT, ["/var/www/uploads"], stamp="s", node_type=dirs, current=current)

        text = "\n".join(describe_plan(plan, "shop-web-1", "local", will_stop=True))

        assert "/var/www/uploads  ->  /var/www/uploads" in text
        assert "/backup-data" not in text
        assert shown_path(plan.items[0], "/backup-data/etc/c.yml.before-restore-s") == "/etc/c.yml.before-restore-s"


class FakeRestic:
    """restic restore of a folder of a snapshot: copies the folder (or the includes) from `repo`."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.calls: list[tuple[str, str, Sequence[str]]] = []
        self.fail = False

    def __call__(
        self, snapshot: str, folder: str, target: str, includes: Sequence[str], excludes: Sequence[str]
    ) -> int:
        assert not (includes and excludes), "restic can't combine them"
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
            if any(relative == e or relative.startswith(e + "/") for e in excludes):
                continue
            destination = Path(target) / relative.lstrip("/")
            if path.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
                shutil.copymode(path, destination)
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


def mounted_at(path: str, *, read_only: bool = False) -> Mount:
    return Mount("volume", path, "", path.replace("/", "_"), read_only)


def snapshot_of(*sources: tuple[str, str]) -> SnapshotInfo:
    """A snapshot of sources given as (path in the container, folder in the snapshot)."""
    tags = ("job:shop", *(source_tag(local, target) for target, local in sources))
    return SnapshotInfo("a" * 64, SNAPSHOT.time, tags, tuple(local for _, local in sources), 1, "local")


class TestNestedMounts:
    """`/app` with `/app/var/uploads` mounted inside it. The snapshot of the outer one has the inner data too."""

    APP = snapshot_of(("/app", "/s/app"), ("/app/var/uploads", "/s/up"))
    MOUNTS = (mounted_at("/app"), mounted_at("/app/var/uploads"))

    def setup(self, tmp_path: Path) -> tuple[Path, Path, Path]:
        repo = tmp_path / "repo"
        live = tmp_path / "live"
        for root, age in ((repo / "s/app", "old"), (live / "app", "new")):
            (root / "var/uploads").mkdir(parents=True)
            (root / "code").write_text(age)
            (root / "var/log").write_text(age)
            (root / "var/uploads/u").write_text(f"{age} shadow")
        for root, age in ((repo / "s/up", "old"), (live / "up", "new")):
            root.mkdir(parents=True)
            (root / "u").write_text(age)
        return repo, live / "app", live / "up"

    def plan(
        self,
        app: Path,
        up: Path,
        paths: Sequence[str] = (),
        *,
        keep: bool = True,
        own_source: bool = True,
    ) -> RestorePlan:
        current = {
            "/app": source(app.parent, "app", "/app"),
            "/app/var/uploads": source(up.parent, "up", "/app/var/uploads"),
        }
        snapshot = self.APP
        if not own_source:
            snapshot = snapshot_of(("/app", "/s/app"))
        plan = plan_restore(snapshot, paths, stamp="S", node_type=dirs, current=current, keep=keep, mounts=self.MOUNTS)
        # As it goes to a helper container
        return plan_from_json(plan_to_json(plan))

    @staticmethod
    def tree(root: Path) -> dict[str, str]:
        return {str(p.relative_to(root)): p.read_text() for p in sorted(root.rglob("*")) if p.is_file()}

    @pytest.fixture(autouse=True)
    def mount_point(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Like the kernel: neither the mount point nor a folder above it may be moved or deleted."""
        busy = str(tmp_path / "live/app/var/uploads")

        def guard(real: Callable[..., None]) -> Callable[..., None]:
            def call(path: str | Path, *args: str, **kwargs: bool) -> None:
                path = str(path)
                if busy == path or busy.startswith(f"{path}/") or path.startswith(f"{busy}/"):
                    raise OSError(16, "Resource busy", path)
                real(path, *args, **kwargs)

            return call

        monkeypatch.setattr(os, "rename", guard(os.rename))
        monkeypatch.setattr(shutil, "rmtree", guard(shutil.rmtree))

    def test_each_mount_gets_its_own_data_and_keeps_its_own_old_data(self, tmp_path: Path) -> None:
        repo, app, up = self.setup(tmp_path)

        restore_in_place(self.plan(app, up), FakeRestic(repo))

        assert self.tree(app) == {
            ".before-restore-S/code": "new",
            ".before-restore-S/var/log": "new",
            "code": "old",
            "var/log": "old",
            "var/uploads/u": "new shadow",
        }
        assert self.tree(up) == {".before-restore-S/u": "new", "u": "old"}

    @pytest.mark.parametrize("paths", [[], ["/app/var", "/app/code"]])
    def test_the_data_of_the_inner_mount_never_lands_on_the_outer_disk(self, tmp_path: Path, paths: list[str]) -> None:
        repo, app, up = self.setup(tmp_path)
        restic = FakeRestic(repo)
        staged: list[Path] = []

        def restore(snapshot: str, folder: str, target: str, includes: Sequence[str], excludes: Sequence[str]) -> int:
            count = restic(snapshot, folder, target, includes, excludes)
            if Path(target).is_relative_to(app):
                staged.extend(path for path in Path(target).rglob("*") if path.is_file())
            return count

        restore_in_place(self.plan(app, up, paths), restore)

        assert staged
        assert not [path for path in staged if "uploads" in path.parts]

    def test_no_keep(self, tmp_path: Path) -> None:
        repo, app, up = self.setup(tmp_path)

        restore_in_place(self.plan(app, up, keep=False), FakeRestic(repo))

        assert self.tree(app) == {"code": "old", "var/log": "old", "var/uploads/u": "new shadow"}
        assert self.tree(up) == {"u": "old"}

    def test_a_folder_that_holds_a_mount(self, tmp_path: Path) -> None:
        repo, app, up = self.setup(tmp_path)

        restore_in_place(self.plan(app, up, ["/app/var", "/app/code"]), FakeRestic(repo))

        assert self.tree(app) == {
            "code": "old",
            "code.before-restore-S": "new",
            "var.before-restore-S/log": "new",
            "var/log": "old",
            "var/uploads/u": "new shadow",
        }
        assert self.tree(up) == {".before-restore-S/u": "new", "u": "old"}

    def test_a_path_in_the_inner_mount_leaves_the_outer_one_alone(self, tmp_path: Path) -> None:
        _, app, up = self.setup(tmp_path)

        plan = self.plan(app, up, ["/app/var/uploads/u"])

        assert [(i.target_path, i.parts) for i in plan.items] == [("/app/var/uploads", ("/u",))]

    def test_a_mount_that_is_not_backed_up_on_its_own_is_left(self, tmp_path: Path) -> None:
        repo, app, up = self.setup(tmp_path)
        plan = plan_restore(
            snapshot_of(("/app", "/s/app")),
            [],
            stamp="S",
            node_type=dirs,
            current={"/app": source(app.parent, "app", "/app")},
            mounts=self.MOUNTS,
        )

        assert plan.left == (("/app/var/uploads", "it isn't backed up on its own"),)
        assert "/app/var/uploads is left as it is" in "\n".join(describe_plan(plan, None, "l", False))
        restore_in_place(plan, FakeRestic(repo))
        assert self.tree(up) == {"u": "new"}
        with pytest.raises(RestoreError, match="--to"):
            self.plan(app, up, ["/app/var/uploads"], own_source=False)

    def test_a_file_where_the_way_to_the_mount_is_changes_nothing(self, tmp_path: Path) -> None:
        repo, app, up = self.setup(tmp_path)
        shutil.rmtree(repo / "s/app/var")
        (repo / "s/app/var").write_text("file")
        before = self.tree(app)

        with pytest.raises(RestoreError, match="is a mount"):
            restore_in_place(self.plan(app, up, ["/app"]), FakeRestic(repo))

        assert self.tree(app) == before

    def test_with_a_helper_a_mount_that_is_not_backed_up_on_its_own_gets_its_data(self, tmp_path: Path) -> None:
        repo, app, _ = self.setup(tmp_path)
        inner = app / "var/uploads"
        (repo / "s/app/var/uploads/u").write_text("old inner")

        def plan(paths: Sequence[str], *, content: bool = True, read_only: bool = False) -> RestorePlan:
            return plan_restore(
                snapshot_of(("/app", "/s/app")),
                paths,
                stamp="S",
                node_type=dirs,
                current={"/app": source(app.parent, "app", "/app")},
                mounts=(mounted_at("/app"), mounted_at("/app/var/uploads", read_only=read_only)),
                helper=True,
                has_content=lambda _folder: content,
            )

        whole = plan([])
        assert whole.left == ()
        assert [(i.target_path, i.folder, i.destination) for i in whole.items] == [
            ("/app", "/s/app", str(app)),
            ("/app/var/uploads", "/s/app/var/uploads", "/backup-data/app/var/uploads"),
        ]
        assert [(i.target_path, i.parts) for i in plan(["/app/var/uploads/u"]).items] == [("/app/var/uploads", ("/u",))]
        assert plan([], content=False).left == (("/app/var/uploads", "the snapshot has nothing of it"),)
        assert plan([], read_only=True).left == (("/app/var/uploads", "it is read-only"),)
        assert inner.is_dir()


class TestMountedFiles:
    def plan(self, tmp_path: Path, *, keep: bool = True, nested: bool = False, read_only: bool = False) -> RestorePlan:
        target = "/app/c.yml" if nested else "/etc/c.yml"
        current = {
            target: Source(
                target,
                str(tmp_path / "live/c.yml"),
                mounted_at(target),
                writable=not read_only,
                target_read_only=read_only,
            )
        }
        sources = [(target, "/s/c.yml")]
        mounts = [mounted_at(target, read_only=read_only)]
        if nested:
            current["/app"] = source(tmp_path, "live", "/app")
            sources.append(("/app", "/s/app"))
            mounts.append(mounted_at("/app"))
        plan = plan_restore(
            snapshot_of(*sources),
            [target],
            stamp="S",
            node_type=lambda folder: "file" if folder.endswith(".yml") else "dir",
            current=current,
            keep=keep,
            mounts=mounts,
            spare=str(tmp_path / "spare"),
        )
        return plan

    def setup(self, tmp_path: Path) -> tuple[Path, Path]:
        repo, live = tmp_path / "repo", tmp_path / "live/c.yml"
        (repo / "s").mkdir(parents=True)
        (repo / "s/c.yml").write_text("old")
        live.parent.mkdir()
        live.write_text("new and longer")
        return repo, live

    @pytest.mark.parametrize("keep", [True, False])
    def test_the_content_is_written_into_the_same_file(self, tmp_path: Path, keep: bool) -> None:
        repo, live = self.setup(tmp_path)
        inode = live.stat().st_ino

        plan = self.plan(tmp_path, keep=keep)
        assert ".before-restore-S next to" not in "\n".join(describe_plan(plan, None, "l", False))
        restore_in_place(plan_from_json(plan_to_json(plan)), FakeRestic(repo))

        assert (live.read_text(), live.stat().st_ino) == ("old", inode)
        saved = tmp_path / "spare/etc/c.yml"
        assert (saved.read_text() if keep else saved.exists()) == ("new and longer" if keep else False)
        assert [p.name for p in live.parent.iterdir()] == ["c.yml"]

    def test_the_old_content_of_a_nested_file_stays_in_the_mount_around_it(self, tmp_path: Path) -> None:
        plan = self.plan(tmp_path, nested=True)

        assert [i.kept for i in plan.items] == [f"{tmp_path}/live/c.yml.before-restore-S"]
        assert "is a mounted file and is overwritten" in "\n".join(describe_plan(plan, None, "l", False))

    def test_a_read_only_nested_file_is_left(self, tmp_path: Path) -> None:
        with pytest.raises(RestoreError, match="it is a read-only file"):
            self.plan(tmp_path, nested=True, read_only=True)

    def test_a_failed_write_puts_the_old_content_back(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo, live = self.setup(tmp_path)
        real = shutil.copyfileobj

        def full_disk(reader: BinaryIO, writer: BinaryIO) -> None:
            if Path(str(reader.name)).parent.name.startswith("restore-"):
                writer.write(b"o")
                raise OSError(28, "No space left on device")
            real(reader, writer)

        monkeypatch.setattr(shutil, "copyfileobj", full_disk)

        with pytest.raises(RestoreError, match="it has its old content again"):
            restore_in_place(self.plan(tmp_path), FakeRestic(repo))

        assert live.read_text() == "new and longer"


class TestOwners:
    """The numbers are made up, `chown` only writes down what it is told."""

    @pytest.fixture(autouse=True)
    def owned(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
        owned: dict[str, int] = {}

        def chown(path: str, uid: int, _gid: int) -> None:
            owned[str(Path(path).relative_to(tmp_path))] = uid

        monkeypatch.setattr(os, "chown", chown)
        return owned

    @staticmethod
    def owners(folders: Sequence[str]) -> dict[str, Ownership]:
        known = {"/s/app": Ownership(1, 9, 0o751), "/s/app/var": Ownership(2, 9, 0o752)}
        return {folder: known[folder] for folder in folders if folder in known}

    def restore(self, tmp_path: Path, paths: Sequence[str], mounts: Sequence[Mount] = ()) -> dict[str, int]:
        """Returns the modes of the folders. The ones in the snapshot say which folder they are of."""
        repo, live = tmp_path / "repo", tmp_path / "live"
        (repo / "s/app/var/log").mkdir(parents=True)
        (repo / "s/app/var/log/l").write_text("old")
        (repo / "s/app/var").chmod(0o752)
        (repo / "s/app/var/log").chmod(0o753)
        plan = plan_restore(
            snapshot_of(("/app", "/s/app")),
            paths,
            stamp="S",
            node_type=dirs,
            current={"/app": source(tmp_path, "live", "/app")},
            mounts=mounts,
            owners=self.owners,
        )
        restore_in_place(plan_from_json(plan_to_json(plan)), FakeRestic(repo))
        found = [live, *(path for path in live.rglob("*") if path.is_dir() and "before" not in str(path))]
        return {str(path.relative_to(tmp_path)): path.stat().st_mode & 0o777 for path in found}

    def test_the_folder_itself(self, tmp_path: Path, owned: dict[str, int]) -> None:
        (tmp_path / "live").mkdir()

        modes = self.restore(tmp_path, [])

        assert modes == {"live": 0o751, "live/var": 0o752, "live/var/log": 0o753}
        assert owned == {"live": 1}

    @pytest.mark.parametrize("paths", [[], ["/app/var"]])
    def test_folders_that_lead_to_a_mount(self, tmp_path: Path, owned: dict[str, int], paths: list[str]) -> None:
        (tmp_path / "live/var/uploads").mkdir(parents=True)
        for folder in ("live", "live/var", "live/var/uploads"):
            (tmp_path / folder).chmod(0o700)

        modes = self.restore(tmp_path, paths, [mounted_at("/app"), mounted_at("/app/var/uploads")])

        # The mount in it isn't part of this, and neither is the folder around a path
        assert modes == {
            "live": 0o700 if paths else 0o751,
            "live/var": 0o752,
            "live/var/log": 0o753,
            "live/var/uploads": 0o700,
        }
        assert set(owned) == ({"live/var"} if paths else {"live", "live/var"})

    def test_a_folder_to_a_mount_that_the_snapshot_lacks_stays_as_it_is(self, tmp_path: Path) -> None:
        (tmp_path / "live/later/mount").mkdir(parents=True)
        (tmp_path / "live/later").chmod(0o700)

        modes = self.restore(tmp_path, [], [mounted_at("/app"), mounted_at("/app/later/mount")])

        assert modes["live/later"] == 0o700

    def test_a_path_changes_only_the_folders_that_are_made_for_it(self, tmp_path: Path, owned: dict[str, int]) -> None:
        (tmp_path / "live/var").mkdir(parents=True)
        for folder in ("live", "live/var"):
            (tmp_path / folder).chmod(0o700)

        modes = self.restore(tmp_path, ["/app/var/log/l"])

        assert modes == {"live": 0o700, "live/var": 0o700, "live/var/log": 0o753}
        assert set(owned) == {"live/var/log"}

    @pytest.mark.parametrize("recorded", [True, False])
    @pytest.mark.parametrize("there", ["database", "other", "nothing"])
    def test_a_database(self, tmp_path: Path, owned: dict[str, int], recorded: bool, there: str) -> None:
        live, repo, me = tmp_path / "live", tmp_path / "repo", os.getuid()
        live.mkdir()
        repo.mkdir()
        (repo / "app.db").write_text("old")
        if there != "nothing":
            (live / ("app.db" if there == "database" else "other")).write_text("new")
            (live / ("app.db" if there == "database" else "other")).chmod(0o640)
        tags = owner_tags(Ownership(5, 9, 0o600), Ownership(6, 9, 0o700)) if recorded else ()
        snapshot = SnapshotInfo(
            "d" * 64, SNAPSHOT.time, (*tags, source_tag("/app.db", "/data/app.db")), ("/app.db",), 1, "local"
        )
        plan = plan_restore(
            snapshot,
            [],
            stamp="S",
            node_type=lambda _f: "file",
            current={"/data/app.db": source(live, "app.db", "/data/app.db")},
            database=True,
        )

        restore_in_place(plan_from_json(plan_to_json(plan)), FakeRestic(repo))

        new = "live/.restore-S/app.db"
        if there == "database":
            assert owned == {new: me}
            assert (live / "app.db").stat().st_mode & 0o777 == 0o640
        elif recorded:
            assert owned == ({new: 5, "live": 6} if there == "nothing" else {new: 5})
            assert (live / "app.db").stat().st_mode & 0o777 == 0o600
        else:
            assert owned == {new: me}
