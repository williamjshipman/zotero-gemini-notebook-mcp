#!/usr/bin/env python3
"""Build a deterministic Claude Desktop MCPB (.mcpb) archive using stdlib only."""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

REQUIRED_MANIFEST_KEYS = (
    "manifest_version",
    "name",
    "version",
    "description",
    "author",
    "server",
)
FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
STATIC_FILES = (
    "manifest.json",
    "pyproject.toml",
    "uv.lock",
    "README.md",
    "LICENSE",
    "assets/icon.png",
    "rules/AGENTS.md",
    "skills/zotero-notebook-setup/SKILL.md",
    "skills/zotero-notebook-sync/SKILL.md",
)


def validate_manifest(manifest_path: Path) -> dict:
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing manifest: {manifest_path}")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("manifest.json must be a JSON object.")
    missing = [key for key in REQUIRED_MANIFEST_KEYS if key not in data]
    if missing:
        raise ValueError(f"manifest.json missing required keys: {', '.join(missing)}")
    if data.get("manifest_version") != "0.4":
        raise ValueError(f"Expected manifest_version '0.4', got {data.get('manifest_version')!r}")
    if not isinstance(data.get("author"), dict) or not data["author"].get("name"):
        raise ValueError("manifest.json author must be an object with a non-empty 'name'.")
    if not isinstance(data.get("server"), dict) or not data["server"].get("type"):
        raise ValueError("manifest.json server must be an object with 'type'.")
    return data


def collect_files(repo_root: Path) -> list[tuple[Path, str]]:
    entries: list[tuple[Path, str]] = []
    for rel in STATIC_FILES:
        full = repo_root / rel
        if not full.is_file():
            raise FileNotFoundError(f"Required bundle file missing: {full}")
        entries.append((full, rel))

    pkg_dir = repo_root / "src" / "zotero_nb_mcp"
    if not pkg_dir.is_dir():
        raise FileNotFoundError(f"Package directory missing: {pkg_dir}")
    for path in sorted(pkg_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(repo_root).as_posix()
        entries.append((path, rel))

    entries.sort(key=lambda item: item[1])
    return entries


def build_mcpb(repo_root: Path, output_path: Path | None = None) -> Path:
    repo_root = repo_root.resolve()
    manifest = validate_manifest(repo_root / "manifest.json")
    out = output_path or (repo_root / "dist" / f"{manifest['name']}-{manifest['version']}.mcpb")
    out = out.resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    files = collect_files(repo_root)
    with zipfile.ZipFile(out, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for src, arcname in files:
            info = zipfile.ZipInfo(filename=arcname, date_time=FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, src.read_bytes())

    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Build a Claude Desktop .mcpb bundle.")
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Destination path for the generated .mcpb archive.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root directory (defaults to parent of scripts/).",
    )
    args = parser.parse_args()

    out = build_mcpb(args.repo_root, args.output)
    print(f"Built {out} ({out.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
