from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from zotero_nb_mcp.config import CHUNK_GRANULARITY, Settings
from zotero_nb_mcp.models import (
    BatchIngestionResult,
    BatchItemOutcome,
    Citekey,
    CompanionSourcesResult,
    DisplayName,
    InlineMarkdownSource,
    LocalMarkdownSource,
    ManifestPublishResult,
    NotebookListResult,
    NotebookName,
    NotebookSummary,
    SimpleSourceCreatedResult,
    SingleDocumentResult,
    SourceListResult,
    SourceName,
    SourcePayload,
    SourceStatusResult,
    SourceSummary,
    UrlSource,
    ZoteroBatchItem,
    ZoteroKey,
    ZoteroMetadata,
)


def test_resource_name_validators() -> None:
    nb_adapter = TypeAdapter(NotebookName)
    assert nb_adapter.validate_python("  notebooks/abc_123-XYZ  ") == "notebooks/abc_123-XYZ"
    for bad in ["notebook/abc", "notebooks/", "notebooks/a/b", "notebooks/bad space"]:
        with pytest.raises(PydanticValidationError):
            nb_adapter.validate_python(bad)

    src_adapter = TypeAdapter(SourceName)
    assert (
        src_adapter.validate_python("notebooks/nb-1/sources/src_2")
        == "notebooks/nb-1/sources/src_2"
    )
    for bad in ["notebooks/nb-1", "notebooks/nb-1/sources/", "notebooks/a/sources/b/c"]:
        with pytest.raises(PydanticValidationError):
            src_adapter.validate_python(bad)

    zk_adapter = TypeAdapter(ZoteroKey)
    assert zk_adapter.validate_python("  ab12cd34 ") == "AB12CD34"
    for bad in ["SHORT", "TOOLONG12", "ABCD-123"]:
        with pytest.raises(PydanticValidationError):
            zk_adapter.validate_python(bad)

    ck_adapter = TypeAdapter(Citekey)
    assert ck_adapter.validate_python("  smith2021sampling ") == "smith2021sampling"
    with pytest.raises(PydanticValidationError):
        ck_adapter.validate_python("smith 2021")

    dn_adapter = TypeAdapter(DisplayName)
    assert dn_adapter.validate_python(" Paper Title ") == "Paper Title"
    with pytest.raises(PydanticValidationError):
        dn_adapter.validate_python("x" * 501)


@pytest.mark.parametrize(
    ("model_cls", "kwargs"),
    [
        (ZoteroMetadata, {}),
        (ZoteroBatchItem, {"file_path": "/tmp/a.pdf"}),
        (UrlSource, {"kind": "url", "url": "https://example.com/paper"}),
        (InlineMarkdownSource, {"kind": "inline_markdown", "content": "# Notes"}),
        (LocalMarkdownSource, {"kind": "local_markdown", "path": "/tmp/notes.md"}),
        (NotebookSummary, {"name": "notebooks/1"}),
        (NotebookListResult, {"count": 0, "notebooks": []}),
        (SourceSummary, {"name": "notebooks/1/sources/2"}),
        (SourceListResult, {"notebook_name": "notebooks/1", "count": 0, "sources": []}),
        (SourceStatusResult, {"name": "notebooks/1/sources/2"}),
        (SingleDocumentResult, {"status": "uploaded", "sha256": "abc"}),
        (BatchItemOutcome, {"file_path": "/tmp/a.pdf", "status": "failed"}),
        (CompanionSourcesResult, {}),
        (
            BatchIngestionResult,
            {
                "notebook_name": "notebooks/1",
                "batch_label": "b1",
                "uploaded": 0,
                "skipped": 0,
                "failed": 0,
                "companion_sources": {},
                "items": [],
            },
        ),
        (
            ManifestPublishResult,
            {
                "notebook_name": "notebooks/1",
                "entry_count": 1,
                "manifest_source_name": "notebooks/1/sources/2",
            },
        ),
        (SimpleSourceCreatedResult, {"source_name": "notebooks/1/sources/2"}),
    ],
)
def test_extra_fields_forbidden(model_cls: type, kwargs: dict) -> None:
    with pytest.raises(PydanticValidationError):
        model_cls.model_validate({**kwargs, "unexpected_field": "nope"})


