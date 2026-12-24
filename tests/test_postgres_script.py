from __future__ import annotations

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

POSTGRES_DSN = "postgresql+psycopg://unused:unused@invalid.example/db"


def postgres_script_statements(script: str) -> tuple[str, ...]:
    return sql_script_statements(script, dialect="postgresql")


def test_standard_single_quotes_treat_backslash_as_literal() -> None:
    repro = r"UPDATE t SET c = '$\alpha\'' + b; c'; SELECT 1;"
    assert postgres_script_statements(repro) == (
        r"UPDATE t SET c = '$\alpha\'' + b; c'",
        "SELECT 1",
    )

    script = (
        r"SELECT 'path\'; SELECT 'it''s; fine'; SELECT ''''; "
        r"SELECT B'0101', X'FF', U&'d\0061t;a';"
    )
    assert postgres_script_statements(script) == (
        r"SELECT 'path\'",
        "SELECT 'it''s; fine'",
        "SELECT ''''",
        r"SELECT B'0101', X'FF', U&'d\0061t;a'",
    )


def test_escape_strings_and_identifier_boundaries() -> None:
    script = (
        r"SELECT E'a\'b;c';"
        "\n"
        r"SELECT e'a\\'; SELECT 2;"
        "\n"
        r"SELECT (E'a''b\'c\\;d'), e'';"
    )
    assert postgres_script_statements(script) == (
        r"SELECT E'a\'b;c'",
        r"SELECT e'a\\'",
        "SELECT 2",
        r"SELECT (E'a''b\'c\\;d'), e''",
    )
    assert postgres_script_statements(r"E'a\'b;c'; SELECT 2;") == (
        r"E'a\'b;c'",
        "SELECT 2",
    )

    non_escape_cases = (
        r"SELECT name'a\'; SELECT 2;",
        r"SELECT table_e'a\'; SELECT 2;",
        r"SELECT 1e'a\'; SELECT 2;",
        "SELECT date'2026-12-24'; SELECT 2;",
    )
    for case in non_escape_cases:
        first, second = postgres_script_statements(case)
        assert second == "SELECT 2"
        assert first == case.split("; SELECT 2;", 1)[0]


def test_dollar_quotes_and_non_dollar_quote_tokens() -> None:
    do_block = "DO $$ BEGIN PERFORM 'a;b'; COMMIT; END $$"
    function = (
        "CREATE FUNCTION add_one(i integer) RETURNS integer AS $fn$\n"
        "BEGIN\n"
        "    RETURN i + 1;\n"
        "END;\n"
        "$fn$ LANGUAGE plpgsql"
    )
    nested = "SELECT $outer$ inner $$ a; b $$ outer $outer$"
    unicode_tag = "SELECT $标签$ a; b $标签$"
    script = f"{do_block};\n{function};\n{nested};\n{unicode_tag};\nSELECT 1;"
    assert postgres_script_statements(script) == (
        do_block,
        function,
        nested,
        unicode_tag,
        "SELECT 1",
    )

    assert postgres_script_statements("SELECT $1, $2; SELECT $1 + $2;") == (
        "SELECT $1, $2",
        "SELECT $1 + $2",
    )
    assert postgres_script_statements("SELECT a$b$c FROM t; SELECT $a + $b; SELECT $") == (
        "SELECT a$b$c FROM t",
        "SELECT $a + $b",
        "SELECT $",
    )


def test_double_quotes_comments_bom_and_crlf() -> None:
    script = (
        "\ufeff"
        "/* outer /* inner ; 'unterminated */ still ; comment */\r\n"
        'SELECT "a;b""c", "d\\" FROM "t;1"; -- inline ; comment\r\n'
        "SELECT '\ufeff';;\r\n"
        "-- trailing comment without newline"
    )
    assert postgres_script_statements(script) == (
        "/* outer /* inner ; 'unterminated */ still ; comment */\r\n"
        'SELECT "a;b""c", "d\\" FROM "t;1"',
        "-- inline ; comment\r\nSELECT '\ufeff'",
    )
    assert postgres_script_statements("\ufeffSELECT 1;\r\n") == ("SELECT 1",)
    assert postgres_script_statements("SELECT 1  \t\r\n ;\nSELECT 2  \ufeff") == (
        "SELECT 1",
        "SELECT 2",
    )
    assert postgres_script_statements(";; -- only comment\n/* block */ ;") == ()


