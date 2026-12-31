import os
from pathlib import Path

import pytest

from backup.ownership import Ownership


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
