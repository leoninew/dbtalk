# Plan / 计划：20261224-mysql-script-splitter-and-delimiter

最后修改时间: 2026-12-24 11:02:00

## Review status / 审查状态

Accepted

## Intent basis / 意图依据

- 意图文档：[docs/intent/20261224-mysql-script-splitter-and-delimiter.md](../intent/20261224-mysql-script-splitter-and-delimiter.md)
- 覆盖验收标准：`A01`–`A06`
- 关联 Conflua 频道任务：`T2`（`0SMF1AYZM0EBT`，前置依赖 `T1` 已完成提交 `ffc35f5`）

## Technical decisions / 技术设计与决策

### 1. 扩展 `DialectScriptSpec` 并注册 `_MYSQL_SPEC`（`src/dbtalk/database/scripts.py`）

在既有声明式配置上仅增量补充 MySQL 所需的清晰属性（均为默认值 `False` / 兼容既有三方言零改动）：

```python
@dataclass(frozen=True)
class DialectScriptSpec:
    name: str
    nested_block_comments: bool
    backslash_escapes: bool = False                 # MySQL 单/双引号反斜杠转义（反引号不启用）
    escape_string_prefix: bool = False              # PostgreSQL E'...'
    dollar_quotes: bool = False                     # PostgreSQL $$ / $tag$
    bracket_identifiers: bool = False               # SQLite / MSSQL [...]
    bracket_escape_double: bool = False             # MSSQL ]]
    backtick_identifiers: bool = False              # SQLite / MySQL `...`
    dash_comment_requires_whitespace: bool = False  # MySQL -- 后需空白/控制符/EOF
    hash_comments: bool = False                     # MySQL # 行注释
    conditional_comments: bool = False              # MySQL /*! ... */ 可执行条件注释
    supports_delimiter: bool = False                # MySQL 行首 DELIMITER 指令
    batch_separator: Literal["semicolon", "go"] = "semicolon"
    strip_transaction_control: bool = True
    end_is_commit_alias: bool = False
    block_mode: Literal["none", "pg_atomic", "sqlite_trigger", "mysql_compound"] = "none"
```

`_MYSQL_SPEC` 声明：
- `name="mysql"`, `nested_block_comments=False`, `backslash_escapes=True`, `backtick_identifiers=True`, `dash_comment_requires_whitespace=True`, `hash_comments=True`, `conditional_comments=True`, `supports_delimiter=True`, `strip_transaction_control=True`, `end_is_commit_alias=False`, `block_mode="mysql_compound"`。
- 注册 `"mysql": _MYSQL_SPEC` 至 `_SPECS`；`dialect is None` 在本阶段继续走 `_legacy_sqlparse_statements`（留待阶段 3 `T3` 移除 `sqlparse`）。

### 2. MySQL 词法与 `DELIMITER` 扫描设计

由于 `DELIMITER` 会在扫描中途动态改变语句分隔符（例如从 `;` 切换为 `$$` 或 `//`，再切回 `;`），在 `spec.supports_delimiter=True` 时采用单遍扫描（与 `_tokenize` 共享引号、注释、条件注释与标识符子函数，不重复实现底层词法）：

- **引号扫描**：
  - `'...'` 与 `"..."`：当 `spec.backslash_escapes=True` 时复用统一的 `_backslash_quoted_end(script, offset, delimiter, spec.name)`（支持 `\` 跳过下一任意字符以及 `delimiter * 2` 双写转义；末尾悬空 `\` 报 `unterminated quoted value`）；
  - `` `...` ``：始终调用 `_quoted_end(..., escape_double=True)`（`\` 为字面字符，仅 `` `` `` 转义）。
- **注释扫描**：
  - `--`：当 `spec.dash_comment_requires_whitespace=True` 时，仅在 `offset + 2 == length` 或 `script[offset + 2].isspace()` 或 `ord(script[offset + 2]) < 0x20` 时进入行注释；否则 `-` 按普通符号发出（使 `SELECT --1; SELECT 2;` 正常拆分）。
  - `#`：当 `spec.hash_comments=True` 时，扫描至 `\n` 或 EOF。
  - `/*!`（`spec.conditional_comments=True`）：扫描至配对 `*/`（内部跳过 `'...'`/`"..."`/`` `...` `` 以防 `'*/'` 误闭合；未闭合报 `mysql SQL file contains an unterminated comment`），作为有效 token（`kind="quoted"` 或专用 `kind="conditional"`）保留，使 `/*!40101 SET NAMES utf8mb4 */;` 不会被当纯注释丢弃。
  - 普通 `/* ... */`：非嵌套，遇首个 `*/` 闭合；未闭合报 `mysql SQL file contains an unterminated comment`。
