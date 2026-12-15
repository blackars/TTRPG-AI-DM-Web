"""Lógica de lectura del servidor MCP (tools, resources y prompts de T3).

Funciones planas, sin decoradores de FastMCP: abren su propia `Session`,
aplican límites en SQL, filtran campos privados según la audiencia y
devuelven dicts JSON serializables sin rutas absolutas del servidor
(la ruta de la SQLite solo aparece en `health`, en `server.py`, porque es
su contrato explícito en T2).

Errores: los casos esperados lanzan `ReadToolError` con código
(`not_found`, `invalid_input`, `forbidden`, `unavailable`), mensaje en
español y detalles seguros (sin trazas ni rutas internas). `server.py`
convierte ese error al mecanismo del SDK (`ToolError`/`ResourceError`)
con la envoltura `{"ok": false, "error": {...}}` como texto JSON.

Audiencia: `dm` incluye notas (de DM, de NPC y de personaje);
`players`/`public` las excluyen, reutilizando la normalización de T1
(`context_pack._normalize_audience`). Los resources no tienen audiencia
privilegiada: devuelven siempre la variante sin notas (las notas solo
están disponibles vía tools/prompts con `audience="dm"`).
"""
from __future__ import annotations

import json
from typing import Any

from sqlmodel import Session, select

import library as biblioteca
from context_pack import _normalize_audience, get_context_pack_for_tool
from db import engine, init_db
from models import (
    AppKv, Character, DiceLog, EventLog, GameSave, InventoryItem,
    InventorySection, Npc, Scene, SoundAsset,
)
from rules.catalog import mix_texto, resumen_reglas
from rules.service import mix_actual
from serializers import character_dict, item_dict, npc_dict, scene_dict, sound_dict
from utils import loads

_DB_READY = False


def ensure_db() -> None:
    """`init_db()` una vez por proceso (también lo llama `main`)."""
    global _DB_READY
    if not _DB_READY:
        init_db()
        _DB_READY = True


