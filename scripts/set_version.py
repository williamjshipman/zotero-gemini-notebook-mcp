#!/usr/bin/env python3
"""Set the project version in pyproject.toml, uv.lock, and every plugin manifest."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

from check_versions import JSON_MANIFESTS, check_versions

# No leading zeros: uv drops them, so the manifests would no longer match pyproject.toml.
_NUMBER = r"(?:0|[1-9][0-9]*)"
VERSION_RE = re.compile(rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:-(?:a|b|rc){_NUMBER})?")
MANIFEST_VERSION_RE = re.compile(rb'^(  "version"\s*:\s*")[^"]*(")', re.MULTILINE)


def _run_uv_version(repo_root: Path, version: str) -> None:
    """Update pyproject.toml and uv.lock together."""
    # --no-sync: this script normally runs from the environment that a sync would modify.
    subprocess.run(
        ["uv", "version", "--no-sync", "--project", str(repo_root), version],
        cwd=repo_root,
        check=True,
    )


def _with_version(path: Path, version: str) -> bytes:
    """Return the manifest's content with only its top-level version changed."""
    original = path.read_bytes()
    data = json.loads(original)
    updated, count = MANIFEST_VERSION_RE.subn(rb"\g<1>" + version.encode() + rb"\g<2>", original)
    if (
        not isinstance(data, dict)
        or count != 1
        or json.loads(updated) != {**data, "version": version}
    ):
        raise ValueError(f"Could not find a single top-level 'version' line in {path}")
    return updated


def set_version(repo_root: Path, version: str) -> None:
    repo_root = repo_root.resolve()
    if not VERSION_RE.fullmatch(version):
        raise ValueError(
            f"Invalid version {version!r}: use X.Y.Z or X.Y.Z-rcN (also -aN, -bN), without leading zeros."
        )

    # Prepare every manifest and let uv succeed before writing any of them.
    updates = {repo_root / rel: _with_version(repo_root / rel, version) for rel in JSON_MANIFESTS}
    _run_uv_version(repo_root, version)
    for path, content in updates.items():
        path.write_bytes(content)


def main() -> None:
    parser = argparse.ArgumentParser(description="Set the version everywhere it is stored.")
    parser.add_argument("version", help="New version, e.g. 0.3.0 or 0.3.0-rc1 (no leading 'v').")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root directory (defaults to parent of scripts/).",
    )
    args = parser.parse_args()

    try:
        set_version(args.repo_root, args.version)
        ok, message, _ = check_versions(args.repo_root, tag=f"v{args.version}")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    print(message, file=sys.stdout if ok else sys.stderr)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
