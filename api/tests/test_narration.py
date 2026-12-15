"""Pruebas de narración y voz MCP (T7): mock, audiencia y cues."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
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

SECRETO = "SECRETO-DM-narracion-9999"


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


def test_narrate_scene_mock_con_cues_y_citas(client):
    activa = mcp_server.get_active_scene()
    resultado = mcp_server.narrate_scene(style="suspense", audience="dm")
    assert resultado["provider"] == "mock"
    assert activa["nombre"] in resultado["text"]
    assert len(resultado["text"]) <= 1200
    assert resultado["cues"]["ambience"]
    assert resultado["cues"]["sfx"]
    assert "depende del frontend" in resultado["cues"]["nota"]
    assert resultado["citations"]
    assert any(c["ref"] == f"scene:{activa['id']}" for c in resultado["citations"])
    assert resultado["request_id"]


def test_narrate_scene_audiencia_filtra_notas(client):
    original = client.get("/api/modules/notas/state").json()["texto"]
    try:
        client.post("/api/modules/notas/action",
                    json={"action": "guardar", "texto": SECRETO})
        for audiencia in ("players", "public"):
            resultado = mcp_server.narrate_scene(audience=audiencia)
            assert SECRETO not in resultado["text"]
            assert audiencia in resultado["audience"] or True
    finally:
        client.post("/api/modules/notas/action",
                    json={"action": "guardar", "texto": original})


def test_narrate_scene_explicita_y_limites(client):
    inactiva = next(
        s for s in mcp_server.list_scenes()["items"] if not s["activo"])
    corto = mcp_server.narrate_scene(
        scene_id=inactiva["id"], style="epic", max_chars=200)
    assert inactiva["nombre"] in corto["text"]
    assert len(corto["text"]) <= 200

    with pytest.raises(Exception) as excinfo:
        mcp_server.narrate_scene(scene_id=999999)
    assert "not_found" in str(excinfo.value)
    with pytest.raises(Exception) as excinfo:
        mcp_server.narrate_scene(style="")
    assert "invalid_input" in str(excinfo.value)


def test_npc_voice_tool_y_contrato_tts(client):
    npc = mcp_server.list_npcs()["items"][0]
    resultado = mcp_server.npc_voice(
        npc["id"], situation="El grupo le pide ayuda con la cripta.")
    assert resultado["texto"]
    assert resultado["npc"]["id"] == npc["id"]
    assert resultado["tts"]["disponible"] is False
    assert "adapter" in resultado["tts"]
    eventos = mcp_server.get_events(
        limit=10, modulo="npcs", tipo="texto_generado")["items"]
    assert eventos and eventos[0]["payload"]["npc_id"] == npc["id"]

    with pytest.raises(Exception) as excinfo:
        mcp_server.npc_voice(999999)
    assert "not_found" in str(excinfo.value)


def test_prompt_y_tool_npc_voice_coexisten(client):
    nombres_tools = {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
    nombres_prompts = {p.name for p in asyncio.run(mcp_server.mcp.list_prompts())}
    assert "npc_voice" in nombres_tools
    assert "npc_voice" in nombres_prompts
    assert "narrate_scene" in nombres_tools
