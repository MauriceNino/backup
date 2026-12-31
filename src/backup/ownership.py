"""Who a file or folder belongs to, and its mode: read from the disk, from restic or from a tag, and applied to the
disk. restic restores that for all that is in a folder, but not for the folder a restore goes into, and the dump of a
database has no owner at all."""

import contextlib
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

_TEXT = re.compile(r"(\d+):(\d+):([0-7]{1,4})")
# restic has the mode as Go does: the permissions are the usual ones, these three are somewhere else
_GO_SPECIAL = ((1 << 23, stat.S_ISUID), (1 << 22, stat.S_ISGID), (1 << 20, stat.S_ISVTX))


@dataclass(frozen=True)
class Ownership:
    uid: int
    gid: int
    mode: int

    @classmethod
    def of(cls, path: str) -> "Ownership":
        details = os.stat(path)
        return cls(details.st_uid, details.st_gid, stat.S_IMODE(details.st_mode))

    @classmethod
    def from_node(cls, node: Mapping[str, Any]) -> "Ownership | None":
        """From a node of `restic ls --json`, None when it doesn't say."""
        uid, gid, mode = node.get("uid"), node.get("gid"), node.get("mode")
        if not (isinstance(uid, int) and isinstance(gid, int) and isinstance(mode, int)):
            return None
        special = sum(bit for go_bit, bit in _GO_SPECIAL if mode & go_bit)
        return cls(uid, gid, mode & 0o777 | special)

    @classmethod
    def parse(cls, text: str) -> "Ownership | None":
        """What `str` makes, None for anything else."""
        match = _TEXT.fullmatch(text)
        return cls(int(match[1]), int(match[2]), int(match[3], 8)) if match else None

    def __str__(self) -> str:
        return f"{self.uid}:{self.gid}:{self.mode:o}"

    def apply(self, path: str) -> None:
        """Only root may give a file away, and only the owner may change its mode. Without those rights it stays."""
        # The owner first, changing it clears the setuid and setgid bits
        with contextlib.suppress(PermissionError):
            os.chown(path, self.uid, self.gid)
        with contextlib.suppress(PermissionError):
            os.chmod(path, self.mode)
