# Discogs Label Tool

A local collection database + NIIMBOT label generator powered by the Discogs API.

## Phase 1 — Collection Sync & Database

This phase covers:
- Authenticated Discogs API access (User Token)
- Full and incremental collection sync with rate limiting
- Local SQLite database (schema future-proofed for labels + print queue)
- Market pricing cache (configurable TTL, never printed — reference only)
- Basic web dashboard to browse collection and trigger syncs

---

## Requirements

- Python 3.10+
- A [Discogs account](https://www.discogs.com)
- A Discogs **User Token** (see below)

---

## Setup

### 1. Clone & install dependencies

```bash
git clone https://github.com/YOUR_USERNAME/discogs-label-tool.git
cd discogs-label-tool
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Get your Discogs User Token

1. Log in to [discogs.com](https://www.discogs.com)
2. Go to **Settings → Developers**
3. Click **Generate new token**
4. Copy the token

> A User Token is all you need for a personal tool. Full OAuth is only required if you're building a multi-user app.

### 3. Configure environment

```bash
cp .env.example .env
```

Edit `.env` and fill in:

```
DISCOGS_USER_TOKEN=your_token_here
DISCOGS_USERNAME=your_discogs_username
CURRENCY=AUD   # or USD, GBP, EUR etc.
```

### 4. Run

```bash
python app.py
```

Open [http://localhost:5000](http://localhost:5000)

---

## Usage

| Action | How |
|--------|-----|
| **Full sync** | Dashboard → "Full Sync" button. Fetches all releases. |
| **Incremental sync** | Dashboard → "Sync New". Only fetches releases added since last sync. |
| **Refresh pricing** | Collection view → "Refresh Pricing". Updates market data for all records (respects cache TTL). |
| **View collection** | `/collection` — searchable, filterable table. |

### Rate limits & timing

Discogs allows **60 authenticated requests/minute**. The sync adds a 1.1s delay between API calls to stay safely under this.

- A **500-record collection** takes ~6 minutes for a full sync
- Pricing refresh for 500 records takes ~10 minutes (runs in background)
- Subsequent **incremental syncs** are fast (only new records)

### Pricing cache

Market pricing is stored locally with a configurable TTL (default: 48 hours). This means:
- Pricing is fetched once and reused until stale
- You can force a refresh at any time
- Pricing data is **reference only** — it never appears on labels automatically

---

## Project Structure

```
discogs-label-tool/
├── app.py              # Flask app + routes
├── config.py           # Configuration from .env
├── database.py         # SQLite connection, init, queries
├── schema.sql          # Full DB schema (Phase 1–3 ready)
├── sync.py             # Collection sync logic
├── pricing.py          # Pricing fetch + cache
├── templates/
│   └── index.html      # Dashboard UI
├── data/               # SQLite DB lives here (gitignored)
├── .env.example
├── requirements.txt
└── README.md
```

---

## Database Schema (overview)

| Table | Purpose |
|-------|---------|
| `releases` | Your full collection — title, artist, genre, format, etc. |
| `pricing_cache` | Market pricing with TTL timestamps |
| `sync_log` | History of every sync run |
| `label_templates` | *(Phase 2)* Saved label templates |
| `print_queue` | *(Phase 2)* Records queued for printing with user-set prices |

---

## Roadmap

- **Phase 1** (this) — Collection sync, local DB, pricing cache ✅
- **Phase 2** — Label template engine, user-set pricing, print queue, PDF export
- **Phase 3** — NIIMBOT direct BLE printing

---

## Notes

- The `data/` directory is gitignored — your collection DB stays local
- Never commit your `.env` file
- Pricing uses `/marketplace/stats/{id}` — returns lowest current ask price + number for sale
