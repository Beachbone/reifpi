"""
test_fana_off.py — Abschaltpunkt der Frischluft (fana_off_below).

Die Frischluft schaltet erst fana_off_below unter Soll ab, damit sie nicht im
Minutentakt schaltet (an bei 77, aus bei 75, nach 90 s wieder 77 %rF). Der
Abschaltpunkt bleibt mindestens FANA_OFF_MIN_GAP_PCT über der Einschalt-
schwelle des Befeuchters.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.core.controller import MODE_AUTO, FANA_OFF_MIN_GAP_PCT
from tests.test_phase3 import make_db, make_controller


def make():
    """Wie auf dem Pi: Soll 75 %rF, FANA ab 77, Befeuchter ab 72 %rF."""
    db = make_db()
    ctrl, s, _ = make_controller(db)
    s.mode, s.target_hum, s.hum_hyst_fana = MODE_AUTO, 75.0, 2.0
    s.hum_hyst_mois, s.hum_offset_mois = 3.0, 0.4
    s.abs_hum_intern = s.abs_hum_extern = None     # Basis-Logik ohne Außensensor
    return db, ctrl, s


def regulate(ctrl, s, hum):
    s.hum_intern = hum
    ctrl._regulate_humidity()
    return s.relay_fana


def test_default_off_one_below_target():
    print("── Standard: aus bei Soll − 1 ───────────────────")
    db, ctrl, s = make()
    assert s.fana_off_below == 1.0
    assert regulate(ctrl, s, 77.1) is True
    assert regulate(ctrl, s, 75.0) is True, "bei Soll noch an"
    assert regulate(ctrl, s, 74.1) is True
    assert regulate(ctrl, s, 74.0) is False
    assert s.relay_fanu is False
    print("  an über 77, aus bei 74 %rF ✓")
    db.close()


def test_zero_keeps_old_behaviour():
    print("── 0: aus bei Soll (wie bisher) ─────────────────")
    db, ctrl, s = make()
    s.fana_off_below = 0.0
    assert regulate(ctrl, s, 77.1) is True
    assert regulate(ctrl, s, 75.0) is False
    print("  ✓")
    db.close()


def test_never_below_humidifier_threshold():
    print("── Nie bis zur Einschaltschwelle Befeuchter ─────")
    db, ctrl, s = make()
    s.fana_off_below = 5.0                     # wäre 70 %rF < 72 %rF
    limit = 75.0 - 3.0 + FANA_OFF_MIN_GAP_PCT  # 73 %rF
    assert ctrl._fana_off_at(75.0, 72.0) == limit
    assert regulate(ctrl, s, 77.1) is True
    assert regulate(ctrl, s, limit + 0.1) is True
    assert regulate(ctrl, s, limit) is False
    assert s.relay_mois is False, "Befeuchter bleibt aus"
    print(f"  aus spätestens bei {limit:g} %rF, Befeuchter aus ✓")
    db.close()


def test_never_above_target():
    print("── Abschaltpunkt nie über Soll ──────────────────")
    db, ctrl, s = make()
    s.hum_hyst_mois = 0.5                      # Schwelle 74,5 → +1 = 75,5 > Soll
    assert ctrl._fana_off_at(75.0, 74.5) == 75.0
    print("  höchstens Soll ✓")
    db.close()


def test_aht21_protection_still_wins():
    print("── AHT21-Schutz schaltet weiter ab ──────────────")
    db, ctrl, s = make()
    s.abs_hum_threshold, s.aht21_hyst_protect = 0.5, 2.0
    s.abs_hum_intern, s.abs_hum_extern = 8.0, 9.0  # außen feuchter
    assert regulate(ctrl, s, 77.5) is False
    print("  ✓")
    db.close()


if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.WARNING)
    for k, v in dict(globals()).items():
        if k.startswith("test_"):
            v()
    print("\nAlle Tests bestanden.")
