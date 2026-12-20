"""Despachador gobernado y centralizado de propuestas de herramientas (`PreparedToolDispatch`) — N9.2 / Bloque 3.

Responsabilidades arquitectónicas:
1. Consumir exclusivamente instancias genuinas de `PreparedToolDispatch` emitidas y firmadas
   por `NaturalLanguageCoordinator` para la sesión activa de `JarvisRuntime`.
2. Revalidar en modo fail-closed antes de cualquier ejecución:
   - Estado operativo y sesión activa de `JarvisRuntime` (`READY` o `DEGRADED`).
   - Integridad criptográfica (`parameters_fingerprint`, `proposal_digest`, `issuer_signature`),
     vigencia TTL y ausencia de replay (`proposal_id` de uso único).
   - `RuntimeReadiness` vigente (`allow_mutable_operations` ante herramientas mutables).
   - `ToolRegistry` efectivo resuelto desde `SkillManager` (SSOT), registro público, identidad
     positiva de instancia, esquema de parámetros en `ExecutionChannel.DIRECT_SKILL` y recálculo
     canónico de riesgo, mutabilidad y requisito de confirmación (sin confiar jamás en campos
     manipulables de la propuesta).
3. Para herramientas de solo lectura (`requires_approval=False` e `is_mutable=False`):
   ejecutar vía `SkillManager` y propagar honestamente el resultado real o error.
4. Para herramientas con confirmación obligatoria (`requires_approval_by_default=True` o mutables):
   utilizar exclusivamente `JarvisRuntime.require_approval_channel()`, vincular la solicitud
   exacta mediante `ApprovalRequest.for_runtime_tool(...)`, rechazar canales no interactivos o
   de voz (`VoiceApprovalChannel` fail-closed), revalidar runtime/readiness/registro/parámetros
   tras recibir la confirmación humana, consumir atómicamente la decisión de uso único y
   revocar cualquier autorización pendiente ante error o cierre concurrente del runtime.

No importa módulos de audio, GPU, `skills.*`, N6, N7 ni clientes LLM en tiempo de carga.
"""

from __future__ import annotations

from collections.abc import Mapping
import copy
from dataclasses import dataclass
from enum import Enum
import hashlib
import hmac
import math
import threading
import time
from typing import Any, Callable, Optional, TYPE_CHECKING

from src.brain.exceptions import redact_secrets
from src.runtime.approval import (
    ApprovalChannel,
    ApprovalDecision,
    ApprovalDecisionStatus,
    ApprovalRequest,
    UnavailableApprovalChannel,
    VoiceApprovalChannel,
    compute_parameters_fingerprint,
)
from src.runtime.jarvis_runtime import JarvisRuntime, RuntimeLifecycleError
from src.runtime.nl_coordinator import (
    NaturalLanguageCoordinator,
    PreparedToolDispatch,
    compute_proposal_digest,
)
from src.runtime.readiness import (
    RuntimeReadiness,
    _INVALID_TOOL_REGISTRY_SENTINEL,
    is_mutable_skill_call,
    resolve_effective_tool_registry,
)
from src.tools.tool_registry import (
    ExecutionChannel,
    MutabilityScope,
    ToolRegistry,
    ToolRiskLevel,
)

if TYPE_CHECKING:
    from src.tools.skill_manager import SkillManager


def _safe_text(value: Any, *, max_len: int = 240) -> str:
    """Redacta secretos, limpia caracteres de control y acota textos de diagnóstico."""
    cleaned = " ".join(str(redact_secrets(str(value or ""))).split())
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


def _skill_output_indicates_failure(output_text: str) -> bool:
    """Detecta respuestas estándar de error emitidas por `SkillManager` o skills fallidas."""
    stripped = (output_text or "").strip()
    if not stripped:
        return True
    lowered = stripped.lower()
    return (
        lowered.startswith("error:")
        or lowered.startswith("lo siento señor, ocurrió un error interno")
        or lowered.startswith("lo siento señor, la habilidad")
    )


class GovernedDispatchStatus(str, Enum):
    """Estados terminales auditables del despacho gobernado de una herramienta directa."""

    EXECUTED = "executed"
    EXECUTION_ERROR = "execution_error"
    DENIED = "denied"
    BLOCKED_RUNTIME = "blocked_runtime"
    BLOCKED_READINESS = "blocked_readiness"
    BLOCKED_REGISTRY = "blocked_registry"
    BLOCKED_IDENTITY = "blocked_identity"
    BLOCKED_VALIDATION = "blocked_validation"
    BLOCKED_TAMPERED = "blocked_tampered"
    BLOCKED_EXPIRED = "blocked_expired"
    BLOCKED_REPLAY = "blocked_replay"
    BLOCKED_APPROVAL = "blocked_approval"


class ProposalReplayState(str, Enum):
    """Estados explícitos del ciclo de vida antireplay de una propuesta en el despachador.

    Los estados activos (`PROCESSING`, `PENDING_APPROVAL`, `EXECUTING`) nunca se purgan
    mientras el despacho sigue en curso. Los estados terminales (`REJECTED`, `CANCELLED`,
    `COMPLETED`) conservan protección antireplay hasta vencer su TTL y solo entonces son
    elegibles para purga, evitando tanto el replay como la fuga permanente de capacidad.
    """

    PROCESSING = "processing"
    PENDING_APPROVAL = "pending_approval"
    EXECUTING = "executing"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    COMPLETED = "completed"


_IN_FLIGHT_PROPOSAL_STATES: frozenset[ProposalReplayState] = frozenset(
    {
        ProposalReplayState.PROCESSING,
        ProposalReplayState.PENDING_APPROVAL,
        ProposalReplayState.EXECUTING,
    }
)

_TERMINAL_PROPOSAL_STATES: frozenset[ProposalReplayState] = frozenset(
    {
        ProposalReplayState.REJECTED,
        ProposalReplayState.CANCELLED,
        ProposalReplayState.COMPLETED,
    }
)

_ALLOWED_PROPOSAL_TRANSITIONS: dict[ProposalReplayState, frozenset[ProposalReplayState]] = {
    ProposalReplayState.PROCESSING: frozenset(
        {
            ProposalReplayState.PENDING_APPROVAL,
            ProposalReplayState.EXECUTING,
            ProposalReplayState.REJECTED,
            ProposalReplayState.CANCELLED,
        }
    ),
    ProposalReplayState.PENDING_APPROVAL: frozenset(
        {
            ProposalReplayState.EXECUTING,
            ProposalReplayState.REJECTED,
            ProposalReplayState.CANCELLED,
        }
    ),
    ProposalReplayState.EXECUTING: frozenset(
        {
            ProposalReplayState.COMPLETED,
            ProposalReplayState.REJECTED,
            ProposalReplayState.CANCELLED,
        }
    ),
    ProposalReplayState.REJECTED: frozenset(),
    ProposalReplayState.CANCELLED: frozenset(),
    ProposalReplayState.COMPLETED: frozenset(),
}