- **`DELIMITER` 指令识别与校验**：
  - 仅在 **语句起始且位于行首**（`not statement_tokens`，且当前行自上一 `\n` 或文件头至 `offset` 仅含水平空白或 BOM `\ufeff`）时，检查 `script[offset:]` 是否以不区分大小写的 `DELIMITER` 开头且紧随行尾或水平空白/换行：
    - 读取至行尾（`\n` 或 EOF），截取关键字后内容并去除首尾水平空白与 `\r`；
    - 校验非空、不含任何空白字符、且不含反斜杠 `\`；不合法时立即抛 `DatabaseOperationError("mysql SQL file contains an invalid DELIMITER directive")`（零 SQL 回显）；
    - 合法时更新当前 `delimiter`，将 `offset` 与 `statement_start` 前移至下一行起始（不产生 token、不输出指令行本身）。
  - **自定义分隔符匹配（`delimiter != ";"`）**：
    - 在引号与注释检查之后、标识符/符号扫描之前，若 `script.startswith(delimiter, offset)` 命中：
      - 直接结算当前语句（调用 `flush(offset)`），重置单句状态，`offset += len(delimiter)`，`statement_start = offset`；
    - 标识符扫描循环中（`delimiter != ";"`），遇到 `script.startswith(delimiter, end)` 立即止步，确保 `END$$`、`END//` 等无空格紧贴写法精确切分。

### 3. 默认 `;` 下的 MySQL 复合块保护（`block_mode == "mysql_compound"`）

仅当当前 `delimiter == ";"` 时生效（使用自定义 `DELIMITER` 时 `;` 本就不是分隔符，无需依赖块计数）：

- **触发进入块**：
  - 语句首词为 `CREATE`，且在 `paren_depth == 0`、`block_depth == 0` 期间遇到 `word` 为 `PROCEDURE` / `FUNCTION` / `TRIGGER` / `EVENT`（非成员访问/别名），置 `expect_mysql_begin = True`；
  - 当 `expect_mysql_begin=True` 且 `paren_depth == 0` 遇到 `BEGIN`（非成员访问/别名）时，`block_depth = 1`、`expect_mysql_begin = False`。
- **块内配对（`block_depth > 0`，跳过 `.` 成员访问与 `AS` 别名）**：
  - 若当前词为 `END`：
    - 当 `block_depth > 1` 时 `block_depth -= 1`；
    - 当 `block_depth == 1` 时仅在 `paren_depth == 0` 且前一个 token 为 `;` 或 `BEGIN`（支持空 `BEGIN END`）时 `block_depth -= 1`；
  - 若当前词**前一个 token 非 `END`**（避免 `END IF`/`END CASE`/`END LOOP`/`END WHILE`/`END REPEAT` 反向递增）：
    - `BEGIN` / `CASE` / `LOOP` / `WHILE` / `REPEAT` → `block_depth += 1`；
    - `IF` → 仅当下一 token 存在且不是 `(`（排除 `IF(a, b, c)` 函数调用）且不是 `EXISTS` / `NOT`（排除 `IF [NOT] EXISTS` 子句）时 `block_depth += 1`。
- **事务控制三分类**：
  - 复用 `_classify_transaction_control(statement_tokens, _MYSQL_SPEC)`（`end_is_commit_alias=False`），无选项起止语句剥离、保存点保留、带选项顶层事务语句（`START TRANSACTION WITH CONSISTENT SNAPSHOT` / `READ ONLY` / `COMMIT AND CHAIN` / `COMMIT RELEASE` 等）建连前抛出 `mysql SQL files do not support transaction control options in single-transaction execution`（零 SQL 回显）。

### 4. 文档同步（`docs/database.md`）

