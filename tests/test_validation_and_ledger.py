from __future__ import annotations

import csv
import io
from pathlib import Path

import pytest

from zotero_nb_mcp.ledger import (
    IngestionLedger,
    build_csv_manifest,
    build_notes_bundle,
)
from zotero_nb_mcp.validation import (
    ValidationError,
    citekey_matches_source_name,
    format_display_name,
    load_notes,
    resolve_local_file,
    sha256_file,
    verify_pdf_text_layer,
)

from conftest import make_blank_pdf, make_encrypted_pdf, make_text_pdf


def test_resolve_local_file_sandboxing(tmp_path: Path) -> None:
    allowed = tmp_path / "storage"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()

    good = make_text_pdf(allowed / "paper.pdf")
    outside_file = make_text_pdf(outside / "secret.pdf")
    empty_file = allowed / "empty.pdf"
    empty_file.write_bytes(b"")
    subdir = allowed / "subdir"
    subdir.mkdir()

    symlink_escape = allowed / "escape.pdf"
    symlink_escape.symlink_to(outside_file)

    resolved, size, mime = resolve_local_file(str(good), (allowed.resolve(),))
    assert resolved == good.resolve()
    assert size > 0
    assert mime == "application/pdf"

    with pytest.raises(ValidationError, match="absolute path"):
        resolve_local_file("relative/paper.pdf", (allowed.resolve(),))

    with pytest.raises(ValidationError, match="File not found"):
        resolve_local_file(str(allowed / "missing.pdf"), (allowed.resolve(),))

    with pytest.raises(ValidationError, match="regular file"):
        resolve_local_file(str(subdir), (allowed.resolve(),))

    with pytest.raises(ValidationError, match="empty"):
        resolve_local_file(str(empty_file), (allowed.resolve(),))

    with pytest.raises(ValidationError, match="outside ZOTERO_NB_ALLOWED_ROOTS"):
        resolve_local_file(str(outside_file), (allowed.resolve(),))

    with pytest.raises(ValidationError, match="outside ZOTERO_NB_ALLOWED_ROOTS"):
        resolve_local_file(str(symlink_escape), (allowed.resolve(),))

    with pytest.raises(ValidationError, match="exceeding"):
        resolve_local_file(str(good), (allowed.resolve(),), max_bytes=10)

    unknown = allowed / "blob.unknownext12345"
    unknown.write_bytes(b"data")
    with pytest.raises(ValidationError, match="MIME type"):
        resolve_local_file(str(unknown), (allowed.resolve(),))


def test_verify_pdf_text_layer(tmp_path: Path) -> None:
    text_pdf = make_text_pdf(tmp_path / "text.pdf")
    blank_pdf = make_blank_pdf(tmp_path / "blank.pdf")
    enc_pdf = make_encrypted_pdf(tmp_path / "enc.pdf")

    chars = verify_pdf_text_layer(text_pdf, sample_pages=5, min_chars=50)
    assert chars >= 50

    with pytest.raises(ValidationError, match="OCR text layer"):
        verify_pdf_text_layer(blank_pdf, sample_pages=5, min_chars=50)

    with pytest.raises(ValidationError, match="encrypted"):
        verify_pdf_text_layer(enc_pdf, sample_pages=5, min_chars=50)


@pytest.mark.parametrize(
    ("citekey", "source_name", "expected"),
    [
        ("smith2021", "smith2021 — Sampling Methods", True),
        ("smith2021", "smith2021.pdf", True),
        ("smith2021", "smith2021", True),
        ("smith2021", "smith2021: Notes", True),
        ("smith2021", "smith2021_v2.pdf", True),
        ("smith2021", "SMITH2021 - Uppercase", True),
        ("smith2021", "smith2021b — Follow-up Study", False),
        ("smith2021", "smith2021b.pdf", False),
        ("smith2021", "other_smith2021.pdf", False),
        ("", "smith2021.pdf", False),
    ],
)
def test_citekey_matches_source_name(citekey: str, source_name: str, expected: bool) -> None:
    assert citekey_matches_source_name(citekey, source_name) is expected


def test_format_display_name_and_load_notes(tmp_path: Path) -> None:
    p = tmp_path / "orig.PDF"
    assert format_display_name(p, citekey="smith2021", title="Sampling") == "smith2021 — Sampling"
    assert format_display_name(p, citekey="smith2021") == "smith2021.pdf"
    assert format_display_name(p, title="Only Title") == "Only Title"
    assert format_display_name(p) == "orig.PDF"
    assert format_display_name(p, citekey="k", title="t", override=" Custom  Title ") == "Custom Title"

    note_file = tmp_path / "note.md"
    note_file.write_text("  Highlighted passage  \n", encoding="utf-8")
    assert load_notes(None, str(note_file), (tmp_path.resolve(),)) == "Highlighted passage"
    assert load_notes("  Inline note  ", None, (tmp_path.resolve(),)) == "Inline note"
    assert load_notes(None, None, (tmp_path.resolve(),)) is None
    with pytest.raises(ValidationError, match="not both"):
        load_notes("inline", str(note_file), (tmp_path.resolve(),))


def test_ledger_dedup_csv_and_notes_bundle(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    ledger = IngestionLedger(db_path)
    pdf = make_text_pdf(tmp_path / "smith2021.pdf")
    digest = sha256_file(pdf)

    ledger.record(
        notebook_name="notebooks/nb1",
        sha256=digest,
        display_name="smith2021 — Sampling",
        source_name="notebooks/nb1/sources/s1",
        file_path=str(pdf),
        mime_type="application/pdf",
        size_bytes=pdf.stat().st_size,
        metadata={
            "citekey": "smith2021",
            "zotero_key": "AB12CD34",
            "title": "Sampling",
            "authors": ["Ada Lovelace", "Grace Hopper"],
            "year": 2021,
            "venue": "NeurIPS",
            "doi": "10.1000/sample",
            "url": "https://example.com/sample",
            "collections": ["ML"],
            "tags": ["sampling", "core"],
        },
        notes_markdown="Key theorem on page 4.",
    )

    dup_sha = ledger.find_duplicate("notebooks/nb1", digest, citekey="other2022")
    assert dup_sha is not None and dup_sha["reason"] == "sha256"

    dup_ck = ledger.find_duplicate("notebooks/nb1", "different-sha", citekey="SMITH2021")
    assert dup_ck is not None and dup_ck["reason"] == "citekey"

    # smith2021b must NOT collide with smith2021
    assert ledger.find_duplicate("notebooks/nb1", "different-sha", citekey="smith2021b") is None
    # Different notebook must NOT collide
    assert ledger.find_duplicate("notebooks/nb2", digest, citekey="smith2021") is None

    rows = ledger.get_all("notebooks/nb1")
    assert len(rows) == 1

    csv_text = build_csv_manifest(rows)
    parsed = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(parsed) == 1
    assert parsed[0]["citekey"] == "smith2021"
    assert parsed[0]["authors"] == "Ada Lovelace; Grace Hopper"
    assert parsed[0]["collections"] == "ML"
    assert parsed[0]["tags"] == "sampling; core"
    assert parsed[0]["source_name"] == "notebooks/nb1/sources/s1"

    bundle = build_notes_bundle(rows, heading="Batch Notes")
    assert bundle is not None
    assert "# Batch Notes" in bundle
    assert "## smith2021 — Sampling" in bundle
    assert "Ada Lovelace; Grace Hopper | 2021 | DOI: 10.1000/sample" in bundle
    assert "Key theorem on page 4." in bundle

    assert build_notes_bundle([{"citekey": "empty", "notes_markdown": "  "}], "H") is None
