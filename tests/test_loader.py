from pathlib import Path
from typing import ClassVar

import pytest

from backup.config.loader import load_global_config
from backup.config.types import Retention, Schedule
from backup.errors import ConfigProblems
from backup.restic import restic_env
from tests.conftest import ConfigFactory


def _one_location() -> dict[str, str]:
    return {"BACKUP_LOCATIONS": "local:\n  repository: /repos/local\n  password_file: /run/secrets/pw\n"}


def _problems(env: dict[str, str]) -> str:
    with pytest.raises(ConfigProblems) as caught:
        load_global_config(env)
    return "\n".join(caught.value.problems)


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


class TestBlocks:
    def test_locations_alone(self) -> None:
        config = load_global_config(
            {
                "BACKUP_LOCATIONS": (
                    "local:\n  repository: /repos/local\n  password_file: /run/secrets/pw\n"
                    "s3:\n  repository: s3:https://s3.example.com/b\n  password: x\n  env: {AWS_ACCESS_KEY_ID: AKIA}\n"
                    "  retention: {daily: 7}\n  prune_schedule: '0 5 * * 0'\n"
                )
            }
        )

        assert config.config_file is None
        assert set(config.locations) == {"local", "s3"}
        s3 = config.locations["s3"]
        assert s3.location.env == {"AWS_ACCESS_KEY_ID": "AKIA"}
        assert s3.location.retention == Retention(daily=7)
        assert s3.location.prune_schedule == Schedule.parse("0 5 * * 0")
        assert s3.sources["retention"] == "env BACKUP_LOCATIONS s3.retention"
        assert s3.sources["env.AWS_ACCESS_KEY_ID"] == "env BACKUP_LOCATIONS s3.env.AWS_ACCESS_KEY_ID"

    def test_jobs_alone(self) -> None:
        config = load_global_config(
            {
                **_one_location(),
                "BACKUP_JOBS": (
                    "defaults:\n  schedule: '@hourly'\n  locations: [local]\n  retention: {daily: 9}\n"
                    "legacy-app:\n  container: legacy-app-1\n  paths: [/var/lib/app]\n"
                ),
            }
        )

        schedule = config.defaults.get("schedule")
        assert schedule is not None
        assert (schedule.value, schedule.source) == (Schedule.parse("@hourly"), "env BACKUP_JOBS defaults.schedule")
        retention = config.defaults.get("retention")
        assert retention is not None
        assert retention.value == Retention(daily=9)
        job = config.jobs["legacy-app"]
        assert job.container == "legacy-app-1"
        paths = job.layer.get("paths")
        assert paths is not None
        assert (paths.value, paths.source) == (("/var/lib/app",), "env BACKUP_JOBS legacy-app.paths")

    def test_notifications_alone(self) -> None:
        config = load_global_config(
            {**_one_location(), "BACKUP_NOTIFICATIONS": "urls: [discord://a@b, ntfy://c]\non: [failure, warning]\n"}
        )

        assert config.notification_urls.value == ("discord://a@b", "ntfy://c")
        assert config.notification_urls.source == "env BACKUP_NOTIFICATIONS urls"
        assert config.notify_on.value == ("failure", "warning")

    def test_a_block_is_added_to_the_file(self, make_config: ConfigFactory) -> None:
        config = make_config(
            env={
                "BACKUP_LOCATIONS": "b2:\n  repository: b2:bucket\n  password: x\n",
                "BACKUP_JOBS": "legacy:\n  container: legacy-1\n",
                "BACKUP_NOTIFICATIONS": "urls: discord://a@b\n",
            }
        )

        assert set(config.locations) == {"local", "s3", "b2"}
        assert "legacy" in config.jobs
        assert config.defaults.get("schedule") is not None  # from the file
        assert config.notification_urls.value == ("discord://a@b",)

    def test_a_block_overrides_one_key_of_an_entry_of_the_file(self, make_config: ConfigFactory) -> None:
        config = make_config(
            env={
                "BACKUP_LOCATIONS": "s3:\n  retention: {daily: 1}\n",
                "BACKUP_JOBS": "defaults:\n  schedule: '@hourly'\n",
            }
        )

        s3 = config.locations["s3"]
        assert s3.location.retention == Retention(daily=1)
        assert s3.sources["retention"] == "env BACKUP_LOCATIONS s3.retention"
        # everything else of the entry comes from the file
        assert s3.location.repository == "s3:https://s3.example.com/bucket"
        assert s3.location.on_error == "warn"
        assert s3.sources["on_error"] == "yaml locations.s3.on_error"
        schedule = config.defaults.get("schedule")
        assert schedule is not None
        assert schedule.value == Schedule.parse("@hourly")
        # the other defaults of the file stay
        assert config.defaults.get("retention") is not None
        assert config.defaults.get("locations") is not None

    def test_env_is_merged_per_variable(self, make_config: ConfigFactory) -> None:
        config = make_config(env={"BACKUP_LOCATIONS": "s3:\n  env: {AWS_SECRET_ACCESS_KEY: s}\n"})

        assert config.locations["s3"].location.env == {"AWS_ACCESS_KEY_ID": "AKIA123", "AWS_SECRET_ACCESS_KEY": "s"}

    def test_env_files_are_merged_per_variable(self, make_config: ConfigFactory, tmp_path: Path) -> None:
        one, two = tmp_path / "one", tmp_path / "two"
        one.write_text("1\n", encoding="utf-8")
        two.write_text("2\n", encoding="utf-8")
        config = make_config(
            f"locations:\n  a:\n    repository: /r\n    password: x\n    env_files: {{ONE: {one}}}\n",
            env={"BACKUP_LOCATIONS": f"a:\n  env_files: {{TWO: {two}}}\n"},
        )

        assert config.locations["a"].location.env == {"ONE": "1", "TWO": "2"}

    def test_empty_blocks_are_not_set(self) -> None:
        config = load_global_config(
            {
                "BACKUP_LOCATIONS": _one_location()["BACKUP_LOCATIONS"] + "# a comment\n",
                "BACKUP_JOBS": "",
                "BACKUP_NOTIFICATIONS": "  \n# only a comment\n",
            }
        )

        assert not config.jobs
        assert not config.defaults.values
        assert config.notification_urls.value == ()


