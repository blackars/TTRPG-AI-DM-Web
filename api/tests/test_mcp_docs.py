"""La documentación MCP (T8) no puede derivar: tools = las de list_tools."""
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

import main  # noqa: F401
import mcp_server

RAIZ = Path(__file__).resolve().parents[2]
DOC = RAIZ / "docs" / "MCP.md"


def test_docs_mencionan_todas_las_tools():
    async def catalogo():
        tools = await mcp_server.mcp.list_tools()
        recursos = await mcp_server.mcp.list_resources()
        plantillas = await mcp_server.mcp.list_resource_templates()
        prompts = await mcp_server.mcp.list_prompts()
        return tools, recursos, plantillas, prompts

    tools, recursos, plantillas, prompts = asyncio.run(catalogo())
    texto = DOC.read_text(encoding="utf-8")

    for herramienta in tools:
        assert f"`{herramienta.name}`" in texto, herramienta.name
    for recurso in recursos:
        assert f"`{recurso.uri}`" in texto or str(recurso.uri) in texto
    for plantilla in plantillas:
        assert plantilla.uriTemplate in texto
    for prompt in prompts:
        assert f"`{prompt.name}`" in texto, prompt.name
    assert f"{len(tools)} tools" in texto


def test_ejemplo_de_cliente_valido_y_sin_secretos():
    ejemplo = RAIZ / "docs" / "mcp.example.json"
    datos = json.loads(ejemplo.read_text(encoding="utf-8"))
    servidor = datos["mcpServers"]["ttrpg-assistant"]
    assert servidor["command"].endswith("python.exe")
    assert any(str(a).endswith("mcp_server.py") for a in servidor["args"])
    assert {"TTRPG_DB", "DM_PROVIDER", "MINIBASE_URL",
            "MINIBASE_TOKEN"} <= set(servidor["env"])

    for ruta in (DOC, ejemplo):
        contenido = ruta.read_text(encoding="utf-8")
        assert "OSCAR" not in contenido
        assert "C:\\Users" not in contenido


def test_smoke_script_existe():
    smoke = Path(__file__).resolve().parents[1] / "scripts" / "mcp_smoke.py"
    assert smoke.is_file()
    texto = smoke.read_text(encoding="utf-8")
    assert "get_context_pack" in texto and "health" in texto
