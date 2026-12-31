"""One run of a job, and the maintenance of a location.

A run goes through: pre hooks, a snapshot to the primary location and to every `direct` location, post hooks, copies to
the `copy` locations, `restic forget` on each location, final hooks. A location with a schedule of its own is served
separately: in `copy` mode by a copy-only run (no hooks, nothing is read from the container), in `direct` mode by a full
run to that location alone.

The core of this module doesn't know Docker. Commands in containers come in as a `ContainerExec`, repositories through
a factory.
"""

import logging
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal

from backup.commands import CommandResult, ContainerExec, run_local
from backup.config.model import GlobalConfig, Location
from backup.config.resolve import JobLocation
from backup.containers import ContainerControl, StopError, StopGroup, StoppedStore, start_containers, stop_containers
from backup.errors import ConfigError
from backup.formatting import human_size
from backup.helper import HELPER_DATA
from backup.hooks import Hook, HookContext, Phase, Result, parse_hooks, run_phase
from backup.jobs import Job
from backup.locks import LocationLocks
from backup.notify import Reporter, Summary, summarize_maintenance, summarize_run
from backup.restic import (
    BackupOutcome,
    Repo,
    Repository,
    ResticError,
    job_tag,
    literal_exclude,
    translate_excludes,
)
from backup.snapshots import FILES_TAG, source_tag
from backup.state import PartState, StateStore
from backup.stdin import StdinPlan, database_owner_tags, plan_stdin

log = logging.getLogger("backup")

_SEVERITY: dict[Result, int] = {"success": 0, "warning": 1, "failure": 2}


RepoFactory = Callable[[str, Location], Repo]


def _combine(outcomes: Sequence[BackupOutcome]) -> BackupOutcome:
    """One outcome for the snapshots of a run in one location: the stdin backup and the files, when there are both. The
    id is the one of the last (the files), the data added is that of both."""
    if len(outcomes) == 1:
        return outcomes[0]
    added = [o.data_added for o in outcomes if o.data_added is not None]
    warnings = [o.warning for o in outcomes if o.warning]
    return BackupOutcome(
        outcomes[-1].snapshot_id, sum(added) if added else None, "; ".join(warnings) if warnings else None
    )


def _short(outcome: BackupOutcome) -> str:
    return (outcome.snapshot_id or "?")[:8]


def worse(a: Result, b: Result) -> Result:
    return a if _SEVERITY[a] >= _SEVERITY[b] else b


@dataclass(frozen=True)
class LocationOutcome:
    name: str
    # With `on_error: warn`, a location that failed only warns
    result: Result
    # Whether the data is there now: a warning can be a failure that didn't count
    saved: bool
    error: str | None = None
    snapshot_id: str | None = None


@dataclass(frozen=True)
class RunOutcome:
    job: str
    result: Result
    started: datetime
    finished: datetime
    errors: tuple[str, ...] = ()
    snapshot_id: str | None = None
    data_added: int | None = None
    locations: tuple[LocationOutcome, ...] = ()
    # Whether this was a full run of the job, or only the part for one location
    partial: bool = False

    @property
    def error(self) -> str | None:
        return "; ".join(self.errors) or None


@dataclass(frozen=True)
class MaintenanceOutcome:
    kind: str
    location: str
    result: Result
    error: str | None = None


@dataclass(frozen=True)
class RunPlan:
    primary: JobLocation
    # Where a snapshot is taken, inside the window of the hooks
    direct: tuple[JobLocation, ...]
    # Where the snapshot of the primary is copied to, after the post hooks
    copies: tuple[JobLocation, ...]
    hooks: bool

    @property
    def locations(self) -> tuple[JobLocation, ...]:
        return (*self.direct, *self.copies)


def make_plan(locations: Sequence[JobLocation], only: str | None) -> RunPlan:
    """What a run does. `only` limits it to one location, like the schedule of a location of its own does."""
    primary, others = locations[0], locations[1:]
    if only is None:
        return RunPlan(
            primary,
            (primary, *(loc for loc in others if loc.mode.value == "direct" and loc.own_schedule is None)),
            tuple(loc for loc in others if loc.mode.value == "copy" and loc.own_schedule is None),
            hooks=True,
        )
    target = next((loc for loc in locations if loc.name == only), None)
    if target is None:
        raise ValueError(
            f"{only!r} is not one of the locations of this job ({', '.join(loc.name for loc in locations)})"
        )
    if target.mode.value == "copy" and not target.primary:
        return RunPlan(primary, (), (target,), hooks=False)
    return RunPlan(primary, (target,), (), hooks=True)


