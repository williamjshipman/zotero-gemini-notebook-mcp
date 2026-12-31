from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from conftest import make_blank_pdf, make_text_pdf
from fastmcp import Client
from fastmcp.exceptions import ToolError
from test_mcp_server import _as_dict, _make_runtime, _MockNotebookBackend

from zotero_nb_mcp import server, zotero
from zotero_nb_mcp.auth import AuthError
from zotero_nb_mcp.client import NotebookAPIError
from zotero_nb_mcp.config import Settings
from zotero_nb_mcp.doctor import format_doctor_report, run_doctor
from zotero_nb_mcp.ledger import IngestionLedger
from zotero_nb_mcp.zotero import (
    ZoteroError,
    ZoteroItemError,
    ZoteroLibrary,
    note_to_markdown,
    path_from_file_url,
)

NB = "notebooks/nb1"


class FakeZotero:
    """In-memory stand-in for Zotero's local API, with the behaviour seen in Zotero 10."""

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.file_urls: dict[str, str] = {}
        self.collections: dict[str, str] = {}
        self.status = 200
        self.version = "3"
        self.requests: list[httpx.Request] = []

    def add(self, key: str, item_type: str, *, parsed_date: str = "", **data: object) -> str:
        meta = {"parsedDate": parsed_date} if parsed_date else {}
        self.items[key] = {
            "key": key,
            "meta": meta,
            "data": {"key": key, "itemType": item_type, **data},
        }
        return key

    def add_file(self, key: str, path: Path, parent: str | None = None, **data: object) -> str:
        fields: dict[str, object] = {
            "linkMode": "imported_file",
            "contentType": "application/pdf",
            "filename": path.name,
            "title": "PDF",
            **data,
        }
        if parent:
            fields["parentItem"] = parent
        self.file_urls[key] = path.as_uri()
        return self.add(key, "attachment", **fields)

    def annotate(self, key: str, parent: str, kind: str, sort: str, **data: object) -> str:
        fields = {f"annotation{name}": value for name, value in data.items()}
        return self.add(
            key,
            "annotation",
            parentItem=parent,
            annotationType=kind,
            annotationSortIndex=sort,
            **fields,
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        headers = {"Zotero-API-Version": self.version}
        if self.status != 200:
            return httpx.Response(self.status, headers=headers, text="nope")
        parts = request.url.path.removeprefix("/api/users/0/").split("/")
        not_found = httpx.Response(404, headers=headers, text="Not found")

        if parts == ["groups"]:
            return httpx.Response(200, headers=headers, json=[])
        if parts[0] == "collections":
            found = [{"key": k, "data": {"key": k, "name": n}} for k, n in self.collections.items()]
            if len(parts) == 1:
                return httpx.Response(200, headers=headers, json=found)
            match = next((c for c in found if c["key"] == parts[1]), None)
            return httpx.Response(200, headers=headers, json=match) if match else not_found

        item = self.items.get(parts[1])
        if item is None:
            return not_found
        if parts[2:] == ["children"]:
            # Annotations are left out unless they are asked for by type.
            wanted = request.url.params.get("itemType")
            children = [
                i
                for i in self.items.values()
                if i["data"].get("parentItem") == parts[1]
                and (
                    i["data"]["itemType"] == wanted
                    if wanted
                    else i["data"]["itemType"] != "annotation"
                )
            ]
            return httpx.Response(200, headers=headers, json=children)
        if parts[2:] == ["file", "view", "url"]:
            if parts[1] not in self.file_urls:
                return httpx.Response(400, headers=headers, text="Not a file attachment")
            return httpx.Response(200, headers=headers, text=self.file_urls[parts[1]])
        return httpx.Response(200, headers=headers, json=item)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeZotero:
    library = FakeZotero()
    monkeypatch.setattr(
        zotero,
        "_new_client",
        lambda timeout: httpx.Client(
            base_url=zotero.API_BASE, transport=httpx.MockTransport(library.handler)
        ),
    )
    return library


@pytest.fixture
def storage(tmp_path: Path) -> Path:
    path = tmp_path / "storage"
    path.mkdir()
    return path


@pytest.fixture
def backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _MockNotebookBackend:
    mock = _MockNotebookBackend()
    monkeypatch.setattr(server, "_runtime", _make_runtime(tmp_path, mock, monkeypatch))
    return mock


def _paper(fake: FakeZotero, key: str, citekey: str, title: str, **data: object) -> str:
    return fake.add(key, "journalArticle", citationKey=citekey, title=title, **data)


async def _contribute(*keys: str, **kwargs: object) -> dict:
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "contribute_zotero_items",
            {"notebook_name": NB, "item_keys": list(keys), **kwargs},
        )
    return _as_dict(result)


