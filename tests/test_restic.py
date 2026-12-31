import json
import shutil
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from backup.config.model import Location
from backup.config.types import Retention
from backup.ownership import Ownership
from backup.restic import (
    Repository,
    ResticError,
    _Completed,  # pyright: ignore[reportPrivateUsage]
    copy_conflicts,
    job_tag,
    restic_env,
    source_env,
    stream_file,
    translate_excludes,
)
from backup.snapshots import SnapshotInfo, source_tag, stdin_tag

NOW = datetime(2026, 11, 30, tzinfo=UTC)


class TestTranslateExcludes:
    def test_patterns_without_a_slash_stay(self) -> None:
        assert translate_excludes(["*.jar", "cache", "logs/", "!keep.jar"], ["/sources/a"]) == [
            "*.jar",
            "cache",
            "logs/",
            "!keep.jar",
        ]

    def test_patterns_with_a_slash_are_anchored_at_every_root_in_order(self) -> None:
        result = translate_excludes(["*.jar", "!plugins/*.jar", "/world/region"], ["/sources/a", "/sources/b/"])

        assert result == [
            "*.jar",
            "!/sources/a/plugins/*.jar",
            "!/sources/b/plugins/*.jar",
            "/sources/a/world/region",
            "/sources/b/world/region",
        ]

    def test_patterns_without_a_slash_stay_inside_the_data_folder_of_a_helper(self) -> None:
        assert translate_excludes(["backup*", "!keep", "logs/", "a/b"], ["/backup-data/srv"], "/backup-data") == [
            "/backup-data/**/backup*",
            "!/backup-data/**/keep",
            "/backup-data/**/logs/",
            "/backup-data/srv/a/b",
        ]

    def test_glob_characters_in_the_root_are_escaped(self) -> None:
        assert translate_excludes(["a/b"], ["/sources/we[ir]d"]) == ["/sources/we\\[ir\\]d/a/b"]


class TestEnv:
    def location(self, **kwargs: object) -> Location:
        return Location.model_validate({"repository": "s3:https://x/b", **kwargs})

    def test_only_what_restic_needs(self) -> None:
        env = restic_env(
            self.location(password_file="/pw", env={"AWS_ACCESS_KEY_ID": "k"}),
            {"PATH": "/bin", "BACKUP_LOCATION_S3_PASSWORD": "leak", "DOCKER_HOST": "tcp://x", "HOME": "/root"},
        )

        assert env == {
            "PATH": "/bin",
            "HOME": "/root",
            "AWS_ACCESS_KEY_ID": "k",
            "RESTIC_REPOSITORY": "s3:https://x/b",
            "RESTIC_PASSWORD_FILE": "/pw",
        }

    def test_password(self) -> None:
        assert restic_env(self.location(password="pw"), {})["RESTIC_PASSWORD"] == "pw"


