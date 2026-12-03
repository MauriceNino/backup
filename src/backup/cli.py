"""The `backup` command line."""

import argparse
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from backup import cli_helpers, get_version
from backup.api import ApiServer
from backup.cli_data import add_parsers, run_data_command
from backup.commands import CommandResult
from backup.config.loader import load_global_config
from backup.config.model import GlobalConfig
from backup.containers import StoppedStore, recover
from backup.discovery import discover_jobs
from backup.docker.client import DockerSource, DockerUnavailableError
from backup.errors import ConfigProblems
from backup.forget import find_dangling, forget_commands
from backup.formatting import human_size
from backup.healthcheck import problems as health_problems
from backup.jobs import Job
from backup.logs import BOLD, CYAN, DIM, KIND_CODES, Style, detect_output_style, setup_logging
from backup.notify import Reporter, make_reporter, send_test_notifications
from backup.render import mask_url, render_banner, render_config, render_jobs, render_locations
from backup.restic import Repository, ResticError
from backup.run import JobRunner, RunOutcome
from backup.scheduler import Scheduler, Task
from backup.snapshots import SnapshotInfo
from backup.state import StateStore, lock_scheduler

log = logging.getLogger("backup")


# Set in the image: the container already runs `backup serve`, so it isn't offered to people in there
IN_CONTAINER_VARIABLE = "BACKUP_IN_CONTAINER"


def _hide_commands(commands: "argparse._SubParsersAction[argparse.ArgumentParser]", hidden: set[str]) -> None:  # pyright: ignore[reportPrivateUsage]
    """Keep commands working but out of `--help` and out of the list of choices of an error. `help=SUPPRESS` alone
    isn't enough, argparse lists the command as `==SUPPRESS==` anyway."""

    class Visible(dict[str, argparse.ArgumentParser]):
        def __iter__(self) -> Iterator[str]:
            return (name for name in super().__iter__() if name not in hidden)

    commands._choices_actions = [action for action in commands._choices_actions if action.dest not in hidden]  # pyright: ignore[reportPrivateUsage]
    commands.choices = Visible(commands._name_parser_map)  # pyright: ignore[reportPrivateUsage]


def build_parser(env: Mapping[str, str] | None = None) -> argparse.ArgumentParser:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(prog="backup", description="Label-driven backup container for Docker hosts.")
    parser.add_argument("--version", action="version", version=f"backup {get_version()}")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.add_parser("config", help="show the effective configuration, secrets masked, and where each value is from")
    commands.add_parser("jobs", help="list the jobs with their schedules, locations and last result")
    commands.add_parser("locations", help="list the locations with their repositories, maintenance and jobs")
    commands.add_parser("serve", help="run the jobs on their schedules (the default of the image)")
    run = commands.add_parser("run", help="run jobs now")
    run.add_argument("jobs", nargs="*", metavar="JOB", help="the jobs to run")
    run.add_argument("--all", action="store_true", help="run every job")
    run.add_argument("--location", metavar="NAME", help="only serve this location of the jobs")
    check = commands.add_parser(
        "check", help="check the configuration, the jobs, the state of the runs and the repositories"
    )
    check.add_argument("--location", metavar="NAME", help="only check the repository of this location")
    check.add_argument(
        "--no-repos", action="store_true", help="skip the check of the repositories, which reads from the remotes"
    )
    check.add_argument("--notify", action="store_true", help="also send a test notification to every notification URL")
    commands.add_parser("healthcheck", help="exit 1 if a job failed or is overdue")
    add_parsers(commands)
    cli_helpers.add_parsers(commands)
    hidden = {name for name in commands.choices if name.startswith("_")}
    if env.get(IN_CONTAINER_VARIABLE):
        hidden.add("serve")
    _hide_commands(commands, hidden)
    return parser


def _out(text: str) -> None:
    sys.stdout.write(text)


