"""Telling people how backups went: notifications through Apprise, and pings of a monitoring URL.

`Reporter` is what a run talks to. It decides what to send, and `Notifier` and `Pinger` do the sending, so the core has
no idea of Apprise or HTTP. Nothing in here may fail a run: an unreachable chat or monitoring service is logged, and
that's it. The URLs are secrets (they hold tokens), so they never go into a log or a message.
"""

import logging
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import apprise

from backup.config.types import NotifyOn
from backup.formatting import duration_text, human_size

log = logging.getLogger("backup")

Result = Literal["success", "warning", "failure"]
PingKind = Literal["start", "success", "fail"]
PING_TIMEOUT = 10.0
MAX_BODY = 4000

_LEVELS = {
    "success": apprise.NotifyType.SUCCESS,
    "warning": apprise.NotifyType.WARNING,
    "failure": apprise.NotifyType.FAILURE,
}


@dataclass(frozen=True)
class Summary:
    """What a notification says. Built from a run or from maintenance of a location."""

    title: str
    body: str
    result: Result


class Notifier(Protocol):
    def send(self, summary: Summary) -> bool: ...


class Pinger(Protocol):
    def ping(self, url: str, kind: PingKind, message: str = "") -> bool: ...


def should_notify(result: Result, on: Sequence[NotifyOn]) -> bool:
    return result in on


def summarize_run(
    job: str,
    result: Result,
    started: datetime,
    finished: datetime,
    *,
    locations: Sequence[tuple[str, Result, str | None]],
    data_added: int | None,
    snapshot_id: str | None,
    errors: Sequence[str],
) -> Summary:
    lines = [f"Result: {result}"]
    if locations:
        parts = [f"{name} ({'ok' if res == 'success' else res})" for name, res, _ in locations]
        lines.append(f"Locations: {', '.join(parts)}")
    lines.append(f"Duration: {duration_text((finished - started).total_seconds())}")
    if data_added is not None:
        lines.append(f"Added: {human_size(data_added)}")
    if snapshot_id:
        lines.append(f"Snapshot: {snapshot_id[:8]}")
    if errors:
        lines.append("Error: " + "; ".join(errors))
    body = "\n".join(lines)
    return Summary(f"[backup] {job}: {result}", _cut(body), result)


def summarize_maintenance(kind: str, location: str, result: Result, error: str | None) -> Summary:
    body = f"{kind.capitalize()} of {location}: {result}" + (f"\nError: {error}" if error else "")
    return Summary(f"[backup] {kind} of {location}: {result}", _cut(body), result)


def _cut(text: str) -> str:
    return text if len(text) <= MAX_BODY else text[:MAX_BODY] + "..."


def build_ping_url(base: str, kind: PingKind) -> str | None:
    """healthchecks.io takes `<base>/start`, `<base>` and `<base>/fail`. Uptime Kuma's push URLs have a query with
    `status=up`: there, a failure sets `status=down`, and there is no start."""
    parts = urlsplit(base)
    query = parse_qsl(parts.query, keep_blank_values=True)
    if any(key == "status" for key, _ in query):
        if kind == "start":
            return None
        if kind == "fail":
            query = [(key, "down" if key == "status" else value) for key, value in query]
        return urlunsplit(parts._replace(query=urlencode(query)))
    path = parts.path.rstrip("/")
    if kind != "success":
        path = f"{path}/{kind}"
    return urlunsplit(parts._replace(path=path))


class HttpPinger:
    """Plain HTTP with the standard library: pings are a single request."""

    def ping(self, url: str, kind: PingKind, message: str = "") -> bool:
        target = build_ping_url(url, kind)
        if target is None:
            return True
        request = urllib.request.Request(  # noqa: S310 - http(s) only, checked when the label is read
            target, data=message.encode()[:MAX_BODY] if message else b"", method="POST"
        )
        request.add_header("User-Agent", "backup")
        try:
            with urllib.request.urlopen(request, timeout=PING_TIMEOUT):  # noqa: S310
                return True
        except (urllib.error.URLError, OSError, ValueError) as error:
            # The reason, never the URL: its path is the secret
            reason = getattr(error, "reason", None) or getattr(error, "code", None) or type(error).__name__
            log.warning("Couldn't ping the monitoring URL (%s): %s", kind, reason)
            return False


