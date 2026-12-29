from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import os
import re
import stat
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import jsonschema
import pytest
import yaml
from fastmcp import Client

import zotero_nb_mcp
from zotero_nb_mcp import server
from zotero_nb_mcp.config import Settings
from zotero_nb_mcp.doctor import discover_zotero_roots, run_doctor

REPO_ROOT = Path(__file__).resolve().parent.parent

ANTIGRAVITY_PLUGIN_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "required": ["name"],
    "additionalProperties": False,
    "properties": {
        "$schema": {"type": "string"},
        "name": {"type": "string", "pattern": r"^[a-z0-9]+(-[a-z0-9]+)*$"},
        "displayName": {"type": "string"},
        "description": {"type": "string"},
        "version": {"type": "string"},
        "disabled": {"type": "boolean", "default": False},
        "logo": {"type": "string"},
        "suggestedPrompts": {
            "type": "array",
            "items": {"type": "string", "pattern": r"\S"},
            "maxItems": 3,
        },
        "skills": {
            "oneOf": [
                {"type": "string", "pattern": r"\S"},
                {"type": "array", "items": {"type": "string", "pattern": r"\S"}},
            ]
        },
        "author": {
            "anyOf": [
                {"type": "string"},
                {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "name": {"type": "string"},
                        "email": {"type": "string"},
                        "url": {"type": "string"},
                    },
                },
            ]
        },
        "homepage": {"type": "string"},
        "repository": {"type": "string"},
        "license": {"type": "string"},
        "keywords": {"type": "array", "items": {"type": "string"}},
        "extensions": {
            "type": "object",
            "additionalProperties": {"type": "object"},
        },
    },
}

CLAUDE_RESERVED_NAMES = {
    "claude",
    "anthropic",
    "anthropics",
    "claude-code",
    "claude-mods",
    "claude-code-marketplace",
    "claude-code-plugins",
    "claude-plugins-official",
    "anthropic-marketplace",
    "anthropic-plugins",
    "agent-skills",
    "anthropic-agent-skills",
    "inline",
    "builtin",
    "skills-dir",
    "synced",
}


def _load_json(rel_path: str) -> dict:
    return json.loads((REPO_ROOT / rel_path).read_text(encoding="utf-8"))


