"""
test_target_limits.py — Grenzen der Solltemperatur (−2–40 °C).

Startseite (/api/targets), Einstellungen, Reifeprogramme und Rezept-Import
prüfen dieselben Grenzen.
"""

import os
import sys
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from flask import Flask

import app.api.control as control
from app.api.import_recipe import _parse_recipe
from app.api.programs import _validate_program


def client():
    flask_app = Flask(__name__)
    flask_app.controller = MagicMock()
    flask_app.register_blueprint(control.bp)
    return flask_app, flask_app.test_client()


def test_targets_reject_out_of_range():
    print("── /api/targets lehnt Werte außerhalb ab ────────")
    flask_app, c = client()
    for temp in (-2.1, 40.1, 99):
        r = c.post("/api/targets", json={"target_temp": temp})
        assert r.status_code == 400, temp
        assert "target_temp" in r.get_json()["details"][0]
    r = c.post("/api/targets", json={"target_hum": 101})
    assert r.status_code == 400
    flask_app.controller.update_config.assert_not_called()


def test_targets_accept_limits():
    print("── /api/targets nimmt −2 und 40 °C an ────────────")
    flask_app, c = client()
    for temp in (-2, 13.8, 40):
        r = c.post("/api/targets", json={"target_temp": temp})
        assert r.status_code == 200, temp
    assert flask_app.controller.update_config.call_count == 3


def step(temp):
    return {"name": "Test", "steps": [{"duration_h": 24, "temp": temp, "moist": 78}]}


def test_program_step_limits():
    print("── Reifeprogramm: Schritt −2–40 °C ───────────────")
    assert not _validate_program(step(-2))
    assert not _validate_program(step(40))
    assert "temp" in _validate_program(step(-3))[0]
    assert "temp" in _validate_program(step(41))[0]


def test_recipe_import_limits():
    print("── Rezept-Import: −2–40 °C ───────────────────────")
    def recipe(temp):
        return {"name": "Test", "recipeInstructions": [
            {"name": "Reifen", "duration_h": 24, "temp": temp, "moist": 78}]}
    _, errors = _parse_recipe(recipe(45))
    assert any("temp=45" in e for e in errors)
    _, errors = _parse_recipe(recipe(14))
    assert not any("temp" in e for e in errors)
