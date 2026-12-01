import pytest

from backup.config.keys import KeyRef, parse_key, parse_value
from backup.config.types import Retention
from backup.errors import ConfigError


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("schedule", KeyRef("schedule")),
        ("schedule.s3", KeyRef("schedule", "s3")),
        ("retention.local", KeyRef("retention", "local")),
        ("mode.s3", KeyRef("mode", "s3")),
        ("on-error.s3", KeyRef("on-error", "s3")),
        ("on_error.s3", KeyRef("on-error", "s3")),
        ("stop", KeyRef("stop")),
        ("stop.with", KeyRef("stop.with")),
        ("stdin.preset", KeyRef("stdin.preset")),
        ("stdin.command", KeyRef("stdin.command")),
        ("stdin.restore", KeyRef("stdin.restore")),
        ("stdin.file-extension", KeyRef("stdin.file-extension")),
        ("stdin.file_extension", KeyRef("stdin.file-extension")),
    ],
)
def test_parse_key(raw: str, expected: KeyRef) -> None:
    assert parse_key(raw) == expected


@pytest.mark.parametrize(
    "raw", ["schedul", "mode", "on-error", "stop.s3", "stdin.preset.s3", "paths.s3", "retention.", "unknown.s3", ""]
)
def test_unknown_keys(raw: str) -> None:
    with pytest.raises(ConfigError, match="unknown key"):
        parse_key(raw)


def test_parse_value() -> None:
    assert parse_value(KeyRef("stop"), "true") is True
    assert parse_value(KeyRef("retention"), "daily=3") == Retention(daily=3)
    assert parse_value(KeyRef("exclude"), "*.jar,!plugins/*.jar") == ("*.jar", "!plugins/*.jar")
    assert parse_value(KeyRef("pre"), ["a", "b"]) == "a\nb"
    assert parse_value(KeyRef("paths"), "/data/,/var/www") == ("/data", "/var/www")
    assert parse_value(KeyRef("stdin.file-extension"), "sql") == "sql"
    assert parse_value(KeyRef("stdin.file-extension"), ".tar.gz") == "tar.gz"


@pytest.mark.parametrize(
    ("ref", "raw", "message"),
    [
        (KeyRef("stop"), "maybe", "bool"),
        (KeyRef("mode", "s3"), "both", "copy"),
        (KeyRef("on-error", "s3"), "ignore", "fail"),
        (KeyRef("paths"), "relative/path", "not absolute"),
        (KeyRef("stdin.preset"), "oracle", "unknown stdin preset"),
        (KeyRef("stdin.preset"), "sqlite:relative.db", "unknown stdin preset"),
        (KeyRef("stdin.file-extension"), "my file", "invalid file extension"),
        (KeyRef("stdin.file-extension"), "a/b", "invalid file extension"),
        (KeyRef("stdin.file-extension"), "", "invalid file extension"),
        (KeyRef("ping"), "ftp://x", "http"),
        (KeyRef("name"), "bad name", "invalid name"),
    ],
)
def test_invalid_values(ref: KeyRef, raw: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_value(ref, raw)
