from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest
from conftest import FakeTokenManager

from zotero_nb_mcp.auth import AuthError, TokenManager, _write_secure_token
from zotero_nb_mcp.client import MAX_RETRY_DELAY_S, GeminiNotebookClient, NotebookAPIError
from zotero_nb_mcp.config import CHUNK_GRANULARITY, Settings


def _has_header(headers: httpx.Headers, name: str) -> bool:
    return name.lower() in {k.lower() for k in headers.keys()}


def test_429_retry_info_backoff_and_cap(monkeypatch: pytest.MonkeyPatch) -> None:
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
        if attempts == 2:
            return httpx.Response(429, headers={"Retry-After": "999"}, text="slow down")
        return httpx.Response(
            200,
            json={"notebooks": [{"name": "notebooks/nb1", "displayName": "Research"}]},
        )

    client = GeminiNotebookClient(FakeTokenManager())
    client._http = httpx.Client(transport=httpx.MockTransport(handler))

    nbs = client.list_notebooks()
    assert attempts == 3
    assert sleeps == [2.5, MAX_RETRY_DELAY_S]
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


def test_401_triggers_single_force_refresh_without_extra_header_call() -> None:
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
    # Refreshed headers are reused directly without an extra get_headers(force_refresh=False).
    assert auth.calls == [False, True]


def test_non_idempotent_post_does_not_retry_read_timeout_or_500() -> None:
    for mode in ("read_timeout", "http_500"):
        calls = 0

        def handler(request: httpx.Request, _mode: str = mode) -> httpx.Response:
            nonlocal calls
            calls += 1
            if _mode == "read_timeout":
                raise httpx.ReadTimeout("timed out after send", request=request)
            return httpx.Response(500, json={"error": {"message": "boom"}})

        client = GeminiNotebookClient(FakeTokenManager())
        client._http = httpx.Client(transport=httpx.MockTransport(handler))
        with pytest.raises(NotebookAPIError):
            client.create_notebook("Test")
        assert calls == 1


def test_create_requests_use_camel_case() -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"name": "notebooks/nb1/sources/s1", "displayName": "x", "state": "ACTIVE"},
        )

    client = GeminiNotebookClient(FakeTokenManager())
    client._http = httpx.Client(transport=httpx.MockTransport(handler))
    client.create_notebook("NB")
    client.create_text_source("notebooks/nb1", "Doc", "hello")
    client.create_web_source("notebooks/nb1", "https://example.com", "Web")

    assert "displayName" in bodies[0] and "display_name" not in bodies[0]
    assert "textContent" in bodies[1] and "mimeType" in bodies[1]
    assert "webContent" in bodies[2] and "displayName" in bodies[2]


@pytest.mark.parametrize("failure_mode", ["http_503", "http_429", "http_408", "connect_error"])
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
            if failure_mode == "http_429":
                return httpx.Response(429, headers={"Retry-After": "1"}, text="rate limited")
            if failure_mode == "http_408":
                return httpx.Response(408, text="timeout")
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
    assert sleeps == ([1.0] if failure_mode == "http_429" else [2])
    cmds = [e[1] for e in events]
    assert cmds == ["start", "upload", "upload", "query", "upload", "upload, finalize"]
    assert events[0][4] is True
    assert all(e[4] is False for e in events[1:])


