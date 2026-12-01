"""The configuration of the backup container itself: locations, job defaults, notifications."""

from dataclasses import dataclass, field
from typing import Annotated, cast

from pydantic import BaseModel, BeforeValidator, ConfigDict

from backup.config.keys import Layer, Value
from backup.config.types import Mode, MountMode, NotifyOn, OnError, RetentionType, Schedule, ScheduleType


def _stringify(raw: object) -> object:
    """YAML turns `PORT: 9000` into a number, environment variables are always strings."""
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in cast("dict[object, object]", raw).items()}
    return raw


class Location(BaseModel):
    """A restic repository with its credentials and the defaults of everything that is backed up to it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repository: str
    password: str | None = None
    password_file: str | None = None
    # Only passed to restic (and rclone) for this location
    env: Annotated[dict[str, str], BeforeValidator(_stringify)] = {}
    # Variable name to the path of a file with its value. The loader reads the files and merges them into `env`.
    env_files: Annotated[dict[str, str], BeforeValidator(_stringify)] = {}
    mode: Mode = "copy"
    on_error: OnError = "fail"
    schedule: ScheduleType | None = None
    retention: RetentionType | None = None
    prune_schedule: ScheduleType = Schedule("@weekly")
    check_schedule: ScheduleType | None = None
    check_read_data_subset: str | None = None


LOCATION_FIELDS = tuple(Location.model_fields)


@dataclass(frozen=True)
class LocationConfig:
    name: str
    location: Location
    # Where each field came from. Fields that weren't set aren't in here and show as built-in defaults.
    sources: dict[str, str]


@dataclass(frozen=True)
class YamlJob:
    """A job of the `jobs:` section, for containers that can't carry labels."""

    name: str
    container: str
    enabled: bool
    layer: Layer
    source: str


@dataclass(frozen=True)
class GlobalConfig:
    config_file: str | None
    defaults: Layer
    locations: dict[str, LocationConfig]
    notification_urls: Value[tuple[str, ...]]
    notify_on: Value[tuple[NotifyOn, ...]]
    concurrency: Value[int]
    include_stopped: Value[bool]
    state_dir: Value[str]
    overdue_factor: Value[float]
    jobs: dict[str, YamlJob]
    warnings: list[str] = field(default_factory=lambda: [])
    # Where the API listens (host and port), None when it is off. It always comes with a token.
    api_listen: Value[tuple[str, int] | None] = field(default_factory=lambda: Value(None, "built-in default"))
    api_token: Value[str | None] = field(default_factory=lambda: Value(None, "built-in default"))
    mounts: Value[MountMode] = field(default_factory=lambda: Value("auto", "built-in default"))

    def location_names(self) -> list[str]:
        return list(self.locations)
