"""Turn the configuration and the containers found on the host into jobs."""

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from backup.config.keys import Layer, Value
from backup.config.labels import layer_from_labels
from backup.config.model import GlobalConfig
from backup.config.resolve import JobSettings, resolve_job
from backup.mounts import MountPlan, plan_mounts
from backup.targets import Target


@dataclass(frozen=True)
class Job:
    """A job, or the reason it can't run. Jobs with problems are shown but never run."""

    name: str
    origin: str
    target: Target | None
    settings: JobSettings | None
    mounts: MountPlan | None
    problems: tuple[str, ...] = field(default_factory=tuple)

    @property
    def ok(self) -> bool:
        return not self.problems


def _default_name(target: Target) -> Value[str]:
    if target.project and target.service:
        return Value(target.default_job_name, "compose project and service")
    return Value(target.default_job_name, "container name")


def _build(
    config: GlobalConfig,
    default_name: Value[str],
    origin: str,
    target: Target | None,
    layer: Layer,
    own: Target | None,
    own_error: str | None,
    problems: list[str],
) -> Job:
    settings = resolve_job(config, layer, default_name, problems)
    plan: MountPlan | None = None
    if settings is not None and settings.stop_with and target is not None and target.project is None:
        problems.append(
            f"{settings.stop_with.source}: backup.stop.with names services of a Compose project, "
            f"and {target.name} isn't part of one"
        )
    if settings is not None and target is not None:
        paths = settings.mount_paths
        if paths == ():
            plan = MountPlan((), ())
        elif own is None:
            problems.append(f"the data can't be read: {own_error}")
        else:
            plan = plan_mounts(target.mounts, own.mounts, paths, target.id if config.mounts.value == "auto" else None)
            problems.extend(plan.problems)
    return Job(
        name=settings.name.value if settings else default_name.value,
        origin=origin,
        target=target,
        settings=settings,
        mounts=plan,
        problems=tuple(problems),
    )


def build_jobs(
    config: GlobalConfig,
    labelled: Iterable[Target],
    own: Target | None,
    own_error: str | None,
    find: Callable[[str], Target | None],
) -> list[Job]:
    """`labelled` are the containers with a `backup.enable` label, `find` looks a container up by name for the jobs of
    the YAML file. `own` is the backup container itself, None with `own_error` as the reason when it can't be found.
    """
    jobs: list[Job] = []

    for target in labelled:
        if not config.include_stopped.value and not target.running:
            continue
        problems: list[str] = []
        layer = layer_from_labels(target.labels, problems)
        enable = layer.get("enable")
        if enable is not None and not enable.value:
            continue
        jobs.append(_build(config, _default_name(target), "labels", target, layer, own, own_error, problems))

    for yaml_job in config.jobs.values():
        if not yaml_job.enabled:
            continue
        problems = []
        target = find(yaml_job.container)
        if target is None:
            problems.append(f"{yaml_job.source}: container {yaml_job.container!r} doesn't exist")
        elif any(job.target and job.target.id == target.id for job in jobs):
            problems.append(f"{yaml_job.source}: container {yaml_job.container!r} is already a job through its labels")
        jobs.append(
            _build(
                config,
                Value(yaml_job.name, yaml_job.source),
                yaml_job.source,
                target,
                yaml_job.layer,
                own,
                own_error,
                problems,
            )
        )

    counts = Counter(job.name for job in jobs)
    return [
        Job(
            job.name,
            job.origin,
            job.target,
            None if counts[job.name] > 1 else job.settings,
            job.mounts,
            (*job.problems, f"the job name {job.name!r} is used {counts[job.name]} times, set backup.name")
            if counts[job.name] > 1
            else job.problems,
        )
        for job in jobs
    ]
