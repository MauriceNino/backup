"""The container health: unhealthy when something failed on its last run, or is overdue."""

from collections.abc import Mapping
from datetime import datetime

from backup.state import JobState, PartState


def _span(seconds: float) -> str:
    if seconds < 120:
        return f"{seconds:.0f}s"
    if seconds < 7200:
        return f"{seconds / 60:.0f}m"
    if seconds < 172800:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def _overdue(label: str, part: PartState | JobState, now: datetime, factor: float) -> str | None:
    if part.interval is None:
        return None
    reference = part.last_success or part.since
    if reference is None:
        return None
    waited = (now - datetime.fromisoformat(reference)).total_seconds()
    if waited <= factor * part.interval:
        return None
    what = "no successful run" if part.last_success is None else "the last success is too old"
    return f"{label}: overdue, {what} for {_span(waited)} (interval {_span(part.interval)})"


def problems(
    states: Mapping[str, JobState],
    now: datetime,
    factor: float,
    maintenance: Mapping[str, Mapping[str, PartState]] | None = None,
) -> list[str]:
    """What is wrong, empty when healthy. Something is overdue when it has no successful run within `factor` times its
    interval, counted from its last success, or from when it was first seen. A location of a job only has an interval
    when it is served on a schedule of its own. A location that failed with `on_error: warn` only warns, so it isn't
    a failure here."""
    found: list[str] = []
    for name, state in sorted(states.items()):
        if state.last_result == "failure":
            found.append(f"{name}: the last run failed ({state.last_error or 'see the logs'})")
        if overdue := _overdue(name, state, now, factor):
            found.append(overdue)
        for location, part in sorted(state.locations.items()):
            label = f"{name} to {location}"
            if part.last_result == "failure":
                found.append(f"{label}: the last run failed ({part.last_error or 'see the logs'})")
            if overdue := _overdue(label, part, now, factor):
                found.append(overdue)
    for location, tasks in sorted((maintenance or {}).items()):
        for kind, part in sorted(tasks.items()):
            label = f"{kind} of {location}"
            if part.last_result == "failure":
                found.append(f"{label}: the last run failed ({part.last_error or 'see the logs'})")
            if overdue := _overdue(label, part, now, factor):
                found.append(overdue)
    return found
