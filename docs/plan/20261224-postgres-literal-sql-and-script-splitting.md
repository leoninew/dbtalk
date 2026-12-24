# Plan / 计划：20261224-postgres-literal-sql-and-script-splitting

最后修改时间: 2026-12-24 10:19:00

## Review status / 审查状态

Accepted

## Intent basis / 意图依据

- 意图文档：[docs/intent/20261224-postgres-literal-sql-and-script-splitting.md](../intent/20261224-postgres-literal-sql-and-script-splitting.md)
- 覆盖验收标准：`A01`–`A06`

## Technical decisions / 技术设计与决策

### 1. 无参数字面量 SQL 的 `no_parameters` 直通（`src/dbtalk/database/connection.py`）

- **根因**：`Connection.exec_driver_sql(statement)` 在未传 `parameters` 时，`DefaultExecutionContext._init_statement` 会补入 `[{}]`（`postgresql+psycopg`、`mssql+pymssql`）或 `[()]`（`mysql+pymysql`、`mysql+asyncmy`、`sqlite`）；由于 `context.no_parameters` 默认读取 `execution_options.get("no_parameters", False)`，SQLAlchemy 仍走 `dialect.do_execute(cursor, statement, {} | (), context)`，促使 `psycopg` / `pymysql` 将裸 `%` 视为占位符而失败。
- **方案**：
  - 在 `connection.py` 抽取统一常量 `_NO_PARAMETERS_OPTIONS: dict[str, object] = {"no_parameters": True}`（或在 `DatabaseSession` / `AsyncDatabaseSession` 内复用私有执行辅助方法），将以下 5 处无参数 `exec_driver_sql` 调用改为透传 `execution_options={"no_parameters": True}`：
    - `DatabaseSession.query`（`not parameters` 分支）
    - `DatabaseSession.execute`（`not parameters` 分支）
    - `DatabaseSession.execute_literal`
    - `AsyncDatabaseSession.query`（`not parameters` 分支）
    - `AsyncDatabaseSession.execute`（`not parameters` 分支）
  - 有参数分支（`if parameters:`）保持 `execute(text(statement), dict(parameters))` 不变。
  - 实施前检查 `psycopg`、`pymysql`、`asyncmy`、`pymssql`、`pysqlite`、`aiosqlite` 在 SQLAlchemy 对应 dialect 的 `do_execute_no_params` 实现，确认全部驱动兼容单参数 `cursor.execute(statement)`（若某驱动存在差异，在验证报告中记录并针对性适配）。
- **回退策略**：局部常量与 5 处参数透传，回退仅需撤回对应提交，无数据结构或配置迁移。

### 2. PostgreSQL 独立词法语句拆分器（`src/dbtalk/database/operations.py`）

