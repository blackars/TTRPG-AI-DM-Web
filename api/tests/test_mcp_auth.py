"""Pruebas de auth/scopes MCP (T4): Bearer en HTTP (fail closed) y scopes.

El cliente HTTP es un único `TestClient` a nivel de módulo sobre
`build_http_app()`: el session manager streamable de FastMCP solo puede
arrancar una vez por proceso, así que la app se construye una sola vez
(con el token fijado en el entorno antes de construirla).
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

import main  # noqa: F401  (fija el engine en la DB de tests)
import mcp_server

TOKEN = "token-de-prueba-t4-0123456789"
BASE = {"Content-Type": "application/json",
        "Accept": "application/json, text/event-stream"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                   "clientInfo": {"name": "test-auth", "version": "0"}}}
LLAMADA_LISTA = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "list_characters", "arguments": {}}}


@pytest.fixture(scope="module")
def client():
    # Siembra la DB de tests vía el lifespan de la API (stdio/directo).
    with TestClient(main.app) as c:
        yield c


@pytest.fixture(scope="module")
def http_client():
    anterior = os.environ.get("TTRPG_MCP_TOKEN")
    os.environ["TTRPG_MCP_TOKEN"] = TOKEN
    os.environ.pop("TTRPG_MCP_SCOPES", None)
    try:
        app = mcp_server.build_http_app()
        with TestClient(app, base_url="http://127.0.0.1:8101") as c:
            yield c
    finally:
        if anterior is None:
            os.environ.pop("TTRPG_MCP_TOKEN", None)
        else:
            os.environ["TTRPG_MCP_TOKEN"] = anterior
        os.environ.pop("TTRPG_MCP_SCOPES", None)


def _con_token(**extra):
    return {**BASE, "Authorization": f"Bearer {TOKEN}", **extra}


def test_http_sin_token_en_env_no_arranca(monkeypatch):
    """Fail closed: sin TTRPG_MCP_TOKEN ni build_http_app ni main arrancan.

    Debe ejecutarse antes de construir la app HTTP del módulo (el fixture
    es perezoso y este test no lo pide): la app cacheada no existe aún.
    """
    monkeypatch.delenv("TTRPG_MCP_TOKEN", raising=False)
    if mcp_server._impl._app_http_cache is None:
        with pytest.raises(ValueError):
            mcp_server.build_http_app()
    with pytest.raises(SystemExit) as excinfo:
        mcp_server.main(["--http", "--host", "127.0.0.1", "--port", "8101"])
    assert excinfo.value.code == 2


def test_sin_token_401(http_client):
    r = http_client.post("/mcp", json=INIT, headers=BASE)
    assert r.status_code == 401
    assert "Bearer" in r.headers.get("www-authenticate", "")


def test_token_invalido_401(http_client):
    r = http_client.post("/mcp", json=INIT,
                         headers={**BASE, "Authorization": "Bearer incorrecto"})
    assert r.status_code == 401
    assert "Bearer" in r.headers.get("www-authenticate", "")
    r = http_client.post("/mcp", json=INIT,
                         headers={**BASE, "Authorization": "Token abc"})
    assert r.status_code == 401
    assert TOKEN not in r.text


def test_token_valido_200_y_call(http_client):
    r = http_client.post("/mcp", json=INIT, headers=_con_token())
    assert r.status_code == 200, r.text
    sid = r.headers.get("mcp-session-id")
    assert sid
    h = _con_token(**{"mcp-session-id": sid})
    http_client.post("/mcp", json={"jsonrpc": "2.0",
                                   "method": "notifications/initialized"},
                     headers=h)
    r = http_client.post("/mcp", json=LLAMADA_LISTA, headers=h)
    assert r.status_code == 200
    assert "items" in r.text


def test_scope_insuficiente_403(http_client, monkeypatch):
    r = http_client.post("/mcp", json=INIT, headers=_con_token())
    sid = r.headers.get("mcp-session-id")
    h = _con_token(**{"mcp-session-id": sid})
    http_client.post("/mcp", json={"jsonrpc": "2.0",
                                   "method": "notifications/initialized"},
                     headers=h)
    monkeypatch.setenv("TTRPG_MCP_SCOPES", "")
    r = http_client.post("/mcp", json=LLAMADA_LISTA, headers=h)
    assert r.status_code == 403
    cuerpo = r.json()
    assert cuerpo["error"]["code"] == "forbidden"
    assert cuerpo["error"]["details"]["http_status"] == 403

    monkeypatch.setenv("TTRPG_MCP_SCOPES", "read")
    r = http_client.post("/mcp", json=LLAMADA_LISTA, headers=h)
    assert r.status_code == 200


def test_run_tool_scope_directo(client, monkeypatch):
    llamadas = []

    def escritura():
        llamadas.append(1)
        return {"ok": True}

    monkeypatch.setenv("TTRPG_MCP_SCOPES", "read")
    with pytest.raises(Exception) as excinfo:
        mcp_server.run_tool("tool_futura_write", {}, escritura, scope="write")
    detalle = json.loads(str(excinfo.value))
    assert detalle["error"]["code"] == "forbidden"
    assert detalle["error"]["details"]["http_status"] == 403
    assert llamadas == []

    # Jerarquía acumulativa: write también puede leer; admin puede todo.
    monkeypatch.setenv("TTRPG_MCP_SCOPES", "write")
    assert mcp_server.list_characters()["items"]
    monkeypatch.setenv("TTRPG_MCP_SCOPES", "admin")
    assert mcp_server.run_tool(
        "tool_futura_write", {}, escritura, scope="write") == {"ok": True}
    assert llamadas == [1]


def test_stdio_no_exige_token(client, monkeypatch):
    monkeypatch.delenv("TTRPG_MCP_TOKEN", raising=False)
    monkeypatch.delenv("TTRPG_MCP_SCOPES", raising=False)
    # Sin token y con scopes por defecto, las tools locales funcionan y
    # las de lectura no se bloquean por falta de write.
    assert mcp_server.health()["ok"] is True
    assert mcp_server.list_characters()["items"]
