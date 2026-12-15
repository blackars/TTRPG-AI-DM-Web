# Servidor MCP de TTRPG-Assistant

Guía operativa del servidor MCP local: qué expone, cómo arrancarlo, cómo
conectar un cliente (Claude Desktop, Cursor, MCP Inspector…) y cómo
verificarlo en menos de 10 minutos. El resumen rápido está en el `README.md`
(sección «Servidor MCP»).

## Arquitectura en una frase

**TTRPG-Assistant es el runtime de la mesa** (estado de juego en SQLite
local: personajes, escenas, tiradas, eventos, notas, memoria de
campaña/sesión) y **MiniBase es el inventario/canon** (las miniaturas, su
lore, imágenes y dataset en su propia API REST en otro repo). El servidor
MCP de aquí expone el runtime como tools/resources/prompts; con MiniBase
habla un cliente REST propio (`api/mcp/minibase_client.py`) con degradación
elegante. MiniBase no tiene todavía servidor MCP: su API REST es la
integración disponible y este repo no lo enciende ni lo modifica.

```
Cliente MCP (Claude Desktop / Cursor / Inspector / agente propio)
   │ stdio (recomendado, local)        │ HTTP streamable loopback + Bearer
   ▼                                   ▼
api/mcp_server.py  ──►  api/mcp/server.py (FastMCP, 40 tools)
                            │
        ┌───────────────────┼───────────────────────────┐
        ▼                   ▼                           ▼
  tools_read.py       tools_write.py +            tools_campaign.py
  tools_minibase.py   api/actions.py (registro    tools_narration.py
                      único con el asistente)          │
        └───────────────────┬───────────────────────────┘
                            ▼
              SQLite local (TTRPG_DB) · biblioteca/ · LLM (mock sin claves)
                            │
                            ▼ (REST, best-effort)
              MiniBase (MINIBASE_URL): /api/minis, /api/table/state
```

Toda llamada pasa por `run_tool` (`api/mcp/audit.py`): scope
(`TTRPG_MCP_SCOPES`), auditoría con args redactados en `mcp_audit` e
idempotencia opcional para escrituras. Las escrituras reutilizan los
handlers de los módulos HTTP vía el registro único `api/actions.py`
(misma fuente que la whitelist del asistente): sin llamadas HTTP internas
a `127.0.0.1:8100`.

## Arranque rápido (< 10 minutos)

Requisitos: Python 3.10+, dependencias instaladas.

```powershell
# 1) Dependencias (solo la primera vez)
cd <repo>
python -m venv api\.venv
api\.venv\Scripts\python -m pip install -r api\requirements.txt

# 2) (Opcional) Config: copia .env.example a api/.env si quieres claves LLM
#    reales o MiniBase. Sin claves, DM_PROVIDER=mock basta para probar todo.

# 3) Servidor MCP por stdio (lo normal: lo lanza el cliente, no tú)
cd api
.\.venv\Scripts\python mcp_server.py

# 4) Verificación sin cliente gráfico:
.\.venv\Scripts\python scripts\mcp_smoke.py
```

El smoke arranca el servidor real por stdio, hace `initialize`,
`tools/list` y llama a `health` y `get_context_pack` (con
`DM_PROVIDER=mock` en el subprocess; no requiere red ni claves). Sale con
código 0 y `SMOKE MCP PASS` si todo va bien; con 1 y diagnóstico si no.

### Con MCP Inspector

```powershell
npx @modelcontextprotocol/inspector api\.venv\Scripts\python.exe api\mcp_server.py
```

En la UI del Inspector: *Connect* (transporte stdio), *List Tools* (deben
aparecer **40 tools**), y prueba `health` y `get_context_pack`.

### Con Claude Desktop / Cursor