@pytest.mark.parametrize(
    ("raw_doi", "expected"),
    [
        ("https://doi.org/10.1000/xyz123", "10.1000/xyz123"),
        ("https://www.doi.org/10.1000/xyz123", "10.1000/xyz123"),
        ("doi.org/10.1000/xyz123", "10.1000/xyz123"),
        ("http://dx.doi.org/10.1038/s41586-020-2649-2", "10.1038/s41586-020-2649-2"),
        ("DOI: 10.1145/1234567.1234568", "10.1145/1234567.1234568"),
        ("DOI 10.1145/1234567.1234568", "10.1145/1234567.1234568"),
        ("   ", None),
        ("doi:   ", None),
    ],
)
def test_doi_normalization(raw_doi: str, expected: str | None) -> None:
    meta = ZoteroMetadata(doi=raw_doi)
    assert meta.doi == expected


def test_invalid_doi_rejected() -> None:
    with pytest.raises(PydanticValidationError):
        ZoteroMetadata(doi="not-a-doi")


def test_blank_optional_metadata_fields_become_none() -> None:
    meta = ZoteroMetadata(
        citekey="   ",
        zotero_key="",
        title="  ",
        year="",
        venue="",
        url="  ",
        display_name_override="",
    )
    assert meta.citekey is None
    assert meta.zotero_key is None
    assert meta.title is None
    assert meta.year is None
    assert meta.venue is None
    assert meta.url is None
    assert meta.display_name_override is None


def test_source_payload_discriminated_union() -> None:
    adapter = TypeAdapter(SourcePayload)

    url_src = adapter.validate_python({"kind": "url", "url": "https://arxiv.org/abs/1234.5678"})
    assert isinstance(url_src, UrlSource)

    inline_src = adapter.validate_python({"kind": "inline_markdown", "content": "# Heading"})
    assert isinstance(inline_src, InlineMarkdownSource)

    local_src = adapter.validate_python({"kind": "local_markdown", "path": "/tmp/n.md"})
    assert isinstance(local_src, LocalMarkdownSource)

    with pytest.raises(PydanticValidationError):
        adapter.validate_python({"kind": "ftp", "url": "https://example.com"})


def test_batch_item_notes_mutual_exclusion() -> None:
    with pytest.raises(PydanticValidationError, match="not both"):
        ZoteroBatchItem(
            file_path="/tmp/paper.pdf",
            notes_markdown="Some note",
            notes_path="/tmp/note.md",
        )

    item = ZoteroBatchItem(
        file_path="/tmp/paper.pdf",
        notes_markdown="   ",
        notes_path="/tmp/note.md",
    )
    assert item.notes_markdown is None
    assert item.notes_path == "/tmp/note.md"

    item2 = ZoteroBatchItem(
        file_path="/tmp/paper.pdf",
        notes_markdown="Note text",
        notes_path="  ",
    )
    assert item2.notes_markdown == "Note text"
    assert item2.notes_path is None


