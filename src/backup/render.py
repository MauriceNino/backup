"""Text output of `backup config` and `backup jobs`. Secrets are masked here, nothing else prints them."""

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import cast

from backup.config.keys import Value
from backup.config.model import GlobalConfig, LocationConfig
from backup.config.resolve import JobSettings
from backup.config.types import Schedule
from backup.jobs import Job
from backup.logs import BOLD, CYAN, DIM, Style
from backup.state import JobState

MASK = "****"
_URL_PASSWORD = re.compile(r"(://[^/:@\s]+:)[^@\s]+(@)")


def mask_repository(repository: str) -> str:
    """`rest:https://user:secret@host/` keeps the user, hides the password."""
    return _URL_PASSWORD.sub(rf"\1{MASK}\2", repository)


def mask_url(url: str) -> str:
    """Notification and ping URLs are secrets as a whole (tokens in the host or path): keep the scheme."""
    scheme, sep, _ = url.partition("://")
    return f"{scheme}://{MASK}" if sep else MASK


def table(rows: Sequence[tuple[str, ...]], indent: int = 0, gap: int = 2) -> list[str]:
    if not rows:
        return []
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines: list[str] = []
    for row in rows:
        cells = [cell.ljust(widths[i]) for i, cell in enumerate(row[:-1])] + [row[-1]]
        lines.append(" " * indent + (" " * gap).join(cells).rstrip())
    return lines


def _row(label: str, value: Value[object], text: str | None = None) -> tuple[str, str, str]:
    return label, text if text is not None else str(value.value), f"({value.source})"


def _list(value: Sequence[str]) -> str:
    return ", ".join(value) if value else "-"


def _location_rows(config: LocationConfig) -> list[tuple[str, str, str]]:
    loc = config.location
    built_in = "(built-in default)"

    def source(field: str) -> str:
        return f"({config.sources[field]})" if field in config.sources else built_in

    rows = [
        ("repository", mask_repository(loc.repository), source("repository")),
        ("password", MASK if loc.password else "-", source("password")),
        ("password_file", loc.password_file or "-", source("password_file")),
        ("mode", loc.mode, source("mode")),
        ("on_error", loc.on_error, source("on_error")),
        ("schedule", str(loc.schedule) if loc.schedule else "-", source("schedule")),
        ("retention", str(loc.retention) if loc.retention else "-", source("retention")),
        ("prune_schedule", str(loc.prune_schedule), source("prune_schedule")),
        ("check_schedule", str(loc.check_schedule) if loc.check_schedule else "-", source("check_schedule")),
        ("check_read_data_subset", loc.check_read_data_subset or "-", source("check_read_data_subset")),
    ]
    rows += [(f"env.{key}", MASK, f"({config.sources.get(f'env.{key}', 'env')})") for key in sorted(loc.env)]
    rows += [
        (f"env_files.{key}", path, f"({config.sources.get(f'env_files.{key}', 'env')})")
        for key, path in sorted(loc.env_files.items())
    ]
    return rows


def _default_text(base: str, value: Value[object]) -> str:
    if base == "ping":
        return mask_url(str(value.value))
    raw = value.value
    if isinstance(raw, tuple):
        return _list([str(item) for item in cast("tuple[object, ...]", raw)])
    return str(raw)


def render_global(config: GlobalConfig) -> str:
    lines = [f"Configuration file: {config.config_file or 'none'}", ""]
    lines += ["Settings"]
    lines += table(
        [
            _row("concurrency", config.concurrency),
            _row("include_stopped", config.include_stopped, str(config.include_stopped.value).lower()),
            _row("state_dir", config.state_dir),
            _row("overdue_factor", config.overdue_factor),
            _row(
                "notifications.urls",
                config.notification_urls,
                _list([mask_url(u) for u in config.notification_urls.value]),
            ),
            _row("notifications.on", config.notify_on, _list(config.notify_on.value)),
        ],
        indent=2,
    )
    lines += ["", "Job defaults"]
    defaults = [_row(str(ref), value, _default_text(ref.base, value)) for ref, value in config.defaults.values.items()]
    lines += table(defaults, indent=2) or ["  none"]
    lines += ["", "Locations"]
    for location in config.locations.values():
        lines += [f"  {location.name}", *table(_location_rows(location), indent=4)]
    if not config.locations:
        lines += ["  none"]
    return "\n".join(lines) + "\n"


def _job_rows(settings: JobSettings) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = [
        _row("name", settings.name),
        _row("schedule", settings.schedule, str(settings.schedule.value)),
        ("locations", ", ".join(loc.name for loc in settings.locations), f"({settings.locations_source})"),
    ]
    for loc in settings.locations:
        if loc.primary:
            rows.append((f"mode[{loc.name}]", "direct", "(primary location)"))
        else:
            rows.append(_row(f"mode[{loc.name}]", loc.mode))
        if loc.own_schedule:
            rows.append(_row(f"schedule[{loc.name}]", loc.own_schedule, str(loc.own_schedule.value)))
        if loc.retention:
            rows.append(_row(f"retention[{loc.name}]", loc.retention))
        rows.append(_row(f"on_error[{loc.name}]", loc.on_error))

    optional: list[tuple[str, Value[object] | None, str | None]] = [
        ("paths", settings.paths, _list(settings.paths.value) if settings.paths else None),
        ("exclude", settings.exclude, _list(settings.exclude.value) if settings.exclude else None),
        ("stop", settings.stop, str(settings.stop.value).lower()),
        ("stop.with", settings.stop_with, _list(settings.stop_with.value) if settings.stop_with else None),
        ("dump", settings.dump, None),
        ("dump.command", settings.dump_command, None),
        ("dump.restore", settings.dump_restore, None),
        ("pre", settings.pre, _first_line(settings.pre)),
        ("post", settings.post, _first_line(settings.post)),
        ("final", settings.final, _first_line(settings.final)),
        ("ping", settings.ping, mask_url(settings.ping.value) if settings.ping else None),
    ]
    rows += [_row(label, value, text) for label, value, text in optional if value is not None]
    return rows


