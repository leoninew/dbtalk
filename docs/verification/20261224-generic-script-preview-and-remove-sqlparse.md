# Verification / 验证：20261224-generic-script-preview-and-remove-sqlparse

最后修改时间: 2026-12-24 11:22:00

## Review status / 审查状态

Accepted

## Scope and integration / 范围与集成

- **基线与依据**：工作目录 `/Users/hui/Documents/SourceCodes/dbtalk`，基线 `develop @ 8bc26bc`，对照已接受的 [Intent](../intent/20261224-generic-script-preview-and-remove-sqlparse.md)（`A01`–`A05`）与 [Plan](../plan/20261224-generic-script-preview-and-remove-sqlparse.md) 执行独立代码审查、`uv.lock` 差量核对与无 `sqlparse` 环境全量门禁复验（对应 Conflua 任务 `T9`，父任务 `T3`）。
- **实际变更范围核对**：
  - **修改**：
    - `src/dbtalk/database/scripts.py`（+35/-43）：新增 `_GENERIC_SPEC` 与 `_sql_file_subject` 辅助函数，`sql_script_statements(..., dialect=None)` 收口至 `_GENERIC_SPEC`；彻底删除 `sqlparse` 导入、`_LEGACY_TRANSACTION_CONTROL`、`_legacy_sqlparse_statements`、`_significant_sql` 及冗余 `typing`/`collections.abc` 导入；
    - `pyproject.toml`（-1）：移除 `[project].dependencies` 中的 `"sqlparse>=0.5,<0.6",`；
    - `uv.lock`（-11）：仅移除 `dbtalk` 的 `sqlparse` 依赖声明与 `[[package]] name = "sqlparse"` 条目，其余 42 个锁定包版本与校验和零变更；
    - `tests/test_database_operations.py`（+79）：新增 `test_generic_sql_script_statements_uses_standard_sql_rules` 与 `test_generic_sql_script_preflight_errors_are_natural_and_sanitized`（8 项参数化预检用例）；
    - `tests/test_postgres_script.py`（-9）：清理已过期的 `test_legacy_sqlparse_dialects_keep_existing_splitting`；
    - `docs/database.md`（+2/-2）：更新 `Query / Exec` 章节中无 DSN 通用预览的标准 SQL 词法、事务三分类及方言专用预览提示。
  - **新增**：本验证报告 `docs/verification/20261224-generic-script-preview-and-remove-sqlparse.md`（以及前置 `Accepted` 意图与计划文档）。
  - **未触碰范围确认**：`src/dbtalk/database/connection.py`、`src/dbtalk/database/operations.py`、`src/dbtalk/database/cli.py`、全部 `export`/`import` 传输模块、`Makefile`、打包脚本及四个具名方言（`postgresql`、`sqlite`、`mysql`、`mssql`）的既有拆分与错误前缀行为均零改动。

## Acceptance results / 验收结果