def _load_script(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _check_relative_file_exists(rel: str) -> None:
    assert rel.startswith("./"), f"Expected ./ relative path, got {rel!r}"
    target = (REPO_ROOT / rel).resolve()
    assert target.is_relative_to(REPO_ROOT.resolve())
    assert target.exists(), f"Referenced path missing: {rel}"


def test_agent_plugins_1_0_0_manifests() -> None:
    plugin = _load_json("plugin.json")
    mcp = _load_json("mcp.json")

    allowed_plugin_keys = {
        "$schema",
        "name",
        "version",
        "description",
        "author",
        "homepage",
        "repository",
        "license",
        "keywords",
        "extensions",
    }
    assert set(plugin.keys()).issubset(allowed_plugin_keys)
    assert plugin["$schema"] == "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
    assert re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", plugin["name"])
    assert "--" not in plugin["name"] and ".." not in plugin["name"]
    assert set(plugin["author"].keys()).issubset({"name", "email", "url"})

    openai_ext = plugin["extensions"]["com.openai"]
    _check_relative_file_exists(openai_ext["onboardingSkill"])
    _check_relative_file_exists(openai_ext["interface"]["composerIcon"])
    _check_relative_file_exists(openai_ext["interface"]["logo"])

    assert set(mcp.keys()) == {"$schema", "mcpServers"}
    assert mcp["$schema"] == "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
    server_cfg = mcp["mcpServers"]["zotero-gemini-notebook"]
    assert set(server_cfg.keys()).issubset({"type", "command", "args", "env", "cwd"})
    assert server_cfg["type"] == "stdio"
    assert "PLUGIN_ROOT" not in server_cfg.get("env", {})
    assert "PLUGIN_DATA" not in server_cfg.get("env", {})


def test_antigravity_manifest_and_rules() -> None:
    plugin = _load_json(".antigravity-plugin/plugin.json")
    jsonschema.validate(instance=plugin, schema=ANTIGRAVITY_PLUGIN_SCHEMA)
    assert (REPO_ROOT / plugin["logo"]).is_file()
    assert len(plugin["suggestedPrompts"]) == 3

    mcp_cfg = _load_json("mcp_config.json")
    srv = mcp_cfg["mcpServers"]["zotero-gemini-notebook"]
    assert srv["command"] == "uv"
    assert "${PLUGIN_ROOT}" in srv["args"]
    assert srv["env"]["UV_PROJECT_ENVIRONMENT"] == "${PLUGIN_DATA}/venv"
    assert (REPO_ROOT / "rules" / "AGENTS.md").is_file()


def test_claude_code_plugin_and_marketplace() -> None:
    plugin = _load_json(".claude-plugin/plugin.json")
    marketplace = _load_json(".claude-plugin/marketplace.json")

    assert not (REPO_ROOT / ".mcp.json").exists()
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", plugin["name"])
    assert plugin["name"] not in CLAUDE_RESERVED_NAMES
    assert not plugin["name"].startswith(("claude-", "anthropic-", "anthropics-", "cc-plugin-"))
    _check_relative_file_exists(plugin["icon"])

    allowed_uc_keys = {
        "type",
        "title",
        "description",
        "required",
        "default",
        "options",
        "multiple",
        "sensitive",
        "min",
        "max",
    }
    user_config = plugin["userConfig"]
    for key, cfg in user_config.items():
        assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
        assert set(cfg.keys()).issubset(allowed_uc_keys)
        assert cfg["type"] in {"string", "number", "boolean", "directory", "file"}

    raw_text = json.dumps(plugin["mcpServers"])
    for ref in re.findall(r"\$\{user_config\.([A-Za-z0-9_]+)\}", raw_text):
        assert ref in user_config

    assert marketplace["name"] not in CLAUDE_RESERVED_NAMES
    assert marketplace["owner"]["name"]
    entry = marketplace["plugins"][0]
    assert entry["name"] == plugin["name"]
    assert entry["source"] == "./"
    assert "version" not in entry  # plugin.json is sole version authority


def test_codex_cursor_and_gemini_cli_manifests() -> None:
    codex_mp = _load_json(".agents/plugins/marketplace.json")
    assert codex_mp["name"] == "zotero-notebook-plugins"
    entry = codex_mp["plugins"][0]
    assert entry["source"] == {"source": "local", "path": "./"}
    assert entry["policy"]["installation"] == "AVAILABLE"

    cursor = _load_json(".cursor-plugin/plugin.json")
    assert cursor["name"] == "zotero-gemini-notebook"
    assert (REPO_ROOT / cursor["logo"]).is_file()
    _check_relative_file_exists(cursor["skills"])
    cursor_srv = cursor["mcpServers"]["zotero-gemini-notebook"]
    assert cursor_srv["command"] == "uv"
    assert "--frozen" in cursor_srv["args"]
    assert "${CURSOR_PLUGIN_ROOT}" in cursor_srv["args"]
    assert cursor_srv["cwd"] == "${CURSOR_PLUGIN_ROOT}"

    gemini = _load_json("gemini-extension.json")
    assert gemini["name"] == "zotero-gemini-notebook"
    assert (REPO_ROOT / gemini["contextFileName"]).is_file()
    gem_srv = gemini["mcpServers"]["zotero-gemini-notebook"]
    assert gem_srv["command"] == "uv"
    assert "--frozen" in gem_srv["args"]
    assert "${extensionPath}" in gem_srv["args"]
    env_vars = {s["envVar"] for s in gemini["settings"]}
    assert env_vars == {
        "ZOTERO_NB_ALLOWED_ROOTS",
        "ZOTERO_NB_GCP_PROJECT",
        "ZOTERO_NB_TOKEN_PATH",
    }


@pytest.mark.asyncio
async def test_mcpb_manifest_matches_server_tools() -> None:
    manifest = _load_json("manifest.json")
    assert manifest["manifest_version"] == "0.4"
    assert manifest["server"]["type"] == "uv"
    assert (REPO_ROOT / manifest["server"]["entry_point"]).is_file()
    assert (REPO_ROOT / manifest["icon"]).is_file()

    declared_tools = {t["name"] for t in manifest["tools"]}
    async with Client(server.mcp) as client:
        live_tools = {t.name for t in await client.list_tools()}
    assert declared_tools == live_tools
    assert len(declared_tools) == 8


def test_skills_frontmatter_and_icons() -> None:
    skill_dirs = sorted((REPO_ROOT / "skills").iterdir())
    assert [d.name for d in skill_dirs] == ["zotero-notebook-setup", "zotero-notebook-sync"]

    for skill_dir in skill_dirs:
        skill_md = skill_dir / "SKILL.md"
        text = skill_md.read_text(encoding="utf-8")
        assert text.startswith("---\n")
        _, frontmatter, body = text.split("---", 2)
        meta = yaml.safe_load(frontmatter)
        assert meta["name"] == skill_dir.name
        assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", meta["name"])
        assert isinstance(meta["description"], str) and 1 <= len(meta["description"]) <= 1024
        assert body.strip()

    png_bytes = (REPO_ROOT / "assets" / "icon.png").read_bytes()
    assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", png_bytes[16:24])
    assert (width, height) == (512, 512)

    svg_text = (REPO_ROOT / "assets" / "icon.svg").read_text(encoding="utf-8")
    assert "<script" not in svg_text.lower()
    root = ET.fromstring(svg_text)
    assert root.tag.endswith("svg")


def test_build_mcpb_archive_contents(tmp_path: Path) -> None:
    mod = _load_script("build_mcpb", "scripts/build_mcpb.py")
    out = tmp_path / "bundle.mcpb"
    built = mod.build_mcpb(REPO_ROOT, out)
    assert built == out.resolve()
    assert built.is_file()

    with zipfile.ZipFile(built, "r") as zf:
        names = set(zf.namelist())
        assert {
            "manifest.json",
            "pyproject.toml",
            "uv.lock",
            "README.md",
            "LICENSE",
            "assets/icon.png",
            "rules/AGENTS.md",
            "skills/zotero-notebook-setup/SKILL.md",
            "skills/zotero-notebook-sync/SKILL.md",
            "src/zotero_nb_mcp/server.py",
            "src/zotero_nb_mcp/doctor.py",
        }.issubset(names)
        assert not any(
            ".venv" in n
            or "__pycache__" in n
            or "token.json" in n
            or "client_secret" in n
            or n.endswith(".env")
            for n in names
        )


def test_install_plugin_dry_run_and_backups(tmp_path: Path) -> None:
    mod = _load_script("install_plugin", "scripts/install_plugin.py")
    fake_home = tmp_path / "home"
    zotero_storage = fake_home / "Zotero" / "storage"
    zotero_storage.mkdir(parents=True)

    # Pre-populate existing Claude Desktop config and Codex marketplace to verify preservation + .bak
    claude_cfg = mod._claude_desktop_config_path(fake_home)
    claude_cfg.parent.mkdir(parents=True, exist_ok=True)
    original_claude = {
        "mcpServers": {"other-server": {"command": "echo", "args": ["hi"]}},
        "theme": "dark",
    }
    claude_cfg.write_text(json.dumps(original_claude), encoding="utf-8")

    codex_mp = fake_home / ".agents" / "plugins" / "marketplace.json"
    codex_mp.parent.mkdir(parents=True, exist_ok=True)
    original_mp = {
        "name": "my-mp",
        "plugins": [{"name": "existing-plugin", "source": "./existing"}],
    }
    codex_mp.write_text(json.dumps(original_mp), encoding="utf-8")

    env_file = fake_home / ".config" / "zotero-nb-mcp" / ".env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("ZOTERO_NB_LEDGER_DB=/custom/ledger.db\n", encoding="utf-8")

    # Dry run must not write or back up anything
    mod.install_targets(REPO_ROOT, fake_home, ["all"], dry_run=True)
    assert not (fake_home / ".gemini" / "config" / "plugins" / "zotero-gemini-notebook").exists()
    assert not claude_cfg.with_name(claude_cfg.name + ".bak").exists()
    assert not codex_mp.with_name(codex_mp.name + ".bak").exists()
    assert not env_file.with_name(".env.bak").exists()

    # Real install using REPO_ROOT
    mod.install_targets(REPO_ROOT, fake_home, ["all"], gcp_project="demo-proj", dry_run=False)

    # Plugin copies exist and exclude .git/.venv/secrets
    for copied in [
        fake_home / ".gemini" / "config" / "plugins" / "zotero-gemini-notebook",
        fake_home / ".cursor" / "plugins" / "local" / "zotero-gemini-notebook",
        fake_home / ".codex" / "plugins" / "zotero-gemini-notebook",
        fake_home / ".gemini" / "extensions" / "zotero-gemini-notebook",
    ]:
        assert (copied / "plugin.json").is_file()
        assert not (copied / ".git").exists()
        assert not (copied / ".venv").exists()
        assert not (copied / "tests").exists()

    # Backups created and existing entries preserved
    assert json.loads(claude_cfg.with_name(claude_cfg.name + ".bak").read_text()) == original_claude
    updated_claude = json.loads(claude_cfg.read_text())
    assert updated_claude["theme"] == "dark"
    assert "other-server" in updated_claude["mcpServers"]
    assert "zotero-gemini-notebook" in updated_claude["mcpServers"]

    assert json.loads(codex_mp.with_name(codex_mp.name + ".bak").read_text()) == original_mp
    updated_mp = json.loads(codex_mp.read_text())
    mp_names = {p["name"] for p in updated_mp["plugins"]}
    assert mp_names == {"existing-plugin", "zotero-gemini-notebook"}

    # Env file backed up to .env.bak, existing key preserved, mode 0600 on POSIX
    assert env_file.with_name(".env.bak").is_file()
    env_text = env_file.read_text(encoding="utf-8")
    assert "ZOTERO_NB_LEDGER_DB=/custom/ledger.db" in env_text
    assert f"ZOTERO_NB_ALLOWED_ROOTS={zotero_storage.resolve()}" in env_text
    assert "ZOTERO_NB_GCP_PROJECT=demo-proj" in env_text
    if os.name == "posix":
        assert stat.S_IMODE(env_file.stat().st_mode) == 0o600

    # Gemini CLI extension-local .env must survive reinstall
    gem_env = fake_home / ".gemini" / "extensions" / "zotero-gemini-notebook" / ".env"
    gem_env.write_text("ZOTERO_NB_GCP_PROJECT=keep-me\n", encoding="utf-8")
    mod.install_targets(REPO_ROOT, fake_home, ["gemini-cli"], dry_run=False)
    assert gem_env.read_text(encoding="utf-8") == "ZOTERO_NB_GCP_PROJECT=keep-me\n"

    # Re-running installer preserves initial Claude Desktop .bak and merges custom env
    custom_uv_path = (tmp_path / "custom" / ("uv.exe" if os.name == "nt" else "uv")).resolve()
    custom_uv_path.parent.mkdir(parents=True, exist_ok=True)
    custom_uv_path.write_text("#!/bin/sh\n", encoding="utf-8")
    custom_uv = str(custom_uv_path)
    custom_cfg = json.loads(claude_cfg.read_text(encoding="utf-8"))
    custom_cfg["mcpServers"]["zotero-gemini-notebook"]["env"] = {
        "ZOTERO_NB_TOKEN_PATH": "/my/token.json"
    }
    custom_cfg["mcpServers"]["zotero-gemini-notebook"]["command"] = custom_uv
    claude_cfg.write_text(json.dumps(custom_cfg), encoding="utf-8")
    mod.install_targets(REPO_ROOT, fake_home, ["claude-desktop"], gcp_project="p2", dry_run=False)
    merged = json.loads(claude_cfg.read_text(encoding="utf-8"))["mcpServers"][
        "zotero-gemini-notebook"
    ]
    assert merged["command"] == custom_uv
    assert merged["env"]["ZOTERO_NB_TOKEN_PATH"] == "/my/token.json"
    assert merged["env"]["ZOTERO_NB_GCP_PROJECT"] == "p2"
    # Original .bak must still contain original_claude
    assert json.loads(claude_cfg.with_name(claude_cfg.name + ".bak").read_text()) == original_claude

    # Self-overwrite refusal when repo_root == dest
    installed_antigravity = fake_home / ".gemini" / "config" / "plugins" / "zotero-gemini-notebook"
    with pytest.raises(RuntimeError, match="Refusing to overwrite"):
        mod.install_targets(installed_antigravity, fake_home, ["antigravity"], dry_run=False)
    assert (installed_antigravity / "plugin.json").is_file()

    # Normalized env key detection preserves KEY = value and does not overwrite with discovered roots
    env_file.write_text("ZOTERO_NB_ALLOWED_ROOTS = /custom/papers\n", encoding="utf-8")
    mod.install_targets(REPO_ROOT, fake_home, ["env"], dry_run=False)
    assert env_file.read_text(encoding="utf-8") == "ZOTERO_NB_ALLOWED_ROOTS = /custom/papers\n"

    # Existing uvx command in Claude Desktop entry is upgraded to uv (never produces `uvx run`)
    bad_cfg = json.loads(claude_cfg.read_text(encoding="utf-8"))
    bad_cfg["mcpServers"]["zotero-gemini-notebook"]["command"] = "uvx"
    claude_cfg.write_text(json.dumps(bad_cfg), encoding="utf-8")
    mod.install_targets(REPO_ROOT, fake_home, ["claude-desktop"], dry_run=False)
    fixed_cmd = json.loads(claude_cfg.read_text(encoding="utf-8"))["mcpServers"][
        "zotero-gemini-notebook"
    ]["command"]
    assert Path(fixed_cmd).name.lower() in {"uv", "uv.exe"}


def test_installer_preserves_old_backup_on_failed_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_script("install_plugin", "scripts/install_plugin.py")
    dest = tmp_path / "dest" / "zotero-gemini-notebook"
    dest.mkdir(parents=True)
    (dest / "marker.txt").write_text("original", encoding="utf-8")
    (dest / ".env").write_text("KEY=KEEP", encoding="utf-8")

    # Simulate rename failing when moving staged_tree -> dest AND failing on restore
    call_count = 0

    def failing_rename(src: Path, dst: Path) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # First rename moves old dest -> old_backup normally
            src.rename(dst)
            return
        raise PermissionError("simulated Windows lock")

    monkeypatch.setattr(mod, "_rename_with_retry", failing_rename)
    with pytest.raises(PermissionError):
        mod._copy_plugin(REPO_ROOT, dest, dry_run=False)

    # old_backup MUST still exist in dest.parent instead of being deleted by finally
    backups = list(dest.parent.glob(".zotero-gemini-notebook.old-*"))
    assert len(backups) == 1
    assert (backups[0] / "marker.txt").read_text(encoding="utf-8") == "original"
    assert (backups[0] / ".env").read_text(encoding="utf-8") == "KEY=KEEP"


def test_installer_copies_skills_exports_zips_and_runs_host_clis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_script("install_plugin", "scripts/install_plugin.py")
    fake_home = tmp_path / "home"
    # Pre-populate an unrelated skill to ensure installer never removes it
    keep_claude = fake_home / ".claude" / "skills" / "my-other-skill"
    keep_claude.mkdir(parents=True)
    (keep_claude / "SKILL.md").write_text("# Keep me\n", encoding="utf-8")
    keep_agents = fake_home / ".agents" / "skills" / "my-other-skill"
    keep_agents.mkdir(parents=True)
    (keep_agents / "SKILL.md").write_text("# Keep me\n", encoding="utf-8")

    # 1. Default run_host_clis=None must NOT invoke CLIs for non-real fake_home
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if len(cmd) >= 3 and cmd[1:3] == ["mcp", "get"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not found")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(mod.shutil, "which", lambda name: f"/bin/{name}")
    mod.install_targets(
        REPO_ROOT,
        fake_home,
        ["codex", "claude-code", "claude-desktop"],
        dry_run=False,
        _cli_runner=fake_runner,
    )
    assert calls == []
    assert (keep_claude / "SKILL.md").is_file()
    assert (keep_agents / "SKILL.md").is_file()
    for skill in ("zotero-notebook-setup", "zotero-notebook-sync"):
        assert (fake_home / ".claude" / "skills" / skill / "SKILL.md").is_file()
        assert (fake_home / ".agents" / "skills" / skill / "SKILL.md").is_file()

    # 2. Verify exported skill zip structure in an isolated temp dir
    zip_out = tmp_path / "skill_zips"
    zips = mod._export_skill_zips(REPO_ROOT, zip_out, dry_run=False)
    assert {z.name for z in zips} == {
        "zotero-notebook-setup.zip",
        "zotero-notebook-sync.zip",
    }
    for zp in zips:
        with zipfile.ZipFile(zp, "r") as zf:
            skill_name = zp.stem
            assert f"{skill_name}/SKILL.md" in zf.namelist()

    # 3. With run_host_clis=True, Codex activates plugin + registers MCP fallback; Claude Code installs plugin
    mod.install_targets(
        REPO_ROOT,
        fake_home,
        ["codex", "claude-code"],
        dry_run=False,
        run_host_clis=True,
        _cli_runner=fake_runner,
    )
    assert any(
        c[:4] == ["/bin/codex", "plugin", "add", "zotero-gemini-notebook@local-plugins"]
        for c in calls
    )
    assert any(c[:4] == ["/bin/codex", "mcp", "add", "zotero-gemini-notebook"] for c in calls)
    assert any(c[:4] == ["/bin/claude", "plugin", "marketplace", "add"] for c in calls)
    assert any(
        c[:4]
        == ["/bin/claude", "plugin", "install", "zotero-gemini-notebook@zotero-notebook-plugins"]
        for c in calls
    )


def test_doctor_discovery_and_no_secret_leak(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    default_storage = fake_home / "Zotero" / "storage"
    default_storage.mkdir(parents=True)

    custom_data = tmp_path / "custom_data"
    (custom_data / "storage").mkdir(parents=True)
    linked_dir = tmp_path / "linked_pdfs"
    linked_dir.mkdir(parents=True)

    profile_dir = fake_home / ".zotero" / "zotero" / "abcd1234.default"
    profile_dir.mkdir(parents=True)
    (profile_dir / "prefs.js").write_text(
        f'user_pref("extensions.zotero.dataDir", "{custom_data.as_posix()}");\n'
        f'user_pref("extensions.zotero.baseAttachmentPath", "{linked_dir.as_posix()}");\n',
        encoding="utf-8",
    )

    discovered = discover_zotero_roots(home=fake_home)
    assert set(discovered) == {
        default_storage.resolve(),
        (custom_data / "storage").resolve(),
        linked_dir.resolve(),
    }

    secret_path = tmp_path / "client_secret.json"
    token_path = tmp_path / "token.json"
    secret_path.write_text('{"client_secret": "SUPER_SECRET_VALUE"}', encoding="utf-8")
    token_path.write_text('{"refresh_token": "SUPER_TOKEN_VALUE"}', encoding="utf-8")

    settings = Settings(
        _env_file=None,
        token_path=token_path,
        client_secret_path=secret_path,
        gcp_project_id="my-proj",
        ledger_db_path=tmp_path / "ledger.db",
    )
    report = run_doctor(settings, home=fake_home)
    rendered = json.dumps(report)
    assert "SUPER_SECRET_VALUE" not in rendered
    assert "SUPER_TOKEN_VALUE" not in rendered
    assert report["token_exists"] is True
    assert report["client_secret_exists"] is True
    assert report["ready_for_smoke_test"] is True

    # Hermetic subprocess run: isolated HOME/USERPROFILE/APPDATA and stripped ZOTERO_NB_*
    sub_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("ZOTERO_NB_")
        and k not in {"GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT"}
    }
    sub_env["HOME"] = str(tmp_path / "empty_home")
    sub_env["USERPROFILE"] = str(tmp_path / "empty_home")
    sub_env["APPDATA"] = str(tmp_path / "empty_appdata")
    (tmp_path / "empty_home").mkdir()
    (tmp_path / "empty_appdata").mkdir()
    proc = subprocess.run(
        [sys.executable, "-m", "zotero_nb_mcp.server", "--doctor", "--json"],
        cwd=tmp_path,
        env=sub_env,
        capture_output=True,
        text=True,
        check=True,
    )
    cli_report = json.loads(proc.stdout)
    assert "discovered_zotero_roots" in cli_report
    assert "ready_for_smoke_test" in cli_report
    assert "adc_exists" in cli_report
    assert "discovery_warnings" in cli_report


def test_doctor_skips_broad_root_and_detects_adc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    profile_dir = fake_home / ".zotero" / "zotero" / "prof.default"
    profile_dir.mkdir(parents=True)
    (profile_dir / "prefs.js").write_text(
        f'user_pref("extensions.zotero.baseAttachmentPath", "{fake_home.as_posix()}");\n',
        encoding="utf-8",
    )
    adc = fake_home / ".config" / "gcloud" / "application_default_credentials.json"
    adc.parent.mkdir(parents=True)
    adc.write_text('{"type": "authorized_user"}', encoding="utf-8")

    discovered, warnings = discover_zotero_roots(home=fake_home, include_warnings=True)
    assert fake_home.resolve() not in discovered
    assert any("user home directory" in w for w in warnings)

    settings = Settings(
        _env_file=None,
        token_path=tmp_path / "missing_token.json",
        ledger_db_path=tmp_path / "ledger.db",
    )
    report = run_doctor(settings, home=fake_home)
    assert report["token_exists"] is False
    assert report["adc_exists"] is (sys.platform != "win32")
    assert report["ready_for_smoke_test"] is (sys.platform != "win32")

    # Missing GOOGLE_APPLICATION_CREDENTIALS must NOT fall back to default ADC path
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "does_not_exist.json"))
    from zotero_nb_mcp.doctor import _detect_adc

    assert _detect_adc(fake_home, tmp_path / "roaming", allow_env=True) is None


