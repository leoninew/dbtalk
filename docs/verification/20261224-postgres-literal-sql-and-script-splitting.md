# Verification / 验证：20261224-postgres-literal-sql-and-script-splitting

最后修改时间: 2026-12-24 10:24:30

## Review status / 审查状态

Accepted

## Scope and integration / 范围与集成

- **基线与依据**：工作区 `/Users/hui/Documents/SourceCodes/dbtalk`，基线 `develop @ 18df343`，依据已接受的 [Intent](../intent/20261224-postgres-literal-sql-and-script-splitting.md) 与 [Plan](../plan/20261224-postgres-literal-sql-and-script-splitting.md) 实施并核验。
- **驱动兼容性核验（步骤 1）**：实查当前锁定环境中 SQLAlchemy 2.x 全部 7 个受支持同步/异步方言（`PGDialect_psycopg`、`PGDialectAsync_psycopg`、`MySQLDialect_pymysql`、`MySQLDialect_asyncmy`、`MSDialect_pymssql`、`SQLiteDialect_pysqlite`、`SQLiteDialect_aiosqlite`）：
  - 7 个方言的 `do_execute_no_params(cursor, statement, context=None)` 均统一执行单参数 `cursor.execute(statement)`；
  - `Connection._exec_single_context` 在 `not effective_parameters and context.no_parameters` 时路由到 `do_execute_no_params`（`AsyncConnection.exec_driver_sql` 原样透传 `execution_options`）；
  - 底层驱动行为：`psycopg` / `AsyncAdapt_psycopg_cursor` 在 `params=None` 时跳过 `_query2pg` 直接原样发送字节串；`pymysql` 与 `asyncmy`（经 `AsyncAdapt_asyncmy_cursor` 省略第二参数）在 `args=None` 时 `mogrify` 跳过 `%` 格式化；`pymssql` 省略第二参数时走 `NoParams` 哨兵原样发送；`sqlite3` 与 `AsyncAdapt_aiosqlite_cursor` 原生支持单参数执行。
- **实际修改文件范围**（无新增依赖，`pyproject.toml` 与 `uv.lock` 未改动；`export` / `import` 及非 PostgreSQL 拆分逻辑未改动）：
  - `src/dbtalk/database/connection.py`（+22/-10）：新增 `_NO_PARAMETERS_OPTIONS: dict[str, object] = {"no_parameters": True}`，更新 `DatabaseSession`（`query` / `execute` / `execute_literal`）与 `AsyncDatabaseSession`（`query` / `execute`）共 5 处无参数 `exec_driver_sql` 调用。
  - `src/dbtalk/database/operations.py`（+145/-8）：`sql_script_statements(..., dialect="postgresql")` 路由至独立词法拆分器 `_postgres_statements`；与 `_tsql_tokens` 共享 `_quoted_end` / `_nested_comment_end` 基础扫描（错误消息保持各自方言前缀不变）。
  - `tests/test_database_operations.py`（+433/-8）：修正 `FailingConnection.exec_driver_sql` 签名以接受 `execution_options`，新增同步/异步 `no_parameters` 选项校验、SQLite/aiosqlite `do_execute_no_params` 事件测试，以及 `postgresql+psycopg` / `mysql+pymysql` / `mysql+asyncmy` / `mssql+pymssql` 离线占位符隔离契约测试。
  - `tests/test_database_administration.py`（+1/-1）：放宽既有测试桩 `FakeConnection.exec_driver_sql` 参数签名以接受可选关键字参数 `execution_options`（计划外最小必要测试桩对齐，无生产行为偏差）。
  - `tests/test_postgres_script.py`（新增 17 条用例）：覆盖 A03/A04/A05 全部 PostgreSQL 词法拆分、未闭合语法预检与脱敏、`--file --dry-run` 一致性及非 PostgreSQL 方言回归。
  - `docs/database.md`（+1/-1）：在 `Query / Exec` 章节补充无参数字面量执行（不触发 `%` 解析、不改写 `%%`）与 PostgreSQL 脚本词法拆分边界说明。
  - `docs/intent/20261224-postgres-literal-sql-and-script-splitting.md`、`docs/plan/20261224-postgres-literal-sql-and-script-splitting.md`：审查状态置为 `Accepted` 并补充实施记录。

