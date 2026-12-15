# TTRPG-Assistant

Mesa de rol digital con **módulos componibles**, pantallas persistidas y un **asistente de IA** que lee todo el estado del sistema antes de responder. Todo el proyecto está escrito y documentado en español.

- **API:** FastAPI + SQLModel + SQLite → `http://127.0.0.1:8100`
- **Web:** Next.js 14 + TypeScript + Tailwind → `http://127.0.0.1:3010`
- **Dados:** motor autoritativo en Python + animación 2D (SVG/CSS) y 3D (three.js)
- **IA:** router `glm → local → openai → mock`; funciona sin claves gracias al mock contextual
- **MiniBase:** integración opcional de fase M9, **solo lectura** y no bloqueante
- **Biblioteca TTRPG:** fichas de sistemas, wargames, literatura y documentos propios; activa el sistema de la mesa y alimenta al DM

## Arranque rápido (Windows)

Requisitos: Python 3.10, Node.js 22 y PowerShell.

```powershell
cd RUTA_A_TU_CLON_DEL_REPO

# 1) Dependencias (solo la primera vez)
python -m venv api\.venv
api\.venv\Scripts\python -m pip install -r api\requirements.txt
npm --prefix web install

# 2) Arrancar API + web en dos ventanas
.\iniciar.ps1
```

También puedes arrancar cada parte a mano:

```powershell
# API (ventana 1)
cd api
.\.venv\Scripts\python -m uvicorn main:app --host 127.0.0.1 --port 8100

# Web (ventana 2)
cd web
npm run dev
```

Abre **`http://127.0.0.1:3010/pantalla/mesa`**. La base de datos y los seeds se crean solos en `api/data/assistant.db`.

## URLs útiles

| URL | Qué hace |
| --- | --- |
| `http://127.0.0.1:3010/pantalla/mesa` | Pantalla principal del DM |
| `http://127.0.0.1:3010/pantalla/escenario` | Tablero de escena |
| `http://127.0.0.1:3010/pantalla/reglas` | Mezcla de reglas |
| `http://127.0.0.1:3010/pantalla/inventario` | Inventarios por personaje/criatura |
| `http://127.0.0.1:3010/pantalla/cronicas` | Partidas guardadas y NPCs |
| `http://127.0.0.1:3010/pantalla/escenas` | Catálogo de escenas |
| `http://127.0.0.1:3010/pantalla/proyector` | Sala de proyección: mapa, rejilla, luces y efectos |
| `http://127.0.0.1:3010/pantalla/biblioteca` | Biblioteca TTRPG, sistema activo y generadores |
| `http://127.0.0.1:8100/biblioteca-clasica/index.html` | Interfaz clásica de la biblioteca (sin build) |
| `http://127.0.0.1:3010/proyector` | Popup limpio para el segundo monitor (se abre desde la sala) |
| `http://127.0.0.1:8100/docs` | OpenAPI interactivo |
| `http://127.0.0.1:8100/api/assistant/context` | Contexto completo que consume la IA |
| `http://127.0.0.1:8100/health` | Salud de la API y ruta de la SQLite |

Atajos de la mesa: **A** abre el asistente, **S** el sonido y **E** el editor de pantallas. `Esc` cierra el panel activo.

## Cómo funciona el sistema de módulos

1. `web/src/modules/registry.tsx` es la **fuente de verdad del render**. Ninguna pantalla importa módulos directamente.
2. `api/registry.py` es el gemelo que valida el editor y calcula los badges del asistente.
3. Una pantalla es un registro de `screens` + `module_instances` con slots `principal`, `lateral`, `inferior` y `overlay`.
4. Cada módulo cumple el contrato:
   - `GET /api/modules/<id>/state`
   - `POST /api/modules/<id>/action`
   - contribución a `GET /api/assistant/context`
5. El **Editor de pantallas** añade, quita, colapsa y superpone módulos; el layout persiste en SQLite.
6. El **bus de eventos** (`GET /api/events?since=...`) refresca todas las pantallas y el contexto de la IA.

El detalle de cada módulo está en [`MODULES.md`](MODULES.md). El plan y el estado por fases están en [`ROADMAP.md`](ROADMAP.md). El diario de construcción está en [`dev_dairy.md`](dev_dairy.md).

