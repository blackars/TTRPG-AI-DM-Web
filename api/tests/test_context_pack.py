"""Pruebas del context pack por capas (api/context_pack.py).

Reutiliza la misma DB temporal y el mismo `client` que test_api.py: si los
tests se ejecutan en el mismo proceso (pytest -q), comparten app sembrada.
"""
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

SECCIONES = ("table", "cast", "scene", "recent", "npcs", "notes", "library", "minibase")


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


def _pack(client, **params):
    r = client.get("/api/context/pack", params=params or None)
    assert r.status_code == 200, r.text
    return r


def _estimacion(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False)) // 4


def test_claves_de_secciones_y_citas(client):
    pack = _pack(client, audience="dm").json()

    for clave in ("meta", "budget", *SECCIONES, "citations"):
        assert clave in pack, f"falta {clave}"

    meta = pack["meta"]
    for clave in ("version", "generated_at", "audience", "budget", "etag"):
        assert clave in meta
    assert meta["audience"] == "dm"
    assert len(meta["etag"]) == 64

    for nombre in SECCIONES:
        seccion = pack[nombre]
        assert "items" in seccion, nombre
        assert "tokens" in seccion and isinstance(seccion["tokens"], int), nombre
        assert "citations" in seccion and isinstance(seccion["citations"], list), nombre
        for cita in seccion["citations"]:
            assert {"ref", "source", "kind"} <= set(cita), (nombre, cita)

    assert pack["citations"], "debe agregar citas de las secciones"
    for cita in pack["citations"]:
        assert {"ref", "source", "kind"} <= set(cita)

    # cast: hp/hp_max, kind, emoji e inventario resumido por personaje.
    assert pack["cast"]["items"]
    for p in pack["cast"]["items"]:
        for clave in ("hp", "hp_max", "kind", "emoji", "inventario_resumen"):
            assert clave in p, clave

    # scene: tokens resumidos, no el JSON gigante de la escena.
    escena = pack["scene"]["items"]
    assert escena["nombre"]
    assert isinstance(escena["tokens_resumidos"], list)
    assert escena["tokens_total"] >= len(escena["tokens_resumidos"])

    # table: reglas, escena activa, fase y rejilla; sonidos visibles.
    tabla = pack["table"]["items"]
    assert tabla["escena_activa_nombre"]
    assert "fase" in tabla and "grid" in tabla
    assert tabla["sonidos_disponibles"]

    # npcs (dm): nombre, voz, tono y notas.
    assert pack["npcs"]["items"]
    for npc in pack["npcs"]["items"]:
        for clave in ("nombre", "voz", "tono", "notas"):
            assert clave in npc, clave


def test_presupuesto_respetado(client):
    for presupuesto in (6000, 1000, 500):
        pack = _pack(client, audience="dm", budget_tokens=presupuesto).json()
        budget = pack["budget"]
        assert budget["limit"] == presupuesto
        assert budget["used"] <= budget["limit"], (presupuesto, budget)
        # La estimación del paquete completo también cabe en el presupuesto.
        assert _estimacion(pack) <= presupuesto, presupuesto
        assert set(budget["sections"]) == set(SECCIONES)

    # Con un presupuesto justo, las capas de baja prioridad se recortan
    # antes que las de alta prioridad.
    justo = _pack(client, audience="dm", budget_tokens=500).json()
    assert justo["budget"]["truncated"] is True
    assert justo["table"]["items"]["escena_activa_nombre"]  # table manda
    assert justo["table"]["citations"]
    # Con presupuesto holgado el elenco entra completo.
    holgado = _pack(client, audience="dm", budget_tokens=6000).json()
    assert holgado["cast"]["items"] and holgado["cast"]["citations"]


def test_presupuesto_cero_usa_defecto(client):
    pack = _pack(client, audience="dm", budget_tokens=0).json()
    assert pack["budget"]["limit"] == 6000
    assert pack["budget"]["used"] <= 6000


