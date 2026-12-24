from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from dbtalk.cli import cli
from dbtalk.database import connection as database_connection
from dbtalk.database import operations
from dbtalk.database.models import DatabaseOperationError, ExecutionResult, format_cli_error
from dbtalk.database.operations import execute_sql_file_from_dsn, sql_script_statements
from tests.sqlite_helpers import MemoryDatabase

SQLITE_DSN = "sqlite:///./unused.db"


def sqlite_script_statements(script: str) -> tuple[str, ...]:
    return sql_script_statements(script, dialect="sqlite")


def test_standard_single_quotes_treat_backslash_as_literal() -> None:
    repro = r"UPDATE t SET c = '$\alpha\'' + b; c'; SELECT 1;"
    assert sqlite_script_statements(repro) == (
        r"UPDATE t SET c = '$\alpha\'' + b; c'",
        "SELECT 1",
    )
    assert sqlite_script_statements(r"SELECT 'path\'; SELECT 'it''s; fine'; SELECT '''';") == (
        r"SELECT 'path\'",
        "SELECT 'it''s; fine'",
        "SELECT ''''",
    )


def test_exec_file_runs_literal_backslash_script_on_memory_sqlite(
    tmp_path: Path,
    sqlite_database: Callable[[], MemoryDatabase],
) -> None:
    database = sqlite_database()
    with closing(database.connect()) as connection:
        connection.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, c TEXT)")
        connection.execute("INSERT INTO t VALUES (1, 'old')")
        connection.execute("CREATE TABLE log (v TEXT)")
        connection.commit()

    script_path = tmp_path / "sqlite.sql"
    script_path.write_text(
        "\ufeff"
        "BEGIN;\r\n"
        "/* outer /* inner */ UPDATE t SET c = '$\\alpha\\'' + b; c' WHERE id = 1;\r\n"
        "CREATE TEMP TRIGGER tr AFTER INSERT ON t "
        "WHEN (CASE WHEN NEW.id > 0 THEN 1 ELSE 0 END) = 1\n"
        "BEGIN\n"
        "    INSERT INTO log VALUES (NEW.c);\n"
        "    INSERT INTO log VALUES (CASE WHEN NEW.id > 1 THEN 'gt1' ELSE 'le1' END);\n"
        "END;\n"
        "INSERT INTO t VALUES (2, 'two');\n"
        "SAVEPOINT sp1;\n"
        "INSERT INTO t VALUES (3, 'rolled_back');\n"
        "ROLLBACK TO sp1;\n"
        "RELEASE sp1;\n"
        "END;\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(cli, ["exec", "--dsn", database.dsn, "--file", str(script_path)])
    assert result.exit_code == 0, result.output

    with closing(database.connect()) as connection:
        assert connection.execute("SELECT id, c FROM t ORDER BY id").fetchall() == [
            (1, r"$\alpha\' + b; c"),
            (2, "two"),
        ]
        assert connection.execute("SELECT v FROM log ORDER BY rowid").fetchall() == [
            ("two",),
            ("gt1",),
        ]


def test_identifiers_non_nested_comments_bom_and_crlf() -> None:
    script = (
        "\ufeff"
        "/* outer /* inner */ SELECT 1;\r\n"
        'SELECT "a;b""c", "d\\", `e;f``g`, `h\\`, [i;j], a$end FROM t;\r\n'
        "SELECT [a]];\r\n"
        "-- trailing comment without newline"
    )
    assert sqlite_script_statements(script) == (
        "/* outer /* inner */ SELECT 1",
        'SELECT "a;b""c", "d\\", `e;f``g`, `h\\`, [i;j], a$end FROM t',
        "SELECT [a]]",
    )
    assert sqlite_script_statements("\ufeffSELECT 1  \t\r\n ;\nSELECT 2  \ufeff") == (
        "SELECT 1",
        "SELECT 2",
    )
    assert sqlite_script_statements(";; -- only comment\n/* outer /* inner */ ;") == ()


def test_create_trigger_variants_preserve_body_semicolons() -> None:
    basic = (
        "CREATE TRIGGER tr AFTER INSERT ON t "
        "BEGIN "
        "INSERT INTO log VALUES (NEW.end); "
        "UPDATE t SET c = 'END;CASE', d = t.case WHERE id = NEW.id; "
        "END"
    )
    temp_trigger = (
        "CREATE TEMP TRIGGER IF NOT EXISTS tr_tmp BEFORE DELETE ON t "
        "WHEN CASE WHEN OLD.id > 0 THEN 1 ELSE 0 END = 1 "
        "BEGIN "
        "INSERT INTO log VALUES (CASE WHEN OLD.id > 10 THEN 'hi;1' ELSE 'lo' END); "
        "DELETE FROM other WHERE id = OLD.id; "
        "END"
    )
    temporary_trigger = (
        "CREATE TEMPORARY TRIGGER tr_full AFTER UPDATE ON t "
        "WHEN (CASE WHEN NEW.id > 0 THEN 1 ELSE 0 END) = 1 "
        "BEGIN "
        "INSERT INTO log VALUES (NEW.a$end); "
        'INSERT INTO log VALUES ("end", `end`, [end]); '
        "END"
    )
    table = "CREATE TABLE t (id INTEGER PRIMARY KEY)"
    temp_table = "CREATE TEMP TABLE scratch (id INTEGER)"
    unquoted_end_trigger = (
        "CREATE TRIGGER tr_end AFTER INSERT ON t "
        "BEGIN "
        "UPDATE t SET end = 1 WHERE id = NEW.id; "
        "INSERT INTO log(end) VALUES (NEW.id); "
        "INSERT INTO log SELECT 1 AS end; "
        "INSERT INTO log SELECT CASE WHEN end > 0 THEN 1 ELSE 0 END AS end FROM t; "
        "END"
    )
    script = (
        f"{basic};\n{temp_trigger};\n{temporary_trigger};\n"
        f"{unquoted_end_trigger};\n{table};\n{temp_table};\nSELECT 1;"
    )
    assert sqlite_script_statements(script) == (
        basic,
        temp_trigger,
        temporary_trigger,
        unquoted_end_trigger,
        table,
        temp_table,
        "SELECT 1",
    )


def test_exec_file_runs_sqlite_trigger_with_unquoted_end_column_and_alias(
    tmp_path: Path,
    sqlite_database: Callable[[], MemoryDatabase],
) -> None:
    database = sqlite_database()
    with closing(database.connect()) as connection:
        connection.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, end INTEGER)")
        connection.execute("CREATE TABLE log (end INTEGER)")
        connection.commit()

    script_path = tmp_path / "unquoted_end.sql"
    script_path.write_text(
        "CREATE TRIGGER tr_end AFTER INSERT ON t\n"
        "BEGIN\n"
        "    UPDATE t SET end = 1 WHERE id = NEW.id;\n"
        "    INSERT INTO log(end) VALUES (NEW.id);\n"
        "    INSERT INTO log SELECT CASE WHEN end > 0 THEN 10 ELSE 0 END AS end FROM t;\n"
        "END;\n"
        "INSERT INTO t(id, end) VALUES (7, 0);\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(cli, ["exec", "--dsn", database.dsn, "--file", str(script_path)])
    assert result.exit_code == 0, result.output
    with closing(database.connect()) as connection:
        assert connection.execute("SELECT id, end FROM t").fetchall() == [(7, 1)]
        assert connection.execute("SELECT end FROM log ORDER BY rowid").fetchall() == [(7,), (10,)]


def test_strips_plain_transaction_control_and_keeps_savepoints() -> None:
    script = """
    BEGIN;
    BEGIN WORK;
    BEGIN TRANSACTION;
    START TRANSACTION;
    START TRANSACTION WORK;
    SAVEPOINT sp1;
    RELEASE sp1;
    RELEASE SAVEPOINT sp1;
    ROLLBACK TO sp1;
    ROLLBACK TO SAVEPOINT sp1;
    ROLLBACK WORK TO sp1;
    ROLLBACK TRANSACTION TO SAVEPOINT sp1;
    SELECT 'BEGIN';
    COMMIT;
    COMMIT WORK;
    COMMIT TRANSACTION;
    ROLLBACK;
    ROLLBACK WORK;
    ROLLBACK TRANSACTION;
    END;
    END WORK;
    END TRANSACTION;
    """
    assert sqlite_script_statements(script) == (
        "SAVEPOINT sp1",
        "RELEASE sp1",
        "RELEASE SAVEPOINT sp1",
        "ROLLBACK TO sp1",
        "ROLLBACK TO SAVEPOINT sp1",
        "ROLLBACK WORK TO sp1",
        "ROLLBACK TRANSACTION TO SAVEPOINT sp1",
        "SELECT 'BEGIN'",
    )
    assert sqlite_script_statements("BEGIN;\nEND;") == ()


@pytest.mark.parametrize(
    "script",
    [
        "BEGIN DEFERRED; SELECT 'secret_tx';",
        "BEGIN IMMEDIATE; SELECT 'secret_tx';",
        "BEGIN EXCLUSIVE; SELECT 'secret_tx';",
        "BEGIN DEFERRED TRANSACTION; SELECT 'secret_tx';",
        "START TRANSACTION READ ONLY; SELECT 'secret_tx';",
        "COMMIT AND CHAIN; SELECT 'secret_tx';",
        "ROLLBACK AND NO CHAIN; SELECT 'secret_tx';",
        "END AND CHAIN; SELECT 'secret_tx';",
    ],
)
def test_transaction_control_options_fail_fast_without_engine_or_sql_echo(
    script: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden_engine(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("preflight must finish before creating an engine")

    monkeypatch.setattr(database_connection, "create_engine", forbidden_engine)
    path = tmp_path / "tx_options.sql"
    path.write_text(script, encoding="utf-8")

    expected = "sqlite SQL files do not support transaction control options"
    with pytest.raises(DatabaseOperationError, match=expected) as captured:
        execute_sql_file_from_dsn(SQLITE_DSN, None, path, timeout_seconds=10)
    assert "secret_tx" not in format_cli_error(captured.value)

    preview = CliRunner().invoke(
        cli, ["exec", "--dsn", SQLITE_DSN, "--file", str(path), "--dry-run"]
    )
    assert preview.exit_code != 0
    assert expected in preview.output
    assert "secret_tx" not in preview.output


@pytest.mark.parametrize(
    ("script", "expected_message"),
    [
        ("SELECT 'unterminated_secret", "unterminated quoted value"),
        ("SELECT 'unterminated_secret''", "unterminated quoted value"),
        (r"SELECT 'a\'b;c'; SELECT 2;", "unterminated quoted value"),
        (r"SELECT E'unterminated_secret\'b;c';", "unterminated quoted value"),
        ('SELECT "unterminated_secret', "unterminated quoted value"),
        ("SELECT `unterminated_secret", "unterminated quoted value"),
        ("SELECT [unterminated_secret", "unterminated quoted value"),
        ("SELECT [a]] 'unterminated_secret", "unterminated quoted value"),
        ("SELECT 1; /* unterminated_secret", "unterminated comment"),
        ("SELECT 1; /*/ unterminated_secret", "unterminated comment"),
        ("/* outer /* inner */ /* unterminated_secret", "unterminated comment"),
    ],
)
def test_unterminated_scripts_fail_fast_without_engine_or_sql_echo(
    script: str,
    expected_message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden_engine(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("preflight must finish before creating an engine")

    monkeypatch.setattr(database_connection, "create_engine", forbidden_engine)
    path = tmp_path / "unterminated.sql"
    path.write_text(script, encoding="utf-8")

    with pytest.raises(DatabaseOperationError, match=expected_message) as captured:
        execute_sql_file_from_dsn(SQLITE_DSN, None, path, timeout_seconds=10)
    assert "sqlite SQL file" in str(captured.value)
    assert "unterminated_secret" not in format_cli_error(captured.value)

    preview = CliRunner().invoke(
        cli, ["exec", "--dsn", SQLITE_DSN, "--file", str(path), "--dry-run"]
    )
    assert preview.exit_code != 0
    assert expected_message in preview.output
    assert "unterminated_secret" not in preview.output


def test_dry_run_matches_execution_statements_without_connecting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "sqlite.sql"
    script = (
        "BEGIN;\n"
        r"UPDATE t SET c = '$\alpha\'' + b; c';"
        "\n"
        "CREATE TRIGGER tr AFTER INSERT ON t BEGIN INSERT INTO log VALUES (NEW.id); END;\n"
        "END;\n"
    )
    path.write_text(script, encoding="utf-8")
    executed: list[tuple[str, ...]] = []

    def capture_statements(statements: tuple[str, ...]) -> ExecutionResult:
        executed.append(statements)
        return ExecutionResult(row_count=1)

    client_factory = MagicMock()
    client_factory.return_value.__enter__.return_value.execute_script.side_effect = (
        capture_statements
    )
    monkeypatch.setattr(operations, "DatabaseClient", client_factory)
    monkeypatch.setenv("DBTALK_SQLITE_PREVIEW", SQLITE_DSN)

    runner = CliRunner()
    for options in (["--dsn", SQLITE_DSN], ["--dsn-env", "DBTALK_SQLITE_PREVIEW"]):
        client_factory.reset_mock()
        preview = runner.invoke(cli, ["exec", *options, "--file", str(path), "--dry-run"])
        assert preview.exit_code == 0, preview.output
        client_factory.assert_not_called()
        assert "SQL dry-run completed (2 statements)" in preview.output

        execution = runner.invoke(cli, ["exec", *options, "--file", str(path)])
        assert execution.exit_code == 0, execution.output
        preview_sql = preview.output.split("SQL dry-run completed", 1)[0]
        assert sqlite_script_statements(preview_sql) == executed[-1]

    expected = (
        r"UPDATE t SET c = '$\alpha\'' + b; c'",
        "CREATE TRIGGER tr AFTER INSERT ON t BEGIN INSERT INTO log VALUES (NEW.id); END",
    )
    assert executed == [expected, expected]
