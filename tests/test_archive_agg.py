"""
test_archive_agg.py — Archiv verdichten, Spitzen erhalten, Speicherwarnung, Leeren.

Prüft die 5-min-Blöcke (Mittel, Minimum/Maximum mit Zeitpunkt, Relais-
Laufzeit und Starts), das Verdichten nach arch_raw_days in Tagesportionen,
die zusammengesetzte Chart-API (verdichtet + Rohdaten, alle Daten), die
Meldung bei knappem Speicher, das Leeren und die Migration v13 → v14.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from flask import Flask

import app.api.archive as archive
import app.db.archive_maintenance as maint_mod
from app.config import DevConfig
from app.db.archive_maintenance import ArchiveMaintenance, aggregate, CHUNK_SECS
from app.db.database import Database
from app.db.migrations import apply_migrations, CURRENT_SCHEMA_VERSION
from app.db.schema import ALL_TABLES, TABLE_CONFIG, AGG_BUCKET_SECS
from tests.test_phase1 import get_default_config
from tests.test_phase3 import make_db

DAY  = 86400
TICK = 10
T0   = 1_800_000_000.0 - 1_800_000_000.0 % DAY   # Tagesgrenze (UTC)


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send(self, subject, body, priority="high", tags=None):
        self.sent.append(subject)


def raw(ts, temp=14.0, hum=75.0, cool=0, mois=0):
    return {
        "timestamp": ts, "mode": 1, "riping_pgm": 0, "riping_step": 0,
        "temp_intern": temp, "hum_intern": hum, "temp_extern": None, "hum_extern": None,
        "abs_hum_intern": 9.0, "abs_hum_extern": None, "weight": None,
        "relay_heat": 0, "relay_cool": cool, "relay_mois": mois, "relay_fanu": 0, "relay_fana": 0,
        "target_temp": 13.8, "target_hum": 75.0,
    }


def insert(db, rows):
    cols = list(rows[0])
    db.executemany(
        f"INSERT INTO state_archive ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)})",
        rows,
    )


def fill(db, start, end, **kw):
    insert(db, [raw(start + i * TICK, **kw) for i in range(int((end - start) // TICK))])


# ── Blöcke ────────────────────────────────────────────────────────────────────

def test_aggregate_values_and_peaks():
    print("── Block: Mittel, Spitzen mit Zeitpunkt ─────────")
    rows = [raw(T0 + i * TICK, hum=75.0) for i in range(30)]
    rows[7]["hum_intern"]  = 68.2                       # Delle am Kühlende
    rows[20]["hum_intern"] = 78.1
    rows[25]["hum_intern"] = 78.1                       # gleiche Spitze später
    b = aggregate(rows)
    assert len(b) == 1 and b[0]["ts"] == T0 and b[0]["n"] == 30
    assert b[0]["hum_intern_min"] == 68.2 and b[0]["hum_intern_min_ts"] == T0 + 70
    assert b[0]["hum_intern_max"] == 78.1 and b[0]["hum_intern_max_ts"] == T0 + 200
    assert abs(b[0]["hum_intern_avg"] - (75 * 27 + 68.2 + 78.1 * 2) / 30) < 1e-9
    assert b[0]["temp_extern_avg"] is None
    print("  Minimum 68,2 bei +70 s, Maximum 78,1 bei +200 s ✓")


def test_aggregate_relays():
    print("── Block: Relais-Laufzeit und Starts ────────────")
    pattern = [0] * 5 + [1] * 4 + [0] * 6 + [1] * 3 + [0] * 12     # 2 Starts, 7 × 10 s
    rows = [raw(T0 + i * TICK, cool=c) for i, c in enumerate(pattern)]
    b = aggregate(rows, prev=raw(T0 - TICK, cool=1))
    assert b[0]["relay_cool_secs"] == 70 and b[0]["relay_cool_starts"] == 2
    b = aggregate([raw(T0, cool=1)] + rows[1:], prev=raw(T0 - TICK, cool=0))
    assert b[0]["relay_cool_starts"] == 3, "Start an der Grenze zählt mit prev"
    print("  70 s, 2 Starts (Start an der Grenze mit Vorgänger) ✓")


def test_aggregate_buckets():
    print("── Blöcke à 5 min ───────────────────────────────")
    rows = [raw(T0 + i * TICK) for i in range(90)]        # 15 min
    b = aggregate(rows)
    assert [x["ts"] for x in b] == [T0, T0 + 300, T0 + 600] and all(x["n"] == 30 for x in b)
    print("  3 Blöcke à 30 Messungen ✓")


# ── Verdichten ────────────────────────────────────────────────────────────────

def test_compact_after_raw_days():
    print("── Verdichten nach arch_raw_days ────────────────")
    db = make_db()
    assert db.fetchscalar("SELECT arch_raw_days FROM config") == 14
    now = T0 + 20 * DAY
    fill(db, T0 + 4 * DAY, T0 + 4 * DAY + 3600)           # 16 Tage alt
    fill(db, now - 3600, now)                              # aktuell
    m = ArchiveMaintenance(db, ":memory:")
    more = m.compact(now)
    assert not more
    assert db.fetchscalar("SELECT COUNT(*) FROM state_archive_agg") == 12
    assert db.fetchscalar("SELECT MIN(timestamp) FROM state_archive") >= now - 3600
    assert db.fetchscalar("SELECT COUNT(*) FROM state_archive") == 360
    print("  1 h alte Rohdaten → 12 Blöcke, aktuelle bleiben ✓")
    db.close()


def test_compact_in_chunks():
    print("── Rückstand in Portionen ───────────────────────")
    db = make_db()
    db.execute("UPDATE config SET arch_raw_days = 1")
    now = T0 + 4 * DAY
    for d in range(3):
        fill(db, T0 + d * DAY, T0 + d * DAY + 600)
    m = ArchiveMaintenance(db, ":memory:")
    assert m.compact(now) is True                          # erste Portion, Rest folgt
    assert db.fetchscalar("SELECT COUNT(*) FROM state_archive_agg") == 2
    while m.compact(now):
        pass
    assert db.fetchscalar("SELECT COUNT(*) FROM state_archive") == 0
    assert db.fetchscalar("SELECT COUNT(*) FROM state_archive_agg") == 6
    print(f"  je höchstens {CHUNK_SECS // 3600} h, am Ende alles verdichtet ✓")
    db.close()


def test_maybe_run_schedule():
    print("── Lauf stündlich, bei Rückstand jede Minute ────")
    db = make_db()
    db.execute("UPDATE config SET arch_raw_days = 1")
    for d in range(2):
        fill(db, T0 + d * DAY, T0 + d * DAY + 600)
    m = ArchiveMaintenance(db, ":memory:")
    now = T0 + 3 * DAY
    m.maybe_run(now)
    m.maybe_run(now + 30)                                  # noch nicht
    assert db.fetchscalar("SELECT COUNT(*) FROM state_archive") == 60
    m.maybe_run(now + 60)
    assert db.fetchscalar("SELECT COUNT(*) FROM state_archive") == 0
    print("  ✓")
    db.close()


def test_disk_warning_once(monkeypatch):
    print("── Meldung bei knappem Speicher (einmal) ────────")
    db = make_db()
    note = FakeNotifier()
    free = [400.0]
    monkeypatch.setattr(maint_mod, "disk_free_mb", lambda p: free[0])
    m = ArchiveMaintenance(db, ":memory:")
    m.check_disk(note); m.check_disk(note)
    assert note.sent == ["Speicher knapp"]
    free[0] = 520.0                                        # über 500, unter 550
    m.check_disk(note); free[0] = 450.0; m.check_disk(note)
    assert len(note.sent) == 1, "erst ab 10 % über der Grenze wieder scharf"
    free[0] = 600.0; m.check_disk(note); free[0] = 450.0; m.check_disk(note)
    assert len(note.sent) == 2
    print("  einmal, nach Erholung erneut ✓")
    db.close()


# ── API ───────────────────────────────────────────────────────────────────────

def client_for(db):
    flask_app = Flask(__name__)
    flask_app.db = db
    flask_app.db_path = ":memory:"
    flask_app.register_blueprint(archive.bp)
    return flask_app.test_client()


def test_api_combines_agg_and_raw(monkeypatch):
    print("── Chart-API: verdichtet + Rohdaten ─────────────")
    db = make_db()
    now = T0 + 20 * DAY
    monkeypatch.setattr(archive.time, "time", lambda: now)
    fill(db, now - 16 * DAY, now - 16 * DAY + 3600, hum=74.0)
    insert(db, [raw(now - 16 * DAY + 1000, hum=66.0)])    # Delle
    fill(db, now - 3600, now)
    ArchiveMaintenance(db, ":memory:").compact(now)
    rows = client_for(db).get("/api/archive?hours=0").get_json()
    agg = [r for r in rows if "hum_min" in r]
    assert len(agg) == 12 and len(rows) == 12 + 360, "ohne limit alle Blöcke"
    assert min(r["hum_min"] for r in agg) == 66.0, "Spitze bleibt erhalten"
    assert rows == sorted(rows, key=lambda r: r["ts"])
    assert rows[-1]["ts"] == now - TICK, "neuester Rohpunkt dabei"
    few = client_for(db).get("/api/archive?hours=0&limit=50").get_json()
    assert len(few) <= 52 and min(r["hum_min"] for r in few if "hum_min" in r) == 66.0
    assert client_for(db).get("/api/archive?hours=24").get_json()[0].get("hum_min") is None
    print(f"  {len(agg)} verdichtete + 360 Rohpunkte, Delle 66 % auch ausgedünnt ✓")
    db.close()


def test_api_count_and_purge():
    print("── Archiv-Info und Leeren ───────────────────────")
    db = make_db()
    now = T0 + 20 * DAY
    fill(db, T0, T0 + 600)
    fill(db, now - 600, now)
    ArchiveMaintenance(db, ":memory:").compact(now)
    c = client_for(db)
    info = c.get("/api/archive/count").get_json()
    assert info["total"] == 60 and info["agg_total"] == 2 and info["oldest"] == T0
    assert c.post("/api/archive/purge", json={}).status_code == 400
    r = c.post("/api/archive/purge", json={"confirm": True}).get_json()
    assert r["deleted"] == {"raw": 60, "agg": 2}
    info = c.get("/api/archive/count").get_json()
    assert info["total"] == 0 and info["agg_total"] == 0 and info["oldest"] is None
    print("  ohne Bestätigung abgelehnt, danach leer ✓")
    db.close()


def test_migration_v13_to_v14():
    print("── Migration v13 → v14 ──────────────────────────")
    db = Database(":memory:")
    db.connect()
    old = "\n".join(l for l in TABLE_CONFIG.splitlines()
                    if not l.strip().startswith(("arch_raw_days", "arch_min_free_mb")))
    for st in ALL_TABLES:
        db.execute(old if st is TABLE_CONFIG else st)
    db.execute("INSERT INTO schema_version (version, applied_at) VALUES (13, 0)")
    db.execute("INSERT INTO config (id) VALUES (1)")
    apply_migrations(db, get_default_config(DevConfig))
    row = db.fetchone("SELECT * FROM config")
    assert row["arch_raw_days"] == 14 and row["arch_min_free_mb"] == 500
    assert db.fetchscalar("SELECT MAX(version) FROM schema_version") == CURRENT_SCHEMA_VERSION >= 14
    assert db.fetchscalar("SELECT COUNT(*) FROM state_archive_agg") == 0
    print("  14 Tage, 500 MB, Tabelle da ✓")
    db.close()
