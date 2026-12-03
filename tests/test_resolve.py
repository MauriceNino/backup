from collections.abc import Mapping

import pytest

from backup.config.keys import Value
from backup.config.labels import layer_from_labels
from backup.config.model import GlobalConfig
from backup.config.resolve import JobLocation, JobSettings, resolve_job
from backup.config.types import Retention, Schedule
from backup.errors import ConfigProblems
from tests.conftest import ConfigFactory


def resolve(config: GlobalConfig, labels: Mapping[str, str], name: str = "shop-db") -> tuple[JobSettings | None, str]:
    problems: list[str] = []
    layer = layer_from_labels({"backup.enable": "true", **labels}, problems)
    settings = resolve_job(config, layer, Value(name, "container name"), problems)
    return settings, "\n".join(problems)


def ok(config: GlobalConfig, labels: Mapping[str, str]) -> JobSettings:
    settings, problems = resolve(config, labels)
    assert settings is not None, problems
    return settings


def loc(settings: JobSettings, name: str) -> JobLocation:
    return next(item for item in settings.locations if item.name == name)


class TestPrecedence:
    """built-in < job defaults < job < location block < job per-location keys"""

    def test_defaults_and_location_block(self, make_config: ConfigFactory) -> None:
        settings = ok(make_config(), {})

        assert settings.schedule.value == Schedule.parse("0 4 * * *")
        assert settings.schedule.source == "yaml jobs.defaults.schedule"
        assert [item.name for item in settings.locations] == ["local", "s3"]
        # `local` has no retention of its own, so the default applies
        assert loc(settings, "local").retention is not None
        assert loc(settings, "local").retention.value == Retention(daily=3, weekly=2)  # pyright: ignore[reportOptionalMemberAccess]
        assert loc(settings, "local").retention.source == "yaml jobs.defaults.retention"  # pyright: ignore[reportOptionalMemberAccess]
        # the location's own retention beats the default
        s3 = loc(settings, "s3")
        assert s3.retention is not None
        assert s3.retention.value == Retention(daily=7, monthly=12)
        assert s3.retention.source == "yaml locations.s3.retention"

    def test_job_wide_retention_does_not_override_a_location_block(self, make_config: ConfigFactory) -> None:
        settings = ok(make_config(), {"backup.retention": "daily=1"})

        local, s3 = loc(settings, "local"), loc(settings, "s3")
        assert local.retention is not None
        assert (local.retention.value, local.retention.source) == (Retention(daily=1), "label backup.retention")
        assert s3.retention is not None
        assert s3.retention.value == Retention(daily=7, monthly=12)

    def test_per_location_job_key_beats_everything(self, make_config: ConfigFactory) -> None:
        settings = ok(
            make_config(),
            {"backup.retention": "daily=1", "backup.retention.s3": "daily=14", "backup.retention.local": "last=2"},
        )

        s3, local = loc(settings, "s3"), loc(settings, "local")
        assert s3.retention is not None
        assert (s3.retention.value, s3.retention.source) == (Retention(daily=14), "label backup.retention.s3")
        assert local.retention is not None
        assert local.retention.value == Retention(last=2)

    def test_variable_beats_yaml_defaults_and_job_beats_variable(self, make_config: ConfigFactory) -> None:
        config = make_config(env={"BACKUP_JOBS": "defaults:\n  retention: daily=9\n  schedule: '@hourly'\n"})

        settings = ok(config, {})
        local = loc(settings, "local")
        assert local.retention is not None
        assert (local.retention.value, local.retention.source) == (
            Retention(daily=9),
            "env BACKUP_JOBS defaults.retention",
        )
        assert settings.schedule.source == "env BACKUP_JOBS defaults.schedule"

        settings = ok(config, {"backup.schedule": "@daily"})
        assert settings.schedule.source == "label backup.schedule"

    def test_job_schedule_is_separate_from_location_schedules(self, make_config: ConfigFactory) -> None:
        settings = ok(make_config(), {"backup.schedule": "@hourly"})

        assert settings.schedule.value == Schedule.parse("@hourly")
        assert loc(settings, "local").own_schedule is None
        s3 = loc(settings, "s3")
        assert s3.own_schedule is not None
        assert (s3.own_schedule.value, s3.own_schedule.source) == (
            Schedule.parse("0 3 * * *"),
            "yaml locations.s3.schedule",
        )

    def test_per_location_schedule_label(self, make_config: ConfigFactory) -> None:
        settings = ok(make_config(), {"backup.schedule.s3": "@weekly"})

        assert str(loc(settings, "s3").own_schedule.value) == "@weekly"  # pyright: ignore[reportOptionalMemberAccess]
        assert loc(settings, "local").own_schedule is None

    def test_the_primary_is_always_on_the_job_schedule(self, make_config: ConfigFactory) -> None:
        # a schedule on the location block is ignored where it is the primary...
        settings = ok(make_config(), {"backup.locations": "s3,local"})
        assert loc(settings, "s3").own_schedule is None
        assert loc(settings, "local").own_schedule is None

        # ...and a label that asks for it is a mistake
        _, problems = resolve(make_config(), {"backup.schedule.local": "@every 30m"})
        assert "label backup.schedule.local: local is the primary location" in problems

    def test_mode_and_on_error(self, make_config: ConfigFactory) -> None:
        settings = ok(make_config(), {})
        assert (loc(settings, "local").mode.value, loc(settings, "local").mode.source) == ("direct", "primary location")
        assert (loc(settings, "s3").mode.value, loc(settings, "s3").mode.source) == ("copy", "yaml locations.s3.mode")
        assert loc(settings, "s3").on_error.value == "warn"
        assert loc(settings, "local").on_error.value == "fail"

        settings = ok(make_config(), {"backup.mode.s3": "direct", "backup.on-error.s3": "fail"})
        assert loc(settings, "s3").mode.value == "direct"
        assert loc(settings, "s3").on_error.source == "label backup.on-error.s3"

    def test_the_primary_is_always_direct(self, make_config: ConfigFactory) -> None:
        settings = ok(make_config(), {"backup.locations": "s3,local", "backup.mode.s3": "copy"})

        assert [item.name for item in settings.locations] == ["s3", "local"]
        assert settings.locations[0].primary
        assert settings.locations[0].mode.value == "direct"
        assert settings.locations[1].mode.value == "copy"


