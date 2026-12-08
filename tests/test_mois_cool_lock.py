"""
test_mois_cool_lock.py — Befeuchter beim Kühlen: Mitlauf und Sperre.

Beim Kühlen fällt die Feuchte kurz, weil der Verdampfer kondensiert. Der
Befeuchter läuft beim Kühlstart kurz mit und bleibt danach aus, außer die
Feuchte liegt deutlich unter der Einschaltschwelle (mois_lock_bypass_pct).
Dazu Standardwerte, Abschalten (0) und Migrationen v10 → v11 → v12 → v16.
"""

import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.db.database import Database
from app.db.migrations import apply_migrations, CURRENT_SCHEMA_VERSION
from app.db.schema import ALL_TABLES, TABLE_CONFIG
from app.core.controller import MODE_AUTO, MODE_TEMP_ONLY
from app.config import DevConfig
from tests.test_phase1 import get_default_config
from tests.test_phase3 import make_db, make_controller


def make():
    """Soll 75 %rF, Hysterese 3 → Einschaltschwelle 72 %rF (wie auf dem Pi)."""
    db = make_db()
    ctrl, s, _ = make_controller(db)
    s.mode, s.target_hum, s.hum_hyst_mois, s.hum_offset_mois = MODE_AUTO, 75.0, 3.0, 0.4
    s.target_temp, s.temp_hyst_cool, s.temp_intern = 13.8, 1.0, 13.8
    s.compressor_last_off = 0
    s.mois_secs_cool_start = 0          # Mitlauf nur in den Mitlauf-Tests
    s.abs_hum_intern = s.abs_hum_extern = None
    return db, ctrl, s


def regulate(ctrl, s, hum):
    s.hum_intern = hum
    ctrl._regulate_humidity()
    return s.relay_mois


def start_cooling(ctrl, s, hum=76.0):
    """Kühlung schaltet ein, danach ein Feuchte-Regelschritt."""
    s.temp_intern = 14.9
    ctrl._regulate_temperature()
    assert s.relay_cool
    return regulate(ctrl, s, hum)


def test_defaults():
    print("── Standard: 10 min Sperre, 20 s Mitlauf ────────")
    db = make_db()
    row = db.fetchone("SELECT lock_secs_mois_after_cool, mois_secs_cool_start FROM config WHERE id = 1")
    assert row["lock_secs_mois_after_cool"] == 600 and row["mois_secs_cool_start"] == 20
    ctrl, s, _ = make_controller(db)
    assert (s.lock_secs_mois_after_cool, s.mois_secs_cool_start) == (600, 20)
    print("  600 s / 20 s ✓")
    db.close()


def test_runs_along_at_cooling_start():
    print("── Mitlauf beim Kühlstart ───────────────────────")
    db, ctrl, s = make()
    s.mois_secs_cool_start = 20
    assert start_cooling(ctrl, s, hum=76.0) is True, "läuft trotz Feuchte über Soll mit"
    assert regulate(ctrl, s, 74.0) is True
    s.mois_cool_pulse_end = time.time() - 1          # 20 s vorbei
    assert regulate(ctrl, s, 70.0) is False, "danach Sperre"
    assert s.mois_cool_pulse_end == 0 and s.mois_last_off > 0
    assert regulate(ctrl, s, 70.0) is False
    print("  20 s an, danach gesperrt ✓")
    db.close()


def test_no_run_along_when_off_or_temp_only():
    print("── Kein Mitlauf bei 0 oder nur Temperatur ───────")
    db, ctrl, s = make()
    assert start_cooling(ctrl, s) is False
    db.close()

    db, ctrl, s = make()
    s.mois_secs_cool_start, s.mode = 20, MODE_TEMP_ONLY
    s.temp_intern = 14.9
    ctrl._regulate()
    assert s.relay_cool and not s.relay_mois and not s.mois_cool_pulse_end
    print("  aus ✓")
    db.close()


