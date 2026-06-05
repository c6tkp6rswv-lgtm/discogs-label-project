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

import threading
from flask import Flask, render_template, request, jsonify, abort

from config import Config
from database import (
    init_db,
    get_connection,
    get_releases,
    get_release_by_id,
    get_collection_stats,
    get_last_sync,
)
from sync import CollectionSync
from pricing import PricingRefresh


# ── App setup ─────────────────────────────────────────────────────────────────

app = Flask(__name__)
app.secret_key = Config.SECRET_KEY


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
    page     = int(request.args.get("page", 1))
    per_page = int(request.args.get("per_page", 50))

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
        release = get_release_by_id(conn, release_id)
    finally:
        conn.close()

    if not release:
        abort(404)

    return render_template("index.html", release=release, page="release")


# ── JSON API ──────────────────────────────────────────────────────────────────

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
    page     = int(request.args.get("page", 1))
    per_page = min(int(request.args.get("per_page", 50)), 200)

    conn = get_connection()
    try:
        result = get_releases(conn, search=search, page=page, per_page=per_page)
    finally:
        conn.close()

    return jsonify(result)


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


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    errors = Config.validate()
    if errors:
        print("\n⚠  Configuration errors:")
        for e in errors:
            print(f"   • {e}")
        print("\nCopy .env.example to .env and fill in your Discogs credentials.\n")

    init_db()
    print(f"\n✓  Discogs Label Tool running at http://localhost:{Config.PORT}\n")
    app.run(debug=Config.DEBUG, port=Config.PORT, use_reloader=False)
