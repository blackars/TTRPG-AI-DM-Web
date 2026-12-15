"""Pruebas de auditoría MCP (T4): éxito/error auditados y args redactados."""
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
from sqlmodel import Session, select

import main
import mcp_server
from db import engine
from models import McpAudit


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


def _ultima(tool: str) -> McpAudit:
    with Session(engine) as session:
        fila = session.exec(
            select(McpAudit).where(McpAudit.tool == tool)
            .order_by(McpAudit.id.desc())).first()
    assert fila is not None, f"sin auditoría para {tool}"
    return fila


def test_auditoria_en_exito_y_error(client):
    mcp_server.list_characters()
    fila = _ultima("list_characters")
    assert fila.status == "ok"
    assert fila.error == ""
    assert isinstance(fila.duration_ms, int) and fila.duration_ms >= 0
    assert fila.request_id
    assert fila.client == "stdio"
    assert json.loads(fila.args_json) == {}

    with pytest.raises(Exception):
        mcp_server.get_character(999999)
    fila = _ultima("get_character")
    assert fila.status == "error"
    assert "not_found" in fila.error
    assert "Traceback" not in fila.error

    # Los args de la llamada quedan registrados (ya redactados).
    mcp_server.get_character(1, audience="players")
    fila = _ultima("get_character")
    assert json.loads(fila.args_json) == {
        "character_id": 1, "audience": "players"}


def test_args_sensibles_redactados(client):
    def eco():
        return {"ok": True}

    args = {
        "token": "TOKEN-SECRETO-1",
        "password": "PASSWORD-SECRETO-2",
        "authorization": "Bearer AUTH-SECRETO-3",
        "secret": "SECRET-SECRETO-4",
        "MINIBASE_TOKEN": "MINIBASE-SECRETO-5",
        "api_key": "APIKEY-SECRETA-6",
        "anidado": {"mi_token_secreto": "ANIDADO-SECRETO-7", "visible": 3},
        "normal": "visible",
    }
    resultado = mcp_server.run_tool("tool_redaccion_test", args, eco)
    assert resultado == {"ok": True}

    fila = _ultima("tool_redaccion_test")
    crudo = fila.args_json
    for secreto in ("TOKEN-SECRETO-1", "PASSWORD-SECRETO-2", "AUTH-SECRETO-3",
                    "SECRET-SECRETO-4", "MINIBASE-SECRETO-5",
                    "APIKEY-SECRETA-6", "ANIDADO-SECRETO-7"):
        assert secreto not in crudo
    datos = json.loads(crudo)
    assert datos["token"] == "***"
    assert datos["password"] == "***"
    assert datos["authorization"] == "***"
    assert datos["secret"] == "***"
    assert datos["MINIBASE_TOKEN"] == "***"
    assert datos["anidado"]["mi_token_secreto"] == "***"
    assert datos["anidado"]["visible"] == 3
    assert datos["normal"] == "visible"


def test_el_token_del_entorno_nunca_llega_a_la_auditoria(client, monkeypatch):
    centinela = "TOKEN-DEL-ENTORNO-NO-GUARDAR"
    monkeypatch.setenv("TTRPG_MCP_TOKEN", centinela)
    mcp_server.health()
    fila = _ultima("health")
    assert centinela not in fila.args_json
    assert centinela not in fila.error


def test_fallo_de_auditoria_no_tumba_la_tool(client, monkeypatch):
    def explota(**kwargs):
        raise RuntimeError("disco lleno simulado")

    monkeypatch.setattr(mcp_server.audit, "_insertar_auditoria", explota)
    resultado = mcp_server.run_tool(
        "tool_sin_auditoria_test", {"x": 1}, lambda: {"valor": 42})
    assert resultado == {"valor": 42}
