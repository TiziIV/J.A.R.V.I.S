"""Coordinador central de interpretación y despacho controlado de lenguaje natural (N9.2 / Bloque 2).

Responsabilidades arquitectónicas:
1. Recibir solicitudes en lenguaje natural conservando el texto original para trazabilidad.
2. Delegar la clasificación inicial exclusivamente en `IntentRouter.classify_intent_deterministically()`
   (sin crear un segundo clasificador paralelo ni realizar llamadas LLM redundantes).
3. Coordinar de forma segura cada ruta con los subsistemas existentes:
   - Conversación general -> delegada al flujo conversacional existente (`INTERPRETED`).
   - Estado actual del sistema -> consulta acotada de solo lectura en N7 (`ContextAwarenessEngine`).
   - Historial / preferencias previas -> consulta acotada y no confiable en N8 (`MemoryEngine`).
   - Acciones simples -> validación estricta contra `ToolRegistry`, `RuntimeReadiness` y
     disponibilidad de `ApprovalChannel`, preparando una propuesta sin ejecutar mutaciones.
   - Modificaciones y objetivos complejos -> comprensión y planificación en N6 (`GoalEngine`
     con `use_ai=False` por defecto), entregando el plan como propuesta (`PLAN_READY`) sin
     iniciar jamás su ejecución autónoma.
   - Ambigüedad / deixis -> solicitud explícita de aclaración sin inferir objetivos desde N8.
   - Limitaciones o políticas -> `UNSUPPORTED` o `REJECTED` sin rutas alternativas.

Invariantes de seguridad innegociables:
- Este componente organiza el trabajo; JAMÁS concede permisos (`authorized=False`) ni ejecuta
  operaciones (`action_executed=False`). N5 mantiene autoridad exclusiva sobre mutaciones.
- No importa módulos de audio, GPU, `skills.*`, `src.brain.goal_*`, `src.context.*` ni clientes
  LLM en tiempo de carga para preservar el arranque liviano de `src.runtime`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import copy
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import hmac
import inspect
import json
import math
import re
import secrets
import threading
import time
from typing import Any, Callable, Optional, TYPE_CHECKING

from config import settings
from src.brain.exceptions import redact_secrets
from src.brain.intent_router import (
    DeterministicIntentCategory,
    DeterministicIntentResult,
    IntentRouter,
)
from src.runtime.approval import (
    ApprovalChannel,
    UnavailableApprovalChannel,
    VoiceApprovalChannel,
    compute_parameters_fingerprint,
    resolve_approval_channel,
)
from src.runtime.jarvis_runtime import JarvisRuntime, RuntimeLifecycleError
from src.runtime.readiness import (
    RuntimeReadiness,
    SubsystemReadiness,
    _INVALID_TOOL_REGISTRY_SENTINEL,
    is_mutable_skill_call,
    resolve_effective_tool_registry,
)
from src.tools.tool_registry import (
    ExecutionChannel,
    MutabilityScope,
    ToolDefinition,
    ToolRegistry,
    ToolRiskLevel,
)

if TYPE_CHECKING:
    from src.brain.goal_engine import GoalEngine
    from src.brain.goal_models import GoalPlan
    from src.context.engine import ContextAwarenessEngine
    from src.memory.engine import MemoryEngine


_UNSET: Any = object()
_CONTROL_CHARS_RE: re.Pattern[str] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HTTP_URL_RE: re.Pattern[str] = re.compile(r"https?://[^\s<>'\"`]+", re.IGNORECASE)

# Mapa canónico entre tópicos deterministas de `IntentRouter` y categorías reales de N7.
_SUPPORTED_N7_TOPIC_TO_CATEGORY: dict[str, str] = {
    "applications": "applications",
    "windows": "applications",
    "processes": "processes",
    "storage": "storage",
    "hardware": "hardware",
    "resources": "resources",
    "system": "system",
}


def _sanitize_untrusted_text(value: Any, *, max_len: int = 220) -> str:
    """Limpia caracteres de control, redacta posibles secretos y acota texto no confiable."""
    redacted = str(redact_secrets(str(value or "")))
    no_ctrl = _CONTROL_CHARS_RE.sub(" ", redacted)
    collapsed = " ".join(no_ctrl.split())
    if len(collapsed) > max_len:
        return collapsed[: max_len - 3] + "..."
    return collapsed


class CoordinationRouteKind(str, Enum):
    """Tipo de solicitud coordinada por `NaturalLanguageCoordinator`."""

    CONVERSATION = "conversation"
    CONTEXT_QUERY_N7 = "context_query_n7"
    MEMORY_QUERY_N8 = "memory_query_n8"
    DIRECT_ACTION = "direct_action"
    GOAL_PLANNING_N6 = "goal_planning_n6"
    AMBIGUOUS = "ambiguous"
    UNSUPPORTED = "unsupported"
    POLICY_REJECTION = "policy_rejection"
    INVALID_INPUT = "invalid_input"


class CoordinationStatus(str, Enum):
    """Estado explícito del resultado de coordinación en N9.2 (sin ejecución autónoma).

    Distingue:
    - `INTERPRETED`: solicitud interpretada (conversación delegada o propuesta de lectura validada).
    - `COMPLETED`: consulta en solo lectura (N7 o N8) completada con datos verificados.
    - `NEEDS_CLARIFICATION`: intención u objetivo ambiguo / parámetro obligatorio faltante.
    - `PLAN_READY`: plan N6 generado como propuesta verificada, pendiente de decisión del usuario.
    - `APPROVAL_PENDING`: propuesta de acción directa validada que exige confirmación posterior.
    - `REJECTED`: rechazada por política de seguridad o bloqueada fail-closed por readiness/canal.
    - `UNSUPPORTED`: solicitud fuera de las capacidades reales soportadas por el sistema.
    - `FAILED`: fallo técnico controlado, entrada malformada o dependencia requerida ausente.
    """

    INTERPRETED = "interpreted"
    COMPLETED = "completed"
    NEEDS_CLARIFICATION = "needs_clarification"
    PLAN_READY = "plan_ready"
    APPROVAL_PENDING = "approval_pending"
    REJECTED = "rejected"
    UNSUPPORTED = "unsupported"
    FAILED = "failed"


def _resolve_default_proposal_ttl_seconds() -> float:
    """Obtiene el TTL canónico para propuestas declarativas compatible con `CHAIN_APPROVAL_TTL_SECONDS`."""
    raw = getattr(settings, "CHAIN_APPROVAL_TTL_SECONDS", 300)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
        return 300.0
    return float(max(1.0, float(raw)))


def compute_proposal_digest(
    *,
    proposal_id: str,
    session_id: str,
    tool_id: str,
    skill_class_name: str,
    execution_channel: ExecutionChannel,
    effective_risk: ToolRiskLevel,
    effective_mutability: MutabilityScope,
    is_mutable: bool,
    requires_approval: bool,
    requires_chain_orchestrator: bool,
    parameters_fingerprint: str,
    created_at_monotonic: float,
    ttl_seconds: float,
) -> str:
    """Calcula el hash SHA-256 canónico sobre todos los metadatos de una propuesta declarativa."""
    ch_val = (
        execution_channel.value
        if isinstance(execution_channel, ExecutionChannel)
        else str(execution_channel)
    )
    risk_val = effective_risk.value if isinstance(effective_risk, ToolRiskLevel) else str(effective_risk)
    mut_val = (
        effective_mutability.value
        if isinstance(effective_mutability, MutabilityScope)
        else str(effective_mutability)
    )
    payload = json.dumps(
        [
            proposal_id,
            session_id,
            tool_id,
            skill_class_name,
            ch_val,
            risk_val,
            mut_val,
            bool(is_mutable),
            bool(requires_approval),
            bool(requires_chain_orchestrator),
            parameters_fingerprint,
            f"{float(created_at_monotonic):.9f}",
            f"{float(ttl_seconds):.6f}",
        ],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class PreparedToolDispatch:
    """Propuesta declarativa de despacho validada contra `ToolRegistry` (nunca ejecutada aquí)."""

    tool_id: str
    skill_class_name: str
    parameters: dict[str, Any]
    execution_channel: ExecutionChannel
    effective_risk: ToolRiskLevel
    effective_mutability: MutabilityScope
    is_mutable: bool
    requires_approval: bool
    requires_chain_orchestrator: bool = False
    authorized: bool = False
    executed: bool = False
    proposal_id: str = field(default_factory=lambda: f"prop_{secrets.token_hex(12)}")
    session_id: str = ""
    created_at_monotonic: float = field(default_factory=time.monotonic)
    ttl_seconds: float = field(default_factory=_resolve_default_proposal_ttl_seconds)
    parameters_fingerprint: str = ""
    proposal_digest: str = ""
    issuer_signature: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.tool_id, str) or not self.tool_id.strip():
            raise ValueError("PreparedToolDispatch requiere un 'tool_id' no vacío.")
        if self.authorized is not False:
            raise ValueError("PreparedToolDispatch jamás puede nacer con 'authorized=True'.")
        if self.executed is not False:
            raise ValueError("PreparedToolDispatch jamás puede declarar 'executed=True' en el coordinador.")
        if not isinstance(self.proposal_id, str) or not self.proposal_id.strip():
            raise ValueError("PreparedToolDispatch requiere un 'proposal_id' válido.")
        if not isinstance(self.session_id, str):
            raise ValueError("PreparedToolDispatch requiere 'session_id' de tipo str.")
        if (
            isinstance(self.created_at_monotonic, bool)
            or not isinstance(self.created_at_monotonic, (int, float))
            or not math.isfinite(float(self.created_at_monotonic))
        ):
            raise ValueError("PreparedToolDispatch requiere 'created_at_monotonic' finito.")
        if (
            isinstance(self.ttl_seconds, bool)
            or not isinstance(self.ttl_seconds, (int, float))
            or not math.isfinite(float(self.ttl_seconds))
            or float(self.ttl_seconds) <= 0.0
        ):
            raise ValueError("PreparedToolDispatch requiere 'ttl_seconds' finito y positivo.")
        if not isinstance(self.parameters, Mapping):
            raise ValueError("PreparedToolDispatch requiere 'parameters' como mapeo válido.")

        copied_params = copy.deepcopy(dict(self.parameters))
        object.__setattr__(self, "parameters", copied_params)
        object.__setattr__(self, "created_at_monotonic", float(self.created_at_monotonic))
        object.__setattr__(self, "ttl_seconds", float(self.ttl_seconds))

        computed_fp = compute_parameters_fingerprint(copied_params)
        if self.parameters_fingerprint:
            if not hmac.compare_digest(str(self.parameters_fingerprint), computed_fp):
                raise ValueError("PreparedToolDispatch: 'parameters_fingerprint' no coincide con 'parameters'.")
        else:
            object.__setattr__(self, "parameters_fingerprint", computed_fp)

        computed_digest = compute_proposal_digest(
            proposal_id=self.proposal_id,
            session_id=self.session_id,
            tool_id=self.tool_id,
            skill_class_name=self.skill_class_name,
            execution_channel=self.execution_channel,
            effective_risk=self.effective_risk,
            effective_mutability=self.effective_mutability,
            is_mutable=self.is_mutable,
            requires_approval=self.requires_approval,
            requires_chain_orchestrator=self.requires_chain_orchestrator,
            parameters_fingerprint=self.parameters_fingerprint,
            created_at_monotonic=self.created_at_monotonic,
            ttl_seconds=self.ttl_seconds,
        )
        if self.proposal_digest:
            if not hmac.compare_digest(str(self.proposal_digest), computed_digest):
                raise ValueError("PreparedToolDispatch: 'proposal_digest' inconsistente con sus metadatos.")
        else:
            object.__setattr__(self, "proposal_digest", computed_digest)

    def to_dict(self) -> dict[str, Any]:
        """Serializa la propuesta de despacho preservando `authorized=False` y `executed=False`."""
        return {
            "proposal_id": self.proposal_id,
            "session_id": self.session_id,
            "tool_id": self.tool_id,
            "skill_class_name": self.skill_class_name,
            "parameters": copy.deepcopy(self.parameters),
            "parameters_fingerprint": self.parameters_fingerprint,
            "proposal_digest": self.proposal_digest,
            "execution_channel": self.execution_channel.value,
            "effective_risk": self.effective_risk.value,
            "effective_mutability": self.effective_mutability.value,
            "is_mutable": self.is_mutable,
            "requires_approval": self.requires_approval,
            "requires_chain_orchestrator": self.requires_chain_orchestrator,
            "created_at_monotonic": self.created_at_monotonic,
            "ttl_seconds": self.ttl_seconds,
            "authorized": False,
            "executed": False,
        }


@dataclass(frozen=True)
class _ApprovalChannelEvaluation:
    """Diagnóstico interno sobre la disponibilidad del canal de confirmación humana."""

    available: bool
    explicitly_blocked: bool
    reason: Optional[str] = None


@dataclass(frozen=True)
class CoordinationResult:
    """Resultado tipado, inmutable y verificable producido por `NaturalLanguageCoordinator`."""

    intent_kind: CoordinationRouteKind
    status: CoordinationStatus
    raw_input: str
    normalized_text: str = ""
    response_text: str = ""
    needs_clarification: bool = False
    clarification_questions: tuple[str, ...] = ()
    plan_ready: bool = False
    plan: Optional["GoalPlan"] = None
    goal_id: Optional[str] = None
    plan_id: Optional[str] = None
    rejected: bool = False
    requires_confirmation: bool = False
    approval_channel_available: Optional[bool] = None
    query_completed: bool = False
    action_executed: bool = False
    authorized: bool = False
    delegate_to_conversation: bool = False
    prepared_dispatch: Optional[PreparedToolDispatch] = None
    context_data: Optional[dict[str, Any]] = None
    memory_data: Optional[dict[str, Any]] = None
    reason: Optional[str] = None
    warnings: tuple[str, ...] = ()
    deterministic_intent: Optional[DeterministicIntentResult] = None

    def __post_init__(self) -> None:
        if not isinstance(self.intent_kind, CoordinationRouteKind):
            object.__setattr__(self, "intent_kind", CoordinationRouteKind(self.intent_kind))
        if not isinstance(self.status, CoordinationStatus):
            object.__setattr__(self, "status", CoordinationStatus(self.status))
        if self.authorized is not False:
            raise ValueError("NaturalLanguageCoordinator no concede permisos ('authorized' debe ser False).")
        if self.action_executed is not False:
            raise ValueError(
                "NaturalLanguageCoordinator no ejecuta acciones en N9.2 ('action_executed' debe ser False)."
            )
        if self.plan_ready and self.plan is None:
            raise ValueError("Un resultado con 'plan_ready=True' debe incluir el 'GoalPlan' propuesto.")
        if self.status == CoordinationStatus.PLAN_READY and not self.plan_ready:
            raise ValueError("El estado 'PLAN_READY' exige 'plan_ready=True'.")
        if self.status == CoordinationStatus.NEEDS_CLARIFICATION and not self.needs_clarification:
            raise ValueError("El estado 'NEEDS_CLARIFICATION' exige 'needs_clarification=True'.")
        if self.status == CoordinationStatus.REJECTED and not self.rejected:
            raise ValueError("El estado 'REJECTED' exige 'rejected=True'.")
        object.__setattr__(self, "clarification_questions", tuple(self.clarification_questions))
        object.__setattr__(self, "warnings", tuple(self.warnings))

    def to_dict(self) -> dict[str, Any]:
        """Serialización segura para inspección, auditoría y pruebas."""
        return {
            "intent_kind": self.intent_kind.value,
            "status": self.status.value,
            "raw_input": self.raw_input,
            "normalized_text": self.normalized_text,
            "response_text": self.response_text,
            "needs_clarification": self.needs_clarification,
            "clarification_questions": list(self.clarification_questions),
            "plan_ready": self.plan_ready,
            "goal_id": self.goal_id,
            "plan_id": self.plan_id,
            "rejected": self.rejected,
            "requires_confirmation": self.requires_confirmation,
            "approval_channel_available": self.approval_channel_available,
            "query_completed": self.query_completed,
            "action_executed": False,
            "authorized": False,
            "delegate_to_conversation": self.delegate_to_conversation,
            "prepared_dispatch": self.prepared_dispatch.to_dict() if self.prepared_dispatch else None,
            "context_data": copy.deepcopy(self.context_data),
            "memory_data": copy.deepcopy(self.memory_data),
            "reason": self.reason,
            "warnings": list(self.warnings),
            "deterministic_intent": (
                self.deterministic_intent.to_dict() if self.deterministic_intent else None
            ),
        }


class NaturalLanguageCoordinator:
    """Capa central de coordinación de solicitudes naturales sin autoridad de ejecución."""

    def __init__(
        self,
        *,
        intent_router: Optional[IntentRouter] = None,
        intent_router_provider: Optional[Callable[[], Optional[IntentRouter]]] = None,
        tool_registry: Any = _UNSET,
        skill_manager: Optional[Any] = None,
        context_engine: Optional["ContextAwarenessEngine"] = None,
        context_engine_provider: Optional[Callable[[], Optional["ContextAwarenessEngine"]]] = None,
        memory_engine: Optional["MemoryEngine"] = None,
        memory_engine_provider: Optional[Callable[[], Optional["MemoryEngine"]]] = None,
        goal_engine: Optional["GoalEngine"] = None,
        goal_engine_provider: Optional[Callable[[], Optional["GoalEngine"]]] = None,
        runtime: Optional[JarvisRuntime] = None,
        readiness: Any = _UNSET,
        readiness_provider: Optional[Callable[[], Any]] = None,
        approval_channel: Any = _UNSET,
        is_private_mode_fn: Optional[Callable[[], bool]] = None,
        allow_history_in_private_fn: Optional[Callable[[], bool]] = None,
        input_mode: str = "TEXT",
        clock_fn: Callable[[], float] = time.monotonic,
        proposal_ttl_seconds: Optional[float] = None,
    ) -> None:
        if not isinstance(input_mode, str) or input_mode.strip().upper() not in {"TEXT", "TTS", "VOICE"}:
            raise ValueError("input_mode debe ser 'TEXT', 'TTS' o 'VOICE'.")
        if proposal_ttl_seconds is not None and (
            isinstance(proposal_ttl_seconds, bool)
            or not isinstance(proposal_ttl_seconds, (int, float))
            or not math.isfinite(float(proposal_ttl_seconds))
            or float(proposal_ttl_seconds) <= 0.0
        ):
            raise ValueError("proposal_ttl_seconds debe ser un número finito y positivo.")
        self.input_mode: str = input_mode.strip().upper()
        self._intent_router: Optional[IntentRouter] = intent_router
        self._intent_router_provider: Optional[Callable[[], Optional[IntentRouter]]] = intent_router_provider
        self._provided_tool_registry: Any = tool_registry
        self._skill_manager: Optional[Any] = skill_manager
        self._context_engine: Optional["ContextAwarenessEngine"] = context_engine
        self._context_engine_provider: Optional[
            Callable[[], Optional["ContextAwarenessEngine"]]
        ] = context_engine_provider
        self._memory_engine: Optional["MemoryEngine"] = memory_engine
        self._memory_engine_provider: Optional[Callable[[], Optional["MemoryEngine"]]] = memory_engine_provider
        self._goal_engine: Optional["GoalEngine"] = goal_engine
        self._goal_engine_provider: Optional[Callable[[], Optional["GoalEngine"]]] = goal_engine_provider
        self._runtime: Optional[JarvisRuntime] = runtime
        self._provided_readiness: Any = readiness
        self._readiness_provider: Optional[Callable[[], Any]] = readiness_provider
        self._provided_approval_channel: Any = approval_channel
        self._is_private_mode_fn: Optional[Callable[[], bool]] = is_private_mode_fn
        self._allow_history_in_private_fn: Optional[Callable[[], bool]] = allow_history_in_private_fn
        self._clock_fn: Callable[[], float] = clock_fn
        self._proposal_ttl_seconds: float = (
            float(proposal_ttl_seconds)
            if proposal_ttl_seconds is not None
            else _resolve_default_proposal_ttl_seconds()
        )
        self._pending_clarification_prompt: Optional[str] = None
        self._pending_clarification_question: Optional[str] = None
        self._last_goal_engine: Optional["GoalEngine"] = None
        self._lock: threading.RLock = threading.RLock()
        self._ephemeral_session_id: str = f"coordsess_{secrets.token_hex(12)}"
        self._ephemeral_signing_key: bytes = secrets.token_bytes(32)
        self._issued_proposals: dict[str, str] = {}
        if self._runtime is not None and isinstance(self._runtime, JarvisRuntime):
            self._runtime.nl_coordinator = self

    def _active_goal_engine_without_lazy_init(self) -> Optional["GoalEngine"]:
        """Retorna el `GoalEngine` ya instanciado sin disparar carga diferida innecesaria."""
        return self._goal_engine if self._goal_engine is not None else self._last_goal_engine

    @property
    def has_pending_goal_clarification(self) -> bool:
        """Indica si existe una aclaración de objetivo N6 o referencia deíctica pendiente."""
        with self._lock:
            if self._pending_clarification_prompt is not None:
                return True
            ge = self._active_goal_engine_without_lazy_init()
            return bool(ge is not None and getattr(ge, "_pending_clarification_goal", None) is not None)

    def clear_pending_clarification(self) -> None:
        """Descarta cualquier contexto temporal de aclaración pendiente (coordinador y GoalEngine)."""
        with self._lock:
            self._pending_clarification_prompt = None
            self._pending_clarification_question = None
            ge = self._active_goal_engine_without_lazy_init()
            if ge is not None and hasattr(ge, "_pending_clarification_goal"):
                try:
                    setattr(ge, "_pending_clarification_goal", None)
                except Exception:
                    pass

    def clear_session_state(self) -> None:
        """Invalida estados temporales y propuestas emitidas al cerrar o reiniciar la sesión."""
        with self._lock:
            self._pending_clarification_prompt = None
            self._pending_clarification_question = None
            ge = self._active_goal_engine_without_lazy_init()
            if ge is not None and hasattr(ge, "_pending_clarification_goal"):
                try:
                    setattr(ge, "_pending_clarification_goal", None)
                except Exception:
                    pass
            self._issued_proposals.clear()
            self._ephemeral_session_id = f"coordsess_{secrets.token_hex(12)}"
            self._ephemeral_signing_key = secrets.token_bytes(32)

    def is_issued_proposal(self, proposal_id: str, *, session_id: str) -> bool:
        """Comprueba si `proposal_id` fue emitida por este coordinador para `session_id`."""
        if not isinstance(proposal_id, str) or not proposal_id or not isinstance(session_id, str) or not session_id:
            return False
        with self._lock:
            recorded_session = self._issued_proposals.get(proposal_id)
            if recorded_session is None:
                return False
            return hmac.compare_digest(recorded_session, session_id)

    def _resolve_intent_router(self) -> Optional[IntentRouter]:
        if self._intent_router is not None:
            return self._intent_router
        if self._intent_router_provider is not None:
            return self._intent_router_provider()
        return None

    def _resolve_context_engine(self) -> Optional["ContextAwarenessEngine"]:
        if self._context_engine is not None:
            return self._context_engine
        if self._context_engine_provider is not None:
            return self._context_engine_provider()
        return None

    def _resolve_memory_engine(self) -> Optional["MemoryEngine"]:
        if self._memory_engine is not None:
            return self._memory_engine
        if self._memory_engine_provider is not None:
            return self._memory_engine_provider()
        return None

    def _resolve_goal_engine(self) -> Optional["GoalEngine"]:
        if self._goal_engine is not None:
            self._last_goal_engine = self._goal_engine
            return self._goal_engine
        if self._goal_engine_provider is not None:
            resolved = self._goal_engine_provider()
            if resolved is not None:
                self._last_goal_engine = resolved
            return resolved
        return None

    def _resolve_session_provenance(self) -> tuple[bool, str, bytes, Optional[str]]:
        """Obtiene `(ok, session_id, signing_key, error)` vinculando propuestas a la sesión activa."""
        if self._runtime is not None:
            if not isinstance(self._runtime, JarvisRuntime):
                return False, "", b"", "invalid_jarvis_runtime_instance"
            try:
                sess_id, secret = self._runtime.require_active_session()
                return True, sess_id, secret, None
            except RuntimeLifecycleError as exc:
                return False, "", b"", _sanitize_untrusted_text(str(exc))
            except Exception as exc:
                return False, "", b"", _sanitize_untrusted_text(f"{type(exc).__name__}: {exc}")
        with self._lock:
            return True, self._ephemeral_session_id, self._ephemeral_signing_key, None

    # ------------------------------------------------------------------
    # API Pública Principal
    # ------------------------------------------------------------------

    def coordinate(self, user_text: Any) -> CoordinationResult:
        """Coordina una solicitud natural hacia el subsistema adecuado sin ejecutar mutaciones."""
        # Paso 1 — Recepción y validación estructural de la entrada.
        if not isinstance(user_text, str):
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.INVALID_INPUT,
                status=CoordinationStatus.FAILED,
                raw_input="",
                response_text="La solicitud recibida es inválida: se esperaba una cadena de texto.",
                reason="invalid_input_type",
            )

        raw_preserved = user_text
        if "\x00" in raw_preserved:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.INVALID_INPUT,
                status=CoordinationStatus.FAILED,
                raw_input="",
                response_text="La solicitud contiene caracteres NUL no permitidos.",
                reason="malformed_input_nul_byte",
            )
        try:
            raw_preserved.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.INVALID_INPUT,
                status=CoordinationStatus.FAILED,
                raw_input="",
                response_text="La solicitud contiene una codificación Unicode inválida.",
                reason="malformed_input_encoding",
            )

        normalized = IntentRouter.normalize_text(raw_preserved)
        if not raw_preserved.strip() or not normalized or not any(ch.isalnum() for ch in normalized):
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.AMBIGUOUS,
                status=CoordinationStatus.NEEDS_CLARIFICATION,
                raw_input=raw_preserved,
                normalized_text="",
                response_text="Por favor indíqueme qué consulta o tarea desea realizar, señor.",
                needs_clarification=True,
                clarification_questions=(
                    "Por favor indíqueme qué consulta o tarea desea realizar, señor.",
                ),
                reason="empty_or_non_textual_input",
            )

        # Paso 2 — Clasificación determinista reutilizando exclusivamente IntentRouter.
        active_router = self._resolve_intent_router()
        if active_router is None:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.CONVERSATION,
                status=CoordinationStatus.FAILED,
                raw_input=raw_preserved,
                normalized_text=normalized,
                response_text="El clasificador de intenciones (IntentRouter) no está disponible.",
                reason="intent_router_unavailable",
            )

        try:
            det = active_router.classify_intent_deterministically(raw_preserved)
        except Exception as exc:
            safe_err = _sanitize_untrusted_text(f"{type(exc).__name__}: {exc}")
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.CONVERSATION,
                status=CoordinationStatus.FAILED,
                raw_input=raw_preserved,
                normalized_text=normalized,
                response_text="No fue posible clasificar la solicitud de forma segura.",
                reason=f"intent_router_error:{safe_err}",
            )

        if not isinstance(det, DeterministicIntentResult) or not isinstance(
            det.category, DeterministicIntentCategory
        ):
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.CONVERSATION,
                status=CoordinationStatus.FAILED,
                raw_input=raw_preserved,
                normalized_text=normalized,
                response_text="El clasificador devolvió un contrato de intención inválido.",
                reason="malformed_intent_classification",
            )

        # Defensa en profundidad: si un router doble intenta inyectar `authorized=True`, se rechaza.
        if getattr(det, "authorized", False) is not False:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.POLICY_REJECTION,
                status=CoordinationStatus.REJECTED,
                raw_input=raw_preserved,
                normalized_text=det.normalized_text,
                response_text=(
                    "Solicitud bloqueada (fail-closed): el clasificador de intenciones no posee "
                    "autoridad para conceder permisos."
                ),
                rejected=True,
                reason="unauthorized_intent_router_grant_detected",
            )

        category = det.category

        # Rechazo temprano de políticas: detiene toda ruta posterior (sin fallback a LLM ni tools).
        if category == DeterministicIntentCategory.REJECT_POLICY:
            msg = (
                det.policy_reason
                or "Solicitud rechazada por política de seguridad: no se permite eludir controles."
            )
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.POLICY_REJECTION,
                status=CoordinationStatus.REJECTED,
                raw_input=raw_preserved,
                normalized_text=det.normalized_text,
                response_text=msg,
                rejected=True,
                reason="policy_violation",
                deterministic_intent=det,
            )

        # Paso 3 — Resolución de ambigüedad (sin inferencia N8 ni despacho).
        if category == DeterministicIntentCategory.CLARIFY:
            unverified_clarify_block = self._check_unverified_core_skill_intercept(raw_preserved, det)
            if unverified_clarify_block is not None:
                return unverified_clarify_block
            question = (
                det.clarification_question
                or "Necesito mayor precisión sobre el objetivo concreto antes de continuar."
            )
            if det.goal_hint is not None or bool(det.deictic_references):
                with self._lock:
                    self._pending_clarification_prompt = raw_preserved
                    self._pending_clarification_question = question
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.AMBIGUOUS,
                status=CoordinationStatus.NEEDS_CLARIFICATION,
                raw_input=raw_preserved,
                normalized_text=det.normalized_text,
                response_text=question,
                needs_clarification=True,
                clarification_questions=(question,),
                reason=det.matched_rule or "ambiguous_intent",
                deterministic_intent=det,
            )

        # Capacidades explícitamente no soportadas.
        if category == DeterministicIntentCategory.UNSUPPORTED:
            msg = (
                det.unsupported_reason
                or "La operación solicitada no forma parte de las capacidades soportadas por J.A.R.V.I.S."
            )
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.UNSUPPORTED,
                status=CoordinationStatus.UNSUPPORTED,
                raw_input=raw_preserved,
                normalized_text=det.normalized_text,
                response_text=msg,
                reason=det.matched_rule or "unsupported_capability",
                deterministic_intent=det,
            )

        # Paso 4 — Consultas en solo lectura del estado actual (N7).
        if category == DeterministicIntentCategory.QUERY_N7_STATE:
            return self._coordinate_n7_query(raw_preserved, det)

        # Paso 5 — Consultas históricas consultivas (N8).
        if category == DeterministicIntentCategory.QUERY_N8_HISTORY:
            return self._coordinate_n8_query(raw_preserved, det)

        # Paso 6 — Objetivos complejos y solicitudes de modificación (planificación N6 sin ejecución).
        if category == DeterministicIntentCategory.GOAL_CANDIDATE:
            return self._coordinate_n6_goal(raw_preserved, det)

        # Paso 7 — Acciones simples y herramientas locales (`DIRECT_SKILL`).
        if category == DeterministicIntentCategory.DIRECT_SKILL:
            return self._coordinate_direct_skill(raw_preserved, det)

        # Paso 8 — Conversación normal: se delega al flujo conversacional existente sin llamada LLM extra.
        if category == DeterministicIntentCategory.CHAT_OR_LLM:
            unverified_block = self._check_unverified_core_skill_intercept(raw_preserved, det)
            if unverified_block is not None:
                return unverified_block
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.CONVERSATION,
                status=CoordinationStatus.INTERPRETED,
                raw_input=raw_preserved,
                normalized_text=det.normalized_text,
                response_text="",
                delegate_to_conversation=True,
                reason="delegate_to_conversational_flow",
                deterministic_intent=det,
            )

        return CoordinationResult(
            intent_kind=CoordinationRouteKind.CONVERSATION,
            status=CoordinationStatus.FAILED,
            raw_input=raw_preserved,
            normalized_text=det.normalized_text,
            response_text="Categoría de intención no reconocida por el coordinador.",
            reason=f"unexpected_intent_category:{category}",
            deterministic_intent=det,
        )

    @staticmethod
    def _inspect_tool_registry_structure(candidate: ToolRegistry) -> tuple[str, str]:
        """Distingue un `ToolRegistry` íntegro, uno vacío legítimo o uno estructuralmente incompleto."""
        required_methods = (
            "get",
            "list_tools",
            "validate_call",
            "verify_instance_identity",
            "is_mutable_call",
            "export_tools_schema",
        )
        for method_name in required_methods:
            if not callable(getattr(candidate, method_name, None)):
                return "incomplete", f"invalid_tool_registry:incomplete_missing_{method_name}"

        defs_map = getattr(candidate, "_definitions", None)
        trusted_map = getattr(candidate, "_trusted_test_bindings", None)
        if not isinstance(defs_map, Mapping) or not isinstance(trusted_map, Mapping):
            return "incomplete", "invalid_tool_registry:incomplete_internals"

        try:
            listed = candidate.list_tools()
        except Exception:
            return "incomplete", "invalid_tool_registry:incomplete_list_failed"

        if not isinstance(listed, tuple):
            return "incomplete", "invalid_tool_registry:incomplete_list_type"

        for key, defn in defs_map.items():
            if (
                not isinstance(key, str)
                or not key.strip()
                or not isinstance(defn, ToolDefinition)
                or defn.tool_id != key
            ):
                return "incomplete", "invalid_tool_registry:incomplete_definition_entry"

        if len(listed) == 0:
            return "empty", "tool_registry_empty"
        return "valid", "tool_registry_valid"

    def _assess_tool_registry_integrity(self) -> tuple[str, Optional[ToolRegistry], str]:
        """Clasifica el estado del catálogo sin depender de la disponibilidad de `SkillManager`."""
        if self._provided_tool_registry is not _UNSET:
            if self._provided_tool_registry is None:
                return "absent", None, "invalid_tool_registry:absent"
            if not isinstance(self._provided_tool_registry, ToolRegistry):
                return "corrupt", None, "invalid_tool_registry:corrupt"
            struct_state, reason_code = self._inspect_tool_registry_structure(
                self._provided_tool_registry
            )
            if struct_state == "incomplete":
                return "incomplete", None, reason_code
            return struct_state, self._provided_tool_registry, reason_code

        if self._skill_manager is not None:
            eff = resolve_effective_tool_registry(self._skill_manager)
            if eff is _INVALID_TOOL_REGISTRY_SENTINEL:
                inst_dict = getattr(self._skill_manager, "__dict__", None)
                if isinstance(inst_dict, Mapping) and "_registry" in inst_dict and inst_dict["_registry"] is None:
                    return "absent", None, "invalid_tool_registry:absent"
                try:
                    if getattr(self._skill_manager, "tool_registry", _UNSET) is None:
                        return "absent", None, "invalid_tool_registry:absent"
                except Exception:
                    return "corrupt", None, "invalid_tool_registry:corrupt"
                return "corrupt", None, "invalid_tool_registry:corrupt"
            if isinstance(eff, ToolRegistry):
                struct_state, reason_code = self._inspect_tool_registry_structure(eff)
                if struct_state == "incomplete":
                    return "incomplete", None, reason_code
                return struct_state, eff, reason_code

        active_router = self._resolve_intent_router()
        if active_router is not None:
            router_dict = getattr(active_router, "__dict__", None)
            if isinstance(router_dict, Mapping) and "_registry" in router_dict:
                router_reg = router_dict["_registry"]
                if router_reg is None:
                    return "absent", None, "invalid_tool_registry:absent"
                if not isinstance(router_reg, ToolRegistry):
                    return "corrupt", None, "invalid_tool_registry:corrupt"
                struct_state, reason_code = self._inspect_tool_registry_structure(router_reg)
                if struct_state == "incomplete":
                    return "incomplete", None, reason_code
                return struct_state, router_reg, reason_code

        if self._skill_manager is None:
            return "absent", None, "invalid_tool_registry:absent"

        default_reg = ToolRegistry.default_core_registry()
        return "valid", default_reg, "tool_registry_default"

    def _check_unverified_core_skill_intercept(
        self,
        raw_input: str,
        det: DeterministicIntentResult,
    ) -> Optional[CoordinationResult]:
        """Bloquea fail-closed intentos sobre herramientas core si el catálogo o identidad no son verificables."""
        registry_state, registry, reason_code = self._assess_tool_registry_integrity()
        default_reg = ToolRegistry.default_core_registry()
        corrupt_probe = IntentRouter(
            llm=None,  # type: ignore[arg-type]
            tools=default_reg.export_tools_schema(),
            registry=default_reg,
        )
        matched_core = corrupt_probe.detect_local_skill(raw_input)
        core_action = matched_core.get("action") if isinstance(matched_core, Mapping) else None
        is_core_tool_attempt = core_action in {"call_tool", "clarify"}

        if registry_state in {"absent", "corrupt", "incomplete"}:
            if is_core_tool_attempt:
                return CoordinationResult(
                    intent_kind=CoordinationRouteKind.DIRECT_ACTION,
                    status=CoordinationStatus.FAILED,
                    raw_input=raw_input,
                    normalized_text=det.normalized_text,
                    response_text=(
                        "Despacho bloqueado (fail-closed): ToolRegistry "
                        f"{'ausente' if registry_state == 'absent' else ('incompleto' if registry_state == 'incomplete' else 'inválido')}."
                    ),
                    reason=reason_code,
                    deterministic_intent=det,
                )
            return None

        if not isinstance(registry, ToolRegistry):
            return None

        if registry_state == "empty":
            if is_core_tool_attempt and isinstance(matched_core, Mapping):
                probe_tool = str(matched_core.get("tool_name") or "").strip() or "unknown"
                return CoordinationResult(
                    intent_kind=CoordinationRouteKind.DIRECT_ACTION,
                    status=CoordinationStatus.REJECTED,
                    raw_input=raw_input,
                    normalized_text=det.normalized_text,
                    response_text=(
                        f"Herramienta '{probe_tool}' bloqueada (fail-closed): "
                        "el ToolRegistry activo está vacío (sin herramientas habilitadas)."
                    ),
                    rejected=True,
                    reason=f"unregistered_or_empty_tool_registry:{probe_tool}",
                    deterministic_intent=det,
                )
            return None

        # Catálogo válido (completo o parcial): bloquear si el intento apunta a una herramienta core
        # ausente o no pública en el catálogo efectivo (evita delegación silenciosa al LLM).
        if is_core_tool_attempt and isinstance(matched_core, Mapping):
            probe_tool = str(matched_core.get("tool_name") or "").strip()
            probe_defn = registry.get(probe_tool) if probe_tool else None
            if probe_defn is None or not probe_defn.expose_in_llm_catalog:
                return CoordinationResult(
                    intent_kind=CoordinationRouteKind.DIRECT_ACTION,
                    status=CoordinationStatus.REJECTED,
                    raw_input=raw_input,
                    normalized_text=det.normalized_text,
                    response_text=(
                        f"Herramienta '{probe_tool or 'desconocida'}' rechazada: "
                        "no está verificada ni expuesta en el catálogo activo de ToolRegistry."
                    ),
                    rejected=True,
                    reason=f"unregistered_or_non_public_tool:{probe_tool or 'unknown'}",
                    deterministic_intent=det,
                )

        if self._skill_manager is None:
            return None

        skills_map = getattr(self._skill_manager, "skills", None)
        if not isinstance(skills_map, Mapping):
            return None

        unverified_ids: list[str] = []
        for raw_key, inst in skills_map.items():
            if not isinstance(raw_key, str):
                continue
            defn = registry.get(raw_key.strip())
            if defn is None or not defn.expose_in_llm_catalog:
                continue
            try:
                ok_id = bool(registry.verify_instance_identity(defn.tool_id, inst))
            except Exception:
                ok_id = False
            if not ok_id:
                unverified_ids.append(defn.tool_id)

        if not unverified_ids:
            return None

        probe_router = IntentRouter(
            llm=None,  # type: ignore[arg-type]
            tools=[{"name": tid, "description": ""} for tid in unverified_ids],
            registry=registry,
        )
        matched = probe_router.detect_local_skill(raw_input)
        if not isinstance(matched, Mapping) or matched.get("action") not in {"call_tool", "clarify"}:
            return None
        matched_tool = str(matched.get("tool_name") or "").strip()
        if matched_tool not in unverified_ids:
            return None
        return CoordinationResult(
            intent_kind=CoordinationRouteKind.DIRECT_ACTION,
            status=CoordinationStatus.REJECTED,
            raw_input=raw_input,
            normalized_text=det.normalized_text,
            response_text=(
                f"Ejecución bloqueada (fail-closed): la identidad de '{matched_tool}' "
                "no coincide con el contrato de ToolRegistry."
            ),
            rejected=True,
            reason=f"unverified_skill_identity:{matched_tool}",
            deterministic_intent=det,
        )

    def clarify_pending_goal(self, clarification_text: Any) -> CoordinationResult:
        """Procesa una aclaración de objetivo N6 revalidando políticas, readiness y ToolRegistry.

        Una aclaración jamás equivale a aprobación ni inicia la ejecución del plan generado.
        """
        if not isinstance(clarification_text, str) or "\x00" in clarification_text:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.INVALID_INPUT,
                status=CoordinationStatus.FAILED,
                raw_input="",
                response_text="La aclaración proporcionada es inválida.",
                reason="invalid_clarification_input",
            )

        raw_extra = clarification_text
        norm_extra = IntentRouter.normalize_text(raw_extra)
        if not raw_extra.strip() or not norm_extra or not any(ch.isalnum() for ch in norm_extra):
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.AMBIGUOUS,
                status=CoordinationStatus.NEEDS_CLARIFICATION,
                raw_input=raw_extra,
                normalized_text="",
                response_text="La aclaración está vacía. Indique el objetivo, aplicación o archivo concreto.",
                needs_clarification=True,
                clarification_questions=(
                    "¿A qué aplicación, juego o archivo específico desea referirse?",
                ),
                reason="empty_clarification",
            )

        # Revalidación obligatoria de políticas sobre el texto de aclaración.
        rejected, policy_reason = IntentRouter.detect_policy_rejection(raw_extra)
        if rejected:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.POLICY_REJECTION,
                status=CoordinationStatus.REJECTED,
                raw_input=raw_extra,
                normalized_text=norm_extra,
                response_text=policy_reason,
                rejected=True,
                reason="policy_violation_in_clarification",
            )

        goal_engine = self._resolve_goal_engine()
        if goal_engine is None:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                status=CoordinationStatus.FAILED,
                raw_input=raw_extra,
                normalized_text=norm_extra,
                response_text="El motor de planificación (N6) no está disponible para aplicar la aclaración.",
                reason="goal_engine_unavailable",
            )

        registry = self._resolve_tool_registry()
        if not isinstance(registry, ToolRegistry):
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                status=CoordinationStatus.FAILED,
                raw_input=raw_extra,
                normalized_text=norm_extra,
                response_text="Validación bloqueada (fail-closed): ToolRegistry inválido.",
                reason="invalid_tool_registry",
            )

        ok_ready, readiness, ready_err = self._resolve_readiness()
        if not ok_ready:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                status=CoordinationStatus.FAILED,
                raw_input=raw_extra,
                normalized_text=norm_extra,
                response_text=f"No se pudo verificar disponibilidad del runtime: {ready_err}",
                reason=f"readiness_unavailable:{ready_err}",
            )

        mutable_allowed = True if readiness is None else bool(readiness.allow_mutable_operations)
        should_persist = bool(mutable_allowed and not self._is_private_mode())
        with self._lock:
            pending_prompt = self._pending_clarification_prompt
            pending_question = self._pending_clarification_question

        has_engine_pending = getattr(goal_engine, "_pending_clarification_goal", None) is not None
        if has_engine_pending or pending_prompt:
            extra_deictics = IntentRouter._extract_deictic_references(raw_extra)
            extra_anchor = IntentRouter._has_concrete_entity_anchor(raw_extra, norm_extra)
            if extra_deictics and not extra_anchor:
                q_follow = (
                    f"La aclaración mantiene una referencia ambigua ({', '.join(extra_deictics)}). "
                    "¿A qué aplicación, juego, archivo u objetivo concreto se refiere?"
                )
                return CoordinationResult(
                    intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                    status=CoordinationStatus.NEEDS_CLARIFICATION,
                    raw_input=raw_extra,
                    normalized_text=norm_extra,
                    response_text=q_follow,
                    needs_clarification=True,
                    clarification_questions=(q_follow,),
                    reason="clarification_unresolved_deictic_reference",
                )

        try:
            if has_engine_pending:
                submission = self._call_goal_method_with_persist(
                    goal_engine.clarify_pending_goal,
                    raw_extra,
                    persist=should_persist,
                )
            elif pending_prompt:
                resolved_text: Optional[str] = None
                resolved_ctx: Any = None
                understanding = getattr(goal_engine, "understanding", None)
                resolve_fn = getattr(understanding, "evaluate_and_resolve_clarification", None)
                if callable(resolve_fn) and getattr(
                    type(understanding), "__module__", ""
                ).startswith("src.brain."):
                    resolution = resolve_fn(
                        pending_prompt,
                        raw_extra,
                        clarification_question=pending_question,
                    )
                    if (
                        isinstance(resolution, tuple)
                        and len(resolution) == 4
                        and isinstance(resolution[0], bool)
                    ):
                        is_resolved, qs, cand_text, cand_ctx = resolution
                        if not is_resolved:
                            safe_qs = tuple(
                                _sanitize_untrusted_text(q, max_len=240)
                                for q in (qs or ())
                                if isinstance(q, str) and q.strip()
                            ) or ("¿Podría precisar el objetivo, aplicación o archivo concreto antes de planificar?",)
                            return CoordinationResult(
                                intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                                status=CoordinationStatus.NEEDS_CLARIFICATION,
                                raw_input=raw_extra,
                                normalized_text=norm_extra,
                                response_text=" ".join(safe_qs),
                                needs_clarification=True,
                                clarification_questions=safe_qs,
                                reason="clarification_insufficient_or_contradictory",
                            )
                        resolved_text = cand_text
                        resolved_ctx = cand_ctx

                target_goal_text = (
                    resolved_text
                    if resolved_text is not None
                    else f"{pending_prompt}. Aclaración del usuario: {raw_extra}"
                )
                rejected_comb, reason_comb = IntentRouter.detect_policy_rejection(target_goal_text)
                if rejected_comb:
                    return CoordinationResult(
                        intent_kind=CoordinationRouteKind.POLICY_REJECTION,
                        status=CoordinationStatus.REJECTED,
                        raw_input=raw_extra,
                        normalized_text=norm_extra,
                        response_text=reason_comb,
                        rejected=True,
                        reason="policy_violation_in_clarification",
                    )
                submission = self._call_goal_submit_with_context_and_persist(
                    goal_engine.submit_goal,
                    target_goal_text,
                    context=resolved_ctx,
                    persist=should_persist,
                )
            else:
                submission = self._call_goal_method_with_persist(
                    goal_engine.clarify_pending_goal,
                    raw_extra,
                    persist=should_persist,
                )
        except Exception as exc:
            return self._handle_goal_exception(raw_extra, norm_extra, exc, det=None)

        result = self._finalize_goal_submission(
            raw_input=raw_extra,
            normalized_text=norm_extra,
            submission=submission,
            registry=registry,
            readiness=readiness,
            det=None,
            goal_engine=goal_engine,
        )
        if result.status == CoordinationStatus.PLAN_READY:
            with self._lock:
                self._pending_clarification_prompt = None
                self._pending_clarification_question = None
        return result

    @staticmethod
    def _call_goal_method_with_persist(fn: Callable[..., Any], text: str, *, persist: bool) -> Any:
        """Invoca `submit_goal` o `clarify_pending_goal` pasando `persist` si la firma lo soporta."""
        try:
            sig = inspect.signature(fn)
            has_persist = "persist" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            has_persist = False
        if has_persist:
            return fn(text, persist=persist)
        return fn(text)

    @staticmethod
    def _call_goal_submit_with_context_and_persist(
        fn: Callable[..., Any],
        text: str,
        *,
        context: Optional[Any],
        persist: bool,
    ) -> Any:
        """Invoca `submit_goal` propagando `context` explícito y `persist` según la firma del motor."""
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            supports_persist = "persist" in params or has_varkw
            supports_context = "context" in params
        except (TypeError, ValueError):
            supports_persist = False
            supports_context = False
        kwargs: dict[str, Any] = {}
        if supports_persist:
            kwargs["persist"] = persist
        if supports_context and context is not None:
            kwargs["context"] = context
        return fn(text, **kwargs)

    # ------------------------------------------------------------------
    # Resolución de Dependencias y Fronteras de Seguridad
    # ------------------------------------------------------------------

    def _resolve_tool_registry(self) -> Any:
        """Obtiene el `ToolRegistry` efectivo aplicando semántica fail-closed ante ausencia o corrupción."""
        registry_state, registry, _reason = self._assess_tool_registry_integrity()
        if registry_state in {"absent", "corrupt", "incomplete"} or not isinstance(registry, ToolRegistry):
            return _INVALID_TOOL_REGISTRY_SENTINEL
        return registry

    def _resolve_readiness(self) -> tuple[bool, Optional[RuntimeReadiness], Optional[str]]:
        """Resuelve la instancia compartida de `RuntimeReadiness` sin crear copias paralelas."""
        candidate: Any = None
        if self._provided_readiness is not _UNSET:
            candidate = self._provided_readiness
        elif self._runtime is not None:
            try:
                candidate = self._runtime.readiness
            except RuntimeLifecycleError as exc:
                return False, None, _sanitize_untrusted_text(str(exc))
            except Exception as exc:
                return False, None, _sanitize_untrusted_text(f"{type(exc).__name__}: {exc}")
        elif self._readiness_provider is not None:
            try:
                candidate = self._readiness_provider()
            except Exception as exc:
                return False, None, _sanitize_untrusted_text(f"{type(exc).__name__}: {exc}")
        elif self._goal_engine is not None and getattr(self._goal_engine, "brain_manager", None) is not None:
            candidate = getattr(self._goal_engine.brain_manager, "runtime_readiness", None)

        if candidate is None:
            return True, None, None

        # Validación estructural mínima para rechazar objetos corruptos o falsy.
        required_attrs = ("allow_mutable_operations", "n5_status", "n8_status", "allow_history")
        if not all(hasattr(candidate, attr) for attr in required_attrs):
            return False, None, "invalid_runtime_readiness_contract"
        return True, candidate, None

    def _evaluate_approval_channel(self) -> _ApprovalChannelEvaluation:
        """Comprueba si existe un `ApprovalChannel` interactivo válido (sin solicitar decisión)."""
        if self.input_mode == "VOICE":
            return _ApprovalChannelEvaluation(
                available=False,
                explicitly_blocked=True,
                reason=(
                    "Operación sensible bloqueada (fail-closed): el canal de voz no puede otorgar "
                    "confirmaciones de seguridad; utilice consola interactiva."
                ),
            )

        if self._provided_approval_channel is not _UNSET:
            if self._provided_approval_channel is None:
                return _ApprovalChannelEvaluation(
                    available=False,
                    explicitly_blocked=True,
                    reason="No hay ApprovalChannel disponible para recoger confirmación humana.",
                )
            resolved = resolve_approval_channel(self._provided_approval_channel)
            if isinstance(resolved, (UnavailableApprovalChannel, VoiceApprovalChannel)):
                return _ApprovalChannelEvaluation(
                    available=False,
                    explicitly_blocked=True,
                    reason="El ApprovalChannel configurado no permite recoger confirmación interactiva segura.",
                )
            return _ApprovalChannelEvaluation(available=True, explicitly_blocked=False)

        if self._runtime is not None:
            try:
                ch = self._runtime.require_approval_channel()
            except RuntimeLifecycleError as exc:
                return _ApprovalChannelEvaluation(
                    available=False,
                    explicitly_blocked=True,
                    reason=_sanitize_untrusted_text(str(exc)),
                )
            except Exception as exc:
                return _ApprovalChannelEvaluation(
                    available=False,
                    explicitly_blocked=True,
                    reason=_sanitize_untrusted_text(f"{type(exc).__name__}: {exc}"),
                )
            resolved_rt = resolve_approval_channel(ch)
            if isinstance(resolved_rt, (UnavailableApprovalChannel, VoiceApprovalChannel)):
                return _ApprovalChannelEvaluation(
                    available=False,
                    explicitly_blocked=True,
                    reason="El ApprovalChannel activo de la sesión es fail-closed o no está disponible.",
                )
            return _ApprovalChannelEvaluation(available=True, explicitly_blocked=False)

        return _ApprovalChannelEvaluation(
            available=False,
            explicitly_blocked=False,
            reason="ApprovalChannel no adjuntado aún al coordinador.",
        )

    def _is_private_mode(self) -> bool:
        if self._is_private_mode_fn is not None:
            try:
                if self._is_private_mode_fn() is True:
                    return True
            except Exception:
                return True
        if self._memory_engine is not None and getattr(self._memory_engine, "is_private_mode", False) is True:
            return True
        if self._goal_engine is not None and getattr(self._goal_engine, "is_private_mode", False) is True:
            return True
        ok_ready, readiness, _ = self._resolve_readiness()
        if ok_ready and readiness is not None and getattr(readiness, "private_mode", False) is True:
            return True
        return False

    def _is_history_read_allowed(self, readiness: Optional[RuntimeReadiness]) -> bool:
        if self._allow_history_in_private_fn is not None:
            try:
                if self._allow_history_in_private_fn() is False:
                    return False
            except Exception:
                return False
        if readiness is not None and getattr(readiness, "allow_history", True) is False:
            return False
        if self._memory_engine is not None and getattr(self._memory_engine, "allow_history_reads", True) is False:
            return False
        if self._goal_engine is not None and getattr(self._goal_engine, "allow_history_in_private", True) is False:
            return False
        return True

    # ------------------------------------------------------------------
    # Paso 4 — Coordinación de Consultas de Estado Actual (N7)
    # ------------------------------------------------------------------

    def _coordinate_n7_query(
        self,
        raw_input: str,
        det: DeterministicIntentResult,
    ) -> CoordinationResult:
        ctx_engine = self._resolve_context_engine()
        if ctx_engine is None:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.CONTEXT_QUERY_N7,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text="El motor de observación contextual (N7) no está disponible en esta sesión.",
                reason="context_engine_unavailable",
                deterministic_intent=det,
            )

        if getattr(ctx_engine, "enabled", True) is False:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.CONTEXT_QUERY_N7,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text="El motor de observación contextual (N7) se encuentra deshabilitado.",
                reason="context_engine_disabled",
                deterministic_intent=det,
            )

        topics = det.n7_topics or ()
        if not topics:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.CONTEXT_QUERY_N7,
                status=CoordinationStatus.UNSUPPORTED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text="La consulta contextual solicitada no especifica una categoría soportada por N7.",
                reason="empty_n7_topics",
                deterministic_intent=det,
            )

        categories: list[str] = []
        include_windows = False
        refresh_resources = False
        for topic in topics:
            mapped = _SUPPORTED_N7_TOPIC_TO_CATEGORY.get(str(topic).strip().lower())
            if mapped is None:
                return CoordinationResult(
                    intent_kind=CoordinationRouteKind.CONTEXT_QUERY_N7,
                    status=CoordinationStatus.UNSUPPORTED,
                    raw_input=raw_input,
                    normalized_text=det.normalized_text,
                    response_text=(
                        f"La categoría contextual '{_sanitize_untrusted_text(topic, max_len=48)}' "
                        "no está soportada por las capacidades reales de N7."
                    ),
                    reason=f"unsupported_n7_topic:{_sanitize_untrusted_text(topic, max_len=48)}",
                    deterministic_intent=det,
                )
            if mapped not in categories:
                categories.append(mapped)
            if topic in {"applications", "windows"}:
                include_windows = True
            if mapped == "resources":
                refresh_resources = True

        try:
            snapshot = ctx_engine.get_context(
                categories=categories,
                include_windows=include_windows,
                force_refresh=True,
                refresh_resources=refresh_resources,
            )
        except Exception as exc:
            exc_name = type(exc).__name__
            safe_detail = _sanitize_untrusted_text(str(exc))
            if exc_name == "ContextAccessDeniedError" or isinstance(exc, PermissionError):
                return CoordinationResult(
                    intent_kind=CoordinationRouteKind.CONTEXT_QUERY_N7,
                    status=CoordinationStatus.REJECTED,
                    raw_input=raw_input,
                    normalized_text=det.normalized_text,
                    response_text=f"Consulta contextual bloqueada por política de acceso N7: {safe_detail}",
                    rejected=True,
                    reason=f"n7_access_denied:{safe_detail}",
                    deterministic_intent=det,
                )
            if exc_name == "ContextPolicyError":
                return CoordinationResult(
                    intent_kind=CoordinationRouteKind.CONTEXT_QUERY_N7,
                    status=CoordinationStatus.UNSUPPORTED,
                    raw_input=raw_input,
                    normalized_text=det.normalized_text,
                    response_text=f"Categoría contextual no habilitada en N7: {safe_detail}",
                    reason=f"n7_category_policy_unsupported:{safe_detail}",
                    deterministic_intent=det,
                )
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.CONTEXT_QUERY_N7,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text="Ocurrió un error al consultar el estado actual del sistema en N7.",
                reason=f"n7_query_error:{exc_name}:{safe_detail}",
                deterministic_intent=det,
            )

        if snapshot is None or getattr(snapshot, "read_only_verified", None) is not True:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.CONTEXT_QUERY_N7,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text="El motor N7 devolvió un snapshot inválido o sin verificación de solo lectura.",
                reason="malformed_n7_snapshot",
                deterministic_intent=det,
            )

        partial_errors = tuple(getattr(snapshot, "partial_errors", ()) or ())
        if self._all_requested_n7_categories_failed(snapshot, categories, partial_errors):
            err_preview = "; ".join(
                _sanitize_untrusted_text(
                    f"{getattr(e, 'category', 'n7')}: {getattr(e, 'message', 'error')}",
                    max_len=120,
                )
                for e in partial_errors[:3]
            )
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.CONTEXT_QUERY_N7,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text=f"No se pudo obtener la observación solicitada desde N7 ({err_preview or 'proveedor no disponible'}).",
                reason="n7_provider_failure",
                deterministic_intent=det,
            )

        envelope_dict = self._build_safe_n7_envelope_dict(snapshot, categories, ctx_engine=ctx_engine)
        summary_text = self._render_n7_observation_summary(snapshot, categories)
        warnings_list: list[str] = []
        for issue in partial_errors[:3]:
            warnings_list.append(
                "n7_partial_error:"
                + _sanitize_untrusted_text(
                    f"{getattr(issue, 'category', 'n7')}:{getattr(issue, 'error_type', 'error')}",
                    max_len=80,
                )
            )

        return CoordinationResult(
            intent_kind=CoordinationRouteKind.CONTEXT_QUERY_N7,
            status=CoordinationStatus.COMPLETED,
            raw_input=raw_input,
            normalized_text=det.normalized_text,
            response_text=summary_text,
            query_completed=True,
            context_data=envelope_dict,
            warnings=tuple(warnings_list),
            deterministic_intent=det,
        )

    @staticmethod
    def _all_requested_n7_categories_failed(
        snapshot: Any,
        categories: list[str],
        partial_errors: tuple[Any, ...],
    ) -> bool:
        if not categories:
            return True
        has_any_valid_section = False
        for cat in categories:
            section = getattr(snapshot, cat, None)
            if section is None:
                continue
            status_obj = getattr(section, "status", None)
            status_val = str(getattr(status_obj, "value", status_obj or "available")).lower()
            if status_val not in {"error", "unavailable"}:
                has_any_valid_section = True
        if has_any_valid_section:
            return False
        return bool(partial_errors) or all(getattr(snapshot, cat, None) is None for cat in categories)

    def _build_safe_n7_envelope_dict(
        self,
        snapshot: Any,
        categories: list[str],
        *,
        ctx_engine: Optional[Any] = None,
    ) -> dict[str, Any]:
        eff_ctx = ctx_engine if ctx_engine is not None else self._context_engine
        build_fn = getattr(eff_ctx, "build_untrusted_envelope", None)
        raw_dict: dict[str, Any] = {}
        if callable(build_fn):
            try:
                env_obj = build_fn(snapshot)
                to_dict_fn = getattr(env_obj, "to_dict", None)
                if callable(to_dict_fn):
                    candidate = to_dict_fn()
                    if isinstance(candidate, Mapping):
                        raw_dict = copy.deepcopy(dict(candidate))
            except Exception:
                raw_dict = {}

        if not raw_dict:
            snap_to_dict = getattr(snapshot, "to_dict", None)
            snap_payload = snap_to_dict() if callable(snap_to_dict) else {}
            raw_dict = {
                "categories_included": list(categories),
                "minimized_data": (
                    {k: snap_payload.get(k) for k in categories if isinstance(snap_payload, Mapping)}
                ),
            }

        # Frontera inmutable de datos pasivos no confiables: nunca promocionables a órdenes.
        raw_dict["trust_level"] = "untrusted_system_context"
        raw_dict["origin_engine"] = "n7_context_awareness"
        raw_dict["allow_tool_execution_from_content"] = False
        raw_dict["allow_system_prompt_promotion"] = False
        raw_dict["allow_direct_mutation"] = False
        raw_dict["snapshot_id"] = _sanitize_untrusted_text(getattr(snapshot, "snapshot_id", "ctx"), max_len=64)
        return raw_dict

    @staticmethod
    def _render_n7_observation_summary(snapshot: Any, categories: list[str]) -> str:
        """Resume únicamente datos observados por N7 sanitizando etiquetas externas."""
        parts: list[str] = []

        if "applications" in categories:
            app_info = getattr(snapshot, "applications", None)
            if app_info is not None:
                running = tuple(getattr(app_info, "running_applications", ()) or ())
                visible = tuple(getattr(app_info, "visible_windows", ()) or ())
                fg = getattr(app_info, "foreground_window", None)
                if not running and not visible and fg is None:
                    parts.append(
                        "Observación N7 (aplicaciones): no se detectaron aplicaciones ni ventanas visibles abiertas."
                    )
                else:
                    names = [
                        _sanitize_untrusted_text(getattr(item, "name", ""), max_len=48)
                        for item in running[:10]
                        if getattr(item, "name", "")
                    ]
                    fg_note = ""
                    if fg is not None and getattr(fg, "title", ""):
                        fg_title = _sanitize_untrusted_text(getattr(fg, "title", ""), max_len=64)
                        fg_note = f" Ventana en primer plano: «{fg_title}»."
                    if names:
                        parts.append(
                            f"Observación N7 (solo lectura): aplicaciones en ejecución detectadas ({len(running)}): "
                            + ", ".join(f"«{n}»" for n in names)
                            + f".{fg_note}"
                        )
                    else:
                        parts.append(
                            f"Observación N7 (solo lectura): {len(visible)} ventana(s) visible(s) detectada(s).{fg_note}"
                        )

        if "processes" in categories:
            proc_info = getattr(snapshot, "processes", None)
            if proc_info is not None:
                procs = tuple(getattr(proc_info, "processes", ()) or ())
                if not procs:
                    parts.append("Observación N7 (procesos): la consulta finalizó sin procesos activos en la muestra.")
                else:
                    items_txt: list[str] = []
                    for proc in procs[:8]:
                        pname = _sanitize_untrusted_text(getattr(proc, "name", "proceso"), max_len=40)
                        pid = getattr(proc, "pid", "N/D")
                        items_txt.append(f"«{pname}» (PID {pid})")
                    parts.append(
                        f"Observación N7 (solo lectura): procesos activos muestreados ({len(procs)}): "
                        + ", ".join(items_txt)
                        + "."
                    )

        if "storage" in categories:
            vols = getattr(snapshot, "storage", None)
            if vols is not None:
                vol_tuple = tuple(vols)
                if not vol_tuple:
                    parts.append("Observación N7 (almacenamiento): no se observaron unidades montadas.")
                else:
                    vol_txt = [
                        f"{_sanitize_untrusted_text(getattr(v, 'mountpoint', '?'), max_len=24)} "
                        f"({getattr(v, 'free_gb', 'N/D')} GB libres de {getattr(v, 'total_gb', 'N/D')} GB)"
                        for v in vol_tuple[:6]
                    ]
                    parts.append("Observación N7 (almacenamiento): " + "; ".join(vol_txt) + ".")

        if "hardware" in categories or "resources" in categories:
            hw = getattr(snapshot, "hardware", None)
            res = getattr(snapshot, "resources", None)
            hw_bits: list[str] = []
            if hw is not None:
                gpus = tuple(getattr(hw, "gpus", ()) or ())
                if gpus:
                    g0 = gpus[0]
                    gname = _sanitize_untrusted_text(getattr(g0, "name", "GPU"), max_len=64)
                    hw_bits.append(f"GPU detectada: «{gname}» (VRAM total: {getattr(g0, 'vram_total_mb', 'N/D')} MB)")
                elif getattr(hw, "cpu_model", None):
                    hw_bits.append(f"CPU: «{_sanitize_untrusted_text(hw.cpu_model, max_len=64)}»")
            if res is not None:
                cpu_m = getattr(res, "cpu_percent", None)
                ram_m = getattr(res, "ram_available_gb", None)
                if cpu_m is not None and getattr(cpu_m, "value", None) is not None:
                    hw_bits.append(f"CPU actual: {cpu_m.value}%")
                if ram_m is not None and getattr(ram_m, "value", None) is not None:
                    hw_bits.append(f"RAM libre: {ram_m.value} GB")
            if hw_bits:
                parts.append("Observación N7 (hardware/recursos): " + " | ".join(hw_bits) + ".")
            elif "hardware" in categories or "resources" in categories:
                parts.append("Observación N7 (hardware/recursos): sin métricas adicionales disponibles.")

        if "system" in categories:
            sys_info = getattr(snapshot, "system", None)
            if sys_info is not None:
                os_label = _sanitize_untrusted_text(
                    f"{getattr(sys_info, 'os_name', '')} {getattr(sys_info, 'os_release', '')}",
                    max_len=48,
                )
                parts.append(f"Observación N7 (sistema): {os_label}.")

        return " ".join(parts) or "Observación N7 completada en modo solo lectura sin elementos adicionales."

    # ------------------------------------------------------------------
    # Paso 5 — Coordinación de Consultas Históricas Consultivas (N8)
    # ------------------------------------------------------------------

    def _coordinate_n8_query(
        self,
        raw_input: str,
        det: DeterministicIntentResult,
    ) -> CoordinationResult:
        ok_ready, readiness, ready_err = self._resolve_readiness()
        if not ok_ready:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.MEMORY_QUERY_N8,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text=f"No se pudo verificar disponibilidad del runtime para N8: {ready_err}",
                reason=f"readiness_unavailable:{ready_err}",
                deterministic_intent=det,
            )

        if not self._is_history_read_allowed(readiness):
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.MEMORY_QUERY_N8,
                status=CoordinationStatus.REJECTED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text=(
                    "La lectura de memoria histórica (N8) está bloqueada por la política de privacidad "
                    "activa (`--sin-historial`)."
                ),
                rejected=True,
                reason="n8_history_blocked_by_privacy_policy",
                deterministic_intent=det,
            )

        if readiness is not None and readiness.n8_status in {
            SubsystemReadiness.BLOCKED,
            SubsystemReadiness.DEGRADED,
        }:
            block_msg = readiness.n8_block_reason() or "Memoria histórica N8 no disponible."
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.MEMORY_QUERY_N8,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text=block_msg,
                reason=f"n8_readiness_not_ready:{readiness.n8_status.value}",
                deterministic_intent=det,
            )

        mem_engine = self._resolve_memory_engine()
        if mem_engine is None:
            if readiness is not None and readiness.n8_status == SubsystemReadiness.READY_CLEAN:
                empty_payload = {
                    "trust_level": "untrusted_long_term_memory",
                    "advisory_only": True,
                    "grants_permission": False,
                    "assumes_current_validity": False,
                    "allow_tool_execution_from_content": False,
                    "returned_count": 0,
                    "items": [],
                }
                return CoordinationResult(
                    intent_kind=CoordinationRouteKind.MEMORY_QUERY_N8,
                    status=CoordinationStatus.COMPLETED,
                    raw_input=raw_input,
                    normalized_text=det.normalized_text,
                    response_text=(
                        "Consulta histórica N8 (consultiva): aún no existen experiencias ni "
                        "preferencias registradas en la memoria a largo plazo."
                    ),
                    query_completed=True,
                    memory_data=empty_payload,
                    warnings=("n8_absent_clean",),
                    deterministic_intent=det,
                )
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.MEMORY_QUERY_N8,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text="El motor de memoria histórica (N8) no está disponible en esta sesión.",
                reason="memory_engine_unavailable",
                deterministic_intent=det,
            )

        target_channel = "VOICE" if self.input_mode == "VOICE" else "NORMAL"
        try:
            retrieval = mem_engine.retrieve(
                raw_input,
                target=target_channel,
                include_pending=False,
            )
        except Exception as exc:
            safe_err = _sanitize_untrusted_text(f"{type(exc).__name__}: {exc}")
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.MEMORY_QUERY_N8,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text="No fue posible completar la consulta histórica en N8.",
                reason=f"n8_query_error:{safe_err}",
                deterministic_intent=det,
            )

        if retrieval is None or not hasattr(retrieval, "items") or not isinstance(
            getattr(retrieval, "items", None), Iterable
        ):
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.MEMORY_QUERY_N8,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text="El motor N8 devolvió un resultado malformado.",
                reason="malformed_n8_retrieval_result",
                deterministic_intent=det,
            )

        if getattr(retrieval, "blocked_by_history_policy", False) is True:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.MEMORY_QUERY_N8,
                status=CoordinationStatus.REJECTED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text=(
                    "La lectura de memoria histórica (N8) fue bloqueada por la política de privacidad activa."
                ),
                rejected=True,
                reason="n8_history_blocked_by_privacy_policy",
                deterministic_intent=det,
            )

        raw_items = list(retrieval.items)
        clean_items: list[dict[str, Any]] = []
        previews: list[str] = []
        for item in raw_items:
            record = getattr(item, "record", None)
            if record is None:
                continue
            status_obj = getattr(record, "status", None)
            status_val = str(getattr(status_obj, "value", status_obj or "active")).lower()
            if status_val in {"revoked", "expired", "superseded"}:
                continue
            if getattr(record, "is_pending_confirmation", False) is True:
                continue
            title = _sanitize_untrusted_text(getattr(record, "title", "Recuerdo"), max_len=80)
            summary = _sanitize_untrusted_text(
                getattr(record, "summary", None)
                or getattr(item, "rendered_excerpt", None)
                or getattr(record, "content", ""),
                max_len=160,
            )
            cat_obj = getattr(record, "category", None)
            cat_val = _sanitize_untrusted_text(getattr(cat_obj, "value", cat_obj or "general"), max_len=32)
            clean_items.append(
                {
                    "memory_id": _sanitize_untrusted_text(getattr(record, "memory_id", ""), max_len=64),
                    "category": cat_val,
                    "title": title,
                    "excerpt": summary,
                }
            )
            previews.append(f"«{title}»: {summary}")

        memory_payload: dict[str, Any] = {
            "trust_level": "untrusted_long_term_memory",
            "advisory_only": True,
            "grants_permission": False,
            "assumes_current_validity": False,
            "allow_tool_execution_from_content": False,
            "returned_count": len(clean_items),
            "items": clean_items,
        }

        if not clean_items:
            msg = (
                "Consulta histórica N8 (consultiva): no se encontraron recuerdos activos relevantes "
                "para esta solicitud."
            )
        else:
            msg = (
                "Referencia histórica N8 (dato consultivo no confiable; no implica vigencia actual ni autorización): "
                + " | ".join(previews[:5])
            )

        return CoordinationResult(
            intent_kind=CoordinationRouteKind.MEMORY_QUERY_N8,
            status=CoordinationStatus.COMPLETED,
            raw_input=raw_input,
            normalized_text=det.normalized_text,
            response_text=msg,
            query_completed=True,
            memory_data=memory_payload,
            deterministic_intent=det,
        )

    # ------------------------------------------------------------------
    # Paso 6 — Coordinación de Objetivos y Planificación N6 (Sin Ejecución)
    # ------------------------------------------------------------------

    def _coordinate_n6_goal(
        self,
        raw_input: str,
        det: DeterministicIntentResult,
    ) -> CoordinationResult:
        has_explicit_url = _HTTP_URL_RE.search(raw_input) is not None

        # Gap conocido documentado de N6: investigación web pura sin URL explícita no posee
        # extracción autónoma de evidencia (`web_search` solo abre el navegador).
        if det.goal_hint == "research" and not has_explicit_url:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                status=CoordinationStatus.UNSUPPORTED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text=(
                    "Limitación actual: J.A.R.V.I.S. no dispone de investigación web autónoma con "
                    "síntesis de evidencia sin una URL HTTP/HTTPS explícita (`web_search` solo abre "
                    "el navegador y `TaskDecomposer` no extrae fuentes sin URL verificada)."
                ),
                reason="unsupported_web_research_without_explicit_url",
                deterministic_intent=det,
            )

        goal_engine = self._resolve_goal_engine()
        if goal_engine is None:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text="El motor de planificación de objetivos (N6) no está disponible.",
                reason="goal_engine_unavailable",
                deterministic_intent=det,
            )

        registry = self._resolve_tool_registry()
        if not isinstance(registry, ToolRegistry):
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text="Planificación bloqueada (fail-closed): ToolRegistry inválido.",
                reason="invalid_tool_registry",
                deterministic_intent=det,
            )

        ok_ready, readiness, ready_err = self._resolve_readiness()
        if not ok_ready:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text=f"No se pudo verificar disponibilidad del runtime: {ready_err}",
                reason=f"readiness_unavailable:{ready_err}",
                deterministic_intent=det,
            )

        mutable_allowed = True if readiness is None else bool(readiness.allow_mutable_operations)
        if not mutable_allowed and det.goal_hint in {"modification", "documentation"}:
            block_reason = (
                readiness.mutation_block_reason()
                if readiness is not None and callable(getattr(readiness, "mutation_block_reason", None))
                else "Operaciones mutables bloqueadas por RuntimeReadiness (N5 BLOCKED)."
            )
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                status=CoordinationStatus.REJECTED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text=block_reason or "Operaciones mutables bloqueadas.",
                rejected=True,
                reason=block_reason or "n5_readiness_blocked",
                deterministic_intent=det,
            )

        should_persist = bool(mutable_allowed and not self._is_private_mode())
        try:
            submission = self._call_goal_method_with_persist(
                goal_engine.submit_goal,
                raw_input,
                persist=should_persist,
            )
        except Exception as exc:
            return self._handle_goal_exception(raw_input, det.normalized_text, exc, det=det)

        return self._finalize_goal_submission(
            raw_input=raw_input,
            normalized_text=det.normalized_text,
            submission=submission,
            registry=registry,
            readiness=readiness,
            det=det,
            goal_engine=goal_engine,
        )

    def _handle_goal_exception(
        self,
        raw_input: str,
        normalized_text: str,
        exc: BaseException,
        *,
        det: Optional[DeterministicIntentResult],
    ) -> CoordinationResult:
        exc_name = type(exc).__name__
        safe_detail = _sanitize_untrusted_text(str(exc))
        if exc_name in {"GoalPolicyViolationError", "GoalAuthorizationError"}:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                status=CoordinationStatus.REJECTED,
                raw_input=raw_input,
                normalized_text=normalized_text,
                response_text=f"Objetivo rechazado por política de seguridad N6: {safe_detail}",
                rejected=True,
                reason=f"goal_policy_violation:{safe_detail}",
                deterministic_intent=det,
            )
        return CoordinationResult(
            intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
            status=CoordinationStatus.FAILED,
            raw_input=raw_input,
            normalized_text=normalized_text,
            response_text=f"No fue posible construir el plan N6: {safe_detail}",
            reason=f"goal_engine_error:{exc_name}:{safe_detail}",
            deterministic_intent=det,
        )

    def _finalize_goal_submission(
        self,
        *,
        raw_input: str,
        normalized_text: str,
        submission: Any,
        registry: ToolRegistry,
        readiness: Optional[RuntimeReadiness],
        det: Optional[DeterministicIntentResult],
        goal_engine: Optional[Any] = None,
    ) -> CoordinationResult:
        if submission is None or not hasattr(submission, "needs_clarification"):
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=normalized_text,
                response_text="El motor N6 devolvió una respuesta de planificación malformada.",
                reason="malformed_goal_submission",
                deterministic_intent=det,
            )

        goal_obj = getattr(submission, "goal", None)
        goal_id = getattr(goal_obj, "goal_id", None)

        if bool(submission.needs_clarification):
            raw_qs = getattr(submission, "clarification_questions", ()) or ()
            questions = tuple(
                _sanitize_untrusted_text(q, max_len=240)
                for q in raw_qs
                if isinstance(q, str) and q.strip()
            ) or ("¿Podría precisar el objetivo, aplicación o archivo concreto antes de planificar?",)
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                status=CoordinationStatus.NEEDS_CLARIFICATION,
                raw_input=raw_input,
                normalized_text=normalized_text,
                response_text=" ".join(questions),
                needs_clarification=True,
                clarification_questions=questions,
                goal_id=goal_id,
                reason="goal_needs_clarification",
                deterministic_intent=det,
            )

        plan = getattr(submission, "plan", None)
        tasks = getattr(plan, "tasks", None) if plan is not None else None
        if plan is None or not isinstance(tasks, (list, tuple)) or len(tasks) == 0:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=normalized_text,
                response_text="El motor N6 no produjo un plan de subtareas válido.",
                reason="malformed_goal_plan",
                deterministic_intent=det,
            )

        # Auditoría defensiva de las subtareas propuestas contra ToolRegistry y prohibición de
        # aprobaciones o ejecuciones preforjadas.
        plan_has_mutable = False
        plan_requires_confirmation = False
        for task in tasks:
            if (
                bool(getattr(task, "approval_granted", False))
                or getattr(task, "approval_token", None) is not None
                or getattr(task, "approval_hash", None) is not None
            ):
                return CoordinationResult(
                    intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                    status=CoordinationStatus.REJECTED,
                    raw_input=raw_input,
                    normalized_text=normalized_text,
                    response_text="Plan rechazado (fail-closed): contiene metadatos de aprobación preforjados.",
                    rejected=True,
                    reason="preforged_plan_authorization_detected",
                    deterministic_intent=det,
                )

            task_status_obj = getattr(task, "status", None)
            task_status_val = str(getattr(task_status_obj, "value", task_status_obj or "")).lower()
            if task_status_val in {"running", "completed"}:
                return CoordinationResult(
                    intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                    status=CoordinationStatus.REJECTED,
                    raw_input=raw_input,
                    normalized_text=normalized_text,
                    response_text="Plan rechazado (fail-closed): se detectó una subtarea ejecutada durante la planificación.",
                    rejected=True,
                    reason="unexpected_executed_task_during_planning",
                    deterministic_intent=det,
                )

            skill_name = getattr(task, "skill_name", None)
            skill_params = getattr(task, "skill_params", {}) or {}
            task_meta = getattr(task, "metadata", None)
            meta_map = task_meta if isinstance(task_meta, Mapping) else {}
            risk_obj = getattr(task, "risk_category", None)
            risk_val = str(getattr(risk_obj, "value", risk_obj or "")).lower()
            task_is_sensitive = (
                bool(getattr(task, "requires_approval", False))
                or risk_val == "sensitive_operation"
                or bool(meta_map.get("use_chain_orchestrator"))
                or bool(meta_map.get("modifies_files"))
            )
            if task_is_sensitive:
                plan_has_mutable = True
                plan_requires_confirmation = True

            if skill_name is not None:
                if not isinstance(skill_name, str) or registry.get(skill_name) is None:
                    return CoordinationResult(
                        intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                        status=CoordinationStatus.REJECTED,
                        raw_input=raw_input,
                        normalized_text=normalized_text,
                        response_text=(
                            f"Plan rechazado: la subtarea referencia una herramienta no registrada "
                            f"('{_sanitize_untrusted_text(skill_name, max_len=48)}')."
                        ),
                        rejected=True,
                        reason=f"unregistered_tool_in_plan:{_sanitize_untrusted_text(skill_name, max_len=48)}",
                        deterministic_intent=det,
                    )
                defn = registry.get(skill_name)
                assert defn is not None
                if is_mutable_skill_call(defn.tool_id, skill_params, None, registry=registry):
                    plan_has_mutable = True
                if defn.requires_approval_by_default:
                    plan_requires_confirmation = True

        sensitive_fn = getattr(plan, "sensitive_tasks", None)
        if callable(sensitive_fn) and sensitive_fn():
            plan_has_mutable = True
            plan_requires_confirmation = True

        mutable_allowed = True if readiness is None else bool(readiness.allow_mutable_operations)
        if plan_has_mutable and not mutable_allowed:
            block_reason = (
                readiness.mutation_block_reason()
                if readiness is not None and callable(getattr(readiness, "mutation_block_reason", None))
                else "Operaciones mutables bloqueadas por RuntimeReadiness (N5 BLOCKED)."
            )
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
                status=CoordinationStatus.REJECTED,
                raw_input=raw_input,
                normalized_text=normalized_text,
                response_text=block_reason or "Operaciones mutables bloqueadas.",
                rejected=True,
                reason=block_reason or "n5_readiness_blocked",
                deterministic_intent=det,
            )

        warnings_list: list[str] = []
        limitation_note = ""
        has_url = _HTTP_URL_RE.search(raw_input) is not None
        if not has_url and re.search(r"\b(?:investiga|investigar|investigues|web|internet)\b", normalized_text):
            warnings_list.append("web_research_without_url_omitted_by_decomposer")
            limitation_note = (
                "\nNota de alcance: no se proporcionó URL explícita, por lo que `TaskDecomposer` no "
                "incorpora extracción de evidencia web (`web_search` no fue ejecutado)."
            )

        ch_eval = self._evaluate_approval_channel()
        if plan_requires_confirmation and not ch_eval.available:
            warnings_list.append("approval_channel_unavailable_for_future_execution")

        eff_goal_engine = goal_engine if goal_engine is not None else self._goal_engine
        fmt_fn = getattr(eff_goal_engine, "format_plan_summary", None)
        if callable(fmt_fn):
            try:
                plan_summary = str(fmt_fn(plan))
            except Exception:
                plan_summary = f"Plan '{getattr(plan, 'plan_id', 'plan')}' con {len(tasks)} subtarea(s)."
        else:
            plan_summary = f"Plan '{getattr(plan, 'plan_id', 'plan')}' con {len(tasks)} subtarea(s)."

        footer = (
            "\nPropuesta de plan N6 preparada (ninguna subtarea fue ejecutada)."
            + (
                " Incluye operaciones sensibles sujetas a confirmación explícita y autorización N5."
                if plan_requires_confirmation
                else ""
            )
            + limitation_note
        )

        return CoordinationResult(
            intent_kind=CoordinationRouteKind.GOAL_PLANNING_N6,
            status=CoordinationStatus.PLAN_READY,
            raw_input=raw_input,
            normalized_text=normalized_text,
            response_text=plan_summary + footer,
            plan_ready=True,
            plan=plan,
            goal_id=goal_id or getattr(getattr(plan, "goal", None), "goal_id", None),
            plan_id=getattr(plan, "plan_id", None),
            requires_confirmation=plan_requires_confirmation,
            approval_channel_available=ch_eval.available,
            warnings=tuple(warnings_list),
            deterministic_intent=det,
        )

    # ------------------------------------------------------------------
    # Paso 7 — Coordinación de Acciones Simples (`DIRECT_SKILL`)
    # ------------------------------------------------------------------

    def _coordinate_direct_skill(
        self,
        raw_input: str,
        det: DeterministicIntentResult,
    ) -> CoordinationResult:
        registry = self._resolve_tool_registry()
        if not isinstance(registry, ToolRegistry):
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.DIRECT_ACTION,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text="Despacho bloqueado (fail-closed): ToolRegistry inválido.",
                reason="invalid_tool_registry",
                deterministic_intent=det,
            )

        raw_call = det.tool_call
        if not isinstance(raw_call, Mapping):
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.DIRECT_ACTION,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text="La propuesta de herramienta no tiene un formato válido.",
                reason="malformed_tool_proposal",
                deterministic_intent=det,
            )

        tool_name = raw_call.get("tool_name")
        raw_params = raw_call.get("parameters", {})
        if not isinstance(tool_name, str) or not tool_name.strip() or not isinstance(raw_params, Mapping):
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.DIRECT_ACTION,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text="La propuesta de herramienta carece de nombre o parámetros válidos.",
                reason="malformed_tool_proposal_fields",
                deterministic_intent=det,
            )

        clean_tool = tool_name.strip()
        defn = registry.get(clean_tool)
        if defn is None or not defn.expose_in_llm_catalog:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.DIRECT_ACTION,
                status=CoordinationStatus.REJECTED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text=(
                    f"Herramienta '{_sanitize_untrusted_text(clean_tool, max_len=48)}' rechazada: "
                    "no está registrada en el catálogo público de ToolRegistry."
                ),
                rejected=True,
                reason=f"unregistered_or_non_public_tool:{_sanitize_untrusted_text(clean_tool, max_len=48)}",
                deterministic_intent=det,
            )

        skill_instance: Any = None
        if self._skill_manager is not None:
            skills_map = getattr(self._skill_manager, "skills", None)
            if not isinstance(skills_map, Mapping) or defn.tool_id not in skills_map:
                return CoordinationResult(
                    intent_kind=CoordinationRouteKind.DIRECT_ACTION,
                    status=CoordinationStatus.UNSUPPORTED,
                    raw_input=raw_input,
                    normalized_text=det.normalized_text,
                    response_text=f"La herramienta '{defn.tool_id}' no se encuentra cargada en esta sesión.",
                    reason=f"tool_not_loaded_in_skill_manager:{defn.tool_id}",
                    deterministic_intent=det,
                )
            skill_instance = skills_map[defn.tool_id]
            if not registry.verify_instance_identity(defn.tool_id, skill_instance):
                return CoordinationResult(
                    intent_kind=CoordinationRouteKind.DIRECT_ACTION,
                    status=CoordinationStatus.REJECTED,
                    raw_input=raw_input,
                    normalized_text=det.normalized_text,
                    response_text=(
                        f"Ejecución bloqueada (fail-closed): la identidad de '{defn.tool_id}' "
                        "no coincide con el contrato de ToolRegistry."
                    ),
                    rejected=True,
                    reason=f"unverified_skill_identity:{defn.tool_id}",
                    deterministic_intent=det,
                )

        validation = registry.validate_call(
            defn.tool_id,
            raw_params,
            channel=ExecutionChannel.DIRECT_SKILL,
            strict_unknown_keys=True,
            skill_instance=skill_instance,
        )
        if not validation.is_valid or validation.requires_chain_orchestrator:
            err_msg = "; ".join(validation.errors) or "requiere canal gobernado N5"
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.DIRECT_ACTION,
                status=CoordinationStatus.REJECTED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text=f"Argumentos o canal rechazados por ToolRegistry para '{defn.tool_id}': {err_msg}",
                rejected=True,
                reason=f"tool_validation_failed:{defn.tool_id}",
                deterministic_intent=det,
            )

        is_mutable = bool(
            is_mutable_skill_call(
                defn.tool_id,
                validation.normalized_params,
                skill_instance,
                registry=registry,
            )
        )
        requires_confirmation = bool(
            defn.requires_approval_by_default
            or validation.effective_risk == ToolRiskLevel.SENSITIVE_OPERATION
            or validation.effective_mutability != MutabilityScope.NONE
            or is_mutable
        )

        ok_ready, readiness, ready_err = self._resolve_readiness()
        if not ok_ready:
            if is_mutable or requires_confirmation:
                return CoordinationResult(
                    intent_kind=CoordinationRouteKind.DIRECT_ACTION,
                    status=CoordinationStatus.REJECTED,
                    raw_input=raw_input,
                    normalized_text=det.normalized_text,
                    response_text=(
                        f"Operación sensible bloqueada (fail-closed): RuntimeReadiness no disponible ({ready_err})."
                    ),
                    rejected=True,
                    requires_confirmation=requires_confirmation,
                    reason=f"readiness_unavailable_fail_closed:{ready_err}",
                    deterministic_intent=det,
                )
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.DIRECT_ACTION,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text=f"RuntimeReadiness inválido: {ready_err}",
                reason=f"readiness_invalid:{ready_err}",
                deterministic_intent=det,
            )

        if is_mutable and readiness is not None and not readiness.allow_mutable_operations:
            block_reason = (
                readiness.mutation_block_reason()
                if callable(getattr(readiness, "mutation_block_reason", None))
                else "Operaciones mutables bloqueadas por RuntimeReadiness (N5 BLOCKED)."
            )
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.DIRECT_ACTION,
                status=CoordinationStatus.REJECTED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text=block_reason or "Operaciones mutables bloqueadas.",
                rejected=True,
                requires_confirmation=requires_confirmation,
                reason=block_reason or "n5_readiness_blocked",
                deterministic_intent=det,
            )

        ch_eval = self._evaluate_approval_channel()
        if requires_confirmation and ch_eval.explicitly_blocked:
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.DIRECT_ACTION,
                status=CoordinationStatus.REJECTED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text=ch_eval.reason or "Canal de aprobación no disponible para esta acción.",
                rejected=True,
                requires_confirmation=True,
                approval_channel_available=False,
                reason="approval_channel_unavailable",
                deterministic_intent=det,
            )

        ok_sess, sess_id, sign_key, sess_err = self._resolve_session_provenance()
        if not ok_sess:
            if is_mutable or requires_confirmation:
                return CoordinationResult(
                    intent_kind=CoordinationRouteKind.DIRECT_ACTION,
                    status=CoordinationStatus.REJECTED,
                    raw_input=raw_input,
                    normalized_text=det.normalized_text,
                    response_text=(
                        f"Operación bloqueada (fail-closed): sesión de runtime no activa ({sess_err})."
                    ),
                    rejected=True,
                    requires_confirmation=requires_confirmation,
                    reason=f"runtime_session_unavailable:{sess_err}",
                    deterministic_intent=det,
                )
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.DIRECT_ACTION,
                status=CoordinationStatus.FAILED,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text=f"Sesión de runtime no disponible: {sess_err}",
                reason=f"runtime_session_unavailable:{sess_err}",
                deterministic_intent=det,
            )

        proposal_id = f"prop_{secrets.token_hex(12)}"
        created_at = float(self._clock_fn())
        params_fp = compute_parameters_fingerprint(validation.normalized_params)
        digest = compute_proposal_digest(
            proposal_id=proposal_id,
            session_id=sess_id,
            tool_id=defn.tool_id,
            skill_class_name=defn.skill_class_name,
            execution_channel=ExecutionChannel.DIRECT_SKILL,
            effective_risk=validation.effective_risk,
            effective_mutability=validation.effective_mutability,
            is_mutable=is_mutable,
            requires_approval=requires_confirmation,
            requires_chain_orchestrator=False,
            parameters_fingerprint=params_fp,
            created_at_monotonic=created_at,
            ttl_seconds=self._proposal_ttl_seconds,
        )
        signature = hmac.new(sign_key, digest.encode("utf-8"), hashlib.sha256).hexdigest()
        with self._lock:
            if len(self._issued_proposals) >= 2048:
                oldest_key = next(iter(self._issued_proposals))
                self._issued_proposals.pop(oldest_key, None)
            self._issued_proposals[proposal_id] = sess_id

        dispatch = PreparedToolDispatch(
            tool_id=defn.tool_id,
            skill_class_name=defn.skill_class_name,
            parameters=validation.normalized_params,
            execution_channel=ExecutionChannel.DIRECT_SKILL,
            effective_risk=validation.effective_risk,
            effective_mutability=validation.effective_mutability,
            is_mutable=is_mutable,
            requires_approval=requires_confirmation,
            requires_chain_orchestrator=False,
            authorized=False,
            executed=False,
            proposal_id=proposal_id,
            session_id=sess_id,
            created_at_monotonic=created_at,
            ttl_seconds=self._proposal_ttl_seconds,
            parameters_fingerprint=params_fp,
            proposal_digest=digest,
            issuer_signature=signature,
        )

        if requires_confirmation:
            warnings_tuple = (
                ("approval_channel_not_attached",) if not ch_eval.available else ()
            )
            return CoordinationResult(
                intent_kind=CoordinationRouteKind.DIRECT_ACTION,
                status=CoordinationStatus.APPROVAL_PENDING,
                raw_input=raw_input,
                normalized_text=det.normalized_text,
                response_text=(
                    f"Propuesta validada para '{defn.tool_id}': requiere confirmación explícita "
                    "previa antes de su despacho controlado (no ejecutada)."
                ),
                requires_confirmation=True,
                approval_channel_available=ch_eval.available,
                prepared_dispatch=dispatch,
                warnings=warnings_tuple,
                deterministic_intent=det,
            )

        return CoordinationResult(
            intent_kind=CoordinationRouteKind.DIRECT_ACTION,
            status=CoordinationStatus.INTERPRETED,
            raw_input=raw_input,
            normalized_text=det.normalized_text,
            response_text=(
                f"Propuesta de solo lectura validada para '{defn.tool_id}' (lista para despacho, no ejecutada)."
            ),
            requires_confirmation=False,
            approval_channel_available=ch_eval.available,
            prepared_dispatch=dispatch,
            deterministic_intent=det,
        )
