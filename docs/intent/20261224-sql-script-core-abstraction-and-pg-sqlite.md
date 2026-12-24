# Intent / 意图：20261224-sql-script-core-abstraction-and-pg-sqlite

最后修改时间: 2026-12-24 10:47:00

## Review status / 审查状态

Accepted

## Background and goals / 背景与目标

- **背景**：在完成 `05808cc`（PostgreSQL 字面量 `%` 隔离与独立词法拆分）后，对全仓 SQL 脚本拆分链路与四方言进行对照分析，发现两类结构性与行为差距：
  1. **三套拆分实现混置且缺乏共享抽象**：`src/dbtalk/database/operations.py` 中并存 T-SQL `_tsql_batches`、PostgreSQL `_postgres_statements` 以及委托 `sqlparse.split` 的 MySQL/SQLite/通用分支，既没有按方言声明词法规则的统一模块，也增加了后续接入 MySQL `DELIMITER` 与移除 `sqlparse` 的维护成本。
  2. **PostgreSQL 与 SQLite 存在可复现的常用语法差距**：
     - **PostgreSQL**：当前词法拆分器未跟踪圆括号深度 `paren_depth` 与 PG 14+ SQL 标准函数/过程体 `BEGIN ATOMIC ... END`，导致 `CREATE RULE ... DO (stmt1; stmt2;)` 和 `CREATE FUNCTION/PROCEDURE ... LANGUAGE SQL BEGIN ATOMIC ...; RETURN ...; END;` 被误切；此外，独立 `END [WORK|TRANSACTION]`（PG 中等价于 `COMMIT`）与 `COMMIT/ROLLBACK TRANSACTION` 未纳入剥离，而带选项的顶层事务语句（如 `BEGIN ISOLATION LEVEL SERIALIZABLE`、`BEGIN READ ONLY`、`COMMIT AND CHAIN`）未被显式拦截，容易在单事务执行中引发语义丢失或首尾失衡。
     - **SQLite**：当前仍委托 `sqlparse.split`，存在与 PostgreSQL 完全同源的反斜杠引号切崩缺陷（SQLite 遵循标准单引号，仅 `''` 转义、`\` 为字面字符，例如 `UPDATE t SET c = '$\alpha\'' + b; c'; SELECT 1;` 会被 `sqlparse` 切崩成 3 段残片）；且未在建连前对未闭合字面量/注释或带选项的 `BEGIN DEFERRED/IMMEDIATE/EXCLUSIVE` 做统一预检与脱敏。
- **目标（三阶段路线图中的阶段 1）**：
  1. 抽出独立模块 `src/dbtalk/database/scripts.py`，建立「方言词法规格表 `DialectScriptSpec` + 统一单遍词法扫描器 + 轻量结构感知切分器（`paren_depth` / `block_depth`）+ 统一顶层事务控制策略」的可复用抽象，且不引入重量级解析依赖（不引入 `pglast` / `sqlglot`）。
  2. 将 `mssql`、`postgresql`、`sqlite` 三个同属标准单引号家族的方言统一收口到 `scripts.py`：保持 `mssql` 行为零回归，消除 PostgreSQL 上述已知差距，并彻底修复 SQLite 同源脚本拆分缺陷。
  3. 确立并落地单事务脚本执行器的主流事务控制语义：**无选项顶层事务起止语句安全剥离 + 事务内保存点（`SAVEPOINT` / `RELEASE` / `ROLLBACK TO`）原样保留 + 带选项顶层事务语句建连前 fail-fast 拒绝（零 SQL 回显）**（SQL Server 按既有契约保持原样透传）。
- **约束**：
  - 不新增外部依赖；本阶段不移除 `sqlparse`（留待阶段 2 完成 MySQL 与阶段 3 收口无 DSN 通用预览后再卸载）。
  - 不改动 `connection.py` 的无参数 `%` 隔离、`export`/`import`、备份恢复或 `mysql` / `dialect=None` 的既有拆分行为。
  - 词法错误与事务选项预检错误均在建连前抛出 `DatabaseOperationError`，且面向用户的错误信息绝不回显原始 SQL 片段或凭据。

## Scope / 范围

