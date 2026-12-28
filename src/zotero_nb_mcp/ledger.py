from __future__ import annotations

import csv
import io
import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .validation import mime_types_compatible


def _non_empty_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s or None


def _norm_override(val: Any) -> str | None:
    s = _non_empty_str(val)
    if s is None:
        return None
    return " ".join(s.split()).lower()


def _make_item_key(citekey: str | None, zotero_key: str | None) -> str:
    ck = _non_empty_str(citekey)
    if ck:
        return f"ck:{ck.lower()}"
    zk = _non_empty_str(zotero_key)
    if zk:
        return f"zk:{zk.upper()}"
    return ""


def _slot_matches(
    mime_type: str | None,
    display_name_override: str | None,
    row: dict[str, Any],
) -> bool:
    if mime_type and not mime_types_compatible(
        mime_type, row.get("mime_type"), row.get("display_name")
    ):
        return False
    inc_ov = _norm_override(display_name_override)
    row_ov = _norm_override(row.get("display_name_override"))
    if inc_ov is not None:
        return row_ov == inc_ov or _norm_override(row.get("display_name")) == inc_ov
    return row_ov is None


_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS {table} (
    notebook_name TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    item_key TEXT NOT NULL DEFAULT '',
    citekey TEXT,
    zotero_key TEXT,
    display_name TEXT NOT NULL,
    display_name_override TEXT,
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
    PRIMARY KEY (notebook_name, sha256, item_key)
)
"""


class IngestionLedger:
    """Local SQLite ledger for SHA-256 dedup, bibliography export, and notes bundling."""

    def __init__(self, db_path: Path) -> None:
        self._lock = threading.Lock()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute(_CREATE_TABLE_SQL.format(table="ingested_items"))
            self._migrate_if_needed()
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_ingested_citekey
                ON ingested_items (notebook_name, citekey)
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_ingested_zotero_key
                ON ingested_items (notebook_name, zotero_key)
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_ingested_sha256
                ON ingested_items (notebook_name, sha256)
                """
            )

    def _migrate_if_needed(self) -> None:
        cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(ingested_items)").fetchall()
        }
        if "item_key" in cols and "display_name_override" in cols:
            return
        self._conn.execute("DROP TABLE IF EXISTS ingested_items_new")
        self._conn.execute(_CREATE_TABLE_SQL.format(table="ingested_items_new"))
        existing_rows = self._conn.execute("SELECT * FROM ingested_items").fetchall()
        for r in existing_rows:
            d = dict(r)
            item_key = d.get("item_key") if "item_key" in cols else None
            if not isinstance(item_key, str):
                item_key = _make_item_key(d.get("citekey"), d.get("zotero_key"))
            ov = d.get("display_name_override") if "display_name_override" in cols else None
            self._conn.execute(
                """
                INSERT OR REPLACE INTO ingested_items_new (
                    notebook_name, sha256, item_key, citekey, zotero_key,
                    display_name, display_name_override, source_name, file_path,
                    mime_type, size_bytes, title, authors, year, venue, doi,
                    url, collections, tags, notes_markdown, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    d["notebook_name"],
                    d["sha256"],
                    item_key,
                    d.get("citekey"),
                    d.get("zotero_key"),
                    d["display_name"],
                    ov,
                    d["source_name"],
                    d["file_path"],
                    d["mime_type"],
                    d["size_bytes"],
                    d.get("title"),
                    d.get("authors"),
                    d.get("year"),
                    d.get("venue"),
                    d.get("doi"),
                    d.get("url"),
                    d.get("collections"),
                    d.get("tags"),
                    d.get("notes_markdown"),
                    d["created_at"],
                ),
            )
        self._conn.execute("DROP TABLE ingested_items")
        self._conn.execute("ALTER TABLE ingested_items_new RENAME TO ingested_items")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> IngestionLedger:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def find_duplicate(
        self,
        notebook_name: str,
        sha256: str,
        citekey: str | None = None,
        *,
        zotero_key: str | None = None,
        mime_type: str | None = None,
        display_name_override: str | None = None,
        active_source_names: set[str] | None = None,
    ) -> dict[str, Any] | None:
        ck_clean = _non_empty_str(citekey)
        ck_norm = ck_clean.lower() if ck_clean else None
        zk_clean = _non_empty_str(zotero_key)
        zk_norm = zk_clean.upper() if zk_clean else None

        def _filter_active(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            if active_source_names is None:
                return rows
            return [r for r in rows if r["source_name"] in active_source_names]

        with self._lock:
            sha_rows = _filter_active(
                [
                    dict(r)
                    for r in self._conn.execute(
                        "SELECT * FROM ingested_items "
                        "WHERE notebook_name = ? AND sha256 = ? "
                        "ORDER BY created_at DESC",
                        (notebook_name, sha256),
                    ).fetchall()
                ]
            )
            if sha_rows:
                # 1a. Prefer exact logical-item match.
                if ck_norm:
                    for r in sha_rows:
                        r_ck = (_non_empty_str(r.get("citekey")) or "").lower()
                        if r_ck == ck_norm:
                            return {"reason": "sha256", "record": r, "same_item": True}
                    if zk_norm:
                        for r in sha_rows:
                            r_ck = _non_empty_str(r.get("citekey"))
                            r_zk = (_non_empty_str(r.get("zotero_key")) or "").upper()
                            if not r_ck and r_zk == zk_norm:
                                return {"reason": "sha256", "record": r, "same_item": True}
                elif zk_norm:
                    for r in sha_rows:
                        r_ck = _non_empty_str(r.get("citekey"))
                        r_zk = (_non_empty_str(r.get("zotero_key")) or "").upper()
                        if not r_ck and r_zk == zk_norm:
                            return {"reason": "sha256", "record": r, "same_item": True}
                    for r in sha_rows:
                        r_zk = (_non_empty_str(r.get("zotero_key")) or "").upper()
                        if r_zk == zk_norm:
                            return {"reason": "sha256", "record": r, "same_item": True}

                # 1b. Upgrade anonymous stored row to incoming identity.
                for r in sha_rows:
                    if not _non_empty_str(r.get("citekey")) and not _non_empty_str(
                        r.get("zotero_key")
                    ):
                        return {"reason": "sha256", "record": r, "same_item": True}

                # 1c. Incoming has no identifiers; reuse latest matching SHA row.
                if ck_norm is None and zk_norm is None:
                    return {"reason": "sha256", "record": sha_rows[0], "same_item": True}

                # 1d. Different Zotero item sharing the exact same PDF bytes.
                return {"reason": "sha256", "record": sha_rows[0], "same_item": False}

            if ck_norm:
                ck_rows = _filter_active(
                    [
                        dict(r)
                        for r in self._conn.execute(
                            "SELECT * FROM ingested_items "
                            "WHERE notebook_name = ? AND lower(citekey) = lower(?) "
                            "ORDER BY created_at DESC",
                            (notebook_name, ck_clean),
                        ).fetchall()
                    ]
                )
                for r in ck_rows:
                    if _slot_matches(mime_type, display_name_override, r):
                        return {"reason": "citekey", "record": r, "same_item": True}

            if zk_norm:
                zk_rows = _filter_active(
                    [
                        dict(r)
                        for r in self._conn.execute(
                            "SELECT * FROM ingested_items "
                            "WHERE notebook_name = ? AND upper(zotero_key) = upper(?) "
                            "ORDER BY created_at DESC",
                            (notebook_name, zk_clean),
                        ).fetchall()
                    ]
                )
                for r in zk_rows:
                    r_ck = (_non_empty_str(r.get("citekey")) or "").lower()
                    if ck_norm and r_ck and r_ck != ck_norm:
                        continue
                    if _slot_matches(mime_type, display_name_override, r):
                        return {"reason": "zotero_key", "record": r, "same_item": True}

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
        supersede_citekey: bool = False,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        citekey_clean = _non_empty_str(metadata.get("citekey"))
        zotero_key_raw = _non_empty_str(metadata.get("zotero_key"))
        zotero_key_clean = zotero_key_raw.upper() if zotero_key_raw else None
        item_key = _make_item_key(citekey_clean, zotero_key_clean)
        override_clean = _non_empty_str(metadata.get("display_name_override"))

        def _non_empty_list(val: Any) -> list[Any] | None:
            if isinstance(val, list) and len(val) > 0:
                return val
            return None

        with self._lock, self._conn:
            existing_row = self._conn.execute(
                "SELECT * FROM ingested_items "
                "WHERE notebook_name = ? AND sha256 = ? AND item_key = ?",
                (notebook_name, sha256, item_key),
            ).fetchone()
            existing = dict(existing_row) if existing_row else None

            rows_to_delete: list[tuple[str, str]] = []
            upgrade_rows: list[dict[str, Any]] = []
            if item_key != "":
                anon_row = self._conn.execute(
                    "SELECT * FROM ingested_items "
                    "WHERE notebook_name = ? AND sha256 = ? AND item_key = ''",
                    (notebook_name, sha256),
                ).fetchone()
                if anon_row is not None:
                    d = dict(anon_row)
                    upgrade_rows.append(d)
                    rows_to_delete.append((d["sha256"], d["item_key"]))

            if item_key.startswith("ck:") and zotero_key_clean:
                zk_row = self._conn.execute(
                    "SELECT * FROM ingested_items "
                    "WHERE notebook_name = ? AND sha256 = ? AND item_key = ? "
                    "AND (citekey IS NULL OR trim(citekey) = '')",
                    (notebook_name, sha256, f"zk:{zotero_key_clean}"),
                ).fetchone()
                if zk_row is not None:
                    d = dict(zk_row)
                    upgrade_rows.append(d)
                    rows_to_delete.append((d["sha256"], d["item_key"]))

            prior_slot_rows: list[dict[str, Any]] = []
            if supersede_citekey and (citekey_clean or zotero_key_clean):
                candidates: dict[tuple[str, str], dict[str, Any]] = {}
                if citekey_clean:
                    for r in self._conn.execute(
                        "SELECT * FROM ingested_items "
                        "WHERE notebook_name = ? AND lower(citekey) = lower(?) AND sha256 != ? "
                        "ORDER BY created_at DESC",
                        (notebook_name, citekey_clean, sha256),
                    ).fetchall():
                        d = dict(r)
                        candidates[(d["sha256"], d["item_key"])] = d
                if zotero_key_clean:
                    for r in self._conn.execute(
                        "SELECT * FROM ingested_items "
                        "WHERE notebook_name = ? AND upper(zotero_key) = upper(?) "
                        "AND (citekey IS NULL OR trim(citekey) = '') AND sha256 != ? "
                        "ORDER BY created_at DESC",
                        (notebook_name, zotero_key_clean, sha256),
                    ).fetchall():
                        d = dict(r)
                        candidates[(d["sha256"], d["item_key"])] = d

                for key, d in candidates.items():
                    if _slot_matches(mime_type, override_clean, d):
                        prior_slot_rows.append(d)
                        rows_to_delete.append(key)

            sources_to_merge: list[dict[str, Any]] = []
            if existing is not None:
                sources_to_merge.append(existing)
            sources_to_merge.extend(upgrade_rows)
            sources_to_merge.extend(prior_slot_rows)

            def _pick_str(new_val: Any, col: str) -> str | None:
                cleaned = _non_empty_str(new_val)
                if cleaned is not None:
                    return cleaned
                for row in sources_to_merge:
                    prev = _non_empty_str(row.get(col))
                    if prev is not None:
                        return prev
                return None

            def _pick_json_list(new_val: Any, col: str) -> str:
                lst = _non_empty_list(new_val)
                if lst is not None:
                    return json.dumps(lst, ensure_ascii=False)
                for row in sources_to_merge:
                    raw = row.get(col)
                    if isinstance(raw, str) and raw.strip() and raw.strip() != "[]":
                        return raw
                return "[]"

            merged_citekey = _pick_str(citekey_clean, "citekey")
            merged_zotero_key = _pick_str(zotero_key_clean, "zotero_key")
            merged_override = _pick_str(override_clean, "display_name_override")
            merged_title = _pick_str(metadata.get("title"), "title")
            merged_authors = _pick_json_list(metadata.get("authors"), "authors")
            merged_year = _pick_str(metadata.get("year"), "year")
            merged_venue = _pick_str(metadata.get("venue"), "venue")
            merged_doi = _pick_str(metadata.get("doi"), "doi")
            merged_url = _pick_str(metadata.get("url"), "url")
            merged_collections = _pick_json_list(metadata.get("collections"), "collections")
            merged_tags = _pick_json_list(metadata.get("tags"), "tags")
            merged_notes = _pick_str(notes_markdown, "notes_markdown")

            for del_sha, del_item_key in set(rows_to_delete):
                self._conn.execute(
                    "DELETE FROM ingested_items "
                    "WHERE notebook_name = ? AND sha256 = ? AND item_key = ?",
                    (notebook_name, del_sha, del_item_key),
                )

            self._conn.execute(
                """
                INSERT OR REPLACE INTO ingested_items (
                    notebook_name, sha256, item_key, citekey, zotero_key,
                    display_name, display_name_override, source_name, file_path,
                    mime_type, size_bytes, title, authors, year, venue, doi,
                    url, collections, tags, notes_markdown, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    notebook_name,
                    sha256,
                    item_key,
                    merged_citekey,
                    merged_zotero_key,
                    display_name,
                    merged_override,
                    source_name,
                    file_path,
                    mime_type,
                    size_bytes,
                    merged_title,
                    merged_authors,
                    merged_year,
                    merged_venue,
                    merged_doi,
                    merged_url,
                    merged_collections,
                    merged_tags,
                    merged_notes,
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