## Asistente IA

- `POST /api/assistant/turn` arma el prompt con el contexto JSON real, el historial y la mezcla de reglas activa.
- Sin claves responde un **mock contextual**: cita la escena, los personajes, el inventario y la última tirada reales.
- Puede proponer acciones de la lista blanca (`tirar_dado`, `activar_escena`, `play_sound`, `anadir_item`, `cambiar_hp`, `crear_nota`, `redactar_npc`). **Nunca las ejecuta solo:** el frontend las muestra para que el usuario pulse «Ejecutar».
- Configuración opcional en `api/.env` (copia de `.env.example`):

```env
DM_PROVIDER=auto
ZAI_KEY=
OPENAI_API_KEY=
#OLLAMA_BASE_URL=http://localhost:11434/v1
```

Cadena por defecto: `glm` (si hay `ZAI_KEY`) → `local` (Ollama) → `openai` (si hay clave) → `mock`. Si un proveedor falla o no está configurado, se salta sin bloquear la mesa.

## Servidor MCP (T2–T8)

> 📖 **Documentación completa:** [`docs/MCP.md`](docs/MCP.md) (arquitectura, tabla de las 40 tools con scopes, resources, prompts, variables, errores, troubleshooting) y ejemplo de cliente en [`docs/mcp.example.json`](docs/mcp.example.json). Arranque y verificación:
>
> ```powershell
> cd api
> .\.venv\Scripts\python mcp_server.py          # stdio (lo lanza tu cliente MCP)
> .\.venv\Scripts\python scripts\mcp_smoke.py   # verificación sin claves (mock)
> ```

Servidor MCP real (SDK oficial `mcp==1.30.0`, verificado contra la API instalada: `FastMCP`, `mcp.run(transport=…)`, `streamable_http_app`) con tools de lectura y escritura —toda llamada pasa por el wrapper con scopes/auditoría de T4—. Un vistazo (el detalle completo, con parámetros y scopes, está en `docs/MCP.md`):

| Tool | Qué hace |
| --- | --- |
| `health` | `ok`, versión de la app, ruta de la SQLite (`db`), conteos `counts {scenes, characters, npcs}` y proveedor IA activo |
| `get_context_pack(audience, budget_tokens, since, scene_id)` | El context pack por capas de T1 (`get_context_pack_for_tool`), con presupuesto de tokens respetado |
| `list_characters` / `get_character` · `list_npcs` / `get_npc(audience)` | Elenco y NPCs; ficha con inventario y frases; notas solo con `audience="dm"` |
| `list_scenes` / `get_scene` / `get_active_scene` · `get_rules` | Escenas con tokens, escena activa y mezcla/reglas activas |
| `list_sounds(group)` · `list_saves` | Sonidos por grupo; partidas guardadas sin snapshot |
| `get_events(since_id, limit, modulo, tipo)` | Eventos del bus (SQL con límite 1..200), más recientes primero |
| `search_library(query, limit)` | Busca fichas reales por subcadena normalizada sobre el índice de la ficha (sin ranking semántico; la respuesta incluye la nota de limitación) |

Además (T3): **resources** JSON `ttrpg://context/current`, `scenes/active`, `scenes/{id}`, `characters/{id}`, `npcs/{id}`, `events/recent`, `saves/{id}` (resumen) y `library/{ficha_id}` — siempre sin notas, porque un resource no lleva audiencia privilegiada — y **prompts** `dm_system` (con el context pack incrustado según audiencia/presupuesto), `session_recap`, `npc_voice`, `scene_brief` y `safety_tools` (editables). Los errores esperados llegan como `ToolError`/`ResourceError` del SDK con envoltura `{"ok": false, "error": {"code": "not_found|invalid_input|forbidden|unavailable", "message": "…", "details": {...}}}` en español y sin trazas.