class TestJobDefaults:
    def test_in_the_file(self, make_config: ConfigFactory) -> None:
        config = make_config()

        schedule = config.defaults.get("schedule")
        assert schedule is not None
        assert schedule.source == "yaml jobs.defaults.schedule"

    def test_a_job_called_defaults_is_rejected(self, make_config: ConfigFactory) -> None:
        text = _problems({"BACKUP_JOBS": "defaults:\n  container: x\n  schedule: '@daily'\n", **_one_location()})

        assert "env BACKUP_JOBS defaults: defaults is reserved for the job defaults" in text
        with pytest.raises(ConfigProblems, match="a job can't be called defaults"):
            make_config("jobs:\n  defaults:\n    container: x\n", env=_one_location())

    def test_only_the_keys_of_a_default(self) -> None:
        text = _problems({**_one_location(), "BACKUP_JOBS": "defaults:\n  paths: [/a]\n  retention.s3: daily=1\n"})

        assert "env BACKUP_JOBS defaults.paths: paths can't be a default" in text
        assert "env BACKUP_JOBS defaults.retention.s3: retention.s3 can't be a default" in text

    def test_the_top_level_section_was_removed(self, make_config: ConfigFactory) -> None:
        with pytest.raises(ConfigProblems, match=r"top-level defaults section was removed, move it to jobs\.defaults"):
            make_config("defaults:\n  schedule: '@daily'\n", env=_one_location())

    def test_unknown_location(self) -> None:
        text = _problems({**_one_location(), "BACKUP_JOBS": "defaults:\n  locations: [local, nowhere]\n"})

        assert "env BACKUP_JOBS defaults.locations: unknown location 'nowhere'" in text