def test_mcpb_manifest_default_allowed_roots_empty() -> None:
    manifest = _load_json("manifest.json")
    ar = manifest["user_config"]["allowed_roots"]
    assert ar["type"] == "string"
    assert ar["default"] == ""


def test_settings_env_file_and_ignore_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / "user.env"
    root_dir = tmp_path / "zotero_storage"
    root_dir.mkdir()
    env_file.write_text(
        f"ZOTERO_NB_ALLOWED_ROOTS={root_dir}\nZOTERO_NB_GCP_PROJECT=from-env-file\n",
        encoding="utf-8",
    )

    # Empty injected env vars must NOT clobber values from env_file
    monkeypatch.setenv("ZOTERO_NB_ALLOWED_ROOTS", "")
    monkeypatch.setenv("ZOTERO_NB_GCP_PROJECT", "")
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    s1 = Settings(_env_file=env_file)
    assert s1.allowed_roots == (root_dir.resolve(),)
    assert s1.gcp_project_id == "from-env-file"

    # Non-empty process env overrides env_file
    monkeypatch.setenv("ZOTERO_NB_GCP_PROJECT", "from-process-env")
    s2 = Settings(_env_file=env_file)
    assert s2.gcp_project_id == "from-process-env"

    # Symlinked root loaded from _env_file (not os.environ) must be preserved in lexical_allowed_roots()
    monkeypatch.delenv("ZOTERO_NB_ALLOWED_ROOTS", raising=False)
    real_root = tmp_path / "real_zotero"
    real_root.mkdir()
    link_root = tmp_path / "link_zotero"
    link_root.symlink_to(real_root, target_is_directory=True)
    link_env = tmp_path / "link.env"
    link_env.write_text(f"ZOTERO_NB_ALLOWED_ROOTS={link_root}\n", encoding="utf-8")
    s_link = Settings(_env_file=link_env)
    lex_roots = s_link.lexical_allowed_roots()
    assert link_root in lex_roots
    assert real_root.resolve() in s_link.allowed_roots
    pdf = real_root / "test.pdf"
    pdf.write_bytes(b"%PDF-1.4\nhello")
    from zotero_nb_mcp.validation import resolve_local_file

    resolved, _, _ = resolve_local_file(
        str(link_root / "test.pdf"),
        s_link.allowed_roots,
        lexical_roots=lex_roots,
    )
    assert resolved == pdf.resolve()


