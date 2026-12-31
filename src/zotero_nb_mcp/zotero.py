"""Read-only access to the local API of a running Zotero (version 7 or later)."""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from html import unescape
from html.parser import HTMLParser
from pathlib import PurePath
from typing import Any
from urllib.parse import unquote

import httpx
from pydantic import Field
from pydantic import ValidationError as PydanticValidationError

from .config import MAX_DISPLAY_NAME
from .links import find_page_links, page_key
from .models import ZoteroBatchItem, ZoteroMetadata
from .validation import MIME_OVERRIDES, mime_types_compatible, normalize_mime_type

logger = logging.getLogger("zotero_nb_mcp")

# Zotero's own server on this computer. An IP address, because looking up "localhost" can add
# seconds to every connection on Windows.
API_BASE = "http://127.0.0.1:23119/api"
API_VERSION = "3"
_LIBRARY = "/users/0"  # the personal library of whoever is signed in to Zotero

_ENABLE_HINT = (
    "In Zotero, open Settings > Advanced and tick "
    "'Allow other applications on this computer to communicate with Zotero'."
)
_MARKUP_RE = re.compile(r"</?(?:i|b|sub|sup|span)\b[^>]*>", re.IGNORECASE)
# Real tags only: plain text can contain "<https://x.org>", "<al@x.org>", or "x <a and y > b".
_HTML_TAG_RE = re.compile(
    r"""</?[a-z][\w:-]*(?:\s+[\w:-]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'>]+))*\s*/?>""", re.IGNORECASE
)
_BRACKETED_ADDRESS_RE = re.compile(r"<(?=[^<>\s]*(?:://|@)[^<>\s]*>)")
_PDF_SORT_INDEX_RE = re.compile(r"(\d+)\|\d+\|\d+")
# How the notes written by Zotero's importers start: arXiv, Semantic Scholar, DataCite, patents, RIS.
_IMPORTED_NOTE_RE = re.compile(
    r"Comment: |\[TLDR\] "
    r"|#+ (?:Other|SeriesInformation|TechnicalInfo|TableOfContents|Classifications)\n"
    r"|The following values have no corresponding Zotero field:"
)
_SAME_TIME_S = 5
_VENUE_FIELDS = (
    "publicationTitle",
    "proceedingsTitle",
    "bookTitle",
    "conferenceName",
    "repository",
    "university",
    "institution",
    "publisher",
    "websiteTitle",
)


class ZoteroError(RuntimeError):
    """Zotero's local API cannot be used at all."""


class ZoteroItemError(ZoteroError):
    """One Zotero item cannot be turned into an upload."""


class ResolvedItem(ZoteroBatchItem):
    """An upload, with what its notes contained besides the text to upload."""

    page_links: list[str] = Field(default_factory=list)
    imported_notes_skipped: int = 0


def _new_client(timeout: float) -> httpx.Client:
    # trust_env=False: a proxy setting must never send library data off this computer.
    return httpx.Client(
        base_url=API_BASE,
        headers={"Zotero-API-Version": API_VERSION},
        timeout=timeout,
        trust_env=False,
        follow_redirects=False,
    )


def path_from_file_url(url: str, *, windows: bool = os.name == "nt") -> str | None:
    """Turn Zotero's file:// URL into a local path, or None if it is not one."""
    if not url.startswith("file://"):
        return None
    try:
        path = unquote(url.removeprefix("file://"), errors="strict")
    except UnicodeDecodeError:
        return None
    if not windows:
        path = re.sub(r"^localhost(?=/)", "", path, flags=re.IGNORECASE)
        return path if path.startswith("/") else None
    if not path.strip("/"):
        return None
    drive_path = re.fullmatch(r"(?:localhost)?/*([a-z]:[/\\].*)", path, re.DOTALL | re.IGNORECASE)
    # Anything else is a network share. Keep it recognisable as one for the allowed-roots check.
    return drive_path[1] if drive_path else "//" + path.lstrip("/")


def _plain(value: object) -> str:
    """Collapse whitespace and drop the rich-text tags that Zotero allows in titles and notes."""
    return " ".join(_MARKUP_RE.sub("", str(value or "")).split())


def _extra_field(data: dict[str, Any], label: str) -> str:
    match = re.search(
        rf"^{label}:[ \t]*(\S+)", str(data.get("extra") or ""), re.IGNORECASE | re.MULTILINE
    )
    return match[1] if match else ""


