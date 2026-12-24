# Plan / 计划：20261224-sql-script-core-abstraction-and-pg-sqlite

最后修改时间: 2026-12-24 10:47:00

## Review status / 审查状态

Accepted

## Intent basis / 意图依据

- 意图文档：[docs/intent/20261224-sql-script-core-abstraction-and-pg-sqlite.md](../intent/20261224-sql-script-core-abstraction-and-pg-sqlite.md)
- 覆盖验收标准：`A01`–`A06`
- 关联 Conflua 频道任务：`T1`（`0SMF1316M0DGC`，后续依赖任务 `T2`、`T3` 归属独立 Flow）

## Technical decisions / 技术设计与决策

### 1. 独立脚本拆分模块与声明式规格（`src/dbtalk/database/scripts.py`）

将脚本拆分从 `operations.py` 抽离到独立模块 `src/dbtalk/database/scripts.py`，按三层轻量结构组织：

- **第 1 层：`DialectScriptSpec`（纯声明式配置）**

  ```python
  @dataclass(frozen=True)
  class DialectScriptSpec:
      name: str
      nested_block_comments: bool
      escape_string_prefix: bool = False
      dollar_quotes: bool = False
      bracket_identifiers: bool = False
      bracket_escape_double: bool = False
      backtick_identifiers: bool = False
      batch_separator: Literal["semicolon", "go"] = "semicolon"
      strip_transaction_control: bool = True
      end_is_commit_alias: bool = False
      block_mode: Literal["none", "pg_atomic", "sqlite_trigger"] = "none"
  ```

  本阶段内置 3 个方言规格（为阶段 2 `mysql` 预留清晰扩展槽，不提前写死未使用的 MySQL 代码）：
  - `_POSTGRES_SPEC`：`nested_block_comments=True`, `escape_string_prefix=True`, `dollar_quotes=True`, `strip_transaction_control=True`, `end_is_commit_alias=True`, `block_mode="pg_atomic"`。
  - `_SQLITE_SPEC`：`nested_block_comments=False`, `bracket_identifiers=True`, `bracket_escape_double=False`, `backtick_identifiers=True`, `strip_transaction_control=True`, `end_is_commit_alias=True`, `block_mode="sqlite_trigger"`。
  - `_MSSQL_SPEC`：`nested_block_comments=True`, `bracket_identifiers=True`, `bracket_escape_double=True`, `batch_separator="go"`, `strip_transaction_control=False`, `end_is_commit_alias=False`, `block_mode="none"`。
  - `dialect in {None, "mysql"}`：阶段 1 暂通过 `_legacy_sqlparse_statements` 保持既有 `sqlparse.split` 行为不变，待阶段 2 / 阶段 3 依次替换并移除 `sqlparse`。

- **第 2 层：统一单遍词法扫描器（`_tokenize(script, spec) -> list[_ScriptToken]`）**
  - `_ScriptToken(kind: Literal["word", "quoted", "symbol"], text: str, upper: str, start: int, end: int)`。
  - 统一处理：
    - 空白与 BOM `\ufeff` 跳过；
    - `--` 行注释扫描至 `\n` 或 EOF；
    - `/* ... */` 块注释：当 `spec.nested_block_comments=True` 时走嵌套深度扫描，为 `False`（SQLite）时走首个 `*/` 闭合扫描；未闭合统一抛 `DatabaseOperationError(f"{spec.name} SQL file contains an unterminated comment")`；
    - PostgreSQL `E'...'` / `e'...'`（仅 `spec.escape_string_prefix=True` 且前字符非标识符续字符）：支持 `\` 逃逸与 `''` 转义；未闭合抛 `DatabaseOperationError(f"{spec.name} SQL file contains an unterminated quoted value")`；
    - 单引号 `'...'`、双引号 `"..."`、反引号 `` `...` ``（`spec.backtick_identifiers`）统一按“重复定界符转义、反斜杠为字面字符”扫描；
    - 方括号 `[...]`（`spec.bracket_identifiers`）：当 `spec.bracket_escape_double=True`（MSSQL）时 `]]` 视为转义，为 `False`（SQLite）时遇首个 `]` 即闭合；未闭合统一抛 `unterminated quoted value`；
    - 美元引号 `$$...$$` / `$tag$...$tag$`（`spec.dollar_quotes=True`）：合法标签首字符非数字、支持非 ASCII 标识符字符，精确查找闭合 tag；未闭合抛 `DatabaseOperationError(f"{spec.name} SQL file contains an unterminated dollar-quoted value")`；
    - 标识符词法：MSSQL 保留 `@` / `#` / `$` 标识符字符集以 100% 兼容原有 `_TSQL_WORD` 语义（如 `:r` / `!!` / `$(var)` / `GO` / `#temp`）；PostgreSQL / SQLite 使用标准标识符起始/续字符（PG 含 `$` 为续字符，避免 `a$b$c` 误触美元引号）。
  - 全部预检错误均使用固定英文模板，**严禁拼接任何用户 SQL 片段**。

