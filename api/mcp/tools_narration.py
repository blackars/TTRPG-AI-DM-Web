"""Narración y ambiencia para el agente (T7).

- `narrate_scene`: texto breve de la escena desde el context pack (T1),
  con el LLM si hay proveedor real y un texto determinista basado en la
  escena si no. La audiencia filtra las notas (el pack ya lo hace).
- `npc_voice`: delega en `generate_npc_text` (T5). Sin TTS todavía: el
  resultado deja el contrato `tts` reservado para un adapter futuro.
- `set_ambience` / `get_ambience`: playlist de una escena (por defecto la
  activa); reutilizan el handler de sonido de `actions.py` con escena
  destino, sin prometer reproducción en el navegador.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from sqlmodel import Session, select

import actions
from context_pack import _normalize_audience, get_context_pack_for_tool
from db import engine
from models import Scene, SoundAsset
from serializers import sound_dict
from utils import loads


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
_tools_campaign = _hermano(
    "ttrpg_mcp_tools_campaign", "tools_campaign.py", "tools_campaign")
ReadToolError = _tools_read.ReadToolError
ensure_db = _tools_read.ensure_db

_APERTURAS = {
    "suspense": "El aire se espesa y cada sonido llega con medio segundo de retraso.",
    "horror": "Algo respira en la penumbra, demasiado cerca para fingir que no está.",
    "epic": "El momento se abre como una puerta antigua: todo está por decidirse.",
    "comedy": "Hay una pausa perfecta, de esas que piden una mala decisión.",
    "noir": "La luz cae sesgada y nadie en la sala dice la verdad entera.",
    "cozy": "Hay una calma buena, de las que invitan a quedarse un rato más.",
}
_SFX = {
    "suspense": ["viento entre ramas", "pasos lejanos", "silencio tenso"],
    "horror": ["respiración contenida", "gotas en la oscuridad"],
    "epic": ["tambores lejanos", "metal resonando"],
    "comedy": ["risita nerviosa", "objeto que se cae sin romperse"],
    "noir": ["lluvia fina", "neón que parpadea"],
    "cozy": ["chimenea suave", "tazas y murmullos"],
}


def _invalida(campo: str, mensaje: str) -> ReadToolError:
    return ReadToolError("invalid_input", mensaje, {"campo": campo})


def _resolver_escena(session: Session, scene_id) -> Scene:
    if scene_id is not None:
        sid = _tools_read._validar_id(scene_id, "scene_id")
        escena = session.get(Scene, sid)
        if escena is None:
            raise ReadToolError(
                "not_found", f"La escena {sid} no existe",
                {"recurso": "escena", "id": sid})
        return escena
    activa = session.exec(select(Scene).where(Scene.activo == True)).first()  # noqa: E712
    if activa is None:
        raise ReadToolError(
            "conflict", "No hay ninguna escena activa",
            {"recurso": "escena_activa"})
    return activa


def _recortar(texto: str, max_chars: int) -> str:
    if len(texto) <= max_chars:
        return texto
    corte = texto[:max_chars].rsplit(" ", 1)[0].rstrip()
    return corte or texto[:max_chars]


def _narracion_mock(escena_pack: dict, pack: dict, style: str) -> str:
    nombre = escena_pack.get("nombre") or "la escena"
    descripcion = (escena_pack.get("descripcion") or "").strip()
    apertura = _APERTURAS.get(style, _APERTURAS["suspense"])
    partes = [apertura, f"Estáis en {nombre}."]
    if descripcion:
        partes.append(descripcion)
    tokens = escena_pack.get("tokens_resumidos") or []
    if tokens:
        nombres = ", ".join(
            str(t.get("nombre")) for t in tokens if isinstance(t, dict))
        if nombres:
            partes.append(f"Sobre el tablero aguardan: {nombres}.")
    tiradas = ((pack.get("recent") or {}).get("items") or {}).get("tiradas") or []
    if tiradas:
        t = tiradas[0]
        partes.append(
            f"La última tirada fue {t.get('expr')} = {t.get('total')} "
            f"[dice_log:{t.get('id')}].")
    partes.append("¿Qué hacéis?")
    return " ".join(partes)


def narrate_scene(scene_id=None, style: str = "suspense",
                  audience: str = "dm", max_chars: int = 1200) -> dict:
    aud = _normalize_audience(audience)
    if not isinstance(style, str) or not style.strip():
        raise _invalida("style", "'style' debe ser un texto no vacío")
    estilo = style.strip().lower()[:30]
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise _invalida("max_chars", "'max_chars' debe ser un entero")
    limite = max(200, min(4000, max_chars))

    ensure_db()
    with Session(engine) as session:
        escena = _resolver_escena(session, scene_id)
        escena_id = int(escena.id)
        # Datos de la escena captados de la fila: el pack con presupuesto
        # pequeño puede recortar esta sección, y la narración los necesita.
        nombre_escena = escena.nombre
        descripcion_escena = escena.descripcion or ""
        tokens_escena = [
            {"nombre": t.get("nombre"), "emoji": t.get("emoji"),
             "x": t.get("x"), "y": t.get("y")}
            for t in loads(escena.tokens_json, []) if isinstance(t, dict)
        ]
        playlist_ids = [int(i) for i in loads(escena.playlist_json, [])
                        if isinstance(i, int)]
        sonidos_por_id = {
            int(s.id): s for s in session.exec(select(SoundAsset)).all()}
    nombres_playlist = [
        sonidos_por_id[i].nombre for i in playlist_ids if i in sonidos_por_id]

    presupuesto = max(4000, min(6000, limite * 2))
    pack = get_context_pack_for_tool(
        audience=aud, budget_tokens=presupuesto, scene_id=escena_id)
    escena_pack = (pack.get("scene") or {}).get("items") or {}
    if not escena_pack.get("id"):
        escena_pack = {"id": escena_id, "nombre": nombre_escena,
                       "descripcion": descripcion_escena,
                       "tokens_resumidos": tokens_escena}
    else:
        escena_pack = {**escena_pack,
                       "nombre": escena_pack.get("nombre") or nombre_escena}
    citas = list(((pack.get("scene") or {}).get("citations") or []))

    texto_llm, proveedor = _tools_campaign.llm_texto(
        "narracion",
        f"Estilo: {estilo}. Máximo {limite} caracteres.\nEscena (context "
        f"pack, audiencia {aud}):\n"
        + json.dumps(escena_pack, ensure_ascii=False, default=str)[:4000],
        system=(
            "Narras una escena de rol en español para la mesa. Usa solo "
            "los datos de la escena (nombre, descripción, tokens). No "
            "incluyas secretos ni notas aunque estén en los datos si la "
            "audiencia no es dm. Breve, evocador, sin inventar lugares "
            "ni personajes que no estén en los datos."),
        max_tokens=max(200, limite // 3))
    if texto_llm:
        texto = texto_llm
    else:
        texto = _narracion_mock(escena_pack, pack, estilo)
        proveedor = "mock"
    texto = _recortar(texto.strip(), limite)

    cues = {
        "ambience": nombres_playlist or [
            s.nombre for s in list(sonidos_por_id.values())[:3]],
        "sfx": _SFX.get(estilo, _SFX["suspense"]),
        "nota": ("Sugerencias de ambiencia/efectos; la reproducción en "
                 "el navegador depende del frontend."),
    }
    return _tools_write._con_request_id({
        "text": texto,
        "cues": cues,
        "provider": proveedor,
        "citations": citas,
        "scene": {"id": escena_id, "nombre": escena_pack.get("nombre")},
        "style": estilo,
        "audience": aud,
    })


def npc_voice(npc_id, situation: str = "") -> dict:
    resultado = _tools_write.generate_npc_text(npc_id, situation=situation)
    return {
        **resultado,
        "tts": {
            "disponible": False,
            "adapter": "sin-implementar",
            "nota": ("Contrato reservado: ningún TTS real en T7; un "
                     "adapter futuro leerá este texto."),
        },
    }


def set_ambience(sound_id, scene_id=None, volume=None, loop=None,
                 idempotency_key: str | None = None) -> dict:
    sid = _tools_read._validar_id(sound_id, "sound_id")
    escena_sid = None
    if scene_id is not None:
        escena_sid = _tools_read._validar_id(scene_id, "scene_id")
    vol = None
    if volume is not None:
        if isinstance(volume, bool) or not isinstance(volume, (int, float)):
            raise _invalida("volume", "'volume' debe ser un número")
        if not 0.0 <= float(volume) <= 1.0:
            raise _invalida("volume", "'volume' debe estar entre 0 y 1")
        vol = float(volume)
    if loop is not None and not isinstance(loop, bool):
        raise _invalida("loop", "'loop' debe ser verdadero o falso")
    ensure_db()
    with Session(engine) as session:
        try:
            resultado = actions.ejecutar(
                "play_sound", session, sound_id=sid, scene_id=escena_sid,
                volume=vol, loop=loop)
        except actions.AccionError as exc:
            raise ReadToolError(exc.code, exc.message, exc.details) from None
    return _tools_write._con_request_id({
        **resultado,
        "scene_id": resultado.get("escena_activa", {}).get("id"),
    })


def get_ambience(scene_id=None) -> dict:
    ensure_db()
    with Session(engine) as session:
        escena = _resolver_escena(session, scene_id)
        playlist_ids = [int(i) for i in loads(escena.playlist_json, [])
                        if isinstance(i, int)]
        todos = session.exec(
            select(SoundAsset).order_by(SoundAsset.grupo, SoundAsset.nombre)).all()
        por_id = {int(s.id): s for s in todos}
        return {
            "scene": {"id": escena.id, "nombre": escena.nombre},
            "playlist": [sound_dict(por_id[i]) for i in playlist_ids
                         if i in por_id],
            "sound_ids": playlist_ids,
            "sonidos_disponibles": [sound_dict(s) for s in todos],
            "total_sonidos_disponibles": len(todos),
        }


__all__ = [
    "narrate_scene", "npc_voice", "set_ambience", "get_ambience",
]
