"""Compilador de contexto por capas con presupuesto de tokens.

A diferencia de `build_context` (el JSON único y completo que consume hoy el
asistente), un *context pack* resume cada capa de la mesa (elenco, escena,
tiradas recientes, biblioteca…), le asigna citas estables y la empaqueta bajo
un presupuesto. Así un agente puede consumir el estado sin cargar, por
ejemplo, el JSON gigante de tokens de una escena o la ficha entera de la
biblioteca.

Contrato:

    build_context_pack(session, *, audience="dm", budget_tokens=6000,
                       since=None, scene_id=None) -> dict

Estructura devuelta (claves de primer nivel): ``meta``, ``budget``, una
sección por capa (``table``, ``cast``, ``scene``, ``recent``, ``npcs``,
``library``, ``minibase``, ``notes``) y ``citations``. Cada sección lleva
``items`` (el contenido resumido de la capa), ``tokens`` (estimación),
``citations`` (``[{ref, source, kind}]``) y ``truncated``.

Presupuesto
-----------
Heurística de estimación (no es un tokenizer real): los tokens de un objeto
se estiman como ``len(json.dumps(obj, ensure_ascii=False)) // 4``. El campo
``budget.used`` es la estimación del paquete *completo* (meta, citas y
secciones incluidas), de modo que ``used <= limit`` garantiza que todo el
paquete cabe en el presupuesto según esa misma heurística; ``budget.sections``
desglosa la estimación de cada capa. Las secciones se incorporan por orden de
prioridad (``table``, ``cast``, ``scene``, ``recent``, ``npcs``, ``library``,
``minibase``, ``notes``); si el paquete no cabe, se van recortando listas de
las capas de menor prioridad (nunca se corta un JSON a la mitad) y las
secciones afectadas quedan marcadas con ``truncated=true``. Un
``budget_tokens <= 0`` se interpreta como el valor por defecto, 6000.

Audiencia
---------
- ``dm``: todo, incluidas las notas del DM y las notas de_los NPC.
- ``players``: se excluyen las notas del DM y las notas de los NPC (y las de
  los personajes); se conservan HP, escena, tiradas y sonidos disponibles.
- ``public``: como ``players`` y, además, no se incluyen stats de personaje.

El modelo actual **no tiene visibilidad fina por campo** (no existen marcas
de privado en las tablas): la única distinción implementable hoy es la lista
anterior. No se inventan campos de visibilidad que no existan en el modelo.

`since` acepta el id de la última tirada/evento ya visto; ``recent`` solo
incluye elementos con ``id > since`` (las secuencias de tiradas y de eventos
son independientes, pero ambas se filtran con el mismo umbral). El ``etag``
es el SHA-256 de un JSON canónico del paquete sin ``generated_at``, sin
``etag`` y sin ``budget.used``, así que es estable entre llamadas mientras
no cambie el contenido.
"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from sqlmodel import Session, select

from context import build_context
from db import engine, get_session
from models import EventLog, MiniLink, Scene
from serializers import scene_dict
from utils import loads

VERSION = 1
DEFAULT_BUDGET_TOKENS = 6000
# Orden de inclusión al aplicar el presupuesto: lo primero que entra es lo
# último que se recorta.
PRIORITY = ["table", "cast", "scene", "recent", "npcs", "library", "minibase", "notes"]
SECTION_NAMES = (
    "table", "cast", "scene", "recent", "npcs", "notes", "library", "minibase",
)
_ETAG_PLACEHOLDER = "0" * 64

router = APIRouter(tags=["context-pack"])


# --------------------------------------------------------------------- utilidades
def _estimate_tokens(obj: Any) -> int:
    """Heurística (no un tokenizer): 1 token ≈ 4 caracteres de JSON."""
    return len(json.dumps(obj, ensure_ascii=False, default=str)) // 4


def _normalize_audience(audience: Any) -> str:
    valor = str(audience or "dm").strip().lower()
    alias = {
        "dm": "dm", "master": "dm", "director": "dm",
        "players": "players", "player": "players", "jugadores": "players",
        "public": "public", "publico": "public", "público": "public",
    }
    # Audiencia desconocida => la más restrictiva, nunca la de DM.
    return alias.get(valor, "public")


def _normalize_budget(budget_tokens: Any) -> int:
    try:
        valor = int(budget_tokens)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_BUDGET_TOKENS
    return valor if valor > 0 else DEFAULT_BUDGET_TOKENS


def _parse_since(since: Any) -> int | None:
    if since is None:
        return None
    if isinstance(since, bool):
        return None
    if isinstance(since, int):
        return since
    texto = str(since).strip()
    if not texto:
        return None
    try:
        return int(texto)
    except ValueError:
        return None


def _citation(ref: str, source: str, kind: str) -> dict:
    return {"ref": ref, "source": source, "kind": kind}


# ------------------------------------------------------------- citas por sección
def _citations_for(name: str, items: Any, *, audience: str) -> list[dict]:
    citas: list[dict] = []
    if name == "table" and isinstance(items, dict):
        if items.get("ruleset_id") is not None:
            citas.append(_citation(f"ruleset:{items['ruleset_id']}", "rulesets", "ruleset"))
        else:
            citas.append(_citation("ruleset:sin-ruleset", "rulesets", "ruleset"))
        if items.get("escena_activa_id") is not None:
            citas.append(_citation(f"scene:{items['escena_activa_id']}", "scenes", "scene"))
        if items.get("sonidos_disponibles"):
            citas.append(_citation("sounds:catalog", "sound_assets", "sound"))
    elif name == "cast" and isinstance(items, list):
        citas = [
            _citation(f"character:{p['id']}", "characters", "character")
            for p in items if isinstance(p, dict) and p.get("id") is not None
        ]
    elif name == "scene" and isinstance(items, dict) and items.get("id") is not None:
        citas.append(_citation(f"scene:{items['id']}", "scenes", "scene"))
        for tok in items.get("tokens_resumidos", []) or []:
            if isinstance(tok, dict) and tok.get("id") is not None:
                citas.append(_citation(
                    f"scene:{items['id']}:token:{tok['id']}", "scenes.tokens", "token"))
    elif name == "recent" and isinstance(items, dict):
        for t in items.get("tiradas", []) or []:
            if isinstance(t, dict) and t.get("id") is not None:
                citas.append(_citation(f"dice_log:{t['id']}", "dice_logs", "dice_roll"))
        for e in items.get("eventos", []) or []:
            if isinstance(e, dict) and e.get("id") is not None:
                citas.append(_citation(f"event:{e['id']}", "events_log", "event"))
    elif name == "npcs" and isinstance(items, list):
        citas = [
            _citation(f"npc:{n['id']}", "npcs", "npc")
            for n in items if isinstance(n, dict) and n.get("id") is not None
        ]
    elif name == "notes":
        if audience == "dm" and isinstance(items, dict) and "texto" in items:
            citas.append(_citation("app_kv:notas_mesa", "app_kv", "notes"))
    elif name == "library" and isinstance(items, dict) and items:
        sistema = items.get("sistema_activo") or {}
        ref_id = sistema.get("id") or "sin-sistema"
        citas.append(_citation(f"biblioteca:{ref_id}", "biblioteca", "library"))
        for doc in items.get("documentos_vinculados", []) or []:
            if isinstance(doc, dict) and doc.get("id") is not None:
                citas.append(_citation(
                    f"biblioteca_documento:{doc['id']}", "biblioteca.documentos", "document"))
    elif name == "minibase" and isinstance(items, dict) and items:
        citas.append(_citation("minibase:enlaces", "mini_links", "minibase"))
        citas.append(_citation("table_state:activa", "table_state", "table_state"))
    return citas


# ------------------------------------------------------------------ recorte
def _trim_payload(name: str, items: Any) -> bool:
    """Recorta un paso el contenido de una sección. True si hubo recorte."""
    if name == "cast" and isinstance(items, list) and items:
        items.pop()
        return True
    if name == "npcs" and isinstance(items, list) and items:
        items.pop()
        return True
    if not isinstance(items, dict):
        return False
    if name == "table":
        if items.get("sonidos_disponibles"):
            items["sonidos_disponibles"].pop()
            return True
        if items.get("efectos"):
            items["efectos"].pop()
            return True
        if items.get("reglas_texto"):
            items["reglas_texto"] = ""
            return True
        if items.get("reglas"):
            items["reglas"].pop()
            return True
        minimo = {"ruleset_id", "escena_activa_id", "fase", "grid"}
        if set(items) - minimo:
            for clave in list(items):
                if clave not in minimo:
                    del items[clave]
            return True
        if items.get("grid"):
            items["grid"] = {}
            return True
        if items:
            items.clear()
            return True
        return False
    if name == "scene":
        if items.get("tokens_resumidos"):
            items["tokens_resumidos"].pop()
            return True
        if items.get("playlist"):
            items["playlist"].pop()
            return True
        presentacion = items.get("presentacion") or {}
        if presentacion.get("efectos"):
            presentacion["efectos"].pop()
            return True
        if items.get("descripcion"):
            items["descripcion"] = ""
            return True
        minimo = {"id", "nombre"}
        if set(items) & minimo and set(items) - minimo:
            for clave in list(items):
                if clave not in minimo:
                    del items[clave]
            return True
        if items:
            items.clear()
            return True
        return False
    if name == "recent":
        if items.get("eventos"):
            items["eventos"].pop()
            return True
        if items.get("tiradas"):
            items["tiradas"].pop()
            return True
        if "since" in items:
            del items["since"]
            return True
        return False
    if name == "library":
        if items.get("documentos_vinculados"):
            items["documentos_vinculados"].pop()
            return True
        if items.get("ficha_resumen"):
            items["ficha_resumen"] = ""
            return True
        if items.get("personalizacion_resumen"):
            items["personalizacion_resumen"] = ""
            return True
        if items.get("instruccion"):
            items["instruccion"] = ""
            return True
        minimo = {"catalogo_total", "sistema_activo"}
        if set(items) - minimo:
            for clave in list(items):
                if clave not in minimo:
                    del items[clave]
            sistema = items.get("sistema_activo") or {}
            if isinstance(sistema, dict) and set(sistema) - {"id"}:
                items["sistema_activo"] = {"id": sistema.get("id")}
                return True
            return True
        if items:
            items.clear()
            return True
        return False
    if name == "minibase":
        if items.get("enlaces_detalle"):
            items["enlaces_detalle"].pop()
            return True
        if items.get("table_state"):
            items["table_state"] = {}
            return True
        minimo = {"configurado", "enlaces"}
        if set(items) - minimo:
            for clave in list(items):
                if clave not in minimo:
                    del items[clave]
            return True
        if items:
            items.clear()
            return True
        return False
    if name == "notes":
        texto = items.get("texto") or ""
        if texto:
            items["texto"] = texto[: len(texto) // 2]
            return True
        if "texto" in items:
            del items["texto"]
            return True
        return False
    return False


# ------------------------------------------------------------------ secciones
def _scene_payload(session: Session, ctx: dict, scene_id: int | None) -> dict:
    escena: dict | None = None
    if scene_id is not None:
        fila = session.get(Scene, scene_id)
        if fila is None:
            return {"id": scene_id, "encontrada": False}
        escena = scene_dict(fila)
    else:
        escena = ctx.get("escena_activa")
    if not escena:
        return {}
    tokens_resumidos = [
        {
            "id": t.get("id"), "nombre": t.get("nombre"), "emoji": t.get("emoji"),
            "x": t.get("x"), "y": t.get("y"), "character_id": t.get("character_id"),
        }
        for t in (escena.get("tokens") or [])[:100]
        if isinstance(t, dict)
    ]
    presentacion = escena.get("presentacion") or {}
    return {
        "id": escena.get("id"),
        "nombre": escena.get("nombre"),
        "descripcion": escena.get("descripcion", ""),
        "activo": bool(escena.get("activo")),
        "tokens_resumidos": tokens_resumidos,
        "tokens_total": len(escena.get("tokens") or []),
        "playlist": list(escena.get("playlist") or []),
        "presentacion": {
            "grid_visible": presentacion.get("grid_visible", True),
            "grid_cm": presentacion.get("grid_cm", 2.5),
            "mapa_url": presentacion.get("mapa_url", ""),
            "efectos": [
                {"nombre": e.get("nombre", ""), "tipo": e.get("tipo", ""),
                 "visible": bool(e.get("visible", True))}
                for e in (presentacion.get("efectos") or [])
                if isinstance(e, dict)
            ],
        },
    }


def _build_sections(session: Session, ctx: dict, *, audience: str,
                    since_id: int | None, scene_id: int | None) -> dict[str, Any]:
    es_dm = audience == "dm"
    mix = ctx.get("mix_reglas", {}) or {}
    escena_activa = ctx.get("escena_activa") or {}
    table_state = ctx.get("table_state", {}) or {}

    table_items = {
        "ruleset_id": mix.get("ruleset_id"),
        "ruleset_nombre": mix.get("ruleset_nombre"),
        "reglas_activas": list(mix.get("activos", []) or []),
        "reglas": [
            {"id": r.get("id"), "nombre": r.get("nombre"), "icono": r.get("icono")}
            for r in (mix.get("reglas") or []) if isinstance(r, dict)
        ],
        "reglas_texto": mix.get("texto", ""),
        "escena_activa_id": escena_activa.get("id"),
        "escena_activa_nombre": escena_activa.get("nombre"),
        "fase": table_state.get("phase", "narrativa"),
        "grid": {
            "visible": bool(table_state.get("grid_visible", True)),
            "grid_cm": table_state.get("grid_cm", 2.5),
            "mapa_url": table_state.get("mapa_url", ""),
        },
        "efectos": [
            {"nombre": e.get("nombre", ""), "tipo": e.get("tipo", "")}
            for e in (table_state.get("efectos") or []) if isinstance(e, dict)
        ],
        "sonidos_disponibles": [
            {"id": s.get("id"), "nombre": s.get("nombre"), "grupo": s.get("grupo")}
            for s in (ctx.get("sonidos_disponibles") or [])[:30]
            if isinstance(s, dict)
        ],
    }

    cast_items: list[dict] = []
    for p in ctx.get("personajes", []) or []:
        inventario = p.get("inventario_resumen") or []
        item: dict[str, Any] = {
            "id": p.get("id"),
            "nombre": p.get("nombre"),
            "kind": p.get("kind"),
            "emoji": p.get("emoji"),
            "hp": p.get("hp"),
            "hp_max": p.get("hp_max"),
            "inventario_resumen": [
                {"nombre": i.get("nombre"), "qty": i.get("qty"),
                 "seccion": i.get("seccion"), "icono": i.get("icono")}
                for i in inventario[:8] if isinstance(i, dict)
            ],
            "inventario_total_items": p.get("inventario_total_items", 0),
            "inventario_distintos": len(inventario),
        }
        if audience in ("dm", "players"):
            item["stats"] = p.get("stats", {}) or {}
        if es_dm:
            item["notas"] = p.get("notas", "")
        cast_items.append(item)

    tiradas = []
    for t in ctx.get("ultimas_tiradas", []) or []:
        if since_id is not None and int(t.get("id") or 0) <= since_id:
            continue
        tiradas.append({
            "id": t.get("id"), "expr": t.get("expr"), "tiradas": t.get("tiradas", []),
            "mod": t.get("mod", 0), "total": t.get("total"), "razon": t.get("razon", ""),
            "personaje": t.get("personaje", ""), "ts": t.get("ts", ""),
        })
    query_eventos = select(EventLog).order_by(EventLog.id.desc()).limit(50)
    eventos = []
    for e in session.exec(query_eventos).all():
        if since_id is not None and int(e.id or 0) <= since_id:
            continue
        eventos.append({
            "id": e.id, "ts": e.ts, "modulo": e.modulo, "tipo": e.tipo,
            "payload": loads(e.payload_json, {}),
        })
        if len(eventos) >= 20:
            break
    recent_items = {"tiradas": tiradas, "eventos": eventos, "since": since_id}

    npcs_items: list[dict] = []
    for n in ctx.get("npcs", []) or []:
        npc_item: dict[str, Any] = {
            "id": n.get("id"), "nombre": n.get("nombre"),
            "voz": n.get("voz", ""), "tono": n.get("tono", ""),
            "frases": list(n.get("frases") or [])[:3],
        }
        if es_dm:
            npc_item["notas"] = n.get("notas", "")
        npcs_items.append(npc_item)

    bib = ctx.get("biblioteca", {}) or {}
    sistema = bib.get("sistema_activo") or {}
    library_items: dict[str, Any] = {
        "catalogo_total": bib.get("catalogo_total", 0),
        "sistema_activo": (
            {k: sistema.get(k) for k in
             ("id", "titulo", "categoria_label", "motor", "icono", "genero_label")}
            if sistema else None
        ),
        "generadores": list(bib.get("generadores", []) or []),
        "ficha_resumen": str(bib.get("ficha_base", "") or "")[:600],
        "documentos_vinculados": [
            {"id": d.get("id"), "titulo": d.get("titulo"), "tipo": d.get("tipo")}
            for d in (bib.get("documentos_vinculados") or []) if isinstance(d, dict)
        ],
        "instruccion": str(bib.get("instruccion", "") or "")[:300],
    }
    if bib.get("personalizacion"):
        library_items["personalizacion_resumen"] = str(bib["personalizacion"])[:300]

    enlaces = session.exec(select(MiniLink).order_by(MiniLink.id)).all()
    minibase_items = {
        "configurado": bool((ctx.get("minibase") or {}).get("configurado")),
        "enlaces": int((ctx.get("minibase") or {}).get("enlaces", len(enlaces)) or 0),
        "enlaces_detalle": [
            {"external_key": e.external_key, "kind": e.kind,
             "nombre": e.nombre, "local_ref": e.local_ref}
            for e in enlaces[:10]
        ],
        "table_state": {
            "fase": table_state.get("phase", "narrativa"),
            "grid_visible": bool(table_state.get("grid_visible", True)),
            "grid_cm": table_state.get("grid_cm", 2.5),
            "mapa_url_presente": bool(table_state.get("mapa_url")),
            "efectos_total": len(table_state.get("efectos") or []),
            "tokens_total": len(table_state.get("tokens") or []),
        },
    }

    notes_items: dict[str, Any] = {"texto": ctx.get("notas_dm", "") or ""} if es_dm else {}

    return {
        "table": table_items,
        "cast": cast_items,
        "scene": _scene_payload(session, ctx, scene_id),
        "recent": recent_items,
        "npcs": npcs_items,
        "notes": notes_items,
        "library": library_items,
        "minibase": minibase_items,
    }


# ------------------------------------------------------------------ presupuesto
def _refresh_section_tokens(section: dict) -> None:
    for _ in range(3):
        section["tokens"] = _estimate_tokens(section)


def _refresh_pack(pack: dict, *, audience: str) -> None:
    for name in PRIORITY:
        section = pack[name]
        section["citations"] = _citations_for(name, section["items"], audience=audience)
        _refresh_section_tokens(section)
    vistas: set[str] = set()
    agregadas: list[dict] = []
    for name in PRIORITY:
        for cita in pack[name]["citations"]:
            if cita["ref"] not in vistas:
                vistas.add(cita["ref"])
                agregadas.append(cita)
    pack["citations"] = agregadas
    presupuesto = pack["meta"]["budget"]
    presupuesto["sections"] = {name: pack[name]["tokens"] for name in PRIORITY}
    truncadas = [name for name in PRIORITY if pack[name].get("truncated")]
    presupuesto["truncated"] = bool(truncadas)
    presupuesto["truncated_sections"] = truncadas


def _fit_pack(pack: dict, limit: int, *, audience: str) -> None:
    for _ in range(2000):
        _refresh_pack(pack, audience=audience)
        if _estimate_tokens(pack) <= limit:
            return
        recortada = False
        for name in reversed(PRIORITY):
            section = pack[name]
            if _trim_payload(name, section["items"]):
                section["truncated"] = True
                recortada = True
                break
        if not recortada:
            return


def _canonical_pack(pack: dict) -> dict:
    copia = copy.deepcopy(pack)
    meta = copia.get("meta") or {}
    meta.pop("generated_at", None)
    meta.pop("etag", None)
    # budget/meta.budget pueden ser el mismo dict compartido.
    for contenedor in (copia.get("budget"), meta.get("budget")):
        if isinstance(contenedor, dict):
            contenedor.pop("used", None)
    return copia


def _compute_etag(pack: dict) -> str:
    crudo = json.dumps(
        _canonical_pack(pack), ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(crudo.encode("utf-8")).hexdigest()


def _finalize_pack(pack: dict, *, audience: str) -> int:
    """Fija etag y budget.used (punto fijo) y devuelve used."""
    used = 0
    for _ in range(10):
        _refresh_pack(pack, audience=audience)
        pack["meta"]["etag"] = _compute_etag(pack)
        used = _estimate_tokens(pack)
        if pack["meta"]["budget"].get("used") == used:
            break
        pack["meta"]["budget"]["used"] = used
        if isinstance(pack.get("budget"), dict):
            pack["budget"]["used"] = used
    return used


# ------------------------------------------------------------------ API pública
def build_context_pack(session: Session, *, audience: str = "dm",
                       budget_tokens: int = 6000, since: Any = None,
                       scene_id: int | None = None) -> dict:
    """Compila el context pack resumido de la mesa bajo un presupuesto."""
    aud = _normalize_audience(audience)
    limit = _normalize_budget(budget_tokens)
    since_id = _parse_since(since)
    scene_id_int: int | None = None
    if scene_id is not None:
        try:
            scene_id_int = int(scene_id)
        except (TypeError, ValueError):
            scene_id_int = None

    ctx = build_context(session)
    payloads = _build_sections(
        session, ctx, audience=aud, since_id=since_id, scene_id=scene_id_int)

    sections: dict[str, dict] = {}
    for name in PRIORITY:
        sections[name] = {
            "items": payloads[name],
            "tokens": 0,
            "citations": _citations_for(name, payloads[name], audience=aud),
            "truncated": False,
        }
        _refresh_section_tokens(sections[name])

    # `used` se reserva con los dígitos del límite durante el ajuste: así el
    # punto fijo posterior nunca ocupa más que el placeholder estimado.
    presupuesto: dict[str, Any] = {
        "used": limit,
        "limit": limit,
        "sections": {name: sections[name]["tokens"] for name in PRIORITY},
        "truncated": False,
        "truncated_sections": [],
    }
    meta: dict[str, Any] = {
        "version": VERSION,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "audience": aud,
        "budget": presupuesto,
        "etag": _ETAG_PLACEHOLDER,
    }
    pack: dict[str, Any] = {"meta": meta, "budget": presupuesto}
    for name in PRIORITY:
        pack[name] = sections[name]
    pack["citations"] = []

    for _ in range(3):
        _fit_pack(pack, limit, audience=aud)
        used = _finalize_pack(pack, audience=aud)
        if used <= limit:
            break
    return pack


def get_context_pack_for_tool(*, audience: str = "dm",
                              budget_tokens: int = 6000, since: Any = None,
                              scene_id: int | None = None,
                              session: Session | None = None) -> dict:
    """Helper para MCP/tools: abre una `Session` y compila el context pack.

    Acepta una ``session`` opcional (para tests); si no se pasa, abre (y
    cierra) una sesión propia sobre el engine de la aplicación.
    """
    if session is not None:
        return build_context_pack(
            session, audience=audience, budget_tokens=budget_tokens,
            since=since, scene_id=scene_id)
    with Session(engine) as sesion:
        return build_context_pack(
            sesion, audience=audience, budget_tokens=budget_tokens,
            since=since, scene_id=scene_id)


# ------------------------------------------------------------------ endpoint
def _etag_coincide(if_none_match: str, etag: str) -> bool:
    for candidato in (if_none_match or "").split(","):
        valor = candidato.strip()
        if valor.startswith("W/"):
            valor = valor[2:].strip()
        valor = valor.strip('"')
        if valor == etag or valor == "*":
            return True
    return False


@router.get("/api/context/pack")
def context_pack(request: Request, audience: str = "dm", budget_tokens: int = 6000,
                 since: str | None = None, scene_id: int | None = None,
                 session: Session = Depends(get_session)):
    pack = build_context_pack(
        session, audience=audience, budget_tokens=budget_tokens,
        since=since, scene_id=scene_id)
    etag = pack["meta"]["etag"]
    quoted = f'"{etag}"'
    if _etag_coincide(request.headers.get("if-none-match", ""), etag):
        return Response(status_code=304, headers={"ETag": quoted})
    return JSONResponse(content=pack, headers={"ETag": quoted})
