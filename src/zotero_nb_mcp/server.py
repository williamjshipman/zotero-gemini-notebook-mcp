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
from datetime import datetime, timezone
from pathlib import Path

# Prevent FastMCP from loading FASTMCP_* overrides (e.g., FASTMCP_TRANSPORT=http)
# from an untrusted working-directory .env file.
os.environ.setdefault("FASTMCP_ENV_FILE", os.devnull)

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import ValidationError as PydanticValidationError

from .auth import AuthError, TokenManager, run_interactive_oauth
from .client import GeminiNotebookClient, NotebookAPIError
from .config import Settings
from .doctor import format_doctor_report, run_doctor
from .ledger import (
    IngestionLedger,
    build_csv_manifest,
    build_notes_bundle,
)
from .models import (
    BatchIngestionResult,
    BatchItemOutcome,
    CompanionSourcesResult,
    DisplayName,
    InlineMarkdownSource,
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
    ZoteroMetadata,
)
from .validation import (
    ValidationError,
    check_inline_notes_size,
    citekey_matches_source_name,
    format_display_name,
    load_notes,
    resolve_local_file,
    sha256_file,
    verify_pdf_text_layer,
)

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

- Always pass absolute local file paths to the `zotero-gemini-notebook` MCP tools instead of reading PDFs or large binary files into model context.
- Call `list_notebook_sources` before uploading to avoid redundant transfers and inspect existing citekeys.
- Prefer `contribute_zotero_batch` when ingesting 2 or more local documents so each batch's notes consolidate into one Markdown source and emit one full-ledger CSV manifest snapshot per batch (use `publish_csv_manifest=false` when you want to publish a snapshot later via `publish_ledger_manifest`).
- Require explicit user confirmation before setting `allow_scanned=true` on PDFs rejected for lacking an OCR text layer.
- Never read, print, paste, commit, or upload OAuth tokens (`token.json`), `client_secret*.json`, or `.env` files.
"""

_FALLBACK_SYNC_SKILL = """# Zotero Notebook Sync

1. Call `list_notebooks` (create via `create_notebook` only when needed).
2. Call `list_notebook_sources(notebook_name="notebooks/...", force_refresh=True)` to diff existing sources.
3. For 2+ local files, use `contribute_zotero_batch`; for 1 file, use `contribute_zotero_document`; for URLs/notes, use `upload_url_or_markdown`.
4. Populate rich `ZoteroMetadata` (`citekey`, `zotero_key`, `title`, `authors`, `year`, `venue`, `doi`, `url`, `collections`, `tags`).
5. Never pass `allow_scanned=true` without explicit user confirmation.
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
_LONG_TOOL_DEADLINE_S = 270.0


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
    with tempfile.NamedTemporaryFile(
        mode="wb", suffix=".csv", delete=False
    ) as tmp:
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


