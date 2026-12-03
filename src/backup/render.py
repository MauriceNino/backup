"""Text output of `backup config`, `backup jobs` and `backup locations`. Secrets are masked here, only here."""

import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import cast

from backup.config.keys import Value
from backup.config.model import GlobalConfig, LocationConfig
from backup.config.resolve import JobSettings
from backup.config.types import Schedule
from backup.jobs import Job
from backup.logs import BOLD, CYAN, DIM, GREEN, RED, YELLOW, Style
from backup.state import JobState, PartState

MASK = "****"
_URL_PASSWORD = re.compile(r"(://[^/:@\s]+:)[^@\s]+(@)")


def mask_repository(repository: str) -> str:
    """`rest:https://user:secret@host/` keeps the user, hides the password."""
    return _URL_PASSWORD.sub(rf"\1{MASK}\2", repository)


def mask_url(url: str) -> str:
    """Notification and ping URLs are secrets as a whole (tokens in the host or path): keep the scheme."""
    scheme, sep, _ = url.partition("://")
    return f"{scheme}://{MASK}" if sep else MASK


def table(
    rows: Sequence[tuple[str, ...]],
    indent: int = 0,
    gap: int = 2,
    style: Style | None = None,
    columns: Sequence[Sequence[str]] = (),
    header: bool = False,
    cell_codes: Callable[[int, str], Sequence[str]] | None = None,
) -> list[str]:
    """Rows as aligned lines. With a style that has color: `columns` has the codes of each column, `cell_codes(column,
    text)` can override them per cell, and `header` marks the first row as the column titles."""
    if not rows:
        return []
    style = style or Style()
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines: list[str] = []
    for number, row in enumerate(rows):
        cells: list[str] = []
        for i, cell in enumerate(row):
            text = cell.ljust(widths[i]) if i < len(row) - 1 else cell
            if header and number == 0:
                codes: Sequence[str] = (BOLD, DIM)
            elif cell_codes is not None and (found := cell_codes(i, cell)):
                codes = found
            else:
                codes = columns[i] if i < len(columns) else ()
            cells.append(style.paint(text, *codes))
        lines.append(" " * indent + (" " * gap).join(cells).rstrip())
    return lines


def _heading(style: Style, title: str) -> str:
    return style.paint(title, BOLD, CYAN)


def _none(style: Style, indent: int = 2) -> str:
    return " " * indent + style.paint("none", DIM)


# The columns of the rows of the configuration: the name, the value, where it is from
_SETTING_COLUMNS = ((), (), (DIM,))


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


def render_global(config: GlobalConfig, style: Style | None = None) -> str:
    style = style or Style()

    def grid(rows: Sequence[tuple[str, ...]], indent: int) -> list[str]:
        return table(rows, indent=indent, style=style, columns=_SETTING_COLUMNS)

    lines = [f"{style.paint('Configuration file:', DIM)} {config.config_file or 'none'}", ""]
    lines += [_heading(style, "Settings")]
    lines += grid(
        [
            _row("concurrency", config.concurrency),
            _row("include_stopped", config.include_stopped, str(config.include_stopped.value).lower()),
            _row("mounts", config.mounts),
            _row("state_dir", config.state_dir),
            _row("overdue_factor", config.overdue_factor),
            *(
                [
                    _row("api.listen", config.api_listen, f"{config.api_listen.value[0]}:{config.api_listen.value[1]}"),
                    _row("api.token", config.api_token, MASK),
                ]
                if config.api_listen.value is not None
                else []
            ),
            _row(
                "notifications.urls",
                config.notification_urls,
                _list([mask_url(u) for u in config.notification_urls.value]),
            ),
            _row("notifications.on", config.notify_on, _list(config.notify_on.value)),
        ],
        2,
    )
    lines += ["", _heading(style, "Job defaults")]
    defaults = [_row(str(ref), value, _default_text(ref.base, value)) for ref, value in config.defaults.values.items()]
    lines += grid(defaults, 2) or [_none(style)]
    lines += ["", _heading(style, "Locations")]
    for location in config.locations.values():
        lines += [f"  {style.paint(location.name, BOLD)}", *grid(_location_rows(location), 4)]
    if not config.locations:
        lines += [_none(style)]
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
        ("stdin.preset", settings.stdin_preset, None),
        ("stdin.command", settings.stdin_command, None),
        ("stdin.restore", settings.stdin_restore, None),
        ("stdin.file-extension", settings.stdin_extension, None),
        ("pre", settings.pre, _first_line(settings.pre)),
        ("post", settings.post, _first_line(settings.post)),
        ("final", settings.final, _first_line(settings.final)),
        ("ping", settings.ping, mask_url(settings.ping.value) if settings.ping else None),
        ("allow-api", settings.allow_api if settings.allow_api.value else None, "true"),
    ]
    rows += [_row(label, value, text) for label, value, text in optional if value is not None]
    return rows


def _first_line(value: Value[str] | None) -> str | None:
    if value is None:
        return None
    lines = [line for line in value.value.splitlines() if line.strip()]
    return lines[0] + (f"  (+{len(lines) - 1} more lines)" if len(lines) > 1 else "") if lines else "-"


