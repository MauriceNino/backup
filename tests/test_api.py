import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from concurrent.futures import Future
from datetime import UTC, datetime
from typing import Any

import pytest

from backup.api import ApiServer, Status
from backup.jobs import Job, build_jobs
from backup.run import RunOutcome
from backup.state import JobState
from backup.targets import Mount, Target
from tests.conftest import ConfigFactory

TOKEN = "correct horse battery staple"
UPLOADS = Mount("volume", "/up", "", "uploads", False)
OWN = Target("own", "backup", {}, True, (Mount("volume", "/sources/up", "", "uploads", True),))
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def outcome(result: str = "success", error: str | None = None) -> RunOutcome:
    return RunOutcome(
        "bot",
        result,  # pyright: ignore[reportArgumentType]
        NOW,
        NOW,
        errors=(error,) if error else (),
        snapshot_id="abc123" if result != "failure" else None,
    )


class FakeTriggers:
    def __init__(self, jobs: list[Job]) -> None:
        self.jobs = {job.name: job for job in jobs}
        self.calls: list[tuple[str, bool]] = []
        self.future: Future[object] = Future()
        self.status: Status = "started"
        self.is_running = False
        self.state = JobState()

    def job(self, name: str) -> Job | None:
        return self.jobs.get(name)

    def trigger(self, name: str, *, force: bool = False) -> tuple[Future[object], Status]:
        self.calls.append((name, force))
        return self.future, self.status

    def running(self, name: str) -> bool:
        del name
        return self.is_running

    def last_state(self, name: str) -> JobState:
        del name
        return self.state


def make_jobs(make_config: ConfigFactory) -> list[Job]:
    def labels(*extra: tuple[str, str]) -> dict[str, str]:
        return {"backup.enable": "true", "backup.schedule": "@daily", **dict(extra)}

    targets = [
        Target("id1", "bot", {**labels(("backup.allow-api", "true")), "backup.name": "bot"}, True, (UPLOADS,)),
        Target("id2", "closed", {**labels(), "backup.name": "closed"}, True, (UPLOADS,)),
        Target(
            "id3",
            "broken",
            {**labels(("backup.allow-api", "true")), "backup.name": "broken", "backup.locations": "nowhere"},
            True,
            (UPLOADS,),
        ),
    ]
    return build_jobs(make_config(), targets, OWN, None, lambda _: None)


@pytest.fixture
def triggers(make_config: ConfigFactory) -> FakeTriggers:
    return FakeTriggers(make_jobs(make_config))


@pytest.fixture
def stop() -> threading.Event:
    return threading.Event()


@pytest.fixture
def base(triggers: FakeTriggers, stop: threading.Event) -> Iterator[str]:
    server = ApiServer("127.0.0.1", 0, TOKEN, triggers, stop)
    server.start()
    yield f"http://127.0.0.1:{server.address[1]}"
    server.close()


def call(
    base: str, path: str, *, method: str = "POST", token: str | None = TOKEN, header: str | None = None
) -> tuple[int, Any, dict[str, str]]:
    request = urllib.request.Request(base + path, method=method)  # noqa: S310
    if header is not None:
        request.add_header("Authorization", header)
    elif token is not None:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
            return response.status, json.loads(response.read()), dict(response.headers)
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read()), dict(error.headers)


class TestAuth:
    def test_a_missing_token(self, base: str, triggers: FakeTriggers) -> None:
        status, body, headers = call(base, "/jobs/bot/run", token=None)

        assert status == 401
        assert headers["WWW-Authenticate"] == "Bearer"
        assert "token" in body["error"]
        assert triggers.calls == []

    @pytest.mark.parametrize("header", ["Bearer wrong", f"Basic {TOKEN}", TOKEN, "Bearer", "Bearer  "])
    def test_wrong_tokens(self, base: str, triggers: FakeTriggers, header: str) -> None:
        assert call(base, "/jobs/bot/run", header=header)[0] == 401
        assert triggers.calls == []

    def test_a_token_that_only_starts_like_the_right_one(self, base: str) -> None:
        assert call(base, "/jobs/bot/run", token=TOKEN[:-1])[0] == 401
        assert call(base, "/jobs/bot/run", token=TOKEN + "x")[0] == 401

    def test_everything_needs_the_token_even_what_does_not_exist(self, base: str) -> None:
        assert call(base, "/nothing", token=None)[0] == 401
        assert call(base, "/jobs/bot/run", method="GET", token=None)[0] == 401


