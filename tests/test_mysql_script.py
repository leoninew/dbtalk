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

MYSQL_DSN = "mysql+pymysql://unused:unused@invalid.example/app"


def mysql_script_statements(script: str) -> tuple[str, ...]:
    return sql_script_statements(script, dialect="mysql")


def test_quotes_and_backtick_escaping() -> None:
    script = (
        r"SELECT 'a\'b;c', 'd''e;f', 'g\\'; "
        r'SELECT "a\"b;c", "d""e;f", "g\\"; '
        r"SELECT `a\;b`, `c\` , `d``e;f` FROM `t;1`; "
        "SELECT 2;"
    )
    assert mysql_script_statements(script) == (
        r"SELECT 'a\'b;c', 'd''e;f', 'g\\'",
        r'SELECT "a\"b;c", "d""e;f", "g\\"',
        r"SELECT `a\;b`, `c\` , `d``e;f` FROM `t;1`",
        "SELECT 2",
    )


def test_dash_hash_block_and_conditional_comments_bom_and_crlf() -> None:
    assert mysql_script_statements("SELECT --1; SELECT 2;") == ("SELECT --1", "SELECT 2")
    assert mysql_script_statements("SELECT 1---2; SELECT 2;") == ("SELECT 1---2", "SELECT 2")
    assert mysql_script_statements("SELECT 1 --\tcomment; \r\n; SELECT 2 --") == (
        "SELECT 1 --\tcomment;",
        "SELECT 2 --",
    )
    assert mysql_script_statements("SELECT 1 --\x01ctrl\n; SELECT 2;") == (
        "SELECT 1 --\x01ctrl",
        "SELECT 2",
    )
    assert mysql_script_statements("SELECT 1; # comment; ignored\r\nSELECT 2;") == (
        "SELECT 1",
        "# comment; ignored\r\nSELECT 2",
    )
    assert mysql_script_statements("SELECT '#', `#col` FROM t; SELECT 2;") == (
        "SELECT '#', `#col` FROM t",
        "SELECT 2",
    )
    script = (
        "\ufeff"
        "/* outer /* inner */ SELECT 1;\r\n"
        "/*!40101 SET NAMES utf8mb4 */;\r\n"
        "/*!50000 SELECT '*/', \"*/\", `*/` */;\r\n"
        "/* # not line comment */ SELECT 2;\r\n"
        "; # only comment\n/* block */ ;"
    )
    assert mysql_script_statements(script) == (
        "/* outer /* inner */ SELECT 1",
        "/*!40101 SET NAMES utf8mb4 */",
        "/*!50000 SELECT '*/', \"*/\", `*/` */",
        "/* # not line comment */ SELECT 2",
    )
    assert mysql_script_statements(";; -- only comment\n# hash only\n/* block */ ;") == ()


def test_delimiter_directive_supports_custom_separators_and_restores_semicolon() -> None:
    proc = "CREATE PROCEDURE p()\nBEGIN\n    SELECT '$$', /* $$ */ 1; -- $$\n    SELECT 2;\nEND"
    trigger = (
        "CREATE TRIGGER tr AFTER INSERT ON t FOR EACH ROW\n"
        "BEGIN\n"
        "    INSERT INTO log VALUES (NEW.id);\n"
        "END"
    )
    script = (
        "\ufeff  DELIMITER $$\r\n"
        f"{proc}$$\r\n"
        "delimiter //\n"
        f"{trigger} //\n"
        "DELIMITER ;;\n"
        "SELECT 1; SELECT 2;;\n"
        "DELIMITER @@\n"
        "SELECT 3;\n@@\n"
        "DELIMITER $\n"
        "SELECT 4$\n"
        "DELIMITER ;\n"
        "SELECT 5;\n"
        "SELECT\nDELIMITER\nFROM t;\n"
        "SELECT 10 / 2;\n"
        "CREATE TABLE delimiter_notes (id INT);\n"
    )
    assert mysql_script_statements(script) == (
        proc,
        trigger,
        "SELECT 1; SELECT 2",
        "SELECT 3;",
        "SELECT 4",
        "SELECT 5",
        "SELECT\nDELIMITER\nFROM t",
        "SELECT 10 / 2",
        "CREATE TABLE delimiter_notes (id INT)",
    )
    assert mysql_script_statements("DELIMITER $$\nSELECT a$b$$") == ("SELECT a$b",)
    assert mysql_script_statements("DELIMITER $$\nSELECT 1$$\nDELIMITER ;") == ("SELECT 1",)
    assert mysql_script_statements("DELIMITER $$\nSELECT 1$$DELIMITER ;") == (
        "SELECT 1",
        "DELIMITER ;",
    )
    assert mysql_script_statements("DELIMITER //\nSELECT 10 / 2 //") == ("SELECT 10 / 2",)
    assert mysql_script_statements("DELIMITER $$") == ()


