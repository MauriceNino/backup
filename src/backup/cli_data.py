"""The commands that read and restore backups: snapshots, files, diff, restore and restic."""

import argparse
import os
import posixpath
import shlex
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, cast

from backup.config.model import GlobalConfig
from backup.containers import StopError, StopGroup, StoppedStore, start_containers, stop_containers
from backup.discovery import Discovery, try_discover
from backup.docker.client import ContainerActionError
from backup.forget import ForgetEntry, ForgetError, plan_forget
from backup.formatting import human_size
from backup.jobs import Job
from backup.logs import BOLD, CYAN, DIM, GREEN, MAGENTA, RED, YELLOW, Style, detect_output_style
from backup.restic import Repository, ResticError, restic_env, run_raw, stream_file
from backup.restore.plan import KEPT_PREFIX, RestoreError, RestoreFunction, RestorePlan, not_writable, plan_restore
from backup.restore.run import describe_plan, existing, restore_in_helper, restore_to_directory, shown_path
from backup.restore.swap import restore_in_place
from backup.snapshots import SnapshotError, SnapshotInfo, resolve_snapshot
from backup.stdin import restore_shell
from backup.targets import Mount

DEFAULT_RESTORE_DIRECTORY = "/restore"


class CommandFailedError(Exception):
    """Ends the command with this message on stderr and exit code 1."""


def _out(text: str) -> None:
    sys.stdout.write(text)


def _err(text: str) -> None:
    """An error: red with an icon on a terminal, as it is otherwise."""
    style = detect_output_style(sys.stderr)
    sys.stderr.write(style.mark("error", text.rstrip("\n")) + "\n" if style.color else text)


def _style() -> Style:
    return detect_output_style(sys.stdout)


def _say(kind: str, text: str) -> None:
    """A line about what is happening: `✓ Restored ...` on a terminal."""
    _out(_style().mark(kind, text) + "\n")


def _bold(text: str) -> str:
    return _style().paint(text, BOLD)


def _dim(text: str) -> str:
    return _style().paint(text, DIM)


def _when(moment: datetime) -> str:
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")


def default_locations(config: GlobalConfig) -> list[str]:
    configured = config.defaults.get("locations")
    if configured is not None:
        return list(configured.value)
    return list(config.locations) if len(config.locations) == 1 else []


def job_locations(config: GlobalConfig, job: Job | None) -> list[str]:
    """The locations a job backs up to, in order. For a job that isn't there any more, those of the job defaults."""
    if job is not None and job.settings is not None:
        return [loc.name for loc in job.settings.locations]
    return default_locations(config)


def pick_location(config: GlobalConfig, job: Job | None, requested: str | None) -> str:
    if requested is not None:
        if requested not in config.locations:
            raise CommandFailedError(
                f"Unknown location {requested!r}. Locations: {', '.join(config.locations) or 'none'}"
            )
        return requested
    names = job_locations(config, job)
    if not names:
        raise CommandFailedError(
            f"Can't tell which location to read. Name it with --location ({', '.join(config.locations) or 'none'})"
        )
    return names[0]


def _repository(config: GlobalConfig, name: str, cancel: threading.Event | None = None) -> Repository:
    return Repository(name, config.locations[name].location, cancel)


def _snapshots_of(repo: Repository, job_name: str) -> list[SnapshotInfo]:
    try:
        found = repo.snapshots(job_name)
    except ResticError as error:
        raise CommandFailedError(str(error)) from None
    if not found:
        raise CommandFailedError(f"There are no snapshots of {job_name} in {repo.name}")
    return found


def _is_id(snapshots: Sequence[SnapshotInfo], spec: str) -> bool:
    return len(spec) >= 4 and any(s.id.startswith(spec.lower()) for s in snapshots)


def _choose(snapshots: Sequence[SnapshotInfo], spec: str, repo: Repository, job_name: str) -> SnapshotInfo:
    """A job that backs up a stdin backup and files has snapshots of both: `latest` or a time picks among the files.
    An id picks that snapshot, whichever it is."""
    if not _is_id(snapshots, spec) and len({s.stdin is None for s in snapshots}) > 1:
        snapshots = [s for s in snapshots if s.stdin is None]
    try:
        return resolve_snapshot(snapshots, spec, datetime.now().astimezone())
    except SnapshotError as error:
        raise CommandFailedError(f"{job_name} in {repo.name}: {error}") from None


