"""Entrypoint del servidor MCP de TTRPG-Assistant.

Uso:

    python api/mcp_server.py                 # stdio (defecto)
    cd api && python mcp_server.py           # ídem
    python api/mcp_server.py --http          # HTTP streamable, loopback:8101

Por qué este rodeo de imports: nuestro paquete `api/mcp/` colisiona en
nombre con el SDK `mcp`. Si `api/` encabeza `sys.path` (el directorio del
script va primero), `from mcp.server.fastmcp import FastMCP` importaría
nuestro paquete en vez del SDK. Por eso aquí, y solo aquí:

1. Se retira temporalmente `api/` de `sys.path` y se precarga el SDK
   (`mcp.server.fastmcp`), que queda en `sys.modules`.
2. Se restaura `sys.path` y se carga `api/mcp/server.py` por ruta de
   fichero con un nombre privado; dentro, sus imports del SDK ya resuelven
   contra `sys.modules` y los imports locales (`context_pack`, `db`)
   contra `api/`.

Los tests importan las funciones desde este módulo (`import mcp_server`),
que reexporta `health`, `get_context_pack`, `mcp` y `main`.

stdout es el canal JSON-RPC en modo stdio: este fichero no escribe en
stdout; los logs van a stderr (configurados en `mcp/server.py:main`).
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

API_DIR = Path(__file__).resolve().parent


def _cargar_modulo_servidor():
    def _es_api_dir(entrada: str) -> bool:
        try:
            return Path(entrada or ".").resolve() == API_DIR
        except OSError:
            return False

    ruta_guardada = list(sys.path)
    sys.path[:] = [e for e in ruta_guardada if not _es_api_dir(e)]
    try:
        import mcp.server.fastmcp  # noqa: F401  (precarga del SDK)
    finally:
        sys.path[:] = ruta_guardada

    nombre = "ttrpg_mcp_server_impl"
    spec = importlib.util.spec_from_file_location(
        nombre, API_DIR / "mcp" / "server.py")
    if spec is None or spec.loader is None:  # pragma: no cover - defensivo
        raise ImportError("No se pudo cargar api/mcp/server.py")
    modulo = importlib.util.module_from_spec(spec)
    sys.modules[nombre] = modulo
    spec.loader.exec_module(modulo)
    return modulo


_impl = _cargar_modulo_servidor()

VERSION = _impl.VERSION
mcp = _impl.mcp
health = _impl.health
get_context_pack = _impl.get_context_pack

# Tools/resources/prompts de T3 registrados en server.py; la lógica plana
# vive en el módulo tools_read (accesible para tests como `mcp_server.tools_read`).
tools_read = _impl._tools_read
audit = _impl._audit
tools_write = _impl._tools_write
tools_minibase = _impl._tools_minibase
tools_campaign = _impl._tools_campaign
tools_narration = _impl._tools_narration
minibase_client = _impl._minibase_client_mod
run_tool = _impl.run_tool
build_http_app = _impl.build_http_app
for _nombre in (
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
):
    globals()[_nombre] = getattr(_impl, _nombre)


def main(argv: list[str] | None = None) -> None:
    _impl.main(argv)


if __name__ == "__main__":
    main()