def test_metadata_comes_from_zotero(fake: FakeZotero, storage: Path) -> None:
    fake.collections = {"COLLAAAA": "Sampling", "COLLBBBB": "Assays"}
    _paper(
        fake,
        "ITEM0001",
        "smith2021",
        "Sampling of <i>ores</i>",
        parsed_date="2021-05",
        date="5/2021",
        creators=[
            {"creatorType": "editor", "firstName": "Ed", "lastName": "Itor"},
            {"creatorType": "author", "firstName": "Jo", "lastName": "Smith"},
            {"creatorType": "author", "name": "Mintek"},
        ],
        publicationTitle="Journal of Assays",
        DOI="https://doi.org/10.1234/abc",
        url="https://example.org/paper",
        tags=[{"tag": "xrf"}, {"tag": "assay", "type": 1}],
        collections=["COLLAAAA", "COLLBBBB"],
    )
    pdf = make_text_pdf(storage / "smith 2021 #1 é.pdf")
    fake.add_file("FILE0001", pdf, "ITEM0001")

    with ZoteroLibrary() as library:
        item = library.resolve("ITEM0001")
        by_attachment = library.resolve("FILE0001")

    assert Path(item.file_path) == pdf
    meta = item.metadata
    assert meta.citekey == "smith2021"
    assert meta.zotero_key == "ITEM0001"
    assert meta.title == "Sampling of ores"
    assert meta.authors == ["Jo Smith", "Mintek"]
    assert (meta.year, meta.venue, meta.doi) == (2021, "Journal of Assays", "10.1234/abc")
    assert str(meta.url) == "https://example.org/paper"
    assert meta.tags == ["assay", "xrf"]
    assert meta.collections == ["Assays", "Sampling"]
    assert meta.display_name_override is None
    assert item.notes_markdown is None
    assert by_attachment == item


def test_messy_optional_metadata_is_dropped(fake: FakeZotero, storage: Path) -> None:
    fake.add(
        "ITEM0001",
        "book",
        title="T" * 600,
        date="n.d.",
        DOI="not a doi",
        url="see library",
        creators=[{"creatorType": "editor", "firstName": "", "lastName": "Solo"}],
        extra="Citation Key: old2001key\nother: x",
        tags=[{"tag": "  "}],
        collections=["GONE0000"],
    )
    fake.add_file("FILE0001", make_text_pdf(storage / "a.pdf"), "ITEM0001")
    with ZoteroLibrary() as library:
        meta = library.resolve("ITEM0001").metadata
    assert meta.citekey == "old2001key"
    assert meta.title == "T" * 500
    assert meta.authors == ["Solo"]
    assert (meta.year, meta.doi, meta.url) == (None, None, None)
    assert (meta.tags, meta.collections) == ([], [])


def test_highlights_become_sorted_notes(fake: FakeZotero, storage: Path) -> None:
    _paper(fake, "ITEM0001", "smith2021", "Sampling")
    pdf = fake.add_file("FILE0001", make_text_pdf(storage / "a.pdf"), "ITEM0001")
    fake.annotate(
        "ANNO0002", pdf, "note", "00008|000001|00001", Comment="Check\nthis", PageLabel=""
    )
    fake.annotate(
        "ANNO0001",
        pdf,
        "highlight",
        "00002|000251|00015",
        Text="Key  finding",
        Comment="Agree",
        PageLabel="iii",
    )
    fake.annotate("ANNO0003", pdf, "ink", "00001|000001|00001", PageLabel="2")
    fake.annotate("ANNO0004", pdf, "image", "00009|000001|00001", Comment="Figure", PageLabel="10")

    with ZoteroLibrary() as library:
        notes = library.resolve("ITEM0001").notes_markdown
        without = library.resolve("ITEM0001", include_highlights=False).notes_markdown
    assert notes == (
        "### Highlights and comments\n\n"
        '- p. iii: "Key finding"\n  - Comment: Agree\n'
        "- p. 9 (note): Check this\n"
        "- p. 10 (image): Figure"
    )
    assert without is None


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("Comment: 5 pages, p <6\nsecond line", "Comment: 5 pages, p <6\nsecond line"),
        ("a &lt; b &amp;&nbsp;c", "a < b & c"),
        ("See <https://github.com/a/b>\nfor code", "See <https://github.com/a/b>\nfor code"),
        ("Contact <alice@example.com>", "Contact <alice@example.com>"),
        ("For x <a and y > b", "For x <a and y > b"),
        ("<p>See <https://x.org/a> or <al@x.org></p>", "See <https://x.org/a> or <al@x.org>"),
        ('<P CLASS="x">One<BR/>two</P>', "One\ntwo"),
        ("<jats:p>Text</jats:p>", "Text"),
        ('<p><a href=" HTTPS://x.org/a\n">site</a></p>', "[site](HTTPS://x.org/a)"),
        (
            '<div data-schema-version="9"><h1>Main</h1>\n<p>One\n two<br>three</p><p> </p></div>',
            "#### Main\n\nOne two\nthree",
        ),
        (
            "<p>A <strong>bold</strong> and <em>soft </em>word, <b></b>end</p>",
            "A **bold** and *soft* word, end",
        ),
        (
            "<ul><li>one</li><li><p>two</p><ol><li>deep</li><li>er</li></ol></li></ul><p>after</p>",
            "- one\n- two\n  1. deep\n  2. er\n\nafter",
        ),
        (
            '<p><a href="https://x.org/a">site</a> <a href="zotero://open/1">p. 3</a></p>',
            "[site](https://x.org/a) p. 3",
        ),
        ("<blockquote><p>q1</p><p>q2</p></blockquote>", "> q1\n>\n> q2"),
        ("<pre>x = 1\n  y = 2</pre>", "```\nx = 1\n  y = 2\n```"),
        ("<table><tr><th>a</th><td>b</td></tr><tr><td>c</td></tr></table>", "a | b\nc"),
        ("<p>unclosed <b>bold<p>next", "unclosed **bold**\n\nnext"),
        ("<style>p{}</style><script>x()</script><p></p>", ""),
    ],
)
def test_note_to_markdown(html: str, expected: str) -> None:
    assert note_to_markdown(html) == expected