def test_delimiter_non_line_start_is_not_treated_as_directive() -> None:
    script = "/* lead */ DELIMITER $$;\nSELECT 1;"
    assert mysql_script_statements(script) == ("/* lead */ DELIMITER $$", "SELECT 1")
    assert mysql_script_statements("DELIMITER_FOO; SELECT 1;") == ("DELIMITER_FOO", "SELECT 1")
    assert mysql_script_statements("DELIMITER; SELECT 1;") == ("DELIMITER", "SELECT 1")


def test_conditional_comment_skips_line_comments_with_apostrophes() -> None:
    dash_trigger = (
        "/*!50003 CREATE TRIGGER tr AFTER INSERT ON t FOR EACH ROW\n"
        "BEGIN\n"
        "    -- don't fail */\n"
        "    INSERT INTO log VALUES (NEW.id);\n"
        "END */"
    )
    hash_trigger = (
        "/*!50003 CREATE TRIGGER tr2 AFTER INSERT ON t FOR EACH ROW\n"
        "BEGIN\n"
        "    # it's ok */\n"
        "    INSERT INTO log VALUES (NEW.id);\n"
        "END */"
    )
    script = (
        f"DELIMITER ;;\n{dash_trigger};;\n{hash_trigger};;\nDELIMITER ;\n"
        "/*!50003 SELECT --1 */;\n"
        "/*!50003 SELECT '-- not comment' */;\n"
        "SELECT 1;"
    )
    assert mysql_script_statements(script) == (
        dash_trigger,
        hash_trigger,
        "/*!50003 SELECT --1 */",
        "/*!50003 SELECT '-- not comment' */",
        "SELECT 1",
    )


def test_non_routine_create_statements_do_not_enter_compound_block() -> None:
    cases = (
        "CREATE VIEW event AS SELECT begin FROM t",
        "CREATE TABLE event AS SELECT begin, end FROM t",
        "CREATE TEMPORARY TABLE event SELECT begin FROM t",
        "CREATE TABLE t AS SELECT trigger, begin FROM src",
        (
            "CREATE ALGORITHM=UNDEFINED DEFINER=`root`@`localhost` "
            "SQL SECURITY DEFINER VIEW event AS SELECT begin FROM t"
        ),
        "CREATE DEFINER=event@localhost VIEW t AS SELECT begin FROM x",
    )
    for statement in cases:
        assert mysql_script_statements(f"{statement}; SELECT 2;") == (statement, "SELECT 2")


def test_routine_create_prefix_variants_enter_compound_block() -> None:
    cases = (
        "CREATE DEFINER=app@db.example.com FUNCTION f() RETURNS INT BEGIN RETURN 1; END",
        "CREATE AGGREGATE FUNCTION agg(x INT) RETURNS INT BEGIN RETURN x; END",
        "CREATE DEFINER=CURRENT_USER() PROCEDURE p() BEGIN SELECT 1; END",
        "CREATE /*!50000 DEFINER=`root`@`localhost` */ PROCEDURE p2() BEGIN SELECT 1; END",
    )
    for statement in cases:
        assert mysql_script_statements(f"{statement}; SELECT 2;") == (statement, "SELECT 2")