**Escrituras (T5)**: `roll_dice`, `activate_scene`, `add_token`, `move_token`, `remove_token` (destructiva: sin `confirm=true` devuelve `dry_run`), `set_light`, `play_sound` (añade a la playlist de la escena activa; no promete reproducción en el navegador), `set_hp` (clamp 0..hp_max), `add_dm_note` y `generate_npc_text`. Todas exigen scope `write`, aceptan `idempotency_key`, devuelven el estado actualizado con `request_id` y emiten el evento de dominio. No hacen llamadas HTTP internas: reutilizan los handlers de los módulos con una `Session` propia a través del **registro único** `api/actions.py` (nombre, descripción, campos, scope, destructive, handler), del que también se deriva la whitelist `ACCIONES_PERMITIDAS` del asistente — misma fuente para IA y MCP, sin drift. `link_minibase_mini` quedó implementado en T6 como tool `link_mini`.

**Memoria de sesión y narración (T7)**: `create_campaign`, `list_campaigns`, `start_session` (número siguiente por campaña), `end_session` (guarda el recap dado o lo genera desde eventos/tiradas de la sesión con citas `[event:ID]`/`[dice_log:ID]`; con el mock hace un recap determinista solo con datos reales), `get_recap` (devuelve el recap guardado —editable— o lo genera al vuelo si la sesión sigue abierta, junto a eventos y tiradas incluidos) y `list_sessions`. Narración/ambiencia: `narrate_scene` (context pack filtrado por audiencia + LLM o texto determinista de la escena, con `cues` de ambience/sfx sin prometer reproducción), `npc_voice` (reutiliza `generate_npc_text`; TTS queda como contrato `tts` reservado, sin implementar) y `set_ambience`/`get_ambience` (playlist por escena, por defecto la activa). Las escenas pueden enlazarse opcionalmente a campaña/sesión (`campaign_id`/`session_id`, migración aditiva en `db.py`); el canon de campaña sigue siendo de MiniBase, aquí no se modela.

### Arranque stdio (defecto)

```powershell
# Desde la raíz del repo o desde api/
python api\mcp_server.py
cd api; .\.venv\Scripts\python mcp_server.py
```

> **Stdout contaminado = protocolo roto.** En stdio, stdout es el canal JSON-RPC (initialize, tools/list…): cualquier línea extra en stdout hace fallar el handshake del cliente. Por eso el servidor manda **todos** sus logs a stderr (`logging` con `StreamHandler(sys.stderr)`) y no usa `print()` en `api/mcp/`. Si un cliente no conecta, lo primero es comprobar que nada escribe en stdout al importar el servidor.

Configuración para un cliente MCP (Claude Desktop, Cursor…): copia [`docs/mcp.example.json`](docs/mcp.example.json) y sustituye `RUTA_AL_REPO` por la ruta a este repo en tu máquina.

Smoke manual sin cliente gráfico: `.\.venv\Scripts\python scripts\mcp_smoke.py` (desde `api/`) arranca el servidor real por subprocess y hace `initialize` + `tools/list` + `tools/call` con el cliente oficial del SDK, sin red ni claves. También puedes abrir el Inspector: `npx @modelcontextprotocol/inspector <python> api\mcp_server.py` (detalle en `docs/MCP.md`).

### HTTP opcional (solo loopback, con Bearer)

```powershell
$env:TTRPG_MCP_TOKEN = "un-token-largo-y-privado"
python api\mcp_server.py --http --host 127.0.0.1 --port 8101
# endpoint MCP streamable: http://127.0.0.1:8101/mcp  (cabecera Authorization: Bearer <token>)
```

- Corre como **proceso separado** (uvicorn sobre `mcp.streamable_http_app()` con middleware propio), no montado en el lifespan de la API FastAPI del puerto 8100.
- **Fail closed (T4)**: si `TTRPG_MCP_TOKEN` no está definida, el servidor HTTP **no arranca**. Con token, el middleware exige `Authorization: Bearer …` comparado en tiempo constante (`hmac.compare_digest`); sin él o con uno inválido responde `401` con `WWW-Authenticate: Bearer`. El token nunca se loggea ni se guarda en la DB. Por stdio no se exige token: es transporte local y hereda los permisos del usuario.
- Solo se acepta host loopback (`127.0.0.1`, `localhost`, `::1`); `--host 0.0.0.0` se rechaza con error. No exponerlo fuera de la máquina (bearer compartido, sin OAuth 2.1 todavía).
- **Scopes** (`TTRPG_MCP_SCOPES`, defecto `read,write`): jerarquía acumulativa `admin ⊃ write ⊃ read`. Lectura exige `read`, escritura `write`, administración `admin`. En HTTP, un `tools/call` sin scope suficiente recibe `403`; en stdio la misma denegación llega como error de tool `forbidden`. Las tools de lectura no se bloquean por falta de `write`.
- **Auditoría**: cada tool call queda en la tabla `mcp_audit` (tool, args redactados —`token`/`password`/`secret`/`authorization`/`MINIBASE_TOKEN` → `***`—, status, duración, cliente, request_id, error), en éxito y en error; si la auditoría falla, la tool sigue funcionando.
- **Idempotencia** (para las escrituras de T5): el wrapper `run_tool` acepta `idempotency_key`; si la clave ya se usó para la misma tool devuelve el resultado guardado sin reejecutar (TTL 24 h, purga al arrancar). Sin clave, la operación se ejecuta siempre. `X-Request-Id` del cliente HTTP se propaga a la auditoría.

