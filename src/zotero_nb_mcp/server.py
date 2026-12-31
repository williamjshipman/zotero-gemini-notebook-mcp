from __future__ import annotations

import argparse
import atexit
import json
import logging
import os
import sqlite3
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

# Prevent FastMCP from loading FASTMCP_* overrides (e.g., FASTMCP_TRANSPORT=http)
# from an untrusted working-directory .env file.
os.environ.setdefault("FASTMCP_ENV_FILE", os.devnull)

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field
from pydantic import ValidationError as PydanticValidationError

from .auth import AuthError, TokenManager, run_interactive_oauth
from .client import GeminiNotebookClient, NotebookAPIError
from .config import MAX_FILE_BYTES, MAX_INLINE_TEXT_BYTES, Settings
from .doctor import format_doctor_report, run_doctor
from .ledger import (
    IngestionLedger,
    build_csv_manifest,
    build_notes_bundle,
)
from .links import page_key
from .models import (
    BatchIngestionResult,
    BatchItemOutcome,
    CompanionSourcesResult,
    DisplayName,
    InlineMarkdownSource,
    LinkedPage,
    LocalMarkdownSource,
    ManifestPublishResult,
    NotebookListResult,
    NotebookName,
    NotebookSummary,
    SimpleSourceCreatedResult,
    SingleDocumentResult,
    SourceListResult,
    SourceName,
    SourcePayload,
    SourceResource,
    SourceStatusResult,
    SourceSummary,
    UrlSource,
    ZoteroBatchItem,
    ZoteroItemOutcome,
    ZoteroItemsResult,
    ZoteroKey,
    ZoteroMetadata,
)
from .validation import (
    ValidationError,
    check_inline_notes_size,
    citekey_matches_source_name,
    format_display_name,
    load_notes,
    mime_types_compatible,
    resolve_local_file,
    sha256_file,
    verify_pdf_text_layer,
)
from .zotero import ResolvedItem, ZoteroError, ZoteroItemError, ZoteroLibrary

logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# Prevent httpx/httpcore from logging resumable upload session URLs (upload_id) at INFO.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("zotero_nb_mcp")

_FALLBACK_INSTRUCTIONS = """# Zotero Notebook Bridge Guardrails

- For papers in the user's Zotero library, call `contribute_zotero_items` with their 8-character item keys. The server reads the PDF path, metadata, highlights, and notes from the running Zotero, so do not copy them yourself.
- Pass only items the user chose. Never upload a whole collection by listing all its items unless the user explicitly asks for that.
- Set `include_linked_pages=true` only when the user wants the web pages linked in their notes as sources. Otherwise, mention the `linked_pages` found if they look useful.
- For other files, or when Zotero is not running, pass absolute local file paths to `contribute_zotero_batch` or `contribute_zotero_document`. Never read PDFs or large binary files into model context.
- Call `list_notebook_sources` before uploading to avoid redundant transfers and inspect existing citekeys.
- Prefer `contribute_zotero_batch` when ingesting 2 or more local documents so each batch's notes consolidate into one Markdown source and emit one full-ledger CSV manifest snapshot per batch (use `publish_csv_manifest=false` when you want to publish a snapshot later via `publish_ledger_manifest`).
- Require explicit user confirmation before setting `allow_scanned=true`, or adding a key to `allow_scanned_keys`, for PDFs rejected for lacking an OCR text layer.
- Never read, print, paste, commit, or upload OAuth tokens (`token.json`), `client_secret*.json`, or `.env` files.
"""

_FALLBACK_SYNC_SKILL = """# Zotero Notebook Sync

1. Call `list_notebooks` (create via `create_notebook` only when needed).
2. Call `list_notebook_sources(notebook_name="notebooks/...", force_refresh=True)` to diff existing sources.
3. For papers in Zotero, pass their item keys to `contribute_zotero_items`; it reads files, metadata, highlights, and notes from the running Zotero. Find keys with a Zotero search tool such as zotero-mcp, or ask the user. Set `include_linked_pages=true` only if the user wants the pages linked in their notes as sources.
4. For other files, use `contribute_zotero_batch` (2+) or `contribute_zotero_document` (1); for URLs/notes, use `upload_url_or_markdown`. With file paths, populate rich `ZoteroMetadata` (`citekey`, `zotero_key`, `title`, `authors`, `year`, `venue`, `doi`, `url`, `collections`, `tags`).
5. Never pass `allow_scanned=true` or `allow_scanned_keys` without explicit user confirmation.
6. Use `get_source_status` to poll processing state and `publish_ledger_manifest` to publish consolidated CSV/notes snapshots.
"""

_FALLBACK_SETUP_SKILL = """# Zotero Notebook Setup

1. Run `uv run --quiet --frozen --no-dev --project "<PLUGIN_ROOT>" zotero-nb-mcp --doctor`.
2. Save `ZOTERO_NB_ALLOWED_ROOTS`, `ZOTERO_NB_TOKEN_PATH`, and optional `ZOTERO_NB_GCP_PROJECT` to `~/.config/zotero-nb-mcp/.env` (mode 0600 on macOS/Linux).
3. Authenticate with `zotero-nb-mcp --auth` (Desktop OAuth) or `gcloud auth application-default login --scopes="https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/notebook"`.
4. Verify with `uv run --quiet --frozen --no-dev --project "<PLUGIN_ROOT>" zotero-nb-mcp --smoke-test`.
"""


def _load_bundled_doc(rel_path: str, fallback: str) -> str:
    candidate = Path(__file__).resolve().parents[2] / rel_path
    try:
        if candidate.is_file():
            text = candidate.read_text(encoding="utf-8").strip()
            if text:
                return text
    except OSError:
        pass
    return fallback.strip()


mcp = FastMCP(
    "zotero-gemini-notebook",
    instructions=_load_bundled_doc("rules/AGENTS.md", _FALLBACK_INSTRUCTIONS),
    mask_error_details=True,
)


@mcp.prompt(name="zotero_notebook_sync")
def prompt_zotero_notebook_sync() -> str:
    """Workflow guide for syncing local Zotero papers, metadata, and notes into Gemini Notebook."""
    return _load_bundled_doc("skills/zotero-notebook-sync/SKILL.md", _FALLBACK_SYNC_SKILL)