def test_version_parity_across_all_manifests() -> None:
    mod = _load_script("check_versions", "scripts/check_versions.py")
    ok, message, versions = mod.check_versions(REPO_ROOT)
    assert ok is True, message
    assert len(versions) == 7
    version = next(iter(set(versions.values())))

    ok_tag, tag_msg, _ = mod.check_versions(REPO_ROOT, tag=f"v{version}")
    assert ok_tag is True, tag_msg

    bad_tag, bad_msg, _ = mod.check_versions(REPO_ROOT, tag="v9.9.9")
    assert bad_tag is False
    assert "mismatch" in bad_msg.lower()


def _load_set_version():
    # As a script, set_version finds check_versions beside it; loaded by path, it needs it first.
    check = _load_script("check_versions", "scripts/check_versions.py")
    return check, _load_script("set_version", "scripts/set_version.py")


def _copy_version_files(dest: Path) -> Path:
    mod = _load_script("check_versions", "scripts/check_versions.py")
    for rel in ("pyproject.toml", *mod.JSON_MANIFESTS):
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((REPO_ROOT / rel).read_bytes())
    return dest


@pytest.mark.parametrize(
    ("version", "python_version"), [("9.8.7", "9.8.7"), ("9.8.7-rc1", "9.8.7rc1")]
)
def test_set_version_updates_every_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str, python_version: str
) -> None:
    root = _copy_version_files(tmp_path)
    check, mod = _load_set_version()
    before = {rel: (root / rel).read_bytes() for rel in check.JSON_MANIFESTS}
    old = json.loads(before["plugin.json"])["version"]

    def fake_uv(repo_root: Path, new: str) -> None:
        # uv stores the PEP 440 spelling (0.3.0rc1), unlike the manifests and tag (0.3.0-rc1).
        path = repo_root / "pyproject.toml"
        text = path.read_text(encoding="utf-8")
        path.write_text(
            re.sub(r'(?m)^version = ".*"$', f'version = "{python_version}"', text, count=1),
            encoding="utf-8",
        )

    monkeypatch.setattr(mod, "_run_uv_version", fake_uv)
    mod.set_version(root, version)

    ok, message, _ = check.check_versions(root, tag=f"v{version}")
    assert ok is True, message
    if python_version != version:
        # release.yml marks a pre-release by the hyphen in its tag, so v9.8.7rc1 must not pass.
        ok, message, _ = check.check_versions(root, tag=f"v{python_version}")
        assert ok is False
        assert "mismatch against tag" in message
    for rel, original in before.items():
        expected = original.replace(
            f'"version": "{old}"'.encode(), f'"version": "{version}"'.encode()
        )
        assert (root / rel).read_bytes() == expected, f"{rel}: only the version may change"


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "nonsense",
        "1.2",
        "v1.2.3",
        "1.2.3rc1",
        "1.2.3-rc",
        "1.2.3+x",
        # uv drops leading zeros, so the manifests would end up different from pyproject.toml.
        "01.2.3",
        "1.02.3",
        "1.2.03",
        "1.2.3-rc01",
        "1.2.\u0663",
    ],
)
def test_set_version_rejects_invalid_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    root = _copy_version_files(tmp_path)
    _, mod = _load_set_version()
    monkeypatch.setattr(mod, "_run_uv_version", lambda *_: pytest.fail("uv must not run"))
    with pytest.raises(ValueError, match="Invalid version"):
        mod.set_version(root, bad)


