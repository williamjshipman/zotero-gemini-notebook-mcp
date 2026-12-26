from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from zotero_nb_mcp.client import GeminiNotebookClient
from zotero_nb_mcp.config import CHUNK_GRANULARITY

from conftest import FakeTokenManager


def _has_header(headers: httpx.Headers, name: str) -> bool:
    return name.lower() in {k.lower() for k in headers.keys()}


def test_429_retry_info_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("zotero_nb_mcp.client.time.sleep", sleeps.append)

    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                429,
                json={
                    "error": {
                        "code": 429,
                        "status": "RESOURCE_EXHAUSTED",
                        "message": "Rate limit exceeded",
                        "details": [
                            {
                                "@type": "type.googleapis.com/google.rpc.RetryInfo",
                                "retryDelay": "2.5s",
                            }
                        ],
                    }
                },
            )
        return httpx.Response(
            200,
            json={"notebooks": [{"name": "notebooks/nb1", "displayName": "Research"}]},
        )

    client = GeminiNotebookClient(FakeTokenManager())
    client._http = httpx.Client(transport=httpx.MockTransport(handler))

    nbs = client.list_notebooks()
    assert attempts == 2
    assert sleeps == [2.5]
    assert len(nbs) == 1
    assert nbs[0].name == "notebooks/nb1"
    assert nbs[0].display_name == "Research"


def test_429_retry_after_header(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("zotero_nb_mcp.client.time.sleep", sleeps.append)

    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "4"}, text="slow down")
        return httpx.Response(200, json={"notebooks": []})

    client = GeminiNotebookClient(FakeTokenManager())
    client._http = httpx.Client(transport=httpx.MockTransport(handler))

    assert client.list_notebooks() == []
    assert attempts == 2
    assert sleeps == [4.0]


def test_401_triggers_single_force_refresh() -> None:
    auth = FakeTokenManager()
    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization"))
        if len(seen_auth) == 1:
            return httpx.Response(401, json={"error": {"message": "Expired"}})
        return httpx.Response(200, json={"notebooks": []})

    client = GeminiNotebookClient(auth)
    client._http = httpx.Client(transport=httpx.MockTransport(handler))

    assert client.list_notebooks() == []
    assert seen_auth == ["Bearer test-token", "Bearer refreshed-token-1"]
    assert auth.refresh_count == 1
    assert auth.calls == [False, True, False]


@pytest.mark.parametrize("failure_mode", ["http_503", "connect_error"])
def test_resumable_upload_no_auth_header_and_query_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("zotero_nb_mcp.client.time.sleep", sleeps.append)

    file_size = 600 * 1024
    data = bytes((i % 251) for i in range(file_size))
    payload_file = tmp_path / "large.pdf"
    payload_file.write_bytes(data)

    upload_url = "https://upload.example.test/session-123"
    received = bytearray()
    injected_failure = False
    events: list[tuple[str, str, str | None, int | None, bool]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal injected_failure
        url = str(request.url)
        cmd = request.headers.get("X-Goog-Upload-Command")
        offset_hdr = request.headers.get("X-Goog-Upload-Offset")
        offset = int(offset_hdr) if offset_hdr is not None else None
        has_auth = _has_header(request.headers, "Authorization")
        events.append((url, cmd or "", offset_hdr, len(request.content), has_auth))

        if cmd == "start":
            assert has_auth is True
            return httpx.Response(
                200,
                headers={
                    "X-Goog-Upload-URL": upload_url,
                    "X-Goog-Upload-Chunk-Granularity": str(CHUNK_GRANULARITY),
                },
            )

        assert url == upload_url
        assert has_auth is False, f"Authorization header leaked on {cmd} to upload_url"

        if cmd == "query":
            return httpx.Response(
                200,
                headers={
                    "X-Goog-Upload-Status": "active",
                    "X-Goog-Upload-Size-Received": str(len(received)),
                },
            )

        assert offset == len(received)
        if offset == CHUNK_GRANULARITY and not injected_failure:
            injected_failure = True
            if failure_mode == "http_503":
                return httpx.Response(503, text="backend unavailable")
            raise httpx.ConnectError("connection reset", request=request)

        received.extend(request.content)
        if cmd == "upload, finalize":
            return httpx.Response(
                200,
                headers={"X-Goog-Upload-Status": "final"},
                json={
                    "source": {
                        "name": "notebooks/nb1/sources/uploaded-1",
                        "displayName": "large.pdf",
                        "mimeType": "application/pdf",
                        "state": "PROCESSING",
                    }
                },
            )
        return httpx.Response(200, headers={"X-Goog-Upload-Status": "active"})

    client = GeminiNotebookClient(FakeTokenManager(), chunk_size=CHUNK_GRANULARITY)
    client._http = httpx.Client(transport=httpx.MockTransport(handler))

    src = client.upload_file_resumable(
        notebook_name="notebooks/nb1",
        file_path=payload_file,
        mime_type="application/pdf",
        display_name="large.pdf",
        file_size=file_size,
    )

    assert src.name == "notebooks/nb1/sources/uploaded-1"
    assert bytes(received) == data
    assert injected_failure is True
    assert sleeps == [2]

    cmds = [e[1] for e in events]
    assert cmds == ["start", "upload", "upload", "query", "upload", "upload, finalize"]
    # Start has auth; every subsequent request to upload_url must not
    assert events[0][4] is True
    assert all(e[4] is False for e in events[1:])
