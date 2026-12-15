"""Memoria de campaña/sesión y recap citado (T7).

Solo memoria de mesa local (campañas, sesiones, recap editable): el canon
de campaña pertenece a MiniBase y aquí no se modela. El recap se genera
desde los eventos y tiradas posteriores al inicio de la sesión, con citas
`[event:ID]` / `[dice_log:ID]`; con proveedor LLM real se le pasa solo esa
lista de datos y, si el proveedor es el mock o falla, se usa un recap
determinista construido únicamente con esos datos (sin inventar hechos).
"""
from __future__ import annotations

import json
import logging
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from sqlmodel import Session, select

from db import engine
from events import emit
from models import Campaign, CampaignSession, DiceLog, EventLog
from serializers import dice_dict

logger = logging.getLogger("ttrpg_mcp.campaign")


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


_tools_read = _hermano("ttrpg_mcp_tools_read", "tools_read.py", "tools_read")
_tools_write = _hermano("ttrpg_mcp_tools_write", "tools_write.py", "tools_write")
ReadToolError = _tools_read.ReadToolError
ensure_db = _tools_read.ensure_db

_llm = None


def llm_texto(tarea: str, user: str, system: str, max_tokens: int = 500):
    """Texto del LLM o (None, proveedor) si es mock/falla: el llamante decide el fallback."""
    global _llm
    try:
        if _llm is None:
            from ai.llm import LLM

            _llm = LLM()
        res = _llm.chat(tarea, user, system=system, temperature=0.4,
                        max_tokens=max_tokens)
        texto = (res.get("texto") or "").strip()
        proveedor = res.get("proveedor", "mock")
        if proveedor.startswith("mock") or not texto:
            return None, "mock"
        return texto, proveedor
    except Exception:  # noqa: BLE001 - el fallback determinista es del llamante
        logger.warning("LLM no disponible para %s; se usará fallback", tarea,
                       exc_info=True)
        return None, "mock (fallback)"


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
    if requerido and not valor.strip():
        raise _invalida(campo, f"'{campo}' no puede estar vacío")
    if len(valor) > maximo:
        raise _invalida(campo, f"'{campo}' supera el máximo de {maximo} caracteres")
    return valor.strip() if requerido else valor


def _validar_id(valor: object, campo: str) -> int:
    return _tools_read._validar_id(valor, campo)


# ------------------------------------------------------------------ dicts
def campaign_dict(c: Campaign, *, total_sesiones: int = 0,
                  sesiones_abiertas: int = 0) -> dict:
    return {
        "id": c.id, "nombre": c.nombre, "sistema": c.sistema,
        "notas": c.notas, "created_at": c.created_at,
        "total_sesiones": total_sesiones,
        "sesiones_abiertas": sesiones_abiertas,
    }


def session_dict(s: CampaignSession) -> dict:
    return {
        "id": s.id, "campaign_id": s.campaign_id, "numero": s.numero,
        "titulo": s.titulo, "fecha": s.fecha, "recap": s.recap,
        "estado": s.estado, "created_at": s.created_at,
    }


def _campana_o_error(session: Session, campaign_id: int) -> Campaign:
    fila = session.get(Campaign, campaign_id)
    if fila is None:
        raise ReadToolError(
            "not_found", f"La campaña {campaign_id} no existe",
            {"recurso": "campaña", "id": campaign_id})
    return fila


def _sesion_o_error(session: Session, session_id: int) -> CampaignSession:
    fila = session.get(CampaignSession, session_id)
    if fila is None:
        raise ReadToolError(
            "not_found", f"La sesión {session_id} no existe",
            {"recurso": "sesión", "id": session_id})
    return fila


def _conteos(session: Session, campaign_id: int) -> tuple[int, int]:
    sesiones = session.exec(select(CampaignSession).where(
        CampaignSession.campaign_id == campaign_id)).all()
    return len(sesiones), sum(1 for s in sesiones if s.estado == "abierta")


# ------------------------------------------------------------------ campañas
def create_campaign(nombre, sistema: str = "", notas: str = "") -> dict:
    nombre_txt = _texto(nombre, "nombre", 120)
    sistema_txt = _texto(sistema or "", "sistema", 120, requerido=False)
    notas_txt = _texto(notas or "", "notas", 5000, requerido=False)
    ensure_db()
    with Session(engine) as session:
        campana = Campaign(nombre=nombre_txt, sistema=sistema_txt.strip(),
                           notas=notas_txt)
        session.add(campana)
        session.commit()
        session.refresh(campana)
        emit(session, "campanas", "creada",
             {"id": campana.id, "nombre": campana.nombre})
        salida = campaign_dict(campana)
    return _tools_write._con_request_id(salida)


