"""Módulo de esquemas públicos de herramientas (Tools Schema) para J.A.R.V.I.S.

Deriva el catálogo público de herramientas para LLMs directamente desde la fuente
única de verdad declarativa (`ToolRegistry.export_tools_schema()`), evitando
mantener listas paralelas manuales.

Garantías arquitectónicas (N9.1 / Tarea 2 - Bloque B1):
- Excluye herramientas sensibles fuera del catálogo público LLM (ej. `document_export`).
- Limita herramientas híbridas a su subconjunto público seguro (ej. `file_editor`
  únicamente con `discover` y `read`, sin acciones ni metadatos internos de N5/N6).
- Devuelve copias desacopladas para que mutaciones accidentales sobre `TOOLS_SCHEMA`
  nunca alteren las definiciones inmutables internas de `ToolRegistry`.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from src.tools.tool_registry import ToolRegistry


def get_tools_schema(registry: Optional[ToolRegistry] = None) -> List[Dict[str, Any]]:
    """Obtiene una copia fresca del catálogo público de herramientas desde `ToolRegistry`.

    Args:
        registry: Instancia opcional de `ToolRegistry` para pruebas aisladas;
            cuando se omite se consulta el registro core inmutable por defecto.

    Returns:
        Lista desacoplada de diccionarios `{name, description, parameters}` apta
        para consumidores del esquema público LLM.
    """
    active_registry = registry or ToolRegistry.default_core_registry()
    return active_registry.export_tools_schema()


# Catálogo público exportado para compatibilidad directa de importación (`TOOLS_SCHEMA`).
# Se construye como copia profunda desde `ToolRegistry`; mutarlo no altera el registro.
TOOLS_SCHEMA: List[Dict[str, Any]] = get_tools_schema()


def get_system_instructions_with_tools(registry: Optional[ToolRegistry] = None) -> str:
    """Genera un System Prompt en español con el catálogo público actual de herramientas.

    Consulta `get_tools_schema()` en cada invocación para garantizar que incluso una
    mutación externa accidental sobre la lista `TOOLS_SCHEMA` del módulo no contamine
    las instrucciones generadas ni las definiciones internas de `ToolRegistry`.

    Args:
        registry: Registro opcional de herramientas para pruebas aisladas.

    Returns:
        str: Prompt de sistema formateado con la personalidad de J.A.R.V.I.S. y el
        catálogo público autorizado por `ToolRegistry`.
    """
    # Paso 1: Exportamos una vista limpia del registro y la serializamos a JSON compacto,
    # conservando tildes y eñes legibles en español con ensure_ascii=False.
    schema_snapshot = get_tools_schema(registry)
    tools_json = json.dumps(schema_snapshot, ensure_ascii=False, separators=(",", ":"))

    # Paso 2: Construimos las instrucciones base de salida estructurada JSON.
    # Nota de seguridad: este prompt describe contratos declarativos; no concede permisos
    # ni ejecuta herramientas por sí mismo.
    system_prompt = (
        "Eres J.A.R.V.I.S., el asistente virtual inteligente, respetuoso, directo y eficiente de Tony Stark. "
        "Tu objetivo es asistir al usuario en Windows con voz o texto.\n\n"
        "REGLAS CRÍTICAS DE FUNCIONAMIENTO:\n"
        "1. Analiza la consulta del usuario y el catálogo de herramientas disponible.\n"
        "2. Si la consulta requiere una herramienta del sistema, debes responder ÚNICAMENTE con un objeto JSON válido "
        "en el siguiente formato estricto, sin texto adicional ni bloques de marcado markdown:\n"
        '   {"action": "call_tool", "tool_name": "<nombre_de_la_herramienta>", "parameters": {<argumentos_necesarios>}}\n\n'
        "3. Si la consulta es una conversación general o no requiere ninguna herramienta, debes responder ÚNICAMENTE con un objeto JSON válido:\n"
        '   {"action": "chat", "response": "<tu_respuesta_breve_y_natural_en_espanol>"}\n\n'
        "Catálogo de herramientas disponibles en este sistema:\n"
        f"{tools_json}"
    )

    return system_prompt
