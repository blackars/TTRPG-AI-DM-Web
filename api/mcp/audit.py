"""Auditoría, scopes e idempotencia de las tools MCP (T4).

Todas las tools pasan por `run_tool`: valida el scope requerido contra
`TTRPG_MCP_SCOPES`, audita éxito y error en `mcp_audit` (args redactados,
sin secretos) y, para escrituras con clave, aplica idempotencia con TTL
de 24 h guardando el resultado en `mcp_idempotency`.

Scopes: jerarquía acumulativa `admin` ⊃ `write` ⊃ `read`. Por defecto
`TTRPG_MCP_SCOPES="read,write"` si la variable no está definida. Las tools
de lectura exigen `read`, las de escritura `write` y las administrativas
`admin`; una lectura nunca exige `write`.

Idempotencia: solo actúa si llega una clave (`idempotency_key` como
argumento de la tool o parámetro de `run_tool`). Sin clave, la operación
se ejecuta cada vez (no idempotente, documentado). La clave se asocia a
una única tool; reutilizarla en otra tool es `invalid_input`. Las
ejecuciones con clave se serializan con un lock dentro del proceso: dos
procesos simultáneos (stdio + HTTP) sobre la misma SQLite no están
protegidos frente a una carrera, limitación aceptada para el uso local.

La auditoría nunca tumba una tool: cualquier fallo al escribir la fila se
loggea a stderr (sin args) y la tool sigue.
"""
from __future__ import annotations

import inspect
import json
import logging
import sys
import threading
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from db import engine
from models import McpAudit, McpIdempotency
from utils import loads

logger = logging.getLogger("ttrpg_mcp.audit")

IDEMPOTENCY_TTL = timedelta(hours=24)

_JERARQUIA = {"read": 1, "write": 2, "admin": 3}
_CAMPOS_SENSIBLES = ("token", "authorization", "password", "secret", "api_key", "apikey")

# Contexto por petición (lo fija el middleware HTTP de server.py).
REQUEST_ID_CTX: ContextVar[str] = ContextVar("ttrpg_mcp_request_id", default="")
CLIENT_CTX: ContextVar[str] = ContextVar("ttrpg_mcp_client", default="")

_lock_idempotencia = threading.Lock()


# --- ReadToolError compartido con tools_read (misma clase, mismo módulo) ---
def _cargar_read_tool_error():
    modulo = (
        sys.modules.get("ttrpg_mcp_tools_read")
        or sys.modules.get("mcp.tools_read")
    )
    if modulo is not None and hasattr(modulo, "ReadToolError"):
        return modulo
    try:
        from . import tools_read as relativo

        return relativo
    except ImportError:
        import importlib.util

        ruta = Path(__file__).resolve().parent / "tools_read.py"
        spec = importlib.util.spec_from_file_location("ttrpg_mcp_tools_read", ruta)
        if spec is None or spec.loader is None:  # pragma: no cover - defensivo
            raise ImportError("No se pudo cargar mcp/tools_read.py") from None
        modulo = importlib.util.module_from_spec(spec)
        sys.modules["ttrpg_mcp_tools_read"] = modulo
        spec.loader.exec_module(modulo)
        return modulo


_tools_read = _cargar_read_tool_error()
ReadToolError = _tools_read.ReadToolError
ensure_db = _tools_read.ensure_db

try:
    from mcp.server.fastmcp.exceptions import ToolError
except ImportError:  # pragma: no cover - el servidor ya precarga el SDK
    ToolError = None  # type: ignore[assignment]


def _envoltura(error: ReadToolError) -> str:
    return json.dumps({"ok": False, "error": error.envelope()}, ensure_ascii=False)


# --------------------------------------------------------------------- scopes
def configured_scopes() -> set[str]:
    """Scopes del servidor desde `TTRPG_MCP_SCOPES` (defecto: read,write)."""
    crudo = None
    import os

    crudo = os.environ.get("TTRPG_MCP_SCOPES")
    if crudo is None:
        return {"read", "write"}
    return {s.strip().lower() for s in crudo.split(",") if s.strip()}