- **第 3 层：按方言模式的语句/批次切分器**
  - **`batch_separator == "go"`（MSSQL）**：复用既有 `_tsql_batches` 规则（校验行首 `:` / `!`、`$(`、`GO n`、独立行 `GO` 切分与空批次过滤），直接使用统一 `_tokenize(script, _MSSQL_SPEC)` 产出的 token 列表，消除重复扫描且保持行为 100% 一致。
  - **`batch_separator == "semicolon"`（PostgreSQL & SQLite）**：遍历 `_tokenize(script, spec)` 产出的 token，维护单句状态：
    1. **圆括号深度 `paren_depth`**：遇到 `symbol == "("` 递增；遇到 `symbol == ")"` 时 `paren_depth = max(0, paren_depth - 1)`。当 `paren_depth > 0` 时，`;` 不触发语句切分（直接解决 PG `CREATE RULE ... DO (a; b)` 与括号内子句）。
    2. **复合语句块深度 `block_depth`**：
       - **PostgreSQL（`block_mode == "pg_atomic"`）**：
         - 仅在遇到相邻两个 `word` token 依次为 `BEGIN` 与 `ATOMIC`（且前一个非空白 token 非 `.`）时，进入/递增 `block_depth += 1`（顶层 `BEGIN;` / `BEGIN TRANSACTION;` 绝不会误触发）；
         - 当 `block_depth > 0` 时，遇到独立 `word == "CASE"`（前 token 非 `.`）则 `block_depth += 1`；遇到独立 `word == "END"`（前 token 非 `.`）则 `block_depth -= 1`。
       - **SQLite（`block_mode == "sqlite_trigger"`）**：
         - 语句起始前 2–3 个 `word` token 匹配 `CREATE TRIGGER` / `CREATE TEMP TRIGGER` / `CREATE TEMPORARY TRIGGER` 时，置 `expect_trigger_begin = True`；
         - 在 `expect_trigger_begin=True` 且 `paren_depth == 0` 时遇到首个独立 `word == "BEGIN"`（前 token 非 `.`）进入触发器体：`block_depth = 1`、`expect_trigger_begin = False`（此前的 `WHEN (CASE ... END)` 期间 `block_depth == 0`，不受干扰）；
         - 当 `block_depth > 0` 时，遇到独立 `word == "CASE"`（前 token 非 `.`）则 `block_depth += 1`；遇到独立 `word == "END"`（前 token 非 `.`）则 `block_depth -= 1`。
       - 当 `paren_depth == 0 and block_depth == 0` 且遇到顶层 `symbol == ";"` 时，切分并结算当前语句，重置单句状态（`paren_depth = 0`, `block_depth = 0`, `expect_trigger_begin = False`）。
    3. **单句结算与顶层事务控制分类（`_classify_transaction_control(tokens, spec)`）**：
       - 无有效 token → 忽略（空语句 / 纯注释）；
       - 仅当首 token 为 `kind == "word"` 且属于 `BEGIN` / `START` / `COMMIT` / `ROLLBACK` /（`spec.end_is_commit_alias` 时的 `END`）时判定：
         - **保存点保留**：`ROLLBACK [WORK | TRANSACTION] TO ...` → 归类为 `keep`（原样执行）；
         - **无选项剥离**：
           - `BEGIN` / `BEGIN WORK` / `BEGIN TRANSACTION`
           - `START TRANSACTION` / `START TRANSACTION WORK`
           - `COMMIT` / `COMMIT WORK` / `COMMIT TRANSACTION`
           - `ROLLBACK` / `ROLLBACK WORK` / `ROLLBACK TRANSACTION`
           - `END` / `END WORK` / `END TRANSACTION`（当 `spec.end_is_commit_alias=True`）
           → 归类为 `strip`（跳过）；
         - **带选项拒绝**：其余以 `BEGIN`、`START TRANSACTION`、`COMMIT`、`ROLLBACK` 或（启用别名时的）`END` 开头的顶层语句 → 抛出 `DatabaseOperationError(f"{spec.name} SQL files do not support transaction control options in single-transaction execution")`（零 SQL 回显）；
       - 非事务控制语句与保存点语句 → 截取 `[statement_start:end]` 并去除首尾空白与顶层 BOM `\ufeff`，加入结果。

