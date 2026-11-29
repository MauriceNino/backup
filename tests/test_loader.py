from pathlib import Path

import pytest

from backup.config.loader import load_global_config
from backup.config.types import Retention, Schedule
from backup.errors import ConfigProblems
from tests.conftest import ConfigFactory


def test_yaml(make_config: ConfigFactory) -> None:
    config = make_config()

    assert set(config.locations) == {"local", "s3"}
    s3 = config.locations["s3"]
    assert s3.location.repository == "s3:https://s3.example.com/bucket"
    assert s3.location.env == {"AWS_ACCESS_KEY_ID": "AKIA123"}
    assert s3.location.on_error == "warn"
    assert s3.location.schedule == Schedule.parse("0 3 * * *")
    assert s3.location.retention == Retention(daily=7, monthly=12)
    assert s3.sources["retention"] == "yaml locations.s3.retention"
    assert config.defaults.get("retention") is not None
    assert config.defaults.get("locations") is not None
    assert config.defaults.get("locations").value == ("local", "s3")  # pyright: ignore[reportOptionalMemberAccess]
    assert config.concurrency.value == 1
    assert config.include_stopped.value is False


def test_env_overrides_yaml(make_config: ConfigFactory) -> None:
    config = make_config(
        env={
            "BACKUP_SCHEDULE": "@hourly",
            "BACKUP_RETENTION": "daily=9",
            "BACKUP_LOCATION_S3_RETENTION": "daily=1,weekly=1",
            "BACKUP_LOCATION_S3_PRUNE_SCHEDULE": "0 5 * * 0",
            "BACKUP_LOCATION_S3_ENV_AWS_SECRET_ACCESS_KEY": "secret",
            "BACKUP_CONCURRENCY": "3",
            "BACKUP_INCLUDE_STOPPED": "true",
        }
    )

    schedule = config.defaults.get("schedule")
    assert schedule is not None
    assert (schedule.value, schedule.source) == (Schedule.parse("@hourly"), "env BACKUP_SCHEDULE")
    retention = config.defaults.get("retention")
    assert retention is not None
    assert retention.value == Retention(daily=9)
    s3 = config.locations["s3"]
    assert s3.location.retention == Retention(daily=1, weekly=1)
    assert s3.sources["retention"] == "env BACKUP_LOCATION_S3_RETENTION"
    assert s3.location.prune_schedule == Schedule.parse("0 5 * * 0")
    assert s3.location.env == {"AWS_ACCESS_KEY_ID": "AKIA123", "AWS_SECRET_ACCESS_KEY": "secret"}
    assert config.concurrency.value == 3
    assert config.include_stopped.value is True


def test_only_env() -> None:
    config = load_global_config({"BACKUP_LOCATIONS": "local", **_one_location()})

    assert config.config_file is None
    assert config.locations["local"].location.password_file == "/run/secrets/pw"
    locations = config.defaults.get("locations")
    assert locations is not None
    assert locations.value == ("local",)


def test_names_with_underscores_and_longest_field() -> None:
    config = load_global_config(
        {
            "BACKUP_LOCATION_MY_B2_REPOSITORY": "b2:bucket",
            "BACKUP_LOCATION_MY_B2_PASSWORD": "x",
            "BACKUP_LOCATION_MY_B2_PRUNE_SCHEDULE": "@weekly",
            "BACKUP_LOCATION_MY_B2_SCHEDULE": "@daily",
        }
    )

    location = config.locations["my_b2"].location
    assert location.schedule == Schedule.parse("@daily")
    assert location.prune_schedule == Schedule.parse("@weekly")


def test_file_variables(tmp_path: Path) -> None:
    secret = tmp_path / "ping"
    secret.write_text("https://hc-ping.com/abc\n", encoding="utf-8")

    config = load_global_config({"BACKUP_PING_FILE": str(secret), **_one_location()})

    ping = config.defaults.get("ping")
    assert ping is not None
    assert ping.value == "https://hc-ping.com/abc"


def test_password_file_is_a_setting_not_a_file_variable() -> None:
    config = load_global_config(_one_location())

    assert config.locations["local"].location.password_file == "/run/secrets/pw"


def test_file_variable_and_variable_together(tmp_path: Path) -> None:
    secret = tmp_path / "ping"
    secret.write_text("https://a.example", encoding="utf-8")

    with pytest.raises(ConfigProblems, match="use only one"):
        load_global_config({"BACKUP_PING_FILE": str(secret), "BACKUP_PING": "https://b.example", **_one_location()})


def test_unreadable_file_variable() -> None:
    with pytest.raises(ConfigProblems, match="can't read /nonexistent"):
        load_global_config({"BACKUP_PING_FILE": "/nonexistent", **_one_location()})


