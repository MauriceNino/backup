"""Label-driven backup container for Docker hosts, built on restic."""

from importlib.metadata import PackageNotFoundError, version


def get_version() -> str:
    try:
        return version("backup")
    except PackageNotFoundError:
        return "0.0.0"