def _restore_parts(
    snapshots: Sequence[SnapshotInfo], spec: str, only: str | None, repo: Repository, job_name: str, job: Job | None
) -> list[SnapshotInfo]:
    """What to restore: the files and the stdin backup of a job that has both, the newest of each at `spec`, or one of
    them with `only` (`files` or `stdin`). An id is that snapshot alone. The files come first."""
    by_kind = {"files": [s for s in snapshots if s.stdin is None], "stdin": [s for s in snapshots if s.stdin]}
    flag = f"--only-{only}" if only else ""
    if _is_id(snapshots, spec):
        picked = _choose(snapshots, spec, repo, job_name)
        if only and ("stdin" if picked.stdin else "files") != only:
            raise CommandFailedError(f"Snapshot {picked.short_id} is a {picked.kind} backup, leave out {flag}.")
        return [picked]
    if only:
        if not by_kind[only]:
            raise CommandFailedError(f"{job_name} in {repo.name} has no {only} backups, leave out {flag}.")
        kinds = [only]
    elif job is not None and job.settings is not None and by_kind["files"] and by_kind["stdin"]:
        # What the job makes now, so snapshots from before it changed don't come back by surprise
        settings = job.settings
        kinds = [
            k
            for k, used in (("files", not settings.is_stdin or settings.with_files), ("stdin", settings.is_stdin))
            if used
        ]
    else:
        kinds = ["files", "stdin"]
    groups = [by_kind[kind] for kind in kinds if by_kind[kind]] or [list(snapshots)]
    chosen: list[SnapshotInfo] = []
    problems: list[str] = []
    now = datetime.now().astimezone()
    for group in groups:
        try:
            chosen.append(resolve_snapshot(group, spec, now))
        except SnapshotError as error:
            problems.append(str(error))
    if not chosen:
        raise CommandFailedError(f"{job_name} in {repo.name}: {problems[0]}")
    for problem in problems:
        _say("warning", f"Only part of the backup is restored: {problem}")
    return chosen


def cmd_snapshots(config: GlobalConfig, discovery: Discovery, job_name: str | None, location: str | None) -> int:
    job = discovery.job(job_name) if job_name else None
    if location is not None and location not in config.locations:
        raise CommandFailedError(f"Unknown location {location!r}. Locations: {', '.join(config.locations) or 'none'}")
    names = [location] if location else (job_locations(config, job) if job else list(config.locations))
    names = [name for name in names if name in config.locations]
    rows: list[tuple[datetime, tuple[str, ...]]] = []
    failed = False
    for name in names:
        try:
            for snapshot in _repository(config, name).snapshots(job_name):
                rows.append(
                    (
                        snapshot.time,
                        (
                            snapshot.short_id,
                            _when(snapshot.time),
                            snapshot.job or "-",
                            snapshot.kind,
                            name,
                            human_size(snapshot.size),
                        ),
                    )
                )
        except ResticError as error:
            _err(f"{name}: {error}\n")
            failed = True
    if not rows and not failed:
        _out(_dim(f"No snapshots{' of ' + job_name if job_name else ''}.") + "\n")
        return 0
    from backup.render import table

    lines = table(
        [("ID", "TIME", "JOB", "TYPE", "LOCATION", "SIZE"), *(r for _, r in sorted(rows))],
        style=_style(),
        header=True,
        columns=((YELLOW,), (), (BOLD,), (), (CYAN,), (DIM,)),
    )
    _out("\n".join(lines) + "\n")
    return 1 if failed else 0


def _format_node(node: Mapping[str, object], shown: str) -> str:
    permissions = str(node.get("permissions") or "-")
    size = node.get("size")
    mtime = node.get("mtime")
    stamp = _when(datetime.fromisoformat(str(mtime))) if mtime else "-"
    style = _style()
    is_dir = node.get("type") == "dir"
    path = style.paint(shown, BOLD, CYAN) if is_dir else shown
    meta = f"{permissions:<11} {size if isinstance(size, int) else '':>10} {stamp}"
    return f"{style.paint(meta, DIM)}  {path}"


def cmd_files(
    config: GlobalConfig, discovery: Discovery, job_name: str, spec: str, path: str | None, location: str | None
) -> int:
    name = pick_location(config, discovery.job(job_name), location)
    repo = _repository(config, name)
    snapshot = _choose(_snapshots_of(repo, job_name), spec, repo, job_name)
    try:
        plan = plan_restore(
            snapshot,
            [path] if path else [],
            stamp="",
            node_type=lambda folder: repo.node_type(snapshot.id, folder),
            directory="",
        )
        _out(
            f"{_bold(f'Snapshot {snapshot.short_id}')} of {_bold(job_name)} "
            f"{_dim(f'({_when(snapshot.time)})')} in {_style().paint(name, CYAN)}\n"
        )
        for item in plan.items:
            for part in item.parts:
                for node in repo.ls(snapshot.id, item.folder, part):
                    relative = str(node.get("path", "/"))
                    _out(_format_node(node, posixpath.join(item.target_path, relative.lstrip("/"))) + "\n")
    except (RestoreError, ResticError) as error:
        raise CommandFailedError(str(error)) from None
    return 0


