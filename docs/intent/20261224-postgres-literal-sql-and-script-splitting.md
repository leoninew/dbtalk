# Intent / 意图：20261224-postgres-literal-sql-and-script-splitting

最后修改时间: 2026-12-24 10:12:00

## Review status / 审查状态

Accepted

## Background and goals / 背景与目标

- **触发背景**：在 K12 AI Publishing OS 教材与文档节点正文回填测试库（PostgreSQL，`postgresql+psycopg`）过程中，使用 `dbtalk query` 与 `dbtalk exec --file` 暴露出两处通用 SQL 执行缺陷：
  1. **无参数字面量 SQL 中的裸 `%` 被 DBAPI 当作占位符解析而崩溃**：`DatabaseSession.query` / `execute` / `execute_literal` 及 `AsyncDatabaseSession.query` / `execute` 在未传 `parameters` 时直接调用 `connection.exec_driver_sql(statement)`，未传递 `execution_options={"no_parameters": True}`。SQLAlchemy `DefaultExecutionContext._init_statement` 仍向 `dialect.do_execute` 传入空参数容器（PostgreSQL `psycopg` 收到 `{}`、MySQL `pymysql`/`asyncmy` 收到 `()`），触发驱动进入占位符/格式串解析。执行合法 SQL（如 `SELECT '50%'`、`LIKE 'content_%'` 或正文包含 `%` 的 `UPDATE`）时，PostgreSQL 报 `psycopg.ProgrammingError: incomplete placeholder` / `only '%s', '%b', '%t' are allowed as placeholders`，MySQL `pymysql` 报 `TypeError: not enough arguments for format string`。
  2. **PostgreSQL SQL 脚本拆分错用 `sqlparse.split` 导致截断字面量**：`sql_script_statements` 仅对 `mssql` 实现独立词法分批（`_tsql_batches`），对 `postgresql` 仍委托 `sqlparse.split`。`sqlparse` 按类 MySQL 规则将普通单引号字符串中的 `\'` 识别为转义单引号，而 PostgreSQL 默认 `standard_conforming_strings = on` 下普通 `'...'` 中的 `\` 为字面反斜杠、仅 `''` 表示转义单引号。当脚本中出现诸如 `UPDATE t SET c = '$\alpha\'' + b; c'; SELECT 1;`（Markdown/LaTeX 含反斜杠加转义单引号且后接分号）时，`sqlparse.split` 将单条语句错切为残缺片段，导致 PostgreSQL 报 `SyntaxError: unterminated quoted string`；同类问题也影响 `sqlparse` 对 PostgreSQL 美元引号（`$$...$$` / `$tag$...$tag$`）及嵌套块注释（`/* ... /* ... */ ... */`）的处理。
- **目标**：
  1. 修复无参数字面量 SQL 执行链路，使 `query`、`exec --sql`、`exec --file` 及 Python 同步/异步客户端在无绑定参数时真正以「无参数字面量」方式直达数据库驱动，不再对裸 `%` 报错或改写 `%%`，与 [docs/database.md](../database.md) 已承诺的字面量执行语义一致。
  2. 为 `dialect == "postgresql"` 实现独立的 PostgreSQL 词法语句拆分器，严格遵循标准单引号、转义字符串 `E'...'`/`e'...'`、美元引号、双引号标识符、单行注释与嵌套块注释规则，同时保持事务控制语句过滤、`--dry-run` 一致性与错误脱敏。
- **约束**：
  - 不新增第三方依赖；仅使用现有 Python 标准库与 SQLAlchemy 能力。
  - 不改变传入 `--param` / `parameters` 时的 SQLAlchemy 命名绑定（`:name`）行为。
  - 不破坏既有 `mssql`（`_tsql_batches`）、`sqlite` 与 `mysql` 的脚本执行、导出导入与超时语义。
  - 词法错误与驱动异常不得在面向用户的报错中回显原始 SQL 文本或凭据。

## Scope / 范围