### 2. `src/dbtalk/database/operations.py` 与调用方兼容

- `operations.py` 移除内联的 `_tsql_*` / `_postgres_*` / `_significant_sql` / `sqlparse` 直接实现，改为从 `.scripts` 导入并对外保持 `sql_script_statements` 名称与签名完全不变。
- `cli.py` 无需修改：`exec --file --dry-run` 与 `execute_sql_file_from_dsn` 均已将 `dialect=parsed.dialect` 传入 `sql_script_statements`。

### 3. 文档同步（`docs/database.md`）

- 更新 `Query / Exec` 章节：
  - 说明 PostgreSQL（含 `CREATE RULE` 括号体与 PG 14+ `BEGIN ATOMIC ... END`）与 SQLite（标准单引号、反引号/方括号/双引号标识符、非嵌套块注释与 `CREATE TRIGGER ... BEGIN ... END`）均使用各自方言词法拆分器并在建连前校验未闭合构造；
  - 明确单事务脚本执行对顶层事务控制语句的三分类契约（无选项剥离含 PG/SQLite `END`、保存点保留、带选项在建连前拒绝；SQL Server 保持原样透传）。

### 4. 回退策略

- 抽象收敛在新增单文件 `src/dbtalk/database/scripts.py` 与 `operations.py` 瘦身转发，无配置/Schema/依赖变更，如需回退可整提交撤回。

## Implementation steps / 实施步骤

1. **创建 `src/dbtalk/database/scripts.py` 并瘦身 `src/dbtalk/database/operations.py`**
   - 文件：`src/dbtalk/database/scripts.py`、`src/dbtalk/database/operations.py`
   - 完成条件：落地 `DialectScriptSpec`、统一 Tokenizer、`mssql`/`postgresql`/`sqlite` 切分器、`paren_depth` / `block_depth` 及事务控制三分类策略；`mysql` / `None` 暂保 `sqlparse` 桥接；`operations.py` 兼容导出 `sql_script_statements`。
