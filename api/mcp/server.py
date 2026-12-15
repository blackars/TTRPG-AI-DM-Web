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
  no escribe nunca en stdout. Stdio es local y de confianza: no exige
  token (hereda los permisos del usuario del sistema); aun así, los scopes
  de `TTRPG_MCP_SCOPES` se aplican igual vía `run_tool`.
- T4: el transporte HTTP exige `TTRPG_MCP_TOKEN` (Bearer, fail closed sin
  él) y deniega con 403 los `tools/call` sin scope suficiente. Cada tool
  pasa por `run_tool` (mcp/audit.py): scope, auditoría con args redactados
  e idempotencia para escrituras con clave.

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
import hmac
import json
import logging
import os
import sys
import uuid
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


def _cargar_vecino(nombre_archivo: str, nombre_privado: str):
    """Carga un módulo vecino (`tools_read.py`, `audit.py`) en ambos modos.

    Como paquete (`mcp.server`) funciona el import relativo; cargado por el
    entrypoint como módulo suelto (sin paquete) o con el SDK ya en
    `sys.modules['mcp']`, se carga por ruta de fichero con nombre privado.
    """
    import importlib
    import importlib.util

    existente = sys.modules.get(nombre_privado)
    if existente is not None:
        return existente
    nombre_relativo = Path(nombre_archivo).stem
    if __package__:
        try:
            modulo = importlib.import_module(f".{nombre_relativo}", __package__)
            sys.modules.setdefault(nombre_privado, modulo)
            return modulo
        except ImportError:
            pass
    ruta = Path(__file__).resolve().parent / nombre_archivo
    spec = importlib.util.spec_from_file_location(nombre_privado, ruta)
    if spec is None or spec.loader is None:  # pragma: no cover - defensivo
        raise ImportError(f"No se pudo cargar mcp/{nombre_archivo}") from None
    modulo = importlib.util.module_from_spec(spec)
    sys.modules[nombre_privado] = modulo
    spec.loader.exec_module(modulo)
    return modulo


_tools_read = _cargar_vecino("tools_read.py", "ttrpg_mcp_tools_read")
_audit = _cargar_vecino("audit.py", "ttrpg_mcp_audit")
_tools_write = _cargar_vecino("tools_write.py", "ttrpg_mcp_tools_write")
_minibase_client_mod = _cargar_vecino(
    "minibase_client.py", "ttrpg_mcp_minibase_client")
_tools_minibase = _cargar_vecino(
    "tools_minibase.py", "ttrpg_mcp_tools_minibase")
_tools_campaign = _cargar_vecino(
    "tools_campaign.py", "ttrpg_mcp_tools_campaign")
_tools_narration = _cargar_vecino(
    "tools_narration.py", "ttrpg_mcp_tools_narration")
run_tool = _audit.run_tool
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

_ESCRITURA = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
)

_ESCRITURA_DESTRUCTIVA = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=True,
)

mcp = FastMCP(
    "TTRPG-Assistant",
    instructions=(
        "Servidor MCP de la mesa TTRPG-Assistant. Tools de solo lectura: "
        "health, get_context_pack (contexto por capas con presupuesto y "
        "citas) y listados/fichas de personajes, NPCs, escenas, reglas, "
        "sonidos, partidas, eventos y biblioteca. Resources ttrpg://… con "
        "el mismo contenido en JSON. Por HTTP se requiere Bearer "
        "(TTRPG_MCP_TOKEN) y scopes read/write según la tool. Las "
        "escrituras (scope write) aceptan idempotency_key; las "
        "destructivas exigen confirm=true."
    ),
    log_level="INFO",
)

_ensure_db = _tools_read.ensure_db
_llm = None

