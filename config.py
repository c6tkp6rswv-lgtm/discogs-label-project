import os
from dotenv import load_dotenv

load_dotenv()


class Config:
    # ── Discogs ───────────────────────────────────────────────
    DISCOGS_USER_TOKEN: str = os.getenv("DISCOGS_USER_TOKEN", "")
    DISCOGS_USERNAME:   str = os.getenv("DISCOGS_USERNAME", "")
    DISCOGS_APP_NAME:   str = "DiscogsLabelTool/1.0"
    DISCOGS_BASE_URL:   str = "https://api.discogs.com"

    # ── Rate limiting ─────────────────────────────────────────
    # Discogs allows 60 req/min authenticated. 1.1s delay ≈ 54/min (safe buffer).
    RATE_LIMIT_DELAY: float = float(os.getenv("RATE_LIMIT_DELAY", "1.1"))
    SYNC_PAGE_SIZE:   int   = 100  # Max allowed by Discogs API

    # ── Database ──────────────────────────────────────────────
    DATABASE_PATH: str = os.getenv("DATABASE_PATH", "data/collection.db")

    # ── Pricing cache ─────────────────────────────────────────
    # How long (hours) before a cached price is considered stale
    PRICING_CACHE_TTL: int = int(os.getenv("PRICING_CACHE_TTL_HOURS", "48"))

    # Currency code for Discogs marketplace pricing
    CURRENCY: str = os.getenv("CURRENCY", "AUD")

    # Symbol printed in front of the price on labels, keyed by the
    # marketplace currencies Discogs supports. Unknown codes fall back to "$".
    CURRENCY_SYMBOLS: dict = {
        "USD": "$", "AUD": "$", "CAD": "$", "NZD": "$", "MXN": "$",
        "JPY": "¥", "EUR": "€", "GBP": "£", "BRL": "R$", "ZAR": "R",
        "CHF": "CHF ", "SEK": "kr ", "DKK": "kr ",
    }

    @classmethod
    def currency_symbol(cls) -> str:
        return cls.CURRENCY_SYMBOLS.get(cls.CURRENCY.upper(), "$")

    # ── Flask ─────────────────────────────────────────────────
    SECRET_KEY: str = os.getenv("SECRET_KEY", "dev-secret-change-this")
    DEBUG:      bool = os.getenv("DEBUG", "true").lower() == "true"
    PORT:       int  = int(os.getenv("PORT", "5000"))

    @classmethod
    def validate(cls) -> list[str]:
        """Return a list of any missing required config values."""
        errors = []
        if not cls.DISCOGS_USER_TOKEN:
            errors.append("DISCOGS_USER_TOKEN is not set in .env")
        if not cls.DISCOGS_USERNAME:
            errors.append("DISCOGS_USERNAME is not set in .env")
        return errors

    @classmethod
    def headers(cls) -> dict:
        """Standard headers for every Discogs API request."""
        return {
            "Authorization": f"Discogs token={cls.DISCOGS_USER_TOKEN}",
            "User-Agent": cls.DISCOGS_APP_NAME,
            "Accept": "application/vnd.discogs.v2.discogs+json",
        }
