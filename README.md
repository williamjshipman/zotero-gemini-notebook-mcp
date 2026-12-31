# zotero-gemini-notebook-mcp

**Zotero Notebook Bridge** — a FastMCP 4 + Pydantic v2 MCP server and **universal cross-agent plugin** that bridges your local Zotero library to the official Gemini Notebook REST API v1 (`https://notebook.googleapis.com/v1`).

A single repository ships native manifests for:

- **Google Antigravity** (App / CLI / IDE) — `.antigravity-plugin/plugin.json` + `mcp_config.json` + `rules/AGENTS.md`
- **Claude Code** — `.claude-plugin/plugin.json` + `.claude-plugin/marketplace.json`
- **OpenAI Codex / ChatGPT Desktop** — `plugin.json` (`extensions.com.openai`) + `.agents/plugins/marketplace.json`
- **Claude Desktop** — `manifest.json` (MCPB v0.4) + `scripts/build_mcpb.py`
- **Cursor** — `.cursor-plugin/plugin.json`
- **VS Code / GitHub Copilot & Open Agent Plugins 1.0.0 clients** — `plugin.json` + `mcp.json`
- **Gemini CLI** — `gemini-extension.json`

Plus shared **Agent Skills** (`skills/zotero-notebook-sync/`, `skills/zotero-notebook-setup/`), always-on guardrails (`rules/AGENTS.md`), secret-free diagnostics (`zotero-nb-mcp --doctor`), and a universal installer (`scripts/install_plugin.py`).

## Prerequisites

