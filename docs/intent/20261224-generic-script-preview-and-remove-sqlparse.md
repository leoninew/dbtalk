# Intent / 意图：20261224-generic-script-preview-and-remove-sqlparse

最后修改时间: 2026-12-24 11:18:00

## Review status / 审查状态

Accepted

## Background and goals / 背景与目标

- **背景**：阶段 1（`ffc35f5`）与阶段 2（`8bc26bc`）已将全部四个受支持数据库方言（`postgresql`、`sqlite`、`mysql`、`mssql`）的 SQL 脚本拆分统一收口到 `src/dbtalk/database/scripts.py`。全仓仅剩 `dialect=None`（未指定 DSN 时的 `dbtalk exec --file ... --dry-run` 通用预览）仍依赖第三方库 `sqlparse`（全仓仅余 `scripts.py` 内的 `_legacy_sqlparse_statements` 一处调用）。
- **目标（三阶段路线图中的收口阶段 3 / Conflua `T3`）**：
  1. 在 `src/dbtalk/database/scripts.py` 中新增 `_GENERIC_SPEC`，让 `dialect=None` 走同一声明式词法与结构拆分管道（标准 SQL 规则 + 美元引号 + 反引号 + 括号保护 + 单事务控制三分类 + 建连前脱敏预检）。
  2. 全仓彻底移除 `sqlparse` 依赖（代码、`pyproject.toml`、`uv.lock` 与锁定环境），消除历史依赖包袱与方言无关第三方拆分器的不一致行为。
  3. 同步更新测试与 `docs/database.md`，完成全量质量门禁与无 `sqlparse` 运行环境验证。
- **约束**：
  - 零新增依赖；不改动 `postgresql`、`sqlite`、`mysql`、`mssql` 四方言已验收的拆分行为、`connection.py` 或 `export`/`import`。
  - 锁文件更新必须离线完成（`uv lock --offline`），不得顺带升级其他依赖版本。
  - 错误消息保持脱敏，严禁回显原始 SQL 文本或凭据。

## Scope / 范围

- **本阶段纳入（阶段 3 / Conflua `T3`）**：
  - `src/dbtalk/database/scripts.py`：新增 `_GENERIC_SPEC` 承接 `dialect=None`；移除 `sqlparse` 导入、`_LEGACY_TRANSACTION_CONTROL`、`_legacy_sqlparse_statements` 与 `_significant_sql`。
  - `pyproject.toml` 与 `uv.lock`：移除 `sqlparse>=0.5,<0.6` 依赖，离线刷新锁文件并同步虚拟环境。
  - 测试：移除 `tests/test_postgres_script.py` 中已过期的 `test_legacy_sqlparse_dialects_keep_existing_splitting`（遵循测试漂移清理原则），并在 `tests/test_database_operations.py` 补齐 `dialect=None` 通用预览单测。
  - `docs/database.md`：更新 `Query / Exec` 章节中无 DSN 通用预览的明确规则说明。
- **明确不纳入**：
  - 不改动四大具名方言的拆分规则、不新增 CLI 参数、不改动打包目标脚本（核对 `Makefile` 确认不引用 `sqlparse`）。

## Acceptance criteria / 验收标准

- **A01（无 DSN 通用预览收口）**：`sql_script_statements(script)`（`dialect=None`）与不传 DSN 的 `dbtalk exec --file ... --dry-run` 统一走 `_GENERIC_SPEC`，正确处理：
  - 标准单引号 `'...'`（仅 `''` 转义、`\` 为字面字符）、双引号 `"..."`、反引号 `` `...` ``、美元引号 `$$...$$` / `$tag$...$tag$`；
  - `--` 行注释、嵌套 `/* ... */` 块注释、BOM/CRLF、圆括号 `paren_depth` 保护；
  - 单事务控制三分类（无选项 `BEGIN`/`START TRANSACTION`/`COMMIT`/`ROLLBACK` 及其 `WORK`/`TRANSACTION` 变体剥离；`SAVEPOINT`/`RELEASE`/`ROLLBACK TO` 保留；带选项顶层事务语句抛出无 SQL 回显的 `DatabaseOperationError`）；
  - 未闭合引号、美元引号或块注释抛出无 SQL 回显的 `DatabaseOperationError`（错误前缀自然使用 `SQL file ...` / `SQL files ...`，无冗余方言词）。
- **A02（彻底移除 `sqlparse` 依赖）**：
  - `src/` 与 `tests/` 不再导入或引用 `sqlparse`；
  - `pyproject.toml` 与 `uv.lock` 移除 `sqlparse` 且其他锁定包版本零非预期变更；
  - 在已同步的无 `sqlparse` 环境中（`importlib.util.find_spec("sqlparse") is None`）全量测试通过。
- **A03（四方言零回归）**：`postgresql`、`sqlite`、`mysql`、`mssql` 全部既有脚本与操作测试零回归。
- **A04（文档与读者清晰度）**：`docs/database.md` 准确说明无 DSN 通用预览的标准 SQL 规则，并提示如需 MySQL `\'`/`DELIMITER`、PostgreSQL `E'...'`/`BEGIN ATOMIC`、SQLite `[...]`/`CREATE TRIGGER` 或 SQL Server `GO` 的方言专用预览，应显式传入 `--dsn` 或 `--dsn-env`。
- **A05（质量门禁）**：`make check`、`make test`、改动模块覆盖率（≥ 90%）、`uv lock --check`、`git diff --check` 全量通过。

## Workload and decomposition / 工作量与拆分

- 本意图对应三阶段路线图中的最后阶段 **阶段 3（Conflua `T3`）**，在频道拆分为 `T8`（`@开发` 实施与自测）与 `T9`（`@验收` 独立审查、门禁复验与验证报告，依赖 `T8`），验收无问题后按用户授权完成阶段 3 本地提交并向用户总收口。

## Questions and decisions / 未决问题与决定

1. **`_GENERIC_SPEC` 采用 ANSI 标准单引号（`\` 为字面字符、仅 `''` 转义）并兼容美元引号与反引号**：与当前四大方言中的多数方言及既有 `test_sql_script_statements_keeps_procedure_body_and_dollar_quotes` 保持一致；方言特有语法（MySQL `\'`/`DELIMITER`、PG `E'...'`/`BEGIN ATOMIC`、SQLite `[...]`/`CREATE TRIGGER`、MSSQL `GO`）通过传入 `--dsn`/`--dsn-env` 离线解析方言精确匹配。
2. **`_GENERIC_SPEC` 错误消息前缀**：复用统一错误模板时，空方言名生成 `SQL file contains ...` / `SQL files do not support ...`，与 `operations.py` 既有通用错误风格（`SQL file is empty` 等）完全一致。

## Risks and review / 风险与审查记录

- **风险**：移除 `sqlparse` 后若某处隐藏引用了 `sqlparse`，同步清理 `.venv` 后实跑 `make test` 与 `mypy` 将立即暴露，需在无 `sqlparse` 的 `.venv` 中完成完整复验。
- **授权与来源**：用户在 Conflua 频道 `0SMER3TEM0D2B` 消息 `seq: 9`、`seq: 11`、`seq: 13`、`seq: 15` 明确授权路径 2 分阶段实施、独立验收与分阶段提交；前置阶段 1（`ffc35f5`）与阶段 2（`8bc26bc`）均已验收提交，本意图直接置为 `Accepted` 进入实施。
