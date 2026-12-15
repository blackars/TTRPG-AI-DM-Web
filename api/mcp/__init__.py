"""Paquete del servidor MCP de TTRPG-Assistant (`api/mcp/`).

Ojo con la colisión de nombres: este paquete se llama `mcp`, igual que el
SDK oficial (`mcp==1.30.0`, del que importamos `mcp.server.fastmcp`). Si
`api/` está en `sys.path` (al ejecutar `api/mcp_server.py` o bajo pytest),
Python encuentra primero *este* paquete. Por eso:

- `pkgutil.extend_path` mezcla este directorio con el del SDK en `__path__`,
  de modo que los submódulos del SDK (`mcp.types`, …) siguen resolviéndose.
- El entrypoint `api/mcp_server.py` precarga el SDK con `api/` fuera de
  `sys.path` y después carga `server.py` por ruta de fichero; es la vía
  soportada (ver la sección «MCP» del README).
"""
from __future__ import annotations

from pkgutil import extend_path

__path__ = extend_path(__path__, __name__)  # noqa: F811