def test_notes_are_added_after_highlights(fake: FakeZotero, storage: Path) -> None:
    _paper(fake, "ITEM0001", "smith2021", "Sampling")
    pdf = fake.add_file("FILE0001", make_text_pdf(storage / "a.pdf"), "ITEM0001")
    fake.annotate("ANNO0001", pdf, "highlight", "00000|000001|00001", Text="Hi", PageLabel="1")
    for key, added, html, extra in (
        ("NOTE0002", "2024-02-01T00:00:00Z", "<p>Second</p>", {}),
        ("NOTE0001", "2024-01-01T00:00:00Z", "<h1>First</h1>", {}),
        ("NOTE0003", "2023-01-01T00:00:00Z", "<p>Trashed</p>", {"deleted": True}),
        ("NOTE0004", "2023-01-01T00:00:00Z", "<p> </p>", {}),
    ):
        fake.add(key, "note", parentItem="ITEM0001", note=html, dateAdded=added, **extra)

    highlights = '### Highlights and comments\n\n- p. 1: "Hi"'
    notes = "### Note\n\n#### First\n\n### Note\n\nSecond"
    with ZoteroLibrary() as library:
        assert library.resolve("ITEM0001").notes_markdown == f"{highlights}\n\n{notes}"
        assert library.resolve("FILE0001").notes_markdown == f"{highlights}\n\n{notes}"
        assert library.resolve("ITEM0001", include_highlights=False).notes_markdown == notes
        assert library.resolve("ITEM0001", include_notes=False).notes_markdown == highlights


_ADDED = "2024-01-01T00:00:00Z"


def _add_note(fake: FakeZotero, key: str, text: str, **data: object) -> None:
    fields = {"dateAdded": _ADDED, "dateModified": _ADDED, **data}
    fake.add(key, "note", parentItem="ITEM0001", note=text, **fields)


@pytest.mark.parametrize(
    ("text", "changes", "catalog", "imported"),
    [
        # Text in a form that only Zotero's importers write, whenever it was saved.
        ("Comment: 5 pages", {"dateAdded": "2025-01-01T00:00:00Z"}, "", True),
        ("Comment: Submitted to ICML 2020", {}, "arXiv.org", True),
        ("<p>Comment: NIPS 2013</p>", {"dateModified": "2025-01-01T00:00:00Z"}, "", True),
        ("<h2>Other</h2>\n30 pages, 3 figures", {}, "DOI.org (Datacite)", True),
        ("<h2>Classifications</h2>\nE21B33/035: Well heads", {}, "", True),
        ("[TLDR] A new method.", {}, "Semantic Scholar", True),
        # The same words typed in Zotero's note editor.
        ('<div data-schema-version="9"><p>Comment: I doubt this</p></div>', {}, "", False),
        # Plain catalogue text saved along with the paper.
        ("Includes index", {"dateAdded": "2024-01-01T00:00:04Z"}, "Library of Congress", True),
        ("Includes index", {"dateAdded": "2024-01-01T00:01:00Z"}, "Library of Congress", False),
        ("Includes index", {"dateModified": "2024-03-01T00:00:00Z"}, "Library of Congress", False),
        ("Includes index", {}, "", False),
        ("Includes index", {"dateAdded": ""}, "Library of Congress", False),
        ("Includes index", {"dateModified": "soon"}, "Library of Congress", False),
        # Another program can save its findings together with the paper.
        ("<p>R2 0.97 on 80 samples. Verified via Exa.</p>", {}, "DOI.org (Crossref)", False),
        ("<P>R2 0.97 on 80 samples.</P>", {}, "DOI.org (Crossref)", False),
        ("<h2>Other thoughts</h2><p>Mine</p>", {}, "", False),
    ],
)
def test_imported_notes_are_left_out(
    fake: FakeZotero, storage: Path, text: str, changes: dict, catalog: str, imported: bool
) -> None:
    _paper(fake, "ITEM0001", "smith2021", "Sampling", dateAdded=_ADDED, libraryCatalog=catalog)
    fake.add_file("FILE0001", make_text_pdf(storage / "a.pdf"), "ITEM0001")
    _add_note(fake, "NOTE0001", text, **changes)
    with ZoteroLibrary() as library:
        item = library.resolve("ITEM0001")
        everything = library.resolve("ITEM0001", include_imported_notes=True)
    assert (item.notes_markdown is None) is imported
    assert item.imported_notes_skipped == int(imported)
    assert everything.notes_markdown is not None
    assert everything.imported_notes_skipped == 0


