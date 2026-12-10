"""
app.py — Flask web application.

Routes:
  GET  /                      Dashboard (stats, sync controls)
  GET  /collection             Browse collection (with search + pagination)
  GET  /sold                   Sold / removed releases (gone from Discogs)
  GET  /release/<id>           Single release detail + pricing

API (JSON):
  POST /api/sync/start         Start full or incremental sync
  POST /api/pricing/start      Start pricing refresh
  GET  /api/sync/status        Poll sync/pricing job progress
  GET  /api/collection         JSON collection data (search + pagination)
  PUT  /api/release/<id>/notes Update user notes for a release
"""

import json
import threading
from datetime import date, datetime, timezone
from urllib.parse import quote
from flask import Flask, render_template, request, jsonify, abort, Response

from config import Config
from database import (
    init_db,
    close_interrupted_jobs,
    get_connection,
    get_setting,
    set_setting,
    get_releases,
    get_release_by_id,
    get_dashboard,
    get_last_sync,
    upsert_pricing,
    # Phase 2 — templates
    get_templates,
    get_template_by_id,
    get_default_template,
    create_template,
    update_template,
    set_default_template,
    delete_template,
    seed_default_template,
    # Phase 2 — queue
    get_queue,
    add_to_queue,
    remove_from_queue,
    clear_queue,
    mark_printed,
    get_queue_stats,
)
from sync import CollectionSync
from pricing import PricingRefresh, fetch_pricing_for_release
from labels import generate_qr_png, render_labels_pdf, format_price, whole_price


# ── App setup ─────────────────────────────────────────────────────────────────

app = Flask(__name__)
app.secret_key = Config.SECRET_KEY
app.jinja_env.filters["fromjson"] = json.loads
app.jinja_env.filters["label_price"] = format_price   # '$13' — same text the PDF prints
app.jinja_env.filters["whole_price"] = whole_price    # 13 — for pre-filling price inputs


@app.template_filter("short_format")
def short_format(formats: str | None) -> str:
    """'Vinyl, LP, Album, Reissue' → 'LP · Reissue': the size, then the one
    descriptor that tells copies apart. The full string goes in a tooltip."""
    if not formats:
        return "—"
    tokens = [t.strip() for t in formats.split(",") if t.strip()]
    media, rest = tokens[0], tokens[1:]
    size = next((t for t in rest if t in ("LP", '12"', '10"', '7"')), None)
    size = size or (media if media != "Vinyl" else "Vinyl")
    for desc in ("Unofficial Release", "Picture Disc", "Deluxe Edition",
                 "Limited Edition", "Reissue", "Compilation", "EP", "Single",
                 "Album", "Promo", "45 RPM", "33 ⅓ RPM", "78 RPM"):
        if desc in rest:
            desc = {"Unofficial Release": "Unofficial", "33 ⅓ RPM": "33⅓ RPM"}.get(desc, desc)
            return f"{size} · {desc}".replace('"', "″")
    return size.replace('"', "″")


@app.template_filter("first_genre")
def first_genre(genres_json: str | None) -> str:
    try:
        genres = json.loads(genres_json or "[]")
    except ValueError:
        return ""
    return genres[0] if genres else ""