- **本轮纳入**：
  - `src/dbtalk/database/connection.py`：同步 `DatabaseSession`（`query` / `execute` / `execute_literal`）与异步 `AsyncDatabaseSession`（`query` / `execute`）的无参数字面量执行路径统一透传 `execution_options={"no_parameters": True}`（并在多方言下验证 `do_execute_no_params` 行为）。
  - `src/dbtalk/database/operations.py`：为 `sql_script_statements(..., dialect="postgresql")` 实现独立 PostgreSQL 词法扫描、语句拆分与有效语句判定（替代 PostgreSQL 路径上的 `sqlparse.split` 与 `_significant_sql`）。
  - `tests/`：补齐同步/异步无参数 `%` 回归测试、PostgreSQL 词法拆分与 `--file --dry-run` 一致性测试、未闭合字面量/注释预检与脱敏测试。
  - `docs/database.md`：按需补充 PostgreSQL SQL 脚本拆分与字面量执行说明。
- **明确不纳入**：
  - 不改动 `dbtalk export` / `dbtalk import`（JSONL 传输）与 `postgres` / `mysql` 备份恢复命令。
  - 不重写 MySQL 或 SQLite 的脚本拆分器（`dialect` 为 `mysql` / `sqlite` / `None` 时保持现有 `sqlparse.split` 行为，避免无依据改动既有方言）。
  - 不引入 PostgreSQL `psql` 元命令（如 `\i`、`\set`、`COPY ... FROM stdin` 交互流）支持。
  - 不兼容已弃用的 PostgreSQL `standard_conforming_strings = off` 非标准模式。

## Acceptance criteria / 验收标准

- **A01（无参数字面量 `%` 隔离 — 同步与 CLI）**：在 `postgresql+psycopg` 与 `mysql+pymysql` 上通过 `DatabaseClient.query` / `execute` / `execute_script` 以及 `dbtalk query` / `dbtalk exec --sql` / `dbtalk exec --file` 执行无参数 SQL（包含 `SELECT '50%'`、`LIKE 'content_%'`、`SELECT '100%%'`、正文含 `%s`/`%(x)s`/`%` 的 `UPDATE`）时，全部调用 `do_execute_no_params`（驱动收到 `params=None`），不触发占位符/格式串解析异常，且 `%%` 原样保留不被降格为单个 `%`；`sqlite` 与 `mssql` 无回归。
- **A02（无参数字面量 `%` 隔离 — 异步与带参契约保持）**：`AsyncDatabaseClient.query` / `execute` 无参数路径同样走 `no_parameters=True`；所有同步/异步客户端在传入非空 `parameters`（或 CLI `--param`）时，继续走 `text(statement)` 命名绑定，原有参数绑定与类型传递语义零变化。
- **A03（PostgreSQL 标准词法脚本拆分）**：`sql_script_statements(script, dialect="postgresql")` 正确处理以下结构并在顶层 `;` 处拆分：
  - 普通单引号 `'...'` 中反斜杠加转义单引号后接分号（如 `'$\alpha\'' + b; c'`）保持为单条完整语句；
  - `E'...'` / `e'...'` 转义字符串中的 `\\`、`\'`、`''` 与分号（且不误判标识符后缀 `e`，如 `SELECT name'...'` / `table_e`）；
  - 美元引号 `$$...$$` 与 `$tag$...$tag$`（含 `DO $$ BEGIN ...; END $$;`、`CREATE FUNCTION ... AS $fn$ ...; $fn$`）；
  - 双引号标识符 `"a;b""c"`、`-- ...` 行注释与嵌套块注释 `/* outer /* inner ; */ outer */`；
  - 顶层独立事务控制语句（`BEGIN` / `BEGIN TRANSACTION` / `START TRANSACTION` / `COMMIT` / `ROLLBACK` 及其 `WORK` 变体）继续被剥离，而美元引号/函数体/字符串内的 `BEGIN`/`COMMIT` 保持原样。
