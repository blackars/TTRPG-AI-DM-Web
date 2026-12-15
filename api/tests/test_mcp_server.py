"""Pruebas del servidor MCP (api/mcp/server.py + api/mcp_server.py).

Sin red salvo el subprocess stdio local: se importa el entrypoint (que
precarga el SDK `mcp` y reexporta las funciones de las tools) y se habla
con el servidor real por stdio con un cliente del propio SDK, que además
prueba que stdout no lleva nada más que JSON-RPC.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[1]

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
from db import DB_PATH

# Importar el cliente del SDK *después* del entrypoint: este precarga el
# SDK `mcp` en sys.modules (sin él, `api/mcp/` sombrearía al SDK).
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


def test_health_directo(client):
    salud = mcp_server.health()
    assert salud["ok"] is True
    assert salud["version"] == mcp_server.VERSION
    assert salud["db"] == str(DB_PATH)
    assert set(salud["counts"]) == {"scenes", "characters", "npcs"}
    assert all(isinstance(v, int) for v in salud["counts"].values())
    assert salud["counts"]["scenes"] >= 1  # sembrado por el lifespan de la API
    assert salud["provider"] == "mock"
    # Las funciones reexportadas son las del módulo del servidor.
    assert mcp_server.health.__module__.endswith("ttrpg_mcp_server_impl")


def test_get_context_pack_directo(client):
    pack = mcp_server.get_context_pack(
        audience="players", budget_tokens=500)
    assert pack["budget"]["limit"] == 500
    assert pack["budget"]["used"] <= 500
    assert pack["notes"]["items"] in ({}, [], None)

    amplio = mcp_server.get_context_pack(audience="dm")
    assert amplio["budget"]["used"] <= amplio["budget"]["limit"]
    assert amplio["cast"]["items"] and amplio["citations"]


def test_tools_registradas_solo_lectura():
    herramientas = asyncio.run(mcp_server.mcp.list_tools())
    por_nombre = {t.name: t for t in herramientas}
    # T2 fijó health/get_context_pack; T3 añade las de lectura (readOnly) y
    # T5 las de escritura (readOnlyHint=False, scope write).
    assert {"health", "get_context_pack"} <= set(por_nombre)
    escritura = {"roll_dice", "activate_scene", "add_token", "move_token",
                 "remove_token", "set_light", "play_sound", "set_hp",
                 "add_dm_note", "generate_npc_text",
                 "link_mini", "publish_table_state",
                 "create_campaign", "start_session", "end_session",
                 "npc_voice", "set_ambience"}
    for herramienta in por_nombre.values():
        assert herramienta.annotations is not None
        if herramienta.name in escritura:
            assert herramienta.annotations.readOnlyHint is False
        else:
            assert herramienta.annotations.readOnlyHint is True


def test_http_solo_loopback():
    with pytest.raises(SystemExit) as excinfo:
        mcp_server.main(["--http", "--host", "0.0.0.0", "--port", "8101"])
    assert excinfo.value.code == 2


def _datos_resultado(resultado):
    if getattr(resultado, "structuredContent", None):
        return resultado.structuredContent
    return json.loads(resultado.content[0].text)


async def _conversar_stdio(env_extra: dict, guion):
    env = {**os.environ, "DM_PROVIDER": "mock", **env_extra}
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(API_DIR / "mcp_server.py")],
        cwd=str(API_DIR),
        env=env,
    )
    async with stdio_client(params) as (lectura, escritura):
        async with ClientSession(lectura, escritura) as sesion:
            await sesion.initialize()
            return await guion(sesion)


def test_stdio_lista_y_llama_tools(client):
    async def guion(sesion):
        listado = await sesion.list_tools()
        nombres = {t.name for t in listado.tools}
        assert {"health", "get_context_pack"} <= nombres
        salud = _datos_resultado(await sesion.call_tool("health", {}))
        pack = _datos_resultado(await sesion.call_tool(
            "get_context_pack", {"audience": "dm", "budget_tokens": 1000}))
        return salud, pack

    salud, pack = asyncio.run(
        _conversar_stdio({"TTRPG_DB": str(DB_PATH)}, guion))
    assert salud["ok"] is True
    assert salud["version"] == mcp_server.VERSION
    assert salud["db"] == str(DB_PATH)
    assert pack["budget"]["used"] <= pack["budget"]["limit"] == 1000


def test_stdio_respeta_ttrpg_db_y_no_siembra_por_defecto(tmp_path):
    db_nueva = tmp_path / "mcp_sin_seed.db"

    async def guion(sesion):
        return _datos_resultado(await sesion.call_tool("health", {}))

    salud = asyncio.run(_conversar_stdio({"TTRPG_DB": str(db_nueva)}, guion))
    assert salud["db"] == str(db_nueva)
    assert salud["counts"] == {"scenes": 0, "characters": 0, "npcs": 0}
