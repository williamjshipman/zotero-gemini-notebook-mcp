# Zotero Notebook Bridge Guardrails

- For papers in the user's Zotero library, call `contribute_zotero_items` with their 8-character item keys. The server reads the PDF path, metadata, highlights, and notes from the running Zotero, so do not copy them yourself.
- Pass only items the user chose. Never upload a whole collection by listing all its items unless the user explicitly asks for that.
- Set `include_linked_pages=true` only when the user wants the web pages linked in their notes as sources. Otherwise, mention the `linked_pages` found if they look useful.
- For other files, or when Zotero is not running, pass absolute local file paths to `contribute_zotero_batch` or `contribute_zotero_document`. Never read PDFs or large binary files into model context.
- Call `list_notebook_sources` before uploading to avoid redundant transfers and inspect existing citekeys.
- Prefer `contribute_zotero_batch` when ingesting 2 or more local documents so each batch's notes consolidate into one Markdown source and emit one full-ledger CSV manifest snapshot per batch (use `publish_csv_manifest=false` when you want to publish a snapshot later via `publish_ledger_manifest`).
- Require explicit user confirmation before setting `allow_scanned=true`, or adding a key to `allow_scanned_keys`, for PDFs rejected for lacking an OCR text layer.
- Never read, print, paste, commit, or upload OAuth tokens (`token.json`), `client_secret*.json`, or `.env` files.