def _counts(raw: object) -> tuple[int, int | None]:
    """`(files, bytes)` of the `added` or `removed` part of restic's statistics."""
    if not isinstance(raw, dict):
        return 0, None
    items = cast("dict[str, Any]", raw)
    files, size = items.get("files"), items.get("bytes")
    return files if isinstance(files, int) else 0, size if isinstance(size, int) else None


def cmd_diff(
    config: GlobalConfig, discovery: Discovery, job_name: str, first: str, second: str, location: str | None
) -> int:
    name = pick_location(config, discovery.job(job_name), location)
    repo = _repository(config, name)
    snapshots = _snapshots_of(repo, job_name)
    one, two = _choose(snapshots, first, repo, job_name), _choose(snapshots, second, repo, job_name)
    mapping = sorted(
        {local: target for s in (one, two) for target, local in s.sources}.items(), key=lambda p: -len(p[0])
    )

    def shown(path: str) -> str:
        for local, target in mapping:
            if path == local or path.startswith(local.rstrip("/") + "/"):
                return target.rstrip("/") + path[len(local.rstrip("/")) :]
        return path

    style = _style()
    _out(
        f"Comparing {_bold(one.short_id)} {_dim(f'({_when(one.time)})')} with {_bold(two.short_id)} "
        f"{_dim(f'({_when(two.time)})')} of {_bold(job_name)}\n"
    )
    modifier_codes = {"+": (GREEN,), "-": (RED,), "M": (YELLOW,), "T": (MAGENTA,), "U": (DIM,), "?": (DIM,)}
    try:
        for message in repo.diff(one.id, two.id):
            if message.get("message_type") == "change":
                modifier = str(message.get("modifier", "?"))
                codes = modifier_codes.get(modifier[:1], ())
                _out(f"{style.paint(f'{modifier:<2}', BOLD, *codes)} {shown(str(message.get('path', '')))}\n")
            elif message.get("message_type") == "statistics":
                added, removed = _counts(message.get("added")), _counts(message.get("removed"))
                _out(
                    f"\n{style.paint(str(message.get('changed_files', 0)), BOLD)} files changed, "
                    f"{style.paint(f'{added[0]} added ({human_size(added[1])})', GREEN)}, "
                    f"{style.paint(f'{removed[0]} removed ({human_size(removed[1])})', RED)}\n"
                )
    except ResticError as error:
        raise CommandFailedError(str(error)) from None
    return 0


def cmd_restic(config: GlobalConfig, location: str, args: Sequence[str]) -> int:
    if location not in config.locations:
        raise CommandFailedError(f"Unknown location {location!r}. Locations: {', '.join(config.locations) or 'none'}")
    arguments = list(args[1:] if args and args[0] == "--" else args)
    if not arguments:
        raise CommandFailedError("Say what restic should do, for example: backup restic local -- snapshots")
    try:
        return run_raw(config.locations[location].location, arguments)
    except ResticError as error:
        raise CommandFailedError(str(error)) from None


def cmd_forget_job(
    config: GlobalConfig,
    discovery: Discovery,
    names: Sequence[str],
    unseen_for: int | None,
    location: str | None,
    *,
    prune: bool,
    force: bool,
    dry_run: bool,
    yes: bool,
    cancel: threading.Event,
) -> int:
    """Remove all snapshots of jobs that are gone from the repositories."""
    if location is not None and location not in config.locations:
        raise CommandFailedError(f"Unknown location {location!r}. Locations: {', '.join(config.locations) or 'none'}")
    locations = [location] if location else list(config.locations)
    repos = {name: _repository(config, name, cancel) for name in locations}
    found: dict[str, list[SnapshotInfo]] = {}
    for name, repo in repos.items():
        try:
            found[name] = repo.snapshots()
        except ResticError as error:
            # With a location missing, a job could look old that has recent snapshots there
            raise CommandFailedError(f"{name}: {error}\nNothing was changed.") from None
    existing = None if discovery.jobs is None else {job.name for job in discovery.jobs}
    now = datetime.now().astimezone()
    try:
        entries = plan_forget(found, existing, names, unseen_for, now, force=force)
    except ForgetError as error:
        raise CommandFailedError(str(error)) from None
    if not entries:
        _out(_dim(f"No job to remove: none is gone for {unseen_for} days or more.") + "\n")
        return 0
    from backup.render import table

    rows = [
        ("JOB", "LOCATION", "SNAPSHOTS", "NEWEST"),
        *((e.job, e.location, str(len(e.snapshots)), _when(e.newest)) for e in entries),
    ]
    _out("\n".join(table(rows, style=_style(), header=True, columns=((BOLD,), (CYAN,), (RED,), (DIM,)))) + "\n")
    if existing is None and names:
        _say("warning", f"Docker can't be reached ({discovery.error}), so it wasn't checked that these jobs are gone.")
    if dry_run:
        _say("info", "Dry run, nothing was changed.")
        return 0
    total = sum(len(e.snapshots) for e in entries)
    later = "" if prune else " Their data is removed from the repositories by the next prune."
    _confirm(f"This forgets {total} snapshots of {len({e.job for e in entries})} job(s) for good.{later}", yes)
    return _forget_entries(entries, repos, prune)


