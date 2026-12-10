"""
database.py — SQLite connection management, schema init, and query helpers.

All functions accept an optional `conn` parameter so callers can share a
connection across multiple operations (useful for batch inserts).
"""

import json
import sqlite3
import os
from pathlib import Path
from config import Config


# ── Connection ────────────────────────────────────────────────────────────────

def get_connection() -> sqlite3.Connection:
    """Open and return a database connection with row_factory set."""
    db_path = Path(Config.DATABASE_PATH)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row       # Rows behave like dicts
    conn.execute("PRAGMA journal_mode=WAL")   # Better concurrent read performance
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    """Create all tables from schema.sql if they don't already exist."""
    schema_path = Path(__file__).parent / "schema.sql"
    with open(schema_path, "r") as f:
        schema_sql = f.read()

    conn = get_connection()
    try:
        conn.executescript(schema_sql)
        _migrate(conn)
        conn.commit()
        print(f"[DB] Initialised at {Config.DATABASE_PATH}")
    finally:
        conn.close()


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a table already exists (CREATE TABLE IF
    NOT EXISTS won't touch existing databases)."""
    for table, column, ddl in [
        ("releases",    "media_condition", "ALTER TABLE releases ADD COLUMN media_condition TEXT"),
        ("print_queue", "media_condition", "ALTER TABLE print_queue ADD COLUMN media_condition TEXT"),
        ("releases",    "removed_at",      "ALTER TABLE releases ADD COLUMN removed_at TEXT"),
    ]:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(ddl)
            print(f"[DB] Migrated: added {table}.{column}")
    # Created here, not in schema.sql: on an existing database schema.sql runs
    # before the column above exists, and the index would fail.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_releases_removed ON releases(removed_at)")


def close_interrupted_jobs(conn: sqlite3.Connection) -> int:
    """
    Mark sync/pricing runs left as 'running' by a previous app process as
    errors. Jobs run in-process, so at startup nothing can still be running.
    """
    cur = conn.execute("""
        UPDATE sync_log
        SET status = 'error',
            error_message = 'Interrupted — the app stopped before this job finished',
            completed_at = datetime('now')
        WHERE status = 'running'
    """)
    conn.commit()
    return cur.rowcount


# ── App settings ──────────────────────────────────────────────────────────────

def get_setting(conn: sqlite3.Connection, key: str,
                default: str | None = None) -> str | None:
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = ?", (key,)
    ).fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("""
        INSERT INTO app_settings (key, value, updated_at)
        VALUES (?, ?, datetime('now'))
        ON CONFLICT(key) DO UPDATE SET
            value = excluded.value, updated_at = datetime('now')
    """, (key, value))
    conn.commit()


# ── Release queries ───────────────────────────────────────────────────────────

def upsert_release(conn: sqlite3.Connection, release: dict) -> None:
    """
    Insert or update a release record, keyed on release id.
    The upsert clause only covers id conflicts — a row holding this
    instance_id under a different release id (e.g. after a Discogs release
    merge) would still trip the UNIQUE(instance_id) constraint, so clear it
    first.
    """
    conn.execute(
        "DELETE FROM releases WHERE instance_id = :instance_id AND id != :id",
        release
    )
    conn.execute("""
        INSERT INTO releases (
            id, instance_id, title, artist, year,
            genres, styles, formats, label, catalog_number,
            thumb_url, discogs_url, folder_id, date_added, rating,
            media_condition, updated_at
        ) VALUES (
            :id, :instance_id, :title, :artist, :year,
            :genres, :styles, :formats, :label, :catalog_number,
            :thumb_url, :discogs_url, :folder_id, :date_added, :rating,
            :media_condition, datetime('now')
        )
        ON CONFLICT(id) DO UPDATE SET
            instance_id    = excluded.instance_id,
            title          = excluded.title,
            artist         = excluded.artist,
            year           = excluded.year,
            genres         = excluded.genres,
            styles         = excluded.styles,
            formats        = excluded.formats,
            label          = excluded.label,
            catalog_number = excluded.catalog_number,
            thumb_url      = excluded.thumb_url,
            discogs_url    = excluded.discogs_url,
            folder_id      = excluded.folder_id,
            date_added     = excluded.date_added,
            rating         = excluded.rating,
            media_condition = excluded.media_condition,
            removed_at     = NULL,          -- back in the collection
            updated_at     = datetime('now')
    """, release)


