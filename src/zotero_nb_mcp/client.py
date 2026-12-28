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
from .config import API_BASE, DEFAULT_CHUNK_SIZE, MAX_INLINE_TEXT_BYTES, UPLOAD_BASE
from .models import (
    NotebookListResponse,
    NotebookResource,
    SourceListResponse,
    SourceResource,
)

logger = logging.getLogger(__name__)
_ModelT = TypeVar("_ModelT", bound=BaseModel)

MAX_RETRY_DELAY_S = 30.0
_DEFAULT_READ_TIMEOUT_S = 120.0
_DEFAULT_WRITE_TIMEOUT_S = 120.0
_DEFAULT_CONNECT_TIMEOUT_S = 15.0
_RESUME_SESSION_TTL_S = 6 * 3600.0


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

    def estimate_wait_for(self, count: int) -> float:
        """Estimate seconds until `count` additional write tokens can fit in the window."""
        if count <= 0:
            return 0.0
        with self._lock:
            now = time.monotonic()
            sched = [ts for ts in self._timestamps if now - ts < 60.0]
            for _ in range(count):
                if len(sched) < self._max:
                    sched.append(now)
                else:
                    sched.append(max(now, sched[-self._max] + 60.25))
            return max(0.0, sched[-1] - now)

    def acquire(self, *, deadline: float | None = None) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                while self._timestamps and now - self._timestamps[0] >= 60.0:
                    self._timestamps.popleft()
                if len(self._timestamps) < self._max:
                    self._timestamps.append(now)
                    return
                wait_for = max(0.1, 60.0 - (now - self._timestamps[0]) + 0.25)
                if deadline is not None and (now + wait_for) >= deadline:
                    raise NotebookAPIError(
                        "Write rate-limiter wait would exceed tool timeout; "
                        "retry shortly or split into smaller batches."
                    )
            logger.info("Rate limiter pacing write request for %.2fs", wait_for)
            time.sleep(wait_for)


def _check_deadline(deadline: float | None, context: str) -> float | None:
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise NotebookAPIError(f"Tool timeout budget exceeded before {context}.")
    return remaining


def _bounded_timeout(deadline: float | None) -> httpx.Timeout:
    if deadline is None:
        return httpx.Timeout(
            connect=_DEFAULT_CONNECT_TIMEOUT_S,
            read=_DEFAULT_READ_TIMEOUT_S,
            write=_DEFAULT_WRITE_TIMEOUT_S,
            pool=15.0,
        )
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise NotebookAPIError("Tool timeout budget exceeded before HTTP request.")
    return httpx.Timeout(
        connect=min(_DEFAULT_CONNECT_TIMEOUT_S, remaining),
        read=min(_DEFAULT_READ_TIMEOUT_S, remaining),
        write=min(_DEFAULT_WRITE_TIMEOUT_S, remaining),
        pool=min(15.0, remaining),
    )


def _sleep_bounded(delay: float, *, deadline: float | None = None) -> None:
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or delay >= remaining:
            raise NotebookAPIError("Retry backoff would exceed tool timeout; retry shortly.")
    time.sleep(max(0.0, delay))