def test_mysql_block_stack_handles_if_forms_case_expr_and_column_names() -> None:
    cases = (
        ("CREATE PROCEDURE p(IN x INT) BEGIN IF (x > 0) THEN SELECT 1; END IF; SELECT 2; END"),
        (
            "CREATE PROCEDURE p(IN x INT, IN y INT) BEGIN "
            "IF (x > 0) THEN IF (y > 0) THEN SELECT 1; END IF; END IF; SELECT 2; END"
        ),
        (
            "CREATE PROCEDURE p() BEGIN "
            "IF EXISTS (SELECT 1 FROM t) THEN SELECT 1; END IF; SELECT 2; END"
        ),
        (
            "CREATE PROCEDURE p() BEGIN "
            "IF NOT EXISTS (SELECT 1 FROM t) THEN INSERT INTO t VALUES (1); END IF; "
            "SELECT 2; END"
        ),
        (
            "CREATE PROCEDURE p(IN x INT) BEGIN "
            "IF x > 0 THEN UPDATE t SET end = 1; SELECT 1; END IF; SELECT 2; END"
        ),
        "CREATE PROCEDURE p() BEGIN SELECT begin FROM t; SELECT 2; END",
        (
            "CREATE PROCEDURE p(IN x INT) BEGIN "
            "IF x = 1 THEN SELECT 1; ELSEIF x = 2 THEN SELECT 2; "
            "ELSE IF (x > 3) THEN SELECT 3; END IF; END IF; SELECT 4; END"
        ),
        (
            "CREATE PROCEDURE p() BEGIN "
            "SELECT CASE WHEN a = 1 THEN IF(b, 1, 2) ELSE IF(c, 3, 4) END FROM t; "
            "SELECT 2; END"
        ),
        (
            "CREATE PROCEDURE p(IN x INT) BEGIN "
            "CASE x WHEN 1 THEN SELECT CASE WHEN a THEN 1 ELSE 2 END; END CASE; "
            "SELECT 2; END"
        ),
        (
            "CREATE PROCEDURE p(IN x INT) BEGIN "
            "REPEAT SET x = x - 1; UNTIL end = 0 END REPEAT; SELECT 2; END"
        ),
        (
            "CREATE PROCEDURE p() BEGIN "
            "DECLARE EXIT HANDLER FOR SQLEXCEPTION BEGIN ROLLBACK; RESIGNAL; END; "
            "DECLARE CONTINUE HANDLER FOR NOT FOUND BEGIN SET done = 1; END; "
            "INSERT INTO log(end) VALUES (1); "
            "END"
        ),
        "CREATE DEFINER = root@host-1.local PROCEDURE p() BEGIN SELECT 1; SELECT 2; END",
    )
    for statement in cases:
        assert mysql_script_statements(f"{statement}; SELECT 3;") == (statement, "SELECT 3")
    assert mysql_script_statements("DROP PROCEDURE IF EXISTS p; SELECT 1;") == (
        "DROP PROCEDURE IF EXISTS p",
        "SELECT 1",
    )
    eof_proc = "CREATE PROCEDURE p() BEGIN SELECT 1; END"
    assert mysql_script_statements(eof_proc) == (eof_proc,)