# Scope exigido por tool (todas de lectura en T4; las de escritura de T5
# se apuntan aquí con "write" y las administrativas con "admin"). Lo usan
# tanto run_tool (stdio y HTTP) como el middleware Bearer del transporte
# HTTP, que deniega con 403 los tools/call sin scope suficiente.
TOOL_SCOPES: dict[str, str] = {
    "health": "read",
    "get_context_pack": "read",
    "list_characters": "read",
    "get_character": "read",
    "list_npcs": "read",
    "get_npc": "read",
    "list_scenes": "read",
    "get_scene": "read",
    "get_active_scene": "read",
    "get_rules": "read",
    "list_sounds": "read",
    "list_saves": "read",
    "get_events": "read",
    "search_library": "read",
    # Escrituras (T5): todas exigen scope write en run_tool y en HTTP.
    "roll_dice": "write",
    "activate_scene": "write",
    "add_token": "write",
    "move_token": "write",
    "remove_token": "write",
    "set_light": "write",
    "play_sound": "write",
    "set_hp": "write",
    "add_dm_note": "write",
    "generate_npc_text": "write",
    # Puente MiniBase (T6): lecturas read; enlazar/publicar, write.
    "search_minis": "read",
    "get_mini": "read",
    "get_mini_dataset": "read",
    "get_minibase_status": "read",
    "link_mini": "write",
    "publish_table_state": "write",
    # Campaña/sesión, narración y ambiencia (T7).
    "create_campaign": "write",
    "list_campaigns": "read",
    "start_session": "write",
    "end_session": "write",
    "get_recap": "read",
    "list_sessions": "read",
    "narrate_scene": "read",
    "npc_voice": "write",
    "set_ambience": "write",
    "get_ambience": "read",
}


def _envoltura_error(error: ReadToolError) -> str:
    return json.dumps(
        {"ok": False, "error": error.envelope()}, ensure_ascii=False)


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


def _health_impl() -> dict:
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
def health() -> dict:
    """Estado del servidor MCP y de la mesa: versión, SQLite, conteos y proveedor IA."""
    return run_tool("health", {}, _health_impl, scope=TOOL_SCOPES["health"])


@mcp.tool(annotations=_SOLO_LECTURA)
def get_context_pack(audience: str = "dm", budget_tokens: int = 6000,
                     since: int | None = None,
                     scene_id: int | None = None) -> dict:
    """Context pack por capas de la mesa (T1), con presupuesto de tokens.

    `audience`: "dm" (todo), "players" (sin notas) o "public".
    `since`: id de tirada/evento; solo se incluye lo posterior.
    `scene_id`: escena concreta; por defecto, la activa.
    """
    return run_tool(
        "get_context_pack",
        {"audience": audience, "budget_tokens": budget_tokens,
         "since": since, "scene_id": scene_id},
        lambda: get_context_pack_for_tool(
            audience=audience, budget_tokens=budget_tokens,
            since=since, scene_id=scene_id),
        scope=TOOL_SCOPES["get_context_pack"],
    )


# ------------------------------------------------- tools de lectura (T3)
# La lógica vive en tools_read.py; aquí se registra y cada llamada pasa por
# run_tool (scope + auditoría + error normalizado, ver mcp/audit.py).

@mcp.tool(annotations=_SOLO_LECTURA)
def list_characters() -> dict:
    """Lista el elenco: id, nombre, kind, hp/hp_max y emoji de cada personaje/criatura."""
    return run_tool("list_characters", {},
                    lambda: _tools_read.list_characters(),
                    scope=TOOL_SCOPES["list_characters"])


@mcp.tool(annotations=_SOLO_LECTURA)
def get_character(character_id: int, audience: str = "dm") -> dict:
    """Ficha completa de un personaje/criatura: stats e inventario por secciones.

    Las notas del personaje solo se incluyen con audience="dm".
    """
    return run_tool(
        "get_character",
        {"character_id": character_id, "audience": audience},
        lambda: _tools_read.get_character(character_id, audience=audience),
        scope=TOOL_SCOPES["get_character"])


@mcp.tool(annotations=_SOLO_LECTURA)
def list_npcs() -> dict:
    """Lista los NPC: id, nombre, voz y tono."""
    return run_tool("list_npcs", {}, lambda: _tools_read.list_npcs(),
                    scope=TOOL_SCOPES["list_npcs"])


@mcp.tool(annotations=_SOLO_LECTURA)
def get_npc(npc_id: int, audience: str = "dm") -> dict:
    """Ficha de un NPC con sus frases habituales.

    Las notas del NPC solo se incluyen con audience="dm".
    """
    return run_tool(
        "get_npc", {"npc_id": npc_id, "audience": audience},
        lambda: _tools_read.get_npc(npc_id, audience=audience),
        scope=TOOL_SCOPES["get_npc"])


