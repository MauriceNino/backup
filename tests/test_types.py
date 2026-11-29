from datetime import datetime, timedelta

import pytest

from backup.config.types import Retention, Schedule, parse_duration, split_list


class TestSchedule:
    def test_cron_next_run(self) -> None:
        schedule = Schedule.parse("0 4 * * *")
        assert schedule.next_after(datetime(2026, 11, 29, 5, 0)) == datetime(2026, 11, 30, 4, 0)

    @pytest.mark.parametrize(
        ("alias", "after", "expected"),
        [
            ("@hourly", datetime(2026, 1, 1, 10, 30), datetime(2026, 1, 1, 11, 0)),
            ("@daily", datetime(2026, 1, 1, 10, 30), datetime(2026, 1, 2, 0, 0)),
            ("@weekly", datetime(2026, 1, 1, 10, 30), datetime(2026, 1, 4, 0, 0)),
            ("@monthly", datetime(2026, 1, 1, 10, 30), datetime(2026, 2, 1, 0, 0)),
        ],
    )
    def test_aliases(self, alias: str, after: datetime, expected: datetime) -> None:
        assert Schedule.parse(alias).next_after(after) == expected

    def test_every(self) -> None:
        schedule = Schedule.parse("@every 6h")
        assert schedule.interval == timedelta(hours=6)
        assert schedule.next_after(datetime(2026, 1, 1, 10, 0)) == datetime(2026, 1, 1, 16, 0)

    @pytest.mark.parametrize("bad", ["", "daily", "61 * * * *", "* * * *", "0 0 * * * *", "@every", "@every 0s", 5])
    def test_invalid(self, bad: object) -> None:
        with pytest.raises(ValueError, match=r"schedule|duration|expected"):
            Schedule.parse(bad)

    def test_whitespace_is_normalized(self) -> None:
        assert str(Schedule.parse("  0   4 * * *")) == "0 4 * * *"


class TestDuration:
    def test_parts(self) -> None:
        assert parse_duration("1h30m") == timedelta(minutes=90)
        assert parse_duration("2d") == timedelta(days=2)

    @pytest.mark.parametrize("bad", ["", "h", "5", "1x", "1h 30m", "0m"])
    def test_invalid(self, bad: str) -> None:
        with pytest.raises(ValueError, match=r"duration|longer than zero"):
            parse_duration(bad)


class TestRetention:
    def test_from_string(self) -> None:
        retention = Retention.parse("daily=3, weekly=2,within=30d")
        assert (retention.daily, retention.weekly, retention.within) == (3, 2, "30d")
        assert str(retention) == "daily=3,weekly=2,within=30d"

    def test_from_mapping(self) -> None:
        assert Retention.parse({"hourly": 24, "daily": "7"}) == Retention(hourly=24, daily=7)

    def test_restic_args(self) -> None:
        args = Retention.parse("last=1,daily=3,within=1y6m").restic_args()
        assert args == ["--keep-last", "1", "--keep-daily", "3", "--keep-within", "1y6m"]

    def test_empty_keeps_everything(self) -> None:
        assert Retention.parse("").is_empty
        assert str(Retention()) == "keep everything"

    @pytest.mark.parametrize(
        "bad", ["daily", "daily=x", "daily=0", "daily=-1", "decade=1", "daily=1,daily=2", "within=30", "within=d"]
    )
    def test_invalid(self, bad: str) -> None:
        with pytest.raises(ValueError, match=r"retention|whole number|at least|twice|within|invalid"):
            Retention.parse(bad)


def test_split_list() -> None:
    assert split_list("a, b,\nc,,") == ("a", "b", "c")
    assert split_list(["a", 1]) == ("a", "1")
    assert split_list("*.jar,!plugins/*.jar") == ("*.jar", "!plugins/*.jar")
