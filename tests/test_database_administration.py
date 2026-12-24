from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any
from unittest.mock import Mock

import pytest
from click.testing import CliRunner
from sqlalchemy.dialects.mysql import dialect as MysqlDialect
from sqlalchemy.dialects.postgresql import dialect as PostgreSQLDialect
from sqlalchemy.exc import SQLAlchemyError

import dbtalk.mysql.database as mysql_database
import dbtalk.postgres.database as postgres_database
from dbtalk.cli import cli
from dbtalk.database import connection as database_connection
from dbtalk.database.dsn import ParsedDsn, parse_dsn
from dbtalk.database.models import DatabaseOperationError


class FakeResult:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows

    def keys(self) -> tuple[str]:
        return ("database",)

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def scalar(self) -> Any:
        row = self.fetchone()
        return None if row is None else row[0]


class FakeConnection:
    def __init__(self, dialect: Any, rows: Sequence[tuple[Any, ...]] | None = None) -> None:
        self.dialect = dialect
        self.rows = list(rows or ())
        self.execution_options_value: dict[str, object] | None = None
        self.statements: list[str] = []
        self.parameters: list[dict[str, object]] = []
        self.error: SQLAlchemyError | None = None

    def __enter__(self) -> FakeConnection:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def execution_options(self, **options: object) -> FakeConnection:
        self.execution_options_value = options
        return self

    def exec_driver_sql(self, statement: str, *_: object, **__: object) -> FakeResult:
        self.statements.append(statement)
        if self.error is not None:
            raise self.error
        return FakeResult(self.rows)

    def execute(self, statement: Any, parameters: dict[str, object]) -> FakeResult:
        self.parameters.append(parameters)
        return self.exec_driver_sql(str(statement))


class FakeEngine:
    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection
        self.disposed = False

    def connect(self) -> FakeConnection:
        return self.connection

    def dispose(self) -> None:
        self.disposed = True


def parsed_mysql() -> ParsedDsn:
    return parse_dsn("mysql+pymysql://admin:secret@db.example/mysql")


def parsed_postgresql() -> ParsedDsn:
    return parse_dsn("postgresql+psycopg://admin:secret@db.example/postgres")


@pytest.mark.parametrize(
    ("module", "parsed", "dialect", "rows", "expected_sql"),
    [
        (mysql_database, parsed_mysql(), MysqlDialect(), [("zeta",), ("alpha",)], "SHOW DATABASES"),
        (
            postgres_database,
            parsed_postgresql(),
            PostgreSQLDialect(),  # type: ignore[no-untyped-call]
            [("zeta",), ("alpha",)],
            "SELECT datname FROM pg_database WHERE NOT datistemplate AND datallowconn "
            "ORDER BY datname",
        ),
    ],
)
def test_list_databases_uses_dialect_sql_and_disposes_engine(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    parsed: ParsedDsn,
    dialect: Any,
    rows: list[tuple[str]],
    expected_sql: str,
) -> None:
    connection = FakeConnection(dialect, rows)
    engine = FakeEngine(connection)
    monkeypatch.setattr(database_connection, "create_engine", lambda *args, **kwargs: engine)

    assert module.list_databases(parsed) == ("alpha", "zeta")
    assert connection.statements[-1] == expected_sql
    assert engine.disposed


@pytest.mark.parametrize(
    ("module", "parsed", "dialect", "connect_args"),
    [
        (
            mysql_database,
            parsed_mysql(),
            MysqlDialect(),
            {"connect_timeout": 5, "read_timeout": 5, "write_timeout": 5},
        ),
        (
            postgres_database,
            parsed_postgresql(),
            PostgreSQLDialect(),  # type: ignore[no-untyped-call]
            {"connect_timeout": 5},
        ),
    ],
)
def test_list_databases_enforces_connection_and_query_timeouts(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    parsed: ParsedDsn,
    dialect: Any,
    connect_args: dict[str, int],
) -> None:
    connection = FakeConnection(dialect, [("app",)])
    engine = FakeEngine(connection)
    create_engine = Mock(return_value=engine)
    monkeypatch.setattr(database_connection, "create_engine", create_engine)

    assert module.list_databases(parsed, timeout_seconds=5, connect_timeout_seconds=5) == ("app",)

    create_engine.assert_called_once_with(parsed.url, connect_args=connect_args)
    if parsed.dialect == "mysql":
        assert "SET SESSION max_execution_time = 5000" in connection.statements
    else:
        assert connection.parameters == [{"timeout": "5000ms"}]
    assert engine.disposed


