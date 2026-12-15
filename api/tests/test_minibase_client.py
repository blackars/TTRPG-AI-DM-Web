"""Pruebas del cliente MiniBase y del puente MCP (T6), con requests simulado."""
from __future__ import annotations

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
import requests
from fastapi.testclient import TestClient
from sqlmodel import Session, select

import main
import mcp_server
from db import engine
from models import InventoryItem, MiniLink, Scene

MiniBaseClient = mcp_server.minibase_client.MiniBaseClient
URL = "http://minibase.test:8000"
TOKEN = "token-secreto-de-prueba-t6"


class Resp:
    def __init__(self, status, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        return self._payload


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


@pytest.fixture(autouse=True)
def _aislar_singleton():
    mcp_server.minibase_client.reset_minibase_client()
    yield
    mcp_server.minibase_client.reset_minibase_client()


def _configurar(monkeypatch):
    monkeypatch.setenv("MINIBASE_URL", URL)
    monkeypatch.setenv("MINIBASE_TOKEN", TOKEN)
    monkeypatch.delenv("MINIBASE_TRANSPORT", raising=False)


def _ficha(mini_id: str) -> dict:
    return {
        "id": mini_id, "name": "Trasgo Verde", "type": "mini",
        "slug": "trasgo-verde", "story": "Un trasgo muy verde.",
        "code_or_reference": "TRG-01", "tags": ["bosque"],
        "size_category": "small", "aliases": ["Verde"], "grid_cells": 1,
        "cover_url": "http://img/1.jpg",
        "universe": {"id": "u1", "name": "Reinos"},
        "factions": [{"id": "f1", "name": "Pieles Verdes"}],
    }


# --------------------------------------------------------------------- cliente
def test_sin_configurar_no_lanza(monkeypatch):
    monkeypatch.delenv("MINIBASE_URL", raising=False)
    def prohibido(*a, **k):
        raise AssertionError("sin configurar no debe tocar la red")

    monkeypatch.setattr(requests, "get", prohibido)
    monkeypatch.setattr(requests, "post", prohibido)
    cliente = MiniBaseClient()
    assert cliente.configured is False
    for resultado in (
        cliente.health(),
        cliente.search("trasgo"),
        cliente.get("m1"),
        cliente.dataset("m1"),
        cliente.publish_table_state({"phase": "narrativa"}),
    ):
        assert resultado["ok"] is False
        assert resultado["configured"] is False

    # Y la tool MCP degrada igual.
    salida = mcp_server.search_minis("trasgo")
    assert salida["ok"] is False and salida["configured"] is False
    assert salida["items"] == []


def test_busqueda_ok_normaliza(monkeypatch):
    _configurar(monkeypatch)
    capturado = {}

    def fake_get(url, params=None, headers=None, timeout=None):
        capturado.update(url=url, params=params, headers=headers)
        return Resp(200, {"items": [_ficha("m1")], "total": 1})

    monkeypatch.setattr(requests, "get", fake_get)
    resultado = MiniBaseClient().search("trasgo")
    assert resultado["ok"] is True and resultado["total"] == 1
    item = resultado["items"][0]
    assert item == {
        "id": "m1", "nombre": "Trasgo Verde", "tipo": "mini",
        "codigo": "TRG-01", "imagen": "http://img/1.jpg",
        "lore": "Un trasgo muy verde.",
    }
    assert capturado["url"] == f"{URL}/api/minis"
    assert capturado["params"]["q"] == "trasgo"
    assert capturado["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in resultado["items"][0]["imagen"]


def test_timeout_y_http_errors_controlados(monkeypatch):
    _configurar(monkeypatch)
    llamadas = {"n": 0}

    def siempre_timeout(url, params=None, headers=None, timeout=None, **kw):
        llamadas["n"] += 1
        raise requests.Timeout("simulado")

    monkeypatch.setattr(requests, "get", siempre_timeout)
    resultado = MiniBaseClient().search("x")
    assert resultado["ok"] is False
    assert "no responde" in resultado["error"]
    assert llamadas["n"] == 2  # un reintento ligero en GET

    for status, fragmento in ((401, "token"), (500, "500")):
        monkeypatch.setattr(
            requests, "get",
            lambda url, params=None, headers=None, timeout=None, s=status: Resp(s, {}, text="err"))
        fallo = MiniBaseClient().search("x")
        assert fallo["ok"] is False and fallo["status"] == status
        assert fragmento in fallo["error"]
        assert TOKEN not in str(fallo)


def test_circuit_breaker_y_cache(monkeypatch):
    _configurar(monkeypatch)
    llamadas = {"n": 0}

    def timeout(url, params=None, headers=None, timeout=None, **kw):
        llamadas["n"] += 1
        raise requests.Timeout("simulado")

    monkeypatch.setattr(requests, "get", timeout)
    cliente = MiniBaseClient()
    for _ in range(3):
        assert cliente.search("x")["ok"] is False
    n_tras_3 = llamadas["n"]
    cuarta = cliente.search("x")
    assert cuarta["ok"] is False
    assert "circuit breaker" in cuarta["error"] or "pausa" in cuarta["error"]
    assert llamadas["n"] == n_tras_3  # la cuarta no tocó la red

    # Cache de búsqueda OK: la segunda llamada idéntica no repite red.
    def ok_get(url, params=None, headers=None, timeout=None, **kw):
        llamadas["n"] += 1
        return Resp(200, {"items": [_ficha("m1")], "total": 1})

    monkeypatch.setattr(requests, "get", ok_get)
    cliente2 = MiniBaseClient()
    antes = llamadas["n"]
    assert cliente2.search("trasgo")["ok"] is True
    assert cliente2.search("trasgo")["ok"] is True
    assert llamadas["n"] == antes + 1
    assert cliente2.search("otro")["ok"] is True
    assert llamadas["n"] == antes + 2


def test_dataset_sin_embedding(monkeypatch):
    _configurar(monkeypatch)

    def fake_get(url, params=None, headers=None, timeout=None):
        return Resp(200, {
            "mini_id": "m1", "ficha": _ficha("m1"),
            "universe": {"id": "u1", "name": "Reinos"},
            "factions": [{"id": "f1", "name": "Pieles Verdes"}],
            "ia": {"size_category": "small", "paint_status": "terminada"},
            "views": [{"view_type": "frontal",
                       "secure_url": "http://img/1.jpg",
                       "width": 10, "height": 12, "phash": "abc"}],
            "embedding": [0.1, 0.2, 0.3], "mode": "supabase",
        })

    monkeypatch.setattr(requests, "get", fake_get)
    resultado = MiniBaseClient().dataset("m1")
    assert resultado["ok"] is True
    dataset = resultado["dataset"]
    assert dataset["embedding_presente"] is True
    assert "embedding" not in dataset
    assert "0.1" not in json.dumps(dataset)
    assert dataset["imagenes"][0]["url"] == "http://img/1.jpg"
    assert dataset["ia"]["size_category"] == "small"
    assert dataset["ficha"]["nombre"] == "Trasgo Verde"


def test_transporte_mcp_no_disponible(monkeypatch):
    _configurar(monkeypatch)
    cliente = MiniBaseClient(transport="mcp")
    salud = cliente.health()
    assert salud["ok"] is False and "MCP" in salud["error"]
    assert cliente.search("x")["configured"] is True


# ------------------------------------------------------------------- tools MCP
def test_get_mini_y_404(client, monkeypatch):
    _configurar(monkeypatch)

    def fake_get(url, params=None, headers=None, timeout=None):
        if url.endswith("/api/minis/falta/dataset"):
            return Resp(404, {}, text="no existe")
        return Resp(200, {
            "mini_id": "m1", "ficha": _ficha("m1"),
            "universe": {"id": "u1", "name": "Reinos"}, "factions": [],
            "ia": {}, "views": [], "embedding": None, "mode": "demo-local"})

    monkeypatch.setattr(requests, "get", fake_get)
    datos = mcp_server.get_mini("m1")
    assert datos["ok"] is True
    assert datos["mini"]["nombre"] == "Trasgo Verde"
    assert "verde" in datos["lore"]
    assert datos["ia"]["size_category"] == "small"

    with pytest.raises(Exception) as excinfo:
        mcp_server.get_mini("falta")
    assert "not_found" in str(excinfo.value)


def test_link_mini_token_e_item(client, monkeypatch):
    _configurar(monkeypatch)

    def fake_get(url, params=None, headers=None, timeout=None):
        mini_id = url.rstrip("/").rsplit("/", 1)[-1]
        return Resp(200, _ficha(mini_id))

    monkeypatch.setattr(requests, "get", fake_get)
    sufijo = uuid.uuid4().hex[:8]
    mini_token = f"mini-token-{sufijo}"
    resultado = mcp_server.link_mini(mini_token, destino="token")
    assert resultado["enlace"].startswith("token:")
    assert resultado["nombre"] == "Trasgo Verde"
    with Session(engine) as session:
        enlace = session.exec(select(MiniLink).where(
            MiniLink.external_key == f"minibase:{mini_token}")).first()
        assert enlace is not None and enlace.kind == "token"
    eventos = mcp_server.get_events(limit=50, modulo="minibase", tipo="importada")["items"]
    assert any(e["payload"].get("external_key") == f"minibase:{mini_token}"
               for e in eventos)

    # Duplicado: conflict, sin crear otro enlace.
    with pytest.raises(Exception) as excinfo:
        mcp_server.link_mini(mini_token, destino="token")
    assert "conflict" in str(excinfo.value)

    mini_item = f"mini-item-{sufijo}"
    personaje = mcp_server.list_characters()["items"][0]
    por_item = mcp_server.link_mini(
        mini_item, destino="item", character_id=personaje["id"])
    assert por_item["enlace"].startswith("item:")
    with Session(engine) as session:
        item = session.exec(select(InventoryItem).where(
            InventoryItem.external_key == f"minibase:{mini_item}")).first()
        assert item is not None and item.nombre == "Trasgo Verde"


def test_publish_table_state_payload_y_degradacion(client, monkeypatch):
    _configurar(monkeypatch)
    capturado = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        capturado.update(url=url, json=json, headers=headers)
        return Resp(200, {"version": 3}, text="ok")

    monkeypatch.setattr(requests, "post", fake_post)
    activa = mcp_server.get_active_scene()
    salida = mcp_server.publish_table_state()
    assert salida["ok"] is True and salida["status"] == 200
    assert capturado["url"] == f"{URL}/api/table/state"
    enviado = capturado["json"]
    assert enviado["phase"] == "narrativa"
    assert enviado["escena"] == activa["nombre"]
    assert all(set(t) == {"nombre", "x", "y", "emoji"}
               for t in enviado["tokens"])
    evento = mcp_server.get_events(
        limit=5, modulo="minibase", tipo="estado_publicado")["items"]
    assert evento and evento[0]["payload"]["escena"] == activa["nombre"]

    # MiniBase caído: ok:false controlado, sin excepción.
    def caido(url, json=None, headers=None, timeout=None):
        raise requests.ConnectionError("sin ruta")

    monkeypatch.setattr(requests, "post", caido)
    roto = mcp_server.publish_table_state()
    assert roto["ok"] is False and roto["configured"] is True
    assert "no responde" in roto["error"]


def test_publish_sin_escena_activa_no_envia(client, monkeypatch):
    _configurar(monkeypatch)
    activa_antes = mcp_server.get_active_scene()
    llamadas = {"n": 0}

    def prohibido(url, json=None, headers=None, timeout=None):
        llamadas["n"] += 1
        return Resp(200, {})

    monkeypatch.setattr(requests, "post", prohibido)
    with Session(engine) as session:
        for escena in session.exec(select(Scene)).all():
            if escena.activo:
                escena.activo = False
                session.add(escena)
        session.commit()
    try:
        salida = mcp_server.publish_table_state()
        assert salida["ok"] is False
        assert "escena activa" in salida["error"]
        assert llamadas["n"] == 0
    finally:
        if activa_antes:
            with Session(engine) as session:
                escena = session.get(Scene, activa_antes["id"])
                escena.activo = True
                session.add(escena)
                session.commit()


def test_status_sin_configurar(client, monkeypatch):
    monkeypatch.delenv("MINIBASE_URL", raising=False)
    estado = mcp_server.get_minibase_status()
    assert estado["configured"] is False
    assert estado["ultima_comprobacion"] is None
    assert isinstance(estado["enlaces"], list)