def _err(text: str) -> None:
    """An error: red with an icon on a terminal, as it is otherwise."""
    style = detect_output_style(sys.stderr)
    sys.stderr.write(style.mark("error", text.rstrip("\n")) + "\n" if style.color else text)


def _out_style() -> Style:
    return detect_output_style(sys.stdout)


def discover(config: GlobalConfig, env: Mapping[str, str]) -> tuple[list[Job] | None, str | None]:
    """The jobs on this host, or None with the reason when Docker can't be reached."""
    try:
        source = DockerSource(env)
        try:
            return discover_jobs(config, source), None
        finally:
            source.close()
    except DockerUnavailableError as error:
        return None, str(error)


def _load(env: Mapping[str, str]) -> GlobalConfig | None:
    try:
        return load_global_config(env)
    except ConfigProblems as error:
        _err("The configuration is invalid:\n" + "".join(f"  {problem}\n" for problem in error.problems))
        return None


def cmd_config(env: Mapping[str, str]) -> int:
    config = _load(env)
    if config is None:
        return 1
    jobs, docker_error = discover(config, env)
    _out(render_config(config, jobs, docker_error, _out_style()))
    return 1 if jobs is None or any(job.problems for job in jobs) else 0


def cmd_jobs(env: Mapping[str, str]) -> int:
    config = _load(env)
    if config is None:
        return 1
    jobs, docker_error = discover(config, env)
    if jobs is None:
        _err(f"Can't reach Docker: {docker_error}\n")
        return 1
    _out(render_jobs(jobs, datetime.now().astimezone(), StateStore(config.state_dir.value).all(), _out_style()))
    return 1 if any(job.problems for job in jobs) else 0


def cmd_locations(env: Mapping[str, str]) -> int:
    config = _load(env)
    if config is None:
        return 1
    jobs, docker_error = discover(config, env)
    store = StateStore(config.state_dir.value)
    _out(render_locations(config, jobs, datetime.now().astimezone(), store.all_maintenance(), _out_style()))
    if jobs is None:
        _err(f"Can't reach Docker, so the jobs of the locations aren't shown: {docker_error}\n")
        return 1
    return 0


def _describe(outcome: RunOutcome, style: Style | None = None) -> str:
    style = style or Style()
    snapshot = f", snapshot {outcome.snapshot_id[:8]}" if outcome.snapshot_id else ""
    added = f", {human_size(outcome.data_added)} added" if outcome.data_added is not None else ""
    error = f": {outcome.error}" if outcome.error else ""
    if not style.color:
        return f"{outcome.job}: {outcome.result}{snapshot}{added}{error}"
    kind = {"success": "ok", "warning": "warning", "failure": "error"}.get(outcome.result, "info")
    codes = KIND_CODES[kind]
    return (
        f"{style.paint(style.icon(kind), BOLD, *codes)} {style.paint(outcome.job, BOLD)}: "
        f"{style.paint(outcome.result, *codes)}{style.paint(snapshot + added, DIM)}"
        f"{style.paint(error, *codes)}"
    )


def _reporter(config: GlobalConfig) -> Reporter:
    reporter, rejected = make_reporter(config.notification_urls.value, config.notify_on.value)
    for position in rejected:
        # Never the URL itself, it holds the token
        log.error(
            "%s: URL number %d isn't one Apprise understands, so it gets no notifications",
            config.notification_urls.source,
            position,
        )
    return reporter