def test_links_are_found_in_all_notes(fake: FakeZotero, storage: Path) -> None:
    _paper(fake, "ITEM0001", "smith2021", "Sampling", url="https://jmlr.org/papers/v17")
    fake.add_file("FILE0001", make_text_pdf(storage / "a.pdf"), "ITEM0001")
    _add_note(fake, "NOTE0001", "Comment: Code: https://github.com/a/b")
    _add_note(fake, "NOTE0002", "<p>Code: http://github.com/a/b/ Site: https://x.org</p>")
    _add_note(fake, "NOTE0003", "<p>http://jmlr.org/papers/v17/</p>")  # the paper itself
    with ZoteroLibrary() as library:
        for include_notes in (True, False):
            item = library.resolve("ITEM0001", include_notes=include_notes)
            assert item.page_links == ["https://github.com/a/b", "https://x.org"]
            assert item.imported_notes_skipped == int(include_notes)


@pytest.mark.parametrize(
    ("key", "message"),
    [
        ("NOSUCH00", "group libraries"),
        ("COLLAAAA", "is a collection"),
        ("TRASH000", "trash"),
        ("NOTE0000", "is a note"),
        ("NOPDF000", "no PDF"),
        ("LINK0000", "web link"),
        ("LOST0000", "not available on this computer"),
    ],
)
def test_items_that_cannot_be_used(fake: FakeZotero, storage: Path, key: str, message: str) -> None:
    fake.collections = {"COLLAAAA": "Everything"}
    _paper(fake, "TRASH000", "t", "Trashed", deleted=True)
    fake.add("NOTE0000", "note", note="<p>x</p>")
    _paper(fake, "NOPDF000", "n", "No PDF")
    text = storage / "a.txt"
    text.write_text("x", encoding="utf-8")
    fake.add_file("TEXT0000", text, "NOPDF000", contentType="text/plain")
    fake.add_file("OLDPDF00", make_text_pdf(storage / "old.pdf"), "NOPDF000", deleted=True)
    fake.add("LINK0000", "attachment", linkMode="linked_url", contentType="application/pdf")
    fake.add_file("LOST0000", storage / "lost.pdf")
    fake.file_urls["LOST0000"] = "false"

    with ZoteroLibrary() as library, pytest.raises(ZoteroItemError, match=message) as exc:
        library.resolve(key)
    if key == "NOPDF000":
        assert "TEXT0000 (a.txt)" in str(exc.value)
        assert "OLDPDF00" not in str(exc.value)


@pytest.mark.parametrize(
    ("status", "version", "message"),
    [(403, "3", "Allow other applications"), (501, "4", "version"), (200, "4", "version")],
)
def test_unusable_api_stops_with_clear_message(
    fake: FakeZotero, status: int, version: str, message: str
) -> None:
    fake.status, fake.version = status, version
    with ZoteroLibrary() as library, pytest.raises(ZoteroError, match=message) as exc:
        library.resolve("ITEM0001")
    assert not isinstance(exc.value, ZoteroItemError)


def test_client_only_talks_to_this_computer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()  # the real factory, not the one the test suite swaps in
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:8080")
    with zotero._new_client(1.0) as client:
        assert client.base_url.host == "127.0.0.1"
        assert client.follow_redirects is False
        assert client.trust_env is False
        assert client.headers["Zotero-API-Version"] == "3"


@pytest.mark.parametrize(
    ("url", "windows", "expected"),
    [
        ("file:///C:/My%20Papers/50%25%20%231.pdf", True, "C:/My Papers/50% #1.pdf"),
        ("file:///home/me/%C3%A9t%C3%A9.pdf", False, "/home/me/été.pdf"),
        ("file://server/share/a.pdf", True, "//server/share/a.pdf"),
        ("file://///server/share/a.pdf", True, "//server/share/a.pdf"),
        ("file://localhost/C:/a.pdf", True, "C:/a.pdf"),
        ("file://LOCALHOST/C:/a.pdf", True, "C:/a.pdf"),
        ("file://LocalHost/home/a.pdf", False, "/home/a.pdf"),
        ("file://localhost/share/a.pdf", True, "//localhost/share/a.pdf"),
        ("file://localhost/home/a.pdf", False, "/home/a.pdf"),
    ],
)
def test_path_from_file_url(url: str, windows: bool, expected: str) -> None:
    assert path_from_file_url(url, windows=windows) == expected


@pytest.mark.parametrize("url", ["", "false", "http://x/a.pdf", "file://server/a.pdf"])
def test_path_from_file_url_rejects_other_values(url: str) -> None:
    assert path_from_file_url(url, windows=False) is None


@pytest.mark.parametrize("url", ["file://", "file:///"])
def test_path_from_file_url_rejects_an_empty_path(url: str) -> None:
    assert path_from_file_url(url, windows=True) is None