def _local(argv: Sequence[str], env: Mapping[str, str], timeout: timedelta, user: str | None) -> CommandResult:
    return run_local(argv, env=env, timeout=timeout, user=user)


class _Progress:
    """What the locations of a run have done so far."""

    def __init__(self, job: str, plan: RunPlan) -> None:
        self.job = job
        self.plan = plan
        self.results: dict[str, LocationOutcome] = {}
        self.snapshots: dict[str, BackupOutcome] = {}
        # The ids of the snapshots per location as text: `e7690ae4 (sqlite) + 8f80b6dd (files)` when there are two
        self.snapshot_text: dict[str, str] = {}
        self.hook_errors: list[str] = []
        self.warnings: list[str] = []

    def done(self, location: JobLocation, *, error: str | None = None, warning: str | None = None) -> None:
        """Record how a location went. A failure counts as failure, or as a warning for a location that has
        `on_error: warn`. The primary can't be allowed to fail."""
        snapshot = self.snapshots.get(location.name)
        sid = snapshot.snapshot_id if snapshot else None
        if error is not None:
            result: Result = "warning" if (location.on_error.value == "warn" and not location.primary) else "failure"
            self.results[location.name] = LocationOutcome(location.name, result, False, error, sid)
            log.log(
                logging.WARNING if result == "warning" else logging.ERROR, "[%s] %s: %s", self.job, location.name, error
            )
        elif warning is not None:
            self.results[location.name] = LocationOutcome(location.name, "warning", True, warning, sid)
            log.warning("[%s] %s: %s", self.job, location.name, warning)
        else:
            self.results[location.name] = LocationOutcome(location.name, "success", True, None, sid)

    def failed(self, name: str) -> bool:
        return name in self.results and not self.results[name].saved

    @property
    def result(self) -> Result:
        result: Result = "success"
        for outcome in self.results.values():
            result = worse(result, outcome.result)
        return result

    @property
    def primary_ok(self) -> bool:
        return not self.failed(self.plan.primary.name)

    @property
    def errors(self) -> list[str]:
        errors: list[str] = []
        for outcome in self.results.values():
            if outcome.error:
                errors.append(
                    outcome.error if outcome.name == self.plan.primary.name else f"{outcome.name}: {outcome.error}"
                )
        return errors + self.hook_errors + self.warnings