def cmd_serve(env: Mapping[str, str]) -> int:
    config = _load(env)
    if config is None:
        return 1
    style = setup_logging()
    scheduler_lock = lock_scheduler(config.state_dir.value)
    if scheduler_lock is None:
        log.error(
            "Another `backup serve` already runs with the state directory %s, so this one stops", config.state_dir.value
        )
        return 1
    _err(render_banner(get_version(), config, datetime.now().astimezone(), style))
    for warning in config.warnings:
        log.warning(warning)
    try:
        source = DockerSource(env)
    except DockerUnavailableError as error:
        log.error("Can't reach Docker: %s", error)
        return 1
    stop, wake = threading.Event(), threading.Event()

    def shut_down(signum: int, _frame: object) -> None:
        log.info("Received %s, finishing the running jobs", signal.Signals(signum).name)
        stop.set()

    signal.signal(signal.SIGTERM, shut_down)
    signal.signal(signal.SIGINT, shut_down)
    state = StateStore(config.state_dir.value)
    # A run that was cut short (the container crashed, the host lost power) may have left containers stopped
    recover(source, StoppedStore(config.state_dir.value))
    # The same for the helper containers of a run that was cut short
    source.remove_helpers()
    runner = JobRunner(
        config, state, in_container=source.exec, cancel=stop, containers=source, reporter=_reporter(config)
    )
    executor = ThreadPoolExecutor(max_workers=config.concurrency.value, thread_name_prefix="task")

    def run_task(task: Task, job: Job | None) -> object:
        if task.kind == "job" and job:
            return runner.run(job)
        if task.kind == "location" and job:
            return runner.run(job, only=task.location)
        if task.kind == "trigger" and job:
            return runner.run(job, primary_only=True)
        if task.kind in ("prune", "check"):
            return runner.maintain(task.kind, task.name)
        return None

    scheduler = Scheduler(config, state, lambda: discover_jobs(config, source), run_task, executor, stop, wake)
    api: ApiServer | None = None
    if config.api_listen.value is not None and config.api_token.value is not None:
        host, port = config.api_listen.value
        try:
            api = ApiServer(host, port, config.api_token.value, scheduler, stop)
        except OSError as error:
            log.error("Can't listen on %s:%d for the API: %s", host, port, error.strerror or error)
            source.close()
            return 1
    threading.Thread(target=source.watch, args=(wake.set, stop), daemon=True).start()
    if api is not None:
        api.start()
        log.info("The API listens on %s:%d, jobs with backup.allow-api can be started with it", *api.address)
    log.info("Ready, waiting for the jobs to become due", extra={"ok": True})
    try:
        scheduler.serve(lambda: datetime.now().astimezone(), time.monotonic)
    finally:
        # No new requests. Running jobs are interrupted (`stop` is set), then run their post and final hooks before we
        # exit, and the requests that wait for them get their answer
        if api is not None:
            api.close()
        executor.shutdown(wait=True)
        source.close()
    log.info("Stopped")
    return 0


def select_runs(
    jobs: Sequence[Job], names: Sequence[str], everything: bool, location: str | None
) -> tuple[list[Job], list[str]]:
    """The jobs to run, and what is wrong with the request. With a location, only the jobs that use it: named jobs that
    don't are mistakes, with `--all` they are just left out."""
    by_name = {job.name: job for job in jobs}
    chosen = list(jobs) if everything else [by_name[name] for name in names]
    if location is None:
        return chosen, []
    selected: list[Job] = []
    mistakes: list[str] = []
    for job in chosen:
        if job.settings and location in [loc.name for loc in job.settings.locations]:
            selected.append(job)
        elif not everything:
            mistakes.append(f"{job.name} doesn't back up to {location}")
    return selected, mistakes


def cmd_run(env: Mapping[str, str], names: Sequence[str], everything: bool, location: str | None) -> int:
    config = _load(env)
    if config is None:
        return 1
    if bool(names) == everything:
        _err("Name the jobs to run, or use --all.\n")
        return 2
    setup_logging()
    try:
        source = DockerSource(env)
        jobs = discover_jobs(config, source)
    except DockerUnavailableError as error:
        _err(f"Can't reach Docker: {error}\n")
        return 1
    by_name = {job.name: job for job in jobs}
    unknown = [name for name in names if name not in by_name]
    if unknown:
        _err(f"Unknown job {unknown[0]!r}. Jobs: {', '.join(sorted(by_name)) or 'none'}\n")
        return 2
    cancel = threading.Event()

    def interrupt(_signum: int, _frame: object) -> None:
        cancel.set()

    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    runner = JobRunner(
        config,
        StateStore(config.state_dir.value),
        in_container=source.exec,
        cancel=cancel,
        containers=source,
        reporter=_reporter(config),
    )
    selected, mistakes = select_runs(jobs, names, everything, location)
    for mistake in mistakes:
        _err(mistake + "\n")
    failed = bool(mistakes)
    for job in selected:
        outcome = runner.run(job, only=location)
        _out(_describe(outcome, _out_style()) + "\n")
        failed = failed or outcome.result == "failure"
    source.close()
    return 1 if failed else 0


