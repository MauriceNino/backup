"""One run of a job: pre hooks, backup, post hooks, forget, final hooks.

The core of this module doesn't know Docker. Commands in containers come in as a `ContainerExec`, repositories through
a factory.
"""

import logging
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from backup.commands import CommandResult, ContainerExec, run_local
from backup.config.model import GlobalConfig, Location
from backup.config.types import Retention
from backup.errors import ConfigError
from backup.hooks import Hook, HookContext, Phase, Result, parse_hooks, run_phase
from backup.jobs import Job
from backup.restic import BackupOutcome, Repository, ResticError, job_tag, translate_excludes
from backup.state import StateStore

log = logging.getLogger("backup")


class Repo(Protocol):
    def ensure(self) -> None: ...
    def backup_paths(self, paths: Sequence[str], excludes: Sequence[str], tags: Sequence[str]) -> BackupOutcome: ...
    def forget(self, job: str, retention: Retention) -> None: ...


RepoFactory = Callable[[str, Location], Repo]


@dataclass(frozen=True)
class RunOutcome:
    job: str
    result: Result
    started: datetime
    finished: datetime
    errors: tuple[str, ...] = ()
    snapshot_id: str | None = None
    data_added: int | None = None

    @property
    def error(self) -> str | None:
        return "; ".join(self.errors) or None


def _local(argv: Sequence[str], env: Mapping[str, str], timeout: timedelta, user: str | None) -> CommandResult:
    return run_local(argv, env=env, timeout=timeout, user=user)


class JobRunner:
    def __init__(
        self,
        config: GlobalConfig,
        state: StateStore,
        *,
        in_container: ContainerExec,
        cancel: threading.Event,
        repo_factory: RepoFactory | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._config = config
        self._state = state
        self._in_container = in_container
        self._cancel = cancel
        self._environ = dict(os.environ if environ is None else environ)
        self._repo_factory: RepoFactory = repo_factory or (lambda name, loc: Repository(name, loc, cancel))

    def run(self, job: Job) -> RunOutcome:
        started = datetime.now().astimezone()
        begin = time.monotonic()
        outcome = self._run(job, started)
        self._record(job.name, outcome, time.monotonic() - begin)
        return outcome

    def _record(self, name: str, outcome: RunOutcome, duration: float) -> None:
        state = self._state.get(name)
        state.last_started = outcome.started.isoformat()
        state.last_finished = outcome.finished.isoformat()
        state.last_result = outcome.result
        state.last_error = outcome.error
        state.last_snapshot = outcome.snapshot_id
        state.last_duration = round(duration, 1)
        state.last_added = outcome.data_added
        if outcome.result != "failure":
            state.last_success = outcome.finished.isoformat()
        self._state.put(name, state)

    @staticmethod
    def _fail(job: Job, started: datetime, *errors: str) -> RunOutcome:
        for error in errors:
            log.error("[%s] %s", job.name, error)
        return RunOutcome(job.name, "failure", started, datetime.now().astimezone(), errors)

    def _run(self, job: Job, started: datetime) -> RunOutcome:
        settings = job.settings
        name = job.name
        if settings is None or job.problems:
            return self._fail(job, started, f"the job has problems and doesn't run: {'; '.join(job.problems)}")
        if settings.is_dump:
            return self._fail(job, started, "database dumps can't be run yet")
        if settings.stop.value:
            return self._fail(job, started, "backup.stop can't be run yet")
        assert job.mounts is not None
        try:
            hooks: dict[Phase, list[Hook]] = {
                "pre": parse_hooks("pre", settings.pre.value) if settings.pre else [],
                "post": parse_hooks("post", settings.post.value) if settings.post else [],
                "final": parse_hooks("final", settings.final.value) if settings.final else [],
            }
        except ConfigError as error:
            return self._fail(job, started, f"invalid hooks: {error}")

        primary = settings.locations[0]
        location = self._config.locations[primary.name].location
        for other in settings.locations[1:]:
            log.warning("[%s] not backing up to %s: copies to other locations aren't available yet", name, other.name)

        def context(snapshot: str | None, errors: Sequence[str]) -> HookContext:
            return HookContext(
                name,
                job.target.name if job.target else None,
                bool(job.target and job.target.running),
                snapshot,
                "; ".join(errors) or None,
            )

        def phase(which: Phase, result: Result | None, snapshot: str | None, errors: Sequence[str]) -> list[str]:
            return run_phase(
                which,
                hooks[which],
                context(snapshot, errors),
                result,
                in_container=self._in_container,
                in_backup=_local,
                base_env=self._environ,
            ).failures

        log.info("[%s] starting, backing up to %s", name, primary.name)
        errors: list[str] = []
        result: Result = "success"
        snapshot: BackupOutcome | None = None

        # 1. pre
        if self._cancel.is_set():
            errors.append("interrupted before the start")
        else:
            failures = phase("pre", None, None, [])
            if failures:
                errors += failures

        # 3. snapshot
        if errors:
            result = "failure"
        else:
            try:
                repo = self._repo_factory(primary.name, location)
                repo.ensure()
                paths = [source.local_path for source in job.mounts.sources]
                excludes = translate_excludes(settings.exclude.value if settings.exclude else (), paths)
                snapshot = repo.backup_paths(paths, excludes, [job_tag(name)])
                if snapshot.warning:
                    result = "warning"
                    errors.append(f"the snapshot is incomplete: {snapshot.warning}")
                    log.warning("[%s] %s", name, errors[-1])
            except ResticError as error:
                result = "failure"
                errors.append("interrupted" if self._cancel.is_set() else str(error))
                log.error("[%s] %s", name, errors[-1])

        snapshot_id = snapshot.snapshot_id if snapshot else None
        if snapshot_id:
            log.info("[%s] snapshot %s saved to %s", name, snapshot_id[:8], primary.name)

        # 5. post: always, it undoes what pre did. `when` sees the result of the steps before.
        post_failures = phase("post", result, snapshot_id, errors)
        if post_failures:
            result = "failure"
            errors += post_failures

        # 7. forget
        retention = primary.retention.value if primary.retention else None
        if result != "failure" and retention is not None and not retention.is_empty:
            try:
                self._repo_factory(primary.name, location).forget(name, retention)
                log.info("[%s] retention applied on %s: %s", name, primary.name, retention)
            except ResticError as error:
                result = "failure"
                errors.append(str(error))
                log.error("[%s] %s", name, errors[-1])

        # 8. final: sees the result of the whole run. A failing final command can't fail a backup that exists.
        final_failures = phase("final", result, snapshot_id, errors)
        if final_failures:
            errors += final_failures
            if result == "success":
                result = "warning"

        finished = datetime.now().astimezone()
        log.log(
            logging.INFO if result != "failure" else logging.ERROR,
            "[%s] finished: %s in %.1fs",
            name,
            result,
            (finished - started).total_seconds(),
        )
        return RunOutcome(
            name, result, started, finished, tuple(errors), snapshot_id, snapshot.data_added if snapshot else None
        )
