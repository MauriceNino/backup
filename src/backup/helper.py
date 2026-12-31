"""Running a command in a helper container that has the mounts of another container, below `HELPER_DATA`.

The core only knows the command line of the process that does it (`helper_argv`, which is `backup _helper`, see
`backup.cli_helpers`): it starts the container, runs the command in it and passes its output and exit code on, so it can
stand in front of any command. Nothing here knows Docker.

The command and its environment travel over the standard input of the helper container, as one line of JSON. They are
never part of the configuration of the container: that is readable with `docker inspect`, and the environment holds the
credentials of the repository.
"""

import json
import sys
from collections.abc import Mapping, Sequence

# Not passed on: the helper container has its own, and the Docker variables only tell how to reach the Docker API
_OWN_VARIABLES = ("PATH", "HOME", "TMPDIR", "HOSTNAME")


# The folder of a helper container that holds the data: nothing of the backup container is mounted there, so no path of
# a target can clash with one of its mounts
HELPER_DATA = "/backup-data"


def helper_path(path: str) -> str:
    """Where a helper container sees the path `path` of the container it reads."""
    return HELPER_DATA + path


def helper_argv(container: str, *, forward_env: bool = False, writable: bool = False) -> tuple[str, ...]:
    """The start of a command line: what follows `--` runs in a helper container with the mounts of `container`, which
    are read-only unless `writable`. With `forward_env` the helper command gets the environment of this process (the
    credentials of a repository), without it only its own."""
    flags = [*(["--forward-env"] if forward_env else []), *(["--writable"] if writable else [])]
    return (sys.executable, "-m", "backup", "_helper", *flags, container, "--")


def forwarded_env(environ: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in environ.items() if key not in _OWN_VARIABLES and not key.startswith("DOCKER_")}


def encode_payload(argv: Sequence[str], env: Mapping[str, str]) -> bytes:
    return json.dumps({"argv": list(argv), "env": dict(env)}).encode() + b"\n"


def decode_payload(line: bytes) -> tuple[list[str], dict[str, str]]:
    """Raises ValueError when the line isn't what `encode_payload` makes."""
    try:
        data = json.loads(line)
        argv = [str(item) for item in data["argv"]]
        env = {str(key): str(value) for key, value in data["env"].items()}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError("no command to run") from None
    if not argv:
        raise ValueError("no command to run")
    return argv, env
