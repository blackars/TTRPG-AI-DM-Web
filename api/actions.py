"""Registro único de acciones de la mesa (T5).

Asistente IA y servidor MCP comparten esta fuente: nombre, descripción,
campos, scope, si es destructiva y handler. `ACCIONES_PERMITIDAS` del
asistente se deriva de aquí (`acciones_asistente()`), así whitelist y
tools MCP no pueden derivar una de otra.

Los handlers reutilizan los handlers de los módulos HTTP con una
`Session` (sin requests HTTP internos): esas funciones ya hacen commit y
emiten el evento de dominio. Los `HTTPException` de los módulos se
traducen aquí a `AccionError(code, message, details)` con los códigos del
contrato MCP (`invalid_input`, `not_found`, `forbidden`, `conflict`,
`unavailable`); `mcp/tools_write.py` los convierte a `ReadToolError`.

`link_minibase_mini` (T6) se expone como tool MCP `link_mini` y enlaza
vía el servicio `importar_mini` de `modules/minibase.py`.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from fastapi import HTTPException
from sqlmodel import Session, select

from models import Character, Scene, SoundAsset
from serializers import sound_dict
from utils import loads

_CODIGOS_HTTP = {400: "invalid_input", 403: "forbidden",
                 404: "not_found", 409: "conflict"}


class AccionError(Exception):
    """Error esperado de una acción, con código del contrato MCP."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def _convertir_http(exc: HTTPException) -> AccionError:
    code = _CODIGOS_HTTP.get(exc.status_code, "unavailable")
    mensaje = exc.detail if isinstance(exc.detail, str) else "La acción no se pudo completar"
    return AccionError(code, mensaje, {"http_status": exc.status_code})


@dataclass(frozen=True)
class Accion:
    nombre: str
    descripcion: str
    campos: dict[str, type]
    handler: Callable[..., dict]
    scope: str = "write"
    destructive: bool = False
    exponer_asistente: bool = False
    mcp_tool: str | None = None


# ------------------------------------------------------------------- helpers
def _escena_destino(session: Session, scene_id: int | None) -> Scene:
    if scene_id is None:
        activa = session.exec(select(Scene).where(Scene.activo == True)).first()  # noqa: E712
        if activa is None:
            raise AccionError(
                "conflict", "No hay ninguna escena activa",
                {"recurso": "escena_activa"})
        return activa
    escena = session.get(Scene, int(scene_id))
    if escena is None:
        raise AccionError(
            "not_found", f"La escena {scene_id} no existe",
            {"recurso": "escena", "id": scene_id})
    return escena


def _escena_de_estado(estado: dict, scene_id: int) -> dict:
    for escena in estado.get("escenas", []):
        if escena.get("id") == scene_id:
            return escena
    return estado.get("activa") or {}


def _token_en(escena_dict: dict, token_id: str | None = None) -> dict | None:
    tokens = escena_dict.get("tokens") or []
    if token_id is not None:
        return next((t for t in tokens if t.get("id") == token_id), None)
    return tokens[-1] if tokens else None


# ------------------------------------------------------------------ handlers
def _h_tirar_dado(session: Session, *, expr: str = "", razon: str = "",
                  personaje: str = "", **_kw) -> dict:
    from modules.dice import TirarIn, _tirar

    return _tirar(
        TirarIn(action="tirar", expr=expr, razon=razon, personaje=personaje),
        session)


def _h_activar_escena(session: Session, *, id: int | None = None,
                      scene_id: int | None = None, nombre: str = "",
                      **_kw) -> dict:
    from modules.scenes import EscenaAccion, accion_escenarios

    destino = id if id is not None else scene_id
    if destino is None:
        if not nombre:
            raise AccionError(
                "invalid_input", "Falta el id o el nombre de la escena",
                {"campo": "scene_id"})
        buscado = nombre.strip().lower()
        escenas = session.exec(select(Scene).order_by(Scene.id)).all()
        encontrada = (
            next((e for e in escenas if e.nombre.lower() == buscado), None)
            or next((e for e in escenas if buscado in e.nombre.lower()), None))
        if encontrada is None:
            raise AccionError(
                "not_found", f"No existe ninguna escena llamada «{nombre}»",
                {"recurso": "escena", "nombre": nombre})
        destino = int(encontrada.id)
    estado = accion_escenarios(
        EscenaAccion(action="activar", id=int(destino)), session)
    activa = estado.get("activa") or {}
    return {"escena_activa": activa, "scene": activa, "activa": activa}


