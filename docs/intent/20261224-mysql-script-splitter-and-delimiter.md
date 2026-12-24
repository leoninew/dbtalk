# Intent / 意图：20261224-mysql-script-splitter-and-delimiter

最后修改时间: 2026-12-24 11:02:00

## Review status / 审查状态

Accepted

## Background and goals / 背景与目标

- **背景**：阶段 1（`ffc35f5`）已建立 `src/dbtalk/database/scripts.py` 声明式脚本拆分抽象并收口 `mssql`、`postgresql`、`sqlite`。当前仅剩 `mysql` 与无 DSN 通用预览（`dialect=None`）仍通过 `_legacy_sqlparse_statements` 委托 `sqlparse.split`。对照探针已确认 `sqlparse.split` 在 MySQL 场景存在多类明确缺陷：
  1. **不支持 MySQL `DELIMITER` 客户端指令**：包含 `DELIMITER $$` / `DELIMITER //` 的存储过程、函数、触发器与事件脚本无法正确拆分（且会把 `DELIMITER` 指令混入 SQL 语句下发给服务端报错）。
  2. **`--` 与 `#` 注释规则违背 MySQL 规范**：MySQL 规定 `--` 后必须紧跟空白、控制字符或 EOF 才是注释，`SELECT --1; SELECT 2;` 属于双负号运算，`sqlparse.split` 会误判注释并吞掉后续语句；`SELECT 1; # comment; ...\nSELECT 2;` 会把 `;` 与 `#` 注释黏入前一条语句。
  3. **缺少统一的建连前预检与事务控制三分类策略**：未闭合单引号/双引号/反引号/块注释不会在建连前 fail-fast 脱敏拦截；带选项的顶层事务语句（如 `START TRANSACTION WITH CONSISTENT SNAPSHOT`、`START TRANSACTION READ ONLY`、`COMMIT AND CHAIN`、`COMMIT RELEASE`）会绕过校验，在单事务写会话内引发 MySQL 隐式提交或破坏原子回滚。
- **目标（三阶段路线图中的阶段 2 / Conflua `T2`）**：
  1. 在既有 `src/dbtalk/database/scripts.py` 抽象内接入 `mysql` 的 `DialectScriptSpec`，完整遵循 MySQL 词法规范（单/双引号反斜杠与双写转义、反引号标识符仅双写转义、`--` 后必跟空白/控制符/EOF、`#` 行注释、非嵌套块注释以及保留可执行条件注释 `/*!...*/`）。
  2. 支持 MySQL 脚本中常用的 `DELIMITER` 客户端指令（切换与还原自定义分隔符、不将 `DELIMITER` 下发给服务端、非法 `DELIMITER` 预检失败），同时在默认 `;` 分隔符下支持常见 `CREATE [DEFINER=...] PROCEDURE/FUNCTION/TRIGGER/EVENT ... BEGIN ... END` 复合语句块保护与 `paren_depth` 括号保护。
  3. 对 MySQL 落地与 PostgreSQL/SQLite 一致的单事务控制三分类策略（无选项剥离但不将 `END` 视为提交别名、保存点保留、带选项建连前 fail-fast 拒绝且零 SQL 回显），并保证 `exec --dsn mysql+pymysql://... --file ... --dry-run` 与实际执行完全一致。
- **约束**：
  - 零新增依赖；本阶段**暂不移除 `sqlparse`**，且保持 `dialect=None`（无 DSN 通用预览）原样不变（留待阶段 3 `T3` 统一收口与卸载 `sqlparse`）。
  - 不改动 `connection.py`、`export`/`import` 及 `postgresql` / `sqlite` / `mssql` 既有脚本拆分行为。
  - 全部预检异常抛出 `DatabaseOperationError`，错误消息严禁回显原始 SQL 片段或凭据。

## Scope / 范围

- **本阶段纳入（阶段 2 / Conflua `T2`）**：
  - `src/dbtalk/database/scripts.py`：扩展 `DialectScriptSpec` 并注册 `_MYSQL_SPEC`，实现 MySQL 词法扫描、可执行条件注释 `/*!...*/`、`DELIMITER` 指令切分、`mysql_compound` 复合块保护、未闭合预检与单事务控制三分类。
  - `tests/test_mysql_script.py`（新增）：全面覆盖 MySQL 词法、条件注释、`DELIMITER`、无 `DELIMITER` 复合块、事务控制与保存点、未闭合/非法 `DELIMITER` 预检脱敏、以及 `--dsn`/`--dsn-env` `--dry-run` 一致性。
  - `docs/database.md`：更新 `Query / Exec` 章节中 MySQL 脚本拆分、条件注释、`DELIMITER` 与事务选项限制说明。