def test_resumable_upload_query_retries_and_cancelled_and_empty_final(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("zotero_nb_mcp.client.time.sleep", lambda _: None)
    payload_file = tmp_path / "doc.pdf"
    payload_file.write_bytes(b"a" * 1024)
    upload_url = "https://upload.example.test/s"

    # 1. Query raises ConnectError once, then recovers with empty-body final found via list_sources
    step = 0

    def handler_empty_final(request: httpx.Request) -> httpx.Response:
        nonlocal step
        step += 1
        cmd = request.headers.get("X-Goog-Upload-Command")
        if cmd == "start":
            return httpx.Response(200, headers={"X-Goog-Upload-URL": upload_url})
        if cmd == "upload, finalize":
            raise httpx.ConnectError("drop", request=request)
        if cmd == "query":
            if step == 3:
                raise httpx.ConnectError("query drop", request=request)
            return httpx.Response(200, headers={"X-Goog-Upload-Status": "final"})
        # list_sources lookup fallback
        return httpx.Response(
            200,
            json={
                "sources": [
                    {
                        "name": "notebooks/nb1/sources/found-1",
                        "displayName": "doc.pdf",
                        "state": "PROCESSING",
                    }
                ]
            },
        )

    c1 = GeminiNotebookClient(FakeTokenManager())
    c1._http = httpx.Client(transport=httpx.MockTransport(handler_empty_final))
    src = c1.upload_file_resumable(
        "notebooks/nb1", payload_file, "application/pdf", "doc.pdf", 1024
    )
    assert src.name == "notebooks/nb1/sources/found-1"

    # 2. Cancelled session raises NotebookAPIError immediately
    def handler_cancelled(request: httpx.Request) -> httpx.Response:
        cmd = request.headers.get("X-Goog-Upload-Command")
        if cmd == "start":
            return httpx.Response(200, headers={"X-Goog-Upload-URL": upload_url})
        if cmd == "upload, finalize":
            return httpx.Response(503, text="err")
        return httpx.Response(200, headers={"X-Goog-Upload-Status": "cancelled"})

    c2 = GeminiNotebookClient(FakeTokenManager())
    c2._http = httpx.Client(transport=httpx.MockTransport(handler_cancelled))
    with pytest.raises(NotebookAPIError, match="cancelled"):
        c2.upload_file_resumable("notebooks/nb1", payload_file, "application/pdf", "doc.pdf", 1024)

    # 3. File grows after stat(): read must be capped to declared file_size
    sent_lengths: list[int] = []

    def handler_capped(request: httpx.Request) -> httpx.Response:
        cmd = request.headers.get("X-Goog-Upload-Command")
        if cmd == "start":
            return httpx.Response(200, headers={"X-Goog-Upload-URL": upload_url})
        sent_lengths.append(len(request.content))
        return httpx.Response(
            200,
            headers={"X-Goog-Upload-Status": "final"},
            json={"name": "notebooks/nb1/sources/s2", "state": "PROCESSING"},
        )

    payload_file.write_bytes(b"x" * 4096)  # larger than declared 1024
    c3 = GeminiNotebookClient(FakeTokenManager())
    c3._http = httpx.Client(transport=httpx.MockTransport(handler_capped))
    c3.upload_file_resumable("notebooks/nb1", payload_file, "application/pdf", "doc.pdf", 1024)
    assert sent_lengths == [1024]


def test_token_manager_reloads_external_token_and_scopes_gcp_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    existing_parent = tmp_path / "existing_dir"
    existing_parent.mkdir(mode=0o755)
    before_mode = existing_parent.stat().st_mode if os.name == "posix" else None

    token_path = existing_parent / "token.json"
    _write_secure_token(
        token_path,
        json.dumps(
            {
                "token": "t1",
                "refresh_token": "r1",
                "client_id": "c",
                "client_secret": "s",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        ),
    )
    if os.name == "posix" and before_mode is not None:
        assert existing_parent.stat().st_mode == before_mode

    # Ambient GOOGLE_CLOUD_PROJECT must NOT leak onto personal OAuth tokens
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "ambient-work-project")
    settings = Settings(
        _env_file=None,
        token_path=token_path,
        ledger_db_path=tmp_path / "ledger.db",
    )
    assert settings.gcp_project_id is None

    tm = TokenManager(settings)

    # Use a simple valid fake credential loader to avoid network expiry checks
    class _Cred:
        def __init__(self, tok: str) -> None:
            self.token = tok
            self.valid = True

        def refresh(self, req: object) -> None:
            pass

        def to_json(self) -> str:
            return json.dumps({"token": self.token})

    monkeypatch.setattr(
        "zotero_nb_mcp.auth.Credentials.from_authorized_user_file",
        lambda path, scopes: _Cred(json.loads(Path(path).read_text())["token"]),
    )
    h1 = tm.get_headers()
    assert h1 == {"Authorization": "Bearer t1"}
    assert "x-goog-user-project" not in h1

    # Simulate external --auth updating token.json while server runs
    token_path.write_text(json.dumps({"token": "t2"}), encoding="utf-8")
    h2 = tm.get_headers()
    assert h2 == {"Authorization": "Bearer t2"}


def test_token_manager_transient_refresh_retry_and_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from google.auth.exceptions import TransportError

    sleeps: list[float] = []
    monkeypatch.setattr("zotero_nb_mcp.auth.time.sleep", sleeps.append)
    token_path = tmp_path / "token.json"
    token_path.write_text(json.dumps({"token": "old"}), encoding="utf-8")

    class _FailCred:
        token = None
        valid = False
        calls = 0

        def refresh(self, req: object) -> None:
            self.calls += 1
            raise TransportError("dns glitch")

    cred = _FailCred()
    monkeypatch.setattr(
        "zotero_nb_mcp.auth.Credentials.from_authorized_user_file",
        lambda path, scopes: cred,
    )
    settings = Settings(_env_file=None, token_path=token_path, ledger_db_path=tmp_path / "l.db")
    tm = TokenManager(settings)
    with pytest.raises(AuthError, match="Transient network error"):
        tm.get_headers()
    assert cred.calls == 3
    assert sleeps == [1.0, 2.0]


def test_elapsed_deadline_aborts_before_sending_and_caps_timeout(tmp_path: Path) -> None:
    import time

    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"notebooks": []})

    client = GeminiNotebookClient(FakeTokenManager())
    client._http = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(NotebookAPIError, match="budget exceeded"):
        client.list_notebooks(deadline=time.monotonic() - 1.0)
    assert called is False

    seen_timeouts: list[httpx.Timeout] = []

    def spy_request(method: str, url: str, **kwargs):
        seen_timeouts.append(kwargs["timeout"])
        return httpx.Response(200, json={"notebooks": []})

    client._http.request = spy_request  # type: ignore[method-assign]
    client.list_notebooks(deadline=time.monotonic() + 3.0)
    assert seen_timeouts and seen_timeouts[0].read <= 3.0