@pytest.mark.parametrize(
    ("module", "parsed", "dialect", "operation", "prefix"),
    [
        (
            mysql_database,
            parsed_mysql(),
            MysqlDialect(),
            mysql_database.create_database,
            "CREATE DATABASE",
        ),
        (
            mysql_database,
            parsed_mysql(),
            MysqlDialect(),
            mysql_database.drop_database,
            "DROP DATABASE",
        ),
        (
            postgres_database,
            parsed_postgresql(),
            PostgreSQLDialect(),  # type: ignore[no-untyped-call]
            postgres_database.drop_database,
            "DROP DATABASE",
        ),
    ],
)
def test_database_lifecycle_operations_quote_names(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    parsed: ParsedDsn,
    dialect: Any,
    operation: Callable[[ParsedDsn, str], None],
    prefix: str,
) -> None:
    name = 'app "quoted" name'
    connection = FakeConnection(dialect)
    engine = FakeEngine(connection)
    monkeypatch.setattr(module, "create_engine", lambda _: engine)

    operation(parsed, name)

    quoted = f"{prefix} {dialect.identifier_preparer.quote(name)}"
    assert connection.statements[-1] == quoted
    assert engine.disposed


@pytest.mark.parametrize(
    ("module", "dsn", "dialect", "current_database", "probe", "force"),
    [
        (
            mysql_database,
            "mysql+pymysql://admin:secret@db.example/",
            MysqlDialect(),
            "app",
            "SELECT DATABASE()",
            False,
        ),
        (
            postgres_database,
            "postgresql+psycopg://admin:secret@db.example/",
            PostgreSQLDialect(),  # type: ignore[no-untyped-call]
            "app",
            "SELECT current_database()",
            False,
        ),
        (
            postgres_database,
            "postgresql+psycopg://admin:secret@db.example/",
            PostgreSQLDialect(),  # type: ignore[no-untyped-call]
            "app",
            "SELECT current_database()",
            True,
        ),
    ],
)
@pytest.mark.parametrize("if_exists", [False, True])
def test_drop_refuses_the_currently_connected_database(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    dsn: str,
    dialect: Any,
    current_database: str,
    probe: str,
    force: bool,
    if_exists: bool,
) -> None:
    connection = FakeConnection(dialect, rows=[(current_database,)])
    engine = FakeEngine(connection)
    monkeypatch.setattr(module, "create_engine", lambda _: engine)
    options = {"if_exists": if_exists}
    if force:
        options["force"] = True

    with pytest.raises(DatabaseOperationError, match="currently connected database"):
        module.drop_database(parse_dsn(dsn), current_database, **options)

    assert connection.statements == [probe]
    assert engine.disposed


@pytest.mark.parametrize(
    ("module", "dsn", "dialect", "current_database", "probe"),
    [
        (
            mysql_database,
            "mysql+pymysql://admin:secret@db.example/",
            MysqlDialect(),
            None,
            "SELECT DATABASE()",
        ),
        (
            postgres_database,
            "postgresql+psycopg://admin:secret@db.example/",
            PostgreSQLDialect(),  # type: ignore[no-untyped-call]
            "postgres",
            "SELECT current_database()",
        ),
    ],
)
def test_drop_allows_an_omitted_database_path_when_session_differs(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    dsn: str,
    dialect: Any,
    current_database: str | None,
    probe: str,
) -> None:
    rows = [] if current_database is None else [(current_database,)]
    connection = FakeConnection(dialect, rows=rows)
    engine = FakeEngine(connection)
    monkeypatch.setattr(module, "create_engine", lambda _: engine)

    module.drop_database(parse_dsn(dsn), "app")

    quoted = dialect.identifier_preparer.quote("app")
    assert connection.statements == [probe, f"DROP DATABASE {quoted}"]
    assert engine.disposed


