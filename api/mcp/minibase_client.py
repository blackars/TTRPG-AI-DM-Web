"""Cliente reutilizable de MiniBase (T6): REST con fallback degradado.

Configuración por entorno (leída en cada uso, para poder cambiarla en tests
y sin reconstruir el singleton):

- `MINIBASE_URL`: base del API de MiniBase (vacía = no configurado; ningún
  método lanza excepción, todo devuelve `configured=False`).
- `MINIBASE_TOKEN`: Bearer. En el MiniBase actual debe ser un JWT válido de
  Supabase Auth del dueño de la colección; uno inventado devuelve 401.
  Nunca se loggea y solo se envía a `MINIBASE_URL`.
- `MINIBASE_TIMEOUT` (defecto 5 s) y `MINIBASE_TRANSPORT=rest|mcp`
  (defecto rest; `mcp` responde `unavailable` porque MiniBase aún no tiene
  servidor MCP: no se asume que exista).
- `MINIBASE_TIMEOUT` inválido cae al defecto.

Resiliencia: reintento ligero en GET (2 intentos), circuit breaker simple
(3 operaciones fallidas → 30 s de pausa sin tocar la red) y caché de 30 s
para búsquedas. Los métodos nunca lanzan por red/configuración: devuelven
dicts con `ok`, `configured`, `status` y `error` controlados.

La normalización (`normalizar_mini` y familia) es la única del proyecto:
la comparten el adapter HTTP (`modules/minibase.py`) y las tools MCP. El
contrato de búsqueda conserva las claves históricas del adapter
(`id, nombre, tipo, codigo, imagen, lore`); el detalle y el dataset añaden
campos estables sobre la forma real de MiniBase (ficha plana con `name`,
`story`, tags como lista, universo/facciones como objetos, IA y vistas).
El vector `embedding` del dataset **nunca** sale del cliente: se sustituye
por `embedding_presente`.
"""
from __future__ import annotations

import copy
import logging
import os
import threading
import time
from datetime import datetime
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import requests

logger = logging.getLogger("ttrpg_mcp.minibase")

_TIMEOUT_DEFECTO = 5.0
_REINTENTOS_GET = 2
_FALLOS_BREAKER = 3
_PAUSA_BREAKER_S = 30.0
_CACHE_BUSQUEDA_S = 30.0
_FILTROS_PERMITIDOS = (
    "type", "tag", "tags", "universe_id", "faction_id", "main_color",
    "secondary_color", "bioform", "material", "height_mm",
    "radius_of_base_mm", "diameter_mm", "designer", "painted_by", "label",
    "character_origin", "year", "size_category", "paint_status",
    "grid_cells",
)

_CACHE: dict[tuple, tuple[float, dict]] = {}
_CACHE_LOCK = threading.Lock()
_instancia: "MiniBaseClient | None" = None


def _ahora_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def sin_credenciales(url: str) -> str:
    """URL sin userinfo (para exponerla sin filtrar credenciales embebidas)."""
    try:
        partes = urlsplit(url or "")
    except ValueError:
        return ""
    host = partes.hostname or ""
    netloc = host
    if partes.port:
        netloc = f"{host}:{partes.port}"
    return urlunsplit((partes.scheme, netloc, partes.path.rstrip("/"), "", ""))


def _dict_o_lista(valor: Any) -> dict:
    """Primer elemento si viene como lista (joins 1-1 de Supabase), o {}."""
    if isinstance(valor, list):
        valor = valor[0] if valor else {}
    return valor if isinstance(valor, dict) else {}


def normalizar_mini(m: dict) -> dict:
    """Mini de búsqueda/generico al contrato histórico del adapter (6 claves)."""
    m = m if isinstance(m, dict) else {}
    lore = _dict_o_lista(m.get("lore"))
    imagen = (
        m.get("cover_url") or m.get("secure_url") or m.get("thumbnail")
        or m.get("image") or m.get("imagen") or ""
    )
    if not imagen:
        for vista in m.get("images") or m.get("imagenes") or []:
            if isinstance(vista, dict) and vista.get("secure_url"):
                imagen = vista["secure_url"]
                break
    texto_lore = (
        m.get("story") or lore.get("story") or m.get("comment")
        or lore.get("comment")
        or (m.get("lore") if isinstance(m.get("lore"), str) else "")
        or m.get("descripcion") or m.get("description") or ""
    )
    return {
        "id": m.get("id") or m.get("mini_id") or m.get("slug"),
        "nombre": m.get("name") or m.get("nombre") or m.get("title")
                or m.get("label") or "Mini sin nombre",
        "tipo": m.get("type") or m.get("tipo") or "mini",
        "codigo": (m.get("code_or_reference") or lore.get("code_or_reference")
                   or m.get("external_key") or m.get("slug") or ""),
        "imagen": imagen,
        "lore": str(texto_lore)[:300],
    }


