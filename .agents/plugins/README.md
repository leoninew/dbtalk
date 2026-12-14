# .agents/plugins/

Codex 的 local marketplace 配置目录，与 Antigravity 无关。

## 文件说明

| 文件 | 用途 |
| --- | --- |
| `marketplace.json` | 由 `python scripts/agent.py sync` 根据仓库根 `agent.json` 派生的 Codex local marketplace 清单，声明名称 `dbtalk-local`，将 `dbtalk` 插件的本地源指向 `./plugins/dbtalk`。 |

## 注意

- 请勿手工编辑 `marketplace.json`；修改仓库根 `agent.json` 后运行 `python scripts/agent.py sync` 重新派生。
- Antigravity 使用 `plugins/dbtalk/.antigravity-plugin/plugin.json` 经原生 `agy plugin` CLI 注册，不再使用 `.agents/plugins.json`。
- 不要在此目录放置 `plugin.json`。
