from __future__ import annotations

import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).with_name("agent.py")
SPEC = importlib.util.spec_from_file_location("agent_neutral_install", SCRIPT)
assert SPEC is not None
assert SPEC.loader is not None
sync: Any = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = sync
SPEC.loader.exec_module(sync)


def _write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return path


def _write_skill(skill_dir: Path, name: str, body: str = "# Skill\n") -> Path:
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        f"---\nname: {name}\ndescription: Demo skill {name}.\n---\n\n{body}",
        encoding="utf-8",
    )
    return skill_md


def _create_sample_repo(
    tmp_path: Path,
    *,
    include_plugin_mcp: bool = True,
    include_skills: bool = True,
    include_global_mcp: bool = True,
    extra_plugin: bool = False,
    root_as_plugin: bool = False,
) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)

    plugins: list[dict[str, Any]] = []
    if root_as_plugin:
        _write_skill(repo / "skills" / "root-skill", "root-skill")
        plugin_entry: dict[str, Any] = {
            "name": "root-plugin",
            "path": ".",
            "version": "0.1.0",
            "description": "Root plugin package.",
            "author": {"name": "Team", "email": "team@example.com", "url": "https://example.com"},
            "homepage": "https://example.com",
            "repository": "https://github.com/org/root-plugin",
            "license": "MIT",
            "keywords": ["root"],
        }
        if include_plugin_mcp:
            plugin_entry["mcpServers"] = {
                "root-srv": {
                    "command": "root-srv",
                    "args": ["mcp"],
                    "overrides": {"codex": {"env_vars": ["ROOT_URL"]}},
                }
            }
        plugins.append(plugin_entry)
    else:
        pkg = repo / "plugins" / "demo"
        _write_skill(pkg / "skills" / "demo-skill", "demo-skill")
        plugin_entry = {
            "name": "demo",
            "path": "./plugins/demo",
            "version": "0.1.0",
            "description": "Demo plugin package.",
            "author": {"name": "Team", "email": "team@example.com", "url": "https://example.com"},
            "homepage": "https://example.com",
            "repository": "https://github.com/org/demo",
            "license": "MIT",
            "keywords": ["demo"],
            "category": "Developer Tools",
            "codexInterface": {"displayName": "Demo"},
        }
        if include_plugin_mcp:
            plugin_entry["mcpServers"] = {
                "demo-srv": {
                    "command": "demo-cli",
                    "args": ["mcp"],
                    "env": {"DEMO_MODE": "1"},
                    "overrides": {
                        "codex": {
                            "env_vars": ["DEMO_URL", "DEMO_TOKEN"],
                            "default_tools_approval_mode": "approve",
                        }
                    },
                }
            }
        plugins.append(plugin_entry)

        if extra_plugin:
            pkg2 = repo / "plugins" / "extra"
            _write_skill(pkg2 / "skills" / "extra-skill", "extra-skill")
            plugins.append(
                {
                    "name": "extra",
                    "path": "./plugins/extra",
                    "version": "0.2.0",
                    "description": "Second plugin.",
                }
            )

    skills_list: list[dict[str, str]] = []
    if include_skills and not root_as_plugin:
        _write_skill(repo / "skills" / "alpha-skill", "alpha-skill")
        _write_skill(repo / "skills" / "beta-skill", "beta-skill")
        skills_list = [
            {"name": "alpha-skill", "path": "./skills/alpha-skill"},
            {"name": "beta-skill", "path": "./skills/beta-skill"},
        ]

    global_mcps: dict[str, Any] = {}
    if include_global_mcp:
        global_mcps = {
            "local-tool": {
                "command": "local-tool",
                "args": ["mcp", "--flag"],
                "env": {"TOOL_KEY": "val"},
            },
            "remote-api": {
                "url": "https://mcp.example.com/mcp",
                "headers": {"Authorization": "Bearer tok"},
                "overrides": {"codex": {"bearer_token_env_var": "REMOTE_TOKEN"}},
            },
        }

    manifest: dict[str, Any] = {
        "schemaVersion": 1,
        "marketplace": {
            "name": "demo-local",
            "displayName": "Demo",
            "description": "Local demo marketplace.",
            "owner": "Team",
        },
        "plugins": plugins,
        "skills": skills_list,
        "mcpServers": global_mcps,
    }
    _write_json(repo / "agent.json", manifest)
    return repo


class FakeRunner:
    def __init__(
        self,
        inspect_handler: Any = None,
        change_handler: Any = None,
    ) -> None:
        self.inspect_calls: list[tuple[str, tuple[str, ...]]] = []
        self.change_calls: list[tuple[str, tuple[str, ...]]] = []
        self._inspect_handler = inspect_handler
        self._change_handler = change_handler

    def inspect(self, target: Any, arguments: tuple[str, ...]) -> Any:
        args = tuple(arguments)
        self.inspect_calls.append((target.name, args))
        if callable(self._inspect_handler):
            return self._inspect_handler(target, args)
        return self._inspect_handler[(target.name, args)]

    def change(self, target: Any, arguments: tuple[str, ...]) -> str:
        args = tuple(arguments)
        self.change_calls.append((target.name, args))
        if callable(self._change_handler):
            return self._change_handler(target, args) or ""
        return ""


def _all_clients_found(name: str) -> str:
    return f"/fake/bin/{name}"


# ===== 1. CLI 帮助与参数校验 =====