@mcp.tool(annotations=_SOLO_LECTURA)
def list_scenes() -> dict:
    """Lista las escenas: id, nombre, si está activa y su número de tokens."""
    return run_tool("list_scenes", {}, lambda: _tools_read.list_scenes(),
                    scope=TOOL_SCOPES["list_scenes"])


@mcp.tool(annotations=_SOLO_LECTURA)
def get_scene(scene_id: int) -> dict:
    """Escena completa con sus tokens, presentación y playlist."""
    return run_tool(
        "get_scene", {"scene_id": scene_id},
        lambda: _tools_read.get_scene(scene_id),
        scope=TOOL_SCOPES["get_scene"])


@mcp.tool(annotations=_SOLO_LECTURA)
def get_active_scene() -> dict | None:
    """La escena activa completa, o null si no hay ninguna activa."""
    return run_tool("get_active_scene", {},
                    lambda: _tools_read.get_active_scene(),
                    scope=TOOL_SCOPES["get_active_scene"])


@mcp.tool(annotations=_SOLO_LECTURA)
def get_rules() -> dict:
    """Mezcla de reglas activa (mix_reglas) y ruleset activo de la mesa."""
    return run_tool("get_rules", {}, lambda: _tools_read.get_rules(),
                    scope=TOOL_SCOPES["get_rules"])


@mcp.tool(annotations=_SOLO_LECTURA)
def list_sounds(group: str | None = None) -> dict:
    """Sonidos disponibles agrupados por grupo; `group` filtra por nombre de grupo."""
    return run_tool(
        "list_sounds", {"group": group},
        lambda: _tools_read.list_sounds(group=group),
        scope=TOOL_SCOPES["list_sounds"])


@mcp.tool(annotations=_SOLO_LECTURA)
def list_saves() -> dict:
    """Partidas guardadas: solo id, nombre y fecha (nunca el snapshot)."""
    return run_tool("list_saves", {}, lambda: _tools_read.list_saves(),
                    scope=TOOL_SCOPES["list_saves"])


@mcp.tool(annotations=_SOLO_LECTURA)
def get_events(since_id: int = 0, limit: int = 50,
               modulo: str | None = None, tipo: str | None = None) -> dict:
    """Eventos del bus con id > since_id, más recientes primero (límite aplicado en SQL).

    Filtros opcionales por `modulo` y/o `tipo`. El límite se acota a 1..200.
    """
    return run_tool(
        "get_events",
        {"since_id": since_id, "limit": limit, "modulo": modulo, "tipo": tipo},
        lambda: _tools_read.get_events(
            since_id=since_id, limit=limit, modulo=modulo, tipo=tipo),
        scope=TOOL_SCOPES["get_events"])


@mcp.tool(annotations=_SOLO_LECTURA)
def search_library(query: str, limit: int = 10) -> dict:
    """Busca fichas reales en la biblioteca TTRPG por título/resumen/tags/alias.

    Búsqueda por subcadena normalizada sobre el índice de cada ficha, sin
    ranking semántico (la propia respuesta incluye la nota de limitación).
    """
    return run_tool(
        "search_library", {"query": query, "limit": limit},
        lambda: _tools_read.search_library(query=query, limit=limit),
        scope=TOOL_SCOPES["search_library"])


# ---------------------------------------------------- tools de escritura (T5)
# Lógica en mcp/tools_write.py sobre api/actions.py (registro único
# compartido con el asistente). Todas: scope write, auditoría e
# idempotencia vía run_tool; devuelven estado actualizado + request_id.

@mcp.tool(annotations=_ESCRITURA)
def roll_dice(expr: str, reason: str = "", character: str = "",
              idempotency_key: str | None = None) -> dict:
    """Tira dados con el motor autoritativo (NdX±M) y devuelve tirada e historial."""
    return run_tool(
        "roll_dice",
        {"expr": expr, "reason": reason, "character": character,
         "idempotency_key": idempotency_key},
        lambda: _tools_write.roll_dice(
            expr, reason=reason, character=character,
            idempotency_key=idempotency_key),
        scope=TOOL_SCOPES["roll_dice"])