def _h_play_sound(session: Session, *, id: int | None = None,
                  sound_id: int | None = None, volume: float | None = None,
                  loop: bool | None = None,
                  scene_id: int | None = None, **_kw) -> dict:
    from modules.sounds import SonidoAccion, accion_sonido

    sid = sound_id if sound_id is not None else id
    if sid is None:
        raise AccionError("invalid_input", "Falta el sonido (sound_id)",
                          {"campo": "sound_id"})
    sonido = session.get(SoundAsset, int(sid))
    if sonido is None:
        raise AccionError("not_found", f"El sonido {sid} no existe",
                          {"recurso": "sonido", "id": sid})
    if volume is not None or loop is not None:
        if volume is not None:
            sonido.volumen = max(0.0, min(1.0, float(volume)))
        if loop is not None:
            sonido.loop = bool(loop)
        session.add(sonido)
        session.commit()
        session.refresh(sonido)
    escena_destino = _escena_destino(session, scene_id)
    accion_sonido(SonidoAccion(
        action="asignar_escena", id=int(sid),
        scene_id=int(escena_destino.id), activo=True), session)
    # Ojo: el estado del módulo devuelve la escena *activa*; la playlist
    # que importa aquí es la de la escena destino (puede no ser la activa).
    playlist = [int(i) for i in loads(escena_destino.playlist_json, [])
                if isinstance(i, int)]
    return {
        "sound": sound_dict(sonido),
        "playlist": playlist,
        "escena_activa": {"id": escena_destino.id,
                          "nombre": escena_destino.nombre},
        "aviso": ("Sonido añadido a la playlist de la escena activa; la "
                  "reproducción en el navegador depende del frontend y "
                  "esta tool no la promete."),
    }


def _h_anadir_item(session: Session, *, section_id: int | None = None,
                   nombre: str = "", qty: int = 1, icono: str = "📦",
                   **_kw) -> dict:
    from modules.inventory import InventarioAccion, accion_inventario

    estado = accion_inventario(InventarioAccion(
        action="crear_item", section_id=section_id, nombre=nombre,
        qty=max(1, int(qty or 1)), icono=icono), session)
    creado = None
    for personaje in estado.get("personajes", []):
        for seccion in personaje.get("secciones", []):
            if seccion.get("id") == section_id and seccion.get("items"):
                creado = seccion["items"][-1]
    return {"item": creado, "inventario": estado}


def _h_cambiar_hp(session: Session, *, character_id: int | None = None,
                  id: int | None = None, hp: int | None = None,
                  **_kw) -> dict:
    from modules.characters import PersonajeAccion, accion_personajes

    cid = character_id if character_id is not None else id
    if cid is None or hp is None:
        raise AccionError(
            "invalid_input", "Faltan character_id o hp",
            {"campo": "character_id" if cid is None else "hp"})
    estado = accion_personajes(
        PersonajeAccion(action="editar", id=int(cid), hp=int(hp)), session)
    personaje = next(
        (p for p in estado.get("personajes", []) if p.get("id") == int(cid)),
        None)
    return {"personaje": personaje, "hp": (personaje or {}).get("hp")}


def _h_crear_nota(session: Session, *, texto: str = "", text: str = "",
                  **_kw) -> dict:
    from modules.core import NotasAccion, _notas, accion_notas

    nuevo_texto = (texto or text or "").strip()
    if not nuevo_texto:
        raise AccionError("invalid_input", "La nota está vacía",
                          {"campo": "text"})
    actual = (_notas(session).get("texto") or "").strip()
    combinado = f"{actual}\n\n- {nuevo_texto}" if actual else f"- {nuevo_texto}"
    guardado = accion_notas(
        NotasAccion(action="guardar", texto=combinado), session)
    return {"texto": combinado, "ts": guardado.get("ts"),
            "longitud": len(combinado)}


def _h_redactar_npc(session: Session, *, npc_id: int | None = None,
                    situacion: str = "", situation: str = "", **_kw) -> dict:
    from modules.assistant import NpcTextoIn, texto_npc

    if npc_id is None:
        raise AccionError("invalid_input", "Falta npc_id",
                          {"campo": "npc_id"})
    return texto_npc(
        NpcTextoIn(npc_id=int(npc_id),
                   situacion=(situacion or situation or "")[:2000]),
        session)


def _h_agregar_token(session: Session, *, scene_id: int | None = None,
                     name: str = "", nombre: str = "", emoji: str = "🔷",
                     x: int = 6, y: int = 4, character_id: int | None = None,
                     color: str | None = None, **_kw) -> dict:
    from modules.scenes import EscenaAccion, accion_escenarios

    escena = _escena_destino(session, scene_id)
    if character_id is not None and session.get(Character, int(character_id)) is None:
        raise AccionError(
            "not_found", f"El personaje {character_id} no existe",
            {"recurso": "personaje", "id": character_id})
    estado = accion_escenarios(EscenaAccion(
        action="agregar_token", scene_id=int(escena.id),
        token_nombre=name or nombre, emoji=emoji, x=x, y=y,
        color=color, character_id=character_id), session)
    escena_dict = _escena_de_estado(estado, int(escena.id))
    return {"token": _token_en(escena_dict),
            "scene": {"id": escena.id, "nombre": escena.nombre}}