def _vista_normalizada(v: dict) -> dict:
    return {
        "view_type": v.get("view_type"),
        "url": v.get("secure_url") or v.get("url") or "",
        "width": v.get("width"),
        "height": v.get("height"),
        "phash": v.get("phash"),
    }


def normalizar_detalle(m: dict) -> dict:
    """Ficha completa normalizada (GET /api/minis/{id} o ficha del dataset)."""
    m = m if isinstance(m, dict) else {}
    base = normalizar_mini(m)
    lore = _dict_o_lista(m.get("lore"))
    universo_crudo = m.get("universe")
    universo = None
    if isinstance(universo_crudo, dict):
        universo = {"id": universo_crudo.get("id"),
                    "nombre": universo_crudo.get("name") or universo_crudo.get("nombre"),
                    "slug": universo_crudo.get("slug")}
    elif universo_crudo:
        universo = {"id": m.get("universe_id"), "nombre": str(universo_crudo),
                    "slug": None}
    elif m.get("universe_id"):
        universo = {"id": m.get("universe_id"), "nombre": None, "slug": None}
    facciones = []
    for f in m.get("factions") or []:
        if isinstance(f, dict):
            facciones.append({"id": f.get("id"),
                              "nombre": f.get("name") or f.get("nombre"),
                              "slug": f.get("slug")})
        elif f:
            facciones.append({"id": None, "nombre": str(f), "slug": None})
    imagenes = [
        _vista_normalizada(v) for v in (m.get("images") or m.get("views") or [])
        if isinstance(v, dict)
    ]
    return {
        **base,
        "slug": m.get("slug"),
        "historia": str(m.get("story") or lore.get("story") or "")[:2000],
        "comentario": str(
            m.get("comment") or lore.get("comment") or "")[:1000],
        "tags": [str(t) for t in (m.get("tags") or []) if t],
        "universo": universo,
        "facciones": facciones,
        "sistema": m.get("system"),
        "rol": m.get("role"),
        "url": m.get("url"),
        "disenador": m.get("designer"),
        "pintor": m.get("painted_by"),
        "etiqueta": m.get("label"),
        "origen": m.get("character_origin") or lore.get("character_origin"),
        "anio": m.get("year") or lore.get("year"),
        "imagenes": imagenes,
        "ia": {
            "size_category": m.get("size_category"),
            "paint_status": m.get("paint_status"),
            "aliases": m.get("aliases") or [],
            "grid_cells": m.get("grid_cells"),
            "role": m.get("role"),
            "system": m.get("system"),
            "faction": m.get("faction"),
            "play_count": m.get("play_count") or 0,
            "is_favorite": bool(m.get("is_favorite")),
            "universe_id": m.get("universe_id"),
            "faction_id": m.get("faction_id"),
        },
    }


def normalizar_dataset(crudo: dict) -> dict:
    """Dataset (visión/CV) normalizado; el embedding se reduce a un flag."""
    crudo = crudo if isinstance(crudo, dict) else {}
    ficha = normalizar_detalle(crudo.get("ficha") or {})
    ia_cruda = crudo.get("ia") if isinstance(crudo.get("ia"), dict) else {}
    ia = {
        **ficha["ia"],
        **{k: v for k, v in ia_cruda.items() if v is not None},
    }
    universo_crudo = crudo.get("universe")
    universo = None
    if isinstance(universo_crudo, dict):
        universo = {"id": universo_crudo.get("id"),
                    "nombre": universo_crudo.get("name") or universo_crudo.get("nombre"),
                    "slug": universo_crudo.get("slug")}
    elif universo_crudo:
        universo = {"id": None, "nombre": str(universo_crudo), "slug": None}
    facciones = []
    for f in crudo.get("factions") or []:
        if isinstance(f, dict):
            facciones.append({"id": f.get("id"),
                              "nombre": f.get("name") or f.get("nombre"),
                              "slug": f.get("slug")})
        elif f:
            facciones.append({"id": None, "nombre": str(f), "slug": None})
    imagenes = [
        _vista_normalizada(v) for v in (crudo.get("views") or [])
        if isinstance(v, dict) and (v.get("secure_url") or v.get("url"))
    ]
    if not imagenes:
        imagenes = ficha["imagenes"]
    return {
        "mini_id": crudo.get("mini_id") or ficha["id"],
        "ficha": ficha,
        "universo": universo,
        "facciones": facciones,
        "ia": ia,
        "imagenes": imagenes,
        "embedding_presente": bool(crudo.get("embedding")),
        "mode": crudo.get("mode"),
    }


