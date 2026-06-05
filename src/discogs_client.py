"""
discogs_client.py — Discogs API wrapper with rate limiting and response parsing.

Authentication: Personal Access Token (Settings → Developers → Generate token).
Rate limit: 60 requests/minute for authenticated users. We stay at 45/min
to leave a safe buffer and avoid 429s on large collections.

Pricing strategy:
  Primary:  GET /marketplace/price_suggestions/{id}
            Returns condition-graded prices. We use:
              lowest  ← Good Plus (G+)
              median  ← Very Good Plus (VG+)   ← pre-fills the label price field
              highest ← Near Mint (NM or M-)
  Fallback: GET /marketplace/stats/{id}
            Returns only lowest_price + num_for_sale. Used if suggestions fail.
"""

import time
import requests
from typing import Optional, List, Dict
from .models import Release, Pricing


# ── Condition keys used for price extraction ──────────────────────────────────

# Ordered low → high; used to pick lowest/median/highest from suggestions
CONDITION_ORDER = [
    "Poor (P)",
    "Fair (F)",
    "Good (G)",
    "Good Plus (G+)",
    "Very Good (VG)",
    "Very Good Plus (VG+)",
    "Near Mint (NM or M-)",
    "Mint (M)",
]

LOWEST_CONDITION  = "Good Plus (G+)"
MEDIAN_CONDITION  = "Very Good Plus (VG+)"
HIGHEST_CONDITION = "Near Mint (NM or M-)"


# ── Client ────────────────────────────────────────────────────────────────────