@pytest.mark.asyncio
async def test_items_upload_in_order_with_partial_failures(
    fake: FakeZotero, storage: Path, backend: _MockNotebookBackend, tmp_path: Path
) -> None:
    _paper(fake, "ITEM0001", "smith2021", "Sampling")
    pdf = fake.add_file("FILE0001", make_text_pdf(storage / "a.pdf"), "ITEM0001")
    fake.annotate("ANNO0001", pdf, "highlight", "00000|000001|00001", Text="Hi", PageLabel="1")
    _paper(fake, "ITEM0002", "jones2020", "Outside")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    fake.add_file("FILE0002", make_text_pdf(outside / "b.pdf", "x" * 80), "ITEM0002")

    result = await _contribute("NOSUCH00", "item0001", "ITEM0002", "ITEM0001")

    assert [i["item_key"] for i in result["items"]] == ["NOSUCH00", "ITEM0001", "ITEM0002"]
    assert [i["status"] for i in result["items"]] == ["failed", "uploaded", "failed"]
    assert (result["uploaded"], result["skipped"], result["failed"]) == (1, 0, 2)
    assert result["items"][0]["file_path"] is None
    assert "ZOTERO_NB_ALLOWED_ROOTS" in result["items"][2]["error"]
    uploads = [u["displayName"] for u in backend.uploads]
    assert "smith2021 — Sampling" in uploads
    assert not any("jones2020" in name for name in uploads)
    assert '"Hi"' in backend.text_creates[0]["content"]

    before = (len(backend.uploads), len(backend.text_creates))
    again = await _contribute("ITEM0001")
    assert again["items"][0]["status"] == "skipped_duplicate"
    assert (len(backend.uploads), len(backend.text_creates)) == before


@pytest.mark.asyncio
async def test_notes_reach_the_notebook_without_uploading_the_pdf_again(
    fake: FakeZotero, storage: Path, backend: _MockNotebookBackend
) -> None:
    _paper(fake, "ITEM0001", "smith2021", "Sampling")
    fake.add_file("FILE0001", make_text_pdf(storage / "a.pdf"), "ITEM0001")
    fake.add("NOTE0001", "note", parentItem="ITEM0001", note="<p>My view</p>")

    await _contribute("ITEM0001", include_notes=False)
    assert backend.text_creates == []
    pdfs = [u for u in backend.uploads if u["mimeType"] == "application/pdf"]

    result = await _contribute("ITEM0001")
    assert result["items"][0]["status"] == "skipped_duplicate"
    assert result["items"][0]["notes_captured"] is True
    assert "My view" in backend.text_creates[0]["content"]
    assert [u for u in backend.uploads if u["mimeType"] == "application/pdf"] == pdfs


@pytest.fixture
def linked(
    fake: FakeZotero, storage: Path, backend: _MockNotebookBackend, monkeypatch: pytest.MonkeyPatch
) -> _MockNotebookBackend:
    """Two papers whose notes link to the same page. The first links to three more."""
    monkeypatch.setattr(server, "_PAGE_CHECK_S", 0.0)
    for n, links in (
        (1, "github.com/a/b https://x.org/1 https://x.org/2 https://x.org/3"),
        (2, ""),
    ):
        _paper(fake, f"ITEM000{n}", f"smith202{n}", f"Paper {n}")
        pdf = make_text_pdf(storage / f"{n}.pdf", f"paper {n} " * 20)
        fake.add_file(f"FILE000{n}", pdf, f"ITEM000{n}")
        text = f"Comment: {links or 'Code: https://GitHub.com/a/b/'}"
        fake.add(f"NOTE000{n}", "note", parentItem=f"ITEM000{n}", note=text)
    return backend


def _pages(result: dict, index: int = 0) -> dict[str, str]:
    return {p["url"]: p["status"] for p in result["items"][index]["linked_pages"]}


@pytest.mark.asyncio
async def test_linked_pages_are_only_listed_by_default(linked: _MockNotebookBackend) -> None:
    result = await _contribute("ITEM0002")
    assert _pages(result) == {"https://GitHub.com/a/b/": "found"}
    assert result["items"][0]["imported_notes_skipped"] == 1
    assert linked.web_creates == [] and linked.text_creates == []


@pytest.mark.asyncio
async def test_linked_pages_are_added_once(linked: _MockNotebookBackend) -> None:
    result = await _contribute("ITEM0001", "ITEM0002", include_linked_pages=True)
    assert _pages(result, 0) == {
        "https://github.com/a/b": "added",
        "https://x.org/1": "added",
        "https://x.org/2": "added",
        "https://x.org/3": "found",  # over the limit per paper
    }
    assert _pages(result, 1) == {"https://GitHub.com/a/b/": "already_present"}
    assert [(w["url"], w["displayName"]) for w in linked.web_creates] == [
        ("https://github.com/a/b", "github.com/a/b — linked from smith2021"),
        ("https://x.org/1", "x.org/1 — linked from smith2021"),
        ("https://x.org/2", "x.org/2 — linked from smith2021"),
    ]

    again = await _contribute("ITEM0001", "ITEM0002", include_linked_pages=True)
    assert set(_pages(again).values()) == {"already_present", "found"}
    assert len(linked.web_creates) == 3


@pytest.mark.asyncio
async def test_a_page_listed_under_its_address_is_recognised(
    linked: _MockNotebookBackend,
) -> None:
    # Gemini Notebook does this with YouTube videos, whatever name was asked for.
    name = f"{NB}/sources/video"
    linked.sources[name] = {"name": name, "displayName": "http://github.com/a/b", "state": "ACTIVE"}
    result = await _contribute("ITEM0002", include_linked_pages=True)
    assert result["items"][0]["linked_pages"][0]["source_name"] == name
    assert linked.web_creates == []