def _first_line(value: Value[str] | None) -> str | None:
    if value is None:
        return None
    lines = [line for line in value.value.splitlines() if line.strip()]
    return lines[0] + (f"  (+{len(lines) - 1} more lines)" if len(lines) > 1 else "") if lines else "-"


def render_job(job: Job) -> str:
    header = f"  {job.name}  [{job.origin}" + (f", container {job.target.name}" if job.target else "") + "]"
    lines = [header]
    if job.settings:
        lines += table(_job_rows(job.settings), indent=4)
        if job.mounts and job.mounts.sources:
            lines.append("    data")
            lines += table(
                [
                    (s.target_path, f"-> {s.local_path}", "(writable)" if s.writable else "(read-only)")
                    for s in job.mounts.sources
                ],
                indent=6,
            )
    lines += [f"    PROBLEM {problem}" for problem in job.problems]
    return "\n".join(lines) + "\n"


def render_config(config: GlobalConfig, jobs: Sequence[Job] | None, docker_error: str | None) -> str:
    text = render_global(config)
    text += "\nJobs\n"
    if jobs is None:
        text += f"  not shown, can't reach Docker: {docker_error}\n"
    elif not jobs:
        text += "  none: no container has backup.enable=true and BACKUP_JOBS has no entry\n"
    else:
        text += "\n".join(render_job(job) for job in jobs)
    for warning in config.warnings:
        text += f"\nWARNING {warning}"
    return text.rstrip("\n") + "\n"


def render_banner(version: str, config: GlobalConfig, now: datetime, style: Style | None = None) -> str:
    """The header printed when `backup serve` starts: the version and the settings that matter at a glance."""
    style = style or Style()
    rule = style.paint(style.rule * 64, DIM)
    urls = len(config.notification_urls.value)
    notifications = (
        f"{urls} {'URL' if urls == 1 else 'URLs'}, on {_list(config.notify_on.value)}" if urls else "not configured"
    )
    offset = now.strftime("%z")
    rows = [
        ("Config file", config.config_file or "none, labels and environment only"),
        ("State", config.state_dir.value),
        ("Locations", _list(list(config.locations))),
        ("Concurrency", f"{config.concurrency.value} {'job' if config.concurrency.value == 1 else 'jobs'} at a time"),
        ("Notifications", notifications),
        ("Time zone", f"{now.tzname() or 'local'} (UTC{offset[:3]}:{offset[3:]})"),
    ]
    width = max(len(label) for label, _ in rows)
    lines = [
        rule,
        "  " + style.paint(f"backup {version}", BOLD, CYAN),
        "  " + style.paint("Label-driven backups for Docker hosts, powered by restic", DIM),
        rule,
        *(f"  {style.paint(label.ljust(width), DIM)}    {value}" for label, value in rows),
        rule,
    ]
    return "\n".join(lines) + "\n"


def next_run_text(schedule: Schedule, now: datetime) -> str:
    if schedule.interval:
        return f"every {str(schedule).removeprefix('@every').strip()}"
    return schedule.next_after(now).strftime("%Y-%m-%d %H:%M")


def last_run_text(state: JobState | None) -> str:
    if state is None or state.last_finished is None or state.last_result is None:
        return "never"
    label = {"success": "ok", "warning": "warning", "failure": "FAILED"}.get(state.last_result, state.last_result)
    return f"{label} {datetime.fromisoformat(state.last_finished).astimezone().strftime('%Y-%m-%d %H:%M')}"


def render_jobs(jobs: Sequence[Job], now: datetime, states: Mapping[str, JobState] | None = None) -> str:
    if not jobs:
        return "No jobs: no container has backup.enable=true and BACKUP_JOBS has no entry.\n"
    states = states or {}
    rows: list[tuple[str, ...]] = [("JOB", "CONTAINER", "WHAT", "SCHEDULE", "NEXT RUN", "LAST RUN", "LOCATIONS")]
    for job in sorted(jobs, key=lambda j: j.name):
        s = job.settings
        if s is None:
            rows.append((job.name, job.target.name if job.target else "-", "-", "-", "-", "-", "PROBLEM, see below"))
            continue
        locations = ", ".join(
            loc.name + (f" ({loc.own_schedule.value})" if loc.own_schedule else "") for loc in s.locations
        )
        what = s.dump.value if s.dump else "dump" if s.dump_command else "files"
        rows.append(
            (
                job.name,
                job.target.name if job.target else "-",
                what,
                str(s.schedule.value),
                next_run_text(s.schedule.value, now),
                last_run_text(states.get(job.name)),
                locations + (" !" if job.problems else ""),
            )
        )
    lines = table(rows)
    broken = [job for job in jobs if job.problems]
    for job in broken:
        lines += ["", f"{job.name}:"] + [f"  {problem}" for problem in job.problems]
    return "\n".join(lines) + "\n"