def _parse_retry_delay(resp: httpx.Response) -> float | None:
    retry_after = resp.headers.get("Retry-After")
    if retry_after:
        try:
            return min(MAX_RETRY_DELAY_S, max(0.5, float(retry_after)))
        except ValueError:
            pass
    try:
        details = resp.json().get("error", {}).get("details", [])
        for entry in details:
            if str(entry.get("@type", "")).endswith("RetryInfo"):
                raw = str(entry.get("retryDelay", ""))
                m = re.match(r"^(\d+(?:\.\d+)?)s$", raw)
                if m:
                    return min(MAX_RETRY_DELAY_S, max(0.5, float(m.group(1))))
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
        raise NotebookAPIError("Upload completed, but response body was not valid JSON.") from exc
    if isinstance(payload, dict) and isinstance(payload.get("source"), dict):
        payload = payload["source"]
    try:
        return SourceResource.model_validate(payload)
    except PydanticValidationError as exc:
        raise NotebookAPIError(f"Unexpected UploadSource response schema: {exc}") from exc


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
        self._resume_lock = threading.Lock()
        self._resume_sessions: dict[tuple[str, str, str, str, int], tuple[str, int, float]] = {}
        self._http = httpx.Client(
            timeout=httpx.Timeout(
                connect=_DEFAULT_CONNECT_TIMEOUT_S,
                read=_DEFAULT_READ_TIMEOUT_S,
                write=_DEFAULT_WRITE_TIMEOUT_S,
                pool=15.0,
            ),
            follow_redirects=False,
        )

    def estimate_write_wait(self, count: int) -> float:
        return self._limiter.estimate_wait_for(count)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> GeminiNotebookClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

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
        idempotent: bool | None = None,
        max_retries: int = 5,
        deadline: float | None = None,
    ) -> httpx.Response:
        if idempotent is None:
            idempotent = method.upper() in ("GET", "HEAD", "PUT", "DELETE")

        _check_deadline(deadline, f"{method} {url}")
        if is_write:
            self._limiter.acquire(deadline=deadline)

        refreshed_after_401 = False
        attempt = 0
        pending_headers: dict[str, str] | None = None

        while attempt <= max_retries:
            _check_deadline(deadline, f"{method} {url}")
            if pending_headers is not None:
                headers = pending_headers
                pending_headers = None
            else:
                try:
                    headers = self._auth.get_headers(force_refresh=False, deadline=deadline)
                except TypeError:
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
                    timeout=_bounded_timeout(deadline),
                )
            except httpx.HTTPError as exc:
                safe_to_retry = idempotent or isinstance(
                    exc, (httpx.ConnectError, httpx.ConnectTimeout)
                )
                if not safe_to_retry or attempt >= max_retries:
                    raise NotebookAPIError(f"Network error calling {url}: {exc}") from exc
                sleep_s = min(MAX_RETRY_DELAY_S, (2**attempt) + random.uniform(0.1, 0.8))
                _sleep_bounded(sleep_s, deadline=deadline)
                attempt += 1
                continue

            if resp.status_code == 401 and not refreshed_after_401:
                refreshed_after_401 = True
                try:
                    pending_headers = self._auth.get_headers(force_refresh=True, deadline=deadline)
                except TypeError:
                    pending_headers = self._auth.get_headers(force_refresh=True)
                continue

            retryable_codes = (429, 500, 502, 503, 504) if idempotent else (429, 503)
            if resp.status_code in retryable_codes and attempt < max_retries:
                delay = _parse_retry_delay(resp)
                if delay is None:
                    delay = min(MAX_RETRY_DELAY_S, (2**attempt) + random.uniform(0.2, 1.0))
                logger.warning(
                    "Transient %s on %s %s; retrying in %.2fs (attempt %d/%d)",
                    resp.status_code,
                    method,
                    url,
                    delay,
                    attempt + 1,
                    max_retries,
                )
                _sleep_bounded(delay, deadline=deadline)
                attempt += 1
                continue

            if resp.status_code >= 400:
                raise NotebookAPIError(
                    _format_api_error(resp),
                    status_code=resp.status_code,
                )
            return resp

        raise NotebookAPIError(f"Exhausted retries for {method} {url}")

    def list_notebooks(self, *, deadline: float | None = None) -> list[NotebookResource]:
        results: list[NotebookResource] = []
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {"pageSize": 100}
            if page_token:
                params["pageToken"] = page_token
            resp = self._request("GET", f"{API_BASE}/notebooks", params=params, deadline=deadline)
            page = _parse_model(resp, NotebookListResponse)
            results.extend(page.notebooks)
            page_token = page.next_page_token
            if not page_token:
                return results

    def create_notebook(
        self, display_name: str, *, deadline: float | None = None
    ) -> NotebookResource:
        resp = self._request(
            "POST",
            f"{API_BASE}/notebooks",
            json_body={"displayName": display_name[:500]},
            is_write=True,
            idempotent=False,
            deadline=deadline,
        )
        return _parse_model(resp, NotebookResource)

    def list_sources(
        self,
        notebook_name: str,
        *,
        force_refresh: bool = False,
        deadline: float | None = None,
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
                deadline=deadline,
            )
            page = _parse_model(resp, SourceListResponse)
            results.extend(page.sources)
            page_token = page.next_page_token
            if not page_token:
                break

        with self._cache_lock:
            self._sources_cache[notebook_name] = (time.monotonic(), results)
        return list(results)

    def get_source(self, source_name: str, *, deadline: float | None = None) -> SourceResource:
        resp = self._request("GET", f"{API_BASE}/{source_name}", deadline=deadline)
        return _parse_model(resp, SourceResource)

    def create_text_source(
        self,
        notebook_name: str,
        display_name: str,
        content: str,
        mime_type: str = "text/markdown",
        *,
        deadline: float | None = None,
    ) -> SourceResource:
        if mime_type not in ("text/plain", "text/markdown"):
            raise ValueError(f"Unsupported text mime_type: {mime_type}")
        encoded_len = len(content.encode("utf-8"))
        if encoded_len > MAX_INLINE_TEXT_BYTES:
            raise ValueError(
                f"Inline text content is {encoded_len:,} bytes, exceeding the "
                f"{MAX_INLINE_TEXT_BYTES:,}-byte CreateSource limit; use upload_file_resumable."
            )
        resp = self._request(
            "POST",
            f"{API_BASE}/{notebook_name}/sources",
            json_body={
                "displayName": display_name[:500],
                "mimeType": mime_type,
                "textContent": {"content": content},
            },
            is_write=True,
            idempotent=False,
            deadline=deadline,
        )
        self._invalidate_cache(notebook_name)
        return _parse_model(resp, SourceResource)

    def create_web_source(
        self,
        notebook_name: str,
        url: str,
        display_name: str | None = None,
        *,
        deadline: float | None = None,
    ) -> SourceResource:
        body: dict[str, Any] = {"webContent": {"url": url}}
        if display_name:
            body["displayName"] = display_name[:500]
        resp = self._request(
            "POST",
            f"{API_BASE}/{notebook_name}/sources",
            json_body=body,
            is_write=True,
            idempotent=False,
            deadline=deadline,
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
        *,
        deadline: float | None = None,
        existing_source_names: set[str] | None = None,
        resume_key: str | None = None,
    ) -> SourceResource:
        """Stream a local file (up to 200 MiB) via Google's resumable upload protocol."""
        _check_deadline(deadline, f"uploading {file_path.name}")
        preexisting = set(existing_source_names or ())

        session_key = (
            (notebook_name, resume_key, display_name[:500], mime_type, file_size)
            if resume_key
            else None
        )

        def _evict_session() -> None:
            if session_key is None:
                return
            with self._resume_lock:
                self._resume_sessions.pop(session_key, None)

        def _lookup_finalized_source() -> SourceResource:
            target = display_name[:500].strip()
            matches = [
                s
                for s in self.list_sources(notebook_name, force_refresh=True, deadline=deadline)
                if s.state not in ("FAILED", "DELETING")
                and s.name not in preexisting
                and (s.display_name or "").strip() == target
            ]
            if matches:
                matches.sort(key=lambda s: s.create_time or "", reverse=True)
                return matches[0]
            raise NotebookAPIError(
                f"Upload session finalized for {file_path.name}, but the server "
                "returned an empty body and the new source could not be located."
            )

        upload_url: str | None = None
        granularity = 0
        offset = 0
        high_water_offset = 0

        if session_key is not None:
            now = time.monotonic()
            with self._resume_lock:
                cached = self._resume_sessions.get(session_key)
                if cached is not None and (now - cached[2]) >= _RESUME_SESSION_TTL_S:
                    self._resume_sessions.pop(session_key, None)
                    cached = None
            if cached is not None:
                cached_url, cached_granularity, _ = cached
                try:
                    c_status, c_received, c_final = self._query_upload(
                        cached_url, deadline=deadline
                    )
                except NotebookAPIError as q_err:
                    is_stale_4xx = q_err.status_code is not None and (
                        400 <= q_err.status_code < 500 and q_err.status_code not in (408, 429)
                    )
                    if is_stale_4xx:
                        _evict_session()
                    else:
                        raise
                else:
                    if c_status == "final":
                        _evict_session()
                        self._invalidate_cache(notebook_name)
                        if c_final is not None:
                            return _parse_uploaded_source(c_final)
                        return _lookup_finalized_source()
                    if c_status == "cancelled":
                        _evict_session()
                    else:
                        upload_url = cached_url
                        granularity = cached_granularity
                        offset = min(max(0, c_received), file_size)
                        high_water_offset = offset
                        logger.info(
                            "Resuming upload for %s at offset %d/%d",
                            file_path.name,
                            offset,
                            file_size,
                        )

        if upload_url is None:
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
                idempotent=True,
                deadline=deadline,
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
            if session_key is not None:
                with self._resume_lock:
                    self._resume_sessions[session_key] = (
                        upload_url,
                        granularity,
                        time.monotonic(),
                    )

        assert upload_url is not None
        active_upload_url = upload_url
        chunk_size = self._chunk_size
        if granularity > 0:
            chunk_size = max(granularity, (chunk_size // granularity) * granularity)

        # Do NOT send Authorization to upload_url; the URL itself authorizes the session.
        chunk_retries = 0
        max_chunk_retries = 5

        def _recover_offset() -> tuple[str, int, httpx.Response | None]:
            nonlocal chunk_retries
            while True:
                _check_deadline(deadline, f"querying upload status for {file_path.name}")
                try:
                    return self._query_upload(active_upload_url, deadline=deadline)
                except httpx.HTTPError as q_exc:
                    if chunk_retries >= max_chunk_retries:
                        raise NotebookAPIError(
                            f"Upload status query failed after retries for {file_path.name}: {q_exc}"
                        ) from q_exc
                    chunk_retries += 1
                    _sleep_bounded(min(20.0, 2**chunk_retries), deadline=deadline)
                except NotebookAPIError as q_err:
                    retryable_q = q_err.status_code is not None and (
                        q_err.status_code in (408, 429) or q_err.status_code >= 500
                    )
                    if retryable_q and chunk_retries < max_chunk_retries:
                        chunk_retries += 1
                        _sleep_bounded(min(20.0, 2**chunk_retries), deadline=deadline)
                        continue
                    if q_err.status_code is not None and 400 <= q_err.status_code < 500:
                        _evict_session()
                    raise

        def _handle_recovery(
            err_hint: str, retry_delay: float | None = None
        ) -> SourceResource | None:
            nonlocal offset, chunk_retries, high_water_offset
            if chunk_retries >= max_chunk_retries:
                raise NotebookAPIError(
                    f"Upload interrupted and retries exhausted for {file_path.name}: {err_hint}"
                )
            chunk_retries += 1
            delay = retry_delay if retry_delay is not None else min(20.0, 2**chunk_retries)
            _sleep_bounded(delay, deadline=deadline)
            status, received, final_resp = _recover_offset()
            if status == "cancelled":
                _evict_session()
                raise NotebookAPIError(
                    f"Resumable upload session was cancelled by the server for {file_path.name}."
                )
            if status == "final":
                _evict_session()
                self._invalidate_cache(notebook_name)
                if final_resp is not None:
                    return _parse_uploaded_source(final_resp)
                return _lookup_finalized_source()
            new_off = min(max(0, received), file_size)
            offset = new_off
            if new_off > high_water_offset:
                high_water_offset = new_off
            return None

        with file_path.open("rb") as fh:
            while True:
                _check_deadline(deadline, f"uploading chunk for {file_path.name}")
                remaining = file_size - offset
                if remaining <= 0:
                    _check_deadline(deadline, f"finalizing {file_path.name}")
                    try:
                        fin_resp = self._http.post(
                            active_upload_url,
                            content=b"",
                            headers={
                                "Content-Length": "0",
                                "X-Goog-Upload-Offset": str(file_size),
                                "X-Goog-Upload-Command": "finalize",
                            },
                            timeout=_bounded_timeout(deadline),
                        )
                    except httpx.HTTPError as f_exc:
                        maybe_done = _handle_recovery(str(f_exc))
                        if maybe_done is not None:
                            return maybe_done
                        continue

                    if fin_resp.status_code in (408, 429) or fin_resp.status_code >= 500:
                        if chunk_retries < max_chunk_retries:
                            maybe_done = _handle_recovery(
                                f"HTTP {fin_resp.status_code}",
                                retry_delay=_parse_retry_delay(fin_resp),
                            )
                            if maybe_done is not None:
                                return maybe_done
                            continue
                    if fin_resp.status_code >= 400:
                        _evict_session()
                        raise NotebookAPIError(
                            _format_api_error(fin_resp),
                            status_code=fin_resp.status_code,
                        )
                    _evict_session()
                    self._invalidate_cache(notebook_name)
                    return _parse_uploaded_source(fin_resp)

                to_read = min(chunk_size, remaining)
                fh.seek(offset)
                chunk = fh.read(to_read)
                if not chunk:
                    raise NotebookAPIError(
                        f"Unexpected EOF at offset {offset}/{file_size} for {file_path.name}"
                    )
                is_last = (offset + len(chunk)) >= file_size
                headers = {
                    "Content-Length": str(len(chunk)),
                    "X-Goog-Upload-Offset": str(offset),
                    "X-Goog-Upload-Command": ("upload, finalize" if is_last else "upload"),
                }
                try:
                    resp = self._http.post(
                        active_upload_url,
                        content=chunk,
                        headers=headers,
                        timeout=_bounded_timeout(deadline),
                    )
                except httpx.HTTPError as exc:
                    maybe_done = _handle_recovery(str(exc))
                    if maybe_done is not None:
                        return maybe_done
                    continue

                if resp.status_code in (408, 429) or resp.status_code >= 500:
                    if chunk_retries < max_chunk_retries:
                        maybe_done = _handle_recovery(
                            f"HTTP {resp.status_code}",
                            retry_delay=_parse_retry_delay(resp),
                        )
                        if maybe_done is not None:
                            return maybe_done
                        continue

                if resp.status_code >= 400:
                    _evict_session()
                    raise NotebookAPIError(
                        _format_api_error(resp),
                        status_code=resp.status_code,
                    )

                if is_last or resp.headers.get("X-Goog-Upload-Status", "").lower() == "final":
                    _evict_session()
                    self._invalidate_cache(notebook_name)
                    return _parse_uploaded_source(resp)

                new_offset = offset + len(chunk)
                if new_offset > high_water_offset:
                    high_water_offset = new_offset
                    chunk_retries = 0
                offset = new_offset

    def _query_upload(
        self, upload_url: str, *, deadline: float | None = None
    ) -> tuple[str, int, httpx.Response | None]:
        resp = self._http.post(
            upload_url,
            headers={
                "Content-Length": "0",
                "X-Goog-Upload-Command": "query",
            },
            timeout=_bounded_timeout(deadline),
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
        deadline: float | None = None,
    ) -> SourceResource:
        end = time.monotonic() + timeout_s
        if deadline is not None:
            end = min(end, deadline)
        while True:
            source = self.get_source(source_name, deadline=deadline)
            if source.state in ("ACTIVE", "FAILED", "DELETING") or time.monotonic() >= end:
                return source
            remaining = end - time.monotonic()
            if remaining <= 0:
                return source
            time.sleep(min(poll_interval_s, remaining))