@pytest.mark.asyncio
async def test_a_linked_page_does_not_pass_for_the_paper(
    linked: _MockNotebookBackend, tmp_path: Path
) -> None:
    await _contribute("ITEM0002", include_linked_pages=True)
    page = linked.web_creates[0]["name"]
    # Another computer: no ledger, the PDF is gone, and the API leaves out the page's type.
    linked.sources = {page: {**linked.sources[page], "mimeType": None}}
    server._runtime.ledger = IngestionLedger(tmp_path / "other.db")
    result = await _contribute("ITEM0002")
    assert result["items"][0]["status"] == "uploaded"


@pytest.mark.asyncio
async def test_unreadable_page_is_reported_and_not_tried_again(
    linked: _MockNotebookBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = linked.handler

    def unreachable(request: httpx.Request) -> httpx.Response:
        response = original(request)
        for source in linked.sources.values():
            if source["mimeType"] == "text/html" and request.method == "POST":
                source.update(state="FAILED", error={"message": "The source is unreachable."})
        return response

    server._runtime.client._http = httpx.Client(transport=httpx.MockTransport(unreachable))
    # The answer to the request itself still says PROCESSING, as with the real service.
    create = server._runtime.client.create_web_source
    monkeypatch.setattr(
        server._runtime.client,
        "create_web_source",
        lambda *a, **k: create(*a, **k).model_copy(update={"state": "PROCESSING"}),
    )

    result = await _contribute("ITEM0002", include_linked_pages=True)
    assert result["items"][0]["status"] == "uploaded"
    page = result["items"][0]["linked_pages"][0]
    assert (page["status"], page["state"]) == ("failed", "FAILED")
    assert "unreachable" in page["error"]

    again = await _contribute("ITEM0002", include_linked_pages=True)
    page = again["items"][0]["linked_pages"][0]
    assert page["status"] == "failed" and "force_reupload" in page["error"]
    assert len(linked.web_creates) == 1

    await _contribute("ITEM0002", include_linked_pages=True, force_reupload=True)
    assert len(linked.web_creates) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "attempts"),
    [(NotebookAPIError("no room"), 3), (RuntimeError("odd"), 3), (AuthError("signed out"), 1)],
)
async def test_page_errors_do_not_change_the_papers_result(
    linked: _MockNotebookBackend,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    attempts: int,
) -> None:
    calls: list[str] = []

    def refuse(notebook: str, url: str, *_: object, **__: object) -> None:
        calls.append(url)
        raise error

    monkeypatch.setattr(server._runtime.client, "create_web_source", refuse)
    result = await _contribute("ITEM0001", include_linked_pages=True)
    assert (result["uploaded"], result["failed"]) == (1, 0)
    pages = result["items"][0]["linked_pages"]
    assert [p["status"] for p in pages] == ["failed"] * 3 + ["found"]
    assert all(str(error) in p["error"] for p in pages[:3])
    assert len(calls) == attempts