@dataclass(frozen=True)
class GovernedDispatchResult:
    """Resultado inmutable y verificable producido por `GovernedToolDispatcher`."""

    status: GovernedDispatchStatus
    executed: bool
    approved: bool
    is_error: bool
    tool_id: str
    skill_class_name: str
    response_text: str
    selection_source: str
    proposal_id: str = ""
    session_id: str = ""
    decision_id: Optional[str] = None
    decision_status: Optional[str] = None
    untrusted_envelope: Optional[dict[str, Any]] = None
    reason: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, GovernedDispatchStatus):
            object.__setattr__(self, "status", GovernedDispatchStatus(self.status))
        if not isinstance(self.executed, bool) or not isinstance(self.approved, bool) or not isinstance(
            self.is_error, bool
        ):
            raise ValueError("GovernedDispatchResult exige banderas booleanas estrictas.")
        if self.executed and self.status not in {
            GovernedDispatchStatus.EXECUTED,
            GovernedDispatchStatus.EXECUTION_ERROR,
        }:
            raise ValueError("Invariante violada: 'executed=True' solo es válido en estados de ejecución.")
        if self.status == GovernedDispatchStatus.EXECUTED and (not self.executed or self.is_error):
            raise ValueError("Invariante violada: 'status=EXECUTED' requiere 'executed=True' e 'is_error=False'.")

    def to_dict(self) -> dict[str, Any]:
        """Serialización segura para auditoría y pruebas."""
        return {
            "status": self.status.value,
            "executed": self.executed,
            "approved": self.approved,
            "is_error": self.is_error,
            "tool_id": self.tool_id,
            "skill_class_name": self.skill_class_name,
            "response_text": self.response_text,
            "selection_source": self.selection_source,
            "proposal_id": self.proposal_id,
            "session_id": self.session_id,
            "decision_id": self.decision_id,
            "decision_status": self.decision_status,
            "has_untrusted_envelope": self.untrusted_envelope is not None,
            "reason": self.reason,
        }


