from __future__ import annotations

import hashlib
import mimetypes
import re
from pathlib import Path

from pypdf import PdfReader

from .config import MAX_DISPLAY_NAME, MAX_FILE_BYTES, MAX_NOTES_BYTES

MIME_OVERRIDES = {
    ".pdf": "application/pdf",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".html": "text/html",
    ".htm": "text/html",
    ".epub": "application/epub+zip",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


class ValidationError(ValueError):
    """Raised for invalid local paths, unreadable files, or scanned PDFs."""


def resolve_local_file(
    raw_path: str,
    allowed_roots: tuple[Path, ...],
    *,
    max_bytes: int = MAX_FILE_BYTES,
) -> tuple[Path, int, str]:
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        raise ValidationError(
            f"file_path must be an absolute path (got {raw_path!r})."
        )
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise ValidationError(f"File not found: {raw_path}") from exc

    if not resolved.is_file():
        raise ValidationError(f"Path is not a regular file: {resolved}")

    if allowed_roots and not any(
        resolved.is_relative_to(root) for root in allowed_roots
    ):
        roots_str = ", ".join(str(r) for r in allowed_roots)
        raise ValidationError(
            f"Access denied: {resolved} is outside ZOTERO_NB_ALLOWED_ROOTS ({roots_str})."
        )

    size = resolved.stat().st_size
    if size <= 0:
        raise ValidationError(f"File is empty (0 bytes): {resolved}")
    if size > max_bytes:
        raise ValidationError(
            f"File is {size:,} bytes, exceeding the {max_bytes:,}-byte limit: {resolved}"
        )

    suffix = resolved.suffix.lower()
    mime = MIME_OVERRIDES.get(suffix) or mimetypes.guess_type(resolved.name)[0]
    if not mime:
        raise ValidationError(
            f"Could not determine MIME type for {resolved.name}. Supported files "
            "include .pdf, .docx, .pptx, .md, .txt, .csv, audio, and images."
        )
    return resolved, size, mime


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def verify_pdf_text_layer(
    path: Path,
    *,
    sample_pages: int = 5,
    min_chars: int = 50,
) -> int:
    """Verify a PDF contains extractable text (catches scanned image-only PDFs)."""
    try:
        reader = PdfReader(str(path))
    except Exception as exc:
        raise ValidationError(f"Unable to parse PDF {path.name}: {exc}") from exc

    if reader.is_encrypted:
        raise ValidationError(
            f"PDF {path.name} is encrypted/password-protected. Decrypt it before uploading."
        )

    total_chars = 0
    pages_to_check = min(len(reader.pages), sample_pages)
    for idx in range(pages_to_check):
        try:
            text = reader.pages[idx].extract_text() or ""
        except Exception:
            continue
        total_chars += len("".join(text.split()))
        if total_chars >= min_chars:
            return total_chars

    raise ValidationError(
        f"PDF {path.name} appears to lack an OCR text layer "
        f"(only {total_chars} non-whitespace chars in the first {pages_to_check} page(s)). "
        "Run OCR locally (e.g., `ocrmypdf`) first, or pass allow_scanned=true to upload anyway."
    )


def format_display_name(
    file_path: Path,
    citekey: str | None = None,
    title: str | None = None,
    override: str | None = None,
) -> str:
    if override and override.strip():
        return " ".join(override.split())[:MAX_DISPLAY_NAME]

    clean_key = " ".join((citekey or "").split())
    clean_title = " ".join((title or "").split())

    if clean_key and clean_title:
        prefix = f"{clean_key} — "
        budget = max(0, MAX_DISPLAY_NAME - len(prefix))
        return f"{prefix}{clean_title[:budget]}"
    if clean_key:
        return f"{clean_key}{file_path.suffix.lower()}"[:MAX_DISPLAY_NAME]
    if clean_title:
        return clean_title[:MAX_DISPLAY_NAME]
    return file_path.name[:MAX_DISPLAY_NAME]


def citekey_matches_source_name(citekey: str, source_display_name: str) -> bool:
    """Match 'smith2021' against 'smith2021 — ...' or 'smith2021.pdf' without hitting 'smith2021b'."""
    ck = citekey.strip().lower()
    if not ck:
        return False
    name = source_display_name.strip().lower()
    pattern = rf"^{re.escape(ck)}(\s*[—\-_.:]|\s|$)"
    return re.match(pattern, name) is not None


def load_notes(
    notes_markdown: str | None,
    notes_path: str | None,
    allowed_roots: tuple[Path, ...],
) -> str | None:
    if notes_markdown and notes_path:
        raise ValidationError("Pass either notes_markdown or notes_path, not both.")
    if notes_path:
        resolved, _, _ = resolve_local_file(
            notes_path,
            allowed_roots,
            max_bytes=MAX_NOTES_BYTES,
        )
        content = resolved.read_text(encoding="utf-8", errors="replace").strip()
        return content or None
    if notes_markdown:
        content = notes_markdown.strip()
        return content or None
    return None