class TestRouting:
    def test_unknown_paths(self, base: str) -> None:
        assert call(base, "/")[0] == 404
        assert call(base, "/jobs")[0] == 404
        assert call(base, "/jobs/bot/run/more")[0] == 404
        assert call(base, "/jobs/bot/runs", method="GET")[0] == 404

    @pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
    def test_only_post(self, base: str, triggers: FakeTriggers, method: str) -> None:
        status, _body, headers = call(base, "/jobs/bot/run", method=method)

        assert status == 405
        assert headers["Allow"] == "POST"
        assert triggers.calls == []

    def test_a_job_that_does_not_exist_and_one_that_does_not_allow_the_api_look_the_same(self, base: str) -> None:
        missing = call(base, "/jobs/nothing/run")
        closed = call(base, "/jobs/closed/run")

        assert missing[0] == closed[0] == 404
        assert missing[1]["error"].replace("nothing", "X") == closed[1]["error"].replace("closed", "X")

    def test_a_job_with_problems_is_not_found_and_its_problems_stay_in_the_log(
        self, base: str, triggers: FakeTriggers, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("WARNING", logger="backup"):
            status, body, _ = call(base, "/jobs/broken/run")

        assert status == 404
        assert "nowhere" not in json.dumps(body)
        assert "nowhere" in caplog.text
        assert triggers.calls == []

    def test_bad_flags(self, base: str, triggers: FakeTriggers) -> None:
        status, body, _ = call(base, "/jobs/bot/run?wait=maybe")

        assert status == 400
        assert "wait has to be true or false" in body["error"]
        assert call(base, "/jobs/bot/run?force=2")[0] == 400
        assert triggers.calls == []

    @pytest.mark.parametrize("timeout", ["0", "-1", "soon", "nan", "inf", ""])
    def test_bad_timeouts(self, base: str, triggers: FakeTriggers, timeout: str) -> None:
        status, body, _ = call(base, f"/jobs/bot/run?wait=true&timeout={timeout}")

        assert status == 400
        assert "timeout has to be a number of seconds above 0" in body["error"]
        assert triggers.calls == []

    def test_a_timeout_needs_wait(self, base: str, triggers: FakeTriggers) -> None:
        status, body, _ = call(base, "/jobs/bot/run?timeout=5")

        assert status == 400
        assert "only works together with wait=true" in body["error"]
        assert triggers.calls == []


class TestRun:
    def test_without_wait_it_answers_at_once(self, base: str, triggers: FakeTriggers) -> None:
        # the future is never finished: the request must not wait for it
        status, body, _ = call(base, "/jobs/bot/run")

        assert status == 202
        assert body["job"] == "bot"
        assert body["status"] == "started"
        # not started by a worker yet, as far as the fake future says
        assert body["state"] == "queued"
        assert triggers.calls == [("bot", False)]

    def test_the_status_says_what_happened(self, base: str, triggers: FakeTriggers) -> None:
        triggers.status = "joined"
        assert call(base, "/jobs/bot/run")[1]["status"] == "joined"
        triggers.status = "queued"
        assert call(base, "/jobs/bot/run?force=true")[1]["status"] == "queued"

    def test_force(self, base: str, triggers: FakeTriggers) -> None:
        call(base, "/jobs/bot/run?force=true")
        call(base, "/jobs/bot/run?force")
        call(base, "/jobs/bot/run?force=false")

        assert triggers.calls == [("bot", True), ("bot", True), ("bot", False)]

    def test_wait_answers_with_the_result(self, base: str, triggers: FakeTriggers) -> None:
        triggers.future.set_result(outcome())

        status, body, _ = call(base, "/jobs/bot/run?wait=true")

        assert status == 200
        assert body["result"] == "success"
        assert body["snapshot_id"] == "abc123"
        assert body["job"] == "bot"
        assert body["status"] == "started"
        assert body["state"] == "done"
        assert body["error"] is None

    def test_wait_really_waits(self, base: str, triggers: FakeTriggers) -> None:
        answers: list[tuple[int, Any, dict[str, str]]] = []
        thread = threading.Thread(target=lambda: answers.append(call(base, "/jobs/bot/run?wait=true")))
        thread.start()

        thread.join(0.3)
        assert thread.is_alive()
        assert answers == []

        triggers.future.set_result(outcome())
        thread.join(5)

        assert answers[0][0] == 200

    def test_a_warning_is_still_saved_data(self, base: str, triggers: FakeTriggers) -> None:
        triggers.future.set_result(outcome("warning", "some files couldn't be read"))

        status, body, _ = call(base, "/jobs/bot/run?wait=true")

        assert status == 200
        assert body["result"] == "warning"
        assert body["error"] == "some files couldn't be read"

    def test_a_failed_run_is_a_500(self, base: str, triggers: FakeTriggers) -> None:
        triggers.future.set_result(outcome("failure", "restic backup failed"))

        status, body, _ = call(base, "/jobs/bot/run?wait=1")

        assert status == 500
        assert body["result"] == "failure"
        assert body["error"] == "restic backup failed"
        assert body["snapshot_id"] is None

    def test_a_crashed_run(self, base: str, triggers: FakeTriggers) -> None:
        triggers.future.set_result(None)

        status, body, _ = call(base, "/jobs/bot/run?wait=true")

        assert status == 500
        assert "crashed" in body["error"]

    def test_shutting_down_while_waiting(self, base: str, triggers: FakeTriggers) -> None:
        triggers.future.cancel()

        status, body, _ = call(base, "/jobs/bot/run?wait=true")

        assert status == 503
        assert "shutting down" in body["error"]

    def test_no_new_runs_while_shutting_down(self, base: str, triggers: FakeTriggers, stop: threading.Event) -> None:
        stop.set()

        assert call(base, "/jobs/bot/run")[0] == 503
        assert triggers.calls == []

    def test_a_job_that_vanished_between_the_lookup_and_the_trigger(self, base: str, triggers: FakeTriggers) -> None:
        def vanish(name: str, *, force: bool = False) -> tuple[Future[object], Status]:
            raise KeyError(name)

        triggers.trigger = vanish  # pyright: ignore[reportAttributeAccessIssue]

        assert call(base, "/jobs/bot/run")[0] == 404

    def test_the_token_is_not_logged(self, base: str, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level("DEBUG", logger="backup"):
            call(base, "/jobs/bot/run")
            call(base, "/jobs/bot/run", token="wrong-token")

        assert TOKEN not in caplog.text
        assert "wrong-token" not in caplog.text


def test_the_port_is_taken() -> None:
    first = ApiServer("127.0.0.1", 0, TOKEN, FakeTriggers([]), threading.Event())
    try:
        with pytest.raises(OSError, match="in use"):
            ApiServer("127.0.0.1", first.address[1], TOKEN, FakeTriggers([]), threading.Event())
    finally:
        first.close()


class TestTimeout:
    def test_gives_up_waiting_and_the_run_goes_on(self, base: str, triggers: FakeTriggers) -> None:
        triggers.future.set_running_or_notify_cancel()

        status, body, _ = call(base, "/jobs/bot/run?wait=true&timeout=0.2")

        assert status == 202
        assert body["state"] == "running"
        assert body["status"] == "started"
        assert not triggers.future.done()

    def test_a_run_that_is_done_in_time_is_a_normal_answer(self, base: str, triggers: FakeTriggers) -> None:
        triggers.future.set_result(outcome())

        status, body, _ = call(base, "/jobs/bot/run?wait=true&timeout=30")

        assert (status, body["state"], body["result"]) == (200, "done", "success")

    def test_a_run_that_finishes_while_waiting(self, base: str, triggers: FakeTriggers) -> None:
        answers: list[tuple[int, Any, dict[str, str]]] = []
        thread = threading.Thread(target=lambda: answers.append(call(base, "/jobs/bot/run?wait=true&timeout=30")))
        thread.start()
        thread.join(0.2)
        assert thread.is_alive()

        triggers.future.set_result(outcome())
        thread.join(5)

        assert answers[0][0] == 200


class TestJobStatus:
    def test_never_run(self, base: str) -> None:
        status, body, _ = call(base, "/jobs/bot", method="GET")

        assert status == 200
        assert body == {"job": "bot", "running": False, "last_run": None, "last_success": None}

    def test_running_and_the_last_run(self, base: str, triggers: FakeTriggers) -> None:
        triggers.is_running = True
        triggers.state = JobState(
            last_started="2026-12-01T12:00:00+00:00",
            last_finished="2026-12-01T12:00:04+00:00",
            last_result="warning",
            last_error="some files couldn't be read",
            last_snapshot="abc123",
            last_success="2026-12-01T12:00:04+00:00",
            last_duration=4.2,
        )

        status, body, _ = call(base, "/jobs/bot", method="GET")

        assert status == 200
        assert body["running"] is True
        assert body["last_success"] == "2026-12-01T12:00:04+00:00"
        assert body["last_run"] == {
            "result": "warning",
            "snapshot_id": "abc123",
            "error": "some files couldn't be read",
            "started": "2026-12-01T12:00:00+00:00",
            "finished": "2026-12-01T12:00:04+00:00",
            "duration": 4.2,
        }

    def test_the_same_rules_as_for_starting(self, base: str) -> None:
        assert call(base, "/jobs/bot", method="GET", token=None)[0] == 401
        assert call(base, "/jobs/closed", method="GET")[0] == 404
        assert call(base, "/jobs/broken", method="GET")[0] == 404
        assert call(base, "/jobs/bot", method="POST")[0] == 405

    def test_it_does_not_start_anything(self, base: str, triggers: FakeTriggers) -> None:
        call(base, "/jobs/bot", method="GET")

        assert triggers.calls == []