def list_campaigns() -> dict:
    ensure_db()
    with Session(engine) as session:
        filas = session.exec(
            select(Campaign).order_by(Campaign.id)).all()
        items = []
        for fila in filas:
            total, abiertas = _conteos(session, int(fila.id))
            items.append(campaign_dict(
                fila, total_sesiones=total, sesiones_abiertas=abiertas))
        return {"items": items, "total": len(items)}


# ------------------------------------------------------------------ sesiones
def start_session(campaign_id, titulo: str = "") -> dict:
    cid = _validar_id(campaign_id, "campaign_id")
    titulo_txt = _texto(titulo or "", "titulo", 160, requerido=False).strip()
    ensure_db()
    with Session(engine) as session:
        _campana_o_error(session, cid)
        ultima = session.exec(
            select(CampaignSession)
            .where(CampaignSession.campaign_id == cid)
            .order_by(CampaignSession.numero.desc()).limit(1)).first()
        numero = int(ultima.numero) + 1 if ultima else 1
        sesion = CampaignSession(
            campaign_id=cid, numero=numero,
            titulo=titulo_txt or f"Sesión {numero}",
            fecha=datetime.now().astimezone().date().isoformat(),
            recap="", estado="abierta")
        session.add(sesion)
        session.commit()
        session.refresh(sesion)
        emit(session, "campanas", "sesion_iniciada", {
            "session_id": sesion.id, "campaign_id": cid, "numero": numero})
        salida = session_dict(sesion)
    return _tools_write._con_request_id(salida)


def list_sessions(campaign_id) -> dict:
    cid = _validar_id(campaign_id, "campaign_id")
    ensure_db()
    with Session(engine) as session:
        _campana_o_error(session, cid)
        filas = session.exec(
            select(CampaignSession)
            .where(CampaignSession.campaign_id == cid)
            .order_by(CampaignSession.numero)).all()
        return {"items": [session_dict(f) for f in filas],
                "total": len(filas)}


# --------------------------------------------------------------------- recap
def _recopilar(session: Session, sesion: CampaignSession):
    """Eventos y tiradas desde el inicio de la sesión (created_at, ascendente)."""
    from utils import loads

    desde = sesion.created_at or ""
    eventos_rows = session.exec(
        select(EventLog).where(EventLog.ts >= desde)
        .order_by(EventLog.id).limit(300)).all()
    tiradas_rows = session.exec(
        select(DiceLog).where(DiceLog.ts >= desde)
        .order_by(DiceLog.id).limit(300)).all()
    eventos = [{
        "id": e.id, "ts": e.ts, "modulo": e.modulo, "tipo": e.tipo,
        "payload": loads(e.payload_json, {}),
    } for e in eventos_rows]
    tiradas = [dice_dict(d) for d in tiradas_rows]
    return eventos, tiradas


def _citations(eventos: list[dict], tiradas: list[dict]) -> list[dict]:
    citas = [
        {"ref": f"dice_log:{t['id']}", "source": "dice_logs", "kind": "dice_roll"}
        for t in tiradas
    ]
    citas += [
        {"ref": f"event:{e['id']}", "source": "events_log", "kind": "event"}
        for e in eventos
    ]
    return citas


def _recap_determinista(campana: Campaign, sesion: CampaignSession,
                        eventos: list[dict], tiradas: list[dict]) -> str:
    lineas = [
        f"Sesión {sesion.numero} «{sesion.titulo}» de la campaña "
        f"{campana.nombre} ({sesion.fecha or sesion.created_at[:10]}).",
        f"Se registraron {len(eventos)} eventos y {len(tiradas)} tiradas "
        f"desde el inicio de la sesión.",
    ]
    if eventos:
        grupos = Counter(f"{e['modulo']}/{e['tipo']}" for e in eventos)
        resumen = ", ".join(
            f"{clave}: {n}" for clave, n in sorted(grupos.items()))
        lineas.append(f"Actividad por tipo — {resumen}.")
        escenas = []
        for e in eventos:
            payload = e.get("payload") or {}
            nombre_escena = payload.get("nombre") if e["tipo"] == "activada" \
                else payload.get("escena")
            if nombre_escena and nombre_escena not in escenas:
                escenas.append(nombre_escena)
        if escenas:
            lineas.append(
                "Escenas en juego: " + ", ".join(str(s) for s in escenas) + "."
            )
        destacados = eventos[-5:]
        lineas.append("Últimos hechos: " + "; ".join(
            f"[event:{e['id']}] {e['modulo']}/{e['tipo']}"
            for e in destacados) + ".")
    if tiradas:
        ultimas = tiradas[-10:]
        partes = []
        for t in ultimas:
            razon = f" ({t['razon']})" if t.get("razon") else ""
            partes.append(
                f"[dice_log:{t['id']}] {t['expr']} = {t['total']}{razon}")
        lineas.append("Tiradas: " + "; ".join(partes) + ".")
        if len(tiradas) > len(ultimas):
            lineas.append(
                f"(…y {len(tiradas) - len(ultimas)} tiradas anteriores más.)")
    if not eventos and not tiradas:
        lineas.append("La sesión no dejó eventos ni tiradas registradas.")
    return " ".join(lineas)