@pytest.mark.parametrize(
    "script",
    [
        "DELIMITER\nSELECT 'secret_delim';",
        "DELIMITER   \r\nSELECT 'secret_delim';",
        "DELIMITER",
        "DELIMITER $$ secret_delim\nSELECT 1;",
        "DELIMITER a\tb\nSELECT 1;",
        "DELIMITER secret\\delim\nSELECT 1;",
        "DELIMITER \\\nSELECT 1;",
    ],
)
def test_invalid_delimiter_directive_fails_fast_without_engine_or_sql_echo(
    script: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden_engine(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("preflight must finish before creating an engine")

    monkeypatch.setattr(database_connection, "create_engine", forbidden_engine)
    path = tmp_path / "bad_delim.sql"
    path.write_text(script, encoding="utf-8")

    expected = "mysql SQL file contains an invalid DELIMITER directive"
    with pytest.raises(DatabaseOperationError, match=expected) as captured:
        execute_sql_file_from_dsn(MYSQL_DSN, None, path, timeout_seconds=10)
    assert "secret_delim" not in format_cli_error(captured.value)

    preview = CliRunner().invoke(
        cli, ["exec", "--dsn", MYSQL_DSN, "--file", str(path), "--dry-run"]
    )
    assert preview.exit_code != 0
    assert expected in preview.output
    assert "secret_delim" not in preview.output


def test_default_semicolon_protects_parens_and_mysql_compound_blocks() -> None:
    procedure = (
        "CREATE DEFINER=`root`@`localhost` PROCEDURE p(IN x INT)\n"
        "BEGIN\n"
        "    CREATE TABLE IF NOT EXISTS tmp (id INT);\n"
        "    DROP TABLE IF EXISTS old_tmp;\n"
        "    IF x > 0 THEN\n"
        "        SET x = IF /* c */ (x > 10, 2, 1);\n"
        "    END IF;\n"
        "    IF NOT x THEN\n"
        "        SET x = 1;\n"
        "    END IF;\n"
        "    CASE x WHEN 1 THEN SELECT 1; ELSE SELECT 2; END CASE;\n"
        "    lbl: BEGIN\n"
        "        LOOP LEAVE lbl; END LOOP lbl;\n"
        "    END lbl;\n"
        "    WHILE x < 3 DO SET x = x + 1; END WHILE;\n"
        "    REPEAT SET x = x - 1; UNTIL x = 0 END REPEAT;\n"
        "    SET end = 1;\n"
        "    SELECT t.end, 1 AS end FROM t;\n"
        "END"
    )
    empty_function = "CREATE OR REPLACE FUNCTION f() RETURNS INT DETERMINISTIC BEGIN END"
    trigger = (
        "CREATE TRIGGER tr AFTER INSERT ON t FOR EACH ROW "
        "BEGIN INSERT INTO log VALUES (NEW.id); END"
    )
    single_stmt_trigger = "CREATE TRIGGER tr_one BEFORE INSERT ON t FOR EACH ROW SET NEW.x = 1"
    event = (
        "CREATE EVENT ev ON SCHEDULE EVERY 1 HOUR DO "
        "BEGIN INSERT INTO log VALUES (1); INSERT INTO log VALUES (2); END"
    )
    paren_table = "CREATE TABLE t (id INT, event VARCHAR(10))"
    dangling_if = "CREATE PROCEDURE p_end() BEGIN IF"
    script = (
        f"{procedure};\n"
        f"{empty_function};\n"
        f"{trigger};\n"
        f"{single_stmt_trigger};\n"
        f"{event};\n"
        f"{paren_table};\n"
        "SELECT 1;);\n"
        f"{dangling_if}"
    )
    assert mysql_script_statements(script) == (
        procedure,
        empty_function,
        trigger,
        single_stmt_trigger,
        event,
        paren_table,
        "SELECT 1",
        ")",
        dangling_if,
    )


def test_strips_plain_transaction_control_keeps_savepoints_and_end() -> None:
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
    END;
    SELECT 'BEGIN';
    COMMIT;
    COMMIT WORK;
    COMMIT TRANSACTION;
    ROLLBACK;
    ROLLBACK WORK;
    ROLLBACK TRANSACTION;
    """
    assert mysql_script_statements(script) == (
        "SAVEPOINT sp1",
        "RELEASE sp1",
        "RELEASE SAVEPOINT sp1",
        "ROLLBACK TO sp1",
        "ROLLBACK TO SAVEPOINT sp1",
        "ROLLBACK WORK TO sp1",
        "ROLLBACK TRANSACTION TO SAVEPOINT sp1",
        "END",
        "SELECT 'BEGIN'",
    )
    assert mysql_script_statements("BEGIN;\nCOMMIT;") == ()


@pytest.mark.parametrize(
    "script",
    [
        "START TRANSACTION WITH CONSISTENT SNAPSHOT; SELECT 'secret_tx';",
        "START TRANSACTION READ ONLY; SELECT 'secret_tx';",
        "START TRANSACTION READ WRITE; SELECT 'secret_tx';",
        "COMMIT AND CHAIN; SELECT 'secret_tx';",
        "COMMIT RELEASE; SELECT 'secret_tx';",
        "ROLLBACK AND NO CHAIN; SELECT 'secret_tx';",
        "ROLLBACK RELEASE; SELECT 'secret_tx';",
        "BEGIN READ ONLY; SELECT 'secret_tx';",
        "DELIMITER $$\nSTART TRANSACTION WITH CONSISTENT SNAPSHOT$$",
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

    expected = "mysql SQL files do not support transaction control options"
    with pytest.raises(DatabaseOperationError, match=expected) as captured:
        execute_sql_file_from_dsn(MYSQL_DSN, None, path, timeout_seconds=10)
    assert "secret_tx" not in format_cli_error(captured.value)

    preview = CliRunner().invoke(
        cli, ["exec", "--dsn", MYSQL_DSN, "--file", str(path), "--dry-run"]
    )
    assert preview.exit_code != 0
    assert expected in preview.output
    assert "secret_tx" not in preview.output


@pytest.mark.parametrize(
    ("script", "expected_message"),
    [
        ("SELECT 'unterminated_secret", "unterminated quoted value"),
        (r"SELECT 'unterminated_secret\'", "unterminated quoted value"),
        ("SELECT 'unterminated_secret\\", "unterminated quoted value"),
        ('SELECT "unterminated_secret', "unterminated quoted value"),
        (r'SELECT "unterminated_secret\"', "unterminated quoted value"),
        ("SELECT `unterminated_secret", "unterminated quoted value"),
        ("SELECT 1; /* unterminated_secret", "unterminated comment"),
        ("SELECT 1; /*/ unterminated_secret", "unterminated comment"),
        ("/*!50000 SELECT 'unterminated_secret", "unterminated quoted value"),
        ("/*!50000 SELECT 1; unterminated_secret", "unterminated comment"),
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
        execute_sql_file_from_dsn(MYSQL_DSN, None, path, timeout_seconds=10)
    assert "mysql SQL file" in str(captured.value)
    assert "unterminated_secret" not in format_cli_error(captured.value)

    preview = CliRunner().invoke(
        cli, ["exec", "--dsn", MYSQL_DSN, "--file", str(path), "--dry-run"]
    )
    assert preview.exit_code != 0
    assert expected_message in preview.output
    assert "unterminated_secret" not in preview.output


def test_dry_run_matches_execution_statements_without_connecting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "mysql.sql"
    script = (
        "BEGIN;\n"
        "/*!40101 SET NAMES utf8mb4 */;\n"
        "DELIMITER $$\n"
        "CREATE PROCEDURE p() BEGIN SELECT 1; SELECT 2; END$$\n"
        "DELIMITER ;\n"
        "SELECT --1;\n"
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
    monkeypatch.setenv("DBTALK_MYSQL_PREVIEW", MYSQL_DSN)

    runner = CliRunner()
    for options in (["--dsn", MYSQL_DSN], ["--dsn-env", "DBTALK_MYSQL_PREVIEW"]):
        client_factory.reset_mock()
        preview = runner.invoke(cli, ["exec", *options, "--file", str(path), "--dry-run"])
        assert preview.exit_code == 0, preview.output
        client_factory.assert_not_called()
        assert "SQL dry-run completed (3 statements)" in preview.output
        assert "DELIMITER" not in preview.output

        execution = runner.invoke(cli, ["exec", *options, "--file", str(path)])
        assert execution.exit_code == 0, execution.output
        preview_sql = preview.output.split("SQL dry-run completed", 1)[0]
        assert mysql_script_statements(preview_sql) == executed[-1]

    expected = (
        "/*!40101 SET NAMES utf8mb4 */",
        "CREATE PROCEDURE p() BEGIN SELECT 1; SELECT 2; END",
        "SELECT --1",
    )
    assert executed == [expected, expected]
