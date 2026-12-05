"""
archive_maintenance.py — Archiv verdichten, Speicher überwachen, Archiv leeren.

Rohdaten (state_archive, alle 10 s) bleiben arch_raw_days Tage. Ältere
werden zu Blöcken von AGG_BUCKET_SECS verdichtet (state_archive_agg) und
dann gelöscht. Je Block bleiben Mittel, Minimum und Maximum jedes
Messwerts mit Zeitpunkt (Spitzen werden nicht geglättet) sowie Laufzeit
und Starts jedes Relais. Verdichtete Daten bleiben unbegrenzt; wird der
freie Speicher knapp (arch_min_free_mb), kommt eine Meldung.

Pro Lauf höchstens CHUNK_SECS Rohdaten, damit der Regelzyklus nicht
merklich stockt; ein Rückstand wird in den folgenden Minuten abgearbeitet.
"""

import logging
import math
import os
import shutil
from typing import TYPE_CHECKING

from app.db.database import Database
from app.db.schema import AGG_BUCKET_SECS, AGG_RELAYS, AGG_VALUES

if TYPE_CHECKING:
    from app.notifications.dispatcher import NotificationDispatcher

logger = logging.getLogger(__name__)

RUN_EVERY_SECS   = 3600
CATCH_UP_SECS    = 60      # nächster Lauf bei Rückstand
CHUNK_SECS       = 21600   # höchstens 6 h Rohdaten je Lauf (Pi 3: ca. 0,3 s)
MAX_SAMPLE_SECS  = 60      # längere Lücken zählen nicht als Relais-Laufzeit
DISK_REARM_RATIO = 1.1     # neue Meldung erst, wenn wieder 10 % über der Grenze

_COLUMNS = (
    ["ts", "n", "mode", "riping_pgm", "riping_step", "target_temp", "target_hum", "weight"]
    + [f"{v}_{k}" for v in AGG_VALUES for k in ("avg", "min", "min_ts", "max", "max_ts")]
    + [f"relay_{r}_{k}" for r in AGG_RELAYS for k in ("secs", "starts")]
)
_INSERT = (
    f"INSERT OR REPLACE INTO state_archive_agg ({', '.join(_COLUMNS)}) "
    f"VALUES ({', '.join(':' + c for c in _COLUMNS)})"
)


def aggregate(rows: list[dict], prev: dict | None = None) -> list[dict]:
    """
    Verdichtet zeitlich sortierte Rohzeilen zu Blöcken. prev ist die Zeile
    vor der ersten (für Starts an der Grenze), falls bekannt.
    """
    buckets: dict[float, list[tuple[dict, float, dict | None]]] = {}
    for i, r in enumerate(rows):
        nxt = rows[i + 1]["timestamp"] if i + 1 < len(rows) else None
        if nxt is not None:
            dt = min(nxt - r["timestamp"], MAX_SAMPLE_SECS)
        elif i:
            dt = min(r["timestamp"] - rows[i - 1]["timestamp"], MAX_SAMPLE_SECS)
        else:
            dt = 0.0
        before = rows[i - 1] if i else prev
        ts = math.floor(r["timestamp"] / AGG_BUCKET_SECS) * AGG_BUCKET_SECS
        buckets.setdefault(ts, []).append((r, dt, before))

    out = []
    for ts, items in sorted(buckets.items()):
        last = items[-1][0]
        weights = [r["weight"] for r, _, _ in items if r["weight"] is not None]
        b = {
            "ts": ts, "n": len(items),
            "mode": last["mode"], "riping_pgm": last["riping_pgm"],
            "riping_step": last["riping_step"],
            "target_temp": last["target_temp"], "target_hum": last["target_hum"],
            "weight": sum(weights) / len(weights) if weights else None,
        }
        for v in AGG_VALUES:
            vals = [(r[v], r["timestamp"]) for r, _, _ in items if r[v] is not None]
            if vals:
                lo, hi = min(vals), max(vals, key=lambda x: (x[0], -x[1]))
                b.update({
                    f"{v}_avg": sum(x for x, _ in vals) / len(vals),
                    f"{v}_min": lo[0], f"{v}_min_ts": lo[1],
                    f"{v}_max": hi[0], f"{v}_max_ts": hi[1],
                })
            else:
                b.update({f"{v}_{k}": None for k in ("avg", "min", "min_ts", "max", "max_ts")})
        for rel in AGG_RELAYS:
            key = f"relay_{rel}"
            b[f"{key}_secs"] = round(sum(dt for r, dt, _ in items if r[key]))
            b[f"{key}_starts"] = sum(
                1 for r, _, before in items
                if r[key] and before is not None and not before[key]
            )
        out.append(b)
    return out


