"""
sync.py — Discogs collection sync.

Handles full and incremental syncs with:
- Automatic pagination (up to 100 releases per page)
- Rate limiting (configurable delay between requests)
- Exponential backoff on 429 / 5xx errors
- Progress callbacks for live UI updates
- Idempotent upserts (safe to re-run)
"""

import time
import json
import requests
from typing import Callable

from config import Config
from database import (
    clean_artist_name,
    get_connection,
    upsert_release,
    mark_removed_releases,
    get_most_recent_date_added,
    get_last_sync,
    start_sync_log,
    update_sync_log,
)


# ── Helpers ───────────────────────────────────────────────────────────────────

# Shared session: keeps the TLS connection to api.discogs.com alive across the
# hundreds of paginated requests a sync makes, instead of reconnecting each time.
_session = requests.Session()


def _get(url: str, params: dict = None, retries: int = 3) -> dict:
    """
    Make an authenticated GET request to Discogs with retry + backoff.
    Raises on persistent failure.
    """
    for attempt in range(retries):
        try:
            response = _session.get(
                url,
                headers=Config.headers(),
                params=params,
                timeout=15,
            )

            if response.status_code == 200:
                return response.json()

            if response.status_code == 429:
                # Rate limited — wait longer and retry
                wait = 60 * (attempt + 1)
                print(f"[SYNC] Rate limited. Waiting {wait}s before retry {attempt + 1}/{retries}")
                time.sleep(wait)
                continue

            if response.status_code in (500, 502, 503, 504):
                wait = 5 * (2 ** attempt)
                print(f"[SYNC] Server error {response.status_code}. Retrying in {wait}s")
                time.sleep(wait)
                continue

            # Non-retryable (401 bad token, 404 unknown user, …): retrying
            # can't help, so fail now with a readable reason.
            if response.status_code in (401, 403):
                raise RuntimeError(
                    f"Discogs rejected the request ({response.status_code}) — "
                    "check DISCOGS_USER_TOKEN in .env")
            if response.status_code == 404:
                raise RuntimeError(
                    "Discogs returned 404 — check DISCOGS_USERNAME in .env")
            response.raise_for_status()

        except requests.HTTPError:
            raise
        except requests.RequestException as e:
            if attempt == retries - 1:
                raise
            wait = 5 * (2 ** attempt)
            print(f"[SYNC] Request error: {e}. Retrying in {wait}s")
            time.sleep(wait)

    raise RuntimeError(f"Failed to fetch {url} after {retries} attempts")


def _parse_release(item: dict) -> dict:
    """
    Extract and normalise fields from a Discogs collection item.
    Returns a flat dict matching the releases table schema.
    """
    info = item.get("basic_information", {})
    release_id = info.get("id") or item.get("id")

    # Media condition lives in the collection instance's notes fields
    # (field_id 1 = "Media Condition" on every Discogs account). Values look
    # like "Very Good Plus (VG+)" — keep just the short grade code.
    media_condition = None
    for note in item.get("notes") or []:
        if note.get("field_id") == 1 and note.get("value"):
            value = note["value"].strip()
            media_condition = value[value.rfind("(") + 1:-1] if value.endswith(")") else value
            break

    # Artist: join multiple artists with comma
    artists = info.get("artists", [])
    artist = (", ".join(clean_artist_name(a.get("name", "").strip()) for a in artists)
              if artists else None)

    # Formats: flatten to human string e.g. "Vinyl, LP, Album"
    formats_raw = info.get("formats", [])
    format_parts = []
    for f in formats_raw:
        format_parts.append(f.get("name", ""))
        format_parts.extend(f.get("descriptions", []))
    formats = ", ".join(p for p in format_parts if p)

    # Label + catalogue number (first label only)
    labels = info.get("labels", [])
    label = labels[0].get("name") if labels else None
    catalog_number = labels[0].get("catno") if labels else None

    return {
        "id":             release_id,
        "instance_id":    item.get("instance_id"),
        # Column is NOT NULL — a blocked/draft release with no title must not
        # abort the whole sync.
        "title":          info.get("title") or "(Untitled)",
        "artist":         artist,
        "year":           info.get("year"),
        "genres":         json.dumps(info.get("genres", [])),
        "styles":         json.dumps(info.get("styles", [])),
        "formats":        formats,
        "label":          label,
        "catalog_number": catalog_number,
        "thumb_url":      info.get("thumb") or info.get("cover_image"),
        "discogs_url":    f"https://www.discogs.com/release/{release_id}",
        "folder_id":      item.get("folder_id", 0),
        "date_added":     item.get("date_added"),
        "rating":         item.get("rating", 0),
        "media_condition": media_condition,
    }


# ── Sync class ────────────────────────────────────────────────────────────────

