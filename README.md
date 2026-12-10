# Discogs Label Tool

A local web app that syncs your Discogs vinyl collection, caches market pricing, and generates printable 50×50mm price labels — complete with QR codes linking back to the Discogs release page.

Built for record shops/sellers who want physical crate labels that stay in sync with their real Discogs listings, without manually pricing and designing every tag by hand.

📄 [Read the design brief](https://c6tkp6rswv-lgtm.github.io/discogs-label-project/brief-v2.html) — the pricing model and label layout decisions, worked out before writing any code.

---

## Features

- **Collection sync** — full or incremental sync from the Discogs API, rate-limited to stay under Discogs' request limits
- **Pricing cache** — pulls lowest current marketplace ask price per release, cached with a configurable TTL (reference only — never auto-applied to a label)
- **Label editor** — live 50×50mm label preview per release: title, artist, price, genre, QR code, media grade, and free-text notes
- **Label templates** — save multiple reusable layouts (which fields show/hide, label dimensions), set a default
- **Media grade** — optional Discogs condition grade (M / NM / VG+ / VG / G+ / G / F / P) printed under the price, pre-filled from your collection's Media Condition field
- **Currency aware** — the price on labels uses the symbol for your configured currency (¥, €, £, $ …)
- **Print queue** — bulk-select records from your collection, set each label's price, grade and note, print the batch as one PDF, confirm it printed, and reprint from the history
- **Search & browse** — searchable, paginated collection table
- **Sold / removed** — records you sell or remove on Discogs drop out of the collection after a Full Sync and are listed separately with the price they were last labelled at (print history is kept; a record you re-add comes back automatically)

---

## Requirements

- Python 3.10+
- A [Discogs account](https://www.discogs.com)
- A Discogs **User Token** (see below)

---

## Setup

### 1. Clone & install dependencies

```bash
git clone https://github.com/YOUR_USERNAME/discogs-label-project.git
cd discogs-label-project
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
CURRENCY=AUD   # or USD, GBP, EUR, JPY etc.
```

`CURRENCY` drives both the marketplace pricing lookups **and** the symbol printed on labels (JPY → ¥, EUR → €, GBP → £, and so on). It's only the initial default — you can change currency at any time from the dropdown on the dashboard, which takes precedence from then on.

### 4. Run

```bash
python app.py
```

Open [http://localhost:5000](http://localhost:5000)

---

## Usage

| Action | How |
|--------|-----|
| **Full sync** | Dashboard → "Full sync". Fetches all releases, picks up edits (e.g. grades), and moves records no longer in your Discogs collection to Sold / Removed. |
| **Incremental sync** | Dashboard → "Sync new records". Only fetches releases added since last sync — it can't see sales or edits, so run a Full Sync now and then. |
| **Refresh pricing** | Dashboard → "Refresh prices" (anything older than the cache TTL) or "Reprice everything"; "Refresh" on a single release page. |
| **Change currency** | Dashboard → Currency dropdown (top right). Then run "Refresh prices" — prices cached in the old currency count as out of date and are re-fetched (they aren't used to pre-fill label prices meanwhile). |
| **Browse collection** | `/collection` — search by title, artist, label or catalogue number; filter to Never labelled / Labelled; sort by date added, artist, title, year or market price. |
| **Sold / removed** | `/sold` — records a Full Sync no longer found on Discogs, with their last label price and dates. |
| **Print a label** | "Label" on any record (dashboard or collection) opens the quick editor; or open the release page. Records already labelled show "Labelled" — click it to print a new label, pre-filled with the last price you printed. |
| **Manage templates** | `/templates` — create/edit layouts, set a default. |
| **Print queue** | Add records from the label editor, or tick several in the collection and use "Add to queue". On `/queue` → Ready to print, set each label's price, grade and note, pick the template, then: 1 Download PDF → 2 print it at 100% scale → 3 "Mark N as printed". Nothing moves to Printed until you confirm, so a failed print loses nothing. |
| **Printed history / reprint** | `/queue` → Printed lists every label by batch, with the price and currency it was printed in. "Reprint" (one label) or "Reprint batch" puts copies back in Ready to print — records you've since sold are skipped, and prices set in another currency are left blank for you to re-enter. |

### Rate limits & timing

Discogs allows **60 authenticated requests/minute**. The sync adds a 1.1s delay between API calls to stay safely under this.

- A **full sync** fetches 100 records per request — about 15 seconds for 900 records
- **Pricing refresh** needs one request per release — about 10 minutes per 500 records (runs in the background; the app stays usable)
- **Incremental syncs** are faster still (only new records)

### Pricing cache

Market pricing is stored locally with a configurable TTL (default: 48 hours):
- Pricing is fetched once and reused until stale
- You can force a refresh at any time, for the whole collection or a single release
- Pricing data is **reference only** — the label price field is set independently and never auto-filled

---

## Project Structure

```
discogs-label-project/
├── app.py              # Flask app + routes
├── config.py           # Configuration from .env
├── database.py         # SQLite connection, init, queries
├── schema.sql          # Full DB schema
├── sync.py             # Collection sync logic
├── pricing.py          # Pricing fetch + cache
├── labels.py           # Label PDF renderer (ReportLab)
├── templates/
│   └── index.html      # Single-page UI — dashboard, collection, release, templates, queue
├── data/                # SQLite DB lives here (gitignored)
├── .env.example
├── requirements.txt
└── README.md
```

---

## Database Schema (overview)

| Table | Purpose |
|-------|---------|
| `releases` | Your full collection — title, artist, genre, format, etc. (`removed_at` set = sold / removed) |
| `pricing_cache` | Market pricing with TTL timestamps |
| `sync_log` | History of every sync run |
| `label_templates` | Saved label templates (field toggles + dimensions) |
| `print_queue` | Records queued for printing with user-set prices/notes |

---

## Label layout

Labels are 50×50mm, rendered with ReportLab in three horizontal zones:

| Zone | Proportion | Content |
|------|-----------|---------|
| A (top) | 30% | Title + artist |
| BC (middle) | 57% | Price + grade + genre (left) · QR code (right) |
| D (bottom) | 13% | Free-text notes |

---

## Thanks

Thanks to **piffleskronk** for testing — running the app against a ~6,500-item collection surfaced the sync robustness fixes, and prompted the currency symbol support and the media grade toggle.

---

## Notes

- The `data/` directory is gitignored — your collection DB stays local
- Never commit your `.env` file
- Pricing uses Discogs' `/marketplace/stats/{id}` endpoint — returns lowest current ask price + number for sale
- No automated tests yet — label output is verified by generating and inspecting a PDF

---

## Discogs

This application uses Discogs' API but is not affiliated with, sponsored or endorsed by Discogs. 'Discogs' is a trademark of Zink Media, LLC.

Data shown in the app is provided by [Discogs](https://www.discogs.com). Use of the Discogs API is subject to the [Discogs API Terms of Use](https://support.discogs.com/hc/en-us/articles/360009334593-API-Terms-of-Use) — anyone running their own copy uses their own Discogs account and token and must follow those terms.

---

## License

[MIT](LICENSE) © 2026 [Ross Johnson](https://rossljohnson.com)
