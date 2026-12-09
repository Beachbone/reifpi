"""
test_fana_logging.py — Frischluft-Meldungen nur bei echten Wechseln.

Zwei Fälle schrieben bis 0.1.19 in jedem 10-s-Takt eine Meldung, obwohl das
Relais gar nicht schaltete:
- Luftwechsel: die Regelung wollte FANA abschalten ("FANA AUS"), der
  Luftwechsel erzwang sie gleich wieder.
- Außen feuchter + innen zu trocken: die Basis-Logik schaltete ab ("FANA
  AUS"), die AHT21-Korrektur wieder ein ("AHT21: FANA AN (Befeuchten)").
"""

import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.core.controller import MODE_AUTO
from tests.test_air_exchange import make as make_air, set_climate, tick, T0
from tests.test_phase3 import make_db, make_controller

LOGGER = "app.core.controller"


def fana_messages(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == LOGGER and "FANA" in r.getMessage()]


def make_humidify():
    """Soll 75 %rF, innen 71 %rF, außen deutlich feuchter → FANA befeuchtet."""
    db = make_db()
    ctrl, s, _ = make_controller(db)
    s.mode, s.target_hum = MODE_AUTO, 75.0
    s.hum_hyst_fana, s.hum_hyst_mois, s.hum_offset_mois = 2.0, 3.0, 0.4
    s.aht21_hyst_humidify, s.aht21_hyst_protect, s.abs_hum_threshold = 3.0, 2.0, 0.5
    s.hum_intern, s.abs_hum_intern, s.abs_hum_extern = 71.0, 7.0, 9.0
    return db, ctrl, s


def test_aht21_humidify_logs_once(caplog):
    print("── AHT21-Befeuchten: eine Meldung ───────────────")
    db, ctrl, s = make_humidify()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        for _ in range(6):
            ctrl._regulate_humidity()
            assert s.relay_fana is True and s.relay_fanu is True
    msgs = fana_messages(caplog)
    assert len(msgs) == 1 and msgs[0].startswith("AHT21: FANA AN (Befeuchten)"), msgs
    print("  1 Meldung in 6 Takten ✓")
    db.close()


def test_aht21_humidify_ends_with_one_message(caplog):
    print("── AHT21-Befeuchten endet: eine Meldung ─────────")
    db, ctrl, s = make_humidify()
    ctrl._regulate_humidity()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        s.abs_hum_extern = 7.0            # außen nicht mehr feuchter
        for _ in range(3):
            ctrl._regulate_humidity()
            assert s.relay_fana is False
    msgs = fana_messages(caplog)
    assert len(msgs) == 1 and msgs[0].startswith("FANA AUS"), msgs
    print("  ✓")
    db.close()


def test_drying_switches_log_once_each(caplog):
    print("── Trocknen: je eine Meldung an/aus ─────────────")
    db = make_db()
    ctrl, s, _ = make_controller(db)
    s.mode, s.target_hum, s.hum_hyst_fana, s.hum_hyst_mois = MODE_AUTO, 75.0, 2.0, 3.0
    s.abs_hum_intern = s.abs_hum_extern = None
    with caplog.at_level(logging.INFO, logger=LOGGER):
        for hum in (77.5, 77.0, 76.0, 75.0, 74.0, 73.5, 73.0):
            s.hum_intern = hum
            ctrl._regulate_humidity()
    msgs = fana_messages(caplog)
    assert len(msgs) == 2, msgs
    assert msgs[0].startswith("FANA AN (Trocknen)") and msgs[1].startswith("FANA AUS"), msgs
    print("  ✓")
    db.close()


def test_aht21_protection_logs_once(caplog):
    print("── AHT21-Schutz: eine Meldung ───────────────────")
    db, ctrl, s = make_humidify()
    s.hum_intern = 77.5                   # Trocknen fällig, außen aber feuchter
    s.relay_fana = True                   # lief schon zum Trocknen
    with caplog.at_level(logging.INFO, logger=LOGGER):
        for _ in range(4):
            ctrl._regulate_humidity()
            assert s.relay_fana is False
    msgs = fana_messages(caplog)
    assert len(msgs) == 1 and msgs[0].startswith("AHT21: FANA AUS (Schutz)"), msgs
    print("  ✓")
    db.close()


def test_air_exchange_no_fana_off_spam(caplog):
    print("── Luftwechsel: kein FANA-AUS je Takt ───────────")
    db, ctrl, s = make_air()
    set_climate(s, 15.0, 74.0)            # unter dem Abschaltpunkt der Frischluft
    with caplog.at_level(logging.INFO, logger=LOGGER):
        for i in range(25):               # 4 min Luftwechsel in 10-s-Takten
            tick(ctrl, T0 + i * 10)
            assert s.air_active and s.relay_fana
    assert fana_messages(caplog) == [], fana_messages(caplog)
    tick(ctrl, T0 + 5 * 60)               # Ende: Regelung übernimmt
    assert not s.air_active and not s.relay_fana
    print("  keine Meldung während des Luftwechsels ✓")
    db.close()
