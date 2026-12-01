"""Value types of the configuration, and the parsers that turn labels, env vars and YAML values into them."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Literal, cast

from croniter import croniter
from pydantic import BeforeValidator, PlainValidator

Mode = Literal["copy", "direct"]
OnError = Literal["fail", "warn"]
NotifyOn = Literal["failure", "warning", "success"]
# How the backup container gets at the data of the containers it backs up: `auto` reads what it mounts itself and
# otherwise starts a helper container with the mounts of the target, `manual` only reads what it mounts itself
MountMode = Literal["auto", "manual"]

MOUNT_MODES: tuple[MountMode, ...] = ("auto", "manual")
MODES: tuple[Mode, ...] = ("copy", "direct")
ON_ERRORS: tuple[OnError, ...] = ("fail", "warn")
NOTIFY_ON: tuple[NotifyOn, ...] = ("failure", "warning", "success")

NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
LOCATION_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]*")

_CRON_ALIASES = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}
_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_DURATION_PART = re.compile(r"(\d+)([smhd])")
_SCHEDULE_HELP = (
    "expected a cron expression (5 fields), @hourly, @daily, @weekly, @monthly, @yearly or @every <duration>"
)


def parse_duration(text: str) -> timedelta:
    """`6h`, `90s`, `1h30m`: one or more `<number><s|m|h|d>` parts."""
    text = text.strip()
    parts = _DURATION_PART.findall(text)
    if not parts or "".join(f"{n}{u}" for n, u in parts) != text:
        raise ValueError(f"invalid duration {text!r}, expected for example 6h, 90m or 1h30m")
    seconds = sum(int(n) * _DURATION_UNITS[u] for n, u in parts)
    if seconds <= 0:
        raise ValueError("a duration has to be longer than zero")
    return timedelta(seconds=seconds)


@dataclass(frozen=True)
class Schedule:
    """A cron expression (with the usual `@` aliases) or a fixed interval (`@every 6h`)."""

    expression: str
    interval: timedelta | None = None

    @classmethod
    def parse(cls, raw: object) -> "Schedule":
        if isinstance(raw, Schedule):
            return raw
        if not isinstance(raw, str):
            raise ValueError(_SCHEDULE_HELP)
        text = " ".join(raw.split())
        if text.lower().startswith("@every"):
            return cls(text, parse_duration(text[len("@every") :]))
        cron = _CRON_ALIASES.get(text.lower(), text)
        if len(cron.split()) != 5 or not croniter.is_valid(cron):  # pyright: ignore[reportUnknownMemberType]
            raise ValueError(f"invalid schedule {text!r}, {_SCHEDULE_HELP}")
        return cls(text)

    @property
    def cron(self) -> str | None:
        return None if self.interval else _CRON_ALIASES.get(self.expression.lower(), self.expression)

    def next_after(self, after: datetime) -> datetime:
        """The next run after `after`. Fixed intervals count from `after`: the last run, or the start."""
        if self.interval:
            return after + self.interval
        assert self.cron is not None
        return croniter(self.cron, after).get_next(datetime)  # pyright: ignore[reportUnknownMemberType]

    def __str__(self) -> str:
        return self.expression


_RETENTION_COUNTS = ("last", "hourly", "daily", "weekly", "monthly", "yearly")
_WITHIN = re.compile(r"(?:\d+[ymdh])+")
_RETENTION_HELP = "expected a list like daily=3,weekly=2 (keys: last, hourly, daily, weekly, monthly, yearly, within)"


@dataclass(frozen=True)
class Retention:
    """What `restic forget` keeps. All unset means keep everything."""

    last: int | None = None
    hourly: int | None = None
    daily: int | None = None
    weekly: int | None = None
    monthly: int | None = None
    yearly: int | None = None
    within: str | None = None

    @classmethod
    def parse(cls, raw: object) -> "Retention":
        if isinstance(raw, Retention):
            return raw
        if isinstance(raw, str):
            pairs: list[tuple[str, object]] = []
            for item in (p.strip() for line in raw.splitlines() for p in line.split(",")):
                if not item:
                    continue
                key, sep, value = item.partition("=")
                if not sep:
                    raise ValueError(f"invalid entry {item!r}, {_RETENTION_HELP}")
                pairs.append((key.strip(), value.strip()))
        elif isinstance(raw, Mapping):
            pairs = [(str(k), v) for k, v in cast("Mapping[object, object]", raw).items()]
        else:
            raise ValueError(_RETENTION_HELP)

        values: dict[str, int | str] = {}
        for key, value in pairs:
            if key in values:
                raise ValueError(f"{key} is set twice")
            if key == "within":
                if not isinstance(value, str) or not _WITHIN.fullmatch(value):
                    raise ValueError(f"invalid within={value!r}, expected for example 30d, 12h or 1y6m")
                values[key] = value
            elif key in _RETENTION_COUNTS:
                try:
                    count = int(str(value))
                except ValueError:
                    raise ValueError(f"{key} has to be a whole number, got {value!r}") from None
                if count < 1:
                    raise ValueError(f"{key} has to be at least 1, got {count}")
                values[key] = count
            else:
                raise ValueError(f"unknown retention key {key!r}, {_RETENTION_HELP}")
        return cls(**values)  # pyright: ignore[reportArgumentType]

    @property
    def is_empty(self) -> bool:
        return not any(getattr(self, key) for key in (*_RETENTION_COUNTS, "within"))

    def restic_args(self) -> list[str]:
        args: list[str] = []
        for key in _RETENTION_COUNTS:
            if (count := getattr(self, key)) is not None:
                args += [f"--keep-{key}", str(count)]
        if self.within:
            args += ["--keep-within", self.within]
        return args

    def __str__(self) -> str:
        parts = [f"{key}={getattr(self, key)}" for key in (*_RETENTION_COUNTS, "within") if getattr(self, key)]
        return ",".join(parts) or "keep everything"


def split_list(raw: object) -> object:
    """Comma- or newline-separated string, or a YAML list."""
    if isinstance(raw, str):
        return tuple(item for line in raw.splitlines() for part in line.split(",") if (item := part.strip()))
    if isinstance(raw, (list, tuple)):
        return tuple(str(item) for item in cast("list[object]", raw))
    return raw


def to_text(raw: object) -> object:
    """Scalars become strings (YAML turns `123` and `true` into numbers and booleans), lists become lines."""
    if isinstance(raw, (list, tuple)):
        return "\n".join(str(item) for item in cast("list[object]", raw))
    if isinstance(raw, (int, float)):
        return str(raw)
    return raw


def parse_name(raw: object) -> str:
    if not isinstance(raw, str) or not NAME_PATTERN.fullmatch(raw):
        raise ValueError(f"invalid name {raw!r}, use letters, digits, '.', '_' and '-'")
    return raw


def parse_location_name(raw: str) -> str:
    if not LOCATION_PATTERN.fullmatch(raw):
        raise ValueError(f"invalid location name {raw!r}, use lowercase letters, digits, '_' and '-'")
    return raw


def parse_stdin_preset(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("expected mariadb, mysql, postgres or sqlite:<path>")
    value = raw.strip()
    if value in ("mariadb", "mysql", "postgres"):
        return value
    if value.startswith("sqlite:") and value[len("sqlite:") :].startswith("/"):
        return value
    raise ValueError(f"unknown stdin preset {value!r}, expected mariadb, mysql, postgres or sqlite:<absolute path>")


_EXTENSION_PATTERN = re.compile(r"[A-Za-z0-9]+(\.[A-Za-z0-9]+)*")


def parse_file_extension(raw: object) -> str:
    """`sql`, `.sql` and `tar.gz` are fine, the leading dot is dropped."""
    value = raw.strip().removeprefix(".") if isinstance(raw, str) else ""
    if not _EXTENSION_PATTERN.fullmatch(value):
        raise ValueError(f"invalid file extension {raw!r}, use letters and digits, like sql or tar.gz")
    return value


def parse_url(raw: object) -> str:
    if not isinstance(raw, str) or not re.match(r"https?://\S+$", raw.strip()):
        raise ValueError("expected an http:// or https:// URL")
    return raw.strip()


def parse_abs_paths(raw: object) -> tuple[str, ...]:
    items = split_list(raw)
    if not isinstance(items, tuple):
        raise ValueError("expected a list of absolute paths")
    paths: list[str] = []
    for item in cast("tuple[str, ...]", items):
        if not item.startswith("/"):
            raise ValueError(f"path {item!r} is not absolute")
        paths.append(item.rstrip("/") or "/")
    return tuple(paths)


ScheduleType = Annotated[Schedule, PlainValidator(Schedule.parse)]
RetentionType = Annotated[Retention, PlainValidator(Retention.parse)]
ListType = Annotated[tuple[str, ...], BeforeValidator(split_list)]
PathListType = Annotated[tuple[str, ...], PlainValidator(parse_abs_paths)]
TextType = Annotated[str, BeforeValidator(to_text)]
NameType = Annotated[str, PlainValidator(parse_name)]
StdinPresetType = Annotated[str, PlainValidator(parse_stdin_preset)]
FileExtensionType = Annotated[str, PlainValidator(parse_file_extension)]
UrlType = Annotated[str, PlainValidator(parse_url)]