@pytest.mark.parametrize(
    ("group", "module", "parsed", "dialect", "probe", "force"),
    [
        ("mysql", mysql_database, parsed_mysql(), MysqlDialect(), "SELECT DATABASE()", False),
        (
            "postgres",
            postgres_database,
            parsed_postgresql(),
            PostgreSQLDialect(),  # type: ignore[no-untyped-call]
            "SELECT current_database()",
            False,
        ),
        (
            "postgres",
            postgres_database,
            parsed_postgresql(),
            PostgreSQLDialect(),  # type: ignore[no-untyped-call]
            "SELECT current_database()",
            True,
        ),
    ],
)
@pytest.mark.parametrize("if_exists", [False, True])
def test_drop_cli_uses_native_options_and_quotes_the_target(
    monkeypatch: pytest.MonkeyPatch,
    group: str,
    module: Any,
    parsed: ParsedDsn,
    dialect: Any,
    probe: str,
    force: bool,
    if_exists: bool,
) -> None:
    name = 'app "quoted" name'
    connection = FakeConnection(dialect, [(parsed.database,)])
    engine = FakeEngine(connection)
    monkeypatch.setattr(module, "create_engine", lambda _: engine)
    monkeypatch.setenv("DBTALK_DSN_MANAGEMENT", parsed.url.render_as_string(hide_password=False))
    arguments = [
        group,
        "schema",
        "drop",
        "--dsn-env",
        "DBTALK_DSN_MANAGEMENT",
        "--name",
        name,
        "--yes",
    ]
    if if_exists:
        arguments.append("--if-exists")
    if force:
        arguments.append("--force")

    result = CliRunner().invoke(cli, arguments)

    assert result.exit_code == 0, result.output
    clause = " IF EXISTS" if if_exists else ""
    suffix = " WITH (FORCE)" if force else ""
    quoted_name = dialect.identifier_preparer.quote(name)
    assert connection.statements == [probe, f"DROP DATABASE{clause} {quoted_name}{suffix}"]
    assert connection.execution_options_value == {"isolation_level": "AUTOCOMMIT"}
    action = "dropped if it existed" if if_exists else "dropped"
    assert f"Database {action}: {name}" in result.output
    assert engine.disposed


@pytest.mark.parametrize(
    ("module", "parsed", "dialect", "force"),
    [
        (mysql_database, parsed_mysql(), MysqlDialect(), False),
        (
            postgres_database,
            parsed_postgresql(),
            PostgreSQLDialect(),  # type: ignore[no-untyped-call]
            False,
        ),
        (
            postgres_database,
            parsed_postgresql(),
            PostgreSQLDialect(),  # type: ignore[no-untyped-call]
            True,
        ),
    ],
)
def test_drop_options_propagate_deletion_errors(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    parsed: ParsedDsn,
    dialect: Any,
    force: bool,
) -> None:
    connection = FakeConnection(dialect)
    engine = FakeEngine(connection)
    execute = Mock(
        side_effect=[FakeResult([(parsed.database,)]), SQLAlchemyError("permission denied")]
    )
    monkeypatch.setattr(connection, "exec_driver_sql", execute)
    monkeypatch.setattr(module, "create_engine", lambda _: engine)
    options = {"if_exists": True}
    if force:
        options["force"] = True

    with pytest.raises(DatabaseOperationError, match="permission denied"):
        module.drop_database(parsed, "app", **options)

    suffix = " WITH (FORCE)" if force else ""
    assert execute.call_args_list[-1].args == (f"DROP DATABASE IF EXISTS app{suffix}",)
    assert engine.disposed


