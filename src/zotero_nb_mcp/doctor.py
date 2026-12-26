from __future__ import annotations

import json
import os
import platform
import re
import sys
from pathlib import Path
from typing import Any

from .config import USER_ENV_FILE, Settings

_PREF_RE = re.compile(
    r'user_pref\(\s*"(extensions\.zotero\.(?:dataDir|baseAttachmentPath))"\s*,\s*"((?:\\.|[^"\\])*)"\s*\)\s*;'
)


def _unescape_js_string(raw: str) -> str:
    try:
        return json.loads(f'"{raw}"')
    except json.JSONDecodeError:
        return raw.replace("\\\\", "\\").replace('\\"', '"')


def discover_zotero_roots(
    home: Path | None = None,
    appdata: Path | None = None,
) -> list[Path]:
    """Discover existing local Zotero storage and linked-attachment directories."""
    base_home = (home or Path.home()).expanduser()
    roaming = (
        appdata
        if appdata is not None
        else Path(os.environ["APPDATA"])
        if home is None and os.environ.get("APPDATA")
        else base_home / "AppData" / "Roaming"
    )

    candidates: list[Path] = [base_home / "Zotero" / "storage"]
    prefs_patterns = [
        base_home / ".zotero" / "zotero",
        base_home / "Library" / "Application Support" / "Zotero" / "Profiles",
        roaming / "Zotero" / "Zotero" / "Profiles",
    ]
    for profiles_dir in prefs_patterns:
        if not profiles_dir.is_dir():
            continue
        for prefs_file in sorted(profiles_dir.glob("*/prefs.js")):
            try:
                text = prefs_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for key, raw_val in _PREF_RE.findall(text):
                parsed = _unescape_js_string(raw_val).strip()
                if not parsed:
                    continue
                target = Path(parsed).expanduser()
                if key.endswith(".dataDir"):
                    candidates.append(target / "storage")
                else:
                    candidates.append(target)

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


def run_doctor(
    settings: Settings,
    *,
    home: Path | None = None,
    appdata: Path | None = None,
) -> dict[str, Any]:
    """Collect secret-free local environment and configuration diagnostics."""
    base_home = (home or Path.home()).expanduser()
    user_env = (
        (base_home / ".config" / "zotero-nb-mcp" / ".env")
        if home
        else USER_ENV_FILE.expanduser()
    )
    user_env_exists = user_env.is_file()

    discovered = discover_zotero_roots(home=home, appdata=appdata)
    allowed_roots = [str(p) for p in settings.allowed_roots]
    token_exists = settings.token_path.is_file()
    client_secret_exists = bool(
        settings.client_secret_path and settings.client_secret_path.is_file()
    )
    ledger_exists = settings.ledger_db_path.is_file()

    next_steps: list[str] = []
    if not allowed_roots:
        if discovered:
            joined = os.pathsep.join(str(p) for p in discovered)
            next_steps.append(
                f"Set ZOTERO_NB_ALLOWED_ROOTS={joined} in {user_env} (or via plugin config)."
            )
        else:
            next_steps.append(
                f"No Zotero storage folder was auto-detected. Set ZOTERO_NB_ALLOWED_ROOTS to your "
                f"Zotero storage path in {user_env}."
            )
    if not token_exists:
        if client_secret_exists:
            next_steps.append(
                "Run `zotero-nb-mcp --auth` (or `uv run zotero-nb-mcp --auth`) to complete browser OAuth."
            )
        else:
            next_steps.append(
                "Configure OAuth via either:\n"
                "  (a) Desktop OAuth: set ZOTERO_NB_CLIENT_SECRET to client_secret.json and run `zotero-nb-mcp --auth`, OR\n"
                "  (b) gcloud ADC: run `gcloud services enable notebook.googleapis.com && "
                'gcloud auth application-default login --scopes="https://www.googleapis.com/auth/notebook"`'
                " and set ZOTERO_NB_GCP_PROJECT."
            )
    if not next_steps:
        next_steps.append(
            "Run `zotero-nb-mcp --smoke-test` to verify live Gemini Notebook API access."
        )

    return {
        "platform": platform.platform(),
        "python_version": sys.version.split()[0],
        "user_env_file": str(user_env),
        "user_env_file_exists": user_env_exists,
        "allowed_roots": allowed_roots,
        "discovered_zotero_roots": [str(p) for p in discovered],
        "token_path": str(settings.token_path),
        "token_exists": token_exists,
        "client_secret_path": str(settings.client_secret_path)
        if settings.client_secret_path
        else None,
        "client_secret_exists": client_secret_exists,
        "gcp_project_id": settings.gcp_project_id,
        "ledger_db_path": str(settings.ledger_db_path),
        "ledger_exists": ledger_exists,
        "ready_for_smoke_test": bool(token_exists),
        "next_steps": next_steps,
    }


def format_doctor_report(report: dict[str, Any]) -> str:
    """Format doctor diagnostics into a concise, secret-free human-readable report."""
    lines = [
        "zotero-gemini-notebook-mcp doctor",
        "=================================",
        f"Platform:               {report['platform']}",
        f"Python:                 {report['python_version']}",
        f"User env file:          {report['user_env_file']} ({'found' if report['user_env_file_exists'] else 'absent'})",
        f"Allowed roots:          {', '.join(report['allowed_roots']) or '(unset)'}",
        f"Discovered Zotero dirs: {', '.join(report['discovered_zotero_roots']) or '(none found)'}",
        f"OAuth token:            {report['token_path']} ({'found' if report['token_exists'] else 'absent'})",
        f"Client secret:          {report['client_secret_path'] or '(unset)'} ({'found' if report['client_secret_exists'] else 'absent'})",
        f"GCP project ID:         {report['gcp_project_id'] or '(unset)'}",
        f"Ledger DB:              {report['ledger_db_path']} ({'exists' if report['ledger_exists'] else 'not created yet'})",
        f"Ready for smoke test:   {'yes' if report['ready_for_smoke_test'] else 'no (token missing; ADC may still work)'}",
        "",
        "Next steps:",
    ]
    for idx, step in enumerate(report["next_steps"], start=1):
        lines.append(f"  {idx}. {step}")
    return "\n".join(lines)