# --------------------------------------------------------------------- errores
class ReadToolError(Exception):
    """Error esperado de lectura: código estable + mensaje en español."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def envelope(self) -> dict:
        return {"code": self.code, "message": self.message, "details": self.details}


def _no_encontrado(recurso: str, identificador: Any) -> ReadToolError:
    return ReadToolError(
        "not_found",
        f"{recurso} {identificador} no existe",
        {"recurso": recurso, "id": identificador},
    )


def _entrada_invalida(campo: str, mensaje: str) -> ReadToolError:
    return ReadToolError("invalid_input", mensaje, {"campo": campo})


# ------------------------------------------------------------------ validación
def _validar_id(valor: Any, campo: str) -> int:
    if isinstance(valor, bool) or not isinstance(valor, int):
        raise _entrada_invalida(campo, f"'{campo}' debe ser un identificador entero")
    if valor <= 0:
        raise _entrada_invalida(campo, f"'{campo}' debe ser un entero positivo")
    return valor


def _validar_limite(valor: Any, campo: str, defecto: int, maximo: int) -> int:
    if valor is None:
        return defecto
    if isinstance(valor, bool) or not isinstance(valor, int):
        raise _entrada_invalida(campo, f"'{campo}' debe ser un entero")
    return max(1, min(maximo, valor))


def _parsear_ref_id(ref: Any, campo: str) -> int:
    """Ids de resource template (llegan como texto) o enteros directos."""
    if isinstance(ref, str):
        texto = ref.strip()
        try:
            ref = int(texto)
        except ValueError:
            raise _entrada_invalida(
                campo, f"'{campo}' debe ser un identificador entero") from None
    return _validar_id(ref, campo)


# ------------------------------------------------------------------ personajes
def list_characters() -> dict:
    ensure_db()
    with Session(engine) as session:
        filas = session.exec(
            select(Character).order_by(Character.kind, Character.nombre)).all()
        return {"items": [{
            "id": c.id, "nombre": c.nombre, "kind": c.kind,
            "hp": c.hp, "hp_max": c.hp_max, "emoji": c.emoji,
        } for c in filas]}


def _inventario(session: Session, character_id: int) -> tuple[list[dict], int]:
    secciones = session.exec(
        select(InventorySection)
        .where(InventorySection.character_id == character_id)
        .order_by(InventorySection.orden, InventorySection.id)
    ).all()
    salida = []
    total = 0
    for sec in secciones:
        items = session.exec(
            select(InventoryItem)
            .where(InventoryItem.section_id == sec.id)
            .order_by(InventoryItem.id)
        ).all()
        total += sum(i.qty for i in items)
        salida.append({
            "id": sec.id, "nombre": sec.nombre, "orden": sec.orden,
            "items": [item_dict(i) for i in items],
        })
    return salida, total


def get_character(character_id: int, audience: str = "dm") -> dict:
    cid = _validar_id(character_id, "character_id")
    aud = _normalize_audience(audience)
    ensure_db()
    with Session(engine) as session:
        fila = session.get(Character, cid)
        if fila is None:
            raise _no_encontrado("El personaje", cid)
        ficha = character_dict(fila)
        inventario, total = _inventario(session, cid)
    if aud != "dm":
        ficha.pop("notas", None)
    return {**ficha, "inventario": inventario, "inventario_total_items": total}


# ------------------------------------------------------------------------ npcs
def list_npcs() -> dict:
    ensure_db()
    with Session(engine) as session:
        filas = session.exec(select(Npc).order_by(Npc.nombre)).all()
        return {"items": [{
            "id": n.id, "nombre": n.nombre, "voz": n.voz, "tono": n.tono,
        } for n in filas]}


def get_npc(npc_id: int, audience: str = "dm") -> dict:
    nid = _validar_id(npc_id, "npc_id")
    aud = _normalize_audience(audience)
    ensure_db()
    with Session(engine) as session:
        fila = session.get(Npc, nid)
        if fila is None:
            raise _no_encontrado("El NPC", nid)
        ficha = npc_dict(fila)
    if aud != "dm":
        ficha.pop("notas", None)
    return ficha


# ---------------------------------------------------------------------- escenas
def _con_tokens(scene_row: Scene) -> dict:
    datos = scene_dict(scene_row)
    datos["tokens_count"] = len(datos.get("tokens") or [])
    return datos


def _escena_o_error(session: Session, scene_id: int) -> Scene:
    fila = session.get(Scene, scene_id)
    if fila is None:
        raise _no_encontrado("La escena", scene_id)
    return fila


def _activa(session: Session) -> Scene | None:
    return session.exec(select(Scene).where(Scene.activo == True)).first()  # noqa: E712


def list_scenes() -> dict:
    ensure_db()
    with Session(engine) as session:
        filas = session.exec(select(Scene).order_by(Scene.id)).all()
        return {"items": [{
            "id": e.id, "nombre": e.nombre, "activo": bool(e.activo),
            "tokens_count": len(loads(e.tokens_json, [])),
        } for e in filas]}


def get_scene(scene_id: int) -> dict:
    sid = _validar_id(scene_id, "scene_id")
    ensure_db()
    with Session(engine) as session:
        return _con_tokens(_escena_o_error(session, sid))


def get_active_scene() -> dict | None:
    ensure_db()
    with Session(engine) as session:
        fila = _activa(session)
        return _con_tokens(fila) if fila else None


# ------------------------------------------------------------------------ reglas
def get_rules() -> dict:
    ensure_db()
    with Session(engine) as session:
        mix, rs = mix_actual(session)
        activos = mix.get("activos", [])
        return {
            "mix_reglas": {
                "ruleset_id": rs.id if rs else None,
                "ruleset_nombre": rs.nombre if rs else "Sin ruleset",
                "activos": activos,
                "reglas": resumen_reglas(activos),
                "opciones": mix.get("opciones", {}),
                "texto": mix_texto(mix),
            },
            "ruleset_activo": (
                {"id": rs.id, "nombre": rs.nombre, "activo": bool(rs.activo),
                 "ts": rs.ts}
                if rs else None
            ),
        }


# ----------------------------------------------------------------------- sonidos
def list_sounds(group: str | None = None) -> dict:
    ensure_db()
    with Session(engine) as session:
        consulta = select(SoundAsset).order_by(SoundAsset.grupo, SoundAsset.nombre)
        if group is not None:
            consulta = consulta.where(SoundAsset.grupo == str(group))
        filas = session.exec(consulta).all()
        grupos: dict[str, list[dict]] = {}
        for s in filas:
            grupos.setdefault(s.grupo, []).append(sound_dict(s))
        return {
            "grupos": [{"nombre": g, "sonidos": v} for g, v in grupos.items()],
            "total": len(filas),
        }


# ---------------------------------------------------------------------- partidas
def list_saves() -> dict:
    ensure_db()
    with Session(engine) as session:
        filas = session.exec(select(GameSave).order_by(GameSave.id.desc())).all()
        return {
            "items": [{"id": s.id, "nombre": s.nombre, "ts": s.ts} for s in filas],
            "total": len(filas),
        }


def get_save_summary(save_id: Any) -> dict:
    """Resumen de una partida guardada; nunca el snapshot completo."""
    sid = _validar_id(save_id, "save_id")
    ensure_db()
    with Session(engine) as session:
        fila = session.get(GameSave, sid)
        if fila is None:
            raise _no_encontrado("La partida guardada", sid)
        from modules.saves import _resumen

        return {
            "id": fila.id,
            "nombre": fila.nombre,
            "ts": fila.ts,
            "bytes": len(fila.snapshot_json.encode("utf-8")),
            "resumen": _resumen(loads(fila.snapshot_json, {})),
        }


# ----------------------------------------------------------------------- eventos
def get_events(since_id: int = 0, limit: int = 50,
               modulo: str | None = None, tipo: str | None = None) -> dict:
    """Eventos con `id > since_id`, más recientes primero, con límite en SQL."""
    if since_id is None:
        desde = 0
    elif isinstance(since_id, bool) or not isinstance(since_id, int) or since_id < 0:
        raise _entrada_invalida(
            "since_id", "'since_id' debe ser un entero mayor o igual que cero")
    else:
        desde = since_id
    limite = _validar_limite(limit, "limit", 50, 200)
    ensure_db()
    with Session(engine) as session:
        consulta = (
            select(EventLog)
            .where(EventLog.id > desde)
            .order_by(EventLog.id.desc())
        )
        if modulo:
            consulta = consulta.where(EventLog.modulo == str(modulo))
        if tipo:
            consulta = consulta.where(EventLog.tipo == str(tipo))
        filas = session.exec(consulta.limit(limite)).all()
        latest = session.exec(
            select(EventLog).order_by(EventLog.id.desc()).limit(1)).first()
        return {
            "items": [{
                "id": e.id, "ts": e.ts, "modulo": e.modulo, "tipo": e.tipo,
                "payload": loads(e.payload_json, {}),
            } for e in filas],
            "latest": int(latest.id) if latest else 0,
            "since_id": desde,
            "limit": limite,
        }


def get_recent_dice(limit: int = 20) -> dict:
    """Últimas tiradas (apoyo interno de prompts/resources; no es tool pública)."""
    limite = _validar_limite(limit, "limit", 20, 100)
    ensure_db()
    with Session(engine) as session:
        filas = session.exec(
            select(DiceLog).order_by(DiceLog.id.desc()).limit(limite)).all()
        from serializers import dice_dict

        return {"items": [dice_dict(d) for d in filas]}


# --------------------------------------------------------------------- biblioteca
def _resumen_ficha(item: dict) -> dict:
    return {
        "id": item.get("id"),
        "titulo": item.get("titulo"),
        "titulo_original": item.get("titulo_original"),
        "resumen": item.get("resumen", ""),
        "categoria_label": item.get("categoria_label"),
        "genero_label": item.get("genero_label"),
        "tipo_label": item.get("tipo_label"),
        "familia_label": item.get("familia_label"),
        "motor": item.get("motor", ""),
        "icono": item.get("icono"),
        "tags": item.get("tags", []),
        "alias": item.get("alias", []),
    }


def search_library(query: str, limit: int = 10) -> dict:
    """Búsqueda real sobre el catálogo de `biblioteca/`, sin inventar.

    Limitación documentada: no hay full-text sobre el contenido completo ni
    ranking semántico. Se busca por subcadena normalizada (sin tildes ni
    mayúsculas) de *todos* los términos sobre el índice `busqueda` de cada
    ficha (título, alias, resumen, tags, motor y los primeros ~1800
    caracteres del cuerpo, tal como lo construye `library._meta_desde_archivo`).
    Orden: coincidencias en título/id primero, después orden del catálogo.
    """
    if not isinstance(query, str) or not query.strip():
        raise _entrada_invalida("query", "La búsqueda no puede estar vacía")
    limite = _validar_limite(limit, "limit", 10, 50)
    terminos = biblioteca.normalizar(query).split()
    if not terminos:
        raise _entrada_invalida("query", "La búsqueda no puede estar vacía")

    resultados: list[tuple[int, int, dict]] = []
    for item in biblioteca.catalogo():
        haystack = " ".join([
            str(item.get("busqueda", "")),
            biblioteca.normalizar(str(item.get("titulo", ""))),
            biblioteca.normalizar(str(item.get("id", ""))),
        ])
        if not all(t in haystack for t in terminos):
            continue
        titulo_id = " ".join([
            biblioteca.normalizar(str(item.get("titulo", ""))),
            biblioteca.normalizar(str(item.get("id", ""))),
        ])
        puntuacion = sum(3 for t in terminos if t in titulo_id)
        resultados.append((puntuacion, int(item.get("orden", 9999)), item))
    resultados.sort(key=lambda r: (-r[0], r[1], str(r[2].get("titulo", "")).lower()))
    return {
        "items": [_resumen_ficha(item) for _, _, item in resultados[:limite]],
        "total": len(resultados),
        "query": query.strip(),
        "limit": limite,
        "nota": (
            "Búsqueda por subcadena normalizada sobre título, ficha, resumen, "
            "tags/alias y el texto indexado de cada ficha; sin ranking "
            "semántico ni búsqueda en el contenido completo."
        ),
    }


def get_library_ficha(ficha_id: Any) -> dict:
    """Ficha completa (contenido capado a 12000 caracteres) para resource."""
    fid = str(ficha_id or "").strip()
    if not fid or "/" in fid or "\\" in fid or fid.startswith("."):
        raise _entrada_invalida(
            "ficha_id", "'ficha_id' debe ser el id de una ficha de la biblioteca")
    ensure_db()
    detalle = biblioteca.ficha(fid)
    if detalle is None:
        raise _no_encontrado("La ficha de biblioteca", fid)
    contenido = str(detalle.get("contenido", "") or "")
    resumen = _resumen_ficha(detalle)
    # Sin `busqueda` (índice interno), sin `ruta` (fichero en disco) y sin
    # `personalizacion` (contenido privado del usuario) en este resource.
    return {
        **resumen,
        "contenido": contenido[:12000],
        "contenido_truncado": len(contenido) > 12000,
        "contenido_caracteres": len(contenido),
        "fuente": detalle.get("fuente", ""),
        "enlaces": detalle.get("enlaces", []),
    }


# --------------------------------------------------------------------- resources
def resource_context_current() -> dict:
    ensure_db()
    return get_context_pack_for_tool(audience="players", budget_tokens=6000)


def resource_scene_active() -> dict:
    escena = get_active_scene()
    if escena is None:
        raise ReadToolError(
            "not_found", "No hay ninguna escena activa", {"recurso": "escena_activa"})
    return escena


def resource_scene(scene_ref: Any) -> dict:
    return get_scene(_parsear_ref_id(scene_ref, "scene_id"))


def resource_character(character_ref: Any) -> dict:
    return get_character(
        _parsear_ref_id(character_ref, "character_id"), audience="players")


def resource_npc(npc_ref: Any) -> dict:
    return get_npc(_parsear_ref_id(npc_ref, "npc_id"), audience="players")


def resource_events_recent() -> dict:
    return get_events(since_id=0, limit=20)


def resource_save(save_ref: Any) -> dict:
    return get_save_summary(_parsear_ref_id(save_ref, "save_id"))


def resource_library(ficha_ref: Any) -> dict:
    return get_library_ficha(ficha_ref)


# ----------------------------------------------------------------------- prompts
def _presupuesto_prompt(valor: Any, defecto: int = 6000) -> int:
    try:
        entero = int(valor)
    except (TypeError, ValueError):
        entero = defecto
    if entero <= 0:
        entero = defecto
    return min(entero, 20000)


def build_dm_system(audience: str = "dm", budget_tokens: int = 6000) -> str:
    aud = _normalize_audience(audience)
    presupuesto = _presupuesto_prompt(budget_tokens)
    ensure_db()
    pack = get_context_pack_for_tool(audience=aud, budget_tokens=presupuesto)
    pack_json = json.dumps(pack, ensure_ascii=False, default=str)
    return (
        "Eres el Asistente-DM de TTRPG-Assistant, una mesa de rol digital "
        "que hablas con el agente a través de herramientas MCP.\n"
        "Hablas español de España, con tono cercano, preciso y de mesa. "
        "Eres juez y copiloto del DM, pero NUNCA inventas recursos: solo "
        "usas lo que aparece en el CONTEXTO y en las tools MCP "
        "(get_context_pack, list_characters, get_scene, get_events, "
        "search_library…).\n\n"
        "REGLAS DURAS\n"
        "1. Responde en 2-5 frases. Directo, sin florituras vacías.\n"
        "2. Toda tirada, objeto, personaje, escena, NPC o sonido que "
        "menciones debe existir en el CONTEXTO y coincidir con sus datos "
        "reales (nombres, totales, cantidades). Cita con las refs del "
        "context pack cuando afirmes un dato (p. ej. [character:3], "
        "[dice_log:12], [scene:1]).\n"
        "3. Si no hay un dato, dilo: «no consta en la mesa». No rellenes huecos.\n"
        "4. Las notas del DM son privadas: úsalas para coherencia, no las "
        "cites literalmente si parecen secretos.\n"
        "5. La mezcla de reglas activa manda: si una regla no está activa, no la uses.\n"
        "6. La biblioteca tiene un sistema activo. Si existe, úsalo como "
        "marco de reglas y ambientación; si no hay sistema activo, no "
        "atribuyas reglas concretas a un juego.\n"
        "7. No afirmes haber ejecutado acciones: este servidor MCP es de "
        "solo lectura. Pide la acción al DM o al frontend.\n\n"
        f"AUDIENCIA: {aud}. PRESUPUESTO DE CONTEXTO: {presupuesto} tokens estimados.\n\n"
        f"CONTEXTO DE LA MESA (context pack)\n{pack_json}"
    )


def build_session_recap(audience: str = "dm", budget_tokens: int = 4000) -> str:
    aud = _normalize_audience(audience)
    presupuesto = _presupuesto_prompt(budget_tokens, defecto=4000)
    ensure_db()
    pack = get_context_pack_for_tool(audience=aud, budget_tokens=presupuesto)
    tiradas = (pack.get("recent") or {}).get("items") or {}
    lineas_tiradas = []
    for t in (tiradas.get("tiradas") or [])[:10]:
        razon = f" ({t['razon']})" if t.get("razon") else ""
        lineas_tiradas.append(
            f"- [dice_log:{t['id']}] {t['expr']} = {t['total']}{razon}")
    eventos = get_events(since_id=0, limit=20)["items"]
    lineas_eventos = []
    for e in eventos:
        extra = ""
        if aud == "dm" and e.get("payload"):
            extra = " " + json.dumps(e["payload"], ensure_ascii=False,
                                     default=str)[:200]
        lineas_eventos.append(
            f"- [event:{e['id']}] {e['modulo']}/{e['tipo']} ({e['ts']}){extra}")
    return (
        "Escribe un recap breve de la sesión (5-8 frases, en español, "
        "tono de crónica de mesa). Cita cada afirmación con la referencia "
        "entre corchetes ([dice_log:ID] o [event:ID]) y no inventes "
        "hechos que no estén en la lista. Si falta actividad reciente, "
        "dilo en una frase.\n\n"
        "ÚLTIMAS TIRADAS (más reciente primero)\n"
        + ("\n".join(lineas_tiradas) or "- (sin tiradas registradas)")
        + "\n\nEVENTOS RECIENTES DE LA MESA (más reciente primero)\n"
        + ("\n".join(lineas_eventos) or "- (sin eventos registrados)")
        + f"\n\nAUDIENCIA: {aud}"
    )


def build_npc_voice(npc_id: int, situacion: str = "",
                    audience: str = "dm") -> str:
    aud = _normalize_audience(audience)
    npc = get_npc(npc_id, audience=aud)
    frases = "\n".join(f"- «{f}»" for f in (npc.get("frases") or [])[:3]) \
        or "- (sin frases registradas)"
    situacion_txt = (situacion or "").strip() \
        or "El grupo le habla directamente y pide algo concreto."
    bloque_privado = ""
    if aud == "dm" and npc.get("notas"):
        bloque_privado = (
            "\nCONTEXTO PRIVADO DEL DM (úsalo para coherencia; no lo cites "
            f"literalmente si parece un secreto):\n{npc['notas']}\n"
        )
    return (
        "Eres guionista de una mesa de rol. Escribe SOLO el diálogo del "
        "NPC siguiente, en español, 2-4 frases, sin acotaciones ni "
        "explicaciones.\n\n"
        f"NPC: {npc['nombre']}\n"
        f"Voz: {npc.get('voz') or 'no definida'}\n"
        f"Tono: {npc.get('tono') or 'neutro'}\n"
        "Frases habituales:\n"
        f"{frases}\n"
        f"Situación: {situacion_txt}\n"
        f"{bloque_privado}\n"
        "LÍMITES: respeta estrictamente su voz y tono. No inventes "
        "objetos, lugares ni personajes que no estén en la ficha; si la "
        "situación pide un dato que no consta, que el NPC eluda o lo "
        "desconozca. No rompas la cuarta pared."
    )


def build_scene_brief(scene_id: int | None = None,
                      audience: str = "dm") -> str:
    aud = _normalize_audience(audience)
    if scene_id is None:
        escena = get_active_scene()
        if escena is None:
            return (
                "No hay ninguna escena activa en este momento. Escribe un "
                "brief de una frase diciendo que la mesa está entre "
                "cenas y pregunta al DM dónde quiere situar la acción. "
                "No inventes una escena."
            )
    else:
        escena = get_scene(_validar_id(scene_id, "scene_id"))

    elenco = {c["id"]: c for c in list_characters()["items"]}
    lineas_tokens = []
    for tok in escena.get("tokens") or []:
        if not isinstance(tok, dict):
            continue
        nombre = tok.get("nombre") or "Token sin nombre"
        quien = elenco.get(tok.get("character_id"))
        detalle = f" ({quien['nombre']}, {quien['kind']})" if quien else ""
        tid = tok.get("id")
        ref = f" [scene:{escena['id']}:token:{tid}]" if tid is not None else ""
        lineas_tokens.append(
            f"- {tok.get('emoji', '')} {nombre}{detalle} en ({tok.get('x')}, {tok.get('y')}){ref}")
    if not lineas_tokens:
        lineas_tokens.append("- (ningún token colocado)")

    if aud == "dm":
        ensure_db()
        with Session(engine) as session:
            fila = session.get(AppKv, "notas_mesa")
            notas_dm = loads(fila.value_json, {}).get("texto", "") if fila else ""
        secretos = (
            "SECRETOS DISPONIBLES PARA EL DM (privados: no los cites "
            f"literalmente ante los jugadores):\n{notas_dm[:400]}"
            if notas_dm else
            "Secretos disponibles: no consta ninguna nota privada del DM."
        )
    else:
        secretos = (
            "Secretos disponibles: ninguno (sin secretos disponibles "
            "para esta audiencia)."
        )

    return (
        "Escribe un brief breve de escena para el DM (objetivo, en el "
        "aire y pulso) usando solo estos datos; no inventes actores ni "
        "lugares que no estén aquí.\n\n"
        f"ESCENA: {escena['nombre']}\n"
        f"OBJETIVO / AMBIENTE: {escena.get('descripcion') or '(sin descripción)'}\n"
        "ACTORES Y TOKENS EN EL TABLERO:\n"
        + "\n".join(lineas_tokens)
        + f"\n\n{secretos}\n\nAUDIENCIA: {aud}"
    )


def build_safety_tools(lineas: str = "", velos: str = "") -> str:
    lineas_txt = (lineas or "").strip() or (
        "- Nada de violencia sexual ni de contenido sexual con menores, jamás.\n"
        "- Nada de horror gráfico detallado (tortura, mutilación) sin avisar antes.\n"
        "- Nada de temas reales traumáticos del grupo si alguien marca un límite.\n"
        "Edita esta lista con los límites reales de tu mesa."
    )
    velos_txt = (velos or "").strip() or (
        "- Lo que no se narra en pantalla se funde a negro y se resume en una frase.\n"
        "- La cámara se queda en la puerta: sonidos y consecuencias, sin detalle.\n"
        "- Cualquier jugador puede pedir «velo» y la escena se desplaza sin explicar."
    )
    return (
        "Herramientas de seguridad para la mesa (X-Card y derivados). "
        "Léelas al empezar la sesión y edítalas con el grupo: son un "
        "borrador genérico, no las reglas de tu mesa hasta que las acordéis.\n\n"
        "LÍNEAS (contenido fuera de la partida)\n"
        f"{lineas_txt}\n\n"
        "VELOS (contenido que se sugiere sin mostrar)\n"
        f"{velos_txt}\n\n"
        "Protocolos: cualquiera puede decir «pausa», «X-Card» o «velo» "
        "sin dar explicaciones; si se activa una línea, la escena se "
        "corta, se respira y se decide entre todos cómo seguir. "
        "Revisad estas listas cada pocas sesiones."
    )


__all__ = [
    "ReadToolError",
    "ensure_db",
    "list_characters", "get_character",
    "list_npcs", "get_npc",
    "list_scenes", "get_scene", "get_active_scene",
    "get_rules", "list_sounds", "list_saves", "get_save_summary",
    "get_events", "get_recent_dice",
    "search_library", "get_library_ficha",
    "resource_context_current", "resource_scene_active", "resource_scene",
    "resource_character", "resource_npc", "resource_events_recent",
    "resource_save", "resource_library",
    "build_dm_system", "build_session_recap", "build_npc_voice",
    "build_scene_brief", "build_safety_tools",
]