def test_create_rule_parentheses_preserve_internal_semicolons() -> None:
    rule = (
        "CREATE RULE r AS ON INSERT TO t DO ALSO "
        "(INSERT INTO a VALUES (1); INSERT INTO b VALUES (2))"
    )
    script = f"{rule}; SELECT 1;)"
    assert postgres_script_statements(script) == (rule, "SELECT 1", ")")


def test_begin_atomic_blocks_handle_case_member_access_and_non_atomic_begin() -> None:
    function = (
        "CREATE FUNCTION f(x integer DEFAULT CASE WHEN true THEN 1 ELSE 0 END) "
        "RETURNS integer LANGUAGE SQL\n"
        "BEGIN /* body */ ATOMIC\n"
        "    SELECT 1 AS end, 2 AS case, t.end, t.case, 'END', \"end\", 'BEGIN ATOMIC' FROM t;\n"
        "    RETURN CASE WHEN x > 0 THEN (CASE WHEN x > 10 THEN 2 ELSE 1 END) ELSE 0 END;\n"
        "END"
    )
    empty_atomic = "CREATE FUNCTION noop() RETURNS void LANGUAGE SQL BEGIN ATOMIC END"
    procedure = (
        "CREATE OR REPLACE PROCEDURE p() LANGUAGE SQL\n"
        "BEGIN\n"
        "ATOMIC\n"
        "    INSERT INTO a VALUES (1);\n"
        "    INSERT INTO b VALUES (2);\n"
        "END"
    )
    member_begin = "SELECT t.begin ATOMIC FROM t"
    script = f"{function};\n{empty_atomic};\n{procedure};\n{member_begin};\nSELECT 1;"
    assert postgres_script_statements(script) == (
        function,
        empty_atomic,
        procedure,
        member_begin,
        "SELECT 1",
    )


def test_strips_only_top_level_transaction_control() -> None:
    script = """
    /* lead */ BEGIN;
    BEGIN WORK;
    BEGIN TRANSACTION;
    START TRANSACTION;
    START TRANSACTION WORK;
    SELECT 'BEGIN';
    DO $$ BEGIN PERFORM 1; COMMIT; ROLLBACK; END $$;
    SAVEPOINT sp1;
    RELEASE sp1;
    RELEASE SAVEPOINT sp1;
    ROLLBACK TO sp1;
    ROLLBACK TO SAVEPOINT sp1;
    ROLLBACK WORK TO sp1;
    ROLLBACK TRANSACTION TO SAVEPOINT sp1;
    COMMIT /* tail */ WORK;
    COMMIT TRANSACTION;
    ROLLBACK;
    ROLLBACK WORK;
    ROLLBACK TRANSACTION;
    END;
    END WORK;
    END /* c */ TRANSACTION;
    START custom_token;
    """
    assert postgres_script_statements(script) == (
        "SELECT 'BEGIN'",
        "DO $$ BEGIN PERFORM 1; COMMIT; ROLLBACK; END $$",
        "SAVEPOINT sp1",
        "RELEASE sp1",
        "RELEASE SAVEPOINT sp1",
        "ROLLBACK TO sp1",
        "ROLLBACK TO SAVEPOINT sp1",
        "ROLLBACK WORK TO sp1",
        "ROLLBACK TRANSACTION TO SAVEPOINT sp1",
        "START custom_token",
    )
    assert postgres_script_statements("BEGIN;\nCOMMIT;") == ()
    assert postgres_script_statements("BEGIN;\nEND;") == ()


