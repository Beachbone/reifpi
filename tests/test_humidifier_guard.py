"""
test_humidifier_guard.py — Trockenlauf-Schutz Befeuchter + Benachrichtigung.

Prüft die Bewertung jedes Befeuchterlaufs (absolute Feuchte bis 1 min nach
dem Abschalten, 3 Fehlschläge in Folge), den zu langen Lauf ohne Anstieg,
das Ausblenden gestörter Läufe (Kühlen/Frischluft), Sperre über Neustart,
Freigabe, Abschalten des Schutzes, Migrationen und den Melder.
"""

import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import app.notifications.dispatcher as dispatcher_mod
from app.db.archive_writer import ArchiveWriter
from app.db.database import Database
from app.db.migrations import apply_migrations, CURRENT_SCHEMA_VERSION
from app.db.schema import ALL_TABLES, TABLE_CONFIG
from app.core.controller import ReifpiController, MODE_AUTO
from app.core.gpio_manager import GpioManager
from app.core.humidifier_check import FOLLOW_SECS
from app.core.program_runner import ProgramRunner
from app.core.sensors import SensorManager, SimulatedSensor, NoneSensor
from app.core.state import StateManager
from app.config import DevConfig
from app.notifications.dispatcher import NotificationDispatcher
from tests.test_phase1 import get_default_config
from tests.test_phase3 import make_db

T0   = 1_800_000_000.0
TICK = 10


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send(self, subject, body, priority="high", tags=None):
        self.sent.append((subject, body, priority, tags))


def make():
    db    = make_db()
    sm    = StateManager("/tmp/test_guard_state.json", db)
    state = sm.load_from_db()
    note  = FakeNotifier()
    ctrl  = ReifpiController(
        state=state, state_manager=sm,
        sensor_manager=SensorManager(SimulatedSensor(15.0, 70.0, temp_noise=0, hum_noise=0), NoneSensor()),
        gpio=GpioManager({"fanu": 27, "cool": 23, "fana": 17, "mois": 22, "heat": 24}, dummy=True),
        archive_writer=ArchiveWriter(db, interval_secs=9999),
        program_runner=ProgramRunner(db),
        notifier=note,
    )
    s = state
    s.mode, s.target_temp, s.target_hum, s.hum_hyst_mois = MODE_AUTO, 15.0, 77.0, 2.0
    s.temp_intern, s.hum_intern = 15.0, 70.0
    s.abs_hum_intern, s.abs_hum_extern = 8.5, None
    return db, ctrl, s, note, sm


def tick(ctrl, s, t, ah, mois, cool=False, fana=False):
    s.abs_hum_intern, s.relay_mois, s.relay_cool, s.relay_fana = ah, mois, cool, fana
    ctrl._check_humidifier(t)


def run(ctrl, s, t, on_secs, rise, after=0.0, cool=False, fana=False, ah0=8.5):
    """
    Ein Befeuchterlauf: on_secs an (absolute Feuchte steigt um rise), danach
    Nachmessen (steigt noch um after). Gibt die Zeit nach dem Lauf zurück.
    """
    for i in range(0, on_secs, TICK):
        tick(ctrl, s, t + i, ah0 + rise * i / on_secs, True, cool, fana)
    t += on_secs
    for i in range(0, FOLLOW_SECS + 2 * TICK, TICK):
        tick(ctrl, s, t + i, ah0 + rise + after * min(1.0, i / 30), False)
    return t + FOLLOW_SECS + 2 * TICK + 600


# ── Tests ─────────────────────────────────────────────────────────────────────

def test_defaults():
    print("── Standardwerte ────────────────────────────────")
    db, ctrl, s, note, sm = make()
    assert (s.mois_dry_max_secs, s.mois_dry_min_rise, s.mois_fault) == (120, 0.2, False)
    print("  120 s / 0,2 g/m³, frei ✓")
    db.close()


def test_working_humidifier_no_alarm():
    print("── Befeuchter wirkt → kein Alarm ────────────────")
    db, ctrl, s, note, sm = make()
    t = T0
    for _ in range(5):
        t = run(ctrl, s, t, 40, 0.3, after=0.2)
    assert not s.mois_fault and not note.sent and s.mois_run_fails == 0
    assert s.mois_run_result.startswith("OK, +0,50")
    print(f"  {s.mois_run_result} ✓")
    db.close()


def test_rise_after_switch_off_counts():
    print("── Anstieg erst nach dem Abschalten zählt ───────")
    db, ctrl, s, note, sm = make()
    t = run(ctrl, s, T0, 40, 0.05, after=0.3)
    assert s.mois_run_fails == 0 and s.mois_run_result.startswith("OK")
    print("  Nachmessen 1 min ✓")
    db.close()


