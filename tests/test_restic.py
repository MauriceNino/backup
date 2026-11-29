import json
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from backup.config.model import Location
from backup.config.types import Retention
from backup.restic import Repository, ResticError, job_tag, restic_env, translate_excludes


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
        out = subprocess.run(  # noqa: S603
            ["restic", "-r", str(tmp_path / "repo"), "--password-file", str(tmp_path / "pw"), "snapshots", "--json"],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(out.stdout)

    def files(self, tmp_path: Path, snapshot: str) -> set[str]:
        out = subprocess.run(  # noqa: S603
            ["restic", "-r", str(tmp_path / "repo"), "--password-file", str(tmp_path / "pw"), "ls", snapshot, "--json"],  # noqa: S607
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
