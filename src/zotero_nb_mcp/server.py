from __future__ import annotations

import argparse
import json
import logging
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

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
logger = logging.getLogger("zotero_nb_mcp")

mcp = FastMCP("zotero-gemini-notebook", mask_error_details=True)


class _Runtime:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.auth = TokenManager(settings)
        self.client = GeminiNotebookClient(
            self.auth,
            max_writes_per_minute=settings.max_writes_per_minute,
            chunk_size=settings.chunk_size,
        )
        self.ledger = IngestionLedger(settings.ledger_db_path)


@dataclass(slots=True)
class _IngestOutcome:
    result: SingleDocumentResult
    notes_markdown: str | None = None
    metadata_json: dict | None = None


_runtime: _Runtime | None = None


def _get_runtime() -> _Runtime:
    global _runtime
    if _runtime is None:
        try:
            settings = Settings()
        except PydanticValidationError as exc:
            raise AuthError(f"Invalid ZOTERO_NB_* configuration:\n{exc}") from exc
        if not settings.allowed_roots:
            logger.warning(
                "ZOTERO_NB_ALLOWED_ROOTS is unset; absolute paths anywhere on disk "
                "can be read. Set it to your Zotero storage folder(s) for safety."
            )
        _runtime = _Runtime(settings)
    return _runtime


def _upload_csv_string(
    rt: _Runtime, notebook_name: str, display_name: str, csv_text: str
) -> SourceResource:
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".csv", encoding="utf-8", delete=False
    ) as tmp:
        tmp.write(csv_text)
        tmp_path = Path(tmp.name)
    try:
        return rt.client.upload_file_resumable(
            notebook_name=notebook_name,
            file_path=tmp_path,
            mime_type="text/csv",
            display_name=display_name,
            file_size=tmp_path.stat().st_size,
        )
    finally:
        tmp_path.unlink(missing_ok=True)