def test_set_version_leaves_manifests_alone_when_uv_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _copy_version_files(tmp_path)
    check, mod = _load_set_version()
    before = {rel: (root / rel).read_bytes() for rel in check.JSON_MANIFESTS}

    def failing_uv(repo_root: Path, new: str) -> None:
        raise subprocess.CalledProcessError(2, ["uv", "version"])

    monkeypatch.setattr(mod, "_run_uv_version", failing_uv)
    with pytest.raises(subprocess.CalledProcessError):
        mod.set_version(root, "9.8.7")
    assert {rel: (root / rel).read_bytes() for rel in before} == before


@pytest.mark.parametrize("content", ["[]", "null", '[{\n  "version": "0.2.0"\n}]'])
def test_set_version_rejects_manifest_that_is_not_an_object(tmp_path: Path, content: str) -> None:
    _, mod = _load_set_version()
    path = tmp_path / "plugin.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match="top-level 'version'"):
        mod._with_version(path, "9.8.7")


def _run_set_version(root: Path, version: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "set_version.py"),
            version,
            "--repo-root",
            str(root),
        ],
        env={**os.environ, "UV_OFFLINE": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


@pytest.mark.parametrize(
    ("version", "python_version"), [("9.8.7", "9.8.7"), ("9.8.7-rc1", "9.8.7rc1")]
)
def test_set_version_cli_runs_uv(tmp_path: Path, version: str, python_version: str) -> None:
    root = _copy_version_files(tmp_path)
    # A project without dependencies lets the real uv write a lockfile without the network.
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )

    proc = _run_set_version(root, version)

    assert proc.returncode == 0, proc.stderr
    assert f"Version parity OK: {version} (matches tag v{version})" in proc.stdout
    for name in ("pyproject.toml", "uv.lock"):
        assert f'version = "{python_version}"' in (root / name).read_text(encoding="utf-8")


