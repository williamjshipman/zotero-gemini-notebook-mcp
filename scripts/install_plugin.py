#!/usr/bin/env python3
"""Cross-platform installer for zotero-gemini-notebook across AI coding agents.

Pure Python standard library — safe to run before or after `uv sync`.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

PLUGIN_NAME = "zotero-gemini-notebook"
MARKETPLACE_NAME = "zotero-notebook-plugins"
TARGETS = (
    "all",
    "antigravity",
    "claude-code",
    "claude-desktop",
    "codex",
    "cursor",
    "gemini-cli",
    "env",
)

EXCLUDED_DIR_NAMES = {
    ".git",
    ".venv",
    "dist",
    "build",
    "tests",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".vscode",
    ".idea",
}
EXCLUDED_FILE_PATTERNS = (
    "*.pyc",
    "*.pyo",
    "*.pyd",
    ".env",
    ".env.*",
    "client_secret*.json",
    "token.json",
    "*.db",
    "*.db-shm",
    "*.db-wal",
    ".DS_Store",
)

_PREF_RE = re.compile(
    r'user_pref\(\s*"(extensions\.zotero\.(?:dataDir|baseAttachmentPath))"\s*,\s*"((?:\\.|[^"\\])*)"\s*\)\s*;'
)


def _discover_zotero_roots(home: Path) -> list[Path]:
    roaming = (
        Path(os.environ["APPDATA"])
        if home == Path.home() and os.environ.get("APPDATA")
        else home / "AppData" / "Roaming"
    )
    candidates: list[Path] = [home / "Zotero" / "storage"]
    for profiles_dir in (
        home / ".zotero" / "zotero",
        home / "Library" / "Application Support" / "Zotero" / "Profiles",
        roaming / "Zotero" / "Zotero" / "Profiles",
    ):
        if not profiles_dir.is_dir():
            continue
        for prefs_file in sorted(profiles_dir.glob("*/prefs.js")):
            try:
                text = prefs_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for key, raw_val in _PREF_RE.findall(text):
                try:
                    parsed = json.loads(f'"{raw_val}"').strip()
                except json.JSONDecodeError:
                    parsed = raw_val.replace("\\\\", "\\").replace('\\"', '"').strip()
                if not parsed:
                    continue
                target = Path(parsed).expanduser()
                candidates.append((target / "storage") if key.endswith(".dataDir") else target)

    seen: set[Path] = set()
    found: list[Path] = []
    for candidate in candidates:
        try:
            resolved = candidate.expanduser().resolve()
        except OSError:
            continue
        if resolved.is_dir() and resolved not in seen:
            seen.add(resolved)
            found.append(resolved)
    return found


def _ignore_for_copy(directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        full = Path(directory) / name
        if full.is_dir():
            if name in EXCLUDED_DIR_NAMES or name.endswith(".egg-info"):
                ignored.add(name)
            continue
        if name == ".env.example":
            continue
        if any(fnmatch.fnmatch(name, pat) for pat in EXCLUDED_FILE_PATTERNS):
            ignored.add(name)
    return ignored


def _backup_file(path: Path, dry_run: bool) -> Path | None:
    if not path.is_file():
        return None
    backup = path.with_name(path.name + ".bak")
    if dry_run:
        print(f"[dry-run] Would back up {path} -> {backup}")
        return backup
    shutil.copy2(path, backup)
    print(f"Backed up {path} -> {backup}")
    return backup


def _write_json(path: Path, payload: dict[str, Any], dry_run: bool) -> None:
    encoded = json.dumps(payload, indent=2) + "\n"
    # Verify round-trip JSON syntax before writing
    json.loads(encoded)
    if dry_run:
        print(f"[dry-run] Would write JSON config: {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(encoded, encoding="utf-8")
    # Re-verify written file
    json.loads(path.read_text(encoding="utf-8"))
    print(f"Updated {path}")


def _copy_plugin(repo_root: Path, dest: Path, dry_run: bool) -> None:
    if dry_run:
        print(f"[dry-run] Would copy plugin package {repo_root} -> {dest}")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(repo_root, dest, ignore=_ignore_for_copy)
    print(f"Installed plugin package to {dest}")


def _claude_desktop_config_path(home: Path) -> Path:
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if sys.platform == "win32":
        appdata = (
            Path(os.environ["APPDATA"])
            if home == Path.home() and os.environ.get("APPDATA")
            else home / "AppData" / "Roaming"
        )
        return appdata / "Claude" / "claude_desktop_config.json"
    return home / ".config" / "Claude" / "claude_desktop_config.json"


def _update_env_file(
    home: Path,
    *,
    allowed_roots: str | None,
    gcp_project: str | None,
    dry_run: bool,
) -> None:
    env_path = home / ".config" / "zotero-nb-mcp" / ".env"
    existing_lines: list[str] = []
    if env_path.is_file():
        existing_lines = env_path.read_text(encoding="utf-8").splitlines()

    updates: dict[str, str] = {}
    if allowed_roots:
        updates["ZOTERO_NB_ALLOWED_ROOTS"] = allowed_roots
    else:
        discovered = _discover_zotero_roots(home)
        if discovered and not any(line.startswith("ZOTERO_NB_ALLOWED_ROOTS=") for line in existing_lines):
            updates["ZOTERO_NB_ALLOWED_ROOTS"] = os.pathsep.join(str(p) for p in discovered)

    if gcp_project:
        updates["ZOTERO_NB_GCP_PROJECT"] = gcp_project

    if not env_path.is_file():
        updates.setdefault("ZOTERO_NB_TOKEN_PATH", "~/.config/zotero-nb-mcp/token.json")

    if not updates and env_path.is_file():
        print(f"No changes needed for {env_path}")
        return

    _backup_file(env_path, dry_run)
    new_lines: list[str] = []
    handled: set[str] = set()
    for line in existing_lines:
        stripped = line.strip()
        replaced = False
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in updates:
                new_lines.append(f"{key}={updates[key]}")
                handled.add(key)
                replaced = True
        if not replaced:
            new_lines.append(line)

    for key, val in updates.items():
        if key not in handled:
            new_lines.append(f"{key}={val}")

    content = "\n".join(new_lines) + "\n"
    if dry_run:
        print(f"[dry-run] Would write env file: {env_path} (keys: {', '.join(updates)})")
        return

    env_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(env_path.parent, 0o700)
    except OSError:
        pass
    env_path.write_text(content, encoding="utf-8")
    try:
        os.chmod(env_path, 0o600)
    except OSError:
        pass
    print(f"Updated {env_path} (keys: {', '.join(updates)})")


def _install_codex(repo_root: Path, home: Path, dry_run: bool) -> None:
    plugin_dest = home / ".codex" / "plugins" / PLUGIN_NAME
    _copy_plugin(repo_root, plugin_dest, dry_run)

    marketplace_path = home / ".agents" / "plugins" / "marketplace.json"
    if marketplace_path.is_file():
        data = json.loads(marketplace_path.read_text(encoding="utf-8"))
    else:
        data = {
            "name": "local-plugins",
            "interface": {"displayName": "Local Plugins"},
            "plugins": [],
        }

    plugins = data.setdefault("plugins", [])
    entry = {
        "name": PLUGIN_NAME,
        "source": {"source": "local", "path": f"./.codex/plugins/{PLUGIN_NAME}"},
        "policy": {"installation": "AVAILABLE", "authentication": "ON_USE"},
        "category": "Research",
    }
    replaced = False
    for idx, existing in enumerate(plugins):
        if isinstance(existing, dict) and existing.get("name") == PLUGIN_NAME:
            plugins[idx] = entry
            replaced = True
            break
    if not replaced:
        plugins.append(entry)

    _backup_file(marketplace_path, dry_run)
    _write_json(marketplace_path, data, dry_run)


def _install_claude_desktop(
    repo_root: Path,
    home: Path,
    *,
    allowed_roots: str | None,
    gcp_project: str | None,
    dry_run: bool,
) -> None:
    cfg_path = _claude_desktop_config_path(home)
    if cfg_path.is_file():
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    else:
        data = {}

    servers = data.setdefault("mcpServers", {})
    server_entry: dict[str, Any] = {
        "command": "uv",
        "args": [
            "run",
            "--quiet",
            "--frozen",
            "--no-dev",
            "--project",
            str(repo_root),
            "zotero-nb-mcp",
        ],
    }
    env: dict[str, str] = {}
    if allowed_roots:
        env["ZOTERO_NB_ALLOWED_ROOTS"] = allowed_roots
    if gcp_project:
        env["ZOTERO_NB_GCP_PROJECT"] = gcp_project
    if env:
        server_entry["env"] = env
    servers[PLUGIN_NAME] = server_entry

    _backup_file(cfg_path, dry_run)
    _write_json(cfg_path, data, dry_run)
    print(
        "Tip: For one-click Claude Desktop installation, run "
        "`python scripts/build_mcpb.py` and open the generated .mcpb archive."
    )


def install_targets(
    repo_root: Path,
    home: Path,
    targets: list[str],
    *,
    allowed_roots: str | None = None,
    gcp_project: str | None = None,
    dry_run: bool = False,
) -> None:
    repo_root = repo_root.resolve()
    home = home.expanduser().resolve()
    selected = (
        ["env", "antigravity", "claude-code", "claude-desktop", "codex", "cursor", "gemini-cli"]
        if "all" in targets
        else list(dict.fromkeys(targets))
    )

    for target in selected:
        if target == "env":
            _update_env_file(
                home,
                allowed_roots=allowed_roots,
                gcp_project=gcp_project,
                dry_run=dry_run,
            )
        elif target == "antigravity":
            _copy_plugin(repo_root, home / ".gemini" / "config" / "plugins" / PLUGIN_NAME, dry_run)
        elif target == "cursor":
            _copy_plugin(repo_root, home / ".cursor" / "plugins" / "local" / PLUGIN_NAME, dry_run)
        elif target == "codex":
            _install_codex(repo_root, home, dry_run)
        elif target == "claude-desktop":
            _install_claude_desktop(
                repo_root,
                home,
                allowed_roots=allowed_roots,
                gcp_project=gcp_project,
                dry_run=dry_run,
            )
        elif target == "claude-code":
            print(
                "Claude Code: register via CLI (avoids touching internal plugin cache):\n"
                f'  claude plugin marketplace add "{repo_root}"\n'
                f"  claude plugin install {PLUGIN_NAME}@{MARKETPLACE_NAME}"
            )
        elif target == "gemini-cli":
            _copy_plugin(repo_root, home / ".gemini" / "extensions" / PLUGIN_NAME, dry_run)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Install zotero-gemini-notebook plugin across AI agents."
    )
    parser.add_argument(
        "--target",
        action="append",
        choices=TARGETS,
        help="Target agent to install for (repeatable; defaults to all).",
    )
    parser.add_argument(
        "--home",
        type=Path,
        default=Path.home(),
        help="Override user home directory.",
    )
    parser.add_argument(
        "--allowed-roots",
        default=None,
        help="Explicit ZOTERO_NB_ALLOWED_ROOTS value to record.",
    )
    parser.add_argument(
        "--gcp-project",
        default=None,
        help="Explicit ZOTERO_NB_GCP_PROJECT value to record.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned actions without writing files.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root directory.",
    )
    args = parser.parse_args()

    install_targets(
        args.repo_root,
        args.home,
        args.target or ["all"],
        allowed_roots=args.allowed_roots,
        gcp_project=args.gcp_project,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
