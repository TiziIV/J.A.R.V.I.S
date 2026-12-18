"""
Canales de decisión humana explícita (`ApprovalChannel`) para PROYECTO J.A.R.V.I.S.
(N9.1 — Tarea 3).

Principios arquitectónicos obligatorios:
1. `ApprovalChannel` recoge y transmite una decisión humana explícita y verificable;
   JAMÁS concede permisos por sí mismo, no modifica políticas, no emite tokens N5 y
   no ejecuta `skill.execute()` ni operaciones de disco/sistema.
2. N5 (`ChainOrchestrator` + `PolicyEngine` + `TransactionManager`) conserva la autoridad
   exclusiva sobre autorización y ejecución de operaciones gobernadas.
3. Silencio, entrada vacía, respuesta ambigua, EOF, interrupción, timeout, respuesta tardía,
   canal de voz no autenticado o error interno del canal NUNCA aprueban (`Default: DENY`).
4. Toda solicitud y toda decisión quedan vinculadas inequívocamente a la operación concreta
   (`request_id`, `target_kind`, `plan_id`, `goal_id`/`execution_id`, `task_ids`/`operation_ids`,
   `target_hash` y `parameters_fingerprint` SHA-256), con vigencia acotada compatible con
   `CHAIN_APPROVAL_TTL_SECONDS`, soporte de revocación y consumo único atómico (`RLock`).
5. Módulo 100 % biblioteca estándar (+ `config.settings` y `redact_secrets`) para preservar
   el arranque liviano en modo texto sin cargar audio, Whisper, GPU, skills ni clientes LLM.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import hmac
import json
import math
import re
import secrets
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from config import settings
from src.brain.exceptions import redact_secrets


_HEX_SHA256_RE: re.Pattern[str] = re.compile(r"^[0-9a-f]{64}$")
_CONTROL_CHARS_RE: re.Pattern[str] = re.compile(r"[\x00-\x1f\x7f]")

_EXPLICIT_AFFIRMATIVE_TOKENS: frozenset[str] = frozenset(
    {"si", "sí", "s", "yes", "y", "aprobar", "confirmar"}
)
_NONCE_AFFIRMATIVE_VERBS: frozenset[str] = frozenset(
    {"aprobar", "confirmar", "si", "sí", "yes"}
)
_EXPLICIT_NEGATIVE_TOKENS: frozenset[str] = frozenset(
    {"no", "n", "rechazar", "denegar", "deny"}
)
_EXPLICIT_CANCEL_TOKENS: frozenset[str] = frozenset(
    {"cancelar", "cancel", "abortar", "abort"}
)

_UNSET: Any = object()

# Identificador efímero de sesión de proceso (N9.1 / Tarea 3 — F03):
# cambia en cada arranque de Python para invalidar aprobaciones sensibles N6 persistidas
# de procesos previos cuya clave HMAC efímera ya no existe.
PROCESS_APPROVAL_SESSION_ID: str = f"proc_{secrets.token_hex(16)}"


def get_process_approval_session_id() -> str:
    """Devuelve el identificador efímero de sesión de aprobación del proceso actual."""
    return PROCESS_APPROVAL_SESSION_ID


def _resolve_default_ttl_seconds() -> float:
    """Obtiene el TTL canónico desde `CHAIN_APPROVAL_TTL_SECONDS` con piso seguro de 1s."""
    raw = getattr(settings, "CHAIN_APPROVAL_TTL_SECONDS", 300)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
        return 300.0
    return float(max(1.0, float(raw)))


def _is_clean_identifier(value: Any, *, min_len: int = 1, allow_spaces: bool = False) -> bool:
    """Verifica que un identificador sea un `str` limpio, sin vacíos ni caracteres de control."""
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if len(stripped) < min_len or value != stripped:
        return False
    if _CONTROL_CHARS_RE.search(value):
        return False
    if not allow_spaces and any(ch.isspace() for ch in value):
        return False
    return True


def _is_valid_positive_duration(value: Any) -> bool:
    """Valida una duración finita estrictamente positiva excluyendo `bool`."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    fval = float(value)
    return math.isfinite(fval) and fval > 0.0


