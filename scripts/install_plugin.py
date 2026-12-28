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
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PLUGIN_NAME = "zotero-gemini-notebook"
MARKETPLACE_NAME = "zotero-notebook-plugins"
CODEX_MARKETPLACE_NAME = "local-plugins"
SKILL_NAMES = ("zotero-notebook-setup", "zotero-notebook-sync")
FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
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


def _roaming_appdata(home: Path, *, use_env_appdata: bool) -> Path:
    if use_env_appdata and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"])
    return home / "AppData" / "Roaming"


def _is_overly_broad_root(candidate: Path, base_home: Path) -> str | None:
    try:
        resolved = candidate.resolve()
        resolved_home = base_home.resolve()
    except OSError:
        return None
    if resolved == Path(resolved.anchor):
        return "filesystem/drive root"
    if resolved == resolved_home:
        return "user home directory"
    if resolved_home.is_relative_to(resolved):
        return "parent of user home directory"
    config_dir = (base_home / ".config").resolve()
    if config_dir.is_relative_to(resolved):
        return "contains user config directory"
    return None


def _discover_zotero_roots(home: Path, *, use_env_appdata: bool = False) -> list[Path]:
    roaming = _roaming_appdata(home, use_env_appdata=use_env_appdata)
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
            expanded = candidate.expanduser()
            resolved = expanded.resolve()
        except (OSError, RuntimeError):
            continue
        if not resolved.is_dir() or resolved in seen:
            continue
        broad_reason = _is_overly_broad_root(resolved, home)
        if broad_reason:
            print(
                f"Warning: Skipping overly broad discovered Zotero root ({broad_reason}): {resolved}",
                file=sys.stderr,
            )
            seen.add(resolved)
            continue
        seen.add(resolved)
        found.append(Path(os.path.normpath(str(expanded))))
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
    primary = path.with_name(path.name + ".bak")
    if primary.exists():
        ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(f"{path.name}.{ts}.bak")
    else:
        backup = primary
    if dry_run:
        print(f"[dry-run] Would back up {path} -> {backup}")
        return backup
    shutil.copy2(path, backup)
    print(f"Backed up {path} -> {backup}")
    return backup


