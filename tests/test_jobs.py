from collections.abc import Mapping

from backup.config.model import GlobalConfig
from backup.jobs import Job, build_jobs
from backup.targets import Mount, Target
from tests.conftest import ConfigFactory


def target(
    name: str,
    labels: Mapping[str, str],
    mounts: tuple[Mount, ...] = (),
    *,
    running: bool = True,
    service: str | None = None,
) -> Target:
    project = "shop" if service else None
    return Target(f"id-{name}", name, labels, running, mounts, project, service)


UPLOADS = Mount("volume", "/var/www/uploads", "", "uploads", False)
OWN = target("backup", {}, (Mount("volume", "/sources/uploads", "", "uploads", True),))


def jobs(
    config: GlobalConfig,
    targets: list[Target],
    known: dict[str, Target] | None = None,
    own: Target | None = OWN,
) -> list[Job]:
    return build_jobs(config, targets, own, None if own else "not in a container", lambda n: (known or {}).get(n))


def test_label_job(make_config: ConfigFactory) -> None:
    web = target("shop-web-1", {"backup.enable": "true"}, (UPLOADS,), service="web")

    [job] = jobs(make_config(), [web])

    assert job.ok, job.problems
    assert job.name == "shop-web"
    assert job.settings is not None
    assert job.settings.name.source == "compose project and service"
    assert job.origin == "labels"
    assert job.mounts is not None
    assert [(s.target_path, s.local_path) for s in job.mounts.sources] == [("/var/www/uploads", "/sources/uploads")]


def test_enable_false_is_not_a_job(make_config: ConfigFactory) -> None:
    assert jobs(make_config(), [target("a", {"backup.enable": "false"})]) == []


def test_stopped_containers_are_opt_in(make_config: ConfigFactory) -> None:
    stopped = target("a", {"backup.enable": "true", "backup.paths": "/var/www/uploads"}, (UPLOADS,), running=False)

    assert jobs(make_config(), [stopped]) == []
    [job] = jobs(make_config(env={"BACKUP_INCLUDE_STOPPED": "true"}), [stopped])
    assert job.ok, job.problems


def test_invalid_labels_make_a_job_with_problems(make_config: ConfigFactory) -> None:
    [job] = jobs(make_config(), [target("a", {"backup.enable": "true", "backup.retention": "daily=x"}, (UPLOADS,))])

    assert not job.ok
    assert job.settings is None
    assert "label backup.retention" in job.problems[0]


def test_invalid_enable_label_is_reported(make_config: ConfigFactory) -> None:
    [job] = jobs(make_config(), [target("a", {"backup.enable": "perhaps"})])

    assert "label backup.enable" in job.problems[0]


def test_unmatched_mount_is_a_problem_with_the_line_to_add_when_mounts_are_manual(
    make_config: ConfigFactory,
) -> None:
    other = Mount("volume", "/var/lib/db", "", "db", False)

    [job] = jobs(make_config(env={"BACKUP_MOUNTS": "manual"}), [target("a", {"backup.enable": "true"}, (other,))])

    assert not job.ok
    assert "- db:/sources/db:ro" in job.problems[0]


def test_unmatched_mount_is_read_in_a_helper_container_by_default(make_config: ConfigFactory) -> None:
    other = Mount("volume", "/var/lib/db", "", "db", False)

    [job] = jobs(make_config(), [target("a", {"backup.enable": "true"}, (other,))])

    assert job.ok, job.problems
    assert job.mounts is not None
    assert job.mounts.helper == "id-a"
    assert [(s.target_path, s.local_path) for s in job.mounts.sources] == [("/var/lib/db", "/backup-data/var/lib/db")]


def test_mounts_of_the_backup_container_are_used_when_they_have_all_the_data(make_config: ConfigFactory) -> None:
    [job] = jobs(make_config(), [target("a", {"backup.enable": "true"}, (UPLOADS,))])

    assert job.mounts is not None
    assert job.mounts.helper is None


def test_the_mounts_setting_is_read_from_the_environment(make_config: ConfigFactory) -> None:
    assert make_config().mounts.value == "auto"
    assert make_config(env={"BACKUP_MOUNTS": "manual"}).mounts.value == "manual"


def test_dump_needs_no_mounts(make_config: ConfigFactory) -> None:
    other = Mount("volume", "/var/lib/db", "", "db", False)

    [job] = jobs(
        make_config(), [target("a", {"backup.enable": "true", "backup.stdin.preset": "postgres"}, (other,))], own=None
    )

    assert job.ok, job.problems


