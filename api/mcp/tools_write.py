"""Tools MCP de escritura (T5): lógica plana sobre el registro de acciones.

Cada función valida rangos/límites, abre su `Session`, ejecuta la acción
de `api/actions.py` (que reutiliza los handlers de los módulos: commit +
evento de dominio) y devuelve el estado actualizado con `request_id`.
El scope (`write`), la auditoría, la idempotencia y la normalización de
errores los aporta `run_tool` de `mcp/audit.py` (ver `server.py`).

`link_minibase_mini` queda como hueco registrado para T6 (sin tool MCP
todavía): su handler responde `unavailable`.
"""
from __future__ import annotations

import re
import uuid
from pathlib import Path

from sqlmodel import Session

import actions
from db import engine, init_db

# --- Mismo ReadToolError / contexto que tools_read y audit (una sola clase) --
def _cargar_hermano(nombre_archivo: str, nombre_privado: str):
    import importlib
    import importlib.util
    import sys

    existente = sys.modules.get(nombre_privado) or sys.modules.get(
        f"mcp.{Path(nombre_archivo).stem}")
    if existente is not None:
        return existente
    if __package__:
        try:
            modulo = importlib.import_module(
                f".{Path(nombre_archivo).stem}", __package__)
            sys.modules[nombre_privado] = modulo
            return modulo
        except ImportError:
            pass
    ruta = Path(__file__).resolve().parent / nombre_archivo
    spec = importlib.util.spec_from_file_location(nombre_privado, ruta)
    if spec is None or spec.loader is None:  # pragma: no cover - defensivo
        raise ImportError(f"No se pudo cargar {ruta}") from None
    modulo = importlib.util.module_from_spec(spec)
    sys.modules[nombre_privado] = modulo
    spec.loader.exec_module(modulo)
    return modulo


_tools_read = _cargar_hermano("tools_read.py", "ttrpg_mcp_tools_read")
_audit_mod = _cargar_hermano("audit.py", "ttrpg_mcp_audit")
ReadToolError = _tools_read.ReadToolError

_DB_READY = False


def ensure_db() -> None:
    global _DB_READY
    if not _DB_READY:
        init_db()
        _DB_READY = True


# ------------------------------------------------------------------ validación
def _invalida(campo: str, mensaje: str) -> ReadToolError:
    return ReadToolError("invalid_input", mensaje, {"campo": campo})


def _texto(valor: object, campo: str, maximo: int, *, requerido: bool = True) -> str:
    if valor is None:
        if requerido:
            raise _invalida(campo, f"'{campo}' es obligatorio")
        return ""
    if not isinstance(valor, str):
        raise _invalida(campo, f"'{campo}' debe ser texto")
    limpio = valor.strip()
    if requerido and not limpio:
        raise _invalida(campo, f"'{campo}' no puede estar vacío")
    if len(valor) > maximo:
        raise _invalida(
            campo, f"'{campo}' supera el máximo de {maximo} caracteres")
    return limpio if requerido else valor


def _entero(valor: object, campo: str, minimo: int, maximo: int) -> int:
    if isinstance(valor, bool) or not isinstance(valor, int):
        raise _invalida(campo, f"'{campo}' debe ser un entero")
    if not minimo <= valor <= maximo:
        raise _invalida(
            campo, f"'{campo}' debe estar entre {minimo} y {maximo}")
    return valor


def _id_opcional(valor: object, campo: str) -> int | None:
    if valor is None:
        return None
    return _entero(valor, campo, 1, 2**31 - 1)


def _con_request_id(resultado: dict) -> dict:
    if isinstance(resultado, dict) and "request_id" not in resultado:
        actual = ""
        try:
            actual = _audit_mod.REQUEST_ID_CTX.get()
        except Exception:  # noqa: BLE001
            actual = ""
        resultado = {**resultado,
                     "request_id": actual or uuid.uuid4().hex}
    return resultado


def _ejecutar(nombre_accion: str, **kwargs) -> dict:
    ensure_db()
    with Session(engine) as session:
        try:
            resultado = actions.ejecutar(nombre_accion, session, **kwargs)
        except actions.AccionError as exc:
            raise ReadToolError(exc.code, exc.message, exc.details) from None
    return _con_request_id(resultado)


_COLOR_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")


# ------------------------------------------------------------------------ tools
def roll_dice(expr, reason: str = "", character: str = "",
              idempotency_key: str | None = None) -> dict:
    expr_txt = _texto(expr, "expr", 100)
    # El motor autoritativo acota cantidad y caras, pero no el modificador:
    # un mod gigante desbordaría el INTEGER de SQLite al guardar la tirada.
    for numero in re.findall(r"\d+", expr_txt):
        if int(numero) > 1_000_000:
            raise _invalida(
                "expr", "Los números de la expresión superan el máximo permitido")
    razon = _texto(reason or "", "reason", 300, requerido=False)
    personaje = _texto(character or "", "character", 80, requerido=False)
    return _ejecutar("roll_dice", expr=expr_txt, razon=razon.strip(),
                     personaje=personaje.strip())