Copia [`docs/mcp.example.json`](mcp.example.json) a la configuración del
cliente (`claude_desktop_config.json` o los MCP settings de Cursor) y
sustituye `RUTA_AL_REPO` por la ruta a este repo (en Windows, con dobles
barras en JSON). Campos: `command` = python del venv, `args` = ruta a
`api/mcp_server.py`, `env` = `TTRPG_DB` (SQLite de la mesa; por defecto
`api/data/assistant.db`), `DM_PROVIDER` (`mock` sin claves), `MINIBASE_URL`
y `MINIBASE_TOKEN` (opcionales). Reinicia el cliente y comprueba que lista
las tools; si no, mira el troubleshooting de abajo (logs del cliente y
stderr del proceso).

## Transportes

| Transporte | Cómo | Cuándo |
| --- | --- | --- |
| **stdio** (defecto, recomendado local) | `python mcp_server.py` | El cliente lanza el proceso; es local y de confianza: hereda los permisos del usuario, sin token. Los scopes se aplican igual. |
| **HTTP streamable** (opcional) | `python mcp_server.py --http --host 127.0.0.1 --port 8101` | Clientes remotos en la misma máquina. Exige `TTRPG_MCP_TOKEN` (**fail closed**: sin él no arranca) y solo acepta loopback (`127.0.0.1`, `localhost`, `::1`). Endpoint: `http://127.0.0.1:8101/mcp`. Proceso separado del puerto 8100 de la API. |

En stdio, **stdout es el canal JSON-RPC**: cualquier log por stdout rompe
el protocolo. Por eso el servidor loggea solo a stderr y no usa `print()`
en `api/mcp/`.

## Tools (40)

Parámetros con `*` son obligatorios. «Idempotencia» = acepta
`idempotency_key` (replay sin reejecutar, TTL 24 h; sin clave se ejecuta
siempre). Todas las de escritura exigen scope `write` y devuelven estado
actualizado + `request_id`, emitiendo su evento de dominio.

| Tool | Parámetros | Scope | readOnly | Destructive | Idempotencia |
| --- | --- | --- | --- | --- | --- |
| `health` | — | read | Sí | No | — |
| `get_context_pack` | `audience`, `budget_tokens`, `since`, `scene_id` | read | Sí | No | — |
| `list_characters` | — | read | Sí | No | — |
| `get_character` | `character_id`*, `audience` | read | Sí | No | — |
| `list_npcs` | — | read | Sí | No | — |
| `get_npc` | `npc_id`*, `audience` | read | Sí | No | — |
| `list_scenes` | — | read | Sí | No | — |
| `get_scene` | `scene_id`* | read | Sí | No | — |
| `get_active_scene` | — | read | Sí | No | — |
| `get_rules` | — | read | Sí | No | — |
| `list_sounds` | `group` | read | Sí | No | — |
| `list_saves` | — | read | Sí | No | — |
| `get_events` | `since_id`, `limit`, `modulo`, `tipo` | read | Sí | No | — |
| `search_library` | `query`*, `limit` | read | Sí | No | — |
| `search_minis` | `query`, `limit` | read | Sí | No | — |
| `get_mini` | `mini_id`* | read | Sí | No | — |
| `get_mini_dataset` | `mini_id`* | read | Sí | No | — |
| `get_minibase_status` | — | read | Sí | No | — |
| `list_campaigns` | — | read | Sí | No | — |
| `list_sessions` | `campaign_id`* | read | Sí | No | — |
| `get_recap` | `session_id`* | read | Sí | No | — |
| `narrate_scene` | `scene_id`, `style`, `audience`, `max_chars` | read | Sí | No | — |
| `get_ambience` | `scene_id` | read | Sí | No | — |
| `roll_dice` | `expr`*, `reason`, `character`, `idempotency_key` | write | No | No | Sí |
| `activate_scene` | `scene_id`*, `idempotency_key` | write | No | No | Sí |
| `add_token` | `name`*, `scene_id`, `emoji`, `x`, `y`, `character_id`, `color`, `idempotency_key` | write | No | No | Sí |
| `move_token` | `token_id`*, `x`*, `y`*, `scene_id`, `idempotency_key` | write | No | No | Sí |
| `remove_token` | `token_id`*, `scene_id`, `confirm`, `idempotency_key` | write | No | **Sí** | Sí |
| `set_light` | `color`, `opacity`, `scene_id`, `idempotency_key` | write | No | No | Sí |
| `play_sound` | `sound_id`*, `volume`, `loop`, `idempotency_key` | write | No | No | Sí |
| `set_hp` | `character_id`*, `hp`*, `idempotency_key` | write | No | No | Sí |
| `add_dm_note` | `text`*, `idempotency_key` | write | No | No | Sí |
| `generate_npc_text` | `npc_id`*, `situation`, `idempotency_key` | write | No | No | Sí |
| `link_mini` | `mini_id`*, `destino`, `scene_id`, `character_id`, `section_id`, `nombre`, `emoji`, `idempotency_key` | write | No | No | Sí |
| `publish_table_state` | `idempotency_key` | write | No | No | Sí |
| `create_campaign` | `nombre`*, `sistema`, `notas`, `idempotency_key` | write | No | No | Sí |
| `start_session` | `campaign_id`*, `titulo`, `idempotency_key` | write | No | No | Sí |
| `end_session` | `session_id`*, `recap`, `idempotency_key` | write | No | No | Sí |
| `npc_voice` | `npc_id`*, `situation`, `idempotency_key` | write | No | No | Sí |
| `set_ambience` | `sound_id`*, `scene_id`, `volume`, `loop`, `idempotency_key` | write | No | No | Sí |

