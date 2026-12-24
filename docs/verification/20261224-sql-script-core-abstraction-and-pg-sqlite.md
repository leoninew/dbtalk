# Verification / 验证：20261224-sql-script-core-abstraction-and-pg-sqlite

最后修改时间: 2026-12-24 11:00:30

## Review status / 审查状态

Accepted

## Scope and integration / 范围与集成

- **基线与依据**：工作目录 `/Users/hui/Documents/SourceCodes/dbtalk`，基线 `develop @ 05808cc`，对照已接受的 [Intent](../intent/20261224-sql-script-core-abstraction-and-pg-sqlite.md)（`A01`–`A06`）与 [Plan](../plan/20261224-sql-script-core-abstraction-and-pg-sqlite.md) 执行独立代码审查、边界对抗测试与全量门禁复验（对应 Conflua 任务 `T5`，父任务 `T1`）。
- **实际变更范围核对**：
  - **新增**：`src/dbtalk/database/scripts.py`、`tests/test_sqlite_script.py`（26 项用例）、本验证报告 `docs/verification/20261224-sql-script-core-abstraction-and-pg-sqlite.md`（以及前置 `Accepted` 意图与计划文档）。
  - **修改**：`src/dbtalk/database/operations.py`（移除内联拆分实现并通过 `from .scripts import sql_script_statements as sql_script_statements` 保持兼容导出）、`tests/test_postgres_script.py`（扩展至 29 项用例）、`docs/database.md`。
  - **未触碰范围确认**：`pyproject.toml`、`uv.lock`、`src/dbtalk/database/connection.py`、`src/dbtalk/database/cli.py`、全部 `export`/`import` 传输模块，以及 `mysql` / `dialect=None` 的既有 `sqlparse` 桥接行为均未改动。
- **抽象与代码审查结论**：
  - `scripts.py` 按三层结构（`DialectScriptSpec` + 统一 `_tokenize` + `_tsql_batches`/`_semicolon_statements` 与 `_classify_transaction_control`）收敛 `mssql`、`postgresql`、`sqlite`，设计清晰，无生产死代码（覆盖率仅剩 `scripts.py:100` 旧桥接空段兜底与 `scripts.py:209->222` 面向阶段 2/3 预留的 `block_mode == "none"` 分支）。
  - 逐行比对重构前后 `_tsql_batches`，确认 BOM、行首 `GO` 与同行注释、空/纯分号批次、`[a]]b]` 双转义、`$(var)` 与行首 `:`/`!` SQLCMD 拒绝逻辑完全一致，且消除了原实现对每个批次的二次词法扫描。
  - 无阻断性缺陷；独立对抗复核与手册审读提出的 2 项高/中优建议优化已由统筹补修并通过全量复验（详见下方「风险与结论」）。

## Acceptance results / 验收结果

