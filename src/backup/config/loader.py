"""Read the configuration of the backup container from `BACKUP_*` environment variables and the optional YAML file."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, cast

import yaml
from pydantic import BeforeValidator, TypeAdapter, ValidationError

from backup.config.keys import KEYS, Layer, Value, parse_key
from backup.config.model import LOCATION_FIELDS, GlobalConfig, Location, LocationConfig, YamlJob
from backup.config.types import ListType, MountMode, NotifyOn, parse_location_name, split_list
from backup.errors import ConfigError, ConfigProblems
from backup.logs import LOG_LEVEL_VARIABLE

DEFAULT_CONFIG_FILE = "/config/backup.yml"
DEFAULT_STATE_DIR = "/state"
ENV_PREFIX = "BACKUP_"
# Set by the image itself, not a setting: it is not read as configuration.
IN_CONTAINER_VARIABLE = "BACKUP_IN_CONTAINER"

LOCATIONS_VARIABLE = ENV_PREFIX + "LOCATIONS"
JOBS_VARIABLE = ENV_PREFIX + "JOBS"
NOTIFICATIONS_VARIABLE = ENV_PREFIX + "NOTIFICATIONS"
_BLOCK_VARIABLES = (LOCATIONS_VARIABLE, JOBS_VARIABLE, NOTIFICATIONS_VARIABLE)

_TOP_LEVEL = (
    "locations",
    "notifications",
    "jobs",
    "concurrency",
    "include_stopped",
    "mounts",
    "state_dir",
    "overdue_factor",
)
# The plain settings: one variable each, and top-level keys of the file
_PLAIN_ENV = (
    "CONFIG",
    "CONCURRENCY",
    "INCLUDE_STOPPED",
    "MOUNTS",
    "STATE_DIR",
    "OVERDUE_FACTOR",
    "API_LISTEN",
    "API_TOKEN",
)
# The reserved key of `jobs` (in the file and in BACKUP_JOBS) with the defaults of all jobs
JOB_DEFAULTS = "defaults"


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
_mount_mode = TypeAdapter(MountMode)
_urls = TypeAdapter(ListType)
_notify_on = TypeAdapter(Annotated[tuple[NotifyOn, ...], BeforeValidator(split_list)])


@dataclass(frozen=True)
class _Section:
    """One section of the configuration as one source gave it: the file or a block variable.

    `label` is the text in front of a path in messages and in `backup config`: `yaml jobs` gives `yaml jobs.defaults`,
    `env BACKUP_JOBS` gives `env BACKUP_JOBS defaults`.
    """

    data: dict[str, Any]
    label: str
    separator: str

    def at(self, key: str) -> str:
        return f"{self.label}{self.separator}{key}"


def env_name(base: str) -> str:
    """`stop.with` is set with `BACKUP_STOP_WITH`."""
    return ENV_PREFIX + base.upper().replace("-", "_").replace(".", "_")


def _removed_hint(name: str) -> str | None:
    """Where a variable that doesn't exist any more moved to, None if it never existed or still exists."""
    rest = name[len(ENV_PREFIX) :]
    if rest.startswith("LOCATION_"):
        return "define the location and its keys in BACKUP_LOCATIONS"
    if rest == "NOTIFICATIONS_URLS":
        return "set urls (or urls_file) in BACKUP_NOTIFICATIONS"
    if rest == "NOTIFICATIONS_ON":
        return "set on in BACKUP_NOTIFICATIONS"
    for spec in KEYS.values():
        if spec.inheritable and spec.name != "locations" and env_name(spec.name) == name:
            return f"set {spec.name} in jobs.defaults of BACKUP_JOBS"
    return None


def _retired(name: str) -> str | None:
    """The message for a variable that isn't supported (any more), None for all others."""
    if not name.startswith(ENV_PREFIX):
        return None
    if name.endswith("_FILE") and name.removesuffix("_FILE") in _BLOCK_VARIABLES:
        return (
            f"{name} isn't supported, the blocks are configuration and not secrets: set password_file and env_files "
            f"on a location in {LOCATIONS_VARIABLE} and urls_file in {NOTIFICATIONS_VARIABLE}"
        )
    base = name.removesuffix("_FILE")
    if (hint := _removed_hint(base)) is not None:
        return f"{name} was removed, {hint}"
    return None


