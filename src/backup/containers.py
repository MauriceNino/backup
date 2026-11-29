"""Stopping containers for a backup (or a restore) and starting them again, also after a crash.

The names of the containers that are about to be stopped are written to the state volume first. If the backup container
dies before it has started them again, the next `backup serve` does it. Nothing here knows Docker: `ContainerControl`
is what the Docker module provides.
"""

import json
import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

log = logging.getLogger("backup")

HEALTH_TIMEOUT = 300.0


class ContainerControl(Protocol):
    def stop(self, name: str) -> None: ...
    def start(self, name: str) -> None: ...
    def is_running(self, name: str) -> bool: ...
    def wait_healthy(self, name: str, timeout: float) -> bool:
        """Until it is running and, if it has a health check, healthy. False when that doesn't happen in time."""
        ...

    def service(self, project: str, service: str) -> str | None:
        """The container of a service of a Compose project."""
        ...


class StopError(Exception):
    """A container couldn't be stopped, or can't be found."""


class StoppedStore:
    """One small file per job (or restore) in `<state>/stopped/`, so processes never write the same file."""

    def __init__(self, state_dir: str | Path) -> None:
        self.directory = Path(state_dir) / "stopped"

    def _path(self, key: str) -> Path:
        return self.directory / f"{key}.json"

    def put(self, key: str, names: Sequence[str]) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            temporary = self._path(key).with_suffix(f".{os.getpid()}.tmp")
            temporary.write_text(json.dumps({"stopped": list(names)}) + "\n", encoding="utf-8")
            temporary.replace(self._path(key))
        except OSError as error:
            # Without the record a crash leaves containers stopped, which is worth knowing, but not worth not backing up
            log.error("Can't record the containers that are stopped in %s: %s", self.directory, error.strerror)

    def clear(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def all(self) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        if not self.directory.is_dir():
            return found
        for path in sorted(self.directory.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                found[path.stem] = [str(n) for n in data["stopped"]]
            except (OSError, ValueError, KeyError, TypeError):
                log.warning("Ignoring the unreadable record %s", path)
        return found


@dataclass
class StopGroup:
    """The containers one job stopped, in the order they were stopped."""

    key: str
    names: list[str] = field(default_factory=lambda: [])


def stop_containers(control: ContainerControl, store: StoppedStore, key: str, names: Sequence[str]) -> StopGroup:
    """Stop the running ones of `names`, in this order. If one can't be stopped, the ones already stopped are started
    again and a StopError says what happened."""
    group = StopGroup(key)
    running = [name for name in names if control.is_running(name)]
    if not running:
        return group
    # Recorded before anything is stopped. Starting one that is still running later does no harm.
    store.put(key, running)
    for name in running:
        log.info("[%s] stopping %s", key, name)
        try:
            control.stop(name)
        except Exception as error:
            report = start_containers(control, store, group)
            raise StopError("; ".join([f"can't stop {name}: {error}", *report.errors])) from None
        group.names.append(name)
    return group


@dataclass
class StartReport:
    # A container that didn't start: whatever it ran is down
    errors: list[str] = field(default_factory=lambda: [])
    # One that started but isn't healthy yet
    warnings: list[str] = field(default_factory=lambda: [])


def start_containers(control: ContainerControl, store: StoppedStore, group: StopGroup) -> StartReport:
    """Start what was stopped, in the reverse order (what depends on the first is stopped first and started last), and
    wait for each to be healthy before the next. Forgets the record."""
    report = StartReport()
    for name in reversed(group.names):
        log.info("[%s] starting %s", group.key, name)
        try:
            control.start(name)
        except Exception as error:
            report.errors.append(f"can't start {name}: {error}")
            continue
        if not control.wait_healthy(name, HEALTH_TIMEOUT):
            report.warnings.append(f"{name} is not healthy {HEALTH_TIMEOUT:g}s after it was started")
    group.names.clear()
    store.clear(group.key)
    return report


def recover(control: ContainerControl, store: StoppedStore) -> None:
    """Start the containers that a run stopped and didn't start again, because the backup container ended meanwhile."""
    for key, names in store.all().items():
        log.warning("[%s] the backup container ended while %s were stopped, starting them", key, ", ".join(names))
        group = StopGroup(key, list(names))
        report = start_containers(control, store, group)
        for problem in report.errors:
            log.error("[%s] %s", key, problem)
        for problem in report.warnings:
            log.warning("[%s] %s", key, problem)