class TestBlockErrors:
    def test_bad_yaml_names_the_variable_and_the_line(self) -> None:
        text = _problems({**_one_location(), "BACKUP_JOBS": "defaults:\n  schedule: '@daily'\n  locations: [a\n"})

        assert text.startswith("BACKUP_JOBS: line ")

    @pytest.mark.parametrize("name", ["BACKUP_LOCATIONS", "BACKUP_JOBS", "BACKUP_NOTIFICATIONS"])
    def test_a_block_that_is_not_a_mapping(self, name: str) -> None:
        assert f"{name}: expected a mapping" in _problems({name: "42"})

    def test_unknown_keys_name_the_variable(self) -> None:
        text = _problems(
            {
                "BACKUP_LOCATIONS": "s3:\n  repository: /r\n  password: x\n  colour: red\n",
                "BACKUP_NOTIFICATIONS": "url: x\n",
                "BACKUP_JOBS": "defaults:\n  nope: 1\n",
            }
        )

        assert "env BACKUP_LOCATIONS s3: unknown key 'colour'" in text
        assert "env BACKUP_NOTIFICATIONS: unknown key 'url', expected urls, on or urls_file" in text
        assert "env BACKUP_JOBS defaults.nope: unknown key 'nope'" in text

    def test_invalid_values_name_the_variable(self) -> None:
        text = _problems(
            {
                "BACKUP_LOCATIONS": "s3:\n  repository: /r\n  password: x\n  mode: sometimes\n",
                "BACKUP_NOTIFICATIONS": "on: [explosion]\n",
            }
        )

        assert "env BACKUP_LOCATIONS s3.mode" in text
        assert "env BACKUP_NOTIFICATIONS on" in text

    @pytest.mark.parametrize("name", ["BACKUP_LOCATIONS", "BACKUP_JOBS", "BACKUP_NOTIFICATIONS"])
    def test_file_variants_of_the_blocks_are_not_supported(self, name: str, tmp_path: Path) -> None:
        path = tmp_path / "block"
        path.write_text("x: 1\n", encoding="utf-8")

        text = _problems({f"{name}_FILE": str(path)})

        assert f"{name}_FILE isn't supported" in text
        assert "password_file and env_files" in text
        assert "urls_file" in text


class TestEnvFiles:
    def test_the_values_reach_the_restic_environment(self, tmp_path: Path) -> None:
        secret = tmp_path / "aws"
        secret.write_text("s3cr3t\n", encoding="utf-8")
        config = load_global_config(
            {
                "BACKUP_LOCATIONS": (
                    "s3:\n  repository: s3:https://x/b\n  password: x\n  env: {AWS_ACCESS_KEY_ID: AKIA}\n"
                    f"  env_files: {{AWS_SECRET_ACCESS_KEY: {secret}}}\n"
                )
            }
        )

        location = config.locations["s3"].location
        assert location.env == {"AWS_ACCESS_KEY_ID": "AKIA", "AWS_SECRET_ACCESS_KEY": "s3cr3t"}
        assert restic_env(location)["AWS_SECRET_ACCESS_KEY"] == "s3cr3t"
        assert (
            config.locations["s3"].sources["env.AWS_SECRET_ACCESS_KEY"].endswith("s3.env_files.AWS_SECRET_ACCESS_KEY")
        )

    def test_the_same_variable_in_env_and_env_files(self, tmp_path: Path) -> None:
        secret = tmp_path / "aws"
        secret.write_text("s", encoding="utf-8")

        text = _problems(
            {
                "BACKUP_LOCATIONS": (
                    f"s3:\n  repository: /r\n  password: x\n  env: {{A: 1}}\n  env_files: {{A: {secret}}}\n"
                )
            }
        )

        assert "A is set in env and in env_files of location s3" in text

    def test_a_missing_file_names_the_location_and_the_key(self) -> None:
        text = _problems(
            {"BACKUP_LOCATIONS": "s3:\n  repository: /r\n  password: x\n  env_files: {AWS_SECRET: /nonexistent}\n"}
        )

        assert "can't read /nonexistent for AWS_SECRET of location s3" in text
        assert "env BACKUP_LOCATIONS s3.env_files.AWS_SECRET" in text

    def test_a_restic_password_from_a_file_counts_as_a_password(self, tmp_path: Path) -> None:
        secret = tmp_path / "pw"
        secret.write_text("pw", encoding="utf-8")

        config = load_global_config(
            {"BACKUP_LOCATIONS": f"a:\n  repository: /r\n  env_files: {{RESTIC_PASSWORD: {secret}}}\n"}
        )

        assert config.locations["a"].location.env == {"RESTIC_PASSWORD": "pw"}


