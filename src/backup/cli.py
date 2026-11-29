"""The `backup` command line."""

import argparse
import sys
from collections.abc import Sequence

from backup import get_version


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="backup", description="Label-driven backup container for Docker hosts.")
    parser.add_argument("--version", action="version", version=f"backup {get_version()}")
    parser.add_subparsers(dest="command", metavar="COMMAND")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help(sys.stderr)
        return 2
    return 0