| 验收 ID | 结果 | 证据或未满足原因 |
| --- | --- | --- |
| A01 | 通过 | `sql_script_statements(script)`（`dialect=None`）与不传 DSN 的 `dbtalk exec --file ... --dry-run` 统一路由至 `_GENERIC_SPEC`；经 `tests/test_database_operations.py` 新增用例与 16 组独立对抗验证，标准单引号（仅 `''` 转义、`\` 为字面字符）、双引号、反引号、美元引号（`$$...$$`/`$tag$...$tag$`）、`--` 行注释、嵌套 `/* ... */` 块注释、BOM/CRLF、圆括号 `paren_depth` 保护、单事务控制三分类（无选项剥离、保存点与独立 `END` 保留、带选项 fail-fast 脱敏）及未闭合预检均准确通过；`_sql_file_subject` 生成自然错误前缀（`SQL file contains ...` / `SQL files do not support ...`），无前导空格且零 SQL 回显。 |
| A02 | 通过 | `git grep -n "sqlparse" src tests scripts pyproject.toml uv.lock Makefile docs/database.md` 返回 0 匹配；`pyproject.toml` 移除 `sqlparse`，`uv.lock` 差量仅删 11 行（其余 42 个锁定包零变更）；在真实无 `sqlparse` 的同步环境（`importlib.util.find_spec("sqlparse") is None`）中全量测试与静态检查全部通过；全仓检索仅旧版本历史发布说明 `RELEASE.md:105` / `RELEASE.en.md:105` 保留历史条目（属预期未触碰）。 |
| A03 | 通过 | `postgresql`（28 项）、`sqlite`（26 项）、`mysql`（37 项）、`mssql`（33 项）及 16 组具名方言精确错误前缀回归核对全部通过，四具名方言拆分与错误消息零回归。 |
| A04 | 通过 | `docs/database.md:68,70` 清晰准确地说明无 DSN 通用预览的标准 SQL 词法、未闭合校验与单事务控制三分类规则（含独立 `END` 非提交别名），并明确提示涉及 MySQL `\'`/`DELIMITER`、PostgreSQL `E'...'`/`BEGIN ATOMIC`、SQLite `[...]`/`CREATE TRIGGER` 或 SQL Server `GO` 时显式传入 `--dsn` 或 `--dsn-env`；无内部路径或第三方库名残留。 |
| A05 | 通过 | 在无 `sqlparse` 环境中 `make check`、`make test`、改动模块覆盖率（**99.34%**，≥ 90%）、`uv lock --check` 与 `git diff --check` 全量通过（见下表）。 |

## Check results / 检查结果

| 命令或检查 | 实际结果或未运行原因 |
| --- | --- |
| `uv run --locked --no-sync python -c "import importlib.util; assert importlib.util.find_spec('sqlparse') is None"` | **通过**（退出码 0）：确认锁定虚拟环境中已彻底卸载 `sqlparse`。 |
| `git grep -n "sqlparse" src tests scripts pyproject.toml uv.lock Makefile docs/database.md` | **通过**（0 匹配，退出码 1）；额外全仓排查确认打包脚本与非历史活文档均无隐式依赖。 |
| `make check`（`ruff format --check` / `ruff check` / `mypy` strict） | **通过**（退出码 0）：84 files already formatted；Ruff All checks passed；Mypy 86 source files 无问题。 |
| `make test` | **通过**（退出码 0）：主套件 `691 passed, 33 skipped`（0 warnings，2.38s）；`scripts/test_agent.py` `46 passed`（0.68s）。 |
| `uv run --locked --no-sync pytest --cov=dbtalk.database.scripts --cov=dbtalk.database.operations --cov-report=term-missing tests/test_database_operations.py tests/test_postgres_script.py tests/test_sqlite_script.py tests/test_mssql_script.py tests/test_mysql_script.py` | **通过**（退出码 0，176 passed，1.13s）：`src/dbtalk/database/scripts.py` **99.6%**（516 stmts, 1 miss: L580; 276 branches, 2 brpart: `582->588`）；`src/dbtalk/database/operations.py` **97.5%**（86 stmts, 3 miss: L119-120, L203）；合计 **99.34%**（达标 ≥ 90.0%）。 |
| `uv lock --check && git diff --check` | **通过**（退出码 0）：Resolved 42 packages in 14ms，无空白或行尾格式问题。 |
| 独立对抗与四方言错误前缀回归核对（32 组离线用例） | **全部通过**（32/32 PASS）：验证 `_GENERIC_SPEC` 全部词法/事务/预检边界与四具名方言全部 16 条错误消息前缀精确一致。 |
| 真实外部 PostgreSQL / MySQL / SQL Server 实例回归 | **未运行**（按约束不连接真实外部数据库）。 |

## Risks and conclusion / 风险与结论

- **阻断项**：**无**。
- **建议优化**：**无**（代码、锁文件、测试覆盖与文档均已干净收敛；历史发布说明 `RELEASE.md:105` / `RELEASE.en.md:105` 属既往版本历史记录，无需回改）。
- **结论**：`A01`–`A05` 与全部必跑门禁均在无 `sqlparse` 环境下一次性通过。按用户分阶段验收提交授权（Conflua 频道 `0SMER3TEM0D2B` `seq: 15`），验证报告已置为 `Accepted`，按 `/conflua:commit` 完成阶段 3（及整体三阶段 SQL 脚本拆分重构）最终收口提交。