- **明确不纳入本阶段**：
  - **阶段 3（Conflua `T3`）**：`dialect=None` 通用预览收口至 `scripts.py` 并移除 `pyproject.toml` / `uv.lock` 中的 `sqlparse` 依赖。
  - 不支持 MySQL 非默认 `NO_BACKSLASH_ESCAPES` / `ANSI_QUOTES` SQL 模式动态切换，也不支持 `SOURCE` / `\.` / `USE` 等其他 `mysql` CLI 客户端元命令。

## Acceptance criteria / 验收标准

- **A01（MySQL 词法规范与条件注释）**：`sql_script_statements(script, dialect="mysql")` 正确处理：
  - 单引号 `'...'` 与双引号 `"..."` 支持反斜杠转义（`\'`、`\"`、`\\`）与双写转义（`''`、`""`）；
  - 反引号 `` `...` `` 标识符仅支持 `` `` `` 双写转义，`\` 为字面字符（例如 ``SELECT `a\;b`, `c\` FROM `t;1`; SELECT 2;``）；
  - `--` 仅在后随空白、控制字符或 EOF 时视为行注释，`SELECT --1; SELECT 2;` 拆分为 `("SELECT --1", "SELECT 2")`；
  - `#` 在引号与注释外视为行注释，正确处理 `SELECT 1; # comment; ...\nSELECT 2;` 且不把 `;` 黏入首句；
  - 块注释 `/* ... */` 为非嵌套（`/* outer /* inner */ SELECT 1;` 识别为 `SELECT 1`），且 MySQL 可执行条件注释（如 `/*!40101 SET NAMES utf8mb4 */;`、`/*!50000 SELECT '*/' */;`）作为有效可执行语句保留而不被当作普通注释丢弃；
  - BOM `\ufeff` 与 CRLF 行尾正确处理。
- **A02（MySQL `DELIMITER` 客户端指令）**：
  - 识别位于语句边界行首的 `DELIMITER <token>`（大小写不敏感、允许前导水平空白与 BOM），支持常见自定义分隔符（如 `$$`、`//`、`;;`、`@@`、`$`），并在 `DELIMITER ;` 处恢复默认分隔符；
  - 支持分隔符紧跟语句尾（`END$$`、`END//`）、空格分隔（`END $$`）及独立行（`END;\n$$`），正确处理含 `$$`/`//` 字面量或注释的语句，不把 `DELIMITER` 指令本身或尾部自定义分隔符返回给执行层；
  - 位于语句中间的 `DELIMITER`（如 `SELECT\nDELIMITER\nFROM t;`）或非行首的 `DELIMITER` 不误判为指令；
  - 非法 `DELIMITER` 指令（缺失参数、含多段空白参数、含反斜杠 `\`）在建连前抛出 `DatabaseOperationError` 且零 SQL 回显。
- **A03（无 `DELIMITER` 时的括号与复合语句块保护）**：在默认 `;` 分隔符下：
  - `paren_depth > 0` 时不切分；
  - `CREATE [DEFINER = ...] [OR REPLACE] PROCEDURE|FUNCTION|TRIGGER|EVENT ... BEGIN ... END;` 保持为单条完整语句，正确配对内部嵌套 `BEGIN ... END`、`CASE ... END [CASE]`、`IF ... THEN ... END IF`（不误判函数调用 `IF(a, b, c)` 或 `CREATE/DROP TABLE IF [NOT] EXISTS`）、`LOOP ... END LOOP`、`WHILE ... END WHILE`、`REPEAT ... END REPEAT`、带标签块 `lbl: BEGIN ... END lbl`、成员访问 `t.end` 及 `AS end` 别名。
- **A04（MySQL 单事务控制三分类）**：
  - 无选项 `BEGIN` / `BEGIN WORK` / `BEGIN TRANSACTION` / `START TRANSACTION` / `START TRANSACTION WORK` / `COMMIT` / `COMMIT WORK` / `COMMIT TRANSACTION` / `ROLLBACK` / `ROLLBACK WORK` / `ROLLBACK TRANSACTION` 均被安全剥离；
  - MySQL 下独立 `END` **不是**事务提交别名（`end_is_commit_alias=False`）；
  - `SAVEPOINT`、`RELEASE SAVEPOINT`、`ROLLBACK [WORK|TRANSACTION] TO [SAVEPOINT]` 原样保留；
  - 带选项顶层事务语句（如 `START TRANSACTION WITH CONSISTENT SNAPSHOT`、`START TRANSACTION READ ONLY`、`START TRANSACTION READ WRITE`、`COMMIT AND CHAIN`、`COMMIT RELEASE`、`ROLLBACK AND NO CHAIN`、`ROLLBACK RELEASE`、`BEGIN READ ONLY`）在建连前抛出 `DatabaseOperationError` 且零 SQL 回显。
- **A05（统一预检脱敏与 `--dry-run` 一致性）**：
  - 未闭合单引号（含末尾悬空 `\`）、未闭合双引号、未闭合反引号、未闭合普通/条件块注释均在 `create_engine` 调用前抛出带 `mysql SQL file` 前缀的 `DatabaseOperationError`，`format_cli_error` 与 CLI `--dry-run` 零 SQL 回显；
  - 指定 `--dsn mysql+pymysql://...` 或 `--dsn-env` 执行 `dbtalk exec --file ... --dry-run` 与 `execute_sql_file_from_dsn` 拆分结果完全一致且不建连（含 `DELIMITER` 脚本）。
