"""Read the configuration of the backup container from the YAML file and `BACKUP_*` environment variables."""

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, cast

import yaml
from pydantic import BeforeValidator, TypeAdapter, ValidationError

from backup.config.keys import KEYS, KeyRef, Layer, Value, parse_key
from backup.config.model import LOCATION_FIELDS, GlobalConfig, Location, LocationConfig, YamlJob
from backup.config.types import ListType, NotifyOn, parse_location_name, split_list
from backup.errors import ConfigError, ConfigProblems

DEFAULT_CONFIG_FILE = "/config/backup.yml"
DEFAULT_STATE_DIR = "/state"
ENV_PREFIX = "BACKUP_"

_TOP_LEVEL = (
    "defaults",
    "locations",
    "notifications",
    "jobs",
    "concurrency",
    "include_stopped",
    "state_dir",
    "overdue_factor",
)
_RESERVED_ENV = (
    "CONFIG",
    "CONCURRENCY",
    "INCLUDE_STOPPED",
    "STATE_DIR",
    "OVERDUE_FACTOR",
    "NOTIFICATIONS_URLS",
    "NOTIFICATIONS_ON",
)
_LOCATION_ENV = re.compile(r"LOCATION_(?P<name>.+?)_ENV_(?P<var>.+)")


class _YamlLoader(yaml.SafeLoader):
    """YAML 1.2 booleans: only `true` and `false`. PyYAML also turns `on`, `off`, `yes` and `no` into booleans, which
    breaks keys like `notifications: on:` and job names like `off`."""


_YamlLoader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:bool"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_YamlLoader.add_implicit_resolver(  # pyright: ignore[reportUnknownMemberType]
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF")
)

_int = TypeAdapter(int)
_bool = TypeAdapter(bool)
_float = TypeAdapter(float)
_str = TypeAdapter(str)
_urls = TypeAdapter(ListType)
_notify_on = TypeAdapter(Annotated[tuple[NotifyOn, ...], BeforeValidator(split_list)])


def env_name(base: str) -> str:
    """`stop.with` is set with `BACKUP_STOP_WITH`."""
    return ENV_PREFIX + base.upper().replace("-", "_").replace(".", "_")


def _is_file_variable(name: str) -> bool:
    """`BACKUP_X_FILE` reads the value of `BACKUP_X` from a file, unless it is a setting by itself."""
    if not name.startswith(ENV_PREFIX) or not name.endswith("_FILE"):
        return False
    rest = name[len(ENV_PREFIX) :]
    return not (rest.endswith("_PASSWORD_FILE") and rest.startswith("LOCATION_")) and "_ENV_" not in rest


def resolve_file_variables(env: Mapping[str, str], problems: list[str]) -> dict[str, str]:
    result = {k: v for k, v in env.items() if not _is_file_variable(k)}
    for name, path in env.items():
        if not _is_file_variable(name):
            continue
        target = name.removesuffix("_FILE")
        if target in env:
            problems.append(f"{name}: {target} is set as well, use only one of them")
            continue
        try:
            result[target] = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
        except OSError as error:
            problems.append(f"{name}: can't read {path}: {error.strerror}")
    return result


def _read_yaml(env: Mapping[str, str], problems: list[str]) -> tuple[str | None, dict[str, Any]]:
    explicit = env.get(ENV_PREFIX + "CONFIG")
    path = Path(explicit or DEFAULT_CONFIG_FILE)
    if not path.is_file():
        if explicit:
            problems.append(f"{ENV_PREFIX}CONFIG: {path} doesn't exist")
        return None, {}
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_YamlLoader)  # noqa: S506
    except (OSError, yaml.YAMLError) as error:
        problems.append(f"{path}: {error}")
        return str(path), {}
    if data is None:
        return str(path), {}
    if not isinstance(data, dict):
        problems.append(f"{path}: expected a mapping at the top level")
        return str(path), {}
    document = cast("dict[str, Any]", data)
    for key in document:
        if key not in _TOP_LEVEL:
            problems.append(f"{path}: unknown top-level key {key!r}, expected one of {', '.join(_TOP_LEVEL)}")
    return str(path), document


def _mapping(value: object, where: str, problems: list[str]) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        problems.append(f"{where}: expected a mapping")
        return {}
    return {str(k): v for k, v in cast("dict[object, Any]", value).items()}


def layer_from_mapping(
    items: Mapping[str, Any], source: str, problems: list[str], *, inheritable_only: bool = False
) -> Layer:
    """`source` is the text in front of the key in messages and in `backup config`, like `yaml defaults`."""
    layer = Layer()
    for key, raw in items.items():
        where = f"{source}.{key}"
        try:
            ref = parse_key(key)
            if inheritable_only:
                if ref.location is not None:
                    raise ConfigError(
                        f"{key} can't be a default, set it on the location instead (or on a job as backup.{key})"
                    )
                if not KEYS[ref.base].inheritable:
                    raise ConfigError(f"{ref.base} can't be a default, it only exists on a job")
            layer.set(ref, raw, where)
        except ConfigError as error:
            problems.append(f"{where}: {error}")
    return layer