@mcp.prompt(name="zotero_notebook_setup")
def prompt_zotero_notebook_setup() -> str:
    """Setup, OAuth authentication, and troubleshooting guide for Zotero Notebook Bridge."""
    return _load_bundled_doc("skills/zotero-notebook-setup/SKILL.md", _FALLBACK_SETUP_SKILL)


_SHORT_TOOL_DEADLINE_S = 52.0
_MAX_PAGES_PER_ITEM = 3
_PAGE_CHECK_S = 12.0  # an unreachable page is reported a few seconds after it was added
_PAGE_POLL_INTERVAL_S = 2.0


def _configure_utf8_stream(stream: object) -> None:
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _acquire_lock_bounded(lock: threading.Lock, deadline: float, context: str) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise NotebookAPIError(f"Tool timeout budget exceeded before {context}.")
    if not lock.acquire(timeout=remaining):
        raise NotebookAPIError(f"Tool timeout budget exceeded waiting for lock before {context}.")


class LedgerError(RuntimeError):
    """Raised when the local SQLite ledger cannot be opened or queried."""


class _Runtime:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.auth = TokenManager(settings)
        self.client = GeminiNotebookClient(
            self.auth,
            max_writes_per_minute=settings.max_writes_per_minute,
            chunk_size=settings.chunk_size,
        )
        self._ledger_lock = threading.Lock()
        self._ledger: IngestionLedger | None = None
        self._nb_state_lock = threading.Lock()
        self._nb_locks: dict[str, threading.Lock] = {}
        self._nb_epochs: dict[str, int] = {}

    def _ensure_nb_state(self) -> tuple[threading.Lock, dict[str, threading.Lock], dict[str, int]]:
        with _runtime_lock:
            state_lock = getattr(self, "_nb_state_lock", None)
            if state_lock is None:
                state_lock = threading.Lock()
                self._nb_state_lock = state_lock
            nb_locks = getattr(self, "_nb_locks", None)
            if nb_locks is None:
                nb_locks = {}
                self._nb_locks = nb_locks
            nb_epochs = getattr(self, "_nb_epochs", None)
            if nb_epochs is None:
                nb_epochs = {}
                self._nb_epochs = nb_epochs
            return state_lock, nb_locks, nb_epochs

    def get_notebook_lock(self, notebook_name: str) -> threading.Lock:
        state_lock, nb_locks, _ = self._ensure_nb_state()
        with state_lock:
            lock = nb_locks.get(notebook_name)
            if lock is None:
                lock = threading.Lock()
                nb_locks[notebook_name] = lock
            return lock

    def get_notebook_epoch(self, notebook_name: str) -> int:
        state_lock, _, nb_epochs = self._ensure_nb_state()
        with state_lock:
            return nb_epochs.get(notebook_name, 0)

    def bump_notebook_epoch(self, notebook_name: str) -> int:
        state_lock, _, nb_epochs = self._ensure_nb_state()
        with state_lock:
            nxt = nb_epochs.get(notebook_name, 0) + 1
            nb_epochs[notebook_name] = nxt
            return nxt

    @property
    def ledger(self) -> IngestionLedger:
        lock = getattr(self, "_ledger_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._ledger_lock = lock
        with lock:
            if self._ledger is None:
                try:
                    self._ledger = IngestionLedger(self.settings.ledger_db_path)
                except (OSError, sqlite3.Error) as exc:
                    raise LedgerError(
                        f"Unable to open ledger DB at {self.settings.ledger_db_path}: {exc}"
                    ) from exc
            return self._ledger

    @ledger.setter
    def ledger(self, value: IngestionLedger) -> None:
        lock = getattr(self, "_ledger_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._ledger_lock = lock
        with lock:
            self._ledger = value

    def close(self) -> None:
        try:
            self.client.close()
        except Exception:
            pass
        lock = getattr(self, "_ledger_lock", None)
        if lock is not None:
            with lock:
                if self._ledger is not None:
                    try:
                        self._ledger.close()
                    except Exception:
                        pass
                    self._ledger = None


@dataclass(slots=True)
class _IngestOutcome:
    result: SingleDocumentResult
    notes_markdown: str | None = None
    metadata_json: dict | None = None
    notes_updated: bool = False
    metadata_updated: bool = False


_runtime_lock = threading.Lock()
_runtime: _Runtime | None = None


def _shutdown_runtime() -> None:
    global _runtime
    with _runtime_lock:
        if _runtime is not None:
            _runtime.close()
            _runtime = None


atexit.register(_shutdown_runtime)


def _get_runtime() -> _Runtime:
    global _runtime
    with _runtime_lock:
        if _runtime is None:
            try:
                settings = Settings()
            except PydanticValidationError as exc:
                raise AuthError(f"Invalid ZOTERO_NB_* configuration:\n{exc}") from exc
            if not settings.allowed_roots:
                logger.warning(
                    "ZOTERO_NB_ALLOWED_ROOTS is unset; local file uploads will be denied "
                    "until you configure it in ~/.config/zotero-nb-mcp/.env."
                )
            _runtime = _Runtime(settings)
        return _runtime


def _upload_csv_string(
    rt: _Runtime,
    notebook_name: str,
    display_name: str,
    csv_text: str,
    *,
    deadline: float | None = None,
) -> SourceResource:
    # Write raw UTF-8 bytes so Windows does not translate \r\n into \r\r\n.
    with tempfile.NamedTemporaryFile(mode="wb", suffix=".csv", delete=False) as tmp:
        tmp.write(csv_text.encode("utf-8"))
        tmp_path = Path(tmp.name)
    try:
        return rt.client.upload_file_resumable(
            notebook_name=notebook_name,
            file_path=tmp_path,
            mime_type="text/csv",
            display_name=display_name,
            file_size=tmp_path.stat().st_size,
            deadline=deadline,
        )
    finally:
        tmp_path.unlink(missing_ok=True)


def _upload_markdown_content(
    rt: _Runtime,
    notebook_name: str,
    display_name: str,
    content: str,
    *,
    deadline: float | None = None,
) -> SourceResource:
    encoded = content.encode("utf-8")
    if len(encoded) <= MAX_INLINE_TEXT_BYTES:
        return rt.client.create_text_source(
            notebook_name,
            display_name,
            content,
            mime_type="text/markdown",
            deadline=deadline,
        )
    if len(encoded) > MAX_FILE_BYTES:
        raise ValidationError(
            f"Markdown content is {len(encoded):,} bytes, exceeding the "
            f"{MAX_FILE_BYTES:,}-byte upload limit."
        )
    with tempfile.NamedTemporaryFile(mode="wb", suffix=".md", delete=False) as tmp:
        tmp.write(encoded)
        tmp_path = Path(tmp.name)
    try:
        return rt.client.upload_file_resumable(
            notebook_name=notebook_name,
            file_path=tmp_path,
            mime_type="text/markdown",
            display_name=display_name,
            file_size=len(encoded),
            deadline=deadline,
        )
    finally:
        tmp_path.unlink(missing_ok=True)


def _metadata_differs(existing_record: dict[str, Any], metadata_json: dict[str, Any]) -> bool:
    for field in (
        "citekey",
        "zotero_key",
        "title",
        "year",
        "venue",
        "doi",
        "url",
        "display_name_override",
    ):
        inc = metadata_json.get(field)
        if inc is None:
            continue
        inc_str = str(inc).strip()
        if not inc_str:
            continue
        prev = existing_record.get(field)
        prev_str = str(prev).strip() if prev is not None else ""
        if field == "zotero_key":
            if inc_str.upper() != prev_str.upper():
                return True
        elif inc_str != prev_str:
            return True

    for field in ("authors", "collections", "tags"):
        inc_list = metadata_json.get(field)
        if not isinstance(inc_list, list) or not inc_list:
            continue
        prev_raw = existing_record.get(field)
        prev_list: list[Any] = []
        if isinstance(prev_raw, list):
            prev_list = prev_raw
        elif isinstance(prev_raw, str) and prev_raw.strip():
            try:
                parsed = json.loads(prev_raw)
                if isinstance(parsed, list):
                    prev_list = parsed
            except json.JSONDecodeError:
                prev_list = []
        if inc_list != prev_list:
            return True

    return False


def _find_remote_duplicate(
    active_remote_sources: list[SourceResource],
    display_name: str,
    metadata: ZoteroMetadata,
    mime_type: str,
    override_source_names: set[str] | None = None,
) -> SourceResource | None:
    target = " ".join(display_name.split()).lower()
    has_override = bool(metadata.display_name_override)
    has_strong_id = bool(metadata.citekey or metadata.zotero_key or has_override)
    for src in active_remote_sources:
        if not mime_types_compatible(mime_type, src.mime_type, src.display_name):
            continue
        existing_name = " ".join((src.display_name or "").split())
        if has_override:
            if existing_name.lower() == target:
                return src
            continue
        if override_source_names and src.name in override_source_names:
            continue
        if metadata.citekey and citekey_matches_source_name(metadata.citekey, existing_name):
            return src
        if metadata.zotero_key and citekey_matches_source_name(metadata.zotero_key, existing_name):
            return src
        if has_strong_id and existing_name.lower() == target:
            return src
    return None


def _ingest_single_file(
    rt: _Runtime,
    *,
    notebook_name: str,
    file_path: str,
    metadata: ZoteroMetadata,
    notes_markdown: str | None,
    notes_path: str | None,
    allow_scanned: bool,
    force_reupload: bool,
    remote_sources: list[SourceResource],
    deadline: float | None = None,
) -> _IngestOutcome:
    # Ensure the ledger is openable BEFORE committing an upload to prevent duplicates on retry.
    ledger = rt.ledger

    denied = rt.settings.sensitive_paths()
    lex_roots = rt.settings.lexical_allowed_roots()
    resolved, size, mime = resolve_local_file(
        file_path,
        rt.settings.allowed_roots,
        denied_paths=denied,
        lexical_roots=lex_roots,
    )
    notes = load_notes(
        notes_markdown,
        notes_path,
        rt.settings.allowed_roots,
        denied_paths=denied,
        lexical_roots=lex_roots,
    )

    display_name = format_display_name(
        resolved,
        citekey=metadata.citekey,
        title=metadata.title,
        override=metadata.display_name_override,
        zotero_key=metadata.zotero_key,
    )
    digest = sha256_file(resolved)
    meta_json = metadata.model_dump(mode="json")

    active_remote = [s for s in remote_sources if s.state not in ("FAILED", "DELETING")]
    active_remote_names = {s.name for s in active_remote}

    # Run dedup BEFORE OCR validation so already-uploaded scanned PDFs skip cleanly.
    if not force_reupload:
        local_dup = ledger.find_duplicate(
            notebook_name,
            digest,
            metadata.citekey,
            zotero_key=metadata.zotero_key,
            mime_type=mime,
            display_name_override=metadata.display_name_override,
            active_source_names=active_remote_names,
        )
        if local_dup:
            rec = local_dup["record"]
            same_item = local_dup.get("same_item", True)
            if not same_item:
                dup_ledger_error: str | None = None
                try:
                    ledger.record(
                        notebook_name=notebook_name,
                        sha256=digest,
                        display_name=display_name,
                        source_name=rec["source_name"],
                        file_path=str(resolved),
                        mime_type=mime,
                        size_bytes=size,
                        metadata=meta_json,
                        notes_markdown=notes,
                        supersede_citekey=False,
                    )
                except (LedgerError, sqlite3.Error) as exc:
                    dup_ledger_error = str(exc)
                    logger.warning("Could not record shared-file item in ledger: %s", exc)
                return _IngestOutcome(
                    result=SingleDocumentResult(
                        status="skipped_duplicate",
                        match_type="local_ledger_sha256",
                        display_name=display_name,
                        source_name=rec["source_name"],
                        sha256=digest,
                        notes_captured=bool(notes and dup_ledger_error is None),
                        ledger_error=dup_ledger_error,
                    ),
                    notes_markdown=notes,
                    metadata_json=meta_json,
                    notes_updated=bool(notes and dup_ledger_error is None),
                    metadata_updated=(dup_ledger_error is None),
                )

            existing_notes = (rec.get("notes_markdown") or "").strip()
            notes_changed = bool(notes and notes != existing_notes)
            meta_changed = _metadata_differs(rec, meta_json)
            notes_stored = bool(existing_notes)
            dup_ledger_error = None
            if notes_changed or meta_changed:
                record_meta = dict(meta_json)
                if not record_meta.get("citekey") and not record_meta.get("zotero_key"):
                    record_meta["citekey"] = rec.get("citekey")
                    record_meta["zotero_key"] = rec.get("zotero_key")
                    if not record_meta.get("display_name_override"):
                        record_meta["display_name_override"] = rec.get("display_name_override")
                # Preserve the recorded sha256/file_path/size for citekey/zotero_key hits so
                # v2 metadata/notes never masquerade as v1's exact file hash.
                try:
                    ledger.record(
                        notebook_name=notebook_name,
                        sha256=rec["sha256"],
                        display_name=rec["display_name"],
                        source_name=rec["source_name"],
                        file_path=rec["file_path"],
                        mime_type=rec["mime_type"],
                        size_bytes=rec["size_bytes"],
                        metadata=record_meta,
                        notes_markdown=notes,
                        supersede_citekey=False,
                    )
                    if notes_changed:
                        notes_stored = True
                except (LedgerError, sqlite3.Error) as exc:
                    if notes_changed:
                        notes_stored = False
                    dup_ledger_error = str(exc)
                    logger.warning("Could not update metadata/notes in ledger: %s", exc)
            return _IngestOutcome(
                result=SingleDocumentResult(
                    status="skipped_duplicate",
                    match_type=f"local_ledger_{local_dup['reason']}",
                    display_name=rec["display_name"],
                    source_name=rec["source_name"],
                    sha256=digest,
                    notes_captured=notes_stored,
                    ledger_error=dup_ledger_error,
                ),
                notes_markdown=notes,
                metadata_json=meta_json,
                notes_updated=bool(notes_changed and dup_ledger_error is None),
                metadata_updated=bool((notes_changed or meta_changed) and dup_ledger_error is None),
            )

        override_source_names = {
            r["source_name"]
            for r in ledger.get_all(notebook_name)
            if r.get("display_name_override")
        }
        remote_dup = _find_remote_duplicate(
            active_remote,
            display_name,
            metadata,
            mime,
            override_source_names=override_source_names,
        )
        if remote_dup:
            notes_stored = bool(notes)
            dup_ledger_error = None
            try:
                ledger.record(
                    notebook_name=notebook_name,
                    sha256=digest,
                    display_name=remote_dup.display_name or display_name,
                    source_name=remote_dup.name,
                    file_path=str(resolved),
                    mime_type=mime,
                    size_bytes=size,
                    metadata=meta_json,
                    notes_markdown=notes,
                    supersede_citekey=True,
                )
            except (LedgerError, sqlite3.Error) as exc:
                logger.warning("Could not upsert remote duplicate in ledger: %s", exc)
                notes_stored = False
                dup_ledger_error = str(exc)
            return _IngestOutcome(
                result=SingleDocumentResult(
                    status="skipped_duplicate",
                    match_type="remote_list_sources",
                    display_name=remote_dup.display_name,
                    source_name=remote_dup.name,
                    sha256=digest,
                    notes_captured=notes_stored,
                    ledger_error=dup_ledger_error,
                ),
                notes_markdown=notes,
                metadata_json=meta_json,
                notes_updated=bool(notes and dup_ledger_error is None),
                metadata_updated=(dup_ledger_error is None),
            )

    if mime == "application/pdf" and not allow_scanned:
        verify_pdf_text_layer(
            resolved,
            sample_pages=rt.settings.pdf_check_pages,
            min_chars=rt.settings.pdf_min_chars,
        )

    preexisting_names = {s.name for s in remote_sources}
    uploaded = rt.client.upload_file_resumable(
        notebook_name=notebook_name,
        file_path=resolved,
        mime_type=mime,
        display_name=display_name,
        file_size=size,
        deadline=deadline,
        existing_source_names=preexisting_names,
        resume_key=digest,
    )
    # Record in remote_sources immediately so later items in the same call see it even if ledger fails.
    remote_sources.append(uploaded)
    rt.bump_notebook_epoch(notebook_name)

    ledger_error: str | None = None
    try:
        ledger.record(
            notebook_name=notebook_name,
            sha256=digest,
            display_name=display_name,
            source_name=uploaded.name,
            file_path=str(resolved),
            mime_type=mime,
            size_bytes=size,
            metadata=meta_json,
            notes_markdown=notes,
            supersede_citekey=True,
        )
    except (LedgerError, sqlite3.Error) as exc:
        ledger_error = str(exc)
        logger.warning(
            "Uploaded %s as %s, but failed to record in ledger: %s",
            display_name,
            uploaded.name,
            exc,
        )

    return _IngestOutcome(
        result=SingleDocumentResult(
            status="uploaded",
            display_name=display_name,
            source_name=uploaded.name,
            state=uploaded.state,
            mime_type=mime,
            size_bytes=size,
            sha256=digest,
            notes_captured=bool(notes and ledger_error is None),
            ledger_error=ledger_error,
        ),
        notes_markdown=notes,
        metadata_json=meta_json,
        notes_updated=bool(notes and ledger_error is None),
        metadata_updated=True,
    )


def _ingest_batch(
    rt: _Runtime,
    *,
    notebook_name: str,
    items: list[ZoteroBatchItem],
    batch_label: str | None,
    publish_csv_manifest: bool,
    publish_notes_bundle: bool,
    force_reupload: bool,
    deadline: float,
) -> BatchIngestionResult:
    """Upload the items in order, with one outcome each, then publish the companion sources."""
    nb_lock = rt.get_notebook_lock(notebook_name)
    remote_sources: list[SourceResource] | None = None
    seen_epoch = -1

    label = "_".join((batch_label or "").strip().split()) or datetime.now(UTC).strftime(
        "%Y%m%d_%H%M"
    )

    reserved_companions = int(bool(publish_csv_manifest)) + int(bool(publish_notes_bundle))
    outcomes: list[BatchItemOutcome] = []
    notes_entries: list[dict] = []
    uploaded_count = 0
    ledger_updated_count = 0
    abort_reason: str | None = None

    for item in items:
        if abort_reason is not None:
            outcomes.append(
                BatchItemOutcome(
                    file_path=item.file_path,
                    status="failed",
                    error=abort_reason,
                )
            )
            continue
        remaining_s = deadline - time.monotonic()
        est_companion_wait = (
            rt.client.estimate_write_wait(reserved_companions + 1)
            if reserved_companions > 0
            else 0.0
        )
        if remaining_s < max(10.0, est_companion_wait + 8.0):
            abort_reason = (
                "Batch time/rate-limit budget reserved for companion sources; "
                "re-run for remaining items."
            )
            outcomes.append(
                BatchItemOutcome(
                    file_path=item.file_path,
                    status="failed",
                    error=abort_reason,
                )
            )
            continue
        item_deadline = deadline - (
            max(8.0, est_companion_wait + 8.0) if reserved_companions > 0 else 0.0
        )
        try:
            _acquire_lock_bounded(nb_lock, item_deadline, f"ingesting {item.file_path}")
            try:
                cur_epoch = rt.get_notebook_epoch(notebook_name)
                if remote_sources is None or cur_epoch != seen_epoch:
                    remote_sources = rt.client.list_sources(
                        notebook_name, force_refresh=True, deadline=item_deadline
                    )
                    seen_epoch = rt.get_notebook_epoch(notebook_name)
                ingested = _ingest_single_file(
                    rt,
                    notebook_name=notebook_name,
                    file_path=item.file_path,
                    metadata=item.metadata,
                    notes_markdown=item.notes_markdown,
                    notes_path=item.notes_path,
                    allow_scanned=item.allow_scanned,
                    force_reupload=force_reupload,
                    remote_sources=remote_sources,
                    deadline=item_deadline,
                )
                seen_epoch = rt.get_notebook_epoch(notebook_name)
            finally:
                nb_lock.release()
            r = ingested.result
            if r.status == "uploaded":
                uploaded_count += 1
                ledger_updated_count += 1
            elif ingested.notes_updated or ingested.metadata_updated:
                ledger_updated_count += 1
            if (
                (r.status == "uploaded" or ingested.notes_updated)
                and ingested.notes_markdown
                and ingested.metadata_json is not None
            ):
                meta = ingested.metadata_json
                notes_entries.append(
                    {
                        "citekey": meta.get("citekey"),
                        "display_name": r.display_name,
                        "title": meta.get("title"),
                        "authors": meta.get("authors"),
                        "year": meta.get("year"),
                        "doi": meta.get("doi"),
                        "notes_markdown": ingested.notes_markdown,
                    }
                )
            outcomes.append(
                BatchItemOutcome(
                    file_path=item.file_path,
                    status=r.status,
                    display_name=r.display_name,
                    source_name=r.source_name,
                    state=r.state,
                    match_type=r.match_type,
                    mime_type=r.mime_type,
                    size_bytes=r.size_bytes,
                    sha256=r.sha256,
                    notes_captured=r.notes_captured,
                    error=r.ledger_error,
                )
            )
        except AuthError as exc:
            abort_reason = f"Stopped batch due to authentication error: {exc}"
            outcomes.append(
                BatchItemOutcome(
                    file_path=item.file_path,
                    status="failed",
                    error=str(exc),
                )
            )
        except Exception as exc:
            outcomes.append(
                BatchItemOutcome(
                    file_path=item.file_path,
                    status="failed",
                    error=str(exc),
                )
            )

    companions = CompanionSourcesResult()
    if publish_notes_bundle and notes_entries:
        bundle = build_notes_bundle(notes_entries, heading=f"Zotero Notes — {label}")
        if bundle:
            try:
                src = _upload_markdown_content(
                    rt,
                    notebook_name,
                    display_name=f"zotero_notes_{label}.md",
                    content=bundle,
                    deadline=deadline,
                )
                companions.notes_source_name = src.name
            except (
                ValidationError,
                AuthError,
                NotebookAPIError,
                httpx.HTTPError,
                OSError,
            ) as exc:
                companions.notes_error = (
                    f"{exc} (Call publish_ledger_manifest with include_all_notes=true "
                    "to publish notes later.)"
                )

    if ledger_updated_count > 0 and publish_csv_manifest:
        try:
            if remote_sources is None:
                remote_sources = rt.client.list_sources(
                    notebook_name, force_refresh=True, deadline=deadline
                )
            active_remote_names = {
                s.name for s in remote_sources if s.state not in ("FAILED", "DELETING")
            }
            rows = [
                row
                for row in rt.ledger.get_all(notebook_name)
                if row["source_name"] in active_remote_names
            ]
            if rows:
                src = _upload_csv_string(
                    rt,
                    notebook_name=notebook_name,
                    display_name=f"zotero_index_{label}.csv",
                    csv_text=build_csv_manifest(rows),
                    deadline=deadline,
                )
                companions.manifest_source_name = src.name
        except (
            AuthError,
            NotebookAPIError,
            LedgerError,
            sqlite3.Error,
            httpx.HTTPError,
            OSError,
        ) as exc:
            companions.manifest_error = (
                f"{exc} (Call publish_ledger_manifest to publish the CSV manifest later.)"
            )

    return BatchIngestionResult(
        notebook_name=notebook_name,
        batch_label=label,
        uploaded=uploaded_count,
        skipped=sum(1 for o in outcomes if o.status == "skipped_duplicate"),
        failed=sum(1 for o in outcomes if o.status == "failed"),
        companion_sources=companions,
        items=outcomes,
    )


def _pages_by_address(sources: list[SourceResource]) -> dict[str, SourceResource]:
    """Index sources by the address at the start of their name, which is how pages are recognised.

    Of several sources with one address, a ready one counts before one in progress or failed.
    """
    ordered = sorted(sources, key=lambda s: (s.state != "FAILED", s.state == "ACTIVE"))
    return {page_key(s.display_name or ""): s for s in ordered if s.state != "DELETING"}


def _page_error(source: SourceResource) -> str:
    return str((source.error or {}).get("message") or "Gemini Notebook rejected this page.")


def _add_linked_pages(
    rt: _Runtime,
    notebook_name: str,
    wanted: list[tuple[LinkedPage, str]],
    *,
    retry_failed: bool,
    deadline: float,
) -> None:
    """Add pages, each given with the ID of its paper, and record the results in them.

    Never raises: the papers are already uploaded, and their results must reach the caller.
    """
    nb_lock = rt.get_notebook_lock(notebook_name)
    known: dict[str, SourceResource] = {}
    added: dict[str, SourceResource] = {}  # by this call, which never adds a page twice
    seen_epoch = -1
    stop_reason: str | None = None
    for page, paper_id in wanted:
        if stop_reason:
            page.status, page.error = "failed", stop_reason
            continue
        key = page_key(page.url)
        try:
            # One turn per page, so that other calls can use the notebook in between.
            _acquire_lock_bounded(nb_lock, deadline, "adding linked pages")
            try:
                epoch = rt.get_notebook_epoch(notebook_name)
                if epoch != seen_epoch:
                    known = _pages_by_address(
                        rt.client.list_sources(notebook_name, force_refresh=True, deadline=deadline)
                    )
                    seen_epoch = epoch
                source = added.get(key) or known.get(key)
                if source and not (source.state == "FAILED" and retry_failed and key not in added):
                    page.source_name, page.state = source.name, source.state
                    page.status = "already_present"
                    if source.state == "FAILED":
                        page.status = "failed"
                        page.error = (
                            _page_error(source)
                            if key in added
                            else "Gemini Notebook could not read this page earlier. The failed "
                            "source can be removed in Gemini Notebook; force_reupload=true tries "
                            "again."
                        )
                    continue
                try:
                    # The address comes first: a name starting with the citekey would make the
                    # page look like the paper itself.
                    source = rt.client.create_web_source(
                        notebook_name,
                        page.url,
                        f"{key} — linked from {paper_id}",
                        deadline=deadline,
                    )
                except AuthError as exc:
                    stop_reason = f"Stopped adding pages due to authentication error: {exc}"
                    page.status, page.error = "failed", stop_reason
                    continue
                except Exception as exc:
                    page.status, page.error = "failed", str(exc)
                    continue
                page.status, page.source_name, page.state = "added", source.name, source.state
                if source.state == "FAILED":
                    page.status, page.error = "failed", _page_error(source)
                added[key] = source
                rt.bump_notebook_epoch(notebook_name)
                seen_epoch += 1  # if others changed the notebook too, this differs from the epoch
            finally:
                nb_lock.release()
        except Exception as exc:
            stop_reason = str(exc) or type(exc).__name__
            if page.status == "found":
                page.status, page.error = "failed", stop_reason

    check_until = min(deadline, time.monotonic() + _PAGE_CHECK_S)
    while pending := [page for page, _ in wanted if page.state == "PROCESSING"]:
        try:
            sources = rt.client.list_sources(notebook_name, force_refresh=True, deadline=deadline)
        except Exception as exc:
            logger.warning("Could not check the added pages: %s", exc)
            return
        by_name = {s.name: s for s in sources}
        for page in pending:
            if source := by_name.get(page.source_name or ""):
                page.state = source.state
                if source.state == "FAILED":
                    page.status = "failed"
                    page.error = _page_error(source)
        settled = all(page.state != "PROCESSING" for page in pending)
        if settled or time.monotonic() + _PAGE_POLL_INTERVAL_S > check_until:
            return
        time.sleep(_PAGE_POLL_INTERVAL_S)


@mcp.tool(
    timeout=60,
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def list_notebooks() -> NotebookListResult:
    """List all Gemini Notebooks accessible to the authenticated personal account."""
    try:
        rt = _get_runtime()
        deadline = time.monotonic() + _SHORT_TOOL_DEADLINE_S
        notebooks = rt.client.list_notebooks(deadline=deadline)
        return NotebookListResult(
            count=len(notebooks),
            notebooks=[
                NotebookSummary(name=n.name, display_name=n.display_name) for n in notebooks
            ],
        )
    except (AuthError, NotebookAPIError, httpx.HTTPError) as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    timeout=60,
    annotations={"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
)
def create_notebook(display_name: DisplayName) -> NotebookSummary:
    """Create a new topic-scoped Gemini Notebook."""
    try:
        rt = _get_runtime()
        deadline = time.monotonic() + _SHORT_TOOL_DEADLINE_S
        nb = rt.client.create_notebook(display_name, deadline=deadline)
        return NotebookSummary(name=nb.name, display_name=nb.display_name)
    except (AuthError, NotebookAPIError, httpx.HTTPError) as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    timeout=60,
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def list_notebook_sources(
    notebook_name: NotebookName,
    force_refresh: bool = True,
) -> SourceListResult:
    """List existing sources in a Gemini Notebook so agents can diff before uploading."""
    try:
        rt = _get_runtime()
        deadline = time.monotonic() + _SHORT_TOOL_DEADLINE_S
        sources = rt.client.list_sources(
            notebook_name, force_refresh=force_refresh, deadline=deadline
        )
        return SourceListResult(
            notebook_name=notebook_name,
            count=len(sources),
            sources=[
                SourceSummary(
                    name=s.name,
                    display_name=s.display_name,
                    state=s.state,
                    mime_type=s.mime_type,
                    create_time=s.create_time,
                )
                for s in sources
            ],
        )
    except (AuthError, NotebookAPIError, httpx.HTTPError) as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    timeout=60,
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def get_source_status(source_name: SourceName) -> SourceStatusResult:
    """Check processing status (PROCESSING, ACTIVE, FAILED, DELETING) for a source."""
    try:
        rt = _get_runtime()
        deadline = time.monotonic() + _SHORT_TOOL_DEADLINE_S
        src = rt.client.get_source(source_name, deadline=deadline)
        return SourceStatusResult(
            name=src.name,
            display_name=src.display_name,
            state=src.state,
            mime_type=src.mime_type,
            error=src.error,
        )
    except (AuthError, NotebookAPIError, httpx.HTTPError) as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    timeout=None,
    annotations={"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
)
def contribute_zotero_document(
    notebook_name: NotebookName,
    file_path: str,
    metadata: ZoteroMetadata,
    notes_markdown: str | None = None,
    notes_path: str | None = None,
    allow_scanned: bool = False,
    force_reupload: bool = False,
    upload_notes_separately: bool = False,
    wait_for_active: bool = False,
) -> SingleDocumentResult:
    """Upload one local Zotero document by path (up to 200 MiB) with dedup and OCR check.

    Metadata is recorded in the local SQLite ledger (including remote duplicate hits) so
    you can publish consolidated CSV manifests and notes bundles via publish_ledger_manifest.
    """
    try:
        item = ZoteroBatchItem(
            file_path=file_path,
            metadata=metadata,
            notes_markdown=notes_markdown,
            notes_path=notes_path,
            allow_scanned=allow_scanned,
        )
    except PydanticValidationError as exc:
        raise ToolError(str(exc)) from exc

    try:
        rt = _get_runtime()
        deadline = time.monotonic() + rt.settings.upload_timeout_seconds
        nb_lock = rt.get_notebook_lock(notebook_name)
        _acquire_lock_bounded(nb_lock, deadline, f"ingesting {item.file_path}")
        try:
            remote_sources = rt.client.list_sources(
                notebook_name, force_refresh=True, deadline=deadline
            )
            outcome = _ingest_single_file(
                rt,
                notebook_name=notebook_name,
                file_path=item.file_path,
                metadata=item.metadata,
                notes_markdown=item.notes_markdown,
                notes_path=item.notes_path,
                allow_scanned=item.allow_scanned,
                force_reupload=force_reupload,
                remote_sources=remote_sources,
                deadline=deadline,
            )
        finally:
            nb_lock.release()
        res = outcome.result
    except (
        ValidationError,
        AuthError,
        NotebookAPIError,
        LedgerError,
        sqlite3.Error,
        httpx.HTTPError,
        OSError,
    ) as exc:
        raise ToolError(str(exc)) from exc

    # Run follow-up steps outside the main upload try so failures never discard the outcome.
    if upload_notes_separately and outcome.notes_markdown:
        ck = item.metadata.citekey or item.metadata.zotero_key or Path(item.file_path).stem
        try:
            note_src = _upload_markdown_content(
                rt,
                notebook_name,
                display_name=f"zotero_notes_{ck}.md",
                content=build_notes_bundle(
                    [
                        {
                            "citekey": ck,
                            "title": item.metadata.title,
                            "authors": item.metadata.authors,
                            "year": item.metadata.year,
                            "doi": item.metadata.doi,
                            "notes_markdown": outcome.notes_markdown,
                        }
                    ],
                    heading=f"Zotero Notes — {ck}",
                )
                or outcome.notes_markdown,
                deadline=deadline,
            )
            res.notes_source_name = note_src.name
        except (ValidationError, AuthError, NotebookAPIError, httpx.HTTPError, OSError) as exc:
            res.notes_error = str(exc)

    if wait_for_active and res.source_name:
        try:
            polled = rt.client.wait_for_source(res.source_name, deadline=deadline)
            res.state = polled.state
            res.error = polled.error
        except (AuthError, NotebookAPIError, httpx.HTTPError) as exc:
            res.status_error = str(exc)

    return res


@mcp.tool(
    timeout=None,
    annotations={"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
)
def contribute_zotero_batch(
    notebook_name: NotebookName,
    items: list[ZoteroBatchItem],
    batch_label: str | None = None,
    publish_csv_manifest: bool = True,
    publish_notes_bundle: bool = True,
    force_reupload: bool = False,
) -> BatchIngestionResult:
    """Ingest a curated batch of local Zotero documents in one call.

    Performs SHA-256 + remote deduplication, OCR checks for new PDFs, and rate-limited
    resumable uploads. Consolidates this batch's notes into one Markdown source and
    publishes a full-ledger CSV manifest snapshot (one of each per call).
    """
    if not items:
        raise ToolError("items cannot be empty.")

    try:
        rt = _get_runtime()
        deadline = time.monotonic() + rt.settings.upload_timeout_seconds
    except AuthError as exc:
        raise ToolError(str(exc)) from exc

    return _ingest_batch(
        rt,
        notebook_name=notebook_name,
        items=items,
        batch_label=batch_label,
        publish_csv_manifest=publish_csv_manifest,
        publish_notes_bundle=publish_notes_bundle,
        force_reupload=force_reupload,
        deadline=deadline,
    )


@mcp.tool(
    timeout=None,
    annotations={"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
)
def contribute_zotero_items(
    notebook_name: NotebookName,
    item_keys: Annotated[list[ZoteroKey], Field(min_length=1)],
    include_highlights: bool = True,
    include_notes: bool = True,
    include_imported_notes: bool = False,
    include_linked_pages: bool = False,
    allow_scanned_keys: list[ZoteroKey] | None = None,
    batch_label: str | None = None,
    publish_csv_manifest: bool = True,
    publish_notes_bundle: bool = True,
    force_reupload: bool = False,
) -> ZoteroItemsResult:
    """Upload chosen papers by Zotero item key; the running Zotero supplies everything else.

    Looks up each item's PDF, metadata, highlights, and attached notes in the user's personal
    library, then uploads like contribute_zotero_batch. Pass keys of individual items, not
    collections. If an item has several PDFs, the error lists their attachment keys; pass the one
    the user wants. Add a key to allow_scanned_keys only after the user approved uploading that
    scanned PDF.

    Notes that Zotero added on import, such as arXiv comments, are left out and counted in
    imported_notes_skipped. Links in notes to project pages, code, or videos are listed in
    linked_pages. Set include_linked_pages only if the user wants them as sources of their own.
    """
    keys = list(dict.fromkeys(item_keys))
    allow_scanned = set(allow_scanned_keys or ())
    if unknown := sorted(allow_scanned.difference(keys)):
        raise ToolError(f"allow_scanned_keys must also be in item_keys: {', '.join(unknown)}")

    try:
        rt = _get_runtime()
        deadline = time.monotonic() + rt.settings.upload_timeout_seconds
    except AuthError as exc:
        raise ToolError(str(exc)) from exc

    found: dict[str, ResolvedItem] = {}
    outcomes: dict[str, ZoteroItemOutcome] = {}
    try:
        with ZoteroLibrary() as library:
            for key in keys:
                try:
                    item = library.resolve(
                        key,
                        include_highlights=include_highlights,
                        include_notes=include_notes,
                        include_imported_notes=include_imported_notes,
                    )
                except ZoteroItemError as exc:
                    outcomes[key] = ZoteroItemOutcome(item_key=key, status="failed", error=str(exc))
                    continue
                item.allow_scanned = key in allow_scanned
                found[key] = item
    except ZoteroError as exc:
        raise ToolError(
            f"{exc} Nothing was uploaded. Without Zotero, pass file paths to "
            "contribute_zotero_batch instead."
        ) from exc

    batch = _ingest_batch(
        rt,
        notebook_name=notebook_name,
        items=[*found.values()],
        batch_label=batch_label,
        publish_csv_manifest=publish_csv_manifest,
        publish_notes_bundle=publish_notes_bundle,
        force_reupload=force_reupload,
        deadline=deadline,
    )
    wanted_pages: list[tuple[LinkedPage, str]] = []
    for (key, item), outcome in zip(found.items(), batch.items, strict=True):
        pages = [LinkedPage(url=url) for url in item.page_links]
        outcomes[key] = ZoteroItemOutcome(
            item_key=key,
            imported_notes_skipped=item.imported_notes_skipped,
            linked_pages=pages,
            **outcome.model_dump(),
        )
        if include_linked_pages and outcome.status != "failed":
            paper_id = item.metadata.citekey or item.metadata.zotero_key or key
            wanted_pages += [(page, paper_id) for page in pages[:_MAX_PAGES_PER_ITEM]]
        if outcome.error and "allow_scanned=true" in outcome.error:
            outcomes[key].error = outcome.error.replace(
                "allow_scanned=true", f'allow_scanned_keys=["{key}"]'
            )
    if wanted_pages:
        # After the papers, so that pages never use up their time or write allowance.
        _add_linked_pages(
            rt, notebook_name, wanted_pages, retry_failed=force_reupload, deadline=deadline
        )
    return ZoteroItemsResult(
        **batch.model_dump(exclude={"items", "failed"}),
        failed=sum(1 for o in outcomes.values() if o.status == "failed"),
        items=[outcomes[key] for key in keys],
    )


@mcp.tool(
    timeout=None,
    annotations={"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
)
def publish_ledger_manifest(
    notebook_name: NotebookName,
    label: str | None = None,
    include_all_notes: bool = False,
) -> ManifestPublishResult:
    """Upload a consolidated bibliography CSV snapshot (and optional notes bundle) from the local ledger."""
    try:
        rt = _get_runtime()
        deadline = time.monotonic() + rt.settings.upload_timeout_seconds
        all_rows = rt.ledger.get_all(notebook_name)
        if not all_rows:
            raise ToolError(f"No ledger entries recorded yet for {notebook_name}.")

        remote_sources = rt.client.list_sources(
            notebook_name, force_refresh=True, deadline=deadline
        )
        active_remote_names = {
            s.name for s in remote_sources if s.state not in ("FAILED", "DELETING")
        }
        rows = [r for r in all_rows if r["source_name"] in active_remote_names]
        if not rows:
            raise ToolError(f"No active remote sources match the local ledger for {notebook_name}.")

        tag = "_".join((label or "").strip().split()) or datetime.now(UTC).strftime("%Y%m%d_%H%M")
        manifest_src = _upload_csv_string(
            rt,
            notebook_name=notebook_name,
            display_name=f"zotero_index_{tag}.csv",
            csv_text=build_csv_manifest(rows),
            deadline=deadline,
        )
    except (
        AuthError,
        NotebookAPIError,
        LedgerError,
        sqlite3.Error,
        httpx.HTTPError,
        OSError,
    ) as exc:
        raise ToolError(str(exc)) from exc

    notes_source_name: str | None = None
    notes_error: str | None = None
    if include_all_notes:
        bundle = build_notes_bundle(rows, heading=f"Zotero Notes Snapshot — {tag}")
        if bundle:
            try:
                notes_src = _upload_markdown_content(
                    rt,
                    notebook_name,
                    display_name=f"zotero_notes_{tag}.md",
                    content=bundle,
                    deadline=deadline,
                )
                notes_source_name = notes_src.name
            except (
                ValidationError,
                AuthError,
                NotebookAPIError,
                httpx.HTTPError,
                OSError,
            ) as exc:
                notes_error = str(exc)

    return ManifestPublishResult(
        notebook_name=notebook_name,
        entry_count=len(rows),
        manifest_source_name=manifest_src.name,
        notes_source_name=notes_source_name,
        notes_error=notes_error,
    )


@mcp.tool(
    timeout=60,
    annotations={"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
)
def upload_url_or_markdown(
    notebook_name: NotebookName,
    display_name: DisplayName,
    source: SourcePayload,
) -> SimpleSourceCreatedResult:
    """Add an open-access PDF/web/YouTube URL, inline Markdown, or local Markdown file via CreateSource."""
    deadline = time.monotonic() + _SHORT_TOOL_DEADLINE_S
    try:
        rt = _get_runtime()
        if isinstance(source, UrlSource):
            src = rt.client.create_web_source(
                notebook_name, str(source.url), display_name, deadline=deadline
            )
        elif isinstance(source, InlineMarkdownSource):
            check_inline_notes_size(source.content)
            src = _upload_markdown_content(
                rt,
                notebook_name,
                display_name,
                source.content,
                deadline=deadline,
            )
        else:
            assert isinstance(source, LocalMarkdownSource)
            content = load_notes(
                None,
                source.path,
                rt.settings.allowed_roots,
                denied_paths=rt.settings.sensitive_paths(),
                lexical_roots=rt.settings.lexical_allowed_roots(),
            )
            if not content:
                raise ToolError("Markdown file is empty.")
            src = _upload_markdown_content(
                rt,
                notebook_name,
                display_name,
                content,
                deadline=deadline,
            )

        return SimpleSourceCreatedResult(
            source_name=src.name,
            display_name=src.display_name,
            state=src.state,
        )
    except (ValidationError, AuthError, NotebookAPIError, httpx.HTTPError, OSError) as exc:
        raise ToolError(str(exc)) from exc


def main() -> None:
    _configure_utf8_stream(sys.stderr)
    parser = argparse.ArgumentParser(description="Zotero -> Gemini Notebook FastMCP server")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--auth",
        action="store_true",
        help="Run interactive OAuth 2.0 flow and save refresh token locally.",
    )
    mode.add_argument(
        "--smoke-test",
        action="store_true",
        help="Verify credentials by calling list_notebooks() and exiting.",
    )
    mode.add_argument(
        "--doctor",
        action="store_true",
        help="Print secret-free local Zotero, config, and auth diagnostics and exit.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Format --doctor output as JSON.",
    )
    args = parser.parse_args()

    try:
        settings = Settings()
    except PydanticValidationError as exc:
        print(f"Configuration error:\n{exc}", file=sys.stderr)
        sys.exit(2)

    if args.doctor:
        _configure_utf8_stream(sys.stdout)
        report = run_doctor(settings)
        if args.as_json:
            print(json.dumps(report, indent=2))
        else:
            print(format_doctor_report(report))
        return

    if args.auth:
        _configure_utf8_stream(sys.stdout)
        try:
            path = run_interactive_oauth(settings)
            print(f"Saved OAuth token to {path}", file=sys.stderr)
        except (AuthError, OSError) as exc:
            print(f"Authentication failed: {exc}", file=sys.stderr)
            sys.exit(1)
        return

    if args.smoke_test:
        _configure_utf8_stream(sys.stdout)
        try:
            rt = _get_runtime()
            nbs = rt.client.list_notebooks()
            print(f"Auth OK. Accessible notebooks: {len(nbs)}", file=sys.stderr)
        except (AuthError, NotebookAPIError, httpx.HTTPError, OSError) as exc:
            print(f"Smoke test failed: {exc}", file=sys.stderr)
            sys.exit(1)
        return

    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
