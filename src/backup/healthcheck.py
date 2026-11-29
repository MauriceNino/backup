"""The container health: unhealthy when the last run of a job failed, or a job is overdue."""

from collections.abc import Mapping
from datetime import datetime

from backup.state import JobState


def problems(states: Mapping[str, JobState], now: datetime, factor: float) -> list[str]:
    """What is wrong, empty when healthy. A job is overdue when it has no successful run within `factor` times its
    interval, counted from its last success, or from when it was first seen."""
    found: list[str] = []
    for name, state in sorted(states.items()):
        if state.last_result == "failure":
            found.append(f"{name}: the last run failed ({state.last_error or 'see the logs'})")
        if state.interval is None:
            continue
        reference = state.last_success or state.since
        if reference is None:
            continue
        waited = (now - datetime.fromisoformat(reference)).total_seconds()
        if waited > factor * state.interval:
            what = "no successful run" if state.last_success is None else "the last success is too old"
            found.append(f"{name}: overdue, {what} for {waited / 3600:.1f}h (interval {state.interval / 3600:.1f}h)")
    return found