- **A06（回归、文档与质量门禁）**：`postgresql`、`sqlite`、`mssql` 与 `dialect=None` 全部既有测试零回归；`docs/database.md` 同步更新；`make check`、`make test`、改动模块覆盖率（≥ 90%）、`uv lock --check`、`git diff --check` 全量通过，无新增外部依赖。

## Workload and decomposition / 工作量与拆分

- 本意图对应三阶段路线图中的 **阶段 2（Conflua `T2`）**，在频道拆分为 `T6`（`@开发` 实施与单测）与 `T7`（`@验收` 独立审查、对抗复验与验证报告，依赖 `T6`），验收无问题后按用户授权分阶段本地提交并进入阶段 3（`T3`）。

## Questions and decisions / 未决问题与决定

1. **MySQL 词法默认遵循 MySQL 标准默认模式（`NO_BACKSLASH_ESCAPES=OFF`、`ANSI_QUOTES=OFF`）**：与主流 MySQL 服务端、`mysqldump` 及既有 `sqlparse` 行为一致；明确在文档标注不支持非默认模式动态切换。
2. **可执行条件注释 `/*!...*/` 必须保留为可执行语句**：`mysqldump` 与迁移脚本广泛依赖 `/*!40101 SET NAMES utf8mb4 */;` 等语句，绝不能当普通注释吞掉。
3. **支持 `DELIMITER` 且不将其下发给 MySQL 服务端**：`DELIMITER` 属于客户端切分指令，拆分后的每条语句不含 `DELIMITER` 与尾部自定义分隔符，直接通过 `execute_literal` 交给 PyMySQL 执行。

## Risks and review / 风险与审查记录

- **风险**：
  - `END$$` 无空格紧贴自定义分隔符时，若标识符扫描吞掉 `$` 会导致漏检分隔符，需在 `delimiter != ";"` 时于标识符扫描循环中即时止步于 `script.startswith(delimiter, end)`。
  - MySQL 复合块中 `IF(a, b, c)` 函数调用与 `CREATE TABLE IF NOT EXISTS` 极易被朴素关键字计数误判为 `IF ... END IF` 块，必须通过下一 token 检查与测试覆盖严格隔离。
- **授权与来源**：用户在 Conflua 频道 `0SMER3TEM0D2B` 消息 `seq: 9`（选定路径 2 与 MySQL `DELIMITER`）、`seq: 11`（接受三阶段规划）、`seq: 13`（`/conflua:lead` 统筹协作）与 `seq: 15`（每阶段验收无问题分阶段提交）明确授权连续推进；前置阶段 1 已验收并提交于 `ffc35f5`，本意图直接置为 `Accepted` 进入实施。
