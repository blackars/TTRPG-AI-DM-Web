"""Pruebas de los resources MCP `ttrpg://…` (T3): datos y 404."""
from __future__ import annotations

import asyncio
import json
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

tools_read = mcp_server.tools_read
ReadToolError = tools_read.ReadToolError


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


async def _leer(uri: str) -> dict:
    contenidos = await mcp_server.mcp.read_resource(uri)
    return json.loads(contenidos[0].content)


def test_catalogo_de_resources(client):
    async def catalogo():
        estaticos = [str(r.uri) for r in await mcp_server.mcp.list_resources()]
        plantillas = [t.uriTemplate for t in await mcp_server.mcp.list_resource_templates()]
        return estaticos, plantillas

    estaticos, plantillas = asyncio.run(catalogo())
    assert set(estaticos) == {
        "ttrpg://context/current", "ttrpg://scenes/active", "ttrpg://events/recent"}
    assert set(plantillas) == {
        "ttrpg://scenes/{scene_id}", "ttrpg://characters/{character_id}",
        "ttrpg://npcs/{npc_id}", "ttrpg://saves/{save_id}",
        "ttrpg://library/{ficha_id}",
    }


def test_context_current_sin_notas(client):
    secreto = "SECRETO-DM-resource-6789"
    original = client.get("/api/modules/notas/state").json()["texto"]
    try:
        client.post("/api/modules/notas/action",
                    json={"action": "guardar", "texto": secreto})
        datos = asyncio.run(_leer("ttrpg://context/current"))
        for clave in ("meta", "table", "cast", "scene", "recent", "npcs",
                      "notes", "library", "minibase", "citations"):
            assert clave in datos
        assert datos["notes"]["items"] in ({}, [], None)
        assert secreto not in json.dumps(datos, ensure_ascii=False)
    finally:
        client.post("/api/modules/notas/action",
                    json={"action": "guardar", "texto": original})


def test_escenas_personaje_npc_y_eventos(client):
    activa = asyncio.run(_leer("ttrpg://scenes/active"))
    assert activa["activo"] is True and "tokens" in activa

    otra = asyncio.run(_leer(f"ttrpg://scenes/{activa['id']}"))
    assert otra["id"] == activa["id"]

    personajes = mcp_server.list_characters()["items"]
    ficha = asyncio.run(_leer(f"ttrpg://characters/{personajes[0]['id']}"))
    assert ficha["nombre"] == personajes[0]["nombre"]
    assert "inventario" in ficha and "notas" not in ficha

    npcs = mcp_server.list_npcs()["items"]
    npc = asyncio.run(_leer(f"ttrpg://npcs/{npcs[0]['id']}"))
    assert npc["nombre"] == npcs[0]["nombre"] and "notas" not in npc

    eventos = asyncio.run(_leer("ttrpg://events/recent"))
    assert isinstance(eventos["items"], list) and len(eventos["items"]) <= 20


def test_save_resumen_sin_snapshot(client):
    guardada = client.post("/api/modules/partidas/action", json={
        "action": "guardar", "nombre": "Partida resource T3"}).json()
    mia = next(p for p in guardada["partidas"] if p["nombre"] == "Partida resource T3")
    datos = asyncio.run(_leer(f"ttrpg://saves/{mia['id']}"))
    assert datos["nombre"] == "Partida resource T3"
    assert set(datos) == {"id", "nombre", "ts", "bytes", "resumen"}
    assert "snapshot" not in datos and "tablas" not in datos


def test_library_resource(client):
    datos = asyncio.run(_leer("ttrpg://library/dnd-5e"))
    assert datos["id"] == "dnd-5e"
    assert datos["contenido"]
    assert "busqueda" not in datos and "ruta" not in datos


def test_resources_inexistentes(client):
    for uri, codigo in (
        ("ttrpg://scenes/999999", "not_found"),
        ("ttrpg://scenes/abc", "invalid_input"),
        ("ttrpg://characters/999999", "not_found"),
        ("ttrpg://npcs/999999", "not_found"),
        ("ttrpg://saves/999999", "not_found"),
        ("ttrpg://library/no-existe", "not_found"),
    ):
        with pytest.raises(Exception) as excinfo:
            asyncio.run(_leer(uri))
        assert codigo in str(excinfo.value), uri
        assert "Traceback" not in str(excinfo.value)

    with pytest.raises(ReadToolError) as excinfo:
        tools_read.resource_scene("999999")
    assert excinfo.value.code == "not_found"
    with pytest.raises(ReadToolError) as excinfo:
        tools_read.resource_character("abc")
    assert excinfo.value.code == "invalid_input"