class JobRunner:
    def __init__(
        self,
        config: GlobalConfig,
        state: StateStore,
        *,
        in_container: ContainerExec,
        cancel: threading.Event,
        locks: LocationLocks | None = None,
        containers: ContainerControl | None = None,
        reporter: Reporter | None = None,
        repo_factory: RepoFactory | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._config = config
        self._state = state
        self._in_container = in_container
        self._cancel = cancel
        self._locks = locks or LocationLocks()
        self._containers = containers
        self._reporter = reporter
        self._stopped = StoppedStore(state.directory.parent)
        self._environ = dict(os.environ if environ is None else environ)
        self._repo_factory: RepoFactory = repo_factory or (lambda name, loc: Repository(name, loc, cancel))
        # What the helper that runs the command needs to reach Docker (`DOCKER_HOST` and the like)
        self._docker_env = {k: v for k, v in self._environ.items() if k.startswith("DOCKER_")}

    def _repo(self, name: str) -> Repo:
        return self._repo_factory(name, self._config.locations[name].location)

    # Jobs

    def run(self, job: Job, only: str | None = None, *, primary_only: bool = False) -> RunOutcome:
        """`primary_only` is the run of the API: a full run of the job (it counts as the last run, pings and runs all
        hooks) that stops at the primary location, because the caller waits for it."""
        started = datetime.now().astimezone()
        begin = time.monotonic()
        settings = job.settings
        # Monitoring is about the job, so a run of one location of it doesn't ping
        ping = settings.ping.value if settings and settings.ping and only is None else None
        if self._reporter is not None:
            self._reporter.started(ping)
        if settings is None or job.problems:
            outcome = self._fail(job, started, f"the job has problems and doesn't run: {'; '.join(job.problems)}")
        elif settings.stop.value and self._containers is None:
            outcome = self._fail(job, started, "backup.stop needs Docker, which can't be reached")
        else:
            try:
                plan = make_plan(settings.locations, settings.locations[0].name if primary_only else only)
            except ValueError as error:
                return self._fail(job, started, str(error))
            # Copies read the primary, so it is in use too
            used = sorted({plan.primary.name, *(loc.name for loc in plan.locations)})
            with self._locks.shared(used, self._cancel):
                outcome = self._run(job, plan, started, partial=only is not None)
        self._record(job.name, outcome, time.monotonic() - begin)
        if self._reporter is not None:
            self._reporter.run_finished(ping, self._summary(outcome))
        return outcome

    @staticmethod
    def _summary(outcome: RunOutcome) -> Summary:
        return summarize_run(
            outcome.job,
            outcome.result,
            outcome.started,
            outcome.finished,
            locations=[(loc.name, loc.result, loc.error) for loc in outcome.locations],
            data_added=outcome.data_added,
            snapshot_id=outcome.snapshot_id,
            errors=outcome.errors,
        )

    @staticmethod
    def _fail(job: Job, started: datetime, *errors: str) -> RunOutcome:
        for error in errors:
            log.error("[%s] %s", job.name, error)
        return RunOutcome(job.name, "failure", started, datetime.now().astimezone(), errors)

    def _record(self, name: str, outcome: RunOutcome, duration: float) -> None:
        state = self._state.get(name)
        if not outcome.partial:
            state.last_started = outcome.started.isoformat()
            state.last_finished = outcome.finished.isoformat()
            state.last_result = outcome.result
            state.last_error = outcome.error
            state.last_snapshot = outcome.snapshot_id
            state.last_duration = round(duration, 1)
            state.last_added = outcome.data_added
            if outcome.result != "failure":
                state.last_success = outcome.finished.isoformat()
        for location in outcome.locations:
            part = state.locations.setdefault(location.name, PartState())
            part.last_finished = outcome.finished.isoformat()
            part.last_result = location.result
            part.last_error = location.error
            if location.saved:
                part.last_success = outcome.finished.isoformat()
        self._state.put(name, state)

    def _run(self, job: Job, plan: RunPlan, started: datetime, *, partial: bool) -> RunOutcome:
        settings = job.settings
        assert settings is not None
        assert job.mounts is not None
        name = job.name
        try:
            hooks: dict[Phase, list[Hook]] = {
                "pre": parse_hooks("pre", settings.pre.value) if settings.pre and plan.hooks else [],
                "post": parse_hooks("post", settings.post.value) if settings.post and plan.hooks else [],
                "final": parse_hooks("final", settings.final.value) if settings.final and plan.hooks else [],
            }
        except ConfigError as error:
            return self._fail(job, started, f"invalid hooks: {error}")

        progress = _Progress(name, plan)

        def snapshot_id() -> str | None:
            primary = progress.snapshots.get(plan.primary.name)
            if primary and primary.snapshot_id:
                return primary.snapshot_id
            return next((s.snapshot_id for s in progress.snapshots.values() if s.snapshot_id), None)

        def phase(which: Phase, result: Result | None) -> list[str]:
            context = HookContext(
                name,
                job.target.name if job.target else None,
                bool(job.target and job.target.running),
                snapshot_id(),
                "; ".join(progress.errors) or None,
            )
            return run_phase(
                which,
                hooks[which],
                context,
                result,
                in_container=self._in_container,
                in_backup=_local,
                base_env=self._environ,
            ).failures

        targets = ", ".join(loc.name for loc in plan.locations)
        log.debug("[%s] starting, %s %s", name, "copying to" if not plan.direct else "backing up to", targets)

        # 1. pre
        pre_failed = False
        if plan.hooks:
            if self._cancel.is_set():
                progress.hook_errors.append("interrupted before the start")
                pre_failed = True
            elif failures := phase("pre", None):
                progress.hook_errors += failures
                pre_failed = True

        # 2. stop the container, and what depends on it
        group: StopGroup | None = None
        if not pre_failed and plan.hooks and settings.stop.value:
            try:
                group = stop_containers(self._need_containers(), self._stopped, name, self._names_to_stop(job))
            except StopError as error:
                progress.hook_errors.append(str(error))
                log.error("[%s] %s", name, error)
                pre_failed = True

        # 3. snapshots: the primary and the direct locations, inside the window of the hooks. They don't depend on each
        # other, so one that fails doesn't stop the others.
        try:
            if not pre_failed:
                self._snapshots(job, plan, progress)
        finally:
            # 4. start what was stopped, whatever happened
            if group is not None:
                report = start_containers(self._need_containers(), self._stopped, group)
                for problem in (*report.errors, *report.warnings):
                    log.error("[%s] %s", name, problem)
                progress.hook_errors += report.errors
                progress.warnings += report.warnings

        # The result the post hooks see: everything up to here
        before_post: Result = "failure" if pre_failed else progress.result

        # 5. post: always, it undoes what pre did
        if plan.hooks and (post_failures := phase("post", before_post)):
            progress.hook_errors += post_failures

        # 6. copies, after the window of the hooks. Without a snapshot of the primary there is nothing new to copy.
        if plan.copies and not (plan.direct and not progress.primary_ok) and not pre_failed:
            primary_repo = self._repo(plan.primary.name)
            for location in plan.copies:
                if self._cancel.is_set():
                    progress.done(location, error="interrupted")
                    continue
                try:
                    destination = self._repo(location.name)
                    destination.ensure(copy_from=primary_repo)
                    destination.copy_from(primary_repo, name)
                except ResticError as error:
                    progress.done(location, error="interrupted" if self._cancel.is_set() else str(error))
                    continue
                progress.done(location)
                log.debug("[%s] copied to %s", name, location.name, extra={"ok": True})
        elif plan.copies:
            names = ", ".join(loc.name for loc in plan.copies)
            log.warning("[%s] not copying to %s: nothing was saved to %s", name, names, plan.primary.name)

        # 7. forget, with the retention of this job on each location that has its data
        if not self._cancel.is_set():
            for location in plan.locations:
                outcome = progress.results.get(location.name)
                retention = location.retention.value if location.retention else None
                if outcome is None or not outcome.saved or retention is None or retention.is_empty:
                    continue
                try:
                    repo = self._repo(location.name)
                    repo.forget(name, retention, by_part=settings.with_files)
                    log.debug("[%s] retention applied on %s: %s", name, location.name, retention)
                except ResticError as error:
                    progress.done(location, error=str(error))

        result: Result = "failure" if (pre_failed or progress.hook_errors) else progress.result
        if result == "success" and progress.warnings:
            result = "warning"

        # 8. final: sees the result of the whole run. A failing final command can't fail a backup that exists.
        if plan.hooks:
            final_failures = phase("final", result)
            if final_failures:
                progress.hook_errors += final_failures
                if result == "success":
                    result = "warning"

        finished = datetime.now().astimezone()
        first = next((s for s in progress.snapshots.values()), None)
        saved_id = snapshot_id()
        text = progress.snapshot_text.get(plan.primary.name) or next(iter(progress.snapshot_text.values()), None)
        details = f", {'snapshots' if ' + ' in text else 'snapshot'} {text}" if text else ""
        if first and first.data_added is not None:
            details += f", {human_size(first.data_added)} added"
        log.log(
            {"success": logging.INFO, "warning": logging.WARNING}.get(result, logging.ERROR),
            "[%s] finished: %s in %.1fs%s",
            name,
            result,
            (finished - started).total_seconds(),
            details,
            extra={"ok": result == "success"},
        )
        return RunOutcome(
            name,
            result,
            started,
            finished,
            tuple(progress.errors),
            saved_id,
            first.data_added if first else None,
            tuple(progress.results.values()),
            partial,
        )

    def _need_containers(self) -> ContainerControl:
        assert self._containers is not None
        return self._containers

    def _names_to_stop(self, job: Job) -> list[str]:
        """The containers to stop in the order to stop them: what depends on the container first, then the container."""
        settings = job.settings
        assert settings is not None
        assert job.target is not None
        names: list[str] = []
        for service in settings.stop_with.value if settings.stop_with else ():
            project = job.target.project
            if project is None:
                raise StopError(f"backup.stop.with needs a Compose project, {job.target.name} isn't part of one")
            found = self._need_containers().service(project, service)
            if found is None:
                raise StopError(
                    f"backup.stop.with: the service {service} of the Compose project {project} has no container"
                )
            names.append(found)
        return [*names, job.target.name]

    def _snapshots(self, job: Job, plan: RunPlan, progress: "_Progress") -> None:
        settings = job.settings
        assert settings is not None
        assert job.mounts is not None
        name = job.name
        stdin: StdinPlan | None = None
        # The database of the sqlite preset is a source of its own, the files are the others
        sqlite = settings.sqlite_path
        database = next((s for s in job.mounts.sources if sqlite and s.target_path == sqlite), None)
        file_paths = settings.file_paths
        files = [s for s in job.mounts.sources if file_paths is None or s.target_path in file_paths]
        paths = [source.local_path for source in files]
        tags = [job_tag(name), FILES_TAG, *(source_tag(s.snapshot_path, s.target_path) for s in files)]
        excludes = translate_excludes(
            settings.exclude.value if settings.exclude else (), paths, HELPER_DATA if job.mounts.helper else None
        )
        if database is not None and files:
            # A copy of the files of a live database isn't a backup of it, and a stale journal next to the restored
            # database would break it: the stdin backup is the one of the database
            excludes += [literal_exclude(database.local_path + suffix) for suffix in ("", "-wal", "-shm", "-journal")]
        if settings.is_stdin:
            try:
                stdin = plan_stdin(
                    name,
                    job.target.name if job.target else None,
                    settings.stdin_preset.value if settings.stdin_preset else None,
                    settings.stdin_command.value if settings.stdin_command else None,
                    database.local_path if database else None,
                    settings.stdin_extension.value if settings.stdin_extension else None,
                    job.mounts.helper,
                )
                if stdin.kind != "sqlite" and not (job.target and job.target.running):
                    raise ConfigError(
                        f"container {job.target.name if job.target else '?'} isn't running, it can't be backed up"
                    )
            except ConfigError as error:
                for location in plan.direct:
                    progress.done(location, error=str(error))
                return
            if database is not None and plan.direct and not self._cancel.is_set():
                owner = database_owner_tags(database.local_path, job.mounts.helper, self._docker_env)
                stdin = replace(stdin, tags=(*stdin.tags, *owner))
        for location in plan.direct:
            if self._cancel.is_set():
                progress.done(location, error="interrupted")
                continue
            try:
                repo = self._repo(location.name)
                repo.ensure()
                outcomes: list[BackupOutcome] = []
                if stdin is not None:
                    log.debug("[%s] backing up from stdin (%s) to %s", name, stdin.kind, location.name)
                    outcomes.append(repo.backup_command(stdin.argv, stdin.filename, stdin.tags, self._docker_env))
                if stdin is None or files:
                    helper = job.mounts.helper
                    log.debug(
                        "[%s] backing up files (%s) to %s",
                        name,
                        ", ".join(s.target_path for s in files),
                        location.name,
                    )
                    outcomes.append(
                        repo.backup_paths(
                            paths, excludes, tags, helper=helper, env=self._docker_env if helper else None
                        )
                    )
            except ResticError as error:
                # With two snapshots, the one that was saved stays, but the location counts as failed: its retention
                # isn't applied, and the next run makes both again
                progress.done(location, error="interrupted" if self._cancel.is_set() else str(error))
                continue
            saved = _combine(outcomes)
            progress.snapshots[location.name] = saved
            if len(outcomes) > 1:
                # the stdin backup first, then the files
                kind = stdin.kind if stdin else "stdin"
                text = f"{_short(outcomes[0])} ({kind}) + {_short(outcomes[-1])} (files)"
            else:
                text = _short(outcomes[0])
            progress.snapshot_text[location.name] = text
            if saved.warning:
                progress.done(location, warning=f"the snapshot is incomplete: {saved.warning}")
            else:
                progress.done(location)
                log.debug("[%s] snapshot(s) %s saved to %s", name, text, location.name, extra={"ok": True})

    # Maintenance

    def maintain(self, kind: Literal["prune", "check"], location: str, *, quiet: bool = False) -> MaintenanceOutcome:
        """Prune or check a location. Waits for the running jobs on it, and holds new ones back meanwhile. With `quiet`
        the result isn't logged, for a caller that shows it itself (only the start is, it can take a while)."""
        config = self._config.locations[location].location
        with self._locks.exclusive(location, self._cancel) as held:
            if not held:
                return MaintenanceOutcome(kind, location, "failure", "interrupted before the start")
            error: str | None = None
            skipped = False
            try:
                repo = self._repo(location)
                if not repo.exists():
                    skipped = True
                    log.info("Not running %s on %s: the repository doesn't exist yet", kind, location)
                else:
                    log.info("Running %s on %s", kind, location)
                    if kind == "prune":
                        repo.prune()
                    else:
                        repo.check(config.check_read_data_subset)
            except ResticError as exc:
                error = "interrupted" if self._cancel.is_set() else str(exc)
        result: Result = "failure" if error else "success"
        if error and not quiet:
            log.error("%s of %s failed: %s", kind, location, error)
        elif not (error or skipped or quiet):
            log.info("%s of %s finished", kind, location, extra={"ok": True})
        if not skipped:
            self._record_maintenance(kind, location, result, error)
            if self._reporter is not None:
                self._reporter.maintenance_finished(summarize_maintenance(kind, location, result, error))
        return MaintenanceOutcome(kind, location, result, error)

    def _record_maintenance(self, kind: str, location: str, result: Result, error: str | None) -> None:
        parts = self._state.get_maintenance(location)
        part = parts.setdefault(kind, PartState())
        now = datetime.now().astimezone().isoformat()
        part.last_finished = now
        part.last_result = result
        part.last_error = error
        if result == "success":
            part.last_success = now
        self._state.put_maintenance(location, parts)