- **架构对齐**：复用 `sql_script_statements(script: str, *, dialect: DatabaseDriver | None = None)` 既有分派入口，紧随 `if dialect == "mssql": return _tsql_batches(script)` 增加 `if dialect == "postgresql": return _postgres_statements(script)`。`cli.py` 的 `exec --file --dry-run` 与 `execute_sql_file_from_dsn` 已透传 `dialect=parsed.dialect`，无需修改 CLI 入口契约。
- **词法状态机设计**（参考 `_tsql_tokens` 的单遍偏移扫描风格，无额外依赖）：
  - **空白与 BOM**：跳过 `character.isspace()` 与 `\ufeff`。
  - **单行注释**：`--` 扫描至 `\n` 或 EOF（保留在原切片中，不计入有效 token）。
  - **嵌套块注释**：`/*` 起维护 `depth` 计数，遇内层 `/*` 递增、遇 `*/` 递减至 0；未闭合抛 `DatabaseOperationError("postgresql SQL file contains an unterminated comment")`。
  - **普通单引号字符串 `'...'`**：仅 `''` 视为转义单引号，`\` 按普通字面字符处理（天然兼容 `B'...'`、`X'...'`、`U&'...'`）；未闭合抛 `DatabaseOperationError("postgresql SQL file contains an unterminated quoted value")`。
  - **转义字符串 `E'...'` / `e'...'`**：仅当当前字符为 `E`/`e`、下一字符为 `'`，且前一字符不存在或不属于标识符字符（`A-Za-z0-9_$` 且非非 ASCII 字母）时触发。内部支持 `\` 跳过下一任意字符（覆盖 `\\`、`\'`）以及 `''` 转义；未闭合抛 `DatabaseOperationError("postgresql SQL file contains an unterminated quoted value")`。
  - **美元引号 `$tag$...$tag$` / `$$...$$`**：当遇 `$` 且匹配正则 `\$(?:[A-Za-z_\x80-\xff][A-Za-z0-9_\x80-\xff]*)?\$`（注意区分位置参数 `$1`、`$2`——数字开头不构成美元引号标签）时，按精确 `str.find(tag, after_open)` 查找配对闭合标签；未闭合抛 `DatabaseOperationError("postgresql SQL file contains an unterminated dollar-quoted value")`。
  - **双引号标识符 `"..."`**：仅 `""` 视为转义双引号，`\` 为字面字符；未闭合抛 `DatabaseOperationError("postgresql SQL file contains an unterminated quoted value")`。
  - **顶层分号 `;`**：记录语句切分点，截取 `[statement_start:offset].strip()`，并利用当前语句已扫描的非注释/非空白词法 token 拼出 `significant` 文本：
    - 若无有效 token（空语句或纯注释）则忽略；
    - 若 `_TRANSACTION_CONTROL.fullmatch(significant)` 命中（独立 `BEGIN` / `BEGIN TRANSACTION` / `START TRANSACTION` / `COMMIT` / `ROLLBACK` 及可选 `WORK`）则按既有约定剥离；
    - 否则保留原始语句文本（去除末尾顶层 `;` 与首尾空白，与现有 `sql_script_statements` 契约一致）。
  - **安全与脱敏**：任何词法异常消息均不拼接用户 SQL 片段。
- **边界说明**：
  - 仅作用于 `dialect == "postgresql"`；`mysql`、`sqlite`、`None` 保持原有 `sqlparse.split` 路径。
  - `dbtalk exec --file --dry-run` 在显式指定 PostgreSQL DSN 时直接复用 `_postgres_statements`，输出语句数与执行完全一致。

### 3. 文档同步（`docs/database.md`）

- 在 `Query / Exec` 章节简明补充：
  - 无 `--param` 的字面量执行不会触发驱动层 `%` 占位符解析；
  - PostgreSQL `--file`（及带 PostgreSQL DSN 的 `--dry-run`）按 PostgreSQL 词法拆分语句（支持标准单引号、`E'...'`、美元引号与嵌套注释），并沿用独立事务控制语句过滤。

## Implementation steps / 实施步骤

1. **核验各驱动 `do_execute_no_params` 行为并改造 `src/dbtalk/database/connection.py`**
   - 文件：`src/dbtalk/database/connection.py`
   - 完成条件：同步/异步 5 处无参数 `exec_driver_sql` 全部启用 `execution_options={"no_parameters": True}`；所有受支持驱动的 `do_execute_no_params` 兼容性已核实。
2. **实现 PostgreSQL 词法语句拆分器**
   - 文件：`src/dbtalk/database/operations.py`
   - 完成条件：`sql_script_statements(..., dialect="postgresql")` 路由至 `_postgres_statements`；覆盖普通单引号、`E'...'`/`e'...'`、`$tag$...$tag$`/`$$...$$`、双引号、行注释、嵌套块注释、独立事务控制过滤与未闭合语法 fail-fast（零 SQL 回显）。
3. **补齐单元与离线契约测试**
   - 文件：`tests/test_database_operations.py`、`tests/test_postgres.py`（或新增聚焦文件 `tests/test_postgres_script.py`，参照 `tests/test_mssql_script.py` 结构）
   - 完成条件：
     - 验证同步/异步无参数 `query`/`execute`/`execute_literal` 传递 `no_parameters=True`（并在 SQLAlchemy mock/spy dialect 与真实 SQLite 下验证 `do_execute_no_params` 被调用，同时模拟 `psycopg` `PostgresQuery.convert` 与 `pymysql` `mogrify` 对 `%`/`%%` 的零异常行为）；
     - 验证带 `parameters` / `--param` 仍走 `text(statement)` 命名绑定；
     - 参数化覆盖 A03/A04/A05 的全部 PostgreSQL 词法用例、错误脱敏与 `--file --dry-run` 一致性（含真实复现串 `UPDATE t SET c = '$\alpha\'' + b; c'; SELECT 1;`）；
     - 保持 `pytest` 覆盖率 ≥ 90% 且无测试警告。
