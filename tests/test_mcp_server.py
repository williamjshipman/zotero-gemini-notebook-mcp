from __future__ import annotations

import csv
import io
import json
import os
import sys
from pathlib import Path

import httpx
import pytest
from conftest import FakeTokenManager, make_blank_pdf, make_text_pdf
from fastmcp import Client
from fastmcp.exceptions import ToolError

from zotero_nb_mcp import server
from zotero_nb_mcp.auth import AuthError
from zotero_nb_mcp.client import GeminiNotebookClient
from zotero_nb_mcp.config import CHUNK_GRANULARITY, Settings
from zotero_nb_mcp.ledger import IngestionLedger


class _MockNotebookBackend:
    """In-memory fake for notebook.googleapis.com REST + resumable upload endpoints."""

    def __init__(self) -> None:
        self.notebooks: list[dict] = [{"name": "notebooks/nb1", "displayName": "Existing NB"}]
        self.sources: dict[str, dict] = {}
        self._seq = 0
        self._sessions: dict[str, dict] = {}
        self.text_creates: list[dict] = []
        self.web_creates: list[dict] = []
        self.uploads: list[dict] = []
        self.fail_next_text_create: bool = False

    def _next_source_id(self) -> str:
        self._seq += 1
        return f"src{self._seq}"

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        method = request.method
        path = request.url.path

        # Start resumable upload session
        if method == "POST" and path.endswith("/sources:upload"):
            nb_name = path.removeprefix("/upload/v1/").removesuffix("/sources:upload")
            body = json.loads(request.content.decode("utf-8"))
            display_name = body["source"]["displayName"]
            mime_type = request.headers["X-Goog-Upload-Header-Content-Type"]
            session_id = f"sess-{self._next_source_id()}"
            upload_url = f"https://upload.example.test/{session_id}"
            self._sessions[upload_url] = {
                "notebook_name": nb_name,
                "display_name": display_name,
                "mime_type": mime_type,
                "buf": bytearray(),
            }
            return httpx.Response(
                200,
                headers={
                    "X-Goog-Upload-URL": upload_url,
                    "X-Goog-Upload-Chunk-Granularity": str(CHUNK_GRANULARITY),
                },
            )

        # Resumable upload chunk / finalize
        if url in self._sessions:
            assert "authorization" not in {k.lower() for k in request.headers.keys()}
            sess = self._sessions[url]
            cmd = request.headers.get("X-Goog-Upload-Command", "")
            if cmd == "query":
                return httpx.Response(
                    200,
                    headers={
                        "X-Goog-Upload-Status": "active",
                        "X-Goog-Upload-Size-Received": str(len(sess["buf"])),
                    },
                )
            sess["buf"].extend(request.content)
            if "finalize" in cmd:
                sid = self._next_source_id()
                src_name = f"{sess['notebook_name']}/sources/{sid}"
                record = {
                    "name": src_name,
                    "displayName": sess["display_name"],
                    "mimeType": sess["mime_type"],
                    "state": "PROCESSING",
                }
                self.sources[src_name] = record
                self.uploads.append(
                    {
                        **record,
                        "data": bytes(sess["buf"]),
                    }
                )
                return httpx.Response(
                    200,
                    headers={"X-Goog-Upload-Status": "final"},
                    json={"source": record},
                )
            return httpx.Response(200, headers={"X-Goog-Upload-Status": "active"})

        # Notebooks list / create
        if path == "/v1/notebooks" and method == "GET":
            return httpx.Response(200, json={"notebooks": self.notebooks})
        if path == "/v1/notebooks" and method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            nb = {
                "name": f"notebooks/nb{len(self.notebooks) + 1}",
                "displayName": body.get("displayName") or body.get("display_name"),
            }
            self.notebooks.append(nb)
            return httpx.Response(200, json=nb)

        # Sources list / create
        if path.startswith("/v1/notebooks/") and path.endswith("/sources"):
            nb_name = path.removeprefix("/v1/").removesuffix("/sources")
            if method == "GET":
                matching = [s for name, s in self.sources.items() if name.startswith(f"{nb_name}/")]
                return httpx.Response(200, json={"sources": matching})
            if method == "POST":
                body = json.loads(request.content.decode("utf-8"))
                if "textContent" in body or "text_content" in body:
                    if self.fail_next_text_create:
                        self.fail_next_text_create = False
                        return httpx.Response(400, json={"error": {"message": "notes boom"}})
                    sid = self._next_source_id()
                    src_name = f"{nb_name}/sources/{sid}"
                    text_obj = body.get("textContent") or body["text_content"]
                    record = {
                        "name": src_name,
                        "displayName": body.get("displayName") or body.get("display_name"),
                        "mimeType": body.get("mimeType") or body.get("mime_type", "text/markdown"),
                        "state": "ACTIVE",
                    }
                    self.text_creates.append({**record, "content": text_obj["content"]})
                elif "webContent" in body or "web_content" in body:
                    sid = self._next_source_id()
                    src_name = f"{nb_name}/sources/{sid}"
                    web_obj = body.get("webContent") or body["web_content"]
                    record = {
                        "name": src_name,
                        "displayName": body.get("displayName") or body.get("display_name"),
                        "mimeType": "text/html",
                        "state": "PROCESSING",
                    }
                    self.web_creates.append({**record, "url": web_obj["url"]})
                else:
                    return httpx.Response(400, json={"error": {"message": "Unknown body"}})
                self.sources[src_name] = record
                return httpx.Response(200, json=record)

        # Get single source
        if method == "GET" and "/sources/" in path:
            src_name = path.removeprefix("/v1/")
            src = self.sources.get(src_name)
            if not src:
                return httpx.Response(404, json={"error": {"message": "Not found"}})
            return httpx.Response(200, json=src)

        return httpx.Response(404, json={"error": {"message": f"Unhandled {method} {url}"}})


