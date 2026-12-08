"""
migrations.py — Schema-Versionierung und Initialisierung.

Beim Start prüft apply_migrations() die aktuelle DB-Version und führt
fehlende Migrationen aus. Neue Migrationen als migrate_vX_to_vY() hinzufügen.
"""

import logging
import time

from app.db.database import Database
from app.db.schema import ALL_TABLES

logger = logging.getLogger(__name__)

CURRENT_SCHEMA_VERSION = 16

# Spalten der Nachlauf-Kompensation (v7) — alle mit Default 0 = aus
_V7_COLUMNS = (
    ("temp_offset_cool",          "REAL"),
    ("temp_offset_heat",          "REAL"),
    ("hum_offset_mois",           "REAL"),
    ("lead_secs_cool",            "INTEGER"),
    ("lead_secs_heat",            "INTEGER"),
    ("lead_secs_mois",            "INTEGER"),
    ("min_off_secs_cool",         "INTEGER"),
    ("min_off_secs_heat",         "INTEGER"),
    ("min_off_secs_mois",         "INTEGER"),
    ("lock_secs_heat_after_cool", "INTEGER"),
    ("lock_secs_cool_after_heat", "INTEGER"),
)

# Spalten des geplanten Luftwechsels (v8): (Name, Typ, Default)
_V8_COLUMNS = (
    ("air_interval_h",    "INTEGER", "0"),
    ("air_duration_min",  "INTEGER", "5"),
    ("air_short_pct",     "INTEGER", "50"),
    ("air_abort_temp_k",  "REAL",    "2.0"),
    ("air_abort_hum_pct", "REAL",    "10.0"),
    ("air_last_exchange", "REAL",    "0"),
)

# Spalten des Trockenlauf-Schutzes (v9): (Name, Typ, Default)
_V9_COLUMNS = (
    ("mois_dry_check_min", "INTEGER", "15"),
    ("mois_dry_min_rise",  "REAL",    "1.0"),
    ("mois_fault_since",   "REAL",    "0"),
)

# Spalten des aktiven Befeuchtertests (v10): (Name, Typ, Default)
_V10_COLUMNS = (
    ("mois_probe_interval_h", "INTEGER", "2"),
    ("mois_probe_secs",       "INTEGER", "40"),
    ("mois_probe_min_rise",   "REAL",    "0.5"),
    ("mois_probe_last",       "REAL",    "0"),
)

# Befeuchtersperre nach dem Kühlen (v11): (Name, Typ, Default)
_V11_COLUMNS = (
    ("lock_secs_mois_after_cool", "INTEGER", "600"),
)

# Befeuchter-Mitlauf beim Kühlstart (v12): (Name, Typ, Default)
_V12_COLUMNS = (
    ("mois_secs_cool_start", "INTEGER", "20"),
)

# Trockenlauf-Schutz je Befeuchterlauf (v13): (Name, Typ, Default)
_V13_COLUMNS = (
    ("mois_dry_max_secs", "INTEGER", "120"),
)

# Archiv: Rohdaten-Tage + Speicherwarnung (v14): (Name, Typ, Default)
_V14_COLUMNS = (
    ("arch_raw_days",    "INTEGER", "14"),
    ("arch_min_free_mb", "INTEGER", "500"),
)

_V15_COLUMNS = (
    ("circ_interval_min", "INTEGER", "20"),
    ("circ_secs",         "INTEGER", "120"),
)

# Ausnahme der Befeuchtersperre + Abschaltpunkt Frischluft (v16)
_V16_COLUMNS = (
    ("mois_lock_bypass_pct", "REAL", "6.0"),
    ("fana_off_below",       "REAL", "1.0"),
)