def tiene_scope(configurados: set[str], requerido: str) -> bool:
    """Jerarquía acumulativa: admin ⊃ write ⊃ read; desconocidos, exactos."""
    requerido = (requerido or "read").strip().lower()
    if requerido in configurados:
        return True
    rango_req = _JERARQUIA.get(requerido)
    if rango_req is None:
        return False
    return any(_JERARQUIA.get(c, 0) >= rango_req for c in configurados)


def _exigir_scope(scope: str) -> None:
    configurados = configured_scopes()
    if not tiene_scope(configurados, scope):
        raise ReadToolError(
            "forbidden",
            f"Scope insuficiente: se requiere '{scope}'",
            {"required_scope": scope,
             "configured_scopes": sorted(configurados),
             "http_status": 403},
        )


# ----------------------------------------------------------------- redacción
def _es_sensible(clave: object) -> bool:
    nombre = str(clave).lower()
    return any(s in nombre for s in _CAMPOS_SENSIBLES)


def redactar_args(valor: object) -> object:
    """Copia JSON-safe de los args con secretos redactados y strings capados."""
    if isinstance(valor, dict):
        return {
            str(k): ("***" if _es_sensible(k) else redactar_args(v))
            for k, v in valor.items()
        }
    if isinstance(valor, (list, tuple)):
        return [redactar_args(v) for v in list(valor)[:50]]
    if isinstance(valor, str) and len(valor) > 1000:
        return valor[:1000] + "…"
    if isinstance(valor, (bytes, bytearray)):
        return "***"
    return valor


# ------------------------------------------------------------------ auditoría
def _insertar_auditoria(**campos) -> None:
    ensure_db()
    with Session(engine) as session:
        session.add(McpAudit(**campos))
        session.commit()


def _registrar_auditoria(*, tool: str, args: dict, status: str,
                         duration_ms: int, client: str, request_id: str,
                         error_texto: str = "") -> None:
    try:
        args_json = json.dumps(
            redactar_args(args), ensure_ascii=False, default=str)
        _insertar_auditoria(
            tool=tool,
            args_json=args_json[:8000],
            status=status,
            duration_ms=int(duration_ms),
            client=client,
            request_id=request_id,
            error=(error_texto or "")[:2000],
        )
    except Exception:  # noqa: BLE001 - auditar nunca debe tumbar la tool
        logger.warning("No se pudo escribir la auditoría de la tool %s", tool)


# --------------------------------------------------------------- idempotencia
def _es_expirada(created_at: str) -> bool:
    try:
        fecha = datetime.fromisoformat(created_at)
    except (TypeError, ValueError):
        return True
    if fecha.tzinfo is None:
        fecha = fecha.astimezone()
    return datetime.now().astimezone() - fecha > IDEMPOTENCY_TTL


def _buscar_idempotencia(clave: str) -> McpIdempotency | None:
    ensure_db()
    with Session(engine) as session:
        fila = session.exec(
            select(McpIdempotency).where(McpIdempotency.key == clave)).first()
        if fila is None:
            return None
        if _es_expirada(fila.created_at):
            session.delete(fila)
            session.commit()
            return None
        session.expunge(fila)
        return fila


def _guardar_idempotencia(clave: str, tool: str, resultado: object) -> None:
    ensure_db()
    try:
        with Session(engine) as session:
            session.add(McpIdempotency(
                key=clave, tool=tool,
                result_json=json.dumps(resultado, ensure_ascii=False, default=str)))
            session.commit()
    except IntegrityError:
        logger.warning(
            "La clave de idempotencia ya existía al guardar el resultado de %s", tool)


def purge_expired_idempotency_keys() -> int:
    """Borra las claves caducadas (TTL 24 h). Devuelve cuántas borró."""
    ensure_db()
    borradas = 0
    with Session(engine) as session:
        filas = session.exec(select(McpIdempotency)).all()
        for fila in filas:
            if _es_expirada(fila.created_at):
                session.delete(fila)
                borradas += 1
        if borradas:
            session.commit()
    return borradas