class CollectionSync:
    """
    Handles fetching and storing the user's Discogs collection.

    progress_callback signature: (synced: int, total: int, message: str) -> None
    """

    def __init__(self, progress_callback: Callable = None):
        self.callback = progress_callback or (lambda s, t, m: None)
        self.base_url = f"{Config.DISCOGS_BASE_URL}/users/{Config.DISCOGS_USERNAME}"

    def _report(self, synced: int, total: int, message: str):
        self.callback(synced, total, message)

    def full_sync(self) -> dict:
        """
        Fetch the entire collection from page 1.
        Returns a summary dict: {synced, total, log_id}
        """
        print("[SYNC] Starting full sync...")
        self._report(0, 0, "Starting full sync...")

        conn = get_connection()
        log_id = start_sync_log(conn, "full")

        try:
            synced = self._fetch_pages(conn, log_id, since_date=None)
            # Anything not seen has left the collection on Discogs (sold,
            # traded, deleted) — flag it, but only if every page came back.
            # A release wrongly flagged is restored by the next sync's upsert.
            removed = (mark_removed_releases(conn, synced["seen_ids"])
                       if synced["reached_end"] else 0)
            update_sync_log(conn, log_id, synced["synced"], synced["total"], "complete")
            done_msg = "Full sync complete"
            if synced.get("skipped"):
                done_msg += f" ({synced['skipped']} bad record(s) skipped)"
            if removed:
                done_msg += f" · {removed} moved to Sold / Removed"
            # Collections with duplicate copies store one row per unique
            # release — surface that so the count difference isn't a mystery.
            unique = conn.execute(
                "SELECT COUNT(*) AS c FROM releases WHERE removed_at IS NULL").fetchone()["c"]
            if unique < synced["synced"]:
                done_msg += (f" — {synced['synced']} items map to {unique} unique "
                             f"releases (duplicate copies share one entry)")
            self._report(synced["synced"], synced["total"], done_msg)
            print(f"[SYNC] Full sync complete — {synced['synced']}/{synced['total']} records, "
                  f"{removed} newly marked removed")
            return {"synced": synced["synced"], "total": synced["total"], "log_id": log_id}

        except Exception as e:
            update_sync_log(conn, log_id, 0, 0, "error", str(e))
            self._report(0, 0, f"Sync failed: {e}")
            print(f"[SYNC] Full sync failed: {e}")
            raise
        finally:
            conn.close()

    def incremental_sync(self) -> dict:
        """
        Only fetch releases added after the most recently stored date_added.
        Much faster for ongoing use after the first full sync.
        Returns a summary dict: {synced, total, log_id}
        """
        conn = get_connection()
        since_date = get_most_recent_date_added(conn)

        if not since_date:
            print("[SYNC] No existing records found — falling back to full sync")
            conn.close()
            return self.full_sync()

        # If no full sync has ever COMPLETED, the collection is only partially
        # stored (e.g. a full sync died mid-run). An incremental sync would stop
        # at the newest stored record and never backfill the older ones — run a
        # full sync instead.
        if not get_last_sync(conn, "full"):
            print("[SYNC] No completed full sync on record — running full sync to backfill")
            conn.close()
            return self.full_sync()

        print(f"[SYNC] Incremental sync — fetching records added after {since_date}")
        self._report(0, 0, f"Incremental sync from {since_date[:10]}...")

        log_id = start_sync_log(conn, "incremental")

        try:
            synced = self._fetch_pages(conn, log_id, since_date=since_date)
            update_sync_log(conn, log_id, synced["synced"], synced["total"], "complete")
            self._report(synced["synced"], synced["total"], "Incremental sync complete")
            print(f"[SYNC] Incremental sync complete — {synced['synced']} new records")
            return {"synced": synced["synced"], "total": synced["total"], "log_id": log_id}

        except Exception as e:
            update_sync_log(conn, log_id, 0, 0, "error", str(e))
            self._report(0, 0, f"Sync failed: {e}")
            print(f"[SYNC] Incremental sync failed: {e}")
            raise
        finally:
            conn.close()

    def _fetch_pages(self, conn, log_id: int, since_date: str | None) -> dict:
        """
        Paginate through the collection API, upsert records, stop when done.
        If since_date is set, stops as soon as we hit a record older than that date.
        Returns {synced, total}.
        """
        url = f"{self.base_url}/collection/folders/0/releases"
        page = 1
        total_items = 0
        synced = 0
        skipped = 0
        seen_ids: set[int] = set()   # every release id on Discogs (full sync)
        stop_early = False
        reached_end = False          # True only if the last page was fetched

        while True:
            params = {
                "page":     page,
                "per_page": Config.SYNC_PAGE_SIZE,
                "sort":     "added",
                "sort_order": "desc",  # Newest first — lets incremental stop early
            }

            self._report(synced, total_items or 1, f"Fetching page {page}...")
            data = _get(url, params)

            pagination = data.get("pagination", {})
            total_pages = pagination.get("pages", 1)
            total_items = pagination.get("items", 0)

            update_sync_log(conn, log_id, synced, total_items)

            items = data.get("releases", [])
            if not items:
                reached_end = page >= total_pages
                break

            for item in items:
                date_added = item.get("date_added", "")

                # Incremental: stop when we hit records we already have
                if since_date and date_added <= since_date:
                    stop_early = True
                    break

                # Record the id before parsing: a malformed record that gets
                # skipped below is still in the collection and must not be
                # flagged as removed.
                rid = (item.get("basic_information") or {}).get("id") or item.get("id")
                if rid:
                    seen_ids.add(rid)

                # One malformed record must not abort the remaining thousands —
                # log it, skip it, keep going.
                try:
                    release = _parse_release(item)
                    upsert_release(conn, release)
                except Exception as e:
                    skipped += 1
                    print(f"[SYNC] Skipping record (instance {item.get('instance_id')}, "
                          f"release {item.get('id')}): {e}")
                    continue
                synced += 1

                self._report(synced, total_items, f"Synced: {release['title']}")

            conn.commit()

            # Polite rate-limit delay between pages
            time.sleep(Config.RATE_LIMIT_DELAY)

            if page >= total_pages:
                reached_end = True
            if stop_early or reached_end:
                break

            page += 1

        if skipped:
            print(f"[SYNC] {skipped} record(s) skipped due to bad data — see log above")
        return {"synced": synced, "total": total_items, "skipped": skipped,
                "seen_ids": seen_ids, "reached_end": reached_end}