class TestSettings:
    def test_default_name_and_override(self, make_config: ConfigFactory) -> None:
        assert ok(make_config(), {}).name.value == "shop-db"
        assert ok(make_config(), {"backup.name": "database"}).name.value == "database"

    def test_hooks_replace_the_default_as_a_whole(self, make_config: ConfigFactory) -> None:
        config = make_config(env={"BACKUP_JOBS": "defaults:\n  pre: |\n    a\n    b\n  final: notify\n"})

        settings = ok(config, {"backup.pre": "c"})

        assert settings.pre is not None
        assert settings.pre.value == "c"
        assert settings.final is not None
        assert settings.final.value == "notify"
        assert settings.post is None

    def test_exclude_inherits_and_overrides(self, make_config: ConfigFactory) -> None:
        config = make_config(env={"BACKUP_JOBS": "defaults:\n  exclude: '*.tmp'\n"})

        assert ok(config, {}).exclude.value == ("*.tmp",)  # pyright: ignore[reportOptionalMemberAccess]
        assert ok(config, {"backup.exclude": "*.jar,!plugins/*.jar"}).exclude.value == (  # pyright: ignore[reportOptionalMemberAccess]
            "*.jar",
            "!plugins/*.jar",
        )

    def test_mount_paths(self, make_config: ConfigFactory) -> None:
        config = make_config()

        assert ok(config, {}).mount_paths is None
        assert ok(config, {"backup.paths": "/data,/var/www"}).mount_paths == ("/data", "/var/www")
        assert ok(config, {"backup.stdin.preset": "postgres"}).mount_paths == ()
        assert ok(config, {"backup.stdin.preset": "sqlite:/data/db.sqlite"}).mount_paths == ("/data/db.sqlite",)
        assert ok(config, {"backup.stdin.command": "pg_dump x"}).mount_paths == ()

    def test_the_api_is_opt_in_per_job(self, make_config: ConfigFactory) -> None:
        config = make_config()

        assert ok(config, {}).allow_api.value is False
        assert ok(config, {"backup.allow-api": "true"}).allow_api.value is True
        # `_` and `-` are the same in a key
        assert ok(config, {"backup.allow_api": "true"}).allow_api.value is True
        assert ok(config, {"backup.allow-api": "false"}).allow_api.value is False

    def test_the_api_can_not_be_allowed_for_all_jobs(self, make_config: ConfigFactory) -> None:
        with pytest.raises(ConfigProblems) as caught:
            make_config("jobs:\n  defaults:\n    allow-api: true\nlocations:\n  l: {repository: /r, password: x}\n")

        assert "allow-api can't be a default" in "\n".join(caught.value.problems)

    def test_single_location_is_implied(self, make_config: ConfigFactory) -> None:
        config = make_config(
            "jobs:\n  defaults:\n    schedule: '@daily'\nlocations:\n  only:\n    repository: /r\n    password: x\n"
        )

        settings = ok(config, {})

        assert [item.name for item in settings.locations] == ["only"]
        assert settings.locations_source == "the only location"


