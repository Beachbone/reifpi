"""
test_circulation.py — Umluft-Intervall gegen stehende Luft.

Steht die Umluft circ_interval_min still, läuft sie circ_secs; läuft sie
ohnehin (Kühlen, Frischluft …), beginnt die Pause neu. Dazu Standardwerte,
Abschalten (0) und Migration v14 → v15.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.config import DevConfig
from app.db.database import Database
from app.db.migrations import apply_migrations, CURRENT_SCHEMA_VERSION
from app.db.schema import ALL_TABLES, TABLE_CONFIG
from app.core.controller import MODE_AUTO
from tests.test_phase1 import get_default_config
from tests.test_phase3 import make_db, make_controller

T0 = 1_000_000.0


def make():
    db = make_db()
    ctrl, s, _ = make_controller(db)
    s.mode, s.target_temp, s.target_hum = MODE_AUTO, 13.8, 75.0
    s.circ_interval_min, s.circ_secs = 20, 120
    s.relay_fanu = False
    return db, ctrl, s


def step(ctrl, s, now, fanu=False):
    """Regelung hätte die Umluft so geschaltet; danach das Intervall."""
    s.relay_fanu = fanu
    ctrl._apply_circulation(now)
    return s.relay_fanu


def test_defaults():
    print("── Standard: alle 20 min für 120 s ──────────────")
    db = make_db()
    row = db.fetchone("SELECT circ_interval_min, circ_secs FROM config WHERE id = 1")
    assert (row["circ_interval_min"], row["circ_secs"]) == (20, 120)
    _, s, _ = make_controller(db)
    assert (s.circ_interval_min, s.circ_secs) == (20, 120)
    print("  20 min / 120 s ✓")
    db.close()


def test_runs_after_idle_interval():
    print("── Läuft nach 20 min Stillstand für 120 s ───────")
    db, ctrl, s = make()
    assert step(ctrl, s, T0) is False, "Start: Pause beginnt"
    assert step(ctrl, s, T0 + 1199) is False
    assert step(ctrl, s, T0 + 1200) is True
    assert step(ctrl, s, T0 + 1319) is True, "läuft trotz Regelung = aus"
    assert step(ctrl, s, T0 + 1320) is False
    assert s.circ_end is None and s.fanu_last_on == T0 + 1320
    assert step(ctrl, s, T0 + 1320 + 1199) is False
    assert step(ctrl, s, T0 + 1320 + 1200) is True
    print("  20 min aus → 120 s an → 20 min aus ✓")
    db.close()


def test_regular_fan_resets_pause():
    print("── Umluft durch Regelung setzt Pause zurück ─────")
    db, ctrl, s = make()
    step(ctrl, s, T0)
    assert step(ctrl, s, T0 + 1000, fanu=True) is True      # z. B. Frischluft
    assert step(ctrl, s, T0 + 1100) is False
    assert step(ctrl, s, T0 + 2199) is False, "Pause zählt ab letztem Lauf"
    assert step(ctrl, s, T0 + 2200) is True
    print("  Pause ab letztem Umluft-Lauf ✓")
    db.close()


def test_off_when_zero():
    print("── Intervall 0 = aus ────────────────────────────")
    db, ctrl, s = make()
    s.circ_interval_min = 0
    step(ctrl, s, T0)
    assert step(ctrl, s, T0 + 86400) is False
    print("  nie ✓")
    db.close()


def test_regulate_step_keeps_fan_on():
    print("── Im Regelschritt bleibt die Umluft an ─────────")
    db, ctrl, s = make()
    s.temp_intern, s.hum_intern = 13.8, 75.0
    s.abs_hum_intern = s.abs_hum_extern = None
    s.fanu_last_on = T0
    ctrl._regulate_step(T0 + 1200)
    assert s.relay_fanu is True and not s.relay_cool and not s.relay_fana
    ctrl._regulate_step(T0 + 1260)
    assert s.relay_fanu is True
    print("  Regelung aus, Umluft an ✓")
    db.close()


def test_migration_v14_to_v15():
    print("── Migration v14 → v15 ──────────────────────────")
    db = Database(":memory:")
    db.connect()
    old = "\n".join(l for l in TABLE_CONFIG.splitlines()
                    if not l.strip().startswith(("circ_interval_min", "circ_secs")))
    for st in ALL_TABLES:
        db.execute(old if st is TABLE_CONFIG else st)
    db.execute("INSERT INTO schema_version (version, applied_at) VALUES (14, 0)")
    db.execute("INSERT INTO config (id) VALUES (1)")
    apply_migrations(db, get_default_config(DevConfig))
    row = db.fetchone("SELECT circ_interval_min, circ_secs FROM config WHERE id = 1")
    assert (row["circ_interval_min"], row["circ_secs"]) == (20, 120)
    assert db.fetchscalar("SELECT MAX(version) FROM schema_version") == CURRENT_SCHEMA_VERSION >= 15
    print("  Spalten ergänzt ✓")
    db.close()