def _defaults(yaml_defaults: dict[str, Any], env: Mapping[str, str], problems: list[str]) -> Layer:
    layer = layer_from_mapping(yaml_defaults, "yaml defaults", problems, inheritable_only=True)
    for spec in KEYS.values():
        if spec.inheritable and (raw := env.get(env_name(spec.name))) is not None:
            try:
                layer.set(KeyRef(spec.name), raw, f"env {env_name(spec.name)}")
            except ConfigError as error:
                problems.append(f"{env_name(spec.name)}: {error}")
    return layer


def _split_location_env(rest: str) -> tuple[str, str] | None:
    """`LOCATION_S3_PRUNE_SCHEDULE` is the field `prune_schedule` of the location `s3`."""
    if match := _LOCATION_ENV.fullmatch(rest):
        return match["name"].lower(), f"env.{match['var']}"
    upper = rest.upper()
    for name in sorted(LOCATION_FIELDS, key=len, reverse=True):
        suffix = f"_{name.upper()}"
        if upper.startswith("LOCATION_") and upper.endswith(suffix) and len(rest) > len("LOCATION_") + len(suffix):
            return rest[len("LOCATION_") : -len(suffix)].lower(), name
    return None


def _locations(
    yaml_locations: dict[str, Any], env: Mapping[str, str], problems: list[str]
) -> dict[str, LocationConfig]:
    raw: dict[str, dict[str, object]] = {}
    sources: dict[str, dict[str, str]] = {}

    def put(location: str, key: str, value: object, source: str) -> None:
        if key.startswith("env."):
            raw.setdefault(location, {}).setdefault("env", {})
            cast("dict[str, object]", raw[location]["env"])[key[4:]] = value
        else:
            raw.setdefault(location, {})[key] = value
        sources.setdefault(location, {})[key] = source

    for name, entry in yaml_locations.items():
        fields = _mapping(entry, f"yaml locations.{name}", problems)
        raw.setdefault(name, {})
        for key, value in fields.items():
            field_name = key.replace("-", "_")
            if field_name == "env":
                for var, var_value in _mapping(value, f"yaml locations.{name}.env", problems).items():
                    put(name, f"env.{var}", var_value, f"yaml locations.{name}.env.{var}")
            elif field_name in LOCATION_FIELDS:
                put(name, field_name, value, f"yaml locations.{name}.{key}")
            else:
                problems.append(f"yaml locations.{name}: unknown key {key!r}")

    for var, value in env.items():
        if not var.startswith(ENV_PREFIX + "LOCATION_"):
            continue
        parts = _split_location_env(var[len(ENV_PREFIX) :])
        if parts is None:
            problems.append(f"{var}: unknown location setting")
            continue
        put(parts[0], parts[1], value, f"env {var}")

    result: dict[str, LocationConfig] = {}
    for name, fields in raw.items():
        try:
            parse_location_name(name)
        except ValueError as error:
            problems.append(f"location {name}: {error}")
            continue
        try:
            location = Location.model_validate(fields)
        except ValidationError as error:
            for item in error.errors():
                key = str(item["loc"][0]) if item["loc"] else "?"
                where = sources.get(name, {}).get(key) or f"location {name}"
                message = "is required" if item["type"] == "missing" else item["msg"].removeprefix("Value error, ")
                problems.append(f"{where}: {key} {message}" if item["type"] == "missing" else f"{where}: {message}")
            continue
        if location.password and location.password_file:
            problems.append(f"location {name}: set either password or password_file, not both")
        has_restic_password = any(k.startswith("RESTIC_PASSWORD") for k in location.env)
        if not (location.password or location.password_file or has_restic_password):
            problems.append(f"location {name}: no password, set password_file (or password)")
        result[name] = LocationConfig(name, location, sources.get(name, {}))
    return result


def _parse_single[T](adapter: TypeAdapter[T], raw: object, default: T, where: str, problems: list[str]) -> Value[T]:
    try:
        return Value(adapter.validate_python(raw), where)
    except ValidationError as error:
        problems.append(f"{where}: {error.errors()[0]['msg'].removeprefix('Value error, ')}")
        return Value(default, "built-in default")


def _yaml_jobs(entries: dict[str, Any], problems: list[str]) -> dict[str, YamlJob]:
    jobs: dict[str, YamlJob] = {}
    for name, entry in entries.items():
        source = f"yaml jobs.{name}"
        items = _mapping(entry, source, problems)
        container = items.pop("container", None)
        if not isinstance(container, str) or not container:
            problems.append(f"{source}: container is required, the name of the container to back up")
            continue
        if "name" in items:
            problems.append(f"{source}: name is the key of the job, remove it")
            items.pop("name")
        enabled = True
        if "enable" in items:
            enabled = _parse_single(_bool, items.pop("enable"), True, f"{source}.enable", problems).value
        layer = layer_from_mapping(items, source, problems)
        jobs[str(name)] = YamlJob(str(name), container, enabled, layer, source)
    return jobs


