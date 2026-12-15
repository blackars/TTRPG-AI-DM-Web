"""Tools MCP del puente MiniBase (T6): buscar, leer, enlazar y publicar.

Funciones planas (sin decoradores) sobre `mcp/minibase_client.py`; el
registro, scopes y auditoría los aporta `server.py` + `run_tool`.
Degradación elegante: sin MiniBase configurado responden
`{ok: false, configured: false, ...}`; si MiniBase no responde,
`{ok: false, configured: true, error: "..."}` — el MCP nunca se cae ni
bloquea su arranque por la dependencia externa. Solo un 404 de ficha se
traduce a error `not_found` del contrato de tools.
"""
from __future__ import annotations

import sys
from pathlib import Path

from sqlmodel import Session, select

import actions
from db import engine
from events import emit
from models import MiniLink, Scene

# --- Hermanos ya cargados por server.py (misma instancia de cliente) ----------
def _hermano(nombre_privado: str, nombre_archivo: str, relativo: str):
    existente = sys.modules.get(nombre_privado) or sys.modules.get(f"mcp.{relativo}")
    if existente is not None:
        return existente
    if __package__:
        try:
            import importlib

            modulo = importlib.import_module(f".{relativo}", __package__)
            sys.modules[nombre_privado] = modulo
            return modulo
        except ImportError:
            pass
    import importlib.util

    ruta = Path(__file__).resolve().parent / nombre_archivo
    spec = importlib.util.spec_from_file_location(nombre_privado, ruta)
    if spec is None or spec.loader is None:  # pragma: no cover - defensivo
        raise ImportError(f"No se pudo cargar {ruta}") from None
    modulo = importlib.util.module_from_spec(spec)
    sys.modules[nombre_privado] = modulo
    spec.loader.exec_module(modulo)
    return modulo


_cliente_mod = _hermano(
    "ttrpg_mcp_minibase_client", "minibase_client.py", "minibase_client")
_tools_read = _hermano("ttrpg_mcp_tools_read", "tools_read.py", "tools_read")
_tools_write = _hermano("ttrpg_mcp_tools_write", "tools_write.py", "tools_write")
ReadToolError = _tools_read.ReadToolError
get_minibase_client = _cliente_mod.get_minibase_client


def _invalida(campo: str, mensaje: str) -> ReadToolError:
    return ReadToolError("invalid_input", mensaje, {"campo": campo})


def _mini_id(valor: object) -> str:
    if isinstance(valor, bool) or valor is None:
        raise _invalida("mini_id", "'mini_id' es obligatorio")
    texto = str(valor).strip()
    if not texto:
        raise _invalida("mini_id", "'mini_id' no puede estar vacío")
    if "/" in texto or "\\" in texto or len(texto) > 200:
        raise _invalida("mini_id", "'mini_id' no es válido")
    return texto


def _mapear_error(resultado: dict, recurso: str, identificador: str):
    """404 -> not_found; resto de fallos -> degradado {ok:false,...}."""
    if resultado.get("status") == 404:
        raise ReadToolError(
            "not_found", f"{recurso} {identificador} no existe en MiniBase",
            {"recurso": recurso, "id": identificador})
    return {
        "ok": False,
        "configured": bool(resultado.get("configured")),
        "error": resultado.get("error") or "MiniBase no disponible",
        "status": resultado.get("status"),
    }


# ---------------------------------------------------------------------- tools
def search_minis(query="", limit: int = 12) -> dict:
    if not isinstance(query, str):
        raise _invalida("query", "'query' debe ser texto")
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise _invalida("limit", "'limit' debe ser un entero")
    limite = max(1, min(50, limit))
    resultado = get_minibase_client().search(query.strip(), limit=limite)
    if not resultado.get("ok"):
        return {**_mapear_error(resultado, "La búsqueda", query.strip()),
                "items": [], "total": 0}
    return resultado