def _make_runtime(
    tmp_path: Path, backend: _MockNotebookBackend, monkeypatch: pytest.MonkeyPatch
) -> server._Runtime:
    for key in list(os.environ):
        if key.startswith("ZOTERO_NB_") or key == "GOOGLE_CLOUD_PROJECT":
            monkeypatch.delenv(key, raising=False)
    storage = tmp_path / "storage"
    storage.mkdir(exist_ok=True)
    expected_ledger = (tmp_path / "ledger.db").resolve()
    settings = Settings(
        _env_file=None,
        allowed_roots=(storage.resolve(),),
        token_path=tmp_path / "token.json",
        ledger_db_path=expected_ledger,
    )
    rt = server._Runtime.__new__(server._Runtime)
    rt.settings = settings
    rt.auth = FakeTokenManager()  # type: ignore[assignment]
    rt.client = GeminiNotebookClient(rt.auth, chunk_size=CHUNK_GRANULARITY)
    rt.client._http = httpx.Client(transport=httpx.MockTransport(backend.handler))
    rt.ledger = IngestionLedger(settings.ledger_db_path)
    return rt


def _as_dict(result: object) -> dict:
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured
    data = getattr(result, "data", None)
    if hasattr(data, "model_dump"):
        return data.model_dump()
    if isinstance(data, dict):
        return data
    raise AssertionError(f"Unexpected CallToolResult payload: {result!r}")