2. **扩展 PostgreSQL 测试并新增 SQLite 专项脚本测试**
   - 文件：`tests/test_postgres_script.py`、`tests/test_sqlite_script.py`
   - 完成条件：
     - 覆盖 PostgreSQL `CREATE RULE ... DO (a; b)`、PG 14+ `BEGIN ATOMIC ... END`（含 `CASE ... END` 与 `t.end`）、`END [WORK|TRANSACTION]` / `COMMIT TRANSACTION` / `ROLLBACK TRANSACTION`、`ROLLBACK TO SAVEPOINT` 及带选项事务语句 fail-fast 脱敏预检；
     - 新增 `tests/test_sqlite_script.py` 覆盖 SQLite `'$\alpha\'' + b; c'` 拆分与真实 SQLite 内存库端到端 `exec --file` 执行、`"..."`/`` `...` ``/`[...]`（含 `[a]]` 非转义语义）、非嵌套 `/* ... */`、`CREATE [TEMP|TEMPORARY] TRIGGER ... [WHEN (CASE ... END)] BEGIN ...; END;`、保存点与 `BEGIN DEFERRED/IMMEDIATE/EXCLUSIVE` fail-fast、未闭合预检脱敏、`--file --dry-run` 一致性；
     - `tests/test_mssql_script.py` 与 `tests/test_database_operations.py` 零回归。
3. **更新手册并完成全量门禁与验证收口**
   - 文件：`docs/database.md`、`docs/verification/20261224-sql-script-core-abstraction-and-pg-sqlite.md`
   - 完成条件：`make check`、`make test`、`uv lock --check`、`git diff --check` 与改动模块覆盖率（≥ 90%）全通过，产出验证报告。

## Tasks and dependencies / 任务拆解与依赖

本阶段（阶段 1）作为独立 Flow 对应频道任务 `T1`；整体三阶段任务依赖链维护在 Conflua 频道 `0SMER3TEM0D2B`「流程」页签：

- 方案修订与授权依据：初版 `Draft`，工作目录 `/Users/hui/Documents/SourceCodes/dbtalk`（基线 `develop @ 05808cc`），源自 Conflua 频道 `0SMER3TEM0D2B` 消息 `seq: 9` 与 `seq: 11`。

| 阶段 | 频道任务 | 独立 Flow 意图/计划文档 | 直接前置依赖 | 预期交付与验收归属 |
| --- | --- | --- | --- | --- |
| 阶段 1（本计划） | `T1`（`0SMF1316M0DGC`） | `20261224-sql-script-core-abstraction-and-pg-sqlite` | 无 | `scripts.py` 抽象 + `mssql`/`postgresql`/`sqlite` 收口（`A01`–`A06`） |
| 阶段 2（后续 Flow） | `T2`（`0SMF1AYZM0EBT`） | `20261224-mysql-script-splitter-and-delimiter`（待起草） | `T1` | MySQL 词法规格 + `DELIMITER` + 复合块与测试 |
| 阶段 3（后续 Flow） | `T3`（`0SMF1BVH80DE8`） | `20261224-generic-script-preview-and-remove-sqlparse`（待起草） | `T2` | 无 DSN 通用预览收口 + 移除 `sqlparse` 依赖 |

## Checks and review / 检查与审查记录

- **必跑门禁**：
  - `make check`（`ruff format --check`、`ruff check`、`mypy --strict`）
  - `make test`（全量单测 + `scripts/test_agent.py`）
  - 改动模块覆盖率：`uv run --locked --no-sync pytest --cov=dbtalk.database.scripts --cov=dbtalk.database.operations --cov-report=term-missing tests/test_database_operations.py tests/test_postgres_script.py tests/test_sqlite_script.py tests/test_mssql_script.py`（确保 ≥ 90%）
  - `uv lock --check` 与 `git diff --check`
- **审查结论**：已按用户在 Conflua 频道 `0SMER3TEM0D2B`（`seq: 11`、`seq: 13`）的确认与 `/conflua:lead` 统筹授权置为 `Accepted`，经 `@开发`（`T4`）实施、`@验收`（`T5`）独立审查及统筹收口 2 项建议优化后全部门禁通过，详见 [验证报告](../verification/20261224-sql-script-core-abstraction-and-pg-sqlite.md)。
