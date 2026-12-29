#!/usr/bin/env python3
"""Verify identical version strings across pyproject.toml and all manifests."""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path

JSON_MANIFESTS = (
    "plugin.json",
    "manifest.json",
    "gemini-extension.json",
    ".antigravity-plugin/plugin.json",
    ".claude-plugin/plugin.json",
    ".cursor-plugin/plugin.json",
)


def _read_pyproject_version(path: Path) -> str:
    """Return the version as the manifests and tags spell it (0.3.0-rc1, not PEP 440's 0.3.0rc1)."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    version = data.get("project", {}).get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"Missing string [project].version in {path}")
    return re.sub(r"(?<=\d)(?=(a|b|rc)\d+$)", "-", version.strip())


def _read_json_version(path: Path) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    version = data.get("version") if isinstance(data, dict) else None
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"Missing string 'version' in {path}")
    return version.strip()


def collect_versions(repo_root: Path) -> dict[str, str]:
    repo_root = repo_root.resolve()
    versions: dict[str, str] = {
        "pyproject.toml": _read_pyproject_version(repo_root / "pyproject.toml"),
    }
    for rel in JSON_MANIFESTS:
        versions[rel] = _read_json_version(repo_root / rel)
    return versions


def check_versions(repo_root: Path, *, tag: str | None = None) -> tuple[bool, str, dict[str, str]]:
    versions = collect_versions(repo_root)
    unique = set(versions.values())
    if len(unique) != 1:
        details = "\n".join(f"  {rel}: {ver}" for rel, ver in versions.items())
        return False, f"Version mismatch across manifests:\n{details}", versions

    version = next(iter(unique))
    if tag is not None:
        expected = tag.strip().removeprefix("v")
        if not expected:
            return False, f"Invalid empty tag: {tag!r}", versions
        if version != expected:
            return (
                False,
                f"Version mismatch against tag {tag!r}: manifests have {version!r}, expected {expected!r}",
                versions,
            )
        return True, f"Version parity OK: {version} (matches tag {tag})", versions

    return True, f"Version parity OK: {version}", versions


def main() -> None:
    parser = argparse.ArgumentParser(description="Check version parity across all manifests.")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root directory (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--tag",
        default=None,
        help="Optional git tag (e.g., v0.2.0) to verify against manifest versions.",
    )
    args = parser.parse_args()

    try:
        ok, message, _ = check_versions(args.repo_root, tag=args.tag)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    print(message, file=sys.stdout if ok else sys.stderr)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