@pytest.mark.asyncio
async def test_mcp_tool_discovery_and_basic_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _MockNotebookBackend()
    rt = _make_runtime(tmp_path, backend, monkeypatch)
    monkeypatch.setattr(server, "_runtime", rt)

    storage = tmp_path / "storage"
    local_md = storage / "summary.md"
    local_md.write_text("# Summary\nLocal markdown content.\n", encoding="utf-8")

    async with Client(server.mcp) as client:
        tools = await client.list_tools()
        tool_names = {t.name for t in tools}
        assert tool_names == {
            "list_notebooks",
            "create_notebook",
            "list_notebook_sources",
            "get_source_status",
            "contribute_zotero_items",
            "contribute_zotero_document",
            "contribute_zotero_batch",
            "publish_ledger_manifest",
            "upload_url_or_markdown",
        }

        assert server.mcp.instructions and "Zotero Notebook Bridge" in server.mcp.instructions
        prompts = await client.list_prompts()
        prompt_names = {p.name for p in prompts}
        assert {"zotero_notebook_sync", "zotero_notebook_setup"}.issubset(prompt_names)
        sync_prompt = await client.get_prompt("zotero_notebook_sync")
        assert sync_prompt.messages and "contribute_zotero_batch" in str(
            sync_prompt.messages[0].content
        )

        nbs = _as_dict(await client.call_tool("list_notebooks", {}))
        assert nbs["count"] == 1
        assert nbs["notebooks"][0]["name"] == "notebooks/nb1"

        created_nb = _as_dict(
            await client.call_tool("create_notebook", {"display_name": "Literature"})
        )
        assert created_nb["name"] == "notebooks/nb2"
        assert created_nb["display_name"] == "Literature"

        url_res = _as_dict(
            await client.call_tool(
                "upload_url_or_markdown",
                {
                    "notebook_name": "notebooks/nb1",
                    "display_name": "ArXiv Paper",
                    "source": {"kind": "url", "url": "https://arxiv.org/abs/2401.00001"},
                },
            )
        )
        assert url_res["source_name"].startswith("notebooks/nb1/sources/")

        inline_res = _as_dict(
            await client.call_tool(
                "upload_url_or_markdown",
                {
                    "notebook_name": "notebooks/nb1",
                    "display_name": "Inline Note",
                    "source": {"kind": "inline_markdown", "content": "# Inline\nHello"},
                },
            )
        )
        assert inline_res["state"] == "ACTIVE"

        local_res = _as_dict(
            await client.call_tool(
                "upload_url_or_markdown",
                {
                    "notebook_name": "notebooks/nb1",
                    "display_name": "Local Note",
                    "source": {"kind": "local_markdown", "path": str(local_md)},
                },
            )
        )
        assert local_res["state"] == "ACTIVE"

        listed = _as_dict(
            await client.call_tool(
                "list_notebook_sources",
                {"notebook_name": "notebooks/nb1"},
            )
        )
        assert listed["count"] == 3

        status = _as_dict(
            await client.call_tool(
                "get_source_status",
                {"source_name": url_res["source_name"]},
            )
        )
        assert status["name"] == url_res["source_name"]
        assert status["state"] == "PROCESSING"


