"""Pruebas de las tools de escritura MCP (T5) y del registro único."""
from __future__ import annotations

import asyncio
import json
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
from sqlmodel import Session, select
from sqlalchemy import func

import actions
import main
import mcp_server
from db import engine
from models import DiceLog
from modules.assistant import ACCIONES_PERMITIDAS


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


def _clave() -> str:
    return f"t5-{uuid.uuid4().hex}"


def _cuenta_tiradas() -> int:
    with Session(engine) as session:
        return int(session.exec(select(func.count()).select_from(DiceLog)).one())


def _ultimo_evento(modulo: str, tipo: str) -> dict:
    eventos = mcp_server.get_events(limit=50, modulo=modulo, tipo=tipo)["items"]
    assert eventos, f"sin eventos {modulo}/{tipo}"
    return eventos[0]


def _error(fn, codigo: str):
    with pytest.raises(Exception) as excinfo:
        fn()
    assert codigo in str(excinfo.value), str(excinfo.value)
    return excinfo.value


def test_registro_unico_y_asistente(client):
    estado = client.get("/api/modules/asistente/state").json()
    esperado = {"tirar_dado", "activar_escena", "play_sound", "anadir_item",
                "cambiar_hp", "crear_nota", "redactar_npc"}
    assert set(estado["acciones_permitidas"]) == esperado
    assert set(ACCIONES_PERMITIDAS) == esperado
    # La whitelist se deriva del registro: mismas descripciones y campos.
    assert ACCIONES_PERMITIDAS == actions.acciones_asistente()
    assert ACCIONES_PERMITIDAS["tirar_dado"]["campos"] == {
        "expr": str, "razon": str, "personaje": str}
    # El hueco de T5 quedó implementado en T6 como tool MCP `link_mini`.
    assert actions.REGISTRO["link_minibase_mini"].mcp_tool == "link_mini"
    nombres_tools = {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
    assert "link_mini" in nombres_tools
    with Session(engine) as session:
        with pytest.raises(actions.AccionError) as excinfo:
            actions.ejecutar("link_minibase_mini", session)
        assert excinfo.value.code == "invalid_input"


def test_roll_dice_valido_e_invalido_y_evento(client):
    resultado = mcp_server.roll_dice(
        "2d6+3", reason="forzar la puerta (test T5)", character="Kaelen")
    tirada = resultado["tirada"]
    assert tirada["expr"] == "2d6+3"
    assert tirada["total"] == sum(tirada["tiradas"]) + 3
    assert resultado["historial"][0]["id"] == tirada["id"]
    assert resultado["request_id"]

    evento = _ultimo_evento("dado", "tirada")
    assert evento["payload"]["id"] == tirada["id"]

    antes = _cuenta_tiradas()
    for expr in ("d7", "", "hola", "2d6+9999999999999999999999"):
        _error(lambda e=expr: mcp_server.roll_dice(e), "invalid_input")
    assert _cuenta_tiradas() == antes


@pytest.fixture()
def escena_no_activa(client):
    inactiva = next(
        s for s in mcp_server.list_scenes()["items"] if not s["activo"])
    return inactiva


def test_tokens_add_move_remove_con_confirm(client, escena_no_activa):
    sid = escena_no_activa["id"]
    creado = mcp_server.add_token(
        "Token T5", scene_id=sid, emoji="🔺", x=3, y=4)
    token = creado["token"]
    assert token["nombre"] == "Token T5" and token["x"] == 3 and token["y"] == 4
    assert creado["request_id"]
    evento = _ultimo_evento("escenario", "token_agregado")
    assert evento["payload"]["scene_id"] == sid

    # Rangos: fuera de 0..200 es invalid_input; sin nombre también.
    _error(lambda: mcp_server.add_token("X", scene_id=sid, x=201), "invalid_input")
    _error(lambda: mcp_server.add_token("X", scene_id=sid, y=-1), "invalid_input")
    _error(lambda: mcp_server.add_token("", scene_id=sid), "invalid_input")
    _error(lambda: mcp_server.add_token(
        "X", scene_id=sid, character_id=999999), "not_found")

    movido = mcp_server.move_token(token["id"], 9, 2, scene_id=sid)
    assert movido["token"]["x"] == 9 and movido["token"]["y"] == 2
    _error(lambda: mcp_server.move_token("no-existe", 1, 1, scene_id=sid),
           "not_found")

    # Sin confirm: dry_run y el token sigue en la escena.
    seco = mcp_server.remove_token(token["id"], scene_id=sid)
    assert seco["dry_run"] is True and seco["confirm_required"] is True
    assert seco["token"]["id"] == token["id"]
    ids = [t["id"] for t in mcp_server.get_scene(sid)["tokens"]]
    assert token["id"] in ids

    borrado = mcp_server.remove_token(token["id"], scene_id=sid, confirm=True)
    assert borrado["borrado"] is True
    ids = [t["id"] for t in mcp_server.get_scene(sid)["tokens"]]
    assert token["id"] not in ids
    _error(lambda: mcp_server.remove_token(
        token["id"], scene_id=sid, confirm=True), "not_found")


def test_set_light(client, escena_no_activa):
    sid = escena_no_activa["id"]
    resultado = mcp_server.set_light(
        color="#ff5500", opacity=0.5, scene_id=sid)
    assert resultado["light"] == {"color": "#ff5500", "opacity": 0.5}
    assert _ultimo_evento("escenario", "luz")["payload"]["scene_id"] == sid
    _error(lambda: mcp_server.set_light(color="rojo", scene_id=sid),
           "invalid_input")
    _error(lambda: mcp_server.set_light(opacity=2, scene_id=sid),
           "invalid_input")
    _error(lambda: mcp_server.set_light(scene_id=sid), "invalid_input")


def test_activar_escena(client):
    escenas = mcp_server.list_scenes()["items"]
    activa = next(s for s in escenas if s["activo"])
    otra = next(s for s in escenas if not s["activo"])
    try:
        resultado = mcp_server.activate_scene(otra["id"])
        assert resultado["escena_activa"]["id"] == otra["id"]
        assert mcp_server.get_active_scene()["id"] == otra["id"]
        assert _ultimo_evento("escenario", "activada")["payload"]["id"] == otra["id"]
        _error(lambda: mcp_server.activate_scene(999999), "not_found")
    finally:
        mcp_server.activate_scene(activa["id"])


def test_set_hp_clamp_y_evento(client):
    personaje = mcp_server.list_characters()["items"][0]
    original = mcp_server.get_character(personaje["id"])["hp"]
    try:
        alto = mcp_server.set_hp(personaje["id"], 99999)
        assert alto["personaje"]["hp"] == personaje["hp_max"]
        bajo = mcp_server.set_hp(personaje["id"], -5)
        assert bajo["personaje"]["hp"] == 0
        evento = _ultimo_evento("personajes", "editado")
        assert evento["payload"]["id"] == personaje["id"]
        _error(lambda: mcp_server.set_hp(999999, 3), "not_found")
    finally:
        mcp_server.set_hp(personaje["id"], original)


def test_play_sound_actualiza_playlist(client):
    sonido = mcp_server.list_sounds()["grupos"][0]["sonidos"][0]
    volumen0, loop0 = sonido["volumen"], sonido["loop"]
    activa = mcp_server.get_active_scene()
    try:
        resultado = mcp_server.play_sound(
            sonido["id"], volume=0.25, loop=False)
        assert resultado["sound"]["volumen"] == 0.25
        assert resultado["sound"]["loop"] is False
        assert sonido["id"] in resultado["playlist"]
        assert resultado["escena_activa"]["id"] == activa["id"]
        assert "no la promete" in resultado["aviso"] \
            or "depende del frontend" in resultado["aviso"]
        _error(lambda: mcp_server.play_sound(sonido["id"], volume=2),
               "invalid_input")
        _error(lambda: mcp_server.play_sound(999999), "not_found")
    finally:
        mcp_server.play_sound(sonido["id"], volume=volumen0, loop=loop0)


def test_add_dm_note_anade(client):
    original = client.get("/api/modules/notas/state").json()["texto"]
    marca = f"Nota MCP T5 {uuid.uuid4().hex[:8]}"
    try:
        resultado = mcp_server.add_dm_note(marca)
        assert marca in resultado["texto"]
        if original:
            assert original.strip() in resultado["texto"]
        assert resultado["request_id"]
        evento = _ultimo_evento("notas", "guardadas")
        assert evento["payload"]["longitud"] == len(resultado["texto"])
        _error(lambda: mcp_server.add_dm_note("   "), "invalid_input")
        _error(lambda: mcp_server.add_dm_note("x" * 2001), "invalid_input")
    finally:
        client.post("/api/modules/notas/action",
                    json={"action": "guardar", "texto": original})


def test_generate_npc_text(client):
    npc = mcp_server.list_npcs()["items"][0]
    resultado = mcp_server.generate_npc_text(
        npc["id"], situation="El grupo pide ayuda con la cripta.")
    assert resultado["texto"]
    assert resultado["npc"]["id"] == npc["id"]
    assert resultado["request_id"]
    evento = _ultimo_evento("npcs", "texto_generado")
    assert evento["payload"]["npc_id"] == npc["id"]
    _error(lambda: mcp_server.generate_npc_text(999999), "not_found")


def test_idempotencia_no_duplica(client, escena_no_activa):
    clave = _clave()
    antes = _cuenta_tiradas()
    r1 = mcp_server.roll_dice("1d20", reason="idem T5", idempotency_key=clave)
    r2 = mcp_server.roll_dice("1d20", reason="idem T5", idempotency_key=clave)
    assert r1 == r2
    assert r1["tirada"]["id"] == r2["tirada"]["id"]
    assert _cuenta_tiradas() == antes + 1

    clave_token = _clave()
    sid = escena_no_activa["id"]
    nombres_antes = [t["nombre"] for t in mcp_server.get_scene(sid)["tokens"]]
    t1 = mcp_server.add_token("Token idem", scene_id=sid, x=1, y=1,
                              idempotency_key=clave_token)
    t2 = mcp_server.add_token("Token idem", scene_id=sid, x=1, y=1,
                              idempotency_key=clave_token)
    assert t1 == t2
    nombres = [t["nombre"] for t in mcp_server.get_scene(sid)["tokens"]]
    assert nombres.count("Token idem") == nombres_antes.count("Token idem") + 1
    # Limpieza del token creado (con confirmación, como debe ser).
    mcp_server.remove_token(t1["token"]["id"], scene_id=sid, confirm=True)


def test_writes_exigen_scope_write(client, monkeypatch):
    monkeypatch.setenv("TTRPG_MCP_SCOPES", "read")
    antes = _cuenta_tiradas()
    _error(lambda: mcp_server.roll_dice("1d6"), "forbidden")
    assert _cuenta_tiradas() == antes
    # Las de lectura no se bloquean por falta de write.
    assert mcp_server.list_characters()["items"]


def test_anotaciones_de_escritura(client):
    herramientas = {
        t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
    for nombre in ("roll_dice", "activate_scene", "add_token", "move_token",
                   "set_light", "play_sound", "set_hp", "add_dm_note",
                   "generate_npc_text"):
        ann = herramientas[nombre].annotations
        assert ann is not None and ann.readOnlyHint is False, nombre
        assert ann.destructiveHint is False, nombre
    assert herramientas["remove_token"].annotations.destructiveHint is True
    # Y el registro marca la misma destructividad.
    assert actions.REGISTRO["remove_token"].destructive is True
    assert actions.REGISTRO["roll_dice"].scope == "write"
