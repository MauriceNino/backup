"""The keys of a job, shared by labels, `BACKUP_JOBS` and the YAML file, and the layers they come from."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from pydantic import TypeAdapter, ValidationError

from backup.config.types import (
    FileExtensionType,
    ListType,
    Mode,
    NameType,
    OnError,
    PathListType,
    RetentionType,
    ScheduleType,
    StdinPresetType,
    TextType,
    UrlType,
)
from backup.errors import ConfigError


@dataclass(frozen=True)
class KeySpec:
    name: str
    adapter: TypeAdapter[Any]
    # May be set in the job defaults (`jobs.defaults`)
    inheritable: bool = False
    # Also exists per location: `<key>.<location>`
    per_location: bool = False
    # Exists without a location (`mode` and `on-error` only exist per location)
    plain: bool = True


def _spec(name: str, type_: Any, **flags: bool) -> KeySpec:
    return KeySpec(name, TypeAdapter(type_), **flags)


KEYS: dict[str, KeySpec] = {
    spec.name: spec
    for spec in (
        _spec("enable", bool),
        # Not inheritable: every job that can be started over the API opts in on its own
        _spec("allow-api", bool),
        _spec("name", NameType),
        _spec("container", TextType),
        _spec("schedule", ScheduleType, inheritable=True, per_location=True),
        _spec("locations", ListType, inheritable=True),
        _spec("retention", RetentionType, inheritable=True, per_location=True),
        _spec("mode", Mode, per_location=True, plain=False),
        _spec("on-error", OnError, per_location=True, plain=False),
        _spec("paths", PathListType),
        _spec("exclude", ListType, inheritable=True),
        _spec("stop", bool, inheritable=True),
        _spec("stop.with", ListType, inheritable=True),
        _spec("stdin.preset", StdinPresetType),
        _spec("stdin.command", TextType),
        _spec("stdin.restore", TextType),
        _spec("stdin.file-extension", FileExtensionType),
        _spec("pre", TextType, inheritable=True),
        _spec("post", TextType, inheritable=True),
        _spec("final", TextType, inheritable=True),
        _spec("ping", UrlType, inheritable=True),
    )
}

LABEL_PREFIX = "backup."


@dataclass(frozen=True)
class KeyRef:
    """`retention.s3` is `KeyRef("retention", "s3")`, `schedule` is `KeyRef("schedule", None)`."""

    base: str
    location: str | None = None

    def __str__(self) -> str:
        return self.base if self.location is None else f"{self.base}.{self.location}"


def parse_key(raw: str) -> KeyRef:
    """Parse a key without its prefix. `_` and `-` are the same in the key name, so `on_error.s3` works too."""
    for name in sorted(KEYS, key=len, reverse=True):
        spec = KEYS[name]
        head = raw[: len(name)].replace("_", "-")
        if head != name:
            continue
        rest = raw[len(name) :]
        if rest == "" and spec.plain:
            return KeyRef(name)
        if rest.startswith(".") and len(rest) > 1 and spec.per_location:
            return KeyRef(name, rest[1:])
    raise ConfigError(f"unknown key {raw!r}")


@dataclass(frozen=True)
class Value[T]:
    """A setting with the place it came from, like `label backup.schedule` or `yaml jobs.defaults.retention`."""

    value: T
    source: str


def parse_value(ref: KeyRef, raw: object) -> object:
    """Validate `raw` against the type of the key, raise a ConfigError with a readable message."""
    try:
        return KEYS[ref.base].adapter.validate_python(raw)
    except ValidationError as error:
        message = error.errors()[0]["msg"].removeprefix("Value error, ")
        raise ConfigError(message) from None


@dataclass
class Layer:
    """The settings of one source (the labels of a container, the job defaults in `BACKUP_JOBS`, ...), parsed."""

    values: dict[KeyRef, Value[Any]] = field(default_factory=lambda: {})

    def set(self, ref: KeyRef, raw: object, source: str) -> None:
        self.values[ref] = Value(parse_value(ref, raw), source)

    def get(self, base: str, location: str | None = None) -> Value[Any] | None:
        return self.values.get(KeyRef(base, location))

    def locations(self) -> Iterator[str]:
        seen: set[str] = set()
        for ref in self.values:
            if ref.location and ref.location not in seen:
                seen.add(ref.location)
                yield ref.location
