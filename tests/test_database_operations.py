from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
from click.testing import CliRunner
from sqlalchemy.dialects.mysql import dialect as mysql_dialect
from sqlalchemy.dialects.postgresql import dialect as postgresql_dialect
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from dbtalk.cli import cli
from dbtalk.database.connection import (
    AsyncDatabaseClient,
    AsyncDatabaseSession,
    DatabaseClient,
    DatabaseSession,
    _engine_options,
    create_async_client,
    create_client,
)
from dbtalk.database.dsn import (
    dsn_from_environment,
    dsn_metadata,
    parse_dsn,
    password_from_environment,
    sqlite_dsn,
)
from dbtalk.database.models import (
    ColumnDefinition,
    DatabaseDriver,
    DatabaseOperationError,
    DatabaseTransferError,
    ExportOptions,
    ImportOptions,
    TableBlockHeader,
    TableSchema,
    TransferConnection,
)
from dbtalk.database.operations import (
    execute_from_environment,
    json_safe_value,
    parse_parameters,
    query_from_environment,
    read_sql_file,
    render_query,
    sql_script_statements,
)
from dbtalk.database.sqlalchemy_transfer import (
    _encoded_rows,
    _prepare_connection,
    _quote_identifier,
    _select_sql,
    _target_values,
    _verify_database,
)
from dbtalk.database.transfer import validate_connection
from tests.sqlite_helpers import MemoryDatabase


@pytest.fixture
def database(sqlite_database: Callable[[], MemoryDatabase]) -> MemoryDatabase:
    database = sqlite_database()
    with closing(database.connect()) as connection:
        connection.executescript(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, active BOOLEAN);"
            "INSERT INTO users VALUES (1, 'Ada', 1);"
        )
    return database


def create_database(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, active BOOLEAN)")
    connection.execute("INSERT INTO users VALUES (1, 'Ada', 1)")
    connection.commit()
    connection.close()


def test_dsn_parses_supported_sync_and_async_urls() -> None:
    assert parse_dsn("mssql+pymssql://user:secret@db.example/app").dialect == "mssql"
    with pytest.raises(DatabaseOperationError, match="mssql does not support an async client"):
        parse_dsn("mssql+pymssql://user:secret@db.example/app", async_mode=True)
    parsed = parse_dsn("mysql+pymysql://user:secret@db.example:3307/app")
    assert parsed.url.drivername == "mysql+pymysql"
    assert parsed.display == "mysql+pymysql://user:***@db.example:3307/app"
    assert parse_dsn(
        "mysql+asyncmy://user:secret@db.example/app", async_mode=True
    ).url.drivername == ("mysql+asyncmy")
    assert parse_dsn("postgresql+psycopg://user:secret@db.example/app").url.drivername == (
        "postgresql+psycopg"
    )
    assert parse_dsn("mysql+pymysql://user:secret@db.example/").database is None
    assert parse_dsn("mysql+asyncmy://user:secret@db.example/", async_mode=True).database is None
    assert parse_dsn("postgresql+psycopg://user:secret@db.example/").database is None
    assert (
        parse_dsn("postgresql+psycopg://user:secret@db.example/", async_mode=True).database is None
    )
    assert parse_dsn("sqlite:///data.db", async_mode=True).url.drivername == "sqlite+aiosqlite"


def test_mssql_transfer_accepts_explicit_connection() -> None:
    connection = TransferConnection("mssql", dsn="mssql+pymssql://user:secret@db.example/app")
    validate_connection(connection)


def test_dsn_rejects_invalid_or_unsupported_values() -> None:
    with pytest.raises(DatabaseOperationError, match="must not be empty"):
        parse_dsn("")
    with pytest.raises(DatabaseOperationError, match="unsupported database dialect"):
        parse_dsn("oracle+oracledb://user:pass@host/app")
    with pytest.raises(DatabaseOperationError, match="sqlite DSN"):
        parse_dsn("sqlite://")
    with pytest.raises(DatabaseOperationError, match="environment variable"):
        dsn_from_environment("DBTALK_DSN_MISSING")
    with pytest.raises(DatabaseOperationError, match="DSN is invalid"):
        parse_dsn("mysql+pymysql://user:pass@host:bad/app")


def test_dsn_requires_explicit_driver_and_validates_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parsed = parse_dsn("postgresql+psycopg://user:secret@db.example:5432/app")
    assert parsed.dialect == "postgresql"
    assert parsed.url.drivername == "postgresql+psycopg"
    assert dsn_metadata(parsed) == {
        "dialect": "postgresql",
        "host": "db.example",
        "port": 5432,
        "database": "app",
    }
    with pytest.raises(DatabaseOperationError, match="explicit driver"):
        parse_dsn("postgresql://user:secret@db.example/app")
    with pytest.raises(DatabaseOperationError, match="unsupported database dialect: postgres"):
        parse_dsn("postgres://user:secret@db.example/app")
    with pytest.raises(DatabaseOperationError, match="explicit driver"):
        parse_dsn("mysql://user:secret@db.example/app")
    with pytest.raises(DatabaseOperationError, match="unsupported sqlite driver"):
        parse_dsn("sqlite+foo:///tmp/app.db")
    with pytest.raises(DatabaseOperationError, match="between 1 and 65535"):
        parse_dsn("mysql+pymysql://user:pass@host:0/app")
    with pytest.raises(DatabaseOperationError, match="--dsn-env is required"):
        dsn_from_environment(None)
    monkeypatch.delenv("DBTALK_DSN_MISSING", raising=False)


def test_dsn_from_environment_reads_current_dotenv_for_dbtalk_dsn_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text(
        "DBTALK_DSN_APP=sqlite:///:memory:\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DBTALK_DSN_APP", raising=False)

    assert dsn_from_environment("DBTALK_DSN_APP").url.drivername == "sqlite"


def test_dsn_from_environment_ignores_dotenv_variants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env.local").write_text(
        "DBTALK_DSN_APP=sqlite:///:memory:\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DBTALK_DSN_APP", raising=False)

    with pytest.raises(DatabaseOperationError, match="environment variable is not set"):
        dsn_from_environment("DBTALK_DSN_APP")


def test_dsn_from_environment_prefers_process_value_over_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text(
        "DBTALK_DSN_APP=postgresql+psycopg://user:secret@dotenv.example/app\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DBTALK_DSN_APP", "sqlite:///:memory:")

    assert dsn_from_environment("DBTALK_DSN_APP").dialect == "sqlite"


def test_dsn_from_environment_does_not_fallback_for_empty_or_non_dsn_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text(
        "DBTALK_DSN_APP=sqlite:///:memory:\nAPP_DSN=sqlite:///:memory:\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DBTALK_DSN_APP", "")
    monkeypatch.delenv("APP_DSN", raising=False)

    with pytest.raises(DatabaseOperationError, match="environment variable is not set"):
        dsn_from_environment("DBTALK_DSN_APP")
    with pytest.raises(DatabaseOperationError, match="environment variable is not set"):
        dsn_from_environment("APP_DSN")


