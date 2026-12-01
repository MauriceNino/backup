from datetime import datetime, timedelta, timezone

import pytest

from backup.snapshots import (
    SnapshotError,
    SnapshotInfo,
    parse_snapshots,
    parse_source_tag,
    parse_when,
    resolve_snapshot,
    source_tag,
)

TZ = timezone(timedelta(hours=1))
NOW = datetime(2026, 11, 30, 12, 30, tzinfo=TZ)


def snap(snapshot_id: str, when: datetime, tags: tuple[str, ...] = ("job:a",)) -> SnapshotInfo:
    return SnapshotInfo(snapshot_id, when, tags, ("/sources/x",), 10, "local")


SNAPS = [
    snap("aaaa1111", datetime(2026, 11, 27, 4, 0, tzinfo=TZ)),
    snap("bbbb2222", datetime(2026, 11, 28, 4, 0, tzinfo=TZ)),
    snap("bbbb3333", datetime(2026, 11, 29, 4, 0, tzinfo=TZ)),
    snap("cccc4444", datetime(2026, 11, 30, 4, 0, tzinfo=TZ)),
]


class TestTags:
    def test_round_trip_with_awkward_paths(self) -> None:
        tag = source_tag("/sources/my data,1/a=b", "/var/www/100%")

        assert "," not in tag
        assert tag.count("=") == 1
        assert parse_source_tag(tag) == ("/var/www/100%", "/sources/my data,1/a=b")

    def test_other_tags_are_not_sources(self) -> None:
        assert parse_source_tag("job:x") is None
        assert parse_source_tag("src:/only-one") is None

    def test_sources_of_a_snapshot(self) -> None:
        tagged = snap("a", NOW, ("job:a", source_tag("/sources/up", "/var/www/up"), source_tag("/sources/c", "/etc/c")))

        assert tagged.sources == (("/var/www/up", "/sources/up"), ("/etc/c", "/sources/c"))
        assert tagged.job == "a"

    def test_without_tags_the_paths_are_used_as_they_are(self) -> None:
        assert snap("a", NOW, ()).sources == (("/sources/x", "/sources/x"),)
        assert snap("a", NOW, ()).job is None


def test_parse_snapshots() -> None:
    data = [
        {
            "id": "b" * 64,
            "time": "2026-11-30T18:12:54.769464989+01:00",
            "tags": ["job:x"],
            "paths": ["/p"],
            "summary": {"total_bytes_processed": 6},
        },
        {"id": "a" * 64, "time": "2026-11-29T10:00:00+01:00", "paths": None},
    ]

    first, second = parse_snapshots(data, "s3")

    assert (first.short_id, first.size, first.location, first.tags) == ("aaaaaaaa", None, "s3", ())
    assert (second.job, second.size, second.paths) == ("x", 6, ("/p",))
    assert parse_snapshots(None, "s3") == []


class TestParseWhen:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("2026-11-29", datetime(2026, 11, 29, 23, 59, 59, 999999, tzinfo=TZ)),
            ("2026-11-29 04:00", datetime(2026, 11, 29, 4, 0, tzinfo=TZ)),
            ("2026-11-29T04:00:30", datetime(2026, 11, 29, 4, 0, 30, tzinfo=TZ)),
            ("yesterday 04:00", datetime(2026, 11, 29, 4, 0, tzinfo=TZ)),
            ("Yesterday  04:00", datetime(2026, 11, 29, 4, 0, tzinfo=TZ)),
            ("yesterday", datetime(2026, 11, 29, 23, 59, 59, 999999, tzinfo=TZ)),
            ("today 03:15", datetime(2026, 11, 30, 3, 15, tzinfo=TZ)),
            ("today", NOW),
            ("now", NOW),
            ("3 days ago", NOW - timedelta(days=3)),
            ("2 hours ago", NOW - timedelta(hours=2)),
            ("1 week ago", NOW - timedelta(weeks=1)),
        ],
    )
    def test_formats(self, text: str, expected: datetime) -> None:
        assert parse_when(text, NOW) == expected

    @pytest.mark.parametrize("bad", ["", "soon", "2026-13-01", "yesterday 25:00", "yesterday noon", "last tuesday"])
    def test_invalid(self, bad: str) -> None:
        with pytest.raises(ValueError, match="can't read"):
            parse_when(bad, NOW)


class TestResolve:
    def test_latest(self) -> None:
        assert resolve_snapshot(SNAPS[::-1], "latest", NOW).id == "cccc4444"

    def test_id_and_prefix(self) -> None:
        assert resolve_snapshot(SNAPS, "aaaa1111", NOW).id == "aaaa1111"
        assert resolve_snapshot(SNAPS, "bbbb2", NOW).id == "bbbb2222"
        assert resolve_snapshot(SNAPS, "AAAA", NOW).id == "aaaa1111"

    def test_ambiguous_and_unknown_ids(self) -> None:
        with pytest.raises(SnapshotError, match="matches 2 snapshots"):
            resolve_snapshot(SNAPS, "bbbb", NOW)
        with pytest.raises(SnapshotError, match="no snapshot has the id dead"):
            resolve_snapshot(SNAPS, "dead", NOW)

    def test_time_picks_the_newest_before_it(self) -> None:
        assert resolve_snapshot(SNAPS, "2026-11-29", NOW).id == "bbbb3333"
        assert resolve_snapshot(SNAPS, "2026-11-28 03:59", NOW).id == "aaaa1111"
        assert resolve_snapshot(SNAPS, "2026-11-28 04:00", NOW).id == "bbbb2222"
        assert resolve_snapshot(SNAPS, "yesterday 04:00", NOW).id == "bbbb3333"
        assert resolve_snapshot(SNAPS, "today", NOW).id == "cccc4444"

    def test_nothing_that_old(self) -> None:
        with pytest.raises(
            SnapshotError, match=r"no snapshot from before 2026-11-01 \(the oldest is from 2026-11-27 04:00\)"
        ):
            resolve_snapshot(SNAPS, "2026-11-01", NOW)

    def test_garbage_and_empty(self) -> None:
        with pytest.raises(SnapshotError, match="can't read"):
            resolve_snapshot(SNAPS, "whenever", NOW)
        with pytest.raises(SnapshotError, match="there are no snapshots"):
            resolve_snapshot([], "latest", NOW)


def test_stdin_kind_of_a_snapshot() -> None:
    assert snap("a", NOW, ("job:a", "stdin:postgres")).stdin == "postgres"
    assert snap("a", NOW, ("job:a",)).stdin is None