class MiniBaseClient:
    """Cliente REST de MiniBase con degradación elegante (nunca lanza)."""

    def __init__(self, base_url: str | None = None, token: str | None = None,
                 timeout: float | None = None, transport: str | None = None,
                 http_session: Any = None):
        self._base_url = base_url
        self._token = token
        self._timeout = timeout
        self._transport = transport
        self._http = http_session
        self._fallos = 0
        self._bloqueado_hasta = 0.0
        self._lock = threading.Lock()
        self.ultima_comprobacion: dict | None = None

    # ------------------------------------------------------------ config
    @property
    def base_url(self) -> str:
        if self._base_url is not None:
            return str(self._base_url).strip().rstrip("/")
        from ai import config as ai_config

        ai_config.load_env()
        return (os.environ.get("MINIBASE_URL") or "").strip().rstrip("/")

    @property
    def url_publica(self) -> str:
        return sin_credenciales(self.base_url)

    @property
    def token(self) -> str:
        if self._token is not None:
            return str(self._token).strip()
        from ai import config as ai_config

        ai_config.load_env()
        return (os.environ.get("MINIBASE_TOKEN") or "").strip()

    @property
    def timeout(self) -> float:
        if self._timeout is not None:
            try:
                return max(0.5, min(30.0, float(self._timeout)))
            except (TypeError, ValueError):
                return _TIMEOUT_DEFECTO
        crudo = os.environ.get("MINIBASE_TIMEOUT")
        if crudo is None:
            return _TIMEOUT_DEFECTO
        try:
            return max(0.5, min(30.0, float(crudo)))
        except ValueError:
            return _TIMEOUT_DEFECTO

    @property
    def transport(self) -> str:
        valor = self._transport if self._transport is not None \
            else os.environ.get("MINIBASE_TRANSPORT")
        valor = str(valor or "rest").strip().lower()
        return valor if valor in ("rest", "mcp") else "rest"

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    # -------------------------------------------------------------- interno
    def _headers(self) -> dict:
        cabeceras = {"Accept": "application/json"}
        token = self.token
        if token:
            cabeceras["Authorization"] = f"Bearer {token}"
        return cabeceras

    def _enviar(self, method: str, ruta: str, **kwargs):
        cliente = self._http if self._http is not None else requests
        funcion = cliente.get if method == "GET" else cliente.post
        return funcion(ruta, headers=self._headers(),
                       timeout=self.timeout, **kwargs)

    def _registrar_resultado(self, ok: bool, status: int | None) -> None:
        self.ultima_comprobacion = {
            "ts": _ahora_iso(), "ok": bool(ok), "status": status}
        with self._lock:
            if ok:
                self._fallos = 0
                self._bloqueado_hasta = 0.0
            else:
                self._fallos += 1
                if self._fallos >= _FALLOS_BREAKER:
                    self._bloqueado_hasta = time.monotonic() + _PAUSA_BREAKER_S

    def _resultado_error(self, mensaje: str, *, status: int | None = None,
                         detalle: str = "") -> dict:
        return {
            "ok": False,
            "configured": self.configured,
            "status": status,
            "error": mensaje,
            "detalle": (detalle or "")[:200],
        }

    def _peticion(self, method: str, ruta: str, *, params: dict | None = None,
                  json_body: Any = None, reintentable: bool = True):
        """Devuelve (response, None) o (None, resultado_error). Nunca lanza."""
        if not self.configured:
            return None, self._resultado_error(
                "MINIBASE_URL no configurada", status=None)
        if self.transport != "rest":
            return None, self._resultado_error(
                "Transporte MCP de MiniBase no disponible todavía; "
                "usa MINIBASE_TRANSPORT=rest")
        with self._lock:
            bloqueado = time.monotonic() < self._bloqueado_hasta
        if bloqueado:
            return None, self._resultado_error(
                "MiniBase en pausa tras fallos repetidos "
                "(circuit breaker, 30 s)")

        url = f"{self.base_url}{ruta}"
        intentos = _REINTENTOS_GET if (reintentable and method == "GET") else 1
        ultimo_error = "MiniBase no responde"
        for intento in range(intentos):
            try:
                if method == "GET":
                    respuesta = self._enviar(method, url, params=params)
                else:
                    respuesta = self._enviar(method, url, json=json_body)
            except requests.RequestException as exc:
                ultimo_error = f"MiniBase no responde ({type(exc).__name__})"
                continue
            status = int(getattr(respuesta, "status_code", 0) or 0)
            self._registrar_resultado(status < 400, status or None)
            if status >= 500 and reintentable and intento < intentos - 1:
                continue
            if status >= 400:
                if status in (401, 403):
                    mensaje = (f"MiniBase rechazó el token (HTTP {status}): "
                               "revisa que MINIBASE_TOKEN sea un JWT válido "
                               "de Supabase Auth del dueño de la colección")
                elif status == 404:
                    mensaje = "MiniBase: recurso no encontrado (HTTP 404)"
                else:
                    mensaje = f"MiniBase HTTP {status}"
                return None, self._resultado_error(
                    mensaje, status=status,
                    detalle=str(getattr(respuesta, "text", "") or ""))
            return respuesta, None

        self._registrar_resultado(False, None)
        return None, self._resultado_error(ultimo_error)

    @staticmethod
    def _json_de(respuesta) -> Any:
        return respuesta.json()

    # -------------------------------------------------------------- métodos
    def health(self) -> dict:
        respuesta, error = self._peticion("GET", "/health")
        if error is not None:
            return {**error, "detalle": error.get("detalle", "")}
        return {
            "ok": True,
            "configured": True,
            "status": int(respuesta.status_code),
            "detalle": str(getattr(respuesta, "text", "") or "")[:200],
            "error": None,
        }

    def search(self, query: str = "", limit: int = 12,
               filters: dict | None = None) -> dict:
        limite = max(1, min(100, int(limit or 12)))
        params: dict[str, Any] = {"q": str(query or ""), "page_size": limite}
        for clave in _FILTROS_PERMITIDOS:
            valor = (filters or {}).get(clave)
            if valor not in (None, ""):
                params[clave] = valor

        clave_cache = (str(query or ""), limite,
                       tuple(sorted((str(k), str(v)) for k, v in params.items()
                                    if k not in ("q", "page_size"))))
        with _CACHE_LOCK:
            guardado = _CACHE.get(clave_cache)
            if guardado and guardado[0] > time.monotonic():
                return copy.deepcopy(guardado[1])

        respuesta, error = self._peticion(
            "GET", "/api/minis", params=params)
        if error is not None:
            return {**error, "items": [], "total": 0}
        try:
            crudo = respuesta.json()
        except ValueError:
            return {**self._resultado_error(
                        "MiniBase devolvió una respuesta no válida"),
                    "items": [], "total": 0}
        if isinstance(crudo, dict):
            lista = crudo.get("items") or crudo.get("minis") or crudo.get("data") or []
            total = crudo.get("total")
        else:
            lista = crudo if isinstance(crudo, list) else []
            total = None
        items = [normalizar_mini(m) for m in lista if isinstance(m, dict)]
        resultado = {
            "ok": True,
            "configured": True,
            "status": int(respuesta.status_code),
            "error": None,
            "items": items[:limite],
            "total": int(total) if isinstance(total, int) else len(items),
        }
        with _CACHE_LOCK:
            _CACHE[clave_cache] = (
                time.monotonic() + _CACHE_BUSQUEDA_S, copy.deepcopy(resultado))
        return resultado

    def get(self, mini_id: Any) -> dict:
        ruta = f"/api/minis/{quote(str(mini_id), safe='')}"
        respuesta, error = self._peticion("GET", ruta)
        if error is not None:
            return {**error, "mini": None}
        try:
            crudo = respuesta.json()
        except ValueError:
            return {**self._resultado_error(
                        "MiniBase devolvió una respuesta no válida"),
                    "mini": None}
        return {
            "ok": True,
            "configured": True,
            "status": int(respuesta.status_code),
            "error": None,
            "mini": normalizar_detalle(crudo if isinstance(crudo, dict) else {}),
        }

    def dataset(self, mini_id: Any) -> dict:
        ruta = f"/api/minis/{quote(str(mini_id), safe='')}/dataset"
        respuesta, error = self._peticion("GET", ruta)
        if error is not None:
            return {**error, "dataset": None}
        try:
            crudo = respuesta.json()
        except ValueError:
            return {**self._resultado_error(
                        "MiniBase devolvió una respuesta no válida"),
                    "dataset": None}
        return {
            "ok": True,
            "configured": True,
            "status": int(respuesta.status_code),
            "error": None,
            "dataset": normalizar_dataset(crudo if isinstance(crudo, dict) else {}),
        }

    def publish_table_state(self, state: dict) -> dict:
        respuesta, error = self._peticion(
            "POST", "/api/table/state", json_body=dict(state or {}),
            reintentable=False)
        if error is not None:
            return error
        return {
            "ok": True,
            "configured": True,
            "status": int(respuesta.status_code),
            "detalle": str(getattr(respuesta, "text", "") or "")[:200],
            "error": None,
        }


def get_minibase_client() -> MiniBaseClient:
    """Singleton del proceso (breaker y última comprobación compartidos)."""
    global _instancia
    if _instancia is None:
        _instancia = MiniBaseClient()
    return _instancia


def reset_minibase_client() -> None:
    """Solo para tests: descarta el singleton y la caché de búsquedas."""
    global _instancia
    _instancia = None
    with _CACHE_LOCK:
        _CACHE.clear()


__all__ = [
    "MiniBaseClient",
    "get_minibase_client",
    "reset_minibase_client",
    "normalizar_mini",
    "normalizar_detalle",
    "normalizar_dataset",
    "sin_credenciales",
]