def test_password_from_environment_reads_current_dotenv_for_dbtalk_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text(
        "DBTALK_MYSQL_ROOT_PASSWORD=from-dotenv\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DBTALK_MYSQL_ROOT_PASSWORD", raising=False)

    assert password_from_environment("DBTALK_MYSQL_ROOT_PASSWORD") == "from-dotenv"


def test_password_from_environment_ignores_dotenv_variants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env.local").write_text(
        "DBTALK_MYSQL_ROOT_PASSWORD=from-local\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DBTALK_MYSQL_ROOT_PASSWORD", raising=False)

    with pytest.raises(DatabaseOperationError, match="password environment"):
        password_from_environment("DBTALK_MYSQL_ROOT_PASSWORD")


def test_password_from_environment_prefers_process_value_over_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text(
        "DBTALK_MYSQL_ROOT_PASSWORD=from-dotenv\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DBTALK_MYSQL_ROOT_PASSWORD", "from-process")

    assert password_from_environment("DBTALK_MYSQL_ROOT_PASSWORD") == "from-process"


def test_password_from_environment_does_not_fallback_for_empty_or_non_dbtalk_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text(
        "DBTALK_MYSQL_ROOT_PASSWORD=from-dotenv\nAPP_PASSWORD=from-dotenv\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DBTALK_MYSQL_ROOT_PASSWORD", "")
    monkeypatch.delenv("APP_PASSWORD", raising=False)

    with pytest.raises(DatabaseOperationError, match="password environment"):
        password_from_environment("DBTALK_MYSQL_ROOT_PASSWORD")
    with pytest.raises(DatabaseOperationError, match="password environment"):
        password_from_environment("APP_PASSWORD")


def test_database_clients_accept_urls_and_reject_wrong_async_mode() -> None:
    with create_client(make_url("sqlite:///:memory:")) as client:
        assert client.dialect == "sqlite"

    async_parsed = parse_dsn("sqlite:///:memory:", async_mode=True)
    with pytest.raises(DatabaseOperationError, match="async DSN"):
        DatabaseClient(async_parsed)
    sync_parsed = parse_dsn("sqlite:///:memory:")
    with pytest.raises(DatabaseOperationError, match="requires an async DSN"):
        AsyncDatabaseClient(sync_parsed)


def test_database_session_maps_sqlalchemy_errors() -> None:
    class FailingConnection:
        def execute(self, *_: object, **__: object) -> Any:
            raise SQLAlchemyError("secret database details")

        def exec_driver_sql(self, *_: object, **__: object) -> Any:
            raise SQLAlchemyError("secret database details")

    session = DatabaseSession(cast(Any, FailingConnection()))
    with pytest.raises(DatabaseOperationError, match="database query failed"):
        session.query("SELECT 1")
    with pytest.raises(DatabaseOperationError, match="database execution failed"):
        session.execute("UPDATE users SET name = :name", {"name": "secret"})


@pytest.mark.asyncio
async def test_async_session_maps_sqlalchemy_errors_and_context_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailingConnection:
        async def execute(self, *_: object, **__: object) -> Any:
            raise SQLAlchemyError("secret database details")

        async def exec_driver_sql(self, *_: object, **__: object) -> Any:
            raise SQLAlchemyError("secret database details")

    session = AsyncDatabaseSession(cast(Any, FailingConnection()))
    with pytest.raises(DatabaseOperationError, match="database query failed"):
        await session.query("SELECT 1")
    with pytest.raises(DatabaseOperationError, match="database execution failed"):
        await session.execute("UPDATE users SET name = :name", {"name": "secret"})

    client = create_async_client(make_url("sqlite:///:memory:"))
    try:

        def raise_connection_error(_: Any) -> Any:
            raise SQLAlchemyError("secret")

        monkeypatch.setattr(type(client._engine), "connect", raise_connection_error)
        with pytest.raises(DatabaseOperationError, match="database connection failed"):
            async with client.connect():
                pass
    finally:
        await client.close()


def test_sync_client_context_manager_maps_engine_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    client = DatabaseClient("sqlite:///:memory:")
    try:
        monkeypatch.setattr(
            client._engine,
            "connect",
            lambda: (_ for _ in ()).throw(SQLAlchemyError("secret")),
        )
        with (
            pytest.raises(DatabaseOperationError, match="database connection failed"),
            client.connect(),
        ):
            pass
        monkeypatch.setattr(
            client._engine,
            "begin",
            lambda: (_ for _ in ()).throw(SQLAlchemyError("secret")),
        )
        with (
            pytest.raises(DatabaseOperationError, match="database transaction failed"),
            client.transaction(),
        ):
            pass
    finally:
        client.close()


def test_sync_client_query_exec_and_transaction_rollback(database: MemoryDatabase) -> None:
    client = DatabaseClient(database.dsn)
    try:
        literal_json = '{"optional":null}'
        assert client.query(f"SELECT '{literal_json}' AS payload").rows == ((literal_json,),)
        assert (
            client.execute(f"UPDATE users SET name = '{literal_json}' WHERE id = 1").row_count == 1
        )
        result = client.query("SELECT id, name FROM users WHERE id = :id", {"id": 1})
        assert result.columns == ("id", "name")
        assert result.rows == ((1, literal_json),)
        assert (
            client.execute(
                "UPDATE users SET name = :name WHERE id = :id", {"name": "Grace", "id": 1}
            ).row_count
            == 1
        )
        with pytest.raises(RuntimeError), client.transaction() as transaction:
            transaction.execute("UPDATE users SET name = :name", {"name": "bad"})
            raise RuntimeError("rollback")
        assert client.query("SELECT name FROM users").rows == (("Grace",),)
        with pytest.raises(DatabaseOperationError, match="query failed"):
            client.query("SELECT missing FROM users")
    finally:
        client.close()


@pytest.mark.asyncio
async def test_async_client_query_exec_and_transaction(database: MemoryDatabase) -> None:
    client = AsyncDatabaseClient(database.dsn)
    try:
        literal_json = '{"optional":null}'
        assert (await client.query(f"SELECT '{literal_json}' AS payload")).rows == (
            (literal_json,),
        )
        assert (
            await client.execute(f"UPDATE users SET name = '{literal_json}' WHERE id = 1")
        ).row_count == 1
        assert (await client.query("SELECT name FROM users")).rows == ((literal_json,),)
        assert (
            await client.execute(
                "UPDATE users SET active = :active WHERE id = :id",
                {"active": 0, "id": 1},
            )
        ).row_count == 1
        with pytest.raises(DatabaseOperationError, match="query failed"):
            await client.query("SELECT missing FROM users")
    finally:
        await client.close()