Notas de comportamiento:

- `remove_token` sin `confirm=true` devuelve `dry_run` y no borra nada.
- `play_sound`/`set_ambience` actualizan la playlist de la escena; la
  reproducción en el navegador depende del frontend (no se promete).
- `npc_voice` emite el evento `npcs/texto_generado` (por eso es `write`)
  y devuelve un contrato `tts` reservado (`disponible: false`): no hay TTS.
- `get_mini` usa el endpoint `dataset` de MiniBase; el embedding nunca se
  devuelve (sale `embedding_presente`).
- `get_events` devuelve los más recientes primero, con `since_id` como
  umbral exclusivo y `limit` acotado a 1..200 aplicado en SQL.
- `search_library` busca por subcadena normalizada sobre el índice de
  cada ficha (sin ranking semántico); la respuesta incluye la nota.
- `end_session` sin `recap` lo genera desde eventos/tiradas de la sesión
  con citas `[event:ID]`/`[dice_log:ID]`; `get_recap` devuelve el guardado
  (editable) o lo genera al vuelo si la sesión sigue abierta.

## Resources

JSON serializable, siempre **sin notas** (un resource no lleva audiencia
privilegiada; para eso están las tools con `audience="dm"`). Errores
claros si el recurso no existe (`not_found`/`invalid_input`).

| URI | Contenido |
| --- | --- |
| `ttrpg://context/current` | Context pack actual (audiencia players) |
| `ttrpg://scenes/active` | Escena activa completa |
| `ttrpg://scenes/{scene_id}` | Escena por id, con tokens |
| `ttrpg://characters/{character_id}` | Ficha con inventario (sin notas) |
| `ttrpg://npcs/{npc_id}` | Ficha con frases (sin notas) |
| `ttrpg://events/recent` | 20 eventos más recientes |
| `ttrpg://saves/{save_id}` | Resumen de partida (nunca el snapshot) |
| `ttrpg://library/{ficha_id}` | Ficha de biblioteca (contenido capado) |

## Prompts