def test_empty_final_excludes_failed_and_preexisting_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("zotero_nb_mcp.client.time.sleep", lambda _: None)
    payload_file = tmp_path / "doc.pdf"
    payload_file.write_bytes(b"a" * 1024)
    upload_url = "https://upload.example.test/s2"

    def handler(request: httpx.Request) -> httpx.Response:
        cmd = request.headers.get("X-Goog-Upload-Command")
        if cmd == "start":
            return httpx.Response(200, headers={"X-Goog-Upload-URL": upload_url})
        if cmd == "upload, finalize":
            raise httpx.ConnectError("drop", request=request)
        if cmd == "query":
            return httpx.Response(200, headers={"X-Goog-Upload-Status": "final"})
        return httpx.Response(
            200,
            json={
                "sources": [
                    {
                        "name": "notebooks/nb1/sources/old-failed",
                        "displayName": "doc.pdf",
                        "state": "FAILED",
                    },
                    {
                        "name": "notebooks/nb1/sources/old-active",
                        "displayName": "doc.pdf",
                        "state": "ACTIVE",
                    },
                    {
                        "name": "notebooks/nb1/sources/brand-new",
                        "displayName": "doc.pdf",
                        "state": "PROCESSING",
                    },
                ]
            },
        )

    c = GeminiNotebookClient(FakeTokenManager())
    c._http = httpx.Client(transport=httpx.MockTransport(handler))
    src = c.upload_file_resumable(
        "notebooks/nb1",
        payload_file,
        "application/pdf",
        "doc.pdf",
        1024,
        existing_source_names={"notebooks/nb1/sources/old-active"},
    )
    assert src.name == "notebooks/nb1/sources/brand-new"


def test_upload_rewind_without_progress_terminates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("zotero_nb_mcp.client.time.sleep", lambda _: None)
    payload_file = tmp_path / "big.pdf"
    payload_file.write_bytes(b"a" * (CHUNK_GRANULARITY * 3))
    upload_url = "https://upload.example.test/rewind"
    reqs = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal reqs
        reqs += 1
        cmd = request.headers.get("X-Goog-Upload-Command")
        if cmd == "start":
            return httpx.Response(200, headers={"X-Goog-Upload-URL": upload_url})
        if cmd == "query":
            # Missing X-Goog-Upload-Size-Received rewinds to 0
            return httpx.Response(200, headers={"X-Goog-Upload-Status": "active"})
        return (
            httpx.Response(503, text="err")
            if reqs % 2 == 0
            else httpx.Response(200, headers={"X-Goog-Upload-Status": "active"})
        )

    c = GeminiNotebookClient(FakeTokenManager(), chunk_size=CHUNK_GRANULARITY)
    c._http = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(NotebookAPIError):
        c.upload_file_resumable(
            "notebooks/nb1",
            payload_file,
            "application/pdf",
            "big.pdf",
            CHUNK_GRANULARITY * 3,
        )
    assert reqs < 50


