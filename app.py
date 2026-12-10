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
    update_queue_item,
    set_queue_template,
    get_printed_batches,
    reprint,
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


@app.template_filter("long_date")
def long_date(value) -> str:
    """'7 Aug 2026'."""
    dt = _parse_when(value)
    return f"{dt.day} {dt.strftime('%b %Y')}" if dt else ""


@app.template_filter("clock")
def clock(value) -> str:
    dt = _parse_when(value)
    return dt.strftime("%H:%M") if dt else ""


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
    tab    = "printed" if request.args.get("tab") == "printed" else "ready"
    search = request.args.get("q", "").strip()
    conn = get_connection()
    try:
        queue_items = get_queue(conn, status="pending")
        stats       = get_queue_stats(conn)
        templates   = get_templates(conn)
        batches     = get_printed_batches(conn, search) if tab == "printed" else []
    finally:
        conn.close()

    for item in queue_items:
        _with_label_config(item)
        # Market hint only when it's in the currency the label will print in
        item["market_hint"] = (item["lowest_price"]
                               if item.get("market_currency") == Config.CURRENCY else None)
    template_ids = {i["template_id"] for i in queue_items}
    queue_template = template_ids.pop() if len(template_ids) == 1 else "mixed"

    # What the page script needs to draw each label's preview
    queue_js = []
    for i in queue_items:
        try:
            genres = json.loads(i.get("genres") or "[]")
        except ValueError:
            genres = []
        queue_js.append({
            "id": i["id"], "template_id": i["template_id"],
            "title": i["title"] or "", "artist": i["artist"] or "", "year": i["year"],
            "label": " · ".join(x for x in (i["label"], i["catalog_number"]) if x),
            "genres": genres[:2], "qr": f"/api/qr/{i['release_id']}",
            "price": whole_price(i["user_price"]), "grade": i["media_condition"] or "",
            "notes": i["user_notes"] or "",
        })
    template_configs = {}
    for t in templates:
        try:
            template_configs[t["id"]] = json.loads(t["config"] or "{}")
        except ValueError:
            template_configs[t["id"]] = {}

    return render_template("index.html", page="queue", tab=tab, search=search,
                           queue_items=queue_items, queue_stats=stats,
                           templates=templates, batches=batches,
                           queue_template=queue_template, queue_js=queue_js,
                           template_configs=template_configs,
                           default_label_config=DEFAULT_LABEL_CONFIG)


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

DEFAULT_LABEL_CONFIG = {
    "show_price": True, "show_qr": True, "show_genre": True,
    "show_year": False, "show_notes": True, "show_label": False,
    "show_grade": False,
    "label_width_mm": 50, "label_height_mm": 50,
}


def _with_label_config(item: dict) -> dict:
    """Parse a queue row's template config (fall back to the defaults)."""
    try:
        item["config"] = json.loads(item.get("template_config") or "") or dict(DEFAULT_LABEL_CONFIG)
    except (json.JSONDecodeError, TypeError):
        item["config"] = dict(DEFAULT_LABEL_CONFIG)
    return item


def _parse_price(raw):
    """(value, error): blank → None; else a non-negative number."""
    if raw in (None, ""):
        return None, None
    if isinstance(raw, bool) or whole_price(raw) is None:
        return None, "user_price must be a non-negative number or blank"
    return float(raw), None


def _parse_grade(raw):
    """(value, error): None = inherit the release's grade; '' = no grade."""
    if raw is not None and raw != "" and raw not in GRADES:
        return None, f"media_condition must be one of {sorted(GRADES)} or blank"
    return raw, None


def _id_list(raw) -> list[int] | None:
    if not isinstance(raw, list) or not raw:
        return None
    ids = [_as_id(v) for v in raw]
    return None if None in ids else ids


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

    user_price, err = _parse_price(data.get("user_price"))
    if err:
        return _bad_request(err)

    user_notes = data.get("user_notes") or ""
    if not isinstance(user_notes, str):
        return _bad_request("user_notes must be text")

    media_condition, err = _parse_grade(data.get("media_condition"))
    if err:
        return _bad_request(err)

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


@app.route("/api/queue/<int:item_id>", methods=["PATCH"])
def api_update_queue_item(item_id: int):
    """Edit price, grade or notes of a label waiting to print."""
    data = request.get_json(silent=True) or {}
    fields = {}
    if "user_price" in data:
        fields["user_price"], err = _parse_price(data["user_price"])
        if err:
            return _bad_request(err)
    if "media_condition" in data:
        fields["media_condition"], err = _parse_grade(data["media_condition"])
        if err:
            return _bad_request(err)
    if "user_notes" in data:
        if not isinstance(data["user_notes"], str):
            return _bad_request("user_notes must be text")
        fields["user_notes"] = data["user_notes"].strip()
    if not fields:
        return _bad_request("Nothing to update")
    conn = get_connection()
    try:
        ok = update_queue_item(conn, item_id, fields)
    finally:
        conn.close()
    if not ok:
        return jsonify({"error": "That label is no longer waiting to print"}), 404
    return jsonify({"updated": True})


@app.route("/api/queue/template", methods=["PUT"])
def api_set_queue_template():
    """Use one template for every label waiting to print."""
    data = request.get_json(silent=True) or {}
    conn = get_connection()
    try:
        template_id, err = _validate_template_id(conn, data.get("template_id"))
        if err:
            return _bad_request(err)
        count = set_queue_template(conn, template_id)
    finally:
        conn.close()
    return jsonify({"updated": count})


@app.route("/api/queue/mark-printed", methods=["POST"])
def api_mark_printed():
    """Confirm a downloaded batch printed: only the labels listed, so one
    queued in another tab after the download isn't swept in."""
    ids = _id_list((request.get_json(silent=True) or {}).get("ids"))
    if ids is None:
        return _bad_request("ids must be a non-empty list of queue item ids")
    conn = get_connection()
    try:
        count = mark_printed(conn, ids)
    finally:
        conn.close()
    return jsonify({"printed": count})


@app.route("/api/queue/reprint", methods=["POST"])
def api_reprint():
    """Queue printed labels again (one label or a whole batch)."""
    ids = _id_list((request.get_json(silent=True) or {}).get("ids"))
    if ids is None:
        return _bad_request("ids must be a non-empty list of printed label ids")
    conn = get_connection()
    try:
        result = reprint(conn, ids)
    finally:
        conn.close()
    return jsonify(result), 201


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
        cfg = dict(DEFAULT_LABEL_CONFIG)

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
    """
    Download a PDF of the labels waiting to print. Does NOT mark them
    printed — the queue page asks for that once the user has checked the
    printout (POST /api/queue/mark-printed), so a failed print loses nothing.
    ?ids=1,2,3 limits the PDF to exactly the labels shown on the page.
    """
    conn = get_connection()
    try:
        items = get_queue(conn, status="pending")
    finally:
        conn.close()

    raw_ids = request.args.get("ids", "").strip()
    if raw_ids:
        wanted = _id_list(raw_ids.split(","))
        if wanted is None:
            return _bad_request("ids must be a comma-separated list of ids")
        items = [i for i in items if i["id"] in set(wanted)]
    if not items:
        return jsonify({"error": "Nothing waiting to print"}), 400

    pdf_bytes = render_labels_pdf([_with_label_config(i) for i in items])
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