def activate_scene(scene_id, idempotency_key: str | None = None) -> dict:
    sid = _tools_read._validar_id(scene_id, "scene_id")
    return _ejecutar("activate_scene", scene_id=sid)


def add_token(name, scene_id: int | None = None, emoji: str = "🔷",
              x: int = 6, y: int = 4, character_id: int | None = None,
              color: str | None = None,
              idempotency_key: str | None = None) -> dict:
    nombre = _texto(name, "name", 60)
    icono = _texto(emoji or "🔷", "emoji", 12, requerido=False) or "🔷"
    coord_x = _entero(x, "x", 0, 200)
    coord_y = _entero(y, "y", 0, 200)
    sid = _id_opcional(scene_id, "scene_id")
    cid = _id_opcional(character_id, "character_id")
    if color is not None:
        color = _texto(color, "color", 32)
        if not _COLOR_HEX.match(color):
            raise _invalida("color", "'color' debe ser un hex #RRGGBB")
    return _ejecutar("add_token", name=nombre, scene_id=sid, emoji=icono,
                     x=coord_x, y=coord_y, character_id=cid, color=color)


def move_token(token_id, x, y, scene_id: int | None = None,
               idempotency_key: str | None = None) -> dict:
    tid = _texto(token_id, "token_id", 64)
    coord_x = _entero(x, "x", 0, 200)
    coord_y = _entero(y, "y", 0, 200)
    sid = _id_opcional(scene_id, "scene_id")
    return _ejecutar("move_token", scene_id=sid, token_id=tid,
                     x=coord_x, y=coord_y)


def remove_token(token_id, scene_id: int | None = None, confirm: bool = False,
                 idempotency_key: str | None = None) -> dict:
    """Sin confirm=True devuelve dry_run; con confirm borra y emite evento."""
    tid = _texto(token_id, "token_id", 64)
    if not isinstance(confirm, bool):
        raise _invalida("confirm", "'confirm' debe ser verdadero o falso")
    sid = _id_opcional(scene_id, "scene_id")
    return _ejecutar("remove_token", scene_id=sid, token_id=tid,
                     confirm=confirm)


def set_light(color=None, opacity=None, scene_id: int | None = None,
              idempotency_key: str | None = None) -> dict:
    if color is None and opacity is None:
        raise _invalida("color", "Indica al menos color u opacity")
    color_txt = None
    if color is not None:
        color_txt = _texto(color, "color", 32)
        if not _COLOR_HEX.match(color_txt):
            raise _invalida("color", "'color' debe ser un hex #RRGGBB")
    opacidad = None
    if opacity is not None:
        if isinstance(opacity, bool) or not isinstance(opacity, (int, float)):
            raise _invalida("opacity", "'opacity' debe ser un número")
        if not 0.0 <= float(opacity) <= 1.0:
            raise _invalida("opacity", "'opacity' debe estar entre 0 y 1")
        opacidad = float(opacity)
    sid = _id_opcional(scene_id, "scene_id")
    return _ejecutar("set_light", scene_id=sid, color=color_txt,
                     opacity=opacidad)


def play_sound(sound_id, volume=None, loop=None,
               idempotency_key: str | None = None) -> dict:
    """Añade el sonido a la playlist de la escena activa (no reproduce audio)."""
    sid = _tools_read._validar_id(sound_id, "sound_id")
    vol = None
    if volume is not None:
        if isinstance(volume, bool) or not isinstance(volume, (int, float)):
            raise _invalida("volume", "'volume' debe ser un número")
        if not 0.0 <= float(volume) <= 1.0:
            raise _invalida("volume", "'volume' debe estar entre 0 y 1")
        vol = float(volume)
    if loop is not None and not isinstance(loop, bool):
        raise _invalida("loop", "'loop' debe ser verdadero o falso")
    return _ejecutar("play_sound", sound_id=sid, volume=vol, loop=loop)


def set_hp(character_id, hp, idempotency_key: str | None = None) -> dict:
    cid = _tools_read._validar_id(character_id, "character_id")
    if isinstance(hp, bool) or not isinstance(hp, int):
        raise _invalida("hp", "'hp' debe ser un entero")
    # El clamp 0..hp_max lo aplica el handler del módulo de personajes.
    return _ejecutar("set_hp", character_id=cid, hp=hp)


def add_dm_note(text, idempotency_key: str | None = None) -> dict:
    nota = _texto(text, "text", 2000)
    return _ejecutar("add_dm_note", text=nota)


def generate_npc_text(npc_id, situation: str = "",
                      idempotency_key: str | None = None) -> dict:
    nid = _tools_read._validar_id(npc_id, "npc_id")
    situacion = _texto(situation or "", "situation", 2000, requerido=False)
    return _ejecutar("generate_npc_text", npc_id=nid,
                     situation=situacion.strip())


__all__ = [
    "ensure_db",
    "roll_dice", "activate_scene", "add_token", "move_token", "remove_token",
    "set_light", "play_sound", "set_hp", "add_dm_note", "generate_npc_text",
]
