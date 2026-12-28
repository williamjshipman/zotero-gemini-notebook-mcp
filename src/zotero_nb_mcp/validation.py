from __future__ import annotations

import fnmatch
import hashlib
import os
import re
from pathlib import Path

from pypdf import PasswordType, PdfReader

from .config import MAX_DISPLAY_NAME, MAX_FILE_BYTES, MAX_NOTES_BYTES

MIME_OVERRIDES = {
    ".pdf": "application/pdf",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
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

_MIME_ALIASES = {
    "audio/mp3": "audio/mpeg",
    "audio/x-wav": "audio/wav",
    "image/jpg": "image/jpeg",
}


def normalize_mime_type(mime_type: str | None) -> str | None:
    if not mime_type:
        return None
    base = mime_type.split(";", 1)[0].strip().lower()
    if not base:
        return None
    return _MIME_ALIASES.get(base, base)


def mime_types_compatible(
    upload_mime: str,
    other_mime: str | None,
    other_display_name: str | None = None,
) -> bool:
    norm_upload = normalize_mime_type(upload_mime) or upload_mime.lower()
    norm_other = normalize_mime_type(other_mime)
    if norm_other is not None:
        if norm_upload == norm_other:
            return True
        text_pair = {"text/plain", "text/markdown"}
        return norm_upload in text_pair and norm_other in text_pair
    if other_display_name:
        suffix = Path(other_display_name.strip()).suffix.lower()
        inferred = MIME_OVERRIDES.get(suffix)
        if inferred is not None:
            return mime_types_compatible(norm_upload, inferred, None)
    return True


TEXT_NOTE_EXTENSIONS = frozenset(
    {
        ".md",
        ".markdown",
        ".txt",
        ".rst",
        ".org",
        ".tex",
        ".bib",
        ".csv",
        ".tsv",
        ".html",
        ".htm",
        ".xml",
        ".yaml",
        ".yml",
        "",
    }
)

_SENSITIVE_NAME_PATTERNS = (
    "token.json",
    "client_secret*.json",
    "application_default_credentials.json",
    ".env",
    ".env.*",
)

_KNOWN_EXT_RE = "|".join(
    re.escape(ext.lstrip("."))
    for ext in sorted(set(MIME_OVERRIDES) | (TEXT_NOTE_EXTENSIONS - {""}), key=len, reverse=True)
)


class ValidationError(ValueError):
    """Raised for invalid local paths, unreadable files, or scanned PDFs."""


def _strip_extended_drive_prefix(raw: str) -> str:
    """Strip Windows \\\\?\\C:\\ extended-length drive prefix so it isn't misread as UNC."""
    m = re.match(r"^\\\\\?\\([A-Za-z]:\\.*)$", raw)
    if m:
        return m.group(1)
    m = re.match(r"^//\?/([A-Za-z]:/.*)$", raw)
    if m:
        return m.group(1)
    return raw


def _is_unc_path(raw: str, path_obj: Path) -> bool:
    cleaned = _strip_extended_drive_prefix(raw)
    if cleaned.startswith("\\\\") or cleaned.startswith("//"):
        return True
    drive = _strip_extended_drive_prefix(path_obj.drive)
    return drive.startswith("\\\\") or drive.startswith("//")


def _norm_case_path(path: Path) -> Path:
    return Path(os.path.normcase(os.path.normpath(str(path))))


def _is_under_any_root(path: Path, roots: tuple[Path, ...]) -> bool:
    norm_path = _norm_case_path(path)
    for root in roots:
        norm_root = _norm_case_path(root)
        if norm_path.is_relative_to(norm_root):
            return True
    return False


def _is_sensitive_path(path: Path, denied_paths: tuple[Path, ...]) -> bool:
    norm_path = _norm_case_path(path)
    for denied in denied_paths:
        if norm_path == _norm_case_path(denied):
            return True
    name_lower = path.name.lower()
    if name_lower == ".env.example":
        return False
    return any(fnmatch.fnmatch(name_lower, pat) for pat in _SENSITIVE_NAME_PATTERNS)


def _validate_and_resolve_path(
    raw_path: str,
    allowed_roots: tuple[Path, ...],
    *,
    max_bytes: int,
    denied_paths: tuple[Path, ...] = (),
    lexical_roots: tuple[Path, ...] | None = None,
) -> tuple[Path, int]:
    if not allowed_roots:
        raise ValidationError(
            "Access denied: ZOTERO_NB_ALLOWED_ROOTS is not configured. "
            "Set ZOTERO_NB_ALLOWED_ROOTS to your Zotero storage folder(s) before "
            "uploading local files."
        )

    raw_stripped = raw_path.strip()
    if not raw_stripped:
        raise ValidationError("file_path cannot be empty.")

    raw_cleaned = _strip_extended_drive_prefix(raw_stripped)
    try:
        candidate = Path(raw_cleaned).expanduser()
    except (RuntimeError, OSError) as exc:
        raise ValidationError(f"Invalid path {raw_path!r}: {exc}") from exc

    pre_roots = lexical_roots if lexical_roots else allowed_roots

    # Block UNC paths BEFORE calling resolve(strict=True) to prevent SMB/NTLM leakage
    if _is_unc_path(raw_cleaned, candidate) or _is_unc_path(str(candidate), candidate):
        cand_drive = os.path.normcase(_strip_extended_drive_prefix(candidate.drive))
        allowed_unc_drives = {
            os.path.normcase(_strip_extended_drive_prefix(root.drive))
            for root in pre_roots
            if _is_unc_path(str(root), root) and root.drive
        }
        if not cand_drive or cand_drive not in allowed_unc_drives:
            raise ValidationError("Access denied: path is outside ZOTERO_NB_ALLOWED_ROOTS.")

    if not candidate.is_absolute():
        raise ValidationError(f"file_path must be an absolute path (got {raw_path!r}).")

    # Lexical containment check BEFORE touching the filesystem (prevents oracle & UNC probes)
    lexical = Path(os.path.normpath(str(candidate)))
    if not _is_under_any_root(lexical, pre_roots):
        raise ValidationError("Access denied: path is outside ZOTERO_NB_ALLOWED_ROOTS.")

    if _is_sensitive_path(lexical, denied_paths):
        raise ValidationError(
            "Access denied: credential, configuration, or ledger files cannot be uploaded."
        )

    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise ValidationError(f"File not found: {raw_path}") from exc
    except (RuntimeError, OSError) as exc:
        raise ValidationError(f"Unable to resolve path {raw_path!r}: {exc}") from exc

    if not _is_under_any_root(resolved, allowed_roots):
        raise ValidationError("Access denied: path is outside ZOTERO_NB_ALLOWED_ROOTS.")

    if _is_sensitive_path(resolved, denied_paths):
        raise ValidationError(
            "Access denied: credential, configuration, or ledger files cannot be uploaded."
        )

    if not resolved.is_file():
        raise ValidationError(f"Path is not a regular file: {resolved}")

    try:
        size = resolved.stat().st_size
    except OSError as exc:
        raise ValidationError(f"Unable to stat file {resolved}: {exc}") from exc

    if size <= 0:
        raise ValidationError(f"File is empty (0 bytes): {resolved}")
    if size > max_bytes:
        raise ValidationError(
            f"File is {size:,} bytes, exceeding the {max_bytes:,}-byte limit: {resolved}"
        )

    return resolved, size


def resolve_local_file(
    raw_path: str,
    allowed_roots: tuple[Path, ...],
    *,
    max_bytes: int = MAX_FILE_BYTES,
    denied_paths: tuple[Path, ...] = (),
    lexical_roots: tuple[Path, ...] | None = None,
) -> tuple[Path, int, str]:
    resolved, size = _validate_and_resolve_path(
        raw_path,
        allowed_roots,
        max_bytes=max_bytes,
        denied_paths=denied_paths,
        lexical_roots=lexical_roots,
    )
    suffix = resolved.suffix.lower()
    mime = MIME_OVERRIDES.get(suffix)
    if not mime:
        hint = ""
        if suffix in {".html", ".htm"}:
            hint = (
                " For web pages, use upload_url_or_markdown with kind='url', "
                "or convert the snapshot to .md, .txt, or .pdf before uploading."
            )
        elif suffix == ".tsv":
            hint = " Convert the file to .csv or .txt before uploading."
        raise ValidationError(
            f"Unsupported file extension {suffix or '(none)'!r} for {resolved.name}."
            f"{hint} Supported extensions: {', '.join(sorted(MIME_OVERRIDES))}."
        )
    return resolved, size, mime


def resolve_notes_file(
    raw_path: str,
    allowed_roots: tuple[Path, ...],
    *,
    max_bytes: int = MAX_NOTES_BYTES,
    denied_paths: tuple[Path, ...] = (),
    lexical_roots: tuple[Path, ...] | None = None,
) -> tuple[Path, int]:
    resolved, size = _validate_and_resolve_path(
        raw_path,
        allowed_roots,
        max_bytes=max_bytes,
        denied_paths=denied_paths,
        lexical_roots=lexical_roots,
    )
    suffix = resolved.suffix.lower()
    if suffix not in TEXT_NOTE_EXTENSIONS:
        raise ValidationError(
            f"Unsupported notes file extension {suffix!r} for {resolved.name}. "
            "Notes must be plain text or Markdown files."
        )
    try:
        with resolved.open("rb") as fh:
            sample = fh.read(8192)
    except OSError as exc:
        raise ValidationError(f"Unable to read notes file {resolved.name}: {exc}") from exc
    if b"\x00" in sample:
        raise ValidationError(
            f"Notes file {resolved.name} appears to be binary (contains NUL bytes)."
        )
    return resolved, size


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
        if reader.is_encrypted:
            # pypdf auto-decrypts owner-password-only PDFs with ""; only reject if still locked.
            status = reader.decrypt("")
            if status == PasswordType.NOT_DECRYPTED:
                raise ValidationError(
                    f"PDF {path.name} is encrypted/password-protected. Decrypt it before uploading."
                )
        page_count = len(reader.pages)
    except ValidationError:
        raise
    except Exception as exc:
        msg = str(exc)
        if "not been decrypted" in msg.lower() or "password" in msg.lower():
            raise ValidationError(
                f"PDF {path.name} is encrypted/password-protected. Decrypt it before uploading."
            ) from exc
        raise ValidationError(f"Unable to parse PDF {path.name}: {exc}") from exc

    total_chars = 0
    pages_to_check = min(page_count, sample_pages)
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
    zotero_key: str | None = None,
) -> str:
    if override and override.strip():
        return " ".join(override.split())[:MAX_DISPLAY_NAME]

    clean_key = " ".join((citekey or "").split())
    clean_zkey = " ".join((zotero_key or "").split()).upper()
    clean_title = " ".join((title or "").split())

    identifier = clean_key or clean_zkey
    if identifier and clean_title:
        prefix = f"{identifier} — "
        budget = max(0, MAX_DISPLAY_NAME - len(prefix))
        return f"{prefix}{clean_title[:budget]}"
    if identifier:
        return f"{identifier}{file_path.suffix.lower()}"[:MAX_DISPLAY_NAME]
    if clean_title:
        return clean_title[:MAX_DISPLAY_NAME]
    return file_path.name[:MAX_DISPLAY_NAME]