def _parse_when(value) -> datetime | None:
    """SQLite 'YYYY-MM-DD HH:MM:SS' (UTC) or Discogs ISO 8601 → local datetime."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone()


@app.template_filter("when")
def when(value, with_time: bool = False) -> str:
    """'today at 12:24' · 'yesterday' · '22 Aug' · '22 Aug 2025'."""
    dt = _parse_when(value)
    if not dt:
        return ""
    today = datetime.now().astimezone().date()
    days = (today - dt.date()).days
    clock = dt.strftime("%H:%M")
    if days == 0:
        return f"today at {clock}" if with_time else "today"
    if days == 1:
        return f"yesterday at {clock}" if with_time else "yesterday"
    day = f"{dt.day} {dt.strftime('%b')}"
    return day if dt.year == today.year else f"{day} {dt.year}"


@app.context_processor
def inject_queue_stats():
    """Make queue_stats + currency available in every template."""
    conn = get_connection()
    try:
        stats = get_queue_stats(conn)
    finally:
        conn.close()
    return {
        "queue_stats": stats,
        "currency_symbol": Config.currency_symbol(),
        "currency": Config.CURRENCY,
        "currency_symbols": Config.CURRENCY_SYMBOLS,
        "currency_options": sorted(Config.CURRENCY_SYMBOLS),
        # "Data provided by Discogs" credit links here unless a page has a
        # more specific discogs.com page (a release) — Discogs API terms.
        "discogs_collection_url":
            f"https://www.discogs.com/user/{quote(Config.DISCOGS_USERNAME)}/collection"
            if Config.DISCOGS_USERNAME else "https://www.discogs.com",
    }


# ── Shared background job state ───────────────────────────────────────────────
# A simple dict is fine here — only one sync/pricing job runs at a time.

job_state: dict = {
    "running":  False,
    "job_type": None,      # 'sync_full' | 'sync_incremental' | 'pricing'
    "done":     0,
    "total":    0,
    "message":  "Idle",
    "error":    None,
}

_job_lock = threading.Lock()


def _update_job(done: int, total: int, message: str):
    """Progress callback passed into sync/pricing workers."""
    job_state["done"]    = done
    job_state["total"]   = total
    job_state["message"] = message


def _run_job(job_fn):
    """Wrapper that marks the job as finished when complete."""
    try:
        job_fn()
    except Exception as e:
        job_state["error"]   = str(e)
        job_state["message"] = f"Error: {e}"
    finally:
        job_state["running"] = False


def _with_suggested_price(release: dict) -> dict:
    """
    Pre-fill suggestion for the label price. A relabel starts from the price
    last printed; otherwise the cached lowest ask. Either only if it is in the
    currency currently selected — an AUD figure must not pre-fill as a ¥ price
    after a currency switch.
    """
    suggested, source = None, None
    if (release.get("last_label_price") is not None
            and release.get("last_label_currency") == Config.CURRENCY):
        suggested, source = whole_price(release["last_label_price"]), "label"
    elif release.get("currency") == Config.CURRENCY:
        suggested = whole_price(release.get("lowest_price"))
        source = "market" if suggested is not None else None
    release["suggested_price"] = suggested
    release["suggested_from"] = source
    return release


def _list_args():
    search   = request.args.get("q", "").strip()
    page     = max(request.args.get("page", 1, type=int) or 1, 1)
    per_page = min(max(request.args.get("per_page", 50, type=int) or 50, 1), 200)
    return search, page, per_page


# ── Page routes ───────────────────────────────────────────────────────────────

@app.route("/")
def dashboard():
    conn = get_connection()
    try:
        dash         = get_dashboard(conn)
        last_full    = get_last_sync(conn, "full")
        last_pricing = get_last_sync(conn, "pricing")
    finally:
        conn.close()

    # How long the last full sync took, to set expectations on the button.
    full_secs = None
    if last_full and last_full.get("started_at") and last_full.get("completed_at"):
        try:
            full_secs = max(1, round((
                datetime.fromisoformat(last_full["completed_at"]) -
                datetime.fromisoformat(last_full["started_at"])).total_seconds()))
        except ValueError:
            pass

    return render_template(
        "index.html",
        page="dashboard",
        full_secs=full_secs,
        dash=dash,
        last_full=last_full,
        last_pricing=last_pricing,
        price_ttl=Config.PRICING_CACHE_TTL,
        config_errors=Config.validate(),
    )


@app.route("/collection")
def collection_page():
    search, page, per_page = _list_args()
    conn = get_connection()
    try:
        result = get_releases(conn, search=search, page=page, per_page=per_page,
                              label_filter=request.args.get("filter", "all"),
                              sort=request.args.get("sort", "added"))
        last_pricing = get_last_sync(conn, "pricing")
    finally:
        conn.close()

    return render_template("index.html", collection=result, search=search,
                           last_pricing=last_pricing, page="collection")


@app.route("/sold")
def sold_page():
    """Releases a full sync no longer found on Discogs — sold, traded or deleted."""
    search, page, per_page = _list_args()
    conn = get_connection()
    try:
        result = get_releases(conn, search=search, page=page, per_page=per_page,
                              removed=True)
    finally:
        conn.close()

    return render_template("index.html", collection=result, search=search, page="sold")


@app.route("/release/<int:release_id>")
def release_detail(release_id: int):
    conn = get_connection()
    try:
        release    = get_release_by_id(conn, release_id)
        templates  = get_templates(conn)
    finally:
        conn.close()

    if not release:
        abort(404)

    return render_template("index.html", release=_with_suggested_price(release),
                           templates=templates, page="release")


# ── JSON API ──────────────────────────────────────────────────────────────────

@app.route("/api/settings/currency", methods=["PUT"])
def api_set_currency():
    """Change the pricing/label currency from the dashboard dropdown."""
    data = request.get_json(silent=True) or {}
    code = (data.get("currency") or "").strip().upper()
    if code not in Config.CURRENCY_SYMBOLS:
        return jsonify({"error": f"Unsupported currency '{code}'"}), 400
    conn = get_connection()
    try:
        set_setting(conn, "currency", code)
    finally:
        conn.close()
    Config.CURRENCY = code
    return jsonify({"currency": code, "symbol": Config.currency_symbol()})


@app.route("/api/sync/start", methods=["POST"])
def api_sync_start():
    data      = request.get_json(silent=True) or {}
    sync_type = data.get("type", "full")  # 'full' or 'incremental'

    with _job_lock:
        if job_state["running"]:
            return jsonify({"error": "A job is already running"}), 409

        job_state.update({
            "running":  True,
            "job_type": f"sync_{sync_type}",
            "done":     0,
            "total":    0,
            "message":  "Starting...",
            "error":    None,
        })

    def job():
        syncer = CollectionSync(progress_callback=_update_job)
        if sync_type == "incremental":
            syncer.incremental_sync()
        else:
            syncer.full_sync()

    t = threading.Thread(target=_run_job, args=(job,), daemon=True)
    t.start()

    return jsonify({"status": "started", "type": sync_type})


@app.route("/api/pricing/start", methods=["POST"])
def api_pricing_start():
    data  = request.get_json(silent=True) or {}
    force = data.get("force", False)

    with _job_lock:
        if job_state["running"]:
            return jsonify({"error": "A job is already running"}), 409

        job_state.update({
            "running":  True,
            "job_type": "pricing",
            "done":     0,
            "total":    0,
            "message":  "Starting pricing refresh...",
            "error":    None,
        })

    def job():
        refresher = PricingRefresh(progress_callback=_update_job)
        refresher.run(force=force)

    t = threading.Thread(target=_run_job, args=(job,), daemon=True)
    t.start()

    return jsonify({"status": "started", "force": force})


@app.route("/api/sync/status")
def api_sync_status():
    """Frontend polls this while a job is running."""
    state = dict(job_state)
    if state["total"] > 0:
        state["percent"] = round((state["done"] / state["total"]) * 100)
    else:
        state["percent"] = 0
    return jsonify(state)


@app.route("/api/collection")
def api_collection():
    search, page, per_page = _list_args()
    removed = request.args.get("removed", "").lower() in ("1", "true", "yes")

    conn = get_connection()
    try:
        result = get_releases(conn, search=search, page=page, per_page=per_page,
                              removed=removed,
                              label_filter=request.args.get("filter", "all"),
                              sort=request.args.get("sort", "added"))
    finally:
        conn.close()

    return jsonify(result)


@app.route("/api/release/<int:release_id>")
def api_release_detail(release_id: int):
    """JSON detail for a single release — used by the label print modal."""
    conn = get_connection()
    try:
        release = get_release_by_id(conn, release_id)
    finally:
        conn.close()
    if not release:
        abort(404)
    return jsonify(_with_suggested_price(dict(release)))


@app.route("/api/release/<int:release_id>/pricing/refresh", methods=["POST"])
def api_refresh_release_pricing(release_id: int):
    """Fetch fresh pricing for one release only (the dashboard job reprices everything)."""
    conn = get_connection()
    try:
        release = get_release_by_id(conn, release_id)
        if not release:
            abort(404)
        pricing = fetch_pricing_for_release(release_id)
        if pricing is None:
            return jsonify({"error": "Discogs did not return pricing (rate limited or offline)"}), 502
        upsert_pricing(conn, pricing)
        conn.commit()
    finally:
        conn.close()
    return jsonify(pricing)


@app.route("/api/release/<int:release_id>/notes", methods=["PUT"])
def api_update_notes(release_id: int):
    """Save user notes for a release (used in label editor, Phase 2)."""
    data  = request.get_json(silent=True) or {}
    notes = data.get("notes", "")

    conn = get_connection()
    try:
        conn.execute(
            "UPDATE releases SET user_notes = ?, updated_at = datetime('now') WHERE id = ?",
            (notes, release_id)
        )
        conn.commit()
        updated = conn.execute(
            "SELECT id, user_notes FROM releases WHERE id = ?", (release_id,)
        ).fetchone()
    finally:
        conn.close()

    if not updated:
        abort(404)

    return jsonify({"id": release_id, "user_notes": notes})


# ── Phase 2: Template pages + API ─────────────────────────────────────────────

@app.route("/templates")
def templates_page():
    conn = get_connection()
    try:
        templates = get_templates(conn)
    finally:
        conn.close()
    return render_template("index.html", templates=templates, page="templates")


@app.route("/queue")
def queue_page():
    conn = get_connection()
    try:
        queue_items = get_queue(conn, status="pending")
        stats       = get_queue_stats(conn)
        templates   = get_templates(conn)
    finally:
        conn.close()
    return render_template("index.html", queue_items=queue_items,
                           queue_stats=stats, templates=templates, page="queue")


@app.route("/api/templates", methods=["GET"])
def api_get_templates():
    conn = get_connection()
    try:
        templates = get_templates(conn)
    finally:
        conn.close()
    return jsonify(templates)


@app.route("/api/templates", methods=["POST"])
def api_create_template():
    data      = request.get_json(silent=True) or {}
    name      = (data.get("name") or "").strip()
    config    = data.get("config") or {}
    is_def    = bool(data.get("is_default", False))
    if not name:
        return jsonify({"error": "name is required"}), 400
    conn = get_connection()
    try:
        tid = create_template(conn, name, config, is_def)
    finally:
        conn.close()
    return jsonify({"id": tid, "name": name}), 201


@app.route("/api/templates/<int:template_id>", methods=["PUT"])
def api_update_template(template_id: int):
    data   = request.get_json(silent=True) or {}
    name   = (data.get("name") or "").strip()
    config = data.get("config") or {}
    if not name:
        return jsonify({"error": "name is required"}), 400
    conn = get_connection()
    try:
        ok = update_template(conn, template_id, name, config)
    finally:
        conn.close()
    if not ok:
        abort(404)
    return jsonify({"id": template_id, "name": name})


@app.route("/api/templates/<int:template_id>/default", methods=["PUT"])
def api_set_default_template(template_id: int):
    conn = get_connection()
    try:
        ok = set_default_template(conn, template_id)
    finally:
        conn.close()
    if not ok:
        abort(404)
    return jsonify({"id": template_id, "is_default": True})


@app.route("/api/templates/<int:template_id>", methods=["DELETE"])
def api_delete_template(template_id: int):
    conn = get_connection()
    try:
        ok = delete_template(conn, template_id)
    finally:
        conn.close()
    if not ok:
        abort(404)
    return jsonify({"deleted": True})


# ── Phase 2: Queue API ─────────────────────────────────────────────────────────

@app.route("/api/queue", methods=["GET"])
def api_get_queue():
    status = request.args.get("status", "pending")
    conn = get_connection()
    try:
        items = get_queue(conn, status=status)
    finally:
        conn.close()
    return jsonify(items)


GRADES = {"M", "NM", "VG+", "VG", "G+", "G", "F", "P"}


def _bad_request(msg: str):
    return jsonify({"error": msg}), 400


def _as_id(value) -> int | None:
    """Accept a positive int (or numeric string) id; anything else → None."""
    if isinstance(value, bool):
        return None
    try:
        num = int(value)
    except (TypeError, ValueError):
        return None
    return num if num > 0 and str(num) == str(value).strip() else None


def _validate_template_id(conn, value):
    """Return (template_id | None, error | None). Blank/None = no template."""
    if value in (None, ""):
        return None, None
    tid = _as_id(value)
    if tid is None or not get_template_by_id(conn, tid):
        return None, f"Template {value!r} does not exist"
    return tid, None


@app.route("/api/queue", methods=["POST"])
def api_add_to_queue():
    data = request.get_json(silent=True) or {}

    release_id = _as_id(data.get("release_id"))
    if release_id is None:
        return _bad_request("release_id must be a positive integer")

    raw_price = data.get("user_price")
    if raw_price in (None, ""):
        user_price = None
    elif isinstance(raw_price, bool) or whole_price(raw_price) is None:
        return _bad_request("user_price must be a non-negative number or blank")
    else:
        user_price = float(raw_price)

    user_notes = data.get("user_notes") or ""
    if not isinstance(user_notes, str):
        return _bad_request("user_notes must be text")

    # None = inherit the release's grade; '' = explicitly no grade
    media_condition = data.get("media_condition")
    if media_condition is not None and media_condition != "" and media_condition not in GRADES:
        return _bad_request(f"media_condition must be one of {sorted(GRADES)} or blank")

    conn = get_connection()
    try:
        if not get_release_by_id(conn, release_id):
            return _bad_request(f"Release {release_id} is not in the collection")
        template_id, err = _validate_template_id(conn, data.get("template_id"))
        if err:
            return _bad_request(err)
        item_id = add_to_queue(conn, release_id, user_price, template_id,
                               user_notes, media_condition)
    finally:
        conn.close()
    return jsonify({"id": item_id}), 201


@app.route("/api/queue/bulk", methods=["POST"])
def api_bulk_add_to_queue():
    """Add multiple releases to the queue from the collection multi-select."""
    data        = request.get_json(silent=True) or {}
    raw_ids     = data.get("release_ids") or []
    if not isinstance(raw_ids, list) or not raw_ids:
        return _bad_request("release_ids must be a non-empty list")
    release_ids = [_as_id(r) for r in raw_ids]
    if None in release_ids:
        return _bad_request("release_ids must all be positive integers")

    conn = get_connection()
    try:
        template_id, err = _validate_template_id(conn, data.get("template_id"))
        if err:
            return _bad_request(err)
        # Check every id up front so a bad one can't leave a half-added batch
        placeholders = ",".join("?" * len(set(release_ids)))
        found = {r["id"] for r in conn.execute(
            f"SELECT id FROM releases WHERE id IN ({placeholders})", list(set(release_ids)))}
        missing = sorted(set(release_ids) - found)
        if missing:
            return _bad_request(f"Not in the collection: {missing[:10]}")
        added = [add_to_queue(conn, rid, None, template_id, "") for rid in release_ids]
    finally:
        conn.close()
    return jsonify({"added": len(added), "ids": added}), 201


@app.route("/api/queue/<int:item_id>", methods=["DELETE"])
def api_remove_from_queue(item_id: int):
    conn = get_connection()
    try:
        ok = remove_from_queue(conn, item_id)
    finally:
        conn.close()
    if not ok:
        abort(404)
    return jsonify({"deleted": True})


@app.route("/api/queue", methods=["DELETE"])
def api_clear_queue():
    conn = get_connection()
    try:
        count = clear_queue(conn)
    finally:
        conn.close()
    return jsonify({"cleared": count})


@app.route("/api/label/export")
def api_export_single_label():
    """Generate a single-label PDF on demand — no queue involved."""
    release_id  = request.args.get("release_id",  type=int)
    user_price  = request.args.get("user_price",  type=float)
    user_notes  = request.args.get("user_notes",  default="")
    template_id = request.args.get("template_id", type=int)
    media_condition = request.args.get("media_condition")  # absent = use release grade

    if not release_id:
        return jsonify({"error": "release_id is required"}), 400
    if user_price is not None and whole_price(user_price) is None:
        return jsonify({"error": "user_price must be a non-negative number"}), 400

    conn = get_connection()
    try:
        release  = get_release_by_id(conn, release_id)
        template = (get_template_by_id(conn, template_id) if template_id
                    else get_default_template(conn))
    finally:
        conn.close()

    if not release:
        abort(404)

    cfg = {}
    if template:
        try:
            cfg = json.loads(template["config"])
        except (json.JSONDecodeError, TypeError):
            pass
    if not cfg:
        cfg = {
            "show_price": True, "show_qr": True, "show_genre": True,
            "show_year": False, "show_notes": True, "show_label": False,
            "show_grade": False,
            "label_width_mm": 50, "label_height_mm": 50,
        }

    item = {
        "title":          release["title"],
        "artist":         release["artist"],
        "genres":         release["genres"],
        "year":           release["year"],
        "label":          release["label"],
        "catalog_number": release["catalog_number"],
        "discogs_url":    release["discogs_url"],
        "user_price":     user_price,
        "user_notes":     user_notes,
        "media_condition": (media_condition if media_condition is not None
                            else release.get("media_condition")),
        "config":         cfg,
    }

    pdf_bytes = render_labels_pdf([item])
    # HTTP headers are Latin-1 only: a Japanese title here used to abort the
    # download. Send an ASCII fallback plus the real name as RFC 5987 UTF-8.
    name = "".join(c for c in (release["title"] or "")[:50]
                   if c.isalnum() or c in " -_").strip().replace(" ", "_") or str(release_id)
    ascii_name = name.encode("ascii", "ignore").decode().strip("_") or str(release_id)
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition":
                 f'attachment; filename="{ascii_name}.pdf"; '
                 f"filename*=UTF-8''{quote(name)}.pdf"},
    )


@app.route("/api/queue/export")
def api_export_queue():
    """Generate and download a PDF of all pending queue items, then mark printed."""
    conn = get_connection()
    try:
        items = get_queue(conn, status="pending")
        if not items:
            return jsonify({"error": "Queue is empty"}), 400

        for item in items:
            raw = item.get("template_config") or "{}"
            try:
                item["config"] = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                item["config"] = {
                    "show_price": True, "show_qr": True, "show_genre": True,
                    "show_year": False, "show_notes": True, "show_label": False,
                    "show_grade": False,
                    "label_width_mm": 50, "label_height_mm": 50,
                }

        pdf_bytes = render_labels_pdf(items)
        mark_printed(conn, [item["id"] for item in items])
    finally:
        conn.close()

    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=labels_{date.today()}.pdf"},
    )


# ── Phase 2: QR code endpoint ─────────────────────────────────────────────────

@app.route("/api/qr/<int:release_id>")
def api_qr_code(release_id: int):
    """Return a QR code PNG for a release's Discogs URL (used by label preview)."""
    conn = get_connection()
    try:
        release = get_release_by_id(conn, release_id)
    finally:
        conn.close()
    if not release:
        abort(404)
    png = generate_qr_png(release["discogs_url"])
    return Response(png, mimetype="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    errors = Config.validate()
    if errors:
        print("\n⚠  Configuration errors:")
        for e in errors:
            print(f"   • {e}")
        print("\nCopy .env.example to .env and fill in your Discogs credentials.\n")

    init_db()
    conn = get_connection()
    try:
        seed_default_template(conn)
        interrupted = close_interrupted_jobs(conn)
        if interrupted:
            print(f"[DB] Closed {interrupted} job(s) left 'running' by a previous run")
        # A currency chosen from the dashboard overrides the .env default
        saved_currency = get_setting(conn, "currency")
        if saved_currency in Config.CURRENCY_SYMBOLS:
            Config.CURRENCY = saved_currency
    finally:
        conn.close()
    print(f"\n✓  Discogs Label Tool running at http://localhost:{Config.PORT}\n")
    app.run(debug=Config.DEBUG, port=Config.PORT, use_reloader=False)