def cmd_check(env: Mapping[str, str], location: str | None, repositories: bool = True, notify: bool = False) -> int:
    """Everything that can be wrong, in the order of what it takes: the configuration, the jobs, what the last runs left
    in the state, and (it reads from the remotes, so it is the slowest) the repositories."""
    config = _load(env)
    if config is None:
        return 1
    if location is not None and location not in config.locations:
        _err(f"Unknown location {location!r}. Locations: {', '.join(config.locations) or 'none'}\n")
        return 2
    style = _out_style()
    failed = False

    printed: list[str] = []

    def heading(title: str) -> None:
        _out(("\n" if printed else "") + style.paint(title, BOLD, CYAN) + "\n")
        printed.append(title)

    heading("Configuration")
    _out(style.mark("ok", "valid") + "\n")
    for warning in config.warnings:
        _out(style.mark("warning", warning) + "\n")

    heading("Jobs")
    jobs, docker_error = discover(config, env)
    if jobs is None:
        _out(style.mark("error", f"can't reach Docker: {docker_error}") + "\n")
        failed = True
    else:
        for job in jobs:
            for problem in job.problems:
                _out(style.mark("error", f"{job.name}: {problem}") + "\n")
                failed = True
        if not any(job.problems for job in jobs):
            _out(style.mark("ok", f"{len(jobs)} {'job' if len(jobs) == 1 else 'jobs'}") + "\n")

    heading("Runs")
    store = StateStore(config.state_dir.value)
    found = health_problems(
        store.all(), datetime.now().astimezone(), config.overdue_factor.value, maintenance=store.all_maintenance()
    )
    for problem in found:
        _out(style.mark("error", problem) + "\n")
    if found:
        failed = True
    else:
        _out(style.mark("ok", "no failed or overdue runs") + "\n")

    if notify:
        heading("Notifications")
        setup_logging()
        urls = config.notification_urls.value
        if not urls:
            _out(style.mark("warning", "no notification URLs are configured, nothing to test") + "\n")
        for number, (url, result) in enumerate(zip(urls, send_test_notifications(urls), strict=True), start=1):
            # Never the URL itself, it holds the token: its scheme says which service it is
            label = f"URL {number} ({mask_url(url)})"
            if result == "sent":
                _out(style.mark("ok", f"{label}: test notification sent") + "\n")
            else:
                reason = "isn't a URL Apprise understands" if result == "invalid" else "couldn't be reached"
                _out(style.mark("error", f"{label}: {reason}") + "\n")
                failed = True

    if repositories:
        heading("Repositories")
        setup_logging()
        cancel = threading.Event()

        def interrupt(_signum: int, _frame: object) -> None:
            cancel.set()

        signal.signal(signal.SIGINT, interrupt)
        signal.signal(signal.SIGTERM, interrupt)
        runner = JobRunner(config, store, in_container=_no_docker, cancel=cancel)
        for name in [location] if location else list(config.locations):
            outcome = runner.maintain("check", name)
            if outcome.result == "success":
                _out(style.mark("ok", f"{name}: ok") + "\n")
            else:
                _out(style.mark("error", f"{name}: {outcome.error}") + "\n")
            failed = failed or outcome.result == "failure"

        heading("Dangling backups")
        _check_dangling(config, jobs, location, cancel, style)
    return 1 if failed else 0