def test_three_dry_runs_detected():
    print("── 3 Läufe ohne Wirkung → Sperre ────────────────")
    db, ctrl, s, note, sm = make()
    t = run(ctrl, s, T0, 50, 0.05)
    t = run(ctrl, s, t, 50, -0.1)
    assert s.mois_run_fails == 2 and not s.mois_fault
    t = run(ctrl, s, t, 50, 0.1)
    assert s.mois_fault and not s.relay_mois
    assert db.fetchscalar("SELECT mois_fault_since FROM config") > 0
    assert len(note.sent) == 1
    subject, body, prio, tags = note.sent[0]
    assert subject == "Befeuchter abgeschaltet" and prio == "high"
    assert "Wassertank" in body and "3 Befeuchterläufe" in body
    print(f"  gesperrt, gemeldet: {body.splitlines()[0]} ✓")
    db.close()


def test_good_run_resets_count():
    print("── Guter Lauf setzt den Zähler zurück ───────────")
    db, ctrl, s, note, sm = make()
    t = T0
    for rise in (0.0, 0.0, 0.4, 0.0, 0.0):
        t = run(ctrl, s, t, 40, rise)
    assert not s.mois_fault and s.mois_run_fails == 2
    print("  2 + gut + 2 → keine Sperre ✓")
    db.close()


def test_disturbed_runs_not_counted():
    print("── Läufe mit Kühlen/Frischluft zählen nicht ─────")
    db, ctrl, s, note, sm = make()
    t = T0
    for i in range(6):
        t = run(ctrl, s, t, 40, 0.0, cool=i % 2 == 0, fana=i % 2 == 1)
    assert not s.mois_fault and s.mois_run_fails == 0
    assert s.mois_run_result.startswith("nicht gewertet")
    print("  6 gestörte Läufe, kein Fehlschlag ✓")
    db.close()


def test_long_run_detected():
    print("── Zu langer Lauf ohne Anstieg → sofort Sperre ──")
    db, ctrl, s, note, sm = make()
    for i in range(0, 130, TICK):
        tick(ctrl, s, T0 + i, 8.5 + 0.001 * i, True)
    assert s.mois_fault and not s.relay_mois
    assert "120 s am Stück" in note.sent[0][1]
    print(f"  {s.mois_fault_reason} ✓")
    db.close()


def test_long_run_with_rise_ok():
    print("── Langer Lauf mit Anstieg ab Tiefstwert ────────")
    db, ctrl, s, note, sm = make()
    ahs = [8.5, 8.4, 8.3, 8.2] + [8.2 + 0.03 * i for i in range(30)]
    for i, ah in enumerate(ahs):
        tick(ctrl, s, T0 + i * TICK, ah, True)
    assert not s.mois_fault
    print("  Tiefstwert als Bezug ✓")
    db.close()


def test_long_run_timer_skips_cooling():
    print("── Laufzeit beim Kühlen zählt nicht ─────────────")
    db, ctrl, s, note, sm = make()
    for i in range(0, 100, TICK):
        tick(ctrl, s, T0 + i, 8.5, True, cool=True)
    for i in range(100, 200, TICK):
        tick(ctrl, s, T0 + i, 8.5, True)
    assert not s.mois_fault
    tick(ctrl, s, T0 + 230, 8.5, True)
    assert s.mois_fault, "120 s ungestört"
    print("  erst 120 s ohne Kühlen ✓")
    db.close()


def test_restart_within_follow_up():
    print("── Wieder an während des Nachmessens ────────────")
    db, ctrl, s, note, sm = make()
    for i in range(0, 40, TICK):
        tick(ctrl, s, T0 + i, 8.5, True)
    tick(ctrl, s, T0 + 40, 8.5, False)
    tick(ctrl, s, T0 + 50, 8.5, True)
    assert s.mois_run_fails == 1, "erster Lauf gewertet"
    assert s.mois_run_ah_start == 8.5 and s.mois_run_end is None, "neuer Lauf beginnt"
    print("  alter Lauf gewertet, neuer beginnt ✓")
    db.close()


def test_fault_blocks_and_survives_restart():
    print("── Sperre hält, auch nach Neustart ──────────────")
    db, ctrl, s, note, sm = make()
    t = T0
    for _ in range(3):
        t = run(ctrl, s, t, 40, 0.0)
    assert s.mois_fault
    s.hum_intern = 60.0
    ctrl._regulate_humidity()
    assert not s.relay_mois, "gesperrt trotz sehr trockener Luft"

    fresh = sm.load_from_db()
    assert fresh.mois_fault, "Sperre muss Neustart überstehen"
    print("  bleibt aus, auch nach Neustart ✓")
    db.close()


def test_reset_releases():
    print("── Freigabe im Dashboard ────────────────────────")
    db, ctrl, s, note, sm = make()
    t = T0
    for _ in range(3):
        t = run(ctrl, s, t, 40, 0.0)
    ctrl.reset_humidifier_fault()
    assert not s.mois_fault and s.mois_run_fails == 0
    assert db.fetchscalar("SELECT mois_fault_since FROM config") == 0
    s.hum_intern = 70.0
    ctrl._regulate_humidity()
    assert s.relay_mois, "Befeuchter darf wieder"
    assert not sm.load_from_db().mois_fault
    print("  frei, schaltet wieder, Zähler 0 ✓")
    db.close()