def render_job(job: Job, style: Style | None = None) -> str:
    style = style or Style()
    origin = f"[{job.origin}" + (f", container {job.target.name}" if job.target else "") + "]"
    lines = [f"  {style.paint(job.name, BOLD)}  {style.paint(origin, DIM)}"]
    if job.settings:
        lines += table(_job_rows(job.settings), indent=4, style=style, columns=_SETTING_COLUMNS)
        if job.mounts and job.mounts.sources:
            lines.append("    " + style.paint("data", BOLD))
            lines += table(
                [
                    (
                        s.target_path,
                        # Read in a helper container that has the mounts of the container: no path of our own
                        "-> in a helper container" if job.mounts.helper else f"-> {s.local_path}",
                        # A helper container only writes for a restore in place
                        "(writable)" if s.writable and not job.mounts.helper else "(read-only)",
                    )
                    for s in job.mounts.sources
                ],
                indent=6,
                style=style,
                columns=((), (), (DIM,)),
                cell_codes=lambda i, text: (YELLOW,) if i == 2 and text == "(writable)" else (),
            )
    lines += [f"    {_problem(style, f'PROBLEM {problem}')}" for problem in job.problems]
    return "\n".join(lines) + "\n"


def _problem(style: Style, text: str) -> str:
    return style.paint(f"{style.icon('error')} {text}" if style.color else text, RED)


def render_config(
    config: GlobalConfig, jobs: Sequence[Job] | None, docker_error: str | None, style: Style | None = None
) -> str:
    style = style or Style()
    text = render_global(config, style)
    text += f"\n{_heading(style, 'Jobs')}\n"
    if jobs is None:
        text += "  " + style.paint(f"not shown, can't reach Docker: {docker_error}", YELLOW) + "\n"
    elif not jobs:
        text += "  " + style.paint("none: no container has backup.enable=true and BACKUP_JOBS has no entry", DIM) + "\n"
    else:
        text += "\n".join(render_job(job, style) for job in jobs)
    for warning in config.warnings:
        text += "\n" + style.paint(f"{style.icon('warning')} " if style.color else "", YELLOW)
        text += style.paint(f"WARNING {warning}", YELLOW)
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


def last_run_text(state: JobState | PartState | None, style: Style | None = None) -> str:
    """`ok 2026-11-30 04:00`, with an icon in front when the style has color."""
    if state is None or state.last_finished is None or state.last_result is None:
        return "never"
    label = {"success": "ok", "warning": "warning", "failure": "FAILED"}.get(state.last_result, state.last_result)
    text = f"{label} {datetime.fromisoformat(state.last_finished).astimezone().strftime('%Y-%m-%d %H:%M')}"
    if style is not None and style.color:
        kind = {"success": "ok", "warning": "warning", "failure": "error"}.get(state.last_result, "info")
        return f"{style.icon(kind)} {text}"
    return text


def _jobs_codes(column: int, text: str, result_column: int = 5) -> Sequence[str]:
    """The colors of single cells of a table of runs: the result of the last run, problems."""
    if column == result_column:
        for marker, codes in (("FAILED", (RED,)), ("warning", (YELLOW,)), (" ok ", (GREEN,)), ("never", (DIM,))):
            if marker in f" {text} " or text == marker:
                return codes
    if text.startswith("PROBLEM") or text.endswith(" !"):
        return (RED,)
    return ()


def render_jobs(
    jobs: Sequence[Job], now: datetime, states: Mapping[str, JobState] | None = None, style: Style | None = None
) -> str:
    style = style or Style()
    if not jobs:
        return style.paint("No jobs: no container has backup.enable=true and BACKUP_JOBS has no entry.", DIM) + "\n"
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
        what = s.stdin_preset.value if s.stdin_preset else "stdin" if s.stdin_command else "files"
        if s.with_files:
            what += " + files"
        rows.append(
            (
                job.name,
                job.target.name if job.target else "-",
                what,
                str(s.schedule.value),
                next_run_text(s.schedule.value, now),
                last_run_text(states.get(job.name), style),
                locations + (" !" if job.problems else ""),
            )
        )
    lines = table(
        rows,
        style=style,
        header=True,
        columns=((BOLD,), (), (), (CYAN,), (DIM,), (), ()),
        cell_codes=_jobs_codes,
    )
    broken = [job for job in jobs if job.problems]
    for job in broken:
        lines += ["", style.paint(f"{job.name}:", BOLD)] + [
            f"  {style.paint(problem, RED)}" for problem in job.problems
        ]
    return "\n".join(lines) + "\n"


def _locations_codes(column: int, text: str) -> Sequence[str]:
    # The last prune and the last check
    return _jobs_codes(column, text, 4) or _jobs_codes(column, text, 5)


def render_locations(
    config: GlobalConfig,
    jobs: Sequence[Job] | None,
    now: datetime,
    maintenance: Mapping[str, Mapping[str, PartState]] | None = None,
    style: Style | None = None,
) -> str:
    """The locations with how they are served and maintained, and (when the jobs are known) which jobs use them."""
    style = style or Style()
    if not config.locations:
        return style.paint("No locations: define them in BACKUP_LOCATIONS.", DIM) + "\n"
    maintenance = maintenance or {}
    rows: list[tuple[str, ...]] = [
        ("LOCATION", "REPOSITORY", "MODE", "PRUNE", "CHECK", "LAST PRUNE", "LAST CHECK", "JOBS")
    ]
    for name, entry in sorted(config.locations.items()):
        loc = entry.location
        tasks = maintenance.get(name, {})
        users = (
            "?"
            if jobs is None
            else ", ".join(
                sorted(
                    job.name for job in jobs if job.settings and name in [used.name for used in job.settings.locations]
                )
            )
            or "-"
        )
        rows.append(
            (
                name,
                mask_repository(loc.repository),
                loc.mode,
                next_run_text(loc.prune_schedule, now),
                next_run_text(loc.check_schedule, now) if loc.check_schedule else "-",
                last_run_text(tasks.get("prune"), style),
                last_run_text(tasks.get("check"), style),
                users,
            )
        )
    lines = table(
        rows,
        style=style,
        header=True,
        columns=((BOLD,), (), (), (CYAN,), (CYAN,), (), (), ()),
        cell_codes=_locations_codes,
    )
    return "\n".join(lines) + "\n"