### Base de datos y troubleshooting

- Al arrancar llama a `init_db()` y respeta `TTRPG_DB`. **No siembra por defecto**; solo con `TTRPG_MCP_SEED=1` ejecuta `seed_all` (útil en una SQLite vacía). Normalmente la API (8100) ya habrá creado/sembrado la DB compartida.
- `api/mcp/` colisiona en nombre con el paquete del SDK `mcp`: el entrypoint `api/mcp_server.py` precarga el SDK antes de cargar `api/mcp/server.py` por ruta. Importa las funciones desde el entrypoint (`import mcp_server`), no asumas que `import mcp` es nuestro paquete.
- El pin es `mcp==1.30.0` (Python ≥3.10): la línea 2.x renombra `FastMCP` a `MCPServer` y pide un Starlette incompatible con `fastapi==0.115.6` (por eso también `sse-starlette==1.8.2`). En 1.30.0 el constructor de `FastMCP` no acepta `version=`; la versión de la app la expone la tool `health`.
- Si el cliente se queda esperando: revisa stderr del proceso (ahí van los logs `INFO ttrpg_mcp: …`), que el `command` apunte al venv con las dependencias instaladas (`pip install -r api/requirements.txt`) y que el puerto 8101 esté libre en modo HTTP.

**Estado**: real y verificable —stdio/HTTP con Bearer, 40 tools, 8 resources, 5 prompts, auditoría/scopes/idempotencia, puente MiniBase y memoria de campaña/sesión con recap citado—. Todavía roadmap (no implementado, no se promete): TTS/STT, visión propia más allá del dataset de MiniBase, hardware y OAuth 2.1. Detalle y troubleshooting completos en [`docs/MCP.md`](docs/MCP.md).

## Dados

- El resultado siempre lo decide el servidor (`api/rules/dice.py`, portado del motor JEV).
- Formatos: `NdX±M`, ventaja/desventaja, `d4`–`d20`, `d100` y `dF` (Fate).
- La animación 3D es decorativa: la cara final se fuerza al total devuelto por la API.
- Cada tirada se guarda en `dice_logs`, aparece en el historial y entra en el contexto de la IA.

## Reglas mezclables

Núcleos incluidos: **d20**, **ventaja/desventaja**, **Mythic** (caos, sí/no, eventos) y **spawn** (`dX+Y`). Se activan por tarjeta, se explica la mezcla activa y se puede guardar como *ruleset* con nombre. La mezcla activa rige el dado y el prompt del asistente.

## MiniBase (M9 + puente MCP T6)

El adaptador HTTP vive en `api/modules/minibase.py`, el módulo web en `web/src/modules/MiniBaseModule.tsx` y el cliente compartido en `api/mcp/minibase_client.py` (REST; MiniBase aún no tiene servidor MCP, así que `MINIBASE_TRANSPORT=mcp` responde «no disponible todavía» en vez de asumir que existe).

Configuración en `api/.env`:

```env
MINIBASE_URL=http://127.0.0.1:8000
MINIBASE_TOKEN=
# MINIBASE_TIMEOUT=5
# MINIBASE_TRANSPORT=rest
```

