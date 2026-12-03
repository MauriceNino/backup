"""Which jobs to remove from the repositories (`backup forget-job`): the ones that were named, or the ones that don't
exist on this host any more and haven't made a snapshot for a while; and which snapshots no job makes any more
(`backup check`). No restic and no Docker in here."""

import shlex
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from backup.snapshots import SnapshotInfo


class ForgetError(Exception):
    """The request can't be planned, the message says why and what to do."""


@dataclass(frozen=True)
class ForgetEntry:
    """All the snapshots of one job in one location."""

    job: str
    location: str
    snapshots: tuple[SnapshotInfo, ...]

    @property
    def newest(self) -> datetime:
        return max(snapshot.time for snapshot in self.snapshots)


def _entries(found: Mapping[str, Sequence[SnapshotInfo]], job: str) -> list[ForgetEntry]:
    entries: list[ForgetEntry] = []
    for location, snapshots in found.items():
        mine = tuple(s for s in snapshots if s.job == job)
        if mine:
            entries.append(ForgetEntry(job, location, mine))
    return entries


def find_dangling(
    found: Mapping[str, Sequence[SnapshotInfo]], jobs: Mapping[str, Collection[str] | None]
) -> list[ForgetEntry]:
    """The snapshots no job makes any more (`backup check`): of jobs that are gone, and of jobs that don't back up to
    that location any more. `jobs` are the locations of each job on this host now, None when its labels can't be read,
    so all of its snapshots are kept. Snapshots without a job tag weren't made by us and are left alone."""
    entries: list[ForgetEntry] = []
    for location, snapshots in found.items():
        for job in sorted({s.job for s in snapshots if s.job}):
            if job in jobs and (jobs[job] is None or location in (jobs[job] or ())):
                continue
            entries.append(ForgetEntry(job, location, tuple(s for s in snapshots if s.job == job)))
    return entries


def forget_commands(entries: Sequence[ForgetEntry], existing: Collection[str], location: str | None) -> list[str]:
    """The `forget-job` commands that remove `entries`: one for all the jobs that are gone, and one for each location
    a job that is still there doesn't back up to any more (that one takes --force)."""
    gone = sorted({e.job for e in entries if e.job not in existing})
    commands: list[str] = []
    if gone:
        only = f" --location {shlex.quote(location)}" if location else ""
        commands.append(f"cli forget-job {' '.join(shlex.quote(job) for job in gone)}{only}")
    for entry in entries:
        if entry.job in existing:
            commands.append(f"cli forget-job {shlex.quote(entry.job)} --location {shlex.quote(entry.location)} --force")
    return commands


def plan_forget(
    found: Mapping[str, Sequence[SnapshotInfo]],
    existing: Collection[str] | None,
    names: Sequence[str],
    unseen_days: int | None,
    now: datetime,
    *,
    force: bool = False,
) -> list[ForgetEntry]:
    """`found` are the snapshots of each location that is looked at. `existing` are the jobs that are on this host now,
    None when Docker can't be asked.

    Named jobs must not exist any more, unless `force`: removing the history of a running job is almost certainly a
    mistake, and the next backup would start from scratch. With `unseen_days`, every job that doesn't exist and whose
    newest snapshot in all of those locations is older than that. Nothing is chosen from a job that is still there."""
    if bool(names) == (unseen_days is not None):
        raise ForgetError("Name the jobs to remove, or use --unseen-for DAYS.")
    if names:
        entries: list[ForgetEntry] = []
        for name in dict.fromkeys(names):
            if existing is not None and name in existing and not force:
                raise ForgetError(
                    f"{name} still exists on this host, so it would just start over with its next backup. "
                    "Remove the container or its backup.enable label first, or use --force."
                )
            found_entries = _entries(found, name)
            if not found_entries:
                raise ForgetError(f"There are no snapshots of {name} in {', '.join(found) or 'any location'}.")
            entries += found_entries
        return entries
    assert unseen_days is not None
    if unseen_days < 1:
        raise ForgetError("--unseen-for takes a number of days, 1 or more.")
    if existing is None:
        raise ForgetError(
            "Which jobs are gone can only be told with Docker, and it can't be reached. "
            "Name the jobs instead: backup forget-job JOB"
        )
    limit = now - timedelta(days=unseen_days)
    jobs = sorted({s.job for snapshots in found.values() for s in snapshots if s.job} - set(existing))
    chosen: list[ForgetEntry] = []
    for job in jobs:
        entries = _entries(found, job)
        # The newest of all locations: a copy that was made late or a location that is served less often counts
        if max(entry.newest for entry in entries) < limit:
            chosen += entries
    return chosen