class TestProblems:
    def test_no_schedule(self, make_config: ConfigFactory) -> None:
        config = make_config("locations:\n  a:\n    repository: /r\n    password: x\n")

        settings, problems = resolve(config, {})

        assert settings is None
        assert "no schedule" in problems

    def test_no_locations_with_several_defined(self, make_config: ConfigFactory) -> None:
        config = make_config(
            "jobs:\n  defaults:\n    schedule: '@daily'\nlocations:\n  a:\n    repository: /r\n    password: x\n"
            "  b:\n    repository: /s\n    password: x\n"
        )

        _, problems = resolve(config, {})

        assert "no locations" in problems

    def test_unknown_and_duplicate_locations(self, make_config: ConfigFactory) -> None:
        _, problems = resolve(make_config(), {"backup.locations": "local,nowhere"})
        assert "label backup.locations: unknown location 'nowhere' (local, s3)" in problems

        _, problems = resolve(make_config(), {"backup.locations": "local,local"})
        assert "listed twice" in problems

    def test_per_location_key_for_a_location_the_job_does_not_use(self, make_config: ConfigFactory) -> None:
        _, problems = resolve(make_config(), {"backup.locations": "local", "backup.retention.s3": "daily=1"})

        assert "label backup.retention.s3: 's3' is not one of the locations of this job" in problems

    def test_unknown_label_and_invalid_value_name_the_label(self, make_config: ConfigFactory) -> None:
        _, problems = resolve(make_config(), {"backup.schedul": "@daily", "backup.retention": "daily=x"})

        assert "label backup.schedul: unknown key 'schedul'" in problems
        assert "label backup.retention: daily has to be a whole number" in problems

    def test_dump_conflicts(self, make_config: ConfigFactory) -> None:
        config = make_config()

        _, problems = resolve(config, {"backup.stdin.preset": "postgres", "backup.stdin.command": "x"})
        assert "can't be combined" in problems

        _, problems = resolve(config, {"backup.stdin.preset": "postgres", "backup.exclude": "*.tmp"})
        assert "a stdin backup has no files to exclude" in problems

        _, problems = resolve(config, {"backup.stdin.restore": "psql"})
        assert "only makes sense together with backup.stdin.preset" in problems

        _, problems = resolve(config, {"backup.stdin.file-extension": "sql"})
        assert "only makes sense together with backup.stdin.preset" in problems

        _, problems = resolve(
            config, {"backup.stdin.preset": "sqlite:/data/db.sqlite", "backup.stdin.file-extension": "db"}
        )
        assert "keeps the name of the database file" in problems

    def test_a_dump_with_files(self, make_config: ConfigFactory) -> None:
        settings, problems = resolve(
            make_config(),
            {"backup.stdin.preset": "sqlite:/data/app.db", "backup.paths": "/data,/config", "backup.exclude": "*.log"},
        )

        assert not problems
        assert settings is not None
        assert settings.with_files
        assert settings.file_paths == ("/data", "/config")
        assert settings.mount_paths == ("/data", "/config", "/data/app.db")

    def test_a_dump_alone_has_no_files(self, make_config: ConfigFactory) -> None:
        settings, problems = resolve(make_config(), {"backup.stdin.preset": "sqlite:/data/app.db"})

        assert not problems
        assert settings is not None
        assert not settings.with_files
        assert settings.file_paths == ()
        assert settings.mount_paths == ("/data/app.db",)

    def test_the_file_extension_is_kept(self, make_config: ConfigFactory) -> None:
        settings, problems = resolve(
            make_config(), {"backup.stdin.command": "mongodump --archive", "backup.stdin.file-extension": ".archive"}
        )

        assert not problems
        assert settings is not None
        assert settings.stdin_extension is not None
        assert settings.stdin_extension.value == "archive"

    def test_dump_ignores_a_default_exclude(self, make_config: ConfigFactory) -> None:
        settings, problems = resolve(
            make_config(env={"BACKUP_JOBS": "defaults:\n  exclude: '*.tmp'\n"}), {"backup.stdin.preset": "postgres"}
        )

        assert settings is not None, problems

    def test_stop_with_needs_stop(self, make_config: ConfigFactory) -> None:
        _, problems = resolve(make_config(), {"backup.stop.with": "app"})
        assert "only used together with backup.stop=true" in problems

        settings, _ = resolve(make_config(), {"backup.stop": "true", "backup.stop.with": "app"})
        assert settings is not None

    def test_invalid_name(self, make_config: ConfigFactory) -> None:
        _, problems = resolve(make_config(), {"backup.name": "a b"})

        assert "invalid name" in problems