def mark_removed_releases(conn: sqlite3.Connection, seen_ids: set[int]) -> int:
    """
    After a complete full sync, flag releases no longer in the Discogs
    collection (sold, traded, deleted). Soft delete: the row and its print
    history stay, so the Sold / Removed view can show what it was labelled at.
    Returns how many were newly flagged.
    """
    if not seen_ids:
        return 0  # never wipe the whole collection on an empty/odd response
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _seen (id INTEGER PRIMARY KEY)")
    conn.execute("DELETE FROM _seen")
    conn.executemany("INSERT OR IGNORE INTO _seen (id) VALUES (?)", [(i,) for i in seen_ids])
    cur = conn.execute("""
        UPDATE releases SET removed_at = datetime('now')
        WHERE removed_at IS NULL AND id NOT IN (SELECT id FROM _seen)
    """)
    conn.execute("DELETE FROM _seen")
    conn.commit()
    return cur.rowcount


def get_releases(conn: sqlite3.Connection,
                 search: str = "",
                 page: int = 1,
                 per_page: int = 50,
                 removed: bool = False) -> dict:
    """
    Return a paginated, optionally filtered list of releases with pricing.
    removed=False → releases currently in the collection (newest added first);
    removed=True  → sold/removed releases (most recently removed first), each
    with its most recent printed label price.
    """
    offset = (page - 1) * per_page

    clauses = ["r.removed_at IS NOT NULL" if removed else "r.removed_at IS NULL"]
    params: list = []
    if search:
        like = f"%{search}%"
        clauses.append("(r.title LIKE ? OR r.artist LIKE ? OR r.genres LIKE ?)")
        params += [like, like, like]
    where = "WHERE " + " AND ".join(clauses)
    order = "r.removed_at DESC, r.date_added DESC" if removed else "r.date_added DESC"

    count_row = conn.execute(
        f"SELECT COUNT(*) as total FROM releases r {where}", params
    ).fetchone()
    total = count_row["total"]

    rows = conn.execute(f"""
        SELECT
            r.*,
            p.lowest_price,
            p.num_for_sale,
            p.currency,
            p.fetched_at AS price_fetched_at,
            lp.user_price AS last_label_price,
            lp.printed_at AS last_printed_at
        FROM releases r
        LEFT JOIN pricing_cache p ON p.release_id = r.id
        LEFT JOIN (
            -- Most recent printed label per release
            SELECT release_id, user_price, printed_at,
                   ROW_NUMBER() OVER (PARTITION BY release_id
                                      ORDER BY printed_at DESC, id DESC) AS rn
            FROM print_queue WHERE status = 'printed'
        ) lp ON lp.release_id = r.id AND lp.rn = 1
        {where}
        ORDER BY {order}
        LIMIT ? OFFSET ?
    """, params + [per_page, offset]).fetchall()

    return {
        "releases": [dict(r) for r in rows],
        "total":    total,
        "page":     page,
        "per_page": per_page,
        "pages":    max(1, -(-total // per_page)),  # ceiling division
    }


def get_release_by_id(conn: sqlite3.Connection, release_id: int) -> dict | None:
    """Fetch a single release with its cached pricing."""
    row = conn.execute("""
        SELECT r.*, p.lowest_price, p.num_for_sale, p.currency, p.fetched_at
        FROM releases r
        LEFT JOIN pricing_cache p ON p.release_id = r.id
        WHERE r.id = ?
    """, (release_id,)).fetchone()
    return dict(row) if row else None


def get_most_recent_date_added(conn: sqlite3.Connection) -> str | None:
    """Return the most recent date_added in the collection (for incremental sync)."""
    row = conn.execute(
        "SELECT MAX(date_added) as latest FROM releases"
    ).fetchone()
    return row["latest"] if row else None


def get_collection_stats(conn: sqlite3.Connection) -> dict:
    """Summary stats for the dashboard."""
    stats = conn.execute("""
        SELECT
            COUNT(*)                                  AS total_records,
            COUNT(DISTINCT artist)                    AS total_artists,
            COUNT(p.release_id)                       AS records_with_pricing,
            MIN(NULLIF(r.year, 0))                    AS earliest_year,
            MAX(r.year)                               AS latest_year
        FROM releases r
        LEFT JOIN pricing_cache p ON p.release_id = r.id
        WHERE r.removed_at IS NULL
    """).fetchone()
    result = dict(stats) if stats else {}
    result["removed_records"] = conn.execute(
        "SELECT COUNT(*) FROM releases WHERE removed_at IS NOT NULL").fetchone()[0]
    return result


# ── Pricing cache queries ─────────────────────────────────────────────────────

def upsert_pricing(conn: sqlite3.Connection, pricing: dict) -> None:
    """Insert or update a pricing cache entry."""
    conn.execute("""
        INSERT INTO pricing_cache (release_id, lowest_price, num_for_sale, currency, fetched_at)
        VALUES (:release_id, :lowest_price, :num_for_sale, :currency, datetime('now'))
        ON CONFLICT(release_id) DO UPDATE SET
            lowest_price  = excluded.lowest_price,
            num_for_sale  = excluded.num_for_sale,
            currency      = excluded.currency,
            fetched_at    = datetime('now')
    """, pricing)


def get_stale_release_ids(conn: sqlite3.Connection, ttl_hours: int,
                          currency: str) -> list[int]:
    """
    Return IDs of in-collection releases whose pricing is missing, older than
    ttl_hours, or cached in a different currency (the user switched currency —
    an AUD figure must not pre-fill as a ¥ price). Sold/removed releases are
    skipped: no point spending API calls on them.
    """
    rows = conn.execute("""
        SELECT r.id
        FROM releases r
        LEFT JOIN pricing_cache p ON p.release_id = r.id
        WHERE r.removed_at IS NULL
          AND (p.release_id IS NULL
               OR p.fetched_at < datetime('now', ? || ' hours')
               OR p.currency IS NOT ?)
        ORDER BY p.fetched_at ASC
    """, (f"-{ttl_hours}", currency)).fetchall()
    return [r["id"] for r in rows]


# ── Sync log queries ──────────────────────────────────────────────────────────

def start_sync_log(conn: sqlite3.Connection, sync_type: str) -> int:
    """Create a new sync log entry and return its ID."""
    cur = conn.execute(
        "INSERT INTO sync_log (type, status) VALUES (?, 'running')",
        (sync_type,)
    )
    conn.commit()
    return cur.lastrowid


def update_sync_log(conn: sqlite3.Connection,
                    log_id: int,
                    synced: int,
                    total: int,
                    status: str = "running",
                    error: str = None) -> None:
    conn.execute("""
        UPDATE sync_log
        SET status         = ?,
            synced_records = ?,
            total_records  = ?,
            error_message  = ?,
            completed_at   = CASE WHEN ? IN ('complete', 'error') THEN datetime('now') ELSE NULL END
        WHERE id = ?
    """, (status, synced, total, error, status, log_id))
    conn.commit()


def get_last_sync(conn: sqlite3.Connection, sync_type: str = None) -> dict | None:
    """Return the most recent completed sync entry."""
    if sync_type:
        row = conn.execute("""
            SELECT * FROM sync_log
            WHERE type = ? AND status = 'complete'
            ORDER BY completed_at DESC LIMIT 1
        """, (sync_type,)).fetchone()
    else:
        row = conn.execute("""
            SELECT * FROM sync_log
            WHERE status = 'complete'
            ORDER BY completed_at DESC LIMIT 1
        """).fetchone()
    return dict(row) if row else None


# ── Label template queries (Phase 2) ─────────────────────────────────────────

def get_templates(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM label_templates ORDER BY is_default DESC, name ASC"
    ).fetchall()
    return [dict(r) for r in rows]


def get_template_by_id(conn: sqlite3.Connection, template_id: int) -> dict | None:
    row = conn.execute(
        "SELECT * FROM label_templates WHERE id = ?", (template_id,)
    ).fetchone()
    return dict(row) if row else None


def get_default_template(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute(
        "SELECT * FROM label_templates WHERE is_default = 1 LIMIT 1"
    ).fetchone()
    if not row:
        row = conn.execute(
            "SELECT * FROM label_templates ORDER BY id ASC LIMIT 1"
        ).fetchone()
    return dict(row) if row else None


def create_template(conn: sqlite3.Connection, name: str, config: dict,
                    is_default: bool = False) -> int:
    if is_default:
        conn.execute("UPDATE label_templates SET is_default = 0")
    cur = conn.execute(
        "INSERT INTO label_templates (name, config, is_default) VALUES (?, ?, ?)",
        (name, json.dumps(config), 1 if is_default else 0)
    )
    conn.commit()
    return cur.lastrowid


def update_template(conn: sqlite3.Connection, template_id: int,
                    name: str, config: dict) -> bool:
    cur = conn.execute(
        "UPDATE label_templates SET name = ?, config = ? WHERE id = ?",
        (name, json.dumps(config), template_id)
    )
    conn.commit()
    return cur.rowcount > 0


def set_default_template(conn: sqlite3.Connection, template_id: int) -> bool:
    conn.execute("UPDATE label_templates SET is_default = 0")
    cur = conn.execute(
        "UPDATE label_templates SET is_default = 1 WHERE id = ?", (template_id,)
    )
    conn.commit()
    return cur.rowcount > 0


def delete_template(conn: sqlite3.Connection, template_id: int) -> bool:
    # Queue items (including printed history) reference templates; detach them
    # first or the FK constraint blocks the delete.
    conn.execute(
        "UPDATE print_queue SET template_id = NULL WHERE template_id = ?",
        (template_id,)
    )
    cur = conn.execute(
        "DELETE FROM label_templates WHERE id = ?", (template_id,)
    )
    conn.commit()
    return cur.rowcount > 0


def seed_default_template(conn: sqlite3.Connection) -> None:
    """Create the default 50×50mm template if the table is empty."""
    count = conn.execute("SELECT COUNT(*) AS c FROM label_templates").fetchone()["c"]
    if count == 0:
        default_config = {
            "show_price": True, "show_qr": True, "show_genre": True,
            "show_year": False, "show_notes": True, "show_label": False,
            "show_grade": False,
            "label_width_mm": 50, "label_height_mm": 50,
        }
        conn.execute(
            "INSERT INTO label_templates (name, config, is_default) VALUES (?, ?, 1)",
            ("Default 50×50", json.dumps(default_config))
        )
        conn.commit()


# ── Print queue queries (Phase 2) ─────────────────────────────────────────────

def get_queue(conn: sqlite3.Connection, status: str = "pending") -> list[dict]:
    rows = conn.execute("""
        SELECT pq.*, r.title, r.artist, r.genres, r.year, r.label,
               r.catalog_number, r.discogs_url, r.thumb_url,
               r.media_condition AS release_media_condition,
               lt.name AS template_name, lt.config AS template_config
        FROM print_queue pq
        JOIN releases r ON r.id = pq.release_id
        LEFT JOIN label_templates lt ON lt.id = pq.template_id
        WHERE pq.status = ?
        ORDER BY pq.created_at ASC
    """, (status,)).fetchall()
    items = []
    for r in rows:
        item = dict(r)
        # NULL = grade never chosen for this print job (e.g. bulk add) — fall
        # back to the grade synced from Discogs. '' = explicitly cleared.
        if item.get("media_condition") is None:
            item["media_condition"] = item.get("release_media_condition")
        items.append(item)
    return items


def add_to_queue(conn: sqlite3.Connection, release_id: int,
                 user_price: float | None, template_id: int | None,
                 user_notes: str | None,
                 media_condition: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO print_queue (release_id, user_price, template_id, user_notes, media_condition) VALUES (?, ?, ?, ?, ?)",
        (release_id, user_price, template_id, user_notes or "", media_condition)
    )
    conn.commit()
    return cur.lastrowid


def remove_from_queue(conn: sqlite3.Connection, item_id: int) -> bool:
    cur = conn.execute("DELETE FROM print_queue WHERE id = ?", (item_id,))
    conn.commit()
    return cur.rowcount > 0


def clear_queue(conn: sqlite3.Connection, status: str = "pending") -> int:
    cur = conn.execute("DELETE FROM print_queue WHERE status = ?", (status,))
    conn.commit()
    return cur.rowcount


def mark_printed(conn: sqlite3.Connection, item_ids: list[int]) -> None:
    for item_id in item_ids:
        conn.execute(
            "UPDATE print_queue SET status = 'printed', printed_at = datetime('now') WHERE id = ?",
            (item_id,)
        )
    conn.commit()


def get_queue_stats(conn: sqlite3.Connection) -> dict:
    row = conn.execute("""
        SELECT
            COUNT(CASE WHEN status = 'pending' THEN 1 END) AS pending,
            COUNT(CASE WHEN status = 'printed' THEN 1 END) AS printed,
            COUNT(*) AS total
        FROM print_queue
    """).fetchone()
    return dict(row) if row else {"pending": 0, "printed": 0, "total": 0}
