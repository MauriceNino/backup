"""A small HTTP API for containers that want a backup right now, like an app that backs up before its migrations.

    POST /jobs/<job>/run                start a run, answer 202 at once
    POST /jobs/<job>/run?wait=true      wait for the run: 200 when the data is saved, 500 when it isn't
    ...&timeout=60                      give up waiting after 60 seconds: 202, and the run goes on
    ...&force=true                      don't join a run that is going, queue a new one behind it and wait for that
    GET  /jobs/<job>                    whether the job is running, and how its last run went

Every request needs `Authorization: Bearer <token>`, and only the jobs with `backup.allow-api=true` exist for it. The
run goes to the primary location only. It is a full run otherwise (the hooks, stopping, the last result for the health
check), so a client that waits gets what a scheduled run would have made.
"""

import contextlib
import hmac
import json
import logging
import math
import threading
from collections.abc import Callable
from concurrent.futures import CancelledError, Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Literal, Protocol
from urllib.parse import parse_qs, unquote, urlsplit

from backup.jobs import Job
from backup.run import RunOutcome
from backup.state import JobState

log = logging.getLogger("backup")

Status = Literal["started", "joined", "queued"]
State = Literal["queued", "running", "done", "cancelled"]

NOT_FOUND = "not found, use POST /jobs/<job>/run or GET /jobs/<job>"


class Triggers(Protocol):
    """What the API needs from the scheduler."""

    def job(self, name: str) -> Job | None: ...

    def trigger(self, name: str, *, force: bool = False) -> tuple[Future[object], Status]: ...

    def running(self, name: str) -> bool: ...

    def last_state(self, name: str) -> JobState: ...


def _state(future: Future[object]) -> State:
    if future.cancelled():
        return "cancelled"
    if future.done():
        return "done"
    return "running" if future.running() else "queued"


def _flag(query: dict[str, list[str]], name: str) -> bool:
    """`?wait`, `?wait=true`, `?wait=1` and `?wait=false`. Raises ValueError for anything else."""
    values = query.get(name)
    if not values:
        return False
    match values[-1].lower():
        case "" | "true" | "1" | "yes":
            return True
        case "false" | "0" | "no":
            return False
        case _:
            raise ValueError(f"{name} has to be true or false")


def _seconds(query: dict[str, list[str]], name: str) -> float | None:
    """`?timeout=90` as seconds. Raises ValueError for anything that isn't a number above 0."""
    values = query.get(name)
    if not values:
        return None
    try:
        seconds = float(values[-1])
    except ValueError:
        seconds = math.nan
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f"{name} has to be a number of seconds above 0")
    return min(seconds, threading.TIMEOUT_MAX)


def _outcome_body(outcome: RunOutcome) -> dict[str, object]:
    return {
        "result": outcome.result,
        "snapshot_id": outcome.snapshot_id,
        "error": outcome.error,
        "started": outcome.started.isoformat(),
        "finished": outcome.finished.isoformat(),
    }


def run_answer(job: str, future: Future[object], status: Status) -> tuple[int, dict[str, object]]:
    """The answer about a run: 202 while it isn't done, then 200 when the data is saved and 500 when it isn't (also when
    the run crashed). `status` is how the request got the run."""
    state = _state(future)
    body: dict[str, object] = {"job": job, "status": status, "state": state}
    if state in ("queued", "running"):
        return 202, body
    if state == "cancelled":
        return 503, {**body, "error": "the backup container is shutting down"}
    outcome = future.result()
    if not isinstance(outcome, RunOutcome):
        return 500, {**body, "result": "failure", "error": "the run crashed, see the log"}
    return (500 if outcome.result == "failure" else 200), {**body, **_outcome_body(outcome)}


def job_answer(name: str, running: bool, state: JobState) -> dict[str, object]:
    last: dict[str, object] | None = None
    if state.last_result is not None:
        last = {
            "result": state.last_result,
            "snapshot_id": state.last_snapshot,
            "error": state.last_error,
            "started": state.last_started,
            "finished": state.last_finished,
            "duration": state.last_duration,
        }
    return {"job": name, "running": running, "last_run": last, "last_success": state.last_success}