def test_query_rendering_and_parameter_parsing() -> None:
    with DatabaseClient("sqlite:///:memory:") as client:
        result = client.query("SELECT 1 AS id, NULL AS value")
    assert "NULL" in render_query(result, "table")
    payload = json.loads(render_query(result, "json"))
    assert payload == {
        "columns": ["id", "value"],
        "rows": [{"id": 1, "value": None}],
        "row_count": 1,
    }
    assert parse_parameters(("id=1", 'name="Ada"', "active=true")) == {
        "id": 1,
        "name": "Ada",
        "active": True,
    }
    with pytest.raises(DatabaseOperationError, match="valid JSON"):
        parse_parameters(("name=Ada",))
    with pytest.raises(DatabaseOperationError, match="NAME=JSON_VALUE"):
        parse_parameters(("invalid",))
    with pytest.raises(DatabaseOperationError, match="duplicate"):
        parse_parameters(("id=1", "id=2"))
    with pytest.raises(DatabaseOperationError, match="table or json"):
        render_query(result, "csv")


def test_json_safe_value_encodes_database_values() -> None:
    assert json_safe_value(None) is None
    assert json_safe_value(Decimal("1.20")) == "1.20"
    assert json_safe_value(date(2026, 8, 20)) == "2026-08-20"
    assert json_safe_value(datetime(2026, 8, 20, 8, 0)) == "2026-08-20T08:00:00"
    assert json_safe_value(time(8, 0)) == "08:00:00"
    assert json_safe_value(b"\x00\xff") == {
        "type": "base64",
        "value": base64.b64encode(b"\x00\xff").decode("ascii"),
    }
    assert json_safe_value({"nested": [Decimal("2")]}) == {"nested": ["2"]}
    assert json_safe_value(object())


def test_canonical_dsn_transfer_validation_and_environment(tmp_path: Path) -> None:
    path = tmp_path / "database.db"
    create_database(path)
    dsn = sqlite_dsn(path)
    assert dsn.startswith("sqlite:///")
    assert parse_dsn(dsn).database is not None
    with pytest.raises(DatabaseOperationError, match="does not exist"):
        sqlite_dsn(tmp_path / "missing.db")
    directory = tmp_path / "directory"
    directory.mkdir()
    with pytest.raises(DatabaseOperationError, match="directory"):
        sqlite_dsn(directory)
    with pytest.raises(DatabaseTransferError, match="exactly one"):
        validate_connection(TransferConnection("postgresql"))
    with pytest.raises(DatabaseTransferError, match="does not match"):
        validate_connection(TransferConnection("sqlite", dsn="postgresql+psycopg://u:p@h/db"))
    database_free_connections: tuple[tuple[DatabaseDriver, str], ...] = (
        ("mysql", "mysql+pymysql://u:p@h/"),
        ("postgresql", "postgresql+psycopg://u:p@h/"),
    )
    for driver, database_free_dsn in database_free_connections:
        with pytest.raises(DatabaseTransferError, match="transfer requires a database name"):
            validate_connection(TransferConnection(driver, dsn=database_free_dsn))
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setenv("DBTALK_DSN_CANONICAL", dsn)
        assert dsn_from_environment("DBTALK_DSN_CANONICAL").dialect == "sqlite"
        assert query_from_environment(
            "DBTALK_DSN_CANONICAL",
            "SELECT 1",
            timeout_seconds=30,
        ).rows == ((1,),)
        assert (
            execute_from_environment(
                "DBTALK_DSN_CANONICAL",
                "CREATE TABLE another (id INTEGER)",
                timeout_seconds=30,
            ).row_count
            == 0
        )
    finally:
        monkeypatch.undo()


def test_sqlalchemy_transfer_covers_dialect_boundaries() -> None:
    class DriverConnection:
        def __init__(self, dialect: Any) -> None:
            self.dialect = dialect
            self.statements: list[str] = []

        def exec_driver_sql(self, statement: str) -> None:
            self.statements.append(statement)

    mysql_connection = DriverConnection(mysql_dialect())
    _prepare_connection(
        cast(Any, mysql_connection),
        parse_dsn("mysql+pymysql://user:pass@host/app"),
        read_only=True,
    )
    assert mysql_connection.statements == [
        "SET TRANSACTION READ ONLY",
        "START TRANSACTION WITH CONSISTENT SNAPSHOT",
    ]

    postgresql_dialect_factory: Any = postgresql_dialect
    postgres_connection = DriverConnection(postgresql_dialect_factory())
    schema = TableSchema(
        "order details",
        (ColumnDefinition("order id", "INTEGER"),),
        ("order id",),
        (),
    )
    assert _select_sql(cast(Any, postgres_connection), schema) == (
        'SELECT "order id" FROM "order details"'
    )
    assert _quote_identifier(cast(Any, postgres_connection), "order id") == '"order id"'
    with pytest.raises(DatabaseTransferError, match="identifier is invalid"):
        _quote_identifier(cast(Any, postgres_connection), "bad\x00name")

    header = TableBlockHeader("orders", (ColumnDefinition("id", "INTEGER"),), ("id",))
    options = ImportOptions(
        connection=TransferConnection("postgresql", dsn="postgresql+psycopg://user:pass@host/app"),
        input=Path("transfer.jsonl"),
        mode="insert",
        timezone=UTC,
    )
    assert _target_values(
        (1,),
        header,
        TableSchema("orders", header.columns, ("id",), ()),
        options,
        parse_dsn("postgresql+psycopg://user:pass@host/app"),
    ) == (1,)
    boolean_header = TableBlockHeader(
        "projects", (ColumnDefinition("is_active", "TINYINT(1)"),), ("is_active",)
    )
    assert _target_values(
        (1,),
        boolean_header,
        TableSchema("projects", (ColumnDefinition("is_active", "BOOLEAN"),), ("is_active",), ()),
        options,
        parse_dsn("postgresql+psycopg://user:pass@host/app"),
    ) == (True,)
    _verify_database(
        cast(Any, postgres_connection),
        parse_dsn("postgresql+psycopg://user:pass@host/app"),
    )

    class BatchResult:
        def __init__(self) -> None:
            self.batches: list[list[tuple[object, ...]]] = [
                [(timedelta(hours=1, minutes=2, seconds=3, microseconds=400000),)],
                [],
            ]

        def fetchmany(self, _: int) -> list[tuple[object, ...]]:
            return self.batches.pop(0)

    encoded = list(
        _encoded_rows(
            BatchResult(),
            TableSchema("events", (ColumnDefinition("duration", "TIME"),), (), ()),
            ExportOptions(
                connection=TransferConnection("mysql", dsn="mysql+pymysql://user:pass@host/app"),
                output=Path("transfer.jsonl"),
                timezone=UTC,
            ),
            parse_dsn("mysql+pymysql://user:pass@host/app"),
        )
    )
    assert encoded == [("01:02:03.4",)]