def test_job_tag() -> None:
    assert job_tag("shop-db") == "job:shop-db"


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("restic") is None, reason="restic isn't installed")
class TestWithRestic:
    @pytest.fixture
    def repo(self, tmp_path: Path) -> Repository:
        (tmp_path / "pw").write_text("secret\n", encoding="utf-8")
        location = Location(repository=str(tmp_path / "repo"), password_file=str(tmp_path / "pw"))
        return Repository("local", location, threading.Event())

    def snapshots(self, tmp_path: Path) -> list[dict[str, object]]:
        out = subprocess.run(
            ["restic", "-r", str(tmp_path / "repo"), "--password-file", str(tmp_path / "pw"), "snapshots", "--json"],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(out.stdout)

    def files(self, tmp_path: Path, snapshot: str) -> set[str]:
        out = subprocess.run(
            ["restic", "-r", str(tmp_path / "repo"), "--password-file", str(tmp_path / "pw"), "ls", snapshot, "--json"],
            capture_output=True,
            text=True,
            check=True,
        )
        return {json.loads(line)["path"] for line in out.stdout.splitlines() if '"path"' in line}

    def test_init_backup_excludes_and_forget(self, repo: Repository, tmp_path: Path) -> None:
        root = tmp_path / "src"
        for name in (
            "server.jar",
            "plugins/luck.jar",
            "plugins/conf.yml",
            "other/plugins/o.jar",
            "cache/c.bin",
            "world/level",
        ):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text("x", encoding="utf-8")

        repo.ensure()
        repo.ensure()
        excludes = translate_excludes(["*.jar", "!plugins/*.jar", "cache"], [str(root)])
        first = repo.backup_paths([str(root)], excludes, [job_tag("mc")])
        second = repo.backup_paths([str(root)], excludes, [job_tag("mc")])
        other = repo.backup_paths([str(root / "world")], [], [job_tag("other")])

        assert first.snapshot_id
        assert first.warning is None
        assert second.snapshot_id != first.snapshot_id
        assert self.files(tmp_path, first.snapshot_id) >= {
            f"{root}/plugins/luck.jar",
            f"{root}/plugins/conf.yml",
            f"{root}/world/level",
        }
        kept = self.files(tmp_path, first.snapshot_id)
        assert f"{root}/server.jar" not in kept
        assert f"{root}/other/plugins/o.jar" not in kept
        assert f"{root}/cache" not in kept

        # retention of one job leaves the snapshots of the other alone
        repo.forget("mc", Retention(last=1))
        tags = sorted(str(s["tags"]) for s in self.snapshots(tmp_path))
        assert tags == ["['job:mc']", "['job:other']"]
        assert other.snapshot_id in {s["id"] for s in self.snapshots(tmp_path)}

    def test_wrong_password_is_an_error(self, repo: Repository, tmp_path: Path) -> None:
        repo.ensure()
        (tmp_path / "pw").write_text("other\n", encoding="utf-8")

        with pytest.raises(ResticError, match="can't open the repository of local"):
            repo.ensure()

    def test_unreadable_file_makes_an_incomplete_snapshot(self, repo: Repository, tmp_path: Path) -> None:
        root = tmp_path / "src"
        root.mkdir()
        (root / "ok").write_text("x", encoding="utf-8")
        (root / "secret").write_text("x", encoding="utf-8")
        (root / "secret").chmod(0)
        repo.ensure()

        outcome = repo.backup_paths([str(root)], [], [])

        assert outcome.snapshot_id
        assert outcome.warning is not None
        assert "permission denied" in outcome.warning

    def test_missing_path_fails(self, repo: Repository, tmp_path: Path) -> None:
        repo.ensure()

        with pytest.raises(ResticError, match="restic backup failed"):
            repo.backup_paths([str(tmp_path / "nope")], [], [])


class TestCopy:
    def location(self, repository: str = "s3:https://x/b", **kwargs: object) -> Location:
        return Location.model_validate({"repository": repository, **kwargs})

    def test_source_env(self) -> None:
        env = source_env(
            self.location(password_file="/pw", env={"AWS_ACCESS_KEY_ID": "k", "RESTIC_PASSWORD_COMMAND": "pass x"})
        )

        assert env == {
            "AWS_ACCESS_KEY_ID": "k",
            "RESTIC_FROM_PASSWORD_COMMAND": "pass x",
            "RESTIC_FROM_REPOSITORY": "s3:https://x/b",
            "RESTIC_FROM_PASSWORD_FILE": "/pw",
        }
        assert source_env(self.location(password="pw"))["RESTIC_FROM_PASSWORD"] == "pw"

    def test_conflicts(self) -> None:
        one = self.location(env={"AWS_ACCESS_KEY_ID": "a", "AWS_REGION": "x", "RESTIC_PASSWORD": "p1"})
        other = self.location(env={"AWS_ACCESS_KEY_ID": "b", "AWS_REGION": "x", "RESTIC_PASSWORD": "p2"})

        assert copy_conflicts(one, other) == ["AWS_ACCESS_KEY_ID"]
        assert copy_conflicts(one, self.location()) == []
        assert copy_conflicts(self.location(), self.location(password="x")) == []


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("restic") is None, reason="restic isn't installed")
class TestCopyWithRestic:
    def repo(self, tmp_path: Path, name: str, password: str) -> Repository:
        (tmp_path / f"{name}.pw").write_text(password, encoding="utf-8")
        location = Location(repository=str(tmp_path / name), password_file=str(tmp_path / f"{name}.pw"))
        return Repository(name, location, threading.Event())

    def test_copy_catches_up_and_only_takes_the_job(self, tmp_path: Path) -> None:
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "f").write_text("data", encoding="utf-8")
        primary, secondary = self.repo(tmp_path, "primary", "one"), self.repo(tmp_path, "secondary", "two")
        primary.ensure()
        secondary.ensure(copy_from=primary)
        primary.backup_paths([str(tmp_path / "src")], [], [job_tag("mine")])
        primary.backup_paths([str(tmp_path / "src")], [], [job_tag("mine")])
        primary.backup_paths([str(tmp_path / "src")], [], [job_tag("other")])

        secondary.copy_from(primary, "mine")
        primary.backup_paths([str(tmp_path / "src")], [], [job_tag("mine")])
        secondary.copy_from(primary, "mine")
        secondary.copy_from(primary, "mine")

        out = subprocess.run(
            [
                "restic",
                "-r",
                str(tmp_path / "secondary"),
                "--password-file",
                str(tmp_path / "secondary.pw"),
                "snapshots",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        snapshots = json.loads(out.stdout)
        assert sorted(str(s["tags"]) for s in snapshots) == ["['job:mine']"] * 3
        assert {s["hostname"] for s in snapshots} == {"backup"}

    def test_the_target_gets_the_chunker_parameters(self, tmp_path: Path) -> None:
        primary, secondary = self.repo(tmp_path, "primary", "one"), self.repo(tmp_path, "secondary", "two")
        primary.ensure()
        secondary.ensure(copy_from=primary)

        def polynomial(name: str) -> str:
            out = subprocess.run(
                [
                    "restic",
                    "-r",
                    str(tmp_path / name),
                    "--password-file",
                    str(tmp_path / f"{name}.pw"),
                    "cat",
                    "config",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            return json.loads(out.stdout)["chunker_polynomial"]

        assert polynomial("primary") == polynomial("secondary")

    def test_prune_check_and_exists(self, tmp_path: Path) -> None:
        repo = self.repo(tmp_path, "r", "pw")
        assert not repo.exists()
        repo.ensure()

        assert repo.exists()
        repo.prune()
        repo.check("100%")

    def test_a_missing_source_is_an_error(self, tmp_path: Path) -> None:
        primary, secondary = self.repo(tmp_path, "primary", "one"), self.repo(tmp_path, "secondary", "two")
        secondary.ensure()

        with pytest.raises(ResticError, match="restic copy from primary failed"):
            secondary.copy_from(primary, "mine")


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("restic") is None, reason="restic isn't installed")
class TestReadingWithRestic:
    def test_snapshots_files_restore_diff_and_forget(self, tmp_path: Path) -> None:
        (tmp_path / "pw").write_text("pw", encoding="utf-8")
        repo = Repository("r", Location(repository=str(tmp_path / "repo"), password_file=str(tmp_path / "pw")))
        root = tmp_path / "src" / "up"
        (root / "sub").mkdir(parents=True)
        (root / "a.txt").write_text("a", encoding="utf-8")
        (root / "sub" / "b.txt").write_text("b", encoding="utf-8")
        (tmp_path / "src" / "one.conf").write_text("conf", encoding="utf-8")
        assert repo.snapshots() == []
        repo.ensure()

        def backup(job: str, tags: list[str]) -> str:
            outcome = repo.backup_paths([str(root), str(tmp_path / "src" / "one.conf")], [], [job_tag(job), *tags])
            assert outcome.snapshot_id
            return outcome.snapshot_id

        tag_a = source_tag(str(root), "/var/www/up")
        first = backup("mine", [tag_a])
        (root / "a.txt").write_text("changed", encoding="utf-8")
        (root / "sub" / "b.txt").unlink()
        second = backup("mine", [tag_a, source_tag(str(tmp_path / "src" / "one.conf"), "/etc/one.conf")])
        backup("other", [])

        mine = repo.snapshots("mine")
        assert [s.id for s in mine] == [first, second]
        assert mine[0].sources == (("/var/www/up", str(root)),)
        assert mine[0].size is not None
        assert {s.job for s in repo.snapshots()} == {"mine", "other"}

        assert repo.node_type(first, str(root)) == "dir"
        assert repo.node_type(first, str(tmp_path / "src" / "one.conf")) == "file"
        assert repo.node_type(first, str(tmp_path / "nope")) is None
        folders = [str(root), str(root / "sub")]
        assert repo.owners(first, [*folders, str(tmp_path / "nope")]) == {f: Ownership.of(f) for f in folders}
        assert sorted(n["path"] for n in repo.ls(first, str(root))) == ["/a.txt", "/sub", "/sub/b.txt"]
        assert [n["path"] for n in repo.ls(first, str(root), "/sub")] == ["/sub", "/sub/b.txt"]

        out = tmp_path / "out"
        assert repo.restore(first, str(root), str(out), ["/sub"]) == 2  # the folder and the file
        assert (out / "sub" / "b.txt").read_text(encoding="utf-8") == "b"
        assert not (out / "a.txt").exists()
        assert repo.restore(first, str(tmp_path / "src"), str(tmp_path / "out2"), ["/one.conf"]) == 1

        changes = [m for m in repo.diff(first, second) if m["message_type"] == "change"]
        assert {(m["modifier"], m["path"]) for m in changes} >= {("M", f"{root}/a.txt"), ("-", f"{root}/sub/b.txt")}

        # the tags differ between the two snapshots, retention still sees one group
        repo.forget("mine", Retention(last=1))
        assert [s.id for s in repo.snapshots("mine")] == [second]

    def test_restoring_a_snapshot_that_does_not_exist(self, tmp_path: Path) -> None:
        (tmp_path / "pw").write_text("pw", encoding="utf-8")
        repo = Repository("r", Location(repository=str(tmp_path / "repo"), password_file=str(tmp_path / "pw")))
        repo.ensure()

        with pytest.raises(ResticError, match="restic restore failed"):
            repo.restore("0" * 64, "/x", str(tmp_path / "o"))
        with pytest.raises(ResticError):
            list(repo.ls("0" * 64, "/x"))


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("restic") is None, reason="restic isn't installed")
class TestCommandBackups:
    def repo(self, tmp_path: Path) -> Repository:
        (tmp_path / "pw").write_text("pw", encoding="utf-8")
        location = Location(repository=str(tmp_path / "repo"), password_file=str(tmp_path / "pw"))
        repo = Repository("r", location, threading.Event())
        repo.ensure()
        return repo

    def test_the_output_of_a_command_is_the_backup_and_comes_back_byte_for_byte(self, tmp_path: Path) -> None:
        repo = self.repo(tmp_path)
        script = "import sys; sys.stdout.buffer.write(bytes(range(256)) * 4000)"

        outcome = repo.backup_command(
            ["python3", "-c", script], "/job.sql", [job_tag("db"), stdin_tag("postgres")], {"SOME": "thing"}
        )

        assert outcome.snapshot_id
        [snapshot] = repo.snapshots("db")
        assert snapshot.stdin == "postgres"
        assert snapshot.paths == ("/job.sql",)
        data = b"".join(stream_file(repo.location, snapshot.id, "/job.sql"))
        assert data == bytes(range(256)) * 4000

    def test_a_failing_command_makes_no_snapshot_and_says_why(self, tmp_path: Path) -> None:
        repo = self.repo(tmp_path)
        script = "import sys; sys.stdout.write('partial'); sys.stderr.write('pg_dump: connection refused'); sys.exit(3)"

        with pytest.raises(ResticError) as caught:
            repo.backup_command(["python3", "-c", script], "/job.sql", [job_tag("db")], {})

        assert repo.snapshots("db") == []
        assert "exit status 3" in str(caught.value)

    def test_streaming_a_file_that_is_not_there(self, tmp_path: Path) -> None:
        repo = self.repo(tmp_path)

        with pytest.raises(ResticError, match="restic dump failed"):
            list(stream_file(repo.location, "0" * 64, "/nope"))

    def test_a_job_with_a_dump_and_files_keeps_each_part_and_tags_old_files(self, tmp_path: Path) -> None:
        repo = self.repo(tmp_path)
        data = tmp_path / "data"
        data.mkdir()
        (data / "config").write_text("x", encoding="utf-8")
        dump = ["python3", "-c", "print('dump')"]
        old_files = [repo.backup_paths([str(data)], [], [job_tag("app")]).snapshot_id for _ in range(2)]
        old_dump = repo.backup_command(dump, "/app.sql", [job_tag("app"), stdin_tag("postgres")], {}).snapshot_id
        repo.backup_command(dump, "/app.db", [job_tag("app"), stdin_tag("sqlite")], {})
        repo.backup_paths([str(data)], [], [job_tag("app"), "files"])
        repo.backup_paths([str(data)], [], [job_tag("other")])

        repo.forget("app", Retention(last=1), by_part=True)

        left = repo.snapshots("app")
        assert sorted(s.kind for s in left) == ["files", "sqlite"]
        assert all(s.id not in (*old_files, old_dump) for s in left)
        assert len(repo.snapshots("other")) == 1


def test_forget_by_part_tags_the_old_files_and_groups_every_dump(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = Repository("local", Location(repository="/repo", password="pw"))
    calls: list[tuple[str, ...]] = []
    snapshots = [
        SnapshotInfo("old", NOW, ("job:app", "src:/x=/x"), ("/x",), 1, "local"),
        SnapshotInfo("new", NOW, ("job:app", "files"), ("/x",), 1, "local"),
        SnapshotInfo("pg", NOW, ("job:app", "stdin:postgres"), ("/app.sql",), 1, "local"),
        SnapshotInfo("lite", NOW, ("job:app", "stdin:sqlite"), ("/app.db",), 1, "local"),
    ]
    monkeypatch.setattr(Repository, "snapshots", lambda self, job=None: snapshots)
    monkeypatch.setattr(Repository, "_call", lambda self, *args, **kw: calls.append(args) or _Completed(0))

    repo.forget("app", Retention(last=2), by_part=True)

    assert calls == [
        ("tag", "--add", "files", "--quiet", "old"),
        (
            "forget",
            "--tag",
            "job:app,stdin:postgres",
            "--tag",
            "job:app,stdin:sqlite",
            "--group-by",
            "",
            "--keep-last",
            "2",
            "--quiet",
        ),
        ("forget", "--tag", "job:app,files", "--group-by", "", "--keep-last", "2", "--quiet"),
    ]
