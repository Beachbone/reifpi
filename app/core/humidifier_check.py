"""
humidifier_check.py — Trockenlauf-Schutz: Wirkt der Befeuchter? (Wassertank leer?)

Läuft der Befeuchter, muss die absolute Feuchte steigen. Geprüft werden die
Läufe, die die Regelung ohnehin schaltet — kein eigener Testlauf:

- Jeder Lauf: absolute Feuchte beim Einschalten gegen den höchsten Wert bis
  FOLLOW_SECS nach dem Abschalten (der Sensor zeigt einen Großteil des
  Anstiegs erst nach dem Abschalten). Steigt sie um weniger als
  mois_dry_min_rise, ist der Lauf ein Fehlschlag; FAILS_FOR_FAULT
  Fehlschläge hintereinander sperren den Befeuchter. Ein guter Lauf setzt
  den Zähler zurück.
- Langer Lauf: Läuft der Befeuchter mois_dry_max_secs am Stück und die
  absolute Feuchte steigt nicht um mois_dry_min_rise über ihren Tiefstwert,
  wird sofort gesperrt.
- Kühlung, Frischluft oder Luftwechsel entziehen Feuchte: Ein Lauf mit
  ihnen wird nicht gewertet (zählt weder gut noch schlecht), die Laufzeit
  für den langen Lauf beginnt danach neu.

Messung 26.11.–03.12.2026: 162 ungestörte Läufe mit Wasser (20–60 s) hoben
die absolute Feuchte um +0,25 bis +1,10 g/m³ (meist +0,35 bis +0,55).
"""

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.core.state import SystemState

logger = logging.getLogger(__name__)

FOLLOW_SECS     = 60    # Nachmessen nach dem Abschalten
FAILS_FOR_FAULT = 3


def _de(v: float) -> str:
    return f"{v:.2f}".replace(".", ",")


class HumidifierCheck:
    """Bewertet pro Regelzyklus die Befeuchterläufe."""

    def update(self, state: "SystemState", now: float) -> str | None:
        """Gibt den Sperrgrund zurück, wenn der Tank leer scheint, sonst None."""
        s = state
        if s.mois_dry_max_secs <= 0 or s.mois_fault or s.abs_hum_intern is None:
            self.reset(s)
            return None
        disturbed = s.relay_cool or s.relay_fana or s.air_active
        return self._long_run(s, now, disturbed) or self._run(s, now, disturbed)

    def reset(self, state: "SystemState") -> None:
        """Laufende Bewertungen verwerfen (Fehlschläge bleiben gezählt)."""
        state.mois_on_since    = None
        state.mois_on_min_ah   = None
        state.mois_run_ah_start = None

    def after_reset(self, state: "SystemState") -> None:
        """Nach der Freigabe (Tank nachgefüllt) neu zählen."""
        self.reset(state)
        state.mois_run_fails  = 0
        state.mois_run_result = ""

    # ── intern ────────────────────────────────────────────────────────────────

    def _long_run(self, s: "SystemState", now: float, disturbed: bool) -> str | None:
        ah = s.abs_hum_intern
        if not s.relay_mois or disturbed:
            s.mois_on_since  = None
            s.mois_on_min_ah = None
            return None
        if s.mois_on_since is None:
            s.mois_on_since  = now
            s.mois_on_min_ah = ah
            return None
        s.mois_on_min_ah = min(s.mois_on_min_ah, ah)
        rise = ah - s.mois_on_min_ah
        if now - s.mois_on_since < s.mois_dry_max_secs or rise >= s.mois_dry_min_rise:
            return None
        return (
            f"Befeuchter lief {s.mois_dry_max_secs} s am Stück, die absolute Feuchte "
            f"stieg nur um {_de(rise)} g/m³ (nötig {_de(s.mois_dry_min_rise)})"
        )

    def _run(self, s: "SystemState", now: float, disturbed: bool) -> str | None:
        ah = s.abs_hum_intern
        if s.relay_mois:
            reason = None
            if s.mois_run_ah_start is not None and s.mois_run_end is not None:
                # Wieder an, bevor das Nachmessen fertig war: bisherigen Lauf werten
                reason = self._evaluate(s)
            if s.mois_run_ah_start is None:
                s.mois_run_ah_start = ah
                s.mois_run_ah_max   = ah
                s.mois_run_end      = None
                s.mois_run_disturbed = disturbed
                return reason
        elif s.mois_run_ah_start is None:
            return None
        elif s.mois_run_end is None:
            s.mois_run_end = now

        s.mois_run_ah_max    = max(s.mois_run_ah_max, ah)
        s.mois_run_disturbed = s.mois_run_disturbed or disturbed
        if s.mois_run_end is not None and now - s.mois_run_end >= FOLLOW_SECS:
            return self._evaluate(s)
        return None

    def _evaluate(self, s: "SystemState") -> str | None:
        rise = s.mois_run_ah_max - s.mois_run_ah_start
        s.mois_run_ah_start = None
        s.mois_run_end      = None
        if s.mois_run_disturbed:
            s.mois_run_result = f"nicht gewertet (Kühlen/Frischluft), {_de(rise)} g/m³"
            return None
        if rise >= s.mois_dry_min_rise:
            s.mois_run_fails  = 0
            s.mois_run_result = f"OK, +{_de(rise)} g/m³"
            return None
        s.mois_run_fails += 1
        s.mois_run_result = f"kein Anstieg ({_de(rise)} g/m³), {s.mois_run_fails}/{FAILS_FOR_FAULT}"
        logger.warning(
            f"Befeuchterlauf ohne Wirkung ({s.mois_run_fails}/{FAILS_FOR_FAULT}): "
            f"{_de(rise)} g/m³ < {_de(s.mois_dry_min_rise)} g/m³"
        )
        if s.mois_run_fails < FAILS_FOR_FAULT:
            return None
        return (
            f"{FAILS_FOR_FAULT} Befeuchterläufe hintereinander ohne Wirkung, die absolute "
            f"Feuchte stieg zuletzt um {_de(rise)} g/m³ (nötig {_de(s.mois_dry_min_rise)})"
        )
