"""
database.py — SQLite operations for the Discogs Label Tool.

Schema overview:
  releases    — Core release data from Discogs (auto-populated, refreshed on sync)
  pricing     — Market price cache (refreshed independently, stale-aware)
  user_data   — User-set price + notes per record (preserved across syncs)
  sync_log    — Audit trail for all sync operations
"""

import sqlite3
import json
from pathlib import Path
from typing import Optional, List, Dict, Any
from datetime import datetime, timedelta

from .models import Release, Pricing, UserData


# ── Schema ────────────────────────────────────────────────────────────────────

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS releases (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    discogs_id          INTEGER UNIQUE NOT NULL,
    instance_id         INTEGER,
    title               TEXT NOT NULL,
    artist              TEXT,
    year                INTEGER,
    genres              TEXT,   -- JSON array, e.g. '["Rock", "Jazz"]'
    styles              TEXT,   -- JSON array
    formats             TEXT,   -- JSON array
    record_label        TEXT,
    catalogue_number    TEXT,
    discogs_url         TEXT,
    cover_image_url     TEXT,
    date_added          TEXT,
    created_at          DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at          DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS pricing (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    discogs_id      INTEGER NOT NULL UNIQUE,
    lowest_price    REAL,
    median_price    REAL,
    highest_price   REAL,
    num_for_sale    INTEGER,
    currency        TEXT DEFAULT 'USD',
    last_fetched    DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (discogs_id) REFERENCES releases(discogs_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS user_data (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    discogs_id      INTEGER NOT NULL UNIQUE,
    user_price      REAL,       -- The price that appears on the printed label
    notes           TEXT,       -- Free text printed on the label
    condition_grade TEXT,       -- e.g. "VG+", "NM"
    last_printed    DATETIME,
    print_count     INTEGER DEFAULT 0,
    created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (discogs_id) REFERENCES releases(discogs_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sync_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    sync_type       TEXT NOT NULL,      -- 'collection' | 'pricing'
    status          TEXT NOT NULL,      -- 'success' | 'partial' | 'failed'
    records_synced  INTEGER DEFAULT 0,
    error_message   TEXT,
    started_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
    completed_at    DATETIME
);

-- Indexes for fast lookups used by the label UI
CREATE INDEX IF NOT EXISTS idx_releases_discogs_id  ON releases(discogs_id);
CREATE INDEX IF NOT EXISTS idx_releases_artist      ON releases(artist COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_releases_title       ON releases(title COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_pricing_last_fetched ON pricing(last_fetched);
CREATE INDEX IF NOT EXISTS idx_pricing_discogs_id   ON pricing(discogs_id);
"""


# ── Database class ─────────────────────────────────────────────────────────────

class Database:

    def __init__(self, db_path: str = "data/collection.db"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row   # rows behave like dicts
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self):
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    # ── Helpers ───────────────────────────────────────────────────────────────

    @staticmethod
    def _json_list(value) -> str:
        """Encode a list (or comma-string) to JSON for storage."""
        if isinstance(value, list):
            return json.dumps(value)
        return json.dumps([value] if value else [])

    @staticmethod
    def _parse_json_list(value: Optional[str]) -> List[str]:
        if not value:
            return []
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return []

    @staticmethod
    def _row_to_dict(row) -> Dict[str, Any]:
        return dict(row) if row else {}

    # ── Releases ──────────────────────────────────────────────────────────────

    def upsert_release(self, release: Release):
        """Insert or update a release. Preserves user_data on update."""
        sql = """
            INSERT INTO releases
                (discogs_id, instance_id, title, artist, year,
                 genres, styles, formats, record_label, catalogue_number,
                 discogs_url, cover_image_url, date_added, updated_at)
            VALUES
                (:discogs_id, :instance_id, :title, :artist, :year,
                 :genres, :styles, :formats, :record_label, :catalogue_number,
                 :discogs_url, :cover_image_url, :date_added, CURRENT_TIMESTAMP)
            ON CONFLICT(discogs_id) DO UPDATE SET
                instance_id      = excluded.instance_id,
                title            = excluded.title,
                artist           = excluded.artist,
                year             = excluded.year,
                genres           = excluded.genres,
                styles           = excluded.styles,
                formats          = excluded.formats,
                record_label     = excluded.record_label,
                catalogue_number = excluded.catalogue_number,
                discogs_url      = excluded.discogs_url,
                cover_image_url  = excluded.cover_image_url,
                date_added       = excluded.date_added,
                updated_at       = CURRENT_TIMESTAMP
        """
        with self._connect() as conn:
            conn.execute(sql, {
                "discogs_id":       release.discogs_id,
                "instance_id":      release.instance_id,
                "title":            release.title,
                "artist":           release.artist,
                "year":             release.year,
                "genres":           self._json_list(release.genres),
                "styles":           self._json_list(release.styles),
                "formats":          self._json_list(release.formats),
                "record_label":     release.record_label,
                "catalogue_number": release.catalogue_number,
                "discogs_url":      release.discogs_url,
                "cover_image_url":  release.cover_image_url,
                "date_added":       release.date_added,
            })
            # Ensure a user_data row exists (first time only)
            conn.execute(
                "INSERT OR IGNORE INTO user_data (discogs_id) VALUES (?)",
                (release.discogs_id,)
            )

    def get_all_discogs_ids(self) -> set:
        with self._connect() as conn:
            rows = conn.execute("SELECT discogs_id FROM releases").fetchall()
        return {row["discogs_id"] for row in rows}

    def get_release(self, discogs_id: int) -> Optional[Dict]:
        """Get a release with its pricing and user data joined."""
        sql = """
            SELECT r.*,
                   p.lowest_price, p.median_price, p.highest_price,
                   p.num_for_sale, p.currency, p.last_fetched,
                   u.user_price, u.notes, u.condition_grade,
                   u.last_printed, u.print_count
            FROM releases r
            LEFT JOIN pricing  p ON p.discogs_id = r.discogs_id
            LEFT JOIN user_data u ON u.discogs_id = r.discogs_id
            WHERE r.discogs_id = ?
        """
        with self._connect() as conn:
            row = conn.execute(sql, (discogs_id,)).fetchone()
        if not row:
            return None
        d = self._row_to_dict(row)
        d["genres"] = self._parse_json_list(d.get("genres"))
        d["styles"] = self._parse_json_list(d.get("styles"))
        d["formats"] = self._parse_json_list(d.get("formats"))
        return d

    # ── Pricing ───────────────────────────────────────────────────────────────

    def upsert_pricing(self, pricing: Pricing):
        sql = """
            INSERT INTO pricing
                (discogs_id, lowest_price, median_price, highest_price,
                 num_for_sale, currency, last_fetched)
            VALUES
                (:discogs_id, :lowest_price, :median_price, :highest_price,
                 :num_for_sale, :currency, CURRENT_TIMESTAMP)
            ON CONFLICT(discogs_id) DO UPDATE SET
                lowest_price  = excluded.lowest_price,
                median_price  = excluded.median_price,
                highest_price = excluded.highest_price,
                num_for_sale  = excluded.num_for_sale,
                currency      = excluded.currency,
                last_fetched  = CURRENT_TIMESTAMP
        """
        with self._connect() as conn:
            conn.execute(sql, {
                "discogs_id":   pricing.discogs_id,
                "lowest_price": pricing.lowest_price,
                "median_price": pricing.median_price,
                "highest_price": pricing.highest_price,
                "num_for_sale": pricing.num_for_sale,
                "currency":     pricing.currency,
            })

    def get_ids_needing_pricing(self, stale_days: int = 7) -> List[int]:
        """
        Returns discogs_ids that either:
          - have no pricing row at all, or
          - have pricing older than stale_days
        """
        cutoff = datetime.utcnow() - timedelta(days=stale_days)
        sql = """
            SELECT r.discogs_id
            FROM releases r
            LEFT JOIN pricing p ON p.discogs_id = r.discogs_id
            WHERE p.discogs_id IS NULL
               OR p.last_fetched < :cutoff
            ORDER BY r.date_added DESC
        """
        with self._connect() as conn:
            rows = conn.execute(sql, {"cutoff": cutoff.isoformat()}).fetchall()
        return [row["discogs_id"] for row in rows]

    # ── User data ─────────────────────────────────────────────────────────────

    def set_user_price(self, discogs_id: int, price: Optional[float]):
        with self._connect() as conn:
            conn.execute(
                "UPDATE user_data SET user_price = ?, updated_at = CURRENT_TIMESTAMP WHERE discogs_id = ?",
                (price, discogs_id)
            )

    def set_notes(self, discogs_id: int, notes: str):
        with self._connect() as conn:
            conn.execute(
                "UPDATE user_data SET notes = ?, updated_at = CURRENT_TIMESTAMP WHERE discogs_id = ?",
                (notes, discogs_id)
            )

    # ── Search ────────────────────────────────────────────────────────────────

    def search(self, query: str, limit: int = 50) -> List[Dict]:
        """Full-text search across title, artist, genre, label."""
        like = f"%{query}%"
        sql = """
            SELECT r.discogs_id, r.title, r.artist, r.year,
                   r.genres, r.formats, r.record_label,
                   p.lowest_price, p.median_price, p.highest_price,
                   u.user_price, u.notes
            FROM releases r
            LEFT JOIN pricing   p ON p.discogs_id = r.discogs_id
            LEFT JOIN user_data u ON u.discogs_id = r.discogs_id
            WHERE r.title  LIKE :q COLLATE NOCASE
               OR r.artist LIKE :q COLLATE NOCASE
               OR r.genres LIKE :q COLLATE NOCASE
               OR r.record_label LIKE :q COLLATE NOCASE
            ORDER BY r.artist, r.title
            LIMIT :limit
        """
        with self._connect() as conn:
            rows = conn.execute(sql, {"q": like, "limit": limit}).fetchall()
        results = []
        for row in rows:
            d = self._row_to_dict(row)
            d["genres"] = self._parse_json_list(d.get("genres"))
            results.append(d)
        return results

    def list_all(self, order_by: str = "artist", limit: int = 500, offset: int = 0) -> List[Dict]:
        allowed = {"artist", "title", "year", "date_added"}
        if order_by not in allowed:
            order_by = "artist"
        sql = f"""
            SELECT r.discogs_id, r.title, r.artist, r.year,
                   r.genres, r.formats, r.record_label, r.date_added,
                   p.lowest_price, p.median_price, p.highest_price,
                   u.user_price, u.notes
            FROM releases r
            LEFT JOIN pricing   p ON p.discogs_id = r.discogs_id
            LEFT JOIN user_data u ON u.discogs_id = r.discogs_id
            ORDER BY r.{order_by} COLLATE NOCASE
            LIMIT ? OFFSET ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (limit, offset)).fetchall()
        results = []
        for row in rows:
            d = self._row_to_dict(row)
            d["genres"] = self._parse_json_list(d.get("genres"))
            results.append(d)
        return results

    # ── Sync log ──────────────────────────────────────────────────────────────

    def log_sync_start(self, sync_type: str) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO sync_log (sync_type, status) VALUES (?, 'running')",
                (sync_type,)
            )
        return cursor.lastrowid

    def log_sync_complete(self, log_id: int, records_synced: int,
                          status: str = "success", error: str = None):
        with self._connect() as conn:
            conn.execute("""
                UPDATE sync_log
                SET status = ?, records_synced = ?, error_message = ?,
                    completed_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (status, records_synced, error, log_id))

    def get_last_sync(self, sync_type: str) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute("""
                SELECT completed_at FROM sync_log
                WHERE sync_type = ? AND status = 'success'
                ORDER BY completed_at DESC LIMIT 1
            """, (sync_type,)).fetchone()
        return row["completed_at"] if row else None

    # ── Stats ─────────────────────────────────────────────────────────────────

    def get_stats(self) -> Dict:
        cutoff = (datetime.utcnow() - timedelta(days=7)).isoformat()
        with self._connect() as conn:
            total     = conn.execute("SELECT COUNT(*) FROM releases").fetchone()[0]
            w_pricing = conn.execute("SELECT COUNT(*) FROM pricing").fetchone()[0]
            stale     = conn.execute(
                "SELECT COUNT(*) FROM pricing WHERE last_fetched < ?", (cutoff,)
            ).fetchone()[0]
            no_price  = total - w_pricing
        return {
            "total_releases":       total,
            "with_pricing":         w_pricing,
            "stale_pricing":        stale,
            "missing_pricing":      no_price,
            "last_collection_sync": self.get_last_sync("collection"),
            "last_pricing_sync":    self.get_last_sync("pricing"),
        }
