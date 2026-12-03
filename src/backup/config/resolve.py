"""Merge the settings of a job with the job defaults and its locations.

From lowest to highest priority, per key:

1. The built-in default.
2. `jobs.defaults`: in the YAML file, then in `BACKUP_JOBS`.
3. The job: labels, or its entry in `jobs` (the YAML file, then `BACKUP_JOBS`).
4. The location's own settings (`retention`, `schedule`, `mode`, `on_error`), for that location.
5. The per-location keys of the job (`backup.retention.s3`), for that location.

The schedule of a job is its own key. A location with its own schedule (4 or 5) is served on that schedule on top of it.
"""

from dataclasses import dataclass
from typing import Any

from backup.config.keys import Layer, Value
from backup.config.model import GlobalConfig, LocationConfig
from backup.config.types import NAME_PATTERN, Mode, OnError, Retention, Schedule
from backup.errors import ConfigError
from backup.hooks import parse_hooks
from backup.restic import copy_conflicts

BUILT_IN = "built-in default"


def pick[T](*candidates: Value[T] | None) -> Value[T] | None:
    """The first one that is set, candidates go from highest to lowest priority."""
    return next((c for c in candidates if c is not None), None)


@dataclass(frozen=True)
class JobLocation:
    """The effective settings of a job for one of its locations."""

    name: str
    primary: bool
    # Set when the location is served on its own schedule instead of the job's
    own_schedule: Value[Schedule] | None
    retention: Value[Retention] | None
    mode: Value[Mode]
    on_error: Value[OnError]


@dataclass(frozen=True)
class JobSettings:
    name: Value[str]
    schedule: Value[Schedule]
    locations: tuple[JobLocation, ...]
    locations_source: str
    paths: Value[tuple[str, ...]] | None
    exclude: Value[tuple[str, ...]] | None
    stop: Value[bool]
    stop_with: Value[tuple[str, ...]] | None
    stdin_preset: Value[str] | None
    stdin_command: Value[str] | None
    stdin_restore: Value[str] | None
    stdin_extension: Value[str] | None
    pre: Value[str] | None
    post: Value[str] | None
    final: Value[str] | None
    ping: Value[str] | None
    # Whether the job can be started over the API (`BACKUP_API_LISTEN`)
    allow_api: Value[bool]

    @property
    def is_stdin(self) -> bool:
        return self.stdin_preset is not None or self.stdin_command is not None

    @property
    def with_files(self) -> bool:
        """A stdin backup with `backup.paths`: the files are backed up too, in a snapshot of their own."""
        return self.is_stdin and self.paths is not None

    @property
    def sqlite_path(self) -> str | None:
        """The database file of the `sqlite:` preset, in the container."""
        preset = self.stdin_preset.value if self.stdin_preset else ""
        return preset.removeprefix("sqlite:") if preset.startswith("sqlite:") else None

    @property
    def file_paths(self) -> tuple[str, ...] | None:
        """The container paths of the file backup, None for every mount of the container. Empty without one."""
        if self.is_stdin:
            return self.paths.value if self.paths else ()
        return self.paths.value if self.paths else None

    @property
    def mount_paths(self) -> tuple[str, ...] | None:
        """The container paths that need a matching mount. None means every mount of the container."""
        files = self.file_paths
        if files is None:
            return None
        sqlite = self.sqlite_path
        return (*files, sqlite) if sqlite and sqlite not in files else files


def _location_value[T](config: LocationConfig, field: str, value: T | None) -> Value[T] | None:
    if value is None:
        return None
    return Value(value, config.sources.get(field, BUILT_IN))


