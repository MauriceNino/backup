import json
import logging
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from backup.notify import (
    AppriseNotifier,
    HttpPinger,
    Reporter,
    Summary,
    build_ping_url,
    duration_text,
    human_size,
    make_reporter,
    should_notify,
    summarize_maintenance,
    summarize_run,
)

T0 = datetime(2026, 11, 30, 4, 0, tzinfo=UTC)


class Server:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []
        self.status = 200
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                outer.requests.append((self.path, self.rfile.read(length).decode()))
                self.send_response(outer.status)
                self.end_headers()

            def log_message(self, *args: object) -> None:
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_port}"


@pytest.fixture
def server() -> Iterator[Server]:
    instance = Server()
    yield instance
    instance.httpd.shutdown()


def test_formatting() -> None:
    assert [human_size(n) for n in (0, 1536, 5 * 1024**2)] == ["0 B", "1.5 KiB", "5.0 MiB"]
    assert [duration_text(s) for s in (4, 60, 600, 7200)] == ["4s", "60s", "10m", "2.0h"]


def test_should_notify() -> None:
    assert should_notify("failure", ("failure",))
    assert not should_notify("warning", ("failure",))
    assert should_notify("warning", ("failure", "warning"))


def test_run_summary() -> None:
    summary = summarize_run(
        "shop-db",
        "warning",
        T0,
        T0 + timedelta(seconds=75),
        locations=[("local", "success", None), ("s3", "warning", "no route")],
        data_added=3 * 1024**2,
        snapshot_id="abcdef1234567890",
        errors=["s3: no route"],
    )

    assert summary.title == "[backup] shop-db: warning"
    assert summary.body.splitlines() == [
        "Result: warning",
        "Locations: local (ok), s3 (warning)",
        "Duration: 75s",
        "Added: 3.0 MiB",
        "Snapshot: abcdef12",
        "Error: s3: no route",
    ]


def test_summary_without_details_and_long_errors() -> None:
    bare = summarize_run("j", "failure", T0, T0, locations=[], data_added=None, snapshot_id=None, errors=[])
    long = summarize_run("j", "failure", T0, T0, locations=[], data_added=None, snapshot_id=None, errors=["x" * 9000])

    assert bare.body == "Result: failure\nDuration: 0s"
    assert len(long.body) < 4100
    assert summarize_maintenance("prune", "s3", "failure", "locked").body == "Prune of s3: failure\nError: locked"


class TestPingUrl:
    @pytest.mark.parametrize(
        ("kind", "expected"),
        [
            ("start", "https://hc-ping.com/uuid/start"),
            ("success", "https://hc-ping.com/uuid"),
            ("fail", "https://hc-ping.com/uuid/fail"),
        ],
    )
    def test_healthchecks(self, kind: str, expected: str) -> None:
        assert build_ping_url("https://hc-ping.com/uuid/", kind) == expected  # pyright: ignore[reportArgumentType]

    def test_uptime_kuma_push_urls(self) -> None:
        base = "https://kuma.example/api/push/TOKEN?status=up&msg=OK&ping="

        assert build_ping_url(base, "start") is None
        assert build_ping_url(base, "success") == base
        assert build_ping_url(base, "fail") == "https://kuma.example/api/push/TOKEN?status=down&msg=OK&ping="


class TestHttpPinger:
    def test_posts_the_message(self, server: Server) -> None:
        assert HttpPinger().ping(f"{server.base}/uuid", "fail", "it broke")
        assert HttpPinger().ping(f"{server.base}/uuid", "start")

        assert server.requests == [("/uuid/fail", "it broke"), ("/uuid/start", "")]

    def test_kuma_start_is_skipped(self, server: Server) -> None:
        assert HttpPinger().ping(f"{server.base}/api/push/T?status=up", "start")

        assert server.requests == []

    def test_errors_are_logged_without_the_url(self, server: Server, caplog: pytest.LogCaptureFixture) -> None:
        server.status = 500
        with caplog.at_level(logging.WARNING, logger="backup"):
            assert not HttpPinger().ping(f"{server.base}/SECRET-UUID", "success")
            assert not HttpPinger().ping("http://127.0.0.1:1/SECRET-UUID", "success")

        assert "SECRET-UUID" not in caplog.text
        assert caplog.text.count("Couldn't ping") == 2


class TestApprise:
    def test_sends_json(self, server: Server) -> None:
        notifier = AppriseNotifier([f"json://127.0.0.1:{server.httpd.server_port}/hook"])

        assert notifier.send(Summary("[backup] a: failure", "Result: failure", "failure"))

        [(path, body)] = server.requests
        assert path == "/hook"
        assert json.loads(body)["title"] == "[backup] a: failure"
        assert json.loads(body)["type"] == "failure"

    def test_rejected_urls_are_counted_and_never_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.DEBUG):
            notifier = AppriseNotifier(["nonsense://SECRETX", "json://localhost/ok"])

        assert notifier.rejected == [1]
        assert len(notifier) == 1
        assert "SECRETX" not in caplog.text

    def test_an_unreachable_service_is_false_and_the_token_stays_out_of_the_log(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        notifier = AppriseNotifier(["json://user:SECRETPASS@127.0.0.1:1/tok3n"])

        with caplog.at_level(logging.DEBUG):
            assert not notifier.send(Summary("t", "b", "failure"))

        assert "SECRETPASS" not in caplog.text
        assert "tok3n" not in caplog.text

    def test_no_urls_is_fine(self) -> None:
        assert AppriseNotifier([]).send(Summary("t", "b", "success"))


class Fake:
    def __init__(self) -> None:
        self.sent: list[Summary] = []

    def send(self, summary: Summary) -> bool:
        self.sent.append(summary)
        return True


def test_reporter_respects_on() -> None:
    fake = Fake()
    reporter = Reporter(fake, ("failure", "warning"))

    reporter.run_finished(None, Summary("a", "", "success"))
    reporter.run_finished(None, Summary("b", "", "warning"))
    reporter.maintenance_finished(Summary("c", "", "failure"))

    assert [s.title for s in fake.sent] == ["b", "c"]


def test_make_reporter() -> None:
    reporter, rejected = make_reporter(["nonsense://x", "json://localhost/a"], ("failure",))
    quiet, none_rejected = make_reporter([], ("failure",))

    assert rejected == [1]
    assert none_rejected == []
    quiet.run_finished(None, Summary("a", "", "failure"))
    assert isinstance(reporter, Reporter)