@mcp.tool(annotations=_ESCRITURA)
def activate_scene(scene_id: int, idempotency_key: str | None = None) -> dict:
    """Activa una escena existente y devuelve la escena activa resultante."""
    return run_tool(
        "activate_scene",
        {"scene_id": scene_id, "idempotency_key": idempotency_key},
        lambda: _tools_write.activate_scene(
            scene_id, idempotency_key=idempotency_key),
        scope=TOOL_SCOPES["activate_scene"])


@mcp.tool(annotations=_ESCRITURA)
def add_token(name: str, scene_id: int | None = None, emoji: str = "🔷",
              x: int = 6, y: int = 4, character_id: int | None = None,
              color: str | None = None,
              idempotency_key: str | None = None) -> dict:
    """Añade un token a una escena (por defecto la activa); x/y 0..200, ajustados a la rejilla."""
    return run_tool(
        "add_token",
        {"name": name, "scene_id": scene_id, "emoji": emoji, "x": x, "y": y,
         "character_id": character_id, "color": color,
         "idempotency_key": idempotency_key},
        lambda: _tools_write.add_token(
            name, scene_id=scene_id, emoji=emoji, x=x, y=y,
            character_id=character_id, color=color,
            idempotency_key=idempotency_key),
        scope=TOOL_SCOPES["add_token"])


@mcp.tool(annotations=_ESCRITURA)
def move_token(token_id: str, x: int, y: int, scene_id: int | None = None,
               idempotency_key: str | None = None) -> dict:
    """Mueve un token dentro de una escena; x/y 0..200, ajustados a la rejilla."""
    return run_tool(
        "move_token",
        {"token_id": token_id, "x": x, "y": y, "scene_id": scene_id,
         "idempotency_key": idempotency_key},
        lambda: _tools_write.move_token(
            token_id, x, y, scene_id=scene_id,
            idempotency_key=idempotency_key),
        scope=TOOL_SCOPES["move_token"])


@mcp.tool(annotations=_ESCRITURA_DESTRUCTIVA)
def remove_token(token_id: str, scene_id: int | None = None,
                 confirm: bool = False,
                 idempotency_key: str | None = None) -> dict:
    """Borra un token solo con confirm=true; sin confirmar devuelve el dry_run."""
    return run_tool(
        "remove_token",
        {"token_id": token_id, "scene_id": scene_id, "confirm": confirm,
         "idempotency_key": idempotency_key},
        lambda: _tools_write.remove_token(
            token_id, scene_id=scene_id, confirm=confirm,
            idempotency_key=idempotency_key),
        scope=TOOL_SCOPES["remove_token"])


@mcp.tool(annotations=_ESCRITURA)
def set_light(color: str | None = None, opacity: float | None = None,
              scene_id: int | None = None,
              idempotency_key: str | None = None) -> dict:
    """Ajusta la luz ambiental de una escena (color #RRGGBB y/u opacity 0..1)."""
    return run_tool(
        "set_light",
        {"color": color, "opacity": opacity, "scene_id": scene_id,
         "idempotency_key": idempotency_key},
        lambda: _tools_write.set_light(
            color=color, opacity=opacity, scene_id=scene_id,
            idempotency_key=idempotency_key),
        scope=TOOL_SCOPES["set_light"])


@mcp.tool(annotations=_ESCRITURA)
def play_sound(sound_id: int, volume: float | None = None,
               loop: bool | None = None,
               idempotency_key: str | None = None) -> dict:
    """Añade un sonido a la playlist de la escena activa (sin prometer reproducción en el navegador)."""
    return run_tool(
        "play_sound",
        {"sound_id": sound_id, "volume": volume, "loop": loop,
         "idempotency_key": idempotency_key},
        lambda: _tools_write.play_sound(
            sound_id, volume=volume, loop=loop,
            idempotency_key=idempotency_key),
        scope=TOOL_SCOPES["play_sound"])


@mcp.tool(annotations=_ESCRITURA)
def set_hp(character_id: int, hp: int,
           idempotency_key: str | None = None) -> dict:
    """Cambia los HP de un personaje/criatura con clamp 0..hp_max y emite evento."""
    return run_tool(
        "set_hp",
        {"character_id": character_id, "hp": hp,
         "idempotency_key": idempotency_key},
        lambda: _tools_write.set_hp(
            character_id, hp, idempotency_key=idempotency_key),
        scope=TOOL_SCOPES["set_hp"])


