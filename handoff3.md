# Handoff Note: handoff3 — Phase 2 Complete

## Project Overview

A Flask web app that syncs a user's Discogs vinyl collection, caches market pricing, and generates printable 50×50mm NIIMBOT price labels as PDFs. The app runs locally at `http://127.0.0.1:5000`.

Working directory: `/Users/rossjohnson/Project-test-folder/discogs-label-project`

Run the app:
```bash
source venv/bin/activate
python app.py
```

---

## What Was Completed in Phase 2

Phase 2 focused entirely on the label PDF renderer (`labels.py`) and the web UI (`templates/index.html`).

### Label PDF layout (`labels.py`)

The label is 50×50mm rendered by ReportLab. Page origin is bottom-left. Three horizontal zones:

| Zone | Proportion | Content |
|------|-----------|---------|
| A (top) | 30% | Title (bold, wrapping) + Artist |
| BC (middle) | 57% | Zone B (55% width): Price + Genre · Zone C (45% width): QR code + "DISCOGS" |
| D (bottom) | 13% | Notes (italic, word-wrapped) |

**Key rendering details:**
- Title: Helvetica-Bold 12pt, word-wrapped via `_wrap_lines()`, drawn top-down from `zone_a_y + zone_a_h - _PAD - title_font`. Artist is positioned dynamically below the last title line (not fixed), with `max()` clamp to keep it within Zone A.
- Price: `f"${price:.0f}"` — whole dollars only, no cents, no currency code. Helvetica-Bold 17pt, `_fitted_text` (shrinks if needed).
- Genre: Helvetica 6pt, RGB `(0.25, 0.25, 0.25)`.
- "DISCOGS" label: Helvetica 4.5pt, RGB `(0.35, 0.35, 0.35)`.
- QR code: scaled to 90% of available Zone C space.
- Helper functions: `_fitted_text` (shrink-to-fit), `_wrap_lines` (returns line list without drawing), `_wrapped_text` (draws word-wrapped block).

### Web UI price display (`templates/index.html`)

Three places updated to show `$XX` format (no cents):
- Queue item list (Jinja): `${{ '%d'|format(item.user_price) }}`
- Single-record label preview JS (`updatePreviewPrice`): `'$' + Math.round(parseFloat(val))`
- Bulk modal label preview JS (`updateModalPreviewPrice`): same pattern

### Export filenames (`app.py`)

- **Single label export** (`GET /api/label/export`): filename is the release title, sanitised to alphanumeric/space/dash/underscore, up to 50 chars, spaces replaced with `_`. Example: `CONGO_FUNK_SOUND_MADNESS.pdf`
- **Queue batch export** (`GET /api/queue/export`): filename is date-stamped. Example: `labels_2026-06-06.pdf`

---

## File Map

| File | Role |
|------|------|
| `app.py` | Flask routes. Imports `datetime.date` for queue export filename. |
| `labels.py` | PDF renderer. All label layout logic lives here. |
| `database.py` | SQLite helpers — collection, queue, templates, pricing cache. |
| `config.py` | Loads `.env` — `DISCOGS_USER_TOKEN`, `DISCOGS_USERNAME`, `CURRENCY`. |
| `sync.py` | Discogs API sync (full + incremental). |
| `pricing.py` | Market price fetch and cache refresh. |
| `schema.sql` | DB schema — `releases`, `label_queue`, `label_templates` tables. |
| `templates/index.html` | Single-page UI — dashboard, collection, queue, label editor. |

---

## Key API Endpoints

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/api/sync/start` | Trigger collection sync |
| POST | `/api/pricing/start` | Trigger pricing refresh |
| GET | `/api/sync/status` | Poll job progress |
| GET | `/api/collection` | Paginated JSON collection |
| GET | `/api/label/export` | Download single label PDF |
| GET | `/api/queue/export` | Download batch queue PDF + marks items printed |
| POST | `/api/queue` | Add item to print queue |
| DELETE | `/api/queue/<id>` | Remove queue item |
| GET/POST | `/api/templates` | List / create label templates |
| GET | `/api/qr/<release_id>` | QR code PNG for browser preview |

---

## Environment

- Python 3.12 (`/usr/local/bin/python3.12`)
- Venv at `venv/` in project root
- SQLite DB at `data/discogs.db`
- `.env` in project root (gitignored) — must contain `DISCOGS_USER_TOKEN`, `DISCOGS_USERNAME`, `CURRENCY`

---

## Known State / Outstanding Items

- Phase 2 is complete and signed off by the user.
- `labels.py` docstring at the top still references old zone proportions (A=26%, BC=44%, D=30%) — these are now 30/57/13. Minor documentation drift, not functional.
- No automated tests exist for label rendering — visual verification is done by generating a PDF and inspecting it.
- The `CURRENCY` env var is still loaded in `config.py` but is no longer used in label rendering (price is always `$`). It may still be used elsewhere in the UI for displaying market prices.