def _forget_entries(entries: Sequence[ForgetEntry], repos: Mapping[str, Repository], prune: bool) -> int:
    failed = False
    touched: list[str] = []
    for entry in entries:
        try:
            repos[entry.location].forget_snapshots([s.id for s in entry.snapshots])
        except ResticError as error:
            _err(f"{entry.job} in {entry.location}: {error}\n")
            failed = True
            continue
        _say("ok", f"Forgot {len(entry.snapshots)} snapshots of {entry.job} in {entry.location}")
        if entry.location not in touched:
            touched.append(entry.location)
    if prune:
        for name in touched:
            _say("info", f"Pruning {name}, which can take a while")
            try:
                repos[name].prune()
            except ResticError as error:
                _err(f"{name}: {error}\n")
                failed = True
    return 1 if failed else 0


WRITABLE_MOUNTS = "/writable"


def _rerun_command(plan: RestorePlan, args: "RestoreArguments", service: str = "backup") -> str:
    """The command that does the same restore in a one-off container that mounts the data a second time, writable. The
    mounts of the Compose file can't be changed with `-v` (`:ro` stays), so the data is mounted somewhere else as well,
    and `--use-aliases` gives the container the name of the service. `service` is the Compose service of the backup
    container."""
    mounts: dict[str, str] = {}
    names: set[str] = set()
    for item in plan.items:
        source = item.source
        if source is not None and not source.writable and source.local_mount.destination not in mounts:
            local = source.local_mount
            origin = local.name if local.kind == "volume" else local.source
            # Two mounts can end in the same folder name
            base = posixpath.basename(local.destination.rstrip("/")) or "root"
            name, number = base, 1
            while name in names:
                number += 1
                name = f"{base}-{number}"
            names.add(name)
            mounts[local.destination] = f"{origin}:{WRITABLE_MOUNTS}/{name}:rw"
    parts = ["docker", "compose", "run", "--rm", "--use-aliases"]
    parts += [arg for mount in mounts.values() for arg in ("-v", mount)]
    parts += [service, "restore", args.job, args.snapshot, "--in-place"]
    if args.location:
        parts += ["--location", args.location]
    for path in args.paths:
        parts += ["--path", path]
    if args.no_keep:
        parts.append("--no-keep")
    if args.no_stop:
        parts.append("--no-stop")
    if args.no_start:
        parts.append("--no-start")
    return " ".join(shlex.quote(part) for part in parts)


class RestoreArguments:
    def __init__(
        self,
        job: str,
        snapshot: str,
        location: str | None,
        paths: Sequence[str],
        to: str | None,
        in_place: bool,
        yes: bool,
        dry_run: bool,
        no_keep: bool,
        no_stop: bool = False,
        no_start: bool = False,
        only_files: bool = False,
        only_stdin: bool = False,
    ) -> None:
        self.job, self.snapshot, self.location, self.paths = job, snapshot, location, list(paths)
        self.to, self.in_place, self.yes, self.dry_run, self.no_keep = to, in_place, yes, dry_run, no_keep
        self.no_stop, self.no_start = no_stop, no_start
        self.only_files, self.only_stdin = only_files, only_stdin


def _own_service(discovery: Discovery) -> str:
    """The Compose service of the backup container, for the command that is printed. `backup` if it can't be told."""
    if discovery.source is None:
        return "backup"
    try:
        own, _ = discovery.source.own()
    except Exception:
        return "backup"
    return own.service if own is not None and own.service else "backup"