## Acceptance results / 验收结果

| 验收 ID | 结果 | 证据或未满足原因 |
| --- | --- | --- |
| A01 | 通过（离线驱动契约验证） | `test_psycopg_pymysql_asyncmy_and_pymssql_literal_percent_isolation` 与 `test_sqlite_sync_and_async_literal_sql_uses_do_execute_no_params` 验证 `DatabaseClient.query/execute/execute_script` 及 CLI `dbtalk query` / `exec --sql` / `exec --file` 在 `postgresql+psycopg`、`mysql+pymysql`、`mssql+pymssql`、`sqlite` 下均触发 `do_execute_no_params`（驱动收到 `params=None` 或 `pymssql.NoParams`），执行 `SELECT '50%'`、`LIKE 'content_%'`、`SELECT '100%%'` 及含 `%s`/`%(x)s`/`%` 的 `UPDATE` 零异常且原样保留 `%%`；未连接真实外部库。 |
| A02 | 通过 | `test_sync_and_async_sessions_pass_no_parameters_option_for_literal_sql`、`test_sqlite_sync_and_async_literal_sql_uses_do_execute_no_params` 及 `asyncmy.cursors.Cursor.mogrify(..., None)` 验证同步/异步 5 处无参路径全部透传 `no_parameters=True`，而传入非空 `parameters` / CLI `--param` 仍走 `text(statement)` 命名绑定（触发 `do_execute` 并绑定参数）。 |
| A03 | 通过 | `tests/test_postgres_script.py` 覆盖真实复现串 `UPDATE t SET c = '$\alpha\'' + b; c'; SELECT 1;`、普通 `'...'`（`\'`、`''`、`''''`、`B'...'`/`X'...'`/`U&'...'`）、`E'...'`/`e'...'`（含 `\\`、`\'`、`''` 与 `name'...'`/`table_e'...'`/`1e'...'`/`date'...'` 前导边界）、`$$...$$`/`$tag$...$tag$`（含 `DO $$ ... $$`、`CREATE FUNCTION ... AS $fn$ ... $fn$`、嵌套不同 tag、非 ASCII tag、`$1` 位置参数与 `a$b$c` 标识符）、双引号标识符 `"a;b""c"`、`--` 行注释、嵌套 `/* /* */ */` 块注释、BOM/CRLF 及仅剥离顶层独立事务控制语句。 |
| A04 | 通过 | `test_unterminated_scripts_fail_fast_without_engine_or_sql_echo` 参数化覆盖 10 种未闭合构造（单引号、转义字符串末尾 `\'`/`\`/`\\\'`、双引号、`$$`、`$tag$`、嵌套块注释与 `/*/`），验证在 `create_engine` 调用前即抛 `DatabaseOperationError`，且 `format_cli_error` 与 CLI `--dry-run` 输出均不包含 `unterminated_secret`。 |
| A05 | 通过 | `test_dry_run_matches_execution_statements_without_connecting` 验证同时通过 `--dsn` 与 `--dsn-env` 执行 `dbtalk exec --file ... --dry-run` 时不实例化 `DatabaseClient`，预览语句与 `execute_sql_file_from_dsn` 实际下发给 `execute_script` 的语句完全一致；既有 `test_preview_without_dsn_keeps_generic_behavior` 与 `test_non_postgres_dialects_keep_existing_sqlparse_splitting` 确认无 DSN 预览及 `mysql`/`sqlite` 保持原有行为。 |
| A06 | 部分通过（全仓离线覆盖率基线低于 90%） | `make check`（`ruff format --check`、`ruff check`、`mypy --strict`）、`make test`（608 passed + `scripts/test_agent.py` 46 passed，0 warnings）、`uv lock --check` 与 `git diff --check` 全量通过；无新增依赖、无敏感 SQL/凭据泄漏。改动文件覆盖率均高于 90%（`connection.py` 91.9%、`operations.py` 98.9%，新增/改动行与分支 100% 覆盖），但全仓离线 `make test cov=1` 总覆盖率为 85.78%（未达到 `pyproject.toml` 中 `fail_under = 90.0`），原因详见下方检查结果与风险说明。 |