@pytest.mark.parametrize("name", ["", "   ", "bad\x00name", "bad\nname"])
def test_database_name_validation_happens_before_connecting(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    create_engine = Mock()
    monkeypatch.setattr(mysql_database, "create_engine", create_engine)

    with pytest.raises(DatabaseOperationError, match="database name"):
        mysql_database.create_database(parsed_mysql(), name)

    create_engine.assert_not_called()


@pytest.mark.parametrize(
    ("module", "parsed", "expected_error"),
    [
        (mysql_database, parsed_mysql(), "MySQL database management failed"),
        (postgres_database, parsed_postgresql(), "PostgreSQL database management failed"),
    ],
)
def test_management_errors_are_redacted_and_dispose_engines(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    parsed: ParsedDsn,
    expected_error: str,
) -> None:
    connection = FakeConnection(MysqlDialect())
    connection.error = SQLAlchemyError("mysql+pymysql://admin:secret@db.example/mysql")
    engine = FakeEngine(connection)
    monkeypatch.setattr(database_connection, "create_engine", lambda *args, **kwargs: engine)

    with pytest.raises(DatabaseOperationError, match=expected_error) as error:
        module.list_databases(parsed)

    assert "secret" not in str(error.value)
    assert engine.disposed


def test_management_dsn_resolution_is_strict_and_dialect_specific(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(DatabaseOperationError, match="exactly one"):
        mysql_database.resolve_management_dsn(None, None)
    with pytest.raises(DatabaseOperationError, match="MySQL database management requires"):
        mysql_database.resolve_management_dsn(
            "postgresql+psycopg://admin:secret@db.example/postgres", None
        )

    monkeypatch.setenv(
        "DBTALK_DSN_MYSQL_MANAGEMENT", "mysql+pymysql://admin:secret@db.example/mysql"
    )
    assert (
        mysql_database.resolve_management_dsn(None, "DBTALK_DSN_MYSQL_MANAGEMENT").dialect
        == "mysql"
    )


@pytest.mark.parametrize("group", ["mysql", "postgres"])
def test_database_management_help_exposes_no_transaction_options(group: str) -> None:
    result = CliRunner().invoke(cli, [group, "schema", "--help"])

    assert result.exit_code == 0, result.output
    assert {"create", "drop", "list"} <= set(result.output.split())
    assert "--autocommit" not in result.output
    assert "isolation" not in result.output.lower()


def test_mysql_list_command_renders_database_names(monkeypatch: pytest.MonkeyPatch) -> None:
    parsed = parsed_mysql()
    monkeypatch.setattr(mysql_database, "resolve_management_dsn", lambda *_: parsed)
    monkeypatch.setattr(mysql_database, "list_databases", lambda _: ("app", "system"))

    result = CliRunner().invoke(
        cli, ["mysql", "schema", "list", "--dsn-env", "MYSQL_MANAGEMENT_DSN"]
    )

    assert result.exit_code == 0, result.output
    assert "database" in result.output
    assert "app" in result.output
    assert "system" in result.output


def test_postgresql_create_and_drop_commands_report_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parsed = parsed_postgresql()
    created: list[str] = []
    dropped: list[str] = []
    monkeypatch.setattr(postgres_database, "resolve_management_dsn", lambda *_: parsed)
    monkeypatch.setattr(postgres_database, "create_database", lambda _, name: created.append(name))
    monkeypatch.setattr(
        postgres_database,
        "drop_database",
        lambda _, name, *, if_exists, force: dropped.append(name),
    )
    runner = CliRunner()

    create = runner.invoke(
        cli,
        ["postgres", "schema", "create", "--dsn-env", "POSTGRES_MANAGEMENT_DSN", "--name", "app"],
    )
    drop = runner.invoke(
        cli,
        [
            "postgres",
            "schema",
            "drop",
            "--dsn-env",
            "POSTGRES_MANAGEMENT_DSN",
            "--name",
            "app",
            "--yes",
        ],
    )

    assert create.exit_code == 0, create.output
    assert drop.exit_code == 0, drop.output
    assert created == ["app"]
    assert dropped == ["app"]
    assert "Database created: app" in create.output
    assert "Database dropped: app" in drop.output


@pytest.mark.parametrize("group,force", [("mysql", False), ("postgres", False), ("postgres", True)])
@pytest.mark.parametrize("if_exists", [False, True])
def test_drop_requires_yes_before_resolving_a_dsn(
    monkeypatch: pytest.MonkeyPatch, group: str, force: bool, if_exists: bool
) -> None:
    resolve_dsn = Mock()
    module = mysql_database if group == "mysql" else postgres_database
    monkeypatch.setattr(module, "resolve_management_dsn", resolve_dsn)
    arguments = [group, "schema", "drop", "--dsn-env", "DBTALK_DSN_MANAGEMENT", "--name", "app"]
    if if_exists:
        arguments.append("--if-exists")
    if force:
        arguments.append("--force")

    result = CliRunner().invoke(cli, arguments)

    assert result.exit_code != 0
    assert "--yes is required" in result.output
    assert "secret" not in result.output
    resolve_dsn.assert_not_called()


def test_mysql_cli_errors_hide_dsn_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mysql_database,
        "list_databases",
        Mock(side_effect=DatabaseOperationError("MySQL database management failed")),
    )

    result = CliRunner().invoke(
        cli,
        ["mysql", "schema", "list", "--dsn", "mysql+pymysql://admin:secret@db.example/mysql"],
    )

    assert result.exit_code != 0
    assert "MySQL database management failed" in result.output
    assert "secret" not in result.output