def test_set_version_cli_reports_invalid_version(tmp_path: Path) -> None:
    root = _copy_version_files(tmp_path)
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}

    proc = _run_set_version(root, "1.2.3-rc01")

    assert proc.returncode == 1
    assert proc.stderr.startswith("ERROR: Invalid version '1.2.3-rc01'")
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before


def test_package_version_comes_from_installed_metadata() -> None:
    assert zotero_nb_mcp.__version__ == importlib.metadata.version("zotero-gemini-notebook-mcp")
    source = (REPO_ROOT / "src" / "zotero_nb_mcp" / "__init__.py").read_text(encoding="utf-8")
    assert not re.search(r"\d+\.\d+\.\d+", source)
    assert not hasattr(zotero_nb_mcp, "version")
    assert not hasattr(zotero_nb_mcp, "PackageNotFoundError")


def test_export_skill_zips_cli_mode(tmp_path: Path) -> None:
    out_dir = tmp_path / "exported_zips"
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "install_plugin.py"),
            "--export-skill-zips",
            str(out_dir),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0
    for skill in ("zotero-notebook-setup", "zotero-notebook-sync"):
        zp = out_dir / f"{skill}.zip"
        assert zp.is_file()
        with zipfile.ZipFile(zp, "r") as zf:
            assert f"{skill}/SKILL.md" in zf.namelist()