def _read_only_problem(plan: RestorePlan, args: "RestoreArguments", discovery: Discovery) -> str | None:
    """Why an in-place restore can't write, with what to do about it. None when every mount is writable."""
    blocked = not_writable(plan)
    if not blocked:
        return None
    by_target = [s for s in blocked if s.target_read_only]
    if by_target:
        paths = ", ".join(sorted({s.target_path for s in by_target}))
        return (
            f"The container mounts {paths} read-only itself, so it is not meant to be written to and a restore in "
            "place won't touch it. Restore into a directory with --to instead and copy what you need."
        )
    mounts = ", ".join(sorted({s.local_mount.destination for s in blocked}))
    return (
        f"The backup container mounts {mounts} read-only, so it can't restore into it. "
        "Run the restore in a one-off container where the mounts are writable, from the folder of your Compose "
        "file:\n\n"
        f"  {_rerun_command(plan, args, _own_service(discovery))}\n\n"
        "(Or mount the data read-write in the backup container, then this command restores right away.)"
    )


def _confirm(question: str, yes: bool) -> None:
    if yes:
        return
    if not sys.stdin.isatty():
        raise CommandFailedError(
            f"{question}\nThis needs a confirmation, and there is no terminal to ask on. Use --yes."
        )
    style = _style()
    answer = input(f"{style.mark('warning', question)}\n{style.paint('Continue? [y/N]', BOLD)} ")
    if answer.strip().lower() not in ("y", "yes"):
        raise CommandFailedError("Cancelled, nothing was changed.")


def cmd_restore(
    config: GlobalConfig,
    discovery: Discovery,
    args: RestoreArguments,
    cancel: threading.Event,
    env: Mapping[str, str] | None = None,
) -> int:
    if args.in_place and args.to:
        raise CommandFailedError("Use either --to or --in-place, not both.")
    job = discovery.job(args.job)
    name = pick_location(config, job, args.location)
    repo = _repository(config, name, cancel)
    only = "files" if args.only_files else "stdin" if args.only_stdin else None
    parts = _restore_parts(_snapshots_of(repo, args.job), args.snapshot, only, repo, args.job, job)
    if len(parts) > 1 and args.paths:
        raise CommandFailedError(
            "--path picks files of one of the snapshots: add --only-files (or --only-stdin for the database file)."
        )
    if len(parts) == 1 and parts[0].stdin in STREAM_KINDS and args.to is None:
        return _restore_stdin(config, discovery, args, parts[0], name, job)
    # With the files, a dump is fed into the container when everything goes back in place, and otherwise is written
    # into the directory next to them
    feed = next((s for s in parts if s.stdin in STREAM_KINDS), None) if args.in_place else None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")

    current = None
    mounts: tuple[Mount, ...] = ()
    target_name: str | None = None
    helper: str | None = None
    if args.in_place:
        if job is None or job.target is None or job.mounts is None or job.settings is None or job.problems:
            reason = "; ".join(job.problems) if job and job.problems else None
            where = discovery.error or reason or f"there is no job {args.job} on this host"
            raise CommandFailedError(f"Can't restore in place: {where}. Restore into a directory with --to instead.")
        current = {source.target_path: source for source in job.mounts.sources}
        mounts = job.target.mounts
        target_name = job.target.name
        helper = job.mounts.helper
    directory = None if args.in_place else (args.to or DEFAULT_RESTORE_DIRECTORY)
    plans: list[RestorePlan] = []
    for snapshot in parts:
        if snapshot is feed:
            continue
        try:
            plans.append(
                plan_restore(
                    snapshot,
                    args.paths,
                    stamp=stamp,
                    node_type=lambda folder, snapshot_id=snapshot.id: repo.node_type(snapshot_id, folder),
                    directory=directory,
                    current=current,
                    keep=not args.no_keep,
                    database=snapshot.stdin == "sqlite",
                    mounts=mounts,
                    helper=helper is not None,
                    has_content=lambda folder, snapshot_id=snapshot.id: repo.has_content(snapshot_id, folder),
                    owners=lambda folders, snapshot_id=snapshot.id: repo.owners(snapshot_id, folders),
                    spare=posixpath.join(config.state_dir.value, "before-restore", args.job, stamp),
                )
            )
        except (RestoreError, ResticError) as error:
            raise CommandFailedError(str(error)) from None

    running = bool(args.in_place and job and job.target and job.target.running)
    stop = running and not args.no_stop
    command: str | None = None
    if feed is not None:
        command = _stdin_restore_command(discovery, args, job, feed.stdin or "")
        if not running:
            raise CommandFailedError(
                f"{target_name} isn't running, so the {feed.stdin} backup can't be restored into it. "
                "Start it, or add --only-files."
            )
        if stop and args.no_start:
            raise CommandFailedError(
                f"--no-start leaves {target_name} stopped, so the {feed.stdin} backup can't be restored into it. "
                "Add --only-files to restore only the files."
            )
    for index, plan in enumerate(plans):
        last = index == len(plans) - 1
        lines = describe_plan(plan, target_name, name, stop, running, not args.no_start, footer=last)
        for number, line in enumerate(lines):
            _out((_bold(line) if number == 0 else line.replace("  ->  ", _dim("  ->  "))) + "\n")
    if feed is not None:
        assert target_name is not None
        _describe_feed(feed, args.job, name, target_name)
    if args.in_place:
        # Also for a dry run: it should say what the real thing would do, and that includes failing here
        for plan in plans:
            blocker = _read_only_problem(plan, args, discovery)
            if blocker:
                raise CommandFailedError(blocker)
    if args.dry_run:
        _say("info", "Dry run, nothing was changed.")
        return 0

    if args.in_place:
        what = "DELETED, not kept" if args.no_keep else "moved aside"
        question = f"This replaces the current data of {target_name} with the snapshot; what is there now is {what}."
        if feed is not None:
            question += f" Then the {feed.stdin} backup is fed into its restore command."
        _confirm(question, args.yes)
    else:
        assert directory is not None
        overwritten = [path for plan in plans for path in existing(plan)]
        if overwritten:
            _confirm("These exist and files in them are overwritten:\n  " + "\n  ".join(overwritten), args.yes)

    started = time.monotonic()
    last_progress = [0.0]

    def progress(fraction: float) -> None:
        if time.monotonic() - last_progress[0] >= 10:
            last_progress[0] = time.monotonic()
            sys.stderr.write(detect_output_style(sys.stderr).paint(f"  {fraction * 100:.0f}%", DIM) + "\n")

    def restore(snapshot_id: str, folder: str, target: str, includes: Sequence[str], excludes: Sequence[str]) -> int:
        return repo.restore(snapshot_id, folder, target, includes, progress, excludes)

    def in_place(restore_plan: RestorePlan) -> int:
        if helper is None:
            return restore_in_place(restore_plan, restore)
        # The data isn't mounted here: a helper container with the mounts of the container does the swap
        environment = os.environ if env is None else env
        helper_env = {
            **restic_env(config.locations[name].location),
            **{key: value for key, value in environment.items() if key.startswith("DOCKER_")},
        }
        return restore_in_helper(restore_plan, helper, helper_env, cancel)

    _perform(
        discovery, plans, args, target_name, stop, restore, in_place, started, StoppedStore(config.state_dir.value)
    )
    if feed is not None:
        assert command is not None
        assert target_name is not None
        try:
            _feed(config, discovery, name, feed, target_name, command)
        except CommandFailedError as error:
            raise CommandFailedError(f"The files are restored, but the {feed.stdin} backup isn't. {error}") from None
    return 0