@mcp.tool(annotations=_ESCRITURA)
def add_dm_note(text: str, idempotency_key: str | None = None) -> dict:
    """Añade una línea al cuaderno de notas del DM (conserva las anteriores)."""
    return run_tool(
        "add_dm_note",
        {"text": text, "idempotency_key": idempotency_key},
        lambda: _tools_write.add_dm_note(
            text, idempotency_key=idempotency_key),
        scope=TOOL_SCOPES["add_dm_note"])


@mcp.tool(annotations=_ESCRITURA)
def generate_npc_text(npc_id: int, situation: str = "",
                      idempotency_key: str | None = None) -> dict:
    """Genera el diálogo de un NPC respetando voz y tono (misma lógica que la API)."""
    return run_tool(
        "generate_npc_text",
        {"npc_id": npc_id, "situation": situation,
         "idempotency_key": idempotency_key},
        lambda: _tools_write.generate_npc_text(
            npc_id, situation=situation, idempotency_key=idempotency_key),
        scope=TOOL_SCOPES["generate_npc_text"])


# ------------------------------------------------------- puente MiniBase (T6)
# Cliente en mcp/minibase_client.py (REST con fallback; el transporte MCP
# de MiniBase aún no existe). Sin MiniBase, las lecturas devuelven
# configured=false y el servidor sigue funcionando.

@mcp.tool(annotations=_SOLO_LECTURA)
def search_minis(query: str = "", limit: int = 12) -> dict:
    """Busca miniaturas en MiniBase y devuelve resultados normalizados."""
    return run_tool(
        "search_minis", {"query": query, "limit": limit},
        lambda: _tools_minibase.search_minis(query, limit=limit),
        scope=TOOL_SCOPES["search_minis"])


@mcp.tool(annotations=_SOLO_LECTURA)
def get_mini(mini_id: str) -> dict:
    """Ficha de una mini de MiniBase: lore, imágenes, IA, universo y facciones."""
    return run_tool(
        "get_mini", {"mini_id": mini_id},
        lambda: _tools_minibase.get_mini(mini_id),
        scope=TOOL_SCOPES["get_mini"])


@mcp.tool(annotations=_SOLO_LECTURA)
def get_mini_dataset(mini_id: str) -> dict:
    """Dataset normalizado de una mini para visión/CV (sin el vector embedding)."""
    return run_tool(
        "get_mini_dataset", {"mini_id": mini_id},
        lambda: _tools_minibase.get_mini_dataset(mini_id),
        scope=TOOL_SCOPES["get_mini_dataset"])


@mcp.tool(annotations=_SOLO_LECTURA)
def get_minibase_status() -> dict:
    """Estado del puente: configurado, transporte, enlaces y última comprobación."""
    return run_tool(
        "get_minibase_status", {},
        lambda: _tools_minibase.get_minibase_status(),
        scope=TOOL_SCOPES["get_minibase_status"])


@mcp.tool(annotations=_ESCRITURA)
def link_mini(mini_id: str, destino: str = "token",
              scene_id: int | None = None, character_id: int | None = None,
              section_id: int | None = None, nombre: str | None = None,
              emoji: str | None = None,
              idempotency_key: str | None = None) -> dict:
    """Enlaza una mini como token de una escena o item de inventario (crea MiniLink)."""
    return run_tool(
        "link_mini",
        {"mini_id": mini_id, "destino": destino, "scene_id": scene_id,
         "character_id": character_id, "section_id": section_id,
         "nombre": nombre, "emoji": emoji,
         "idempotency_key": idempotency_key},
        lambda: _tools_minibase.link_mini(
            mini_id, destino=destino, scene_id=scene_id,
            character_id=character_id, section_id=section_id, nombre=nombre,
            emoji=emoji, idempotency_key=idempotency_key),
        scope=TOOL_SCOPES["link_mini"])


@mcp.tool(annotations=_ESCRITURA)
def publish_table_state(idempotency_key: str | None = None) -> dict:
    """Publica el estado de la escena activa en MiniBase (best-effort).

    Sin escena activa no publica nada. Si MiniBase no responde devuelve
    ok=false sin romper el servidor MCP.
    """
    return run_tool(
        "publish_table_state", {"idempotency_key": idempotency_key},
        lambda: _tools_minibase.publish_table_state(
            idempotency_key=idempotency_key),
        scope=TOOL_SCOPES["publish_table_state"])