def test_sql_script_statements_skips_comments_and_transaction_control() -> None:
    statements = sql_script_statements(
        """
        /* header */
        START TRANSACTION;
        -- cleanup
        DELETE FROM users WHERE id = 1;
        INSERT INTO users (id, name) VALUES (1, '{"optional":true,"note":"a;b"}');
        COMMIT;
        """
    )
    assert len(statements) == 2
    assert statements[0].endswith("DELETE FROM users WHERE id = 1")
    assert "optional" in statements[1]
    assert "a;b" in statements[1]


def test_sql_script_statements_keeps_procedure_body_and_dollar_quotes() -> None:
    statements = sql_script_statements(
        """
        CREATE FUNCTION add_one(i integer) RETURNS integer AS $$
        BEGIN
            RETURN i + 1;
        END;
        $$ LANGUAGE plpgsql;
        SELECT add_one(1);
        """
    )
    assert len(statements) == 2
    assert statements[0].startswith("CREATE FUNCTION add_one")
    assert "RETURN i + 1;" in statements[0]
    assert statements[1] == "SELECT add_one(1)"


def test_generic_sql_script_statements_uses_standard_sql_rules(tmp_path: Path) -> None:
    script = (
        "\ufeff"
        "/* outer /* inner ; 'unterminated */ still ; comment */\r\n"
        "BEGIN;\r\n"
        "BEGIN WORK;\r\n"
        "BEGIN TRANSACTION;\r\n"
        "START TRANSACTION;\r\n"
        "START TRANSACTION WORK;\r\n"
        r"UPDATE t SET c = '$\alpha\'' + b; c';"
        "\r\n"
        'SELECT "a;b""c", "d\\", `e;f``g`, `h\\`, $tag$ x; y $tag$ FROM t;\r\n'
        "CREATE RULE r AS ON INSERT TO t DO ALSO (INSERT INTO a VALUES (1); "
        "INSERT INTO b VALUES (2));\r\n"
        "SAVEPOINT sp1;\r\n"
        "RELEASE SAVEPOINT sp1;\r\n"
        "ROLLBACK TO SAVEPOINT sp1;\r\n"
        "END;\r\n"
        "COMMIT WORK;\r\n"
        "ROLLBACK TRANSACTION;\r\n"
        "-- trailing comment without newline"
    )
    assert sql_script_statements(script) == (
        r"UPDATE t SET c = '$\alpha\'' + b; c'",
        'SELECT "a;b""c", "d\\", `e;f``g`, `h\\`, $tag$ x; y $tag$ FROM t',
        "CREATE RULE r AS ON INSERT TO t DO ALSO (INSERT INTO a VALUES (1); "
        "INSERT INTO b VALUES (2))",
        "SAVEPOINT sp1",
        "RELEASE SAVEPOINT sp1",
        "ROLLBACK TO SAVEPOINT sp1",
        "END",
    )

    preview_file = tmp_path / "generic_preview.sql"
    preview_file.write_text(script, encoding="utf-8")
    preview = CliRunner().invoke(cli, ["exec", "--file", str(preview_file), "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert "SQL dry-run completed (7 statements)" in preview.output


@pytest.mark.parametrize(
    ("script", "expected_message"),
    [
        ("SELECT 'unterminated_secret", "SQL file contains an unterminated quoted value"),
        (r"SELECT 'a\'b;c'; SELECT 2;", "SQL file contains an unterminated quoted value"),
        ('SELECT "unterminated_secret', "SQL file contains an unterminated quoted value"),
        ("SELECT `unterminated_secret", "SQL file contains an unterminated quoted value"),
        ("SELECT $$unterminated_secret", "SQL file contains an unterminated dollar-quoted value"),
        ("/* outer /* inner */ unterminated_secret", "SQL file contains an unterminated comment"),
        (
            "BEGIN READ ONLY; SELECT 'unterminated_secret';",
            "SQL files do not support transaction control options in single-transaction execution",
        ),
        (
            "COMMIT AND CHAIN; SELECT 'unterminated_secret';",
            "SQL files do not support transaction control options in single-transaction execution",
        ),
    ],
)
def test_generic_sql_script_preflight_errors_are_natural_and_sanitized(
    script: str,
    expected_message: str,
    tmp_path: Path,
) -> None:
    with pytest.raises(DatabaseOperationError) as captured:
        sql_script_statements(script)
    message = str(captured.value)
    assert message == expected_message
    assert not message.startswith(" ")
    assert "unterminated_secret" not in message

    path = tmp_path / "generic_error.sql"
    path.write_text(script, encoding="utf-8")
    preview = CliRunner().invoke(cli, ["exec", "--file", str(path), "--dry-run"])
    assert preview.exit_code != 0
    assert expected_message in preview.output
    assert "unterminated_secret" not in preview.output


def test_read_sql_file_rejects_missing_empty_and_directory(tmp_path: Path) -> None:
    missing = tmp_path / "missing.sql"
    with pytest.raises(DatabaseOperationError, match="SQL file does not exist"):
        read_sql_file(missing)
    empty = tmp_path / "empty.sql"
    empty.write_text(" \n", encoding="utf-8")
    with pytest.raises(DatabaseOperationError, match="SQL file is empty"):
        read_sql_file(empty)
    with pytest.raises(DatabaseOperationError, match="SQL file path is a directory"):
        read_sql_file(tmp_path)


def test_exec_file_runs_literal_script_in_one_transaction(
    tmp_path: Path, database: MemoryDatabase
) -> None:
    dsn = database.dsn
    runner = CliRunner()
    script = tmp_path / "update.sql"
    script.write_text(
        """
        START TRANSACTION;
        UPDATE users SET name = '{"optional":true}' WHERE id = 1;
        COMMIT;
        """,
        encoding="utf-8",
    )

    result = runner.invoke(cli, ["exec", "--dsn", dsn, "--file", str(script)])
    assert result.exit_code == 0, result.output
    assert "1 rows affected" in result.output

    query = runner.invoke(
        cli,
        ["query", "--dsn", dsn, "--sql", "SELECT name FROM users WHERE id = 1", "--format", "json"],
    )
    assert query.exit_code == 0, query.output
    assert json.loads(query.stdout)["rows"] == [{"name": '{"optional":true}'}]


@pytest.mark.parametrize(
    "dsn",
    ["mysql+pymysql://example.invalid/app", "postgresql+psycopg://example.invalid/app"],
)
def test_file_dry_run_keeps_existing_statement_preview(
    dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "preview.sql"
    path.write_text("BEGIN;\nSELECT 1;\nSELECT 2;\nCOMMIT;", encoding="utf-8")
    monkeypatch.setattr(
        "dbtalk.database.operations.DatabaseClient",
        lambda *args, **kwargs: pytest.fail("dry-run must not connect"),
    )
    result = CliRunner().invoke(cli, ["exec", "--dsn", dsn, "--file", str(path), "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "SQL dry-run completed (2 statements)" in result.output
    assert "BEGIN" not in result.output and "COMMIT" not in result.output


def test_sql_dry_run_does_not_resolve_dsn_or_parameters() -> None:
    result = CliRunner().invoke(
        cli,
        ["exec", "--dsn", "invalid", "--sql", "SELECT :value", "--param", "invalid", "--dry-run"],
    )
    assert result.exit_code == 0, result.output
    assert "SELECT :value;" in result.output


def test_exec_dry_run_prints_sql_without_executing(
    tmp_path: Path, database: MemoryDatabase
) -> None:
    dsn = database.dsn
    runner = CliRunner()
    script = tmp_path / "update.sql"
    script.write_text(
        "UPDATE users SET name = 'Grace' WHERE id = 1;\n"
        "UPDATE users SET active = 0 WHERE id = 1;\n",
        encoding="utf-8",
    )

    file_preview = runner.invoke(cli, ["exec", "--dsn", dsn, "--file", str(script), "--dry-run"])
    assert file_preview.exit_code == 0, file_preview.output
    assert "UPDATE users SET name = 'Grace' WHERE id = 1;" in file_preview.output
    assert "UPDATE users SET active = 0 WHERE id = 1;" in file_preview.output
    assert "SQL dry-run completed (2 statements)" in file_preview.output
    assert "rows affected" not in file_preview.output

    sql_preview = runner.invoke(
        cli,
        [
            "exec",
            "--dsn",
            dsn,
            "--sql",
            "UPDATE users SET name = 'Grace' WHERE id = 1",
            "--dry-run",
        ],
    )
    assert sql_preview.exit_code == 0, sql_preview.output
    assert "UPDATE users SET name = 'Grace' WHERE id = 1;" in sql_preview.output
    assert "SQL dry-run completed (1 statements)" in sql_preview.output

    query = runner.invoke(
        cli,
        [
            "query",
            "--dsn",
            dsn,
            "--sql",
            "SELECT name, active FROM users WHERE id = 1",
            "--format",
            "json",
        ],
    )
    assert query.exit_code == 0, query.output
    assert json.loads(query.stdout)["rows"] == [{"name": "Ada", "active": 1}]


def test_exec_file_rolls_back_when_a_later_statement_fails(
    tmp_path: Path, database: MemoryDatabase
) -> None:
    dsn = database.dsn
    script = tmp_path / "bad.sql"
    script.write_text(
        "UPDATE users SET name = 'Grace' WHERE id = 1;\nUPDATE missing SET name = 1;\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(cli, ["exec", "--dsn", dsn, "--file", str(script)])
    assert result.exit_code != 0
    assert "database execution failed" in result.output

    query = CliRunner().invoke(
        cli,
        ["query", "--dsn", dsn, "--sql", "SELECT name FROM users WHERE id = 1", "--format", "json"],
    )
    assert query.exit_code == 0, query.output
    assert json.loads(query.stdout)["rows"] == [{"name": "Ada"}]


def test_exec_requires_sql_or_file_exclusively(tmp_path: Path, database: MemoryDatabase) -> None:
    dsn = database.dsn
    runner = CliRunner()
    script = tmp_path / "ok.sql"
    script.write_text("UPDATE users SET name = 'Grace' WHERE id = 1;", encoding="utf-8")

    neither = runner.invoke(cli, ["exec", "--dsn", dsn])
    assert neither.exit_code != 0
    assert "provide exactly one of --sql or --file" in neither.output

    both = runner.invoke(
        cli,
        ["exec", "--dsn", dsn, "--sql", "SELECT 1", "--file", str(script)],
    )
    assert both.exit_code != 0
    assert "provide exactly one of --sql or --file" in both.output

    with_param = runner.invoke(
        cli,
        ["exec", "--dsn", dsn, "--file", str(script), "--param", "id=1"],
    )
    assert with_param.exit_code != 0
    assert "--param cannot be used with --file" in with_param.output

    comments_only = tmp_path / "comments.sql"
    comments_only.write_text("-- only a comment\n", encoding="utf-8")
    no_statements = runner.invoke(cli, ["exec", "--dsn", dsn, "--file", str(comments_only)])
    assert no_statements.exit_code != 0
    assert "SQL file contains no executable statements" in no_statements.output


def test_cli_without_parameters_executes_sql_literally(database: MemoryDatabase) -> None:
    dsn = database.dsn
    runner = CliRunner()
    literal_json = '{"optional":null}'

    query = runner.invoke(
        cli,
        [
            "query",
            "--dsn",
            dsn,
            "--sql",
            f"SELECT '{literal_json}' AS payload",
            "--format",
            "json",
        ],
    )
    assert query.exit_code == 0, query.output
    assert json.loads(query.stdout)["rows"] == [{"payload": literal_json}]

    execution = runner.invoke(
        cli,
        [
            "exec",
            "--dsn",
            dsn,
            "--sql",
            f"UPDATE users SET name = '{literal_json}' WHERE id = 1",
        ],
    )
    assert execution.exit_code == 0, execution.output
    assert "1 rows affected" in execution.output


def test_query_and_exec_cli_use_dsn_environment(
    monkeypatch: pytest.MonkeyPatch, database: MemoryDatabase
) -> None:
    monkeypatch.setenv("DBTALK_DSN_QUERY", database.dsn)
    runner = CliRunner()

    query = runner.invoke(
        cli,
        [
            "query",
            "--dsn-env",
            "DBTALK_DSN_QUERY",
            "--sql",
            "SELECT name FROM users WHERE id = :id",
            "--param",
            "id=1",
            "--format",
            "json",
        ],
    )
    assert query.exit_code == 0, query.output
    assert json.loads(query.stdout)["rows"] == [{"name": "Ada"}]

    direct_query = runner.invoke(
        cli,
        [
            "query",
            "--dsn",
            database.dsn,
            "--sql",
            "SELECT name FROM users WHERE id = :id",
            "--param",
            "id=1",
        ],
    )
    assert direct_query.exit_code == 0, direct_query.output
    assert "Ada" in direct_query.output

    execution = runner.invoke(
        cli,
        [
            "exec",
            "--dsn-env",
            "DBTALK_DSN_QUERY",
            "--sql",
            "UPDATE users SET name = :name WHERE id = :id",
            "--param",
            'name="Grace"',
            "--param",
            "id=1",
        ],
    )
    assert execution.exit_code == 0, execution.output
    assert "1 rows affected" in execution.output


def test_query_and_exec_cli_session_modes_and_timeouts(database: MemoryDatabase) -> None:
    dsn = database.dsn
    runner = CliRunner()

    execution = runner.invoke(
        cli,
        [
            "exec",
            "--dsn",
            dsn,
            "--timeout",
            "1",
            "--sql",
            "UPDATE users SET name = 'Grace' WHERE id = 1",
        ],
    )
    assert execution.exit_code == 0, execution.output
    assert "1 rows affected" in execution.output

    readable_exec = runner.invoke(
        cli,
        [
            "exec",
            "--dsn",
            dsn,
            "--sql",
            "SELECT name FROM users WHERE id = 1",
        ],
    )
    assert readable_exec.exit_code == 0, readable_exec.output

    query_write = runner.invoke(
        cli,
        [
            "query",
            "--dsn",
            dsn,
            "--timeout",
            "1",
            "--sql",
            "UPDATE users SET name = 'Ada' WHERE id = 1",
        ],
    )
    assert query_write.exit_code != 0
    assert "database query failed" in query_write.output
    assert "attempt to write a readonly database" in query_write.output

    verbose_query = runner.invoke(
        cli,
        [
            "-v",
            "query",
            "--dsn",
            dsn,
            "--sql",
            "UPDATE users SET name = 'Ada' WHERE id = 1",
        ],
    )
    assert verbose_query.exit_code != 0
    assert "database query failed" in verbose_query.output
    assert "sqlalchemy.exc.OperationalError" in verbose_query.output

    invalid_timeout = runner.invoke(
        cli,
        [
            "query",
            "--dsn",
            dsn,
            "--timeout",
            "0",
            "--sql",
            "SELECT 1",
        ],
    )
    assert invalid_timeout.exit_code != 0
    assert "x>=1" in invalid_timeout.output


def test_exec_shows_sanitized_exception_details(database: MemoryDatabase) -> None:
    dsn = database.dsn
    runner = CliRunner()
    sql = "UPDATE missing SET name = :name WHERE id = :id"

    default = runner.invoke(
        cli,
        ["exec", "--dsn", dsn, "--sql", sql, "--param", 'name="secret"', "--param", "id=1"],
    )
    assert default.exit_code != 0
    assert "database execution failed" in default.output
    assert "sqlalchemy.exc.OperationalError" in default.output
    assert "secret" not in default.output
    assert "[parameters:]" not in default.output

    verbose = runner.invoke(
        cli,
        [
            "-v",
            "exec",
            "--dsn",
            dsn,
            "--sql",
            sql,
            "--param",
            'name="secret"',
            "--param",
            "id=1",
        ],
    )
    assert verbose.exit_code != 0
    assert "database execution failed" in verbose.output
    assert "sqlalchemy.exc.OperationalError" in verbose.output
    assert "secret" not in verbose.output
    assert "[parameters:]" not in verbose.output
    assert "[SQL:" not in verbose.output


def test_exec_file_reports_constraint_failure_and_rolls_back(
    database: MemoryDatabase, tmp_path: Path
) -> None:
    with closing(database.connect()) as connection:
        connection.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
        connection.execute("INSERT INTO items VALUES (1)")
        connection.commit()
    script = tmp_path / "duplicate.sql"
    script.write_text(
        "INSERT INTO items VALUES (2); INSERT INTO items VALUES (1);", encoding="utf-8"
    )

    result = CliRunner().invoke(cli, ["exec", "--dsn", database.dsn, "--file", str(script)])

    assert result.exit_code != 0
    assert result.stdout == ""
    assert "sqlalchemy.exc.IntegrityError" in result.stderr
    assert "UNIQUE constraint failed: items.id" in result.stderr
    assert "[SQL:" not in result.stderr
    assert "[parameters:" not in result.stderr
    with closing(database.connect()) as connection:
        assert connection.execute("SELECT id FROM items").fetchall() == [(1,)]


def test_sqlite_statement_timeout_interrupts_query_and_cleans_up(database: MemoryDatabase) -> None:
    slow_query = (
        "WITH RECURSIVE sequence(value) AS (VALUES(1) UNION ALL "
        "SELECT value + 1 FROM sequence WHERE value < 100000000) "
        "SELECT sum(value) FROM sequence"
    )
    with DatabaseClient(database.dsn, timeout_seconds=0.01) as client:
        with pytest.raises(DatabaseOperationError, match="query timed out"):
            client.query(slow_query)
        assert client.query("SELECT name FROM users WHERE id = 1").rows == (("Ada",),)


def test_engine_options_keep_statement_and_connection_timeouts_separate() -> None:
    mysql = parse_dsn("mysql+pymysql://user:password@host:3306/app")
    postgres = parse_dsn("postgresql+psycopg://user:password@host:5432/app")
    mssql = parse_dsn("mssql+pymssql://user:password@host:1433/app")

    assert _engine_options(mysql, 30, 7) == {
        "connect_args": {"read_timeout": 30, "write_timeout": 30, "connect_timeout": 7}
    }
    assert _engine_options(postgres, 30, 7) == {"connect_args": {"connect_timeout": 7}}
    assert _engine_options(mssql, 30, 7) == {"connect_args": {"timeout": 30, "login_timeout": 7}}


def test_async_client_does_not_block_event_loop(database: MemoryDatabase) -> None:

    async def run() -> tuple[tuple[object, ...], tuple[object, ...]]:
        client = AsyncDatabaseClient(database.dsn)
        try:
            first = (await client.query("SELECT id FROM users")).rows
            await asyncio.sleep(0)
            second = (await client.query("SELECT active FROM users")).rows
            return first, second
        finally:
            await client.close()

    assert asyncio.run(run()) == (((1,),), ((1,),))


def test_sync_and_async_sessions_pass_no_parameters_option_for_literal_sql() -> None:
    class FakeResult:
        rowcount = 1
        cursor = None

        def keys(self) -> list[str]:
            return ["value"]

        def fetchall(self) -> list[tuple[object, ...]]:
            return [("50%",)]

    class FakeDialect:
        name = "postgresql"

    class RecordingSyncConnection:
        dialect = FakeDialect()

        def __init__(self) -> None:
            self.driver_calls: list[tuple[str, dict[str, object] | None]] = []
            self.bound_calls: list[tuple[str, dict[str, object]]] = []

        def exec_driver_sql(
            self,
            statement: str,
            parameters: object = None,
            execution_options: dict[str, object] | None = None,
        ) -> FakeResult:
            assert parameters is None
            self.driver_calls.append((statement, execution_options))
            return FakeResult()

        def execute(self, statement: object, parameters: dict[str, object]) -> FakeResult:
            self.bound_calls.append((str(statement), parameters))
            return FakeResult()

    class RecordingAsyncConnection:
        def __init__(self) -> None:
            self.driver_calls: list[tuple[str, dict[str, object] | None]] = []
            self.bound_calls: list[tuple[str, dict[str, object]]] = []

        async def exec_driver_sql(
            self,
            statement: str,
            parameters: object = None,
            execution_options: dict[str, object] | None = None,
        ) -> FakeResult:
            assert parameters is None
            self.driver_calls.append((statement, execution_options))
            return FakeResult()

        async def execute(self, statement: object, parameters: dict[str, object]) -> FakeResult:
            self.bound_calls.append((str(statement), parameters))
            return FakeResult()

    sync_connection = RecordingSyncConnection()
    sync_session = DatabaseSession(cast(Any, sync_connection))
    assert sync_session.query("SELECT '50%'").rows == (("50%",),)
    assert sync_session.query("SELECT '100%%'", {}).rows == (("50%",),)
    assert sync_session.execute("UPDATE t SET c = '50%'").row_count == 1
    assert sync_session.execute("UPDATE t SET c = '100%%'", {}).row_count == 1
    assert sync_session.execute_literal("UPDATE t SET c = '%s %(x)s'").row_count == 1
    assert sync_session.query("SELECT :x", {"x": "50%"}).rows == (("50%",),)
    assert sync_session.execute("UPDATE t SET c = :x", {"x": "50%"}).row_count == 1

    assert sync_connection.driver_calls == [
        ("SELECT '50%'", {"no_parameters": True}),
        ("SELECT '100%%'", {"no_parameters": True}),
        ("UPDATE t SET c = '50%'", {"no_parameters": True}),
        ("UPDATE t SET c = '100%%'", {"no_parameters": True}),
        ("UPDATE t SET c = '%s %(x)s'", {"no_parameters": True}),
    ]
    assert sync_connection.bound_calls == [
        ("SELECT :x", {"x": "50%"}),
        ("UPDATE t SET c = :x", {"x": "50%"}),
    ]

    async def verify_async() -> None:
        async_connection = RecordingAsyncConnection()
        async_session = AsyncDatabaseSession(cast(Any, async_connection))
        assert (await async_session.query("SELECT '50%'")).rows == (("50%",),)
        assert (await async_session.query("SELECT '100%%'", {})).rows == (("50%",),)
        assert (await async_session.execute("UPDATE t SET c = '50%'")).row_count == 1
        assert (await async_session.execute("UPDATE t SET c = '100%%'", {})).row_count == 1
        assert (await async_session.query("SELECT :x", {"x": "50%"})).rows == (("50%",),)
        assert (await async_session.execute("UPDATE t SET c = :x", {"x": "50%"})).row_count == 1

        assert async_connection.driver_calls == [
            ("SELECT '50%'", {"no_parameters": True}),
            ("SELECT '100%%'", {"no_parameters": True}),
            ("UPDATE t SET c = '50%'", {"no_parameters": True}),
            ("UPDATE t SET c = '100%%'", {"no_parameters": True}),
        ]
        assert async_connection.bound_calls == [
            ("SELECT :x", {"x": "50%"}),
            ("UPDATE t SET c = :x", {"x": "50%"}),
        ]

    asyncio.run(verify_async())


@pytest.mark.asyncio
async def test_sqlite_sync_and_async_literal_sql_uses_do_execute_no_params(
    database: MemoryDatabase,
) -> None:
    from sqlalchemy import event

    sync_no_params: list[str] = []
    sync_with_params: list[tuple[str, object]] = []
    with DatabaseClient(database.dsn) as client:
        event.listen(
            client._engine,
            "do_execute_no_params",
            lambda _cursor, statement, _context: sync_no_params.append(statement),
        )
        event.listen(
            client._engine,
            "do_execute",
            lambda _cursor, statement, params, _context: sync_with_params.append(
                (statement, params)
            ),
        )
        assert client.query("SELECT '50%', '100%%'").rows == (("50%", "100%%"),)
        assert (
            client.execute("UPDATE users SET name = '%s %(x)s 100%%' WHERE id = 1").row_count == 1
        )
        assert (
            client.execute_script(("UPDATE users SET name = 'content_50%' WHERE id = 1",)).row_count
            == 1
        )
        assert client.query("SELECT name FROM users WHERE name LIKE 'content_%'").rows == (
            ("content_50%",),
        )
        assert client.query("SELECT name FROM users WHERE id = :id", {"id": 1}).rows == (
            ("content_50%",),
        )

    assert sync_no_params == [
        "SELECT '50%', '100%%'",
        "UPDATE users SET name = '%s %(x)s 100%%' WHERE id = 1",
        "UPDATE users SET name = 'content_50%' WHERE id = 1",
        "SELECT name FROM users WHERE name LIKE 'content_%'",
    ]
    assert any(
        statement == "SELECT name FROM users WHERE id = ?" and params == (1,)
        for statement, params in sync_with_params
    )

    async_no_params: list[str] = []
    async_with_params: list[tuple[str, object]] = []
    async with AsyncDatabaseClient(database.dsn) as async_client:
        event.listen(
            async_client._engine.sync_engine,
            "do_execute_no_params",
            lambda _cursor, statement, _context: async_no_params.append(statement),
        )
        event.listen(
            async_client._engine.sync_engine,
            "do_execute",
            lambda _cursor, statement, params, _context: async_with_params.append(
                (statement, params)
            ),
        )
        assert (await async_client.query("SELECT '50%', '100%%'")).rows == (("50%", "100%%"),)
        assert (
            await async_client.execute("UPDATE users SET name = '100%%' WHERE id = 1")
        ).row_count == 1
        assert (
            await async_client.query("SELECT name FROM users WHERE id = :id", {"id": 1})
        ).rows == (("100%%",),)

    assert async_no_params == [
        "SELECT '50%', '100%%'",
        "UPDATE users SET name = '100%%' WHERE id = 1",
    ]
    assert async_with_params == [("SELECT name FROM users WHERE id = ?", (1,))]


def test_psycopg_pymysql_asyncmy_and_pymssql_literal_percent_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncmy.cursors
    import psycopg._queries
    import pymssql._mssql
    import pymysql.cursors
    from sqlalchemy import create_engine, event

    from dbtalk.database import connection as database_connection

    class FakePgTransformer:
        encoding = "utf-8"

        def dump_sequence(self, params: object, formats: object) -> list[object]:
            return []

        def set_dumper_types(self, types: object, formats: object) -> None:
            pass

    class FakePgQuery(psycopg._queries.PostgresQuery):
        def dump(self, vars: object) -> None:
            self.params = None if vars is None else []

    class FakePgCursor:
        description = (("value", None, None, None, None, None, None),)
        rowcount = 1

        def __init__(self, log: list[tuple[str, object, str]]) -> None:
            self._log = log

        def execute(self, statement: str, params: object = None) -> None:
            query = FakePgQuery(cast(Any, FakePgTransformer()))
            query.convert(statement, cast(Any, params))
            self._log.append((statement, params, query.query.decode("utf-8")))

        def fetchall(self) -> list[tuple[object, ...]]:
            return [(self._log[-1][2],)]

        def close(self) -> None:
            pass

    class FakePgConnection:
        def __init__(self, log: list[tuple[str, object, str]]) -> None:
            self._log = log

        def add_notice_handler(self, _handler: object) -> None:
            pass

        def cursor(self) -> FakePgCursor:
            return FakePgCursor(self._log)

        def rollback(self) -> None:
            pass

        def commit(self) -> None:
            pass

        def close(self) -> None:
            pass

    class FakePyMySQLCursor:
        description = (("value", None, None, None, None, None, None),)
        rowcount = 1

        def __init__(self, conn: object, log: list[tuple[str, object, str]]) -> None:
            self._mogrifier = pymysql.cursors.Cursor(cast(Any, conn))
            self._log = log

        def execute(self, query: str, args: object = None) -> int:
            rendered = self._mogrifier.mogrify(query, cast(Any, args))
            self._log.append((query, args, rendered))
            return 1

        def fetchall(self) -> tuple[tuple[object, ...], ...]:
            return ((self._log[-1][2],),)

        def close(self) -> None:
            pass

    class FakePyMySQLConnection:
        encoding = "utf8"

        def __init__(self, log: list[tuple[str, object, str]]) -> None:
            self._log = log

        def character_set_name(self) -> str:
            return "utf8mb4"

        def literal(self, value: object) -> str:
            return repr(value)

        def escape(self, value: object, _mapping: object = None) -> str:
            return repr(value)

        def cursor(self) -> FakePyMySQLCursor:
            return FakePyMySQLCursor(self, self._log)

        def rollback(self) -> None:
            pass

        def commit(self) -> None:
            pass

        def close(self) -> None:
            pass

    class FakeMssqlCursor:
        description = (("value", None, None, None, None, None, None),)
        rowcount = 1

        def __init__(self, log: list[tuple[str, object, str]]) -> None:
            self._log = log

        def execute(self, statement: str, params: object = pymssql._mssql.NoParams) -> None:
            rendered = pymssql._mssql.substitute_params(statement, cast(Any, params))
            self._log.append((statement, params, rendered.decode("utf-8")))

        def fetchall(self) -> list[tuple[object, ...]]:
            return [(self._log[-1][2],)]

        def fetchmany(self, _size: int) -> list[tuple[object, ...]]:
            return []

        def nextset(self) -> bool | None:
            return None

        def close(self) -> None:
            pass

    class FakeMssqlConnection:
        def __init__(self, log: list[tuple[str, object, str]]) -> None:
            self._log = log

        def cursor(self) -> FakeMssqlCursor:
            return FakeMssqlCursor(self._log)

        def rollback(self) -> None:
            pass

        def commit(self) -> None:
            pass

        def close(self) -> None:
            pass

    literal_statements = (
        "SELECT '50%'",
        "SELECT * FROM items WHERE name LIKE 'content_%'",
        "SELECT '100%%'",
        "UPDATE items SET body = '%s %(x)s 50% 100%%' WHERE id = 1",
    )

    for dsn, connection_factory in (
        ("postgresql+psycopg://unused:unused@invalid.example/app", FakePgConnection),
        ("mysql+pymysql://unused:unused@invalid.example/app", FakePyMySQLConnection),
        ("mssql+pymssql://unused:unused@invalid.example/app", FakeMssqlConnection),
    ):
        log: list[tuple[str, object, str]] = []
        no_params_events: list[str] = []
        with_params_events: list[tuple[str, object]] = []
        engine = create_engine(
            dsn, creator=lambda factory=connection_factory, rec=log: factory(rec)
        )
        monkeypatch.setattr(engine.dialect, "initialize", lambda _conn: None)
        event.listen(
            engine,
            "do_execute_no_params",
            lambda _cursor, statement, _context, out=no_params_events: out.append(statement),
        )
        event.listen(
            engine,
            "do_execute",
            lambda _cursor, statement, params, _context, out=with_params_events: out.append(
                (statement, params)
            ),
        )
        monkeypatch.setattr(
            database_connection,
            "create_engine",
            lambda *_args, eng=engine, **_kwargs: eng,
        )

        with DatabaseClient(dsn) as client:
            for sql in literal_statements[:3]:
                assert client.query(sql).rows == ((sql,),)
            assert client.execute(literal_statements[3]).row_count in {0, 1}
            assert client.execute_script(literal_statements[2:]).row_count in {0, 2}
            assert client.query("SELECT :val", {"val": "50%"}).row_count == 1

        script_path = tmp_path / f"{dsn.split('+', 1)[0]}.sql"
        script_path.write_text(f"{literal_statements[3]};\n", encoding="utf-8")
        runner = CliRunner()
        query_cli = runner.invoke(
            cli, ["query", "--dsn", dsn, "--sql", "SELECT '100%%'", "--format", "json"]
        )
        assert query_cli.exit_code == 0, query_cli.output
        assert json.loads(query_cli.stdout)["rows"] == [{"value": "SELECT '100%%'"}]

        exec_sql_cli = runner.invoke(cli, ["exec", "--dsn", dsn, "--sql", literal_statements[3]])
        assert exec_sql_cli.exit_code == 0, exec_sql_cli.output

        exec_file_cli = runner.invoke(cli, ["exec", "--dsn", dsn, "--file", str(script_path)])
        assert exec_file_cli.exit_code == 0, exec_file_cli.output

        bound_cli = runner.invoke(
            cli,
            [
                "query",
                "--dsn",
                dsn,
                "--sql",
                "SELECT :val",
                "--param",
                'val="50%"',
                "--format",
                "json",
            ],
        )
        assert bound_cli.exit_code == 0, bound_cli.output

        assert set(literal_statements).issubset(set(no_params_events))
        literal_log_entries = [entry for entry in log if entry[0] in literal_statements]
        assert len(literal_log_entries) >= 8
        for raw_sql, sent_params, rendered_sql in literal_log_entries:
            if dsn.startswith("mssql"):
                assert sent_params is pymssql._mssql.NoParams
            else:
                assert sent_params is None
            assert rendered_sql == raw_sql
        assert any(
            params == {"val": "50%"} or params == ("50%",) for _, params in with_params_events
        )

    class DummyAsyncmyConn:
        encoding = "utf8"
        loop = None

        def escape(self, value: object, _mapping: object = None) -> str:
            return repr(value)

    asyncmy_cursor = asyncmy.cursors.Cursor(cast(Any, DummyAsyncmyConn()))
    for sql in literal_statements:
        assert asyncmy_cursor.mogrify(sql, None) == sql
    with pytest.raises(TypeError):
        asyncmy_cursor.mogrify("SELECT '50%'", ())