def _h_mover_token(session: Session, *, scene_id: int | None = None,
                   token_id: str | None = None, x: int | None = None,
                   y: int | None = None, **_kw) -> dict:
    from modules.scenes import EscenaAccion, accion_escenarios

    escena = _escena_destino(session, scene_id)
    previo = _token_en({"tokens": loads(escena.tokens_json, [])}, token_id)
    if previo is None:
        raise AccionError("not_found", "Token no encontrado en la escena",
                          {"recurso": "token", "id": token_id})
    estado = accion_escenarios(EscenaAccion(
        action="mover_token", scene_id=int(escena.id), token_id=token_id,
        x=x, y=y), session)
    escena_dict = _escena_de_estado(estado, int(escena.id))
    return {"token": _token_en(escena_dict, token_id),
            "scene": {"id": escena.id, "nombre": escena.nombre}}


def _h_borrar_token(session: Session, *, scene_id: int | None = None,
                    token_id: str | None = None, confirm: bool = False,
                    **_kw) -> dict:
    from modules.scenes import EscenaAccion, accion_escenarios

    escena = _escena_destino(session, scene_id)
    actual = _token_en({"tokens": loads(escena.tokens_json, [])}, token_id)
    if actual is None:
        raise AccionError("not_found", "Token no encontrado en la escena",
                          {"recurso": "token", "id": token_id})
    base = {"token": actual,
            "scene": {"id": escena.id, "nombre": escena.nombre}}
    if not confirm:
        return {**base, "dry_run": True, "confirm_required": True}
    accion_escenarios(EscenaAccion(
        action="borrar_token", scene_id=int(escena.id),
        token_id=token_id), session)
    return {**base, "dry_run": False, "borrado": True}


def _h_set_light(session: Session, *, scene_id: int | None = None,
                 color: str | None = None, opacity: float | None = None,
                 **_kw) -> dict:
    from modules.scenes import EscenaAccion, accion_escenarios

    escena = _escena_destino(session, scene_id)
    estado = accion_escenarios(EscenaAccion(
        action="set_light", scene_id=int(escena.id), color=color,
        opacity=opacity), session)
    escena_dict = _escena_de_estado(estado, int(escena.id))
    return {"light": escena_dict.get("light"),
            "scene": {"id": escena.id, "nombre": escena.nombre}}


def _h_link_minibase_mini(session: Session, *, mini_id=None,
                          destino: str = "token", scene_id: int | None = None,
                          character_id: int | None = None,
                          section_id: int | None = None,
                          nombre: str | None = None,
                          emoji: str | None = None,
                          mini: dict | None = None, **_kw) -> dict:
    """Enlaza una mini de MiniBase como token o item (T6, vía el servicio HTTP)."""
    from modules.minibase import importar_mini, obtener_mini_para_enlace

    if mini_id is None:
        raise AccionError("invalid_input", "Falta mini_id",
                          {"campo": "mini_id"})
    if destino not in ("token", "item"):
        raise AccionError(
            "invalid_input", "destino debe ser 'token' o 'item'",
            {"campo": "destino"})
    payload = dict(mini or {})
    if not payload:
        # Best-effort: si MiniBase está configurado, rellenamos nombre/lore
        # desde su ficha; si no responde, el enlace sigue con lo aportado.
        payload = obtener_mini_para_enlace(mini_id)
    if payload and payload.get("id") is None:
        payload["id"] = mini_id
    ref = importar_mini(
        session, mini=payload, mini_id=mini_id, destino=destino,
        character_id=character_id, section_id=section_id, nombre=nombre,
        emoji=emoji, scene_id=scene_id)
    return {
        "enlace": ref,
        "local_ref": ref,
        "mini_id": mini_id,
        "destino": destino,
        "nombre": payload.get("nombre") or nombre or f"Mini {mini_id}",
    }


