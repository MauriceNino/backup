from datetime import UTC, datetime, timedelta

import pytest

from backup.forget import ForgetError, find_dangling, forget_commands, plan_forget
from backup.snapshots import SnapshotInfo

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def snap(job: str, days_ago: float, location: str = "local", name: str | None = None) -> SnapshotInfo:
    when = NOW - timedelta(days=days_ago)
    return SnapshotInfo(name or f"{job}-{days_ago}-{location}", when, (f"job:{job}",), ("/sources/x",), 1, location)


class TestNamedJobs:
    def test_all_snapshots_of_the_job_in_every_location(self) -> None:
        found = {
            "local": [snap("old", 5), snap("old", 9), snap("keep", 1)],
            "s3": [snap("old", 5, "s3")],
        }

        entries = plan_forget(found, {"keep"}, ["old"], None, NOW)

        assert [(e.job, e.location, len(e.snapshots)) for e in entries] == [("old", "local", 2), ("old", "s3", 1)]

    def test_a_job_that_still_exists_is_refused_unless_forced(self) -> None:
        found = {"local": [snap("shop", 1)]}

        with pytest.raises(ForgetError, match="still exists"):
            plan_forget(found, {"shop"}, ["shop"], None, NOW)
        assert len(plan_forget(found, {"shop"}, ["shop"], None, NOW, force=True)) == 1

    def test_without_docker_it_can_not_be_checked_but_goes_ahead(self) -> None:
        assert len(plan_forget({"local": [snap("shop", 1)]}, None, ["shop"], None, NOW)) == 1

    def test_unknown_job(self) -> None:
        with pytest.raises(ForgetError, match="no snapshots of nope in local"):
            plan_forget({"local": [snap("shop", 1)]}, set(), ["nope"], None, NOW)

    def test_names_are_not_taken_twice(self) -> None:
        assert len(plan_forget({"local": [snap("a", 1)]}, set(), ["a", "a"], None, NOW)) == 1


class TestUnseen:
    def test_only_gone_jobs_whose_newest_snapshot_is_old_enough(self) -> None:
        found = {
            "local": [
                snap("gone-long", 40),
                snap("gone-recently", 3),
                snap("gone-recently", 50),
                snap("alive", 400),
            ]
        }

        entries = plan_forget(found, {"alive"}, [], 30, NOW)

        assert [e.job for e in entries] == ["gone-long"]

    def test_the_newest_of_all_locations_counts(self) -> None:
        found = {"local": [snap("shop", 90)], "s3": [snap("shop", 2, "s3")]}

        assert plan_forget(found, set(), [], 30, NOW) == []

    def test_a_job_exactly_at_the_limit_is_kept(self) -> None:
        assert plan_forget({"local": [snap("shop", 30)]}, set(), [], 30, NOW) == []

    def test_needs_docker(self) -> None:
        with pytest.raises(ForgetError, match="only be told with Docker"):
            plan_forget({"local": [snap("shop", 99)]}, None, [], 30, NOW)

    def test_needs_a_positive_number_of_days(self) -> None:
        with pytest.raises(ForgetError, match="1 or more"):
            plan_forget({}, set(), [], 0, NOW)

    def test_snapshots_of_other_tools_are_left_alone(self) -> None:
        other = SnapshotInfo("x" * 8, NOW - timedelta(days=999), ("manual",), ("/x",), 1, "local")

        assert plan_forget({"local": [other]}, set(), [], 30, NOW) == []


def test_names_or_days_not_both_and_not_neither() -> None:
    with pytest.raises(ForgetError, match="Name the jobs"):
        plan_forget({}, set(), [], None, NOW)
    with pytest.raises(ForgetError, match="Name the jobs"):
        plan_forget({}, set(), ["a"], 30, NOW)


class TestDangling:
    def test_gone_jobs_and_locations_a_job_left(self) -> None:
        found = {
            "local": [snap("old", 5), snap("shop", 1), snap("moved", 3)],
            "s3": [snap("old", 5, "s3"), snap("shop", 1, "s3"), snap("broken", 2, "s3")],
        }
        jobs: dict[str, list[str] | None] = {"shop": ["local", "s3"], "moved": ["s3"], "broken": None}

        entries = find_dangling(found, jobs)

        assert [(e.job, e.location, len(e.snapshots)) for e in entries] == [
            ("moved", "local", 1),
            ("old", "local", 1),
            ("old", "s3", 1),
        ]
        assert forget_commands(entries, jobs, None) == [
            "cli forget-job old",
            "cli forget-job moved --location local --force",
        ]
        assert forget_commands(entries[1:2], jobs, "local") == ["cli forget-job old --location local"]

    def test_snapshots_without_a_job_are_left_alone(self) -> None:
        untagged = SnapshotInfo("x", NOW, (), ("/data",), 1, "local")

        assert find_dangling({"local": [untagged]}, {}) == []
