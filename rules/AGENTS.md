# Zotero Notebook Bridge Guardrails

- Always pass absolute local file paths to the `zotero-gemini-notebook` MCP tools instead of reading PDFs or large binary files into model context.
- Call `list_notebook_sources` before uploading to avoid redundant transfers and inspect existing citekeys.
- Prefer `contribute_zotero_batch` when ingesting 2 or more local documents so notes consolidate into a single Markdown source and metadata updates a single CSV manifest.
- Require explicit user confirmation before setting `allow_scanned=true` on PDFs rejected for lacking an OCR text layer.
- Never read, print, paste, commit, or upload OAuth tokens (`token.json`), `client_secret*.json`, or `.env` files.