## Check results / 检查结果

| 命令或检查 | 实际结果或未运行原因 |
| --- | --- |
| `make check`（`ruff format --check` / `ruff check` / `mypy` strict） | **通过**（退出码 0）：81 files already formatted；Ruff All checks passed；Mypy 83 source files 无问题。 |
| `make test` | **通过**（退出码 0）：主测试集 608 passed, 33 skipped（0 warnings，1.91s）；`scripts/test_agent.py` 46 passed（0.72s）。 |
| `uv run --locked --no-sync pytest --cov=dbtalk.database.connection --cov=dbtalk.database.operations --cov-report=term-missing tests/test_database_operations.py tests/test_postgres_script.py tests/test_mssql_script.py tests/test_mssql_execution.py` | **通过**（退出码 0，105 passed）：`src/dbtalk/database/connection.py` 91.4%（全量下 91.9%），`src/dbtalk/database/operations.py` 98.9%（新增 `_postgres_statements` 及辅助函数 100% 覆盖），合计 **95.40%**（≥ 90.0%）。 |
| `make test cov=1` | **未通过阈值**（退出码 2，`pytest` 608 passed, 33 skipped；`FAIL Required test coverage of 90.0% not reached. Total coverage: 85.78%`）。未达 90% 源于既有未改动模块在离线跳过 33 项外部数据库集成测试时的基线缺口（如 `src/dbtalk/postgres/owner_transfer.py` 44.8%、`src/dbtalk/mysql/client.py` 59.5%、`src/dbtalk/database/cli.py` 79.0%）；本次修改的两个生产文件本身分别为 91.9% 与 98.9%，且整体覆盖率较改动前有所提升。 |
| `uv lock --check` | **通过**（退出码 0，Resolved 43 packages，无依赖变更）。 |
| `git diff --check` | **通过**（退出码 0，无空白或行尾格式问题）。 |
| 真实外部 PostgreSQL / MySQL 实例回归 | **未运行**（按约束不写入真实外部数据库，且当前未配置本地授权测试 PostgreSQL/MySQL 端点）。 |

## Risks and conclusion / 风险与结论

- **全仓覆盖率基线缺口（待决策）**：`make test cov=1` 因仓库既有跳过 33 项外部数据库集成测试导致全仓离线总覆盖率为 85.78%（低于 `pyproject.toml` 的 `fail_under = 90`），本次未改动 `pyproject.toml` 也未为无关模块补刷覆盖率。受本次改动影响的两个生产模块已达到 91.9%（`connection.py`）和 98.9%（`operations.py`，新增代码 100% 覆盖）。请确认是否接受该基线现状，或另开专项治理全局离线覆盖率。
- **可选实库回归**：本次所有验证均为离线单测与驱动契约测试（直接调用真实 `psycopg._queries.PostgresQuery.convert`、`pymysql.cursors.Cursor.mogrify`、`asyncmy.cursors.Cursor.mogrify`、`pymssql._mssql.substitute_params` 及 SQLite/aiosqlite 引擎）；如需在本地测试 PostgreSQL 实例上进行端到端只读/回滚脚本复测，可在授权提供测试 DSN 后补跑。
- **未执行提交**：按约束未执行 `git add` / `git commit` / `git push`，所有改动保留在当前工作区待审阅与授权提交。
