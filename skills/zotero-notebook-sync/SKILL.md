---
name: zotero-notebook-sync
description: >-
  Sync local Zotero papers, PDFs, highlights, and bibliography metadata into
  Gemini Notebook using path-based MCP tools with OCR checks, deduplication,
  consolidated notes bundles, and CSV manifests. Use when the user asks to
  upload, sync, diff, inspect, or organize Zotero papers or sources in a
  Gemini Notebook.
---

# Zotero Notebook Sync

Use the `zotero-gemini-notebook` MCP server tools directly by passing absolute
local file paths. Never read binary PDFs into context to upload them.

## Workflow

1. **Select or create a target notebook**
   - Call `list_notebooks` to find an existing topic-scoped notebook.
   - Only call `create_notebook` when no matching notebook exists or the user asks for a new one.

2. **Diff before uploading**
   - Call `list_notebook_sources(notebook_name="notebooks/...", force_refresh=True)` so you know what is already present and avoid unnecessary uploads.

3. **Choose the right ingestion tool**
   - **2 or more local files:** prefer `contribute_zotero_batch`. It runs SHA-256 + remote deduplication (skipping `FAILED` sources), OCR checks on new PDFs, rate-limited resumable uploads, and consolidates this batch's notes into **one** Markdown source plus **one** full-ledger CSV manifest snapshot per batch (preserving notebook source slots). Pass `publish_csv_manifest=false` across multiple sub-batches and call `publish_ledger_manifest` once at the end to avoid cumulative CSV snapshots piling up.
   - **1 local file:** call `contribute_zotero_document` (optionally with `wait_for_active=true` if the user wants immediate confirmation, or `upload_notes_separately=true` only when requested).
   - **Web/arXiv/YouTube URL or Markdown notes:** call `upload_url_or_markdown` with `source={"kind": "url" | "inline_markdown" | "local_markdown", ...}`.

4. **Pass rich `ZoteroMetadata`**
   - Populate `citekey`, `zotero_key`, `title`, `authors`, `year`, `venue`, `doi`, `url`, `collections`, and `tags` whenever available so source titles (`citekey — Title`) and CSV manifests remain cleanly structured.
   - Do not pass both `notes_markdown` and `notes_path` for the same item.

5. **Handle OCR / scanned PDF rejections safely**
   - If a PDF is rejected for lacking an extractable OCR text layer, report the filename and suggest running local OCR (e.g., `ocrmypdf`) first.
   - **Never** set `allow_scanned=true` unless the user explicitly asks to force-upload that scanned PDF anyway.

6. **Verify status and publish snapshots**
   - Use `get_source_status` to check `PROCESSING`, `ACTIVE`, or `FAILED` states.
   - Use `publish_ledger_manifest` (with `include_all_notes=true` if desired) to upload an updated consolidated bibliography CSV from the local ledger.
