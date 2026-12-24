# Plan / 计划：20261224-generic-script-preview-and-remove-sqlparse

最后修改时间: 2026-12-24 11:18:00

## Review status / 审查状态

Accepted

## Intent basis / 意图依据

- 意图文档：[docs/intent/20261224-generic-script-preview-and-remove-sqlparse.md](../intent/20261224-generic-script-preview-and-remove-sqlparse.md)
- 覆盖验收标准：`A01`–`A05`
- 关联 Conflua 频道任务：`T3`（`0SMF1BVH80DE8`，前置依赖 `T2` 已完成提交 `8bc26bc`）

## Technical decisions / 技术设计与决策

### 1. 无 DSN 通用预览规格 `_GENERIC_SPEC` 与卸载 `sqlparse`（`src/dbtalk/database/scripts.py`）

- 新增 `_GENERIC_SPEC`：

  ```python
  _GENERIC_SPEC = DialectScriptSpec(
      name="",
      nested_block_comments=True,
      dollar_quotes=True,
      backtick_identifiers=True,
      strip_transaction_control=True,
      end_is_commit_alias=False,
      block_mode="none",
  )
  ```

- 抽取小辅助 `_sql_file_subject(dialect_label: str, *, plural: bool = False) -> str`：
  - `dialect_label` 非空时返回 `f"{dialect_label} SQL files"` / `f"{dialect_label} SQL file"`（四具名方言错误消息零变化）；
  - `dialect_label` 为空（`_GENERIC_SPEC`）时返回 `"SQL files"` / `"SQL file"`，确保错误消息自然（`"SQL file contains an unterminated quoted value"`、`"SQL files do not support transaction control options in single-transaction execution"`），绝不出现 `" SQL file"` 多余空格。
- `sql_script_statements(script, dialect=None)`：
  - `spec = _SPECS[dialect] if dialect is not None else _GENERIC_SPEC`
  - 彻底删除 `import sqlparse`、`from sqlparse import tokens as sql_tokens`、`_LEGACY_TRANSACTION_CONTROL`、`_legacy_sqlparse_statements`、`_significant_sql` 及不再需要的 `Callable`/`Iterator`/`cast` 导入。

### 2. 依赖清理与离线锁刷新（`pyproject.toml`、`uv.lock`）

- 从 `pyproject.toml` `[project].dependencies` 删除 `"sqlparse>=0.5,<0.6",`。
- 离线执行 `uv lock --offline` 更新 `uv.lock`，确认 `git diff uv.lock` **仅移除 `sqlparse` 条目**，其他依赖版本零变动。
- 离线执行 `uv sync --all-groups --locked --offline` 将 `.venv` 同步为真实无 `sqlparse` 状态，并验证 `uv run --locked --no-sync python -c "import importlib.util; assert importlib.util.find_spec('sqlparse') is None"`。

### 3. 测试与文档收口

- 移除 `tests/test_postgres_script.py` 中过期的 `test_legacy_sqlparse_dialects_keep_existing_splitting`（`mysql` 已有 `tests/test_mysql_script.py` 37 项覆盖，不再保留过渡桥接测试）。
- 在 `tests/test_database_operations.py` 补充无 DSN 通用预览（`dialect=None`）测试：覆盖标准单引号 `\` 字面量、双引号、反引号、美元引号、嵌套 `/* ... */`、`--` 注释、括号保护、事务控制三分类（无选项剥离、保存点保留、带选项 fail-fast 脱敏）、未闭合语法脱敏预检，以及不传 DSN 的 `dbtalk exec --file ... --dry-run` 行为。
- 更新 `docs/database.md` 的 `Query / Exec` 章节，写清无 DSN 通用预览遵循标准 SQL 词法规则，并说明涉及方言特有语法（MySQL `\'`/`DELIMITER`、PostgreSQL `E'...'`/`BEGIN ATOMIC`、SQLite `[...]`/`CREATE TRIGGER`、SQL Server `GO`）时应显式提供 `--dsn` 或 `--dsn-env`。

### 4. 回退策略

- 仅涉及 `scripts.py`、`pyproject.toml`、`uv.lock`、两处测试文件与 `docs/database.md`，可整提交回退。

## Implementation steps / 实施步骤

1. **在 `src/dbtalk/database/scripts.py` 落地 `_GENERIC_SPEC` 并移除所有 `sqlparse` 残留**
   - 文件：`src/dbtalk/database/scripts.py`
   - 完成条件：`dialect=None` 走 `_GENERIC_SPEC`，错误前缀整洁无冗余空格，全文件无 `sqlparse` 引用。
2. **移除 `pyproject.toml` 中的 `sqlparse` 并离线更新 `uv.lock` 与 `.venv`**
   - 文件：`pyproject.toml`、`uv.lock`
   - 完成条件：`uv lock --check` 通过，`git diff uv.lock` 仅删除 `sqlparse`，`.venv` 中 `find_spec("sqlparse") is None`。
3. **清理过渡测试、补齐通用预览测试并更新 `docs/database.md`**
   - 文件：`tests/test_postgres_script.py`、`tests/test_database_operations.py`、`docs/database.md`
   - 完成条件：全部测试与门禁在无 `sqlparse` 环境下通过，改动模块覆盖率 ≥ 90%。

## Tasks and dependencies / 任务拆解与依赖

- 方案修订与授权依据：初版 `Accepted`，工作目录 `/Users/hui/Documents/SourceCodes/dbtalk`（基线 `develop @ 8bc26bc`），源自 Conflua 频道 `0SMER3TEM0D2B` 消息 `seq: 9`、`seq: 11`、`seq: 13`、`seq: 15`。

| ID | 频道任务 | 角色 | 直接前置依赖 | 预期交付与验收归属 |
| --- | --- | --- | --- | --- |
| 实施 | `T8`（父任务 `T3`） | `@开发` | `T2`（已完成） | `_GENERIC_SPEC`、移除 `sqlparse`、测试与文档（`A01`–`A05`） |
| 验收 | `T9`（父任务 `T3`） | `@验收` | `T8` | 真实 diff 与 `uv.lock` 审查、无 `sqlparse` 环境复验与验证报告 |

## Checks and review / 检查与审查记录

- **必跑门禁**：
  - `uv run --locked --no-sync python -c "import importlib.util; assert importlib.util.find_spec('sqlparse') is None"`
  - `make check`（`ruff format --check`、`ruff check`、`mypy --strict`）
  - `make test`
  - 改动模块覆盖率：`uv run --locked --no-sync pytest --cov=dbtalk.database.scripts --cov=dbtalk.database.operations --cov-report=term-missing tests/test_database_operations.py tests/test_postgres_script.py tests/test_sqlite_script.py tests/test_mssql_script.py tests/test_mysql_script.py`（≥ 90%）
  - `uv lock --check && git diff --check`
- **审查结论**：已按用户连续分阶段推进授权置为 `Accepted`，经 `@开发`（`T8`）实施与 `@验收`（`T9`）独立复验一次性通过，详见 [验证报告](../verification/20261224-generic-script-preview-and-remove-sqlparse.md)。