def test_token_manager_does_not_resurrect_deleted_token_and_handles_retryable_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from google.auth.exceptions import RefreshError

    token_path = tmp_path / "token.json"
    token_path.write_text(json.dumps({"token": "t1"}), encoding="utf-8")

    class _Cred:
        def __init__(self) -> None:
            self.token = "t1"
            self.valid = True

        def refresh(self, req: object) -> None:
            token_path.unlink(missing_ok=True)
            self.token = "t-refreshed"
            self.valid = True

        def to_json(self) -> str:
            return json.dumps({"token": self.token})

    cred = _Cred()
    monkeypatch.setattr(
        "zotero_nb_mcp.auth.Credentials.from_authorized_user_file",
        lambda path, scopes: cred,
    )
    settings = Settings(_env_file=None, token_path=token_path, ledger_db_path=tmp_path / "l.db")
    tm = TokenManager(settings)
    tm.get_headers()
    tm.get_headers(force_refresh=True)
    # Deleted token.json must NOT be recreated by write-back
    assert not token_path.exists()

    # RefreshError(retryable=True) gives transient message instead of "Re-run"
    token_path.write_text(json.dumps({"token": "t2"}), encoding="utf-8")

    class _RetryableFail:
        token = None
        valid = False

        def refresh(self, req: object) -> None:
            raise RefreshError("503 backend", retryable=True)

    monkeypatch.setattr(
        "zotero_nb_mcp.auth.Credentials.from_authorized_user_file",
        lambda path, scopes: _RetryableFail(),
    )
    tm2 = TokenManager(settings)
    with pytest.raises(AuthError, match="Transient server error"):
        tm2.get_headers()


def test_rate_limiter_estimate_wait_small_max_no_index_error() -> None:
    from zotero_nb_mcp.client import _WriteRateLimiter

    lim = _WriteRateLimiter(max_per_minute=2)
    wait = lim.estimate_wait_for(3)
    assert wait >= 60.0
    lim1 = _WriteRateLimiter(max_per_minute=1)
    assert lim1.estimate_wait_for(3) >= 120.0
    assert lim.estimate_wait_for(2) == 0.0
    assert lim.estimate_wait_for(0) == 0.0


def test_create_text_source_rejects_over_inline_limit() -> None:
    client = GeminiNotebookClient(FakeTokenManager())
    with pytest.raises(ValueError, match="1,000,000"):
        client.create_text_source("notebooks/nb1", "Big", "x" * 1_000_001)


