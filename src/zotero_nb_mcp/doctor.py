from __future__ import annotations

import json
import os
import platform
import re
import sys
from pathlib import Path
from typing import Any, Literal, overload

from .config import ADC_SCOPES, USER_ENV_FILE, Settings
from .zotero import check_zotero_api

_PREF_RE = re.compile(
    r'user_pref\(\s*"(extensions\.zotero\.(?:dataDir|baseAttachmentPath))"\s*,\s*"((?:\\.|[^"\\])*)"\s*\)\s*;'
)
_ADC_LOGIN_CMD = f'gcloud auth application-default login --scopes="{",".join(ADC_SCOPES)}"'


def _unescape_js_string(raw: str) -> str:
    try:
        return json.loads(f'"{raw}"')
    except json.JSONDecodeError:
        return raw.replace("\\\\", "\\").replace('\\"', '"')


def _is_overly_broad_root(candidate: Path, base_home: Path) -> str | None:
    """Return a reason string if candidate is too broad to safely auto-allow."""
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


def _detect_adc(base_home: Path, roaming: Path, *, allow_env: bool) -> Path | None:
    if allow_env:
        gac = (os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
        if gac:
            # Match google-auth: when GOOGLE_APPLICATION_CREDENTIALS is set, do NOT fall back
            # and do NOT expand '~'.
            path = Path(gac)
            try:
                return path.resolve() if path.is_file() else None
            except OSError:
                return None

        cloudsdk_cfg = (os.environ.get("CLOUDSDK_CONFIG") or "").strip()
        if cloudsdk_cfg:
            cfg_adc = Path(cloudsdk_cfg) / "application_default_credentials.json"
            try:
                return cfg_adc.resolve() if cfg_adc.is_file() else None
            except OSError:
                return None

    # Match google-auth's platform-specific default ADC location.
    default_adc = (
        roaming / "gcloud" / "application_default_credentials.json"
        if sys.platform == "win32"
        else base_home / ".config" / "gcloud" / "application_default_credentials.json"
    )
    try:
        return default_adc.resolve() if default_adc.is_file() else None
    except OSError:
        return None


@overload
def discover_zotero_roots(
    home: Path | None = None,
    appdata: Path | None = None,
    *,
    include_warnings: Literal[False] = False,
) -> list[Path]: ...


@overload
def discover_zotero_roots(
    home: Path | None = None,
    appdata: Path | None = None,
    *,
    include_warnings: Literal[True],
) -> tuple[list[Path], list[str]]: ...


def discover_zotero_roots(
    home: Path | None = None,
    appdata: Path | None = None,
    *,
    include_warnings: bool = False,
) -> list[Path] | tuple[list[Path], list[str]]:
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
    warnings: list[str] = []
    for candidate in candidates:
        try:
            expanded = candidate.expanduser()
            resolved = expanded.resolve()
        except (OSError, RuntimeError):
            continue
        if not resolved.is_dir() or resolved in seen:
            continue
        broad_reason = _is_overly_broad_root(resolved, base_home)
        if broad_reason:
            warnings.append(
                f"Skipped overly broad discovered Zotero root ({broad_reason}): {resolved}"
            )
            seen.add(resolved)
            continue
        seen.add(resolved)
        # Preserve the unresolved path so symlink/junction Zotero dirs stay intact.
        found.append(Path(os.path.normpath(str(expanded))))

    if include_warnings:
        return found, warnings
    return found


def run_doctor(
    settings: Settings,
    *,
    home: Path | None = None,
    appdata: Path | None = None,
) -> dict[str, Any]:
    """Collect secret-free local environment and configuration diagnostics."""
    base_home = (home or Path.home()).expanduser()
    roaming = (
        appdata
        if appdata is not None
        else Path(os.environ["APPDATA"])
        if home is None and os.environ.get("APPDATA")
        else base_home / "AppData" / "Roaming"
    )
    user_env = (
        (base_home / ".config" / "zotero-nb-mcp" / ".env")
        if home is not None
        else USER_ENV_FILE.expanduser()
    )
    user_env_exists = user_env.is_file()

    discovered, discovery_warnings = discover_zotero_roots(
        home=home, appdata=appdata, include_warnings=True
    )
    allowed_roots = [str(p) for p in settings.allowed_roots]
    token_exists = settings.token_path.is_file()
    adc_path = _detect_adc(base_home, roaming, allow_env=(home is None))
    adc_exists = adc_path is not None
    client_secret_exists = bool(
        settings.client_secret_path and settings.client_secret_path.is_file()
    )
    ledger_exists = settings.ledger_db_path.is_file()
    ready = bool(token_exists or adc_exists)
    # Optional, so it is reported on its own and never becomes a next step.
    zotero_ok, zotero_status = check_zotero_api()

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
    if not ready:
        if client_secret_exists:
            next_steps.append(
                'Run `uv run --project "<PLUGIN_ROOT>" zotero-nb-mcp --auth` to complete browser OAuth.'
            )
        else:
            next_steps.append(
                "Configure OAuth via either:\n"
                '  (a) Desktop OAuth: set ZOTERO_NB_CLIENT_SECRET to client_secret.json and run `uv run --project "<PLUGIN_ROOT>" zotero-nb-mcp --auth`, OR\n'
                f"  (b) gcloud ADC: run `gcloud services enable notebook.googleapis.com && {_ADC_LOGIN_CMD}`"
                " and set ZOTERO_NB_GCP_PROJECT."
            )
    if not next_steps:
        next_steps.append(
            'Run `uv run --project "<PLUGIN_ROOT>" zotero-nb-mcp --smoke-test` to verify live Gemini Notebook API access.'
        )

    return {
        "platform": platform.platform(),
        "python_version": sys.version.split()[0],
        "user_env_file": str(user_env),
        "user_env_file_exists": user_env_exists,
        "allowed_roots": allowed_roots,
        "discovered_zotero_roots": [str(p) for p in discovered],
        "discovery_warnings": discovery_warnings,
        "zotero_api_available": zotero_ok,
        "zotero_api_status": zotero_status,
        "token_path": str(settings.token_path),
        "token_exists": token_exists,
        "adc_path": str(adc_path) if adc_path else None,
        "adc_exists": adc_exists,
        "client_secret_path": str(settings.client_secret_path)
        if settings.client_secret_path
        else None,
        "client_secret_exists": client_secret_exists,
        "gcp_project_id": settings.gcp_project_id,
        "ledger_db_path": str(settings.ledger_db_path),
        "ledger_exists": ledger_exists,
        "ready_for_smoke_test": ready,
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
        f"Zotero local API:       {report['zotero_api_status']}",
        f"OAuth token:            {report['token_path']} ({'found' if report['token_exists'] else 'absent'})",
        f"ADC credentials:        {report['adc_path'] or '(not found)'} ({'found' if report['adc_exists'] else 'absent'})",
        f"Client secret:          {report['client_secret_path'] or '(unset)'} ({'found' if report['client_secret_exists'] else 'absent'})",
        f"GCP project ID:         {report['gcp_project_id'] or '(unset)'}",
        f"Ledger DB:              {report['ledger_db_path']} ({'exists' if report['ledger_exists'] else 'not created yet'})",
        f"Ready for smoke test:   {'yes' if report['ready_for_smoke_test'] else 'no'}",
    ]
    if report.get("discovery_warnings"):
        lines.append("")
        lines.append("Warnings:")
        for warning in report["discovery_warnings"]:
            lines.append(f"  - {warning}")
    lines.append("")
    lines.append("Next steps:")
    for idx, step in enumerate(report["next_steps"], start=1):
        lines.append(f"  {idx}. {step}")
    return "\n".join(lines)