@pytest.mark.parametrize(
    "arguments",
    [
        (),
        ("--help",),
        ("sync", "--help"),
        ("check", "--help"),
        ("list", "--help"),
        ("apply", "--help"),
        ("remove", "--help"),
    ],
)
def test_cli_help_exits_zero_without_side_effects(arguments: tuple[str, ...]) -> None:
    completed = subprocess.run(
        [sys.executable, str(SCRIPT), *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "usage:" in completed.stdout.lower()


@pytest.mark.parametrize(
    "argv",
    [
        ["check", "--strict", "--claude"],
        ["apply", "--strict", "--agy"],
        ["check", "--dry-run"],
        ["list", "--dry-run"],
    ],
)
def test_invalid_cli_flag_combinations_fail(argv: list[str], tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc_info:
        sync.main(argv, repo_root=tmp_path)
    assert exc_info.value.code != 0


def test_explicit_undeclared_asset_fails_before_calling_cli(tmp_path: Path) -> None:
    repo = _create_sample_repo(
        tmp_path, include_plugin_mcp=False, include_skills=False, include_global_mcp=False
    )
    sync.sync_manifests(sync.load_manifest(repo), dry_run=False)
    runner = FakeRunner(inspect_handler=lambda _t, _a: pytest.fail("CLI must not be called"))

    assert sync.main(["check", "skill"], repo_root=repo, find_command=_all_clients_found, runner=runner) == 1
    assert sync.main(["apply", "mcp"], repo_root=repo, find_command=_all_clients_found, runner=runner) == 1
    assert runner.inspect_calls == []
    assert runner.change_calls == []


# ===== 2. agent.json 与 3A 契约校验 =====


def test_manifest_validation_rejects_missing_marketplace_owner_or_description(
    tmp_path: Path,
) -> None:
    repo = _create_sample_repo(tmp_path)
    data = json.loads((repo / "agent.json").read_text(encoding="utf-8"))
    del data["marketplace"]["owner"]
    _write_json(repo / "agent.json", data)
    with pytest.raises(sync.SyncError, match="marketplace.owner"):
        sync.load_manifest(repo)

    data["marketplace"]["owner"] = "Team"
    del data["marketplace"]["description"]
    _write_json(repo / "agent.json", data)
    with pytest.raises(sync.SyncError, match="marketplace.description"):
        sync.load_manifest(repo)


def test_manifest_validation_rejects_duplicate_skill_and_mcp_names(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path)
    data = json.loads((repo / "agent.json").read_text(encoding="utf-8"))
    _write_skill(repo / "skills" / "demo-skill", "demo-skill")
    data["skills"].append({"name": "demo-skill", "path": "./skills/demo-skill"})
    _write_json(repo / "agent.json", data)
    with pytest.raises(sync.SyncError, match="conflicts with plugin skill"):
        sync.load_manifest(repo)

    repo2 = _create_sample_repo(tmp_path / "case2")
    data2 = json.loads((repo2 / "agent.json").read_text(encoding="utf-8"))
    data2["mcpServers"]["demo-srv"] = {"command": "other"}
    _write_json(repo2 / "agent.json", data2)
    with pytest.raises(sync.SyncError, match="conflicts with plugin MCP"):
        sync.load_manifest(repo2)


@pytest.mark.parametrize(
    ("bad_server", "expected_error"),
    [
        ({"url": "https://example.com/sse"}, "legacy /sse"),
        ({"command": "x", "env_vars": ["A"]}, "Codex-only field 'env_vars'"),
        (
            {"command": "x", "default_tools_approval_mode": "approve"},
            "Codex-only field 'default_tools_approval_mode'",
        ),
        (
            {"command": "x", "overrides": {"invalid": {"a": 1}}},
            "invalid client 'invalid'",
        ),
        (
            {"command": "x", "overrides": {"agy": {"env_vars": ["A"]}}},
            "overrides.agy cannot contain Codex-only",
        ),
    ],
)
def test_manifest_validation_enforces_3a_mcp_rules(
    tmp_path: Path, bad_server: dict[str, Any], expected_error: str
) -> None:
    repo = _create_sample_repo(tmp_path)
    data = json.loads((repo / "agent.json").read_text(encoding="utf-8"))
    data["mcpServers"]["bad"] = bad_server
    _write_json(repo / "agent.json", data)
    with pytest.raises(sync.SyncError, match=expected_error):
        sync.load_manifest(repo)


# ===== 3. sync 确定性派生与 check 零漂移 =====


def test_sync_derives_all_manifests_and_isolates_plugin_mcp(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path)
    manifest = sync.load_manifest(repo)

    # dry-run writes nothing
    sync.sync_manifests(manifest, dry_run=True)
    assert not (repo / ".claude-plugin" / "marketplace.json").exists()
    assert not (repo / "plugins" / "demo" / ".antigravity-plugin" / "plugin.json").exists()

    # real sync creates deterministic derived files
    sync.sync_manifests(manifest, dry_run=False)

    claude_mp = json.loads((repo / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    assert claude_mp["owner"] == {"name": "Team"}
    assert claude_mp["description"] == "Local demo marketplace."
    assert claude_mp["plugins"] == [{"name": "demo", "source": "./plugins/demo"}]

    codex_mp = json.loads((repo / ".agents" / "plugins" / "marketplace.json").read_text(encoding="utf-8"))
    assert codex_mp["plugins"][0]["source"] == {"source": "local", "path": "./plugins/demo"}

    pkg = repo / "plugins" / "demo"
    claude_plugin = json.loads((pkg / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    codex_plugin = json.loads((pkg / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
    agy_plugin = json.loads((pkg / ".antigravity-plugin" / "plugin.json").read_text(encoding="utf-8"))

    assert claude_plugin["mcpServers"] == "./.claude-plugin/mcp.json"
    assert codex_plugin["skills"] == "./skills/"
    assert codex_plugin["mcpServers"] == "./.codex-plugin/mcp.json"
    assert agy_plugin["name"] == "demo"
    assert "email" not in agy_plugin["author"]
    assert agy_plugin["author"] == {"name": "Team", "url": "https://example.com"}

    # Three-way isolated MCP files, NO legacy root .mcp.json or plugin.json
    assert not (pkg / ".mcp.json").exists()
    assert not (pkg / "plugin.json").exists()

    claude_mcp = json.loads((pkg / ".claude-plugin" / "mcp.json").read_text(encoding="utf-8"))
    codex_mcp = json.loads((pkg / ".codex-plugin" / "mcp.json").read_text(encoding="utf-8"))
    agy_mcp = json.loads((pkg / "mcp_config.json").read_text(encoding="utf-8"))

    assert "env_vars" not in claude_mcp["mcpServers"]["demo-srv"]
    assert "default_tools_approval_mode" not in claude_mcp["mcpServers"]["demo-srv"]
    assert codex_mcp["mcpServers"]["demo-srv"]["env_vars"] == ["DEMO_URL", "DEMO_TOKEN"]
    assert codex_mcp["mcpServers"]["demo-srv"]["default_tools_approval_mode"] == "approve"
    assert "env_vars" not in agy_mcp["mcpServers"]["demo-srv"]
    assert agy_mcp["mcpServers"]["demo-srv"] == {
        "command": "demo-cli",
        "args": ["mcp"],
        "env": {"DEMO_MODE": "1"},
    }

    # Byte-for-byte idempotent on second sync
    before = {
        p: p.read_bytes()
        for p in [
            repo / ".claude-plugin" / "marketplace.json",
            repo / ".agents" / "plugins" / "marketplace.json",
            pkg / ".claude-plugin" / "plugin.json",
            pkg / ".codex-plugin" / "plugin.json",
            pkg / ".antigravity-plugin" / "plugin.json",
            pkg / ".claude-plugin" / "mcp.json",
            pkg / ".codex-plugin" / "mcp.json",
            pkg / "mcp_config.json",
        ]
    }
    sync.sync_manifests(manifest, dry_run=False)
    for path, content in before.items():
        assert path.read_bytes() == content

    # Zero-drift check passes when clean
    sync.check_derived_drift(manifest)

    # Hand-editing a derived file triggers drift without modifying files
    tampered = pkg / ".codex-plugin" / "plugin.json"
    tampered.write_text('{"name":"demo"}\n', encoding="utf-8")
    with pytest.raises(sync.SyncError, match="drifted derived file"):
        sync.check_derived_drift(manifest)
    assert tampered.read_text(encoding="utf-8") == '{"name":"demo"}\n'

    # Restoring via sync and leaving legacy root .mcp.json triggers drift; sync removes it
    sync.sync_manifests(manifest, dry_run=False)
    legacy_mcp = pkg / ".mcp.json"
    legacy_mcp.write_text('{"mcpServers":{}}\n', encoding="utf-8")
    with pytest.raises(sync.SyncError, match=r"stale or legacy file present: .*\.mcp\.json"):
        sync.check_derived_drift(manifest)
    sync.sync_manifests(manifest, dry_run=False)
    assert not legacy_mcp.exists()
    sync.check_derived_drift(manifest)


def test_plugin_mcp_per_client_opt_out_omits_agy_mcp_config(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path, include_skills=False, include_global_mcp=False)
    agent_json_path = repo / "agent.json"
    data = json.loads(agent_json_path.read_text(encoding="utf-8"))
    data["plugins"][0]["mcpServers"]["demo-srv"]["overrides"]["agy"] = None
    _write_json(agent_json_path, data)

    pkg = repo / "plugins" / "demo"
    # Pre-seed a stale mcp_config.json to verify sync removes it and check flags it
    stale_agy_mcp = pkg / "mcp_config.json"
    stale_agy_mcp.write_text('{"mcpServers":{}}\n', encoding="utf-8")

    manifest = sync.load_manifest(repo)
    with pytest.raises(sync.SyncError, match="stale or legacy file present: .*mcp_config.json"):
        sync.check_derived_drift(manifest)

    sync.sync_manifests(manifest, dry_run=False)
    assert (pkg / ".claude-plugin" / "mcp.json").is_file()
    assert (pkg / ".codex-plugin" / "mcp.json").is_file()
    assert not stale_agy_mcp.exists()
    sync.check_derived_drift(manifest)

    # AGY installation matches when mcpServers is empty (since agy opted out)
    agy_cache = tmp_path / "agy-cache" / "demo"
    sync._stage_agy_plugin_tree(manifest.plugins[0], agy_cache)
    assert sync._agy_installation_is_current(
        manifest.plugins[0],
        {"name": "demo", "path": str(agy_cache), "skills": ["demo-skill"], "mcpServers": []},
    )

    # Disabling only one of claude/grok on a plugin MCP is rejected
    bad_grok = json.loads(agent_json_path.read_text(encoding="utf-8"))
    bad_grok["plugins"][0]["mcpServers"]["demo-srv"]["overrides"]["grok"] = None
    _write_json(agent_json_path, bad_grok)
    with pytest.raises(sync.SyncError, match="cannot disable only one of 'claude' or 'grok'"):
        sync.load_manifest(repo)

    # Disabling all four clients is rejected
    bad_all = json.loads(agent_json_path.read_text(encoding="utf-8"))
    bad_all["plugins"][0]["mcpServers"]["demo-srv"]["overrides"] = {
        "claude": None,
        "codex": None,
        "grok": None,
        "agy": None,
    }
    _write_json(agent_json_path, bad_all)
    with pytest.raises(sync.SyncError, match="disables all clients"):
        sync.load_manifest(repo)


# ===== 4. 客户端选择与预检顺序 =====


def test_client_selection_auto_explicit_and_strict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(sync.Path, "home", classmethod(lambda _cls: home))

    # Auto skips missing clients
    targets, outcomes = sync.select_targets(
        sync.CLIENTS,
        explicit=False,
        strict=False,
        asset_label="plugin",
        find_command=lambda name: "/bin/agy" if name.startswith("agy") else None,
    )
    assert [t.name for t in targets] == ["agy"]
    assert {o.client for o in outcomes if o.status == "skipped"} == {"claude", "codex", "grok"}

    # All missing is a zero-target no-op without creating any Home
    targets, outcomes = sync.select_targets(
        sync.CLIENTS,
        explicit=False,
        strict=False,
        asset_label="plugin",
        find_command=lambda _n: None,
    )
    assert targets == []
    assert {o.client for o in outcomes if o.status == "skipped"} == set(sync.CLIENTS)
    assert not home.exists()

    # Explicit or strict fails before any writes when a client is missing
    for explicit, strict, req in [
        (True, False, ("codex",)),
        (False, True, sync.CLIENTS),
    ]:
        with pytest.raises(sync.SyncError, match="required client commands are unavailable"):
            sync.select_targets(
                req,
                explicit=explicit,
                strict=strict,
                asset_label="plugin",
                find_command=lambda name: "/bin/claude" if name.startswith("claude") else None,
            )


@pytest.mark.parametrize("command", ["check", "list", "apply", "remove"])
def test_auto_mode_without_any_client_exits_zero_without_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(sync.Path, "home", classmethod(lambda _cls: home))
    repo = _create_sample_repo(tmp_path)
    sync.sync_manifests(sync.load_manifest(repo), dry_run=False)
    runner = FakeRunner(inspect_handler=lambda _t, _a: pytest.fail("CLI must not be called"))

    rc = sync.main([command], repo_root=repo, find_command=lambda _n: None, runner=runner)

    assert rc == 0
    assert runner.inspect_calls == []
    assert runner.change_calls == []
    assert not home.exists()


def _broken_claude_handler(handler: Any) -> Any:
    def inspect(target: Any, args: tuple[str, ...]) -> Any:
        if target.name == "claude":
            raise sync.ClientUnavailableError(
                "could not execute claude CLI (/fake/bin/claude): [Errno 8] Exec format error"
            )
        return handler(target, args)

    return inspect


@pytest.mark.parametrize("command", ["check", "apply", "remove"])
def test_auto_mode_skips_client_that_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    monkeypatch.setattr(sync.Path, "home", classmethod(lambda _cls: tmp_path / "home"))
    repo = _create_sample_repo(
        tmp_path, include_plugin_mcp=False, include_skills=False, include_global_mcp=False
    )
    sync.sync_manifests(sync.load_manifest(repo), dry_run=False)
    codex_mps: list[dict[str, Any]] = []
    codex_installed: set[str] = set()

    def codex_inspect(_target: Any, args: tuple[str, ...]) -> Any:
        if args[:3] == ("plugin", "marketplace", "list"):
            return {"marketplaces": codex_mps}
        return {
            "installed": [
                {"name": name, "marketplaceName": "demo-local"} for name in sorted(codex_installed)
            ]
        }

    def codex_change(_target: Any, args: tuple[str, ...]) -> str:
        if args[:3] == ("plugin", "marketplace", "add"):
            codex_mps.append({"name": "demo-local", "root": str(repo)})
        elif args[:2] == ("plugin", "add"):
            codex_installed.add(args[2].split("@", 1)[0])
        elif args[:2] == ("plugin", "remove"):
            codex_installed.discard(args[2].split("@", 1)[0])
        return ""

    runner = FakeRunner(
        inspect_handler=_broken_claude_handler(codex_inspect), change_handler=codex_change
    )
    rc = sync.main(
        [command],
        repo_root=repo,
        find_command=lambda name: f"/fake/bin/{name}" if name in {"claude", "codex"} else None,
        runner=runner,
    )

    assert rc == 0
    assert all(client == "codex" for client, _args in runner.change_calls)
    if command == "apply":
        assert codex_installed == {"demo"}


def test_explicit_client_that_cannot_run_fails_before_writes(tmp_path: Path) -> None:
    repo = _create_sample_repo(
        tmp_path, include_plugin_mcp=False, include_skills=False, include_global_mcp=False
    )
    sync.sync_manifests(sync.load_manifest(repo), dry_run=False)
    runner = FakeRunner(
        inspect_handler=_broken_claude_handler(lambda _t, _a: {"marketplaces": [], "installed": []})
    )

    for argv in (["apply", "--claude", "--codex"], ["apply", "--strict"]):
        rc = sync.main(argv, repo_root=repo, find_command=_all_clients_found, runner=runner)
        assert rc == 1
    assert runner.change_calls == []


def test_multi_plugin_deduplicates_marketplace_add(tmp_path: Path) -> None:
    repo = _create_sample_repo(
        tmp_path,
        include_plugin_mcp=False,
        include_skills=False,
        include_global_mcp=False,
        extra_plugin=True,
    )
    manifest = sync.load_manifest(repo)
    sync.sync_manifests(manifest, dry_run=False)

    def inspect_handler(target: Any, args: tuple[str, ...]) -> Any:
        if target.name == "claude":
            return []
        if target.name == "codex":
            return {"marketplaces": [], "installed": []}
        return []

    runner = FakeRunner(inspect_handler=inspect_handler)
    rc = sync.main(
        ["apply", "plugin", "--dry-run", "--claude", "--codex"],
        repo_root=repo,
        find_command=_all_clients_found,
        runner=runner,
    )
    assert rc == 0
    assert runner.change_calls == []

    # Verify via direct plan execution that marketplace add is issued only once per client
    claude_installed: set[str] = set()
    codex_installed: set[str] = set()
    claude_mps: list[dict[str, Any]] = []
    codex_mps: list[dict[str, Any]] = []

    def live_inspect(target: Any, args: tuple[str, ...]) -> Any:
        if target.name == "claude":
            if args[:3] == ("plugin", "marketplace", "list"):
                return claude_mps
            return [{"id": pid} for pid in sorted(claude_installed)]
        if args[:3] == ("plugin", "marketplace", "list"):
            return {"marketplaces": codex_mps}
        return {
            "installed": [
                {"name": name, "marketplaceName": "demo-local"} for name in sorted(codex_installed)
            ]
        }

    def live_change(target: Any, args: tuple[str, ...]) -> str:
        if target.name == "claude":
            if args[:3] == ("plugin", "marketplace", "add"):
                claude_mps.append({"name": "demo-local", "path": str(repo)})
            elif args[:2] in {("plugin", "install"), ("plugin", "update")}:
                claude_installed.add(args[2])
        else:
            if args[:3] == ("plugin", "marketplace", "add"):
                codex_mps.append({"name": "demo-local", "root": str(repo)})
            elif args[:2] == ("plugin", "add"):
                codex_installed.add(args[2].split("@", 1)[0])
        return ""

    live_runner = FakeRunner(inspect_handler=live_inspect, change_handler=live_change)
    rc = sync.main(
        ["apply", "plugin", "--claude", "--codex"],
        repo_root=repo,
        find_command=_all_clients_found,
        runner=live_runner,
    )
    assert rc == 0
    claude_mp_adds = [c for c in live_runner.change_calls if c[0] == "claude" and c[1][:3] == ("plugin", "marketplace", "add")]
    codex_mp_adds = [c for c in live_runner.change_calls if c[0] == "codex" and c[1][:3] == ("plugin", "marketplace", "add")]
    assert len(claude_mp_adds) == 1
    assert len(codex_mp_adds) == 1


# ===== 5. 四端 Plugin 精准规划、执行与卸载 =====


def _create_test_link(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=True,
            capture_output=True,
        )
    else:
        link.symlink_to(target, target_is_directory=True)


def test_claude_plugin_exact_match_idempotency_and_stale_refresh(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path, include_skills=False, include_global_mcp=False)
    manifest = sync.load_manifest(repo)
    sync.sync_manifests(manifest, dry_run=False)
    plugin = manifest.plugins[0]
    target = sync.ClientTarget("claude", ("/bin/claude",))

    # Prefix-similar plugin 'demo-extra@demo-local' must NOT match 'demo@demo-local'
    runner = FakeRunner(
        inspect_handler={
            ("claude", ("plugin", "marketplace", "list", "--json")): [
                {"name": "demo-local", "path": str(repo)}
            ],
            ("claude", ("plugin", "list", "--json")): [{"id": "demo-extra@demo-local"}],
        }
    )
    plan = sync.plan_claude_plugin(plugin, manifest.marketplace, target, runner)
    assert [c.arguments for c in plan.commands] == [
        ("plugin", "install", "demo@demo-local", "--scope", "user")
    ]

    # Exact match with identical cached real directory -> idempotent no-op
    cache_dir = tmp_path / "claude-cache" / "demo" / "0.1.0"
    shutil.copytree(plugin.package, cache_dir)
    runner_current = FakeRunner(
        inspect_handler={
            ("claude", ("plugin", "marketplace", "list", "--json")): [
                {"name": "demo-local", "path": str(repo)}
            ],
            ("claude", ("plugin", "list", "--json")): [
                {"id": "demo@demo-local", "version": "0.1.0", "installPath": str(cache_dir)}
            ],
        }
    )
    plan_noop = sync.plan_claude_plugin(plugin, manifest.marketplace, target, runner_current)
    assert plan_noop.commands == ()

    # Same version but stale cached skill -> forces uninstall + install refresh
    (cache_dir / "skills" / "demo-skill" / "SKILL.md").write_text("stale", encoding="utf-8")
    plan_refresh = sync.plan_claude_plugin(plugin, manifest.marketplace, target, runner_current)
    assert [c.arguments for c in plan_refresh.commands] == [
        ("plugin", "uninstall", "demo@demo-local", "--scope", "user"),
        ("plugin", "install", "demo@demo-local", "--scope", "user"),
    ]

    # Uninstall does not delete marketplace
    plan_r = sync.plan_plugin_removal(plugin, manifest.marketplace, target, runner_current)
    assert [c.arguments for c in plan_r.commands] == [
        ("plugin", "uninstall", "demo@demo-local", "--scope", "user")
    ]


def test_codex_stale_marketplace_heals_only_on_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(sync.Path, "home", classmethod(lambda _cls: home))
    repo = _create_sample_repo(tmp_path, include_skills=False, include_global_mcp=False)
    manifest = sync.load_manifest(repo)
    sync.sync_manifests(manifest, dry_run=False)
    plugin = manifest.plugins[0]
    target = sync.ClientTarget("codex", ("/bin/codex",))

    stale_error = (
        "codex CLI failed while running plugin marketplace list --json (exit code 1)\n"
        "stderr: failed to load marketplace 'old-gone-local': "
        "marketplace root does not contain a supported manifest"
    )
    attempts = {"list": 0}

    def inspect_fn(_target: Any, args: tuple[str, ...]) -> Any:
        if args[:3] == ("plugin", "marketplace", "list"):
            attempts["list"] += 1
            if attempts["list"] == 1:
                raise sync.SyncError(stale_error)
            return {"marketplaces": []}
        return {"installed": []}

    # check / dry-run (allow_heal=False) MUST NOT mutate
    runner_ro = FakeRunner(inspect_handler=inspect_fn)
    with pytest.raises(sync.SyncError, match="codex plugin marketplace remove 'old-gone-local'"):
        sync.plan_codex_plugin(
            plugin, manifest.marketplace, target, runner_ro, allow_heal=False
        )
    assert runner_ro.change_calls == []

    # apply (allow_heal=True) removes stale marketplace and retries once
    attempts["list"] = 0
    runner_rw = FakeRunner(inspect_handler=inspect_fn)
    plan = sync.plan_codex_plugin(
        plugin, manifest.marketplace, target, runner_rw, allow_heal=True
    )
    assert runner_rw.change_calls == [
        ("codex", ("plugin", "marketplace", "remove", "old-gone-local", "--json"))
    ]
    assert [c.arguments for c in plan.commands] == [
        ("plugin", "marketplace", "add", str(repo), "--json"),
        ("plugin", "add", "demo@demo-local", "--json"),
    ]

    # When Codex cache matches source -> idempotent no-op
    codex_cache = home / ".codex" / "plugins" / "cache" / "demo-local" / "demo" / "0.1.0"
    shutil.copytree(plugin.package, codex_cache)
    runner_current = FakeRunner(
        inspect_handler={
            ("codex", ("plugin", "marketplace", "list", "--json")): {
                "marketplaces": [{"name": "demo-local", "root": str(repo)}]
            },
            ("codex", ("plugin", "list", "--marketplace", "demo-local", "--json")): {
                "installed": [
                    {"name": "demo", "marketplaceName": "demo-local", "version": "0.1.0"}
                ]
            },
        }
    )
    plan_noop = sync.plan_codex_plugin(
        plugin, manifest.marketplace, target, runner_current, allow_heal=False
    )
    assert plan_noop.commands == ()

    # Also recognizes Codex CLI's bulleted backtick stale-marketplace format
    backtick_error = (
        "Error: failed to load marketplace(s):\n"
        "- `stale-marketplace` at D:\\missing: "
        "marketplace root does not contain a supported manifest\n"
    )
    assert sync._extract_stale_codex_marketplace(backtick_error) == "stale-marketplace"


def test_grok_plugin_uses_source_not_cache_path(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path, include_skills=False, include_global_mcp=False)
    manifest = sync.load_manifest(repo)
    sync.sync_manifests(manifest, dry_run=False)
    plugin = manifest.plugins[0]
    target = sync.ClientTarget("grok", ("/bin/grok",))

    # Empty -> install --trust
    plan_new = sync.plan_grok_plugin(
        plugin, target, FakeRunner(inspect_handler=lambda _t, _a: [])
    )
    assert [c.arguments for c in plan_new.commands] == [
        ("plugin", "install", str(plugin.package), "--trust")
    ]

    # Same source with up-to-date real directory cache -> idempotent no-op
    grok_cache = tmp_path / ".grok" / "installed-plugins" / "hash123"
    shutil.copytree(plugin.package, grok_cache)
    plan_current = sync.plan_grok_plugin(
        plugin,
        target,
        FakeRunner(
            inspect_handler=lambda _t, _a: [
                {
                    "name": "demo",
                    "version": "0.1.0",
                    "source": str(plugin.package),
                    "path": str(grok_cache),
                }
            ]
        ),
    )
    assert plan_current.commands == ()

    # Same source but stale cache content -> uninstall --confirm then install --trust
    (grok_cache / "skills" / "demo-skill" / "SKILL.md").write_text("stale", encoding="utf-8")
    plan_stale = sync.plan_grok_plugin(
        plugin,
        target,
        FakeRunner(
            inspect_handler=lambda _t, _a: [
                {
                    "name": "demo",
                    "version": "0.1.0",
                    "source": str(plugin.package),
                    "path": str(grok_cache),
                }
            ]
        ),
    )
    assert [c.arguments for c in plan_stale.commands] == [
        ("plugin", "uninstall", "demo", "--confirm"),
        ("plugin", "install", str(plugin.package), "--trust"),
    ]

    # Different source -> uninstall --confirm then install --trust
    plan_diff = sync.plan_grok_plugin(
        plugin,
        target,
        FakeRunner(
            inspect_handler=lambda _t, _a: [
                {"name": "demo", "source": str(tmp_path / "other" / "demo"), "path": "/cache/x"}
            ]
        ),
    )
    assert [c.arguments for c in plan_diff.commands] == [
        ("plugin", "uninstall", "demo", "--confirm"),
        ("plugin", "install", str(plugin.package), "--trust"),
    ]

    # Missing source -> fails, never falls back to path
    with pytest.raises(sync.SyncError, match="does not report its source"):
        sync.plan_grok_plugin(
            plugin,
            target,
            FakeRunner(
                inspect_handler=lambda _t, _a: [
                    {"name": "demo", "path": str(plugin.package)}
                ]
            ),
        )


def test_agy_plugin_validate_staged_copy_idempotency_and_link_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(sync.Path, "home", classmethod(lambda _cls: home))
    repo = _create_sample_repo(tmp_path, root_as_plugin=True, include_skills=False, include_global_mcp=False)
    (repo / ".git").mkdir()
    (repo / "AGENTS.md").write_text("# Workspace only\n", encoding="utf-8")
    (repo / "skills" / "root-skill" / "__pycache__").mkdir(parents=True)
    (repo / "skills" / "root-skill" / "__pycache__" / "junk.pyc").write_bytes(b"pyc")
    (repo / "skills" / "root-skill" / ".DS_Store").write_bytes(b"ds")

    manifest = sync.load_manifest(repo)
    sync.sync_manifests(manifest, dry_run=False)
    plugin = manifest.plugins[0]
    target = sync.ClientTarget("agy", ("/bin/agy",))
    cache_path = home / ".gemini" / "config" / "plugins" / "root-plugin"

    staged_validate_files: list[str] = []
    staged_install_files: list[str] = []
    installed_state = {"present": False}

    def fake_change(_target: Any, args: tuple[str, ...]) -> str:
        if args[:2] == ("plugin", "validate"):
            stage_root = Path(args[2])
            staged_validate_files[:] = sorted(
                p.relative_to(stage_root).as_posix()
                for p in stage_root.rglob("*")
                if p.is_file()
            )
        elif args[:2] == ("plugin", "install"):
            stage_root = Path(args[2])
            staged_install_files[:] = sorted(
                p.relative_to(stage_root).as_posix()
                for p in stage_root.rglob("*")
                if p.is_file()
            )
            if cache_path.exists():
                shutil.rmtree(cache_path)
            shutil.copytree(stage_root, cache_path)
            installed_state["present"] = True
        return ""

    def fake_inspect(_target: Any, _args: tuple[str, ...]) -> list[dict[str, Any]]:
        if not installed_state["present"]:
            return []
        return [
            {
                "name": "root-plugin",
                "path": str(cache_path),
                "skills": ["root-skill"],
                "mcpServers": ["root-srv"],
            }
        ]

    runner = FakeRunner(inspect_handler=fake_inspect, change_handler=fake_change)

    # 1. Fresh install stages ONLY clean AGY plugin files (excludes .git, AGENTS.md, .claude-plugin, __pycache__, .DS_Store)
    plan_fresh = sync.plan_agy_plugin(plugin, target, runner)
    assert plan_fresh.needs_staging is True
    assert len(plan_fresh.commands) == 1
    expected_files = [
        ".antigravity-plugin/plugin.json",
        "mcp_config.json",
        "skills/root-skill/SKILL.md",
    ]
    assert staged_validate_files == expected_files

    outcomes: list[Any] = []
    failed = sync.execute_plugin_apply(
        plugin, manifest.marketplace, target, plan_fresh, runner, outcomes
    )
    assert failed is False
    assert staged_install_files == expected_files
    assert cache_path.is_dir() and not sync._is_link_or_junction(cache_path)

    # 2. Second plan is an idempotent no-op when real directory matches source
    plan_noop = sync.plan_agy_plugin(plugin, target, runner)
    assert plan_noop.commands == ()

    # 3. Editing a skill file triggers refresh
    skill_md = repo / "skills" / "root-skill" / "SKILL.md"
    skill_md.write_text(skill_md.read_text(encoding="utf-8") + "\nUpdated.\n", encoding="utf-8")
    plan_refresh = sync.plan_agy_plugin(plugin, target, runner)
    assert len(plan_refresh.commands) == 1
    assert "refresh staged plugin" in plan_refresh.commands[0].label
    assert sync.execute_plugin_apply(
        plugin, manifest.marketplace, target, plan_refresh, runner, outcomes
    ) is False
    assert "Updated." in (cache_path / "skills" / "root-skill" / "SKILL.md").read_text(encoding="utf-8")

    # 4. Legacy linked cache (NTFS junction on Windows or symlink on POSIX) is detected and safely replaced
    shutil.rmtree(cache_path)
    _create_test_link(cache_path, plugin.package)
    assert sync._is_link_or_junction(cache_path) is True
    plan_migrate = sync.plan_agy_plugin(plugin, target, runner)
    assert len(plan_migrate.commands) == 1
    assert "replace linked cache" in plan_migrate.commands[0].label
    assert sync.execute_plugin_apply(
        plugin, manifest.marketplace, target, plan_migrate, runner, outcomes
    ) is False
    assert cache_path.is_dir() and not sync._is_link_or_junction(cache_path)
    assert (repo / "skills" / "root-skill" / "SKILL.md").is_file()

    # 5. verify_plugin rejects a linked AGY directory (e.g. legacy symlink or NTFS junction)
    shutil.rmtree(cache_path)
    _create_test_link(cache_path, plugin.package)
    with pytest.raises(sync.SyncError, match="must be installed as a real directory"):
        sync.verify_plugin(plugin, manifest.marketplace, target, plan_migrate, runner, expect_present=True)
    sync._remove_link_or_junction(cache_path)
    assert not cache_path.exists()
    assert (repo / "skills" / "root-skill" / "SKILL.md").is_file()

    # 6. Windows locked directory fallback syncs staged files in place and removes legacy files
    shutil.copytree(plugin.package, cache_path)
    (cache_path / ".mcp.json").write_text("legacy", encoding="utf-8")
    (cache_path / "plugin.json").write_text("legacy", encoding="utf-8")
    monkeypatch.setattr(sync.time, "sleep", lambda _s: None)
    monkeypatch.setattr(sync, "_is_windows", lambda: True)

    def locked_change(_target: Any, args: tuple[str, ...]) -> str:
        if args[:2] == ("plugin", "install"):
            raise sync.SyncError("rename failed: Access is denied.")
        return ""

    locked_runner = FakeRunner(inspect_handler=fake_inspect, change_handler=locked_change)
    sync._install_agy_with_staging(plugin, target, locked_runner)
    assert not (cache_path / ".mcp.json").exists()
    assert not (cache_path / "plugin.json").exists()
    assert (cache_path / ".antigravity-plugin" / "plugin.json").is_file()
    assert sync._agy_installation_is_current(plugin, fake_inspect(target, ())[0]) is True

    # 7. Uninstall uses agy plugin uninstall <name>
    plan_rm = sync.plan_plugin_removal(plugin, manifest.marketplace, target, runner)
    assert [c.arguments for c in plan_rm.commands] == [("plugin", "uninstall", "root-plugin")]


# ===== 6. 多独立 Skill 边界（含 AGY ~/.gemini/config/skills/<name>） =====


def test_multi_standalone_skills_across_four_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(sync.Path, "home", classmethod(lambda _cls: home))
    repo = _create_sample_repo(tmp_path, include_plugin_mcp=False, include_global_mcp=False)
    sync.sync_manifests(sync.load_manifest(repo), dry_run=False)

    # Dry-run creates zero Home directories
    rc = sync.main(
        ["apply", "skill", "--dry-run"],
        repo_root=repo,
        find_command=_all_clients_found,
    )
    assert rc == 0
    assert not home.exists()

    # Pre-seed an unrelated sibling skill in AGY to ensure we never touch siblings
    sibling = home / ".gemini" / "config" / "skills" / "other-skill"
    _write_skill(sibling, "other-skill")

    # Apply both standalone skills to all 4 clients
    rc = sync.main(["apply", "skill"], repo_root=repo, find_command=_all_clients_found)
    assert rc == 0
    for client_sub in ((".claude",), (".codex",), (".grok",), (".gemini", "config")):
        for skill_name in ("alpha-skill", "beta-skill"):
            assert (home.joinpath(*client_sub) / "skills" / skill_name / "SKILL.md").is_file()
    # AGY must NOT write to ~/.gemini/skills/
    assert not (home / ".gemini" / "skills").exists()
    assert (sibling / "SKILL.md").is_file()

    # Remove only managed standalone skills; sibling remains intact
    rc = sync.main(["remove", "skill"], repo_root=repo, find_command=_all_clients_found)
    assert rc == 0
    for client_sub in ((".claude",), (".codex",), (".grok",), (".gemini", "config")):
        for skill_name in ("alpha-skill", "beta-skill"):
            assert not (home.joinpath(*client_sub) / "skills" / skill_name).exists()
    assert (sibling / "SKILL.md").is_file()

    # Second remove is idempotent absent (exit 0)
    rc = sync.main(["remove", "skill"], repo_root=repo, find_command=_all_clients_found)
    assert rc == 0


def test_standalone_skill_refuses_file_or_symlink_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(sync.Path, "home", classmethod(lambda _cls: home))
    repo = _create_sample_repo(tmp_path, include_plugin_mcp=False, include_global_mcp=False)
    sync.sync_manifests(sync.load_manifest(repo), dry_run=False)

    bad_file = home / ".claude" / "skills" / "alpha-skill"
    bad_file.parent.mkdir(parents=True, exist_ok=True)
    bad_file.write_text("not a dir", encoding="utf-8")

    rc = sync.main(["apply", "skill", "--claude"], repo_root=repo, find_command=_all_clients_found)
    assert rc == 1
    assert bad_file.read_text(encoding="utf-8") == "not a dir"


# ===== 7. 四端全局 MCP 适配与幂等（选项 3A） =====


def test_claude_global_mcp_idempotent_add_update_and_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(sync.Path, "home", classmethod(lambda _cls: home))
    repo = _create_sample_repo(tmp_path, include_plugin_mcp=False, include_skills=False)
    manifest = sync.load_manifest(repo)
    spec = manifest.mcp_servers["local-tool"]
    target = sync.ClientTarget("claude", ("/bin/claude",))
    runner = FakeRunner()

    # Absent -> add-json --scope user
    plan1 = sync.plan_global_mcp_apply(spec, target, runner)
    assert len(plan1.commands) == 1
    assert plan1.commands[0].arguments[:4] == ("mcp", "add-json", "--scope", "user")
    assert json.loads(plan1.commands[0].arguments[5]) == {
        "type": "stdio",
        "command": "local-tool",
        "args": ["mcp", "--flag"],
        "env": {"TOOL_KEY": "val"},
    }

    # Identical entry already in ~/.claude.json -> skip (no commands)
    _write_json(
        home / ".claude.json",
        {
            "mcpServers": {
                "local-tool": {
                    "type": "stdio",
                    "command": "local-tool",
                    "args": ["mcp", "--flag"],
                    "env": {"TOOL_KEY": "val"},
                }
            }
        },
    )
    plan2 = sync.plan_global_mcp_apply(spec, target, runner)
    assert plan2.commands == ()

    # Changed entry -> remove --scope user then add-json --scope user
    _write_json(
        home / ".claude.json",
        {"mcpServers": {"local-tool": {"type": "stdio", "command": "old-tool"}}},
    )
    plan3 = sync.plan_global_mcp_apply(spec, target, runner)
    assert [c.arguments[:4] for c in plan3.commands] == [
        ("mcp", "remove", "--scope", "user"),
        ("mcp", "add-json", "--scope", "user"),
    ]

    # Absent remove -> empty plan (idempotent absent)
    _write_json(home / ".claude.json", {"mcpServers": {}})
    plan_rm = sync.plan_global_mcp_remove(spec, target, runner)
    assert plan_rm.commands == ()


def test_codex_global_mcp_warns_on_unsupported_headers_and_overrides_without_touching_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(sync.Path, "home", classmethod(lambda _cls: home))
    repo = _create_sample_repo(tmp_path, include_plugin_mcp=False, include_skills=False)
    data = json.loads((repo / "agent.json").read_text(encoding="utf-8"))
    data["mcpServers"]["local-tool"]["overrides"] = {
        "codex": {"env_vars": ["SECRET_VAR"], "default_tools_approval_mode": "approve"}
    }
    _write_json(repo / "agent.json", data)
    manifest = sync.load_manifest(repo)

    target = sync.ClientTarget("codex", ("/bin/codex",))
    runner = FakeRunner(inspect_handler=lambda _t, _a: [])

    plan_stdio = sync.plan_global_mcp_apply(manifest.mcp_servers["local-tool"], target, runner)
    assert plan_stdio.commands[0].arguments == (
        "mcp",
        "add",
        "local-tool",
        "--env",
        "TOOL_KEY=val",
        "--",
        "local-tool",
        "mcp",
        "--flag",
    )
    assert len(plan_stdio.warnings) == 2

    plan_http = sync.plan_global_mcp_apply(manifest.mcp_servers["remote-api"], target, runner)
    assert plan_http.commands[0].arguments == (
        "mcp",
        "add",
        "remote-api",
        "--url",
        "https://mcp.example.com/mcp",
        "--bearer-token-env-var",
        "REMOTE_TOKEN",
    )
    assert any("HTTP headers" in w for w in plan_http.warnings)
    # Never creates or touches ~/.codex/config.toml
    assert not (home / ".codex" / "config.toml").exists()


def test_grok_and_agy_global_mcp_flag_order_and_serverurl_normalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(sync.Path, "home", classmethod(lambda _cls: home))
    repo = _create_sample_repo(tmp_path, include_plugin_mcp=False, include_skills=False)
    manifest = sync.load_manifest(repo)

    # Grok stdio & http
    grok_target = sync.ClientTarget("grok", ("/bin/grok",))
    grok_runner = FakeRunner(inspect_handler=lambda _t, _a: [])
    g_stdio = sync.plan_global_mcp_apply(manifest.mcp_servers["local-tool"], grok_target, grok_runner)
    assert g_stdio.commands[0].arguments == (
        "mcp", "add", "--scope", "user", "local-tool", "-e", "TOOL_KEY=val", "--", "local-tool", "mcp", "--flag"
    )
    g_http = sync.plan_global_mcp_apply(manifest.mcp_servers["remote-api"], grok_target, grok_runner)
    assert g_http.commands[0].arguments == (
        "mcp", "add", "--transport", "http", "--scope", "user", "remote-api",
        "https://mcp.example.com/mcp", "-H", "Authorization: Bearer tok"
    )

    # AGY flags MUST precede <name>
    agy_target = sync.ClientTarget("agy", ("/bin/agy",))
    agy_runner = FakeRunner()
    a_stdio = sync.plan_global_mcp_apply(manifest.mcp_servers["local-tool"], agy_target, agy_runner)
    assert a_stdio.commands[0].arguments == (
        "mcp", "add", "-e", "TOOL_KEY=val", "local-tool", "--", "local-tool", "mcp", "--flag"
    )
    a_http = sync.plan_global_mcp_apply(manifest.mcp_servers["remote-api"], agy_target, agy_runner)
    assert a_http.commands[0].arguments == (
        "mcp", "add", "-H", "Authorization: Bearer tok", "remote-api", "https://mcp.example.com/mcp"
    )

    # AGY serverUrl + disabled:false normalizes equal to neutral url -> idempotent no-op
    _write_json(
        home / ".gemini" / "config" / "mcp_config.json",
        {
            "mcpServers": {
                "remote-api": {
                    "serverUrl": "https://mcp.example.com/mcp",
                    "headers": {"Authorization": "Bearer tok"},
                    "disabled": False,
                }
            }
        },
    )
    a_http_noop = sync.plan_global_mcp_apply(manifest.mcp_servers["remote-api"], agy_target, agy_runner)
    assert a_http_noop.commands == ()


# ===== 8. Windows 兼容、环境隔离与错误保留 =====


def test_environment_isolation_strips_all_five_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in sync.ISOLATION_ENV_VARS:
        monkeypatch.setenv(var, "/tmp/isolated")
    env = sync.client_environment()
    for var in sync.ISOLATION_ENV_VARS:
        assert var not in env


def test_resolve_executable_wraps_windows_ps1_shim() -> None:
    def fake_which(name: str) -> str | None:
        return r"C:\shims\claude.ps1" if name == "claude" else None

    prefix = sync.resolve_executable("claude", find_command=fake_which)
    assert prefix == (
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        r"C:\shims\claude.ps1",
    )


def test_command_runner_utf8_decoding_and_error_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": "中文"}', stderr="")

    monkeypatch.setattr(sync.subprocess, "run", fake_run)
    runner = sync.CommandRunner(tmp_path)
    target = sync.ClientTarget("agy", ("/bin/agy",))
    result = runner.inspect(target, ("plugin", "list", "--json"))
    assert result == {"ok": "中文"}
    assert captured["kwargs"]["encoding"] == "utf-8"

    def fake_fail(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 42, stdout="out detail", stderr="err 中文")

    monkeypatch.setattr(sync.subprocess, "run", fake_fail)
    with pytest.raises(sync.SyncError) as exc_info:
        runner.change(target, ("plugin", "validate", "."))
    text = str(exc_info.value)
    assert not isinstance(exc_info.value, sync.ClientUnavailableError)
    assert "exit code 42" in text
    assert "stderr: err 中文" in text
    assert "stdout: out detail" in text


@pytest.mark.parametrize("failure", ["oserror", 126, 127])
def test_command_runner_reports_unrunnable_client_as_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | int
) -> None:
    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if failure == "oserror":
            raise OSError(8, "Exec format error")
        assert isinstance(failure, int)
        return subprocess.CompletedProcess(cmd, failure, stdout="", stderr="cannot execute")

    monkeypatch.setattr(sync.subprocess, "run", fake_run)
    runner = sync.CommandRunner(tmp_path)
    target = sync.ClientTarget("claude", ("/bin/claude",))
    with pytest.raises(sync.ClientUnavailableError):
        runner.inspect(target, ("plugin", "list", "--json"))
