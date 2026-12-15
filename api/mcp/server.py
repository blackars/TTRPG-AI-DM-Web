"""Servidor MCP de TTRPG-Assistant.

Superficie de solo lectura:

- T2: ``health()`` y ``get_context_pack(...)`` (context pack de T1, sin
  duplicar lógica).
- T3: tools de lectura completas (personajes, NPCs, escenas, reglas,
  sonidos, partidas, eventos y biblioteca) implementadas en
  ``tools_read.py``; resources `ttrpg://…` (JSON) y prompts (`dm_system`,
  `session_recap`, `npc_voice`, `scene_brief`, `safety_tools`).
  Los errores esperados llegan al cliente como `ToolError`/`ResourceError`
  del SDK con la envoltura `{"ok": false, "error": {code, message, details}}`.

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
import contextlib
import json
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
    from mcp.server.fastmcp.exceptions import ResourceError, ToolError
    from mcp.types import ToolAnnotations
except ImportError:
    _dir_sdk = _sdk_server_dir()
    if _dir_sdk is None:
        raise
    __path__ = [str(_dir_sdk)]  # noqa: F811
    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.exceptions import ResourceError, ToolError
    from mcp.types import ToolAnnotations

from context_pack import get_context_pack_for_tool


def _cargar_tools_read():
    """Carga `tools_read.py` (vecino de este fichero) en ambos modos de import.

    Como paquete (`mcp.server`) funciona el import relativo; cargado por el
    entrypoint como módulo suelto (sin paquete) o con el SDK ya en
    `sys.modules['mcp']`, se carga por ruta de fichero con nombre privado.
    """
    try:
        from . import tools_read

        return tools_read
    except ImportError:
        import importlib.util

        ruta = Path(__file__).resolve().parent / "tools_read.py"
        spec = importlib.util.spec_from_file_location("ttrpg_mcp_tools_read", ruta)
        if spec is None or spec.loader is None:  # pragma: no cover - defensivo
            raise ImportError("No se pudo cargar mcp/tools_read.py") from None
        modulo = importlib.util.module_from_spec(spec)
        sys.modules["ttrpg_mcp_tools_read"] = modulo
        spec.loader.exec_module(modulo)
        return modulo


_tools_read = _cargar_tools_read()
ReadToolError = _tools_read.ReadToolError
from db import DB_PATH, engine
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
        "health, get_context_pack (contexto por capas con presupuesto y "
        "citas) y listados/fichas de personajes, NPCs, escenas, reglas, "
        "sonidos, partidas, eventos y biblioteca. Resources ttrpg://… con "
        "el mismo contenido en JSON. Sin tools de escritura."
    ),
    log_level="INFO",
)

_ensure_db = _tools_read.ensure_db
_llm = None


def _envoltura_error(error: ReadToolError) -> str:
    return json.dumps(
        {"ok": False, "error": error.envelope()}, ensure_ascii=False)


@contextlib.contextmanager
def _errores_tool():
    try:
        yield
    except ReadToolError as exc:
        raise ToolError(_envoltura_error(exc)) from None
    except ToolError:
        raise
    except Exception:  # noqa: BLE001 - sin trazas internas al cliente
        logger.exception("Error inesperado en tool MCP")
        raise ToolError(_envoltura_error(ReadToolError(
            "unavailable", "El servidor no pudo completar la lectura"))) from None


@contextlib.contextmanager
def _errores_resource():
    try:
        yield
    except ReadToolError as exc:
        raise ResourceError(_envoltura_error(exc)) from None
    except ResourceError:
        raise
    except Exception:  # noqa: BLE001
        logger.exception("Error inesperado en resource MCP")
        raise ResourceError(_envoltura_error(ReadToolError(
            "unavailable", "El servidor no pudo completar la lectura"))) from None


@contextlib.contextmanager
def _errores_prompt():
    try:
        yield
    except ReadToolError as exc:
        raise ValueError(_envoltura_error(exc)) from None
    except Exception:  # noqa: BLE001
        logger.exception("Error inesperado en prompt MCP")
        raise ValueError(_envoltura_error(ReadToolError(
            "unavailable", "El servidor no pudo generar el prompt"))) from None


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


# ------------------------------------------------- tools de lectura (T3)
# La lógica vive en tools_read.py; aquí solo se registra y se traduce el
# error al mecanismo del SDK.

@mcp.tool(annotations=_SOLO_LECTURA)
def list_characters() -> dict:
    """Lista el elenco: id, nombre, kind, hp/hp_max y emoji de cada personaje/criatura."""
    with _errores_tool():
        return _tools_read.list_characters()


@mcp.tool(annotations=_SOLO_LECTURA)
def get_character(character_id: int, audience: str = "dm") -> dict:
    """Ficha completa de un personaje/criatura: stats e inventario por secciones.

    Las notas del personaje solo se incluyen con audience="dm".
    """
    with _errores_tool():
        return _tools_read.get_character(character_id, audience=audience)


@mcp.tool(annotations=_SOLO_LECTURA)
def list_npcs() -> dict:
    """Lista los NPC: id, nombre, voz y tono."""
    with _errores_tool():
        return _tools_read.list_npcs()


@mcp.tool(annotations=_SOLO_LECTURA)
def get_npc(npc_id: int, audience: str = "dm") -> dict:
    """Ficha de un NPC con sus frases habituales.

    Las notas del NPC solo se incluyen con audience="dm".
    """
    with _errores_tool():
        return _tools_read.get_npc(npc_id, audience=audience)


@mcp.tool(annotations=_SOLO_LECTURA)
def list_scenes() -> dict:
    """Lista las escenas: id, nombre, si está activa y su número de tokens."""
    with _errores_tool():
        return _tools_read.list_scenes()


@mcp.tool(annotations=_SOLO_LECTURA)
def get_scene(scene_id: int) -> dict:
    """Escena completa con sus tokens, presentación y playlist."""
    with _errores_tool():
        return _tools_read.get_scene(scene_id)


@mcp.tool(annotations=_SOLO_LECTURA)
def get_active_scene() -> dict | None:
    """La escena activa completa, o null si no hay ninguna activa."""
    with _errores_tool():
        return _tools_read.get_active_scene()


@mcp.tool(annotations=_SOLO_LECTURA)
def get_rules() -> dict:
    """Mezcla de reglas activa (mix_reglas) y ruleset activo de la mesa."""
    with _errores_tool():
        return _tools_read.get_rules()


@mcp.tool(annotations=_SOLO_LECTURA)
def list_sounds(group: str | None = None) -> dict:
    """Sonidos disponibles agrupados por grupo; `group` filtra por nombre de grupo."""
    with _errores_tool():
        return _tools_read.list_sounds(group=group)


@mcp.tool(annotations=_SOLO_LECTURA)
def list_saves() -> dict:
    """Partidas guardadas: solo id, nombre y fecha (nunca el snapshot)."""
    with _errores_tool():
        return _tools_read.list_saves()


@mcp.tool(annotations=_SOLO_LECTURA)
def get_events(since_id: int = 0, limit: int = 50,
               modulo: str | None = None, tipo: str | None = None) -> dict:
    """Eventos del bus con id > since_id, más recientes primero (límite aplicado en SQL).

    Filtros opcionales por `modulo` y/o `tipo`. El límite se acota a 1..200.
    """
    with _errores_tool():
        return _tools_read.get_events(
            since_id=since_id, limit=limit, modulo=modulo, tipo=tipo)


@mcp.tool(annotations=_SOLO_LECTURA)
def search_library(query: str, limit: int = 10) -> dict:
    """Busca fichas reales en la biblioteca TTRPG por título/resumen/tags/alias.

    Búsqueda por subcadena normalizada sobre el índice de cada ficha, sin
    ranking semántico (la propia respuesta incluye la nota de limitación).
    """
    with _errores_tool():
        return _tools_read.search_library(query=query, limit=limit)


# --------------------------------------------------------- resources (T3)
# Sin campos privados (notas fuera): ver la política en tools_read.py.

@mcp.resource("ttrpg://context/current", mime_type="application/json")
def resource_context_current() -> dict:
    """Context pack actual de la mesa (audiencia players, sin notas)."""
    with _errores_resource():
        return _tools_read.resource_context_current()


@mcp.resource("ttrpg://scenes/active", mime_type="application/json")
def resource_scene_active() -> dict:
    """La escena activa; error not_found si no hay ninguna."""
    with _errores_resource():
        return _tools_read.resource_scene_active()


@mcp.resource("ttrpg://scenes/{scene_id}", mime_type="application/json")
def resource_scene(scene_id: str) -> dict:
    """Una escena por su id, con tokens y presentación."""
    with _errores_resource():
        return _tools_read.resource_scene(scene_id)


@mcp.resource("ttrpg://characters/{character_id}", mime_type="application/json")
def resource_character(character_id: str) -> dict:
    """Ficha de personaje/criatura con inventario (sin notas)."""
    with _errores_resource():
        return _tools_read.resource_character(character_id)


@mcp.resource("ttrpg://npcs/{npc_id}", mime_type="application/json")
def resource_npc(npc_id: str) -> dict:
    """Ficha de NPC con frases habituales (sin notas)."""
    with _errores_resource():
        return _tools_read.resource_npc(npc_id)


@mcp.resource("ttrpg://events/recent", mime_type="application/json")
def resource_events_recent() -> dict:
    """Los 20 eventos más recientes del bus."""
    with _errores_resource():
        return _tools_read.resource_events_recent()


@mcp.resource("ttrpg://saves/{save_id}", mime_type="application/json")
def resource_save(save_id: str) -> dict:
    """Resumen de una partida guardada (id, nombre, fecha, tamaño, conteos)."""
    with _errores_resource():
        return _tools_read.resource_save(save_id)


@mcp.resource("ttrpg://library/{ficha_id}", mime_type="application/json")
def resource_library(ficha_id: str) -> dict:
    """Ficha de la biblioteca por id (contenido capado, sin índice ni rutas)."""
    with _errores_resource():
        return _tools_read.resource_library(ficha_id)


# ------------------------------------------------------------ prompts (T3)

@mcp.prompt()
def dm_system(audience: str = "dm", budget_tokens: int = 6000) -> str:
    """Prompt de sistema del Asistente-DM con el context pack incrustado.

    `audience` manda sobre las notas: con "players"/"public" el contexto
    incrustado no las incluye.
    """
    with _errores_prompt():
        return _tools_read.build_dm_system(
            audience=audience, budget_tokens=budget_tokens)


@mcp.prompt()
def session_recap(audience: str = "dm", budget_tokens: int = 4000) -> str:
    """Pide un recap breve de la sesión con citas [dice_log:ID] / [event:ID]."""
    with _errores_prompt():
        return _tools_read.build_session_recap(
            audience=audience, budget_tokens=budget_tokens)


@mcp.prompt()
def npc_voice(npc_id: int, situacion: str = "", audience: str = "dm") -> str:
    """Guion de diálogo para un NPC: voz, tono, frases, situación y límites."""
    with _errores_prompt():
        return _tools_read.build_npc_voice(
            npc_id, situacion=situacion, audience=audience)


@mcp.prompt()
def scene_brief(scene_id: int | None = None, audience: str = "dm") -> str:
    """Brief de escena: objetivo, actores/tokens y secretos según audiencia."""
    with _errores_prompt():
        return _tools_read.build_scene_brief(
            scene_id=scene_id, audience=audience)


@mcp.prompt()
def safety_tools(lineas: str = "", velos: str = "") -> str:
    """Líneas y velos de seguridad genéricos, editables por el usuario."""
    with _errores_prompt():
        return _tools_read.build_safety_tools(lineas=lineas, velos=velos)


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


__all__ = [
    "VERSION", "mcp", "health", "get_context_pack", "main",
    "list_characters", "get_character", "list_npcs", "get_npc",
    "list_scenes", "get_scene", "get_active_scene", "get_rules",
    "list_sounds", "list_saves", "get_events", "search_library",
    "dm_system", "session_recap", "npc_voice", "scene_brief", "safety_tools",
]
