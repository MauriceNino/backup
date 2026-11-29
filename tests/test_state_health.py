from datetime import UTC, datetime, timedelta
from pathlib import Path

from backup.healthcheck import problems
from backup.state import JobState, PartState, StateStore

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def ago(**kwargs: float) -> str:
    return (NOW - timedelta(**kwargs)).isoformat()


class TestState:
    def test_round_trip(self, tmp_path: Path) -> None:
        store = StateStore(tmp_path)

        assert store.get("a") == JobState()
        store.put("a", JobState(last_result="success", last_snapshot="abc"))

        assert store.get("a").last_snapshot == "abc"
        assert store.names() == ["a"]
        assert list((tmp_path / "jobs").glob("*.tmp")) == []

    def test_corrupt_and_unknown_fields_are_ignored(self, tmp_path: Path) -> None:
        store = StateStore(tmp_path)
        (tmp_path / "jobs").mkdir()
        (tmp_path / "jobs" / "bad.json").write_text("{nope", encoding="utf-8")
        (tmp_path / "jobs" / "new.json").write_text(
            '{"last_result": "success", "from_the_future": 1}', encoding="utf-8"
        )

        assert store.get("bad") == JobState()
        assert store.get("new").last_result == "success"

    def test_sync_adds_updates_and_forgets(self, tmp_path: Path) -> None:
        store = StateStore(tmp_path)
        store.put("gone", JobState(last_result="failure"))
        store.put("kept", JobState(since=ago(days=1), interval=60, last_result="success"))

        store.sync([("kept", 120.0, {}), ("new", 3600.0, {})], NOW)

        assert store.names() == ["kept", "new"]
        assert store.get("kept").interval == 120
        assert store.get("kept").since == ago(days=1)
        assert store.get("kept").last_result == "success"
        assert store.get("new").since == NOW.isoformat()

    def test_unwritable_directory_does_not_raise(self, tmp_path: Path) -> None:
        blocker = tmp_path / "file"
        blocker.write_text("", encoding="utf-8")

        StateStore(blocker).put("a", JobState())


class TestHealth:
    def test_healthy(self) -> None:
        states = {"a": JobState(interval=3600, since=ago(days=3), last_success=ago(minutes=30), last_result="success")}

        assert problems(states, NOW, 2) == []

    def test_last_run_failed(self) -> None:
        states = {
            "a": JobState(last_result="failure", last_error="disk full", last_success=ago(minutes=5), interval=3600)
        }

        assert problems(states, NOW, 2) == ["a: the last run failed (disk full)"]

    def test_warning_is_healthy(self) -> None:
        assert (
            problems({"a": JobState(last_result="warning", last_success=ago(minutes=5), interval=3600)}, NOW, 2) == []
        )

    def test_overdue(self) -> None:
        states = {"a": JobState(interval=3600, last_success=ago(hours=3), last_result="success")}

        [found] = problems(states, NOW, 2)

        assert "a: overdue, the last success is too old for 3.0h" in found

    def test_overdue_factor(self) -> None:
        states = {"a": JobState(interval=3600, last_success=ago(hours=3), last_result="success")}

        assert problems(states, NOW, 4) == []

    def test_never_succeeded_counts_from_when_it_was_first_seen(self) -> None:
        recent = {"a": JobState(interval=3600, since=ago(minutes=20))}
        old = {"a": JobState(interval=3600, since=ago(hours=5))}

        assert problems(recent, NOW, 2) == []
        assert "no successful run" in problems(old, NOW, 2)[0]

    def test_no_interval_no_overdue(self) -> None:
        assert problems({"a": JobState(since=ago(days=30))}, NOW, 2) == []


class TestLocations:
    def test_locations_round_trip_and_sync(self, tmp_path: Path) -> None:
        store = StateStore(tmp_path)
        store.put("a", JobState(last_result="success", locations={"s3": PartState(last_result="warning")}))

        assert store.get("a").locations["s3"].last_result == "warning"

        store.sync([("a", 3600.0, {"s3": 86400.0, "b2": 600.0})], NOW)
        state = store.get("a")
        assert state.locations["s3"].interval == 86400
        assert state.locations["s3"].last_result == "warning"
        assert state.locations["b2"].since == NOW.isoformat()

        # a location that lost its own schedule can't be overdue any more
        store.sync([("a", 3600.0, {"s3": 86400.0, "b2": None})], NOW)
        assert store.get("a").locations["b2"].interval is None

        # and one that isn't used any more is forgotten, with its failures
        store.put("a", JobState(locations={"gone": PartState(last_result="failure"), "s3": PartState()}))
        store.sync([("a", 3600.0, {"s3": None})], NOW)
        assert sorted(store.get("a").locations) == ["s3"]

    def test_maintenance_round_trip_and_sync(self, tmp_path: Path) -> None:
        store = StateStore(tmp_path)

        store.sync_maintenance({"s3": {"prune": 604800.0, "check": 86400.0}, "old": {"prune": 1.0}}, NOW)
        store.put_maintenance(
            "s3",
            {
                **store.get_maintenance("s3"),
                "prune": PartState(last_result="success", interval=604800.0, since=NOW.isoformat()),
            },
        )
        store.sync_maintenance({"s3": {"prune": 604800.0}}, NOW)

        assert sorted(store.all_maintenance()) == ["s3"]
        assert sorted(store.get_maintenance("s3")) == ["prune"]
        assert store.get_maintenance("s3")["prune"].last_result == "success"
        assert store.get_maintenance("nothing") == {}

    def test_health_of_locations_and_maintenance(self) -> None:
        states = {
            "a": JobState(
                last_result="warning",
                interval=3600,
                last_success=ago(minutes=5),
                locations={
                    "s3": PartState(
                        last_result="failure", last_error="no route", interval=86400, last_success=ago(days=3)
                    ),
                    "soft": PartState(last_result="warning", last_error="down"),
                },
            )
        }
        maintenance = {"s3": {"check": PartState(last_result="failure", last_error="pack is damaged")}}

        found = problems(states, NOW, 2, maintenance)

        assert found == [
            "a to s3: the last run failed (no route)",
            "a to s3: overdue, the last success is too old for 3.0d (interval 24.0h)",
            "check of s3: the last run failed (pack is damaged)",
        ]

    def test_a_location_on_the_job_schedule_is_not_overdue_by_itself(self) -> None:
        states = {
            "a": JobState(
                interval=3600, last_success=ago(minutes=5), locations={"s3": PartState(last_success=ago(days=9))}
            )
        }

        assert problems(states, NOW, 2) == []


def test_durations_are_readable() -> None:
    from backup.healthcheck import _span

    assert [_span(s) for s in (30, 600, 5400, 3 * 3600, 90000, 3 * 86400)] == [
        "30s",
        "10m",
        "90m",
        "3.0h",
        "25.0h",
        "3.0d",
    ]
