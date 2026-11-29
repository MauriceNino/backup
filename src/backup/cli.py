"""The `backup` command line."""

import argparse
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from backup import get_version
from backup.config.loader import load_global_config
from backup.config.model import GlobalConfig
from backup.docker.client import DockerSource, DockerUnavailableError
from backup.errors import ConfigProblems
from backup.healthcheck import problems as health_problems
from backup.jobs import Job, build_jobs
from backup.render import render_config, render_jobs
from backup.run import JobRunner, RunOutcome
from backup.scheduler import Scheduler
from backup.state import StateStore

log = logging.getLogger("backup")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="backup", description="Label-driven backup container for Docker hosts.")
    parser.add_argument("--version", action="version", version=f"backup {get_version()}")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.add_parser("config", help="show the effective configuration, secrets masked, and where each value is from")
    commands.add_parser("jobs", help="list the jobs with their schedules, locations and last result")
    commands.add_parser("serve", help="run the jobs on their schedules (the default of the image)")
    run = commands.add_parser("run", help="run jobs now")
    run.add_argument("jobs", nargs="*", metavar="JOB", help="the jobs to run")
    run.add_argument("--all", action="store_true", help="run every job")
    commands.add_parser("healthcheck", help="exit 1 if a job failed or is overdue")
    return parser


def _out(text: str) -> None:
    sys.stdout.write(text)


def _err(text: str) -> None:
    sys.stderr.write(text)


def discover_jobs(config: GlobalConfig, source: DockerSource) -> list[Job]:
    labelled = source.labelled(include_stopped=config.include_stopped.value)
    own, own_error = source.own()
    return build_jobs(config, labelled, own, own_error, source.find)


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
    _out(render_config(config, jobs, docker_error))
    return 1 if jobs is None or any(job.problems for job in jobs) else 0


def cmd_jobs(env: Mapping[str, str]) -> int:
    config = _load(env)
    if config is None:
        return 1
    jobs, docker_error = discover(config, env)
    if jobs is None:
        _err(f"Can't reach Docker: {docker_error}\n")
        return 1
    _out(render_jobs(jobs, datetime.now().astimezone(), StateStore(config.state_dir.value).all()))
    return 1 if any(job.problems for job in jobs) else 0


def _logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stderr,
    )


def _describe(outcome: RunOutcome) -> str:
    snapshot = f", snapshot {outcome.snapshot_id[:8]}" if outcome.snapshot_id else ""
    added = f", {outcome.data_added / 1024 / 1024:.1f} MiB added" if outcome.data_added is not None else ""
    error = f": {outcome.error}" if outcome.error else ""
    return f"{outcome.job}: {outcome.result}{snapshot}{added}{error}"


def cmd_serve(env: Mapping[str, str]) -> int:
    config = _load(env)
    if config is None:
        return 1
    _logging()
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
    runner = JobRunner(config, state, in_container=source.exec, cancel=stop)
    executor = ThreadPoolExecutor(max_workers=config.concurrency.value, thread_name_prefix="job")
    scheduler = Scheduler(state, lambda: discover_jobs(config, source), runner.run, executor, stop, wake)
    threading.Thread(target=source.watch, args=(wake.set, stop), daemon=True).start()
    log.info("backup %s started", get_version())
    try:
        scheduler.serve(lambda: datetime.now().astimezone(), time.monotonic)
    finally:
        # Running jobs are interrupted (`stop` is set), then run their post and final hooks before we exit
        executor.shutdown(wait=True)
        source.close()
    log.info("Stopped")
    return 0


def cmd_run(env: Mapping[str, str], names: Sequence[str], everything: bool) -> int:
    config = _load(env)
    if config is None:
        return 1
    if bool(names) == everything:
        _err("Name the jobs to run, or use --all.\n")
        return 2
    _logging()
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
    runner = JobRunner(config, StateStore(config.state_dir.value), in_container=source.exec, cancel=cancel)
    failed = False
    for job in jobs if everything else [by_name[name] for name in names]:
        outcome = runner.run(job)
        _out(_describe(outcome) + "\n")
        failed = failed or outcome.result == "failure"
    source.close()
    return 1 if failed else 0


def cmd_healthcheck(env: Mapping[str, str]) -> int:
    config = _load(env)
    if config is None:
        return 1
    found = health_problems(
        StateStore(config.state_dir.value).all(), datetime.now().astimezone(), config.overdue_factor.value
    )
    for problem in found:
        _err(problem + "\n")
    if not found:
        _out("healthy\n")
    return 1 if found else 0


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    match args.command:
        case "config":
            return cmd_config(env)
        case "jobs":
            return cmd_jobs(env)
        case "serve":
            return cmd_serve(env)
        case "run":
            return cmd_run(env, args.jobs, args.all)
        case "healthcheck":
            return cmd_healthcheck(env)
        case _:
            parser.print_help(sys.stderr)
            return 2
