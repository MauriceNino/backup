"""The `backup` command line."""

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime

from backup import get_version
from backup.config.loader import load_global_config
from backup.config.model import GlobalConfig
from backup.docker.client import DockerSource, DockerUnavailableError
from backup.errors import ConfigProblems
from backup.jobs import Job, build_jobs
from backup.render import render_config, render_jobs


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="backup", description="Label-driven backup container for Docker hosts.")
    parser.add_argument("--version", action="version", version=f"backup {get_version()}")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.add_parser("config", help="show the effective configuration, secrets masked, and where each value is from")
    commands.add_parser("jobs", help="list the jobs with their schedules and locations")
    return parser


def _out(text: str) -> None:
    sys.stdout.write(text)


def _err(text: str) -> None:
    sys.stderr.write(text)


def discover(config: GlobalConfig, env: Mapping[str, str]) -> tuple[list[Job] | None, str | None]:
    """The jobs on this host, or None with the reason when Docker can't be reached."""
    try:
        source = DockerSource(env)
        try:
            labelled = source.labelled(include_stopped=config.include_stopped.value)
            own, own_error = source.own()
            return build_jobs(config, labelled, own, own_error, source.find), None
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
    _out(render_jobs(jobs, datetime.now().astimezone()))
    return 1 if any(job.problems for job in jobs) else 0


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    match args.command:
        case "config":
            return cmd_config(env)
        case "jobs":
            return cmd_jobs(env)
        case _:
            parser.print_help(sys.stderr)
            return 2