def _is_valid_timestamp(value: Any) -> bool:
    """Valida una marca temporal monotónica finita excluyendo `bool`."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _canonicalize_for_fingerprint(value: Any, *, _depth: int = 0) -> Any:
    """Normaliza recursivamente estructuras de parámetros a tipos JSON deterministas.

    Rechaza objetos arbitrarios, flotantes `NaN`/`Inf` o estructuras excesivamente profundas
    para evitar colisiones silenciosas o firmas ambiguas.
    """
    if _depth > 32:
        raise ValueError("Estructura de parámetros excede la profundidad máxima permitida.")
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Valores flotantes no finitos (NaN/Inf) no son válidos en firmas de aprobación.")
        return value
    if isinstance(value, Enum):
        return _canonicalize_for_fingerprint(value.value, _depth=_depth + 1)
    if isinstance(value, Mapping):
        normalized_map: dict[str, Any] = {}
        for raw_k, raw_v in value.items():
            if not isinstance(raw_k, str):
                raise ValueError("Las claves de parámetros en firmas de aprobación deben ser strings.")
            normalized_map[raw_k] = _canonicalize_for_fingerprint(raw_v, _depth=_depth + 1)
        return normalized_map
    if isinstance(value, (list, tuple)):
        return [_canonicalize_for_fingerprint(item, _depth=_depth + 1) for item in value]
    if isinstance(value, (set, frozenset)):
        canon_items = [_canonicalize_for_fingerprint(item, _depth=_depth + 1) for item in value]
        return sorted(
            canon_items,
            key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
        )
    raise ValueError(
        f"Tipo no serializable de forma determinista para firma de aprobación: {type(value).__name__}"
    )


def compute_parameters_fingerprint(payload: Any) -> str:
    """Calcula el hash SHA-256 hexadecimal canónico sobre parámetros/operaciones normalizados."""
    canonical_obj = _canonicalize_for_fingerprint(payload)
    serialized = json.dumps(
        canonical_obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _sanitize_single_line(text: Any, *, max_len: int = 240) -> str:
    """Redacta secretos, elimina caracteres de control y acota longitud para salida de consola."""
    redacted = str(redact_secrets(str(text or "")))
    cleaned = _CONTROL_CHARS_RE.sub(" ", redacted)
    collapsed = " ".join(cleaned.split())
    if len(collapsed) > max_len:
        return collapsed[: max_len - 3] + "..."
    return collapsed


def _format_redacted_params(params: Any, *, max_len: int = 320) -> str:
    """Serializa parámetros aplicando redacción estructural de secretos antes de mostrarlos."""
    safe_struct = redact_secrets(params)
    try:
        rendered = json.dumps(safe_struct, ensure_ascii=False, sort_keys=True)
    except Exception:
        rendered = str(redact_secrets(str(params)))
    cleaned = _CONTROL_CHARS_RE.sub(" ", rendered)
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


class ApprovalDecisionStatus(str, Enum):
    """Taxonomía explícita de resultados de decisión humana (`Default: DENY`)."""

    APPROVED = "approved"
    DENIED = "denied"
    NO_RESPONSE = "no_response"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    CHANNEL_UNAVAILABLE = "channel_unavailable"
    INVALID_REQUEST = "invalid_request"
    CHANNEL_ERROR = "channel_error"


class ApprovalTargetKind(str, Enum):
    """Tipo de objetivo al que queda vinculada una solicitud y decisión humana."""

    N6_GOAL_TASKS = "n6_goal_tasks"
    N5_CHANGE_PLAN = "n5_change_plan"
    RUNTIME_OPERATION = "runtime_operation"


class ApprovalRequestLifecycleState(str, Enum):
    """Estados internos del ciclo de vida de una solicitud registrada en `ApprovalCoordinator`."""

    PENDING = "pending"
    DECIDED = "decided"
    CONSUMED = "consumed"
    REVOKED = "revoked"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


def normalize_console_response(
    raw_response: Optional[str],
    *,
    expected_nonce: Optional[str] = None,
    require_nonce: bool = False,
) -> tuple[ApprovalDecisionStatus, str, bool]:
    """Normaliza de forma conservadora la entrada cruda de consola.

    Retorna `(status, reason, ambiguous_input)`.
    Nunca interpreta vacío, frases con condiciones, dudas ni texto desconocido como aprobación.
    Cuando `require_nonce=True` (p. ej. tras un timeout previo o lectura inconclusa en el flujo),
    rechaza respuestas afirmativas simples (`sí`, `s`, `aprobar`) y exige correlación explícita
    mediante `<verbo> <expected_nonce>` para impedir que una respuesta tardía apruebe otra solicitud.
    """
    if raw_response is None:
        return (
            ApprovalDecisionStatus.NO_RESPONSE,
            "Entrada nula o cerrada sin confirmación explícita.",
            False,
        )
    if not isinstance(raw_response, str):
        return (
            ApprovalDecisionStatus.INVALID_REQUEST,
            "Respuesta de consola con tipo de dato inválido.",
            False,
        )
    stripped = raw_response.strip()
    if not stripped:
        return (
            ApprovalDecisionStatus.NO_RESPONSE,
            "Entrada vacía; la ausencia de respuesta nunca aprueba.",
            False,
        )

    lowered = stripped.lower()
    if lowered in _EXPLICIT_CANCEL_TOKENS:
        return (
            ApprovalDecisionStatus.CANCELLED,
            "Solicitud cancelada explícitamente por el usuario.",
            False,
        )
    if lowered in _EXPLICIT_NEGATIVE_TOKENS:
        return (
            ApprovalDecisionStatus.DENIED,
            "Operación rechazada explícitamente por el usuario.",
            False,
        )

    # Confirmación explícita correlacionada con el código nonce único de la solicitud activa
    # (ej. `aprobar a1b2c3d4`, `confirmar a1b2c3d4` o `sí a1b2c3d4`), rechazando otros códigos.
    parts = lowered.split()
    if len(parts) == 2 and parts[0] in _NONCE_AFFIRMATIVE_VERBS:
        if expected_nonce and _is_clean_identifier(expected_nonce, min_len=4):
            if hmac.compare_digest(parts[1], expected_nonce.lower()):
                return (
                    ApprovalDecisionStatus.APPROVED,
                    "Confirmación humana explícita con código de solicitud verificada.",
                    False,
                )
            return (
                ApprovalDecisionStatus.DENIED,
                "El código de confirmación no coincide con la solicitud activa.",
                True,
            )
        return (
            ApprovalDecisionStatus.DENIED,
            "No existe un código nonce válido en la solicitud activa para verificar la confirmación.",
            True,
        )

    if lowered in _EXPLICIT_AFFIRMATIVE_TOKENS:
        if require_nonce:
            hint = f" ('aprobar {expected_nonce}')" if expected_nonce else ""
            return (
                ApprovalDecisionStatus.DENIED,
                f"Respuesta afirmativa simple rechazada por seguridad tras timeout previo; "
                f"confirme explícitamente con el código de la solicitud activa{hint}.",
                True,
            )
        return (
            ApprovalDecisionStatus.APPROVED,
            "Confirmación humana explícita recibida en consola.",
            False,
        )

    return (
        ApprovalDecisionStatus.DENIED,
        "Respuesta ambigua o no reconocida; rechazada por defecto (Default: DENY).",
        True,
    )


@dataclass(frozen=True)
class ApprovalTargetBinding:
    """Vínculo inmutable y verificable entre una decisión humana y una operación concreta."""

    target_kind: ApprovalTargetKind
    plan_id: str
    target_hash: str
    parameters_fingerprint: str
    goal_id: Optional[str] = None
    execution_id: Optional[str] = None
    task_ids: tuple[str, ...] = ()
    operation_ids: tuple[str, ...] = ()
    execution_channel: str = ""
    risk_level: str = "sensitive_operation"

    def validate(self) -> tuple[bool, str]:
        """Valida integridad estructural del vínculo antes de aceptar o consumir la solicitud."""
        if not isinstance(self.target_kind, ApprovalTargetKind):
            return False, "Tipo de objetivo de aprobación inválido."
        if not _is_clean_identifier(self.plan_id, min_len=1):
            return False, "plan_id ausente, vacío o con formato inválido."
        if not _is_clean_identifier(self.target_hash, min_len=16):
            return False, "target_hash ausente, vacío o demasiado corto."
        if not isinstance(self.parameters_fingerprint, str) or not _HEX_SHA256_RE.match(
            self.parameters_fingerprint
        ):
            return False, "parameters_fingerprint debe ser un hash SHA-256 hexadecimal válido."

        if self.goal_id is not None and not _is_clean_identifier(self.goal_id, min_len=1):
            return False, "goal_id inválido en vínculo de aprobación."
        if self.execution_id is not None and not _is_clean_identifier(self.execution_id, min_len=1):
            return False, "execution_id inválido en vínculo de aprobación."

        if not isinstance(self.task_ids, tuple) or any(
            not _is_clean_identifier(tid, min_len=1) for tid in self.task_ids
        ):
            return False, "task_ids contiene identificadores inválidos o no es una tupla."
        if len(set(self.task_ids)) != len(self.task_ids):
            return False, "task_ids contiene identificadores duplicados."

        if not isinstance(self.operation_ids, tuple) or any(
            not _is_clean_identifier(oid, min_len=1) for oid in self.operation_ids
        ):
            return False, "operation_ids contiene identificadores inválidos o no es una tupla."
        if len(set(self.operation_ids)) != len(self.operation_ids):
            return False, "operation_ids contiene identificadores duplicados."

        if self.target_kind == ApprovalTargetKind.N6_GOAL_TASKS and not self.task_ids:
            return False, "Una solicitud N6_GOAL_TASKS requiere al menos un task_id vinculado."
        if self.target_kind == ApprovalTargetKind.N5_CHANGE_PLAN:
            if not self.operation_ids:
                return False, "Una solicitud N5_CHANGE_PLAN requiere al menos un operation_id vinculado."
            if not self.execution_id:
                return False, "Una solicitud N5_CHANGE_PLAN requiere execution_id vinculado."

        if not isinstance(self.execution_channel, str) or _CONTROL_CHARS_RE.search(self.execution_channel):
            return False, "execution_channel inválido en vínculo de aprobación."
        if not _is_clean_identifier(self.risk_level, min_len=1):
            return False, "risk_level inválido en vínculo de aprobación."
        return True, ""

    def canonical_tuple(self) -> tuple[Any, ...]:
        """Tupla determinista utilizada en el cálculo de etiquetas criptográficas internas."""
        return (
            self.target_kind.value if isinstance(self.target_kind, ApprovalTargetKind) else str(self.target_kind),
            self.plan_id,
            self.goal_id or "",
            self.execution_id or "",
            self.task_ids,
            self.operation_ids,
            self.target_hash,
            self.parameters_fingerprint,
            self.execution_channel,
            self.risk_level,
        )

    def matches(self, other: "ApprovalTargetBinding") -> tuple[bool, str]:
        """Compara estrictamente dos vínculos detectando cualquier cambio de plan, tarea, hash o parámetros."""
        if not isinstance(other, ApprovalTargetBinding):
            return False, "El vínculo esperado no es una instancia válida de ApprovalTargetBinding."
        ok_self, reason_self = self.validate()
        if not ok_self:
            return False, f"Vínculo registrado inválido: {reason_self}"
        ok_other, reason_other = other.validate()
        if not ok_other:
            return False, f"Vínculo actual de la operación inválido: {reason_other}"

        if self.target_kind != other.target_kind:
            return False, "El tipo de objetivo (target_kind) no coincide."
        if self.plan_id != other.plan_id:
            return False, f"La decisión pertenece a otro plan ('{self.plan_id}' != '{other.plan_id}')."
        if self.goal_id != other.goal_id:
            return False, "El identificador de objetivo (goal_id) no coincide."
        if self.execution_id != other.execution_id:
            return False, "El identificador de ejecución (execution_id) no coincide."
        if self.task_ids != other.task_ids:
            return False, "Las tareas vinculadas (task_ids) no coinciden con la operación solicitada."
        if self.operation_ids != other.operation_ids:
            return False, "Las operaciones vinculadas (operation_ids) no coinciden con la selección actual."
        if self.execution_channel != other.execution_channel:
            return False, "El contexto/canal de ejecución (execution_channel) cambió."
        if self.risk_level != other.risk_level:
            return False, "La clasificación de riesgo (risk_level) cambió."
        if not hmac.compare_digest(self.target_hash, other.target_hash):
            return False, "El hash de integridad del plan/operación cambió después de la solicitud."
        if not hmac.compare_digest(self.parameters_fingerprint, other.parameters_fingerprint):
            return False, "Los parámetros o el alcance de la operación fueron modificados."
        return True, ""


@dataclass(frozen=True)
class ApprovalItemPreview:
    """Resumen legible y sanitizado de una tarea u operación incluida en la solicitud."""

    item_id: str
    title: str
    operation_name: str
    risk_level: str
    scope_detail: str = ""
    redacted_params: str = "{}"

    def validate(self) -> tuple[bool, str]:
        if not _is_clean_identifier(self.item_id, min_len=1):
            return False, "ApprovalItemPreview.item_id inválido."
        if not isinstance(self.title, str) or not self.title.strip():
            return False, "ApprovalItemPreview.title vacío o inválido."
        if not isinstance(self.operation_name, str) or not self.operation_name.strip():
            return False, "ApprovalItemPreview.operation_name vacío o inválido."
        if not _is_clean_identifier(self.risk_level, min_len=1):
            return False, "ApprovalItemPreview.risk_level inválido."
        if not isinstance(self.scope_detail, str) or not isinstance(self.redacted_params, str):
            return False, "ApprovalItemPreview contiene campos textuales inválidos."
        return True, ""


@dataclass(frozen=True)
class ApprovalRequest:
    """Solicitud inmutable presentada a un `ApprovalChannel` para recoger una decisión humana."""

    request_id: str
    prompt_nonce: str
    binding: ApprovalTargetBinding
    summary: str
    items: tuple[ApprovalItemPreview, ...] = ()
    created_at_monotonic: float = field(default_factory=time.monotonic)
    ttl_seconds: float = field(default_factory=_resolve_default_ttl_seconds)
    prompt_timeout_seconds: Optional[float] = None

    def validate(self) -> tuple[bool, str]:
        """Valida de forma cerrada todos los campos de la solicitud antes de interactuar con el canal."""
        if not _is_clean_identifier(self.request_id, min_len=6):
            return False, "request_id ausente, vacío o con formato inválido."
        if not _is_clean_identifier(self.prompt_nonce, min_len=4):
            return False, "prompt_nonce ausente, vacío o con formato inválido."
        if not isinstance(self.binding, ApprovalTargetBinding):
            return False, "binding ausente o de tipo inválido."
        ok_bind, bind_reason = self.binding.validate()
        if not ok_bind:
            return False, bind_reason
        if not isinstance(self.summary, str) or not self.summary.strip():
            return False, "summary vacío o inválido en solicitud de aprobación."
        if not isinstance(self.items, tuple):
            return False, "items debe ser una tupla inmutable de ApprovalItemPreview."
        for item in self.items:
            if not isinstance(item, ApprovalItemPreview):
                return False, "Elemento inválido en ApprovalRequest.items."
            ok_item, item_reason = item.validate()
            if not ok_item:
                return False, item_reason
        if not _is_valid_timestamp(self.created_at_monotonic):
            return False, "created_at_monotonic inválido."
        if not _is_valid_positive_duration(self.ttl_seconds):
            return False, "ttl_seconds debe ser un número finito estrictamente positivo."
        if self.prompt_timeout_seconds is not None and not _is_valid_positive_duration(
            self.prompt_timeout_seconds
        ):
            return False, "prompt_timeout_seconds debe ser un número finito estrictamente positivo."
        return True, ""

    @staticmethod
    def build_n6_binding(
        plan: Any,
        tasks: Sequence[Any],
        *,
        execution_channel: str = "n6_goal_supervisor",
    ) -> ApprovalTargetBinding:
        """Construye el vínculo canónico para un conjunto de tareas sensibles de un `GoalPlan` N6."""
        if plan is None or not hasattr(plan, "compute_plan_hash") or not hasattr(plan, "verify_integrity"):
            raise ValueError("Se requiere una instancia válida de GoalPlan para vincular aprobación N6.")
        if not tasks or isinstance(tasks, (str, bytes)):
            raise ValueError("Se requiere al menos una subtarea sensible para vincular aprobación N6.")
        if not plan.verify_integrity():
            raise ValueError(
                f"Integridad estructural comprometida en el plan '{getattr(plan, 'plan_id', '?')}'; "
                "no se puede emitir ni validar una solicitud de aprobación."
            )

        live_hash = str(plan.compute_plan_hash() or "").strip()
        plan_hash_field = str(getattr(plan, "plan_hash", "") or "").strip()
        if not live_hash or (plan_hash_field and not hmac.compare_digest(live_hash, plan_hash_field)):
            raise ValueError("El hash vigente del plan N6 es inconsistente o está vacío.")

        goal_obj = getattr(plan, "goal", None)
        goal_id = str(getattr(goal_obj, "goal_id", "") or "").strip() or None
        plan_id = str(getattr(plan, "plan_id", "") or "").strip()

        task_ids: list[str] = []
        canonical_tasks_payload: list[dict[str, Any]] = []
        for task in tasks:
            tid = str(getattr(task, "task_id", "") or "").strip()
            if not tid:
                raise ValueError("Subtarea N6 sin task_id válido en solicitud de aprobación.")
            task_ids.append(tid)
            risk_obj = getattr(task, "risk_category", "sensitive_operation")
            risk_val = risk_obj.value if isinstance(risk_obj, Enum) else str(risk_obj)
            raw_meta = dict(getattr(task, "metadata", None) or {})
            canonical_tasks_payload.append(
                {
                    "task_id": tid,
                    "title": str(getattr(task, "title", "") or ""),
                    "skill_name": getattr(task, "skill_name", None),
                    "risk_category": risk_val,
                    "requires_approval": bool(getattr(task, "requires_approval", True)),
                    "depends_on": list(getattr(task, "depends_on", ()) or ()),
                    "skill_params": dict(getattr(task, "skill_params", None) or {}),
                    "target_app": raw_meta.get("target_app"),
                    "file_path": raw_meta.get("file_path"),
                }
            )

        goal_ctx = getattr(goal_obj, "context", None)
        goal_target_app = getattr(goal_ctx, "target_app", None) if goal_ctx is not None else None
        fingerprint = compute_parameters_fingerprint(
            {
                "plan_id": plan_id,
                "goal_id": goal_id,
                "goal_target_app": goal_target_app,
                "tasks": canonical_tasks_payload,
            }
        )
        return ApprovalTargetBinding(
            target_kind=ApprovalTargetKind.N6_GOAL_TASKS,
            plan_id=plan_id,
            goal_id=goal_id,
            target_hash=live_hash,
            parameters_fingerprint=fingerprint,
            task_ids=tuple(task_ids),
            execution_channel=execution_channel,
            risk_level="sensitive_operation",
        )

    @classmethod
    def for_n6_tasks(
        cls,
        plan: Any,
        tasks: Sequence[Any],
        *,
        ttl_seconds: Optional[float] = None,
        prompt_timeout_seconds: Optional[float] = None,
        execution_channel: str = "n6_goal_supervisor",
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> "ApprovalRequest":
        """Crea una solicitud de aprobación explícita vinculada a subtareas sensibles de N6."""
        binding = cls.build_n6_binding(plan, tasks, execution_channel=execution_channel)
        goal_obj = getattr(plan, "goal", None)
        goal_ctx = getattr(goal_obj, "context", None)
        goal_ctx_app = getattr(goal_ctx, "target_app", None) if goal_ctx is not None else None
        previews: list[ApprovalItemPreview] = []
        for task in tasks:
            risk_obj = getattr(task, "risk_category", "sensitive_operation")
            risk_val = (
                risk_obj.value if isinstance(risk_obj, Enum) else str(risk_obj or "sensitive_operation")
            ).strip()
            skill_label = str(getattr(task, "skill_name", None) or "operacion_interna").strip()
            raw_params = dict(getattr(task, "skill_params", None) or {})
            raw_meta = dict(getattr(task, "metadata", None) or {})

            # F02: La vista previa muestra fielmente destino/ruta y aplicación efectivos
            # (incluyendo `task.metadata["target_app"]` y `task.metadata["file_path"]`) con redacción de secretos.
            scope_parts: list[str] = [f"plan={binding.plan_id}"]
            eff_app = raw_meta.get("target_app") or raw_params.get("game_or_app_name") or goal_ctx_app
            if eff_app is not None and str(eff_app).strip():
                clean_app = _sanitize_single_line(str(eff_app), max_len=80)
                if clean_app:
                    scope_parts.append(f"app={clean_app}")
            eff_path = (
                raw_meta.get("file_path")
                or raw_params.get("file_path")
                or raw_params.get("output_path")
            )
            if eff_path is not None and str(eff_path).strip():
                clean_path = _sanitize_single_line(str(eff_path), max_len=160)
                if clean_path:
                    scope_parts.append(f"ruta={clean_path}")

            previews.append(
                ApprovalItemPreview(
                    item_id=str(getattr(task, "task_id", "")).strip(),
                    title=_sanitize_single_line(getattr(task, "title", "Tarea sensible"), max_len=160)
                    or "Tarea sensible",
                    operation_name=_sanitize_single_line(skill_label, max_len=80) or "skill",
                    risk_level=risk_val or "sensitive_operation",
                    scope_detail=", ".join(scope_parts),
                    redacted_params=_format_redacted_params(raw_params),
                )
            )
        goal_summary = _sanitize_single_line(
            getattr(goal_obj, "interpreted_summary", None)
            or getattr(goal_obj, "raw_input", None)
            or f"Ejecución supervisada del plan {binding.plan_id}",
            max_len=200,
        )
        effective_ttl = (
            float(ttl_seconds) if ttl_seconds is not None else _resolve_default_ttl_seconds()
        )
        return cls(
            request_id=f"req_n6_{secrets.token_hex(12)}",
            prompt_nonce=secrets.token_hex(4),
            binding=binding,
            summary=f"[N6] {goal_summary}",
            items=tuple(previews),
            created_at_monotonic=float(clock_fn()),
            ttl_seconds=effective_ttl,
            prompt_timeout_seconds=prompt_timeout_seconds,
        )

    @staticmethod
    def build_n5_binding(
        change_plan: Any,
        *,
        approval_hash: str,
        selected_operation_ids: Optional[Sequence[str]] = None,
        execution_channel: str = "governed_n5_chain",
    ) -> ApprovalTargetBinding:
        """Construye el vínculo canónico para un `ChangePlan` gobernado por N5."""
        if change_plan is None or not hasattr(change_plan, "approval_hash"):
            raise ValueError("Se requiere una instancia válida de ChangePlan para vincular aprobación N5.")
        operations = list(getattr(change_plan, "operations", ()) or ())
        if not operations:
            raise ValueError("ChangePlan sin operaciones no admite solicitud de aprobación N5.")

        live_hash = str(change_plan.approval_hash() or "").strip()
        expected_hash = str(approval_hash or "").strip()
        if not live_hash or not expected_hash or not hmac.compare_digest(live_hash, expected_hash):
            raise ValueError("El approval_hash proporcionado no coincide con el contenido actual del ChangePlan.")

        known_ids = {str(getattr(op, "id", "")).strip() for op in operations}
        if selected_operation_ids is None:
            normalized_ids = tuple(str(getattr(op, "id", "")).strip() for op in operations)
        else:
            if isinstance(selected_operation_ids, (str, bytes)) or not isinstance(
                selected_operation_ids, Sequence
            ):
                raise ValueError("selected_operation_ids debe ser una secuencia de IDs de operación.")
            cleaned_sel = [str(item).strip() if isinstance(item, str) else "" for item in selected_operation_ids]
            if not cleaned_sel or any(not item for item in cleaned_sel) or len(set(cleaned_sel)) != len(cleaned_sel):
                raise ValueError("selected_operation_ids está vacía o contiene IDs vacíos/duplicados.")
            if set(cleaned_sel) - known_ids:
                raise ValueError("selected_operation_ids contiene IDs ajenos al ChangePlan.")
            wanted = set(cleaned_sel)
            normalized_ids = tuple(
                str(getattr(op, "id", "")).strip()
                for op in operations
                if str(getattr(op, "id", "")).strip() in wanted
            )

        selected_set = set(normalized_ids)
        ops_payload: list[dict[str, Any]] = []
        for op in operations:
            op_id = str(getattr(op, "id", "")).strip()
            if op_id not in selected_set:
                continue
            ops_payload.append(
                {
                    "id": op_id,
                    "operation_type": str(getattr(op, "operation_type", "modify") or "modify"),
                    "file_path": str(getattr(op, "file_path", "") or ""),
                    "section": getattr(op, "section", None),
                    "key": str(getattr(op, "key", "") or ""),
                    "expected_current_value": getattr(op, "expected_current_value", None),
                    "proposed_value": getattr(op, "proposed_value", None),
                    "risk_level": str(getattr(op, "risk_level", "medium") or "medium"),
                    "depends_on": list(getattr(op, "depends_on", ()) or ()),
                }
            )

        plan_id = str(getattr(change_plan, "plan_id", "") or "").strip()
        execution_id = str(getattr(change_plan, "execution_id", "") or "").strip()
        fingerprint = compute_parameters_fingerprint(
            {
                "plan_id": plan_id,
                "execution_id": execution_id,
                "application_name": str(getattr(change_plan, "application_name", "") or ""),
                "selected_operations": ops_payload,
            }
        )
        return ApprovalTargetBinding(
            target_kind=ApprovalTargetKind.N5_CHANGE_PLAN,
            plan_id=plan_id,
            execution_id=execution_id,
            target_hash=live_hash,
            parameters_fingerprint=fingerprint,
            operation_ids=normalized_ids,
            execution_channel=execution_channel,
            risk_level="sensitive_operation",
        )

    @classmethod
    def for_n5_change_plan(
        cls,
        change_plan: Any,
        *,
        approval_hash: str,
        selected_operation_ids: Optional[Sequence[str]] = None,
        ttl_seconds: Optional[float] = None,
        prompt_timeout_seconds: Optional[float] = None,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> "ApprovalRequest":
        """Crea una solicitud de aprobación explícita vinculada a un `ChangePlan` gobernado por N5."""
        binding = cls.build_n5_binding(
            change_plan,
            approval_hash=approval_hash,
            selected_operation_ids=selected_operation_ids,
        )
        selected_set = set(binding.operation_ids)
        previews: list[ApprovalItemPreview] = []
        for op in getattr(change_plan, "operations", ()) or ():
            op_id = str(getattr(op, "id", "")).strip()
            if op_id not in selected_set:
                continue
            section_txt = getattr(op, "section", None)
            key_txt = str(getattr(op, "key", "") or "")
            key_qualified = f"[{section_txt}] {key_txt}" if section_txt else key_txt
            risk_raw = str(getattr(op, "risk_level", "medium") or "medium").strip() or "medium"
            raw_op_type = str(getattr(op, "operation_type", None) or "modify").strip()
            clean_op_type = (
                _sanitize_single_line(raw_op_type, max_len=40).replace(" ", "_").lower() or "modify"
            )
            previews.append(
                ApprovalItemPreview(
                    item_id=op_id,
                    title=_sanitize_single_line(
                        getattr(op, "justification", None) or f"Modificar {key_qualified}",
                        max_len=160,
                    )
                    or f"Modificar {op_id}",
                    operation_name=f"file_editor:{clean_op_type}",
                    risk_level=_sanitize_single_line(risk_raw, max_len=40).replace(" ", "_") or "medium",
                    scope_detail=_sanitize_single_line(getattr(op, "file_path", ""), max_len=180),
                    redacted_params=_format_redacted_params(
                        {
                            "key": key_qualified,
                            "current": getattr(op, "expected_current_value", None),
                            "proposed": getattr(op, "proposed_value", None),
                        }
                    ),
                )
            )

        app_name = _sanitize_single_line(
            getattr(change_plan, "application_name", None) or "Sistema",
            max_len=100,
        )
        effective_ttl = (
            float(ttl_seconds) if ttl_seconds is not None else _resolve_default_ttl_seconds()
        )
        return cls(
            request_id=f"req_n5_{secrets.token_hex(12)}",
            prompt_nonce=secrets.token_hex(4),
            binding=binding,
            summary=f"[N5] Plan de cambio transaccional '{binding.plan_id}' ({app_name})",
            items=tuple(previews),
            created_at_monotonic=float(clock_fn()),
            ttl_seconds=effective_ttl,
            prompt_timeout_seconds=prompt_timeout_seconds,
        )

    @staticmethod
    def build_runtime_tool_binding(
        *,
        proposal_id: str,
        session_id: str,
        tool_id: str,
        target_hash: str,
        normalized_params: Mapping[str, Any],
        execution_channel: str = "direct_skill",
        risk_level: str = "sensitive_operation",
    ) -> ApprovalTargetBinding:
        """Construye el vínculo criptográfico canónico para una propuesta `PreparedToolDispatch`."""
        if not _is_clean_identifier(proposal_id, min_len=6):
            raise ValueError("proposal_id inválido para vincular aprobación de herramienta runtime.")
        if not _is_clean_identifier(session_id, min_len=6):
            raise ValueError("session_id inválido para vincular aprobación de herramienta runtime.")
        if not _is_clean_identifier(tool_id, min_len=1):
            raise ValueError("tool_id inválido para vincular aprobación de herramienta runtime.")
        if not _is_clean_identifier(target_hash, min_len=16):
            raise ValueError("target_hash inválido para vincular aprobación de herramienta runtime.")
        if not isinstance(normalized_params, Mapping):
            raise ValueError("normalized_params debe ser un mapeo válido.")

        fingerprint = compute_parameters_fingerprint(
            {
                "proposal_id": proposal_id,
                "session_id": session_id,
                "tool_id": tool_id,
                "execution_channel": execution_channel,
                "risk_level": risk_level,
                "parameters": dict(normalized_params),
            }
        )
        return ApprovalTargetBinding(
            target_kind=ApprovalTargetKind.RUNTIME_OPERATION,
            plan_id=proposal_id,
            execution_id=session_id,
            target_hash=target_hash,
            parameters_fingerprint=fingerprint,
            operation_ids=(tool_id,),
            execution_channel=execution_channel,
            risk_level=risk_level,
        )

    @classmethod
    def for_runtime_tool(
        cls,
        *,
        proposal_id: str,
        session_id: str,
        tool_id: str,
        skill_class_name: str,
        target_hash: str,
        normalized_params: Mapping[str, Any],
        execution_channel: str = "direct_skill",
        risk_level: str = "sensitive_operation",
        mutability_scope: str = "system_state",
        ttl_seconds: Optional[float] = None,
        prompt_timeout_seconds: Optional[float] = None,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> "ApprovalRequest":
        """Crea una solicitud de aprobación explícita vinculada a una herramienta directa gobernada."""
        binding = cls.build_runtime_tool_binding(
            proposal_id=proposal_id,
            session_id=session_id,
            tool_id=tool_id,
            target_hash=target_hash,
            normalized_params=normalized_params,
            execution_channel=execution_channel,
            risk_level=risk_level,
        )
        clean_tool = _sanitize_single_line(tool_id, max_len=64) or "tool"
        clean_cls = _sanitize_single_line(skill_class_name, max_len=80) or "Skill"
        clean_mut = _sanitize_single_line(mutability_scope, max_len=40) or "system_state"
        preview = ApprovalItemPreview(
            item_id=clean_tool,
            title=f"Ejecutar herramienta '{clean_tool}' ({clean_cls})",
            operation_name=f"{execution_channel}:{clean_tool}",
            risk_level=binding.risk_level,
            scope_detail=f"sesion={session_id}, mutabilidad={clean_mut}",
            redacted_params=_format_redacted_params(dict(normalized_params)),
        )
        effective_ttl = (
            float(ttl_seconds) if ttl_seconds is not None else _resolve_default_ttl_seconds()
        )
        return cls(
            request_id=f"req_rt_{secrets.token_hex(12)}",
            prompt_nonce=secrets.token_hex(4),
            binding=binding,
            summary=f"[Runtime] Ejecutar habilidad '{clean_tool}' ({clean_cls})",
            items=(preview,),
            created_at_monotonic=float(clock_fn()),
            ttl_seconds=effective_ttl,
            prompt_timeout_seconds=prompt_timeout_seconds,
        )


@dataclass(frozen=True)
class ApprovalDecision:
    """Resultado inmutable de una solicitud de decisión humana recogida por un `ApprovalChannel`.

    Nota de seguridad:
    `approved == True` significa únicamente que el humano expresó confirmación explícita dentro
    del canal para el `binding` adjunto. NO equivale a autorización N5 ni permite omitir
    `ApprovalCoordinator.validate_and_consume()`, `PolicyEngine` o `ChainOrchestrator`.
    """

    decision_id: str
    request_id: str
    status: ApprovalDecisionStatus
    approved: bool
    binding: Optional[ApprovalTargetBinding]
    channel_name: str
    decided_at_monotonic: float
    expires_at_monotonic: float
    reason: str = ""
    ambiguous_input: bool = False
    verification_tag: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.status, ApprovalDecisionStatus):
            raise ValueError("ApprovalDecision.status debe ser un ApprovalDecisionStatus válido.")
        if not isinstance(self.approved, bool):
            raise ValueError("ApprovalDecision.approved debe ser estrictamente booleano.")
        if not isinstance(self.ambiguous_input, bool):
            raise ValueError("ApprovalDecision.ambiguous_input debe ser estrictamente booleano.")
        if not _is_valid_timestamp(self.decided_at_monotonic) or not _is_valid_timestamp(
            self.expires_at_monotonic
        ):
            raise ValueError("Marcas temporales inválidas en ApprovalDecision.")
        if not isinstance(self.channel_name, str) or not self.channel_name.strip():
            raise ValueError("ApprovalDecision.channel_name no puede estar vacío.")

        if self.approved:
            if self.status != ApprovalDecisionStatus.APPROVED:
                raise ValueError(
                    "Invariante fail-closed violada: approved=True requiere status=APPROVED."
                )
            if not _is_clean_identifier(self.decision_id, min_len=6) or not _is_clean_identifier(
                self.request_id, min_len=6
            ):
                raise ValueError(
                    "Invariante fail-closed violada: approved=True requiere decision_id y request_id válidos."
                )
            if not isinstance(self.binding, ApprovalTargetBinding):
                raise ValueError(
                    "Invariante fail-closed violada: approved=True requiere un ApprovalTargetBinding válido."
                )
            ok_bind, reason_bind = self.binding.validate()
            if not ok_bind:
                raise ValueError(
                    f"Invariante fail-closed violada en binding de decisión aprobada: {reason_bind}"
                )
            if not _is_clean_identifier(self.verification_tag, min_len=32):
                raise ValueError(
                    "Invariante fail-closed violada: decisión aprobada sin etiqueta de verificación interna."
                )
        elif self.status == ApprovalDecisionStatus.APPROVED:
            raise ValueError(
                "Invariante fail-closed violada: status=APPROVED no es coherente con approved=False."
            )


@dataclass
class _RequestLifecycleRecord:
    """Registro mutable interno protegido por `ApprovalCoordinator._lock`."""

    request: ApprovalRequest
    expires_at: float
    state: ApprovalRequestLifecycleState = ApprovalRequestLifecycleState.PENDING
    decision_id: Optional[str] = None
    decision_status: Optional[ApprovalDecisionStatus] = None
    channel_name: str = ""
    verification_tag: str = ""
    consumed: bool = False
    consumed_at: Optional[float] = None
    revoked: bool = False
    revoked_reason: str = ""


class ApprovalCoordinator:
    """Coordinador thread-safe de solicitudes activas, TTL, revocación y consumo único.

    Garantías:
    - Ninguna respuesta afirmativa sin solicitud `PENDING` activa produce aprobación.
    - Respuestas duplicadas o tardías tras timeout se rechazan sin alterar ni revivir solicitudes.
    - Solicitudes simultáneas quedan aisladas por `request_id` bajo `threading.RLock`.
    - `validate_and_consume()` verifica integridad HMAC interna, vigencia TTL (nunca extendida),
      ausencia de revocación, consumo único atómico y coincidencia exacta con el estado vivo
      de la operación (`expected_binding`) para cerrar ventanas TOCTOU.
    """

    _MAX_TERMINAL_RECORDS: int = 2048

    def __init__(self, *, clock_fn: Callable[[], float] = time.monotonic) -> None:
        self._clock_fn: Callable[[], float] = clock_fn
        self._lock: threading.RLock = threading.RLock()
        self._hmac_key: bytes = secrets.token_bytes(32)
        self._records: dict[str, _RequestLifecycleRecord] = {}

    @property
    def clock_fn(self) -> Callable[[], float]:
        return self._clock_fn

    def _now(self) -> float:
        now_val = self._clock_fn()
        if not _is_valid_timestamp(now_val):
            raise RuntimeError("Reloj monotónico del coordinador devolvió un valor inválido.")
        return float(now_val)

    def _compute_tag(
        self,
        *,
        decision_id: str,
        request_id: str,
        status: ApprovalDecisionStatus,
        approved: bool,
        channel_name: str,
        expires_at: float,
        binding: ApprovalTargetBinding,
    ) -> str:
        payload = json.dumps(
            [
                decision_id,
                request_id,
                status.value,
                approved,
                channel_name,
                f"{expires_at:.9f}",
                list(binding.canonical_tuple()),
            ],
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return hmac.new(self._hmac_key, payload, hashlib.sha256).hexdigest()

    def _prune_terminal_locked(self, now: float) -> None:
        if len(self._records) <= self._MAX_TERMINAL_RECORDS:
            return
        removable = [
            req_id
            for req_id, rec in self._records.items()
            if rec.state
            in {
                ApprovalRequestLifecycleState.CONSUMED,
                ApprovalRequestLifecycleState.REVOKED,
                ApprovalRequestLifecycleState.CANCELLED,
                ApprovalRequestLifecycleState.EXPIRED,
            }
            and now > rec.expires_at
        ]
        for req_id in removable[: len(self._records) - (self._MAX_TERMINAL_RECORDS // 2)]:
            self._records.pop(req_id, None)

    def _build_rejected_decision(
        self,
        *,
        request_id: str,
        binding: Optional[ApprovalTargetBinding],
        status: ApprovalDecisionStatus,
        channel_name: str,
        reason: str,
        now: float,
        expires_at: Optional[float] = None,
        ambiguous_input: bool = False,
    ) -> ApprovalDecision:
        if status == ApprovalDecisionStatus.APPROVED:
            status = ApprovalDecisionStatus.INVALID_REQUEST
        safe_req_id = (
            request_id
            if _is_clean_identifier(request_id, min_len=1)
            else "req_invalid_unregistered"
        )
        safe_channel = (channel_name or "unknown").strip() or "unknown"
        return ApprovalDecision(
            decision_id=f"dec_rej_{secrets.token_hex(10)}",
            request_id=safe_req_id,
            status=status,
            approved=False,
            binding=binding if isinstance(binding, ApprovalTargetBinding) else None,
            channel_name=safe_channel,
            decided_at_monotonic=now,
            expires_at_monotonic=float(expires_at if expires_at is not None else now),
            reason=_sanitize_single_line(reason, max_len=240),
            ambiguous_input=bool(ambiguous_input),
            verification_tag="",
        )

    def open_request(
        self,
        request: Any,
        *,
        channel_name: str = "unknown",
    ) -> tuple[bool, Optional[ApprovalDecision]]:
        """Valida y registra una solicitud como `PENDING` con TTL fijo no prorrogable."""
        now = self._now()
        if not isinstance(request, ApprovalRequest):
            return (
                False,
                self._build_rejected_decision(
                    request_id="req_invalid_type",
                    binding=None,
                    status=ApprovalDecisionStatus.INVALID_REQUEST,
                    channel_name=channel_name,
                    reason="La solicitud proporcionada no es una instancia válida de ApprovalRequest.",
                    now=now,
                ),
            )

        is_valid, err_reason = request.validate()
        if not is_valid:
            return (
                False,
                self._build_rejected_decision(
                    request_id=request.request_id,
                    binding=request.binding if isinstance(request.binding, ApprovalTargetBinding) else None,
                    status=ApprovalDecisionStatus.INVALID_REQUEST,
                    channel_name=channel_name,
                    reason=f"Solicitud de aprobación inválida o manipulada: {err_reason}",
                    now=now,
                ),
            )

        expires_at = float(request.created_at_monotonic) + float(request.ttl_seconds)
        with self._lock:
            self._prune_terminal_locked(now)
            if request.request_id in self._records:
                return (
                    False,
                    self._build_rejected_decision(
                        request_id=request.request_id,
                        binding=request.binding,
                        status=ApprovalDecisionStatus.INVALID_REQUEST,
                        channel_name=channel_name,
                        reason=f"Identificador de solicitud duplicado ('{request.request_id}').",
                        now=now,
                        expires_at=expires_at,
                    ),
                )
            if now > expires_at:
                self._records[request.request_id] = _RequestLifecycleRecord(
                    request=request,
                    expires_at=expires_at,
                    state=ApprovalRequestLifecycleState.EXPIRED,
                    decision_status=ApprovalDecisionStatus.TIMEOUT,
                    channel_name=channel_name,
                )
                return (
                    False,
                    self._build_rejected_decision(
                        request_id=request.request_id,
                        binding=request.binding,
                        status=ApprovalDecisionStatus.TIMEOUT,
                        channel_name=channel_name,
                        reason="La solicitud de aprobación ya expiró antes de poder presentarse.",
                        now=now,
                        expires_at=expires_at,
                    ),
                )

            self._records[request.request_id] = _RequestLifecycleRecord(
                request=request,
                expires_at=expires_at,
                state=ApprovalRequestLifecycleState.PENDING,
                channel_name=channel_name,
            )
            return True, None

    def resolve_request(
        self,
        request_id: str,
        *,
        status: ApprovalDecisionStatus,
        channel_name: str,
        reason: str = "",
        ambiguous_input: bool = False,
    ) -> ApprovalDecision:
        """Registra la respuesta para una solicitud `PENDING` activa; rechaza huérfanas, tardías o duplicadas."""
        now = self._now()
        safe_channel = (channel_name or "unknown").strip() or "unknown"
        if not isinstance(status, ApprovalDecisionStatus):
            return self._build_rejected_decision(
                request_id=str(request_id or ""),
                binding=None,
                status=ApprovalDecisionStatus.INVALID_REQUEST,
                channel_name=safe_channel,
                reason="Estado de decisión inválido reportado por el canal.",
                now=now,
            )

        with self._lock:
            if not _is_clean_identifier(request_id, min_len=6):
                return self._build_rejected_decision(
                    request_id=str(request_id or ""),
                    binding=None,
                    status=ApprovalDecisionStatus.INVALID_REQUEST,
                    channel_name=safe_channel,
                    reason="Respuesta recibida sin identificador de solicitud válido.",
                    now=now,
                )

            record = self._records.get(request_id)
            if record is None:
                return self._build_rejected_decision(
                    request_id=request_id,
                    binding=None,
                    status=ApprovalDecisionStatus.INVALID_REQUEST,
                    channel_name=safe_channel,
                    reason="Respuesta recibida sin solicitud de aprobación activa registrada.",
                    now=now,
                )

            if record.revoked or record.state == ApprovalRequestLifecycleState.REVOKED:
                return self._build_rejected_decision(
                    request_id=request_id,
                    binding=record.request.binding,
                    status=ApprovalDecisionStatus.DENIED,
                    channel_name=safe_channel,
                    reason=record.revoked_reason or "La solicitud fue revocada antes de resolverse.",
                    now=now,
                    expires_at=record.expires_at,
                )

            if record.state == ApprovalRequestLifecycleState.CANCELLED:
                return self._build_rejected_decision(
                    request_id=request_id,
                    binding=record.request.binding,
                    status=ApprovalDecisionStatus.CANCELLED,
                    channel_name=safe_channel,
                    reason="La solicitud ya había sido cancelada previamente.",
                    now=now,
                    expires_at=record.expires_at,
                )

            if record.state == ApprovalRequestLifecycleState.EXPIRED:
                return self._build_rejected_decision(
                    request_id=request_id,
                    binding=record.request.binding,
                    status=ApprovalDecisionStatus.TIMEOUT,
                    channel_name=safe_channel,
                    reason="Respuesta tardía descartada: la solicitud ya había expirado por timeout.",
                    now=now,
                    expires_at=record.expires_at,
                )

            if record.state != ApprovalRequestLifecycleState.PENDING:
                return self._build_rejected_decision(
                    request_id=request_id,
                    binding=record.request.binding,
                    status=ApprovalDecisionStatus.INVALID_REQUEST,
                    channel_name=safe_channel,
                    reason="Respuesta duplicada rechazada: la solicitud ya fue resuelta previamente.",
                    now=now,
                    expires_at=record.expires_at,
                )

            if now > record.expires_at:
                record.state = ApprovalRequestLifecycleState.EXPIRED
                record.decision_status = ApprovalDecisionStatus.TIMEOUT
                return self._build_rejected_decision(
                    request_id=request_id,
                    binding=record.request.binding,
                    status=ApprovalDecisionStatus.TIMEOUT,
                    channel_name=safe_channel,
                    reason="Tiempo de vigencia agotado (TTL/timeout); respuesta tardía rechazada.",
                    now=now,
                    expires_at=record.expires_at,
                )

            if status != ApprovalDecisionStatus.APPROVED:
                if status == ApprovalDecisionStatus.CANCELLED:
                    record.state = ApprovalRequestLifecycleState.CANCELLED
                elif status == ApprovalDecisionStatus.TIMEOUT:
                    record.state = ApprovalRequestLifecycleState.EXPIRED
                else:
                    record.state = ApprovalRequestLifecycleState.DECIDED
                record.decision_status = status
                record.channel_name = safe_channel
                return self._build_rejected_decision(
                    request_id=request_id,
                    binding=record.request.binding,
                    status=status,
                    channel_name=safe_channel,
                    reason=reason or f"Solicitud no aprobada ({status.value}).",
                    now=now,
                    expires_at=record.expires_at,
                    ambiguous_input=ambiguous_input,
                )

            decision_id = f"dec_{secrets.token_hex(12)}"
            tag = self._compute_tag(
                decision_id=decision_id,
                request_id=request_id,
                status=ApprovalDecisionStatus.APPROVED,
                approved=True,
                channel_name=safe_channel,
                expires_at=record.expires_at,
                binding=record.request.binding,
            )
            record.state = ApprovalRequestLifecycleState.DECIDED
            record.decision_id = decision_id
            record.decision_status = ApprovalDecisionStatus.APPROVED
            record.channel_name = safe_channel
            record.verification_tag = tag
            return ApprovalDecision(
                decision_id=decision_id,
                request_id=request_id,
                status=ApprovalDecisionStatus.APPROVED,
                approved=True,
                binding=record.request.binding,
                channel_name=safe_channel,
                decided_at_monotonic=now,
                expires_at_monotonic=record.expires_at,
                reason=_sanitize_single_line(
                    reason or "Confirmación humana explícita registrada.",
                    max_len=240,
                ),
                ambiguous_input=False,
                verification_tag=tag,
            )

    def validate_and_consume(
        self,
        decision: Any,
        *,
        expected_binding: ApprovalTargetBinding,
    ) -> tuple[bool, str]:
        """Valida criptográfica y contextualmente una decisión aprobada y la consume atómicamente (uso único)."""
        if not isinstance(decision, ApprovalDecision):
            return False, "El objeto de decisión no es una instancia válida de ApprovalDecision."
        if not isinstance(expected_binding, ApprovalTargetBinding):
            return False, "Se requiere un ApprovalTargetBinding esperado válido para consumir una decisión."
        ok_exp, exp_reason = expected_binding.validate()
        if not ok_exp:
            return False, f"Vínculo esperado inválido: {exp_reason}"

        if not decision.approved or decision.status != ApprovalDecisionStatus.APPROVED:
            return (
                False,
                f"La decisión no representa una aprobación válida (estado={decision.status.value}).",
            )

        now = self._now()
        with self._lock:
            record = self._records.get(decision.request_id)
            if record is None:
                return (
                    False,
                    "Decisión desconocida o sin solicitud activa emitida por este coordinador.",
                )

            if record.revoked or record.state == ApprovalRequestLifecycleState.REVOKED:
                return (
                    False,
                    record.revoked_reason or "La decisión de aprobación fue revocada y no puede utilizarse.",
                )

            if record.state == ApprovalRequestLifecycleState.CANCELLED:
                return False, "La solicitud asociada a la decisión fue cancelada."

            if record.consumed or record.state == ApprovalRequestLifecycleState.CONSUMED:
                return (
                    False,
                    "La decisión de aprobación ya fue consumida previamente (prohibido replay).",
                )

            if (
                record.state == ApprovalRequestLifecycleState.EXPIRED
                or now > record.expires_at
                or now > float(decision.expires_at_monotonic)
            ):
                record.state = ApprovalRequestLifecycleState.EXPIRED
                return False, "La decisión de aprobación expiró (TTL vencido)."

            if (
                record.state != ApprovalRequestLifecycleState.DECIDED
                or record.decision_status != ApprovalDecisionStatus.APPROVED
                or not record.decision_id
                or not record.verification_tag
            ):
                return False, "La solicitud no posee una aprobación activa pendiente de consumo."

            # Verificación de integridad de metadatos y etiqueta HMAC interna contra manipulación post-emisión.
            if (
                decision.decision_id != record.decision_id
                or decision.channel_name != record.channel_name
                or float(decision.expires_at_monotonic) != float(record.expires_at)
                or decision.binding is None
                or not _is_clean_identifier(decision.verification_tag, min_len=32)
            ):
                record.revoked = True
                record.state = ApprovalRequestLifecycleState.REVOKED
                record.revoked_reason = "Metadatos de aprobación inconsistentes o manipulados."
                return False, record.revoked_reason

            expected_tag = self._compute_tag(
                decision_id=record.decision_id,
                request_id=record.request.request_id,
                status=ApprovalDecisionStatus.APPROVED,
                approved=True,
                channel_name=record.channel_name,
                expires_at=record.expires_at,
                binding=decision.binding,
            )
            if not hmac.compare_digest(
                decision.verification_tag, record.verification_tag
            ) or not hmac.compare_digest(decision.verification_tag, expected_tag):
                record.revoked = True
                record.state = ApprovalRequestLifecycleState.REVOKED
                record.revoked_reason = "Firma interna de integridad de la decisión inválida o manipulada."
                return False, record.revoked_reason

            # Verificación contra el estado vivo actual de la operación/plan (protección TOCTOU).
            ok_req_match, req_mismatch = record.request.binding.matches(expected_binding)
            ok_dec_match, dec_mismatch = decision.binding.matches(expected_binding)
            if not ok_req_match or not ok_dec_match:
                mismatch_detail = req_mismatch or dec_mismatch
                record.revoked = True
                record.state = ApprovalRequestLifecycleState.REVOKED
                record.revoked_reason = (
                    f"Aprobación invalidada por cambio de contexto u operación: {mismatch_detail}"
                )
                return False, record.revoked_reason

            record.consumed = True
            record.consumed_at = now
            record.state = ApprovalRequestLifecycleState.CONSUMED
            return True, "Decisión humana explícita verificada y consumida (uso único)."

    def cancel_request(self, request_id: str, *, reason: str = "Solicitud cancelada.") -> bool:
        """Cancela únicamente la solicitud `PENDING` indicada sin afectar otras solicitudes simultáneas."""
        if not _is_clean_identifier(request_id, min_len=1):
            return False
        with self._lock:
            record = self._records.get(request_id)
            if record is None or record.state != ApprovalRequestLifecycleState.PENDING:
                return False
            record.state = ApprovalRequestLifecycleState.CANCELLED
            record.revoked_reason = _sanitize_single_line(reason, max_len=200)
            return True

    def revoke(self, identifier: str, *, reason: str = "Decisión revocada explícitamente.") -> bool:
        """Revoca una solicitud o decisión no consumida por `request_id` o `decision_id`."""
        if not _is_clean_identifier(identifier, min_len=1):
            return False
        clean_reason = _sanitize_single_line(reason, max_len=200) or "Decisión revocada."
        with self._lock:
            target = self._records.get(identifier)
            if target is None:
                for rec in self._records.values():
                    if rec.decision_id == identifier:
                        target = rec
                        break
            if target is None or target.consumed or target.state == ApprovalRequestLifecycleState.CONSUMED:
                return False
            target.revoked = True
            target.revoked_reason = clean_reason
            target.state = ApprovalRequestLifecycleState.REVOKED
            return True

    def revoke_for_plan(self, plan_id: str, *, reason: str = "Plan modificado o invalidado.") -> int:
        """Revoca todas las solicitudes/decisiones no consumidas asociadas a `plan_id`."""
        if not _is_clean_identifier(plan_id, min_len=1):
            return 0
        clean_reason = _sanitize_single_line(reason, max_len=200) or "Plan modificado."
        revoked_count = 0
        with self._lock:
            for rec in self._records.values():
                if rec.request.binding.plan_id != plan_id:
                    continue
                if rec.consumed or rec.state in {
                    ApprovalRequestLifecycleState.CONSUMED,
                    ApprovalRequestLifecycleState.REVOKED,
                }:
                    continue
                rec.revoked = True
                rec.revoked_reason = clean_reason
                rec.state = ApprovalRequestLifecycleState.REVOKED
                revoked_count += 1
        return revoked_count

    def get_request_state(self, request_id: str) -> Optional[ApprovalRequestLifecycleState]:
        """Consulta de diagnóstico thread-safe del estado actual de una solicitud."""
        if not _is_clean_identifier(request_id, min_len=1):
            return None
        now = self._now()
        with self._lock:
            rec = self._records.get(request_id)
            if rec is None:
                return None
            if (
                rec.state in {ApprovalRequestLifecycleState.PENDING, ApprovalRequestLifecycleState.DECIDED}
                and now > rec.expires_at
            ):
                rec.state = ApprovalRequestLifecycleState.EXPIRED
            return rec.state


class ApprovalChannel(ABC):
    """Contrato abstracto desacoplado para recoger decisiones humanas explícitas (`Default: DENY`).

    Subclases concretas implementan únicamente la presentación y captura cruda en
    `_collect_human_response(request, timeout_seconds)`. El registro de solicitud activa,
    normalización de fallos y consumo único pasan obligatoriamente por `ApprovalCoordinator`.
    """

    def __init__(
        self,
        *,
        coordinator: Optional[ApprovalCoordinator] = None,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if coordinator is not None and not isinstance(coordinator, ApprovalCoordinator):
            raise TypeError("coordinator debe ser una instancia válida de ApprovalCoordinator.")
        self._coordinator: ApprovalCoordinator = coordinator or ApprovalCoordinator(clock_fn=clock_fn)

    @property
    @abstractmethod
    def channel_name(self) -> str:
        """Identificador estable del canal (ej. `'console'`, `'voice'`, `'unavailable'`)."""

    @property
    @abstractmethod
    def is_interactive(self) -> bool:
        """Indica si el canal dispone de interacción fiable para recoger confirmación humana."""

    @property
    def coordinator(self) -> ApprovalCoordinator:
        return self._coordinator

    def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        """Presenta `request` al usuario y devuelve un `ApprovalDecision` fail-closed."""
        opened, early_rejection = self._coordinator.open_request(
            request,
            channel_name=self.channel_name,
        )
        if not opened:
            assert early_rejection is not None
            return early_rejection

        try:
            now = self._coordinator.clock_fn()
            remaining_ttl = (float(request.created_at_monotonic) + float(request.ttl_seconds)) - float(now)
            if remaining_ttl <= 0.0:
                return self._coordinator.resolve_request(
                    request.request_id,
                    status=ApprovalDecisionStatus.TIMEOUT,
                    channel_name=self.channel_name,
                    reason="Solicitud expirada antes de iniciar lectura en el canal.",
                )

            effective_timeout = remaining_ttl
            if request.prompt_timeout_seconds is not None:
                effective_timeout = min(effective_timeout, float(request.prompt_timeout_seconds))

            status, reason, is_ambiguous = self._collect_human_response(
                request,
                timeout_seconds=effective_timeout,
            )
            return self._coordinator.resolve_request(
                request.request_id,
                status=status,
                channel_name=self.channel_name,
                reason=reason,
                ambiguous_input=is_ambiguous,
            )
        except (EOFError, KeyboardInterrupt):
            return self._coordinator.resolve_request(
                request.request_id,
                status=ApprovalDecisionStatus.CANCELLED,
                channel_name=self.channel_name,
                reason="Entrada interrumpida (EOF/KeyboardInterrupt); operación denegada.",
            )
        except Exception as err:
            safe_err = _sanitize_single_line(str(err) or type(err).__name__, max_len=180)
            return self._coordinator.resolve_request(
                request.request_id,
                status=ApprovalDecisionStatus.CHANNEL_ERROR,
                channel_name=self.channel_name,
                reason=f"Error interno en canal de aprobación '{self.channel_name}': {safe_err}",
            )

    def consume_decision(
        self,
        decision: ApprovalDecision,
        *,
        expected_binding: ApprovalTargetBinding,
    ) -> tuple[bool, str]:
        """Valida y consume atómicamente una decisión humana frente al vínculo vivo esperado."""
        return self._coordinator.validate_and_consume(
            decision,
            expected_binding=expected_binding,
        )

    def revoke_decision(
        self,
        identifier: str,
        *,
        reason: str = "Decisión revocada explícitamente.",
    ) -> bool:
        """Revoca una solicitud o decisión asociada a este canal."""
        return self._coordinator.revoke(identifier, reason=reason)

    def revoke_plan_decisions(
        self,
        plan_id: str,
        *,
        reason: str = "Plan modificado o cancelado.",
    ) -> int:
        """Revoca todas las decisiones pendientes/emitidas para un `plan_id`."""
        return self._coordinator.revoke_for_plan(plan_id, reason=reason)

    def cancel_pending_request(
        self,
        request_id: str,
        *,
        reason: str = "Solicitud cancelada.",
    ) -> bool:
        """Cancela una solicitud activa pendiente sin afectar otras solicitudes."""
        return self._coordinator.cancel_request(request_id, reason=reason)

    @abstractmethod
    def _collect_human_response(
        self,
        request: ApprovalRequest,
        *,
        timeout_seconds: float,
    ) -> tuple[ApprovalDecisionStatus, str, bool]:
        """Implementación específica del canal; devuelve `(status, reason, ambiguous_input)`."""


@dataclass
class _ConsoleReadWaiter:
    """Ticket exclusivo asociado a la única solicitud que aguarda la próxima línea de consola."""

    request_id: str
    prompt_nonce: str
    require_nonce: bool
    completed: bool = False
    raw_value: Any = None
    error: Optional[BaseException] = None
    from_tainted_read: bool = False


class _ConsoleStreamEngine:
    """Propietario único y serializado de un flujo `input_fn` (N9.1 / Tarea 3 — F01).

    Invariantes garantizadas:
    - Jamás existe más de un hilo lector activo (`0` o `1`) sobre el mismo `input_fn`,
      incluso después de múltiples timeouts consecutivos o clonaciones del canal.
    - Ninguna solicitud expirada o cancelada puede robar respuestas de solicitudes posteriores:
      al expirar se desacopla inmediatamente su ticket (`_active_waiter = None`).
    - Si una lectura física queda pendiente tras un timeout (o ocurrió cualquier timeout previo
      en el flujo), se activa modo de correlación estricta (`_post_timeout_nonce_required=True`):
      las respuestas afirmativas simples sin nonce (`sí`, `s`, `aprobar`) se rechazan fail-closed
      y solo puede aprobar el código `prompt_nonce` único, vigente y no retirado de la nueva solicitud.
    """

    def __init__(self, input_fn: Callable[[str], str]) -> None:
        self._input_fn: Callable[[str], str] = input_fn
        self._request_lock: threading.Lock = threading.Lock()
        self._cond: threading.Condition = threading.Condition(threading.Lock())
        self._worker: Optional[threading.Thread] = None
        self._in_flight_read: bool = False
        self._tainted_in_flight: bool = False
        self._post_timeout_nonce_required: bool = False
        self._pending_prompt: Optional[str] = None
        self._active_waiter: Optional[_ConsoleReadWaiter] = None
        self._retired_nonces: set[str] = set()
        self._closed: bool = False

    @property
    def input_fn(self) -> Callable[[str], str]:
        return self._input_fn

    @property
    def is_closed(self) -> bool:
        with self._cond:
            return self._closed

    @property
    def active_reader_count(self) -> int:
        with self._cond:
            return 1 if (self._worker is not None and self._worker.is_alive()) else 0

    @property
    def has_pending_read(self) -> bool:
        with self._cond:
            return bool(self._in_flight_read or self._pending_prompt is not None)

    @property
    def requires_nonce_confirmation(self) -> bool:
        with self._cond:
            return bool(self._post_timeout_nonce_required or self._in_flight_read)

    def snapshot_retired_nonces(self) -> set[str]:
        """Devuelve copia thread-safe de los códigos `prompt_nonce` ya retirados/expirados."""
        with self._cond:
            return set(self._retired_nonces)

    def seed_retired_nonces(self, nonces: Iterable[str]) -> None:
        """Incorpora códigos `prompt_nonce` retirados previamente al clonar hacia otro flujo."""
        with self._cond:
            for item in nonces:
                if isinstance(item, str) and item.strip():
                    self._retired_nonces.add(item.strip().lower())

    def close(self) -> None:
        """Cierra de forma determinista el motor del flujo despertando cualquier espera activa."""
        with self._cond:
            self._closed = True
            self._pending_prompt = None
            if self._in_flight_read:
                self._tainted_in_flight = True
            self._post_timeout_nonce_required = True
            self._cond.notify_all()

    def _worker_loop(self) -> None:
        while True:
            with self._cond:
                while not self._closed and self._pending_prompt is None:
                    self._cond.wait()
                if self._closed and self._pending_prompt is None:
                    self._worker = None
                    return
                prompt_to_read = self._pending_prompt
                self._pending_prompt = None
                self._in_flight_read = True

            raw_val: Any = None
            read_err: Optional[BaseException] = None
            try:
                raw_val = self._input_fn(prompt_to_read or "")
            except BaseException as exc:  # Captura EOFError, KeyboardInterrupt y fallos de E/S.
                read_err = exc

            with self._cond:
                was_tainted = self._tainted_in_flight
                self._in_flight_read = False
                self._tainted_in_flight = False
                waiter = self._active_waiter
                self._active_waiter = None
                if waiter is not None:
                    waiter.raw_value = raw_val
                    waiter.error = read_err
                    waiter.from_tainted_read = was_tainted
                    waiter.completed = True
                # Si `waiter is None`, la respuesta llegó cuando ninguna solicitud aguardaba
                # (p. ej. respuesta tardía de una solicitud expirada): se descarta sin contaminar.
                self._cond.notify_all()
                if self._closed:
                    self._worker = None
                    return

    def collect_response(
        self,
        request: ApprovalRequest,
        *,
        coordinator: ApprovalCoordinator,
        output_fn: Callable[[str], None],
        formatted_lines: Sequence[str],
        effective_timeout: float,
        force_require_nonce: bool = False,
        channel_closed_fn: Callable[[], bool] = lambda: False,
    ) -> tuple[ApprovalDecisionStatus, str, bool]:
        """Serializa presentación y lectura sobre el único propietario del flujo `input_fn`."""
        nonce_key = request.prompt_nonce.lower()
        if self.is_closed or channel_closed_fn():
            with self._cond:
                self._retired_nonces.add(nonce_key)
            return (
                ApprovalDecisionStatus.CHANNEL_UNAVAILABLE,
                "Canal de aprobación en consola cerrado; operación denegada.",
                False,
            )

        lock_acquired = self._request_lock.acquire(timeout=effective_timeout)
        if not lock_acquired:
            with self._cond:
                self._post_timeout_nonce_required = True
                self._retired_nonces.add(nonce_key)
            return (
                ApprovalDecisionStatus.TIMEOUT,
                "Tiempo de espera agotado aguardando turno exclusivo del canal de consola.",
                False,
            )

        try:
            if self.is_closed or channel_closed_fn():
                with self._cond:
                    self._retired_nonces.add(nonce_key)
                return (
                    ApprovalDecisionStatus.CHANNEL_UNAVAILABLE,
                    "Canal de aprobación en consola cerrado; operación denegada.",
                    False,
                )

            current_state = coordinator.get_request_state(request.request_id)
            if current_state == ApprovalRequestLifecycleState.CANCELLED:
                with self._cond:
                    self._retired_nonces.add(nonce_key)
                return (
                    ApprovalDecisionStatus.CANCELLED,
                    "Solicitud cancelada antes de presentar el prompt en consola.",
                    False,
                )
            if current_state == ApprovalRequestLifecycleState.REVOKED:
                with self._cond:
                    self._retired_nonces.add(nonce_key)
                return (
                    ApprovalDecisionStatus.DENIED,
                    "Solicitud revocada antes de presentar el prompt en consola.",
                    False,
                )
            if current_state == ApprovalRequestLifecycleState.EXPIRED:
                with self._cond:
                    self._retired_nonces.add(nonce_key)
                return (
                    ApprovalDecisionStatus.TIMEOUT,
                    "Solicitud expirada antes de presentar el prompt en consola.",
                    False,
                )

            started_clock = float(coordinator.clock_fn())
            deadline_clock = float(request.created_at_monotonic) + float(request.ttl_seconds)
            remaining_ttl_now = deadline_clock - started_clock
            if remaining_ttl_now <= 0.0:
                with self._cond:
                    self._retired_nonces.add(nonce_key)
                return (
                    ApprovalDecisionStatus.TIMEOUT,
                    "Solicitud expirada por TTL antes de leer respuesta en consola.",
                    False,
                )
            budget_clock = min(effective_timeout, remaining_ttl_now)
            remaining_after_wait = budget_clock

            # Breve ventana de drenaje: si una lectura expirada previa acaba de desbloquearse
            # justo antes de abrir esta solicitud, dejamos que el lector único descarte el valor huérfano.
            with self._cond:
                if self._in_flight_read and self._active_waiter is None and not self._closed:
                    grace = min(0.005, remaining_after_wait * 0.1)
                    if grace > 0.0:
                        t0 = time.monotonic()
                        self._cond.wait(timeout=grace)
                        elapsed_grace = max(0.0, time.monotonic() - t0)
                        remaining_after_wait = max(0.0005, remaining_after_wait - elapsed_grace)

                if self._closed or channel_closed_fn():
                    self._retired_nonces.add(nonce_key)
                    return (
                        ApprovalDecisionStatus.CHANNEL_UNAVAILABLE,
                        "Canal de aprobación en consola cerrado; operación denegada.",
                        False,
                    )
                nonce_was_retired = nonce_key in self._retired_nonces
                attaching_to_in_flight = self._in_flight_read
                must_require_nonce = bool(
                    force_require_nonce or self._post_timeout_nonce_required or attaching_to_in_flight
                )

            if must_require_nonce:
                prompt_text = (
                    f"[Correlación estricta] ¿Confirmas autorizar la solicitud {request.prompt_nonce} "
                    f"(plan {request.binding.plan_id})? Escriba 'aprobar {request.prompt_nonce}' "
                    f"o [no/cancelar] > "
                )
            else:
                prompt_text = (
                    f"¿Confirmas explícitamente autorizar la solicitud {request.prompt_nonce} "
                    f"(plan {request.binding.plan_id})? [si/no/cancelar o 'aprobar {request.prompt_nonce}'] > "
                )

            for line in formatted_lines:
                output_fn(line)

            with self._cond:
                if self._closed or channel_closed_fn():
                    self._retired_nonces.add(nonce_key)
                    return (
                        ApprovalDecisionStatus.CHANNEL_UNAVAILABLE,
                        "Canal de aprobación en consola cerrado; operación denegada.",
                        False,
                    )
                attached_existing_read = self._in_flight_read
                must_require_nonce = bool(
                    force_require_nonce or self._post_timeout_nonce_required or attached_existing_read
                )
                waiter = _ConsoleReadWaiter(
                    request_id=request.request_id,
                    prompt_nonce=request.prompt_nonce,
                    require_nonce=must_require_nonce,
                )
                # Registramos el waiter ANTES de emitir `prompt_text` para eliminar cualquier
                # ventana de carrera si el lector único despierta inmediatamente tras mostrarse el prompt.
                self._active_waiter = waiter
                if not attached_existing_read:
                    if self._worker is None or not self._worker.is_alive():
                        self._worker = threading.Thread(
                            target=self._worker_loop,
                            name=f"approval-console-reader-{id(self):x}",
                            daemon=True,
                        )
                        self._worker.start()
                    self._pending_prompt = prompt_text
                    self._cond.notify_all()

            if attached_existing_read:
                # No invocamos `_input_fn` por segunda vez porque el lector único continúa esperando
                # la línea física pendiente; emitimos el nuevo prompt por `output_fn` con su nonce único.
                try:
                    output_fn(prompt_text)
                except Exception:
                    with self._cond:
                        if self._active_waiter is waiter:
                            self._active_waiter = None
                        self._retired_nonces.add(nonce_key)
                    raise

            with self._cond:
                wait_deadline = time.monotonic() + remaining_after_wait
                closed_mid_read = False
                cancelled_mid_read = False
                revoked_mid_read = False
                while not waiter.completed:
                    if self._closed or channel_closed_fn():
                        closed_mid_read = True
                        break
                    live_state = coordinator.get_request_state(request.request_id)
                    if live_state == ApprovalRequestLifecycleState.CANCELLED:
                        cancelled_mid_read = True
                        break
                    if live_state == ApprovalRequestLifecycleState.REVOKED:
                        revoked_mid_read = True
                        break
                    rem = wait_deadline - time.monotonic()
                    if rem <= 0.0:
                        break
                    self._cond.wait(timeout=min(0.02, rem))

                if not waiter.completed:
                    if self._active_waiter is waiter:
                        self._active_waiter = None
                    self._pending_prompt = None
                    if self._in_flight_read:
                        self._tainted_in_flight = True
                    self._post_timeout_nonce_required = True
                    self._retired_nonces.add(nonce_key)
                    if closed_mid_read:
                        return (
                            ApprovalDecisionStatus.CHANNEL_UNAVAILABLE,
                            "Canal de aprobación en consola cerrado durante la espera; operación denegada.",
                            False,
                        )
                    if cancelled_mid_read:
                        return (
                            ApprovalDecisionStatus.CANCELLED,
                            "Solicitud cancelada durante la espera de confirmación en consola.",
                            False,
                        )
                    if revoked_mid_read:
                        return (
                            ApprovalDecisionStatus.DENIED,
                            "Solicitud revocada durante la espera de confirmación en consola.",
                            False,
                        )
                    return (
                        ApprovalDecisionStatus.TIMEOUT,
                        f"Tiempo de espera agotado ({remaining_after_wait:.2f}s) esperando confirmación en consola.",
                        False,
                    )

            ended_clock = float(coordinator.clock_fn())
            if (ended_clock - started_clock) > budget_clock or ended_clock > deadline_clock:
                with self._cond:
                    self._post_timeout_nonce_required = True
                    self._retired_nonces.add(nonce_key)
                return (
                    ApprovalDecisionStatus.TIMEOUT,
                    "Respuesta recibida fuera de la ventana de tiempo permitida (respuesta tardía).",
                    False,
                )

            if waiter.error is not None:
                err_obj = waiter.error
                with self._cond:
                    self._retired_nonces.add(nonce_key)
                if isinstance(err_obj, (EOFError, KeyboardInterrupt)):
                    return (
                        ApprovalDecisionStatus.CANCELLED,
                        "Confirmación cancelada por EOF o interrupción de teclado.",
                        False,
                    )
                if isinstance(err_obj, StopIteration):
                    return (
                        ApprovalDecisionStatus.NO_RESPONSE,
                        "Flujo de entrada agotado sin respuesta explícita.",
                        False,
                    )
                safe_detail = _sanitize_single_line(str(err_obj) or type(err_obj).__name__, max_len=160)
                return (
                    ApprovalDecisionStatus.CHANNEL_ERROR,
                    f"Fallo al leer entrada en consola: {safe_detail}",
                    False,
                )

            eff_require_nonce = bool(waiter.require_nonce or waiter.from_tainted_read)
            status, reason, is_ambiguous = normalize_console_response(
                waiter.raw_value,
                expected_nonce=request.prompt_nonce,
                require_nonce=eff_require_nonce,
            )
            if status == ApprovalDecisionStatus.APPROVED:
                raw_parts = str(waiter.raw_value).strip().lower().split()
                used_explicit_nonce = (
                    len(raw_parts) == 2 and raw_parts[0] in _NONCE_AFFIRMATIVE_VERBS
                )
                if used_explicit_nonce or eff_require_nonce:
                    with self._cond:
                        if nonce_was_retired or nonce_key in self._retired_nonces:
                            return (
                                ApprovalDecisionStatus.DENIED,
                                "El código de confirmación ya expiró, fue cancelado o fue utilizado previamente.",
                                True,
                            )
                        self._retired_nonces.add(nonce_key)
            return status, reason, is_ambiguous
        finally:
            self._request_lock.release()


def _same_callable(left: Any, right: Any) -> bool:
    """Compara identidad efectiva de callables (incluyendo métodos enlazados `obj.method`)."""
    if left is right:
        return True
    try:
        return bool(left == right)
    except Exception:
        return False


class ConsoleApprovalChannel(ApprovalChannel):
    """Canal interactivo inicial de consola con lector único exclusivo, redacción y timeout real."""

    def __init__(
        self,
        *,
        input_fn: Callable[[str], str] = input,
        output_fn: Callable[[str], None] = print,
        default_timeout_seconds: Optional[float] = None,
        require_nonce: bool = False,
        coordinator: Optional[ApprovalCoordinator] = None,
        clock_fn: Callable[[], float] = time.monotonic,
        _shared_stream_engine: Optional[_ConsoleStreamEngine] = None,
    ) -> None:
        super().__init__(coordinator=coordinator, clock_fn=clock_fn)
        if not callable(input_fn):
            raise TypeError("input_fn debe ser invocable.")
        if not callable(output_fn):
            raise TypeError("output_fn debe ser invocable.")
        if default_timeout_seconds is not None and not _is_valid_positive_duration(
            default_timeout_seconds
        ):
            raise ValueError("default_timeout_seconds debe ser un número finito estrictamente positivo.")
        if not isinstance(require_nonce, bool):
            raise TypeError("require_nonce debe ser booleano.")
        self._input_fn: Callable[[str], str] = input_fn
        self._output_fn: Callable[[str], None] = output_fn
        self._default_timeout_seconds: Optional[float] = (
            float(default_timeout_seconds) if default_timeout_seconds is not None else None
        )
        self._require_nonce: bool = require_nonce
        self._closed_local: bool = False
        if (
            isinstance(_shared_stream_engine, _ConsoleStreamEngine)
            and _same_callable(_shared_stream_engine.input_fn, input_fn)
        ):
            self._stream_engine: _ConsoleStreamEngine = _shared_stream_engine
        else:
            self._stream_engine = _ConsoleStreamEngine(input_fn)

    @property
    def channel_name(self) -> str:
        return "console"

    @property
    def is_interactive(self) -> bool:
        return not self.is_closed

    @property
    def input_fn(self) -> Callable[[str], str]:
        return self._input_fn

    @property
    def output_fn(self) -> Callable[[str], None]:
        return self._output_fn

    @property
    def default_timeout_seconds(self) -> Optional[float]:
        return self._default_timeout_seconds

    @property
    def is_closed(self) -> bool:
        return bool(self._closed_local or self._stream_engine.is_closed)

    @property
    def active_reader_count(self) -> int:
        """Cantidad de hilos lectores activos sobre el flujo de consola (`0` o `1`, nunca `> 1`)."""
        return self._stream_engine.active_reader_count

    @property
    def has_pending_read(self) -> bool:
        """Indica si existe una lectura física aún pendiente sobre `input_fn`."""
        return self._stream_engine.has_pending_read

    @property
    def requires_nonce_confirmation(self) -> bool:
        """Indica si el canal exige correlación estricta por `prompt_nonce` para aprobar."""
        return bool(self._require_nonce or self._stream_engine.requires_nonce_confirmation)

    def close(self) -> None:
        """Cierra el canal y su motor de flujo despertando de inmediato cualquier espera activa."""
        self._closed_local = True
        self._stream_engine.close()

    def clone(
        self,
        *,
        input_fn: Optional[Callable[[str], str]] = None,
        output_fn: Optional[Callable[[str], None]] = None,
        default_timeout_seconds: Any = _UNSET,
    ) -> "ConsoleApprovalChannel":
        """Clona el canal preservando timeout, coordinador y estado de aislamiento F01 (I01)."""
        eff_in = input_fn if input_fn is not None else self._input_fn
        eff_out = output_fn if output_fn is not None else self._output_fn
        eff_timeout = (
            self._default_timeout_seconds
            if default_timeout_seconds is _UNSET
            else default_timeout_seconds
        )
        shared_engine = self._stream_engine if _same_callable(eff_in, self._input_fn) else None
        cloned = ConsoleApprovalChannel(
            input_fn=eff_in,
            output_fn=eff_out,
            default_timeout_seconds=eff_timeout,
            require_nonce=self.requires_nonce_confirmation,
            coordinator=self._coordinator,
            clock_fn=self._coordinator.clock_fn,
            _shared_stream_engine=shared_engine,
        )
        if shared_engine is None:
            cloned._stream_engine.seed_retired_nonces(
                self._stream_engine.snapshot_retired_nonces()
            )
        if self.is_closed:
            cloned.close()
        return cloned

    def format_request_lines(self, request: ApprovalRequest) -> list[str]:
        """Construye las líneas legibles y sanitizadas para mostrar la operación concreta al usuario."""
        b = request.binding
        header_tag = (
            "[Autorización requerida — N5]"
            if b.target_kind == ApprovalTargetKind.N5_CHANGE_PLAN
            else (
                "[Autorización requerida — N6]"
                if b.target_kind == ApprovalTargetKind.N6_GOAL_TASKS
                else "[Autorización requerida — Runtime]"
            )
        )
        lines: list[str] = [
            f"\n{header_tag}",
            (
                f"Solicitud: {request.request_id} | Código: {request.prompt_nonce} | "
                f"Riesgo: {b.risk_level}"
            ),
            f"Resumen: {_sanitize_single_line(request.summary, max_len=220)}",
            (
                f"Plan: {b.plan_id} | Hash integridad: {b.target_hash[:16]}... | "
                f"Fingerprint params: {b.parameters_fingerprint[:16]}..."
            ),
        ]
        if b.goal_id:
            lines.append(f"Objetivo N6: {b.goal_id} | Subtareas: {', '.join(b.task_ids)}")
        if b.execution_id:
            lines.append(
                f"Ejecución N5: {b.execution_id} | Operaciones: {', '.join(b.operation_ids)}"
            )
        for item in request.items:
            scope_part = f" | alcance={_sanitize_single_line(item.scope_detail, max_len=260)}" if item.scope_detail else ""
            lines.append(
                f"  - [{item.item_id}] {_sanitize_single_line(item.title, max_len=140)} | "
                f"op={_sanitize_single_line(item.operation_name, max_len=80)} | "
                f"riesgo={item.risk_level}{scope_part} | "
                f"params={_sanitize_single_line(item.redacted_params, max_len=260)}"
            )
        return lines

    def _collect_human_response(
        self,
        request: ApprovalRequest,
        *,
        timeout_seconds: float,
    ) -> tuple[ApprovalDecisionStatus, str, bool]:
        if self.is_closed:
            return (
                ApprovalDecisionStatus.CHANNEL_UNAVAILABLE,
                "Canal de aprobación en consola cerrado; operación denegada.",
                False,
            )

        effective_timeout = float(timeout_seconds)
        if self._default_timeout_seconds is not None:
            effective_timeout = min(effective_timeout, self._default_timeout_seconds)
        if effective_timeout <= 0.0:
            return (
                ApprovalDecisionStatus.TIMEOUT,
                "Tiempo de espera agotado antes de solicitar confirmación en consola.",
                False,
            )

        formatted_lines = self.format_request_lines(request)
        return self._stream_engine.collect_response(
            request,
            coordinator=self._coordinator,
            output_fn=self._output_fn,
            formatted_lines=formatted_lines,
            effective_timeout=effective_timeout,
            force_require_nonce=self._require_nonce,
            channel_closed_fn=lambda: self._closed_local,
        )


class VoiceApprovalChannel(ApprovalChannel):
    """Canal conservador para modo voz (N9.1 / Tarea 3).

    Política de seguridad obligatoria:
    - NO importa ni carga `faster_whisper`, `sounddevice`, `openwakeword` ni `src.audio.*`.
    - NO acepta una transcripción cruda de STT como confirmación humana autenticada.
    - Incluso si un proveedor de transcripción devuelve `'sí'` o `'aprobar'`, rechaza de forma
      conservadora (`DENIED` / `CHANNEL_UNAVAILABLE`) hasta que exista un protocolo multimodal
      autenticado en fases posteriores.
    """

    def __init__(
        self,
        *,
        transcript_provider: Optional[Callable[[], Optional[str]]] = None,
        notify_fn: Optional[Callable[[str], None]] = None,
        coordinator: Optional[ApprovalCoordinator] = None,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(coordinator=coordinator, clock_fn=clock_fn)
        if transcript_provider is not None and not callable(transcript_provider):
            raise TypeError("transcript_provider debe ser invocable o None.")
        if notify_fn is not None and not callable(notify_fn):
            raise TypeError("notify_fn debe ser invocable o None.")
        self._transcript_provider: Optional[Callable[[], Optional[str]]] = transcript_provider
        self._notify_fn: Optional[Callable[[str], None]] = notify_fn

    @property
    def channel_name(self) -> str:
        return "voice"

    @property
    def is_interactive(self) -> bool:
        return False

    def _collect_human_response(
        self,
        request: ApprovalRequest,
        *,
        timeout_seconds: float,
    ) -> tuple[ApprovalDecisionStatus, str, bool]:
        if timeout_seconds <= 0.0:
            return (
                ApprovalDecisionStatus.TIMEOUT,
                "Tiempo de espera agotado en canal de voz.",
                False,
            )
        if self._notify_fn is not None:
            self._notify_fn(
                f"Operación sensible '{request.binding.plan_id}' retenida: "
                "el canal de voz no concede aprobaciones automáticas; confirme por consola interactiva."
            )
        if self._transcript_provider is not None:
            started = float(self._coordinator.clock_fn())
            raw_transcript = self._transcript_provider()
            elapsed = float(self._coordinator.clock_fn()) - started
            if elapsed > timeout_seconds:
                return (
                    ApprovalDecisionStatus.TIMEOUT,
                    "Tiempo de espera agotado esperando entrada en canal de voz.",
                    False,
                )
            if raw_transcript is None or not str(raw_transcript).strip():
                return (
                    ApprovalDecisionStatus.NO_RESPONSE,
                    "Sin respuesta hablada; el canal de voz aplica rechazo por defecto.",
                    False,
                )
            return (
                ApprovalDecisionStatus.DENIED,
                "Transcripción STT no autenticada: el canal de voz no está autorizado para aprobar operaciones sensibles.",
                True,
            )
        return (
            ApprovalDecisionStatus.CHANNEL_UNAVAILABLE,
            "Canal de voz sin mecanismo fiable de confirmación explícita autenticada (Default: DENY).",
            False,
        )


class UnavailableApprovalChannel(ApprovalChannel):
    """Canal fail-closed para contextos no interactivos, canales ausentes o configuraciones inválidas."""

    def __init__(
        self,
        *,
        reason: str = "No existe un canal interactivo fiable disponible para solicitar aprobación explícita.",
        channel_label: str = "unavailable",
        coordinator: Optional[ApprovalCoordinator] = None,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(coordinator=coordinator, clock_fn=clock_fn)
        self._reason: str = _sanitize_single_line(reason, max_len=220) or "Canal no disponible."
        self._channel_label: str = (
            channel_label.strip() if _is_clean_identifier(channel_label, min_len=1) else "unavailable"
        )

    @property
    def channel_name(self) -> str:
        return self._channel_label

    @property
    def is_interactive(self) -> bool:
        return False

    def _collect_human_response(
        self,
        request: ApprovalRequest,
        *,
        timeout_seconds: float,
    ) -> tuple[ApprovalDecisionStatus, str, bool]:
        if timeout_seconds <= 0.0:
            return (
                ApprovalDecisionStatus.TIMEOUT,
                "Solicitud expirada en canal no disponible.",
                False,
            )
        return (
            ApprovalDecisionStatus.CHANNEL_UNAVAILABLE,
            self._reason,
            False,
        )


def resolve_approval_channel(channel: Any) -> ApprovalChannel:
    """Garantiza un `ApprovalChannel` válido; degrada en fail-closed si es `None` o de tipo inválido."""
    if isinstance(channel, ApprovalChannel):
        return channel
    if channel is None:
        return UnavailableApprovalChannel(
            reason="Canal de aprobación no configurado (None); rechazo por defecto.",
            channel_label="missing_channel",
        )
    return UnavailableApprovalChannel(
        reason=f"Objeto de canal de aprobación inválido ({type(channel).__name__}); rechazo por defecto.",
        channel_label="invalid_channel",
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
    "PROCESS_APPROVAL_SESSION_ID",
    "UnavailableApprovalChannel",
    "VoiceApprovalChannel",
    "compute_parameters_fingerprint",
    "get_process_approval_session_id",
    "normalize_console_response",
    "resolve_approval_channel",
]