- **本阶段纳入（阶段 1 / Conflua `T1`）**：
  - 新建 `src/dbtalk/database/scripts.py`：封装 `DialectScriptSpec`、统一 Tokenizer、未闭合语法预检、`paren_depth` / `block_depth` 语句切分与事务控制分类；实现 `mssql`、`postgresql`、`sqlite` 三个方言规格，并暂留 `mysql` / `None` 的 `sqlparse` 桥接入口。
  - 瘦身 `src/dbtalk/database/operations.py`：委托并继续导出 `sql_script_statements`，保持所有既有调用方与公开签名兼容。
  - 测试：新增 `tests/test_sqlite_script.py`，扩展 `tests/test_postgres_script.py`，保持 `tests/test_mssql_script.py` 与 `tests/test_database_operations.py` 全量回归通过。
  - 文档：同步更新 `docs/database.md` 中 PostgreSQL、SQLite 脚本拆分规则及单事务控制语句边界说明。
- **明确不纳入本阶段（归属后续独立 Flow）**：
  - **阶段 2（Conflua `T2`）**：MySQL 独立词法拆分器、`DELIMITER` 客户端指令支持与 MySQL 复合语句块。
  - **阶段 3（Conflua `T3`）**：无 DSN 通用预览（`dialect=None`）收口到 `scripts.py` 并全仓移除 `sqlparse` 依赖。
  - 不新增 `--no-transaction` / `--autocommit` 模式；不支持 PostgreSQL `psql` 元命令（`\i`、`\set`、`COPY ... FROM stdin`）、`standard_conforming_strings = off` 或 SQLite `.read` 等 CLI 点命令。

## Acceptance criteria / 验收标准

- **A01（统一抽象与模块边界）**：脚本拆分核心逻辑独立收敛在 `src/dbtalk/database/scripts.py`，由声明式 `DialectScriptSpec` 驱动统一 Tokenizer 与切分器；`operations.py` 保留 `sql_script_statements` 兼容入口；`mssql` 既有 33 项脚本测试与全部执行测试零回归；`mysql` 与 `dialect=None` 保持阶段 1 前既有行为不变。
- **A02（PostgreSQL 结构与常见差距清零）**：`sql_script_statements(script, dialect="postgresql")` 除完整保留既有词法能力（`'...'`、`E'...'`/`e'...'`、`$$...$$`/`$tag$...$tag$`、`"..."`、`--`、嵌套 `/* ... */`、BOM/CRLF）外，新增正确处理：
  - 圆括号内分号不切分（例如 `CREATE RULE r AS ON INSERT TO t DO ALSO (INSERT INTO a VALUES (1); INSERT INTO b VALUES (2)); SELECT 1;`）；
  - PG 14+ SQL 标准函数/过程体 `CREATE [OR REPLACE] FUNCTION/PROCEDURE ... BEGIN ATOMIC ...; RETURN ...; END;`（含内部 `CASE ... END` 表达式、多个分号语句、以及 `t.end` 成员访问不误递减深度），且不与顶层事务 `BEGIN;` 冲突。
- **A03（SQLite 同源修复与完整词法/触发器支持）**：`sql_script_statements(script, dialect="sqlite")` 正确处理：
  - 标准单引号中反斜杠为字面字符、仅 `''` 转义（例如 `UPDATE t SET c = '$\alpha\'' + b; c'; SELECT 1;` 拆分为 2 条完整语句，并可在真实 SQLite 内存库经 `dbtalk exec --file` 端到端执行成功）；
  - 双引号 `"..."`（`""` 转义）、反引号 `` `...` ``（`` `` `` 转义）与方括号 `[...]`（按真实 SQLite 规则遇首个 `]` 闭合，不把 `]]` 视为转义）标识符内的分号不切分；
  - `--` 行注释与**非嵌套** `/* ... */` 块注释（如 `/* outer /* inner */ SELECT 1;` 正确识别为 `SELECT 1`）；
  - `CREATE [TEMP|TEMPORARY] TRIGGER [IF NOT EXISTS] ... [WHEN ...] BEGIN ...; ...; END;`（含体内部 `CASE ... END` 与 `WHEN` 子句中的 `CASE ... END`）保持为单条完整语句；
  - SQLite `--dsn sqlite:///... --file ... --dry-run` 与实际执行拆分结果完全一致且不建连。