# ------------------------------------------- campaña/sesión y narración (T7)

@mcp.tool(annotations=_ESCRITURA)
def create_campaign(nombre: str, sistema: str = "", notas: str = "",
                    idempotency_key: str | None = None) -> dict:
    """Crea una campaña de la mesa (memoria local; el canon vive en MiniBase)."""
    return run_tool(
        "create_campaign",
        {"nombre": nombre, "sistema": sistema, "notas": notas,
         "idempotency_key": idempotency_key},
        lambda: _tools_campaign.create_campaign(
            nombre, sistema=sistema, notas=notas),
        scope=TOOL_SCOPES["create_campaign"])


@mcp.tool(annotations=_SOLO_LECTURA)
def list_campaigns() -> dict:
    """Lista las campañas con su número de sesiones y sesiones abiertas."""
    return run_tool(
        "list_campaigns", {}, lambda: _tools_campaign.list_campaigns(),
        scope=TOOL_SCOPES["list_campaigns"])


@mcp.tool(annotations=_ESCRITURA)
def start_session(campaign_id: int, titulo: str = "",
                  idempotency_key: str | None = None) -> dict:
    """Abre la siguiente sesión de una campaña (número = máximo + 1)."""
    return run_tool(
        "start_session",
        {"campaign_id": campaign_id, "titulo": titulo,
         "idempotency_key": idempotency_key},
        lambda: _tools_campaign.start_session(campaign_id, titulo=titulo),
        scope=TOOL_SCOPES["start_session"])


@mcp.tool(annotations=_ESCRITURA)
def end_session(session_id: int, recap: str | None = None,
                idempotency_key: str | None = None) -> dict:
    """Cierra una sesión: guarda el recap dado o lo genera desde eventos/tiradas con citas."""
    return run_tool(
        "end_session",
        {"session_id": session_id, "recap": recap,
         "idempotency_key": idempotency_key},
        lambda: _tools_campaign.end_session(session_id, recap=recap),
        scope=TOOL_SCOPES["end_session"])


@mcp.tool(annotations=_SOLO_LECTURA)
def get_recap(session_id: int) -> dict:
    """Recap de la sesión (el guardado o generado al vuelo) con eventos y tiradas incluidos."""
    return run_tool(
        "get_recap", {"session_id": session_id},
        lambda: _tools_campaign.get_recap(session_id),
        scope=TOOL_SCOPES["get_recap"])


@mcp.tool(annotations=_SOLO_LECTURA)
def list_sessions(campaign_id: int) -> dict:
    """Lista las sesiones de una campaña en orden de número."""
    return run_tool(
        "list_sessions", {"campaign_id": campaign_id},
        lambda: _tools_campaign.list_sessions(campaign_id),
        scope=TOOL_SCOPES["list_sessions"])


@mcp.tool(annotations=_SOLO_LECTURA)
def narrate_scene(scene_id: int | None = None, style: str = "suspense",
                  audience: str = "dm", max_chars: int = 1200) -> dict:
    """Narra una escena (por defecto la activa) con cues de ambiencia; respeta audiencia."""
    return run_tool(
        "narrate_scene",
        {"scene_id": scene_id, "style": style, "audience": audience,
         "max_chars": max_chars},
        lambda: _tools_narration.narrate_scene(
            scene_id=scene_id, style=style, audience=audience,
            max_chars=max_chars),
        scope=TOOL_SCOPES["narrate_scene"])


@mcp.tool(annotations=_ESCRITURA)
def npc_voice(npc_id: int, situation: str = "",
              idempotency_key: str | None = None) -> dict:
    """Diálogo de un NPC con voz/tono (emite evento; TTS reservado, sin implementar)."""
    return run_tool(
        "npc_voice",
        {"npc_id": npc_id, "situation": situation,
         "idempotency_key": idempotency_key},
        lambda: _tools_narration.npc_voice(npc_id, situation=situation),
        scope=TOOL_SCOPES["npc_voice"])