def load_global_config(env: Mapping[str, str]) -> GlobalConfig:
    """Raises `ConfigProblems` with everything that is wrong."""
    problems: list[str] = []
    env = resolve_file_variables(env, problems)
    file, document = _read_yaml(env, problems)

    defaults = _defaults(_mapping(document.get("defaults"), "yaml defaults", problems), env, problems)
    locations = _locations(_mapping(document.get("locations"), "yaml locations", problems), env, problems)

    notifications = _mapping(document.get("notifications"), "yaml notifications", problems)
    for key in notifications:
        if key not in ("urls", "on"):
            problems.append(f"yaml notifications: unknown key {key!r}, expected urls or on")
    urls = Value((), "built-in default")
    notify_on: Value[tuple[NotifyOn, ...]] = Value(("failure",), "built-in default")
    if "urls" in notifications:
        urls = _parse_single(_urls, notifications["urls"], (), "yaml notifications.urls", problems)
    if "on" in notifications:
        notify_on = _parse_single(_notify_on, notifications["on"], ("failure",), "yaml notifications.on", problems)
    if (raw := env.get(ENV_PREFIX + "NOTIFICATIONS_URLS")) is not None:
        urls = _parse_single(_urls, raw, (), "env BACKUP_NOTIFICATIONS_URLS", problems)
    if (raw := env.get(ENV_PREFIX + "NOTIFICATIONS_ON")) is not None:
        notify_on = _parse_single(_notify_on, raw, ("failure",), "env BACKUP_NOTIFICATIONS_ON", problems)

    concurrency: Value[int] = Value(1, "built-in default")
    if "concurrency" in document:
        concurrency = _parse_single(_int, document["concurrency"], 1, "yaml concurrency", problems)
    if (raw := env.get(ENV_PREFIX + "CONCURRENCY")) is not None:
        concurrency = _parse_single(_int, raw, 1, "env BACKUP_CONCURRENCY", problems)
    if concurrency.value < 1:
        problems.append(f"{concurrency.source}: concurrency has to be at least 1")

    include_stopped: Value[bool] = Value(False, "built-in default")
    if "include_stopped" in document:
        include_stopped = _parse_single(_bool, document["include_stopped"], False, "yaml include_stopped", problems)
    if (raw := env.get(ENV_PREFIX + "INCLUDE_STOPPED")) is not None:
        include_stopped = _parse_single(_bool, raw, False, "env BACKUP_INCLUDE_STOPPED", problems)

    state_dir: Value[str] = Value(DEFAULT_STATE_DIR, "built-in default")
    if "state_dir" in document:
        state_dir = _parse_single(_str, document["state_dir"], DEFAULT_STATE_DIR, "yaml state_dir", problems)
    if (raw := env.get(ENV_PREFIX + "STATE_DIR")) is not None:
        state_dir = Value(raw, "env BACKUP_STATE_DIR")

    overdue_factor: Value[float] = Value(2.0, "built-in default")
    if "overdue_factor" in document:
        overdue_factor = _parse_single(_float, document["overdue_factor"], 2.0, "yaml overdue_factor", problems)
    if (raw := env.get(ENV_PREFIX + "OVERDUE_FACTOR")) is not None:
        overdue_factor = _parse_single(_float, raw, 2.0, "env BACKUP_OVERDUE_FACTOR", problems)
    if overdue_factor.value < 1:
        problems.append(f"{overdue_factor.source}: overdue_factor has to be at least 1")

    jobs = _yaml_jobs(_mapping(document.get("jobs"), "yaml jobs", problems), problems)

    warnings: list[str] = []
    known = {env_name(spec.name) for spec in KEYS.values() if spec.inheritable}
    known |= {ENV_PREFIX + name for name in _RESERVED_ENV}
    for var in sorted(env):
        if var.startswith(ENV_PREFIX) and var not in known and not var.startswith(ENV_PREFIX + "LOCATION_"):
            warnings.append(f"{var}: unknown environment variable, ignored")

    if default_locations := defaults.get("locations"):
        problems += [
            f"{default_locations.source}: unknown location {name!r}"
            for name in default_locations.value
            if name not in locations
        ]

    if problems:
        raise ConfigProblems(problems)
    return GlobalConfig(
        config_file=file,
        defaults=defaults,
        locations=locations,
        notification_urls=urls,
        notify_on=notify_on,
        concurrency=concurrency,
        include_stopped=include_stopped,
        state_dir=state_dir,
        overdue_factor=overdue_factor,
        jobs=jobs,
        warnings=warnings,
    )
