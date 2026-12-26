from __future__ import annotations

import csv
import io
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class IngestionLedger:
    """Local SQLite ledger for SHA-256 dedup, bibliography export, and notes bundling."""

    def __init__(self, db_path: Path) -> None:
        self._lock = threading.Lock()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ingested_items (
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
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_ingested_citekey
                ON ingested_items (notebook_name, citekey)
                """
            )

    def find_duplicate(
        self,
        notebook_name: str,
        sha256: str,
        citekey: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ingested_items WHERE notebook_name = ? AND sha256 = ?",
                (notebook_name, sha256),
            ).fetchone()
            if row:
                return {"reason": "sha256", "record": dict(row)}
            if citekey:
                row = self._conn.execute(
                    "SELECT * FROM ingested_items "
                    "WHERE notebook_name = ? AND lower(citekey) = lower(?)",
                    (notebook_name, citekey.strip()),
                ).fetchone()
                if row:
                    return {"reason": "citekey", "record": dict(row)}
        return None

    def record(
        self,
        *,
        notebook_name: str,
        sha256: str,
        display_name: str,
        source_name: str,
        file_path: str,
        mime_type: str,
        size_bytes: int,
        metadata: dict[str, Any],
        notes_markdown: str | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO ingested_items (
                    notebook_name, sha256, citekey, zotero_key, display_name,
                    source_name, file_path, mime_type, size_bytes, title,
                    authors, year, venue, doi, url, collections, tags,
                    notes_markdown, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    notebook_name,
                    sha256,
                    metadata.get("citekey"),
                    metadata.get("zotero_key"),
                    display_name,
                    source_name,
                    file_path,
                    mime_type,
                    size_bytes,
                    metadata.get("title"),
                    json.dumps(metadata.get("authors") or [], ensure_ascii=False),
                    str(metadata["year"]) if metadata.get("year") is not None else None,
                    metadata.get("venue"),
                    metadata.get("doi"),
                    metadata.get("url"),
                    json.dumps(metadata.get("collections") or [], ensure_ascii=False),
                    json.dumps(metadata.get("tags") or [], ensure_ascii=False),
                    notes_markdown,
                    now,
                ),
            )

    def get_all(self, notebook_name: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ingested_items WHERE notebook_name = ? ORDER BY created_at ASC",
                (notebook_name,),
            ).fetchall()
        return [dict(r) for r in rows]


def build_csv_manifest(rows: list[dict[str, Any]]) -> str:
    """Serialize metadata records as a UTF-8 CSV manifest for Gemini Notebook."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "citekey",
            "zotero_key",
            "display_name",
            "authors",
            "year",
            "title",
            "venue",
            "doi",
            "url",
            "collections",
            "tags",
            "source_name",
            "ingested_at",
        ]
    )
    for r in rows:
        writer.writerow(
            [
                r.get("citekey") or "",
                r.get("zotero_key") or "",
                r.get("display_name") or "",
                _join_json_list(r.get("authors")),
                r.get("year") or "",
                r.get("title") or "",
                r.get("venue") or "",
                r.get("doi") or "",
                r.get("url") or "",
                _join_json_list(r.get("collections")),
                _join_json_list(r.get("tags")),
                r.get("source_name") or "",
                r.get("created_at") or "",
            ]
        )
    return buf.getvalue()


def build_notes_bundle(
    entries: list[dict[str, Any]],
    heading: str,
) -> str | None:
    """Bundle multiple Zotero note/annotation entries into one Markdown source."""
    sections: list[str] = []
    for item in entries:
        notes = (item.get("notes_markdown") or "").strip()
        if not notes:
            continue
        ck = item.get("citekey") or item.get("display_name") or "Reference"
        title = item.get("title") or ""
        authors = _join_json_list(item.get("authors"))
        year = item.get("year") or ""
        doi = item.get("doi") or ""

        header_lines = [f"## {ck}" + (f" — {title}" if title else "")]
        meta_parts = [p for p in [authors, str(year), f"DOI: {doi}" if doi else ""] if p]
        if meta_parts:
            header_lines.append("*" + " | ".join(meta_parts) + "*")
        header_lines.append("")
        header_lines.append(notes)
        sections.append("\n".join(header_lines))

    if not sections:
        return None
    return f"# {heading}\n\n" + "\n\n---\n\n".join(sections) + "\n"


def _join_json_list(raw: Any) -> str:
    if isinstance(raw, list):
        return "; ".join(str(x) for x in raw)
    if isinstance(raw, str) and raw.startswith("["):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return "; ".join(str(x) for x in parsed)
        except json.JSONDecodeError:
            pass
    return str(raw or "")