def test_run_along_respects_fault():
    print("── Kein Mitlauf bei gesperrtem Befeuchter ───────")
    db, ctrl, s = make()
    s.mois_secs_cool_start, s.mois_fault = 20, True
    assert start_cooling(ctrl, s) is False
    print("  Trockenlauf-Sperre gilt ✓")
    db.close()


def test_running_humidifier_keeps_regulating():
    print("── Läuft er schon, kein Mitlauf-Ende ────────────")
    db, ctrl, s = make()
    s.mois_secs_cool_start = 20
    assert regulate(ctrl, s, 68.0) is True           # sehr trocken, Regelung
    assert start_cooling(ctrl, s, hum=68.5) is True
    assert not s.mois_cool_pulse_end, "Regelung bleibt zuständig"
    print("  Regelung schaltet weiter ✓")
    db.close()


def test_locked_while_cooling():
    print("── Während des Kühlens gesperrt ─────────────────")
    db, ctrl, s = make()
    s.relay_cool = True
    assert regulate(ctrl, s, 71.0) is False
    print("  71 %rF beim Kühlen: Befeuchter aus ✓")
    db.close()


def test_locked_after_cooling_then_free():
    print("── Nach Kühlende gesperrt, danach frei ──────────")
    db, ctrl, s = make()
    s.cool_last_off = time.time() - 300
    assert regulate(ctrl, s, 71.0) is False
    s.cool_last_off = time.time() - 601
    assert regulate(ctrl, s, 71.0) is True
    print("  5 min nach Kühlende aus, nach 10 min an ✓")
    db.close()


def test_bypass_when_very_dry():
    print("── Sehr trocken: Sperre wird übergangen ─────────")
    db, ctrl, s = make()
    assert s.mois_lock_bypass_pct == 6.0, "Standard 6 %rF"
    s.relay_cool = True
    limit = 75.0 - 3.0 - 6.0
    assert regulate(ctrl, s, limit + 0.1) is False
    assert regulate(ctrl, s, limit - 0.1) is True
    print(f"  unter {limit:g} %rF trotz Kühlen an ✓")
    db.close()


def test_cooling_dip_stays_locked():
    print("── Typischer Kühl-Einbruch bleibt gesperrt ──────")
    db, ctrl, s = make()
    s.cool_last_off = time.time() - 30           # wie auf dem Pi: 68 %rF kurz nach Kühlende
    for hum in (69.0, 68.0, 67.0):
        assert regulate(ctrl, s, hum) is False, hum
    print("  67–69 %rF nach dem Kühlen: Befeuchter aus ✓")
    db.close()


def test_bypass_adjustable():
    print("── Ausnahme einstellbar ─────────────────────────")
    db, ctrl, s = make()
    s.relay_cool, s.mois_lock_bypass_pct = True, 3.0
    assert regulate(ctrl, s, 69.1) is False
    assert regulate(ctrl, s, 68.9) is True
    print("  3 %rF: unter 69 %rF an ✓")
    db.close()


def test_bypass_zero_means_always_locked():
    print("── Ausnahme 0: Sperre gilt immer ────────────────")
    db, ctrl, s = make()
    s.relay_cool, s.mois_lock_bypass_pct = True, 0.0
    assert regulate(ctrl, s, 40.0) is False
    s.relay_cool, s.cool_last_off = False, time.time() - 601
    assert regulate(ctrl, s, 40.0) is True, "nach der Sperrzeit wieder frei"
    print("  auch bei 40 %rF gesperrt, danach frei ✓")
    db.close()


def test_running_humidifier_not_stopped():
    print("── Laufender Befeuchter wird nicht abgewürgt ────")
    db, ctrl, s = make()
    assert regulate(ctrl, s, 71.0) is True
    s.relay_cool = True
    assert regulate(ctrl, s, 71.5) is True
    print("  Sperre gilt nur für das Einschalten ✓")
    db.close()


