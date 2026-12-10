"""
pricing.py — Discogs market pricing with local cache.

Fetches lowest asking price and number of copies for sale from the
Discogs marketplace stats endpoint. Results are cached in SQLite with a
configurable TTL (default 48h) to avoid hammering the API.

IMPORTANT: Pricing data is REFERENCE ONLY — it is stored in the DB and
shown in the record detail panel. The user manually sets the price that
actually appears on any printed label.
"""

import time
import requests
from typing import Callable

from config import Config
from database import (
    get_connection,
    upsert_pricing,
    get_stale_release_ids,
    start_sync_log,
    update_sync_log,
)


# ── Fetch single release pricing ──────────────────────────────────────────────

# Shared session: reuses the TLS connection across the hundreds of requests a
# bulk refresh makes, instead of reconnecting for every release.
_session = requests.Session()


def fetch_pricing_for_release(release_id: int,
                              rate_limit_waits: tuple[int, ...] = ()) -> dict | None:
    """
    Fetch current marketplace stats for a single release from Discogs.

    Endpoint: GET /marketplace/stats/{release_id}
    Returns: {lowest_price, num_for_sale, currency} or None on failure.

    rate_limit_waits: seconds to back off before each retry after a 429.
    The bulk refresh passes some so a rate-limit burst pauses the run instead
    of marking a long string of releases as failed; the single-release
    button passes none so the web request returns straight away.

    The API returns:
    {
      "lowest_price": {"currency": "AUD", "value": 12.99},
      "num_for_sale": 23,
      "blocked_from_sale": false
    }
    """
    url = f"{Config.DISCOGS_BASE_URL}/marketplace/stats/{release_id}"
    params = {"curr_abbr": Config.CURRENCY}

    try:
        response = _session.get(url, headers=Config.headers(), params=params, timeout=10)
        for wait in rate_limit_waits:
            if response.status_code != 429:
                break
            print(f"[PRICING] Rate limited — pausing {wait}s")
            time.sleep(wait)
            response = _session.get(url, headers=Config.headers(), params=params, timeout=10)

        if response.status_code == 200:
            data = response.json()
            lowest = data.get("lowest_price")
            return {
                "release_id":   release_id,
                "lowest_price": lowest.get("value") if lowest else None,
                "num_for_sale": data.get("num_for_sale", 0),
                "currency":     Config.CURRENCY,
            }

        if response.status_code == 404:
            # Release exists in collection but has no marketplace listings
            return {
                "release_id":   release_id,
                "lowest_price": None,
                "num_for_sale": 0,
                "currency":     Config.CURRENCY,
            }

        if response.status_code == 429:
            print(f"[PRICING] Rate limited on release {release_id}")
            return None

        print(f"[PRICING] Unexpected status {response.status_code} for release {release_id}")
        return None

    except requests.RequestException as e:
        print(f"[PRICING] Request error for release {release_id}: {e}")
        return None


# ── Bulk pricing refresh ──────────────────────────────────────────────────────

class PricingRefresh:
    """
    Refreshes pricing for all releases whose cache is stale or missing.

    Respects rate limits and reports progress via callback.
    progress_callback signature: (done: int, total: int, message: str) -> None
    """

    def __init__(self, progress_callback: Callable = None):
        self.callback = progress_callback or (lambda d, t, m: None)

    def _report(self, done: int, total: int, message: str):
        self.callback(done, total, message)

    def run(self, force: bool = False) -> dict:
        """
        Refresh pricing for stale records.

        Args:
            force: If True, refresh ALL records regardless of cache age.

        Returns:
            {updated, skipped, failed, log_id}
        """
        conn = get_connection()
        log_id = start_sync_log(conn, "pricing")

        try:
            ttl = 0 if force else Config.PRICING_CACHE_TTL
            stale_ids = get_stale_release_ids(conn, ttl, Config.CURRENCY)
            total = len(stale_ids)

            if total == 0:
                update_sync_log(conn, log_id, 0, 0, "complete")
                self._report(0, 0, "All pricing is current — nothing to refresh")
                print("[PRICING] Nothing to refresh")
                return {"updated": 0, "skipped": 0, "failed": 0, "log_id": log_id}

            print(f"[PRICING] Refreshing {total} records (TTL: {ttl}h)...")
            self._report(0, total, f"Refreshing pricing for {total} records...")

            updated = 0
            failed  = 0

            for i, release_id in enumerate(stale_ids):
                self._report(i, total, f"Fetching price for release {release_id}...")

                pricing = fetch_pricing_for_release(release_id, rate_limit_waits=(30, 60))

                if pricing is not None:
                    upsert_pricing(conn, pricing)
                    # Commit straight away: an open write transaction holds
                    # SQLite's write lock, and this loop sleeps between
                    # requests — batching commits locked out every save in
                    # the UI ("database is locked") for the whole refresh.
                    conn.commit()
                    updated += 1
                else:
                    failed += 1

                if (i + 1) % 20 == 0:
                    update_sync_log(conn, log_id, updated, total)

                # Rate limiting delay between every request
                time.sleep(Config.RATE_LIMIT_DELAY)

            conn.commit()
            update_sync_log(conn, log_id, updated, total, "complete")
            self._report(total, total, f"Pricing refresh complete: {updated} updated, {failed} failed")
            print(f"[PRICING] Complete — {updated} updated, {failed} failed")

            return {
                "updated":  updated,
                "skipped":  0,
                "failed":   failed,
                "log_id":   log_id,
            }

        except Exception as e:
            update_sync_log(conn, log_id, 0, 0, "error", str(e))
            self._report(0, 0, f"Pricing refresh failed: {e}")
            print(f"[PRICING] Failed: {e}")
            raise
        finally:
            conn.close()