def apply_migrations(db: Database, default_config: dict) -> None:
    """
    Initialisiert das Schema und führt fehlende Migrationen aus.

    Args:
        db:             Geöffnete Datenbankverbindung
        default_config: Default-Werte für den ersten Config-Eintrag
    """
    _create_tables(db)
    current_version = _get_schema_version(db)

    if current_version == 0:
        logger.info("Neue Datenbank — initialisiere Schema v1.")
        _init_config(db, default_config)
        _set_schema_version(db, 1)
        logger.info("Schema v1 initialisiert.")
        return

    if current_version < CURRENT_SCHEMA_VERSION:
        logger.info(f"Schema-Version {current_version} → {CURRENT_SCHEMA_VERSION} — starte Migration.")
        if current_version < 2:
            _migrate_v1_to_v2(db)
            _set_schema_version(db, 2)
        if current_version < 3:
            _migrate_v2_to_v3(db)
            _set_schema_version(db, 3)
        if current_version < 4:
            _migrate_v3_to_v4(db)
            _set_schema_version(db, 4)
        if current_version < 5:
            _migrate_v4_to_v5(db)
            _set_schema_version(db, 5)
        if current_version < 6:
            _migrate_v5_to_v6(db)
            _set_schema_version(db, 6)
        if current_version < 7:
            _migrate_v6_to_v7(db)
            _set_schema_version(db, 7)
        if current_version < 8:
            _migrate_v7_to_v8(db)
            _set_schema_version(db, 8)
        if current_version < 9:
            _migrate_v8_to_v9(db)
            _set_schema_version(db, 9)
        if current_version < 10:
            _migrate_v9_to_v10(db)
            _set_schema_version(db, 10)
        if current_version < 11:
            _migrate_v10_to_v11(db)
            _set_schema_version(db, 11)
        if current_version < 12:
            _migrate_v11_to_v12(db)
            _set_schema_version(db, 12)
        if current_version < 13:
            _migrate_v12_to_v13(db)
            _set_schema_version(db, 13)
        if current_version < 14:
            _migrate_v13_to_v14(db)
            _set_schema_version(db, 14)
        if current_version < 15:
            _migrate_v14_to_v15(db)
            _set_schema_version(db, 15)
        if current_version < 16:
            _migrate_v15_to_v16(db)
            _set_schema_version(db, 16)
        logger.info("Migration abgeschlossen.")

    logger.info(f"Datenbankschema Version {CURRENT_SCHEMA_VERSION} — OK.")


def _create_tables(db: Database) -> None:
    """Erstellt alle Tabellen (IF NOT EXISTS — idempotent)."""
    for statement in ALL_TABLES:
        db.execute(statement)


def _get_schema_version(db: Database) -> int:
    """Gibt die aktuelle Schema-Version zurück (0 = neu/leer)."""
    row = db.fetchone("SELECT MAX(version) as v FROM schema_version")
    if row is None or row["v"] is None:
        return 0
    return int(row["v"])


def _set_schema_version(db: Database, version: int) -> None:
    db.execute(
        "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
        (version, time.time()),
    )


def _migrate_v1_to_v2(db: Database) -> None:
    """
    v1 → v2: bme280_address Spalte hinzufügen.
    """
    try:
        db.execute(
            "ALTER TABLE config ADD COLUMN bme280_address INTEGER NOT NULL DEFAULT 118"
        )
        logger.info("Migration v2: bme280_address Spalte hinzugefügt.")
    except Exception as e:
        # Spalte existiert bereits (z.B. bei erneuter Migration)
        logger.warning(f"Migration v2 übersprungen (Spalte existiert?): {e}")


def _migrate_v2_to_v3(db: Database) -> None:
    """
    v2 → v3: Per-Rolle-Adressen sensor_intern_address / sensor_extern_address.
    Initialisiert mit sht31_address bzw. aht21_address wenn vorhanden.
    """
    for col, default in (
        ("sensor_intern_address", 68),   # 0x44
        ("sensor_extern_address", 56),   # 0x38
    ):
        try:
            db.execute(
                f"ALTER TABLE config ADD COLUMN {col} INTEGER NOT NULL DEFAULT {default}"
            )
            logger.info(f"Migration v3: {col} Spalte hinzugefügt.")
        except Exception as e:
            logger.warning(f"Migration v3 ({col}) übersprungen: {e}")

    # Vorhandene Typ-Adressen als Startwert übernehmen
    try:
        db.execute(
            "UPDATE config SET "
            "sensor_intern_address = COALESCE(sht31_address, 68), "
            "sensor_extern_address = COALESCE(aht21_address, 56) "
            "WHERE id = 1"
        )
    except Exception as e:
        logger.warning(f"Migration v3: Adressen-Init übersprungen: {e}")


def _migrate_v3_to_v4(db: Database) -> None:
    """v3 → v4: ntfy_token Spalte für Bearer-Authentifizierung."""
    try:
        db.execute("ALTER TABLE config ADD COLUMN ntfy_token TEXT NOT NULL DEFAULT ''")
        logger.info("Migration v4: ntfy_token Spalte hinzugefügt.")
    except Exception as e:
        logger.warning(f"Migration v4 übersprungen: {e}")


