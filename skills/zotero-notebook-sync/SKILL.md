---
name: zotero-notebook-sync
description: >-
  Sync local Zotero papers, PDFs, highlights, and bibliography metadata into
  Gemini Notebook by Zotero item key or file path, with OCR checks, deduplication,
  consolidated notes bundles, and CSV manifests. Use when the user asks to
  upload, sync, diff, inspect, or organize Zotero papers or sources in a
  Gemini Notebook.
---

# Zotero Notebook Sync

Pass Zotero item keys to the `zotero-gemini-notebook` MCP server, which looks up
the files, metadata, highlights, and notes in the running Zotero. Never read binary PDFs
into context to upload them.

## Workflow

1. **Select or create a target notebook**
   - Call `list_notebooks` to find an existing topic-scoped notebook.
   - Only call `create_notebook` when no matching notebook exists or the user asks for a new one.

2. **Diff before uploading**
   - Call `list_notebook_sources(notebook_name="notebooks/...", force_refresh=True)` so you know what is already present and avoid unnecessary uploads.

3. **Find the item keys**
   - This server does not search Zotero. Use a Zotero search tool such as [zotero-mcp](https://github.com/54yyyu/zotero-mcp) if one is available; it returns 8-character item keys.
   - Without one, ask the user for the keys or for the file paths.
   - Upload only the items the user chose. Collection keys are rejected on purpose, so do not work around that by listing a whole collection unless the user explicitly asks.

4. **Choose the right ingestion tool**
   - **Papers in the user's personal Zotero library:** call `contribute_zotero_items` with their keys. If an item has several PDFs, the error lists their attachment keys; ask the user which one to upload, then pass that key. The user's highlights, comments, and attached notes are uploaded too; set `include_highlights=false` or `include_notes=false` if they do not want that.
     - Notes that Zotero added on import, such as arXiv comments, are left out; `imported_notes_skipped` counts them. Set `include_imported_notes=true` only if the user asks for them.
     - `linked_pages` lists project pages, code, and videos that the notes link to. Set `include_linked_pages=true` only if the user wants them as sources, because each page takes up a source. Report pages with status `failed`; the user has to remove those sources in Gemini Notebook.
   - **Zotero not running, group libraries, or files outside Zotero:** use the file path tools below.
   - **2 or more local files:** prefer `contribute_zotero_batch`. It runs SHA-256 + remote deduplication (skipping `FAILED` sources), OCR checks on new PDFs, rate-limited resumable uploads, and consolidates this batch's notes into **one** Markdown source plus **one** full-ledger CSV manifest snapshot per batch (preserving notebook source slots). Pass `publish_csv_manifest=false` across multiple sub-batches and call `publish_ledger_manifest` once at the end to avoid cumulative CSV snapshots piling up.
   - **1 local file:** call `contribute_zotero_document` (optionally with `wait_for_active=true` if the user wants immediate confirmation, or `upload_notes_separately=true` only when requested).
   - **Web/arXiv/YouTube URL or Markdown notes:** call `upload_url_or_markdown` with `source={"kind": "url" | "inline_markdown" | "local_markdown", ...}`.

5. **Pass rich `ZoteroMetadata` with file paths**
   - `contribute_zotero_items` does this for you. For the file path tools, populate `citekey`, `zotero_key`, `title`, `authors`, `year`, `venue`, `doi`, `url`, `collections`, and `tags` whenever available so source titles (`citekey — Title`) and CSV manifests remain cleanly structured.
   - Do not pass both `notes_markdown` and `notes_path` for the same item.

6. **Handle OCR / scanned PDF rejections safely**
   - If a PDF is rejected for lacking an extractable OCR text layer, report the filename and suggest running local OCR (e.g., `ocrmypdf`) first.
   - **Never** set `allow_scanned=true`, or add a key to `allow_scanned_keys`, unless the user explicitly asks to force-upload that scanned PDF anyway.

7. **Verify status and publish snapshots**
   - Use `get_source_status` to check `PROCESSING`, `ACTIVE`, or `FAILED` states.
   - Use `publish_ledger_manifest` (with `include_all_notes=true` if desired) to upload an updated consolidated bibliography CSV from the local ledger.