class DiscogsClient:

    BASE_URL   = "https://api.discogs.com"
    USER_AGENT = "DiscogsLabelTool/1.0 +https://github.com/your-username/discogs-label-tool"
    MAX_RPS    = 45  # requests per minute (safe buffer under Discogs 60/min limit)

    def __init__(self, token: str, username: str):
        self.username = username
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Discogs token={token}",
            "User-Agent":    self.USER_AGENT,
        })
        # Rate limiting state
        self._window_start  = time.monotonic()
        self._request_count = 0

    # ── Rate limiter ──────────────────────────────────────────────────────────

    def _throttle(self):
        """Ensure we don't exceed MAX_RPS requests per 60-second window."""
        now = time.monotonic()
        elapsed = now - self._window_start

        if elapsed >= 60.0:
            # New window
            self._window_start  = now
            self._request_count = 0

        if self._request_count >= self.MAX_RPS:
            wait = 60.0 - elapsed + 0.5   # +0.5s safety margin
            print(f"  ⏳ Rate limit: waiting {wait:.1f}s before continuing...")
            time.sleep(wait)
            self._window_start  = time.monotonic()
            self._request_count = 0

        self._request_count += 1

    # ── HTTP ──────────────────────────────────────────────────────────────────

    def _get(self, path: str, params: dict = None) -> dict:
        self._throttle()
        url = f"{self.BASE_URL}{path}"
        resp = self.session.get(url, params=params, timeout=15)

        if resp.status_code == 429:
            retry_after = int(resp.headers.get("Retry-After", 60))
            print(f"  ⛔ 429 Too Many Requests — waiting {retry_after}s")
            time.sleep(retry_after)
            return self._get(path, params)  # retry once

        resp.raise_for_status()
        return resp.json()

    # ── Collection ────────────────────────────────────────────────────────────

    def get_collection_page(self, page: int = 1, per_page: int = 100) -> dict:
        return self._get(
            f"/users/{self.username}/collection/folders/0/releases",
            params={"page": page, "per_page": per_page,
                    "sort": "added", "sort_order": "desc"}
        )

    def get_all_collection_raw(self) -> List[dict]:
        """
        Fetches every page of the user's collection.
        Returns raw Discogs API response items (not yet parsed into Release objects).
        """
        items = []
        page  = 1

        while True:
            data       = self.get_collection_page(page=page, per_page=100)
            pagination = data.get("pagination", {})
            total_pages = pagination.get("pages", 1)
            total_items = pagination.get("items", 0)

            items.extend(data.get("releases", []))
            print(f"  Page {page}/{total_pages}  ({len(items)}/{total_items} releases fetched)")

            if page >= total_pages:
                break
            page += 1

        return items

    # ── Pricing ───────────────────────────────────────────────────────────────

    def get_price_suggestions(self, release_id: int) -> Optional[dict]:
        """
        Returns condition-graded price suggestions.
        Requires authenticated user. May return 404 if the release has no
        marketplace history — that's normal, not an error worth logging noisily.
        """
        try:
            return self._get(f"/marketplace/price_suggestions/{release_id}")
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code in (404, 403):
                return None  # No data for this release
            raise

    def get_marketplace_stats(self, release_id: int) -> Optional[dict]:
        """Fallback: returns lowest_price and num_for_sale only."""
        try:
            return self._get(f"/marketplace/stats/{release_id}")
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                return None
            raise

    # ── Parsers ───────────────────────────────────────────────────────────────

    @staticmethod
    def parse_release(raw: dict) -> Release:
        """
        Convert a raw collection item from the Discogs API into a Release object.

        Raw structure:
          {
            "id": <instance_id>,
            "basic_information": {
              "id": <release_id>,
              "title": ..., "year": ...,
              "artists": [{"name": ...}],
              "genres": [...], "styles": [...],
              "formats": [{"name": ..., "descriptions": [...]}],
              "labels": [{"name": ..., "catno": ...}],
              "thumb": ..., "cover_image": ...,
              "resource_url": ...
            },
            "date_added": ...
          }
        """
        info       = raw.get("basic_information", {})
        release_id = info.get("id")
        instance_id = raw.get("id")

        # Artist: join multiple artists with " / "
        artists = info.get("artists", [])
        artist  = " / ".join(a.get("name", "").rstrip(" ,") for a in artists) or None

        # Formats: combine name + descriptions, e.g. "Vinyl LP Album"
        formats = []
        for fmt in info.get("formats", []):
            parts = [fmt.get("name", "")]
            parts += fmt.get("descriptions", [])
            formats.append(", ".join(p for p in parts if p))

        # Label + catalogue number (first label only)
        labels = info.get("labels", [])
        record_label     = labels[0].get("name") if labels else None
        catalogue_number = labels[0].get("catno") if labels else None

        # Discogs release URL
        discogs_url = f"https://www.discogs.com/release/{release_id}"

        return Release(
            discogs_id       = release_id,
            instance_id      = instance_id,
            title            = info.get("title", "Unknown Title"),
            artist           = artist,
            year             = info.get("year") or None,
            genres           = info.get("genres", []),
            styles           = info.get("styles", []),
            formats          = formats,
            record_label     = record_label,
            catalogue_number = catalogue_number,
            discogs_url      = discogs_url,
            cover_image_url  = info.get("cover_image") or info.get("thumb"),
            date_added       = raw.get("date_added"),
        )

    @staticmethod
    def parse_pricing(release_id: int, suggestions: Optional[dict],
                      stats: Optional[dict]) -> Optional[Pricing]:
        """
        Build a Pricing object from price_suggestions (preferred) or stats (fallback).
        Returns None if no pricing data is available at all.
        """
        lowest  = None
        median  = None
        highest = None
        num_for_sale = None
        currency = "USD"

        if suggestions:
            def price_val(key: str) -> Optional[float]:
                entry = suggestions.get(key)
                if entry and entry.get("value"):
                    return float(entry["value"])
                return None

            lowest  = price_val(LOWEST_CONDITION)
            median  = price_val(MEDIAN_CONDITION)
            highest = price_val(HIGHEST_CONDITION)

            # Derive currency from the first available entry
            for cond in CONDITION_ORDER:
                entry = suggestions.get(cond)
                if entry and entry.get("currency"):
                    currency = entry["currency"]
                    break

        if stats:
            low_entry = stats.get("lowest_price")
            if low_entry and low_entry.get("value"):
                stat_low = float(low_entry["value"])
                # If suggestions didn't give us a lowest, use stats value
                if lowest is None:
                    lowest = stat_low
                # Stats gives us num_for_sale
                num_for_sale = stats.get("num_for_sale")
                if currency == "USD" and low_entry.get("currency"):
                    currency = low_entry["currency"]

        # Nothing at all — no pricing data for this release
        if lowest is None and median is None and highest is None:
            return None

        return Pricing(
            discogs_id    = release_id,
            lowest_price  = lowest,
            median_price  = median,
            highest_price = highest,
            num_for_sale  = num_for_sale,
            currency      = currency,
        )