def test_audiencia_players_no_incluye_notas(client):
    secreto = "SECRETO-DM-context-pack-12345"
    original = client.get("/api/modules/notas/state").json()["texto"]
    try:
        client.post("/api/modules/notas/action",
                    json={"action": "guardar", "texto": secreto})

        dm = _pack(client, audience="dm").json()
        assert secreto in json.dumps(dm, ensure_ascii=False)
        assert dm["notes"]["items"]["texto"] == secreto

        players = _pack(client, audience="players").json()
        assert secreto not in json.dumps(players, ensure_ascii=False)
        assert players["notes"]["items"] in ({}, [], None)
        for npc in players["npcs"]["items"]:
            assert "notas" not in npc
            assert npc["nombre"] and "voz" in npc and "tono" in npc

        # players conserva lo visible de la mesa: hp, escena, tiradas, sonidos.
        assert players["cast"]["items"][0]["hp_max"] >= 1
        assert players["scene"]["items"]["nombre"]
        assert players["table"]["items"]["sonidos_disponibles"]

        publico = _pack(client, audience="public").json()
        assert secreto not in json.dumps(publico, ensure_ascii=False)
        assert publico["notes"]["items"] in ({}, [], None)
    finally:
        client.post("/api/modules/notas/action",
                    json={"action": "guardar", "texto": original})


def test_etag_estable_y_304(client):
    r1 = _pack(client, audience="dm")
    etag_header = r1.headers["etag"].strip('"')
    assert r1.json()["meta"]["etag"] == etag_header

    r2 = _pack(client, audience="dm")
    assert r2.json()["meta"]["etag"] == etag_header

    r3 = client.get("/api/context/pack",
                    params={"audience": "dm"},
                    headers={"If-None-Match": f'"{etag_header}"'})
    assert r3.status_code == 304
    assert not r3.content


def test_since_filtra_recientes(client):
    tirada = client.post("/api/modules/dado/action", json={
        "action": "tirar", "expr": "1d20", "razon": "prueba since context pack",
    }).json()["tirada"]

    despues = _pack(client, audience="dm", since=tirada["id"]).json()
    ids_tiradas = [t["id"] for t in despues["recent"]["items"]["tiradas"]]
    assert tirada["id"] not in ids_tiradas
    assert all(i > tirada["id"] for i in ids_tiradas)
    ids_eventos = [e["id"] for e in despues["recent"]["items"]["eventos"]]
    assert all(i > tirada["id"] for i in ids_eventos)

    antes = _pack(client, audience="dm", since=tirada["id"] - 1).json()
    assert tirada["id"] in [t["id"] for t in antes["recent"]["items"]["tiradas"]]

    # since en la cola de eventos: ningún evento con id <= since.
    latest = client.get("/api/events/latest").json()["latest"]
    cola = _pack(client, audience="dm", since=latest).json()
    assert all(e["id"] > latest for e in cola["recent"]["items"]["eventos"])


def test_scene_id_solicita_escena_no_activa(client):
    estado = client.get("/api/modules/escenarios/state").json()
    otra = next(e for e in estado["escenas"] if not e["activo"])
    pack = _pack(client, audience="dm", scene_id=otra["id"]).json()
    assert pack["scene"]["items"]["id"] == otra["id"]
    assert pack["scene"]["items"]["nombre"] == otra["nombre"]
    # table sigue apuntando a la escena activa.
    activa = client.get("/api/assistant/context").json()["escena_activa"]
    assert pack["table"]["items"]["escena_activa_id"] == activa["id"]


def test_helper_para_tools():
    from context_pack import get_context_pack_for_tool

    pack = get_context_pack_for_tool(audience="players", budget_tokens=6000)
    assert pack["meta"]["audience"] == "players"
    assert pack["budget"]["used"] <= pack["budget"]["limit"]
    assert pack["notes"]["items"] in ({}, [], None)


def test_contexto_original_sigue_intacto(client):
    ctx = client.get("/api/assistant/context").json()
    for clave in ("fecha", "mix_reglas", "ultimas_tiradas", "escena_activa",
                  "escenas", "personajes", "npcs", "sonidos_disponibles",
                  "badges_de_modulos", "pantallas", "notas_dm", "minibase",
                  "biblioteca", "table_state"):
        assert clave in ctx, clave