def test_github_workflows_valid() -> None:
    ci = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    # YAML 1.1 parses bare `on:` as boolean True
    ci_on = ci.get("on") or ci.get(True)
    assert "push" in ci_on and "pull_request" in ci_on
    assert ci["permissions"] == {"contents": "read"}
    assert {"quality", "test", "build-verify"} == set(ci["jobs"].keys())
    matrix = ci["jobs"]["test"]["strategy"]["matrix"]
    assert set(matrix["os"]) == {"ubuntu-latest", "windows-latest"}
    assert set(matrix["python-version"]) == {"3.11", "3.12"}

    rel = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    )
    rel_on = rel.get("on") or rel.get(True)
    assert "v*.*.*" in rel_on["push"]["tags"]
    assert rel["permissions"] == {"contents": "read"}
    assert {"verify", "build", "publish"} == set(rel["jobs"].keys())
    publish_job = rel["jobs"]["publish"]
    assert publish_job["permissions"] == {"contents": "write"}
    assert "inputs.dry_run" in publish_job["if"]
    publish_dump = json.dumps(publish_job)
    assert "gh release create" in publish_dump
    assert "GH_REPO" in publish_dump and "--repo" in publish_dump

    dep = yaml.safe_load((REPO_ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    assert dep["version"] == 2
    ecosystems = {u["package-ecosystem"] for u in dep["updates"]}
    assert ecosystems == {"github-actions", "uv"}


def test_installer_env_quoting_bom_cli_and_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_script("install_plugin", "scripts/install_plugin.py")

    # Finding 16: path containing ` #` round-trips cleanly through Settings
    fake_home = tmp_path / "home"
    hash_dir = fake_home / "My #1 papers" / "storage"
    hash_dir.mkdir(parents=True)
    mod.install_targets(
        REPO_ROOT,
        fake_home,
        ["env"],
        allowed_roots=str(hash_dir),
        dry_run=False,
    )
    env_file = fake_home / ".config" / "zotero-nb-mcp" / ".env"
    loaded = Settings(_env_file=env_file)
    assert loaded.allowed_roots == (hash_dir.resolve(),)

    # Finding 22: UTF-8 BOM .env does not duplicate ZOTERO_NB_ALLOWED_ROOTS
    custom_dir = fake_home / "custom_papers"
    custom_dir.mkdir()
    default_storage = fake_home / "Zotero" / "storage"
    default_storage.mkdir(parents=True)
    env_file.write_bytes(f"\ufeffZOTERO_NB_ALLOWED_ROOTS={custom_dir}\n".encode())
    mod.install_targets(REPO_ROOT, fake_home, ["env"], dry_run=False)
    env_lines = [
        line
        for line in env_file.read_text(encoding="utf-8-sig").splitlines()
        if "ZOTERO_NB_ALLOWED_ROOTS" in line
    ]
    assert len(env_lines) == 1
    assert Settings(_env_file=env_file).allowed_roots == (custom_dir.resolve(),)

    # Finding 20: --allowed-roots / --gcp-project with non-env target (cursor) writes .env
    cursor_home = tmp_path / "cursor_home"
    cursor_home.mkdir()
    mod.install_targets(
        REPO_ROOT,
        cursor_home,
        ["cursor"],
        allowed_roots=str(custom_dir),
        gcp_project="my-cursor-proj",
        dry_run=False,
    )
    cursor_env = cursor_home / ".config" / "zotero-nb-mcp" / ".env"
    assert cursor_env.is_file()
    cs = Settings(_env_file=cursor_env)
    assert cs.allowed_roots == (custom_dir.resolve(),)
    assert cs.gcp_project_id == "my-cursor-proj"

    # Finding 19: stale Codex registration with wrong --project is replaced
    codex_home = tmp_path / "codex_home"
    plugin_dest = codex_home / ".codex" / "plugins" / "zotero-gemini-notebook"
    cache_dest = codex_home / ".codex" / "plugins" / "cache" / "local-plugins" / "zotero"
    calls: list[list[str]] = []

    def make_runner(get_stdout: str):
        def _runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if len(cmd) >= 3 and cmd[1:3] == ["mcp", "get"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=get_stdout, stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        return _runner

    assert (
        mod._codex_mcp_registered(
            "codex",
            plugin_dest,
            codex_home,
            make_runner('command: uv\nargs: run --project "/old/deleted/checkout" zotero-nb-mcp\n'),
        )
        is False
    )
    assert (
        mod._codex_mcp_registered(
            "codex",
            plugin_dest,
            codex_home,
            make_runner(f'["--project", "{plugin_dest.as_posix()}", "zotero-nb-mcp"]'),
        )
        is True
    )
    assert (
        mod._codex_mcp_registered(
            "codex",
            plugin_dest,
            codex_home,
            make_runner(f"command: uv --project {cache_dest} zotero-nb-mcp"),
        )
        is True
    )
    monkeypatch.setattr(mod.shutil, "which", lambda name: f"/bin/{name}")
    mod.install_targets(
        REPO_ROOT,
        codex_home,
        ["codex"],
        dry_run=False,
        run_host_clis=True,
        _cli_runner=make_runner("command: uv run --project /old/deleted/checkout zotero-nb-mcp"),
    )
    assert any(c[:4] == ["/bin/codex", "mcp", "remove", "zotero-gemini-notebook"] for c in calls)
    assert any(c[:4] == ["/bin/codex", "mcp", "add", "zotero-gemini-notebook"] for c in calls)

    # Finding 21: _default_cli_runner decodes UTF-8 non-cp1252 output without returning None
    utf8_res = mod._default_cli_runner(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write('already installed \\u276f\\n'.encode('utf-8'))",
        ]
    )
    assert utf8_res.stdout is not None
    assert "already installed" in utf8_res.stdout

    # Finding 18: --doctor and installer handle non-cp1252 unicode paths when piped
    uni_home = tmp_path / "文献_home"
    uni_storage = uni_home / "Zotero" / "storage"
    uni_storage.mkdir(parents=True)
    sub_env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
    inst_proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "install_plugin.py"),
            "--home",
            str(uni_home),
            "--target",
            "env",
        ],
        env=sub_env,
        capture_output=True,
        check=True,
    )
    assert inst_proc.returncode == 0
    assert (uni_home / ".config" / "zotero-nb-mcp" / ".env").is_file()

    doc_env = {
        **sub_env,
        "ZOTERO_NB_ALLOWED_ROOTS": str(uni_storage),
    }
    doc_proc = subprocess.run(
        [sys.executable, "-m", "zotero_nb_mcp.server", "--doctor"],
        env=doc_env,
        capture_output=True,
        check=True,
    )
    assert doc_proc.returncode == 0
    assert b"zotero-gemini-notebook-mcp doctor" in doc_proc.stdout