def _authors(data: dict[str, Any]) -> list[str]:
    creators = data.get("creators") or []
    chosen = [c for c in creators if c.get("creatorType") == "author"] or creators
    names = (
        _plain(c.get("name") or f"{c.get('firstName') or ''} {c.get('lastName') or ''}")
        for c in chosen
    )
    return [name for name in names if name]


def _filename(attachment: dict[str, Any]) -> str:
    # Linked files have a path, possibly relative to the base folder ("attachments:a/b.pdf").
    path = str(attachment.get("path") or "").replace("\\", "/").removeprefix("attachments:")
    name = attachment.get("filename") or path.rsplit("/", 1)[-1] or attachment.get("title")
    return _plain(name) or "unnamed file"


def _is_pdf(attachment: dict[str, Any]) -> bool:
    return attachment.get("contentType") == "application/pdf" or _filename(
        attachment
    ).lower().endswith(".pdf")


def _media_type(attachment: dict[str, Any]) -> str | None:
    """Return the type that an upload of this file gets, which depends on its name."""
    if _is_pdf(attachment):
        return "application/pdf"
    suffix = PurePath(_filename(attachment)).suffix.lower()
    return MIME_OVERRIDES.get(suffix) or normalize_mime_type(attachment.get("contentType"))


def _name_among_siblings(attachment: dict[str, Any], files: list[dict[str, Any]]) -> str | None:
    """Return what tells a file apart from its paper's other files of that type, if there are any."""
    own_type = _media_type(attachment)
    others = [
        _filename(f).casefold()
        for f in files
        if f["key"] != attachment["key"]
        and own_type
        and (other_type := _media_type(f))
        and mime_types_compatible(own_type, other_type)
    ]
    if not others:
        return None
    name = _filename(attachment)
    # Zotero keeps each file in a folder of its own, so names can repeat.
    return f"{name}, {attachment['key']}" if name.casefold() in others else name


def _listing(attachments: list[dict[str, Any]]) -> str:
    return ", ".join(f"{a['key']} ({_filename(a)})" for a in attachments)


def _format_annotations(annotations: list[dict[str, Any]]) -> str | None:
    lines: list[str] = []
    for note in sorted(annotations, key=lambda a: str(a.get("annotationSortIndex") or "")):
        text = _plain(note.get("annotationText"))
        comment = _plain(note.get("annotationComment"))
        if not text and not comment:
            continue  # ink strokes and image boxes carry nothing that Markdown can show
        page = _plain(note.get("annotationPageLabel"))
        if not page:
            index = _PDF_SORT_INDEX_RE.fullmatch(str(note.get("annotationSortIndex") or ""))
            page = str(int(index[1]) + 1) if index else ""
        where = f"p. {page}" if page else ""
        if text:
            lines.append(f'- {where}: "{text}"' if where else f'- "{text}"')
            if comment:
                lines.append(f"  - Comment: {comment}")
        else:
            kind = f"({note.get('annotationType') or 'note'})"
            lines.append(f"- {where} {kind}: {comment}" if where else f"- {kind}: {comment}")
    return "### Highlights and comments\n\n" + "\n".join(lines) if lines else None