def test_finalize_empty_rewind_resends_missing_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("zotero_nb_mcp.client.time.sleep", lambda _: None)
    data = bytes((i % 251) for i in range(CHUNK_GRANULARITY * 2))
    payload = tmp_path / "rewind_fin.pdf"
    payload.write_bytes(data)
    upload_url = "https://upload.example.test/rewind-fin"
    received = bytearray()
    injected = False
    cmds: list[tuple[str, int, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal injected
        cmd = request.headers.get("X-Goog-Upload-Command", "")
        off = int(request.headers.get("X-Goog-Upload-Offset", "0"))
        cmds.append((cmd, off, len(request.content)))
        if cmd == "start":
            return httpx.Response(
                200,
                headers={
                    "X-Goog-Upload-URL": upload_url,
                    "X-Goog-Upload-Chunk-Granularity": str(CHUNK_GRANULARITY),
                },
            )
        if cmd == "query":
            return httpx.Response(
                200,
                headers={
                    "X-Goog-Upload-Status": "active",
                    "X-Goog-Upload-Size-Received": str(len(received)),
                },
            )
        if cmd == "upload, finalize" and not injected:
            # First drop leaves all bytes received; empty finalize then gets 503 and server rewinds.
            received.extend(request.content)
            raise httpx.ConnectError("drop last chunk", request=request)
        if cmd == "finalize" and not injected:
            injected = True
            del received[CHUNK_GRANULARITY:]
            return httpx.Response(503, text="reverted tail")
        received.extend(request.content)
        if "finalize" in cmd:
            return httpx.Response(
                200,
                headers={"X-Goog-Upload-Status": "final"},
                json={"name": "notebooks/nb1/sources/ok", "state": "PROCESSING"},
            )
        return httpx.Response(200, headers={"X-Goog-Upload-Status": "active"})

    c = GeminiNotebookClient(FakeTokenManager(), chunk_size=CHUNK_GRANULARITY)
    c._http = httpx.Client(transport=httpx.MockTransport(handler))
    src = c.upload_file_resumable(
        "notebooks/nb1", payload, "application/pdf", "rewind_fin.pdf", len(data)
    )
    assert src.name == "notebooks/nb1/sources/ok"
    assert bytes(received) == data
    assert ("upload, finalize", CHUNK_GRANULARITY, CHUNK_GRANULARITY) in cmds


def test_resumable_upload_session_cached_and_resumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    monkeypatch.setattr("zotero_nb_mcp.client.time.sleep", lambda _: None)
    data = b"z" * (CHUNK_GRANULARITY * 2)
    payload = tmp_path / "big_resume.pdf"
    payload.write_bytes(data)
    upload_url = "https://upload.example.test/resume-me"
    received = bytearray()
    starts = 0
    queries = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal starts, queries
        cmd = request.headers.get("X-Goog-Upload-Command", "")
        if cmd == "start":
            starts += 1
            return httpx.Response(
                200,
                headers={
                    "X-Goog-Upload-URL": upload_url,
                    "X-Goog-Upload-Chunk-Granularity": str(CHUNK_GRANULARITY),
                },
            )
        if cmd == "query":
            queries += 1
            return httpx.Response(
                200,
                headers={
                    "X-Goog-Upload-Status": "active",
                    "X-Goog-Upload-Size-Received": str(len(received)),
                },
            )
        received.extend(request.content)
        if "finalize" in cmd:
            return httpx.Response(
                200,
                headers={"X-Goog-Upload-Status": "final"},
                json={"name": "notebooks/nb1/sources/resumed", "state": "PROCESSING"},
            )
        return httpx.Response(200, headers={"X-Goog-Upload-Status": "active"})

    c = GeminiNotebookClient(FakeTokenManager(), chunk_size=CHUNK_GRANULARITY)
    # Use a tight fake deadline via monkeypatched monotonic after first chunk
    real_monotonic = time.monotonic
    t_base = real_monotonic()
    chunk_calls = 0

    def fake_monotonic() -> float:
        return t_base + (50.0 if chunk_calls >= 1 else 0.0)

    def counted_handler(request: httpx.Request) -> httpx.Response:
        nonlocal chunk_calls
        resp = handler(request)
        if request.headers.get("X-Goog-Upload-Command") == "upload":
            chunk_calls += 1
        return resp

    c._http = httpx.Client(transport=httpx.MockTransport(counted_handler))
    monkeypatch.setattr("zotero_nb_mcp.client.time.monotonic", fake_monotonic)
    with pytest.raises(NotebookAPIError, match="budget exceeded"):
        c.upload_file_resumable(
            "notebooks/nb1",
            payload,
            "application/pdf",
            "big_resume.pdf",
            len(data),
            deadline=t_base + 10.0,
            resume_key="sha-resume-1",
        )
    assert starts == 1
    assert len(received) == CHUNK_GRANULARITY

    # Second attempt resumes from offset CHUNK_GRANULARITY without starting a new session
    monkeypatch.setattr("zotero_nb_mcp.client.time.monotonic", real_monotonic)
    src = c.upload_file_resumable(
        "notebooks/nb1",
        payload,
        "application/pdf",
        "big_resume.pdf",
        len(data),
        resume_key="sha-resume-1",
    )
    assert src.name == "notebooks/nb1/sources/resumed"
    assert starts == 1
    assert queries == 1
    assert bytes(received) == data


def test_deleting_state_excluded_from_lookup_and_terminal_in_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("zotero_nb_mcp.client.time.sleep", lambda _: None)
    payload = tmp_path / "d.pdf"
    payload.write_bytes(b"a" * 512)
    upload_url = "https://upload.example.test/del"

    def handler(request: httpx.Request) -> httpx.Response:
        cmd = request.headers.get("X-Goog-Upload-Command")
        if cmd == "start":
            return httpx.Response(200, headers={"X-Goog-Upload-URL": upload_url})
        if cmd == "upload, finalize":
            raise httpx.ConnectError("drop", request=request)
        if cmd == "query":
            return httpx.Response(200, headers={"X-Goog-Upload-Status": "final"})
        if request.url.path.endswith("/sources"):
            return httpx.Response(
                200,
                json={
                    "sources": [
                        {
                            "name": "notebooks/nb1/sources/deleting-old",
                            "displayName": "d.pdf",
                            "state": "DELETING",
                        },
                        {
                            "name": "notebooks/nb1/sources/new-one",
                            "displayName": "d.pdf",
                            "state": "PROCESSING",
                        },
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"name": "notebooks/nb1/sources/deleting-old", "state": "DELETING"},
        )

    c = GeminiNotebookClient(FakeTokenManager())
    c._http = httpx.Client(transport=httpx.MockTransport(handler))
    src = c.upload_file_resumable("notebooks/nb1", payload, "application/pdf", "d.pdf", 512)
    assert src.name == "notebooks/nb1/sources/new-one"
    waited = c.wait_for_source("notebooks/nb1/sources/deleting-old", timeout_s=30.0)
    assert waited.state == "DELETING"


def test_run_interactive_oauth_headless_fallback_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import webbrowser

    from zotero_nb_mcp.auth import run_interactive_oauth

    secret = tmp_path / "client_secret.json"
    secret.write_text('{"installed": {}}', encoding="utf-8")
    token_path = tmp_path / "token.json"
    settings = Settings(
        _env_file=None,
        client_secret_path=secret,
        token_path=token_path,
        ledger_db_path=tmp_path / "l.db",
    )

    calls: list[bool] = []

    class _FakeCreds:
        def to_json(self) -> str:
            return json.dumps({"token": "ok"})

    class _FakeFlow:
        def run_local_server(self, *, open_browser: bool = True, **kwargs):
            calls.append(open_browser)
            if open_browser:
                raise webbrowser.Error("no browser")
            return _FakeCreds()

    monkeypatch.setattr(
        "zotero_nb_mcp.auth.InstalledAppFlow.from_client_secrets_file",
        lambda path, scopes: _FakeFlow(),
    )
    out = run_interactive_oauth(settings)
    assert out == token_path
    assert calls == [True, False]

    # Malformed client secret raises AuthError
    def _bad_secret(path, scopes):
        raise ValueError("bad json")

    monkeypatch.setattr(
        "zotero_nb_mcp.auth.InstalledAppFlow.from_client_secrets_file",
        _bad_secret,
    )
    with pytest.raises(AuthError, match="Invalid OAuth client secret"):
        run_interactive_oauth(settings)


def test_token_manager_reloads_adc_on_file_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adc_file = tmp_path / "adc.json"
    adc_file.write_text('{"account": "workspace"}', encoding="utf-8")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc_file))

    load_count = 0

    class _FakeAdc:
        def __init__(self, tok: str) -> None:
            self.token = tok
            self.valid = True
            self.quota_project_id = "proj-adc"

        def refresh(self, req: object) -> None:
            pass

    def _fake_default(scopes):
        nonlocal load_count
        load_count += 1
        return _FakeAdc(f"adc-tok-{load_count}"), "proj-adc"

    monkeypatch.setattr("zotero_nb_mcp.auth.google_auth_default", _fake_default)
    settings = Settings(
        _env_file=None,
        token_path=tmp_path / "missing_token.json",
        ledger_db_path=tmp_path / "l.db",
    )
    tm = TokenManager(settings)
    assert tm.get_headers()["Authorization"] == "Bearer adc-tok-1"
    assert tm.get_headers()["Authorization"] == "Bearer adc-tok-1"
    assert load_count == 1

    # Simulate `gcloud auth application-default login` rewriting ADC file
    adc_file.write_text('{"account": "personal"}', encoding="utf-8")
    assert tm.get_headers()["Authorization"] == "Bearer adc-tok-2"
    assert load_count == 2