- 更新 `Query / Exec` 章节中的 MySQL 说明：列出 MySQL 词法规则（单/双引号反斜杠与双写转义、反引号标识符、`--` 空白注释、`#` 注释、非嵌套块注释与保留 `/*!...*/` 条件注释）、`DELIMITER` 指令支持与限制、无 `DELIMITER` 复合块保护、未闭合/非法指令建连前预检及三分类事务控制策略；保留无 DSN 通用预览沿用通用语句拆分的说明。

### 5. 回退策略

- 变更仅涉及 `src/dbtalk/database/scripts.py`、新增 `tests/test_mysql_script.py` 与 `docs/database.md`，无依赖或数据迁移变更，可整提交安全回退。

## Implementation steps / 实施步骤

1. **扩展 `src/dbtalk/database/scripts.py` 落地 `_MYSQL_SPEC`、条件注释、`DELIMITER` 与 `mysql_compound`**
   - 文件：`src/dbtalk/database/scripts.py`
   - 完成条件：满足 A01–A05 全部词法、条件注释、`DELIMITER`、复合块、预检脱敏与事务控制行为；不改动 `postgresql`/`sqlite`/`mssql`/`dialect=None` 行为，不移除 `sqlparse`。
2. **新增 `tests/test_mysql_script.py` 全面覆盖 MySQL 场景**
   - 文件：`tests/test_mysql_script.py`
   - 完成条件：覆盖引号/反引号转义、`--1` vs `-- comment`、`#` 注释、非嵌套 `/* */` 与 `/*!...*/` 条件注释、`DELIMITER` 多种分隔符与贴尾/独立行/非法指令预检、无 `DELIMITER` 复合块（`PROCEDURE`/`FUNCTION`/`TRIGGER`/`EVENT` 含 `IF()`/`IF NOT EXISTS`/`IF...END IF`/`CASE`/`LOOP`/`WHILE`/`REPEAT`/`lbl: BEGIN...END lbl`/`SET end = 1`/`AS end`）、事务控制三分类与保存点、未闭合预检脱敏、`--dsn`/`--dsn-env` `--dry-run` 一致性（含 `DELIMITER` 预览且不建连）。
3. **更新 `docs/database.md` 并完成 `T7` 独立验收与分阶段提交**
   - 文件：`docs/database.md`、`docs/verification/20261224-mysql-script-splitter-and-delimiter.md`
   - 完成条件：通过 `make check`、`make test`、改动模块覆盖率（≥ 90%）、`uv lock --check`、`git diff --check`，经 `@验收` 独立审查后提交阶段 2 并进入阶段 3（`T3`）。

## Tasks and dependencies / 任务拆解与依赖

- 方案修订与授权依据：初版 `Accepted`，工作目录 `/Users/hui/Documents/SourceCodes/dbtalk`（基线 `develop @ ffc35f5`），源自 Conflua 频道 `0SMER3TEM0D2B` 消息 `seq: 9`、`seq: 11`、`seq: 13`、`seq: 15`。

| ID | 频道任务 | 角色 | 直接前置依赖 | 预期交付与验收归属 |
| --- | --- | --- | --- | --- |
| 实施 | `T6`（父任务 `T2`） | `@开发` | `T1`（已完成） | `scripts.py` MySQL 接入、`tests/test_mysql_script.py`、`docs/database.md`（`A01`–`A06`） |
| 验收 | `T7`（父任务 `T2`） | `@验收` | `T6` | 真实 diff 审查、边界对抗复核、门禁复验与 `docs/verification/20261224-mysql-script-splitter-and-delimiter.md` |

## Checks and review / 检查与审查记录

- **必跑门禁**：
  - `make check`（`ruff format --check`、`ruff check`、`mypy --strict`）
  - `make test`
  - 改动模块覆盖率：`uv run --locked --no-sync pytest --cov=dbtalk.database.scripts --cov=dbtalk.database.operations --cov-report=term-missing tests/test_database_operations.py tests/test_postgres_script.py tests/test_sqlite_script.py tests/test_mssql_script.py tests/test_mysql_script.py`（≥ 90%）
  - `uv lock --check && git diff --check`
- **审查结论**：已按用户连续分阶段推进授权置为 `Accepted`，经 `@开发`（`T6`）实施与返修、`@验收`（`T7`）两轮独立审查及统筹收口二轮建议优化后全部门禁通过，详见 [验证报告](../verification/20261224-mysql-script-splitter-and-delimiter.md)。
