"""Módulo Adapter MiniBase (M9): integración read-only opcional y no bloqueante.

Desde T6 el transporte/normalización vive en `api/mcp/minibase_client.py`
(cliente único compartido con el MCP); este módulo conserva el contrato
HTTP (`state`, `probar`, `buscar`, `importar`, `publicar_escena`) y la
lógica local de importación (`importar_mini`), que también usa la tool
MCP `link_mini` vía el registro de acciones.
"""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session, select

from db import get_session
from events import emit
from models import Character, InventoryItem, InventorySection, MiniLink, Scene
from utils import dumps, loads

router = APIRouter(tags=["minibase"])


def _cargar_cliente_minibase():
    """Importa el cliente compartido en proceso HTTP y en el MCP.

    En el proceso MCP `sys.modules['mcp']` es el SDK (el paquete
    `api/mcp/` no es importable como `mcp.*`), así que ahí se carga el
    fichero por ruta con nombre privado, igual que en `mcp/server.py`.
    """
    existente = sys.modules.get("ttrpg_mcp_minibase_client")
    if existente is not None and hasattr(existente, "get_minibase_client"):
        return existente.get_minibase_client, existente.normalizar_mini
    # Por fichero con nombre privado, nunca como `mcp.minibase_client`:
    # importar el paquete local `mcp` dejaría sys.modules['mcp'] apuntando
    # a api/mcp/ y rompería la precarga del SDK en el entrypoint MCP.
    import importlib.util

    ruta = Path(__file__).resolve().parents[1] / "mcp" / "minibase_client.py"
    spec = importlib.util.spec_from_file_location(
        "ttrpg_mcp_minibase_client", ruta)
    if spec is None or spec.loader is None:  # pragma: no cover - defensivo
        raise ImportError("No se pudo cargar mcp/minibase_client.py") from None
    modulo = importlib.util.module_from_spec(spec)
    sys.modules["ttrpg_mcp_minibase_client"] = modulo
    spec.loader.exec_module(modulo)
    return modulo.get_minibase_client, modulo.normalizar_mini


get_minibase_client, _normalizar_mini = _cargar_cliente_minibase()


class MiniBaseAccion(BaseModel):
    action: str
    query: str = ""
    mini_id: str | int | None = None
    payload: dict | None = None
    destino: str = "token"  # token | item
    character_id: int | None = None
    section_id: int | None = None
    nombre: str | None = None
    emoji: str | None = None


def _estado(session: Session) -> dict:
    cliente = get_minibase_client()
    enlaces = session.exec(select(MiniLink).order_by(MiniLink.id.desc())).all()
    return {
        "configurado": cliente.configured,
        "url": cliente.url_publica,
        "token_presente": bool(cliente.token),
        "enlaces": [{
            "id": e.id, "external_key": e.external_key, "kind": e.kind,
            "local_ref": e.local_ref, "nombre": e.nombre, "ts": e.ts,
        } for e in enlaces],
        "total_enlaces": len(enlaces),
        "table_state": _table_state(session),
        "ayuda": ("Configura MINIBASE_URL y MINIBASE_TOKEN en api/.env. "
                  "La API local de MiniBase usa el puerto 8000; esta app nunca la enciende."),
    }


def _table_state(session: Session) -> dict:
    escena = session.exec(select(Scene).where(Scene.activo == True)).first()  # noqa: E712
    tokens = loads(escena.tokens_json, []) if escena else []
    return {
        "phase": "narrativa",
        "grid_visible": True,
        "tokens": [{"nombre": t.get("nombre"), "x": t.get("x"), "y": t.get("y"),
                    "emoji": t.get("emoji")} for t in tokens],
        "escena": escena.nombre if escena else None,
    }


