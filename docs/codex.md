# Agent 插件与 Skills

本项目将 `dbtalk` 作为本地 Agent 插件发布，以仓库根 [`agent.json`](../agent.json) 为唯一中立元数据真相源，由 [`scripts/agent.py`](../scripts/agent.py) 确定性派生 Claude Code、Codex、Grok Build 与 Antigravity (`agy`) 四端原生清单（[`plugins/dbtalk/.claude-plugin/plugin.json`](../plugins/dbtalk/.claude-plugin/plugin.json)、[`plugins/dbtalk/.codex-plugin/plugin.json`](../plugins/dbtalk/.codex-plugin/plugin.json)、[`plugins/dbtalk/.antigravity-plugin/plugin.json`](../plugins/dbtalk/.antigravity-plugin/plugin.json) 及双 `marketplace.json`），让四端共用同一份数据库操作 skill。

插件不包含独立的数据库实现，所有 skill 均调用发布安装的 `dbtalk` CLI。使用插件前，确保 `dbtalk` 位于 `PATH`；在本仓库开发时可继续使用 `uv run dbtalk`：

```bash
uv sync --all-groups
```

## 已发布 Skills

| Skill | 适用任务 | 调用命令 | 参考手册 |
| --- | --- | --- | --- |
| [`dbtalk`](../plugins/dbtalk/skills/dbtalk/SKILL.md) | 通用 query/exec，以及 SQLite、MySQL、PostgreSQL 间 JSONL 导出/导入。 | `dbtalk query/exec/export/import` | [数据库手册](database.md) |
| [`dbtalk-mysql`](../plugins/dbtalk/skills/dbtalk-mysql/SKILL.md) | MySQL schema、user、权限、backup、dump、restore 或导入 `.sql`。 | `dbtalk mysql` | [MySQL 手册](mysql.md) |
| [`dbtalk-postgres`](../plugins/dbtalk/skills/dbtalk-postgres/SKILL.md) | PostgreSQL schema、role、权限、单库逻辑备份或恢复 custom archive。 | `dbtalk postgres` | [PostgreSQL 手册](postgres.md) |

## 操作边界

Agent 先通过 `--help` 确认参数，连接只使用 `--dsn-env NAME`：

1. 优先使用用户指定的变量；否则从进程环境或当前目录 `.env` 中，按引擎、服务器、目标库和账号权限选择已有 `DBTALK_DSN_*`。
2. DSN 和密码变量均保留原名，将示例名替换为实际名称，不复制连接或创建别名。传输时分别核对源端和目标端；目标库使用命令支持的 `--database` 指定。
3. 无适用连接时，用用户提供或授权配置的连接信息向当前目录 `.env` 新增 `DBTALK_DSN_*` 条目，保留已有内容。目标或凭据不明时询问用户。

同名进程变量优先；仅在变量不存在时，`DBTALK_DSN_*` 才从当前目录 `.env` 读取。空值报错，不搜索其他 dotenv 文件。配置来自 `dbtalk.yaml` 和 `DBTALK_*` 进程变量。用户要求在脚本中声明变量时，使用进程变量，不写入 dotenv。

不输出真实 DSN 或密码，也不将其写入命令参数、日志、文档、制品或 `.env.example`。

`dbtalk import` 要求目标 schema 已存在；执行前核对目标库、制品来源和写入授权。

两个方言的 user/role、grant/revoke 命令均使用管理 DSN 和结构化参数，不接收原始 SQL。密码仅可通过 `--password-env` 引用；`DBTALK_*` 名称在进程变量不存在时读取当前目录 `.env`。MySQL `password`、`user drop`、`grant` 和 `revoke` 使用 `--host` 或 `--all-hosts` 二者之一。启用、禁用、轮换、删除、授权和撤销需要 `--yes`，且不能修改当前管理身份。

## 本地安装与发布

在项目根目录运行 `make install` 会严格依次执行零漂移预检（`scripts/agent.py check`）、`uv tool install --editable . --force`、`dbtalk --version` 与四端同步（`scripts/agent.py apply`）。同步通过本机已安装的 Claude Code、Codex、Grok Build 与 Antigravity (`agy`) 原生 plugin CLI 完成：Claude 与 Codex 使用本地市场 `dbtalk-local`；Grok 与 Antigravity 直接安装 `plugins/dbtalk` 并按资产快照实现跨平台幂等刷新（四端均不自建目录联接）。自动模式跳过缺失的部分宿主，四端均缺失时在 CLI 安装和任何写操作前失败。`python scripts/agent.py apply --dry-run` 可零写入预览计划；可使用 `--claude` / `--codex` / `--grok` / `--agy` 选择宿主，或使用 `--strict` 要求四端均可用。修改 `agent.json` 后运行 `python scripts/agent.py sync` 派生原生清单，禁止手工编辑派生文件。

`scripts/agent.py` 提供 `sync`、`check`、`list`、`apply`、`remove` 子命令（默认处理 `agent.json` 中已声明的全部资产类型，亦可显式传 `plugin`/`skill`/`mcp`）；无参数或 `--help` 显示帮助。

`make release` 仅执行 `uv build`，构建 source 和 wheel 发布产物；它不安装 CLI，也不修改 agent plugin，也不上传到 PyPI。`make pypi` 用 `uv version --short` 读取 `version-calc.py` 写入的 `pyproject.toml` `[project].version`，只上传对应的 `dist/dbtalk-<version>.tar.gz` 与 `dist/dbtalk-<version>-py3-none-any.whl`；读不到版本或对应制品缺失时在上传前失败。它不导入 `dbtalk` 包。凭据从当前目录 `.env` 的 `TWINE_USERNAME` / `TWINE_PASSWORD` 读取，不写入仓库。