def _migrate_v4_to_v5(db: Database) -> None:
    """v4 → v5: ntfy_user Spalte für Basic-Auth."""
    try:
        db.execute("ALTER TABLE config ADD COLUMN ntfy_user TEXT NOT NULL DEFAULT ''")
        logger.info("Migration v5: ntfy_user Spalte hinzugefügt.")
    except Exception as e:
        logger.warning(f"Migration v5 übersprungen: {e}")


def _migrate_v5_to_v6(db: Database) -> None:
    """v5 → v6: relay_active_high für active-high Relais (0 = active-low, Standard)."""
    try:
        db.execute("ALTER TABLE config ADD COLUMN relay_active_high INTEGER NOT NULL DEFAULT 0")
        logger.info("Migration v6: relay_active_high Spalte hinzugefügt.")
    except Exception as e:
        logger.warning(f"Migration v6 übersprungen: {e}")


def _migrate_v6_to_v7(db: Database) -> None:
    """v6 → v7: Parameter der Nachlauf-Kompensation (Offset, Vorhalt, Mindestpause, Sperre)."""
    for col, sql_type in _V7_COLUMNS:
        try:
            db.execute(f"ALTER TABLE config ADD COLUMN {col} {sql_type} NOT NULL DEFAULT 0")
            logger.info(f"Migration v7: {col} Spalte hinzugefügt.")
        except Exception as e:
            logger.warning(f"Migration v7 ({col}) übersprungen: {e}")


def _migrate_v7_to_v8(db: Database) -> None:
    """v7 → v8: Geplanter Luftwechsel (Intervall, Dauer, Abbruchgrenzen)."""
    for col, sql_type, default in _V8_COLUMNS:
        try:
            db.execute(f"ALTER TABLE config ADD COLUMN {col} {sql_type} NOT NULL DEFAULT {default}")
            logger.info(f"Migration v8: {col} Spalte hinzugefügt.")
        except Exception as e:
            logger.warning(f"Migration v8 ({col}) übersprungen: {e}")


def _migrate_v8_to_v9(db: Database) -> None:
    """v8 → v9: Trockenlauf-Schutz für den Befeuchter."""
    for col, sql_type, default in _V9_COLUMNS:
        try:
            db.execute(f"ALTER TABLE config ADD COLUMN {col} {sql_type} NOT NULL DEFAULT {default}")
            logger.info(f"Migration v9: {col} Spalte hinzugefügt.")
        except Exception as e:
            logger.warning(f"Migration v9 ({col}) übersprungen: {e}")


def _migrate_v9_to_v10(db: Database) -> None:
    """v9 → v10: aktiver Befeuchtertest."""
    for col, sql_type, default in _V10_COLUMNS:
        try:
            db.execute(f"ALTER TABLE config ADD COLUMN {col} {sql_type} NOT NULL DEFAULT {default}")
            logger.info(f"Migration v10: {col} Spalte hinzugefügt.")
        except Exception as e:
            logger.warning(f"Migration v10 ({col}) übersprungen: {e}")


def _migrate_v10_to_v11(db: Database) -> None:
    """v10 → v11: Befeuchtersperre nach dem Kühlen."""
    for col, sql_type, default in _V11_COLUMNS:
        try:
            db.execute(f"ALTER TABLE config ADD COLUMN {col} {sql_type} NOT NULL DEFAULT {default}")
            logger.info(f"Migration v11: {col} Spalte hinzugefügt.")
        except Exception as e:
            logger.warning(f"Migration v11 ({col}) übersprungen: {e}")


def _migrate_v11_to_v12(db: Database) -> None:
    """v11 → v12: Befeuchter-Mitlauf beim Kühlstart."""
    for col, sql_type, default in _V12_COLUMNS:
        try:
            db.execute(f"ALTER TABLE config ADD COLUMN {col} {sql_type} NOT NULL DEFAULT {default}")
            logger.info(f"Migration v12: {col} Spalte hinzugefügt.")
        except Exception as e:
            logger.warning(f"Migration v12 ({col}) übersprungen: {e}")


def _migrate_v12_to_v13(db: Database) -> None:
    """
    v12 → v13: Trockenlauf-Schutz wertet jeden Befeuchterlauf (absolute Feuchte).
    mois_dry_min_rise wechselt von %rF auf g/m³; die Spalten des alten
    Befeuchtertests (mois_probe_*) und mois_dry_check_min bleiben ungenutzt.
    """
    for col, sql_type, default in _V13_COLUMNS:
        try:
            db.execute(f"ALTER TABLE config ADD COLUMN {col} {sql_type} NOT NULL DEFAULT {default}")
            logger.info(f"Migration v13: {col} Spalte hinzugefügt.")
        except Exception as e:
            logger.warning(f"Migration v13 ({col}) übersprungen: {e}")
    db.execute("UPDATE config SET mois_dry_min_rise = 0.2")


