"""Pruebas de las tools de lectura MCP (T3): claves, errores y audiencias."""
from __future__ import annotations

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


def test_list_y_get_characters(client):
    listado = mcp_server.list_characters()
    assert listado["items"]
    for item in listado["items"]:
        assert set(item) == {"id", "nombre", "kind", "hp", "hp_max", "emoji"}

    primero = listado["items"][0]
    ficha = mcp_server.get_character(primero["id"])
    for clave in ("id", "nombre", "kind", "hp", "hp_max", "emoji",
                  "stats", "inventario", "inventario_total_items"):
        assert clave in ficha
    assert isinstance(ficha["inventario"], list)
    for seccion in ficha["inventario"]:
        assert "items" in seccion

    sin_notas = mcp_server.get_character(primero["id"], audience="players")
    assert "notas" not in sin_notas


def test_list_y_get_npcs_audiencia(client):
    listado = mcp_server.list_npcs()
    assert listado["items"]
    for item in listado["items"]:
        assert set(item) == {"id", "nombre", "voz", "tono"}

    npc_dm = next(
        (n for n in listado["items"]
         if mcp_server.get_npc(n["id"], audience="dm").get("notas")),
        listado["items"][0],
    )
    ficha_dm = mcp_server.get_npc(npc_dm["id"], audience="dm")
    assert "frases" in ficha_dm and "notas" in ficha_dm

    ficha_jug = mcp_server.get_npc(npc_dm["id"], audience="players")
    assert "notas" not in ficha_jug
    if ficha_dm["notas"]:
        assert ficha_dm["notas"] not in json.dumps(ficha_jug, ensure_ascii=False)

    ficha_pub = mcp_server.get_npc(npc_dm["id"], audience="public")
    assert "notas" not in ficha_pub


def test_escenas(client):
    listado = mcp_server.list_scenes()
    assert listado["items"]
    for item in listado["items"]:
        assert set(item) == {"id", "nombre", "activo", "tokens_count"}

    activa = mcp_server.get_active_scene()
    assert activa is not None and activa["activo"] is True
    assert activa["tokens_count"] == len(activa["tokens"])

    escena = mcp_server.get_scene(activa["id"])
    assert escena["nombre"] == activa["nombre"]
    assert "presentacion" in escena


def test_reglas_sonidos_y_partidas(client):
    reglas = mcp_server.get_rules()
    assert reglas["mix_reglas"]["activos"]
    assert reglas["ruleset_activo"] is None or "nombre" in reglas["ruleset_activo"]

    sonidos = mcp_server.list_sounds()
    assert sonidos["total"] >= 1
    assert sonidos["grupos"] and sonidos["grupos"][0]["sonidos"]
    vacio = mcp_server.list_sounds(group="GrupoQueNoExisteXYZ")
    assert vacio == {"grupos": [], "total": 0}

    guardada = client.post("/api/modules/partidas/action", json={
        "action": "guardar", "nombre": "Partida MCP T3"}).json()
    assert any(p["nombre"] == "Partida MCP T3" for p in guardada["partidas"])

    partidas = mcp_server.list_saves()
    mia = next(p for p in partidas["items"] if p["nombre"] == "Partida MCP T3")
    assert set(mia) == {"id", "nombre", "ts"}
    assert "snapshot" not in json.dumps(partidas, ensure_ascii=False)


def test_eventos_filtros_y_limite(client):
    client.post("/api/modules/dado/action", json={
        "action": "tirar", "expr": "1d6", "razon": "evento MCP T3"})
    todos = mcp_server.get_events(limit=5)
    assert 1 <= len(todos["items"]) <= 5
    ids = [e["id"] for e in todos["items"]]
    assert ids == sorted(ids, reverse=True)
    assert todos["latest"] >= ids[0]

    del_dado = mcp_server.get_events(limit=10, modulo="dado", tipo="tirada")
    assert del_dado["items"]
    assert all(e["modulo"] == "dado" and e["tipo"] == "tirada"
               for e in del_dado["items"])

    desde = mcp_server.get_events(since_id=todos["latest"], limit=10)
    assert desde["items"] == []

    acotado = mcp_server.get_events(limit=10_000)
    assert acotado["limit"] == 200


def test_search_library_real_y_limitada(client):
    hallazgos = mcp_server.search_library("mythic")
    ids = [i["id"] for i in hallazgos["items"]]
    assert "mythic-gme" in ids
    assert hallazgos["total"] >= 1
    assert "sin ranking" in hallazgos["nota"].lower() or "limitación" in hallazgos["nota"].lower() or "subcadena" in hallazgos["nota"].lower()
    for item in hallazgos["items"]:
        assert {"id", "titulo", "resumen"} <= set(item)

    nada = mcp_server.search_library("xwqrtz-no-existe")
    assert nada["items"] == [] and nada["total"] == 0

    con_limite = mcp_server.search_library("stargrave", limit=1)
    assert len(con_limite["items"]) == 1
    assert con_limite["items"][0]["id"] == "stargrave"


def test_errores_de_ids(client):
    casos = [
        (lambda: mcp_server.get_character(999999), "not_found"),
        (lambda: mcp_server.get_character(0), "invalid_input"),
        (lambda: mcp_server.get_character(-3), "invalid_input"),
        (lambda: mcp_server.get_npc(999999), "not_found"),
        (lambda: mcp_server.get_scene(999999), "not_found"),
        (lambda: mcp_server.get_scene(0), "invalid_input"),
        (lambda: mcp_server.search_library(""), "invalid_input"),
        (lambda: mcp_server.search_library("   "), "invalid_input"),
    ]
    for llamada, codigo in casos:
        with pytest.raises(Exception) as excinfo:
            llamada()
        texto = str(excinfo.value)
        assert codigo in texto, texto
        assert "Traceback" not in texto

    # La capa de lógica expone el código de forma estructurada.
    with pytest.raises(ReadToolError) as excinfo:
        tools_read.get_scene(999999)
    assert excinfo.value.code == "not_found"
    # envelope() es el subdict "error" que el wrapper MCP serializa como
    # {"ok": false, "error": {...}}.
    assert excinfo.value.envelope()["code"] == "not_found"
    assert excinfo.value.envelope()["message"]
    with pytest.raises(ReadToolError) as excinfo:
        tools_read.get_events(since_id=-1)
    assert excinfo.value.code == "invalid_input"


def test_ninguna_tool_readonly_escribe(client):
    herramientas = __import__("asyncio").run(mcp_server.mcp.list_tools())
    escritura = {"roll_dice", "activate_scene", "add_token", "move_token",
                 "remove_token", "set_light", "play_sound", "set_hp",
                 "add_dm_note", "generate_npc_text",
                 "link_mini", "publish_table_state",
                 "create_campaign", "start_session", "end_session",
                 "npc_voice", "set_ambience"}
    for h in herramientas:
        assert h.annotations is not None, h.name
        if h.name in escritura:
            assert h.annotations.readOnlyHint is False, h.name
        else:
            # Las de lectura (T2/T3) siguen siendo de solo lectura.
            assert h.annotations.readOnlyHint is True, h.name