class TestUrlsFile:
    def test_the_urls_are_added(self, tmp_path: Path) -> None:
        path = tmp_path / "urls"
        path.write_text("# my channels\ndiscord://a@b\n\n  ntfy://c  \n  # off\n", encoding="utf-8")

        config = load_global_config(
            {**_one_location(), "BACKUP_NOTIFICATIONS": f"urls: [mailto://x]\nurls_file: {path}\n"}
        )

        assert config.notification_urls.value == ("mailto://x", "discord://a@b", "ntfy://c")
        assert "urls_file" in config.notification_urls.source

    def test_only_a_file(self, make_config: ConfigFactory, tmp_path: Path) -> None:
        path = tmp_path / "urls"
        path.write_text("discord://a@b\n", encoding="utf-8")

        config = make_config(f"notifications:\n  urls_file: {path}\n", env=_one_location())

        assert config.notification_urls.value == ("discord://a@b",)
        assert config.notification_urls.source == "yaml notifications.urls_file"

    def test_a_missing_file(self) -> None:
        text = _problems({**_one_location(), "BACKUP_NOTIFICATIONS": "urls_file: /nonexistent\n"})

        assert "env BACKUP_NOTIFICATIONS urls_file: can't read /nonexistent" in text


class TestRemovedVariables:
    REMOVED: ClassVar[dict[str, str]] = {
        "BACKUP_SCHEDULE": "set schedule in jobs.defaults of BACKUP_JOBS",
        "BACKUP_RETENTION": "set retention in jobs.defaults of BACKUP_JOBS",
        "BACKUP_EXCLUDE": "set exclude in jobs.defaults of BACKUP_JOBS",
        "BACKUP_STOP": "set stop in jobs.defaults of BACKUP_JOBS",
        "BACKUP_STOP_WITH": "set stop.with in jobs.defaults of BACKUP_JOBS",
        "BACKUP_PRE": "set pre in jobs.defaults of BACKUP_JOBS",
        "BACKUP_POST": "set post in jobs.defaults of BACKUP_JOBS",
        "BACKUP_FINAL": "set final in jobs.defaults of BACKUP_JOBS",
        "BACKUP_PING": "set ping in jobs.defaults of BACKUP_JOBS",
        "BACKUP_PING_FILE": "set ping in jobs.defaults of BACKUP_JOBS",
        "BACKUP_LOCATION_S3_REPOSITORY": "define the location and its keys in BACKUP_LOCATIONS",
        "BACKUP_LOCATION_S3_ENV_AWS_KEY": "define the location and its keys in BACKUP_LOCATIONS",
        "BACKUP_LOCATION_S3_PASSWORD_FILE": "define the location and its keys in BACKUP_LOCATIONS",
        "BACKUP_NOTIFICATIONS_URLS": "set urls (or urls_file) in BACKUP_NOTIFICATIONS",
        "BACKUP_NOTIFICATIONS_ON": "set on in BACKUP_NOTIFICATIONS",
    }

    @pytest.mark.parametrize(("name", "replacement"), REMOVED.items())
    def test_each_names_its_replacement(self, name: str, replacement: str) -> None:
        assert f"{name} was removed, {replacement}" in _problems({**_one_location(), name: "x"})

    def test_all_of_them_are_listed_at_once(self) -> None:
        text = _problems({**_one_location(), **dict.fromkeys(self.REMOVED, "x")})

        for name in self.REMOVED:
            assert f"{name} was removed" in text

    def test_a_list_of_locations(self) -> None:
        text = _problems({"BACKUP_LOCATIONS": "local,s3"})

        assert "BACKUP_LOCATIONS is a map of locations now, a list of names was removed" in text
        assert "locations in jobs.defaults of BACKUP_JOBS" in text
        assert "yaml" not in text.lower()

    def test_unknown_names_that_never_existed_stay_a_warning(self) -> None:
        config = load_global_config({**_one_location(), "BACKUP_SCHEDUL": "@daily"})

        assert config.warnings == ["BACKUP_SCHEDUL: unknown environment variable, ignored"]

    def test_the_variable_the_image_sets_is_not_a_warning(self) -> None:
        config = load_global_config({**_one_location(), "BACKUP_IN_CONTAINER": "1"})

        assert config.warnings == []