- **A04（主流单事务控制策略落地）**：在 `postgresql` 与 `sqlite` 下：
  - 无选项顶层事务起止语句（`BEGIN`、`BEGIN WORK`、`BEGIN TRANSACTION`、`START TRANSACTION`、`START TRANSACTION WORK`、`COMMIT`、`COMMIT WORK`、`COMMIT TRANSACTION`、`ROLLBACK`、`ROLLBACK WORK`、`ROLLBACK TRANSACTION`、`END`、`END WORK`、`END TRANSACTION`）均被安全剥离；
  - 事务内保存点语句（`SAVEPOINT sp`、`RELEASE [SAVEPOINT] sp`、`ROLLBACK [WORK|TRANSACTION] TO [SAVEPOINT] sp`）原样保留执行；
  - 带选项或改变事务语义的顶层事务语句（如 PG `BEGIN ISOLATION LEVEL SERIALIZABLE`、`BEGIN READ ONLY`、`START TRANSACTION READ ONLY`、`COMMIT AND CHAIN`、`COMMIT PREPARED 'x'`、`ROLLBACK AND NO CHAIN`、`END AND CHAIN`；SQLite `BEGIN DEFERRED`、`BEGIN IMMEDIATE`、`BEGIN EXCLUSIVE`）在建连前即抛出 `DatabaseOperationError`（零 SQL 回显）；
  - `mssql` 继续原样保留所有显式事务语句。
- **A05（统一未闭合预检与脱敏）**：`postgresql`、`sqlite`、`mssql` 遇到未闭合单引号、双引号、反引号（SQLite）、方括号（SQLite/MSSQL）、转义串（PG）、美元引号（PG）或块注释时，均在创建数据库引擎前抛出带方言前缀的 `DatabaseOperationError`，且错误消息与 CLI 输出不包含原始 SQL 敏感文本。
- **A06（文档与质量门禁）**：`docs/database.md` 同步反映 PostgreSQL/SQLite 脚本拆分规则与事务选项限制；`make check`（`ruff format --check`、`ruff check`、`mypy --strict`）、`make test`、`uv lock --check`、`git diff --check` 全量通过，改动模块（`scripts.py`、`operations.py`）覆盖率 ≥ 90%，无新增外部依赖。

## Workload and decomposition / 工作量与拆分

- 本次四方言彻底收口拆分为 3 个独立 `/conflua:flow` 阶段并登记在 Conflua 频道 `0SMER3TEM0D2B` 流程任务中（`T1 -> T2 -> T3`），本意图文档仅对应 **阶段 1（`T1`）**，自身结构紧凑、聚焦 `scripts.py` / `operations.py` 及配套测试与文档，不再在阶段 1 内二级拆分 `docs/task/`。

## Questions and decisions / 未决问题与决定

1. **采用轻量声明式词法+结构切分器而非 `pglast` / `sqlglot`**：零新增依赖、规避原生 C 扩展跨平台与 PyInstaller 打包成本，同时通过 `paren_depth` 与按方言精确触发的 `block_depth` 消除主要常用场景差距。
2. **单事务执行器对顶层事务控制语句的三分类策略**：无选项剥离 + 保存点保留 + 带选项 fail-fast 拒绝（且实测确认真实 `sqlite3` 与 PostgreSQL 均将独立 `END` / `END TRANSACTION` 视为 `COMMIT` 别名，故两者均启用 `end_is_commit_alias=True`）；SQL Server 维持既有原样透传约定。
3. **SQLite 方括号与块注释按真实 `sqlite3` 引擎语义实现**：经本机 Python `sqlite3` 实测确认，SQLite 块注释**不嵌套**（`/* outer /* inner */ SELECT 1` 合法），且 `[...]` 标识符不支持 `]]` 转义（遇首个 `]` 即闭合），因此 `DialectScriptSpec` 显式区分 `bracket_escape_double`（MSSQL `True`，SQLite `False`）与 `nested_block_comments`（PG/MSSQL `True`，SQLite `False`）。

## Risks and review / 风险与审查记录

- **风险**：
  - `CREATE TRIGGER` / `BEGIN ATOMIC` 的 `block_depth` 仅针对 `WORD` token 触发，需用参数化单测覆盖引号内关键字、成员访问（`t.end` / `t.case`）、注释中关键字以及 `WHEN (CASE ... END) BEGIN ... END` 边界，防止误增/误减深度。
  - `sqlite` 从 `sqlparse.split` 切换至标准单引号规则后，原本不符合真实 SQLite 语法的 `\'` 转义写法（如旧测试中 `SELECT 'a\'b;c';`）将按真实 SQLite 语义触发未闭合引号预检；需在测试与文档中明确说明。
- **授权与来源**：用户在 Conflua 频道 `0SMER3TEM0D2B` 消息 `seq: 9` 选定路径 2 与分阶段实施，消息 `seq: 11` 明确接受三类事务控制策略与三阶段拆分规划，消息 `seq: 13` 授权 `/conflua:lead` 拉起 `开发` 与 `验收` 推进协作。状态已置为 `Accepted`，进入 Implementation 阶段。
