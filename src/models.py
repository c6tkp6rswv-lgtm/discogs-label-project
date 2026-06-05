"""
models.py — Data structures for the Discogs Label Tool.
These map 1-to-1 with database tables and are used throughout the app.
"""

from dataclasses import dataclass, field
from typing import Optional, List
from datetime import datetime


@dataclass
class Release:
    """
    A single record from your Discogs collection.
    Populated from the /users/{username}/collection API endpoint.
    """
    discogs_id: int          # The release ID on Discogs (stable, globally unique)
    instance_id: int         # Your specific copy's ID in your collection
    title: str
    artist: str
    year: Optional[int]
    genres: List[str]        # e.g. ["Rock", "Jazz"]
    styles: List[str]        # e.g. ["Indie Rock", "Post-Punk"]
    formats: List[str]       # e.g. ["Vinyl", "LP", "Album"]
    record_label: Optional[str]
    catalogue_number: Optional[str]
    discogs_url: str         # https://www.discogs.com/release/{discogs_id}
    cover_image_url: Optional[str]
    date_added: Optional[str]  # ISO 8601 string from Discogs


@dataclass
class Pricing:
    """
    Market pricing data for a release, fetched from the Discogs marketplace.
    Treated as read-only reference — the user sets their own price for labels.

    Derived from /marketplace/price_suggestions/{release_id}:
      - lowest  ≈ Good Plus (G+) condition price
      - median  ≈ Very Good Plus (VG+) condition price  [pre-fills the label]
      - highest ≈ Near Mint (NM) condition price
    Falls back to /marketplace/stats/{release_id} if suggestions unavailable.
    """
    discogs_id: int
    lowest_price: Optional[float]
    median_price: Optional[float]
    highest_price: Optional[float]
    num_for_sale: Optional[int]
    currency: str = "USD"
    last_fetched: Optional[datetime] = None


@dataclass
class UserData:
    """
    User-managed data for a release — not from Discogs.
    user_price is what actually appears on printed labels.
    """
    discogs_id: int
    user_price: Optional[float] = None   # The price printed on the label
    notes: Optional[str] = None           # Free text note (printed on label)
    condition_grade: Optional[str] = None # e.g. "VG+", "NM"
    last_printed: Optional[datetime] = None
    print_count: int = 0


@dataclass
class SyncLog:
    """Record of each sync operation for diagnostics."""
    sync_type: str        # "collection" | "pricing"
    status: str           # "success" | "partial" | "failed"
    records_synced: int = 0
    error_message: Optional[str] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