@pytest.mark.asyncio
async def test_contribute_document_dedup_deleted_failed_and_notes_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _MockNotebookBackend()
    rt = _make_runtime(tmp_path, backend, monkeypatch)
    monkeypatch.setattr(server, "_runtime", rt)

    storage = tmp_path / "storage"
    pdf1 = make_text_pdf(
        storage / "smith2021.pdf",
        text=(
            "Smith 2021 introduces a novel sampling framework for high dimensional "
            "Bayesian inference with strong theoretical guarantees and empirical validation."
        ),
    )
    pdf2 = make_text_pdf(
        storage / "smith2021b.pdf",
        text=(
            "Smith 2021b extends the sampling framework to non-stationary distributions "
            "and provides adaptive step size control across distributed workers."
        ),
    )
    scanned = make_blank_pdf(storage / "scanned.pdf")

    async with Client(server.mcp) as client:
        first = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(pdf1),
                    "metadata": {
                        "citekey": "smith2021",
                        "title": "Sampling Framework",
                        "authors": ["Alice Smith"],
                        "year": 2021,
                    },
                },
            )
        )
        assert first["status"] == "uploaded"
        assert first["display_name"] == "smith2021 — Sampling Framework"

        dup = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(pdf1),
                    "metadata": {"citekey": "smith2021", "title": "Sampling Framework"},
                },
            )
        )
        assert dup["status"] == "skipped_duplicate"
        assert dup["match_type"] == "local_ledger_sha256"

        # Deleting remote source allows re-upload without force_reupload
        backend.sources.pop(first["source_name"])
        reup = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(pdf1),
                    "metadata": {"citekey": "smith2021", "title": "Sampling Framework"},
                },
            )
        )
        assert reup["status"] == "uploaded"

        # FAILED remote source is ignored during dedup
        backend.sources[reup["source_name"]]["state"] = "FAILED"
        reup2 = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(pdf1),
                    "metadata": {"citekey": "smith2021", "title": "Sampling Framework"},
                },
            )
        )
        assert reup2["status"] == "uploaded"

        # smith2021b must NOT be treated as a duplicate of smith2021
        second = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(pdf2),
                    "metadata": {"citekey": "smith2021b", "title": "Follow-up Study"},
                },
            )
        )
        assert second["status"] == "uploaded"
        assert second["display_name"] == "smith2021b — Follow-up Study"

        # Scanned PDF rejected when allow_scanned=False
        with pytest.raises(ToolError, match="OCR text layer"):
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(scanned),
                    "metadata": {"citekey": "scan2020", "title": "Scanned Paper"},
                },
            )

        # Allowed when allow_scanned=True; notes failure preserves uploaded outcome
        backend.fail_next_text_create = True
        forced = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(scanned),
                    "metadata": {"citekey": "scan2020", "title": "Scanned Paper"},
                    "notes_markdown": "- Important note",
                    "allow_scanned": True,
                    "upload_notes_separately": True,
                },
            )
        )
        assert forced["status"] == "uploaded"
        assert forced["notes_error"] is not None

        # Re-syncing already-uploaded scanned PDF skips cleanly instead of failing OCR
        resync_scan = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(scanned),
                    "metadata": {"citekey": "scan2020", "title": "Scanned Paper"},
                },
            )
        )
        assert resync_scan["status"] == "skipped_duplicate"


@pytest.mark.asyncio
async def test_remote_duplicate_upserted_into_empty_ledger_and_same_title_not_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _MockNotebookBackend()
    backend.sources["notebooks/nb1/sources/pre1"] = {
        "name": "notebooks/nb1/sources/pre1",
        "displayName": "gamma2024 — Existing Remote Paper",
        "mimeType": "application/pdf",
        "state": "ACTIVE",
    }
    rt = _make_runtime(tmp_path, backend, monkeypatch)
    monkeypatch.setattr(server, "_runtime", rt)
    storage = tmp_path / "storage"
    pdf_gamma = make_text_pdf(
        storage / "gamma2024.pdf",
        text="Gamma 2024 provides enough extractable characters for OCR text layer validation checks.",
    )
    ed1 = make_text_pdf(
        storage / "ed1.pdf",
        text="First editorial paper with plenty of extractable text for PDF OCR verification check.",
    )
    ed2 = make_text_pdf(
        storage / "ed2.pdf",
        text="Second completely different editorial paper with plenty of extractable PDF text content.",
    )

    async with Client(server.mcp) as client:
        skipped = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(pdf_gamma),
                    "metadata": {"citekey": "gamma2024", "title": "Existing Remote Paper"},
                    "notes_markdown": "- Notes from second desktop",
                },
            )
        )
        assert skipped["status"] == "skipped_duplicate"
        assert skipped["match_type"] == "remote_list_sources"
        rows = rt.ledger.get_all("notebooks/nb1")
        assert len(rows) == 1
        assert rows[0]["source_name"] == "notebooks/nb1/sources/pre1"
        assert rows[0]["notes_markdown"] == "- Notes from second desktop"

        # Two distinct PDFs without citekey/zotero_key sharing title "Editorial" must BOTH upload
        r1 = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(ed1),
                    "metadata": {"title": "Editorial"},
                },
            )
        )
        r2 = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(ed2),
                    "metadata": {"title": "Editorial"},
                },
            )
        )
        assert r1["status"] == "uploaded"
        assert r2["status"] == "uploaded"