def get_mini(mini_id) -> dict:
    mid = _mini_id(mini_id)
    resultado = get_minibase_client().dataset(mid)
    if not resultado.get("ok"):
        return _mapear_error(resultado, "La miniatura", mid)
    dataset = resultado["dataset"]
    ficha = dataset["ficha"]
    return {
        "ok": True,
        "configured": True,
        "mini": ficha,
        "ficha": ficha,
        "lore": ficha.get("historia") or ficha.get("lore") or "",
        "imagenes": dataset["imagenes"],
        "ia": dataset["ia"],
        "universo": dataset["universo"],
        "facciones": dataset["facciones"],
        "embedding_presente": dataset["embedding_presente"],
        "mode": dataset["mode"],
    }


def get_mini_dataset(mini_id) -> dict:
    mid = _mini_id(mini_id)
    resultado = get_minibase_client().dataset(mid)
    if not resultado.get("ok"):
        return _mapear_error(resultado, "La miniatura", mid)
    return {"ok": True, "configured": True,
            "dataset": resultado["dataset"]}


def link_mini(mini_id, destino: str = "token", scene_id=None,
              character_id=None, section_id=None, nombre=None, emoji=None,
              idempotency_key: str | None = None) -> dict:
    mid = _mini_id(mini_id)
    if destino not in ("token", "item"):
        raise _invalida("destino", "'destino' debe ser 'token' o 'item'")
    _tools_read.ensure_db()
    with Session(engine) as session:
        try:
            resultado = actions.ejecutar(
                "link_minibase_mini", session, mini_id=mid, destino=destino,
                scene_id=scene_id, character_id=character_id,
                section_id=section_id, nombre=nombre, emoji=emoji)
        except actions.AccionError as exc:
            raise ReadToolError(exc.code, exc.message, exc.details) from None
    return _tools_write._con_request_id(resultado)


def publish_table_state(idempotency_key: str | None = None) -> dict:
    """Publica el estado de la escena activa en MiniBase (best-effort)."""
    _tools_read.ensure_db()
    cliente = get_minibase_client()
    with Session(engine) as session:
        activa = session.exec(
            select(Scene).where(Scene.activo == True)).first()  # noqa: E712
        if activa is None:
            return {
                "ok": False,
                "configured": cliente.configured,
                "error": "No hay escena activa que publicar",
                "status": None,
            }
        from modules.minibase import _table_state

        estado_tablero = _table_state(session)
        if not cliente.configured:
            return {
                "ok": False,
                "configured": False,
                "error": "MINIBASE_URL no configurada",
                "status": None,
                "enviado": estado_tablero,
            }
        resultado = cliente.publish_table_state(estado_tablero)
        salida = {
            "ok": bool(resultado.get("ok")),
            "configured": True,
            "status": resultado.get("status"),
            "detalle": resultado.get("detalle", ""),
            "enviado": estado_tablero,
            "error": resultado.get("error"),
            "escena": {"id": activa.id, "nombre": activa.nombre},
        }
        if salida["ok"]:
            emit(session, "minibase", "estado_publicado", {
                "escena": activa.nombre,
                "scene_id": activa.id,
                "tokens": len(estado_tablero.get("tokens") or []),
            })
        return _tools_write._con_request_id(salida)


def get_minibase_status() -> dict:
    _tools_read.ensure_db()
    cliente = get_minibase_client()
    with Session(engine) as session:
        enlaces = session.exec(
            select(MiniLink).order_by(MiniLink.id.desc()).limit(50)).all()
        total = len(session.exec(select(MiniLink)).all())
        lista = [{
            "id": e.id, "external_key": e.external_key, "kind": e.kind,
            "local_ref": e.local_ref, "nombre": e.nombre, "ts": e.ts,
        } for e in enlaces]
    ultima = None
    if cliente.configured:
        salud = cliente.health()
        ultima = cliente.ultima_comprobacion or {
            "ok": bool(salud.get("ok")), "status": salud.get("status")}
    return {
        "configured": cliente.configured,
        "configurado": cliente.configured,
        "transporte": cliente.transport,
        "token_presente": bool(cliente.token),
        "enlaces": lista,
        "total_enlaces": total,
        "ultima_comprobacion": ultima,
    }


__all__ = [
    "search_minis", "get_mini", "get_mini_dataset", "link_mini",
    "publish_table_state", "get_minibase_status",
]
