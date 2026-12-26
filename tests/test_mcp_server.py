from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from zotero_nb_mcp import server
from zotero_nb_mcp.client import GeminiNotebookClient
from zotero_nb_mcp.config import CHUNK_GRANULARITY, Settings
from zotero_nb_mcp.ledger import IngestionLedger

from conftest import FakeTokenManager, make_blank_pdf, make_text_pdf


class _MockNotebookBackend:
    """In-memory fake for notebook.googleapis.com REST + resumable upload endpoints."""

    def __init__(self) -> None:
        self.notebooks: list[dict] = [
            {"name": "notebooks/nb1", "displayName": "Existing NB"}
        ]
        self.sources: dict[str, dict] = {}
        self._seq = 0
        self._sessions: dict[str, dict] = {}
        self.text_creates: list[dict] = []
        self.web_creates: list[dict] = []
        self.uploads: list[dict] = []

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
                "displayName": body["display_name"],
            }
            self.notebooks.append(nb)
            return httpx.Response(200, json=nb)

        # Sources list / create
        if path.startswith("/v1/notebooks/") and path.endswith("/sources"):
            nb_name = path.removeprefix("/v1/").removesuffix("/sources")
            if method == "GET":
                matching = [
                    s for name, s in self.sources.items() if name.startswith(f"{nb_name}/")
                ]
                return httpx.Response(200, json={"sources": matching})
            if method == "POST":
                body = json.loads(request.content.decode("utf-8"))
                sid = self._next_source_id()
                src_name = f"{nb_name}/sources/{sid}"
                if "text_content" in body:
                    record = {
                        "name": src_name,
                        "displayName": body.get("display_name"),
                        "mimeType": body.get("mime_type", "text/markdown"),
                        "state": "ACTIVE",
                    }
                    self.text_creates.append(
                        {
                            **record,
                            "content": body["text_content"]["content"],
                        }
                    )
                elif "web_content" in body:
                    record = {
                        "name": src_name,
                        "displayName": body.get("display_name"),
                        "mimeType": "text/html",
                        "state": "PROCESSING",
                    }
                    self.web_creates.append(
                        {
                            **record,
                            "url": body["web_content"]["url"],
                        }
                    )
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
    assert settings.ledger_db_path == expected_ledger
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
            "contribute_zotero_document",
            "contribute_zotero_batch",
            "publish_ledger_manifest",
            "upload_url_or_markdown",
        }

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
async def test_contribute_document_dedup_and_scanned_pdf(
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

        # Allowed when allow_scanned=True
        forced = _as_dict(
            await client.call_tool(
                "contribute_zotero_document",
                {
                    "notebook_name": "notebooks/nb1",
                    "file_path": str(scanned),
                    "metadata": {"citekey": "scan2020", "title": "Scanned Paper"},
                    "allow_scanned": True,
                },
            )
        )
        assert forced["status"] == "uploaded"


@pytest.mark.asyncio
async def test_contribute_zotero_batch_and_publish_manifest(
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
        # Seed pdf_a? Actually test duplicate within batch by including pdf_a twice
        # Wait: seed nothing beforehand so uploaded == 2, skipped == 1, failed == 1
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

        # Exactly ONE consolidated Markdown notes source containing both papers' notes
        assert len(backend.text_creates) == 1
        notes_src = backend.text_creates[0]
        assert notes_src["displayName"] == "zotero_notes_week_1.md"
        assert notes_src["mimeType"] == "text/markdown"
        assert "alpha2023" in notes_src["content"]
        assert "Highlight from Alpha 2023." in notes_src["content"]
        assert "beta2024" in notes_src["content"]
        assert "Key finding from Beta 2024 page 7." in notes_src["content"]

        # Exactly ONE CSV manifest uploaded via resumable upload
        csv_uploads = [u for u in backend.uploads if u["mimeType"] == "text/csv"]
        assert len(csv_uploads) == 1
        assert csv_uploads[0]["displayName"] == "zotero_index_week_1.csv"
        rows = list(csv.DictReader(io.StringIO(csv_uploads[0]["data"].decode("utf-8"))))
        assert {r["citekey"] for r in rows} == {"alpha2023", "beta2024"}

        # Publish snapshot manifest including all notes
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
        assert backend.text_creates[-1]["displayName"] == "zotero_notes_snapshot.md"
        assert "Highlight from Alpha 2023." in backend.text_creates[-1]["content"]
        assert "Key finding from Beta 2024 page 7." in backend.text_creates[-1]["content"]
