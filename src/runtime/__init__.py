"""
Capa de preparación, disponibilidad y canales de decisión humana del runtime de J.A.R.V.I.S.
(N9.1 — Tareas 1, 2 y 3).

Responsabilidades exclusivas de este paquete:
1. Exponer contratos tipados e inmutables de disponibilidad (`SubsystemReadiness`,
   `N5ReadinessReport`, `N8ReadinessReport`, `RuntimeReadiness`, `StartupInspectionResult`).
2. Ejecutar la inspección y recuperación de arranque de N5 sin crear directorios ni archivos
   innecesarios en instalaciones limpias, detectando estados `RECOVERY_FAILED` persistidos,
   journals corruptos, estados ambiguos y errores de permisos/E/S.
3. Inspeccionar la base de datos N8 (`data/experiences.db`) mediante `os.stat()` y verificación
   de solo lectura sin crearla si no existe, adjuntando una única instancia de `MemoryEngine`
   y ejecutando la reconciliación de seguridad N5 -> N8 cuando corresponde.
4. Exponer contratos de decisión humana explícita (`ApprovalChannel`, `ConsoleApprovalChannel`,
   `VoiceApprovalChannel`, `UnavailableApprovalChannel`, `ApprovalRequest`, `ApprovalDecision`,
   `ApprovalCoordinator`) desacoplados de la autoridad exclusiva de autorización N5.

No importa módulos de audio, GPU, voz, N6, N7 ni clientes LLM para preservar el arranque liviano.
"""

from __future__ import annotations

from src.runtime.approval import (
    ApprovalChannel,
    ApprovalCoordinator,
    ApprovalDecision,
    ApprovalDecisionStatus,
    ApprovalItemPreview,
    ApprovalRequest,
    ApprovalRequestLifecycleState,
    ApprovalTargetBinding,
    ApprovalTargetKind,
    ConsoleApprovalChannel,
    PROCESS_APPROVAL_SESSION_ID,
    UnavailableApprovalChannel,
    VoiceApprovalChannel,
    compute_parameters_fingerprint,
    get_process_approval_session_id,
    normalize_console_response,
    resolve_approval_channel,
)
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
from src.runtime.jarvis_runtime import JarvisRuntime, RuntimeLifecycleError, RuntimeState
from src.runtime.nl_coordinator import (
    CoordinationResult,
    CoordinationRouteKind,
    CoordinationStatus,
    NaturalLanguageCoordinator,
    PreparedToolDispatch,
    compute_proposal_digest,
)
from src.runtime.tool_dispatcher import (
    GovernedDispatchResult,
    GovernedDispatchStatus,
    GovernedToolDispatcher,
)

__all__ = [
    "ApprovalChannel",
    "ApprovalCoordinator",
    "ApprovalDecision",
    "ApprovalDecisionStatus",
    "ApprovalItemPreview",
    "ApprovalRequest",
    "ApprovalRequestLifecycleState",
    "ApprovalTargetBinding",
    "ApprovalTargetKind",
    "ConsoleApprovalChannel",
    "CoordinationResult",
    "CoordinationRouteKind",
    "CoordinationStatus",
    "GovernedDispatchResult",
    "GovernedDispatchStatus",
    "GovernedToolDispatcher",
    "N5InspectionStatus",
    "N5ReadinessReport",
    "N8InspectionStatus",
    "N8ReadinessReport",
    "NaturalLanguageCoordinator",
    "PROCESS_APPROVAL_SESSION_ID",
    "PreparedToolDispatch",
    "RuntimeReadiness",
    "JarvisRuntime",
    "RuntimeLifecycleError",
    "RuntimeState",
    "StartupInspectionResult",
    "SubsystemReadiness",
    "UnavailableApprovalChannel",
    "VoiceApprovalChannel",
    "bind_readiness_guards",
    "compute_parameters_fingerprint",
    "compute_proposal_digest",
    "evaluate_runtime_startup",
    "get_process_approval_session_id",
    "inspect_and_reconcile_n8",
    "inspect_and_recover_n5",
    "inspect_n8_db_file",
    "is_mutable_skill_call",
    "normalize_console_response",
    "resolve_approval_channel",
    "resolve_effective_tool_registry",
    "resolve_runtime_n5_journal_dir",
    "resolve_runtime_n8_db_path",
]