class TestPlainSettings:
    NAMES: ClassVar[dict[str, tuple[str, str, object]]] = {
        "BACKUP_CONCURRENCY": ("3", "concurrency", 3),
        "BACKUP_INCLUDE_STOPPED": ("true", "include_stopped", True),
        "BACKUP_MOUNTS": ("manual", "mounts", "manual"),
        "BACKUP_STATE_DIR": ("/somewhere", "state_dir", "/somewhere"),
        "BACKUP_OVERDUE_FACTOR": ("3", "overdue_factor", 3.0),
    }

    @pytest.mark.parametrize("name", NAMES)
    def test_from_the_variable(self, name: str) -> None:
        raw, attribute, expected = self.NAMES[name]

        config = load_global_config({**_one_location(), name: raw})

        value = getattr(config, attribute)
        assert value.value == expected
        assert value.source == f"env {name}"

    @pytest.mark.parametrize("name", NAMES)
    def test_from_the_file_variant(self, name: str, tmp_path: Path) -> None:
        raw, attribute, expected = self.NAMES[name]
        path = tmp_path / "value"
        path.write_text(raw + "\n", encoding="utf-8")

        config = load_global_config({**_one_location(), f"{name}_FILE": str(path)})

        assert getattr(config, attribute).value == expected

    @pytest.mark.parametrize("name", NAMES)
    def test_from_the_file_and_the_variable_wins(self, name: str, make_config: ConfigFactory) -> None:
        raw, attribute, expected = self.NAMES[name]
        key = name.removeprefix("BACKUP_").lower()

        from_file = make_config(f"{key}: {raw}\n", env=_one_location())
        assert getattr(from_file, attribute).value == expected
        assert getattr(from_file, attribute).source == f"yaml {key}"

        other = {
            "concurrency": "5",
            "include_stopped": "false",
            "mounts": "auto",
            "state_dir": "/other",
            "overdue_factor": "4",
        }[key]
        both = make_config(f"{key}: {raw}\n", env={**_one_location(), name: other})
        assert getattr(both, attribute).source == f"env {name}"
        assert getattr(both, attribute).value != expected

    def test_mounts_default_to_auto_and_refuse_other_values(self) -> None:
        config = load_global_config(_one_location())

        assert (config.mounts.value, config.mounts.source) == ("auto", "built-in default")
        assert "env BACKUP_MOUNTS: Input should be 'auto' or 'manual'" in _problems({"BACKUP_MOUNTS": "sometimes"})

    def test_the_path_of_the_file(self, tmp_path: Path) -> None:
        path = tmp_path / "b.yml"
        path.write_text("concurrency: 4\n", encoding="utf-8")

        assert load_global_config({**_one_location(), "BACKUP_CONFIG": str(path)}).concurrency.value == 4

    def test_file_variable_and_variable_together(self, tmp_path: Path) -> None:
        secret = tmp_path / "c"
        secret.write_text("2", encoding="utf-8")

        assert "use only one" in _problems({"BACKUP_CONCURRENCY_FILE": str(secret), "BACKUP_CONCURRENCY": "3"})

    def test_unreadable_file_variable(self) -> None:
        assert "can't read /nonexistent" in _problems({"BACKUP_CONCURRENCY_FILE": "/nonexistent"})