| 验收 ID | 结果 | 证据或未满足原因 |
| --- | --- | --- |
| A01 | 通过 | 脚本拆分逻辑已收敛至 `src/dbtalk/database/scripts.py`，由 `DialectScriptSpec` 驱动统一单遍词法扫描与切分；`operations.py` 保持 `sql_script_statements` 兼容导出；`tests/test_mssql_script.py` 33 项与 `tests/test_mssql_execution.py` 12 项全通过，额外对抗用例核对 BOM/注释/`[a]]b]`/SQLCMD 零回归；`mysql` 与 `dialect=None` 经 `test_legacy_sqlparse_dialects_keep_existing_splitting` 与 `tests/test_database_operations.py`（43 项）验证行为不变。 |
| A02 | 通过 | `tests/test_postgres_script.py` 29 项全通过，覆盖既有词法能力（`'...'`、`E'...'`/`e'...'`、`$$...$$`/`$tag$...$tag$`、`"..."`、`--`、嵌套 `/* ... */`、BOM/CRLF）及新增结构：`CREATE RULE ... DO ALSO (a; b)` 括号保护（含规则体尾分号前接 `)` 与多余 `)` 下界钳制）；PG 14+ `BEGIN ATOMIC ... END`（含空体 `BEGIN ATOMIC END`、`BEGIN /* body */ ATOMIC`、`BEGIN\nATOMIC`、参数默认 `CASE ... END`、体内嵌套 `CASE ... END`、嵌套 `BEGIN ATOMIC`、`AS end`/`AS case` 别名、`t.end`/`t.case`/`t.begin ATOMIC` 成员访问及引号内字面量），不与顶层 `BEGIN;` 冲突。 |
| A03 | 通过 | `tests/test_sqlite_script.py` 26 项全通过并经本机真实 `sqlite3` 引擎交叉验证：标准单引号反斜杠为字面字符（`UPDATE t SET c = '$\alpha\'' + b; c'; SELECT 1;` 正确拆分为 2 条并在内存 SQLite 经 `dbtalk exec --file` 端到端写入原值 `$\alpha\' + b; c`）；`"..."`（`""` 转义、`\` 字面）、`` `...` ``（`` `` `` 转义、`\` 字面）、`[...]`（遇首个 `]` 闭合，不把 `]]` 视为转义，与真实 `sqlite3` 一致）、`--` 与非嵌套 `/* outer /* inner */` 块注释均准确；`CREATE [TEMP\|TEMPORARY] TRIGGER [IF NOT EXISTS] ... [WHEN ...] BEGIN ...; END;`（含 `WHEN` 内无/有括号 `CASE ... END`、体内嵌套 `CASE ... END`、未加引号 `end` 列名与 `AS end` 别名）全部在真实 `sqlite3` 内存库执行验证通过；`--dsn`/`--dsn-env` 下 `exec --file --dry-run` 与执行拆分完全一致且不建连。 |
| A04 | 通过 | PostgreSQL 与 SQLite 下全部 14 种无选项顶层事务起止语句（`BEGIN`/`COMMIT`/`ROLLBACK`/`END` 各自无后缀/`WORK`/`TRANSACTION` 及 `START TRANSACTION [WORK]`）安全剥离（含注释隔开变体）；保存点语句（`SAVEPOINT`、`RELEASE [SAVEPOINT]`、`ROLLBACK [WORK\|TRANSACTION] TO [SAVEPOINT]`）原样保留并在 SQLite 内存库端到端验证回滚保存点生效；带选项顶层事务语句（PG `BEGIN ISOLATION LEVEL ...`/`BEGIN READ ONLY`/`START TRANSACTION READ ONLY`/`COMMIT\|ROLLBACK\|END AND [NO] CHAIN`/`COMMIT\|ROLLBACK PREPARED ...`/独立 `BEGIN ATOMIC ... END`，SQLite `BEGIN DEFERRED\|IMMEDIATE\|EXCLUSIVE [TRANSACTION]`/`COMMIT\|ROLLBACK\|END AND ...`，以及文件末尾无分号的带选项事务语句）均在建连前抛 `DatabaseOperationError` 且零 SQL 回显；`mssql` 继续原样透传显式事务语句。 |
| A05 | 通过 | `tests/test_postgres_script.py`（10 项参数化）、`tests/test_sqlite_script.py`（11 项参数化）与 `tests/test_mssql_script.py`（未闭合引号/方括号/注释及脱敏用例）验证三方言遇到未闭合单引号、双引号、反引号、方括号、转义串、美元引号或块注释时均在 `create_engine` 前抛出带方言前缀的 `DatabaseOperationError`，且 `format_cli_error` 与 CLI `--dry-run` 输出均不回显原始 SQL 敏感文本。 |
| A06 | 通过 | `docs/database.md` 已同步更新 PostgreSQL/SQLite 词法拆分规则与单事务控制三分类契约，并按验收意见完成读者视角与精准度打磨；全部必跑门禁与改动模块覆盖率（99.01%，≥ 90%）均实跑通过，无新增外部依赖（见下表）。 |

## Check results / 检查结果

| 命令或检查 | 实际结果或未运行原因 |
| --- | --- |
| `make check`（`ruff format --check` / `ruff check` / `mypy` strict） | **通过**（退出码 0）：83 files already formatted；Ruff All checks passed；Mypy 85 source files 无问题。 |
| `make test` | **通过**（退出码 0）：主套件 `646 passed, 33 skipped`（0 warnings，2.09s）；`scripts/test_agent.py` `46 passed`（0.68s）。 |
| `uv run --locked --no-sync pytest --cov=dbtalk.database.scripts --cov=dbtalk.database.operations --cov-report=term-missing tests/test_database_operations.py tests/test_postgres_script.py tests/test_sqlite_script.py tests/test_mssql_script.py` | **通过**（退出码 0，131 passed，0.69s）：`src/dbtalk/database/scripts.py` **99.4%**（323 stmts, 1 miss: L100; 166 branches, 2 brpart: `209->222`）；`src/dbtalk/database/operations.py` **97.5%**（86 stmts, 3 miss: L119-120, L203; 32 branches, 0 brpart）；合计 **99.01%**（达标 ≥ 90.0%）。 |
| `uv lock --check && git diff --check` | **通过**（退出码 0）：Resolved 43 packages in 14ms，无依赖改动，无空白或行尾格式问题。 |
| 独立边界对抗与真实 `sqlite3` 交叉验证（离线 Python 脚手架） | **已完成**：交叉验证 18 组真实 `sqlite3` 词法与关键字行为、19 组 SQLite 触发器与保存点端到端执行、31 组 PostgreSQL `BEGIN ATOMIC`/`CREATE RULE`/事务控制/引号与 8 组 MSSQL 回归边界；所发现的未加引号 `end` 列名/别名边界已补修并通过复验。 |
| 真实外部 PostgreSQL / SQL Server / MySQL 实例回归 | **未运行**（按约束不连接真实外部数据库；SQLite 端到端执行仅使用本地进程内 `:memory:` 数据库）。 |

## Risks and conclusion / 风险与结论

- **阻断项**：**无**。对照已 `Accepted` 的 Intent（`A01`–`A06`）与 Plan，所有验收标准与必跑门禁均已满足。
- **验收建议收口情况**：
  1. **【已修平】触发器/函数体中未加引号的 `end` 列名与 `AS end`/`AS case` 别名边界**：在 `src/dbtalk/database/scripts.py` 增加 `_is_alias_target` 与 `_closes_compound_block`（`block_depth == 1` 时仅在 `paren_depth == 0` 且前一个有效 token 为 `;` 或 `pg_atomic` 的 `ATOMIC` 时闭合块），并在 `tests/test_postgres_script.py`、`tests/test_sqlite_script.py` 补充回归及真实 SQLite 内存库端到端用例，全量门禁复验通过。
  2. **【已修平】`docs/database.md` 用户手册措辞清理**：移除内部源码路径与第三方库名暴露，修正 SQLite `\'` 说明并明确区分 `START TRANSACTION [WORK]` 与其余 4 类事务控制语句变体。
  3. **【保留为已知低频边界】**：PostgreSQL 非保留字省略 `AS` 的极罕见写法 `SELECT begin atomic FROM t; SELECT 2;` 以及 PG 历史别名 `ABORT [WORK|TRANSACTION]` 留作记录备查，不做过度设计。
- **收口结论**：按用户分阶段验收提交授权（Conflua 频道 `0SMER3TEM0D2B` `seq: 15`），验证报告置为 `Accepted`，按 `/conflua:commit` 完成阶段 1 本地提交并进入阶段 2（`T2`）。
