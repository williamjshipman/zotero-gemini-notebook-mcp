from __future__ import annotations

import logging
import random
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from .auth import TokenManager
from .config import API_BASE, DEFAULT_CHUNK_SIZE, UPLOAD_BASE
from .models import (
    NotebookListResponse,
    NotebookResource,
    SourceListResponse,
    SourceResource,
)

logger = logging.getLogger(__name__)
_ModelT = TypeVar("_ModelT", bound=BaseModel)


class NotebookAPIError(RuntimeError):
    """Raised on non-retryable, schema-mismatched, or exhausted API failures."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class _WriteRateLimiter:
    """Thread-safe sliding-window limiter for CreateSource / UploadSource."""

    def __init__(self, max_per_minute: int) -> None:
        self._max = max_per_minute
        self._timestamps: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                while self._timestamps and now - self._timestamps[0] >= 60.0:
                    self._timestamps.popleft()
                if len(self._timestamps) < self._max:
                    self._timestamps.append(now)
                    return
                wait_for = 60.0 - (now - self._timestamps[0]) + 0.25
            logger.info("Rate limiter pacing write request for %.2fs", wait_for)
            time.sleep(max(0.1, wait_for))


def _parse_retry_delay(resp: httpx.Response) -> float | None:
    retry_after = resp.headers.get("Retry-After")
    if retry_after:
        try:
            return max(0.5, float(retry_after))
        except ValueError:
            pass
    try:
        details = resp.json().get("error", {}).get("details", [])
        for entry in details:
            if str(entry.get("@type", "")).endswith("RetryInfo"):
                raw = str(entry.get("retryDelay", ""))
                m = re.match(r"^(\d+(?:\.\d+)?)s$", raw)
                if m:
                    return max(0.5, float(m.group(1)))
    except Exception:
        pass
    return None


def _format_api_error(resp: httpx.Response) -> str:
    try:
        err = resp.json().get("error", {})
        msg = err.get("message") or resp.text[:400]
        status = err.get("status") or ""
        if "WORKSPACE_ACCOUNT_NOT_SUPPORTED" in msg:
            return (
                "HTTP 403 WORKSPACE_ACCOUNT_NOT_SUPPORTED: During Public Preview, "
                "the Gemini Notebook API only supports personal Google accounts."
            )
        if "Account not found for user" in msg:
            return (
                "HTTP 404 Account not found: Sign in to Gemini Notebook once in a "
                "browser with this Google account before calling the API."
            )
        return f"HTTP {resp.status_code} {status}: {msg}".strip()
    except Exception:
        return f"HTTP {resp.status_code}: {resp.text[:400]}"


def _parse_model(resp: httpx.Response, model: type[_ModelT]) -> _ModelT:
    try:
        payload = resp.json()
    except ValueError as exc:
        raise NotebookAPIError(
            f"Expected JSON from Gemini Notebook API ({resp.request.url}), got invalid body."
        ) from exc
    try:
        return model.model_validate(payload)
    except PydanticValidationError as exc:
        raise NotebookAPIError(
            f"Unexpected Gemini Notebook API response schema for {model.__name__}: {exc}"
        ) from exc


def _parse_uploaded_source(resp: httpx.Response) -> SourceResource:
    try:
        payload = resp.json()
    except ValueError as exc:
        raise NotebookAPIError(
            "Upload completed, but response body was not valid JSON."
        ) from exc
    if isinstance(payload, dict) and isinstance(payload.get("source"), dict):
        payload = payload["source"]
    try:
        return SourceResource.model_validate(payload)
    except PydanticValidationError as exc:
        raise NotebookAPIError(
            f"Unexpected UploadSource response schema: {exc}"
        ) from exc


class GeminiNotebookClient:
    def __init__(
        self,
        token_manager: TokenManager,
        *,
        max_writes_per_minute: int = 18,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        sources_cache_ttl_s: float = 45.0,
    ) -> None:
        self._auth = token_manager
        self._limiter = _WriteRateLimiter(max_writes_per_minute)
        self._chunk_size = chunk_size
        self._cache_ttl = sources_cache_ttl_s
        self._cache_lock = threading.Lock()
        self._sources_cache: dict[str, tuple[float, list[SourceResource]]] = {}
        self._http = httpx.Client(
            timeout=httpx.Timeout(connect=15.0, read=120.0, write=120.0, pool=15.0),
            follow_redirects=False,
        )

    def _invalidate_cache(self, notebook_name: str) -> None:
        with self._cache_lock:
            self._sources_cache.pop(notebook_name, None)

    def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        is_write: bool = False,
        max_retries: int = 5,
    ) -> httpx.Response:
        if is_write:
            self._limiter.acquire()

        refreshed_after_401 = False
        for attempt in range(max_retries + 1):
            headers = self._auth.get_headers(force_refresh=False)
            if json_body is not None:
                headers["Content-Type"] = "application/json; charset=UTF-8"
            if extra_headers:
                headers.update(extra_headers)

            try:
                resp = self._http.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
            except httpx.HTTPError as exc:
                if attempt >= max_retries:
                    raise NotebookAPIError(f"Network error calling {url}: {exc}") from exc
                sleep_s = min(30.0, (2 ** attempt) + random.uniform(0.1, 0.8))
                time.sleep(sleep_s)
                continue

            if resp.status_code == 401 and not refreshed_after_401:
                refreshed_after_401 = True
                self._auth.get_headers(force_refresh=True)
                continue

            if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_retries:
                delay = _parse_retry_delay(resp)
                if delay is None:
                    delay = min(60.0, (2 ** attempt) + random.uniform(0.2, 1.0))
                logger.warning(
                    "Transient %s on %s %s; retrying in %.2fs (attempt %d/%d)",
                    resp.status_code,
                    method,
                    url,
                    delay,
                    attempt + 1,
                    max_retries,
                )
                time.sleep(delay)
                continue

            if resp.status_code >= 400:
                raise NotebookAPIError(
                    _format_api_error(resp),
                    status_code=resp.status_code,
                )
            return resp

        raise NotebookAPIError(f"Exhausted retries for {method} {url}")

    def list_notebooks(self) -> list[NotebookResource]:
        results: list[NotebookResource] = []
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {"pageSize": 100}
            if page_token:
                params["pageToken"] = page_token
            resp = self._request("GET", f"{API_BASE}/notebooks", params=params)
            page = _parse_model(resp, NotebookListResponse)
            results.extend(page.notebooks)
            page_token = page.next_page_token
            if not page_token:
                return results

    def create_notebook(self, display_name: str) -> NotebookResource:
        resp = self._request(
            "POST",
            f"{API_BASE}/notebooks",
            json_body={"display_name": display_name[:500]},
            is_write=True,
        )
        return _parse_model(resp, NotebookResource)

    def list_sources(
        self,
        notebook_name: str,
        *,
        force_refresh: bool = False,
    ) -> list[SourceResource]:
        if not force_refresh:
            with self._cache_lock:
                cached = self._sources_cache.get(notebook_name)
                if cached and (time.monotonic() - cached[0]) < self._cache_ttl:
                    return list(cached[1])

        results: list[SourceResource] = []
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {"pageSize": 100}
            if page_token:
                params["pageToken"] = page_token
            resp = self._request(
                "GET",
                f"{API_BASE}/{notebook_name}/sources",
                params=params,
            )
            page = _parse_model(resp, SourceListResponse)
            results.extend(page.sources)
            page_token = page.next_page_token
            if not page_token:
                break

        with self._cache_lock:
            self._sources_cache[notebook_name] = (time.monotonic(), results)
        return list(results)

    def get_source(self, source_name: str) -> SourceResource:
        resp = self._request("GET", f"{API_BASE}/{source_name}")
        return _parse_model(resp, SourceResource)

    def create_text_source(
        self,
        notebook_name: str,
        display_name: str,
        content: str,
        mime_type: str = "text/markdown",
    ) -> SourceResource:
        if mime_type not in ("text/plain", "text/markdown"):
            raise ValueError(f"Unsupported text mime_type: {mime_type}")
        resp = self._request(
            "POST",
            f"{API_BASE}/{notebook_name}/sources",
            json_body={
                "display_name": display_name[:500],
                "mime_type": mime_type,
                "text_content": {"content": content},
            },
            is_write=True,
        )
        self._invalidate_cache(notebook_name)
        return _parse_model(resp, SourceResource)

    def create_web_source(
        self,
        notebook_name: str,
        url: str,
        display_name: str | None = None,
    ) -> SourceResource:
        body: dict[str, Any] = {"web_content": {"url": url}}
        if display_name:
            body["display_name"] = display_name[:500]
        resp = self._request(
            "POST",
            f"{API_BASE}/{notebook_name}/sources",
            json_body=body,
            is_write=True,
        )
        self._invalidate_cache(notebook_name)
        return _parse_model(resp, SourceResource)

    def upload_file_resumable(
        self,
        notebook_name: str,
        file_path: Path,
        mime_type: str,
        display_name: str,
        file_size: int,
    ) -> SourceResource:
        """Stream a local file (up to 200 MiB) via Google's resumable upload protocol."""
        start_resp = self._request(
            "POST",
            f"{UPLOAD_BASE}/{notebook_name}/sources:upload",
            json_body={"source": {"displayName": display_name[:500]}},
            extra_headers={
                "X-Goog-Upload-Protocol": "resumable",
                "X-Goog-Upload-Command": "start",
                "X-Goog-Upload-Header-Content-Type": mime_type,
                "X-Goog-Upload-Header-Content-Length": str(file_size),
            },
            is_write=True,
        )
        upload_url = start_resp.headers.get("X-Goog-Upload-URL")
        if not upload_url:
            raise NotebookAPIError(
                "Upload session started without an X-Goog-Upload-URL header."
            )

        granularity_raw = start_resp.headers.get("X-Goog-Upload-Chunk-Granularity", "0")
        try:
            granularity = int(granularity_raw)
        except ValueError:
            granularity = 0
        chunk_size = self._chunk_size
        if granularity > 0:
            chunk_size = max(granularity, (chunk_size // granularity) * granularity)

        # Do NOT send Authorization to upload_url; the URL itself authorizes the session.
        offset = 0
        chunk_retries = 0
        max_chunk_retries = 5

        with file_path.open("rb") as fh:
            while True:
                fh.seek(offset)
                chunk = fh.read(chunk_size)
                if not chunk:
                    raise NotebookAPIError(
                        f"Unexpected EOF at offset {offset}/{file_size} for {file_path.name}"
                    )
                is_last = (offset + len(chunk)) >= file_size
                headers = {
                    "Content-Length": str(len(chunk)),
                    "X-Goog-Upload-Offset": str(offset),
                    "X-Goog-Upload-Command": (
                        "upload, finalize" if is_last else "upload"
                    ),
                }
                try:
                    resp = self._http.post(upload_url, content=chunk, headers=headers)
                except httpx.HTTPError as exc:
                    if chunk_retries >= max_chunk_retries:
                        raise NotebookAPIError(
                            f"Upload interrupted and retries exhausted for {file_path.name}: {exc}"
                        ) from exc
                    chunk_retries += 1
                    time.sleep(min(20.0, 2 ** chunk_retries))
                    status, received, final_resp = self._query_upload(upload_url)
                    if status == "final" and final_resp is not None:
                        self._invalidate_cache(notebook_name)
                        return _parse_uploaded_source(final_resp)
                    offset = received
                    continue

                if resp.status_code >= 500 and chunk_retries < max_chunk_retries:
                    chunk_retries += 1
                    time.sleep(min(20.0, 2 ** chunk_retries))
                    status, received, final_resp = self._query_upload(upload_url)
                    if status == "final" and final_resp is not None:
                        self._invalidate_cache(notebook_name)
                        return _parse_uploaded_source(final_resp)
                    offset = received
                    continue

                if resp.status_code >= 400:
                    raise NotebookAPIError(
                        _format_api_error(resp),
                        status_code=resp.status_code,
                    )

                chunk_retries = 0
                if is_last or resp.headers.get("X-Goog-Upload-Status", "").lower() == "final":
                    self._invalidate_cache(notebook_name)
                    return _parse_uploaded_source(resp)

                offset += len(chunk)

    def _query_upload(
        self, upload_url: str
    ) -> tuple[str, int, httpx.Response | None]:
        resp = self._http.post(
            upload_url,
            headers={
                "Content-Length": "0",
                "X-Goog-Upload-Command": "query",
            },
        )
        if resp.status_code >= 400:
            raise NotebookAPIError(
                f"Failed to query resumable upload offset: {_format_api_error(resp)}",
                status_code=resp.status_code,
            )
        status = resp.headers.get("X-Goog-Upload-Status", "active").lower()
        received_raw = resp.headers.get("X-Goog-Upload-Size-Received", "0")
        try:
            received = int(received_raw)
        except ValueError:
            received = 0
        return status, received, (resp if status == "final" and resp.content else None)

    def wait_for_source(
        self,
        source_name: str,
        *,
        timeout_s: float = 120.0,
        poll_interval_s: float = 3.0,
    ) -> SourceResource:
        deadline = time.monotonic() + timeout_s
        while True:
            source = self.get_source(source_name)
            if source.state in ("ACTIVE", "FAILED") or time.monotonic() >= deadline:
                return source
            time.sleep(poll_interval_s)