def resolve_job(config: GlobalConfig, job: Layer, default_name: Value[str], problems: list[str]) -> JobSettings | None:
    """Returns None when the job can't be resolved. `problems` may already hold the problems of reading the job."""
    defaults = config.defaults

    def inherited(base: str) -> Value[Any] | None:
        return pick(job.get(base), defaults.get(base))

    name = pick(job.get("name")) or default_name
    if not NAME_PATTERN.fullmatch(name.value):
        problems.append(f"{name.source}: invalid job name {name.value!r}, set backup.name")

    schedule = inherited("schedule")
    if schedule is None:
        problems.append("no schedule: set backup.schedule on the container or schedule in the job defaults")

    configured = inherited("locations")
    if configured is None:
        if len(config.locations) == 1:
            configured = Value(tuple(config.locations), "the only location")
        else:
            problems.append("no locations: set backup.locations on the container or locations in the job defaults")
    location_names: tuple[str, ...] = configured.value if configured else ()
    if configured and not location_names:
        problems.append(f"{configured.source}: no locations")
    if len(set(location_names)) != len(location_names):
        problems.append(f"{configured.source if configured else 'locations'}: a location is listed twice")
    unknown = [n for n in location_names if n not in config.locations]
    if unknown:
        known = ", ".join(config.locations) or "none defined"
        problems.append(
            f"{configured.source if configured else 'locations'}: unknown location {unknown[0]!r} ({known})"
        )

    for ref, value in job.values.items():
        if ref.location is not None and ref.location not in location_names:
            problems.append(f"{value.source}: {ref.location!r} is not one of the locations of this job")

    job_locations: list[JobLocation] = []
    for index, location_name in enumerate(location_names):
        if location_name not in config.locations:
            continue
        lc = config.locations[location_name]
        loc = lc.location
        primary = index == 0
        job_locations.append(
            JobLocation(
                name=location_name,
                primary=primary,
                # The primary location is always served on the job's schedule
                own_schedule=None
                if primary
                else pick(job.get("schedule", location_name), _location_value(lc, "schedule", loc.schedule)),
                retention=pick(
                    job.get("retention", location_name),
                    _location_value(lc, "retention", loc.retention),
                    job.get("retention"),
                    defaults.get("retention"),
                ),
                mode=Value("direct", "primary location")
                if primary
                else pick(
                    job.get("mode", location_name),
                    Value(loc.mode, lc.sources.get("mode", BUILT_IN)),
                )
                or Value(loc.mode, BUILT_IN),
                on_error=pick(
                    job.get("on-error", location_name), Value(loc.on_error, lc.sources.get("on_error", BUILT_IN))
                )
                or Value(loc.on_error, BUILT_IN),
            )
        )

    if job_locations:
        primary_location = job_locations[0]
        if own := job.get("schedule", primary_location.name):
            problems.append(
                f"{own.source}: {primary_location.name} is the primary location, which is served on the job's "
                "schedule. Remove it, or list another location first."
            )
        source = config.locations[primary_location.name].location
        for other in job_locations[1:]:
            if other.mode.value != "copy":
                continue
            conflicts = copy_conflicts(source, config.locations[other.name].location)
            if conflicts:
                problems.append(
                    f"{other.mode.source}: {other.name} can't be a copy of {primary_location.name}: both set "
                    f"{', '.join(conflicts)} to different values, and restic copy has one set of credentials for both. "
                    f"Set backup.mode.{other.name}=direct (or mode: direct on the location)."
                )

    stop = inherited("stop") or Value(False, BUILT_IN)
    stop_with = inherited("stop.with")
    preset, command = job.get("stdin.preset"), job.get("stdin.command")
    restore, extension = job.get("stdin.restore"), job.get("stdin.file-extension")
    paths, exclude = job.get("paths"), inherited("exclude")

    if preset and command:
        problems.append(f"{preset.source} and {command.source} can't be combined, use one of them")
    # With backup.paths, a stdin backup and a file backup are made side by side. Without them, the stdin backup is all
    # there is, which is why an exclude needs the paths.
    exclude_own = job.get("exclude")
    if (preset or command) and exclude_own and not paths:
        problems.append(
            f"{exclude_own.source}: a stdin backup has no files to exclude. "
            "Set backup.paths to back up files next to it, or remove the exclude"
        )
    if restore and not (preset or command):
        problems.append(f"{restore.source}: only makes sense together with backup.stdin.preset or backup.stdin.command")
    if extension and not (preset or command):
        problems.append(
            f"{extension.source}: only makes sense together with backup.stdin.preset or backup.stdin.command"
        )
    if extension and preset and preset.value.startswith("sqlite:"):
        problems.append(f"{extension.source}: the sqlite preset keeps the name of the database file, remove it")
    if stop.value and (command or (preset and not preset.value.startswith("sqlite:"))):
        problems.append(
            f"{stop.source}: a stdin backup is made by running a command in the container, which has to be running. "
            "Remove backup.stop (the backup is consistent without it), or back up the files instead"
        )
    if stop_with and job.get("stop.with") and not stop.value:
        problems.append(f"{stop_with.source}: only used together with backup.stop=true")

    for phase_name, hook_value in (
        ("pre", inherited("pre")),
        ("post", inherited("post")),
        ("final", inherited("final")),
    ):
        if hook_value is not None:
            try:
                parse_hooks(phase_name, hook_value.value)  # pyright: ignore[reportArgumentType]
            except ConfigError as error:
                problems.append(f"{hook_value.source}: {error}")

    if problems or schedule is None or configured is None:
        return None
    return JobSettings(
        name=name,
        schedule=schedule,
        locations=tuple(job_locations),
        locations_source=configured.source,
        paths=paths,
        exclude=exclude,
        stop=stop,
        stop_with=stop_with,
        stdin_preset=preset,
        stdin_command=command,
        stdin_restore=restore,
        stdin_extension=extension,
        pre=inherited("pre"),
        post=inherited("post"),
        final=inherited("final"),
        ping=inherited("ping"),
        allow_api=job.get("allow-api") or Value(False, BUILT_IN),
    )
