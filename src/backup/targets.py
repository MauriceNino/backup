"""What the core knows about a container. Only `backup.docker` creates these, everything else just reads them."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Mount:
    kind: Literal["bind", "volume"]
    destination: str
    # The path on the host for a bind mount
    source: str
    # The volume name for a volume
    name: str | None
    read_only: bool
    # The folder of the volume that is mounted, when it isn't all of it
    subpath: str = ""


@dataclass(frozen=True)
class Target:
    """A container that may be backed up, or the backup container itself."""

    id: str
    name: str
    labels: Mapping[str, str]
    running: bool
    mounts: tuple[Mount, ...]
    project: str | None = None
    service: str | None = None

    @property
    def default_job_name(self) -> str:
        """`<compose project>-<service>`, or the container name."""
        if self.project and self.service:
            return f"{self.project}-{self.service}"
        return self.name