| Prompt | Argumentos | Qué pide |
| --- | --- | --- |
| `dm_system` | `audience`, `budget_tokens` | Prompt del Asistente-DM con el context pack incrustado según audiencia/presupuesto |
| `session_recap` | `audience`, `budget_tokens` | Recap breve citando `[dice_log:ID]`/`[event:ID]` |
| `npc_voice` | `npc_id`, `situacion`, `audience` | Guion de diálogo: voz, tono, frases y límites (notas solo DM) |
| `scene_brief` | `scene_id`, `audience` | Brief de escena: objetivo, actores/tokens y secretos solo para DM |
| `safety_tools` | `lineas`, `velos` | Líneas y velos genéricos editables por el usuario |

Con `audience != "dm"` ningún prompt incluye notas del DM.

## Variables de entorno

| Variable | Defecto | Uso |
| --- | --- | --- |
| `TTRPG_DB` | `api/data/assistant.db` | Ruta de la SQLite compartida con la API |
| `DM_PROVIDER` | `auto` | Proveedor LLM (`glm→local→openai→mock`); `mock` funciona sin claves |
| `TTRPG_MCP_TOKEN` | — (obligatorio en HTTP) | Bearer del transporte HTTP; nunca se loggea |
| `TTRPG_MCP_SCOPES` | `read,write` | Scopes concedidos; jerarquía `admin ⊃ write ⊃ read` |
| `MINIBASE_URL` | — | Base REST de MiniBase (p. ej. `http://127.0.0.1:8000`) |
| `MINIBASE_TOKEN` | — | Bearer de MiniBase: debe ser un JWT válido de Supabase Auth del dueño de la colección |
| `MINIBASE_TIMEOUT` | `5` | Timeout del cliente MiniBase (s) |
| `MINIBASE_TRANSPORT` | `rest` | `rest` (único implementado); `mcp` responde no disponible |
| `TTRPG_MCP_SEED` | — | Si es `1`, siembra la DB al arrancar el MCP (por defecto no siembra) |
| `TTRPG_MCP_LOG_LEVEL` | `INFO` | Nivel de log a stderr |

Copia `api/.env.example` a `api/.env` y rellena lo que necesites; sin
ninguna clave, todo funciona en modo mock/degradado.

## Errores

Los fallos esperados llegan como error de tool/resource del SDK con esta
envoltura JSON (mensajes en español, sin trazas):

```json
{"ok": false, "error": {"code": "not_found", "message": "La escena 999 no existe", "details": {"recurso": "escena", "id": 999}}}
```

| Código | Significado |
| --- | --- |
| `not_found` | El recurso/escena/personaje/ficha no existe |
| `invalid_input` | Parámetros fuera de rango o mal formados (ids, x/y, volumen, textos…) |
| `forbidden` | Scope insuficiente (en HTTP además devuelve status 403) |
| `conflict` | Estado incompatible (p. ej. cerrar una sesión ya cerrada, enlazar una mini ya enlazada, operar sin escena activa) |
| `unavailable` | Dependencia externa caída o no implementada (MiniBase sin transporte MCP, etc.) |
| `unauthorized` (solo HTTP) | Bearer ausente o inválido → HTTP 401 con `WWW-Authenticate: Bearer` |

Ejemplo de flujo degradado (MiniBase sin configurar):

```json
{"ok": false, "configured": false, "error": "MINIBASE_URL no configurada", "items": [], "total": 0}
```

## Seguridad

- **stdio es local**: lo lanza tu cliente con tus permisos de usuario; no
  lleva token. Trata el proceso como a ti mismo.
- **HTTP fail-closed**: sin `TTRPG_MCP_TOKEN` el servidor ni arranca. Con
  token, middleware Bearer con comparación en tiempo constante
  (`hmac.compare_digest`), 401 sin/inválido y 403 por scope en
  `tools/call`. Solo loopback: **no lo expongas a Internet** (es un bearer
  compartido, sin OAuth 2.1 todavía).
- **Scopes mínimos**: concede solo lo necesario (`TTRPG_MCP_SCOPES=read`
  basta para leer; las escrituras exigen `write`).