class TestApi:
    def test_off_by_default(self) -> None:
        config = load_global_config(_one_location())

        assert config.api_listen.value is None
        assert config.api_token.value is None

    def test_listen_and_token(self) -> None:
        config = load_global_config({**_one_location(), "BACKUP_API_LISTEN": ":8080", "BACKUP_API_TOKEN": " s3cret\n"})

        assert config.api_listen.value == ("0.0.0.0", 8080)  # noqa: S104
        assert config.api_listen.source == "env BACKUP_API_LISTEN"
        assert config.api_token.value == "s3cret"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [("127.0.0.1:9000", ("127.0.0.1", 9000)), ("[::1]:9000", ("::1", 9000)), ("backup:80", ("backup", 80))],
    )
    def test_addresses(self, raw: str, expected: tuple[str, int]) -> None:
        config = load_global_config({**_one_location(), "BACKUP_API_LISTEN": raw, "BACKUP_API_TOKEN": "t"})

        assert config.api_listen.value == expected

    @pytest.mark.parametrize("raw", ["8080", "localhost", ":0", ":70000", ":http", "host:"])
    def test_bad_addresses(self, raw: str) -> None:
        assert "isn't an address like :8080" in _problems({"BACKUP_API_LISTEN": raw, "BACKUP_API_TOKEN": "t"})

    def test_the_token_comes_from_a_file(self, tmp_path: Path) -> None:
        path = tmp_path / "token"
        path.write_text("from-file\n", encoding="utf-8")

        config = load_global_config(
            {**_one_location(), "BACKUP_API_LISTEN": ":8080", "BACKUP_API_TOKEN_FILE": str(path)}
        )

        assert config.api_token.value == "from-file"

    def test_never_without_a_token(self) -> None:
        problems = _problems({"BACKUP_API_LISTEN": ":8080"})

        assert "the API needs a token" in problems

    def test_an_empty_token_is_one_problem(self) -> None:
        problems = _problems({"BACKUP_API_LISTEN": ":8080", "BACKUP_API_TOKEN": "  "})

        assert "is empty" in problems
        assert "needs a token" not in problems

    def test_a_token_without_an_address_is_ignored_with_a_warning(self) -> None:
        config = load_global_config({**_one_location(), "BACKUP_API_TOKEN": "t"})

        assert config.api_listen.value is None
        assert config.warnings == ["BACKUP_API_TOKEN: ignored, the API is off without BACKUP_API_LISTEN"]

    def test_the_variables_are_known(self) -> None:
        config = load_global_config({**_one_location(), "BACKUP_API_LISTEN": ":1", "BACKUP_API_TOKEN": "t"})

        assert config.warnings == []


def test_problems_are_collected(make_config: ConfigFactory) -> None:
    yaml = """
jobs:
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
    assert "yaml jobs.defaults.schedule: invalid schedule 'nonsense'" in text
    assert "yaml jobs.defaults.retention.s3: retention.s3 can't be a default" in text
    assert "yaml jobs.defaults.paths: paths can't be a default" in text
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
        make_config("locations: [unclosed")


def test_explicit_config_file_has_to_exist(tmp_path: Path) -> None:
    with pytest.raises(ConfigProblems, match="doesn't exist"):
        load_global_config({"BACKUP_CONFIG": str(tmp_path / "nope.yml")})


def test_yaml_on_and_off_are_not_booleans(make_config: ConfigFactory) -> None:
    config = make_config(
        "notifications:\n  on: [failure, warning]\njobs:\n  off:\n    container: x\n    stop: yes\n",
        env=_one_location(),
    )

    assert config.notify_on.value == ("failure", "warning")
    stop = config.jobs["off"].layer.get("stop")
    assert stop is not None
    assert stop.value is True