class _RedactUrls(logging.Filter):
    """Apprise logs what it can't make sense of, URL included. The URLs hold tokens, so they are blanked out of every
    record, and a line that is all about an invalid URL is dropped (`AppriseNotifier.rejected` says which one)."""

    def __init__(self, urls: Sequence[str]) -> None:
        super().__init__()
        self._urls = sorted((u for u in urls if u), key=len, reverse=True)

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if message.startswith("Unparseable URL"):
            return False
        for url in self._urls:
            message = message.replace(url, "****")
        record.msg, record.args = message, None
        return True


class AppriseNotifier:
    """Sends a summary to every URL. Apprise has 100+ services behind the same `service://...` style URLs."""

    def __init__(self, urls: Sequence[str]) -> None:
        self._apprise = apprise.Apprise()
        apprise_log = logging.getLogger("apprise")
        apprise_log.setLevel(logging.WARNING)
        apprise_log.addFilter(_RedactUrls(urls))
        self.rejected: list[int] = []
        for index, url in enumerate(urls, start=1):
            if not self._apprise.add(url):  # pyright: ignore[reportUnknownMemberType]
                self.rejected.append(index)

    def __len__(self) -> int:
        return len(self._apprise)

    def send(self, summary: Summary) -> bool:
        if not len(self._apprise):
            return True
        try:
            sent = self._apprise.notify(  # pyright: ignore[reportUnknownMemberType]
                title=summary.title, body=summary.body, notify_type=_LEVELS[summary.result]
            )
        except Exception as error:  # a broken plugin must not fail the run
            log.warning("Couldn't send the notification: %s", type(error).__name__)
            return False
        if not sent:
            log.warning("At least one notification URL couldn't be reached, see the lines above")
        return bool(sent)


class Reporter:
    """What the runner calls: before a run, after it, and after maintenance."""

    def __init__(self, notifier: Notifier | None, on: Sequence[NotifyOn], pinger: Pinger | None = None) -> None:
        self._notifier = notifier
        self._on = tuple(on)
        self._pinger = pinger

    def started(self, ping_url: str | None) -> None:
        if ping_url and self._pinger:
            self._pinger.ping(ping_url, "start")

    def run_finished(self, ping_url: str | None, summary: Summary) -> None:
        if ping_url and self._pinger:
            # A warning is a backup that exists, so monitoring sees it as a success
            self._pinger.ping(ping_url, "fail" if summary.result == "failure" else "success", summary.body)
        self._notify(summary)

    def maintenance_finished(self, summary: Summary) -> None:
        self._notify(summary)

    def _notify(self, summary: Summary) -> None:
        if self._notifier is not None and should_notify(summary.result, self._on):
            self._notifier.send(summary)


def make_reporter(urls: Sequence[str], on: Sequence[NotifyOn]) -> tuple[Reporter, list[int]]:
    """The reporter for the configuration, and the positions (from 1) of the notification URLs Apprise can't use."""
    notifier = AppriseNotifier(urls) if urls else None
    return Reporter(notifier, on, HttpPinger()), (notifier.rejected if notifier else [])


TestResult = Literal["sent", "failed", "invalid"]


def send_test_notifications(urls: Sequence[str]) -> list[TestResult]:
    """Send a test summary to each URL on its own, whatever `notifications.on` says, and say how it went for each one
    (in the order of `urls`). Pings are left out: a ping to a monitoring service would count as a run that succeeded."""
    summary = Summary(
        "[backup] test notification",
        "This is a test from `backup check --notify`. Notifications reach you, nothing needs to be done.",
        "success",
    )
    results: list[TestResult] = []
    for url in urls:
        notifier = AppriseNotifier([url])
        if notifier.rejected:
            results.append("invalid")
        else:
            results.append("sent" if notifier.send(summary) else "failed")
    return results