def _find_remote_duplicate(
    active_remote_sources: list[SourceResource],
    display_name: str,
    metadata: ZoteroMetadata,
) -> SourceResource | None:
    target = " ".join(display_name.split()).lower()
    has_strong_id = bool(
        metadata.citekey or metadata.zotero_key or metadata.display_name_override
    )
    for src in active_remote_sources:
        existing_name = " ".join((src.display_name or "").split())
        if metadata.citekey and citekey_matches_source_name(
            metadata.citekey, existing_name
        ):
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

    active_remote = [s for s in remote_sources if s.state != "FAILED"]
    active_remote_names = {s.name for s in active_remote}

    # Run dedup BEFORE OCR validation so already-uploaded scanned PDFs skip cleanly.
    if not force_reupload:
        local_dup = ledger.find_duplicate(notebook_name, digest, metadata.citekey)
        if local_dup:
            rec = local_dup["record"]
            if rec["source_name"] in active_remote_names:
                existing_notes = (rec.get("notes_markdown") or "").strip()
                notes_stored = bool(existing_notes)
                dup_ledger_error: str | None = None
                if notes and notes != existing_notes:
                    # Preserve the recorded sha256/file_path/size for citekey hits so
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
                            metadata=meta_json,
                            notes_markdown=notes,
                            supersede_citekey=False,
                        )
                        notes_stored = True
                    except (LedgerError, sqlite3.Error) as exc:
                        notes_stored = False
                        dup_ledger_error = str(exc)
                        logger.warning("Could not update notes in ledger: %s", exc)
                return _IngestOutcome(
                    result=SingleDocumentResult(
                        status="skipped_duplicate",
                        match_type=f"local_ledger_{local_dup['reason']}",
                        display_name=rec["display_name"],
                        source_name=rec["source_name"],
                        sha256=digest,
                        notes_captured=notes_stored,
                        ledger_error=dup_ledger_error,
                    )
                )
        remote_dup = _find_remote_duplicate(active_remote, display_name, metadata)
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
                )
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
    )
    # Record in remote_sources immediately so later items in the same call see it even if ledger fails.
    remote_sources.append(uploaded)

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
    )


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
                NotebookSummary(name=n.name, display_name=n.display_name)
                for n in notebooks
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
    """Check processing status (PROCESSING, ACTIVE, FAILED) for a source."""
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
    timeout=300,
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

    deadline = time.monotonic() + _LONG_TOOL_DEADLINE_S
    try:
        rt = _get_runtime()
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

    # Run follow-up steps outside the main upload try so failures never discard "uploaded".
    if res.status == "uploaded":
        if upload_notes_separately and outcome.notes_markdown:
            ck = item.metadata.citekey or item.metadata.zotero_key or Path(item.file_path).stem
            try:
                note_src = rt.client.create_text_source(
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
                    mime_type="text/markdown",
                    deadline=deadline,
                )
                res.notes_source_name = note_src.name
            except (AuthError, NotebookAPIError, httpx.HTTPError) as exc:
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
    timeout=300,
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

    deadline = time.monotonic() + _LONG_TOOL_DEADLINE_S
    try:
        rt = _get_runtime()
        remote_sources = rt.client.list_sources(
            notebook_name, force_refresh=True, deadline=deadline
        )
    except (AuthError, NotebookAPIError, httpx.HTTPError) as exc:
        raise ToolError(str(exc)) from exc

    label = (
        "_".join((batch_label or "").strip().split())
        or datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
    )

    reserved_companions = int(bool(publish_csv_manifest)) + int(bool(publish_notes_bundle))
    outcomes: list[BatchItemOutcome] = []
    notes_entries: list[dict] = []
    uploaded_count = 0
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
            r = ingested.result
            if r.status == "uploaded":
                uploaded_count += 1
                if ingested.notes_markdown and ingested.metadata_json is not None:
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
    if uploaded_count > 0 and publish_notes_bundle and notes_entries:
        bundle = build_notes_bundle(notes_entries, heading=f"Zotero Notes — {label}")
        if bundle:
            try:
                src = rt.client.create_text_source(
                    notebook_name,
                    display_name=f"zotero_notes_{label}.md",
                    content=bundle,
                    mime_type="text/markdown",
                    deadline=deadline,
                )
                companions.notes_source_name = src.name
            except (AuthError, NotebookAPIError, httpx.HTTPError, OSError) as exc:
                companions.notes_error = (
                    f"{exc} (Call publish_ledger_manifest with include_all_notes=true "
                    "to publish notes later.)"
                )

    if uploaded_count > 0 and publish_csv_manifest:
        try:
            rows = rt.ledger.get_all(notebook_name)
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


@mcp.tool(
    timeout=300,
    annotations={"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
)
def publish_ledger_manifest(
    notebook_name: NotebookName,
    label: str | None = None,
    include_all_notes: bool = False,
) -> ManifestPublishResult:
    """Upload a consolidated bibliography CSV snapshot (and optional notes bundle) from the local ledger."""
    deadline = time.monotonic() + _LONG_TOOL_DEADLINE_S
    try:
        rt = _get_runtime()
        rows = rt.ledger.get_all(notebook_name)
        if not rows:
            raise ToolError(f"No ledger entries recorded yet for {notebook_name}.")

        tag = (
            "_".join((label or "").strip().split())
            or datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
        )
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
                notes_src = rt.client.create_text_source(
                    notebook_name,
                    display_name=f"zotero_notes_{tag}.md",
                    content=bundle,
                    mime_type="text/markdown",
                    deadline=deadline,
                )
                notes_source_name = notes_src.name
            except (AuthError, NotebookAPIError, httpx.HTTPError, OSError) as exc:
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
            src = rt.client.create_text_source(
                notebook_name,
                display_name,
                source.content,
                mime_type="text/markdown",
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
            src = rt.client.create_text_source(
                notebook_name,
                display_name,
                content,
                mime_type="text/markdown",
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
        report = run_doctor(settings)
        if args.as_json:
            print(json.dumps(report, indent=2))
        else:
            print(format_doctor_report(report))
        return

    if args.auth:
        try:
            path = run_interactive_oauth(settings)
            print(f"Saved OAuth token to {path}", file=sys.stderr)
        except (AuthError, OSError) as exc:
            print(f"Authentication failed: {exc}", file=sys.stderr)
            sys.exit(1)
        return

    if args.smoke_test:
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
