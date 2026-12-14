# .agents/

本目录仅存放由仓库根 `agent.json` 派生的 Codex local marketplace 清单，**不再使用 `.agents/plugins.json` 或 `.agents/skills.json`**（避免在 Antigravity 中打开仓库时与全局安装产生重复发现）。

## 文件说明

| 文件 | 用途 |
| --- | --- |
| `plugins/marketplace.json` | 由 `python scripts/agent.py sync` 派生的 Codex local marketplace 清单，声明 `dbtalk` 插件本地源指向 `./plugins/dbtalk`。禁止手工编辑。 |

## 四端原生发现路径汇总

所有元数据统一维护在仓库根 `agent.json`，由 `scripts/agent.py sync` 确定性派生各端原生清单并由 `scripts/agent.py apply` 同步至四端原生用户目录：

| 宿主 | 派生清单入口 |
| --- | --- |
| **Claude Code** | `.claude-plugin/marketplace.json` → `plugins/dbtalk/.claude-plugin/plugin.json` |
| **Codex** | `.agents/plugins/marketplace.json` → `plugins/dbtalk/.codex-plugin/plugin.json` |
| **Grok Build** | 直接安装 `plugins/dbtalk`（复用 `.claude-plugin/plugin.json`，按快照判幂等） |
| **Antigravity (`agy`)** | `plugins/dbtalk/.antigravity-plugin/plugin.json`（纯净暂存后经 `agy plugin install` 落盘实目录） |