def _perform(
    discovery: Discovery,
    plans: Sequence[RestorePlan],
    args: RestoreArguments,
    container: str | None,
    stop: bool,
    restore: RestoreFunction,
    in_place: Callable[[RestorePlan], int],
    started: float,
    store: StoppedStore,
) -> int:
    """Restores the plans in their order, in one stop of the container when they go back in place."""
    group: StopGroup | None = None
    key = f"restore-{args.job}"
    touched = False
    first = plans[0]
    files = 0
    try:
        if not first.in_place:
            for plan in plans:
                files += restore_to_directory(plan, restore)
        else:
            if stop:
                assert discovery.source is not None
                assert container is not None
                _say("info", f"Stopping {container}")
                group = stop_containers(discovery.source, store, key, [container])
            for plan in plans:
                touched = True
                files += in_place(plan)
            if group is not None and args.no_start:
                # Left stopped on purpose, so the record mustn't start it again after a restart
                store.clear(key)
                _say("info", f"{container} is left stopped. Start it with: docker start {container}")
                group = None
            elif group is not None:
                assert discovery.source is not None
                _say("info", f"Starting {container}")
                report = start_containers(discovery.source, store, group)
                for problem in (*report.errors, *report.warnings):
                    _err(f"{problem}\n")
                group = None
    except (ResticError, RestoreError, ContainerActionError, StopError, OSError) as error:
        message = f"The restore failed: {error}"
        if first.in_place:
            if not touched:
                message += "\nNothing was changed."
            else:
                message += (
                    "\nThe data is only swapped once the restore worked, so it should be as it was. "
                    f"If something looks wrong, look for files and folders called {KEPT_PREFIX}{first.stamp}."
                )
            if group is not None and group.names:
                # Left stopped on purpose, so the record mustn't start it again after a restart
                store.clear(key)
                message += (
                    f"\n{container} is stopped and was left that way. Start it again with: docker start {container}"
                )
        raise CommandFailedError(message) from None
    _say("ok", f"Restored {files} files and folders in {time.monotonic() - started:.0f}s.")
    if first.in_place and first.keep:
        marker = ".before-restore-" + first.stamp
        if any(not item.file_mount for plan in plans for item in plan.items):
            _say("info", f"What was there before is in the folders and files called {marker}. Remove them when done.")
        for item in (item for plan in plans for item in plan.items if item.kept):
            _say("info", f"The old content of {item.shown(item.parts[0])} is in {shown_path(item, item.kept)}")
    return 0