def _find_remote_duplicate(
    remote_sources: list[SourceResource],
    display_name: str,
    citekey: str | None,
) -> SourceResource | None:
    target = " ".join(display_name.split()).lower()
    for src in remote_sources:
        existing_name = " ".join((src.display_name or "").split())
        if existing_name.lower() == target:
            return src
        if citekey and citekey_matches_source_name(citekey, existing_name):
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
) -> _IngestOutcome:
    resolved, size, mime = resolve_local_file(file_path, rt.settings.allowed_roots)
    notes = load_notes(notes_markdown, notes_path, rt.settings.allowed_roots)

    if mime == "application/pdf" and not allow_scanned:
        verify_pdf_text_layer(
            resolved,
            sample_pages=rt.settings.pdf_check_pages,
            min_chars=rt.settings.pdf_min_chars,
        )

    display_name = format_display_name(
        resolved,
        citekey=metadata.citekey,
        title=metadata.title,
        override=metadata.display_name_override,
    )
    digest = sha256_file(resolved)

    if not force_reupload:
        local_dup = rt.ledger.find_duplicate(notebook_name, digest, metadata.citekey)
        if local_dup:
            rec = local_dup["record"]
            return _IngestOutcome(
                result=SingleDocumentResult(
                    status="skipped_duplicate",
                    match_type=f"local_ledger_{local_dup['reason']}",
                    display_name=rec["display_name"],
                    source_name=rec["source_name"],
                    sha256=digest,
                )
            )
        remote_dup = _find_remote_duplicate(
            remote_sources, display_name, metadata.citekey
        )
        if remote_dup:
            return _IngestOutcome(
                result=SingleDocumentResult(
                    status="skipped_duplicate",
                    match_type="remote_list_sources",
                    display_name=remote_dup.display_name,
                    source_name=remote_dup.name,
                    sha256=digest,
                )
            )

    uploaded = rt.client.upload_file_resumable(
        notebook_name=notebook_name,
        file_path=resolved,
        mime_type=mime,
        display_name=display_name,
        file_size=size,
    )
    meta_json = metadata.model_dump(mode="json")
    rt.ledger.record(
        notebook_name=notebook_name,
        sha256=digest,
        display_name=display_name,
        source_name=uploaded.name,
        file_path=str(resolved),
        mime_type=mime,
        size_bytes=size,
        metadata=meta_json,
        notes_markdown=notes,
    )
    remote_sources.append(uploaded)

    return _IngestOutcome(
        result=SingleDocumentResult(
            status="uploaded",
            display_name=display_name,
            source_name=uploaded.name,
            state=uploaded.state,
            mime_type=mime,
            size_bytes=size,
            sha256=digest,
            notes_captured=bool(notes),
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
        notebooks = rt.client.list_notebooks()
        return NotebookListResult(
            count=len(notebooks),
            notebooks=[
                NotebookSummary(name=n.name, display_name=n.display_name)
                for n in notebooks
            ],
        )
    except (AuthError, NotebookAPIError) as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    timeout=60,
    annotations={"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
)
def create_notebook(display_name: DisplayName) -> NotebookSummary:
    """Create a new topic-scoped Gemini Notebook."""
    try:
        rt = _get_runtime()
        nb = rt.client.create_notebook(display_name)
        return NotebookSummary(name=nb.name, display_name=nb.display_name)
    except (AuthError, NotebookAPIError) as exc:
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
        sources = rt.client.list_sources(notebook_name, force_refresh=force_refresh)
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
    except (AuthError, NotebookAPIError) as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    timeout=60,
    annotations={"readOnlyHint": True, "openWorldHint": True},
)
def get_source_status(source_name: SourceName) -> SourceStatusResult:
    """Check processing status (PROCESSING, ACTIVE, FAILED) for a source."""
    try:
        rt = _get_runtime()
        src = rt.client.get_source(source_name)
        return SourceStatusResult(
            name=src.name,
            display_name=src.display_name,
            state=src.state,
            mime_type=src.mime_type,
            error=src.error,
        )
    except (AuthError, NotebookAPIError) as exc:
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

    Metadata is always recorded in the local SQLite ledger so you can later publish a
    single consolidated CSV manifest and notes bundle via publish_ledger_manifest.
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
        remote_sources = rt.client.list_sources(notebook_name, force_refresh=True)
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
        )
        res = outcome.result

        if res.status == "uploaded":
            if upload_notes_separately and outcome.notes_markdown:
                ck = item.metadata.citekey or Path(item.file_path).stem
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
                )
                res.notes_source_name = note_src.name

            if wait_for_active and res.source_name:
                polled = rt.client.wait_for_source(res.source_name)
                res.state = polled.state
                res.error = polled.error

        return res
    except (ValidationError, AuthError, NotebookAPIError, OSError) as exc:
        raise ToolError(str(exc)) from exc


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

    Performs per-item OCR check, SHA-256 + remote deduplication, and rate-limited
    resumable uploads. Consolidates all notes into ONE Markdown source and metadata
    into ONE CSV manifest to minimize source-count usage.
    """
    if not items:
        raise ToolError("items cannot be empty.")

    try:
        rt = _get_runtime()
        remote_sources = rt.client.list_sources(notebook_name, force_refresh=True)
    except (AuthError, NotebookAPIError) as exc:
        raise ToolError(str(exc)) from exc

    label = (
        "_".join((batch_label or "").strip().split())
        or datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
    )

    outcomes: list[BatchItemOutcome] = []
    notes_entries: list[dict] = []
    uploaded_count = 0

    for item in items:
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
                )
            )
        except (ValidationError, NotebookAPIError, OSError) as exc:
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
                )
                companions.notes_source_name = src.name
            except NotebookAPIError as exc:
                companions.notes_error = str(exc)

    if uploaded_count > 0 and publish_csv_manifest:
        rows = rt.ledger.get_all(notebook_name)
        try:
            src = _upload_csv_string(
                rt,
                notebook_name=notebook_name,
                display_name=f"zotero_index_{label}.csv",
                csv_text=build_csv_manifest(rows),
            )
            companions.manifest_source_name = src.name
        except NotebookAPIError as exc:
            companions.manifest_error = str(exc)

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
    """Upload a single consolidated bibliography CSV (and optional notes bundle) from the local ledger."""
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
        )
        notes_source_name: str | None = None
        if include_all_notes:
            bundle = build_notes_bundle(rows, heading=f"Zotero Notes Snapshot — {tag}")
            if bundle:
                notes_src = rt.client.create_text_source(
                    notebook_name,
                    display_name=f"zotero_notes_{tag}.md",
                    content=bundle,
                    mime_type="text/markdown",
                )
                notes_source_name = notes_src.name

        return ManifestPublishResult(
            notebook_name=notebook_name,
            entry_count=len(rows),
            manifest_source_name=manifest_src.name,
            notes_source_name=notes_source_name,
        )
    except (AuthError, NotebookAPIError) as exc:
        raise ToolError(str(exc)) from exc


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
    try:
        rt = _get_runtime()
        if isinstance(source, UrlSource):
            src = rt.client.create_web_source(
                notebook_name, str(source.url), display_name
            )
        elif isinstance(source, InlineMarkdownSource):
            src = rt.client.create_text_source(
                notebook_name, display_name, source.content, mime_type="text/markdown"
            )
        else:
            assert isinstance(source, LocalMarkdownSource)
            content = load_notes(None, source.path, rt.settings.allowed_roots)
            if not content:
                raise ToolError("Markdown file is empty.")
            src = rt.client.create_text_source(
                notebook_name, display_name, content, mime_type="text/markdown"
            )

        return SimpleSourceCreatedResult(
            source_name=src.name,
            display_name=src.display_name,
            state=src.state,
        )
    except (ValidationError, AuthError, NotebookAPIError, OSError) as exc:
        raise ToolError(str(exc)) from exc


def main() -> None:
    parser = argparse.ArgumentParser(description="Zotero -> Gemini Notebook FastMCP server")
    parser.add_argument(
        "--auth",
        action="store_true",
        help="Run interactive OAuth 2.0 flow and save refresh token locally.",
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help="Verify credentials by calling list_notebooks() and exiting.",
    )
    parser.add_argument(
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
        path = run_interactive_oauth(settings)
        print(f"Saved OAuth token to {path}", file=sys.stderr)
        return

    if args.smoke_test:
        rt = _get_runtime()
        nbs = rt.client.list_notebooks()
        print(f"Auth OK. Accessible notebooks: {len(nbs)}", file=sys.stderr)
        return

    mcp.run()


if __name__ == "__main__":
    main()
