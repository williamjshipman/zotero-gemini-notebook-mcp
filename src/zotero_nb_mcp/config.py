from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

from pydantic import (
    AliasChoices,
    Field,
    ModelWrapValidatorHandler,
    PrivateAttr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

API_BASE = "https://notebook.googleapis.com/v1"
UPLOAD_BASE = "https://notebook.googleapis.com/upload/v1"
SCOPES = ("https://www.googleapis.com/auth/notebook",)
ADC_SCOPES = (
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/notebook",
)

# Official REST UploadSource cap is 200 MiB (209,715,200 bytes)
MAX_FILE_BYTES = 200 * 1024 * 1024
# Official REST CreateSource inline textContent cap is 1,000,000 bytes (1 MB decimal)
MAX_INLINE_TEXT_BYTES = 1_000_000
MAX_NOTES_BYTES = 5 * 1024 * 1024
MAX_DISPLAY_NAME = 500
CHUNK_GRANULARITY = 256 * 1024
DEFAULT_CHUNK_SIZE = 8 * 1024 * 1024  # 8 MiB
USER_ENV_FILE = Path("~/.config/zotero-nb-mcp/.env")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ZOTERO_NB_",
        env_file=USER_ENV_FILE.expanduser(),
        env_file_encoding="utf-8-sig",
        env_ignore_empty=True,
        extra="ignore",
        validate_default=True,
        populate_by_name=True,
    )

    _raw_allowed_roots: tuple[Path, ...] = PrivateAttr(default=())

    allowed_roots: Annotated[tuple[Path, ...], NoDecode] = ()
    token_path: Path = Path("~/.config/zotero-nb-mcp/token.json")
    client_secret_path: Path | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "ZOTERO_NB_CLIENT_SECRET",
            "ZOTERO_NB_CLIENT_SECRET_PATH",
        ),
    )
    gcp_project_id: str | None = Field(
        default=None,
        validation_alias="ZOTERO_NB_GCP_PROJECT",
    )
    ledger_db_path: Path = Field(
        default=Path("~/.cache/zotero-nb-mcp/ledger.db"),
        validation_alias=AliasChoices(
            "ZOTERO_NB_LEDGER_DB",
            "ZOTERO_NB_LEDGER_DB_PATH",
        ),
    )
    max_writes_per_minute: int = Field(
        default=18,
        ge=1,
        le=20,
        validation_alias=AliasChoices(
            "ZOTERO_NB_MAX_WRITES_PER_MIN",
            "ZOTERO_NB_MAX_WRITES_PER_MINUTE",
        ),
    )
    pdf_check_pages: int = Field(default=5, ge=1, le=50)
    pdf_min_chars: int = Field(default=50, ge=1)
    chunk_size: int = Field(default=DEFAULT_CHUNK_SIZE, ge=CHUNK_GRANULARITY)
    upload_timeout_seconds: float = Field(
        default=270.0,
        ge=30.0,
        le=3600.0,
        validation_alias=AliasChoices(
            "ZOTERO_NB_UPLOAD_TIMEOUT_S",
            "ZOTERO_NB_UPLOAD_TIMEOUT_SECONDS",
        ),
    )

    @model_validator(mode="wrap")
    @classmethod
    def _capture_raw_roots(
        cls,
        data: object,
        handler: ModelWrapValidatorHandler[Settings],
    ) -> Settings:
        raw_entries: list[Path] = []
        if isinstance(data, dict) and "allowed_roots" in data:
            val = data["allowed_roots"]
            if isinstance(val, str):
                items = [e.strip() for e in val.split(os.pathsep) if e.strip()]
            elif isinstance(val, (list, tuple)):
                items = [str(e).strip() for e in val if str(e).strip()]
            else:
                items = []
            for item in items:
                try:
                    raw_entries.append(Path(os.path.normpath(str(Path(item).expanduser()))))
                except (OSError, RuntimeError) as exc:
                    raise ValueError(
                        f"Invalid path in ZOTERO_NB_ALLOWED_ROOTS ({item!r}): {exc}"
                    ) from exc
        instance: Settings = handler(data)
        instance._raw_allowed_roots = tuple(dict.fromkeys(raw_entries))
        return instance

    @field_validator("client_secret_path", "gcp_project_id", mode="before")
    @classmethod
    def empty_str_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("allowed_roots", mode="before")
    @classmethod
    def parse_roots(cls, value: object) -> object:
        def _resolve_one(entry: str) -> Path:
            try:
                return Path(entry).expanduser().resolve()
            except (OSError, RuntimeError) as exc:
                raise ValueError(
                    f"Invalid path in ZOTERO_NB_ALLOWED_ROOTS ({entry!r}): {exc}"
                ) from exc

        if isinstance(value, str):
            return tuple(
                _resolve_one(entry.strip()) for entry in value.split(os.pathsep) if entry.strip()
            )
        if isinstance(value, (list, tuple)):
            return tuple(_resolve_one(str(entry).strip()) for entry in value if str(entry).strip())
        return value

    @field_validator("token_path", "ledger_db_path", "client_secret_path", mode="after")
    @classmethod
    def expand_path(cls, value: Path | None) -> Path | None:
        if value is None:
            return None
        try:
            return value.expanduser().resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"Invalid path ({value!r}): {exc}") from exc

    @field_validator("chunk_size", mode="after")
    @classmethod
    def check_chunk_granularity(cls, value: int) -> int:
        if value % CHUNK_GRANULARITY != 0:
            raise ValueError(
                f"chunk_size must be a multiple of {CHUNK_GRANULARITY} bytes (256 KiB)."
            )
        return value

    def lexical_allowed_roots(self) -> tuple[Path, ...]:
        """Return both as-configured absolute roots and resolved roots for lexical pre-checks."""
        combined = [*self._raw_allowed_roots, *self.allowed_roots]
        return tuple(dict.fromkeys(combined))

    def sensitive_paths(self) -> tuple[Path, ...]:
        """Return resolved paths of credential/config/state files that must never be uploaded."""
        candidates: list[Path] = [
            self.token_path,
            self.ledger_db_path,
            Path(f"{self.ledger_db_path}-wal"),
            Path(f"{self.ledger_db_path}-shm"),
            USER_ENV_FILE.expanduser(),
            Path("~/.config/gcloud/application_default_credentials.json").expanduser(),
        ]
        if self.client_secret_path is not None:
            candidates.append(self.client_secret_path)
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidates.append(Path(appdata) / "gcloud" / "application_default_credentials.json")
        gac = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        if gac and gac.strip():
            candidates.append(Path(gac.strip()).expanduser())

        resolved: list[Path] = []
        seen: set[Path] = set()
        for path in candidates:
            try:
                norm = path.resolve(strict=False)
            except (OSError, RuntimeError):
                continue
            if norm not in seen:
                seen.add(norm)
                resolved.append(norm)
        return tuple(resolved)