# ------------------------------------------------------------------ registro
# whitelist del asistente en este orden (contrato de /api/modules/asistente/state)
REGISTRO: dict[str, Accion] = {
    "tirar_dado": Accion(
        "tirar_dado", "Tira dados (NdX±M) en el motor autoritativo.",
        {"expr": str, "razon": str, "personaje": str},
        _h_tirar_dado, exponer_asistente=True, mcp_tool="roll_dice"),
    "activar_escena": Accion(
        "activar_escena", "Activa una escena existente por id o nombre.",
        {"id": int, "nombre": str},
        _h_activar_escena, exponer_asistente=True, mcp_tool="activate_scene"),
    "play_sound": Accion(
        "play_sound", "Reproduce un sonido de la biblioteca por id.",
        {"id": int},
        _h_play_sound, exponer_asistente=True, mcp_tool="play_sound"),
    "anadir_item": Accion(
        "anadir_item", "Añade un item real a una sección del inventario.",
        {"section_id": int, "nombre": str, "qty": int, "icono": str},
        _h_anadir_item, exponer_asistente=True),
    "cambiar_hp": Accion(
        "cambiar_hp", "Cambia los HP actuales de un personaje o criatura.",
        {"character_id": int, "hp": int},
        _h_cambiar_hp, exponer_asistente=True, mcp_tool="set_hp"),
    "crear_nota": Accion(
        "crear_nota", "Añade una nota a las notas del DM.",
        {"texto": str},
        _h_crear_nota, exponer_asistente=True, mcp_tool="add_dm_note"),
    "redactar_npc": Accion(
        "redactar_npc", "Redacta un texto breve para un NPC existente.",
        {"npc_id": int, "situacion": str},
        _h_redactar_npc, exponer_asistente=True, mcp_tool="generate_npc_text"),
    # Herramientas MCP de escritura (T5). Mismos handlers que arriba cuando
    # la operación coincide; tokens/luz reutilizan el módulo de escenarios.
    "roll_dice": Accion(
        "roll_dice", "Tira dados con el motor autoritativo y guarda la tirada.",
        {"expr": str, "reason": str, "character": str},
        _h_tirar_dado, mcp_tool="roll_dice"),
    "activate_scene": Accion(
        "activate_scene", "Activa una escena existente por id.",
        {"scene_id": int}, _h_activar_escena, mcp_tool="activate_scene"),
    "add_token": Accion(
        "add_token", "Añade un token a una escena (por defecto, la activa).",
        {"scene_id": int, "name": str, "emoji": str, "x": int, "y": int,
         "character_id": int, "color": str},
        _h_agregar_token, mcp_tool="add_token"),
    "move_token": Accion(
        "move_token", "Mueve un token dentro de una escena.",
        {"scene_id": int, "token_id": str, "x": int, "y": int},
        _h_mover_token, mcp_tool="move_token"),
    "remove_token": Accion(
        "remove_token",
        "Borra un token; sin confirm=True solo devuelve el dry_run.",
        {"scene_id": int, "token_id": str, "confirm": bool},
        _h_borrar_token, destructive=True, mcp_tool="remove_token"),
    "set_light": Accion(
        "set_light", "Ajusta color/opacidad de la luz ambiental de una escena.",
        {"scene_id": int, "color": str, "opacity": float},
        _h_set_light, mcp_tool="set_light"),
    "set_hp": Accion(
        "set_hp", "Cambia los HP de un personaje/criatura (clamp 0..hp_max).",
        {"character_id": int, "hp": int},
        _h_cambiar_hp, mcp_tool="set_hp"),
    "add_dm_note": Accion(
        "add_dm_note", "Añade una línea al cuaderno de notas del DM.",
        {"text": str}, _h_crear_nota, mcp_tool="add_dm_note"),
    "generate_npc_text": Accion(
        "generate_npc_text", "Genera el diálogo de un NPC con voz y tono.",
        {"npc_id": int, "situation": str},
        _h_redactar_npc, mcp_tool="generate_npc_text"),
    "link_minibase_mini": Accion(
        "link_minibase_mini",
        "Vincula un mini de MiniBase como token/item (tool MCP: link_mini).",
        {"mini_id": str, "destino": str, "scene_id": int,
         "character_id": int, "section_id": int, "nombre": str,
         "emoji": str},
        _h_link_minibase_mini, mcp_tool="link_mini"),
}

# Alias cómodo (mismo registro, para quien busque el nombre habitual).
ACCIONES = REGISTRO


def acciones_asistente() -> dict[str, dict[str, Any]]:
    """Whitelist del asistente derivada del registro (contrato intacto)."""
    return {
        nombre: {"descripcion": accion.descripcion, "campos": dict(accion.campos)}
        for nombre, accion in REGISTRO.items() if accion.exponer_asistente
    }


def obtener_accion(nombre: str) -> Accion:
    accion = REGISTRO.get(nombre)
    if accion is None:
        raise AccionError("not_found", f"Acción desconocida: {nombre}",
                          {"accion": nombre})
    return accion


def ejecutar(nombre_accion: str, session: Session, **kwargs: Any) -> dict:
    """Ejecuta la acción registrada; traduce HTTPException a AccionError."""
    accion = obtener_accion(nombre_accion)
    try:
        return accion.handler(session, **kwargs)
    except HTTPException as exc:
        raise _convertir_http(exc) from exc
    except OverflowError as exc:
        raise AccionError(
            "invalid_input", "Un valor de la acción está fuera de rango") from exc


__all__ = [
    "Accion", "AccionError", "REGISTRO", "ACCIONES",
    "acciones_asistente", "obtener_accion", "ejecutar",
]