class GovernedToolDispatcher:
    """Ejecutor gobernado y centralizado de propuestas `PreparedToolDispatch` bajo autoridades N9.1/N5."""

    _MAX_TRACKED_PROPOSALS: int = 2048

    def __init__(
        self,
        *,
        runtime: Optional[JarvisRuntime],
        skill_manager: Optional["SkillManager"] = None,
        skill_manager_provider: Optional[Callable[[], Optional["SkillManager"]]] = None,
        coordinator: Optional[NaturalLanguageCoordinator] = None,
        clock_fn: Callable[[], float] = time.monotonic,
        prompt_timeout_seconds: Optional[float] = None,
    ) -> None:
        self._runtime: Optional[JarvisRuntime] = runtime
        self._skill_manager: Optional["SkillManager"] = skill_manager
        self._skill_manager_provider: Optional[
            Callable[[], Optional["SkillManager"]]
        ] = skill_manager_provider
        self._coordinator: Optional[NaturalLanguageCoordinator] = coordinator
        self._clock_fn: Callable[[], float] = clock_fn
        self._prompt_timeout_seconds: Optional[float] = prompt_timeout_seconds
        self._lock: threading.RLock = threading.RLock()
        self._consumed_or_active_proposals: dict[str, ProposalReplayState] = {}
        self._proposal_deadlines: dict[str, float] = {}
        self._in_flight_requests: dict[str, ApprovalChannel] = {}
        if self._runtime is not None and isinstance(self._runtime, JarvisRuntime):
            self._runtime.tool_dispatcher = self

    def _try_now(self) -> Optional[float]:
        """Obtiene el reloj monotónico actual sin lanzar excepción (para limpieza segura)."""
        try:
            return self._now()
        except Exception:
            return None

    def _purge_expired_locked(self, now: float) -> int:
        """Purga únicamente entradas en estado terminal cuyo TTL ya venció (requiere `self._lock`).

        Jamás expulsa propuestas activas (`PROCESSING`, `PENDING_APPROVAL`, `EXECUTING`)
        ni entradas terminales cuya vigencia TTL todavía no expiró.
        """
        expired_ids = [
            proposal_id
            for proposal_id, state in self._consumed_or_active_proposals.items()
            if state in _TERMINAL_PROPOSAL_STATES
            and now > self._proposal_deadlines.get(proposal_id, float("inf"))
        ]
        for expired_id in expired_ids:
            self._consumed_or_active_proposals.pop(expired_id, None)
            self._proposal_deadlines.pop(expired_id, None)
        return len(expired_ids)

    def _transition_proposal_state(
        self,
        proposal_id: str,
        target_state: ProposalReplayState,
    ) -> bool:
        """Aplica una transición validada bajo `self._lock`.

        Retorna `True` solo si la propuesta existía en un estado compatible y se actualizó;
        rechaza silenciosamente (retornando `False`) duplicados o transiciones desde estados
        terminales ya sellados (por ejemplo, si `invalidate_session()` la marcó `CANCELLED`).
        """
        with self._lock:
            current = self._consumed_or_active_proposals.get(proposal_id)
            if current is None or current in _TERMINAL_PROPOSAL_STATES:
                return False
            allowed = _ALLOWED_PROPOSAL_TRANSITIONS.get(current, frozenset())
            if target_state not in allowed:
                return False
            self._consumed_or_active_proposals[proposal_id] = target_state
            return True

    def _finalize_proposal_state(
        self,
        proposal_id: str,
        preferred_terminal: ProposalReplayState,
    ) -> ProposalReplayState | None:
        """Garantiza que la propuesta abandone cualquier estado activo al salir de `dispatch()`.

        Conserva siempre su entrada en `_consumed_or_active_proposals` y su deadline TTL para
        bloquear replays durante toda su vigencia y permitir la purga automática tras expirar.
        """
        target = (
            preferred_terminal
            if preferred_terminal in _TERMINAL_PROPOSAL_STATES
            else ProposalReplayState.REJECTED
        )
        with self._lock:
            current = self._consumed_or_active_proposals.get(proposal_id)
            if current is None:
                return None
            if current in _TERMINAL_PROPOSAL_STATES:
                return current
            allowed = _ALLOWED_PROPOSAL_TRANSITIONS.get(current, frozenset())
            resolved = target if target in allowed else ProposalReplayState.REJECTED
            self._consumed_or_active_proposals[proposal_id] = resolved
            return resolved

    @staticmethod
    def _classify_terminal_state(result: GovernedDispatchResult) -> ProposalReplayState:
        """Traduce el resultado de despacho al estado terminal antireplay correspondiente."""
        if result.status in {
            GovernedDispatchStatus.EXECUTED,
            GovernedDispatchStatus.EXECUTION_ERROR,
        }:
            return ProposalReplayState.COMPLETED
        if (
            result.status is GovernedDispatchStatus.BLOCKED_RUNTIME
            or result.decision_status == ApprovalDecisionStatus.CANCELLED.value
        ):
            return ProposalReplayState.CANCELLED
        return ProposalReplayState.REJECTED

    def get_proposal_state(self, proposal_id: str) -> Optional[ProposalReplayState]:
        """Consulta de solo lectura del estado antireplay actual de una propuesta."""
        with self._lock:
            return self._consumed_or_active_proposals.get(proposal_id)

    def tracked_proposal_count(self) -> int:
        """Devuelve la cantidad de propuestas actualmente retenidas en el mapa antireplay."""
        with self._lock:
            return len(self._consumed_or_active_proposals)

    def _read_tracked_proposal_state_and_deadline(
        self,
        proposal_id: str,
    ) -> tuple[Optional[ProposalReplayState], Optional[float]]:
        """Lee estado antireplay y deadline TTL bajo `self._lock` sin llamadas externas."""
        with self._lock:
            return (
                self._consumed_or_active_proposals.get(proposal_id),
                self._proposal_deadlines.get(proposal_id),
            )

    def _is_deadline_expired(self, deadline: Optional[float]) -> bool:
        """Evalúa vencimiento TTL de forma fail-closed y fuera de locks del despachador."""
        if deadline is None or not math.isfinite(deadline):
            return True
        try:
            current_now = float(self._now())
        except Exception:
            return True
        if not math.isfinite(current_now):
            return True
        return current_now > deadline

    def invalidate_session(self, *, reason: str = "Sesión de runtime cerrada.") -> None:
        """Cancela/revoca cualquier solicitud pendiente y sella propuestas activas como `CANCELLED`.

        Conserva los deadlines vigentes para impedir replays si la sesión aún no rotó y
        purga las entradas terminales cuyo TTL ya venció, todo fuera de bloqueos cruzados.
        """
        now = self._try_now()
        with self._lock:
            in_flight = list(self._in_flight_requests.items())
            self._in_flight_requests.clear()
            for proposal_id, state in list(self._consumed_or_active_proposals.items()):
                if state in _IN_FLIGHT_PROPOSAL_STATES:
                    self._consumed_or_active_proposals[proposal_id] = ProposalReplayState.CANCELLED
            if now is not None:
                self._purge_expired_locked(now)

        for req_id, channel in in_flight:
            try:
                channel.cancel_pending_request(req_id, reason=reason)
            except Exception:
                pass
            try:
                channel.revoke_decision(req_id, reason=reason)
            except Exception:
                pass

    def _resolve_skill_manager(self) -> Optional[Any]:
        if self._skill_manager is not None:
            return self._skill_manager
        if self._skill_manager_provider is not None:
            return self._skill_manager_provider()
        if self._runtime is not None and getattr(self._runtime, "brain_manager", None) is not None:
            return getattr(self._runtime.brain_manager, "skill_manager", None)
        return None

    def _resolve_coordinator(self) -> Optional[NaturalLanguageCoordinator]:
        if self._coordinator is not None:
            return self._coordinator
        if self._runtime is not None:
            cand = getattr(self._runtime, "nl_coordinator", None)
            if isinstance(cand, NaturalLanguageCoordinator):
                return cand
        return None

    def _now(self) -> float:
        val = self._clock_fn()
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise RuntimeError("Reloj monotónico del despachador devolvió un valor inválido.")
        return float(val)

    @staticmethod
    def _validate_readiness_contract(readiness: Any) -> bool:
        required_attrs = ("allow_mutable_operations", "n5_status", "n8_status", "allow_history")
        return readiness is not None and all(hasattr(readiness, attr) for attr in required_attrs)

    @staticmethod
    def _verify_proposal_cryptographic_integrity(
        proposal: PreparedToolDispatch,
        *,
        expected_session_id: str,
        signing_key: bytes,
        coordinator: Optional[NaturalLanguageCoordinator],
    ) -> tuple[bool, str]:
        """Verifica que la propuesta no haya sido forjada ni alterada después de su creación."""
        if proposal.authorized is not False or proposal.executed is not False:
            return False, "forged_authorization_or_execution_flag"
        if not isinstance(proposal.proposal_id, str) or not proposal.proposal_id.startswith("prop_"):
            return False, "invalid_proposal_id"
        if not isinstance(proposal.session_id, str) or not proposal.session_id:
            return False, "missing_proposal_session_id"
        if not hmac.compare_digest(proposal.session_id, expected_session_id):
            return False, "proposal_session_mismatch"
        if not isinstance(proposal.issuer_signature, str) or len(proposal.issuer_signature) != 64:
            return False, "missing_or_forged_issuer_signature"
        if not isinstance(proposal.parameters, Mapping):
            return False, "invalid_parameters_mapping"

        try:
            live_fp = compute_parameters_fingerprint(dict(proposal.parameters))
        except Exception:
            return False, "unserializable_or_corrupted_parameters"

        if not isinstance(proposal.parameters_fingerprint, str) or not hmac.compare_digest(
            proposal.parameters_fingerprint,
            live_fp,
        ):
            return False, "parameters_mutated_after_proposal_creation"

        try:
            live_digest = compute_proposal_digest(
                proposal_id=proposal.proposal_id,
                session_id=proposal.session_id,
                tool_id=proposal.tool_id,
                skill_class_name=proposal.skill_class_name,
                execution_channel=proposal.execution_channel,
                effective_risk=proposal.effective_risk,
                effective_mutability=proposal.effective_mutability,
                is_mutable=proposal.is_mutable,
                requires_approval=proposal.requires_approval,
                requires_chain_orchestrator=proposal.requires_chain_orchestrator,
                parameters_fingerprint=live_fp,
                created_at_monotonic=float(proposal.created_at_monotonic),
                ttl_seconds=float(proposal.ttl_seconds),
            )
        except Exception:
            return False, "proposal_metadata_corrupted"

        if not isinstance(proposal.proposal_digest, str) or not hmac.compare_digest(
            proposal.proposal_digest,
            live_digest,
        ):
            return False, "proposal_digest_tampered"

        expected_sig = hmac.new(signing_key, live_digest.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(proposal.issuer_signature, expected_sig):
            return False, "invalid_proposal_hmac_signature"

        if coordinator is not None and not coordinator.is_issued_proposal(
            proposal.proposal_id,
            session_id=expected_session_id,
        ):
            return False, "proposal_not_issued_by_active_coordinator"

        return True, ""

    def dispatch(
        self,
        proposal: Any,
        *,
        sfx: Optional[Any] = None,
    ) -> GovernedDispatchResult:
        """Valida y ejecuta de forma gobernada una propuesta `PreparedToolDispatch`."""
        # 0. Rechazo estricto de tipos arbitrarios, subclases o mocks.
        if type(proposal) is not PreparedToolDispatch:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_TAMPERED,
                executed=False,
                approved=False,
                is_error=True,
                tool_id="",
                skill_class_name="",
                response_text=(
                    "Ejecución bloqueada (fail-closed): el despachador solo acepta propuestas "
                    "PreparedToolDispatch emitidas por NaturalLanguageCoordinator."
                ),
                selection_source="DISPATCH_SECURITY_BLOCK",
                reason="invalid_proposal_type",
            )

        tool_label = _safe_text(proposal.tool_id, max_len=64)
        cls_label = _safe_text(proposal.skill_class_name, max_len=80)

        # 1. Confirmar estado operativo y sesión activa de JarvisRuntime.
        runtime = self._runtime
        if runtime is None or not isinstance(runtime, JarvisRuntime):
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_RUNTIME,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=tool_label,
                skill_class_name=cls_label,
                response_text="Ejecución bloqueada (fail-closed): JarvisRuntime no está asociado al despachador.",
                selection_source="RUNTIME_LIFECYCLE_BLOCK",
                proposal_id=proposal.proposal_id,
                reason="runtime_missing",
            )

        try:
            active_session_id, active_secret = runtime.require_active_session()
        except RuntimeLifecycleError as exc:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_RUNTIME,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=tool_label,
                skill_class_name=cls_label,
                response_text=f"Ejecución bloqueada (fail-closed): {_safe_text(exc)}",
                selection_source="RUNTIME_LIFECYCLE_BLOCK",
                proposal_id=proposal.proposal_id,
                reason=f"runtime_not_operational:{_safe_text(exc, max_len=120)}",
            )
        except Exception as exc:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_RUNTIME,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=tool_label,
                skill_class_name=cls_label,
                response_text="Ejecución bloqueada (fail-closed): error al consultar el ciclo de vida del runtime.",
                selection_source="RUNTIME_LIFECYCLE_BLOCK",
                proposal_id=proposal.proposal_id,
                reason=f"runtime_error:{type(exc).__name__}",
            )

        # 9a. Verificación temprana de autenticidad, sesión e integridad contra manipulación post-emisión.
        coord = self._resolve_coordinator()
        ok_crypto, crypto_err = self._verify_proposal_cryptographic_integrity(
            proposal,
            expected_session_id=active_session_id,
            signing_key=active_secret,
            coordinator=coord,
        )
        if not ok_crypto:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_TAMPERED,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=tool_label,
                skill_class_name=cls_label,
                response_text=(
                    "Ejecución bloqueada (fail-closed): la propuesta de herramienta fue manipulada, "
                    "falsificada o pertenece a otra sesión."
                ),
                selection_source="DISPATCH_SECURITY_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason=crypto_err,
            )

        # Verificación de vigencia TTL y consumo único de la propuesta.
        try:
            now = self._now()
            deadline = float(proposal.created_at_monotonic) + float(proposal.ttl_seconds)
        except Exception:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_TAMPERED,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=tool_label,
                skill_class_name=cls_label,
                response_text="Ejecución bloqueada (fail-closed): marcas temporales de propuesta inválidas.",
                selection_source="DISPATCH_SECURITY_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="invalid_proposal_timestamps",
            )

        if now > deadline:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_EXPIRED,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=tool_label,
                skill_class_name=cls_label,
                response_text="Ejecución bloqueada (fail-closed): la propuesta declarativa expiró (TTL vencido).",
                selection_source="APPROVAL_BLOCKED",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="proposal_expired",
            )

        with self._lock:
            # Solo se retiran entradas en estado terminal cuyo TTL ya venció; cualquier
            # propuesta activa o vigente conserva su protección antireplay completa.
            self._purge_expired_locked(now)
            if proposal.proposal_id in self._consumed_or_active_proposals:
                return GovernedDispatchResult(
                    status=GovernedDispatchStatus.BLOCKED_REPLAY,
                    executed=False,
                    approved=False,
                    is_error=True,
                    tool_id=tool_label,
                    skill_class_name=cls_label,
                    response_text=(
                        "Ejecución bloqueada (fail-closed): la propuesta ya fue utilizada o procesada "
                        "previamente (prohibido replay)."
                    ),
                    selection_source="DISPATCH_SECURITY_BLOCK",
                    proposal_id=proposal.proposal_id,
                    session_id=active_session_id,
                    reason="proposal_replay_detected",
                )
            if len(self._consumed_or_active_proposals) >= self._MAX_TRACKED_PROPOSALS:
                return GovernedDispatchResult(
                    status=GovernedDispatchStatus.BLOCKED_REPLAY,
                    executed=False,
                    approved=False,
                    is_error=True,
                    tool_id=tool_label,
                    skill_class_name=cls_label,
                    response_text="Ejecución bloqueada (fail-closed): capacidad antireplay agotada.",
                    selection_source="DISPATCH_SECURITY_BLOCK",
                    proposal_id=proposal.proposal_id,
                    session_id=active_session_id,
                    reason="antireplay_capacity_exhausted",
                )
            self._consumed_or_active_proposals[proposal.proposal_id] = ProposalReplayState.PROCESSING
            self._proposal_deadlines[proposal.proposal_id] = deadline

        # Garantizamos que TODA salida (retorno temprano, rechazo, cancelación o excepción)
        # saque la propuesta de estados activos hacia su estado terminal conservando su TTL.
        terminal_state: ProposalReplayState = ProposalReplayState.REJECTED
        try:
            # 2–8. Validación completa contra RuntimeReadiness, ToolRegistry efectivo e instancia real.
            pre_check = self._validate_live_execution_controls(
                proposal=proposal,
                runtime=runtime,
                active_session_id=active_session_id,
            )
            if isinstance(pre_check, GovernedDispatchResult):
                terminal_state = self._classify_terminal_state(pre_check)
                return pre_check

            (
                skill_mgr,
                registry,
                defn,
                skill_instance,
                normalized_params,
                canonical_is_mutable,
                canonical_requires_approval,
                validation,
            ) = pre_check

            # 5.1. Ruta directa gobernada para herramientas estrictamente de solo lectura.
            if not canonical_requires_approval and not canonical_is_mutable:
                if not self._transition_proposal_state(
                    proposal.proposal_id,
                    ProposalReplayState.EXECUTING,
                ):
                    terminal_state = ProposalReplayState.CANCELLED
                    return GovernedDispatchResult(
                        status=GovernedDispatchStatus.BLOCKED_RUNTIME,
                        executed=False,
                        approved=False,
                        is_error=True,
                        tool_id=defn.tool_id,
                        skill_class_name=defn.skill_class_name,
                        response_text=(
                            "Ejecución abortada (fail-closed): la propuesta fue cancelada "
                            "o invalidada antes de ejecutarse."
                        ),
                        selection_source="RUNTIME_LIFECYCLE_BLOCK",
                        proposal_id=proposal.proposal_id,
                        session_id=active_session_id,
                        reason="proposal_cancelled_before_execution",
                    )
                res_ro = self._execute_verified_skill(
                    runtime=runtime,
                    expected_session_id=active_session_id,
                    skill_manager=skill_mgr,
                    tool_id=defn.tool_id,
                    skill_class_name=defn.skill_class_name,
                    normalized_params=normalized_params,
                    proposal_id=proposal.proposal_id,
                    approved=False,
                    decision_id=None,
                    decision_status=None,
                    sfx=sfx,
                )
                terminal_state = self._classify_terminal_state(res_ro)
                return res_ro

            # 5.2 y 5.3. Ruta con confirmación humana explícita obligatoria vía ApprovalChannel del JarvisRuntime.
            if not self._transition_proposal_state(
                proposal.proposal_id,
                ProposalReplayState.PENDING_APPROVAL,
            ):
                terminal_state = ProposalReplayState.CANCELLED
                return GovernedDispatchResult(
                    status=GovernedDispatchStatus.BLOCKED_RUNTIME,
                    executed=False,
                    approved=False,
                    is_error=True,
                    tool_id=defn.tool_id,
                    skill_class_name=defn.skill_class_name,
                    response_text=(
                        "Operación bloqueada (fail-closed): la propuesta fue cancelada "
                        "antes de solicitar confirmación humana."
                    ),
                    selection_source="RUNTIME_LIFECYCLE_BLOCK",
                    proposal_id=proposal.proposal_id,
                    session_id=active_session_id,
                    reason="proposal_cancelled_before_approval",
                )
            res_app = self._dispatch_with_human_approval(
                proposal=proposal,
                runtime=runtime,
                active_session_id=active_session_id,
                active_secret=active_secret,
                coordinator=coord,
                defn=defn,
                normalized_params=normalized_params,
                effective_risk=validation.effective_risk,
                effective_mutability=validation.effective_mutability,
                sfx=sfx,
            )
            terminal_state = self._classify_terminal_state(res_app)
            return res_app
        finally:
            self._finalize_proposal_state(proposal.proposal_id, terminal_state)

    def _validate_live_execution_controls(
        self,
        *,
        proposal: PreparedToolDispatch,
        runtime: JarvisRuntime,
        active_session_id: str,
    ) -> Any:
        """Ejecuta los controles 2 a 9 contra el estado vivo del runtime, readiness y ToolRegistry."""
        tool_label = _safe_text(proposal.tool_id, max_len=64)
        cls_label = _safe_text(proposal.skill_class_name, max_len=80)

        # 2. Consultar RuntimeReadiness.
        try:
            readiness: RuntimeReadiness = runtime.readiness
        except Exception as exc:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_READINESS,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=tool_label,
                skill_class_name=cls_label,
                response_text=f"Ejecución bloqueada (fail-closed): RuntimeReadiness no disponible ({_safe_text(exc)}).",
                selection_source="RUNTIME_READINESS_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="readiness_unavailable",
            )

        if not self._validate_readiness_contract(readiness):
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_READINESS,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=tool_label,
                skill_class_name=cls_label,
                response_text="Ejecución bloqueada (fail-closed): contrato RuntimeReadiness inválido.",
                selection_source="RUNTIME_READINESS_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="invalid_readiness_contract",
            )

        # 3. Resolver SkillManager y ToolRegistry efectivo.
        skill_mgr = self._resolve_skill_manager()
        if skill_mgr is None:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_REGISTRY,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=tool_label,
                skill_class_name=cls_label,
                response_text="Ejecución bloqueada (fail-closed): SkillManager no disponible.",
                selection_source="RUNTIME_READINESS_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="skill_manager_unavailable",
            )

        eff_reg = resolve_effective_tool_registry(skill_mgr)
        if eff_reg is _INVALID_TOOL_REGISTRY_SENTINEL or (
            eff_reg is not None and not isinstance(eff_reg, ToolRegistry)
        ):
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_REGISTRY,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=tool_label,
                skill_class_name=cls_label,
                response_text=(
                    f"Ejecución local de '{tool_label}' bloqueada (fail-closed): "
                    "el ToolRegistry asociado a SkillManager es inválido."
                ),
                selection_source="RUNTIME_READINESS_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="invalid_tool_registry",
            )
        registry: ToolRegistry = eff_reg if isinstance(eff_reg, ToolRegistry) else ToolRegistry.default_core_registry()

        # 4. Revalidar identificador y exposición pública de la herramienta.
        try:
            defn = registry.get(proposal.tool_id)
        except Exception as exc:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_REGISTRY,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=tool_label,
                skill_class_name=cls_label,
                response_text=f"Ejecución bloqueada (fail-closed): error al consultar ToolRegistry ({type(exc).__name__}).",
                selection_source="RUNTIME_READINESS_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="tool_registry_lookup_exception",
            )

        if defn is None or defn.tool_id != proposal.tool_id or not defn.expose_in_llm_catalog:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_REGISTRY,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=tool_label,
                skill_class_name=cls_label,
                response_text=(
                    f"Ejecución bloqueada (fail-closed): la herramienta '{tool_label}' no está "
                    "registrada en el catálogo público de ToolRegistry."
                ),
                selection_source="DISPATCH_SECURITY_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="unregistered_or_non_public_tool",
            )

        if defn.skill_class_name != proposal.skill_class_name:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_TAMPERED,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=defn.tool_id,
                skill_class_name=defn.skill_class_name,
                response_text=(
                    f"Ejecución bloqueada (fail-closed): metadato skill_class_name falsificado "
                    f"para '{defn.tool_id}'."
                ),
                selection_source="DISPATCH_SECURITY_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="forged_skill_class_name",
            )

        # 5. Verificar presencia e identidad positiva de la instancia registrada en SkillManager.
        skills_map = getattr(skill_mgr, "skills", None)
        if not isinstance(skills_map, Mapping) or defn.tool_id not in skills_map:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_IDENTITY,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=defn.tool_id,
                skill_class_name=defn.skill_class_name,
                response_text=f"Ejecución bloqueada (fail-closed): '{defn.tool_id}' no está cargada en SkillManager.",
                selection_source="RUNTIME_READINESS_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="skill_not_registered_in_manager",
            )

        skill_instance = skills_map[defn.tool_id]
        try:
            identity_ok = bool(registry.verify_instance_identity(defn.tool_id, skill_instance))
        except Exception:
            identity_ok = False
        if not identity_ok:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_IDENTITY,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=defn.tool_id,
                skill_class_name=defn.skill_class_name,
                response_text=(
                    f"Ejecución bloqueada (fail-closed): la identidad de '{defn.tool_id}' "
                    "no coincide con el contrato de ToolRegistry."
                ),
                selection_source="RUNTIME_READINESS_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="unverified_skill_identity",
            )

        # 6 y 8. Confirmar canal permitido (`DIRECT_SKILL`) y revalidar parámetros desde copia aislada.
        if proposal.execution_channel != ExecutionChannel.DIRECT_SKILL or proposal.requires_chain_orchestrator:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_VALIDATION,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=defn.tool_id,
                skill_class_name=defn.skill_class_name,
                response_text=(
                    f"Ejecución bloqueada (fail-closed): canal '{proposal.execution_channel}' no permitido "
                    "en despacho directo gobernado."
                ),
                selection_source="DISPATCH_SECURITY_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="invalid_execution_channel",
            )

        try:
            isolated_params = copy.deepcopy(dict(proposal.parameters))
            validation = registry.validate_call(
                defn.tool_id,
                isolated_params,
                channel=ExecutionChannel.DIRECT_SKILL,
                strict_unknown_keys=True,
                skill_instance=skill_instance,
            )
        except Exception as exc:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_VALIDATION,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=defn.tool_id,
                skill_class_name=defn.skill_class_name,
                response_text=(
                    f"Ejecución bloqueada (fail-closed): excepción validando parámetros de '{defn.tool_id}' "
                    f"({type(exc).__name__})."
                ),
                selection_source="RUNTIME_READINESS_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="parameter_validation_exception",
            )

        if not validation.is_valid or validation.requires_chain_orchestrator:
            joined_err = "; ".join(validation.errors) or "requiere canal transaccional N5"
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_VALIDATION,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=defn.tool_id,
                skill_class_name=defn.skill_class_name,
                response_text=f"Parámetros o canal rechazados por ToolRegistry para '{defn.tool_id}': {joined_err}",
                selection_source="DISPATCH_SECURITY_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="parameter_or_channel_validation_failed",
            )

        # 7 y 9b. Recalcular mutabilidad, riesgo y requisito de aprobación desde ToolRegistry (SSOT)
        #         y comprobar ausencia de discrepancias frente a los metadatos declarados en la propuesta.
        canonical_is_mutable = bool(
            is_mutable_skill_call(
                defn.tool_id,
                validation.normalized_params,
                skill_instance,
                registry=registry,
            )
        )
        canonical_requires_approval = bool(
            defn.requires_approval_by_default
            or validation.effective_risk == ToolRiskLevel.SENSITIVE_OPERATION
            or validation.effective_mutability != MutabilityScope.NONE
            or canonical_is_mutable
        )

        if (
            proposal.is_mutable != canonical_is_mutable
            or proposal.requires_approval != canonical_requires_approval
            or proposal.effective_risk != validation.effective_risk
            or proposal.effective_mutability != validation.effective_mutability
        ):
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_TAMPERED,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=defn.tool_id,
                skill_class_name=defn.skill_class_name,
                response_text=(
                    f"Ejecución bloqueada (fail-closed): los metadatos de riesgo o aprobación de "
                    f"'{defn.tool_id}' no coinciden con ToolRegistry (SSOT)."
                ),
                selection_source="RUNTIME_READINESS_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="proposal_metadata_mismatch_with_ssot",
            )

        if canonical_is_mutable and not readiness.allow_mutable_operations:
            reason_fn = getattr(readiness, "mutation_block_reason", None)
            block_msg = (
                reason_fn()
                if callable(reason_fn)
                else f"Operación mutable '{defn.tool_id}' bloqueada porque N5 está en estado BLOCKED."
            )
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_READINESS,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=defn.tool_id,
                skill_class_name=defn.skill_class_name,
                response_text=block_msg or "Operaciones mutables bloqueadas.",
                selection_source="RUNTIME_READINESS_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="n5_readiness_blocked",
            )

        return (
            skill_mgr,
            registry,
            defn,
            skill_instance,
            copy.deepcopy(validation.normalized_params),
            canonical_is_mutable,
            canonical_requires_approval,
            validation,
        )

    def _dispatch_with_human_approval(
        self,
        *,
        proposal: PreparedToolDispatch,
        runtime: JarvisRuntime,
        active_session_id: str,
        active_secret: bytes,
        coordinator: Optional[NaturalLanguageCoordinator],
        defn: Any,
        normalized_params: dict[str, Any],
        effective_risk: ToolRiskLevel,
        effective_mutability: MutabilityScope,
        sfx: Optional[Any],
    ) -> GovernedDispatchResult:
        """Solicita aprobación humana vinculada a la propuesta y revalida todo antes de ejecutar."""
        try:
            channel = runtime.require_approval_channel()
        except Exception as exc:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_APPROVAL,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=defn.tool_id,
                skill_class_name=defn.skill_class_name,
                response_text=f"Operación sensible bloqueada (fail-closed): {_safe_text(exc)}",
                selection_source="APPROVAL_BLOCKED",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="approval_channel_unavailable",
            )

        if not isinstance(channel, ApprovalChannel):
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_APPROVAL,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=defn.tool_id,
                skill_class_name=defn.skill_class_name,
                response_text="Operación sensible bloqueada (fail-closed): canal de aprobación inválido.",
                selection_source="APPROVAL_BLOCKED",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="invalid_approval_channel_type",
            )

        # Vigencia restante de la propuesta sincronizada con el reloj del coordinador del canal.
        try:
            rem_proposal_ttl = (
                float(proposal.created_at_monotonic) + float(proposal.ttl_seconds)
            ) - float(self._now())
        except Exception:
            rem_proposal_ttl = -1.0

        if rem_proposal_ttl <= 0.0:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_EXPIRED,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=defn.tool_id,
                skill_class_name=defn.skill_class_name,
                response_text="Operación bloqueada (fail-closed): la propuesta expiró antes de pedir confirmación.",
                selection_source="APPROVAL_BLOCKED",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="proposal_expired_before_approval",
            )

        try:
            request = ApprovalRequest.for_runtime_tool(
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                tool_id=defn.tool_id,
                skill_class_name=defn.skill_class_name,
                target_hash=proposal.proposal_digest,
                normalized_params=normalized_params,
                execution_channel=ExecutionChannel.DIRECT_SKILL.value,
                risk_level=effective_risk.value,
                mutability_scope=effective_mutability.value,
                ttl_seconds=rem_proposal_ttl,
                prompt_timeout_seconds=self._prompt_timeout_seconds,
                clock_fn=channel.coordinator.clock_fn,
            )
        except Exception as exc:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_APPROVAL,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=defn.tool_id,
                skill_class_name=defn.skill_class_name,
                response_text=f"Operación bloqueada (fail-closed): no se pudo vincular la solicitud ({_safe_text(exc)}).",
                selection_source="APPROVAL_BLOCKED",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="approval_request_build_failed",
            )

        # 5.3. Política estricta fail-closed para modo voz y canales no interactivos:
        # permitimos que `VoiceApprovalChannel` / `UnavailableApprovalChannel` registren su rechazo
        # formal y notifiquen al usuario, pero prohibimos estructuralmente que cualquier canal no
        # interactivo o sesión `VOICE` conceda autorización incluso si una subclase hostil lo intentara.
        channel_non_interactive_or_voice = (
            runtime.input_mode == "VOICE"
            or not channel.is_interactive
            or isinstance(channel, (VoiceApprovalChannel, UnavailableApprovalChannel))
        )

        # Consultar propiedades del runtime antes del lock del dispatcher evita la
        # inversión dispatcher→runtime frente al cierre runtime→dispatcher.
        if not runtime.is_operational or runtime.session_id != active_session_id:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_RUNTIME,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=defn.tool_id,
                skill_class_name=defn.skill_class_name,
                response_text="Operación bloqueada (fail-closed): el runtime se cerró antes de solicitar aprobación.",
                selection_source="RUNTIME_LIFECYCLE_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="runtime_closed_before_approval",
            )
        with self._lock:
            if (
                self._consumed_or_active_proposals.get(proposal.proposal_id)
                is not ProposalReplayState.PENDING_APPROVAL
            ):
                return GovernedDispatchResult(
                    status=GovernedDispatchStatus.BLOCKED_RUNTIME,
                    executed=False,
                    approved=False,
                    is_error=True,
                    tool_id=defn.tool_id,
                    skill_class_name=defn.skill_class_name,
                    response_text="Operación bloqueada (fail-closed): la propuesta fue cancelada antes de confirmar.",
                    selection_source="RUNTIME_LIFECYCLE_BLOCK",
                    proposal_id=proposal.proposal_id,
                    session_id=active_session_id,
                    reason="proposal_cancelled_before_approval_register",
                )
            self._in_flight_requests[request.request_id] = channel

        # Si shutdown ocurrió entre la primera comprobación y el registro de la
        # solicitud, retiramos la solicitud antes de entrar en la espera humana.
        if not runtime.is_operational or runtime.session_id != active_session_id:
            with self._lock:
                self._in_flight_requests.pop(request.request_id, None)
            try:
                channel.cancel_pending_request(
                    request.request_id,
                    reason="La sesión se invalidó antes de solicitar aprobación.",
                )
                channel.revoke_decision(
                    request.request_id,
                    reason="La sesión se invalidó antes de solicitar aprobación.",
                )
            except Exception:
                pass
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_RUNTIME,
                executed=False,
                approved=False,
                is_error=True,
                tool_id=defn.tool_id,
                skill_class_name=defn.skill_class_name,
                response_text="Operación bloqueada (fail-closed): la sesión se invalidó antes de confirmar.",
                selection_source="RUNTIME_LIFECYCLE_BLOCK",
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                reason="runtime_closed_before_approval_request",
            )

        decision: Optional[ApprovalDecision] = None
        decision_consumed: bool = False
        try:
            try:
                decision = channel.request_approval(request)
            except Exception as exc:
                return GovernedDispatchResult(
                    status=GovernedDispatchStatus.BLOCKED_APPROVAL,
                    executed=False,
                    approved=False,
                    is_error=True,
                    tool_id=defn.tool_id,
                    skill_class_name=defn.skill_class_name,
                    response_text=(
                        f"Operación '{defn.tool_id}' bloqueada (fail-closed): error al solicitar "
                        f"confirmación humana ({_safe_text(type(exc).__name__)})."
                    ),
                    selection_source="APPROVAL_BLOCKED",
                    proposal_id=proposal.proposal_id,
                    session_id=active_session_id,
                    reason=f"approval_request_exception:{type(exc).__name__}",
                )

            if channel_non_interactive_or_voice:
                if isinstance(decision, ApprovalDecision) and decision.approved:
                    channel.revoke_decision(
                        decision.decision_id,
                        reason="El modo voz o canal no interactivo no puede aprobar operaciones sensibles.",
                    )
                deny_detail = (
                    decision.reason
                    if isinstance(decision, ApprovalDecision) and decision.reason
                    else "El canal actual no permite confirmación humana interactiva segura (Default: DENY)."
                )
                return GovernedDispatchResult(
                    status=GovernedDispatchStatus.BLOCKED_APPROVAL,
                    executed=False,
                    approved=False,
                    is_error=True,
                    tool_id=defn.tool_id,
                    skill_class_name=defn.skill_class_name,
                    response_text=f"Operación '{defn.tool_id}' bloqueada (fail-closed): {deny_detail}",
                    selection_source="APPROVAL_BLOCKED",
                    proposal_id=proposal.proposal_id,
                    session_id=active_session_id,
                    decision_id=getattr(decision, "decision_id", None),
                    decision_status=(
                        decision.status.value
                        if isinstance(decision, ApprovalDecision)
                        else ApprovalDecisionStatus.CHANNEL_UNAVAILABLE.value
                    ),
                    reason="non_interactive_or_voice_channel_fail_closed",
                )

            if (
                not isinstance(decision, ApprovalDecision)
                or not decision.approved
                or decision.status != ApprovalDecisionStatus.APPROVED
            ):
                status_val = (
                    decision.status.value
                    if isinstance(decision, ApprovalDecision)
                    else "invalid_decision"
                )
                reason_txt = (
                    decision.reason
                    if isinstance(decision, ApprovalDecision) and decision.reason
                    else f"Solicitud no aprobada ({status_val})."
                )
                out_status = (
                    GovernedDispatchStatus.BLOCKED_EXPIRED
                    if isinstance(decision, ApprovalDecision)
                    and decision.status == ApprovalDecisionStatus.TIMEOUT
                    else (
                        GovernedDispatchStatus.DENIED
                        if isinstance(decision, ApprovalDecision)
                        and decision.status
                        in {
                            ApprovalDecisionStatus.DENIED,
                            ApprovalDecisionStatus.CANCELLED,
                            ApprovalDecisionStatus.NO_RESPONSE,
                        }
                        else GovernedDispatchStatus.BLOCKED_APPROVAL
                    )
                )
                return GovernedDispatchResult(
                    status=out_status,
                    executed=False,
                    approved=False,
                    is_error=True,
                    tool_id=defn.tool_id,
                    skill_class_name=defn.skill_class_name,
                    response_text=f"Ejecución de '{defn.tool_id}' cancelada/denegada: {reason_txt}",
                    selection_source="APPROVAL_BLOCKED",
                    proposal_id=proposal.proposal_id,
                    session_id=active_session_id,
                    decision_id=getattr(decision, "decision_id", None),
                    decision_status=status_val,
                    reason=f"approval_not_granted:{status_val}",
                )

            # Revalidación post-aprobación (cierra ventanas TOCTOU de cierre de runtime, mutación de
            # propuesta, corrupción de ToolRegistry, cambio de identidad de skill o N5 BLOCKED).
            try:
                post_session_id, post_secret = runtime.require_active_session()
                post_channel = runtime.require_approval_channel()
            except Exception as exc:
                return GovernedDispatchResult(
                    status=GovernedDispatchStatus.BLOCKED_RUNTIME,
                    executed=False,
                    approved=False,
                    is_error=True,
                    tool_id=defn.tool_id,
                    skill_class_name=defn.skill_class_name,
                    response_text=(
                        f"Ejecución abortada tras confirmación: JarvisRuntime dejó de estar operativo "
                        f"({_safe_text(exc)})."
                    ),
                    selection_source="RUNTIME_LIFECYCLE_BLOCK",
                    proposal_id=proposal.proposal_id,
                    session_id=active_session_id,
                    decision_id=decision.decision_id,
                    decision_status=decision.status.value,
                    reason="runtime_closed_during_approval",
                )

            if (
                not hmac.compare_digest(post_session_id, active_session_id)
                or not hmac.compare_digest(post_secret, active_secret)
                or post_channel is not channel
            ):
                return GovernedDispatchResult(
                    status=GovernedDispatchStatus.BLOCKED_RUNTIME,
                    executed=False,
                    approved=False,
                    is_error=True,
                    tool_id=defn.tool_id,
                    skill_class_name=defn.skill_class_name,
                    response_text="Ejecución bloqueada (fail-closed): la sesión o el canal del runtime cambió.",
                    selection_source="RUNTIME_LIFECYCLE_BLOCK",
                    proposal_id=proposal.proposal_id,
                    session_id=active_session_id,
                    decision_id=decision.decision_id,
                    decision_status=decision.status.value,
                    reason="session_or_channel_changed_during_approval",
                )

            ok_post_crypto, post_crypto_err = self._verify_proposal_cryptographic_integrity(
                proposal,
                expected_session_id=active_session_id,
                signing_key=active_secret,
                coordinator=coordinator,
            )
            if not ok_post_crypto:
                return GovernedDispatchResult(
                    status=GovernedDispatchStatus.BLOCKED_TAMPERED,
                    executed=False,
                    approved=False,
                    is_error=True,
                    tool_id=defn.tool_id,
                    skill_class_name=defn.skill_class_name,
                    response_text="Ejecución bloqueada (fail-closed): la propuesta fue alterada durante la espera.",
                    selection_source="DISPATCH_SECURITY_BLOCK",
                    proposal_id=proposal.proposal_id,
                    session_id=active_session_id,
                    decision_id=decision.decision_id,
                    decision_status=decision.status.value,
                    reason=f"post_approval_tamper:{post_crypto_err}",
                )

            if self._now() > (float(proposal.created_at_monotonic) + float(proposal.ttl_seconds)):
                return GovernedDispatchResult(
                    status=GovernedDispatchStatus.BLOCKED_EXPIRED,
                    executed=False,
                    approved=False,
                    is_error=True,
                    tool_id=defn.tool_id,
                    skill_class_name=defn.skill_class_name,
                    response_text="Ejecución bloqueada (fail-closed): la propuesta expiró antes de ejecutarse.",
                    selection_source="APPROVAL_BLOCKED",
                    proposal_id=proposal.proposal_id,
                    session_id=active_session_id,
                    decision_id=decision.decision_id,
                    decision_status=decision.status.value,
                    reason="proposal_expired_after_approval",
                )

            post_check = self._validate_live_execution_controls(
                proposal=proposal,
                runtime=runtime,
                active_session_id=active_session_id,
            )
            if isinstance(post_check, GovernedDispatchResult):
                return post_check

            (
                post_skill_mgr,
                _post_reg,
                post_defn,
                _post_inst,
                post_norm_params,
                _post_mut,
                _post_req_app,
                post_validation,
            ) = post_check

            cur_state, cur_deadline = self._read_tracked_proposal_state_and_deadline(
                proposal.proposal_id
            )
            if cur_state is not ProposalReplayState.PENDING_APPROVAL:
                return GovernedDispatchResult(
                    status=GovernedDispatchStatus.BLOCKED_RUNTIME,
                    executed=False,
                    approved=False,
                    is_error=True,
                    tool_id=post_defn.tool_id,
                    skill_class_name=post_defn.skill_class_name,
                    response_text=(
                        "Operación abortada (fail-closed): la propuesta fue cancelada "
                        "antes de consumir la confirmación."
                    ),
                    selection_source="RUNTIME_LIFECYCLE_BLOCK",
                    proposal_id=proposal.proposal_id,
                    session_id=active_session_id,
                    decision_id=decision.decision_id,
                    decision_status=decision.status.value,
                    reason="proposal_cancelled_before_consume",
                )
            if self._is_deadline_expired(cur_deadline):
                return GovernedDispatchResult(
                    status=GovernedDispatchStatus.BLOCKED_EXPIRED,
                    executed=False,
                    approved=False,
                    is_error=True,
                    tool_id=post_defn.tool_id,
                    skill_class_name=post_defn.skill_class_name,
                    response_text=(
                        "Ejecución bloqueada (fail-closed): la propuesta expiró antes de "
                        "consumir la confirmación."
                    ),
                    selection_source="APPROVAL_BLOCKED",
                    proposal_id=proposal.proposal_id,
                    session_id=active_session_id,
                    decision_id=decision.decision_id,
                    decision_status=decision.status.value,
                    reason="proposal_expired_before_consume",
                )

            expected_binding = ApprovalRequest.build_runtime_tool_binding(
                proposal_id=proposal.proposal_id,
                session_id=active_session_id,
                tool_id=post_defn.tool_id,
                target_hash=proposal.proposal_digest,
                normalized_params=post_norm_params,
                execution_channel=ExecutionChannel.DIRECT_SKILL.value,
                risk_level=post_validation.effective_risk.value,
            )
            consumed_ok, consume_msg = channel.consume_decision(
                decision,
                expected_binding=expected_binding,
            )
            if not consumed_ok:
                out_st = (
                    GovernedDispatchStatus.BLOCKED_EXPIRED
                    if "expiró" in consume_msg.lower() or "ttl" in consume_msg.lower()
                    else (
                        GovernedDispatchStatus.BLOCKED_REPLAY
                        if "consumida" in consume_msg.lower() or "replay" in consume_msg.lower()
                        else GovernedDispatchStatus.BLOCKED_APPROVAL
                    )
                )
                return GovernedDispatchResult(
                    status=out_st,
                    executed=False,
                    approved=False,
                    is_error=True,
                    tool_id=post_defn.tool_id,
                    skill_class_name=post_defn.skill_class_name,
                    response_text=f"Confirmación rechazada en verificación final (fail-closed): {consume_msg}",
                    selection_source="APPROVAL_BLOCKED",
                    proposal_id=proposal.proposal_id,
                    session_id=active_session_id,
                    decision_id=decision.decision_id,
                    decision_status=decision.status.value,
                    reason=f"decision_consumption_failed:{_safe_text(consume_msg, max_len=140)}",
                )
            decision_consumed = True

            if not self._transition_proposal_state(
                proposal.proposal_id,
                ProposalReplayState.EXECUTING,
            ):
                return GovernedDispatchResult(
                    status=GovernedDispatchStatus.BLOCKED_RUNTIME,
                    executed=False,
                    approved=False,
                    is_error=True,
                    tool_id=post_defn.tool_id,
                    skill_class_name=post_defn.skill_class_name,
                    response_text=(
                        "Ejecución abortada (fail-closed): la propuesta fue cancelada "
                        "o invalidada antes de invocar la herramienta."
                    ),
                    selection_source="RUNTIME_LIFECYCLE_BLOCK",
                    proposal_id=proposal.proposal_id,
                    session_id=active_session_id,
                    decision_id=decision.decision_id,
                    decision_status=decision.status.value,
                    reason="proposal_cancelled_before_execution",
                )

            return self._execute_verified_skill(
                runtime=runtime,
                expected_session_id=active_session_id,
                skill_manager=post_skill_mgr,
                tool_id=post_defn.tool_id,
                skill_class_name=post_defn.skill_class_name,
                normalized_params=post_norm_params,
                proposal_id=proposal.proposal_id,
                approved=True,
                decision_id=decision.decision_id,
                decision_status=decision.status.value,
                sfx=sfx,
            )
        finally:
            with self._lock:
                self._in_flight_requests.pop(request.request_id, None)
            if not decision_consumed:
                try:
                    channel.cancel_pending_request(
                        request.request_id,
                        reason="Operación gobernada finalizada sin consumo.",
                    )
                except Exception:
                    pass
                if isinstance(decision, ApprovalDecision) and decision.decision_id:
                    try:
                        channel.revoke_decision(
                            decision.decision_id,
                            reason="Decisión revocada preventivamente al no completarse el despacho.",
                        )
                    except Exception:
                        pass

    def _execute_verified_skill(
        self,
        *,
        runtime: JarvisRuntime,
        expected_session_id: str,
        skill_manager: Any,
        tool_id: str,
        skill_class_name: str,
        normalized_params: dict[str, Any],
        proposal_id: str,
        approved: bool,
        decision_id: Optional[str],
        decision_status: Optional[str],
        sfx: Optional[Any],
    ) -> GovernedDispatchResult:
        """Invoca `SkillManager` tras superar todos los controles, verificando sesión justo antes."""
        try:
            final_sess, _ = runtime.require_active_session()
        except Exception as exc:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_RUNTIME,
                executed=False,
                approved=approved,
                is_error=True,
                tool_id=tool_id,
                skill_class_name=skill_class_name,
                response_text=f"Ejecución abortada justo antes de invocar la herramienta: {_safe_text(exc)}",
                selection_source="RUNTIME_LIFECYCLE_BLOCK",
                proposal_id=proposal_id,
                session_id=expected_session_id,
                decision_id=decision_id,
                decision_status=decision_status,
                reason="runtime_stopped_pre_execution",
            )

        if not hmac.compare_digest(final_sess, expected_session_id):
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_RUNTIME,
                executed=False,
                approved=approved,
                is_error=True,
                tool_id=tool_id,
                skill_class_name=skill_class_name,
                response_text="Ejecución abortada: la sesión de runtime cambió antes de ejecutar.",
                selection_source="RUNTIME_LIFECYCLE_BLOCK",
                proposal_id=proposal_id,
                session_id=expected_session_id,
                decision_id=decision_id,
                decision_status=decision_status,
                reason="session_changed_pre_execution",
            )

        # Revalidación sincronizada inmediatamente previa a invocar `SkillManager`:
        # leemos estado y deadline bajo `self._lock` sin llamadas externas y evaluamos TTL fuera del lock.
        replay_state, proposal_deadline = self._read_tracked_proposal_state_and_deadline(proposal_id)
        if replay_state is not ProposalReplayState.EXECUTING:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_RUNTIME,
                executed=False,
                approved=approved,
                is_error=True,
                tool_id=tool_id,
                skill_class_name=skill_class_name,
                response_text=(
                    "Ejecución abortada (fail-closed): la propuesta fue cancelada "
                    "o invalidada justo antes de ejecutarse."
                ),
                selection_source="RUNTIME_LIFECYCLE_BLOCK",
                proposal_id=proposal_id,
                session_id=expected_session_id,
                decision_id=decision_id,
                decision_status=decision_status,
                reason="proposal_not_executing_pre_execution",
            )
        if self._is_deadline_expired(proposal_deadline):
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.BLOCKED_EXPIRED,
                executed=False,
                approved=approved,
                is_error=True,
                tool_id=tool_id,
                skill_class_name=skill_class_name,
                response_text=(
                    "Ejecución bloqueada (fail-closed): la propuesta expiró (TTL vencido) "
                    "justo antes de invocar la herramienta."
                ),
                selection_source="APPROVAL_BLOCKED",
                proposal_id=proposal_id,
                session_id=expected_session_id,
                decision_id=decision_id,
                decision_status=decision_status,
                reason="proposal_expired_before_execution",
            )

        if sfx is not None and hasattr(sfx, "confirm"):
            try:
                sfx.confirm()
            except Exception:
                pass

        call_args = copy.deepcopy(normalized_params)
        try:
            if hasattr(skill_manager, "execute_skill_with_envelope"):
                reply_text, untrusted_envelope = skill_manager.execute_skill_with_envelope(
                    tool_id,
                    **call_args,
                )
            else:
                reply_text = skill_manager.execute_skill(tool_id, **call_args)
                untrusted_envelope = None
        except Exception as exc:
            return GovernedDispatchResult(
                status=GovernedDispatchStatus.EXECUTION_ERROR,
                executed=True,
                approved=approved,
                is_error=True,
                tool_id=tool_id,
                skill_class_name=skill_class_name,
                response_text=(
                    f"Ocurrió un error al ejecutar la herramienta '{tool_id}': {_safe_text(type(exc).__name__)}"
                ),
                selection_source="LOCAL_SKILL",
                proposal_id=proposal_id,
                session_id=expected_session_id,
                decision_id=decision_id,
                decision_status=decision_status,
                reason=f"skill_execution_exception:{type(exc).__name__}",
            )

        clean_reply = reply_text if isinstance(reply_text, str) else str(reply_text)
        failed = _skill_output_indicates_failure(clean_reply)
        return GovernedDispatchResult(
            status=GovernedDispatchStatus.EXECUTION_ERROR if failed else GovernedDispatchStatus.EXECUTED,
            executed=True,
            approved=approved,
            is_error=failed,
            tool_id=tool_id,
            skill_class_name=skill_class_name,
            response_text=clean_reply,
            selection_source="LOCAL_SKILL",
            proposal_id=proposal_id,
            session_id=expected_session_id,
            decision_id=decision_id,
            decision_status=decision_status,
            untrusted_envelope=untrusted_envelope,
            reason="skill_reported_error" if failed else None,
        )