class _NoteParser(HTMLParser):
    """Convert the HTML that Zotero's note editor writes. Unknown tags keep only their text."""

    _INLINE = {"strong": "**", "b": "**", "em": "*", "i": "*", "code": "`"}
    _HEADINGS = {f"h{n}": "#" * min(n + 3, 6) + " " for n in range(1, 7)}  # below "### Note"
    _BLOCKS = {"p", "div", "table", "hr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._blocks: list[tuple[str, int, str]] = []  # (text, quote depth, "list" or "")
        self._text: list[str] = []
        self._prefix = ""
        self._marks: list[tuple[str, int]] = []  # open inline tag and where its text starts
        self._links: list[tuple[str, int]] = []
        self._lists: list[int | None] = []  # next number of an ordered list, None for bullets
        self._quotes = 0
        self._skip = 0
        self._pre = False

    def _end_block(self) -> None:
        while self._marks:
            self._close_mark(self._marks[-1][0])
        self._links.clear()
        text = "".join(self._text)
        self._text.clear()
        if self._pre:
            text = text.strip("\n")
            text = f"```\n{text}\n```" if text.strip() else ""
        else:
            lines = (" ".join(line.split()) for line in text.split("\n"))
            text = "\n".join(line for line in lines if line)
        if text:
            kind = "list" if self._lists else ""
            self._blocks.append((self._prefix + text, self._quotes, kind))
            # Further paragraphs of a list item line up under its first one.
            self._prefix = " " * len(self._prefix) if self._lists else ""

    def _close_mark(self, tag: str) -> None:
        if not any(open_tag == tag for open_tag, _ in self._marks):
            return
        while self._marks:
            open_tag, start = self._marks.pop()
            text = "".join(self._text[start:])
            del self._text[start:]
            mark = self._INLINE[open_tag]
            if core := text.strip():
                lead = text[: len(text) - len(text.lstrip())]
                tail = text[len(text.rstrip()) :]
                self._text.append(f"{lead}{mark}{core}{mark}{tail}")
            else:
                self._text.append(text)
            if open_tag == tag:
                return

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "br":
            self._text.append("\n")
        elif tag in self._INLINE and not self._pre:
            self._marks.append((tag, len(self._text)))
        elif tag == "a":
            self._links.append(((dict(attrs).get("href") or "").strip(), len(self._text)))
        elif tag in ("td", "th"):
            if "".join(self._text).rpartition("\n")[2].strip():
                self._text.append(" | ")
        elif tag == "tr":
            self._text.append("\n")
        elif tag in self._HEADINGS:
            self._end_block()
            self._prefix = self._HEADINGS[tag]
        elif tag in ("ul", "ol"):
            self._end_block()
            self._lists.append(1 if tag == "ol" else None)
        elif tag == "li":
            self._end_block()
            number = self._lists[-1] if self._lists else None
            self._prefix = "  " * (len(self._lists) - 1) + (f"{number}. " if number else "- ")
            if number:
                self._lists[-1] = number + 1
        elif tag in ("blockquote", "pre"):
            self._end_block()
            self._quotes += tag == "blockquote"
            self._pre = tag == "pre"
        elif tag in self._BLOCKS:
            self._end_block()

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in self._INLINE:
            self._close_mark(tag)
        elif tag == "a" and self._links:
            href, start = self._links.pop()
            text = "".join(self._text[start:])
            if href.lower().startswith(("http://", "https://")) and text.strip() not in ("", href):
                del self._text[start:]
                self._text.append(f"[{text.strip()}]({href})")
        elif tag in ("ul", "ol", "blockquote", "pre", "li") or tag in self._HEADINGS:
            self._end_block()
            self._prefix = ""
            if tag in ("ul", "ol") and self._lists:
                self._lists.pop()
            elif tag == "blockquote":
                self._quotes = max(0, self._quotes - 1)
            elif tag == "pre":
                self._pre = False
        elif tag in self._BLOCKS:
            self._end_block()

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._text.append(data if self._pre else re.sub(r"\s+", " ", data))

    def markdown(self) -> str:
        self.close()
        self._end_block()
        out = ""
        previous: tuple[int, str] | None = None
        for text, quotes, kind in self._blocks:
            quote = "> " * quotes
            if previous is not None:
                same_list = kind == "list" and previous == (quotes, kind)
                shared = "> " * min(quotes, previous[0])
                out += "\n" if same_list else f"\n{shared.rstrip()}\n"
            out += "\n".join(quote + line for line in text.split("\n"))
            previous = (quotes, kind)
        return out


def note_to_markdown(html: str) -> str:
    """Convert a Zotero note to Markdown."""
    if not _HTML_TAG_RE.search(html):
        # Imported notes are often plain text, where the line breaks matter.
        return "\n".join(" ".join(line.split()) for line in unescape(html).splitlines()).strip()
    parser = _NoteParser()
    parser.feed(_BRACKETED_ADDRESS_RE.sub("&lt;", html))
    return parser.markdown()


def _seconds_between(start: object, end: object) -> float | None:
    try:
        return (
            datetime.fromisoformat(str(end)) - datetime.fromisoformat(str(start))
        ).total_seconds()
    except (TypeError, ValueError):
        return None


def _is_imported(note: dict[str, Any], text: str, parent: dict[str, Any]) -> bool:
    """Tell whether a note came with the paper's import rather than from the user.

    Saving time alone does not tell: other programs also add a paper and their findings together.
    """
    html = str(note.get("note") or "")
    if "data-schema-version" in html:
        return False  # written in Zotero's note editor
    if _IMPORTED_NOTE_RE.match(text):
        return True
    # Library catalogues have no fixed wording, but their notes are plain text, never edited.
    if re.search(r"<(?:p|div|h\d)\b", html, re.IGNORECASE) or not parent.get("libraryCatalog"):
        return False
    since_parent = _seconds_between(parent.get("dateAdded"), note.get("dateAdded"))
    edited_after = _seconds_between(note.get("dateAdded"), note.get("dateModified"))
    return (
        since_parent is not None
        and edited_after is not None
        and abs(since_parent) <= _SAME_TIME_S
        and edited_after <= _SAME_TIME_S
    )


class ZoteroLibrary:
    """Look up files, metadata, highlights, and notes in the user's personal Zotero library."""

    def __init__(self, timeout: float = 15.0) -> None:
        self._http = _new_client(timeout)
        self._collection_names: dict[str, str] | None = None

    def __enter__(self) -> ZoteroLibrary:
        return self

    def __exit__(self, *_: object) -> None:
        self._http.close()

    def _get(self, path: str, **params: str) -> httpx.Response:
        try:
            response = self._http.get(f"{_LIBRARY}{path}", params=params)
        except httpx.TimeoutException as exc:
            raise ZoteroError("Zotero did not answer in time. It may be busy; try again.") from exc
        except httpx.HTTPError as exc:
            raise ZoteroError(
                f"Cannot reach Zotero on this computer. Start Zotero 7 or later. {_ENABLE_HINT}"
            ) from exc
        if response.status_code == 403:
            raise ZoteroError(f"Zotero's local API is turned off. {_ENABLE_HINT}")
        version = response.headers.get("Zotero-API-Version")
        if version != API_VERSION:
            raise ZoteroError(
                f"This Zotero offers local API version {version or 'unknown'}, but this plugin "
                f"needs version {API_VERSION}. Check for a newer version of the plugin."
            )
        return response

    def _json(self, path: str, **params: str) -> Any:
        """Return the decoded response, or None if Zotero has no such object."""
        response = self._get(path, **params)
        if response.status_code == 404:
            return None
        try:
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPStatusError, ValueError) as exc:
            raise ZoteroError(
                f"Unexpected answer from Zotero (HTTP {response.status_code}) for {path}."
            ) from exc

    def check(self) -> None:
        """Raise ZoteroError unless the local API can be used."""
        self._json("/groups")

    def _item(self, key: str) -> dict[str, Any]:
        item = self._json(f"/items/{key}")
        if item is None:
            if self._json(f"/collections/{key}") is not None:
                raise ZoteroItemError(
                    f"{key} is a collection. Choose individual items from it instead."
                )
            raise ZoteroItemError(
                f"No item {key} in your personal Zotero library "
                "(group libraries are not supported)."
            )
        if item["data"].get("deleted"):
            raise ZoteroItemError(f"{key} is in Zotero's trash.")
        return item

    def _files(self, parent_key: str) -> list[dict[str, Any]]:
        children = self._json(f"/items/{parent_key}/children", itemType="attachment") or []
        return [
            child["data"]
            for child in children
            if child["data"].get("itemType") == "attachment"
            and child["data"].get("linkMode") != "linked_url"
            and not child["data"].get("deleted")
        ]

    def _collections(self, keys: list[str]) -> list[str]:
        if not keys:
            return []
        if self._collection_names is None:
            self._collection_names = {
                c["key"]: _plain(c["data"].get("name")) for c in self._json("/collections") or []
            }
        # Sorted, like the tags: a changed order would look like changed metadata on a re-run.
        return sorted(filter(None, (self._collection_names.get(key) for key in keys)))

    def _metadata(self, item: dict[str, Any]) -> ZoteroMetadata:
        data = item["data"]
        date = item.get("meta", {}).get("parsedDate") or data.get("date") or ""
        year = re.search(r"\b\d{4}\b", str(date))
        fields: dict[str, Any] = {
            "citekey": data.get("citationKey") or _extra_field(data, "Citation Key"),
            "zotero_key": data["key"],
            "title": _plain(
                data.get("title")
                or data.get("caseName")
                or data.get("nameOfAct")
                or data.get("subject")
            )[:MAX_DISPLAY_NAME],
            "authors": _authors(data),
            "year": year[0] if year else None,
            "venue": next((v for f in _VENUE_FIELDS if (v := _plain(data.get(f)))), None),
            "doi": data.get("DOI") or _extra_field(data, "DOI"),
            "url": data.get("url"),
            "collections": self._collections(data.get("collections") or []),
            "tags": sorted({_plain(t.get("tag")) for t in data.get("tags") or []} - {""}),
        }
        try:
            return ZoteroMetadata.model_validate(fields)
        except PydanticValidationError as exc:
            # Libraries contain odd DOIs, URLs, and dates. Those must not block the upload.
            invalid = {str(error["loc"][0]) for error in exc.errors()}
            logger.info("Ignored invalid Zotero fields of %s: %s", data["key"], sorted(invalid))
            return ZoteroMetadata.model_validate(
                {name: value for name, value in fields.items() if name not in invalid}
            )

    def _choose_file(self, key: str) -> dict[str, Any]:
        """Return the only PDF of a regular item, or explain which keys to choose from."""
        files = self._files(key)
        pdfs = [f for f in files if _is_pdf(f)]
        if len(pdfs) == 1:
            return pdfs[0]
        if pdfs:
            raise ZoteroItemError(
                f"{key} has {len(pdfs)} PDFs. Pass the key of the one to upload: {_listing(pdfs)}."
            )
        hint = f" To upload another file, pass its key: {_listing(files)}." if files else ""
        raise ZoteroItemError(f"{key} has no PDF.{hint}")

    def _file_path(self, attachment: dict[str, Any]) -> str:
        key = attachment["key"]
        if attachment.get("linkMode") == "linked_url":
            raise ZoteroItemError(f"{key} is a web link, not a file. Use upload_url_or_markdown.")
        response = self._get(f"/items/{key}/file/view/url")
        path = path_from_file_url(response.text.strip()) if response.is_success else None
        if path is None:
            raise ZoteroItemError(
                f"The file {_filename(attachment)} ({key}) is not available on this computer."
            )
        return path

    def _highlights(self, attachment_key: str) -> str | None:
        # Zotero leaves annotations out of a file's children unless asked for them by type.
        children = self._json(f"/items/{attachment_key}/children", itemType="annotation") or []
        return _format_annotations(
            [
                child["data"]
                for child in children
                if child["data"].get("parentItem") == attachment_key
                and not child["data"].get("deleted")
            ]
        )

    def _notes(self, item_key: str) -> list[tuple[dict[str, Any], str]]:
        """Return the notes attached to an item and their Markdown, oldest first."""
        children = self._json(f"/items/{item_key}/children", itemType="note") or []
        notes = [
            child["data"]
            for child in children
            if child["data"].get("itemType") == "note" and not child["data"].get("deleted")
        ]
        notes.sort(key=lambda note: (str(note.get("dateAdded") or ""), note["key"]))
        texts = ((note, note_to_markdown(str(note.get("note") or ""))) for note in notes)
        return [(note, text) for note, text in texts if text]

    def resolve(
        self,
        key: str,
        *,
        include_highlights: bool = True,
        include_notes: bool = True,
        include_imported_notes: bool = False,
    ) -> ResolvedItem:
        """Build an upload from the key of an item, or of one of its attachments."""
        item = self._item(key)
        kind = item["data"]["itemType"]
        if kind in ("note", "annotation"):
            raise ZoteroItemError(f"{key} is a {kind}. Pass the key of the paper instead.")

        if kind == "attachment":
            attachment = item["data"]
            if parent_key := attachment.get("parentItem"):
                item = self._item(parent_key)
        else:
            attachment = self._choose_file(key)

        path = self._file_path(attachment)
        metadata = self._metadata(item)
        if kind == "attachment" and attachment.get("parentItem"):
            if file_name := _name_among_siblings(attachment, self._files(item["key"])):
                # Files of one paper share its citekey, which would make the second look like a
                # duplicate of the first. A name of its own keeps them apart.
                suffix = f" [{file_name}]"[-MAX_DISPLAY_NAME:]
                name = " — ".join(
                    filter(None, (metadata.citekey or metadata.zotero_key, metadata.title))
                )
                metadata.display_name_override = name[: MAX_DISPLAY_NAME - len(suffix)] + suffix

        sections: list[str | None] = []
        if include_highlights:
            sections.append(self._highlights(attachment["key"]))
        parent = item["data"]
        skipped = 0
        links: dict[str, str] = {}
        for note, text in self._notes(item["key"]):
            for url in find_page_links(text):
                links.setdefault(page_key(url), url)
            if not include_notes:
                continue
            if not include_imported_notes and _is_imported(note, text, parent):
                skipped += 1
            else:
                sections.append(f"### Note\n\n{text}")
        links.pop(page_key(str(parent.get("url") or "")), None)
        return ResolvedItem(
            file_path=path,
            metadata=metadata,
            notes_markdown="\n\n".join(filter(None, sections)) or None,
            page_links=list(links.values()),
            imported_notes_skipped=skipped,
        )


def check_zotero_api() -> tuple[bool, str]:
    """Return whether Zotero's local API can be used, with a message for the user."""
    try:
        with ZoteroLibrary(timeout=3.0) as library:
            library.check()
    except ZoteroError as exc:
        return False, str(exc)
    return True, f"available (version {API_VERSION})"