@pytest.mark.asyncio
async def test_contribute_zotero_batch_csv_line_endings_and_partial_auth_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _MockNotebookBackend()
    rt = _make_runtime(tmp_path, backend, monkeypatch)
    monkeypatch.setattr(server, "_runtime", rt)

    storage = tmp_path / "storage"
    pdf_a = make_text_pdf(
        storage / "alpha2023.pdf",
        text=(
            "Alpha 2023 evaluates retrieval augmented generation accuracy across scientific "
            "literature benchmarks with detailed ablation tables and error analysis."
        ),
    )
    pdf_b = make_text_pdf(
        storage / "beta2024.pdf",
        text=(
            "Beta 2024 analyzes long-context reasoning performance across multi-document "
            "synthesis tasks and reports consistent gains from structured metadata."
        ),
    )
    note_b = storage / "beta_notes.md"
    note_b.write_text("- Key finding from Beta 2024 page 7.", encoding="utf-8")
    scanned = make_blank_pdf(storage / "unocred.pdf")

    async with Client(server.mcp) as client:
        batch_res = _as_dict(
            await client.call_tool(
                "contribute_zotero_batch",
                {
                    "notebook_name": "notebooks/nb1",
                    "batch_label": "week 1",
                    "items": [
                        {
                            "file_path": str(pdf_a),
                            "metadata": {
                                "citekey": "alpha2023",
                                "title": "RAG Evaluation",
                                "authors": ["A. Author"],
                                "year": 2023,
                            },
                            "notes_markdown": "- Highlight from Alpha 2023.",
                        },
                        {
                            "file_path": str(pdf_b),
                            "metadata": {
                                "citekey": "beta2024",
                                "title": "Long Context Reasoning",
                                "authors": ["B. Author"],
                                "year": 2024,
                            },
                            "notes_path": str(note_b),
                        },
                        {
                            "file_path": str(pdf_a),
                            "metadata": {
                                "citekey": "alpha2023",
                                "title": "RAG Evaluation",
                            },
                        },
                        {
                            "file_path": str(scanned),
                            "metadata": {
                                "citekey": "scan2025",
                                "title": "Image Only Scan",
                            },
                        },
                    ],
                },
            )
        )

        assert batch_res["batch_label"] == "week_1"
        assert batch_res["uploaded"] == 2
        assert batch_res["skipped"] == 1
        assert batch_res["failed"] == 1
        assert batch_res["companion_sources"]["notes_source_name"] is not None
        assert batch_res["companion_sources"]["manifest_source_name"] is not None

        # Verify no \r\r\n double-CR corruption in uploaded CSV bytes
        csv_uploads = [u for u in backend.uploads if u["mimeType"] == "text/csv"]
        assert len(csv_uploads) == 1
        raw_csv = csv_uploads[0]["data"]
        assert b"\r\r\n" not in raw_csv
        rows = list(csv.DictReader(io.StringIO(raw_csv.decode("utf-8"))))
        assert {r["citekey"] for r in rows} == {"alpha2023", "beta2024"}

        pub_res = _as_dict(
            await client.call_tool(
                "publish_ledger_manifest",
                {
                    "notebook_name": "notebooks/nb1",
                    "label": "snapshot",
                    "include_all_notes": True,
                },
            )
        )
        assert pub_res["entry_count"] == 2
        assert pub_res["manifest_source_name"].startswith("notebooks/nb1/sources/")
        assert pub_res["notes_source_name"].startswith("notebooks/nb1/sources/")

    # AuthError mid-batch must return partial outcomes instead of aborting silently
    pdf_c = make_text_pdf(
        storage / "gamma.pdf",
        text="Gamma paper with sufficient extractable characters for OCR text layer verification check.",
    )
    pdf_d = make_text_pdf(
        storage / "delta.pdf",
        text="Delta paper with sufficient extractable characters for OCR text layer verification check.",
    )
    orig_upload = rt.client.upload_file_resumable
    call_n = 0

    def flaky_upload(*args, **kwargs):
        nonlocal call_n
        call_n += 1
        if call_n == 2:
            raise AuthError("token expired")
        return orig_upload(*args, **kwargs)

    monkeypatch.setattr(rt.client, "upload_file_resumable", flaky_upload)
    async with Client(server.mcp) as client:
        partial = _as_dict(
            await client.call_tool(
                "contribute_zotero_batch",
                {
                    "notebook_name": "notebooks/nb1",
                    "publish_csv_manifest": False,
                    "items": [
                        {"file_path": str(pdf_c), "metadata": {"citekey": "gamma2025"}},
                        {"file_path": str(pdf_d), "metadata": {"citekey": "delta2025"}},
                    ],
                },
            )
        )
        assert partial["uploaded"] == 1
        assert partial["failed"] == 1
        assert "token expired" in (partial["items"][1]["error"] or "")


