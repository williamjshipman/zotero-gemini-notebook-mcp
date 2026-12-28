from __future__ import annotations

import csv
import io
from pathlib import Path

import pytest
from conftest import make_blank_pdf, make_encrypted_pdf, make_text_pdf
from pypdf import PdfWriter

from zotero_nb_mcp.ledger import (
    IngestionLedger,
    build_csv_manifest,
    build_notes_bundle,
)
from zotero_nb_mcp.validation import (
    ValidationError,
    check_inline_notes_size,
    citekey_matches_source_name,
    format_display_name,
    load_notes,
    resolve_local_file,
    resolve_notes_file,
    sha256_file,
    verify_pdf_text_layer,
)


def test_resolve_local_file_sandboxing_and_fail_closed(tmp_path: Path) -> None:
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

    # Empty allowed_roots MUST fail closed
    with pytest.raises(ValidationError, match="not configured"):
        resolve_local_file(str(good), ())

    # UNC paths rejected before any filesystem resolution
    with pytest.raises(ValidationError, match="outside ZOTERO_NB_ALLOWED_ROOTS"):
        resolve_local_file(r"\\attacker.example\share\a.pdf", (allowed.resolve(),))

    # Sensitive credential files denied even inside allowed_roots
    tok = allowed / "token.json"
    tok.write_text('{"refresh_token": "x"}', encoding="utf-8")
    with pytest.raises(ValidationError, match="credential"):
        resolve_local_file(str(tok), (allowed.resolve(),))

    custom_secret = allowed / "my_creds.pdf"
    custom_secret.write_bytes(b"%PDF-1.4")
    with pytest.raises(ValidationError, match="credential"):
        resolve_local_file(
            str(custom_secret),
            (allowed.resolve(),),
            denied_paths=(custom_secret.resolve(),),
        )

    # .json extension not in MIME_OVERRIDES is rejected
    data_json = allowed / "data.json"
    data_json.write_text("{}", encoding="utf-8")
    with pytest.raises(ValidationError, match="Unsupported file extension"):
        resolve_local_file(str(data_json), (allowed.resolve(),))

    # Symlinked allowed root must still accept files accessed through the symlink path
    real_root = tmp_path / "real_storage"
    real_root.mkdir()
    real_pdf = make_text_pdf(real_root / "via_link.pdf")
    link_root = tmp_path / "link_storage"
    link_root.symlink_to(real_root, target_is_directory=True)
    res_link, _, _ = resolve_local_file(
        str(link_root / "via_link.pdf"),
        (real_root.resolve(),),
        lexical_roots=(link_root, real_root.resolve()),
    )
    assert res_link == real_pdf.resolve()

    # Extended-length Windows drive prefix (\\?\C:\...) should not be misclassified as UNC
    if str(good).startswith(("C:", "D:", "c:", "d:")) or (
        len(str(good)) >= 3 and str(good)[1:3] == ":\\"
    ):
        res_ext, _, _ = resolve_local_file(
            f"\\\\?\\{good}",
            (allowed.resolve(),),
        )
        assert res_ext == good.resolve()

    # Unknown ~user paths should raise ValidationError cleanly
    with pytest.raises(ValidationError):
        resolve_local_file("~nonexistent_user_xyz_12345/paper.pdf", (allowed.resolve(),))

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
    with pytest.raises(ValidationError, match="Unsupported file extension"):
        resolve_local_file(str(unknown), (allowed.resolve(),))


def test_resolve_notes_file_and_inline_size(tmp_path: Path) -> None:
    allowed = tmp_path / "storage"
    allowed.mkdir()
    root = (allowed.resolve(),)

    org_file = allowed / "notes.org"
    org_file.write_text("* Heading\nBody", encoding="utf-8")
    resolved, _ = resolve_notes_file(str(org_file), root)
    assert resolved == org_file.resolve()

    pdf_file = make_text_pdf(allowed / "paper.pdf")
    with pytest.raises(ValidationError, match="Unsupported notes file extension"):
        resolve_notes_file(str(pdf_file), root)

    bin_txt = allowed / "binary.txt"
    bin_txt.write_bytes(b"hello\x00world")
    with pytest.raises(ValidationError, match="binary"):
        resolve_notes_file(str(bin_txt), root)

    with pytest.raises(ValidationError, match="exceeding"):
        check_inline_notes_size("x" * 20, max_bytes=10)