def _check_dangling(
    config: GlobalConfig, jobs: Sequence[Job] | None, location: str | None, cancel: threading.Event, style: Style
) -> None:
    """The snapshots no job makes any more. They are only a warning: keeping the history of a removed app can be on
    purpose, and `forget-job` deletes it for good."""
    if jobs is None:
        _out(style.mark("warning", "can't tell without Docker which jobs are gone") + "\n")
        return
    found: dict[str, list[SnapshotInfo]] = {}
    for name in [location] if location else list(config.locations):
        try:
            found[name] = Repository(name, config.locations[name].location, cancel).snapshots()
        except ResticError as error:
            _out(style.mark("warning", f"{name}: can't list the snapshots: {error}") + "\n")
    current = {job.name: None if job.settings is None else [loc.name for loc in job.settings.locations] for job in jobs}
    entries = find_dangling(found, current)
    if not entries:
        _out(style.mark("ok", "every snapshot belongs to a job") + "\n")
        return
    for entry in entries:
        why = "the job is gone" if entry.job not in current else f"{entry.job} doesn't back up to {entry.location} now"
        count = f"{len(entry.snapshots)} {'snapshot' if len(entry.snapshots) == 1 else 'snapshots'}"
        newest = entry.newest.astimezone().strftime("%Y-%m-%d")
        _out(style.mark("warning", f"{entry.job} in {entry.location}: {count}, newest {newest}, {why}") + "\n")
    _out("Remove them with:\n")
    for command in forget_commands(entries, current, location):
        _out("  " + style.paint(command, BOLD) + "\n")


def _no_docker(*_args: object, **_kwargs: object) -> CommandResult:
    return CommandResult(None, error="there is no container to run this in")


def cmd_healthcheck(env: Mapping[str, str]) -> int:
    config = _load(env)
    if config is None:
        return 1
    store = StateStore(config.state_dir.value)
    found = health_problems(
        store.all(), datetime.now().astimezone(), config.overdue_factor.value, maintenance=store.all_maintenance()
    )
    for problem in found:
        _err(problem + "\n")
    if not found:
        _out(_out_style().mark("ok", "healthy") + "\n")
    return 1 if found else 0


def cmd_data(command: str, args: argparse.Namespace, env: Mapping[str, str]) -> int:
    config = _load(env)
    if config is None:
        return 1
    setup_logging()
    cancel = threading.Event()

    def interrupt(_signum: int, _frame: object) -> None:
        cancel.set()

    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    try:
        return run_data_command(command, args, config, env, cancel)
    except BrokenPipeError:
        # `backup files ... | head`
        sys.stderr.close()
        return 0


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    parser = build_parser(env)
    args = parser.parse_args(argv)
    match args.command:
        case "config":
            return cmd_config(env)
        case "jobs":
            return cmd_jobs(env)
        case "serve":
            return cmd_serve(env)
        case "run":
            return cmd_run(env, args.jobs, args.all, args.location)
        case "locations":
            return cmd_locations(env)
        case "check":
            return cmd_check(env, args.location, not args.no_repos, args.notify)
        case "_exec":
            return cli_helpers.run_exec(args.container, args.user, args.argv, env)
        case "_sqlite":
            return cli_helpers.run_sqlite(args.path)
        case "_helper":
            return cli_helpers.run_helper(
                args.container, args.argv, forward_env=args.forward_env, writable=args.writable, env=env
            )
        case "_entry":
            return cli_helpers.run_entry()
        case "_apply_restore":
            return cli_helpers.run_apply_restore(args.plan)
        case "snapshots" | "files" | "diff" | "restore" | "forget-job" | "restic":
            return cmd_data(args.command, args, env)
        case "healthcheck":
            return cmd_healthcheck(env)
        case _:
            parser.print_help(sys.stderr)
            return 2