STREAM_KINDS = ("mariadb", "mysql", "postgres", "command")


def _stdin_restore_command(discovery: Discovery, args: "RestoreArguments", job: Job | None, kind: str) -> str:
    """The command in the container that reads a stdin backup back."""
    if job is None or job.target is None:
        reason = discovery.error or f"there is no job {args.job} on this host"
        raise CommandFailedError(
            f"Can't restore into the container: {reason}. --to DIR writes the file to a directory instead."
        )
    custom = job.settings.stdin_restore.value if job.settings and job.settings.stdin_restore else None
    command = restore_shell(kind, custom)
    if command is None:
        raise CommandFailedError(
            "This backup was made by a custom command, and there is no backup.stdin.restore to restore it with. "
            "Set it on the container, or use --to DIR to get the file."
        )
    return command


def _describe_feed(snapshot: SnapshotInfo, job_name: str, location: str, container: str) -> None:
    when = snapshot.time.astimezone().strftime("%Y-%m-%d %H:%M")
    _out(
        _bold(
            f"Restoring the {snapshot.stdin} backup of snapshot {snapshot.short_id} of {job_name} ({when}) "
            f"from {location}:"
        )
        + "\n"
    )
    _out(f"  {snapshot.paths[0]}{_dim('  ->  ')}the restore command in {container}\n")


def _feed(
    config: GlobalConfig, discovery: Discovery, location: str, snapshot: SnapshotInfo, container: str, command: str
) -> None:
    """Stream the backup into the restore command, which runs in the container."""
    assert discovery.source is not None
    started = time.monotonic()
    chunks = stream_file(config.locations[location].location, snapshot.id, snapshot.paths[0])
    result = discovery.source.exec_stdin(container, ["sh", "-c", command], chunks, user=None)
    output = result.output.strip()
    if output:
        _out(
            _bold("Output of the restore command:")
            + "\n"
            + _dim("\n".join(f"  {line}" for line in output.splitlines()[-20:]))
            + "\n"
        )
    if not result.ok:
        raise CommandFailedError(f"The restore failed: {result.describe(timedelta(0))}")
    _say("ok", f"Restored the {snapshot.stdin} backup in {time.monotonic() - started:.0f}s.")


def _restore_stdin(
    config: GlobalConfig,
    discovery: Discovery,
    args: "RestoreArguments",
    snapshot: SnapshotInfo,
    location: str,
    job: Job | None,
) -> int:
    """Feed a stdin backup back into the container it came from: the restore command runs there and reads it."""
    if args.paths:
        raise CommandFailedError("--path doesn't apply to this backup, which is restored as a whole.")
    if args.in_place:
        raise CommandFailedError(
            "This backup is restored by feeding it to the restore command of the running container, so leave out "
            "--in-place. --to DIR writes the file to a directory instead."
        )
    command = _stdin_restore_command(discovery, args, job, snapshot.stdin or "")
    assert job is not None
    assert job.target is not None
    if not job.target.running:
        raise CommandFailedError(f"{job.target.name} isn't running, so the backup can't be restored into it.")
    _describe_feed(snapshot, args.job, location, job.target.name)
    if args.dry_run:
        _say("info", "Dry run, nothing was changed.")
        return 0
    _confirm(
        f"This feeds the backup into the restore command of {job.target.name}, which is running. What the backup "
        "contains is overwritten, anything else stays.",
        args.yes,
    )
    _feed(config, discovery, location, snapshot, job.target.name, command)
    return 0