def _is_file_variable(name: str) -> bool:
    """`BACKUP_X_FILE` reads the value of `BACKUP_X` from a file. Not for the blocks and the removed variables."""
    return name.startswith(ENV_PREFIX) and name.endswith("_FILE") and _retired(name) is None


def resolve_file_variables(env: Mapping[str, str], problems: list[str]) -> dict[str, str]:
    """Read `BACKUP_X_FILE` into `BACKUP_X`. Variables that were removed or can't have a `_FILE` are reported."""
    for name in sorted(env):
        if (message := _retired(name)) is not None:
            problems.append(message)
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
        if key == "defaults":
            problems.append(f"{path}: the top-level defaults section was removed, move it to jobs.defaults")
        elif key not in _TOP_LEVEL:
            problems.append(f"{path}: unknown top-level key {key!r}, expected one of {', '.join(_TOP_LEVEL)}")
    return str(path), document


def _read_block(env: Mapping[str, str], name: str, problems: list[str]) -> dict[str, Any]:
    """The mapping in a block variable like `BACKUP_JOBS`. Not set, empty and only comments are all an empty mapping."""
    raw = env.get(name)
    if raw is None:
        return {}
    try:
        data = yaml.load(raw, Loader=_YamlLoader)  # noqa: S506
    except yaml.YAMLError as error:
        if isinstance(error, yaml.MarkedYAMLError) and error.problem_mark is not None:
            problems.append(f"{name}: line {error.problem_mark.line + 1}: {error.problem}")
        else:
            problems.append(f"{name}: {error}")
        return {}
    if data is None:
        return {}
    if not isinstance(data, dict):
        if name == LOCATIONS_VARIABLE and isinstance(data, str | list):
            problems.append(
                f"{name} is a map of locations now, a list of names was removed: "
                f"define the locations here and set locations in jobs.defaults of {JOBS_VARIABLE}"
            )
        else:
            problems.append(f"{name}: expected a mapping")
        return {}
    return {str(k): v for k, v in cast("dict[object, Any]", data).items()}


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
    """`source` is the text in front of the key in messages and in `backup config`, like `yaml jobs.defaults`."""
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


def _locations(sections: list[_Section], problems: list[str]) -> dict[str, LocationConfig]:
    """The sections are merged per key, the last one wins. `env` and `env_files` are merged per variable."""
    raw: dict[str, dict[str, Any]] = {}
    sources: dict[str, dict[str, str]] = {}

    for section in sections:
        for name, entry in section.data.items():
            where = section.at(name)
            fields = _mapping(entry, where, problems)
            raw.setdefault(name, {})
            for key, value in fields.items():
                field_name = key.replace("-", "_")
                if field_name not in LOCATION_FIELDS:
                    problems.append(f"{where}: unknown key {key!r}")
                elif field_name in ("env", "env_files"):
                    merged = cast("dict[str, Any]", raw[name].setdefault(field_name, {}))
                    for var, var_value in _mapping(value, f"{where}.{key}", problems).items():
                        merged[var] = var_value
                        sources.setdefault(name, {})[f"{field_name}.{var}"] = f"{where}.{key}.{var}"
                else:
                    raw[name][field_name] = value
                    sources.setdefault(name, {})[field_name] = f"{where}.{key}"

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
        location_sources = sources.get(name, {})
        location = _with_env_files(name, location, location_sources, problems)
        if location.password and location.password_file:
            problems.append(f"location {name}: set either password or password_file, not both")
        has_restic_password = any(k.startswith("RESTIC_PASSWORD") for k in location.env)
        if not (location.password or location.password_file or has_restic_password):
            problems.append(f"location {name}: no password, set password_file (or password)")
        result[name] = LocationConfig(name, location, location_sources)
    return result


