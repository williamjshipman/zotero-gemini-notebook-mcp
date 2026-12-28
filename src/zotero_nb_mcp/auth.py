from __future__ import annotations

import hashlib
import logging
import os
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path

import requests
from google.auth import default as google_auth_default
from google.auth.credentials import Credentials as BaseCredentials
from google.auth.exceptions import TransportError as GoogleTransportError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from .config import ADC_SCOPES, SCOPES, Settings

logger = logging.getLogger(__name__)

_ADC_LOGIN_HINT = f'gcloud auth application-default login --scopes="{",".join(ADC_SCOPES)}"'
_AUTH_CMD_HINT = 'uv run --project "<PLUGIN_ROOT>" zotero-nb-mcp --auth'


class AuthError(RuntimeError):
    """Raised when OAuth credentials cannot be loaded or refreshed."""


def _sha256_file_bytes(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _resolve_adc_path() -> Path | None:
    """Resolve the active ADC JSON path matching google-auth precedence."""
    gac = (os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
    if gac:
        path = Path(gac)
        try:
            return path.resolve() if path.is_file() else None
        except OSError:
            return None

    cloudsdk_cfg = (os.environ.get("CLOUDSDK_CONFIG") or "").strip()
    if cloudsdk_cfg:
        cfg_adc = Path(cloudsdk_cfg) / "application_default_credentials.json"
        try:
            return cfg_adc.resolve() if cfg_adc.is_file() else None
        except OSError:
            return None

    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        default_adc = base / "gcloud" / "application_default_credentials.json"
    else:
        default_adc = Path.home() / ".config" / "gcloud" / "application_default_credentials.json"
    try:
        return default_adc.resolve() if default_adc.is_file() else None
    except OSError:
        return None


def _write_secure_token(token_path: Path, payload: str) -> str:
    parent_existed = token_path.parent.exists()
    token_path.parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed:
        try:
            os.chmod(token_path.parent, 0o700)
        except OSError:
            pass

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{token_path.name}.",
        suffix=".tmp",
        dir=token_path.parent,
    )
    tmp_path = Path(tmp_name)
    encoded = payload.encode("utf-8")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(encoded)
            fh.flush()
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        delays = (0.05, 0.15, 0.3)
        for attempt in range(len(delays) + 1):
            try:
                os.replace(tmp_path, token_path)
                break
            except PermissionError:
                if attempt >= len(delays):
                    raise
                time.sleep(delays[attempt])
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return hashlib.sha256(encoded).hexdigest()


def run_interactive_oauth(settings: Settings) -> Path:
    """One-time browser OAuth flow for personal Google accounts."""
    if not settings.client_secret_path or not settings.client_secret_path.is_file():
        raise AuthError(
            "Set ZOTERO_NB_CLIENT_SECRET to your downloaded OAuth Desktop "
            "client_secret.json path before running --auth."
        )
    try:
        flow = InstalledAppFlow.from_client_secrets_file(
            str(settings.client_secret_path),
            scopes=list(SCOPES),
        )
    except (ValueError, KeyError, OSError) as exc:
        raise AuthError(
            f"Invalid OAuth client secret file {settings.client_secret_path}: {exc}"
        ) from exc

    try:
        try:
            creds = flow.run_local_server(
                port=0,
                access_type="offline",
                prompt="consent",
                open_browser=True,
            )
        except webbrowser.Error:
            print(
                "No runnable browser detected; open the authorization URL below manually.",
                file=sys.stderr,
            )
            creds = flow.run_local_server(
                port=0,
                access_type="offline",
                prompt="consent",
                open_browser=False,
            )
    except AuthError:
        raise
    except KeyboardInterrupt:
        raise
    except Exception as exc:
        raise AuthError(f"OAuth sign-in failed: {exc}") from exc

    _write_secure_token(settings.token_path, creds.to_json())
    return settings.token_path


class TokenManager:
    """Thread-safe OAuth 2.0 token loader and refresher with external-change detection."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._lock = threading.Lock()
        self._creds: BaseCredentials | None = None
        self._uses_adc = False
        self._token_digest: str | None = None
        self._adc_path: Path | None = None
        self._adc_digest: str | None = None
        self._quota_project: str | None = settings.gcp_project_id

    def _load_locked(self) -> None:
        token_path = self._settings.token_path
        if token_path.is_file():
            raw = token_path.read_bytes()
            self._creds = Credentials.from_authorized_user_file(
                str(token_path),
                scopes=list(SCOPES),
            )
            self._uses_adc = False
            self._token_digest = hashlib.sha256(raw).hexdigest()
            self._adc_path = None
            self._adc_digest = None
            # Personal OAuth tokens only send x-goog-user-project when explicitly set
            # via ZOTERO_NB_GCP_PROJECT (never from ambient GOOGLE_CLOUD_PROJECT).
            self._quota_project = self._settings.gcp_project_id
            logger.info("Loaded OAuth user token from %s", token_path)
            return

        creds, detected_project = google_auth_default(scopes=list(SCOPES))
        self._creds = creds
        self._uses_adc = True
        self._token_digest = None
        self._adc_path = _resolve_adc_path()
        self._adc_digest = _sha256_file_bytes(self._adc_path) if self._adc_path else None
        self._quota_project = (
            self._settings.gcp_project_id
            or getattr(creds, "quota_project_id", None)
            or (os.environ.get("GOOGLE_CLOUD_PROJECT") or "").strip()
            or detected_project
        )
        if not self._quota_project:
            logger.warning(
                "Using ADC without ZOTERO_NB_GCP_PROJECT set; requests may fail "
                "without an x-goog-user-project quota header."
            )
        logger.info(
            "Loaded Application Default Credentials (quota project=%s)",
            self._quota_project,
        )

    def _refresh_with_retry_locked(self, *, deadline: float | None = None) -> None:
        assert self._creds is not None
        backoffs = (1.0, 2.0)
        for attempt in range(len(backoffs) + 1):
            req_timeout = 30.0
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AuthError("Tool deadline exceeded before OAuth token refresh completed.")
                req_timeout = min(30.0, remaining)
            try:
                base_req = GoogleAuthRequest()

                def _bounded_req(
                    *args: object,
                    _base: GoogleAuthRequest = base_req,
                    _t: float = req_timeout,
                    **kwargs: object,
                ) -> object:
                    kwargs.setdefault("timeout", _t)
                    return _base(*args, **kwargs)

                self._creds.refresh(_bounded_req)
                return
            except (GoogleTransportError, requests.RequestException, OSError) as exc:
                if attempt >= len(backoffs):
                    raise AuthError(
                        f"Transient network error refreshing OAuth access token: {exc}. "
                        "Check network connectivity and retry (your saved token may still be valid)."
                    ) from exc
                wait_s = backoffs[attempt]
                if deadline is not None and (time.monotonic() + wait_s) >= deadline:
                    raise AuthError(
                        f"Transient network error refreshing OAuth access token (deadline reached): {exc}."
                    ) from exc
                logger.warning(
                    "Transient refresh error (%s); retrying in %.1fs",
                    exc,
                    wait_s,
                )
                time.sleep(wait_s)

    def _maybe_reload_external_token_locked(self) -> bool:
        token_path = self._settings.token_path
        if not token_path.exists():
            # If the user deleted token.json while we were using it, drop cached creds.
            if self._creds is not None and not self._uses_adc:
                logger.info("Token file %s was removed; clearing cached credentials.", token_path)
                self._creds = None
                self._token_digest = None
                self._load_locked()
                return True
            if self._uses_adc:
                cur_adc_path = _resolve_adc_path()
                cur_adc_digest = _sha256_file_bytes(cur_adc_path) if cur_adc_path else None
                if cur_adc_path != self._adc_path or cur_adc_digest != self._adc_digest:
                    logger.info(
                        "Detected updated ADC credentials (%s); reloading.",
                        cur_adc_path,
                    )
                    self._creds = None
                    self._load_locked()
                    return True
            return False
        if not token_path.is_file():
            return False
        current_digest = _sha256_file_bytes(token_path)
        if current_digest is None:
            return False
        if self._creds is None or self._uses_adc or current_digest != self._token_digest:
            logger.info("Detected updated token file at %s; reloading.", token_path)
            self._load_locked()
            return True
        return False

    def _format_refresh_error(self, exc: Exception) -> AuthError:
        if getattr(exc, "retryable", False):
            return AuthError(
                f"Transient server error refreshing OAuth access token: {exc}. "
                "Retry shortly (your saved token may still be valid)."
            )
        return AuthError(
            f"Failed to refresh OAuth access token: {exc}. "
            f"Re-run `{_AUTH_CMD_HINT}` or `{_ADC_LOGIN_HINT}`."
        )

    def get_headers(
        self,
        *,
        force_refresh: bool = False,
        deadline: float | None = None,
    ) -> dict[str, str]:
        with self._lock:
            reloaded = False
            try:
                if self._creds is None:
                    self._load_locked()
                    reloaded = True
                else:
                    reloaded = self._maybe_reload_external_token_locked()
            except Exception as exc:
                raise AuthError(
                    "No valid Gemini Notebook credentials found. Run "
                    f"`{_AUTH_CMD_HINT}` (with ZOTERO_NB_CLIENT_SECRET) or "
                    f"`{_ADC_LOGIN_HINT}`."
                ) from exc

            assert self._creds is not None
            # If we just reloaded a newer token file, try it before forcing a refresh
            needs_refresh = (
                (force_refresh and not reloaded) or not self._creds.valid or not self._creds.token
            )
            if needs_refresh:
                try:
                    self._refresh_with_retry_locked(deadline=deadline)
                except AuthError:
                    raise
                except Exception as exc:
                    if self._uses_adc:
                        # Drop cached ADC so a subsequent gcloud re-login is picked up.
                        self._creds = None
                        raise self._format_refresh_error(exc) from exc
                    try:
                        did_reload = self._maybe_reload_external_token_locked()
                    except Exception as reload_exc:
                        raise AuthError(
                            f"Failed to reload updated token file after refresh error: {reload_exc}. "
                            f"Re-run `{_AUTH_CMD_HINT}`."
                        ) from reload_exc
                    if did_reload:
                        if not self._creds.valid or not self._creds.token:
                            try:
                                self._refresh_with_retry_locked(deadline=deadline)
                            except AuthError:
                                raise
                            except Exception as exc2:
                                raise self._format_refresh_error(exc2) from exc2
                    else:
                        raise self._format_refresh_error(exc) from exc

                if not self._uses_adc and isinstance(self._creds, Credentials):
                    token_path = self._settings.token_path
                    if not token_path.exists():
                        # Do not resurrect a deleted token file; leave creds only in memory
                        # until next reload.
                        logger.warning(
                            "Token file %s no longer exists after refresh; skipping write-back.",
                            token_path,
                        )
                    else:
                        disk_digest = _sha256_file_bytes(token_path)
                        if disk_digest is None:
                            logger.warning(
                                "Could not read %s to verify external changes; skipping write-back.",
                                token_path,
                            )
                        elif disk_digest != self._token_digest:
                            logger.info(
                                "Token file %s changed externally during refresh; keeping newer file.",
                                token_path,
                            )
                            try:
                                self._load_locked()
                            except Exception as reload_exc:
                                raise AuthError(
                                    f"Token file {token_path} changed externally but could not be reloaded: "
                                    f"{reload_exc}. Re-run `{_AUTH_CMD_HINT}`."
                                ) from reload_exc
                        else:
                            try:
                                self._token_digest = _write_secure_token(
                                    token_path,
                                    self._creds.to_json(),
                                )
                            except OSError as exc:
                                # Keep the freshly refreshed in-memory token working.
                                logger.warning(
                                    "Could not persist refreshed token to %s (%s); "
                                    "continuing with in-memory token.",
                                    token_path,
                                    exc,
                                )

            headers = {"Authorization": f"Bearer {self._creds.token}"}
            if self._quota_project:
                headers["x-goog-user-project"] = self._quota_project
            return headers