@pytest.mark.parametrize(
    "script",
    [
        "BEGIN ISOLATION LEVEL SERIALIZABLE; SELECT 'secret_tx';",
        "BEGIN READ ONLY; SELECT 'secret_tx';",
        "START TRANSACTION READ ONLY; SELECT 'secret_tx';",
        "COMMIT AND CHAIN; SELECT 'secret_tx';",
        "COMMIT PREPARED 'secret_tx';",
        "ROLLBACK AND NO CHAIN; SELECT 'secret_tx';",
        "ROLLBACK PREPARED 'secret_tx';",
        "END AND CHAIN; SELECT 'secret_tx';",
        "BEGIN /* secret_tx */ IMMEDIATE;",
        "BEGIN ATOMIC SELECT 'secret_tx'; END;",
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

    expected = "postgresql SQL files do not support transaction control options"
    with pytest.raises(DatabaseOperationError, match=expected) as captured:
        execute_sql_file_from_dsn(POSTGRES_DSN, None, path, timeout_seconds=10)
    assert "secret_tx" not in format_cli_error(captured.value)

    preview = CliRunner().invoke(
        cli, ["exec", "--dsn", POSTGRES_DSN, "--file", str(path), "--dry-run"]
    )
    assert preview.exit_code != 0
    assert expected in preview.output
    assert "secret_tx" not in preview.output


@pytest.mark.parametrize(
    ("script", "expected_message"),
    [
        ("SELECT 'unterminated_secret", "unterminated quoted value"),
        ("SELECT 'unterminated_secret''", "unterminated quoted value"),
        (r"SELECT E'unterminated_secret\'", "unterminated quoted value"),
        ("SELECT e'unterminated_secret\\", "unterminated quoted value"),
        (r"SELECT E'unterminated_secret\\\'", "unterminated quoted value"),
        ('SELECT "unterminated_secret', "unterminated quoted value"),
        ("DO $$ BEGIN PERFORM 'unterminated_secret';", "unterminated dollar-quoted value"),
        ("SELECT $tag$unterminated_secret$other$", "unterminated dollar-quoted value"),
        ("SELECT 1; /* outer /* inner */ unterminated_secret", "unterminated comment"),
        ("SELECT 1; /*/ unterminated_secret", "unterminated comment"),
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
        execute_sql_file_from_dsn(POSTGRES_DSN, None, path, timeout_seconds=10)
    assert "postgresql SQL file" in str(captured.value)
    assert "unterminated_secret" not in format_cli_error(captured.value)

    preview = CliRunner().invoke(
        cli, ["exec", "--dsn", POSTGRES_DSN, "--file", str(path), "--dry-run"]
    )
    assert preview.exit_code != 0
    assert expected_message in preview.output
    assert "unterminated_secret" not in preview.output


def test_dry_run_matches_execution_statements_without_connecting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "postgres.sql"
    script = (
        "BEGIN;\n"
        r"UPDATE t SET c = '$\alpha\'' + b; c';"
        "\n"
        "DO $$ BEGIN PERFORM 1; END $$;\n"
        "COMMIT;\n"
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
    monkeypatch.setenv("DBTALK_PG_PREVIEW", POSTGRES_DSN)

    runner = CliRunner()
    for options in (["--dsn", POSTGRES_DSN], ["--dsn-env", "DBTALK_PG_PREVIEW"]):
        client_factory.reset_mock()
        preview = runner.invoke(cli, ["exec", *options, "--file", str(path), "--dry-run"])
        assert preview.exit_code == 0, preview.output
        client_factory.assert_not_called()
        assert "SQL dry-run completed (2 statements)" in preview.output

        execution = runner.invoke(cli, ["exec", *options, "--file", str(path)])
        assert execution.exit_code == 0, execution.output
        preview_sql = preview.output.split("SQL dry-run completed", 1)[0]
        assert postgres_script_statements(preview_sql) == executed[-1]

    expected = (
        r"UPDATE t SET c = '$\alpha\'' + b; c'",
        "DO $$ BEGIN PERFORM 1; END $$",
    )
    assert executed == [expected, expected]


def test_legacy_sqlparse_dialects_keep_existing_splitting() -> None:
    mysql_escape = r"SELECT 'a\'b;c'; SELECT 2;"
    assert sql_script_statements(mysql_escape, dialect="mysql") == (
        r"SELECT 'a\'b;c'",
        "SELECT 2",
    )
    assert sql_script_statements(mysql_escape) == (r"SELECT 'a\'b;c'", "SELECT 2")