def _migrate_v13_to_v14(db: Database) -> None:
    """
    v13 → v14: Rohdaten nach Tagen, ältere verdichtet (state_archive_agg,
    legt _create_tables an); arch_handling bleibt ungenutzt.
    """
    for col, sql_type, default in _V14_COLUMNS:
        try:
            db.execute(f"ALTER TABLE config ADD COLUMN {col} {sql_type} NOT NULL DEFAULT {default}")
            logger.info(f"Migration v14: {col} Spalte hinzugefügt.")
        except Exception as e:
            logger.warning(f"Migration v14 ({col}) übersprungen: {e}")


def _migrate_v14_to_v15(db: Database) -> None:
    """v14 → v15: Umluft-Intervall gegen stehende Luft."""
    for col, sql_type, default in _V15_COLUMNS:
        try:
            db.execute(f"ALTER TABLE config ADD COLUMN {col} {sql_type} NOT NULL DEFAULT {default}")
            logger.info(f"Migration v15: {col} Spalte hinzugefügt.")
        except Exception as e:
            logger.warning(f"Migration v15 ({col}) übersprungen: {e}")


def _migrate_v15_to_v16(db: Database) -> None:
    """v15 → v16: Ausnahme der Befeuchtersperre einstellbar, Frischluft-Abschaltpunkt."""
    for col, sql_type, default in _V16_COLUMNS:
        try:
            db.execute(f"ALTER TABLE config ADD COLUMN {col} {sql_type} NOT NULL DEFAULT {default}")
            logger.info(f"Migration v16: {col} Spalte hinzugefügt.")
        except Exception as e:
            logger.warning(f"Migration v16 ({col}) übersprungen: {e}")


def _init_config(db: Database, defaults: dict) -> None:
    """
    Legt den initialen Config-Eintrag (id=1) an.
    Wird nur beim ersten Start einer leeren DB aufgerufen.
    """
    db.execute(
        """
        INSERT OR IGNORE INTO config (
            id, power, mode,
            target_temp, target_hum,
            hum_hyst_mois, temp_hyst_cool, hum_hyst_fana, temp_hyst_heat,
            abs_hum_threshold, aht21_hyst_humidify, aht21_hyst_protect,
            refreshrate, email_sleep, arch_handling,
            gpio_pin_fanu, gpio_pin_cool, gpio_pin_fana,
            gpio_pin_mois, gpio_pin_heat,
            i2c_bus, sht31_address, aht21_address, bme280_address,
            sensor_intern, sensor_intern_address,
            sensor_extern, sensor_extern_address,
            weight_sensor_type, weight_sensor_pin_data,
            weight_sensor_pin_clock, weight_sensor_scale,
            mail_enabled, mail_smtp, mail_port,
            mail_user, mail_password, mail_receiver,
            ntfy_enabled, ntfy_server, ntfy_topic, ntfy_user, ntfy_token,
            updated_at
        ) VALUES (
            1, 1, 1,
            :target_temp, :target_hum,
            :hum_hyst_mois, :temp_hyst_cool, :hum_hyst_fana, :temp_hyst_heat,
            :abs_hum_threshold, :aht21_hyst_humidify, :aht21_hyst_protect,
            :refreshrate, :email_sleep, :arch_handling,
            :gpio_pin_fanu, :gpio_pin_cool, :gpio_pin_fana,
            :gpio_pin_mois, :gpio_pin_heat,
            :i2c_bus, :sht31_address, :aht21_address, :bme280_address,
            :sensor_intern, :sensor_intern_address,
            :sensor_extern, :sensor_extern_address,
            :weight_sensor_type, :weight_sensor_pin_data,
            :weight_sensor_pin_clock, :weight_sensor_scale,
            :mail_enabled, :mail_smtp, :mail_port,
            :mail_user, :mail_password, :mail_receiver,
            :ntfy_enabled, :ntfy_server, :ntfy_topic, :ntfy_user, :ntfy_token,
            :updated_at
        )
        """,
        defaults,
    )
    logger.info("Standard-Konfiguration geschrieben.")