- **El token debe ser válido**: en el MiniBase actual (`MiniBase-Web`) las lecturas y escrituras de su API exigen un JWT de Supabase Auth del dueño de la colección; un token inventado devuelve `401`. El token solo se envía a `MINIBASE_URL` y nunca se loggea.
- Solo se activa si existe `MINIBASE_URL`. Sin configurar, todo degrada: el adapter responde `configurado=false` y las tools MCP `search_minis`/`get_mini`/`get_mini_dataset`/`get_minibase_status` devuelven `configured=false`, sin excepción.
- Tools MCP del puente: `search_minis` (normalizado al contrato estable del adapter), `get_mini` (ficha + lore + imágenes + IA, vía el endpoint `dataset` de MiniBase) y `get_mini_dataset` (dataset para visión/CV, con el embedding reducido a `embedding_presente`), `link_mini` (scope `write`: crea token/item local y el `MiniLink`, reutilizando el servicio `importar_mini` del adapter), `publish_table_state` (scope `write`) y `get_minibase_status` (configurado, enlaces, transporte y última comprobación).
- Resiliencia del cliente: timeout configurable (defecto 5 s), un reintento ligero en GET, circuit breaker (3 fallos → 30 s de pausa) y caché de búsquedas de 30 s. Si MiniBase cae, las tools devuelven `{ok: false, configured: true, error}` y el servidor MCP sigue funcionando; el arranque nunca se bloquea por esta dependencia.
- **Publicar estado es best-effort**: `publish_table_state` envía `{phase, grid_visible, tokens, escena}` de la escena activa a `POST /api/table/state` (alias legacy de MiniBase, que fusiona el estado; MiniBase persiste `table_state` por colección cuando Supabase está configurado y usa memoria en modo demo). Sin escena activa no se publica nada. No hay promesa de escritura bidireccional completa: esta integración lee/busca/enlaza en local y publica el tablero; no sincroniza cambios hechos en MiniBase de vuelta a las escenas de TTRPG de forma automática.
- **No se enciende ni se modifica** el proyecto MiniBase desde este repositorio; su API REST es la integración disponible.

## Biblioteca TTRPG (M10)

La biblioteca vive en `biblioteca/` y se integra como módulo, no como una pantalla aislada.

- **Fichas:** 48 entradas (sistemas, colecciones, wargames, juegos de mesa, literatura y guías) en Markdown con front matter. La interfaz clásica sigue disponible en `/biblioteca-clasica/index.html`.
- **Clasificación:** `biblioteca/taxonomia.json` añade categoría, tipo de UI, familia mecánica, motor, dados, recursos y alias sin reescribir los Markdown originales.
- **Sistema activo:** al pulsar «Usar como sistema activo», el DM recibe la ficha, tu sección de personalización y los documentos vinculados.
- **Mi material:** sube aventuras propias en `.md`, `.txt` o `.pdf`. Los PDF se extraen con `pypdf`; todo se guarda en `api/data/biblioteca/` y no se versiona.
- **Generadores Mythic:** pregunta sí/no con caos, significado de evento, evento completo y ajuste de escena. La tirada se resuelve en el backend y queda en `dice_logs`.
- **PDF de referencia:** `biblioteca/documentos/principales-sistemas-de-rol-de-mesa.pdf` alimenta la guía `panorama-sistemas-rol` con las familias d20, d100/BRP, PbtA, Fate y 3D6/GURPS.

Para regenerar los índices y la interfaz clásica después de editar fichas:

```powershell
python biblioteca\tools\build_index.py
```

## Proyector de mapas (M11)

La sala de proyección vive en `http://127.0.0.1:3010/pantalla/proyector` y extiende el sistema de escenas sin crear una pantalla aislada.

- **Mapa subido al servidor:** JPG, PNG, WEBP, GIF o AVIF hasta 15 MB. Se guarda en `api/data/escenarios/` (fuera de Git) y se sirve en `/escenas-assets/`.
- **Imagen transformable:** rotación de -180° a 180° (con giros rápidos de 90°), zoom de 0.25× a 4× y paneo arrastrando la vista previa.
- **Rejilla independiente:** se dibuja sobre el mapa, no se hornea. Toggle de visibilidad, color, opacidad y un dial de tamaño de celda en centímetros.
- **Calibración física:** ancho real de la pantalla en centímetros. La celda se calcula en `cm × (ancho_px_pantalla / ancho_cm)`; sin calibrar se asumen 96 dpi. El popup recalcula la rejilla con el ancho de su propia pantalla.
- **Ventana emergente:** `Proyectar` abre `/proyector` en un popup que se arrastra al segundo monitor; `Pantalla 2` intenta colocarlo automáticamente con la API Multi-Screen. La ventana principal sigue siendo el control.
- **Sincronización en vivo:** cada cambio se publica por `BroadcastChannel` + `localStorage` y se persiste en `scenes.presentacion_json`; el popup también sondea la API como respaldo.
- **Tokens incluidos:** la capa de tokens se mueve, gira y escala con el mapa, pero los emojis se mantienen derechos y legibles.