def _configure_utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _read_json_object(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Malformed JSON in existing config {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(
            f"Expected JSON object in existing config {path}, got {type(data).__name__}."
        )
    return data


def _write_json(path: Path, payload: dict[str, Any], dry_run: bool) -> None:
    encoded = json.dumps(payload, indent=2) + "\n"
    json.loads(encoded)
    if dry_run:
        print(f"[dry-run] Would write JSON config: {path}")
        return
    # Follow symlinks (e.g., dotfile-managed configs) and preserve existing file mode.
    target = path.resolve(strict=False) if path.is_symlink() else path
    orig_mode: int | None = None
    if target.exists():
        try:
            orig_mode = target.stat().st_mode & 0o777
        except OSError:
            orig_mode = None
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
            fh.flush()
        if orig_mode is not None:
            try:
                os.chmod(tmp_path, orig_mode)
            except OSError:
                pass
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    json.loads(target.read_text(encoding="utf-8"))
    print(f"Updated {path}")


def _rename_with_retry(src: Path, dst: Path) -> None:
    """Retry transient Windows WinError 5 / 32 locks (Defender/indexer/Dropbox)."""
    delays = (0.05, 0.15, 0.3, 0.6)
    for attempt in range(len(delays) + 1):
        try:
            src.rename(dst)
            return
        except PermissionError:
            if attempt >= len(delays):
                raise
            time.sleep(delays[attempt])


def _copy_plugin(repo_root: Path, dest: Path, dry_run: bool) -> None:
    src_resolved = repo_root.resolve()
    dest_resolved = dest.resolve()

    if (
        dest_resolved == src_resolved
        or src_resolved.is_relative_to(dest_resolved)
        or dest_resolved.is_relative_to(src_resolved)
    ):
        raise RuntimeError(
            f"Refusing to overwrite {dest} because it overlaps source repository {repo_root}."
        )

    if dry_run:
        print(f"[dry-run] Would copy plugin package {repo_root} -> {dest}")
        return

    dest.parent.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex[:8]
    staged_tree = dest.parent / f".{dest.name}.stage-{token}"
    old_backup = dest.parent / f".{dest.name}.old-{token}"
    moved_old = False
    swap_succeeded = False
    try:
        shutil.copytree(repo_root, staged_tree, ignore=_ignore_for_copy)

        # Preserve any extension-local .env file (e.g., Gemini CLI extension settings).
        if dest.is_dir() and not dest.is_symlink():
            existing_env = dest / ".env"
            if existing_env.is_file():
                shutil.copy2(existing_env, staged_tree / ".env")
                try:
                    os.chmod(staged_tree / ".env", 0o600)
                except OSError:
                    pass

        if dest.is_symlink():
            dest.unlink()
        elif dest.exists():
            _rename_with_retry(dest, old_backup)
            moved_old = True

        try:
            _rename_with_retry(staged_tree, dest)
            swap_succeeded = True
        except BaseException:
            if moved_old and old_backup.exists() and not dest.exists():
                try:
                    _rename_with_retry(old_backup, dest)
                except OSError as restore_exc:
                    print(
                        f"ERROR: Rollback failed ({restore_exc}). Previous install preserved at {old_backup}",
                        file=sys.stderr,
                    )
            elif moved_old and old_backup.exists():
                print(
                    f"ERROR: Destination {dest} reappeared during swap. "
                    f"Previous install preserved at {old_backup}",
                    file=sys.stderr,
                )
            raise
    finally:
        if staged_tree.exists():
            shutil.rmtree(staged_tree, ignore_errors=True)
        # Only remove old_backup after the new tree is safely in place.
        if swap_succeeded and old_backup.exists():
            shutil.rmtree(old_backup, ignore_errors=True)

    print(f"Installed plugin package to {dest}")


def _claude_desktop_config_path(home: Path, *, use_env_appdata: bool = False) -> Path:
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if sys.platform == "win32":
        appdata = _roaming_appdata(home, use_env_appdata=use_env_appdata)
        return appdata / "Claude" / "claude_desktop_config.json"
    return home / ".config" / "Claude" / "claude_desktop_config.json"


def _parse_env_key(line: str) -> str | None:
    stripped = line.lstrip("\ufeff").strip()
    if not stripped or stripped.startswith("#"):
        return None
    if stripped.startswith("export "):
        stripped = stripped[len("export ") :].strip()
    if "=" not in stripped:
        return None
    key = stripped.split("=", 1)[0].strip()
    return key or None


def _format_env_value(val: str) -> str:
    if "\n" in val or "\r" in val:
        raise RuntimeError(f"Refusing to write multiline value into .env: {val!r}")
    if val != val.strip() or any(ch in val for ch in ("#", "'", '"', "$")):
        escaped = val.replace("\\", "\\\\").replace("'", "\\'")
        return f"'{escaped}'"
    return val


def _update_env_file(
    home: Path,
    *,
    allowed_roots: str | None,
    gcp_project: str | None,
    use_env_appdata: bool = False,
    dry_run: bool,
) -> None:
    env_path = home / ".config" / "zotero-nb-mcp" / ".env"
    existing_lines: list[str] = []
    if env_path.is_file():
        existing_lines = env_path.read_text(encoding="utf-8-sig").splitlines()

    existing_keys = {key for line in existing_lines if (key := _parse_env_key(line)) is not None}

    updates: dict[str, str] = {}
    if allowed_roots:
        updates["ZOTERO_NB_ALLOWED_ROOTS"] = allowed_roots
    else:
        discovered = _discover_zotero_roots(home, use_env_appdata=use_env_appdata)
        if discovered and "ZOTERO_NB_ALLOWED_ROOTS" not in existing_keys:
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
        key = _parse_env_key(line)
        if key is not None and key in updates:
            if key not in handled:
                new_lines.append(f"{key}={_format_env_value(updates[key])}")
                handled.add(key)
            continue
        new_lines.append(line)

    for key, val in updates.items():
        if key not in handled:
            new_lines.append(f"{key}={_format_env_value(val)}")

    content = "\n".join(new_lines) + "\n"
    if dry_run:
        print(f"[dry-run] Would write env file: {env_path}")
        for key, val in updates.items():
            print(f"[dry-run]   {key}={_format_env_value(val)}")
        return

    env_target = env_path.resolve(strict=False) if env_path.is_symlink() else env_path
    parent_existed = env_target.parent.exists()
    env_target.parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed:
        try:
            os.chmod(env_target.parent, 0o700)
        except OSError:
            pass

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{env_target.name}.", suffix=".tmp", dir=env_target.parent
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, env_target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    print(f"Updated {env_path}:")
    for key, val in updates.items():
        print(f"  {key}={_format_env_value(val)}")


CliRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]


def _default_cli_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _install_skills(repo_root: Path, skills_dest: Path, dry_run: bool) -> None:
    """Copy bundled skill folders into skills_dest without touching unrelated skills."""
    src_skills_dir = repo_root / "skills"
    if not src_skills_dir.is_dir():
        return
    for skill_name in SKILL_NAMES:
        src = src_skills_dir / skill_name
        if not src.is_dir():
            continue
        dest = skills_dest / skill_name
        _copy_plugin(src, dest, dry_run)


def _export_skill_zips(repo_root: Path, out_dir: Path, dry_run: bool) -> list[Path]:
    """Build deterministic ready-to-upload .zip archives for Claude Desktop Chat UI."""
    src_skills_dir = repo_root / "skills"
    if not src_skills_dir.is_dir():
        return []
    built: list[Path] = []
    for skill_name in SKILL_NAMES:
        skill_dir = src_skills_dir / skill_name
        if not skill_dir.is_dir():
            continue
        zip_path = out_dir / f"{skill_name}.zip"
        if dry_run:
            print(f"[dry-run] Would export skill archive {zip_path}")
            built.append(zip_path)
            continue
        out_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(
            zip_path, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
        ) as zf:
            for file_path in sorted(skill_dir.rglob("*")):
                if not file_path.is_file() or "__pycache__" in file_path.parts:
                    continue
                arcname = f"{skill_name}/{file_path.relative_to(skill_dir).as_posix()}"
                info = zipfile.ZipInfo(filename=arcname, date_time=FIXED_ZIP_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                zf.writestr(info, file_path.read_bytes())
        built.append(zip_path)
        print(f"Exported Claude Desktop skill archive: {zip_path}")
    return built


def _extract_project_arg(text: str) -> str | None:
    # JSON array form: "--project", "/path/to/plugin"
    m_json = re.search(r'"--project"\s*,\s*"((?:\\.|[^"\\])*)"', text)
    if m_json:
        try:
            return json.loads(f'"{m_json.group(1)}"').strip() or None
        except json.JSONDecodeError:
            return m_json.group(1).strip() or None
    # Quoted plain text form: --project "/path/with spaces" or '--project' '...'
    m_quoted = re.search(r"""--project(?:\s+|=)(?:"([^"]+)"|'([^']+)')""", text)
    if m_quoted:
        return (m_quoted.group(1) or m_quoted.group(2) or "").strip() or None
    # Unquoted plain text form: --project /path/with spaces zotero-nb-mcp
    m_plain = re.search(
        r"--project(?:\s+|=)(.+?)(?=\s+(?:zotero-nb-mcp|--|[A-Za-z_]+=)|\r|\n|$)",
        text,
    )
    if m_plain:
        val = m_plain.group(1).strip().rstrip(",")
        return val or None
    return None


def _norm_compare_path(path: Path) -> str:
    try:
        resolved = path.expanduser().resolve(strict=False)
    except (OSError, RuntimeError):
        resolved = path
    return os.path.normcase(os.path.normpath(str(resolved)))


def _codex_mcp_registered(
    codex_exe: str, plugin_dest: Path, home: Path, cli_runner: CliRunner
) -> bool:
    check = cli_runner([codex_exe, "mcp", "get", PLUGIN_NAME])
    if check.returncode != 0:
        return False
    combined = f"{check.stdout or ''}\n{check.stderr or ''}"
    # Ensure it does not contain an unexpanded placeholder or wrong project path.
    if "${PLUGIN_ROOT}" in combined or "${CURSOR_PLUGIN_ROOT}" in combined:
        return False
    if "zotero-nb-mcp" not in combined:
        return False
    proj_raw = _extract_project_arg(combined)
    if not proj_raw:
        return False
    proj_norm = Path(_norm_compare_path(Path(proj_raw)))
    dest_norm = Path(_norm_compare_path(plugin_dest))
    cache_norm = Path(_norm_compare_path(home / ".codex" / "plugins" / "cache"))
    return proj_norm == dest_norm or proj_norm.is_relative_to(cache_norm)


def _install_codex(
    repo_root: Path,
    home: Path,
    dry_run: bool,
    *,
    run_host_clis: bool,
    cli_runner: CliRunner,
) -> None:
    plugin_dest = home / ".codex" / "plugins" / PLUGIN_NAME
    _copy_plugin(repo_root, plugin_dest, dry_run)
    _install_skills(repo_root, home / ".agents" / "skills", dry_run)

    marketplace_path = home / ".agents" / "plugins" / "marketplace.json"
    if marketplace_path.is_file():
        data = _read_json_object(marketplace_path)
    else:
        data = {
            "name": CODEX_MARKETPLACE_NAME,
            "interface": {"displayName": "Local Plugins"},
            "plugins": [],
        }

    marketplace_name = str(data.get("name") or CODEX_MARKETPLACE_NAME)
    plugins = data.setdefault("plugins", [])
    if not isinstance(plugins, list):
        raise RuntimeError(
            f"Expected 'plugins' array in {marketplace_path}, got {type(plugins).__name__}."
        )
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

    selector = f"{PLUGIN_NAME}@{marketplace_name}"
    codex_exe = shutil.which("codex")
    if dry_run:
        print(f"[dry-run] Would run: codex plugin add {selector}")
        return
    if not run_host_clis or not codex_exe:
        print(
            f"Codex: run `codex plugin add {selector}` to activate the plugin "
            "(codex CLI not invoked)."
        )
        return

    add_res = cli_runner([codex_exe, "plugin", "add", selector])
    if add_res.returncode == 0:
        print(f"Activated Codex plugin {selector}")
    else:
        combined = f"{add_res.stdout or ''}\n{add_res.stderr or ''}".strip()
        if "already installed" in combined.lower():
            print(f"Codex plugin {selector} is already installed.")
        else:
            print(
                f"Warning: `codex plugin add {selector}` returned {add_res.returncode}: {combined}",
                file=sys.stderr,
            )

    if not _codex_mcp_registered(codex_exe, plugin_dest, home, cli_runner):
        uv_cmd = shutil.which("uv") or "uv"
        cli_runner([codex_exe, "mcp", "remove", PLUGIN_NAME])
        mcp_res = cli_runner(
            [
                codex_exe,
                "mcp",
                "add",
                PLUGIN_NAME,
                "--",
                uv_cmd,
                "run",
                "--quiet",
                "--frozen",
                "--no-dev",
                "--project",
                str(plugin_dest),
                "zotero-nb-mcp",
            ]
        )
        if mcp_res.returncode == 0:
            print(f"Registered MCP server {PLUGIN_NAME} in Codex config.")
        else:
            combined = f"{mcp_res.stdout or ''}\n{mcp_res.stderr or ''}".strip()
            raise RuntimeError(
                f"`codex mcp add {PLUGIN_NAME}` failed ({mcp_res.returncode}): {combined}"
            )


def _install_claude_code(
    repo_root: Path,
    home: Path,
    dry_run: bool,
    *,
    run_host_clis: bool,
    cli_runner: CliRunner,
) -> None:
    _install_skills(repo_root, home / ".claude" / "skills", dry_run)
    selector = f"{PLUGIN_NAME}@{MARKETPLACE_NAME}"
    claude_exe = shutil.which("claude")
    if dry_run:
        print(f'[dry-run] Would run: claude plugin marketplace add "{repo_root}"')
        print(f"[dry-run] Would run: claude plugin install {selector}")
        return
    if not run_host_clis or not claude_exe:
        print(
            "Claude Code: register via CLI:\n"
            f'  claude plugin marketplace add "{repo_root}"\n'
            f"  claude plugin install {selector}"
        )
        return

    mp_res = cli_runner([claude_exe, "plugin", "marketplace", "add", str(repo_root)])
    if mp_res.returncode != 0:
        combined = f"{mp_res.stdout or ''}\n{mp_res.stderr or ''}".strip()
        if "already" not in combined.lower():
            print(
                f"Warning: `claude plugin marketplace add` returned {mp_res.returncode}: {combined}",
                file=sys.stderr,
            )

    inst_res = cli_runner([claude_exe, "plugin", "install", selector])
    if inst_res.returncode == 0:
        print(f"Installed/enabled Claude Code plugin {selector}")
        return
    combined = f"{inst_res.stdout or ''}\n{inst_res.stderr or ''}".strip()
    if "already" in combined.lower():
        upd_res = cli_runner([claude_exe, "plugin", "update", selector])
        if upd_res.returncode == 0:
            print(f"Updated Claude Code plugin {selector}")
            return
        combined = f"{upd_res.stdout or ''}\n{upd_res.stderr or ''}".strip()
    raise RuntimeError(
        f"`claude plugin install {selector}` failed ({inst_res.returncode}): {combined}"
    )


def _install_claude_desktop(
    repo_root: Path,
    home: Path,
    *,
    allowed_roots: str | None,
    gcp_project: str | None,
    use_env_appdata: bool = False,
    dry_run: bool,
) -> None:
    cfg_path = _claude_desktop_config_path(home, use_env_appdata=use_env_appdata)
    data = _read_json_object(cfg_path)

    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise RuntimeError(
            f"Expected 'mcpServers' object in {cfg_path}, got {type(servers).__name__}."
        )

    existing_entry = servers.get(PLUGIN_NAME)
    if not isinstance(existing_entry, dict):
        existing_entry = {}

    existing_cmd = existing_entry.get("command")
    if (
        isinstance(existing_cmd, str)
        and Path(existing_cmd).is_absolute()
        and Path(existing_cmd).name.lower() in {"uv", "uv.exe"}
        and Path(existing_cmd).is_file()
    ):
        uv_command = existing_cmd
    else:
        uv_command = shutil.which("uv") or "uv"
    merged_env: dict[str, str] = {}
    if isinstance(existing_entry.get("env"), dict):
        merged_env.update({str(k): str(v) for k, v in existing_entry["env"].items()})
    if allowed_roots:
        merged_env["ZOTERO_NB_ALLOWED_ROOTS"] = allowed_roots
    if gcp_project:
        merged_env["ZOTERO_NB_GCP_PROJECT"] = gcp_project

    server_entry: dict[str, Any] = {
        **existing_entry,
        "command": uv_command,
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
    if merged_env:
        server_entry["env"] = merged_env
    servers[PLUGIN_NAME] = server_entry

    _backup_file(cfg_path, dry_run)
    _write_json(cfg_path, data, dry_run)
    _install_skills(repo_root, home / ".claude" / "skills", dry_run)
    _export_skill_zips(repo_root, repo_root / "dist" / "skills", dry_run)
    print(
        "Note: Guardrails and both skills are also exposed automatically as MCP "
        "instructions and prompts inside Claude Desktop."
    )


def install_targets(
    repo_root: Path,
    home: Path,
    targets: list[str],
    *,
    allowed_roots: str | None = None,
    gcp_project: str | None = None,
    dry_run: bool = False,
    use_env_appdata: bool = False,
    run_host_clis: bool | None = None,
    _cli_runner: CliRunner | None = None,
) -> None:
    repo_root = repo_root.resolve()
    home = home.expanduser().resolve()
    if run_host_clis is None:
        run_host_clis = home == Path.home().resolve()
    runner = _cli_runner or _default_cli_runner
    selected = (
        ["env", "antigravity", "claude-code", "claude-desktop", "codex", "cursor", "gemini-cli"]
        if "all" in targets
        else list(dict.fromkeys(targets))
    )
    if (allowed_roots or gcp_project) and "env" not in selected:
        if any(t != "claude-desktop" for t in selected):
            selected = ["env", *selected]

    errors: list[tuple[str, Exception]] = []
    for target in selected:
        try:
            if target == "env":
                _update_env_file(
                    home,
                    allowed_roots=allowed_roots,
                    gcp_project=gcp_project,
                    use_env_appdata=use_env_appdata,
                    dry_run=dry_run,
                )
            elif target == "antigravity":
                _copy_plugin(
                    repo_root, home / ".gemini" / "config" / "plugins" / PLUGIN_NAME, dry_run
                )
            elif target == "cursor":
                _copy_plugin(
                    repo_root, home / ".cursor" / "plugins" / "local" / PLUGIN_NAME, dry_run
                )
            elif target == "codex":
                _install_codex(
                    repo_root,
                    home,
                    dry_run,
                    run_host_clis=run_host_clis,
                    cli_runner=runner,
                )
            elif target == "claude-desktop":
                _install_claude_desktop(
                    repo_root,
                    home,
                    allowed_roots=allowed_roots,
                    gcp_project=gcp_project,
                    use_env_appdata=use_env_appdata,
                    dry_run=dry_run,
                )
            elif target == "claude-code":
                _install_claude_code(
                    repo_root,
                    home,
                    dry_run,
                    run_host_clis=run_host_clis,
                    cli_runner=runner,
                )
            elif target == "gemini-cli":
                _copy_plugin(repo_root, home / ".gemini" / "extensions" / PLUGIN_NAME, dry_run)
        except Exception as exc:
            errors.append((target, exc))
            print(f"ERROR [{target}]: {exc}", file=sys.stderr)

    if errors:
        summary = ", ".join(f"{t}: {e}" for t, e in errors)
        raise RuntimeError(f"One or more targets failed ({summary})")


def main() -> None:
    _configure_utf8_streams()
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
        default=None,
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
    parser.add_argument(
        "--export-skill-zips",
        type=Path,
        default=None,
        metavar="DIR",
        help="Export Claude Desktop skill .zip archives to DIR and exit without touching $HOME.",
    )
    args = parser.parse_args()

    if args.export_skill_zips is not None:
        _export_skill_zips(
            args.repo_root.resolve(),
            args.export_skill_zips.resolve(),
            args.dry_run,
        )
        return

    use_env_appdata = args.home is None
    home = args.home if args.home is not None else Path.home()

    try:
        install_targets(
            args.repo_root,
            home,
            args.target or ["all"],
            allowed_roots=args.allowed_roots,
            gcp_project=args.gcp_project,
            dry_run=args.dry_run,
            use_env_appdata=use_env_appdata,
        )
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
