"""
api/archive.py — Historische Messdaten für Charts, Archiv-Info und Leeren.

Rohdaten (state_archive) decken die letzten arch_raw_days Tage ab, davor
liegen verdichtete 5-min-Blöcke (state_archive_agg). /api/archive setzt
beides zusammen; verdichtete Punkte tragen zusätzlich Minimum und Maximum.
"""

import math
import time
from flask import Blueprint, current_app, jsonify, request

from app.db.archive_maintenance import db_size_bytes, disk_free_mb, purge_archive
from app.db.schema import AGG_BUCKET_SECS

bp = Blueprint("archive", __name__)

_MAX_HOURS = 87600   # 10 Jahre; 0 = alle Daten

_COLUMNS = """
    timestamp       AS ts,
    temp_intern     AS temp,
    hum_intern      AS hum,
    weight,
    target_temp,
    target_hum,
    relay_heat,
    relay_cool,
    relay_mois,
    relay_fanu,
    relay_fana
"""

# Verdichtete Blöcke für die Anzeige erneut zusammenfassen: Mittel der
# Mittel, Spitzen bleiben Minimum/Maximum, Relais als Anteil der Laufzeit.
_AGG_COLUMNS = f"""
    MIN(ts)                  AS ts,
    AVG(temp_intern_avg)     AS temp,
    MIN(temp_intern_min)     AS temp_min,
    MAX(temp_intern_max)     AS temp_max,
    AVG(hum_intern_avg)      AS hum,
    MIN(hum_intern_min)      AS hum_min,
    MAX(hum_intern_max)      AS hum_max,
    AVG(weight)              AS weight,
    AVG(target_temp)         AS target_temp,
    AVG(target_hum)          AS target_hum,
""" + ",\n".join(
    f"    ROUND(SUM(relay_{r}_secs) * 1.0 / (COUNT(*) * {AGG_BUCKET_SECS}), 3) AS relay_{r}"
    for r in ("heat", "cool", "mois", "fanu", "fana")
)