@pytest.mark.asyncio
async def test_an_error_keeps_the_pages_already_added(
    linked: _MockNotebookBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = server._runtime.client
    create, list_sources = client.create_web_source, client.list_sources

    def broken(*_: object, **__: object) -> None:
        raise RuntimeError("list broke")

    def create_then_break(*args: object, **kwargs: object) -> object:
        source = create(*args, **kwargs)
        # Something else changes the notebook, so the sources have to be listed again.
        server._runtime.bump_notebook_epoch(NB)
        monkeypatch.setattr(client, "list_sources", broken)
        # The page is added, but the program stumbles right afterwards.
        monkeypatch.setattr(server._runtime, "bump_notebook_epoch", broken)
        return source

    monkeypatch.setattr(client, "create_web_source", create_then_break)
    result = await _contribute("ITEM0001", include_linked_pages=True)
    monkeypatch.setattr(client, "list_sources", list_sources)
    pages = result["items"][0]["linked_pages"]
    assert [p["status"] for p in pages] == ["added", "failed", "failed", "found"]
    assert pages[0]["source_name"] and pages[0]["error"] is None
    assert all("list broke" in p["error"] for p in pages[1:3])


@pytest.mark.asyncio
async def test_other_work_can_use_the_notebook_between_pages(
    linked: _MockNotebookBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While pages are added, another call gets its turn and adds the second page itself."""
    lock = server._runtime.get_notebook_lock(NB)
    acquire = server._acquire_lock_bounded
    turns: list[str] = []

    def other_call_first(wanted: object, deadline: float, context: str) -> None:
        if len(linked.web_creates) == 1 and not turns:
            assert not lock.locked()
            name = f"{NB}/sources/other"
            linked.sources[name] = {
                "name": name,
                "displayName": "x.org/1 — linked from jones2020",
                "state": "ACTIVE",
            }
            server._runtime.bump_notebook_epoch(NB)
            turns.append(name)
        acquire(wanted, deadline, context)

    monkeypatch.setattr(server, "_acquire_lock_bounded", other_call_first)
    result = await _contribute("ITEM0001", include_linked_pages=True)
    assert [*_pages(result).values()] == ["added", "already_present", "added", "found"]
    assert result["items"][0]["linked_pages"][1]["source_name"] == turns[0]


@pytest.mark.asyncio
async def test_a_page_that_fails_at_once_is_tried_once_per_call(
    linked: _MockNotebookBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    create = server._runtime.client.create_web_source

    def fail_at_once(*args: object, **kwargs: object) -> object:
        source = create(*args, **kwargs)
        linked.sources[source.name].update(state="FAILED", error={"message": "unreachable"})
        server._runtime.bump_notebook_epoch(NB)
        return source.model_copy(update={"state": "PROCESSING"})

    monkeypatch.setattr(server._runtime.client, "create_web_source", fail_at_once)
    result = await _contribute(
        "ITEM0001", "ITEM0002", include_linked_pages=True, force_reupload=True
    )
    assert [w["url"] for w in linked.web_creates].count("https://github.com/a/b") == 1
    assert len(linked.web_creates) == 3
    assert _pages(result, 1) == {"https://GitHub.com/a/b/": "failed"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "message"), [({"message": "unreachable"}, "unreachable"), (None, "rejected")]
)
async def test_a_page_refused_in_the_answer_itself_is_reported_as_failed(
    linked: _MockNotebookBackend,
    monkeypatch: pytest.MonkeyPatch,
    error: dict | None,
    message: str,
) -> None:
    create = server._runtime.client.create_web_source
    monkeypatch.setattr(
        server._runtime.client,
        "create_web_source",
        lambda *a, **k: create(*a, **k).model_copy(update={"state": "FAILED", "error": error}),
    )
    result = await _contribute("ITEM0001", "ITEM0002", include_linked_pages=True)
    page = result["items"][0]["linked_pages"][0]
    assert (page["status"], page["state"]) == ("failed", "FAILED")
    assert message in page["error"] and page["source_name"]
    assert _pages(result, 1) == {"https://GitHub.com/a/b/": "failed"}
    assert len(linked.web_creates) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("states", [("ACTIVE", "PROCESSING"), ("PROCESSING", "ACTIVE")])
async def test_of_several_sources_for_a_page_the_ready_one_counts(
    linked: _MockNotebookBackend, states: tuple[str, str]
) -> None:
    for n, state in enumerate(states):
        name = f"{NB}/sources/{n}"
        linked.sources[name] = {"name": name, "displayName": "github.com/a/b", "state": state}
    result = await _contribute("ITEM0002", include_linked_pages=True)
    assert result["items"][0]["linked_pages"][0]["state"] == "ACTIVE"


@pytest.mark.asyncio
async def test_checking_pages_ends_as_soon_as_all_are_settled(
    linked: _MockNotebookBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    create = server._runtime.client.create_web_source

    def ready_by_the_first_check(*args: object, **kwargs: object) -> object:
        source = create(*args, **kwargs)
        linked.sources[source.name]["state"] = "ACTIVE"
        return source.model_copy(update={"state": "PROCESSING"})

    monkeypatch.setattr(server._runtime.client, "create_web_source", ready_by_the_first_check)
    monkeypatch.setattr(server, "_PAGE_CHECK_S", 30.0)
    waits: list[float] = []
    monkeypatch.setattr(server.time, "sleep", waits.append)
    result = await _contribute("ITEM0002", include_linked_pages=True)
    assert result["items"][0]["linked_pages"][0]["state"] == "ACTIVE"
    assert server._PAGE_POLL_INTERVAL_S not in waits


@pytest.mark.asyncio
async def test_pages_of_a_paper_that_failed_are_not_added(
    linked: _MockNotebookBackend, storage: Path
) -> None:
    make_blank_pdf(storage / "2.pdf")
    result = await _contribute("ITEM0002", include_linked_pages=True)
    assert result["items"][0]["status"] == "failed"
    assert _pages(result) == {"https://GitHub.com/a/b/": "found"}
    assert linked.web_creates == []


@pytest.mark.asyncio
async def test_nothing_is_sent_when_no_item_resolves(
    fake: FakeZotero, backend: _MockNotebookBackend
) -> None:
    fake.collections = {"COLLAAAA": "Everything"}
    result = await _contribute("COLLAAAA")
    assert (result["uploaded"], result["failed"]) == (0, 1)
    assert backend.uploads == [] and backend.text_creates == []


@pytest.mark.asyncio
async def test_several_pdfs_need_a_choice_and_do_not_shadow_each_other(
    fake: FakeZotero, storage: Path, backend: _MockNotebookBackend
) -> None:
    _paper(fake, "ITEM0001", "smith2021", "Sampling")
    fake.add_file("FILE000A", make_text_pdf(storage / "main.pdf", "main " * 30), "ITEM0001")
    fake.add_file("FILE000B", make_text_pdf(storage / "supp.pdf", "supp " * 30), "ITEM0001")

    asked = await _contribute("ITEM0001")
    assert asked["items"][0]["status"] == "failed"
    assert "FILE000A (main.pdf)" in asked["items"][0]["error"]
    assert "FILE000B (supp.pdf)" in asked["items"][0]["error"]
    assert backend.uploads == []

    chosen = await _contribute("FILE000A", "FILE000B", publish_csv_manifest=False)
    assert [i["status"] for i in chosen["items"]] == ["uploaded", "uploaded"]
    assert [u["displayName"] for u in backend.uploads] == [
        "smith2021 — Sampling [main.pdf]",
        "smith2021 — Sampling [supp.pdf]",
    ]
    again = await _contribute("FILE000A", "FILE000B")
    assert [i["status"] for i in again["items"]] == ["skipped_duplicate"] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("names", "types", "shown"),
    [
        # Each file has a storage folder of its own, so names can repeat.
        (
            ("paper.pdf", "Paper.pdf"),
            ("application/pdf", "application/pdf"),
            ("paper.pdf, FILE000A", "Paper.pdf, FILE000B"),
        ),
        (("a.pdf", "b.pdf"), ("application/pdf", ""), ("a.pdf", "b.pdf")),
        (("a.pdf", "b.pdf"), ("application/octet-stream", "application/pdf"), ("a.pdf", "b.pdf")),
        (("a.txt", "b.md"), ("text/plain", "text/markdown"), ("a.txt", "b.md")),
    ],
)
async def test_files_of_one_paper_never_shadow_each_other(
    fake: FakeZotero,
    storage: Path,
    backend: _MockNotebookBackend,
    names: tuple[str, str],
    types: tuple[str, str],
    shown: tuple[str, str],
) -> None:
    _paper(fake, "ITEM0001", "smith2021", "Sampling")
    keys = ("FILE000A", "FILE000B")
    for key, name, content_type in zip(keys, names, types, strict=True):
        path = storage / key / name
        path.parent.mkdir()
        if name.endswith(".pdf"):
            make_text_pdf(path, f"{key} " * 30)
        else:
            path.write_text(f"{key} " * 30, encoding="utf-8")
        fake.add_file(key, path, "ITEM0001", contentType=content_type)

    for expected in ("uploaded", "skipped_duplicate"):
        for key in keys:
            result = await _contribute(key, publish_csv_manifest=False)
            assert result["items"][0]["status"] == expected
    assert [u["displayName"] for u in backend.uploads] == [
        f"smith2021 — Sampling [{name}]" for name in shown
    ]


def test_a_file_of_another_type_does_not_change_the_name(fake: FakeZotero, storage: Path) -> None:
    _paper(fake, "ITEM0001", "smith2021", "Sampling")
    fake.add_file("FILE000A", make_text_pdf(storage / "a.pdf"), "ITEM0001")
    fake.add_file("FILE000B", storage / "a.html", "ITEM0001", contentType="text/html")
    fake.add_file("FILE000C", storage / "data", "ITEM0001", contentType="")
    with ZoteroLibrary() as library:
        assert library.resolve("FILE000A").metadata.display_name_override is None


@pytest.mark.asyncio
async def test_scanned_pdf_needs_its_own_approval(
    fake: FakeZotero, storage: Path, backend: _MockNotebookBackend
) -> None:
    _paper(fake, "ITEM0001", "scan1", "Scan one")
    fake.add_file("FILE0001", make_blank_pdf(storage / "one.pdf"), "ITEM0001")
    _paper(fake, "ITEM0002", "scan2", "Scan two")
    second = make_blank_pdf(storage / "two.pdf")
    second.write_bytes(second.read_bytes() + b"\n% two\n")
    fake.add_file("FILE0002", second, "ITEM0002")

    result = await _contribute("ITEM0001", "ITEM0002", allow_scanned_keys=["ITEM0002"])
    assert [i["status"] for i in result["items"]] == ["failed", "uploaded"]
    assert 'allow_scanned_keys=["ITEM0001"]' in result["items"][0]["error"]

    with pytest.raises(ToolError, match="allow_scanned_keys"):
        await _contribute("ITEM0001", allow_scanned_keys=["ITEM0009"])


@pytest.mark.asyncio
async def test_zotero_closed_points_to_the_path_tools(backend: _MockNotebookBackend) -> None:
    # No `fake` fixture: conftest makes every connection to Zotero fail.
    with pytest.raises(ToolError, match="contribute_zotero_batch"):
        await _contribute("ITEM0001")


def test_doctor_reports_zotero_without_changing_readiness(
    fake: FakeZotero, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(
        _env_file=None,
        allowed_roots=(tmp_path,),
        token_path=tmp_path / "token.json",
        ledger_db_path=tmp_path / "ledger.db",
    )
    (tmp_path / "token.json").write_text("{}", encoding="utf-8")
    report = run_doctor(settings, home=tmp_path)
    assert report["zotero_api_available"] is True
    assert "available" in format_doctor_report(report)

    fake.status = 403
    disabled = run_doctor(settings, home=tmp_path)
    assert disabled["zotero_api_available"] is False
    assert "Allow other applications" in disabled["zotero_api_status"]
    assert disabled["ready_for_smoke_test"] is report["ready_for_smoke_test"] is True
    assert disabled["next_steps"] == report["next_steps"]
    json.dumps(disabled)