- **A04（预检失败与脱敏）**：PostgreSQL 脚本出现未闭合的单引号、转义字符串、美元引号、双引号标识符或块注释时，在创建数据库引擎前即抛出 `DatabaseOperationError`，且错误消息与 `format_cli_error` 输出不包含原始 SQL 内容。
- **A05（`--file --dry-run` 一致性）**：指定 PostgreSQL `--dsn` / `--dsn-env` 时，`dbtalk exec --file ... --dry-run` 与 `execute_sql_file_from_dsn` 使用完全一致的 PostgreSQL 拆分结果且不建立数据库连接；不传 DSN 的 `--dry-run` 保持通用行为。
- **A06（质量门禁与零回归）**：`make check`（`ruff format --check`、`ruff check`、`mypy` strict）与 `make test` 全量通过；无新增外部依赖，无凭据或敏感 SQL 泄漏。

## Workload and decomposition / 工作量与拆分

- 本变更聚焦 `src/dbtalk/database/connection.py` 与 `src/dbtalk/database/operations.py` 两个紧密相邻文件及配套单测，属于轻量单模块缺陷修复，采用单一 Intent + Plan + Verification 推进，无需拆分 `docs/task/` 子任务文档。

## Questions and decisions / 未决问题与决定

1. **无参数 `%` 修复方式：选 `execution_options={"no_parameters": True}` 而非 `statement.replace("%", "%%")`**
   - **依据**：实测 SQLAlchemy 2.x `Connection._exec_single_context` 会在 `not effective_parameters and context.no_parameters` 时调用 `dialect.do_execute_no_params(cursor, statement, context)`，直接执行 `cursor.execute(statement)`（无第二参数）；`psycopg` 与 `pymysql` 在 `params=None` 时均完全跳过占位符/格式串解析。相比手动替换 `% -> %%`，`no_parameters=True` 既不需要按方言分支转义，也不会破坏含 `%%` 的字面量，且同步覆盖 `postgresql+psycopg`、`mysql+pymysql`、`mysql+asyncmy`、`sqlite`、`mssql`。
2. **PostgreSQL 脚本拆分器的触发条件：仅 `dialect == "postgresql"` 启用，不改变 `dialect=None` / `mysql` / `sqlite`**
   - **依据**：MySQL 默认支持 `\'` 转义，与 PostgreSQL `standard_conforming_strings = on` 词法互斥；与现有 `dialect == "mssql"` 走 `_tsql_batches` 的设计保持一致，按已解析 DSN 方言分派最清晰且无跨方言副作用。
3. **无 DSN 时 `exec --file --dry-run` 行为**：维持既有设计（`dialect=None` 走通用拆分）；如需预览 PostgreSQL 专用拆分，调用方按文档约定传入 `--dsn` 或 `--dsn-env`（已在 `cli.py` 支持离线解析 DSN）。

## Risks and review / 风险与审查记录

- **风险**：
  - `mysql+asyncmy`、`sqlite+aiosqlite` 与 `mssql+pymssql` 在 `execution_options={"no_parameters": True}` 下的 `do_execute_no_params` 实现细节需在实施阶段逐一核对（确保所有支持驱动均接受单参数 `cursor.execute(statement)`）。
  - PostgreSQL 词法边界（如 `$1` 位置参数 vs `$tag$` 美元引号、`E'...'` 前导字符边界、BOM `\ufeff`、CRLF 行尾、注释后紧跟分号）若遗漏容易引发误判，需通过参数化单测全覆盖。
- **来源与记录依据**：源自 Conflua 频道 `0SM9K8F900F09`（K12 DEMO）消息 `seq: 35`（问题确认）与 `seq: 37`（用户明确指示在 `dbtalk` 中记录 `/conflua:flow` 任务）。已由用户在 Conflua 频道 `0SMER3TEM0D2B`（`messageSeq: 1`）审阅接受，状态更新为 `Accepted` 并进入 Implementation 与 Verification 阶段。
