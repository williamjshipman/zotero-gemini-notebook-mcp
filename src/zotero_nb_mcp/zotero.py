"""Read-only access to the local API of a running Zotero (version 7 or later)."""

from __future__ import annotations

import logging
import os
import re
from typing import Any
from urllib.parse import unquote

import httpx
from pydantic import ValidationError as PydanticValidationError

from .config import MAX_DISPLAY_NAME
from .models import ZoteroBatchItem, ZoteroMetadata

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
_PDF_SORT_INDEX_RE = re.compile(r"(\d+)\|\d+\|\d+")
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
        return path if path.startswith("/") else None
    drive_path = re.fullmatch(r"/*([A-Za-z]:[/\\].*)", path, re.DOTALL)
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


class ZoteroLibrary:
    """Look up files, metadata, and highlights in the user's personal Zotero library."""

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

    def resolve(self, key: str, *, include_highlights: bool = True) -> ZoteroBatchItem:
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
            same_type = [
                f
                for f in self._files(item["key"])
                if f.get("contentType") == attachment.get("contentType")
            ]
            if len(same_type) > 1:
                # Files of one paper share its citekey, which would make the second look like a
                # duplicate of the first. A name of its own keeps them apart.
                suffix = f" [{_filename(attachment)}]"[-MAX_DISPLAY_NAME:]
                name = " — ".join(
                    filter(None, (metadata.citekey or metadata.zotero_key, metadata.title))
                )
                metadata.display_name_override = name[: MAX_DISPLAY_NAME - len(suffix)] + suffix

        notes: str | None = None
        if include_highlights:
            # Zotero leaves annotations out of a file's children unless asked for them by type.
            children = self._json(f"/items/{attachment['key']}/children", itemType="annotation")
            notes = _format_annotations(
                [
                    child["data"]
                    for child in children or []
                    if child["data"].get("parentItem") == attachment["key"]
                    and not child["data"].get("deleted")
                ]
            )
        return ZoteroBatchItem(file_path=path, metadata=metadata, notes_markdown=notes)


def check_zotero_api() -> tuple[bool, str]:
    """Return whether Zotero's local API can be used, with a message for the user."""
    try:
        with ZoteroLibrary(timeout=3.0) as library:
            library.check()
    except ZoteroError as exc:
        return False, str(exc)
    return True, f"available (version {API_VERSION})"