def test_unknown_own_container_is_a_problem_for_file_jobs(make_config: ConfigFactory) -> None:
    [job] = jobs(make_config(), [target("a", {"backup.enable": "true"}, (UPLOADS,))], own=None)

    assert "the data can't be read: not in a container" in job.problems[0]


def test_duplicate_names(make_config: ConfigFactory) -> None:
    labels = {"backup.enable": "true", "backup.name": "same", "backup.paths": "/var/www/uploads"}

    first, second = jobs(make_config(), [target("a", labels, (UPLOADS,)), target("b", labels, (UPLOADS,))])

    assert not first.ok
    assert "used 2 times" in first.problems[-1]
    assert not second.ok


def test_yaml_job(make_config: ConfigFactory) -> None:
    config = make_config(
        "jobs:\n  defaults:\n    schedule: '@daily'\n    locations: [a]\n"
        "  legacy:\n    container: legacy-1\n    paths: [/var/www/uploads]\n"
        "  gone:\n    container: gone-1\n"
        "locations:\n  a:\n    repository: /r\n    password: x\n"
    )
    legacy = target("legacy-1", {}, (UPLOADS,))

    legacy_job, gone_job = jobs(config, [], {"legacy-1": legacy})

    assert legacy_job.ok, legacy_job.problems
    assert legacy_job.name == "legacy"
    assert legacy_job.origin == "yaml jobs.legacy"
    assert not gone_job.ok
    assert "container 'gone-1' doesn't exist" in gone_job.problems[0]


def test_yaml_job_for_a_labelled_container(make_config: ConfigFactory) -> None:
    config = make_config(
        "jobs:\n  defaults:\n    schedule: '@daily'\n  dup:\n    container: a\n"
        "locations:\n  a:\n    repository: /r\n    password: x\n"
    )
    labelled = target("a", {"backup.enable": "true"}, (UPLOADS,))

    _, yaml_job = jobs(config, [labelled], {"a": labelled})

    assert "already a job through its labels" in yaml_job.problems[0]


def test_stop_with_needs_a_compose_project(make_config: ConfigFactory) -> None:
    labels = {
        "backup.enable": "true",
        "backup.stop": "true",
        "backup.stop.with": "app",
        "backup.paths": "/var/www/uploads",
    }

    [alone] = jobs(make_config(), [target("plain", labels, (UPLOADS,))])
    [composed] = jobs(make_config(), [target("shop-db-1", labels, (UPLOADS,), service="db")])

    assert "names services of a Compose project, and plain isn't part of one" in alone.problems[0]
    assert composed.ok, composed.problems


def test_job_defaults_apply_to_label_jobs_and_entries(make_config: ConfigFactory) -> None:
    config = make_config(
        "jobs:\n  defaults:\n    schedule: '@daily'\n    exclude: ['*.tmp']\n  legacy:\n    container: legacy-1\n"
        "    paths: [/var/www/uploads]\n    exclude: ['*.log']\n"
        "locations:\n  a:\n    repository: /r\n    password: x\n",
        env={"BACKUP_JOBS": "defaults:\n  schedule: '@hourly'\n"},
    )
    labelled = target("web", {"backup.enable": "true", "backup.paths": "/var/www/uploads"}, (UPLOADS,))
    legacy = target("legacy-1", {}, (UPLOADS,))

    label_job, entry_job = jobs(config, [labelled], {"legacy-1": legacy})

    for job in (label_job, entry_job):
        assert job.settings is not None, job.problems
        # the variable beats the file, per key
        assert (str(job.settings.schedule.value), job.settings.schedule.source) == (
            "@hourly",
            "env BACKUP_JOBS defaults.schedule",
        )
    assert label_job.settings is not None
    assert label_job.settings.exclude is not None
    assert label_job.settings.exclude.value == ("*.tmp",)
    assert entry_job.settings is not None
    assert entry_job.settings.exclude is not None
    assert entry_job.settings.exclude.value == ("*.log",)


def test_yaml_job_in_the_variable_overrides_a_key_of_the_file(make_config: ConfigFactory) -> None:
    config = make_config(
        "jobs:\n  defaults:\n    schedule: '@daily'\n  legacy:\n    container: legacy-1\n    paths: [/a]\n"
        "locations:\n  a:\n    repository: /r\n    password: x\n",
        env={"BACKUP_JOBS": "legacy:\n  paths: [/var/www/uploads]\n"},
    )

    assert config.jobs["legacy"].container == "legacy-1"
    paths = config.jobs["legacy"].layer.get("paths")
    assert paths is not None
    assert paths.value == ("/var/www/uploads",)