def _with_env_files(name: str, location: Location, sources: dict[str, str], problems: list[str]) -> Location:
    """Read the files of `env_files` and merge their content into `env`."""
    if not location.env_files:
        return location
    env = dict(location.env)
    for var, path in location.env_files.items():
        where = sources.get(f"env_files.{var}", f"location {name}")
        if var in location.env:
            problems.append(f"{where}: {var} is set in env and in env_files of location {name}, use only one of them")
            continue
        try:
            env[var] = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
        except OSError as error:
            problems.append(f"{where}: can't read {path} for {var} of location {name}: {error.strerror}")
            continue
        sources[f"env.{var}"] = where
    return location.model_copy(update={"env": env})


def parse_listen(raw: str) -> tuple[str, int]:
    """`:8080` (every interface), `127.0.0.1:8080` or `[::1]:8080` as host and port."""
    host, separator, port = raw.strip().rpartition(":")
    if not separator or not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ValueError(f"{raw!r} isn't an address like :8080 or 127.0.0.1:8080")
    return host.strip("[]") or "0.0.0.0", int(port)  # noqa: S104


def _api(
    env: Mapping[str, str], problems: list[str], warnings: list[str]
) -> tuple[Value[tuple[str, int] | None], Value[str | None]]:
    """The address the API listens on and its token. Without an address there is no API, and an address without a
    token is refused: the API starts backups, so it never runs open."""
    listen: Value[tuple[str, int] | None] = Value(None, "built-in default")
    token: Value[str | None] = Value(None, "built-in default")
    if (raw := env.get(ENV_PREFIX + "API_LISTEN")) is not None and raw.strip():
        where = "env BACKUP_API_LISTEN"
        try:
            listen = Value(parse_listen(raw), where)
        except ValueError as error:
            problems.append(f"{where}: {error}")
    empty = False
    if (raw := env.get(ENV_PREFIX + "API_TOKEN")) is not None:
        if raw.strip():
            token = Value(raw.strip(), "env BACKUP_API_TOKEN")
        else:
            empty = True
            problems.append("BACKUP_API_TOKEN (or BACKUP_API_TOKEN_FILE) is empty")
    if listen.value is not None and token.value is None and not empty:
        problems.append(
            f"{listen.source}: the API needs a token, set BACKUP_API_TOKEN or BACKUP_API_TOKEN_FILE "
            "(it starts backups, so it doesn't run without one)"
        )
    if listen.value is None and token.value is not None:
        warnings.append("BACKUP_API_TOKEN: ignored, the API is off without BACKUP_API_LISTEN")
    return listen, token


def _parse_single[T](adapter: TypeAdapter[T], raw: object, default: T, where: str, problems: list[str]) -> Value[T]:
    try:
        return Value(adapter.validate_python(raw), where)
    except ValidationError as error:
        problems.append(f"{where}: {error.errors()[0]['msg'].removeprefix('Value error, ')}")
        return Value(default, "built-in default")


