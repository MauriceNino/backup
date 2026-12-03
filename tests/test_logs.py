import logging

from backup.logs import GRAY, LOG_LEVEL_VARIABLE, LogFormatter, Style, log_level


def test_log_level_is_info_unless_debug_is_asked_for() -> None:
    assert log_level({}) == logging.INFO
    assert log_level({LOG_LEVEL_VARIABLE: "nonsense"}) == logging.INFO
    assert log_level({LOG_LEVEL_VARIABLE: "Debug"}) == logging.DEBUG


def test_a_command_is_one_gray_line() -> None:
    record = logging.LogRecord("backup", logging.DEBUG, "", 0, "restic %s", ("snapshots --json",), None)
    record.command = True

    assert LogFormatter(Style(color=True)).format(record).startswith(GRAY + "$ restic snapshots --json")
    assert LogFormatter(Style()).format(record) == "$ restic snapshots --json"
