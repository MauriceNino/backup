"""How the log and the startup banner look: an icon per kind of line, color when it helps. No timestamps, `docker logs
--timestamps` and Compose add those where wanted."""

import logging
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TextIO

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
BLUE = "\033[34m"
MAGENTA = "\033[35m"
CYAN = "\033[36m"
GRAY = "\033[90m"

# Not a setting of a job: `debug` also shows the steps of a run and every restic command, in gray
LOG_LEVEL_VARIABLE = "BACKUP_LOG_LEVEL"

# The color of each kind of line, see `Style.icon`
KIND_CODES = {"ok": (GREEN,), "info": (CYAN,), "warning": (YELLOW,), "error": (RED,)}

_JOB_PREFIX = re.compile(r"^\[([^\]]+)\](?: |(?=\n))")


@dataclass(frozen=True)
class Style:
    color: bool = False
    unicode: bool = True

    def paint(self, text: str, *codes: str) -> str:
        return f"{''.join(codes)}{text}{RESET}" if self.color and codes else text

    @property
    def rule(self) -> str:
        return "─" if self.unicode else "-"

    def branch(self, last: bool) -> str:
        """The start of a detail line, hanging from the text of the line above."""
        if self.unicode:
            return "  └─" if last else "  ├─"
        return "  `-" if last else "  |-"

    def icon(self, kind: str) -> str:
        icons = {
            "ok": ("✓", "+"),
            "info": ("•", "-"),
            "warning": ("▲", "!"),
            "error": ("✗", "x"),
        }
        return icons[kind][0 if self.unicode else 1]

    def mark(self, kind: str, text: str) -> str:
        """`✓ text` in the color of the kind. Without color the text stays as it is, so pipes see no icons."""
        if not self.color:
            return text
        return f"{self.paint(self.icon(kind), BOLD, *KIND_CODES[kind])} {self.paint(text, *KIND_CODES[kind])}"


def detect_style(stream: TextIO, env: Mapping[str, str] | None = None) -> Style:
    """Color is on by default, as the output is mostly read through `docker logs`, which shows it. `NO_COLOR` and
    `TERM=dumb` turn it off, see https://no-color.org."""
    env = os.environ if env is None else env
    color = not env.get("NO_COLOR") and env.get("TERM") != "dumb"
    encoding = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
    return Style(color=color, unicode=encoding == "utf8")


def detect_output_style(stream: TextIO, env: Mapping[str, str] | None = None) -> Style:
    """The style of what the commands print, such as `backup jobs`. Unlike the log, this is often piped, so color is on
    for a terminal only. `NO_COLOR` and `TERM=dumb` turn it off, `FORCE_COLOR` turns it on."""
    env = os.environ if env is None else env
    base = detect_style(stream, env)
    if env.get("NO_COLOR") or env.get("TERM") == "dumb":
        color = False
    elif env.get("FORCE_COLOR") not in (None, "", "0"):
        color = True
    else:
        isatty = getattr(stream, "isatty", None)
        color = bool(isatty and isatty())
    return Style(color=color, unicode=base.unicode)


HEADING_WIDTH = 64
# The columns of detail rows: what, its schedule, when it runs next
_COLUMNS = ((), (CYAN,), (DIM,))


def align(rows: Sequence[Sequence[str]], style: Style | None = None) -> list[str]:
    """Rows of columns as lines, the columns lined up. With a style that has color, each column gets its own."""
    style = style or Style()
    widths = [max(len(row[i]) for row in rows) for i in range(max(len(row) for row in rows))]
    lines: list[str] = []
    for row in rows:
        cells = [
            style.paint(cell.ljust(widths[i]) if i < len(row) - 1 else cell, *_COLUMNS[min(i, len(_COLUMNS) - 1)])
            for i, cell in enumerate(row)
        ]
        lines.append("   ".join(cells))
    return lines


class LogFormatter(logging.Formatter):
    """`✓ [job] snapshot saved`: the icon says what kind of line it is. Success is marked with `extra={"ok": True}`.

    Two kinds of lines have a look of their own:

    - `extra={"heading": True}`: a section heading, set apart from the lines before it
    - `extra={"rows": [...]}`: the details under the first line, given as columns so they can be colored
    - `extra={"command": True}`: a command that was run (debug level), all gray
    """

    def __init__(self, style: Style) -> None:
        super().__init__()
        self._look = style

    def format(self, record: logging.LogRecord) -> str:
        style = self._look
        if getattr(record, "command", False):
            return style.paint(f"$ {record.getMessage()}", GRAY)
        if getattr(record, "heading", False) and record.levelno < logging.WARNING:
            title = record.getMessage()
            rule = style.rule * max(HEADING_WIDTH - len(title) - 1, 3)
            return f"\n{style.paint(title, BOLD, CYAN)} {style.paint(rule, DIM)}"
        if record.levelno >= logging.ERROR:
            kind, codes = "error", (RED,)
        elif record.levelno >= logging.WARNING:
            kind, codes = "warning", (YELLOW,)
        elif getattr(record, "ok", False):
            kind, codes = "ok", (GREEN,)
        else:
            kind, codes = "info", (CYAN,)
        message = record.getMessage()
        prefix = ""
        match = _JOB_PREFIX.match(message)
        if match:
            message = message[match.end() :]
            # `[name]` can be a line of its own, with the details under it
            prefix = style.paint(f"[{match.group(1)}]", BOLD) + (" " if message and message[0] != "\n" else "")
        if record.levelno >= logging.WARNING:
            message = style.paint(message, *codes)
        elif "\n" in message:
            # Details under the first line, as the branches of a tree under the icon
            first, *details = message.split("\n")
            rows: Sequence[Sequence[str]] | None = getattr(record, "rows", None)
            if rows:
                details = align(rows, style)
            branches = [
                style.paint(style.branch(last=i == len(details) - 1), DIM) + f" {line}"
                for i, line in enumerate(details)
            ]
            message = "\n".join([first, *branches])
        line = f"{style.paint(style.icon(kind), BOLD, *codes)} {prefix}{message}"
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        return line


def log_level(env: Mapping[str, str] | None = None) -> int:
    """`BACKUP_LOG_LEVEL`: `info` (the default) or `debug`. Anything else is the default."""
    env = os.environ if env is None else env
    return logging.DEBUG if env.get(LOG_LEVEL_VARIABLE, "").strip().lower() == "debug" else logging.INFO


def setup_logging() -> Style:
    style = detect_style(sys.stderr)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(LogFormatter(style))
    logging.basicConfig(level=log_level(), handlers=[handler], force=True)
    # Libraries (Docker's HTTP client, ...) have debug output of their own that nobody asked for
    for noisy in ("urllib3", "apprise", "docker"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return style