@mcp.tool(annotations=_ESCRITURA)
def set_ambience(sound_id: int, scene_id: int | None = None,
                 volume: float | None = None, loop: bool | None = None,
                 idempotency_key: str | None = None) -> dict:
    """Pone un sonido en la playlist de una escena (por defecto la activa)."""
    return run_tool(
        "set_ambience",
        {"sound_id": sound_id, "scene_id": scene_id, "volume": volume,
         "loop": loop, "idempotency_key": idempotency_key},
        lambda: _tools_narration.set_ambience(
            sound_id, scene_id=scene_id, volume=volume, loop=loop,
            idempotency_key=idempotency_key),
        scope=TOOL_SCOPES["set_ambience"])


@mcp.tool(annotations=_SOLO_LECTURA)
def get_ambience(scene_id: int | None = None) -> dict:
    """Playlist y sonidos disponibles de una escena (por defecto la activa)."""
    return run_tool(
        "get_ambience", {"scene_id": scene_id},
        lambda: _tools_narration.get_ambience(scene_id=scene_id),
        scope=TOOL_SCOPES["get_ambience"])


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


@mcp.prompt(name="npc_voice")
def npc_voice_prompt(npc_id: int, situacion: str = "", audience: str = "dm") -> str:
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


# ------------------------------------------- auth HTTP y scopes (T4)
# Transporte HTTP: middleware ASGI propio sobre la app streamable de
# FastMCP. Bearer con comparación en tiempo constante; sin token en el
# entorno el servidor ni se construye (fail closed, ver main). Además de
# autenticar, inspecciona los `tools/call` JSON-RPC para denegar con 403
# las tools cuyo scope no esté concedido por TTRPG_MCP_SCOPES (en stdio
# esa misma comprobación la hace run_tool). El token nunca se loggea.

_MAX_CUERPO_INSPECCION = 2_000_000


async def _enviar_json(send, status: int, payload: dict,
                       extra_headers: dict | None = None) -> None:
    cuerpo = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = [(b"content-type", b"application/json"),
               (b"content-length", str(len(cuerpo)).encode("ascii"))]
    for clave, valor in (extra_headers or {}).items():
        headers.append((clave.lower().encode("latin-1"),
                        valor.encode("latin-1")))
    await send({"type": "http.response.start", "status": status,
                "headers": headers})
    await send({"type": "http.response.body", "body": cuerpo})


def _envoltura_http(code: str, message: str, details: dict | None = None) -> dict:
    return {"ok": False,
            "error": {"code": code, "message": message, "details": details or {}}}


async def _leer_body(receive) -> bytes:
    cuerpo = b""
    while True:
        mensaje = await receive()
        if mensaje.get("type") != "http.request":
            break
        cuerpo += mensaje.get("body", b"") or b""
        if not mensaje.get("more_body"):
            break
    return cuerpo


def _receive_replay(cuerpo: bytes, receive):
    entregado = False

    async def receive_replay():
        nonlocal entregado
        if not entregado:
            entregado = True
            return {"type": "http.request", "body": cuerpo, "more_body": False}
        return await receive()

    return receive_replay


