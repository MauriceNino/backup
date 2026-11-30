"""Finding the jobs of this host: the Docker containers with labels, and the jobs of `BACKUP_JOBS` and the YAML file."""

from collections.abc import Mapping
from dataclasses import dataclass

from backup.config.model import GlobalConfig
from backup.docker.client import DockerSource, DockerUnavailableError
from backup.jobs import Job, build_jobs


def discover_jobs(config: GlobalConfig, source: DockerSource) -> list[Job]:
    labelled = source.labelled(include_stopped=config.include_stopped.value)
    own, own_error = source.own()
    return build_jobs(config, labelled, own, own_error, source.find)


@dataclass
class Discovery:
    """What Docker says. Commands that only read backups work without it: `source` and `jobs` are then None, and `error`
    says why."""

    source: DockerSource | None
    jobs: list[Job] | None
    error: str | None = None

    def job(self, name: str) -> Job | None:
        return next((job for job in self.jobs or [] if job.name == name), None)

    def close(self) -> None:
        if self.source is not None:
            self.source.close()


def try_discover(config: GlobalConfig, env: Mapping[str, str]) -> Discovery:
    try:
        source = DockerSource(env)
        return Discovery(source, discover_jobs(config, source))
    except DockerUnavailableError as error:
        return Discovery(None, None, str(error))