def _notifications(
    sections: list[_Section], problems: list[str]
) -> tuple[Value[tuple[str, ...]], Value[tuple[NotifyOn, ...]]]:
    urls: Value[tuple[str, ...]] = Value((), "built-in default")
    notify_on: Value[tuple[NotifyOn, ...]] = Value(("failure",), "built-in default")
    urls_file: tuple[str, str] | None = None
    for section in sections:
        for key in section.data:
            if key not in ("urls", "on", "urls_file"):
                problems.append(f"{section.label}: unknown key {key!r}, expected urls, on or urls_file")
        if "urls" in section.data:
            urls = _parse_single(_urls, section.data["urls"], (), section.at("urls"), problems)
        if "on" in section.data:
            notify_on = _parse_single(_notify_on, section.data["on"], ("failure",), section.at("on"), problems)
        if "urls_file" in section.data:
            path = section.data["urls_file"]
            if isinstance(path, str) and path:
                urls_file = (path, section.at("urls_file"))
            else:
                problems.append(f"{section.at('urls_file')}: expected the path of a file")
    if urls_file is not None:
        path, source = urls_file
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except OSError as error:
            problems.append(f"{source}: can't read {path}: {error.strerror}")
        else:
            from_file = tuple(line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#"))
            urls = Value(urls.value + from_file, f"{urls.source}, {source}" if urls.value else source)
    return urls, notify_on


def _jobs(sections: list[_Section], problems: list[str]) -> tuple[Layer, dict[str, YamlJob]]:
    """The defaults of all jobs (the key `defaults`) and the jobs for containers that can't carry labels.

    The sections are merged per key, the last one wins."""
    defaults = Layer()
    entries: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for section in sections:
        for name, entry in section.data.items():
            source = section.at(name)
            items = _mapping(entry, source, problems)
            if name != JOB_DEFAULTS:
                entries.setdefault(name, []).append((source, items))
                continue
            if "container" in items:
                problems.append(
                    f"{source}: defaults is reserved for the job defaults, a job can't be called defaults "
                    "(container only exists on a job)"
                )
                items.pop("container")
            defaults.values.update(layer_from_mapping(items, source, problems, inheritable_only=True).values)

    jobs: dict[str, YamlJob] = {}
    for name, parts in entries.items():
        container: object = None
        enabled = True
        layer = Layer()
        for source, items in parts:
            items = dict(items)
            container = items.pop("container", container)
            if "name" in items:
                problems.append(f"{source}: name is the key of the job, remove it")
                items.pop("name")
            if "enable" in items:
                enabled = _parse_single(_bool, items.pop("enable"), True, f"{source}.enable", problems).value
            layer.values.update(layer_from_mapping(items, source, problems).values)
        source = parts[-1][0]
        if not isinstance(container, str) or not container:
            problems.append(f"{source}: container is required, the name of the container to back up")
            continue
        jobs[name] = YamlJob(name, container, enabled, layer, source)
    return defaults, jobs


def load_global_config(env: Mapping[str, str]) -> GlobalConfig:
    """Raises `ConfigProblems` with everything that is wrong."""
    problems: list[str] = []
    env = resolve_file_variables(env, problems)
    file, document = _read_yaml(env, problems)

    def sections(name: str, key: str, label: str) -> list[_Section]:
        """The section in the file, then the one in the variable `name`: the variable wins."""
        return [
            _Section(_mapping(document.get(key), f"yaml {key}", problems), f"yaml {key}", "."),
            _Section(_read_block(env, name, problems), label, " "),
        ]

    locations = _locations(sections(LOCATIONS_VARIABLE, "locations", f"env {LOCATIONS_VARIABLE}"), problems)
    defaults, jobs = _jobs(sections(JOBS_VARIABLE, "jobs", f"env {JOBS_VARIABLE}"), problems)
    urls, notify_on = _notifications(
        sections(NOTIFICATIONS_VARIABLE, "notifications", f"env {NOTIFICATIONS_VARIABLE}"), problems
    )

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

    mounts: Value[MountMode] = Value("auto", "built-in default")
    if "mounts" in document:
        mounts = _parse_single(_mount_mode, document["mounts"], "auto", "yaml mounts", problems)
    if (raw := env.get(ENV_PREFIX + "MOUNTS")) is not None:
        mounts = _parse_single(_mount_mode, raw, "auto", "env BACKUP_MOUNTS", problems)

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

    warnings: list[str] = []
    known = {ENV_PREFIX + name for name in _PLAIN_ENV} | set(_BLOCK_VARIABLES)
    known |= {IN_CONTAINER_VARIABLE, LOG_LEVEL_VARIABLE}
    for var in sorted(env):
        if var.startswith(ENV_PREFIX) and var not in known and _retired(var) is None:
            warnings.append(f"{var}: unknown environment variable, ignored")

    api_listen, api_token = _api(env, problems, warnings)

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
        mounts=mounts,
        state_dir=state_dir,
        overdue_factor=overdue_factor,
        jobs=jobs,
        warnings=warnings,
        api_listen=api_listen,
        api_token=api_token,
    )