### Luces y efectos superpuestos (M12)

La sala de proyección incluye capas de ambiente que se dibujan sobre el mapa y la rejilla, sin modificar la imagen original.

- **Presets:** luz cálida, niebla, portal, aurora y bruma densa, con patrones radiales, cónicos, lineales y de ondas.
- **Texturas animadas:** PNG, WEBP, GIF, APNG, MP4 y WEBM con transparencia; se suben desde el panel y se sirven en `/escenas-assets/`.
- **Edición en vivo:** posición arrastrando la capa en la vista previa, tamaño, rotación, opacidad, desenfoque, modo de mezcla y velocidad de animación.
- **Capas y tokens:** por defecto las capas quedan debajo de los tokens (z-index 15) y encima de la rejilla; «pintar encima de los tokens» las sube a z-index 25.
- **Persistencia:** las capas viven en `scenes.presentacion_json.efectos` con posiciones en porcentaje del lienzo. Límites: 24 capas por escena y 80 MB por archivo.
- **API:** `POST /api/escenarios/{id}/efectos` y `DELETE /api/escenarios/{id}/efectos/{efecto_id}`. Al borrar una escena se eliminan también sus mapas y texturas.

La configuración queda en `scenes.presentacion_json` (`zoom`, `rotacion`, `pan_x`, `pan_y`, `grid_visible`, `grid_cm`, `grid_color`, `grid_opacity`, el archivo de mapa y la lista de efectos). La migración de SQLite añade la columna de forma idempotente sin borrar datos.

## Pruebas

```powershell
# Backend: contrato de módulos, dados, reglas, saves, contexto
cd api
.\.venv\Scripts\python -m pytest -q

# Frontend: compilación de producción y tipos
cd web
npm run build
```

Resultado actual: **112 tests backend en verde** (contrato HTTP, context pack, servidor MCP: tools de lectura/escritura, resources, prompts, auth, auditoría, idempotencia, puente MiniBase, campañas/recap, narración y documentación) y build de Next.js sin errores.

## Estructura

```text
TTRPG-Assistant/
├─ api/
│  ├─ ai/                  Router de proveedores y modelos
│  ├─ modules/             Un router por módulo + contrato común
│  ├─ rules/               Motor de dados y núcleos d20/Mythic/spawn
│  ├─ tests/               pytest del contrato HTTP
│  ├─ context.py           Contexto agregado para la IA
│  ├─ context_pack.py      Context pack por capas con presupuesto (T1)
│  ├─ mcp/                 Servidor MCP: server.py + tools (T2)
│  ├─ mcp_server.py        Entrypoint MCP (stdio / HTTP loopback)
│  ├─ seeds.py             Datos demo idempotentes
│  └─ main.py              FastAPI, CORS, estáticos y lifespan
├─ web/
│  └─ src/
│     ├─ app/              Rutas App Router
│     ├─ components/       Shell, slots, overlays, tablero, dados 3D
│     ├─ lib/              API tipada, store, audio, acciones IA
│     └─ modules/          Los 17 módulos + registry.tsx
├─ biblioteca/             Fichas, taxonomía, documentos y build_index.py
├─ iniciar.ps1             Arranque de API + web en Windows
├─ ROADMAP.md
├─ MODULES.md
└─ dev_dairy.md
```

`api/data/` (SQLite, sonidos, tokens, biblioteca y mapas de escenario) está fuera de Git.

## Estado del MVP

Las fases **M0–M12** están implementadas. El checklist completo de demo está marcado en `ROADMAP.md`. Quedan como mejoras posteriores (no bloqueantes): drag & drop de módulos entre slots, subida de archivos de audio desde la UI, módulo de visión futura y calibración física persistente por pantalla en el backend.