def test_settings_env_aliases_and_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for var in [
        "ZOTERO_NB_ALLOWED_ROOTS",
        "ZOTERO_NB_TOKEN_PATH",
        "ZOTERO_NB_CLIENT_SECRET",
        "ZOTERO_NB_CLIENT_SECRET_PATH",
        "ZOTERO_NB_GCP_PROJECT",
        "GOOGLE_CLOUD_PROJECT",
        "ZOTERO_NB_LEDGER_DB",
        "ZOTERO_NB_LEDGER_DB_PATH",
        "ZOTERO_NB_MAX_WRITES_PER_MIN",
        "ZOTERO_NB_MAX_WRITES_PER_MINUTE",
        "ZOTERO_NB_CHUNK_SIZE",
    ]:
        monkeypatch.delenv(var, raising=False)

    # Defaults must expand '~' via validate_default=True
    defaults = Settings(_env_file=None)
    home = Path.home().resolve()
    assert defaults.token_path == home / ".config" / "zotero-nb-mcp" / "token.json"
    assert defaults.ledger_db_path == home / ".cache" / "zotero-nb-mcp" / "ledger.db"
    assert "~" not in defaults.token_path.parts
    assert "~" not in defaults.ledger_db_path.parts

    root1 = tmp_path / "r1"
    root2 = tmp_path / "r2"
    secret = tmp_path / "client_secret.json"
    ledger = tmp_path / "ledger.db"

    # Primary aliases
    monkeypatch.setenv("ZOTERO_NB_ALLOWED_ROOTS", f"{root1}{os.pathsep}{root2}")
    monkeypatch.setenv("ZOTERO_NB_CLIENT_SECRET", str(secret))
    monkeypatch.setenv("ZOTERO_NB_GCP_PROJECT", "proj-primary")
    monkeypatch.setenv("ZOTERO_NB_LEDGER_DB", str(ledger))
    monkeypatch.setenv("ZOTERO_NB_MAX_WRITES_PER_MIN", "12")
    s1 = Settings(_env_file=None)
    assert s1.allowed_roots == (root1.resolve(), root2.resolve())
    assert s1.client_secret_path == secret.resolve()
    assert s1.gcp_project_id == "proj-primary"
    assert s1.ledger_db_path == ledger.resolve()
    assert s1.max_writes_per_minute == 12

    # Ambient GOOGLE_CLOUD_PROJECT must NOT override or populate gcp_project_id
    monkeypatch.delenv("ZOTERO_NB_CLIENT_SECRET")
    monkeypatch.delenv("ZOTERO_NB_GCP_PROJECT")
    monkeypatch.delenv("ZOTERO_NB_LEDGER_DB")
    monkeypatch.delenv("ZOTERO_NB_MAX_WRITES_PER_MIN")
    monkeypatch.setenv("ZOTERO_NB_CLIENT_SECRET_PATH", str(secret))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "proj-fallback")
    monkeypatch.setenv("ZOTERO_NB_LEDGER_DB_PATH", str(ledger))
    monkeypatch.setenv("ZOTERO_NB_MAX_WRITES_PER_MINUTE", "9")
    s2 = Settings(_env_file=None)
    assert s2.client_secret_path == secret.resolve()
    assert s2.gcp_project_id is None
    assert s2.ledger_db_path == ledger.resolve()
    assert s2.max_writes_per_minute == 9

    # List input drops empty entries instead of resolving "" to CWD
    s3 = Settings(_env_file=None, allowed_roots=["", "   ", str(root1)])
    assert s3.allowed_roots == (root1.resolve(),)

    # Unknown ~user raises ValidationError cleanly (not raw RuntimeError)
    # On Windows, expanduser() guesses a sibling of the profile folder for any ~user when
    # USERNAME matches that folder's name, and raises only when they differ.
    monkeypatch.setenv("USERNAME", "not-the-profile-folder")
    with pytest.raises(PydanticValidationError):
        Settings(_env_file=None, allowed_roots=["~nonexistent_user_xyz_99999/Zotero"])

    # Chunk size must be a multiple of 256 KiB
    monkeypatch.setenv("ZOTERO_NB_CHUNK_SIZE", str(CHUNK_GRANULARITY * 2))
    assert Settings(_env_file=None).chunk_size == CHUNK_GRANULARITY * 2

    monkeypatch.setenv("ZOTERO_NB_CHUNK_SIZE", str(CHUNK_GRANULARITY + 1))
    with pytest.raises(PydanticValidationError, match="multiple of"):
        Settings(_env_file=None)


def test_upload_timeout_and_bom_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("ZOTERO_NB_UPLOAD_TIMEOUT_S", raising=False)
    monkeypatch.delenv("ZOTERO_NB_UPLOAD_TIMEOUT_SECONDS", raising=False)
    assert Settings(_env_file=None).upload_timeout_seconds == 270.0

    monkeypatch.setenv("ZOTERO_NB_UPLOAD_TIMEOUT_S", "600")
    assert Settings(_env_file=None).upload_timeout_seconds == 600.0

    monkeypatch.setenv("ZOTERO_NB_UPLOAD_TIMEOUT_S", "5")
    with pytest.raises(PydanticValidationError):
        Settings(_env_file=None)

    monkeypatch.delenv("ZOTERO_NB_UPLOAD_TIMEOUT_S", raising=False)
    bom_env = tmp_path / "bom.env"
    bom_env.write_bytes("\ufeffZOTERO_NB_GCP_PROJECT=from-bom-proj\n".encode("utf-8"))
    assert Settings(_env_file=bom_env).gcp_project_id == "from-bom-proj"
