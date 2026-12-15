"""Pruebas de idempotency MCP (T4) sobre `run_tool`.

Todavía no hay tools de escritura reales (llegan en T5): aquí se ejercita
el contrato que deberán usar, con una función dummy con efectos contados.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import uuid
from datetime import datetime, timedelta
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
from models import McpIdempotency


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


def _clave() -> str:
    return f"test-{uuid.uuid4().hex}"


def _contador():
    estado = {"n": 0}

    def fn():
        estado["n"] += 1
        return {"ejecuciones": estado["n"]}

    return fn, estado


def test_dos_llamadas_misma_clave_una_sola_ejecucion(client):
    fn, estado = _contador()
    clave = _clave()
    r1 = mcp_server.run_tool("tool_write_dummy", {"x": 1}, fn,
                             scope="write", idempotency_key=clave)
    r2 = mcp_server.run_tool("tool_write_dummy", {"x": 1}, fn,
                             scope="write", idempotency_key=clave)
    assert r1 == r2 == {"ejecuciones": 1}
    assert estado["n"] == 1

    # Clave distinta: sí reejecuta.
    r3 = mcp_server.run_tool("tool_write_dummy", {"x": 1}, fn,
                             scope="write", idempotency_key=_clave())
    assert r3 == {"ejecuciones": 2}
    assert estado["n"] == 2


def test_sin_clave_ejecuta_siempre(client):
    fn, estado = _contador()
    mcp_server.run_tool("tool_write_sin_clave", {}, fn, scope="write")
    mcp_server.run_tool("tool_write_sin_clave", {}, fn, scope="write")
    assert estado["n"] == 2


def test_clave_en_otra_tool_es_invalida(client):
    fn, estado = _contador()
    clave = _clave()
    mcp_server.run_tool("tool_a", {}, fn, scope="write", idempotency_key=clave)
    with pytest.raises(Exception) as excinfo:
        mcp_server.run_tool("tool_b", {}, fn, scope="write",
                            idempotency_key=clave)
    assert "invalid_input" in str(excinfo.value)
    assert estado["n"] == 1


def test_error_no_guarda_resultado(client):
    estado = {"n": 0, "fallar": True}

    def fn():
        estado["n"] += 1
        if estado["fallar"]:
            raise mcp_server.tools_read.ReadToolError(
                "not_found", "Algo no existe en la prueba")
        return {"ejecuciones": estado["n"]}

    clave = _clave()
    with pytest.raises(Exception) as excinfo:
        mcp_server.run_tool("tool_que_falla", {}, fn, scope="write",
                            idempotency_key=clave)
    assert "not_found" in str(excinfo.value)

    estado["fallar"] = False
    r = mcp_server.run_tool("tool_que_falla", {}, fn, scope="write",
                            idempotency_key=clave)
    assert r == {"ejecuciones": 2}
    # Y ya guardado, la tercera es replay.
    r = mcp_server.run_tool("tool_que_falla", {}, fn, scope="write",
                            idempotency_key=clave)
    assert r == {"ejecuciones": 2}
    assert estado["n"] == 2


def test_clave_via_args_e_ttl(client):
    estado = {"n": 0}

    def fn(idempotency_key=None):
        estado["n"] += 1
        return {"ejecuciones": estado["n"], "clave": idempotency_key}

    clave = _clave()
    r1 = mcp_server.run_tool("tool_via_args", {"idempotency_key": clave},
                             fn, scope="write")
    r2 = mcp_server.run_tool("tool_via_args", {"idempotency_key": clave},
                             fn, scope="write")
    assert r1 == r2 and estado["n"] == 1

    # TTL: una clave de hace 25 h se trata como ausente (y se reemplaza).
    caducada = _clave()
    hace_25h = (datetime.now().astimezone() - timedelta(hours=25)) \
        .isoformat(timespec="seconds")
    with Session(engine) as session:
        session.add(McpIdempotency(
            key=caducada, tool="tool_via_args",
            result_json=json.dumps({"ejecuciones": 999}),
            created_at=hace_25h))
        session.commit()
    r3 = mcp_server.run_tool("tool_via_args", {"idempotency_key": caducada},
                             fn, scope="write")
    assert r3["ejecuciones"] == 2 and estado["n"] == 2


def test_purga_de_caducadas(client):
    ahora = datetime.now().astimezone()
    vieja, fresca = _clave(), _clave()
    with Session(engine) as session:
        session.add(McpIdempotency(
            key=vieja, tool="tool_purga", result_json="{}",
            created_at=(ahora - timedelta(hours=30)).isoformat(timespec="seconds")))
        session.add(McpIdempotency(
            key=fresca, tool="tool_purga", result_json="{}",
            created_at=ahora.isoformat(timespec="seconds")))
        session.commit()

    borradas = mcp_server.audit.purge_expired_idempotency_keys()
    assert borradas >= 1
    with Session(engine) as session:
        assert session.exec(select(McpIdempotency).where(
            McpIdempotency.key == vieja)).first() is None
        assert session.exec(select(McpIdempotency).where(
            McpIdempotency.key == fresca)).first() is not None
