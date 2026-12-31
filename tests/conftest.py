from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from pypdf import PdfWriter

from zotero_nb_mcp import zotero


@pytest.fixture(autouse=True)
def _no_real_zotero(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests away from a Zotero that happens to be running on this computer."""

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(
        zotero,
        "_new_client",
        lambda timeout: httpx.Client(
            base_url=zotero.API_BASE, transport=httpx.MockTransport(refuse)
        ),
    )


def make_text_pdf(
    path: Path,
    text: str = (
        "This is a synthetic research paper PDF with plenty of extractable text "
        "for verifying the Zotero to Gemini Notebook OCR text layer validation check."
    ),
) -> Path:
    """Write a minimal valid PDF containing an extractable Helvetica text stream."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("latin-1")

    objects: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n"
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\n"
            b"endobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"\nendstream\nendobj\n"
        ),
    ]

    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))

    out.extend(
        (f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n").encode(
            "ascii"
        )
    )
    path.write_bytes(bytes(out))
    return path


def make_blank_pdf(path: Path) -> Path:
    """Write a valid single-page PDF with zero extractable text (simulates scanned PDF)."""
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    with path.open("wb") as fh:
        writer.write(fh)
    return path


def make_encrypted_pdf(path: Path, password: str = "secret") -> Path:
    """Write a password-protected PDF."""
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.encrypt(password)
    with path.open("wb") as fh:
        writer.write(fh)
    return path


class FakeTokenManager:
    """In-memory TokenManager substitute for unit and integration tests."""

    def __init__(self, token: str = "test-token", project: str = "test-proj") -> None:
        self.token = token
        self.project = project
        self.calls: list[bool] = []
        self.refresh_count = 0

    def get_headers(self, *, force_refresh: bool = False) -> dict[str, str]:
        self.calls.append(force_refresh)
        if force_refresh:
            self.refresh_count += 1
            self.token = f"refreshed-token-{self.refresh_count}"
        return {
            "Authorization": f"Bearer {self.token}",
            "x-goog-user-project": self.project,
        }
