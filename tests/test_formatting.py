from backup.formatting import duration_text, human_size


def test_formatting() -> None:
    assert [human_size(n) for n in (None, 0, 999, 1536, 2048, 5 * 1024**2, 3 * 1024**4)] == [
        "-",
        "0 B",
        "999 B",
        "1.5 KiB",
        "2.0 KiB",
        "5.0 MiB",
        "3.0 TiB",
    ]
    assert [duration_text(s) for s in (4, 60, 600, 7200)] == ["4s", "60s", "10m", "2.0h"]