@pytest.mark.asyncio
async def test_unopenable_ledger_does_not_break_list_notebooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _MockNotebookBackend()
    rt = _make_runtime(tmp_path, backend, monkeypatch)
    # Replace ledger path with an existing directory so SQLite cannot open it
    bad_dir = tmp_path / "not_a_db"
    bad_dir.mkdir()
    rt.settings = rt.settings.model_copy(update={"ledger_db_path": bad_dir})
    rt._ledger = None
    monkeypatch.setattr(server, "_runtime", rt)

    async with Client(server.mcp) as client:
        nbs = _as_dict(await client.call_tool("list_notebooks", {}))
        assert nbs["count"] == 1
        with pytest.raises(ToolError, match="Unable to open ledger DB"):
            await client.call_tool("publish_ledger_manifest", {"notebook_name": "notebooks/nb1"})


def test_cli_mutually_exclusive_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["zotero-nb-mcp", "--doctor", "--smoke-test"])
    with pytest.raises(SystemExit) as exc:
        server.main()
    assert exc.value.code == 2


@pytest.mark.asyncio
async def test_ledger_write_failure_after_upload_returns_uploaded_and_updates_remote_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _MockNotebookBackend()
    rt = _make_runtime(tmp_path, backend, monkeypatch)
    monkeypatch.setattr(server, "_runtime", rt)
    storage = tmp_path / "storage"
    pdf = make_text_pdf(
        storage / "ledgerfail.pdf",
        text="Paper with plenty of extractable characters to pass the OCR text layer verification check.",
    )

    def boom_record(**kwargs):
        raise server.sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(rt.ledger, "record", boom_record)
    async with Client(server.mcp) as client:
        res = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(pdf),
                    "metadata": {"citekey": "lock2026", "title": "Locked"},
                    "notes_markdown": "- note",
                },
            )
        )
        assert res["status"] == "uploaded"
        assert "database is locked" in (res["ledger_error"] or "")
        assert res["notes_captured"] is False


@pytest.mark.asyncio
async def test_publish_manifest_preserves_csv_when_notes_upload_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _MockNotebookBackend()
    rt = _make_runtime(tmp_path, backend, monkeypatch)
    monkeypatch.setattr(server, "_runtime", rt)
    rt.ledger.record(
        notebook_name="notebooks/nb1",
        sha256="abc123",
        display_name="ck1 — Paper",
        source_name="notebooks/nb1/sources/s1",
        file_path="/tmp/a.pdf",
        mime_type="application/pdf",
        size_bytes=10,
        metadata={"citekey": "ck1", "title": "Paper"},
        notes_markdown="- Saved note",
    )
    backend.sources["notebooks/nb1/sources/s1"] = {
        "name": "notebooks/nb1/sources/s1",
        "displayName": "ck1 — Paper",
        "mimeType": "application/pdf",
        "state": "ACTIVE",
    }
    backend.fail_next_text_create = True
    async with Client(server.mcp) as client:
        res = _as_dict(
            await client.call_tool(
                "publish_ledger_manifest",
                {"notebook_name": "notebooks/nb1", "include_all_notes": True},
            )
        )
        assert res["manifest_source_name"].startswith("notebooks/nb1/sources/")
        assert res["notes_source_name"] is None
        assert res["notes_error"] is not None


