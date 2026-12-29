---
name: zotero-notebook-setup
description: >-
  Configure, diagnose, authenticate, and troubleshoot the Zotero Notebook Bridge
  plugin across Antigravity, Claude Code, Claude Desktop, Codex, Cursor, VS Code,
  and Gemini CLI. Use for first-time setup, finding Zotero storage paths, OAuth
  authentication, smoke tests, or diagnosing API/path errors.
---

# Zotero Notebook Setup

Run these steps to configure the plugin safely across any agent host without
exposing credentials.

## 1. Run secret-free diagnostics

Run (replacing `<PLUGIN_ROOT>` with your installed plugin directory, e.g., `~/.gemini/config/plugins/zotero-gemini-notebook`, `~/.codex/plugins/zotero-gemini-notebook`, `~/.cursor/plugins/local/zotero-gemini-notebook`, or `~/.gemini/extensions/zotero-gemini-notebook`):

```bash
uv run --quiet --frozen --no-dev --project "<PLUGIN_ROOT>" zotero-nb-mcp --doctor
```

(Or `zotero-nb-mcp --doctor` if installed on `PATH`; pass `--json` for structured
output.) This inspects platform, auto-discovered Zotero `storage` / linked
attachment paths from `prefs.js`, token and ADC presence (boolean only), client
secret presence (boolean only), GCP project ID, and ledger location without ever
reading secret contents. It also reports whether Zotero's local API is available.

## 2. Save persistent shared configuration

Write non-secret defaults to `~/.config/zotero-nb-mcp/.env` (mode `0600` on
macOS/Linux) so every installed agent shares the same settings:

```dotenv
ZOTERO_NB_ALLOWED_ROOTS=/ABS/PATH/TO/Zotero/storage
ZOTERO_NB_TOKEN_PATH=~/.config/zotero-nb-mcp/token.json
ZOTERO_NB_GCP_PROJECT=your-gcp-project-id
```

On Windows, separate multiple roots with `;` instead of `:`. Never inspect,
print, commit, or upload `client_secret*.json`, `token.json`, or `.env`.

## 3. Authenticate (interactive browser flow)

Pause and ask the user to complete one of the two supported login flows:

- **Option A — Desktop OAuth (`client_secret.json`):**
  1. Enable the Gemini Notebook API in Google Cloud Console and download an OAuth Desktop client JSON to `~/.config/zotero-nb-mcp/client_secret.json`.
  2. Run (export `ZOTERO_NB_TOKEN_PATH` too if you configured a custom path in host `userConfig`, since shell commands do not inherit plugin settings):
     ```bash
     ZOTERO_NB_CLIENT_SECRET=~/.config/zotero-nb-mcp/client_secret.json \
       uv run --quiet --frozen --no-dev --project "<PLUGIN_ROOT>" zotero-nb-mcp --auth
     ```
- **Option B — `gcloud` Application Default Credentials (ADC):**
  ```bash
  gcloud services enable notebook.googleapis.com
  gcloud auth application-default login \
    --scopes="https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/notebook"
  ```
  Set `ZOTERO_NB_GCP_PROJECT` to the GCP project ID for `x-goog-user-project`.

## 4. Verify live access

```bash
uv run --quiet --frozen --no-dev --project "<PLUGIN_ROOT>" zotero-nb-mcp --smoke-test
```

Expected output: `Auth OK. Accessible notebooks: <N>`.

## Common Errors

| Symptom | Cause & Fix |
| --- | --- |
| `HTTP 403 WORKSPACE_ACCOUNT_NOT_SUPPORTED` | Public Preview requires a personal Google account, not a Workspace account. |
| `HTTP 404 Account not found` | Sign in to Gemini Notebook once in a browser with that Google account first. |
| `Access denied: ... outside ZOTERO_NB_ALLOWED_ROOTS` | Add the directory (or linked attachment base path) to `ZOTERO_NB_ALLOWED_ROOTS`. |
| `appears to lack an OCR text layer` | Run OCR locally (e.g., `ocrmypdf`), or ask the user before passing `allow_scanned=true`. |
| `Cannot reach Zotero` or `Zotero's local API is turned off` | Start Zotero 7 or later, then tick **Settings > Advanced > Allow other applications on this computer to communicate with Zotero**. Only `contribute_zotero_items` needs this. |
| `No valid Gemini Notebook credentials found` | Re-run `--auth` or `gcloud auth application-default login` with the `notebook` scope. |