def citekey_matches_source_name(citekey: str, source_display_name: str) -> bool:
    """Match 'smith2021' against 'smith2021 — ...' or 'smith2021.pdf' without hitting 'smith2021b', 'smith2021-erratum', or 'smith:2021'."""
    ck = citekey.strip().lower()
    if not ck:
        return False
    name = source_display_name.strip().lower()
    pattern = (
        rf"^{re.escape(ck)}"
        rf"(?:\s*(?:—|\.(?:{_KNOWN_EXT_RE})(?:\s|$))|:\s+|:$|\s+(?:-\s+|$)|\s+$|$)"
    )
    return re.match(pattern, name) is not None


def check_inline_notes_size(content: str, *, max_bytes: int = MAX_NOTES_BYTES) -> None:
    encoded_len = len(content.encode("utf-8"))
    if encoded_len > max_bytes:
        raise ValidationError(
            f"Inline Markdown content is {encoded_len:,} bytes, exceeding the "
            f"{max_bytes:,}-byte limit."
        )


def load_notes(
    notes_markdown: str | None,
    notes_path: str | None,
    allowed_roots: tuple[Path, ...],
    *,
    denied_paths: tuple[Path, ...] = (),
    lexical_roots: tuple[Path, ...] | None = None,
) -> str | None:
    if notes_markdown and notes_path:
        raise ValidationError("Pass either notes_markdown or notes_path, not both.")
    if notes_path:
        resolved, _ = resolve_notes_file(
            notes_path,
            allowed_roots,
            max_bytes=MAX_NOTES_BYTES,
            denied_paths=denied_paths,
            lexical_roots=lexical_roots,
        )
        content = resolved.read_text(encoding="utf-8", errors="replace").strip()
        return content or None
    if notes_markdown:
        check_inline_notes_size(notes_markdown)
        content = notes_markdown.strip()
        return content or None
    return None