# ------------------------------------------------------------------ ejecución
def _invocar(fn, args: dict):
    """Llama a `fn`: sin argumentos, o con **args si su firma los declara."""
    try:
        parametros = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return fn()
    acepta_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in parametros.values())
    declarados = {
        n for n, p in parametros.items()
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                      inspect.Parameter.KEYWORD_ONLY)
    }
    if not declarados and not acepta_kwargs:
        return fn()
    llamada = dict(args)
    if "idempotency_key" not in declarados and not acepta_kwargs:
        llamada.pop("idempotency_key", None)
    return fn(**llamada)


def fijar_contexto(request_id: str = "", client: str = ""):
    """Fija request_id/cliente de la petición HTTP actual (contextvars)."""
    return (
        REQUEST_ID_CTX.set(request_id or ""),
        CLIENT_CTX.set(client or ""),
    )


def limpiar_contexto(tokens) -> None:
    tok_req, tok_cli = tokens
    REQUEST_ID_CTX.reset(tok_req)
    CLIENT_CTX.reset(tok_cli)


def run_tool(name: str, args, fn, *, scope: str = "read",
             idempotency_key: str | None = None,
             client: str | None = None,
             request_id: str | None = None):
    """Ejecuta una tool con scope, auditoría, idempotencia y error normalizado.

    `fn` es un callable sin argumentos (envoltura sobre la lógica) o con
    los argumentos de la tool como kwargs. Los errores esperados
    (`ReadToolError`) y los inesperados se normalizan a `ToolError` del
    SDK con la envoltura `{"ok": false, "error": {...}}`; el resultado de
    una clave de idempotencia repetida se devuelve sin reejecutar `fn`.
    """
    args_dict = dict(args) if isinstance(args, dict) else {"_args": args}
    clave = idempotency_key
    if clave is None:
        clave = args_dict.get("idempotency_key")
    clave = str(clave).strip() if clave else None

    req_id = request_id or REQUEST_ID_CTX.get() or uuid.uuid4().hex
    cliente = client or CLIENT_CTX.get() or "stdio"
    inicio = time.perf_counter()

    def auditar(status: str, error_texto: str = "") -> None:
        _registrar_auditoria(
            tool=name, args=args_dict, status=status,
            duration_ms=round((time.perf_counter() - inicio) * 1000),
            client=cliente, request_id=req_id, error_texto=error_texto)

    def fallar(error: ReadToolError):
        auditar("error", json.dumps(error.envelope(), ensure_ascii=False))
        if ToolError is None:  # pragma: no cover - SDK siempre presente
            raise error
        raise ToolError(_envoltura(error)) from None

    # 1) Scope (también se audita el intento denegado).
    try:
        _exigir_scope(scope)
    except ReadToolError as exc:
        fallar(exc)

    # 2) Idempotencia: replay sin reejecutar, o ejecución serializada.
    if clave:
        with _lock_idempotencia:
            existente = _buscar_idempotencia(clave)
            if existente is not None:
                if existente.tool != name:
                    fallar(ReadToolError(
                        "invalid_input",
                        "La clave de idempotencia ya está en uso por otra tool",
                        {"tool": name, "scope": scope}))
                auditar("ok")
                return loads(existente.result_json, None)
            resultado = _ejecutar(fn, args_dict, auditar, fallar)
            _guardar_idempotencia(clave, name, resultado)
            return resultado

    return _ejecutar(fn, args_dict, auditar, fallar)


def _ejecutar(fn, args_dict: dict, auditar, fallar):
    try:
        resultado = _invocar(fn, args_dict)
    except ReadToolError as exc:
        fallar(exc)
    except ToolError as exc:
        auditar("error", str(exc))
        raise
    except Exception:  # noqa: BLE001 - sin trazas internas al cliente
        logger.exception("Error inesperado en tool MCP")
        fallar(ReadToolError(
            "unavailable", "El servidor no pudo completar la operación"))
    auditar("ok")
    return resultado


__all__ = [
    "IDEMPOTENCY_TTL",
    "REQUEST_ID_CTX", "CLIENT_CTX",
    "configured_scopes", "tiene_scope",
    "redactar_args",
    "purge_expired_idempotency_keys",
    "fijar_contexto", "limpiar_contexto",
    "run_tool",
]
