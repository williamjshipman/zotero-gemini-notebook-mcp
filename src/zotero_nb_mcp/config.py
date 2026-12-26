from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

API_BASE = "https://notebook.googleapis.com/v1"
UPLOAD_BASE = "https://notebook.googleapis.com/upload/v1"
SCOPES = ("https://www.googleapis.com/auth/notebook",)

# Official REST UploadSource cap is 200 MiB (209,715,200 bytes)
MAX_FILE_BYTES = 200 * 1024 * 1024
MAX_NOTES_BYTES = 5 * 1024 * 1024
MAX_DISPLAY_NAME = 500
CHUNK_GRANULARITY = 256 * 1024
DEFAULT_CHUNK_SIZE = 8 * 1024 * 1024  # 8 MiB
USER_ENV_FILE = Path("~/.config/zotero-nb-mcp/.env")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ZOTERO_NB_",
        env_file=(USER_ENV_FILE.expanduser(), ".env"),
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        validate_default=True,
        populate_by_name=True,
    )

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
        validation_alias=AliasChoices(
            "ZOTERO_NB_GCP_PROJECT",
            "GOOGLE_CLOUD_PROJECT",
        ),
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

    @field_validator("client_secret_path", "gcp_project_id", mode="before")
    @classmethod
    def empty_str_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("allowed_roots", mode="before")
    @classmethod
    def parse_roots(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(
                Path(entry.strip()).expanduser().resolve()
                for entry in value.split(os.pathsep)
                if entry.strip()
            )
        if isinstance(value, (list, tuple)):
            return tuple(Path(str(entry)).expanduser().resolve() for entry in value)
        return value

    @field_validator("token_path", "ledger_db_path", "client_secret_path", mode="after")
    @classmethod
    def expand_path(cls, value: Path | None) -> Path | None:
        return value.expanduser().resolve() if value is not None else None

    @field_validator("chunk_size", mode="after")
    @classmethod
    def check_chunk_granularity(cls, value: int) -> int:
        if value % CHUNK_GRANULARITY != 0:
            raise ValueError(
                f"chunk_size must be a multiple of {CHUNK_GRANULARITY} bytes (256 KiB)."
            )
        return value
