"""
Capa de preparación y disponibilidad del runtime de J.A.R.V.I.S. (N9.1 — Tarea 1).

Responsabilidades exclusivas de este paquete en Tarea 1:
1. Exponer contratos tipados e inmutables de disponibilidad (`SubsystemReadiness`,
   `N5ReadinessReport`, `N8ReadinessReport`, `RuntimeReadiness`, `StartupInspectionResult`).
2. Ejecutar la inspección y recuperación de arranque de N5 sin crear directorios ni archivos
   innecesarios en instalaciones limpias, detectando estados `RECOVERY_FAILED` persistidos,
   journals corruptos, estados ambiguos y errores de permisos/E/S.
3. Inspeccionar la base de datos N8 (`data/experiences.db`) mediante `os.stat()` y verificación
   de solo lectura sin crearla si no existe, adjuntando una única instancia de `MemoryEngine`
   y ejecutando la reconciliación de seguridad N5 -> N8 cuando corresponde.

No importa módulos de audio, GPU, voz, N6, N7 ni clientes LLM para preservar el arranque liviano.
"""

from __future__ import annotations

from src.runtime.readiness import (
    N5InspectionStatus,
    N5ReadinessReport,
    N8InspectionStatus,
    N8ReadinessReport,
    RuntimeReadiness,
    StartupInspectionResult,
    SubsystemReadiness,
    bind_readiness_guards,
    evaluate_runtime_startup,
    inspect_and_reconcile_n8,
    inspect_and_recover_n5,
    inspect_n8_db_file,
    is_mutable_skill_call,
    resolve_effective_tool_registry,
    resolve_runtime_n5_journal_dir,
    resolve_runtime_n8_db_path,
)

__all__ = [
    "N5InspectionStatus",
    "N5ReadinessReport",
    "N8InspectionStatus",
    "N8ReadinessReport",
    "RuntimeReadiness",
    "StartupInspectionResult",
    "SubsystemReadiness",
    "bind_readiness_guards",
    "evaluate_runtime_startup",
    "inspect_and_reconcile_n8",
    "inspect_and_recover_n5",
    "inspect_n8_db_file",
    "is_mutable_skill_call",
    "resolve_effective_tool_registry",
    "resolve_runtime_n5_journal_dir",
    "resolve_runtime_n8_db_path",
]