def test_zero_disables_lock():
    print("── 0 = keine Sperre ─────────────────────────────")
    db, ctrl, s = make()
    s.lock_secs_mois_after_cool = 0
    s.relay_cool = True
    assert regulate(ctrl, s, 71.0) is True
    print("  Befeuchter beim Kühlen an ✓")
    db.close()


def test_migration_v10_to_v11():
    print("── Migration v10 → v11 ──────────────────────────")
    db = Database(":memory:")
    db.connect()
    old = "\n".join(l for l in TABLE_CONFIG.splitlines()
                    if not l.strip().startswith("lock_secs_mois_after_cool"))
    for st in ALL_TABLES:
        db.execute(old if st is TABLE_CONFIG else st)
    db.execute("INSERT INTO schema_version (version, applied_at) VALUES (10, 0)")
    db.execute("INSERT INTO config (id) VALUES (1)")
    apply_migrations(db, get_default_config(DevConfig))
    row = db.fetchone("SELECT lock_secs_mois_after_cool FROM config")
    assert row["lock_secs_mois_after_cool"] == 600
    assert db.fetchscalar("SELECT MAX(version) FROM schema_version") == CURRENT_SCHEMA_VERSION >= 11
    print("  Spalte mit 600 s ✓")
    db.close()


def test_migration_v11_to_v12():
    print("── Migration v11 → v12 ──────────────────────────")
    db = Database(":memory:")
    db.connect()
    old = "\n".join(l for l in TABLE_CONFIG.splitlines()
                    if not l.strip().startswith("mois_secs_cool_start"))
    for st in ALL_TABLES:
        db.execute(old if st is TABLE_CONFIG else st)
    db.execute("INSERT INTO schema_version (version, applied_at) VALUES (11, 0)")
    db.execute("INSERT INTO config (id) VALUES (1)")
    apply_migrations(db, get_default_config(DevConfig))
    row = db.fetchone("SELECT mois_secs_cool_start FROM config")
    assert row["mois_secs_cool_start"] == 20
    assert db.fetchscalar("SELECT MAX(version) FROM schema_version") == CURRENT_SCHEMA_VERSION >= 12
    print("  Spalte mit 20 s ✓")
    db.close()


def test_migration_v15_to_v16():
    print("── Migration v15 → v16 ──────────────────────────")
    db = Database(":memory:")
    db.connect()
    old = "\n".join(l for l in TABLE_CONFIG.splitlines()
                    if not l.strip().startswith(("mois_lock_bypass_pct", "fana_off_below")))
    for st in ALL_TABLES:
        db.execute(old if st is TABLE_CONFIG else st)
    db.execute("INSERT INTO schema_version (version, applied_at) VALUES (15, 0)")
    db.execute("INSERT INTO config (id) VALUES (1)")
    apply_migrations(db, get_default_config(DevConfig))
    row = db.fetchone("SELECT mois_lock_bypass_pct, fana_off_below FROM config")
    assert (row["mois_lock_bypass_pct"], row["fana_off_below"]) == (6.0, 1.0)
    assert db.fetchscalar("SELECT MAX(version) FROM schema_version") == CURRENT_SCHEMA_VERSION >= 16
    print("  Spalten mit 6 %rF / 1 %rF ✓")
    db.close()


def test_settings_persist_and_reload():
    print("── Neue Einstellungen speichern/laden ───────────")
    from app.core.state import StateManager
    db = make_db()
    sm = StateManager("/tmp/test_mois_lock_state.json", db)
    s = sm.load_from_db()
    assert (s.mois_lock_bypass_pct, s.fana_off_below) == (6.0, 1.0)
    s.mois_lock_bypass_pct, s.fana_off_below = 4.5, 1.5
    sm.persist_config(s)
    fresh = sm.load_from_db()
    assert (fresh.mois_lock_bypass_pct, fresh.fana_off_below) == (4.5, 1.5)
    print("  ✓")
    db.close()