class TestCopyCredentials:
    YAML = """
jobs:
  defaults:
    schedule: '@daily'
    locations: [a, b]
locations:
  a: {repository: 's3:https://x/a', password: x, env: {AWS_ACCESS_KEY_ID: one, AWS_SECRET_ACCESS_KEY: s}}
  b: {repository: 's3:https://y/b', password: x, env: {AWS_ACCESS_KEY_ID: two, AWS_SECRET_ACCESS_KEY: s}}
"""

    def test_two_sets_of_credentials_cannot_be_copied_between(self, make_config: ConfigFactory) -> None:
        _, problems = resolve(make_config(self.YAML), {})

        assert "b can't be a copy of a: both set AWS_ACCESS_KEY_ID to different values" in problems
        assert "backup.mode.b=direct" in problems

    def test_direct_mode_has_no_such_limit(self, make_config: ConfigFactory) -> None:
        settings, problems = resolve(make_config(self.YAML), {"backup.mode.b": "direct"})

        assert settings is not None, problems

    def test_same_credentials_are_fine(self, make_config: ConfigFactory) -> None:
        yaml = self.YAML.replace("one", "two")

        settings, problems = resolve(make_config(yaml), {})

        assert settings is not None, problems


class TestStopAndDump:
    def test_a_dump_needs_the_container_running(self, make_config: ConfigFactory) -> None:
        for dump in ({"backup.stdin.preset": "postgres"}, {"backup.stdin.command": "x"}):
            _, problems = resolve(make_config(), {**dump, "backup.stop": "true"})
            assert "a stdin backup is made by running a command in the container" in problems

    def test_sqlite_reads_files_so_stopping_is_fine(self, make_config: ConfigFactory) -> None:
        settings, problems = resolve(make_config(), {"backup.stdin.preset": "sqlite:/data/a.db", "backup.stop": "true"})

        assert settings is not None, problems
