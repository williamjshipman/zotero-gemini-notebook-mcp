from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

NotebookName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        pattern=r"^notebooks/[A-Za-z0-9_-]+$",
    ),
]

SourceName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        pattern=r"^notebooks/[A-Za-z0-9_-]+/sources/[A-Za-z0-9_-]+$",
    ),
]

ZoteroKey = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        to_upper=True,
        pattern=r"^[A-Za-z0-9]{8}$",
    ),
]

Citekey = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=120,
        pattern=r"^\S+$",
    ),
]

DisplayName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=500,
    ),
]

NonEmptyStr = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
    ),
]

SourceState = Literal["PROCESSING", "ACTIVE", "FAILED", "DELETING"] | str


class ZoteroMetadata(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    citekey: Citekey | None = Field(
        default=None,
        description="Zotero / Better BibTeX citekey (e.g., 'smith2021sampling').",
    )
    zotero_key: ZoteroKey | None = Field(
        default=None,
        description="8-character Zotero item key.",
    )
    title: DisplayName | None = Field(
        default=None,
        description="Paper or document title.",
    )
    authors: list[NonEmptyStr] = Field(
        default_factory=list,
        description="Author names.",
    )
    year: int | None = Field(
        default=None,
        ge=1400,
        le=2100,
        description="Publication year (4-digit integer).",
    )
    venue: str | None = Field(
        default=None,
        description="Journal, conference, or publisher.",
    )
    doi: str | None = Field(
        default=None,
        pattern=r"^10\.\d{4,9}/\S+$",
        description="DOI string (URL and 'doi:' prefixes are stripped automatically).",
    )
    url: AnyHttpUrl | None = Field(
        default=None,
        description="Canonical landing or open-access URL.",
    )
    collections: list[NonEmptyStr] = Field(
        default_factory=list,
        description="Zotero collection names.",
    )
    tags: list[NonEmptyStr] = Field(
        default_factory=list,
        description="Zotero tags.",
    )
    display_name_override: DisplayName | None = Field(
        default=None,
        description="Explicit Gemini Notebook source title (max 500 chars).",
    )

    @field_validator(
        "citekey",
        "zotero_key",
        "title",
        "year",
        "venue",
        "url",
        "display_name_override",
        mode="before",
    )
    @classmethod
    def blank_str_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("doi", mode="before")
    @classmethod
    def normalize_doi(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        cleaned = re.sub(
            r"^(?:(?:https?://)?(?:(?:dx|www)\.)?doi\.org/|doi\s*[:\s]+)",
            "",
            value.strip(),
            flags=re.IGNORECASE,
        )
        return cleaned or None


class ZoteroBatchItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_path: NonEmptyStr = Field(
        description="Absolute local path to the PDF or supported document."
    )
    metadata: ZoteroMetadata = Field(default_factory=ZoteroMetadata)
    notes_markdown: str | None = Field(
        default=None,
        description="Optional Zotero highlights/annotations in Markdown.",
    )
    notes_path: str | None = Field(
        default=None,
        description="Optional absolute path to a local UTF-8 Markdown notes file.",
    )
    allow_scanned: bool = Field(
        default=False,
        description="Set true only to force-upload a scanned PDF without an OCR layer.",
    )

    @model_validator(mode="after")
    def check_notes_exclusive(self) -> ZoteroBatchItem:
        if self.notes_markdown is not None and not self.notes_markdown.strip():
            self.notes_markdown = None
        if self.notes_path is not None and not self.notes_path.strip():
            self.notes_path = None
        if self.notes_markdown and self.notes_path:
            raise ValueError("Pass either notes_markdown or notes_path, not both.")
        return self


class UrlSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["url"]
    url: AnyHttpUrl


class InlineMarkdownSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["inline_markdown"]
    content: NonEmptyStr


class LocalMarkdownSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["local_markdown"]
    path: NonEmptyStr


SourcePayload = Annotated[
    UrlSource | InlineMarkdownSource | LocalMarkdownSource,
    Field(discriminator="kind"),
]


class _GoogleResource(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="ignore",
    )


class NotebookResource(_GoogleResource):
    name: str
    display_name: str | None = None
    create_time: str | None = None
    update_time: str | None = None


class NotebookListResponse(_GoogleResource):
    notebooks: list[NotebookResource] = Field(default_factory=list)
    next_page_token: str | None = None


class SourceResource(_GoogleResource):
    name: str
    display_name: str | None = None
    mime_type: str | None = None
    state: SourceState = "PROCESSING"
    create_time: str | None = None
    error: dict[str, Any] | None = None


class SourceListResponse(_GoogleResource):
    sources: list[SourceResource] = Field(default_factory=list)
    next_page_token: str | None = None


class NotebookSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    display_name: str | None = None


class NotebookListResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: int
    notebooks: list[NotebookSummary]


class SourceSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    display_name: str | None = None
    state: SourceState = "PROCESSING"
    mime_type: str | None = None
    create_time: str | None = None


class SourceListResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notebook_name: str
    count: int
    sources: list[SourceSummary]


class SourceStatusResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    display_name: str | None = None
    state: SourceState = "PROCESSING"
    mime_type: str | None = None
    error: dict[str, Any] | None = None


class SingleDocumentResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["uploaded", "skipped_duplicate"]
    display_name: str | None = None
    source_name: str | None = None
    state: SourceState | None = None
    match_type: str | None = None
    mime_type: str | None = None
    size_bytes: int | None = None
    sha256: str
    notes_captured: bool = False
    notes_source_name: str | None = None
    notes_error: str | None = None
    status_error: str | None = None
    ledger_error: str | None = None
    error: dict[str, Any] | None = None


class _ItemOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["uploaded", "skipped_duplicate", "failed"]
    display_name: str | None = None
    source_name: str | None = None
    state: SourceState | None = None
    match_type: str | None = None
    mime_type: str | None = None
    size_bytes: int | None = None
    sha256: str | None = None
    notes_captured: bool = False
    error: str | None = None


class BatchItemOutcome(_ItemOutcome):
    file_path: str


class LinkedPage(BaseModel):
    """A web page that a paper's notes link to. "found" means that it was not added."""

    model_config = ConfigDict(extra="forbid")

    url: str
    status: Literal["found", "added", "already_present", "failed"] = "found"
    source_name: str | None = None
    state: SourceState | None = None
    error: str | None = None


class ZoteroItemOutcome(_ItemOutcome):
    item_key: str
    file_path: str | None = None
    imported_notes_skipped: int = 0
    linked_pages: list[LinkedPage] = Field(default_factory=list)


class CompanionSourcesResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notes_source_name: str | None = None
    notes_error: str | None = None
    manifest_source_name: str | None = None
    manifest_error: str | None = None


class _IngestionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notebook_name: str
    batch_label: str
    uploaded: int
    skipped: int
    failed: int
    companion_sources: CompanionSourcesResult


class BatchIngestionResult(_IngestionResult):
    items: list[BatchItemOutcome]


class ZoteroItemsResult(_IngestionResult):
    items: list[ZoteroItemOutcome]


class ManifestPublishResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notebook_name: str
    entry_count: int
    manifest_source_name: str
    notes_source_name: str | None = None
    notes_error: str | None = None


class SimpleSourceCreatedResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_name: str
    display_name: str | None = None
    state: SourceState = "PROCESSING"