@pytest.mark.asyncio
async def test_note_named_after_citekey_and_deleting_state_do_not_skip_pdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _MockNotebookBackend()
    backend.sources["notebooks/nb1/sources/note1"] = {
        "name": "notebooks/nb1/sources/note1",
        "displayName": "smith2021 - notes",
        "mimeType": "text/markdown",
        "state": "ACTIVE",
    }
    rt = _make_runtime(tmp_path, backend, monkeypatch)
    monkeypatch.setattr(server, "_runtime", rt)
    storage = tmp_path / "storage"
    pdf = make_text_pdf(
        storage / "smith2021.pdf",
        text="Smith 2021 PDF body with enough extractable text for OCR layer verification checks.",
    )
    async with Client(server.mcp) as client:
        # Finding 6: markdown note named after citekey must not block PDF upload
        up = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(pdf),
                    "metadata": {"citekey": "smith2021", "title": "Paper"},
                },
            )
        )
        assert up["status"] == "uploaded"

        # Finding 13: DELETING remote copy allows immediate re-upload
        backend.sources[up["source_name"]]["state"] = "DELETING"
        reup = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(pdf),
                    "metadata": {"citekey": "smith2021", "title": "Paper"},
                },
            )
        )
        assert reup["status"] == "uploaded"


@pytest.mark.asyncio
async def test_duplicate_publishes_notes_updates_metadata_and_handles_shared_and_supp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _MockNotebookBackend()
    rt = _make_runtime(tmp_path, backend, monkeypatch)
    monkeypatch.setattr(server, "_runtime", rt)
    storage = tmp_path / "storage"
    main_pdf = make_text_pdf(
        storage / "main.pdf",
        text="Main paper PDF text with plenty of extractable characters for OCR verification check.",
    )
    supp_pdf = make_text_pdf(
        storage / "supp.pdf",
        text="Supplementary appendix PDF text with different bytes and plenty of extractable text.",
    )

    async with Client(server.mcp) as client:
        # Upload main paper with minimal metadata
        r_main = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(main_pdf),
                    "metadata": {"citekey": "smith2021", "title": "Main Paper"},
                },
            )
        )
        assert r_main["status"] == "uploaded"

        # Finding 9: metadata-only correction on duplicate updates ledger
        r_meta = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(main_pdf),
                    "metadata": {
                        "citekey": "smith2021",
                        "title": "Main Paper",
                        "doi": "10.1000/fixed",
                        "venue": "ICML",
                        "tags": ["bayesian"],
                    },
                },
            )
        )
        assert r_meta["status"] == "skipped_duplicate"
        row_main = rt.ledger.get_all("notebooks/nb1")[0]
        assert row_main["doi"] == "10.1000/fixed"
        assert row_main["venue"] == "ICML"

        # Finding 8: duplicate with new notes publishes via upload_notes_separately
        r_notes = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(main_pdf),
                    "metadata": {"citekey": "smith2021", "title": "Main Paper"},
                    "notes_markdown": "- Brand new highlight",
                    "upload_notes_separately": True,
                },
            )
        )
        assert r_notes["status"] == "skipped_duplicate"
        assert r_notes["notes_captured"] is True
        assert r_notes["notes_source_name"] is not None

        # Finding 8 (batch): duplicate with new notes joins batch notes bundle
        b_dup = _as_dict(
            await client.call_tool(
                "contribute_zotero_batch",
                {
                    "notebook_name": "notebooks/nb1",
                    "batch_label": "notes_only",
                    "items": [
                        {
                            "file_path": str(main_pdf),
                            "metadata": {"citekey": "smith2021", "title": "Main Paper"},
                            "notes_markdown": "- Updated batch highlight",
                        }
                    ],
                },
            )
        )
        assert b_dup["uploaded"] == 0
        assert b_dup["skipped"] == 1
        assert b_dup["companion_sources"]["notes_source_name"] is not None
        assert b_dup["companion_sources"]["manifest_source_name"] is not None

        # Finding 4: second attachment with display_name_override uploads cleanly
        r_supp = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(supp_pdf),
                    "metadata": {
                        "citekey": "smith2021",
                        "title": "Supplement",
                        "display_name_override": "smith2021 supplement",
                    },
                },
            )
        )
        assert r_supp["status"] == "uploaded"

        # Finding 5: second Zotero item sharing main.pdf bytes gets its own ledger row
        r_chap_b = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(main_pdf),
                    "metadata": {"citekey": "chapB", "title": "Chapter B"},
                    "notes_markdown": "- Chapter B notes",
                },
            )
        )
        assert r_chap_b["status"] == "skipped_duplicate"
        all_rows = rt.ledger.get_all("notebooks/nb1")
        assert {(r["citekey"], r["display_name_override"]) for r in all_rows} == {
            ("smith2021", None),
            ("smith2021", "smith2021 supplement"),
            ("chapB", None),
        }
        chap_b_row = next(r for r in all_rows if r["citekey"] == "chapB")
        assert chap_b_row["doi"] is None

        # Finding 12: deleting remote supplement excludes it from published manifest
        backend.sources.pop(r_supp["source_name"])
        pub = _as_dict(
            await client.call_tool(
                "publish_ledger_manifest",
                {"notebook_name": "notebooks/nb1", "label": "after_del"},
            )
        )
        assert pub["entry_count"] == 2