@bp.get("/api/archive")
def get_archive():
    """
    Messdaten für Charts.

    Query-Parameter:
        hours  (int, default 24)   — Zeitraum in Stunden, 0 = alle Daten
        limit  (int, optional)     — Maximale Anzahl Datenpunkte (Downsampling)

    Gibt Liste von Objekten zurück:
    [{"ts": 1711000000, "temp": 14.1, "hum": 83.2, "weight": null}, ...]
    Verdichtete Punkte zusätzlich mit temp_min/temp_max/hum_min/hum_max,
    Relais dort als Anteil 0…1 statt 0/1.
    """
    try:
        hours = int(request.args.get("hours", 24))
    except (ValueError, TypeError):
        return jsonify({"error": "'hours' muss eine ganze Zahl sein"}), 400

    if not (0 <= hours <= _MAX_HOURS):
        return jsonify({"error": f"'hours' muss zwischen 0 und {_MAX_HOURS} liegen"}), 400

    # Optionales Downsampling
    limit = request.args.get("limit")
    if limit is not None:
        try:
            limit = int(limit)
        except (ValueError, TypeError):
            return jsonify({"error": "'limit' muss eine ganze Zahl sein"}), 400
        if limit < 3:
            return jsonify({"error": "'limit' muss ≥ 3 sein"}), 400

    now   = time.time()
    since = now - hours * 3600 if hours else 0.0
    db    = current_app.db

    raw_first = db.fetchscalar("SELECT MIN(timestamp) FROM state_archive")
    agg_first = db.fetchscalar(
        "SELECT MIN(ts) FROM state_archive_agg WHERE ts >= ?", (since - AGG_BUCKET_SECS,)
    )
    agg_end = raw_first if raw_first is not None else now
    use_agg = agg_first is not None and agg_first < agg_end

    # Punkte nach Zeitanteil auf beide Teile verteilen
    raw_limit = agg_limit = limit
    if use_agg and limit:
        start     = max(since, agg_first)
        agg_share = (agg_end - start) / max(now - start, 1)
        agg_limit = max(2, round(limit * agg_share))
        raw_limit = max(3, limit - agg_limit)

    rows = []
    if use_agg:
        agg_from = max(since, agg_first)
        width = AGG_BUCKET_SECS
        if agg_limit:
            width = max(1, math.ceil((agg_end - agg_from) / agg_limit / AGG_BUCKET_SECS)) * AGG_BUCKET_SECS
        rows += db.fetchall(
            f"""
            SELECT {_AGG_COLUMNS}
            FROM   state_archive_agg
            WHERE  ts >= :since AND ts < :end
            GROUP  BY CAST(ts / :w AS INTEGER)
            ORDER  BY ts ASC
            """,
            {"since": since - AGG_BUCKET_SECS, "end": agg_end, "w": width},
        )

    # Bei großem Archiv (30 Tage ≈ 260 000 Zeilen) schon in SQLite
    # ausdünnen: jede step-te id plus erster und letzter Punkt. Auf dem
    # Pi 3 0,4 s statt 5 s für alle Zeilen (ROW_NUMBER() wäre 5 s).
    n    = db.fetchscalar(
        "SELECT COUNT(*) FROM state_archive WHERE timestamp >= ?", (since,)
    ) or 0
    step = -(-n // (raw_limit - 2)) if raw_limit and n > raw_limit else 1

    rows += db.fetchall(
        f"""
        SELECT {_COLUMNS}
        FROM   state_archive
        WHERE  timestamp >= :since
          AND  (id % :step = 0
                OR id = (SELECT MIN(id) FROM state_archive WHERE timestamp >= :since)
                OR id = (SELECT MAX(id) FROM state_archive))
        ORDER  BY timestamp ASC
        """,
        {"since": since, "step": step},
    )

    return jsonify([dict(r) for r in rows])


@bp.get("/api/archive/count")
def get_archive_count():
    """Umfang des Archivs, Speicherplatz (Einstellungen → System)."""
    db    = current_app.db
    total = db.fetchscalar("SELECT COUNT(*) FROM state_archive") or 0

    since_24h = time.time() - 86400
    last_24h  = db.fetchscalar(
        "SELECT COUNT(*) FROM state_archive WHERE timestamp >= ?", (since_24h,)
    ) or 0

    raw_oldest = db.fetchscalar("SELECT MIN(timestamp) FROM state_archive")
    newest     = db.fetchscalar("SELECT MAX(timestamp) FROM state_archive")
    agg_total  = db.fetchscalar("SELECT COUNT(*) FROM state_archive_agg") or 0
    agg_oldest = db.fetchscalar("SELECT MIN(ts) FROM state_archive_agg")
    agg_newest = db.fetchscalar("SELECT MAX(ts) FROM state_archive_agg")

    path = getattr(current_app, "db_path", None)
    free = disk_free_mb(path) if path else None
    return jsonify({
        "total":      total,
        "last_24h":   last_24h,
        "oldest":     agg_oldest if agg_oldest is not None else raw_oldest,
        "newest":     newest if newest is not None else agg_newest,
        "raw_oldest": raw_oldest,
        "agg_total":  agg_total,
        "agg_oldest": agg_oldest,
        "db_mb":      round(db_size_bytes(path) / 1e6, 1) if path else None,
        "free_mb":    round(free) if free is not None else None,
    })


@bp.post("/api/archive/purge")
def purge():
    """Löscht das gesamte Archiv (Rohdaten + verdichtet). Body: {"confirm": true}."""
    body = request.get_json(silent=True) or {}
    if body.get("confirm") is not True:
        return jsonify({"error": "Bestätigung fehlt"}), 400
    deleted = purge_archive(current_app.db)
    return jsonify({"ok": True, "deleted": deleted})