- **Auditoría**: cada tool call queda en `mcp_audit` con args redactados
  (`token`, `password`, `secret`, `authorization`, `MINIBASE_TOKEN` →
  `***`); el token MCP nunca aparece. Sin embargo, una auditoría contiene
  argumentos de juego (p. ej. el texto de una nota): trata la DB como dato
  privado local.
- **Audiencias**: `players`/`public` nunca reciben `notas_dm` ni notas de
  NPC/personaje (tools, prompts, context pack y resources).
- **MiniBase**: el token solo se envía a `MINIBASE_URL`; el cliente tiene
  circuit breaker y no bloquea el arranque del MCP si MiniBase está caído.

## Troubleshooting

- **El cliente no conecta / handshake falla**: stdout contaminado. En
  stdio, cualquier cosa en stdout rompe el JSON-RPC: el servidor loggea a
  stderr y no usa `print()` en `api/mcp/`; revisa que ninguna librería/
  import tuyo imprima al arrancar. Pasa el smoke:
  `cd api; .\.venv\Scripts\python scripts\mcp_smoke.py`.
- **SQLite bloqueada («database is locked»)**: otros procesos escribiendo
  a la vez (API del 8100 + MCP + otro cliente). SQLite admite un escritor;
  reintenta en unos segundos o usa una `TTRPG_DB` por proceso para pruebas.
  Las tools cortas suelen bastar.
- **Puerto 8101 ocupado** (HTTP): cambia `--port` o cierra el proceso
  anterior (`Get-NetTCPConnection -LocalPort 8101` en PowerShell).
- **401 en HTTP**: falta `Authorization: Bearer <token>` o el token no
  coincide con `TTRPG_MCP_TOKEN` del servidor. Sin la variable, el
  servidor directamente no arranca (fail closed).
- **MiniBase caído o 401 de MiniBase**: las tools del puente devuelven
  `{ok: false, configured: true, error}` y el resto del MCP sigue. Si el
  error es 401, el `MINIBASE_TOKEN` no es un JWT válido de Supabase Auth
  del dueño (ver su repo). Tras 3 fallos el breaker pausa 30 s.
- **`import mcp` raro en este repo**: `api/mcp/` (nuestro paquete)
  colisiona en nombre con el SDK `mcp`. El entrypoint precarga el SDK;
  importa las funciones desde `api/mcp_server.py`.
- **Tools que no aparecen**: versión del cliente desactualizada o servidor
  antiguo aún corriendo; reinicia el proceso y usa `tools/list` (deben ser
  40).

## Versionado del contrato y changelog

- La versión de la app la expone `health().version` (hoy `1.0.0`). El
  session manager de FastMCP reporta su propia versión del SDK en el
  `initialize`; la que manda para este contrato es la de `health`.
- Compatibilidad: añadir tools/parámetros opcionales es compatible;
  renombrar o eliminar tools, cambiar scopes o la envoltura de errores es
  **breaking** y exige subir la versión menor/mayor según el caso.
- Changelog resumido: T2 tools mínimas + stdio/HTTP · T3 lectura completa,
  resources y prompts · T4 auth Bearer/scopes/auditoría/idempotencia ·
  T5 escrituras con confirmación y registro único · T6 puente MiniBase ·
  T7 campañas/sesiones, recap, narración y ambiencia · T8 este documento,
  ejemplo de cliente y smoke test.

## Estado: qué es real y qué es roadmap

Real y verificable: transporte stdio y HTTP loopback con Bearer, las 40
tools, 8 resources y 5 prompts de arriba, auditoría, scopes e
idempotencia, puente MiniBase REST (buscar/leer/enlazar/publicar) y la
memoria de campaña/sesión con recap citado.

Todavía **no** implementado (no se promete): TTS/STT (solo el contrato
`tts` reservado en `npc_voice`), visión/CV propio más allá del dataset
normalizado que expone MiniBase, hardware, OAuth 2.1, transporte MCP de
MiniBase y sincronización bidireccional completa del tablero con MiniBase
(publicar es best-effort; no hay vuelta automática de cambios).