def make_handler(token: str, triggers: Triggers, stop: threading.Event) -> type[BaseHTTPRequestHandler]:
    expected = token.encode()

    class Handler(BaseHTTPRequestHandler):
        # How long a client may take to send its request (waiting for a run is not reading)
        timeout = 30
        server_version = "backup"
        sys_version = ""

        def _send(self, status: int, body: dict[str, object], headers: dict[str, str] | None = None) -> None:
            data = json.dumps(body).encode() + b"\n"
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
            # A client that polls would fill the log
            level = logging.INFO if self.command == "POST" else logging.DEBUG
            log.log(level, "API %s %s: %d", self.command, urlsplit(self.path).path, status)

        def _authorized(self) -> bool:
            scheme, _, given = self.headers.get("Authorization", "").partition(" ")
            return scheme.lower() == "bearer" and hmac.compare_digest(given.strip().encode(), expected)

        def _handle(self) -> None:
            try:
                if not self._authorized():
                    self._send(401, {"error": "missing or wrong token"}, {"WWW-Authenticate": "Bearer"})
                    return
                url = urlsplit(self.path)
                parts = [unquote(part) for part in url.path.strip("/").split("/")]
                try:
                    query = parse_qs(url.query, keep_blank_values=True)
                    match parts:
                        case ["jobs", name]:
                            self._route("GET", lambda: self._job_status(name))
                        case ["jobs", name, "run"]:
                            wait, force, timeout = (
                                _flag(query, "wait"),
                                _flag(query, "force"),
                                _seconds(query, "timeout"),
                            )
                            if timeout is not None and not wait:
                                raise ValueError("timeout only works together with wait=true")
                            self._route("POST", lambda: self._start(name, wait=wait, force=force, timeout=timeout))
                        case _:
                            self._send(404, {"error": NOT_FOUND})
                except ValueError as error:
                    self._send(400, {"error": str(error)})
            except (BrokenPipeError, ConnectionResetError):
                log.warning("API: the client of %s %s went away", self.command, self.path)
            except Exception:
                log.exception("API: %s %s crashed", self.command, self.path)
                with contextlib.suppress(OSError):
                    self._send(500, {"error": "internal error"})

        def _route(self, method: str, handler: Callable[[], None]) -> None:
            if self.command != method:
                self._send(405, {"error": f"use {method}"}, {"Allow": method})
                return
            handler()

        def _allowed_job(self, name: str) -> Job | None:
            """The job, or None after answering 404. The same answer for a job that doesn't exist and one that doesn't
            allow the API. A job with problems has no settings, so nobody knows whether it does: its problems are in the
            log, not in the answer."""
            job = triggers.job(name)
            if job is None or job.settings is None or not job.settings.allow_api.value:
                if job is not None and job.problems:
                    log.warning("API: job %s has problems and doesn't run: %s", name, "; ".join(job.problems))
                self._send(404, {"error": f"no job {name!r} that allows the API"})
                return None
            return job

        def _job_status(self, name: str) -> None:
            if self._allowed_job(name) is None:
                return
            self._send(200, job_answer(name, triggers.running(name), triggers.last_state(name)))

        def _start(self, name: str, *, wait: bool, force: bool, timeout: float | None) -> None:
            if self._allowed_job(name) is None:
                return
            if stop.is_set():
                self._send(503, {"error": "the backup container is shutting down"})
                return
            try:
                future, status = triggers.trigger(name, force=force)
            except KeyError:
                self._send(404, {"error": f"no job {name!r} that allows the API"})
                return
            log.info("API: run of job %s %s%s", name, status, ", waiting for it" if wait else "")
            if wait:
                with contextlib.suppress(TimeoutError, CancelledError):
                    future.result(timeout)
            self._send(*run_answer(name, future, status))

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle  # noqa: N815

        def log_message(self, format: str, *args: object) -> None:
            # Bad requests the server library answers by itself. We log what happened to the ones that got through.
            log.debug("API: " + format, *args)

    return Handler


class ApiServer:
    def __init__(self, host: str, port: int, token: str, triggers: Triggers, stop: threading.Event) -> None:
        """Binds the port, raises OSError when that isn't possible."""
        self._httpd = ThreadingHTTPServer((host, port), make_handler(token, triggers, stop))
        self._httpd.daemon_threads = True
        self.address: tuple[str, int] = (host, self._httpd.server_port)
        self._thread = threading.Thread(
            target=lambda: self._httpd.serve_forever(poll_interval=0.1), name="api", daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        # shutdown() waits for serve_forever(), which never ends when it never began
        if self._thread.is_alive():
            self._httpd.shutdown()
        self._httpd.server_close()