4. **更新操作手册与验证收口**
   - 文件：`docs/database.md`、`docs/verification/20261224-postgres-literal-sql-and-script-splitting.md`（Verification 阶段新建）
   - 完成条件：文档与实现一致，全量门禁通过并形成验收证据。

## Tasks and dependencies / 任务拆解与依赖

本变更为轻量单模块修复，不拆分 `docs/task/` 子任务，按上述实施步骤 1 → 4 顺序推进。

- 方案修订与授权依据：初版 `Draft`，目标仓库 `/Users/hui/Documents/SourceCodes/dbtalk`（基线分支 `develop` @ `18df343`），任务记录来源 Conflua 频道 `0SM9K8F900F09` 消息 `seq: 37`。

## Checks and review / 检查与审查记录

- **必跑门禁**（来自 `/Users/hui/Documents/SourceCodes/dbtalk/Makefile`）：
  - `make check`（依次执行 `uv run --locked --no-sync ruff format --check src tests scripts`、`uv run --locked --no-sync ruff check src tests scripts`、`uv run --locked --no-sync mypy src tests scripts`）
  - `make test`（`uv run --locked --no-sync pytest` 与 `uv run --locked --no-sync pytest scripts/test_agent.py`）
  - 可选覆盖率检查：`make test cov=1`（验证保持 `fail_under = 90`）
- **可选实库回归（需用户授权或已有本地测试 PG 实例时）**：
  - 使用本地测试 PostgreSQL DSN 实跑 `dbtalk query`（含 `SELECT '50%'`, `SELECT '100%%'`）与 `dbtalk exec --file`（含 `'$\alpha\'' + b; c'` 与 `DO $$ ... $$;` 的临时只读/回滚脚本），确认端到端通过。
- **审查结论**：已由用户在 Conflua 频道 `0SMER3TEM0D2B`（`messageSeq: 1`）确认接受（置为 `Accepted`），按步骤 1 → 4 实施并完成 Verification 验收。
- **实施记录与实际 diff 范围**：
  - `src/dbtalk/database/connection.py`：新增 `_NO_PARAMETERS_OPTIONS = {"no_parameters": True}`，在 `DatabaseSession.query` / `execute` / `execute_literal` 与 `AsyncDatabaseSession.query` / `execute` 的 5 处无参数 `exec_driver_sql` 调用统一透传 `execution_options=_NO_PARAMETERS_OPTIONS`；带 `parameters` 分支保持 `execute(text(statement), dict(parameters))` 不变。
  - `src/dbtalk/database/operations.py`：`sql_script_statements` 针对 `dialect == "postgresql"` 分派到独立词法拆分器 `_postgres_statements`（复用 `_quoted_end` / `_nested_comment_end` 共享基础扫描并新增 `_postgres_escape_quoted_end`、`_postgres_dollar_quote_tag`、`_strip_postgres_statement`），不新增第三方依赖，不改动 `mssql` / `mysql` / `sqlite` / `None` 分支。
  - `tests/test_database_operations.py`、`tests/test_database_administration.py`、`tests/test_postgres_script.py`：补齐同步/异步 `no_parameters` 透传、SQLite/aiosqlite `do_execute_no_params` 事件、psycopg/pymysql/asyncmy/pymssql 离线占位符隔离与 PostgreSQL 词法拆分/预检脱敏/`--dry-run` 一致性测试，并同步修正既有测试桩 `FailingConnection` / `FakeConnection` 的 `exec_driver_sql` 关键字参数签名。
  - `docs/database.md`：更新 `Query / Exec` 章节的无参数字面量执行与 PostgreSQL 脚本拆分说明。
- **实测与未运行项**：`make check`、`make test`（608 passed + 33 skipped 集成用例；`scripts/test_agent.py` 46 passed）、`uv lock --check`、`git diff --check` 与改动模块覆盖率检查（`connection.py` 91.9%、`operations.py` 98.9%、合并 95.4%）全部通过；全仓离线 `make test cov=1` 为 85.78%（未达 `pyproject.toml` 全局 `fail_under = 90.0`，源于未改动的外部集成测试跳过模块），详见证验证报告 [docs/verification/20261224-postgres-literal-sql-and-script-splitting.md](../verification/20261224-postgres-literal-sql-and-script-splitting.md)。未执行真实外部数据库回归及 `git commit` / `git push`。
