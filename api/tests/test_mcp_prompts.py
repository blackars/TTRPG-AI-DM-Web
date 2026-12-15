"""Pruebas de los prompts MCP (T3): render y filtro por audiencia."""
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

SECRETO = "SECRETO-DM-prompt-3456"


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


async def _texto_prompt(nombre: str, argumentos: dict) -> str:
    prompt = await mcp_server.mcp.get_prompt(nombre, argumentos)
    return prompt.messages[0].content.text


@pytest.fixture()
def nota_secreta(client):
    original = client.get("/api/modules/notas/state").json()["texto"]
    client.post("/api/modules/notas/action",
                json={"action": "guardar", "texto": SECRETO})
    try:
        yield SECRETO
    finally:
        client.post("/api/modules/notas/action",
                    json={"action": "guardar", "texto": original})


def test_los_cinco_prompts_existen(client):
    nombres = {p.name for p in asyncio.run(mcp_server.mcp.list_prompts())}
    assert {"dm_system", "session_recap", "npc_voice",
            "scene_brief", "safety_tools"} <= nombres


def test_dm_system_respeta_audiencia(client, nota_secreta):
    dm = asyncio.run(_texto_prompt(
        "dm_system", {"audience": "dm", "budget_tokens": 6000}))
    assert "Asistente-DM" in dm
    assert SECRETO in dm  # el DM sí ve sus notas en el context pack

    jugadores = asyncio.run(_texto_prompt(
        "dm_system", {"audience": "players", "budget_tokens": 6000}))
    assert SECRETO not in jugadores

    publico = asyncio.run(_texto_prompt(
        "dm_system", {"audience": "public", "budget_tokens": 1000}))
    assert SECRETO not in publico
    assert '"limit": 1000' in publico or '"limit":1000' in publico


def test_session_recap_cita_tiradas_y_eventos(client):
    tirada = client.post("/api/modules/dado/action", json={
        "action": "tirar", "expr": "1d20", "razon": "recap prompt T3",
    }).json()["tirada"]
    texto = asyncio.run(_texto_prompt("session_recap", {"audience": "dm"}))
    assert f"[dice_log:{tirada['id']}]" in texto
    assert "[event:" in texto
    assert "recap" in texto.lower()


def test_npc_voice(client):
    npc = mcp_server.list_npcs()["items"][0]
    ficha = mcp_server.get_npc(npc["id"], audience="dm")
    texto = asyncio.run(_texto_prompt("npc_voice", {
        "npc_id": npc["id"], "situacion": "El grupo pide ayuda con la cripta."}))
    assert npc["nombre"] in texto
    assert ficha.get("voz", "") in texto if ficha.get("voz") else True
    assert "cripta" in texto.lower()
    if ficha.get("notas"):
        assert ficha["notas"] in texto  # dm: contexto privado incluido
        jugadores = asyncio.run(_texto_prompt("npc_voice", {
            "npc_id": npc["id"], "audience": "players"}))
        assert ficha["notas"] not in jugadores

    with pytest.raises(Exception) as excinfo:
        asyncio.run(_texto_prompt("npc_voice", {"npc_id": 999999}))
    assert "not_found" in str(excinfo.value)


def test_scene_brief_secretos_por_audiencia(client, nota_secreta):
    dm = asyncio.run(_texto_prompt(
        "scene_brief", {"audience": "dm"}))
    assert SECRETO in dm
    assert "OBJETIVO" in dm

    jugadores = asyncio.run(_texto_prompt(
        "scene_brief", {"audience": "players"}))
    assert SECRETO not in jugadores
    assert "ninguno" in jugadores.lower()

    activa = mcp_server.get_active_scene()
    if activa:
        otra = next(
            (s for s in mcp_server.list_scenes()["items"] if not s["activo"]),
            None)
        if otra:
            texto = asyncio.run(_texto_prompt("scene_brief", {
                "scene_id": otra["id"], "audience": "players"}))
            assert otra["nombre"] in texto

    with pytest.raises(Exception) as excinfo:
        asyncio.run(_texto_prompt("scene_brief", {"scene_id": 999999}))
    assert "not_found" in str(excinfo.value)


def test_safety_tools_genericas_y_editables(client):
    generico = asyncio.run(_texto_prompt("safety_tools", {}))
    assert "LÍNEAS" in generico and "VELOS" in generico

    personalizado = asyncio.run(_texto_prompt("safety_tools", {
        "lineas": "- Nada de payasos en mi mesa.",
        "velos": "- Fundido a negro ante contenido médico.",
    }))
    assert "payasos" in personalizado
    assert "Fundido a negro" in personalizado