@pytest.mark.asyncio
async def test_concurrent_uploads_deduplicate_and_oversized_notes_use_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import time

    backend = _MockNotebookBackend()
    rt = _make_runtime(tmp_path, backend, monkeypatch)
    monkeypatch.setattr(server, "_runtime", rt)
    storage = tmp_path / "storage"
    pdf = make_text_pdf(
        storage / "concurrent.pdf",
        text="Concurrent upload PDF with sufficient extractable characters for OCR check.",
    )

    orig_upload = rt.client.upload_file_resumable

    def slow_upload(*args, **kwargs):
        time.sleep(0.1)
        return orig_upload(*args, **kwargs)

    monkeypatch.setattr(rt.client, "upload_file_resumable", slow_upload)
    async with Client(server.mcp) as client:
        # Finding 7: overlapping calls upload only once
        r1, r2 = await asyncio.gather(
            client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(pdf),
                    "metadata": {"citekey": "race2026", "title": "Race Paper"},
                },
            ),
            client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(pdf),
                    "metadata": {"citekey": "race2026", "title": "Race Paper"},
                },
            ),
        )
        statuses = sorted([_as_dict(r1)["status"], _as_dict(r2)["status"]])
        assert statuses == ["skipped_duplicate", "uploaded"]
        assert len([u for u in backend.uploads if u["mimeType"] == "application/pdf"]) == 1

        # Finding 3: >1 MB markdown notes use resumable upload instead of inline CreateSource
        monkeypatch.setattr(rt.client, "upload_file_resumable", orig_upload)
        big_md = storage / "big_notes.md"
        big_md.write_text("# Big\n" + ("a" * 1_100_000), encoding="utf-8")
        big_res = _as_dict(
            await client.call_tool(
                "upload_url_or_markdown",
                {
                    "notebook_name": "notebooks/nb1",
                    "display_name": "Big Notes",
                    "source": {"kind": "local_markdown", "path": str(big_md)},
                },
            )
        )
        assert big_res["source_name"].startswith("notebooks/nb1/sources/")
        assert any(u["mimeType"] == "text/markdown" for u in backend.uploads)