def test_unknown_environment_variable_is_a_warning() -> None:
    config = load_global_config({"BACKUP_SCHEDUL": "@daily", **_one_location()})

    assert config.warnings == ["BACKUP_SCHEDUL: unknown environment variable, ignored"]


def test_problems_are_collected(make_config: ConfigFactory) -> None:
    yaml = """
defaults:
  schedule: nonsense
  retention.s3: daily=1
  paths: [/data]
  locations: [local, nowhere]
locations:
  local:
    repository: /r
  s3:
    password: x
    mode: sometimes
    colour: red
mystery: true
notifications:
  on: [failure, explosion]
"""
    with pytest.raises(ConfigProblems) as caught:
        make_config(yaml)

    text = "\n".join(caught.value.problems)
    assert "unknown top-level key 'mystery'" in text
    assert "yaml defaults.schedule: invalid schedule 'nonsense'" in text
    assert "yaml defaults.retention.s3: retention.s3 can't be a default" in text
    assert "yaml defaults.paths: paths can't be a default" in text
    assert "unknown location 'nowhere'" in text
    assert "location local: no password" in text
    assert "yaml locations.s3: unknown key 'colour'" in text
    assert "yaml locations.s3.mode" in text
    assert "location s3: repository is required" in text
    assert "yaml notifications.on" in text


def test_both_passwords(make_config: ConfigFactory) -> None:
    with pytest.raises(ConfigProblems, match="either password or password_file"):
        make_config("locations:\n  a:\n    repository: /r\n    password: x\n    password_file: /p\n")


def test_restic_password_in_env_counts_as_password(make_config: ConfigFactory) -> None:
    config = make_config("locations:\n  a:\n    repository: /r\n    env:\n      RESTIC_PASSWORD_FILE: /p\n")

    assert "a" in config.locations


def test_invalid_location_name(make_config: ConfigFactory) -> None:
    with pytest.raises(ConfigProblems, match="invalid location name 'S3'"):
        make_config("locations:\n  S3:\n    repository: /r\n    password: x\n")


def test_yaml_jobs(make_config: ConfigFactory) -> None:
    config = make_config(
        """
jobs:
  legacy-app:
    container: legacy-app-1
    paths: [/var/lib/app]
    schedule.s3: '@daily'
    retention: daily=2
  off:
    container: x
    enable: false
""",
        env=_one_location(),
    )

    job = config.jobs["legacy-app"]
    assert job.container == "legacy-app-1"
    assert job.enabled
    paths = job.layer.get("paths")
    assert paths is not None
    assert paths.value == ("/var/lib/app",)
    assert paths.source == "yaml jobs.legacy-app.paths"
    assert job.layer.get("schedule", "s3") is not None
    assert not config.jobs["off"].enabled


def test_yaml_job_needs_a_container(make_config: ConfigFactory) -> None:
    with pytest.raises(ConfigProblems, match="container is required"):
        make_config("jobs:\n  x:\n    paths: [/a]\n", env=_one_location())


def test_invalid_yaml(make_config: ConfigFactory) -> None:
    with pytest.raises(ConfigProblems):
        make_config("defaults: [unclosed")


def test_explicit_config_file_has_to_exist(tmp_path: Path) -> None:
    with pytest.raises(ConfigProblems, match="doesn't exist"):
        load_global_config({"BACKUP_CONFIG": str(tmp_path / "nope.yml")})


def _one_location() -> dict[str, str]:
    return {
        "BACKUP_LOCATION_LOCAL_REPOSITORY": "/repos/local",
        "BACKUP_LOCATION_LOCAL_PASSWORD_FILE": "/run/secrets/pw",
    }


def test_yaml_on_and_off_are_not_booleans(make_config: ConfigFactory) -> None:
    config = make_config(
        "notifications:\n  on: [failure, warning]\njobs:\n  off:\n    container: x\n    stop: yes\n",
        env=_one_location(),
    )

    assert config.notify_on.value == ("failure", "warning")
    stop = config.jobs["off"].layer.get("stop")
    assert stop is not None
    assert stop.value is True


def test_repository_can_come_from_a_file(tmp_path: Path) -> None:
    secret = tmp_path / "repo"
    secret.write_text("rest:https://user:secret@host/repo\n", encoding="utf-8")

    config = load_global_config(
        {"BACKUP_LOCATION_REST_REPOSITORY_FILE": str(secret), "BACKUP_LOCATION_REST_PASSWORD": "x"}
    )

    assert config.locations["rest"].location.repository == "rest:https://user:secret@host/repo"
