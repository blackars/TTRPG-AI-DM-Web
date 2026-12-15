"""Smoke test reproducible del servidor MCP por stdio (T8).

Arranca `api/mcp_server.py` como subprocess, hace `initialize`,
`tools/list` y llama a `health` y `get_context_pack` con el cliente
oficial del SDK. Sin red ni claves de LLM: fuerza `DM_PROVIDER=mock` en
el subprocess y, si `TTRPG_DB` no viene definido en el entorno, usa una
SQLite temporal (el servidor crea las tablas sin sembrar).

Uso:

    cd api
    .\\.venv\\Scripts\\python scripts\\mcp_smoke.py

Sale con código 0 si todo va bien y 1 con diagnóstico en stderr si no.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[1]
SERVER = API_DIR / "mcp_server.py"


def _importar_cliente_sdk():
    """Importa el cliente del SDK evitando la sombra de `api/mcp/`."""
    guardada = list(sys.path)
    sys.path[:] = [
        e for e in guardada
        if Path(e or ".").resolve() != API_DIR
    ]
    try:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        return ClientSession, StdioServerParameters, stdio_client
    finally:
        sys.path[:] = guardada


def _datos(resultado) -> dict:
    if getattr(resultado, "structuredContent", None):
        return resultado.structuredContent
    return json.loads(resultado.content[0].text)


async def _comprobar() -> None:
    ClientSession, StdioServerParameters, stdio_client = _importar_cliente_sdk()

    env = {**os.environ, "DM_PROVIDER": "mock"}
    if not env.get("TTRPG_DB"):
        env["TTRPG_DB"] = str(
            Path(tempfile.gettempdir()) / "ttrpg_mcp_smoke.db")
    params = StdioServerParameters(
        command=sys.executable, args=[str(SERVER)], cwd=str(API_DIR), env=env)

    async with stdio_client(params) as (lectura, escritura):
        async with ClientSession(lectura, escritura) as sesion:
            info = await sesion.initialize()
            nombre = getattr(info.serverInfo, "name", "?")
            print(f"initialize OK (serverInfo.name={nombre})")

            listado = await sesion.list_tools()
            nombres = {t.name for t in listado.tools}
            print(f"tools/list OK ({len(nombres)} tools)")
            for obligatoria in ("health", "get_context_pack"):
                if obligatoria not in nombres:
                    raise AssertionError(
                        f"falta la tool {obligatoria} en tools/list")

            salud = _datos(await sesion.call_tool("health", {}))
            assert salud.get("ok") is True, f"health no ok: {salud}"
            assert salud.get("version"), "health sin version"
            assert salud.get("db"), "health sin ruta de DB"
            print(f"health OK (version={salud['version']}, "
                  f"provider={salud.get('provider')})")

            pack = _datos(await sesion.call_tool(
                "get_context_pack", {"budget_tokens": 1000}))
            presupuesto = pack.get("budget") or {}
            assert presupuesto.get("used", 10**9) <= presupuesto.get("limit", 0), \
                f"get_context_pack supera el presupuesto: {presupuesto}"
            print(f"get_context_pack OK (used={presupuesto.get('used')}"
                  f" <= limit={presupuesto.get('limit')})")
    print("SMOKE MCP PASS")


def main() -> int:
    try:
        asyncio.run(asyncio.wait_for(_comprobar(), timeout=90))
        return 0
    except Exception as exc:  # noqa: BLE001 - diagnóstico legible y exit 1
        print(f"SMOKE MCP FAIL: {type(exc).__name__}: {exc}", file=sys.stderr)
        print("Pista: revisa que las dependencias estén instaladas "
              "(`pip install -r requirements.txt`) y que nada escriba en "
              "stdout del servidor (logs a stderr).", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
