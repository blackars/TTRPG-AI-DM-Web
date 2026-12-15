"""Pruebas de campañas/sesiones MCP (T7): numeración, recap citado y edición."""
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
from sqlmodel import Session

import main
import mcp_server
from db import engine
from models import CampaignSession


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


def _error(fn, codigo: str):
    with pytest.raises(Exception) as excinfo:
        fn()
    assert codigo in str(excinfo.value), str(excinfo.value)


def test_flujo_completo_campana_sesion_recap(client):
    campana = mcp_server.create_campaign(
        f"Campaña test {uuid.uuid4().hex[:6]}", sistema="d20",
        notas="Notas de prueba")
    assert campana["id"] and campana["nombre"].startswith("Campaña test")
    assert campana["total_sesiones"] == 0
    assert campana["request_id"]

    listadas = mcp_server.list_campaigns()["items"]
    assert any(c["id"] == campana["id"] for c in listadas)

    sesion = mcp_server.start_session(campana["id"], titulo="La cripta")
    assert sesion["numero"] == 1 and sesion["estado"] == "abierta"
    assert sesion["titulo"] == "La cripta" and sesion["fecha"]

    tirada = mcp_server.roll_dice(
        "1d20+2", reason="forzar la puerta del test")["tirada"]
    activa = mcp_server.get_active_scene()
    token = mcp_server.add_token(
        "Portador T7", scene_id=activa["id"], emoji="🧪", x=1, y=1)["token"]

    cerrada = mcp_server.end_session(sesion["id"])
    assert cerrada["estado"] == "cerrada"
    assert cerrada["provider"] in ("mock", "mock (fallback)")
    recap = cerrada["recap"]
    # El recap determinista cita la tirada real y no inventa datos.
    assert f"[dice_log:{tirada['id']}]" in recap
    assert f"1d20+2 = {tirada['total']}" in recap
    assert "[event:" in recap
    assert cerrada["tiradas_incluidas"] >= 1

    detalle = mcp_server.get_recap(sesion["id"])
    assert detalle["session"]["estado"] == "cerrada"
    assert detalle["recap"] == recap
    assert any(t["id"] == tirada["id"] for t in detalle["tiradas"])
    assert any(e["tipo"] == "token_agregado" for e in detalle["eventos"])
    assert detalle["campaign"]["id"] == campana["id"]

    # Numeración siguiente tras cerrar la primera.
    segunda = mcp_server.start_session(campana["id"])
    assert segunda["numero"] == 2
    assert segunda["titulo"] == "Sesión 2"
    sesiones = mcp_server.list_sessions(campana["id"])["items"]
    assert [s["numero"] for s in sesiones] == [1, 2]

    # Limpieza del token de prueba.
    mcp_server.remove_token(token["id"], scene_id=activa["id"], confirm=True)


def test_recap_manual_y_edicion_posterior(client):
    campana = mcp_server.create_campaign("Campaña edición recap")
    sesion = mcp_server.start_session(campana["id"], titulo="Corta")
    cerrada = mcp_server.end_session(
        sesion["id"], recap="Recap escrito a mano por el DM.")
    assert cerrada["recap"] == "Recap escrito a mano por el DM."
    assert cerrada["provider"] == "manual"

    # El humano puede editar el recap guardado después de cerrar.
    editado = "Recap editado tras la partida: la puerta cedió."
    with Session(engine) as session:
        fila = session.get(CampaignSession, sesion["id"])
        fila.recap = editado
        session.add(fila)
        session.commit()
    detalle = mcp_server.get_recap(sesion["id"])
    assert detalle["recap"] == editado
    assert detalle["provider"] == "guardado"


def test_get_recap_sesion_abierta_genera_sin_cerrar(client):
    campana = mcp_server.create_campaign("Campaña recap vivo")
    sesion = mcp_server.start_session(campana["id"])
    tirada = mcp_server.roll_dice("1d6", reason="recap vivo")["tirada"]
    detalle = mcp_server.get_recap(sesion["id"])
    assert detalle["session"]["estado"] == "abierta"
    assert f"[dice_log:{tirada['id']}]" in detalle["recap"]
    # No persiste el recap generado al vuelo en una sesión abierta.
    with Session(engine) as session:
        assert session.get(CampaignSession, sesion["id"]).recap == ""


def test_errores_de_campana_y_sesion(client):
    _error(lambda: mcp_server.create_campaign(""), "invalid_input")
    _error(lambda: mcp_server.create_campaign("x" * 121), "invalid_input")
    _error(lambda: mcp_server.start_session(999999), "not_found")
    _error(lambda: mcp_server.list_sessions(999999), "not_found")
    _error(lambda: mcp_server.end_session(999999), "not_found")
    _error(lambda: mcp_server.get_recap(999999), "not_found")
    _error(lambda: mcp_server.start_session(0), "invalid_input")

    campana = mcp_server.create_campaign("Campaña errores")
    sesion = mcp_server.start_session(campana["id"])
    mcp_server.end_session(sesion["id"], recap="Cierre de prueba.")
    _error(lambda: mcp_server.end_session(sesion["id"]), "conflict")


def test_create_campaign_exige_scope_write(client, monkeypatch):
    monkeypatch.setenv("TTRPG_MCP_SCOPES", "read")
    _error(lambda: mcp_server.create_campaign("No debería crearse"), "forbidden")
    # Y sigue habiendo lectura disponible con el mismo scope.
    assert mcp_server.list_campaigns()["items"] is not None