def purge_archive(db: Database) -> dict:
    """Löscht Rohdaten und verdichtete Daten und gibt den Platz frei."""
    raw = db.fetchscalar("SELECT COUNT(*) FROM state_archive", default=0)
    agg = db.fetchscalar("SELECT COUNT(*) FROM state_archive_agg", default=0)
    db.execute("DELETE FROM state_archive")
    db.execute("DELETE FROM state_archive_agg")
    db.execute("VACUUM")
    logger.warning(f"Archiv geleert: {raw} Rohdaten, {agg} verdichtete Einträge.")
    return {"raw": raw, "agg": agg}


def disk_free_mb(db_path: str) -> float | None:
    try:
        return shutil.disk_usage(os.path.dirname(os.path.abspath(db_path))).free / 1e6
    except OSError:
        return None


def db_size_bytes(db_path: str) -> int:
    return sum(
        os.path.getsize(p) for p in (db_path, db_path + "-wal") if os.path.exists(p)
    )


class ArchiveMaintenance:
    """Verdichtet ältere Rohdaten und warnt bei knappem Speicher."""

    def __init__(self, db: Database, db_path: str) -> None:
        self._db        = db
        self._db_path   = db_path
        self._next_run  = 0.0
        self._prev: dict | None = None   # letzte verdichtete Rohzeile
        self._warned    = False

    def maybe_run(self, now: float, notifier: "NotificationDispatcher | None" = None) -> None:
        if now < self._next_run:
            return
        more = self.compact(now)
        self._next_run = now + (CATCH_UP_SECS if more else RUN_EVERY_SECS)
        self.check_disk(notifier)

    def compact(self, now: float) -> bool:
        """Verdichtet höchstens CHUNK_SECS Rohdaten; True = es bleibt ein Rückstand."""
        days = self._db.fetchscalar("SELECT arch_raw_days FROM config WHERE id = 1", default=14)
        if not days or days <= 0:
            return False
        cutoff = math.floor((now - days * 86400) / AGG_BUCKET_SECS) * AGG_BUCKET_SECS
        first  = self._db.fetchscalar("SELECT MIN(timestamp) FROM state_archive")
        if first is None or first >= cutoff:
            return False
        end  = min(cutoff, math.floor(first / AGG_BUCKET_SECS) * AGG_BUCKET_SECS + CHUNK_SECS)
        rows = self._db.fetchall(
            "SELECT * FROM state_archive WHERE timestamp < ? ORDER BY timestamp", (end,)
        )
        prev = self._prev if self._prev and self._prev["timestamp"] < rows[0]["timestamp"] else None
        blocks = aggregate(rows, prev)
        self._db.executemany(_INSERT, blocks)
        self._db.execute("DELETE FROM state_archive WHERE timestamp < ?", (end,))
        self._prev = rows[-1]
        logger.info(f"Archiv verdichtet: {len(rows)} Rohdaten → {len(blocks)} Blöcke à {AGG_BUCKET_SECS // 60} min.")
        rest = self._db.fetchscalar("SELECT MIN(timestamp) FROM state_archive")
        return rest is not None and rest < cutoff

    def check_disk(self, notifier: "NotificationDispatcher | None") -> None:
        free  = disk_free_mb(self._db_path)
        limit = self._db.fetchscalar("SELECT arch_min_free_mb FROM config WHERE id = 1", default=500)
        if free is None or not limit:
            return
        if free >= limit * DISK_REARM_RATIO:
            self._warned = False
        if free >= limit or self._warned:
            return
        self._warned = True
        size = db_size_bytes(self._db_path) / 1e6
        logger.warning(f"Speicher knapp: {free:.0f} MB frei (Grenze {limit} MB), Datenbank {size:.0f} MB.")
        if notifier:
            notifier.send(
                subject="Speicher knapp",
                body=(
                    f"Auf dem Reifeschrank-Pi sind nur noch {free:.0f} MB frei "
                    f"(Grenze {limit} MB). Die Datenbank belegt {size:.0f} MB.\n\n"
                    "Das Archiv kann unter Einstellungen → System geleert werden."
                ),
                priority="high",
                tags=["floppy_disk", "warning"],
            )
