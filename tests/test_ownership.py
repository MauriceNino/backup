import os
from pathlib import Path

import pytest

from backup.ownership import Ownership
from backup.snapshots import owner_tags
from backup.stdin import database_owner_tags
from tests.test_restore import SNAPSHOT


def test_the_mode_of_restic_is_the_one_of_go() -> None:
    # What restic 0.20 lists for folders with the modes 2770 and 1750
    assert Ownership.from_node({"uid": 1000, "gid": 1001, "mode": 2151678456}) == Ownership(1000, 1001, 0o2770)
    assert Ownership.from_node({"uid": 0, "gid": 0, "mode": 2148532712}) == Ownership(0, 0, 0o1750)
    assert Ownership.from_node({"uid": 0}) is None


def test_text_round_trip() -> None:
    assert str(Ownership(1000, 1001, 0o2750)) == "1000:1001:2750"
    assert Ownership.parse("1000:1001:2750") == Ownership(1000, 1001, 0o2750)
    for text in ("", "1:2", "a:b:755", "1:2:999", "1:2:755:4"):
        assert Ownership.parse(text) is None


def test_the_mode_is_applied_without_the_right_to_change_the_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_: object) -> None:
        raise PermissionError

    monkeypatch.setattr(os, "chown", refuse)

    Ownership(1, 1, 0o700).apply(str(tmp_path))

    assert Ownership.of(str(tmp_path)) == Ownership(os.getuid(), tmp_path.stat().st_gid, 0o700)


def test_the_owner_of_a_database_is_recorded(tmp_path: Path) -> None:
    database = tmp_path / "app.db"
    database.write_text("x")
    database.chmod(0o600)
    tmp_path.chmod(0o750)

    tags = database_owner_tags(str(database), None, {})

    assert tags == owner_tags(Ownership.of(str(database)), Ownership.of(str(tmp_path)))
    snapshot = SNAPSHOT.__class__("a", SNAPSHOT.time, tags, (), None, "l")
    assert snapshot.owner is not None
    assert snapshot.owner.mode == 0o600
    assert snapshot.folder_owner is not None
    assert snapshot.folder_owner.mode == 0o750
    assert SNAPSHOT.owner is None


def test_an_unknown_owner_is_a_warning_and_no_tag(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    assert database_owner_tags(str(tmp_path / "nope"), None, {}) == ()
    assert "isn't recorded" in caplog.text