- Python `>=3.11` and [`uv`](https://docs.astral.sh/uv/) on `PATH`
- Zotero 7 or later, to upload papers by item key (see [Using it with Zotero](#using-it-with-zotero)). Tested with Zotero 10.
- A personal Google account with access to Gemini Notebook (Public Preview does not support Google Workspace accounts)

## Using it with Zotero

Give your agent the papers you want in a notebook. It passes their Zotero item keys to `contribute_zotero_items`, and the server reads the PDF, metadata, highlights, and notes from the Zotero running on your computer.

1. In Zotero, open **Settings → Advanced** and tick *Allow other applications on this computer to communicate with Zotero*.
2. Check the connection with `zotero-nb-mcp --doctor`, which reports `Zotero local API: available`.

This server does not search your library. To let the agent find papers by topic, author, or tag, install a Zotero search tool such as [zotero-mcp](https://github.com/54yyyu/zotero-mcp) next to it. It is optional: you can also copy item keys yourself, or give file paths to the path-based tools, which work without Zotero running.

Good to know:

- **Your choice only:** collection keys are rejected, so a notebook is not flooded by accident.
- **Your notes are uploaded too:** highlights and comments made in Zotero's reader, and the notes attached to a paper, are sent to Gemini Notebook as Markdown. Pass `include_highlights=false` or `include_notes=false` to leave them out. Highlights saved inside the PDF by another program, images in notes, and standalone notes are not included.
- **Imported notes are left out:** Zotero adds notes of its own on import, such as arXiv comments ("12 pages, submitted to ICML") and library catalogue remarks. They are recognised by their form, not by what they say, and `imported_notes_skipped` counts them per paper. Pass `include_imported_notes=true` to send them too.
- **Linked web pages are optional:** notes often link to a project page, code, or a video. The result lists these under `linked_pages`, including links in imported notes. Pass `include_linked_pages=true` to add up to three per paper as sources of their own, named like `github.com/owner/repo — linked from smith2021`. Pages that are already there are not added again. Some sites cannot be read by Gemini Notebook; such a page is reported as failed, and you have to remove its source in Gemini Notebook yourself.
- **Several PDFs:** if an item has more than one, the tool lists them and asks for the attachment key.
- **Personal library only:** group libraries are not supported yet.
- **Access:** the server only reads from Zotero, and `ZOTERO_NB_ALLOWED_ROOTS` still decides which folders files may come from.

## Install as a Plugin

### Option 1: Universal Installer (all detected agents)

Preview first, then install (writes `~/.config/zotero-nb-mcp/.env` if missing, backs up existing configs to `.bak`, copies skills into `~/.claude/skills` and `~/.agents/skills`, exports Claude Desktop skill `.zip` archives into `dist/skills/`, and activates Codex & Claude Code plugins/MCP automatically when their CLIs are on `PATH`):

```bash
python3 scripts/install_plugin.py --target all --dry-run
python3 scripts/install_plugin.py --target all
```

Or pick specific targets: `--target antigravity --target codex --target cursor --target gemini-cli --target claude-desktop --target claude-code --target env`.

### Google Antigravity (App / CLI / IDE)

```bash
agy plugin validate ./zotero-gemini-notebook-mcp
agy plugin install ./zotero-gemini-notebook-mcp
agy plugin list
```

### Claude Code

From inside Claude Code:

```text
/plugin marketplace add /ABS/PATH/TO/zotero-gemini-notebook-mcp
/plugin install zotero-gemini-notebook@zotero-notebook-plugins
```

Or from the shell:

```bash
claude plugin marketplace add /ABS/PATH/TO/zotero-gemini-notebook-mcp
claude plugin install zotero-gemini-notebook@zotero-notebook-plugins
# Or load directly for a single session:
claude --plugin-dir /ABS/PATH/TO/zotero-gemini-notebook-mcp
```

### OpenAI Codex (CLI / Desktop)

`scripts/install_plugin.py --target codex` copies the plugin and skills, updates `~/.agents/plugins/marketplace.json`, runs `codex plugin add zotero-gemini-notebook@local-plugins`, and registers the MCP server directly via `codex mcp add` if needed. To register manually from a repo or GitHub:

```bash
codex plugin marketplace add /ABS/PATH/TO/zotero-gemini-notebook-mcp
codex plugin add zotero-gemini-notebook@zotero-notebook-plugins
# Or from GitHub once published:
codex plugin marketplace add williamjshipman/zotero-gemini-notebook-mcp
```

Note: Local `stdio` MCP servers and `.agents/plugins` plugins are loaded by **Codex** (CLI / Desktop app). The consumer ChatGPT Desktop app does not load local `stdio` MCP servers.

### Claude Desktop (`.mcpb` one-click bundle & MCP Prompts)

The MCP server exposes `rules/AGENTS.md` automatically via MCP `instructions`, and exposes both skills (`zotero_notebook_sync`, `zotero_notebook_setup`) natively as **MCP prompts**. `install_plugin.py --target claude-desktop` also installs both skills to `~/.claude/skills/` and exports uploadable `.zip` archives to `dist/skills/` if you want them in Claude Desktop's **Customize → Skills** UI.

To build the deterministic MCPB v0.4 bundle (uses `server.type = "uv"`, no vendored wheels):

```bash
python3 scripts/build_mcpb.py
```

Open `dist/zotero-gemini-notebook-<version>.mcpb` in Claude Desktop (double-click, drag into the window, or use **Settings > Extensions > Advanced settings > Install Extension…**).

### Cursor

Copy the plugin directory (excluding `.git`/`.venv`) into `~/.cursor/plugins/local/zotero-gemini-notebook` (or run `python3 scripts/install_plugin.py --target cursor`), then reload Cursor.

### VS Code / GitHub Copilot & Open Agent Plugins 1.0.0 Clients

Point your client at this repository root; it reads the root `plugin.json` (`https://agent-plugins.org/schemas/1.0.0/plugin.schema.json`), `mcp.json`, and `skills/`.

### Gemini CLI

```bash
gemini extensions install /ABS/PATH/TO/zotero-gemini-notebook-mcp
# Or from GitHub once published:
gemini extensions install https://github.com/williamjshipman/zotero-gemini-notebook-mcp
```

## First-Time Setup & Auth

All installed plugin hosts automatically read persistent user settings from `~/.config/zotero-nb-mcp/.env` (overridden only by explicit process environment variables; workspace `.env` files are intentionally ignored for both `ZOTERO_NB_*` and `FASTMCP_*` settings via `FASTMCP_ENV_FILE=os.devnull`, and the server enforces `transport="stdio"`). Empty values injected by optional plugin `userConfig` dialogs are ignored via `env_ignore_empty=True`. Local file uploads fail closed until `ZOTERO_NB_ALLOWED_ROOTS` is set.

1. **Run secret-free diagnostics** (auto-detects Zotero `storage` / linked attachments from `prefs.js`):

   ```bash
   uv run --quiet --frozen --no-dev zotero-nb-mcp --doctor
   # Machine-readable output:
   uv run --quiet --frozen --no-dev zotero-nb-mcp --doctor --json
   ```

2. **Create `~/.config/zotero-nb-mcp/.env` (mode `0600`):**

   ```dotenv
   ZOTERO_NB_ALLOWED_ROOTS=/ABS/PATH/TO/Zotero/storage
   ZOTERO_NB_TOKEN_PATH=~/.config/zotero-nb-mcp/token.json
   ZOTERO_NB_GCP_PROJECT=your-gcp-project-id
   ```

   On Windows, separate multiple roots with `;` instead of `:`.

3. **Authenticate (one-time browser flow):**
   - **Desktop OAuth (`client_secret.json`):**
     ```bash
     ZOTERO_NB_CLIENT_SECRET=~/.config/zotero-nb-mcp/client_secret.json \
       uv run zotero-nb-mcp --auth
     ```
   - **`gcloud` Application Default Credentials (ADC):**
     ```bash
     gcloud services enable notebook.googleapis.com
     gcloud auth application-default login \
       --scopes="https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/notebook"
     ```

4. **Verify live API access:**

   ```bash
   uv run zotero-nb-mcp --smoke-test
   ```

## Environment Variables

| Variable | Accepted Alias | Default | Description |
| --- | --- | --- | --- |
| `ZOTERO_NB_ALLOWED_ROOTS` | — | `()` (unset) | `:`-separated (Linux/macOS) or `;`-separated (Windows) absolute directories allowed for file reads. Point at your Zotero `storage` directory. |
| `ZOTERO_NB_TOKEN_PATH` | — | `~/.config/zotero-nb-mcp/token.json` | Path to the saved OAuth 2.0 user token JSON. |
| `ZOTERO_NB_CLIENT_SECRET` | `ZOTERO_NB_CLIENT_SECRET_PATH` | `None` | Path to the Google OAuth Desktop `client_secret.json` used by `--auth`. |
| `ZOTERO_NB_GCP_PROJECT` | — | `None` | GCP project ID sent in `x-goog-user-project`. (When using ADC and unset, falls back to ADC quota project / `GOOGLE_CLOUD_PROJECT`.) |
| `ZOTERO_NB_LEDGER_DB` | `ZOTERO_NB_LEDGER_DB_PATH` | `~/.cache/zotero-nb-mcp/ledger.db` | SQLite database path for SHA-256/citekey deduplication, metadata export, and notes bundling. |
| `ZOTERO_NB_MAX_WRITES_PER_MIN` | `ZOTERO_NB_MAX_WRITES_PER_MINUTE` | `18` | Sliding-window cap (`1–20`) on write requests per minute. |
| `ZOTERO_NB_PDF_CHECK_PAGES` | — | `5` | Number of leading PDF pages checked for an extractable OCR text layer (`1–50`). |
| `ZOTERO_NB_PDF_MIN_CHARS` | — | `50` | Minimum non-whitespace characters required across sampled pages (`>=1`). |
| `ZOTERO_NB_CHUNK_SIZE` | — | `8388608` (8 MiB) | Resumable upload chunk size in bytes (must be a multiple of `262144` / 256 KiB). |

## Bundled Skills & Rules

- **`zotero-notebook-sync`** (`skills/zotero-notebook-sync/SKILL.md`): guides agents to select/create notebooks, diff existing sources, batch uploads with rich `ZoteroMetadata`, consolidate notes/CSVs, and require explicit approval before `allow_scanned=true`.
- **`zotero-notebook-setup`** (`skills/zotero-notebook-setup/SKILL.md`): guides users through `--doctor`, `~/.config/zotero-nb-mcp/.env`, OAuth/ADC login, `--smoke-test`, and common error fixes.
- **`rules/AGENTS.md`**: always-on safety guardrails (uploads by item key or path only, batch preference, OCR consent, never leak credentials).

## MCP Tools

1. `list_notebooks` — List all Gemini Notebooks accessible to the authenticated personal account.
2. `create_notebook` — Create a new topic-scoped Gemini Notebook.
3. `list_notebook_sources` — List existing sources in a notebook so agents can diff before uploading.
4. `get_source_status` — Check processing state (`PROCESSING`, `ACTIVE`, `FAILED`) for a source.
5. `contribute_zotero_items` — Upload chosen papers by Zotero item key. The running Zotero supplies the file, metadata, highlights, and attached notes, and optionally the web pages linked in those notes; everything else works like `contribute_zotero_batch`.
6. `contribute_zotero_document` — Upload a single local document by path (up to 200 MiB) with path sandboxing, OCR text-layer check, SHA-256/citekey/remote dedup, optional separate notes upload, and optional `wait_for_active` polling.
7. `contribute_zotero_batch` — Ingest a batch of local Zotero items in one call, consolidating this batch's notes into one Markdown source and one full-ledger CSV manifest snapshot per batch (pass `publish_csv_manifest=false` to publish once via `publish_ledger_manifest`).
8. `publish_ledger_manifest` — Upload a consolidated bibliography CSV (and optional full notes snapshot) from the local SQLite ledger.
9. `upload_url_or_markdown` — Add a web/PDF/YouTube URL, inline Markdown string, or local Markdown file via `CreateSource`.

## Development

```bash
uv sync
uv run ruff check src scripts tests
uv run ruff format --check src scripts tests
uv run ty check src scripts
uv run python scripts/check_versions.py
uv run pytest -v
uv run python scripts/build_mcpb.py
uv run zotero-nb-mcp --help
```

### CI/CD & Releases

- **CI (`.github/workflows/ci.yml`):** runs on every push and PR to `main` — lockfile check (`uv lock --check`), `ruff check`, `ruff format --check`, `ty check`, manifest version parity (`scripts/check_versions.py`), `pytest` across **Ubuntu and Windows (Python 3.11 & 3.12)**, plus wheel/sdist/`.mcpb`/skill-zip build verification and an isolated wheel `--doctor` smoke test.
- **Releases (`.github/workflows/release.yml`):** runs on `v*.*.*` tags (or manual `workflow_dispatch` dry-runs) — verifies all checks across **Ubuntu & Windows (3.11, 3.12) + macOS (3.12)** and checks tag-to-manifest version parity, then publishes a GitHub Release with wheel, sdist, `.mcpb`, Claude Desktop skill `.zip` archives, and `SHA256SUMS.txt`. Tags containing `-` (e.g., `v0.3.0-rc1`) are published as pre-releases.
- **Dependency updates (`.github/dependabot.yml`):** weekly PRs for `github-actions` and `uv`.

The version is defined in `pyproject.toml`. The six plugin manifests need their own copy, so set it everywhere (including `uv.lock`) with one command instead of editing files by hand:

```bash
uv run python scripts/set_version.py 0.3.0      # pre-releases: 0.3.0-rc1
```

`main` only accepts pull requests, so commit the bump on a branch and merge it once CI passes. Then tag the merged commit:

```bash
git switch main
git pull
git tag v0.3.0
git push origin v0.3.0
```

Release tags cannot be moved or deleted. If a release needs a fix, publish a new version.

## License

MIT — see [LICENSE](./LICENSE).
