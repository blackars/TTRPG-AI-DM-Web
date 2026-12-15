"""Servidor MCP de TTRPG-Assistant (T2: tools mínimas de lectura).

Superficie actual, ambas de solo lectura:

- ``health()``: versión, ruta de la SQLite, conteos y proveedor IA activo.
- ``get_context_pack(...)``: el context pack de T1
  (``context_pack.get_context_pack_for_tool``), sin duplicar lógica.

Notas de transporte e inicialización:

- El entrypoint es ``api/mcp_server.py`` (precarga el SDK `mcp` antes de
  cargar este módulo, porque `api/mcp/` colisiona en nombre con el SDK).
- Al arrancar (``main``) se llama a ``init_db()`` y **no** se siembra nada
  salvo que ``TTRPG_MCP_SEED=1``. Se respeta ``TTRPG_DB`` (lo lee `db`).
  No se importa `main.py` de la API: nada de efectos laterales de FastAPI.
- En stdio, stdout es el canal JSON-RPC: todo log va a stderr. Este módulo
  no escribe nunca en stdout.

SDK verificado: ``mcp==1.30.0`` (``Requires-Python >=3.10``). En esta
versión `FastMCP` **no** acepta un parámetro ``version=`` en el constructor
(comprobado con ``inspect.signature``), así que la versión de la aplicación
vive en la constante ``VERSION`` y la expone la tool ``health``. La línea
2.x del SDK renombra ``FastMCP`` a ``MCPServer`` y exige un Starlette
incompatible con el FastAPI 0.115.6 del proyecto; por eso el pin es 1.30.0.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import Any

from sqlmodel import Session, select
from sqlalchemy import func

# --- SDK -------------------------------------------------------------------
# Si este módulo se importa como `mcp.server` (este paquete sombrea al SDK
# cuando `api/` va primero en sys.path), el import normal del SDK falla
# porque el submódulo `server` es este mismo fichero. En ese caso exponemos
# el directorio del SDK como __path__ propio y reintentamos: el finder
# encontrará `fastmcp` y demás submódulos del SDK a partir de ahí.
def _sdk_server_dir() -> Path | None:
    import sysconfig

    for valor in sysconfig.get_paths().values():
        candidato = Path(valor) / "mcp" / "server"
        if (candidato / "fastmcp").is_dir():
            return candidato
    return None


try:
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations
except ImportError:
    _dir_sdk = _sdk_server_dir()
    if _dir_sdk is None:
        raise
    __path__ = [str(_dir_sdk)]  # noqa: F811
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

from context_pack import get_context_pack_for_tool
from db import DB_PATH, engine, init_db
from models import Character, Npc, Scene

# Misma versión que expone la API HTTP (main.VERSION); no se importa main
# para evitar cargar la app FastAPI (servicios, estáticos, lifespan).
VERSION = "1.0.0"

logger = logging.getLogger("ttrpg_mcp")

# Sin idempotentHint: el context pack lleva generated_at, así que dos
# llamadas no devuelven un resultado byte a byte idéntico.
_SOLO_LECTURA = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
)

mcp = FastMCP(
    "TTRPG-Assistant",
    instructions=(
        "Servidor MCP de la mesa TTRPG-Assistant. Tools de solo lectura: "
        "health (estado del sistema) y get_context_pack (contexto de la "
        "mesa por capas, con presupuesto de tokens y citas)."
    ),
    log_level="INFO",
)

_DB_READY = False
_llm = None


def _ensure_db() -> None:
    """`init_db()` una vez por proceso (también lo llama `main`)."""
    global _DB_READY
    if not _DB_READY:
        init_db()
        _DB_READY = True


def _provider_activo() -> str:
    """Primer proveedor de la cadena IA configurada (`DM_PROVIDER`/auto)."""
    global _llm
    try:
        if _llm is None:
            from ai.llm import LLM

            _llm = LLM()
        cadena = _llm.chain()
        return cadena[0] if cadena else "mock"
    except Exception:  # noqa: BLE001 - health nunca debe tumbar el servidor
        logger.warning("No se pudo determinar el proveedor IA", exc_info=True)
        return "mock"


@mcp.tool(annotations=_SOLO_LECTURA)
def health() -> dict:
    """Estado del servidor MCP y de la mesa: versión, SQLite, conteos y proveedor IA."""
    _ensure_db()
    with Session(engine) as session:
        conteos = {
            "scenes": int(session.exec(select(func.count()).select_from(Scene)).one()),
            "characters": int(
                session.exec(select(func.count()).select_from(Character)).one()),
            "npcs": int(session.exec(select(func.count()).select_from(Npc)).one()),
        }
    return {
        "ok": True,
        "version": VERSION,
        "db": str(DB_PATH),
        "counts": conteos,
        # Espejo plano de los conteos, por comodidad de clientes simples.
        **conteos,
        "provider": _provider_activo(),
    }


@mcp.tool(annotations=_SOLO_LECTURA)
def get_context_pack(audience: str = "dm", budget_tokens: int = 6000,
                     since: int | None = None,
                     scene_id: int | None = None) -> dict:
    """Context pack por capas de la mesa (T1), con presupuesto de tokens.

    `audience`: "dm" (todo), "players" (sin notas) o "public".
    `since`: id de tirada/evento; solo se incluye lo posterior.
    `scene_id`: escena concreta; por defecto, la activa.
    """
    _ensure_db()
    return get_context_pack_for_tool(
        audience=audience,
        budget_tokens=budget_tokens,
        since=since,
        scene_id=scene_id,
    )


def _configurar_logging() -> None:
    nivel = os.environ.get("TTRPG_MCP_LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=nivel,
        stream=sys.stderr,
        format="%(levelname)s %(name)s: %(message)s",
        force=True,
    )


def main(argv: list[str] | None = None) -> None:
    """Arranque del servidor MCP: stdio por defecto, HTTP solo en loopback."""
    parser = argparse.ArgumentParser(
        prog="mcp_server",
        description="Servidor MCP de TTRPG-Assistant (stdio por defecto).",
    )
    parser.add_argument("--http", action="store_true",
                        help="Sirve por HTTP streamable en vez de stdio.")
    parser.add_argument("--host", default="127.0.0.1",
                        help="Host HTTP (solo loopback; defecto 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8101,
                        help="Puerto HTTP (defecto 8101).")
    args = parser.parse_args(argv)

    if args.http and args.host not in ("127.0.0.1", "localhost", "::1"):
        parser.error(
            "--host debe ser loopback (127.0.0.1, localhost o ::1): "
            "el transporte HTTP va sin autenticación todavía")

    _configurar_logging()
    _ensure_db()
    logger.info("Base de datos lista: %s", DB_PATH)

    if os.environ.get("TTRPG_MCP_SEED") == "1":
        from seeds import seed_all

        with Session(engine) as session:
            seed_all(session)
        logger.info("Sembrado ejecutado (TTRPG_MCP_SEED=1)")

    if args.http:
        mcp.settings.host = args.host
        mcp.settings.port = args.port
        logger.info("MCP por HTTP streamable en http://%s:%s/mcp (sin auth)",
                    args.host, args.port)
        mcp.run(transport="streamable-http")
    else:
        logger.info("MCP por stdio (stdout reservado a JSON-RPC)")
        mcp.run(transport="stdio")


__all__ = ["VERSION", "mcp", "health", "get_context_pack", "main"]