def test_guard_disabled():
    print("── Schutz abgeschaltet ──────────────────────────")
    db, ctrl, s, note, sm = make()
    s.mois_dry_max_secs = 0
    t = T0
    for _ in range(5):
        t = run(ctrl, s, t, 300, 0.0)
    assert not s.mois_fault and s.mois_run_fails == 0
    print("  kein Eingriff ✓")
    db.close()


def test_full_cycle_with_gpio():
    print("── Kompletter Regelzyklus ───────────────────────")
    db, ctrl, s, note, sm = make()
    db.execute("UPDATE config SET mode = 1, target_temp = 15, target_hum = 77, hum_hyst_mois = 2 WHERE id = 1")
    s.mois_on_since, s.mois_on_min_ah = time.time() - 130, 99.0   # läuft schon 130 s
    s.relay_mois = True
    ctrl._run_cycle()                                  # Simulator: Feuchte steht
    assert s.mois_fault and not ctrl._gpio.get_state("mois")
    assert note.sent
    print("  GPIO aus, Meldung raus ✓")
    db.close()


def test_migration_v8_to_v9():
    print("── Migration v8 → v9 ────────────────────────────")
    v9 = {"mois_dry_check_min", "mois_dry_min_rise", "mois_fault_since"}
    db = Database(":memory:")
    db.connect()
    old = "\n".join(l for l in TABLE_CONFIG.splitlines()
                    if not any(l.strip().startswith(c) for c in v9))
    for st in ALL_TABLES:
        db.execute(old if st is TABLE_CONFIG else st)
    db.execute("INSERT INTO schema_version (version, applied_at) VALUES (8, 0)")
    db.execute("INSERT INTO config (id) VALUES (1)")
    apply_migrations(db, get_default_config(DevConfig))
    row = db.fetchone("SELECT * FROM config")
    assert row["mois_dry_max_secs"] == 120 and row["mois_fault_since"] == 0
    assert db.fetchscalar("SELECT MAX(version) FROM schema_version") == CURRENT_SCHEMA_VERSION >= 9
    print("  Spalten da, Schutz an ✓")
    db.close()


def test_migration_v12_to_v13():
    print("── Migration v12 → v13 ──────────────────────────")
    db = Database(":memory:")
    db.connect()
    old = "\n".join(l for l in TABLE_CONFIG.splitlines()
                    if not l.strip().startswith("mois_dry_max_secs"))
    for st in ALL_TABLES:
        db.execute(old if st is TABLE_CONFIG else st)
    db.execute("INSERT INTO schema_version (version, applied_at) VALUES (12, 0)")
    db.execute("INSERT INTO config (id, mois_dry_min_rise) VALUES (1, 1.0)")
    apply_migrations(db, get_default_config(DevConfig))
    row = db.fetchone("SELECT * FROM config")
    assert row["mois_dry_max_secs"] == 120 and row["mois_dry_min_rise"] == 0.2
    assert db.fetchscalar("SELECT MAX(version) FROM schema_version") == CURRENT_SCHEMA_VERSION >= 13
    print("  120 s, Mindestanstieg 0,2 g/m³ ✓")
    db.close()


def test_dispatcher_channels_and_mail_throttle():
    print("── Melder: ntfy + E-Mail, Mindestabstand ────────")
    db = make_db()
    db.execute(
        "UPDATE config SET ntfy_enabled = 1, ntfy_topic = 't', mail_enabled = 1, "
        "mail_smtp = 'smtp', mail_user = 'u', mail_receiver = 'r', email_sleep = 60 WHERE id = 1"
    )
    ntfy, mail = [], []
    orig_n, orig_m = dispatcher_mod.NtfyNotifier.send, dispatcher_mod.EmailNotifier.send
    dispatcher_mod.NtfyNotifier.send  = lambda self, title, message, priority="default", tags=None: ntfy.append(title) or True
    dispatcher_mod.EmailNotifier.send = lambda self, subject, body: mail.append(subject) or True
    try:
        d = NotificationDispatcher(db)
        d.send("Befeuchter abgeschaltet", "Text")
        d.send("Safe-Mode aktiviert", "Text")
        deadline = time.time() + 3
        while len(ntfy) < 2 and time.time() < deadline:
            time.sleep(0.05)
        time.sleep(0.2)
    finally:
        dispatcher_mod.NtfyNotifier.send, dispatcher_mod.EmailNotifier.send = orig_n, orig_m
    assert sorted(ntfy) == ["Reifeschrank: Befeuchter abgeschaltet", "Reifeschrank: Safe-Mode aktiviert"]
    assert len(mail) == 1, f"E-Mail-Mindestabstand: {mail}"
    print("  2 × ntfy, 1 × E-Mail ✓")
    db.close()


if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.WARNING)
    tests = [v for k, v in dict(globals()).items() if k.startswith("test_")]
    try:
        for t in tests:
            t()
        print("\n✅  Alle Tests bestanden.\n")
    except AssertionError as e:
        print(f"\n❌  Test fehlgeschlagen: {e}\n")
        sys.exit(1)
