-- ============================================================
-- Discogs Label Tool — Database Schema
-- Phase 1: releases, pricing_cache, sync_log
-- Phase 2+: label_templates, print_queue (schema defined now)
-- ============================================================

-- ── Core collection ──────────────────────────────────────────
CREATE TABLE IF NOT EXISTS releases (
    -- IDs
    id              INTEGER PRIMARY KEY,    -- Discogs release ID
    instance_id     INTEGER UNIQUE NOT NULL, -- Unique per collection entry

    -- Core metadata (from Discogs basic_information)
    title           TEXT NOT NULL,
    artist          TEXT,                   -- Primary artist name
    year            INTEGER,
    genres          TEXT,                   -- JSON array e.g. '["Rock","Jazz"]'
    styles          TEXT,                   -- JSON array e.g. '["Indie Rock"]'
    formats         TEXT,                   -- Human string e.g. "Vinyl, LP, Album"
    label           TEXT,                   -- Record label name
    catalog_number  TEXT,
    thumb_url       TEXT,                   -- Small cover art URL
    discogs_url     TEXT,                   -- https://www.discogs.com/release/{id}

    -- Collection metadata
    folder_id       INTEGER DEFAULT 0,
    date_added      TEXT,                   -- ISO8601 from Discogs
    rating          INTEGER DEFAULT 0,      -- User's Discogs rating (0–5)
    media_condition TEXT,                   -- Discogs grade code e.g. 'VG+' (from collection notes)
    removed_at      TEXT,                   -- Set when a full sync no longer finds it on Discogs (sold/removed); NULL = in collection

    -- User content
    user_notes      TEXT,                   -- Free-text notes for label (Phase 2)

    -- Housekeeping
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- Index for common search/filter patterns
CREATE INDEX IF NOT EXISTS idx_releases_artist ON releases(artist);
CREATE INDEX IF NOT EXISTS idx_releases_year   ON releases(year);
CREATE INDEX IF NOT EXISTS idx_releases_title  ON releases(title);


-- ── Market pricing cache ──────────────────────────────────────
-- Stores the latest fetched pricing from Discogs marketplace.
-- This is REFERENCE DATA ONLY — never auto-printed on labels.
-- TTL is checked in Python (config: PRICING_CACHE_TTL_HOURS).
CREATE TABLE IF NOT EXISTS pricing_cache (
    release_id      INTEGER PRIMARY KEY,
    lowest_price    REAL,                   -- Current lowest ask
    num_for_sale    INTEGER DEFAULT 0,      -- How many copies listed
    currency        TEXT DEFAULT 'AUD',
    fetched_at      TEXT DEFAULT (datetime('now')),
    FOREIGN KEY (release_id) REFERENCES releases(id) ON DELETE CASCADE
);


-- ── Sync history ─────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sync_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    type            TEXT NOT NULL,          -- 'full' | 'incremental' | 'pricing'
    status          TEXT NOT NULL,          -- 'running' | 'complete' | 'error'
    total_records   INTEGER DEFAULT 0,
    synced_records  INTEGER DEFAULT 0,
    error_message   TEXT,
    started_at      TEXT DEFAULT (datetime('now')),
    completed_at    TEXT
);


-- ── App settings ─────────────────────────────────────────────
-- User-adjustable settings that override the .env defaults
-- (e.g. 'currency', changed from the dashboard dropdown).
CREATE TABLE IF NOT EXISTS app_settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT DEFAULT (datetime('now'))
);


-- ── Label templates (Phase 2) ─────────────────────────────────
-- Config stored as JSON. Example config:
-- {
--   "show_price": true,   "show_qr": true,   "show_genre": true,
--   "show_year": false,   "show_notes": true, "show_label": false,
--   "label_width_mm": 62, "label_height_mm": 40
-- }
CREATE TABLE IF NOT EXISTS label_templates (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    config      TEXT NOT NULL,              -- JSON
    is_default  INTEGER DEFAULT 0,
    created_at  TEXT DEFAULT (datetime('now'))
);


-- ── Print queue (Phase 2) ─────────────────────────────────────
-- Each row = one label to print. user_price is the manually confirmed price.
CREATE TABLE IF NOT EXISTS print_queue (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    release_id      INTEGER NOT NULL,
    user_price      REAL,                   -- User-set price (nullable = no price shown)
    template_id     INTEGER,
    user_notes      TEXT,                   -- Notes to print on this label
    media_condition TEXT,                   -- Grade for this label; NULL = use release's grade, '' = none
    currency        TEXT,                   -- Currency the price was set in (e.g. 'AUD'); NULL = unknown (older rows)
    status          TEXT DEFAULT 'pending', -- 'pending' | 'printed' | 'cancelled'
    created_at      TEXT DEFAULT (datetime('now')),
    printed_at      TEXT,
    FOREIGN KEY (release_id) REFERENCES releases(id) ON DELETE CASCADE,
    FOREIGN KEY (template_id) REFERENCES label_templates(id)
);
