#!/usr/bin/env python3
"""Agent 无关的多端资产派生与分发引擎（Claude Code、Codex、Grok Build、Antigravity）。

本文件为零配置区标准库单文件脚本（Python 3.10+），原样复制到业务/工具仓的
``scripts/agent.py`` 即可使用，不得修改脚本内任何代码。

所有项目元数据与资产声明统一维护在仓库根 ``agent.json`` 中：
- ``sync``：按 ``agent.json`` 确定性派生各端原生清单与三端隔离插件 MCP 文件；
- ``check`` / ``list`` / ``apply`` / ``remove``：按四端原生 CLI 与目录规范分发
  ``plugin``、多独立 ``skill`` 与 3A 全局 ``mcp``。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Sync engine: agent-neutral-layout 2.4.0 (stdlib only, zero project config block).
ENGINE_VERSION = "2.4.0"
CLIENTS = ("claude", "codex", "grok", "agy")
CLIENT_SET = frozenset(CLIENTS)
ASSET_CHOICES = ("all", "plugin", "skill", "mcp")
COMMAND_TIMEOUT_SECONDS = 120
# POSIX shell 约定：126 = 找到但无法执行，127 = 命令或解释器不存在。
UNAVAILABLE_EXIT_CODES = frozenset({126, 127})
MAX_SKILL_BYTES = 24000
WINDOWS_LOCK_RETRIES = 5

DEFAULT_HOME_SUBPATHS: dict[str, tuple[str, ...]] = {
    "claude": (".claude",),
    "codex": (".codex",),
    "grok": (".grok",),
    "agy": (".gemini", "config"),
}
ISOLATION_ENV_VARS = (
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "GROK_HOME",
    "GEMINI_CONFIG_DIR",
    "AGY_CONFIG_DIR",
)

SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
SAFE_MCP_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
CODEX_ONLY_MCP_KEYS = frozenset(
    {
        "env_vars",
        "default_tools_approval_mode",
        "startup_timeout_sec",
        "tool_timeout_sec",
        "enabled_tools",
        "disabled_tools",
        "bearer_token_env_var",
    }
)
COMMON_STDIO_MCP_KEYS = frozenset({"command", "args", "env"})
COMMON_HTTP_MCP_KEYS = frozenset({"url", "headers"})
COMMON_MCP_KEYS = COMMON_STDIO_MCP_KEYS | COMMON_HTTP_MCP_KEYS
ALLOWED_TOP_LEVEL_KEYS = frozenset(
    {"schemaVersion", "marketplace", "plugins", "skills", "mcpServers"}
)
CLIENT_PLUGIN_ROOT_FILES: dict[str, tuple[Path, ...]] = {
    "claude": (
        Path(".claude-plugin") / "plugin.json",
        Path(".claude-plugin") / "mcp.json",
        Path("hooks.json"),
    ),
    "codex": (
        Path(".codex-plugin") / "plugin.json",
        Path(".codex-plugin") / "mcp.json",
        Path("hooks.json"),
    ),
    "grok": (
        Path(".claude-plugin") / "plugin.json",
        Path(".claude-plugin") / "mcp.json",
        Path("hooks.json"),
    ),
    "agy": (
        Path(".antigravity-plugin") / "plugin.json",
        Path("hooks.json"),
        Path("mcp_config.json"),
    ),
}
CLIENT_PLUGIN_ROOT_DIRS = (
    "skills",
    "rules",
    "agents",
    "hooks",
    "assets",
    "sidecars",
)
AGY_PLUGIN_ROOT_FILES = CLIENT_PLUGIN_ROOT_FILES["agy"]
AGY_PLUGIN_ROOT_DIRS = CLIENT_PLUGIN_ROOT_DIRS
IGNORED_PACKAGE_DIRS = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".git",
        ".venv",
        "node_modules",
    }
)
IGNORED_PACKAGE_FILES = frozenset({".DS_Store", "Thumbs.db"})
IGNORED_PACKAGE_SUFFIXES = frozenset({".pyc", ".pyo"})
STALE_MARKETPLACE_MARKER = "marketplace root does not contain a supported manifest"
STALE_MARKETPLACE_PATTERNS = (
    re.compile(r"-\s+`([^`]+)`\s+at\s+.*?:\s*marketplace root", re.IGNORECASE),
    re.compile(r"marketplace\s+['\"`]([^'\"`]+)['\"`]", re.IGNORECASE),
    re.compile(
        r"failed to load marketplace(?:s)?[^:]*:\s*['\"`]?([A-Za-z0-9][A-Za-z0-9_.-]*)['\"`]?\s*:",
        re.IGNORECASE,
    ),
    re.compile(
        r"marketplace\s+([A-Za-z0-9][A-Za-z0-9_.-]*)\s*:\s*marketplace root",
        re.IGNORECASE,
    ),
)


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def configure_logging() -> None:
    _configure_stdio_utf8()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )


class SyncError(RuntimeError):
    """报告契约校验、派生漂移、客户端命令或受管目录失败。"""


class ClientUnavailableError(SyncError):
    """客户端命令可被发现但无法运行（损坏安装、缺少解释器或无执行权限）。"""


@dataclass(frozen=True)
class MarketplaceSpec:
    name: str
    owner: str
    description: str
    display_name: str
    root: Path


@dataclass(frozen=True)
class McpServerSpec:
    name: str
    transport: str  # "stdio" | "http"
    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    overrides: dict[str, dict[str, Any]] = field(default_factory=dict)
    disabled_clients: frozenset[str] = field(default_factory=frozenset)


def mcp_enabled_for_client(spec: McpServerSpec, client: str) -> bool:
    return client not in spec.disabled_clients


def plugin_mcp_servers_for_client(
    plugin: PluginSpec, client: str
) -> dict[str, McpServerSpec]:
    return {
        name: srv
        for name, srv in plugin.mcp_servers.items()
        if mcp_enabled_for_client(srv, client)
    }


@dataclass(frozen=True)
class PluginSpec:
    name: str
    root: Path
    package: Path
    rel_path: str
    version: str
    description: str
    author: str | dict[str, str] | None = None
    homepage: str | None = None
    repository: str | dict[str, str] | None = None
    license: str | None = None
    keywords: tuple[str, ...] = ()
    category: str = "Developer Tools"
    codex_interface: dict[str, Any] | None = None
    mcp_servers: dict[str, McpServerSpec] = field(default_factory=dict)
    skill_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class SkillSpec:
    name: str
    source: Path


@dataclass(frozen=True)
class AgentManifest:
    root: Path
    schema_version: int
    marketplace: MarketplaceSpec | None
    plugins: tuple[PluginSpec, ...]
    skills: tuple[SkillSpec, ...]
    mcp_servers: dict[str, McpServerSpec]


@dataclass(frozen=True)
class ClientTarget:
    name: str
    command_prefix: tuple[str, ...]
    environment: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Command:
    arguments: tuple[str, ...]
    label: str


@dataclass(frozen=True)
class ClientPlan:
    client: str
    commands: tuple[Command, ...]
    verification: tuple[str, ...]
    selector: str
    needs_staging: bool = False
    warnings: tuple[str, ...] = ()


@dataclass
class Outcome:
    client: str
    status: str
    detail: str
    actions: list[str] = field(default_factory=list)


def default_repository_root() -> Path:
    return Path(__file__).resolve().parent.parent


def read_json(path: Path) -> Any:
    try:
        with path.open(encoding="utf-8-sig") as file:
            return json.load(file)
    except OSError as error:
        raise SyncError(f"could not read JSON file: {path}") from error
    except json.JSONDecodeError as error:
        raise SyncError(f"invalid JSON file: {path}: {error}") from error


def format_json(payload: Any) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SyncError(f"{field_name} must be a non-empty string")
    return value.strip()


def _require_https_url(value: Any, field_name: str) -> str:
    text = _require_non_empty_str(value, field_name)
    if not text.startswith("https://"):
        raise SyncError(f"{field_name} must start with https://")
    return text


def _validate_safe_name(value: Any, field_name: str, pattern: re.Pattern[str]) -> str:
    text = _require_non_empty_str(value, field_name)
    if not pattern.fullmatch(text):
        raise SyncError(
            f"{field_name} contains invalid characters ({text!r}); "
            f"must match {pattern.pattern}"
        )
    return text


def _resolve_repo_relative_dir(repo_root: Path, raw_path: Any, field_name: str) -> tuple[Path, str]:
    text = _require_non_empty_str(raw_path, field_name)
    candidate = Path(text)
    if candidate.is_absolute():
        raise SyncError(f"{field_name} must be a relative path inside the repository: {text}")
    resolved = (repo_root / candidate).resolve()
    root_resolved = repo_root.resolve()
    try:
        rel = resolved.relative_to(root_resolved)
    except ValueError as error:
        raise SyncError(f"{field_name} escapes repository root: {text}") from error
    if not resolved.is_dir():
        raise SyncError(f"{field_name} directory does not exist: {resolved}")
    posix_rel = rel.as_posix()
    normalized_rel = "." if posix_rel == "." else f"./{posix_rel}"
    return resolved, normalized_rel


def _parse_author(raw: Any, field_name: str) -> str | dict[str, str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return _require_non_empty_str(raw, field_name)
    if isinstance(raw, dict):
        result: dict[str, str] = {
            "name": _require_non_empty_str(raw.get("name"), f"{field_name}.name")
        }
        if "email" in raw and raw["email"] is not None:
            result["email"] = _require_non_empty_str(raw["email"], f"{field_name}.email")
        if "url" in raw and raw["url"] is not None:
            result["url"] = _require_https_url(raw["url"], f"{field_name}.url")
        unknown = set(raw) - {"name", "email", "url"}
        if unknown:
            raise SyncError(f"{field_name} has unsupported fields: {', '.join(sorted(unknown))}")
        return result
    raise SyncError(f"{field_name} must be a string or an object")


def _parse_repository(raw: Any, field_name: str) -> str | dict[str, str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return _require_https_url(raw, field_name)
    if isinstance(raw, dict):
        result: dict[str, str] = {}
        if "type" in raw and raw["type"] is not None:
            result["type"] = _require_non_empty_str(raw["type"], f"{field_name}.type")
        result["url"] = _require_https_url(raw.get("url"), f"{field_name}.url")
        unknown = set(raw) - {"type", "url"}
        if unknown:
            raise SyncError(f"{field_name} has unsupported fields: {', '.join(sorted(unknown))}")
        return result
    raise SyncError(f"{field_name} must be an https:// URL string or an object")


def _parse_string_dict(raw: Any, field_name: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SyncError(f"{field_name} must be a JSON object")
    result: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise SyncError(f"{field_name} keys must be non-empty strings")
        if not isinstance(value, str):
            raise SyncError(f"{field_name}.{key} must be a string")
        result[key] = value
    return result


def parse_mcp_servers(
    raw: Any, field_name: str, *, for_plugin: bool = False
) -> dict[str, McpServerSpec]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SyncError(f"{field_name} must be a JSON object")
    servers: dict[str, McpServerSpec] = {}
    for raw_name, entry in raw.items():
        name = _validate_safe_name(raw_name, f"{field_name} key", SAFE_MCP_NAME)
        if not isinstance(entry, dict):
            raise SyncError(f"{field_name}.{name} must be a JSON object")

        for key in sorted(entry):
            if key in CODEX_ONLY_MCP_KEYS:
                raise SyncError(
                    f"{field_name}.{name} contains Codex-only field '{key}' in common "
                    f"section; move it into overrides.codex"
                )
            if key not in COMMON_MCP_KEYS and key != "overrides":
                raise SyncError(
                    f"{field_name}.{name} contains unsupported field '{key}'"
                )

        has_command = "command" in entry and entry["command"] is not None
        has_url = "url" in entry and entry["url"] is not None
        if has_command == has_url:
            raise SyncError(
                f"{field_name}.{name} must declare exactly one of 'command' (stdio) or 'url' (http)"
            )

        overrides_raw = entry.get("overrides")
        overrides: dict[str, dict[str, Any]] = {}
        disabled_clients: set[str] = set()
        if overrides_raw is not None:
            if not isinstance(overrides_raw, dict):
                raise SyncError(f"{field_name}.{name}.overrides must be a JSON object")
            for client_key, client_override in overrides_raw.items():
                if client_key not in CLIENT_SET:
                    raise SyncError(
                        f"{field_name}.{name}.overrides has invalid client '{client_key}'; "
                        f"allowed: {', '.join(CLIENTS)}"
                    )
                if client_override is None:
                    disabled_clients.add(client_key)
                    continue
                if not isinstance(client_override, dict):
                    raise SyncError(
                        f"{field_name}.{name}.overrides.{client_key} must be a JSON object or null"
                    )
                if client_key == "agy":
                    bad_agy = sorted(k for k in client_override if k in CODEX_ONLY_MCP_KEYS)
                    if bad_agy:
                        raise SyncError(
                            f"{field_name}.{name}.overrides.agy cannot contain Codex-only "
                            f"fields: {', '.join(bad_agy)}"
                        )
                overrides[client_key] = dict(client_override)

        if disabled_clients == CLIENT_SET:
            raise SyncError(
                f"{field_name}.{name}.overrides disables all clients; at least one client must remain enabled"
            )
        if for_plugin and (("claude" in disabled_clients) != ("grok" in disabled_clients)):
            raise SyncError(
                f"{field_name}.{name}.overrides cannot disable only one of 'claude' or 'grok' "
                "for plugin MCP servers because both share .claude-plugin/mcp.json"
            )

        if has_command:
            if "headers" in entry:
                raise SyncError(f"{field_name}.{name} stdio server cannot declare 'headers'")
            command = _require_non_empty_str(entry["command"], f"{field_name}.{name}.command")
            raw_args = entry.get("args", [])
            if not isinstance(raw_args, list) or not all(isinstance(a, str) for a in raw_args):
                raise SyncError(f"{field_name}.{name}.args must be a list of strings")
            env = _parse_string_dict(entry.get("env"), f"{field_name}.{name}.env")
            servers[name] = McpServerSpec(
                name=name,
                transport="stdio",
                command=command,
                args=tuple(raw_args),
                env=env,
                overrides=overrides,
                disabled_clients=frozenset(disabled_clients),
            )
        else:
            if "args" in entry or "env" in entry:
                raise SyncError(
                    f"{field_name}.{name} http server cannot declare 'args' or 'env'"
                )
            url = _require_non_empty_str(entry["url"], f"{field_name}.{name}.url")
            if not (url.startswith("http://") or url.startswith("https://")):
                raise SyncError(
                    f"{field_name}.{name}.url must start with http:// or https://"
                )
            if url.rstrip("/").lower().endswith("/sse"):
                raise SyncError(
                    f"{field_name}.{name}.url uses legacy /sse transport which is unsupported "
                    f"by Codex and Antigravity; use Streamable HTTP or a stdio bridge"
                )
            headers = _parse_string_dict(entry.get("headers"), f"{field_name}.{name}.headers")
            servers[name] = McpServerSpec(
                name=name,
                transport="http",
                url=url,
                headers=headers,
                overrides=overrides,
                disabled_clients=frozenset(disabled_clients),
            )
    return servers


def skill_frontmatter_name(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise SyncError(f"could not read skill file: {path}") from error
    if not text.startswith("---"):
        return None
    match = re.match(r"---\s*\r?\n(.*?)\r?\n---", text, flags=re.DOTALL)
    if match is None:
        return None
    name_match = re.search(
        r"^name:\s*['\"]?([^'\"\s#]+)", match.group(1), flags=re.MULTILINE
    )
    return name_match.group(1) if name_match else None


def _discover_plugin_skills(package: Path) -> tuple[tuple[str, ...], dict[str, Path]]:
    skills_dir = package / "skills"
    if not skills_dir.is_dir():
        raise SyncError(f"plugin package must contain skills/ directory: {skills_dir}")
    discovered: dict[str, Path] = {}
    for child in sorted(skills_dir.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or child.name.startswith(".") or child.name == "__pycache__":
            continue
        skill_name = _validate_safe_name(child.name, f"plugin skill directory {child}", SAFE_NAME)
        skill_md = child / "SKILL.md"
        if not skill_md.is_file():
            raise SyncError(f"plugin skill directory is missing SKILL.md: {child}")
        frontmatter = skill_frontmatter_name(skill_md)
        if frontmatter != skill_name:
            raise SyncError(
                f"SKILL.md frontmatter name ({frontmatter!r}) must match directory name "
                f"({skill_name!r}): {skill_md}"
            )
        if skill_md.stat().st_size > MAX_SKILL_BYTES:
            logging.warning(
                "skill=%s path=%s size=%d exceeds AGY %d-byte guidance",
                skill_name,
                skill_md,
                skill_md.stat().st_size,
                MAX_SKILL_BYTES,
            )
        discovered[skill_name] = child.resolve()
    if not discovered:
        raise SyncError(f"plugin package must contain at least one skills/*/SKILL.md: {skills_dir}")
    return tuple(sorted(discovered)), discovered


def load_manifest(repo_root: Path) -> AgentManifest:
    root = repo_root.resolve()
    manifest_path = root / "agent.json"
    if not manifest_path.is_file():
        raise SyncError(f"agent.json not found in repository root: {manifest_path}")
    data = read_json(manifest_path)
    if not isinstance(data, dict):
        raise SyncError(f"agent.json must be a JSON object: {manifest_path}")

    unknown_top = set(data) - ALLOWED_TOP_LEVEL_KEYS
    if unknown_top:
        raise SyncError(
            f"agent.json contains unsupported top-level keys: {', '.join(sorted(unknown_top))}"
        )

    schema_version = data.get("schemaVersion")
    if type(schema_version) is not int or schema_version != 1:
        raise SyncError("agent.json schemaVersion must be integer 1")

    raw_plugins = data.get("plugins", [])
    if not isinstance(raw_plugins, list):
        raise SyncError("agent.json plugins must be a JSON array")

    marketplace: MarketplaceSpec | None = None
    raw_marketplace = data.get("marketplace")
    if raw_plugins:
        if not isinstance(raw_marketplace, dict):
            raise SyncError("agent.json marketplace object is required when plugins is non-empty")
        mp_name = _validate_safe_name(raw_marketplace.get("name"), "marketplace.name", SAFE_NAME)
        mp_owner = _require_non_empty_str(raw_marketplace.get("owner"), "marketplace.owner")
        mp_desc = _require_non_empty_str(
            raw_marketplace.get("description"), "marketplace.description"
        )
        mp_display = (
            _require_non_empty_str(raw_marketplace["displayName"], "marketplace.displayName")
            if raw_marketplace.get("displayName") is not None
            else mp_name
        )
        marketplace = MarketplaceSpec(
            name=mp_name,
            owner=mp_owner,
            description=mp_desc,
            display_name=mp_display,
            root=root,
        )
    elif raw_marketplace is not None and not isinstance(raw_marketplace, dict):
        raise SyncError("agent.json marketplace must be a JSON object")

    plugins: list[PluginSpec] = []
    seen_plugin_names: set[str] = set()
    plugin_skill_names: dict[str, str] = {}
    plugin_skill_paths: dict[str, str] = {}
    plugin_mcp_names: dict[str, str] = {}

    for index, raw_plugin in enumerate(raw_plugins):
        prefix = f"plugins[{index}]"
        if not isinstance(raw_plugin, dict):
            raise SyncError(f"{prefix} must be a JSON object")
        name = _validate_safe_name(raw_plugin.get("name"), f"{prefix}.name", SAFE_NAME)
        if name in seen_plugin_names:
            raise SyncError(f"duplicate plugin name in agent.json: {name}")
        seen_plugin_names.add(name)

        package, rel_path = _resolve_repo_relative_dir(root, raw_plugin.get("path"), f"{prefix}.path")
        version = _require_non_empty_str(raw_plugin.get("version"), f"{prefix}.version")
        description = _require_non_empty_str(
            raw_plugin.get("description"), f"{prefix}.description"
        )
        author = _parse_author(raw_plugin.get("author"), f"{prefix}.author")
        homepage = (
            _require_https_url(raw_plugin["homepage"], f"{prefix}.homepage")
            if raw_plugin.get("homepage") is not None
            else None
        )
        repository = _parse_repository(raw_plugin.get("repository"), f"{prefix}.repository")
        license_name = (
            _require_non_empty_str(raw_plugin["license"], f"{prefix}.license")
            if raw_plugin.get("license") is not None
            else None
        )
        raw_keywords = raw_plugin.get("keywords", [])
        if not isinstance(raw_keywords, list) or not all(
            isinstance(item, str) and item.strip() for item in raw_keywords
        ):
            raise SyncError(f"{prefix}.keywords must be a list of non-empty strings")
        category = (
            _require_non_empty_str(raw_plugin["category"], f"{prefix}.category")
            if raw_plugin.get("category") is not None
            else "Developer Tools"
        )
        codex_interface = raw_plugin.get("codexInterface")
        if codex_interface is not None and not isinstance(codex_interface, dict):
            raise SyncError(f"{prefix}.codexInterface must be a JSON object")
        plugin_mcps = parse_mcp_servers(
            raw_plugin.get("mcpServers"), f"{prefix}.mcpServers", for_plugin=True
        )
        for mcp_name in plugin_mcps:
            if mcp_name in plugin_mcp_names:
                raise SyncError(
                    f"duplicate plugin MCP server '{mcp_name}' in plugins "
                    f"'{plugin_mcp_names[mcp_name]}' and '{name}'"
                )
            plugin_mcp_names[mcp_name] = name

        skill_names, skill_map = _discover_plugin_skills(package)
        for skill_name, skill_path in skill_map.items():
            if skill_name in plugin_skill_names:
                raise SyncError(
                    f"duplicate skill '{skill_name}' across plugins "
                    f"'{plugin_skill_names[skill_name]}' and '{name}'"
                )
            plugin_skill_names[skill_name] = name
            plugin_skill_paths[normalize_path_key(skill_path)] = f"{name}:{skill_name}"

        plugins.append(
            PluginSpec(
                name=name,
                root=root,
                package=package,
                rel_path=rel_path,
                version=version,
                description=description,
                author=author,
                homepage=homepage,
                repository=repository,
                license=license_name,
                keywords=tuple(item.strip() for item in raw_keywords),
                category=category,
                codex_interface=dict(codex_interface) if codex_interface is not None else None,
                mcp_servers=plugin_mcps,
                skill_names=skill_names,
            )
        )

    raw_skills = data.get("skills", [])
    if not isinstance(raw_skills, list):
        raise SyncError("agent.json skills must be a JSON array")
    skills: list[SkillSpec] = []
    seen_standalone_skills: set[str] = set()
    for index, raw_skill in enumerate(raw_skills):
        prefix = f"skills[{index}]"
        if not isinstance(raw_skill, dict):
            raise SyncError(f"{prefix} must be a JSON object")
        skill_name = _validate_safe_name(raw_skill.get("name"), f"{prefix}.name", SAFE_NAME)
        if skill_name in seen_standalone_skills:
            raise SyncError(f"duplicate standalone skill name in agent.json: {skill_name}")
        if skill_name in plugin_skill_names:
            raise SyncError(
                f"standalone skill '{skill_name}' conflicts with plugin skill in "
                f"plugin '{plugin_skill_names[skill_name]}'"
            )
        seen_standalone_skills.add(skill_name)
        source, _ = _resolve_repo_relative_dir(root, raw_skill.get("path"), f"{prefix}.path")
        if normalize_path_key(source) in plugin_skill_paths:
            raise SyncError(
                f"standalone skill '{skill_name}' points to the same directory as plugin skill "
                f"'{plugin_skill_paths[normalize_path_key(source)]}'"
            )
        skill_md = source / "SKILL.md"
        if not skill_md.is_file():
            raise SyncError(f"standalone skill directory is missing SKILL.md: {source}")
        frontmatter = skill_frontmatter_name(skill_md)
        if frontmatter != skill_name:
            raise SyncError(
                f"SKILL.md frontmatter name ({frontmatter!r}) must equal skill name "
                f"({skill_name!r}): {skill_md}"
            )
        if skill_md.stat().st_size > MAX_SKILL_BYTES:
            logging.warning(
                "skill=%s path=%s size=%d exceeds AGY %d-byte guidance",
                skill_name,
                skill_md,
                skill_md.stat().st_size,
                MAX_SKILL_BYTES,
            )
        skills.append(SkillSpec(name=skill_name, source=source))

    global_mcps = parse_mcp_servers(data.get("mcpServers"), "mcpServers")
    for mcp_name in global_mcps:
        if mcp_name in plugin_mcp_names:
            raise SyncError(
                f"global MCP server '{mcp_name}' conflicts with plugin MCP server in "
                f"plugin '{plugin_mcp_names[mcp_name]}'"
            )

    return AgentManifest(
        root=root,
        schema_version=schema_version,
        marketplace=marketplace,
        plugins=tuple(plugins),
        skills=tuple(skills),
        mcp_servers=global_mcps,
    )


def render_mcp_entry_for_client(spec: McpServerSpec, client: str) -> dict[str, Any]:
    entry: dict[str, Any] = {}
    if spec.transport == "stdio":
        assert spec.command is not None
        entry["command"] = spec.command
        if spec.args:
            entry["args"] = list(spec.args)
        if spec.env:
            entry["env"] = dict(spec.env)
    else:
        assert spec.url is not None
        entry["url"] = spec.url
        if spec.headers:
            entry["headers"] = dict(spec.headers)

    override = spec.overrides.get(client)
    if override:
        for key, value in override.items():
            if client == "agy" and key in CODEX_ONLY_MCP_KEYS:
                continue
            entry[key] = value
    return entry


def _agy_author(author: str | dict[str, str] | None) -> str | dict[str, str] | None:
    if author is None or isinstance(author, str):
        return author
    result: dict[str, str] = {"name": author["name"]}
    url = author.get("url")
    if isinstance(url, str) and url.startswith("https://"):
        result["url"] = url
    return result


def render_derived_files(manifest: AgentManifest) -> tuple[dict[Path, bytes], list[Path]]:
    expected: dict[Path, bytes] = {}
    stale_candidates: list[Path] = []
    root = manifest.root

    claude_mp_path = root / ".claude-plugin" / "marketplace.json"
    codex_mp_path = root / ".agents" / "plugins" / "marketplace.json"

    if manifest.plugins:
        assert manifest.marketplace is not None
        mp = manifest.marketplace
        expected[claude_mp_path] = format_json(
            {
                "name": mp.name,
                "description": mp.description,
                "owner": {"name": mp.owner},
                "plugins": [
                    {"name": plugin.name, "source": plugin.rel_path}
                    for plugin in manifest.plugins
                ],
            }
        )
        expected[codex_mp_path] = format_json(
            {
                "name": mp.name,
                "interface": {"displayName": mp.display_name},
                "plugins": [
                    {
                        "name": plugin.name,
                        "source": {"source": "local", "path": plugin.rel_path},
                        "policy": {
                            "installation": "AVAILABLE",
                            "authentication": "ON_INSTALL",
                            "products": ["CODEX"],
                        },
                        "category": plugin.category,
                    }
                    for plugin in manifest.plugins
                ],
            }
        )
    else:
        stale_candidates.extend([claude_mp_path, codex_mp_path])

    for plugin in manifest.plugins:
        pkg = plugin.package
        claude_mcps = plugin_mcp_servers_for_client(plugin, "claude")
        codex_mcps = plugin_mcp_servers_for_client(plugin, "codex")
        agy_mcps = plugin_mcp_servers_for_client(plugin, "agy")

        claude_manifest: dict[str, Any] = {
            "name": plugin.name,
            "version": plugin.version,
            "description": plugin.description,
        }
        if plugin.author is not None:
            claude_manifest["author"] = plugin.author
        if plugin.homepage is not None:
            claude_manifest["homepage"] = plugin.homepage
        if plugin.repository is not None:
            claude_manifest["repository"] = plugin.repository
        if plugin.license is not None:
            claude_manifest["license"] = plugin.license
        if plugin.keywords:
            claude_manifest["keywords"] = list(plugin.keywords)
        if claude_mcps:
            claude_manifest["mcpServers"] = "./.claude-plugin/mcp.json"
        expected[pkg / ".claude-plugin" / "plugin.json"] = format_json(claude_manifest)

        codex_manifest: dict[str, Any] = {
            "name": plugin.name,
            "version": plugin.version,
            "description": plugin.description,
        }
        if plugin.author is not None:
            codex_manifest["author"] = plugin.author
        if plugin.repository is not None:
            codex_manifest["repository"] = plugin.repository
        if plugin.license is not None:
            codex_manifest["license"] = plugin.license
        if plugin.keywords:
            codex_manifest["keywords"] = list(plugin.keywords)
        codex_manifest["skills"] = "./skills/"
        if codex_mcps:
            codex_manifest["mcpServers"] = "./.codex-plugin/mcp.json"
        if plugin.codex_interface is not None:
            codex_manifest["interface"] = plugin.codex_interface
        expected[pkg / ".codex-plugin" / "plugin.json"] = format_json(codex_manifest)

        agy_manifest: dict[str, Any] = {
            "name": plugin.name,
            "version": plugin.version,
            "description": plugin.description,
        }
        agy_author = _agy_author(plugin.author)
        if agy_author is not None:
            agy_manifest["author"] = agy_author
        if plugin.homepage is not None:
            agy_manifest["homepage"] = plugin.homepage
        if plugin.repository is not None:
            agy_manifest["repository"] = plugin.repository
        if plugin.license is not None:
            agy_manifest["license"] = plugin.license
        if plugin.keywords:
            agy_manifest["keywords"] = list(plugin.keywords)
        expected[pkg / ".antigravity-plugin" / "plugin.json"] = format_json(agy_manifest)

        claude_mcp_path = pkg / ".claude-plugin" / "mcp.json"
        codex_mcp_path = pkg / ".codex-plugin" / "mcp.json"
        agy_mcp_path = pkg / "mcp_config.json"

        # Legacy root files that conflict with standardized layout / AGY --strict
        stale_candidates.extend([pkg / ".mcp.json", pkg / "plugin.json"])

        if claude_mcps:
            expected[claude_mcp_path] = format_json(
                {
                    "mcpServers": {
                        srv_name: render_mcp_entry_for_client(srv, "claude")
                        for srv_name, srv in claude_mcps.items()
                    }
                }
            )
        else:
            stale_candidates.append(claude_mcp_path)

        if codex_mcps:
            expected[codex_mcp_path] = format_json(
                {
                    "mcpServers": {
                        srv_name: render_mcp_entry_for_client(srv, "codex")
                        for srv_name, srv in codex_mcps.items()
                    }
                }
            )
        else:
            stale_candidates.append(codex_mcp_path)

        if agy_mcps:
            expected[agy_mcp_path] = format_json(
                {
                    "mcpServers": {
                        srv_name: render_mcp_entry_for_client(srv, "agy")
                        for srv_name, srv in agy_mcps.items()
                    }
                }
            )
        else:
            stale_candidates.append(agy_mcp_path)

    # Deduplicate stale candidates and ensure we never mark an expected path as stale
    expected_keys = {normalize_path_key(p) for p in expected}
    unique_stale: list[Path] = []
    seen_stale: set[str] = set()
    for path in stale_candidates:
        key = normalize_path_key(path)
        if key in expected_keys or key in seen_stale:
            continue
        seen_stale.add(key)
        unique_stale.append(path)

    return expected, unique_stale


def _normalized_bytes(path: Path) -> bytes:
    return path.read_bytes().replace(b"\r\n", b"\n")


def sync_manifests(manifest: AgentManifest, *, dry_run: bool) -> list[Outcome]:
    expected, stale_candidates = render_derived_files(manifest)
    outcomes: list[Outcome] = []
    changed = 0

    for path, content in expected.items():
        rel = path.relative_to(manifest.root).as_posix()
        if path.is_file() and _normalized_bytes(path) == content:
            logging.info("sync path=%s action=up-to-date", rel)
            outcomes.append(Outcome("repo", "up-to-date", rel))
            continue
        action = "update" if path.exists() else "create"
        changed += 1
        logging.info("sync path=%s action=%s dry_run=%s", rel, action, dry_run)
        if not dry_run:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        outcomes.append(Outcome("repo", "planned" if dry_run else action, rel, [action]))

    for stale in stale_candidates:
        if not stale.exists() and not stale.is_symlink():
            continue
        rel = stale.relative_to(manifest.root).as_posix()
        changed += 1
        logging.info("sync path=%s action=remove-stale dry_run=%s", rel, dry_run)
        if not dry_run:
            stale.unlink()
        outcomes.append(
            Outcome("repo", "planned" if dry_run else "removed", rel, ["remove stale file"])
        )

    if changed == 0:
        logging.info("sync status=clean message=all derived manifests are up to date")
    return outcomes


def check_derived_drift(manifest: AgentManifest) -> None:
    expected, stale_candidates = render_derived_files(manifest)
    drifts: list[str] = []

    for path, content in expected.items():
        rel = path.relative_to(manifest.root).as_posix()
        if not path.is_file():
            drifts.append(f"missing derived file: {rel}")
            continue
        if _normalized_bytes(path) != content:
            drifts.append(f"drifted derived file: {rel}")

    for stale in stale_candidates:
        if stale.exists() or stale.is_symlink():
            rel = stale.relative_to(manifest.root).as_posix()
            drifts.append(f"stale or legacy file present: {rel}")

    if drifts:
        raise SyncError(
            "derived manifests are out of sync with agent.json; run "
            "'python scripts/agent.py sync' first:\n- " + "\n- ".join(drifts)
        )


def resolve_executable(
    executable: str,
    find_command: Callable[[str], str | None] = shutil.which,
) -> tuple[str, ...] | None:
    resolved: str | None = None
    if os.name == "nt":
        # Prefer .exe and .cmd shims before falling back to .ps1 or generic lookup
        base = Path(executable)
        if not base.suffix:
            for ext in (".exe", ".cmd", ".bat"):
                candidate = find_command(executable + ext)
                if candidate is not None:
                    resolved = candidate
                    break
        if resolved is None:
            resolved = find_command(executable)
    else:
        resolved = find_command(executable)

    if resolved is None:
        return None
    if resolved.lower().endswith(".ps1"):
        return ("powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", resolved)
    return (resolved,)


def client_environment() -> dict[str, str]:
    env = dict(os.environ)
    for var in ISOLATION_ENV_VARS:
        env.pop(var, None)
    return env


def select_targets(
    requested: Sequence[str],
    explicit: bool,
    strict: bool,
    asset_label: str,
    find_command: Callable[[str], str | None] = shutil.which,
) -> tuple[list[ClientTarget], list[Outcome]]:
    missing: list[str] = []
    ready: list[ClientTarget] = []
    outcomes: list[Outcome] = []
    env = client_environment()

    for client in requested:
        prefix = resolve_executable(client, find_command=find_command)
        if prefix is None:
            detail = f"{client} command is not installed"
            if explicit or strict:
                missing.append(f"{client}: {detail}")
            else:
                logging.warning(
                    "client=%s asset=%s action=skip reason=%s",
                    client,
                    asset_label,
                    detail,
                )
                outcomes.append(Outcome(client, "skipped", detail))
            continue
        ready.append(ClientTarget(client, prefix, env))

    if missing:
        raise SyncError(
            "required client commands are unavailable: " + "; ".join(missing)
        )
    if not ready:
        logging.warning(
            "asset=%s action=skip reason=no supported agent client command is installed",
            asset_label,
        )
    return ready, outcomes


def skip_unavailable_target(
    target: ClientTarget,
    error: ClientUnavailableError,
    asset_label: str,
    outcomes: list[Outcome],
) -> None:
    """自动模式下把可发现但无法运行的客户端记为 skipped，而不是整体失败。"""
    detail = f"{target.name} command is installed but cannot run: {error}"
    logging.warning(
        "client=%s asset=%s action=skip reason=%s",
        target.name,
        asset_label,
        detail,
    )
    outcomes.append(Outcome(target.name, "skipped", detail))


class CommandRunner:
    def __init__(self, cwd: Path) -> None:
        self.cwd = cwd

    def inspect(self, target: ClientTarget, arguments: Sequence[str]) -> Any:
        completed = self._run(target, arguments)
        try:
            return json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise SyncError(
                f"{target.name} returned invalid JSON while running {' '.join(arguments)}"
            ) from error

    def change(self, target: ClientTarget, arguments: Sequence[str]) -> str:
        completed = self._run(target, arguments)
        return completed.stdout

    def _run(
        self, target: ClientTarget, arguments: Sequence[str]
    ) -> subprocess.CompletedProcess[str]:
        cmd = [*target.command_prefix, *arguments]
        try:
            completed = subprocess.run(
                cmd,
                cwd=self.cwd,
                env=target.environment or None,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=COMMAND_TIMEOUT_SECONDS,
                check=False,
            )
        except OSError as error:
            raise ClientUnavailableError(
                f"could not execute {target.name} CLI ({cmd[0]}): {error}"
            ) from error
        except subprocess.TimeoutExpired as error:
            raise SyncError(
                f"{target.name} CLI timed out after {COMMAND_TIMEOUT_SECONDS}s while running "
                f"{' '.join(arguments)}"
            ) from error
        if completed.returncode != 0:
            details = [
                f"{target.name} CLI failed while running {' '.join(arguments)} "
                f"(exit code {completed.returncode})"
            ]
            for stream, output in (("stderr", completed.stderr), ("stdout", completed.stdout)):
                if output and output.strip():
                    details.append(f"{stream}: {output.strip()}")
            if completed.returncode in UNAVAILABLE_EXIT_CODES:
                raise ClientUnavailableError("\n".join(details))
            raise SyncError("\n".join(details))
        return completed


def normalize_path_key(value: Path | str) -> str:
    text = str(value)
    if text.startswith("\\\\?\\"):
        text = text[4:]
    return os.path.normcase(os.path.normpath(text))


def same_path(left: Path | str, right: Path | str) -> bool:
    return normalize_path_key(left) == normalize_path_key(right)


def resolve_path(root: Path, value: str) -> Path:
    text = value[4:] if value.startswith("\\\\?\\") else value
    path = Path(text)
    return (path if path.is_absolute() else root / path).resolve()


def client_home(client: str) -> Path:
    return (Path.home().joinpath(*DEFAULT_HOME_SUBPATHS[client])).resolve()


def claude_user_json_path() -> Path:
    return (Path.home() / ".claude.json").resolve()


def agy_mcp_config_path() -> Path:
    return (client_home("agy") / "mcp_config.json").resolve()


def _retry_on_permission_error(operation: Callable[[], Any], description: str) -> None:
    for attempt in range(WINDOWS_LOCK_RETRIES):
        try:
            operation()
            return
        except PermissionError as error:
            if attempt == WINDOWS_LOCK_RETRIES - 1:
                raise SyncError(
                    f"{description} failed due to file lock ({error}); "
                    "close active client sessions holding this directory and retry"
                ) from error
            time.sleep(0.15 * (attempt + 1))


def _is_windows() -> bool:
    return os.name == "nt"


def _normalize_reported_path(value: object) -> Path | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value[4:] if value.startswith("\\\\?\\") else value
    return Path(text)


def _is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            if bool(is_junction()):
                return True
        except OSError:
            pass
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    file_attrs = getattr(st, "st_file_attributes", 0)
    return bool(reparse_flag and (file_attrs & reparse_flag))


def _remove_link_or_junction(path: Path) -> None:
    if not _is_link_or_junction(path):
        return

    def remove_link() -> None:
        if not _is_link_or_junction(path):
            return
        if os.name == "nt":
            try:
                os.rmdir(path)
                return
            except OSError:
                pass
        path.unlink()

    _retry_on_permission_error(remove_link, f"removing linked path {path}")


def _collect_client_plugin_files(
    package: Path, client: str, *, require_manifest: bool = True
) -> dict[str, Path]:
    root_files = CLIENT_PLUGIN_ROOT_FILES[client]
    manifest_rel = root_files[0]
    source_manifest = package / manifest_rel
    if require_manifest and not source_manifest.is_file():
        raise SyncError(f"{client} manifest missing: {source_manifest}")

    collected: dict[str, Path] = {}
    for rel_path in root_files:
        src = package / rel_path
        if src.is_file():
            collected[rel_path.as_posix()] = src

    for dirname in CLIENT_PLUGIN_ROOT_DIRS:
        root_dir = package / dirname
        if not root_dir.is_dir():
            continue
        for current_root, dirnames, filenames in os.walk(root_dir, followlinks=False):
            current = Path(current_root)
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d not in IGNORED_PACKAGE_DIRS and not _is_link_or_junction(current / d)
            )
            for filename in sorted(filenames):
                if filename in IGNORED_PACKAGE_FILES:
                    continue
                src = current / filename
                if src.suffix in IGNORED_PACKAGE_SUFFIXES:
                    continue
                if _is_link_or_junction(src) or not src.is_file():
                    continue
                rel = src.relative_to(package).as_posix()
                collected[rel] = src
    return collected


def _collect_agy_plugin_files(package: Path) -> dict[str, Path]:
    return _collect_client_plugin_files(package, "agy", require_manifest=True)


def _read_client_plugin_snapshot(root: Path, client: str) -> dict[str, bytes] | None:
    if not root.is_dir():
        return None
    manifest_rel = CLIENT_PLUGIN_ROOT_FILES[client][0]
    if not (root / manifest_rel).is_file():
        return None
    files = _collect_client_plugin_files(root, client, require_manifest=False)
    return {rel: src.read_bytes() for rel, src in sorted(files.items())}


def _read_agy_tree_snapshot(
    root: Path, files: dict[str, Path] | None = None
) -> dict[str, bytes] | None:
    if _is_link_or_junction(root) or not root.is_dir():
        return None
    if files is not None:
        return {rel: src.read_bytes() for rel, src in sorted(files.items())}

    snapshot: dict[str, bytes] = {}
    for current_root, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(current_root)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in IGNORED_PACKAGE_DIRS:
                continue
            if _is_link_or_junction(current / d):
                return None
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for filename in sorted(filenames):
            if filename in IGNORED_PACKAGE_FILES:
                continue
            path = current / filename
            if path.suffix in IGNORED_PACKAGE_SUFFIXES:
                continue
            if _is_link_or_junction(path) or not path.is_file():
                return None
            snapshot[path.relative_to(root).as_posix()] = path.read_bytes()
    return snapshot


def _stage_agy_plugin_tree(plugin: PluginSpec, stage_dir: Path) -> dict[str, Path]:
    files = _collect_agy_plugin_files(plugin.package)
    for rel, src in files.items():
        dest = stage_dir / Path(*rel.split("/"))
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    return files


def _agy_installation_is_current(
    plugin: PluginSpec, record: dict[str, Any] | None
) -> bool:
    if record is None:
        return False
    installed_path = _normalize_reported_path(record.get("path"))
    if installed_path is None or _is_link_or_junction(installed_path) or not installed_path.is_dir():
        return False
    reported_skills = set(record.get("skills") or ())
    if not set(plugin.skill_names).issubset(reported_skills):
        return False
    reported_mcps = set(record.get("mcpServers") or ())
    expected_agy_mcps = set(plugin_mcp_servers_for_client(plugin, "agy"))
    if not expected_agy_mcps.issubset(reported_mcps):
        return False
    expected = _read_agy_tree_snapshot(plugin.package, _collect_agy_plugin_files(plugin.package))
    actual = _read_agy_tree_snapshot(installed_path)
    return expected is not None and actual == expected


def _version_matches(expected: str | None, reported: object) -> bool:
    if not expected:
        return True
    return isinstance(reported, str) and reported == expected


def _claude_installation_is_current(
    plugin: PluginSpec, record: dict[str, Any] | None
) -> bool:
    if record is None or not _version_matches(plugin.version, record.get("version")):
        return False
    installed_path = _normalize_reported_path(record.get("installPath"))
    if installed_path is None or _is_link_or_junction(installed_path) or not installed_path.is_dir():
        return False
    expected = _read_client_plugin_snapshot(plugin.package, "claude")
    actual = _read_client_plugin_snapshot(installed_path, "claude")
    return expected is not None and actual == expected


def _codex_cache_dir(
    plugin: PluginSpec, marketplace: MarketplaceSpec, version: object
) -> Path | None:
    if not isinstance(version, str) or not version.strip():
        return None
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.+_-]*", version):
        return None
    return client_home("codex") / "plugins" / "cache" / marketplace.name / plugin.name / version


def _codex_installation_is_current(
    plugin: PluginSpec, marketplace: MarketplaceSpec, record: dict[str, Any] | None
) -> bool:
    if record is None or not _version_matches(plugin.version, record.get("version")):
        return False
    cache_path = _codex_cache_dir(plugin, marketplace, record.get("version"))
    if cache_path is None or _is_link_or_junction(cache_path) or not cache_path.is_dir():
        return False
    expected = _read_client_plugin_snapshot(plugin.package, "codex")
    actual = _read_client_plugin_snapshot(cache_path, "codex")
    return expected is not None and actual == expected


def _grok_installation_is_current(
    plugin: PluginSpec, record: dict[str, Any] | None
) -> bool:
    if record is None or not _version_matches(plugin.version, record.get("version")):
        return False
    installed_path = _normalize_reported_path(record.get("path"))
    if installed_path is None or not installed_path.is_dir():
        return False
    if _is_link_or_junction(installed_path):
        # On Windows, legacy junctions must be replaced with native real-directory installs.
        if os.name == "nt":
            return False
        try:
            return same_path(installed_path.resolve(), plugin.package.resolve())
        except OSError:
            return False
    expected = _read_client_plugin_snapshot(plugin.package, "grok")
    actual = _read_client_plugin_snapshot(installed_path, "grok")
    return expected is not None and actual == expected


def _unlink_legacy_grok_cache(
    plugin: PluginSpec, target: ClientTarget, runner: CommandRunner
) -> None:
    if os.name != "nt":
        return
    installed = exact_record(
        records(runner.inspect(target, ("plugin", "list", "--json")), "plugins"),
        "name",
        plugin.name,
    )
    if installed is None:
        return
    cache_path = _normalize_reported_path(installed.get("path"))
    if cache_path is not None and _is_link_or_junction(cache_path):
        logging.info(
            "client=grok plugin=%s action=unlink-legacy-cache path=%s",
            plugin.name,
            cache_path,
        )
        _remove_link_or_junction(cache_path)


def records(payload: Any, field_name: str) -> list[dict[str, Any]]:
    values = (
        payload
        if isinstance(payload, list)
        else payload.get(field_name)
        if isinstance(payload, dict)
        else None
    )
    if not isinstance(values, list) or not all(isinstance(item, dict) for item in values):
        raise SyncError(
            f"unexpected JSON payload: expected an array of records in '{field_name}'"
        )
    return values


def exact_record(
    items: Iterable[dict[str, Any]], field_name: str, expected: str
) -> dict[str, Any] | None:
    matches = [item for item in items if item.get(field_name) == expected]
    if len(matches) > 1:
        raise SyncError(
            f"CLI returned more than one record with {field_name}={expected}"
        )
    return matches[0] if matches else None


def has_field_value(
    items: Iterable[dict[str, Any]], field_name: str, expected: str
) -> bool:
    return exact_record(items, field_name, expected) is not None


# ===== Plugin 适配器（Claude / Codex / Grok / Antigravity） =====


def _extract_stale_codex_marketplace(error_text: str) -> str | None:
    for pattern in STALE_MARKETPLACE_PATTERNS:
        match = pattern.search(error_text)
        if match:
            candidate = match.group(1).strip()
            if candidate and SAFE_NAME.fullmatch(candidate):
                return candidate
    return None


def codex_list_marketplaces(
    target: ClientTarget,
    runner: CommandRunner,
    *,
    allow_heal: bool,
) -> list[dict[str, Any]]:
    try:
        payload = runner.inspect(target, ("plugin", "marketplace", "list", "--json"))
        return records(payload, "marketplaces")
    except SyncError as error:
        message = str(error)
        if STALE_MARKETPLACE_MARKER not in message:
            raise
        stale_name = _extract_stale_codex_marketplace(message)
        if not allow_heal or stale_name is None:
            hint = (
                f"\nHint: remove the stale marketplace with: "
                f"codex plugin marketplace remove '{stale_name}' --json"
                if stale_name
                else ""
            )
            raise SyncError(message + hint) from error
        logging.warning(
            "client=codex action=heal-stale-marketplace marketplace=%s",
            stale_name,
        )
        try:
            runner.change(target, ("plugin", "marketplace", "remove", stale_name, "--json"))
            payload = runner.inspect(target, ("plugin", "marketplace", "list", "--json"))
            return records(payload, "marketplaces")
        except SyncError as retry_error:
            raise SyncError(
                f"{retry_error}\nHint: remove the stale marketplace manually with: "
                f"codex plugin marketplace remove '{stale_name}' --json"
            ) from retry_error


def codex_has_plugin(
    installed: Iterable[dict[str, Any]], plugin_name: str, marketplace_name: str
) -> bool:
    return any(
        item.get("name") == plugin_name and item.get("marketplaceName") == marketplace_name
        for item in installed
    )


def codex_installed_plugins(
    marketplace_name: str,
    target: ClientTarget,
    runner: CommandRunner,
    *,
    allow_heal: bool,
) -> list[dict[str, Any]]:
    marketplaces = codex_list_marketplaces(target, runner, allow_heal=allow_heal)
    if not has_field_value(marketplaces, "name", marketplace_name):
        return []
    payload = runner.inspect(
        target, ("plugin", "list", "--marketplace", marketplace_name, "--json")
    )
    return records(payload, "installed")


def grok_reported_source(installed_plugin: dict[str, Any], plugin_name: str) -> str:
    source = installed_plugin.get("source")
    if not isinstance(source, str) or not source.strip():
        raise SyncError(f"Grok plugin {plugin_name} does not report its source")
    return source


def plan_claude_plugin(
    plugin: PluginSpec,
    marketplace: MarketplaceSpec,
    target: ClientTarget,
    runner: CommandRunner,
    *,
    skip_marketplace_add: bool = False,
) -> ClientPlan:
    marketplaces = records(
        runner.inspect(target, ("plugin", "marketplace", "list", "--json")),
        "marketplaces",
    )
    registered = exact_record(marketplaces, "name", marketplace.name)
    commands: list[Command] = []
    if registered is None:
        if not skip_marketplace_add:
            commands.append(
                Command(
                    ("plugin", "marketplace", "add", str(marketplace.root), "--scope", "user"),
                    f"register marketplace {marketplace.name}",
                )
            )
    else:
        reg_path = registered.get("path")
        if isinstance(reg_path, str) and reg_path.strip() and not same_path(reg_path, marketplace.root):
            raise SyncError(
                f"Claude marketplace {marketplace.name} is registered from a different source: "
                f"{reg_path}"
            )
    selector = f"{plugin.name}@{marketplace.name}"
    installed = records(runner.inspect(target, ("plugin", "list", "--json")), "plugins")
    installed_plugin = exact_record(installed, "id", selector)
    if installed_plugin is None:
        commands.append(
            Command(
                ("plugin", "install", selector, "--scope", "user"),
                f"install plugin {selector}",
            )
        )
    elif not _claude_installation_is_current(plugin, installed_plugin):
        commands.extend(
            [
                Command(
                    ("plugin", "uninstall", selector, "--scope", "user"),
                    f"refresh plugin {selector} (remove stale cache)",
                ),
                Command(
                    ("plugin", "install", selector, "--scope", "user"),
                    f"install plugin {selector}",
                ),
            ]
        )
    return ClientPlan("claude", tuple(commands), ("plugin", "list", "--json"), selector)


def plan_codex_plugin(
    plugin: PluginSpec,
    marketplace: MarketplaceSpec,
    target: ClientTarget,
    runner: CommandRunner,
    *,
    allow_heal: bool,
    skip_marketplace_add: bool = False,
) -> ClientPlan:
    marketplaces = codex_list_marketplaces(target, runner, allow_heal=allow_heal)
    registered = exact_record(marketplaces, "name", marketplace.name)
    commands: list[Command] = []
    if registered is None:
        if not skip_marketplace_add:
            commands.append(
                Command(
                    ("plugin", "marketplace", "add", str(marketplace.root), "--json"),
                    f"register marketplace {marketplace.name}",
                )
            )
    elif isinstance(registered.get("root"), str) and not same_path(
        registered["root"], marketplace.root
    ):
        raise SyncError(
            f"Codex marketplace {marketplace.name} is registered from a different source: "
            f"{registered['root']}"
        )
    selector = f"{plugin.name}@{marketplace.name}"
    installed_plugin: dict[str, Any] | None = None
    if registered is not None:
        payload = runner.inspect(
            target, ("plugin", "list", "--marketplace", marketplace.name, "--json")
        )
        installed_records = [
            item
            for item in records(payload, "installed")
            if item.get("name") == plugin.name and item.get("marketplaceName") == marketplace.name
        ]
        if len(installed_records) > 1:
            raise SyncError(f"CLI returned more than one Codex record for {selector}")
        installed_plugin = installed_records[0] if installed_records else None
    if not _codex_installation_is_current(plugin, marketplace, installed_plugin):
        commands.append(
            Command(
                ("plugin", "add", selector, "--json"),
                f"install or refresh plugin {selector}",
            )
        )
    return ClientPlan(
        "codex",
        tuple(commands),
        ("plugin", "list", "--marketplace", marketplace.name, "--json"),
        selector,
    )


def plan_grok_plugin(
    plugin: PluginSpec, target: ClientTarget, runner: CommandRunner
) -> ClientPlan:
    installed = records(runner.inspect(target, ("plugin", "list", "--json")), "plugins")
    installed_plugin = exact_record(installed, "name", plugin.name)
    commands: tuple[Command, ...]
    if installed_plugin is None:
        commands = (
            Command(
                ("plugin", "install", str(plugin.package), "--trust"),
                f"install trusted plugin {plugin.name}",
            ),
        )
    else:
        source = grok_reported_source(installed_plugin, plugin.name)
        same_source = same_path(resolve_path(plugin.root, source), plugin.package)
        if same_source and _grok_installation_is_current(plugin, installed_plugin):
            commands = ()
        else:
            remove_label = (
                f"refresh plugin {plugin.name} (remove stale cache)"
                if same_source
                else f"remove plugin {plugin.name} from previous source"
            )
            commands = (
                Command(
                    ("plugin", "uninstall", plugin.name, "--confirm"),
                    remove_label,
                ),
                Command(
                    ("plugin", "install", str(plugin.package), "--trust"),
                    f"install trusted plugin {plugin.name}",
                ),
            )
    return ClientPlan("grok", commands, ("plugin", "list", "--json"), plugin.name)


def plan_agy_plugin(
    plugin: PluginSpec, target: ClientTarget, runner: CommandRunner
) -> ClientPlan:
    with tempfile.TemporaryDirectory(prefix=f"agy-validate-{plugin.name}-") as tmp_dir:
        _stage_agy_plugin_tree(plugin, Path(tmp_dir))
        output = runner.change(target, ("plugin", "validate", tmp_dir))
    if output:
        for line in output.splitlines():
            stripped = line.strip()
            if stripped.startswith("⚠"):
                logging.warning("client=agy plugin=%s validate=%s", plugin.name, stripped)
    installed = records(runner.inspect(target, ("plugin", "list", "--json")), "plugins")
    installed_plugin = exact_record(installed, "name", plugin.name)
    if _agy_installation_is_current(plugin, installed_plugin):
        return ClientPlan("agy", (), ("plugin", "list", "--json"), plugin.name)

    installed_path = (
        _normalize_reported_path(installed_plugin.get("path"))
        if installed_plugin is not None
        else None
    )
    if installed_path is not None and _is_link_or_junction(installed_path):
        label = f"replace linked cache and stage-install plugin {plugin.name}"
    elif installed_plugin is None:
        label = f"stage-install plugin {plugin.name}"
    else:
        label = f"refresh staged plugin {plugin.name}"
    commands = (Command(("plugin", "install", str(plugin.package)), label),)
    return ClientPlan(
        "agy",
        commands,
        ("plugin", "list", "--json"),
        plugin.name,
        needs_staging=True,
    )


def plan_plugin(
    plugin: PluginSpec,
    marketplace: MarketplaceSpec,
    target: ClientTarget,
    runner: CommandRunner,
    *,
    allow_heal: bool,
    skip_marketplace_add: bool = False,
) -> ClientPlan:
    if target.name == "claude":
        return plan_claude_plugin(
            plugin,
            marketplace,
            target,
            runner,
            skip_marketplace_add=skip_marketplace_add,
        )
    if target.name == "codex":
        return plan_codex_plugin(
            plugin,
            marketplace,
            target,
            runner,
            allow_heal=allow_heal,
            skip_marketplace_add=skip_marketplace_add,
        )
    if target.name == "grok":
        return plan_grok_plugin(plugin, target, runner)
    return plan_agy_plugin(plugin, target, runner)


def plan_plugin_removal(
    plugin: PluginSpec,
    marketplace: MarketplaceSpec,
    target: ClientTarget,
    runner: CommandRunner,
) -> ClientPlan:
    if target.name == "claude":
        selector = f"{plugin.name}@{marketplace.name}"
        installed = records(runner.inspect(target, ("plugin", "list", "--json")), "plugins")
        commands = (
            (
                Command(
                    ("plugin", "uninstall", selector, "--scope", "user"),
                    f"uninstall plugin {selector}",
                ),
            )
            if has_field_value(installed, "id", selector)
            else ()
        )
        return ClientPlan("claude", commands, ("plugin", "list", "--json"), selector)

    if target.name == "codex":
        selector = f"{plugin.name}@{marketplace.name}"
        installed = codex_installed_plugins(
            marketplace.name, target, runner, allow_heal=False
        )
        commands = (
            (
                Command(
                    ("plugin", "remove", selector, "--json"),
                    f"remove plugin {selector}",
                ),
            )
            if codex_has_plugin(installed, plugin.name, marketplace.name)
            else ()
        )
        return ClientPlan(
            "codex",
            commands,
            ("plugin", "list", "--marketplace", marketplace.name, "--json"),
            selector,
        )

    if target.name == "grok":
        installed = records(runner.inspect(target, ("plugin", "list", "--json")), "plugins")
        commands = (
            (
                Command(
                    ("plugin", "uninstall", plugin.name, "--confirm"),
                    f"uninstall plugin {plugin.name}",
                ),
            )
            if has_field_value(installed, "name", plugin.name)
            else ()
        )
        return ClientPlan("grok", commands, ("plugin", "list", "--json"), plugin.name)

    installed = records(runner.inspect(target, ("plugin", "list", "--json")), "plugins")
    commands = (
        (
            Command(
                ("plugin", "uninstall", plugin.name),
                f"uninstall plugin {plugin.name}",
            ),
        )
        if has_field_value(installed, "name", plugin.name)
        else ()
    )
    return ClientPlan("agy", commands, ("plugin", "list", "--json"), plugin.name)


def list_plugin(
    plugin: PluginSpec,
    marketplace: MarketplaceSpec,
    target: ClientTarget,
    runner: CommandRunner,
) -> Outcome:
    if target.name == "claude":
        selector = f"{plugin.name}@{marketplace.name}"
        found = has_field_value(
            records(runner.inspect(target, ("plugin", "list", "--json")), "plugins"),
            "id",
            selector,
        )
    elif target.name == "codex":
        selector = f"{plugin.name}@{marketplace.name}"
        installed = codex_installed_plugins(
            marketplace.name, target, runner, allow_heal=False
        )
        found = codex_has_plugin(installed, plugin.name, marketplace.name)
    else:
        selector = plugin.name
        found = has_field_value(
            records(runner.inspect(target, ("plugin", "list", "--json")), "plugins"),
            "name",
            selector,
        )
    state = "installed" if found else "absent"
    logging.info("client=%s plugin=%s action=list state=%s", target.name, selector, state)
    return Outcome(target.name, state, selector)


def _sync_directory_in_place(source: Path, destination: Path) -> None:
    """Sync regular files from ``source`` into an existing locked ``destination`` directory."""
    if _is_link_or_junction(destination) or not destination.is_dir():
        raise SyncError(f"cannot in-place sync non-directory destination: {destination}")

    expected: dict[str, Path] = {}
    for current_root, dirnames, filenames in os.walk(source, followlinks=False):
        current = Path(current_root)
        dirnames[:] = sorted(dirnames)
        for filename in sorted(filenames):
            src = current / filename
            if src.is_file():
                expected[src.relative_to(source).as_posix()] = src

    for rel, src in expected.items():
        dest = destination / Path(*rel.split("/"))
        dest.parent.mkdir(parents=True, exist_ok=True)
        src_bytes = src.read_bytes()
        if dest.is_file() and dest.read_bytes() == src_bytes:
            continue
        tmp_dest = dest.parent / f".{dest.name}.tmp-{uuid.uuid4().hex}"
        try:
            shutil.copy2(src, tmp_dest)
            _retry_on_permission_error(
                lambda s=tmp_dest, d=dest: s.replace(d),  # type: ignore[misc]
                f"updating plugin file {dest}",
            )
        finally:
            tmp_dest.unlink(missing_ok=True)

    for current_root, dirnames, filenames in os.walk(destination, topdown=False, followlinks=False):
        current = Path(current_root)
        for filename in filenames:
            path = current / filename
            rel = path.relative_to(destination).as_posix()
            if rel not in expected:
                _retry_on_permission_error(
                    lambda p=path: p.unlink(missing_ok=True),  # type: ignore[misc]
                    f"removing stale plugin file {path}",
                )
        for dirname in dirnames:
            dirpath = current / dirname
            try:
                if not any(dirpath.iterdir()):
                    dirpath.rmdir()
            except OSError:
                pass


def _install_agy_with_staging(
    plugin: PluginSpec, target: ClientTarget, runner: CommandRunner
) -> None:
    installed = exact_record(
        records(runner.inspect(target, ("plugin", "list", "--json")), "plugins"),
        "name",
        plugin.name,
    )
    reported_path = (
        _normalize_reported_path(installed.get("path")) if installed is not None else None
    )
    candidates: list[Path] = []
    if reported_path is not None:
        candidates.append(reported_path)
    default_path = client_home("agy") / "plugins" / plugin.name
    if not any(same_path(existing, default_path) for existing in candidates):
        candidates.append(default_path)
    for candidate in candidates:
        if _is_link_or_junction(candidate):
            logging.info(
                "client=agy plugin=%s action=unlink-legacy-cache path=%s",
                plugin.name,
                candidate,
            )
            _remove_link_or_junction(candidate)

    with tempfile.TemporaryDirectory(prefix=f"agy-stage-{plugin.name}-") as tmp_dir:
        stage_path = Path(tmp_dir)
        _stage_agy_plugin_tree(plugin, stage_path)
        for attempt in range(WINDOWS_LOCK_RETRIES):
            try:
                runner.change(target, ("plugin", "install", tmp_dir))
                return
            except SyncError as error:
                detail = str(error).lower()
                is_transient_lock = _is_windows() and (
                    "access is denied" in detail or "being used by another process" in detail
                )
                if not is_transient_lock:
                    raise
                if attempt < WINDOWS_LOCK_RETRIES - 1:
                    time.sleep(0.25 * (attempt + 1))
                    continue
                if (
                    reported_path is not None
                    and reported_path.is_dir()
                    and not _is_link_or_junction(reported_path)
                ):
                    logging.warning(
                        "client=agy plugin=%s action=in-place-sync-fallback path=%s",
                        plugin.name,
                        reported_path,
                    )
                    _sync_directory_in_place(stage_path, reported_path)
                    return
                raise


def verify_plugin(
    plugin: PluginSpec,
    marketplace: MarketplaceSpec,
    target: ClientTarget,
    plan: ClientPlan,
    runner: CommandRunner,
    *,
    expect_present: bool,
) -> None:
    if target.name == "codex" and not expect_present:
        installed = codex_installed_plugins(
            marketplace.name, target, runner, allow_heal=False
        )
        found = codex_has_plugin(installed, plugin.name, marketplace.name)
        if found:
            raise SyncError(f"codex still reports {plan.selector}")
        return

    payload = runner.inspect(target, plan.verification)
    if target.name == "claude":
        record = exact_record(records(payload, "plugins"), "id", plan.selector)
        found = record is not None
        if expect_present and record is not None:
            installed_path = _normalize_reported_path(record.get("installPath"))
            if installed_path is not None and installed_path.is_dir():
                if not _claude_installation_is_current(plugin, record):
                    raise SyncError(
                        f"claude plugin {plan.selector} cache does not match source: {installed_path}"
                    )
    elif target.name == "codex":
        installed_records = [
            item
            for item in records(payload, "installed")
            if item.get("name") == plugin.name and item.get("marketplaceName") == marketplace.name
        ]
        found = bool(installed_records)
        if expect_present and installed_records:
            cache_path = _codex_cache_dir(plugin, marketplace, installed_records[0].get("version"))
            if cache_path is not None and cache_path.is_dir():
                if not _codex_installation_is_current(plugin, marketplace, installed_records[0]):
                    raise SyncError(
                        f"codex plugin {plan.selector} cache does not match source: {cache_path}"
                    )
    elif target.name == "grok":
        record = exact_record(records(payload, "plugins"), "name", plan.selector)
        found = record is not None
        if expect_present and record is not None:
            source = grok_reported_source(record, plugin.name)
            if not same_path(resolve_path(plugin.root, source), plugin.package):
                raise SyncError(
                    f"grok plugin {plugin.name} source does not match {plugin.package}: {source}"
                )
            installed_path = _normalize_reported_path(record.get("path"))
            if installed_path is not None and (installed_path.exists() or _is_link_or_junction(installed_path)):
                if not _grok_installation_is_current(plugin, record):
                    raise SyncError(
                        f"grok plugin {plugin.name} cache does not match source: {installed_path}"
                    )
    else:
        record = exact_record(records(payload, "plugins"), "name", plan.selector)
        found = record is not None
        if expect_present and record is not None:
            installed_path = _normalize_reported_path(record.get("path"))
            if installed_path is None or _is_link_or_junction(installed_path) or not installed_path.is_dir():
                raise SyncError(
                    f"agy plugin {plugin.name} must be installed as a real directory (not a symlink/junction): "
                    f"{record.get('path')}"
                )
            reported_skills = set(record.get("skills") or ())
            missing_skills = sorted(set(plugin.skill_names) - reported_skills)
            if missing_skills:
                raise SyncError(
                    f"agy plugin {plugin.name} did not load skills: "
                    f"{', '.join(missing_skills)}"
                )
            expected_agy_mcps = set(plugin_mcp_servers_for_client(plugin, "agy"))
            if expected_agy_mcps:
                reported_mcps = set(record.get("mcpServers") or ())
                missing_mcps = sorted(expected_agy_mcps - reported_mcps)
                if missing_mcps:
                    raise SyncError(
                        f"agy plugin {plugin.name} did not load MCP servers: "
                        f"{', '.join(missing_mcps)}"
                    )
            expected = _read_agy_tree_snapshot(
                plugin.package, _collect_agy_plugin_files(plugin.package)
            )
            actual = _read_agy_tree_snapshot(installed_path)
            if expected is None or actual != expected:
                raise SyncError(
                    f"agy plugin {plugin.name} installed files do not match staged source: {installed_path}"
                )
    if found != expect_present:
        state = "did not report" if expect_present else "still reports"
        raise SyncError(f"{target.name} {state} {plan.selector}")


def execute_plugin_apply(
    plugin: PluginSpec,
    marketplace: MarketplaceSpec,
    target: ClientTarget,
    plan: ClientPlan,
    runner: CommandRunner,
    outcomes: list[Outcome],
) -> bool:
    try:
        if not plan.commands:
            logging.info(
                "client=%s plugin=%s action=no changes",
                plan.client,
                plan.selector,
            )
            verify_plugin(plugin, marketplace, target, plan, runner, expect_present=True)
            outcomes.append(
                Outcome(plan.client, "up-to-date", f"plugin {plan.selector} already up to date")
            )
            return False

        for command in plan.commands:
            logging.info(
                "client=%s plugin=%s action=%s",
                plan.client,
                plan.selector,
                command.label,
            )
            if target.name == "grok" and command.arguments[:2] == ("plugin", "uninstall"):
                _unlink_legacy_grok_cache(plugin, target, runner)
            if target.name == "agy" and plan.needs_staging and command.arguments[:2] == ("plugin", "install"):
                _install_agy_with_staging(plugin, target, runner)
            else:
                runner.change(target, command.arguments)

        verify_plugin(plugin, marketplace, target, plan, runner, expect_present=True)
    except SyncError as error:
        logging.error(
            "client=%s plugin=%s action=failed reason=%s",
            plan.client,
            plan.selector,
            error,
        )
        outcomes.append(Outcome(plan.client, "failed", str(error), action_labels(plan)))
        return True

    outcomes.append(
        Outcome(
            plan.client,
            "applied",
            f"plugin {plan.selector} is installed or updated",
            action_labels(plan),
        )
    )
    return False


def execute_plugin_removal(
    plugin: PluginSpec,
    marketplace: MarketplaceSpec,
    target: ClientTarget,
    plan: ClientPlan,
    runner: CommandRunner,
    outcomes: list[Outcome],
) -> bool:
    if not plan.commands:
        logging.info(
            "client=%s plugin=%s action=remove state=absent",
            plan.client,
            plan.selector,
        )
        outcomes.append(
            Outcome(plan.client, "absent", f"plugin {plan.selector} is not installed")
        )
        return False
    try:
        for command in plan.commands:
            logging.info(
                "client=%s plugin=%s action=%s",
                plan.client,
                plan.selector,
                command.label,
            )
            if target.name == "grok" and command.arguments[:2] == ("plugin", "uninstall"):
                _unlink_legacy_grok_cache(plugin, target, runner)
            runner.change(target, command.arguments)
        verify_plugin(plugin, marketplace, target, plan, runner, expect_present=False)
    except SyncError as error:
        logging.error(
            "client=%s plugin=%s action=failed reason=%s",
            plan.client,
            plan.selector,
            error,
        )
        outcomes.append(Outcome(plan.client, "failed", str(error), action_labels(plan)))
        return True

    outcomes.append(
        Outcome(
            plan.client,
            "removed",
            f"plugin {plan.selector} was removed",
            action_labels(plan),
        )
    )
    return False


# ===== 多独立 Skill 适配器（四端统一） =====


def skill_target_path(skill: SkillSpec, client: str) -> Path:
    target = client_home(client) / "skills" / skill.name
    if target.name != skill.name or target.parent.name != "skills":
        raise SyncError(f"refusing an unsafe skill target for {client}: {target}")
    return target


def validate_skill_target(skill: SkillSpec, client: str, *, for_removal: bool) -> Path:
    destination = skill_target_path(skill, client)
    if _is_link_or_junction(destination):
        raise SyncError(f"refusing to operate on a symlink skill target: {destination}")
    if destination.exists() and not destination.is_dir():
        raise SyncError(f"managed skill target is not a directory: {destination}")
    if not for_removal and same_path(skill.source, destination):
        raise SyncError(f"skill source and destination must be different directories: {destination}")
    return destination


def list_skill(skill: SkillSpec, target: ClientTarget) -> Outcome:
    destination = skill_target_path(skill, target.name)
    if _is_link_or_junction(destination):
        logging.error(
            "client=%s skill=%s action=list state=invalid reason=symlink",
            target.name,
            skill.name,
        )
        return Outcome(target.name, "failed", f"managed skill target is a symlink: {destination}")
    if destination.is_dir() and (destination / "SKILL.md").is_file():
        logging.info("client=%s skill=%s action=list state=installed", target.name, skill.name)
        return Outcome(target.name, "installed", str(destination))
    if destination.exists():
        logging.error(
            "client=%s skill=%s action=list state=invalid",
            target.name,
            skill.name,
        )
        return Outcome(
            target.name, "failed", f"managed skill target is not a skill directory: {destination}"
        )
    logging.info("client=%s skill=%s action=list state=absent", target.name, skill.name)
    return Outcome(target.name, "absent", str(destination))


def replace_skill_leaf(source: Path, destination: Path) -> None:
    if _is_link_or_junction(destination):
        raise SyncError(f"refusing to replace a symlink: {destination}")
    if destination.exists() and not destination.is_dir():
        raise SyncError(f"refusing to replace non-directory skill target: {destination}")
    if same_path(source, destination):
        raise SyncError("skill source and destination must be different directories")
    parent = destination.parent
    parent.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    staging = parent / f".{destination.name}.staging-{token}"
    backup = parent / f".{destination.name}.backup-{token}"
    try:
        shutil.copytree(source, staging, symlinks=True)
        if destination.exists():
            _retry_on_permission_error(
                lambda: destination.rename(backup),
                f"backing up skill directory {destination}",
            )
        _retry_on_permission_error(
            lambda: staging.rename(destination),
            f"publishing skill directory {destination}",
        )
    except Exception as error:
        if backup.exists() and not destination.exists():
            backup.rename(destination)
        if isinstance(error, SyncError):
            raise
        raise SyncError(f"could not publish skill directory: {destination}: {error}") from error
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    if backup.exists():
        shutil.rmtree(backup, ignore_errors=True)


def apply_skill(skill: SkillSpec, target: ClientTarget, *, dry_run: bool) -> Outcome:
    destination = validate_skill_target(skill, target.name, for_removal=False)
    logging.info(
        "client=%s skill=%s action=publish skill leaf directory destination=%s",
        target.name,
        skill.name,
        destination,
    )
    if dry_run:
        return Outcome(target.name, "planned", str(destination), ["publish skill leaf directory"])
    try:
        replace_skill_leaf(skill.source, destination)
    except SyncError as error:
        logging.error("client=%s skill=%s action=failed reason=%s", target.name, skill.name, error)
        return Outcome(target.name, "failed", str(error), ["publish skill leaf directory"])
    return Outcome(target.name, "applied", str(destination), ["publish skill leaf directory"])


def remove_skill(skill: SkillSpec, target: ClientTarget, *, dry_run: bool) -> Outcome:
    destination = validate_skill_target(skill, target.name, for_removal=True)
    if not destination.exists():
        logging.info("client=%s skill=%s action=remove state=absent", target.name, skill.name)
        return Outcome(target.name, "absent", str(destination))
    logging.info(
        "client=%s skill=%s action=remove skill leaf directory destination=%s",
        target.name,
        skill.name,
        destination,
    )
    if dry_run:
        return Outcome(target.name, "planned", str(destination), ["remove skill leaf directory"])
    try:
        _retry_on_permission_error(
            lambda: shutil.rmtree(destination),
            f"removing skill directory {destination}",
        )
    except SyncError as error:
        logging.error("client=%s skill=%s action=failed reason=%s", target.name, skill.name, error)
        return Outcome(target.name, "failed", str(error), ["remove skill leaf directory"])
    return Outcome(target.name, "removed", str(destination), ["remove skill leaf directory"])


# ===== 全局 MCP 适配器（四端统一，选项 3A 边界） =====


def _read_optional_mcp_servers_map(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    data = read_json(path)
    if not isinstance(data, dict):
        raise SyncError(f"expected JSON object in {path}")
    servers = data.get("mcpServers")
    if servers is None:
        return {}
    if not isinstance(servers, dict):
        raise SyncError(f"expected 'mcpServers' JSON object in {path}")
    return servers


def _desired_claude_mcp_payload(spec: McpServerSpec) -> dict[str, Any]:
    rendered = render_mcp_entry_for_client(spec, "claude")
    payload: dict[str, Any] = {"type": spec.transport}
    payload.update(rendered)
    return payload


def _normalize_claude_mcp(entry: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    if "command" in entry:
        normalized["type"] = entry.get("type", "stdio")
        normalized["command"] = entry["command"]
        if entry.get("args"):
            normalized["args"] = list(entry["args"])
        if entry.get("env"):
            normalized["env"] = dict(entry["env"])
    elif "url" in entry:
        normalized["type"] = entry.get("type", "http")
        normalized["url"] = entry["url"]
        if entry.get("headers"):
            normalized["headers"] = dict(entry["headers"])
    for key, value in entry.items():
        if key not in {"type", "command", "args", "env", "url", "headers"}:
            normalized[key] = value
    return normalized


def _normalize_agy_mcp(entry: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    if "command" in entry:
        normalized["command"] = entry["command"]
        if entry.get("args"):
            normalized["args"] = list(entry["args"])
        if entry.get("env"):
            normalized["env"] = dict(entry["env"])
    else:
        url = entry.get("url") or entry.get("serverUrl")
        if url is not None:
            normalized["url"] = url
        if entry.get("headers"):
            normalized["headers"] = dict(entry["headers"])
    for key, value in entry.items():
        if key in {"command", "args", "env", "url", "serverUrl", "headers"}:
            continue
        if key == "disabled" and value is False:
            continue
        normalized[key] = value
    return normalized


def _codex_global_mcp_warnings(spec: McpServerSpec) -> tuple[str, ...]:
    warnings: list[str] = []
    if spec.transport == "http" and spec.headers:
        warnings.append(
            f"codex mcp add does not support custom HTTP headers for global MCP '{spec.name}'; "
            "prefer plugin-bundled mcpServers or configure headers manually"
        )
    codex_override = spec.overrides.get("codex", {})
    for key in sorted(codex_override):
        if spec.transport == "http" and key == "bearer_token_env_var":
            continue
        warnings.append(
            f"codex mcp add cannot write '{key}' for global MCP '{spec.name}' "
            "(config.toml is not modified directly); prefer plugin-bundled mcpServers"
        )
    return tuple(warnings)


def _grok_user_mcp_record(
    items: Iterable[dict[str, Any]], name: str
) -> dict[str, Any] | None:
    candidates = [
        item
        for item in items
        if item.get("name") == name
        and ("scope" not in item or item.get("scope") in (None, "user"))
    ]
    if len(candidates) > 1:
        raise SyncError(f"grok mcp list returned more than one user record for {name}")
    return candidates[0] if candidates else None


def list_global_mcp(
    spec: McpServerSpec, target: ClientTarget, runner: CommandRunner
) -> Outcome:
    if not mcp_enabled_for_client(spec, target.name):
        logging.info("client=%s mcp=%s action=list state=disabled", target.name, spec.name)
        return Outcome(target.name, "skipped", f"mcp {spec.name} disabled for {target.name}")
    if target.name == "claude":
        servers = _read_optional_mcp_servers_map(claude_user_json_path())
        found = spec.name in servers
    elif target.name == "codex":
        items = records(runner.inspect(target, ("mcp", "list", "--json")), "servers")
        found = has_field_value(items, "name", spec.name)
    elif target.name == "grok":
        items = records(runner.inspect(target, ("mcp", "list", "--json")), "servers")
        found = _grok_user_mcp_record(items, spec.name) is not None
    else:
        servers = _read_optional_mcp_servers_map(agy_mcp_config_path())
        found = spec.name in servers

    state = "installed" if found else "absent"
    logging.info("client=%s mcp=%s action=list state=%s", target.name, spec.name, state)
    return Outcome(target.name, state, spec.name)


def plan_global_mcp_apply(
    spec: McpServerSpec, target: ClientTarget, runner: CommandRunner
) -> ClientPlan:
    if not mcp_enabled_for_client(spec, target.name):
        return ClientPlan(target.name, (), (), spec.name)
    if target.name == "claude":
        existing_map = _read_optional_mcp_servers_map(claude_user_json_path())
        existing = existing_map.get(spec.name)
        desired = _desired_claude_mcp_payload(spec)
        if isinstance(existing, dict) and _normalize_claude_mcp(existing) == _normalize_claude_mcp(desired):
            return ClientPlan("claude", (), (), spec.name)
        commands: list[Command] = []
        if existing is not None:
            commands.append(
                Command(
                    ("mcp", "remove", "--scope", "user", spec.name),
                    f"remove existing mcp {spec.name} before re-adding",
                )
            )
        payload_json = json.dumps(desired, ensure_ascii=False, separators=(",", ":"))
        commands.append(
            Command(
                ("mcp", "add-json", "--scope", "user", spec.name, payload_json),
                f"add mcp {spec.name}",
            )
        )
        return ClientPlan("claude", tuple(commands), (), spec.name)

    if target.name == "codex":
        warnings = _codex_global_mcp_warnings(spec)
        items = records(runner.inspect(target, ("mcp", "list", "--json")), "servers")
        existing = exact_record(items, "name", spec.name)
        codex_override = spec.overrides.get("codex", {})
        if spec.transport == "stdio":
            assert spec.command is not None
            args: list[str] = ["mcp", "add", spec.name]
            for key, value in sorted(spec.env.items()):
                args.extend(["--env", f"{key}={value}"])
            args.append("--")
            args.append(spec.command)
            args.extend(spec.args)
        else:
            assert spec.url is not None
            args = ["mcp", "add", spec.name, "--url", spec.url]
            token_var = codex_override.get("bearer_token_env_var")
            if isinstance(token_var, str) and token_var.strip():
                args.extend(["--bearer-token-env-var", token_var.strip()])
        action = "update" if existing is not None else "add"
        return ClientPlan(
            "codex",
            (Command(tuple(args), f"{action} mcp {spec.name}"),),
            ("mcp", "list", "--json"),
            spec.name,
            warnings=warnings,
        )

    if target.name == "grok":
        items = records(runner.inspect(target, ("mcp", "list", "--json")), "servers")
        existing = _grok_user_mcp_record(items, spec.name)
        if spec.transport == "stdio":
            assert spec.command is not None
            args = ["mcp", "add", "--scope", "user", spec.name]
            for key, value in sorted(spec.env.items()):
                args.extend(["-e", f"{key}={value}"])
            args.append("--")
            args.append(spec.command)
            args.extend(spec.args)
        else:
            assert spec.url is not None
            args = ["mcp", "add", "--transport", "http", "--scope", "user", spec.name, spec.url]
            for key, value in sorted(spec.headers.items()):
                args.extend(["-H", f"{key}: {value}"])
        action = "update" if existing is not None else "add"
        return ClientPlan(
            "grok",
            (Command(tuple(args), f"{action} mcp {spec.name}"),),
            ("mcp", "list", "--json"),
            spec.name,
        )

    # Antigravity (agy): flags MUST precede <name>
    existing_map = _read_optional_mcp_servers_map(agy_mcp_config_path())
    existing = existing_map.get(spec.name)
    desired = render_mcp_entry_for_client(spec, "agy")
    if isinstance(existing, dict) and _normalize_agy_mcp(existing) == _normalize_agy_mcp(desired):
        return ClientPlan("agy", (), (), spec.name)
    if spec.transport == "stdio":
        assert spec.command is not None
        args = ["mcp", "add"]
        for key, value in sorted(spec.env.items()):
            args.extend(["-e", f"{key}={value}"])
        args.extend([spec.name, "--", spec.command, *spec.args])
    else:
        assert spec.url is not None
        args = ["mcp", "add"]
        for key, value in sorted(spec.headers.items()):
            args.extend(["-H", f"{key}: {value}"])
        args.extend([spec.name, spec.url])
    action = "update" if existing is not None else "add"
    return ClientPlan("agy", (Command(tuple(args), f"{action} mcp {spec.name}"),), (), spec.name)


def plan_global_mcp_remove(
    spec: McpServerSpec, target: ClientTarget, runner: CommandRunner
) -> ClientPlan:
    if target.name == "claude":
        servers = _read_optional_mcp_servers_map(claude_user_json_path())
        commands = (
            (Command(("mcp", "remove", "--scope", "user", spec.name), f"remove mcp {spec.name}"),)
            if spec.name in servers
            else ()
        )
        return ClientPlan("claude", commands, (), spec.name)

    if target.name == "codex":
        items = records(runner.inspect(target, ("mcp", "list", "--json")), "servers")
        commands = (
            (Command(("mcp", "remove", spec.name), f"remove mcp {spec.name}"),)
            if has_field_value(items, "name", spec.name)
            else ()
        )
        return ClientPlan("codex", commands, ("mcp", "list", "--json"), spec.name)

    if target.name == "grok":
        items = records(runner.inspect(target, ("mcp", "list", "--json")), "servers")
        commands = (
            (Command(("mcp", "remove", "--scope", "user", spec.name), f"remove mcp {spec.name}"),)
            if _grok_user_mcp_record(items, spec.name) is not None
            else ()
        )
        return ClientPlan("grok", commands, ("mcp", "list", "--json"), spec.name)

    servers = _read_optional_mcp_servers_map(agy_mcp_config_path())
    commands = (
        (Command(("mcp", "remove", spec.name), f"remove mcp {spec.name}"),)
        if spec.name in servers
        else ()
    )
    return ClientPlan("agy", commands, (), spec.name)


def verify_global_mcp(
    spec: McpServerSpec,
    target: ClientTarget,
    plan: ClientPlan,
    runner: CommandRunner,
    *,
    expect_present: bool,
) -> None:
    if target.name == "claude":
        found = spec.name in _read_optional_mcp_servers_map(claude_user_json_path())
    elif target.name == "codex":
        items = records(runner.inspect(target, plan.verification), "servers")
        found = has_field_value(items, "name", spec.name)
    elif target.name == "grok":
        items = records(runner.inspect(target, plan.verification), "servers")
        found = _grok_user_mcp_record(items, spec.name) is not None
    else:
        found = spec.name in _read_optional_mcp_servers_map(agy_mcp_config_path())

    if found != expect_present:
        state = "did not report" if expect_present else "still reports"
        raise SyncError(f"{target.name} {state} global MCP {spec.name}")


def execute_global_mcp_apply(
    spec: McpServerSpec,
    target: ClientTarget,
    plan: ClientPlan,
    runner: CommandRunner,
    outcomes: list[Outcome],
) -> bool:
    for warning in plan.warnings:
        logging.warning("client=%s mcp=%s warning=%s", plan.client, spec.name, warning)
    if not plan.commands:
        logging.info("client=%s mcp=%s action=no changes", plan.client, spec.name)
        outcomes.append(Outcome(plan.client, "up-to-date", f"mcp {spec.name} already up to date"))
        return False
    try:
        for command in plan.commands:
            logging.info("client=%s mcp=%s action=%s", plan.client, spec.name, command.label)
            runner.change(target, command.arguments)
        verify_global_mcp(spec, target, plan, runner, expect_present=True)
    except SyncError as error:
        logging.error("client=%s mcp=%s action=failed reason=%s", plan.client, spec.name, error)
        outcomes.append(Outcome(plan.client, "failed", str(error), action_labels(plan)))
        return True
    outcomes.append(
        Outcome(plan.client, "applied", f"mcp {spec.name} is installed or updated", action_labels(plan))
    )
    return False


def execute_global_mcp_remove(
    spec: McpServerSpec,
    target: ClientTarget,
    plan: ClientPlan,
    runner: CommandRunner,
    outcomes: list[Outcome],
) -> bool:
    if not plan.commands:
        logging.info("client=%s mcp=%s action=remove state=absent", plan.client, spec.name)
        outcomes.append(Outcome(plan.client, "absent", f"mcp {spec.name} is not installed"))
        return False
    try:
        for command in plan.commands:
            logging.info("client=%s mcp=%s action=%s", plan.client, spec.name, command.label)
            runner.change(target, command.arguments)
        verify_global_mcp(spec, target, plan, runner, expect_present=False)
    except SyncError as error:
        logging.error("client=%s mcp=%s action=failed reason=%s", plan.client, spec.name, error)
        outcomes.append(Outcome(plan.client, "failed", str(error), action_labels(plan)))
        return True
    outcomes.append(
        Outcome(plan.client, "removed", f"mcp {spec.name} was removed", action_labels(plan))
    )
    return False


# ===== CLI 解析与统一流水线 =====


def action_labels(plan: ClientPlan) -> list[str]:
    return [command.label for command in plan.commands]


def describe_actions(actions: Sequence[str]) -> str:
    return ", ".join(actions) if actions else "no changes"


def outcome_for_plan(asset_kind: str, plan: ClientPlan, status: str) -> Outcome:
    return Outcome(
        plan.client,
        status,
        f"{asset_kind} {plan.selector} prepared",
        action_labels(plan),
    )


def _add_client_flags(subparser: argparse.ArgumentParser, *, allow_strict: bool) -> None:
    subparser.add_argument(
        "asset",
        nargs="?",
        default="all",
        choices=ASSET_CHOICES,
        help="资产类型（默认 all，自动处理 agent.json 中已声明的类型）",
    )
    subparser.add_argument("--claude", action="store_true", help="仅选择 Claude Code")
    subparser.add_argument("--codex", action="store_true", help="仅选择 Codex")
    subparser.add_argument("--grok", action="store_true", help="仅选择 Grok Build")
    subparser.add_argument("--agy", action="store_true", help="仅选择 Antigravity (agy)")
    if allow_strict:
        subparser.add_argument(
            "--strict", action="store_true", help="写入前要求全部四个客户端均可用"
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "按仓库根 agent.json 确定性派生原生清单，并分发 plugin / skill / mcp 到 "
            "Claude Code、Codex、Grok Build、Antigravity。"
        )
    )
    subparsers = parser.add_subparsers(dest="command", metavar="command")

    sync_parser = subparsers.add_parser(
        "sync", help="按 agent.json 确定性生成或更新仓库内全部派生原生清单"
    )
    sync_parser.add_argument(
        "--dry-run", action="store_true", help="仅预览派生清单变更，不写入磁盘"
    )

    check_parser = subparsers.add_parser(
        "check", help="只读预检：校验 agent.json、派生零漂移并规划客户端动作"
    )
    _add_client_flags(check_parser, allow_strict=True)

    list_parser = subparsers.add_parser("list", help="查询四端已安装资产状态（零写入）")
    _add_client_flags(list_parser, allow_strict=False)

    apply_parser = subparsers.add_parser(
        "apply", help="安装或刷新资产到已选客户端原生目录"
    )
    _add_client_flags(apply_parser, allow_strict=True)
    apply_parser.add_argument(
        "--dry-run", action="store_true", help="仅规划 apply 动作，不修改本机状态"
    )

    remove_parser = subparsers.add_parser(
        "remove", help="从已选客户端幂等移除当前仓库声明的资产"
    )
    _add_client_flags(remove_parser, allow_strict=False)
    remove_parser.add_argument(
        "--dry-run", action="store_true", help="仅规划 remove 动作，不修改本机状态"
    )

    return parser


def requested_clients(args: argparse.Namespace) -> tuple[tuple[str, ...], bool]:
    requested = tuple(client for client in CLIENTS if getattr(args, client, False))
    return requested or CLIENTS, bool(requested)


def resolve_selected_assets(manifest: AgentManifest, asset: str) -> tuple[str, ...]:
    declared: list[str] = []
    if manifest.plugins:
        declared.append("plugin")
    if manifest.skills:
        declared.append("skill")
    if manifest.mcp_servers:
        declared.append("mcp")

    if asset == "all":
        if not declared:
            raise SyncError("agent.json does not declare any plugins, skills, or mcpServers")
        return tuple(declared)
    if asset not in declared:
        raise SyncError(f"agent.json does not define {asset}")
    return (asset,)


def run_lifecycle(
    manifest: AgentManifest,
    command: str,
    selected_assets: Sequence[str],
    targets: Sequence[ClientTarget],
    *,
    dry_run: bool,
    outcomes: list[Outcome],
    runner: CommandRunner | None = None,
    skip_unavailable: bool = False,
) -> int:
    """执行生命周期命令；skip_unavailable 为真时把无法运行的客户端记为 skipped。"""
    active_runner = runner or CommandRunner(manifest.root)
    asset_label = ",".join(selected_assets)

    if command == "list":
        for target in targets:
            target_outcomes: list[Outcome] = []
            try:
                if "plugin" in selected_assets and manifest.marketplace is not None:
                    for plugin in manifest.plugins:
                        target_outcomes.append(
                            list_plugin(plugin, manifest.marketplace, target, active_runner)
                        )
                if "skill" in selected_assets:
                    for skill in manifest.skills:
                        target_outcomes.append(list_skill(skill, target))
                if "mcp" in selected_assets:
                    for mcp_spec in manifest.mcp_servers.values():
                        target_outcomes.append(list_global_mcp(mcp_spec, target, active_runner))
            except ClientUnavailableError as error:
                if not skip_unavailable:
                    raise
                skip_unavailable_target(target, error, asset_label, outcomes)
                continue
            outcomes.extend(target_outcomes)
        return 1 if any(outcome.status == "failed" for outcome in outcomes) else 0

    # 阶段 1：全量预检与只读规划（任何写入前完成）
    if command in {"check", "apply"}:
        check_derived_drift(manifest)

    plan_plugins = "plugin" in selected_assets and manifest.marketplace is not None
    allow_heal = command == "apply" and not dry_run
    usable_targets: list[ClientTarget] = []
    target_plugin_plans: list[list[ClientPlan]] = []
    target_mcp_plans: list[list[ClientPlan]] = []
    for target in targets:
        plugin_target_plans: list[ClientPlan] = []
        mcp_target_plans: list[ClientPlan] = []
        try:
            if plan_plugins:
                assert manifest.marketplace is not None
                marketplace_add_planned = False
                for plugin in manifest.plugins:
                    if command == "remove":
                        plugin_target_plans.append(
                            plan_plugin_removal(
                                plugin, manifest.marketplace, target, active_runner
                            )
                        )
                        continue
                    plan = plan_plugin(
                        plugin,
                        manifest.marketplace,
                        target,
                        active_runner,
                        allow_heal=allow_heal,
                        skip_marketplace_add=marketplace_add_planned,
                    )
                    if any(
                        cmd.arguments[:3] == ("plugin", "marketplace", "add")
                        for cmd in plan.commands
                    ):
                        marketplace_add_planned = True
                    plugin_target_plans.append(plan)

            if "skill" in selected_assets:
                for skill in manifest.skills:
                    validate_skill_target(skill, target.name, for_removal=(command == "remove"))

            if "mcp" in selected_assets:
                for mcp_spec in manifest.mcp_servers.values():
                    if command == "remove":
                        mcp_target_plans.append(
                            plan_global_mcp_remove(mcp_spec, target, active_runner)
                        )
                    else:
                        mcp_target_plans.append(
                            plan_global_mcp_apply(mcp_spec, target, active_runner)
                        )
        except ClientUnavailableError as error:
            if not skip_unavailable:
                raise
            skip_unavailable_target(target, error, asset_label, outcomes)
            continue
        usable_targets.append(target)
        target_plugin_plans.append(plugin_target_plans)
        target_mcp_plans.append(mcp_target_plans)

    targets = usable_targets
    plugin_plans: list[tuple[PluginSpec, list[ClientPlan]]] = (
        [
            (plugin, [plans[index] for plans in target_plugin_plans])
            for index, plugin in enumerate(manifest.plugins)
        ]
        if plan_plugins
        else []
    )
    mcp_plans: list[tuple[McpServerSpec, list[ClientPlan]]] = (
        [
            (mcp_spec, [plans[index] for plans in target_mcp_plans])
            for index, mcp_spec in enumerate(manifest.mcp_servers.values())
        ]
        if "mcp" in selected_assets
        else []
    )

    # 阶段 2：check / --dry-run 仅汇报计划并零写入退出
    if command == "check" or dry_run:
        status = "ready" if command == "check" else "planned"
        for target_idx, target in enumerate(targets):
            for _plugin, plans in plugin_plans:
                plan = plans[target_idx]
                logging.info(
                    "client=%s plugin=%s action=%s",
                    plan.client,
                    plan.selector,
                    describe_actions(action_labels(plan)),
                )
                outcomes.append(outcome_for_plan("plugin", plan, status))
            if "skill" in selected_assets:
                for skill in manifest.skills:
                    if command == "remove":
                        outcomes.append(remove_skill(skill, target, dry_run=True))
                    elif command == "check":
                        logging.info(
                            "client=%s skill=%s action=publish skill leaf directory",
                            target.name,
                            skill.name,
                        )
                        outcomes.append(
                            Outcome(
                                target.name,
                                "ready",
                                f"skill {skill.name} validated",
                                ["publish skill leaf directory"],
                            )
                        )
                    else:
                        outcomes.append(apply_skill(skill, target, dry_run=True))
            for mcp_spec, plans in mcp_plans:
                plan = plans[target_idx]
                for warning in plan.warnings:
                    logging.warning("client=%s mcp=%s warning=%s", plan.client, mcp_spec.name, warning)
                logging.info(
                    "client=%s mcp=%s action=%s",
                    plan.client,
                    plan.selector,
                    describe_actions(action_labels(plan)),
                )
                outcomes.append(outcome_for_plan("mcp", plan, status))
        return 0

    # 阶段 3：逐客户端执行 apply / remove
    failed = False
    for target_idx, target in enumerate(targets):
        if manifest.marketplace is not None:
            for plugin, plans in plugin_plans:
                plan = plans[target_idx]
                if command == "remove":
                    failed = (
                        execute_plugin_removal(
                            plugin, manifest.marketplace, target, plan, active_runner, outcomes
                        )
                        or failed
                    )
                else:
                    failed = (
                        execute_plugin_apply(
                            plugin, manifest.marketplace, target, plan, active_runner, outcomes
                        )
                        or failed
                    )

        if "skill" in selected_assets:
            for skill in manifest.skills:
                outcome = (
                    remove_skill(skill, target, dry_run=False)
                    if command == "remove"
                    else apply_skill(skill, target, dry_run=False)
                )
                outcomes.append(outcome)
                if outcome.status == "failed":
                    failed = True

        for mcp_spec, plans in mcp_plans:
            plan = plans[target_idx]
            if command == "remove":
                failed = (
                    execute_global_mcp_remove(mcp_spec, target, plan, active_runner, outcomes)
                    or failed
                )
            else:
                failed = (
                    execute_global_mcp_apply(mcp_spec, target, plan, active_runner, outcomes)
                    or failed
                )

    if not failed and targets:
        logging.info(
            "Restart active agent sessions to load updated plugins, skills, or MCP servers."
        )
    return 1 if failed or any(outcome.status == "failed" for outcome in outcomes) else 0


def main(
    argv: Sequence[str] | None = None,
    *,
    repo_root: Path | None = None,
    find_command: Callable[[str], str | None] = shutil.which,
    runner: CommandRunner | None = None,
) -> int:
    configure_logging()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0

    if getattr(args, "strict", False) and any(
        getattr(args, client, False) for client in CLIENTS
    ):
        parser.error("--strict 不能与显式客户端选择同时使用")

    root = (repo_root or default_repository_root()).resolve()
    outcomes: list[Outcome] = []
    try:
        manifest = load_manifest(root)
        if args.command == "sync":
            sync_manifests(manifest, dry_run=args.dry_run)
            return 0

        selected_assets = resolve_selected_assets(manifest, args.asset)
        requested, explicit = requested_clients(args)
        strict = getattr(args, "strict", False)
        targets, selection = select_targets(
            requested,
            explicit,
            strict,
            args.asset,
            find_command=find_command,
        )
        outcomes.extend(selection)
        return run_lifecycle(
            manifest,
            args.command,
            selected_assets,
            targets,
            dry_run=getattr(args, "dry_run", False),
            outcomes=outcomes,
            runner=runner,
            skip_unavailable=not (explicit or strict),
        )
    except SyncError as error:
        logging.error("command=%s failed: %s", args.command, error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