class BearerScopesMiddleware:
    """ASGI: Bearer obligatorio + scope por tool en los `tools/call`."""

    def __init__(self, app, token: str):
        self.app = app
        self._token = token

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        cabeceras = {
            k.lower(): v for k, v in scope.get("headers") or []
        }
        auth = cabeceras.get(b"authorization", b"").decode("latin-1")
        presentado = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not presentado or not hmac.compare_digest(presentado, self._token):
            await _enviar_json(send, 401, _envoltura_http(
                "unauthorized", "Token Bearer ausente o inválido"),
                {"WWW-Authenticate": "Bearer"})
            return

        receive_delegado = receive
        if scope.get("method") == "POST":
            longitud = cabeceras.get(b"content-length", b"").decode("latin-1")
            try:
                tamano = int(longitud) if longitud.strip() else 0
            except ValueError:
                tamano = 0
            if tamano <= _MAX_CUERPO_INSPECCION:
                cuerpo = await _leer_body(receive)
                requerido = self._scope_de_llamada(cuerpo)
                if requerido is not None and not _audit.tiene_scope(
                        _audit.configured_scopes(), requerido):
                    await _enviar_json(send, 403, _envoltura_http(
                        "forbidden",
                        f"Scope insuficiente: se requiere '{requerido}'",
                        {"required_scope": requerido,
                         "configured_scopes": sorted(_audit.configured_scopes()),
                         "http_status": 403}))
                    return
                receive_delegado = _receive_replay(cuerpo, receive)

        request_id = cabeceras.get(
            b"x-request-id", b"").decode("latin-1").strip() or uuid.uuid4().hex
        cliente_host = scope.get("client") or ("", 0)
        cliente = cabeceras.get(
            b"user-agent", b"").decode("latin-1").strip()[:120] \
            or f"{cliente_host[0]}:{cliente_host[1]}"
        tokens_ctx = _audit.fijar_contexto(request_id, cliente)
        try:
            await self.app(scope, receive_delegado, send)
        finally:
            _audit.limpiar_contexto(tokens_ctx)

    @staticmethod
    def _scope_de_llamada(cuerpo: bytes) -> str | None:
        """Scope exigido si el cuerpo es un tools/call; None en otro caso."""
        if not cuerpo:
            return None
        try:
            peticion = json.loads(cuerpo.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(peticion, dict) or peticion.get("method") != "tools/call":
            return None
        params = peticion.get("params") or {}
        nombre = params.get("name") if isinstance(params, dict) else None
        return TOOL_SCOPES.get(str(nombre or ""), "read")


_app_http_cache = None


def build_http_app():
    """App HTTP (una sola por proceso: el session manager es run-once).

    Exige `TTRPG_MCP_TOKEN` en el entorno; sin él levanta `ValueError`
    (fail closed) en vez de servir abierto.
    """
    global _app_http_cache
    if _app_http_cache is not None:
        return _app_http_cache
    token = (os.environ.get("TTRPG_MCP_TOKEN") or "").strip()
    if not token:
        raise ValueError(
            "TTRPG_MCP_TOKEN es obligatorio para el transporte HTTP")
    _app_http_cache = BearerScopesMiddleware(
        mcp.streamable_http_app(), token)
    return _app_http_cache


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

    if args.http and not (os.environ.get("TTRPG_MCP_TOKEN") or "").strip():
        # Fail closed: sin token el HTTP no arranca abierto jamás.
        parser.error(
            "TTRPG_MCP_TOKEN es obligatorio para --http: define un token "
            "Bearer (TTRPG_MCP_SCOPES por defecto: read,write)")

    _configurar_logging()
    _ensure_db()
    logger.info("Base de datos lista: %s", DB_PATH)

    try:
        borradas = _audit.purge_expired_idempotency_keys()
        if borradas:
            logger.info("Claves de idempotencia caducadas purgadas: %s", borradas)
    except Exception:  # noqa: BLE001 - la purga nunca impide arrancar
        logger.warning("No se pudieron purgar las claves de idempotencia",
                       exc_info=True)

    if os.environ.get("TTRPG_MCP_SEED") == "1":
        from seeds import seed_all

        with Session(engine) as session:
            seed_all(session)
        logger.info("Sembrado ejecutado (TTRPG_MCP_SEED=1)")

    if args.http:
        import uvicorn

        mcp.settings.host = args.host
        mcp.settings.port = args.port
        logger.info(
            "MCP por HTTP streamable en http://%s:%s/mcp "
            "(Bearer requerido, scopes=%s)",
            args.host, args.port,
            ",".join(sorted(_audit.configured_scopes())))
        uvicorn.run(build_http_app(), host=args.host, port=args.port,
                    log_level="info")
    else:
        logger.info("MCP por stdio (stdout reservado a JSON-RPC)")
        mcp.run(transport="stdio")


__all__ = [
    "VERSION", "mcp", "health", "get_context_pack", "main",
    "TOOL_SCOPES", "build_http_app", "run_tool",
    "list_characters", "get_character", "list_npcs", "get_npc",
    "list_scenes", "get_scene", "get_active_scene", "get_rules",
    "list_sounds", "list_saves", "get_events", "search_library",
    "dm_system", "session_recap", "npc_voice", "scene_brief", "safety_tools",
    "roll_dice", "activate_scene", "add_token", "move_token", "remove_token",
    "set_light", "play_sound", "set_hp", "add_dm_note", "generate_npc_text",
    "search_minis", "get_mini", "get_mini_dataset", "get_minibase_status",
    "link_mini", "publish_table_state",
    "create_campaign", "list_campaigns", "start_session", "end_session",
    "get_recap", "list_sessions", "narrate_scene", "npc_voice",
    "set_ambience", "get_ambience",
]
