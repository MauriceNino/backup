from datetime import datetime
from pathlib import Path

import pytest

from backup.config.loader import load_global_config
from backup.jobs import build_jobs
from backup.render import mask_repository, mask_url, render_config, render_global, render_jobs
from backup.targets import Mount, Target
from tests.conftest import ConfigFactory


@pytest.mark.parametrize(
    ("raw", "masked"),
    [
        ("rest:https://user:secret@host:8000/repo", "rest:https://user:****@host:8000/repo"),
        ("s3:https://s3.example.com/bucket", "s3:https://s3.example.com/bucket"),
        ("/repos/local", "/repos/local"),
        ("sftp:user@host:/srv/restic", "sftp:user@host:/srv/restic"),
    ],
)
def test_mask_repository(raw: str, masked: str) -> None:
    assert mask_repository(raw) == masked


def test_mask_url() -> None:
    assert mask_url("discord://token@channel") == "discord://****"
    assert mask_url("https://hc-ping.com/uuid") == "https://****"
    assert mask_url("nonsense") == "****"


def _jobs(config_factory: ConfigFactory) -> tuple[str, str]:
    config = config_factory(
        env={
            "BACKUP_LOCATIONS": "s3:\n  env:\n    AWS_SECRET_ACCESS_KEY: topsecret\n",
            "BACKUP_NOTIFICATIONS": "urls: discord://tok3n@chan\n",
            "BACKUP_JOBS": "defaults:\n  ping: https://hc-ping.com/uuid-123\n",
        }
    )
    uploads = Mount("volume", "/var/www/uploads", "", "uploads", False)
    own = Target("own", "backup", {}, True, (Mount("volume", "/sources/uploads", "", "uploads", True),))
    web = Target(
        "web",
        "shop-web-1",
        {"backup.enable": "true", "backup.retention.local": "hourly=24", "backup.pre": "mc-rcon save-off\nmc-rcon x"},
        True,
        (uploads,),
        "shop",
        "web",
    )
    broken = Target("b", "broken", {"backup.enable": "true", "backup.nope": "1"}, True, ())
    jobs = build_jobs(config, [web, broken], own, None, lambda _: None)
    return render_config(config, jobs, None), render_jobs(jobs, datetime(2026, 11, 30, 12, 0))


def test_config_shows_values_with_their_source(make_config: ConfigFactory) -> None:
    text, _ = _jobs(make_config)

    assert "yaml locations.s3.retention" in text
    assert "retention[local]" in text
    assert "hourly=24" in text
    assert "(label backup.retention.local)" in text
    assert "(env BACKUP_JOBS defaults.ping)" in text
    assert "/var/www/uploads  -> /sources/uploads  (read-only)" in text
    assert "mc-rcon save-off  (+1 more lines)" in text
    assert "PROBLEM label backup.nope: unknown key 'nope'" in text


def test_config_masks_secrets(make_config: ConfigFactory) -> None:
    text, _ = _jobs(make_config)

    for secret in ("topsecret", "hunter2", "tok3n", "uuid-123", "AKIA123"):
        assert secret not in text
    assert "env.AWS_SECRET_ACCESS_KEY" in text


def test_jobs_table(make_config: ConfigFactory) -> None:
    _, text = _jobs(make_config)

    lines = text.splitlines()
    assert lines[0].split() == ["JOB", "CONTAINER", "WHAT", "SCHEDULE", "NEXT", "RUN", "LAST", "RUN", "LOCATIONS"]
    assert lines[2].startswith("shop-web")
    assert "2026-12-01 04:00" in lines[2]
    assert "local, s3 (0 3 * * *)" in lines[2]
    assert any(line.startswith("broken") and "PROBLEM" in line for line in lines)
    assert "unknown key 'nope'" in text


def test_no_jobs(make_config: ConfigFactory) -> None:
    config = make_config()

    assert "No jobs" in render_jobs(build_jobs(config, [], None, "x", lambda _: None), datetime(2026, 1, 1))
    assert "none: no container" in render_config(config, [], None)
    assert "can't reach Docker: nope" in render_config(config, None, "nope")


def test_config_with_blocks_shows_sources_and_masks_secrets(tmp_path: Path) -> None:
    aws = tmp_path / "aws"
    aws.write_text("file-secret\n", encoding="utf-8")
    urls = tmp_path / "urls"
    urls.write_text("# channels\ndiscord://file-token@chan\n", encoding="utf-8")
    config = load_global_config(
        {
            "BACKUP_LOCATIONS": (
                "s3:\n  repository: s3:https://x/b\n  password: hunter2\n  env: {AWS_ACCESS_KEY_ID: AKIA123}\n"
                f"  env_files: {{AWS_SECRET_ACCESS_KEY: {aws}}}\n"
            ),
            "BACKUP_JOBS": "defaults:\n  schedule: '@daily'\n  ping: https://hc-ping.com/uuid-123\n",
            "BACKUP_NOTIFICATIONS": f"urls: discord://tok3n@chan\nurls_file: {urls}\n",
        }
    )

    text = render_global(config)

    assert "env BACKUP_LOCATIONS s3.repository" in text
    assert "(env BACKUP_JOBS defaults.schedule)" in text
    assert "(env BACKUP_LOCATIONS s3.env_files.AWS_SECRET_ACCESS_KEY)" in text
    assert str(aws) in text  # the path of a file isn't secret
    assert "env BACKUP_NOTIFICATIONS urls_file" in text
    for secret in ("hunter2", "AKIA123", "file-secret", "tok3n", "file-token", "uuid-123"):
        assert secret not in text
