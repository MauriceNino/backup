"""Who may use a location right now: runs share it, prune and check need it to themselves.

Jobs can run in parallel because restic's backup and copy only take shared locks. Prune and check need an exclusive one,
so they wait for the running jobs of the location, and new runs wait for them (a waiting prune also holds back new
runs, or it would never get its turn). This is within one backup container: restic's own repository locks protect
against everything else.
"""

import threading
from collections.abc import Collection, Generator
from contextlib import contextmanager

POLL = 0.5


class LocationLocks:
    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._users: dict[str, int] = {}
        self._exclusive: set[str] = set()
        self._waiting: dict[str, int] = {}

    def _blocked(self, names: Collection[str]) -> bool:
        return any(name in self._exclusive or self._waiting.get(name, 0) for name in names)

    @contextmanager
    def shared(self, names: Collection[str], cancel: threading.Event | None = None) -> Generator[bool]:
        """Hold all `names` together, which can't deadlock. Yields False when `cancel` was set while waiting: the caller
        carries on (and stops by itself, as it sees `cancel` too) without the locks."""
        held = False
        with self._condition:
            while self._blocked(names):
                if cancel is not None and cancel.is_set():
                    break
                self._condition.wait(POLL)
            else:
                held = True
                for name in names:
                    self._users[name] = self._users.get(name, 0) + 1
        try:
            yield held
        finally:
            if held:
                with self._condition:
                    for name in names:
                        self._users[name] -= 1
                    self._condition.notify_all()

    @contextmanager
    def exclusive(self, name: str, cancel: threading.Event | None = None) -> Generator[bool]:
        held = False
        with self._condition:
            self._waiting[name] = self._waiting.get(name, 0) + 1
            try:
                while self._users.get(name, 0) or name in self._exclusive:
                    if cancel is not None and cancel.is_set():
                        break
                    self._condition.wait(POLL)
                else:
                    held = True
                    self._exclusive.add(name)
            finally:
                self._waiting[name] -= 1
        try:
            yield held
        finally:
            if held:
                with self._condition:
                    self._exclusive.discard(name)
                    self._condition.notify_all()