def add_parsers(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:  # pyright: ignore[reportPrivateUsage]
    snapshots = commands.add_parser("snapshots", help="list the snapshots of a job, or of all jobs")
    snapshots.add_argument("job", nargs="?", metavar="JOB")
    snapshots.add_argument("--location", metavar="NAME", help="only this location")

    files = commands.add_parser("files", help="browse the files of a snapshot, with the paths of the container")
    files.add_argument("job", metavar="JOB")
    files.add_argument("snapshot", nargs="?", default="latest", metavar="SNAPSHOT", help="an id, latest or a time")
    files.add_argument("path", nargs="?", metavar="PATH", help="only this folder or file of the container")
    files.add_argument("--location", metavar="NAME")

    diff = commands.add_parser("diff", help="what changed between two snapshots of a job")
    diff.add_argument("job", metavar="JOB")
    diff.add_argument("first", metavar="SNAPSHOT1")
    diff.add_argument("second", metavar="SNAPSHOT2")
    diff.add_argument("--location", metavar="NAME")

    restore = commands.add_parser("restore", help="restore the files of a snapshot")
    restore.add_argument("job", metavar="JOB")
    restore.add_argument("snapshot", nargs="?", default="latest", metavar="SNAPSHOT", help="an id, latest or a time")
    restore.add_argument("--location", metavar="NAME", help="read from this location instead of the primary one")
    restore.add_argument("--path", action="append", default=[], metavar="PATH", help="only this path of the container")
    only = restore.add_mutually_exclusive_group()
    only.add_argument(
        "--only-files", action="store_true", help="of a job with a stdin backup and files: only the files"
    )
    only.add_argument(
        "--only-stdin", action="store_true", help="of a job with a stdin backup and files: only the stdin backup"
    )
    where = restore.add_mutually_exclusive_group()
    where.add_argument("--to", metavar="DIR", help=f"restore into this directory (default {DEFAULT_RESTORE_DIRECTORY})")
    where.add_argument(
        "--in-place", action="store_true", help="replace the data of the container, which is stopped meanwhile"
    )
    restore.add_argument("--yes", action="store_true", help="don't ask")
    restore.add_argument("--dry-run", action="store_true", help="only say what would happen")
    restore.add_argument(
        "--no-keep", action="store_true", help="in place: delete the old data instead of moving it aside"
    )
    restore.add_argument(
        "--no-stop", action="store_true", help="in place: don't stop the container (so it isn't started either)"
    )
    restore.add_argument("--no-start", action="store_true", help="in place: leave the container stopped afterwards")

    forget = commands.add_parser(
        "forget-job", help="remove all snapshots of jobs that don't exist any more from the repositories"
    )
    forget.add_argument("jobs", nargs="*", metavar="JOB", help="the jobs to remove")
    forget.add_argument(
        "--unseen-for",
        type=int,
        metavar="DAYS",
        help="instead of naming jobs: every job that isn't on this host and has no snapshot from the last DAYS days",
    )
    forget.add_argument("--location", metavar="NAME", help="only this location")
    forget.add_argument("--prune", action="store_true", help="also prune now, instead of on the prune schedule")
    forget.add_argument("--force", action="store_true", help="also remove a job that still exists")
    forget.add_argument("--yes", action="store_true", help="don't ask")
    forget.add_argument("--dry-run", action="store_true", help="only say what would happen")

    raw = commands.add_parser("restic", help="run restic with the credentials of a location")
    raw.add_argument("location", metavar="LOCATION")
    raw.add_argument("args", nargs=argparse.REMAINDER, metavar="-- ARGS")


def run_data_command(
    command: str, args: argparse.Namespace, config: GlobalConfig, env: Mapping[str, str], cancel: threading.Event
) -> int:
    discovery = Discovery(None, None) if command == "restic" else try_discover(config, env)
    try:
        match command:
            case "restic":
                return cmd_restic(config, args.location, args.args)
            case "snapshots":
                return cmd_snapshots(config, discovery, args.job, args.location)
            case "files":
                return cmd_files(config, discovery, args.job, args.snapshot, args.path, args.location)
            case "diff":
                return cmd_diff(config, discovery, args.job, args.first, args.second, args.location)
            case "forget-job":
                return cmd_forget_job(
                    config,
                    discovery,
                    args.jobs,
                    args.unseen_for,
                    args.location,
                    prune=args.prune,
                    force=args.force,
                    dry_run=args.dry_run,
                    yes=args.yes,
                    cancel=cancel,
                )
            case _:
                restore_args = RestoreArguments(
                    args.job,
                    args.snapshot,
                    args.location,
                    args.path,
                    args.to,
                    args.in_place,
                    args.yes,
                    args.dry_run,
                    args.no_keep,
                    args.no_stop,
                    args.no_start,
                    args.only_files,
                    args.only_stdin,
                )
                return cmd_restore(config, discovery, restore_args, cancel, env)
    except CommandFailedError as error:
        _err(f"{error}\n")
        return 1
    finally:
        discovery.close()
