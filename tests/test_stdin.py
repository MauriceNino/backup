import pytest

from backup.errors import ConfigError
from backup.stdin import SQL_PRESETS, plan_stdin, preset_of, restore_shell


def test_preset_of() -> None:
    assert preset_of("postgres") == "postgres"
    assert preset_of("sqlite:/data/app.db") == "sqlite"


@pytest.mark.parametrize(
    ("preset", "tool"), [("mariadb", "mariadb-dump"), ("mysql", "mysqldump"), ("postgres", "pg_dumpall")]
)
def test_sql_presets_dump_in_the_container(preset: str, tool: str) -> None:
    plan = plan_stdin("shop-db", "shop-db-1", preset, None, None)

    assert plan.kind == preset
    assert plan.filename == "/shop-db.sql"
    assert plan.tags == ("job:shop-db", f"stdin:{preset}")
    assert plan.argv[1:5] == ("-m", "backup", "_exec", "shop-db-1")
    assert f"exec {tool}" in plan.argv[-1]


def test_credentials_come_from_the_environment_of_the_container() -> None:
    shell = {p: plan_stdin("j", "c", p, None, None).argv[-1] for p in SQL_PRESETS}

    assert "MARIADB_ROOT_PASSWORD" in shell["mariadb"]
    assert "MYSQL_ROOT_PASSWORD" in shell["mysql"]
    assert '"${POSTGRES_USER:-postgres}"' in shell["postgres"]
    assert "$POSTGRES_PASSWORD" in shell["postgres"]
    # a password in the dump command line would show in the process list: only the environment is used
    assert "-p" not in shell["mariadb"].replace("--", "")


def test_a_custom_command_runs_as_it_is() -> None:
    plan = plan_stdin("j", "c", None, "pg_dump -U app shop", None)

    assert plan.kind == "command"
    assert plan.argv[-3:] == ("sh", "-c", "pg_dump -U app shop")
    assert plan.tags == ("job:j", "stdin:command")


def test_the_file_extension_defaults_to_bin_for_commands_and_to_sql_for_the_sql_presets() -> None:
    assert plan_stdin("j", "c", None, "x", None).filename == "/j.bin"
    assert plan_stdin("j", "c", "postgres", None, None).filename == "/j.sql"
    assert plan_stdin("j", "c", "mariadb", None, None).filename == "/j.sql"


def test_the_file_extension_can_be_set() -> None:
    assert plan_stdin("j", "c", None, "mongodump --archive", None, "archive").filename == "/j.archive"
    assert plan_stdin("j", "c", "postgres", None, None, "dump").filename == "/j.dump"


def test_sqlite_is_stored_under_its_own_name_and_knows_where_it_belongs() -> None:
    plan = plan_stdin("vault", "vw-1", "sqlite:/data/db.sqlite3", None, "/sources/vw/db.sqlite3")

    assert plan.filename == "/db.sqlite3"
    assert plan.argv[1:] == ("-m", "backup", "_sqlite", "/sources/vw/db.sqlite3")
    assert plan.tags == ("job:vault", "stdin:sqlite", "src:/db.sqlite3=/data/db.sqlite3")


def test_a_dump_needs_the_container() -> None:
    with pytest.raises(ConfigError, match="the container, which isn't there"):
        plan_stdin("j", None, "postgres", None, None)
    with pytest.raises(ConfigError, match="the container, which isn't there"):
        plan_stdin("j", None, None, "x", None)
    with pytest.raises(ConfigError, match="isn't mounted"):
        plan_stdin("j", "c", "sqlite:/data/x.db", None, None)


def test_restore_commands() -> None:
    assert "exec mariadb -u root" in (restore_shell("mariadb", None) or "")
    assert "exec mysql -u root" in (restore_shell("mysql", None) or "")
    assert "exec psql" in (restore_shell("postgres", None) or "")
    assert restore_shell("command", "psql shop") == "psql shop"
    assert restore_shell("command", None) is None
    assert restore_shell("sqlite", None) is None
