from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

from google.auth import default as google_auth_default
from google.auth.credentials import Credentials as BaseCredentials
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from .config import SCOPES, Settings

logger = logging.getLogger(__name__)


class AuthError(RuntimeError):
    """Raised when OAuth credentials cannot be loaded or refreshed."""


def _write_secure_token(token_path: Path, payload: str) -> None:
    token_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(token_path.parent, 0o700)
    except OSError:
        pass
    tmp = token_path.with_suffix(".tmp")
    tmp.write_text(payload, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(token_path)


def run_interactive_oauth(settings: Settings) -> Path:
    """One-time browser OAuth flow for personal Google accounts."""
    if not settings.client_secret_path or not settings.client_secret_path.is_file():
        raise AuthError(
            "Set ZOTERO_NB_CLIENT_SECRET to your downloaded OAuth Desktop "
            "client_secret.json path before running --auth."
        )
    flow = InstalledAppFlow.from_client_secrets_file(
        str(settings.client_secret_path),
        scopes=list(SCOPES),
    )
    creds = flow.run_local_server(
        port=0,
        access_type="offline",
        prompt="consent",
    )
    _write_secure_token(settings.token_path, creds.to_json())
    return settings.token_path


class TokenManager:
    """Thread-safe OAuth 2.0 token loader and refresher."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._lock = threading.Lock()
        self._creds: BaseCredentials | None = None
        self._uses_adc = False
        self._quota_project: str | None = settings.gcp_project_id

    def _load(self) -> None:
        if self._settings.token_path.is_file():
            self._creds = Credentials.from_authorized_user_file(
                str(self._settings.token_path),
                scopes=list(SCOPES),
            )
            self._uses_adc = False
            logger.info("Loaded OAuth user token from %s", self._settings.token_path)
            return

        creds, detected_project = google_auth_default(scopes=list(SCOPES))
        self._creds = creds
        self._uses_adc = True
        if not self._quota_project:
            self._quota_project = (
                getattr(creds, "quota_project_id", None) or detected_project
            )
        if not self._quota_project:
            logger.warning(
                "Using ADC without ZOTERO_NB_GCP_PROJECT set; requests may fail "
                "without an x-goog-user-project quota header."
            )
        logger.info("Loaded Application Default Credentials (quota project=%s)", self._quota_project)

    def get_headers(self, *, force_refresh: bool = False) -> dict[str, str]:
        with self._lock:
            if self._creds is None:
                try:
                    self._load()
                except Exception as exc:
                    raise AuthError(
                        "No valid Gemini Notebook credentials found. Run "
                        "`zotero-nb-mcp --auth` (with ZOTERO_NB_CLIENT_SECRET) or "
                        "`gcloud auth application-default login "
                        '--scopes="https://www.googleapis.com/auth/notebook"`.'
                    ) from exc

            assert self._creds is not None
            if force_refresh or not self._creds.valid or not self._creds.token:
                try:
                    self._creds.refresh(GoogleAuthRequest())
                except Exception as exc:
                    raise AuthError(
                        f"Failed to refresh OAuth access token: {exc}. "
                        "Re-run `zotero-nb-mcp --auth` or gcloud ADC login."
                    ) from exc
                if not self._uses_adc and isinstance(self._creds, Credentials):
                    _write_secure_token(
                        self._settings.token_path,
                        self._creds.to_json(),
                    )

            headers = {"Authorization": f"Bearer {self._creds.token}"}
            if self._quota_project:
                headers["x-goog-user-project"] = self._quota_project
            return headers