def test_verify_pdf_text_layer_and_owner_password(tmp_path: Path) -> None:
    text_pdf = make_text_pdf(tmp_path / "text.pdf")
    blank_pdf = make_blank_pdf(tmp_path / "blank.pdf")
    enc_pdf = make_encrypted_pdf(tmp_path / "enc.pdf")

    chars = verify_pdf_text_layer(text_pdf, sample_pages=5, min_chars=50)
    assert chars >= 50

    with pytest.raises(ValidationError, match="OCR text layer"):
        verify_pdf_text_layer(blank_pdf, sample_pages=5, min_chars=50)

    with pytest.raises(ValidationError, match="encrypted"):
        verify_pdf_text_layer(enc_pdf, sample_pages=5, min_chars=50)

    # Owner-password-only PDF (empty user password) should NOT be rejected as encrypted
    owner_only = tmp_path / "owner_only.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.encrypt("", "owner-secret")
    with owner_only.open("wb") as fh:
        writer.write(fh)
    # Reaches OCR check (blank page) instead of rejecting as encrypted
    with pytest.raises(ValidationError, match="OCR text layer"):
        verify_pdf_text_layer(owner_only, sample_pages=5, min_chars=50)


@pytest.mark.parametrize(
    ("citekey", "source_name", "expected"),
    [
        ("smith2021", "smith2021 — Sampling Methods", True),
        ("smith2021", "smith2021.pdf", True),
        ("smith2021", "smith2021", True),
        ("smith2021", "smith2021: Notes", True),
        ("smith", "smith:2021 — Other", False),
        ("smith2021", "SMITH2021 - Uppercase", True),
        ("smith2021", "smith2021-2 — Part Two", False),
        ("smith2021", "smith2021-erratum.pdf", False),
        ("smith2021", "smith2021_appendix.pdf", False),
        ("smith2021", "smith2021_v2.pdf", False),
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
    assert format_display_name(p, zotero_key="ab12cd34", title="Sampling") == "AB12CD34 — Sampling"
    assert format_display_name(p, citekey="smith2021") == "smith2021.pdf"
    assert format_display_name(p, title="Only Title") == "Only Title"
    assert format_display_name(p) == "orig.PDF"
    assert (
        format_display_name(p, citekey="k", title="t", override=" Custom  Title ") == "Custom Title"
    )

    note_file = tmp_path / "note.md"
    note_file.write_text("  Highlighted passage  \n", encoding="utf-8")
    assert load_notes(None, str(note_file), (tmp_path.resolve(),)) == "Highlighted passage"
    assert load_notes("  Inline note  ", None, (tmp_path.resolve(),)) == "Inline note"
    assert load_notes(None, None, (tmp_path.resolve(),)) is None
    with pytest.raises(ValidationError, match="not both"):
        load_notes("inline", str(note_file), (tmp_path.resolve(),))


def test_ledger_dedup_supersedes_stale_citekey_and_exports(tmp_path: Path) -> None:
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

    # Recording a new SHA for the same citekey with supersede_citekey=True merges metadata & notes
    ledger.record(
        notebook_name="notebooks/nb1",
        sha256="new-sha-2",
        display_name="smith2021 — Sampling (OCR)",
        source_name="notebooks/nb1/sources/s2",
        file_path=str(pdf),
        mime_type="application/pdf",
        size_bytes=pdf.stat().st_size,
        metadata={
            "citekey": "SMITH2021",
            "title": "Sampling (OCR)",
            "authors": [],
            "year": None,
        },
        notes_markdown=None,
        supersede_citekey=True,
    )
    rows = ledger.get_all("notebooks/nb1")
    assert len(rows) == 1
    assert rows[0]["source_name"] == "notebooks/nb1/sources/s2"
    # Existing DOI, authors, year, and notes MUST be preserved by merge
    assert rows[0]["doi"] == "10.1000/sample"
    assert rows[0]["year"] == "2021"
    assert rows[0]["notes_markdown"] == "Key theorem on page 4."

    csv_text = build_csv_manifest(rows)
    parsed = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(parsed) == 1
    assert parsed[0]["citekey"] == "SMITH2021"
    assert parsed[0]["source_name"] == "notebooks/nb1/sources/s2"
    assert parsed[0]["authors"] == "Ada Lovelace; Grace Hopper"

    bundle = build_notes_bundle(rows, heading="Batch Notes")
    assert bundle is not None
    assert "Key theorem on page 4." in bundle
    assert build_notes_bundle([{"citekey": "empty", "notes_markdown": "  "}], "H") is None

    # D3 regression: same-SHA row without DOI/notes supersedes older citekey row WITHOUT losing older data
    ledger.record(
        notebook_name="notebooks/nb2",
        sha256="sha-v1",
        display_name="ck — v1",
        source_name="notebooks/nb2/sources/old",
        file_path=str(pdf),
        mime_type="application/pdf",
        size_bytes=10,
        metadata={"citekey": "ck1", "doi": "10.1000/keepme", "authors": ["A. One"]},
        notes_markdown="v1 notes",
        supersede_citekey=False,
    )
    ledger.record(
        notebook_name="notebooks/nb2",
        sha256="sha-v2",
        display_name="ck — v2",
        source_name="notebooks/nb2/sources/new",
        file_path=str(pdf),
        mime_type="application/pdf",
        size_bytes=12,
        metadata={"citekey": "ck1"},
        notes_markdown=None,
        supersede_citekey=False,
    )
    ledger.record(
        notebook_name="notebooks/nb2",
        sha256="sha-v2",
        display_name="ck — v2",
        source_name="notebooks/nb2/sources/new",
        file_path=str(pdf),
        mime_type="application/pdf",
        size_bytes=12,
        metadata={"citekey": "ck1"},
        notes_markdown=None,
        supersede_citekey=True,
    )
    nb2_rows = ledger.get_all("notebooks/nb2")
    assert len(nb2_rows) == 1
    assert nb2_rows[0]["doi"] == "10.1000/keepme"
    assert nb2_rows[0]["notes_markdown"] == "v1 notes"
    assert nb2_rows[0]["authors"] == '["A. One"]'
    ledger.close()


def test_html_and_tsv_rejected_for_upload(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    for name, hint in [
        ("snapshot.html", "upload_url_or_markdown"),
        ("page.htm", "upload_url_or_markdown"),
        ("table.tsv", ".csv"),
    ]:
        f = storage / name
        f.write_text("sample content", encoding="utf-8")
        with pytest.raises(ValidationError, match=hint):
            resolve_local_file(str(f), (storage.resolve(),))


def test_ledger_second_attachment_shared_sha_zotero_key_and_migration(tmp_path: Path) -> None:
    import sqlite3

    # 1. Second attachment (display_name_override) kept alongside primary record
    ledger = IngestionLedger(tmp_path / "multi.db")
    ledger.record(
        notebook_name="notebooks/nb1",
        sha256="sha-main",
        display_name="smith2021 — Main Paper",
        source_name="notebooks/nb1/sources/main",
        file_path="/p/main.pdf",
        mime_type="application/pdf",
        size_bytes=100,
        metadata={"citekey": "smith2021", "title": "Main Paper", "doi": "10.1000/main"},
        notes_markdown="Main notes",
        supersede_citekey=True,
    )
    assert (
        ledger.find_duplicate(
            "notebooks/nb1",
            "sha-supp",
            "smith2021",
            mime_type="application/pdf",
            display_name_override="smith2021 supplement",
        )
        is None
    )
    ledger.record(
        notebook_name="notebooks/nb1",
        sha256="sha-supp",
        display_name="smith2021 supplement",
        source_name="notebooks/nb1/sources/supp",
        file_path="/p/supp.pdf",
        mime_type="application/pdf",
        size_bytes=50,
        metadata={
            "citekey": "smith2021",
            "title": "Main Paper Supplement",
            "display_name_override": "smith2021 supplement",
        },
        notes_markdown="Supp notes",
        supersede_citekey=True,
    )
    rows = ledger.get_all("notebooks/nb1")
    assert {r["source_name"] for r in rows} == {
        "notebooks/nb1/sources/main",
        "notebooks/nb1/sources/supp",
    }

    # 2. Two items sharing one PDF bytes stay separate without DOI bleed
    ledger.record(
        notebook_name="notebooks/nb2",
        sha256="sha-proceedings",
        display_name="chapA — Chapter A",
        source_name="notebooks/nb2/sources/proc",
        file_path="/p/proc.pdf",
        mime_type="application/pdf",
        size_bytes=200,
        metadata={"citekey": "chapA", "title": "Chapter A", "doi": "10.1000/a"},
        notes_markdown="Notes A",
    )
    dup_b = ledger.find_duplicate("notebooks/nb2", "sha-proceedings", "chapB")
    assert dup_b is not None and dup_b["same_item"] is False
    ledger.record(
        notebook_name="notebooks/nb2",
        sha256="sha-proceedings",
        display_name="chapB — Chapter B",
        source_name="notebooks/nb2/sources/proc",
        file_path="/p/proc.pdf",
        mime_type="application/pdf",
        size_bytes=200,
        metadata={"citekey": "chapB", "title": "Chapter B"},
        notes_markdown="Notes B",
    )
    nb2_by_ck = {r["citekey"]: r for r in ledger.get_all("notebooks/nb2")}
    assert set(nb2_by_ck) == {"chapA", "chapB"}
    assert nb2_by_ck["chapA"]["doi"] == "10.1000/a"
    assert nb2_by_ck["chapB"]["doi"] is None
    assert nb2_by_ck["chapA"]["notes_markdown"] == "Notes A"
    assert nb2_by_ck["chapB"]["notes_markdown"] == "Notes B"

    # 3. zotero_key-only dedup and supersede
    ledger.record(
        notebook_name="notebooks/nb3",
        sha256="sha-old-zk",
        display_name="AB12CD34 — Old Title",
        source_name="notebooks/nb3/sources/old",
        file_path="/p/old.pdf",
        mime_type="application/pdf",
        size_bytes=10,
        metadata={"zotero_key": "AB12CD34", "title": "Old Title", "doi": "10.1000/zk"},
    )
    zk_dup = ledger.find_duplicate(
        "notebooks/nb3",
        "sha-new-zk",
        None,
        zotero_key="ab12cd34",
        mime_type="application/pdf",
    )
    assert zk_dup is not None and zk_dup["reason"] == "zotero_key"
    ledger.record(
        notebook_name="notebooks/nb3",
        sha256="sha-new-zk",
        display_name="AB12CD34 — New Title",
        source_name="notebooks/nb3/sources/new",
        file_path="/p/new.pdf",
        mime_type="application/pdf",
        size_bytes=12,
        metadata={"zotero_key": "AB12CD34", "title": "New Title"},
        supersede_citekey=True,
    )
    nb3_rows = ledger.get_all("notebooks/nb3")
    assert len(nb3_rows) == 1
    assert nb3_rows[0]["source_name"] == "notebooks/nb3/sources/new"
    assert nb3_rows[0]["doi"] == "10.1000/zk"
    ledger.close()

    # 4. Migration from legacy schema lacking item_key / display_name_override
    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        """
        CREATE TABLE ingested_items (
            notebook_name TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            citekey TEXT,
            zotero_key TEXT,
            display_name TEXT NOT NULL,
            source_name TEXT NOT NULL,
            file_path TEXT NOT NULL,
            mime_type TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            title TEXT,
            authors TEXT,
            year TEXT,
            venue TEXT,
            doi TEXT,
            url TEXT,
            collections TEXT,
            tags TEXT,
            notes_markdown TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY (notebook_name, sha256)
        )
        """
    )
    conn.execute(
        "INSERT INTO ingested_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "notebooks/nb1",
            "old-sha",
            "legacy2020",
            "ZX98CV76",
            "legacy2020 — Old",
            "notebooks/nb1/sources/s1",
            "/p/legacy.pdf",
            "application/pdf",
            42,
            "Old",
            "[]",
            "2020",
            None,
            "10.1000/legacy",
            None,
            "[]",
            "[]",
            "Legacy note",
            "2026-01-01T00:00:00+00:00",
        ),
    )
    conn.commit()
    conn.close()

    migrated = IngestionLedger(legacy_db)
    mig_rows = migrated.get_all("notebooks/nb1")
    assert len(mig_rows) == 1
    assert mig_rows[0]["item_key"] == "ck:legacy2020"
    assert mig_rows[0]["display_name_override"] is None
    assert mig_rows[0]["doi"] == "10.1000/legacy"
    migrated.close()