def importar_mini(session: Session, *, mini: dict, mini_id,
                  destino: str = "token", character_id: int | None = None,
                  section_id: int | None = None, nombre: str | None = None,
                  emoji: str | None = None,
                  scene_id: int | None = None) -> str:
    """Enlaza una mini como token (escena) o item (inventario) y emite evento.

    Devuelve la referencia local (`token:{escena}:{token}` o `item:{id}`).
    Lo usan la acción HTTP `importar` y la tool MCP `link_mini` (T6), sin
    duplicar la lógica. Lanza `HTTPException` como el handler original.
    """
    mini = mini or {}
    if mini_id is None:
        raise HTTPException(400, "Falta el id de la miniatura")
    external_key = f"minibase:{mini_id}"
    if session.exec(select(MiniLink).where(MiniLink.external_key == external_key)).first():
        raise HTTPException(409, "Esa miniatura ya está vinculada")
    nombre_final = (nombre or mini.get("nombre") or mini.get("name")
                    or f"Mini {mini_id}")[:80]
    emoji_final = (emoji or "🧩")[:12]
    if destino == "item":
        if section_id:
            seccion = session.get(InventorySection, section_id)
        else:
            seccion = None
            if character_id:
                seccion = session.exec(
                    select(InventorySection).where(
                        InventorySection.character_id == character_id
                    ).order_by(InventorySection.orden)
                ).first()
            if not seccion:
                personaje = session.get(Character, character_id) if character_id else None
                if not personaje:
                    personaje = session.exec(select(Character)).first()
                if not personaje:
                    raise HTTPException(409, "No hay personajes para colgar el item")
                seccion = InventorySection(character_id=int(personaje.id),
                                           nombre="Importado MiniBase", orden=99)
                session.add(seccion)
                session.flush()
        item = InventoryItem(
            section_id=int(seccion.id), nombre=nombre_final, qty=1,
            valor="", nota=(mini.get("lore") or mini.get("historia")
                            or "Importado de MiniBase")[:1000],
            icono=emoji_final, external_key=external_key,
        )
        session.add(item)
        session.flush()
        ref = f"item:{item.id}"
    else:
        if scene_id is not None:
            escena = session.get(Scene, int(scene_id))
            if not escena:
                raise HTTPException(404, "Escena no encontrada")
        else:
            escena = session.exec(select(Scene).where(Scene.activo == True)).first()  # noqa: E712
        if not escena:
            raise HTTPException(409, "No hay una escena activa para colocar el token")
        tokens = loads(escena.tokens_json, [])
        token_id = uuid.uuid4().hex[:10]
        tokens.append({
            "id": token_id, "nombre": nombre_final, "emoji": emoji_final,
            "x": 6, "y": 4, "color": "#f5b544", "character_id": None,
            "external_key": external_key,
        })
        escena.tokens_json = dumps(tokens)
        session.add(escena)
        session.flush()
        ref = f"token:{escena.id}:{token_id}"
    enlace = MiniLink(external_key=external_key, kind=destino, local_ref=ref,
                      nombre=nombre_final, payload_json=dumps(mini))
    session.add(enlace)
    session.commit()
    emit(session, "minibase", "importada", {
        "external_key": external_key, "nombre": nombre_final, "destino": destino,
    })
    return ref


def obtener_mini_para_enlace(mini_id) -> dict:
    """Ficha normalizada para enlazar (best-effort); {} si no se puede.

    La usa el handler de la acción `link_minibase_mini` para rellenar
    nombre/lore desde MiniBase cuando está configurado; cualquier fallo
    devuelve {} y el enlace sigue con el nombre aportado o de reserva.
    """
    cliente = get_minibase_client()
    if not cliente.configured:
        return {}
    resultado = cliente.get(mini_id)
    mini = resultado.get("mini") or {}
    if not mini:
        return {}
    return {
        "id": mini.get("id") or mini_id,
        "nombre": mini.get("nombre"),
        "lore": mini.get("historia") or mini.get("lore") or "",
        "imagen": mini.get("imagen") or "",
        "codigo": mini.get("codigo") or "",
    }


@router.get("/api/modules/minibase/state")
def estado_minibase(session: Session = Depends(get_session)):
    return _estado(session)


@router.post("/api/modules/minibase/action")
def accion_minibase(data: MiniBaseAccion, session: Session = Depends(get_session)):
    cliente = get_minibase_client()

    if data.action == "probar":
        if not cliente.configured:
            return {"ok": False, "error": "MINIBASE_URL no configurada", "estado": _estado(session)}
        salud = cliente.health()
        if salud.get("status") is None:
            return {"ok": False, "error": salud.get("error") or "MiniBase no responde",
                    "estado": _estado(session)}
        return {"ok": bool(salud["ok"]), "status": salud["status"],
                "detalle": salud.get("detalle", ""), "estado": _estado(session)}

    if data.action == "buscar":
        if not cliente.configured:
            return {"ok": False, "error": "MINIBASE_URL no configurada. La app local sigue funcionando.",
                    "resultados": [], "estado": _estado(session)}
        resultado = cliente.search(data.query, limit=24)
        if not resultado.get("ok"):
            return {"ok": False, "error": resultado.get("error") or "MiniBase no disponible",
                    "resultados": [], "estado": _estado(session)}
        return {"ok": True, "resultados": resultado["items"], "estado": _estado(session)}

    if data.action == "importar":
        mini = data.payload or {}
        mini_id = data.mini_id or mini.get("id")
        ref = importar_mini(
            session, mini=mini, mini_id=mini_id, destino=data.destino,
            character_id=data.character_id, section_id=data.section_id,
            nombre=data.nombre, emoji=data.emoji)
        return {"ok": True, "enlace": ref, "estado": _estado(session)}

    if data.action == "publicar_escena":
        if not cliente.configured:
            return {"ok": False, "error": "MINIBASE_URL no configurada",
                    "estado": _estado(session)}
        estado_tablero = _table_state(session)
        resultado = cliente.publish_table_state(estado_tablero)
        if resultado.get("status") is None:
            return {"ok": False,
                    "error": resultado.get("error") or "MiniBase no disponible",
                    "estado": _estado(session)}
        return {"ok": bool(resultado["ok"]), "status": resultado["status"],
                "detalle": resultado.get("detalle", ""),
                "enviado": estado_tablero, "estado": _estado(session)}

    raise HTTPException(400, f"Acción no soportada: {data.action}")
