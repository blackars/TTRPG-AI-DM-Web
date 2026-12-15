"""Pruebas de ambiencia MCP (T7): set/get playlist y evento."""
from __future__ import annotations

import os
import sys
import tempfile
import uuid
from pathlib import Path

if "main" not in sys.modules:
    RUTA_DB = Path(tempfile.gettempdir()) / "ttrpg_assistant_test.db"
    RUTA_DB.unlink(missing_ok=True)
    os.environ["TTRPG_DB"] = str(RUTA_DB)
    os.environ["DM_PROVIDER"] = "mock"
    os.environ["MINIBASE_URL"] = ""

import pytest
from fastapi.testclient import TestClient

import main
import mcp_server


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


def _error(fn, codigo: str):
    with pytest.raises(Exception) as excinfo:
        fn()
    assert codigo in str(excinfo.value), str(excinfo.value)


def test_set_y_get_ambience_escena_activa(client):
    sonido = next(
        s for g in mcp_server.list_sounds()["grupos"] for s in g["sonidos"])
    volumen0, loop0 = sonido["volumen"], sonido["loop"]
    activa = mcp_server.get_active_scene()
    try:
        resultado = mcp_server.set_ambience(
            sonido["id"], volume=0.25, loop=False)
        assert resultado["scene_id"] == activa["id"]
        assert sonido["id"] in resultado["playlist"]
        assert resultado["sound"]["volumen"] == 0.25
        assert resultado["sound"]["loop"] is False

        detalle = mcp_server.get_ambience()
        assert detalle["scene"]["id"] == activa["id"]
        assert sonido["id"] in detalle["sound_ids"]
        nombres = [s["nombre"] for s in detalle["playlist"]]
        assert sonido["nombre"] in nombres
        assert detalle["total_sonidos_disponibles"] >= 1

        # La escena real refleja la playlist (fuente de verdad única).
        escena = mcp_server.get_scene(activa["id"])
        assert sonido["id"] in escena["playlist"]

        # El handler del módulo emite escenario/playlist (nombre real).
        eventos = mcp_server.get_events(
            limit=10, modulo="escenario", tipo="playlist")["items"]
        assert eventos
        assert eventos[0]["payload"]["scene_id"] == activa["id"]
    finally:
        mcp_server.set_ambience(sonido["id"], volume=volumen0, loop=loop0)


def test_set_ambience_escena_explicita(client):
    inactiva = next(
        s for s in mcp_server.list_scenes()["items"] if not s["activo"])
    sonido = mcp_server.list_sounds()["grupos"][0]["sonidos"][0]
    resultado = mcp_server.set_ambience(sonido["id"], scene_id=inactiva["id"])
    assert resultado["scene_id"] == inactiva["id"]
    assert sonido["id"] in resultado["playlist"]
    detalle = mcp_server.get_ambience(scene_id=inactiva["id"])
    assert sonido["id"] in detalle["sound_ids"]


def test_ambience_idempotencia_y_errores(client):
    sonido = mcp_server.list_sounds()["grupos"][0]["sonidos"][0]
    clave = f"amb-{uuid.uuid4().hex}"
    r1 = mcp_server.set_ambience(
        sonido["id"], volume=0.4, idempotency_key=clave)
    r2 = mcp_server.set_ambience(
        sonido["id"], volume=0.4, idempotency_key=clave)
    assert r1 == r2

    _error(lambda: mcp_server.set_ambience(sonido["id"], volume=2),
           "invalid_input")
    _error(lambda: mcp_server.set_ambience(999999), "not_found")
    _error(lambda: mcp_server.get_ambience(scene_id=999999), "not_found")
    _error(lambda: mcp_server.set_ambience(sonido["id"], scene_id=999999),
           "not_found")