def _generar_recap(session: Session, campana: Campaign,
                   sesion: CampaignSession):
    eventos, tiradas = _recopilar(session, sesion)
    citas = _citations(eventos, tiradas)
    datos = json.dumps(
        {"eventos": eventos[:80], "tiradas": tiradas[-40:]},
        ensure_ascii=False, default=str)[:9000]
    texto_llm, proveedor = llm_texto(
        "narracion",
        f"Campaña: {campana.nombre}. Sesión {sesion.numero}: "
        f"{sesion.titulo}.\nDatos reales registrados:\n{datos}",
        system=(
            "Escribes el recap breve de una sesión de rol en español. "
            "Usa SOLO los datos que se te dan: no inventes hechos, "
            "personajes ni resultados. Cita cada afirmación con "
            "[event:ID] o [dice_log:ID] usando los ids de los datos. "
            "2-4 frases, tono de crónica de mesa."),
        max_tokens=500)
    if texto_llm:
        return texto_llm, proveedor, citas, eventos, tiradas
    return (_recap_determinista(campana, sesion, eventos, tiradas),
            proveedor, citas, eventos, tiradas)


def end_session(session_id, recap=None) -> dict:
    sid = _validar_id(session_id, "session_id")
    manual = None
    if recap is not None:
        manual = _texto(recap, "recap", 20000, requerido=False).strip() or None
    ensure_db()
    with Session(engine) as session:
        sesion = _sesion_o_error(session, sid)
        if sesion.estado == "cerrada":
            raise ReadToolError(
                "conflict", "La sesión ya está cerrada",
                {"recurso": "sesión", "id": sid})
        campana = _campana_o_error(session, int(sesion.campaign_id))
        if manual is not None:
            proveedor = "manual"
            eventos, tiradas = _recopilar(session, sesion)
            citas = _citations(eventos, tiradas)
            texto = manual
        else:
            texto, proveedor, citas, eventos, tiradas = _generar_recap(
                session, campana, sesion)
        sesion.recap = texto
        sesion.estado = "cerrada"
        session.add(sesion)
        session.commit()
        session.refresh(sesion)
        emit(session, "campanas", "sesion_cerrada", {
            "session_id": sesion.id, "campaign_id": sesion.campaign_id,
            "numero": sesion.numero})
        salida = {
            **session_dict(sesion),
            "provider": proveedor,
            "citations": citas,
            "eventos_incluidos": len(eventos),
            "tiradas_incluidas": len(tiradas),
        }
    return _tools_write._con_request_id(salida)


def get_recap(session_id) -> dict:
    sid = _validar_id(session_id, "session_id")
    ensure_db()
    with Session(engine) as session:
        sesion = _sesion_o_error(session, sid)
        campana = _campana_o_error(session, int(sesion.campaign_id))
        eventos, tiradas = _recopilar(session, sesion)
        citas = _citations(eventos, tiradas)
        if sesion.recap:
            texto, proveedor = sesion.recap, "guardado"
        else:
            texto, proveedor, citas, eventos, tiradas = _generar_recap(
                session, campana, sesion)
        return {
            "session": session_dict(sesion),
            "campaign": campaign_dict(campana),
            "recap": texto,
            "provider": proveedor,
            "citations": citas,
            "eventos": eventos,
            "tiradas": tiradas,
            "eventos_incluidos": len(eventos),
            "tiradas_incluidas": len(tiradas),
        }


__all__ = [
    "llm_texto",
    "create_campaign", "list_campaigns",
    "start_session", "end_session", "get_recap", "list_sessions",
]
