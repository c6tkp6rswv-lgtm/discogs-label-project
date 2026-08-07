"""
app.py — Flask web application.

Routes:
  GET  /                      Dashboard (stats, sync controls)
  GET  /collection             Browse collection (with search + pagination)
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
from datetime import date
from flask import Flask, render_template, request, jsonify, abort, Response

from config import Config
from database import (
    init_db,
    get_connection,
    get_setting,
    set_setting,
    get_releases,
    get_release_by_id,
    get_collection_stats,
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
from labels import generate_qr_png, render_labels_pdf


# ── App setup ─────────────────────────────────────────────────────────────────

app = Flask(__name__)
app.secret_key = Config.SECRET_KEY
app.jinja_env.filters["fromjson"] = json.loads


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


# ── Page routes ───────────────────────────────────────────────────────────────

@app.route("/")
def dashboard():
    conn = get_connection()
    try:
        stats     = get_collection_stats(conn)
        last_sync = get_last_sync(conn)
    finally:
        conn.close()

    config_errors = Config.validate()
    return render_template(
        "index.html",
        stats=stats,
        last_sync=last_sync,
        config_errors=config_errors,
    )


@app.route("/collection")
def collection_page():
    search   = request.args.get("q", "")
    page     = max(request.args.get("page", 1, type=int) or 1, 1)
    per_page = min(max(request.args.get("per_page", 50, type=int) or 50, 1), 200)

    conn = get_connection()
    try:
        result = get_releases(conn, search=search, page=page, per_page=per_page)
    finally:
        conn.close()

    return render_template("index.html", collection=result, search=search, page="collection")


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

    return render_template("index.html", release=release, templates=templates, page="release")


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
    search   = request.args.get("q", "")
    page     = max(request.args.get("page", 1, type=int) or 1, 1)
    per_page = min(max(request.args.get("per_page", 50, type=int) or 50, 1), 200)

    conn = get_connection()
    try:
        result = get_releases(conn, search=search, page=page, per_page=per_page)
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
    return jsonify(dict(release))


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


@app.route("/api/queue", methods=["POST"])
def api_add_to_queue():
    data       = request.get_json(silent=True) or {}
    release_id = data.get("release_id")
    if not release_id:
        return jsonify({"error": "release_id is required"}), 400
    user_price  = data.get("user_price")       # float or None
    template_id = data.get("template_id")
    user_notes  = data.get("user_notes", "")
    media_condition = data.get("media_condition")  # None = inherit release grade
    conn = get_connection()
    try:
        item_id = add_to_queue(conn, release_id, user_price, template_id,
                               user_notes, media_condition)
    finally:
        conn.close()
    return jsonify({"id": item_id}), 201


@app.route("/api/queue/bulk", methods=["POST"])
def api_bulk_add_to_queue():
    """Add multiple releases to the queue from the collection multi-select."""
    data        = request.get_json(silent=True) or {}
    release_ids = data.get("release_ids") or []
    template_id = data.get("template_id")
    if not release_ids:
        return jsonify({"error": "release_ids is required"}), 400
    conn = get_connection()
    try:
        added = []
        for rid in release_ids:
            added.append(add_to_queue(conn, rid, None, template_id, ""))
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
    safe = "".join(c for c in (release["title"] or "")[:50]
                   if c.isalnum() or c in " -_").strip().replace(" ", "_")
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={safe or release_id}.pdf"},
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
        # A currency chosen from the dashboard overrides the .env default
        saved_currency = get_setting(conn, "currency")
        if saved_currency in Config.CURRENCY_SYMBOLS:
            Config.CURRENCY = saved_currency
    finally:
        conn.close()
    print(f"\n✓  Discogs Label Tool running at http://localhost:{Config.PORT}\n")
    app.run(debug=Config.DEBUG, port=Config.PORT, use_reloader=False)
