"""
Contratos de disponibilidad del runtime (`RuntimeReadiness`) y recuperación de arranque
N5 -> N8 para PROYECTO J.A.R.V.I.S. (N9.1 — Tarea 1 y Tarea 2 / Bloque B3).

Principios de diseño:
1. N5 mantiene autoridad exclusiva sobre autorización y ejecución de operaciones mutables.
   Si N5 queda en `BLOCKED` (por `RECOVERY_FAILED` persistido, journal corrupto, estado ambiguo
   o inaccesibilidad del directorio), el runtime impide operaciones mutables en modo fail-closed
   mientras conserva conversación y diagnóstico de solo lectura.
2. En instalaciones limpias (sin `data/transactions/` ni `data/experiences.db`), la inspección
   de arranque NO crea directorios, locks ni bases de datos.
3. N8 sigue siendo consultivo y no confiable; un fallo de N8 bloquea únicamente las capacidades
   N8 afectadas sin bloquear N5 si las garantías transaccionales de N5 permanecen intactas.
4. En N9.1 / Tarea 2 (Bloque B3), la clasificación de mutabilidad de herramientas se delega en
   `ToolRegistry` (SSOT) sin tablas duplicadas locales: `ToolRegistry` clasifica y
   `RuntimeReadiness` aplica controles fail-closed sin conceder permisos.
5. No importa módulos de voz, GPU, `skills.*`, N6, N7 ni clientes LLM, preservando el inicio liviano.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
import os
from pathlib import Path
import sqlite3
import stat
from typing import Any, Callable, Mapping, Optional

from config import settings
from src.brain.exceptions import redact_secrets
from src.tools.tool_registry import ToolRegistry
from src.utils.logger import logger


# Cabecera mágica estándar de cualquier archivo SQLite 3 válido (primeros 16 bytes).
_SQLITE_MAGIC_HEADER: bytes = b"SQLite format 3\x00"

# Tablas base obligatorias del esquema N8 (v1 y v2) para validar integridad estructural.
_N8_REQUIRED_TABLES: tuple[str, ...] = (
    "memories",
    "memory_revisions",
    "memory_audit",
    "store_metadata",
)

# Estados transaccionales N5 que admiten recuperación automática al arranque.
_RECOVERABLE_N5_STATES: frozenset[str] = frozenset(
    {
        "CREATED",
        "PREPARING",
        "PREPARED",
        "EXECUTING",
        "ROLLING_BACK",
        "RECOVERY_REQUIRED",
        "RECOVERING",
    }
)

# Instancia canónica compartida de `ToolRegistry` (solo stdlib, cero carga perezosa rota).
_DEFAULT_TOOL_REGISTRY: ToolRegistry = ToolRegistry.default_core_registry()

# Centinela opaco devuelto cuando un `SkillManager` o doble presenta un registro corrupto
# o de tipo inválido; garantiza bloqueo fail-closed en `is_mutable_skill_call()` y consumidores.
_INVALID_TOOL_REGISTRY_SENTINEL: Any = object()


def resolve_effective_tool_registry(skill_manager: Optional[Any]) -> Any:
    """Resuelve el `ToolRegistry` efectivo asociado a `skill_manager` sin fallback permisivo.

    Reglas fail-closed (N9.1 / Tarea 2 — F02):
    - `skill_manager is None` o stub mínimo sin atributos `_registry` / `tool_registry` -> `None`
      (los clasificadores aplican `_DEFAULT_TOOL_REGISTRY`).
    - Instancia válida con `tool_registry` de tipo `ToolRegistry` -> retorna ese registro.
    - Atributo `_registry` o `tool_registry` corrupto, `None` explícito en `tool_registry`, tipo
      arbitrario o excepción al acceder -> retorna `_INVALID_TOOL_REGISTRY_SENTINEL` (no-`ToolRegistry`),
      obligando a que toda clasificación o ejecución falle cerrada.
    """
    if skill_manager is None:
        return None

    inst_dict = getattr(skill_manager, "__dict__", None)
    if isinstance(inst_dict, Mapping) and "_registry" in inst_dict:
        raw_priv = inst_dict["_registry"]
        if raw_priv is not None and not isinstance(raw_priv, ToolRegistry):
            return _INVALID_TOOL_REGISTRY_SENTINEL

    try:
        has_prop = hasattr(skill_manager, "tool_registry")
    except Exception:
        return _INVALID_TOOL_REGISTRY_SENTINEL

    if not has_prop:
        return None

    try:
        mgr_reg = getattr(skill_manager, "tool_registry")
    except Exception:
        return _INVALID_TOOL_REGISTRY_SENTINEL

    if isinstance(mgr_reg, ToolRegistry):
        return mgr_reg
    return _INVALID_TOOL_REGISTRY_SENTINEL


def bind_readiness_guards(
    brain_manager: Optional[Any],
    readiness: RuntimeReadiness,
    *,
    skill_manager: Optional[Any] = None,
) -> None:
    """Conecta `RuntimeReadiness` en `BrainManager` y la guarda canónica en `SkillManager`.

    Evita sobrescribir un guard previamente asociado al mismo `(readiness, skill_manager)` y
    propaga siempre el `ToolRegistry` efectivo validado del `SkillManager`.
    """
    if brain_manager is not None and hasattr(brain_manager, "set_runtime_readiness"):
        brain_manager.set_runtime_readiness(readiness)

    skill_mgr = (
        skill_manager
        if skill_manager is not None
        else (getattr(brain_manager, "skill_manager", None) if brain_manager is not None else None)
    )
    if skill_mgr is None or not hasattr(skill_mgr, "set_mutation_guard"):
        return

    existing_guard = getattr(skill_mgr, "_mutation_guard", None)
    if (
        callable(existing_guard)
        and getattr(existing_guard, "_bound_readiness", None) is readiness
        and getattr(existing_guard, "_bound_skill_manager", None) is skill_mgr
    ):
        return

    def _mutation_guard(
        skill_name: str,
        params: Mapping[str, Any],
        skill_inst: Any,
    ) -> tuple[bool, Optional[str]]:
        eff_registry = resolve_effective_tool_registry(skill_mgr)
        if eff_registry is _INVALID_TOOL_REGISTRY_SENTINEL:
            return (
                False,
                "Ejecución bloqueada (fail-closed): el ToolRegistry asociado a SkillManager es inválido.",
            )
        if not readiness.allow_mutable_operations and is_mutable_skill_call(
            skill_name,
            params,
            skill_inst,
            registry=eff_registry,
        ):
            return False, readiness.mutation_block_reason()
        return True, None

    setattr(_mutation_guard, "_bound_readiness", readiness)
    setattr(_mutation_guard, "_bound_skill_manager", skill_mgr)
    skill_mgr.set_mutation_guard(_mutation_guard)


def _utc_now_iso() -> str:
    """Devuelve marca temporal UTC en formato ISO-8601."""
    return datetime.now(timezone.utc).isoformat()


def _is_test_environment() -> bool:
    """Comprueba explícitamente si el proceso corre bajo entorno de pruebas (`JARVIS_ENV=test|testing`)."""
    return os.environ.get("JARVIS_ENV", "").strip().lower() in {"test", "testing"}


def _safe_error_text(exc: BaseException) -> str:
    """Formatea un error redactando posibles secretos sin ocultar el tipo de excepción."""
    detail = redact_secrets(str(exc)).strip()
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


class SubsystemReadiness(str, Enum):
    """Estado estandarizado de disponibilidad de un subsistema del runtime."""

    READY = "READY"
    READY_CLEAN = "READY_CLEAN"
    DEGRADED = "DEGRADED"
    BLOCKED = "BLOCKED"


class N5InspectionStatus(str, Enum):
    """Diagnóstico detallado de la inspección y recuperación transaccional N5."""

    ABSENT_CLEAN = "ABSENT_CLEAN"
    EMPTY_CLEAN = "EMPTY_CLEAN"
    CLEAN_VERIFIED = "CLEAN_VERIFIED"
    RECOVERED = "RECOVERED"
    RECOVERY_FAILED = "RECOVERY_FAILED"
    CORRUPT_JOURNAL = "CORRUPT_JOURNAL"
    AMBIGUOUS_STATE = "AMBIGUOUS_STATE"
    INACCESSIBLE = "INACCESSIBLE"
    IO_ERROR = "IO_ERROR"


class N8InspectionStatus(str, Enum):
    """Diagnóstico detallado de la inspección y reconciliación de memoria N8."""

    DISABLED = "DISABLED"
    ABSENT_CLEAN = "ABSENT_CLEAN"
    READY_RECONCILED = "READY_RECONCILED"
    INACCESSIBLE = "INACCESSIBLE"
    IO_ERROR = "IO_ERROR"
    CORRUPT_DB = "CORRUPT_DB"
    RECONCILIATION_FAILED = "RECONCILIATION_FAILED"
    BLOCKED_BY_N5_UNCERTAINTY = "BLOCKED_BY_N5_UNCERTAINTY"


@dataclass(frozen=True)
class N5ReadinessReport:
    """Informe inmutable de disponibilidad y recuperación del subsistema transaccional N5."""

    status: SubsystemReadiness
    inspection_status: N5InspectionStatus
    journal_dir: Optional[str] = None
    transaction_count: int = 0
    recovered_count: int = 0
    recovery_reports: tuple[dict[str, Any], ...] = ()
    blocking_reasons: tuple[str, ...] = ()
    confirmed_rollback_execution_ids: tuple[str, ...] = ()
    ambiguous_transaction_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class N8ReadinessReport:
    """Informe inmutable de disponibilidad y reconciliación del subsistema de memoria N8."""

    status: SubsystemReadiness
    inspection_status: N8InspectionStatus
    db_path: Optional[str] = None
    db_present: bool = False
    engine_attached: bool = False
    reconciled_execution_ids: tuple[str, ...] = ()
    blocking_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class RuntimeReadiness:
    """
    Instantánea tipada e inmutable de la disponibilidad del runtime de J.A.R.V.I.S.

    Separa explícitamente cuatro capacidades independientes:
    1. `allow_readonly_conversation`: chat, diagnóstico y observación de solo lectura.
    2. `allow_mutable_operations`: operaciones mutables protegidas (dependen de N5).
    3. `allow_n8_reads`: lectura consultiva de memoria a largo plazo N8.
    4. `allow_n8_writes`: escritura y captura verificada hacia N8.
    """

    input_mode: str
    n5: N5ReadinessReport
    n8: N8ReadinessReport
    private_mode: bool = False
    allow_history: bool = True
    evaluated_at: str = field(default_factory=_utc_now_iso)

    @property
    def n5_status(self) -> SubsystemReadiness:
        """Acceso directo al estado de disponibilidad N5."""
        return self.n5.status

    @property
    def n8_status(self) -> SubsystemReadiness:
        """Acceso directo al estado de disponibilidad N8."""
        return self.n8.status

    @property
    def allow_readonly_conversation(self) -> bool:
        """La conversación y diagnóstico en solo lectura permanecen disponibles."""
        return True

    @property
    def allow_mutable_operations(self) -> bool:
        """Solo permite mutaciones cuando N5 confirmó estado limpio o recuperado."""
        return self.n5.status in {SubsystemReadiness.READY, SubsystemReadiness.READY_CLEAN}

    @property
    def allow_n8_reads(self) -> bool:
        """Solo permite lecturas consultivas N8 cuando la DB existe, está reconciliada y el modo permite historial."""
        return self.n8.status == SubsystemReadiness.READY and self.allow_history

    @property
    def allow_n8_writes(self) -> bool:
        """Permite escritura/captura N8 cuando N8 no está bloqueado, no hay modo privado y N5 admite mutaciones."""
        return (
            self.n8.status in {SubsystemReadiness.READY, SubsystemReadiness.READY_CLEAN}
            and not self.private_mode
            and self.allow_mutable_operations
        )

    def mutation_block_reason(self) -> Optional[str]:
        """Devuelve un mensaje explicativo redactado si las mutaciones están bloqueadas por N5."""
        if self.allow_mutable_operations:
            return None
        reasons = "; ".join(self.n5.blocking_reasons) if self.n5.blocking_reasons else self.n5.inspection_status.value
        return (
            "Operaciones mutables bloqueadas (fail-closed) porque el subsistema transaccional N5 "
            f"se encuentra en estado {self.n5.status.value} ({self.n5.inspection_status.value}): {reasons}"
        )

    def n8_block_reason(self) -> Optional[str]:
        """Devuelve un mensaje explicativo si N8 se encuentra degradado o bloqueado."""
        if self.n8.status in {SubsystemReadiness.READY, SubsystemReadiness.READY_CLEAN}:
            return None
        reasons = "; ".join(self.n8.blocking_reasons) if self.n8.blocking_reasons else self.n8.inspection_status.value
        return (
            f"Memoria a largo plazo N8 no disponible ({self.n8.status.value} / "
            f"{self.n8.inspection_status.value}): {reasons}"
        )

    def format_startup_notice(self) -> Optional[str]:
        """Genera un aviso conciso de arranque solo si hubo bloqueos, degradaciones o recuperaciones."""
        lines: list[str] = []
        if not self.allow_mutable_operations:
            lines.append(f"[Readiness: N5 BLOCKED] {self.mutation_block_reason()}")
        elif self.n5.recovered_count > 0:
            lines.append(
                f"[Readiness: N5 READY] Se recuperaron {self.n5.recovered_count} transacción(es) "
                "pendiente(s) al arranque."
            )
        if self.n8.status == SubsystemReadiness.BLOCKED:
            lines.append(f"[Readiness: N8 BLOCKED] {self.n8_block_reason()}")
        elif self.n8.status == SubsystemReadiness.DEGRADED:
            lines.append(f"[Readiness: N8 DEGRADED] {self.n8_block_reason()}")
        return "\n".join(lines) if lines else None

    def to_dict(self) -> dict[str, Any]:
        """Serializa el estado de disponibilidad para diagnóstico y observabilidad."""
        raw = asdict(self)
        raw["n5"]["status"] = self.n5.status.value
        raw["n5"]["inspection_status"] = self.n5.inspection_status.value
        raw["n8"]["status"] = self.n8.status.value
        raw["n8"]["inspection_status"] = self.n8.inspection_status.value
        raw["capabilities"] = {
            "allow_readonly_conversation": self.allow_readonly_conversation,
            "allow_mutable_operations": self.allow_mutable_operations,
            "allow_n8_reads": self.allow_n8_reads,
            "allow_n8_writes": self.allow_n8_writes,
        }
        return raw

    @staticmethod
    def is_mutable_skill_call(
        skill_name: str,
        params: Optional[Mapping[str, Any]] = None,
        skill_instance: Optional[Any] = None,
        *,
        registry: Optional[ToolRegistry] = None,
    ) -> bool:
        """Consulta la clasificación canónica de mutabilidad delegando en `ToolRegistry` (SSOT)."""
        return is_mutable_skill_call(
            skill_name,
            params,
            skill_instance,
            registry=registry,
        )


@dataclass(frozen=True)
class StartupInspectionResult:
    """Resultado completo de la evaluación de arranque del runtime."""

    readiness: RuntimeReadiness
    memory_engine: Optional[Any] = None
    n5_assessment: Optional[Any] = None
    orchestrator: Optional[Any] = None


# ==============================================================================
# RESOLUCIÓN SEGURA DE RUTAS (PRODUCCIÓN VS SANDBOX DE PRUEBAS)
# ==============================================================================

def _resolve_test_sandbox_dir() -> Path:
    """Resuelve la raíz autorizada para pruebas aisladas bajo `temp/jarvis_test_isolated`."""
    sandbox_root = (Path(settings.BASE_DIR) / "temp" / "jarvis_test_isolated").resolve()
    custom_raw = os.environ.get("JARVIS_TEST_TEMP_ROOT", "").strip()
    if custom_raw:
        try:
            candidate = Path(custom_raw).resolve()
            candidate.relative_to(sandbox_root)
            return candidate
        except (OSError, ValueError):
            pass
    return sandbox_root


def resolve_runtime_n5_journal_dir(
    *,
    journal_dir: Optional[Path | str] = None,
    orchestrator: Optional[Any] = None,
) -> Optional[Path]:
    """
    Resuelve el directorio de journals N5 sin crear carpetas ni tocar `data/` real en pruebas.

    Prioridad:
    1. `journal_dir` explícito.
    2. `orchestrator.transaction_manager.journal.journal_dir` si `orchestrator` es real.
    3. En `JARVIS_ENV=test`: `settings.TRANSACTION_JOURNAL_DIR` si apunta dentro del sandbox
       de pruebas, o `JARVIS_TEST_TEMP_ROOT/transactions` si se definió; si ninguno aplica,
       devuelve `None` para no leer jamás `data/transactions` real.
    4. En producción: `Path(settings.TRANSACTION_JOURNAL_DIR).resolve()`.
    """
    if journal_dir is not None:
        return Path(journal_dir).resolve()

    if orchestrator is not None:
        tm = getattr(orchestrator, "transaction_manager", None)
        journal = getattr(tm, "journal", None) if tm is not None else None
        raw_orch_dir = getattr(journal, "journal_dir", None) if journal is not None else None
        if isinstance(raw_orch_dir, (str, Path)):
            return Path(raw_orch_dir).resolve()

    if _is_test_environment():
        sandbox_root = (Path(settings.BASE_DIR) / "temp" / "jarvis_test_isolated").resolve()
        configured = Path(settings.TRANSACTION_JOURNAL_DIR)
        try:
            configured_resolved = configured.resolve()
            configured_resolved.relative_to(sandbox_root)
            return configured_resolved
        except (OSError, ValueError):
            pass
        custom_raw = os.environ.get("JARVIS_TEST_TEMP_ROOT", "").strip()
        if custom_raw:
            try:
                custom_root = Path(custom_raw).resolve()
                custom_root.relative_to(sandbox_root)
                return (custom_root / "transactions").resolve()
            except (OSError, ValueError):
                return None
        return None

    return Path(settings.TRANSACTION_JOURNAL_DIR).resolve()


def resolve_runtime_n8_db_path(
    *,
    db_path: Optional[Path | str] = None,
    memory_engine: Optional[Any] = None,
) -> Optional[Path]:
    """
    Resuelve la ruta objetivo de `experiences.db` sin crearla ni tocar `data/` real en pruebas.
    """
    if db_path is not None:
        return Path(db_path).resolve()

    if memory_engine is not None:
        store = getattr(memory_engine, "store", None)
        raw_store_path = getattr(store, "db_path", None) if store is not None else None
        if isinstance(raw_store_path, (str, Path)):
            return Path(raw_store_path).resolve()

    if _is_test_environment():
        sandbox_root = (Path(settings.BASE_DIR) / "temp" / "jarvis_test_isolated").resolve()
        configured = Path(settings.EXPERIENCES_DB_PATH)
        try:
            configured_resolved = configured.resolve()
            configured_resolved.relative_to(sandbox_root)
            return configured_resolved
        except (OSError, ValueError):
            pass
        return (_resolve_test_sandbox_dir() / "experiences.db").resolve()

    return Path(settings.EXPERIENCES_DB_PATH).resolve()


# ==============================================================================
# INSPECCIÓN DE SOLO LECTURA Y RECUPERACIÓN N5
# ==============================================================================

def _classify_n5_blocking_status(entries: tuple[Any, ...]) -> N5InspectionStatus:
    """Determina el código de inspección más severo entre las transacciones N5 bloqueantes."""
    classifications = {getattr(e, "classification", None) for e in entries}
    cls_values = {getattr(c, "value", str(c)) for c in classifications if c is not None}
    if "CORRUPT_OR_UNREADABLE" in cls_values:
        return N5InspectionStatus.CORRUPT_JOURNAL
    if "RECOVERY_FAILED" in cls_values:
        return N5InspectionStatus.RECOVERY_FAILED
    return N5InspectionStatus.AMBIGUOUS_STATE


def inspect_and_recover_n5(
    *,
    journal_dir: Optional[Path | str] = None,
    orchestrator: Optional[Any] = None,
    file_editor: Optional[Any] = None,
    brain_manager: Optional[Any] = None,
    skill_manager: Optional[Any] = None,
) -> tuple[N5ReadinessReport, Optional[Any], Optional[Any]]:
    """
    Inspecciona el almacén transaccional N5 sin efectos secundarios en instalaciones limpias,
    recupera transacciones pendientes si existen y detecta `RECOVERY_FAILED` persistido,
    corrupción de journal, estados ambiguos y errores de permisos/E/S en modo fail-closed.
    """
    resolved_dir = resolve_runtime_n5_journal_dir(
        journal_dir=journal_dir,
        orchestrator=orchestrator,
    )
    if resolved_dir is None:
        return (
            N5ReadinessReport(
                status=SubsystemReadiness.READY_CLEAN,
                inspection_status=N5InspectionStatus.ABSENT_CLEAN,
                journal_dir=None,
            ),
            None,
            orchestrator,
        )

    from src.brain.transaction_manager import (
        JournalCorruptionError,
        TransactionJournal,
        TransactionManager,
        TransactionState,
        inspect_journal_directory_status,
    )

    # Paso 1: Inspección explícita con `os.stat()` (nunca `Path.exists()`).
    try:
        dir_status = inspect_journal_directory_status(resolved_dir)
    except JournalCorruptionError as exc:
        err_text = redact_secrets(str(exc))
        insp = (
            N5InspectionStatus.INACCESSIBLE
            if exc.code == "JOURNAL_DIR_INACCESSIBLE"
            else N5InspectionStatus.IO_ERROR
        )
        logger.error("Inspección N5 bloqueada (%s): %s", exc.code, err_text)
        return (
            N5ReadinessReport(
                status=SubsystemReadiness.BLOCKED,
                inspection_status=insp,
                journal_dir=str(resolved_dir),
                blocking_reasons=(f"{exc.code}: {err_text}",),
            ),
            None,
            orchestrator,
        )
    except PermissionError as exc:
        err_text = _safe_error_text(exc)
        logger.error("Permiso denegado al inspeccionar directorio N5 '%s': %s", resolved_dir, err_text)
        return (
            N5ReadinessReport(
                status=SubsystemReadiness.BLOCKED,
                inspection_status=N5InspectionStatus.INACCESSIBLE,
                journal_dir=str(resolved_dir),
                blocking_reasons=(f"JOURNAL_DIR_INACCESSIBLE: {err_text}",),
            ),
            None,
            orchestrator,
        )
    except OSError as exc:
        err_text = _safe_error_text(exc)
        logger.error("Error de E/S al inspeccionar directorio N5 '%s': %s", resolved_dir, err_text)
        return (
            N5ReadinessReport(
                status=SubsystemReadiness.BLOCKED,
                inspection_status=N5InspectionStatus.IO_ERROR,
                journal_dir=str(resolved_dir),
                blocking_reasons=(f"JOURNAL_DIR_IO_ERROR: {err_text}",),
            ),
            None,
            orchestrator,
        )

    # Caso A1: Directorio inexistente -> instalación limpia, cero creación de carpetas.
    if dir_status == "absent":
        return (
            N5ReadinessReport(
                status=SubsystemReadiness.READY_CLEAN,
                inspection_status=N5InspectionStatus.ABSENT_CLEAN,
                journal_dir=str(resolved_dir),
            ),
            None,
            orchestrator,
        )

    # Paso 2: Enumeración en estricto solo lectura (`create_dirs=False`) sin crear locks.
    try:
        probe_journal = TransactionJournal(resolved_dir, create_dirs=False)
        tx_ids = probe_journal.list_transaction_ids()
    except JournalCorruptionError as exc:
        err_text = redact_secrets(str(exc))
        insp = (
            N5InspectionStatus.INACCESSIBLE
            if exc.code == "JOURNAL_DIR_INACCESSIBLE"
            else N5InspectionStatus.IO_ERROR
        )
        logger.error("Error enumerando transacciones N5 (%s): %s", exc.code, err_text)
        return (
            N5ReadinessReport(
                status=SubsystemReadiness.BLOCKED,
                inspection_status=insp,
                journal_dir=str(resolved_dir),
                blocking_reasons=(f"{exc.code}: {err_text}",),
            ),
            None,
            orchestrator,
        )
    except Exception as exc:
        err_text = _safe_error_text(exc)
        logger.error("Error inesperado al inspeccionar journal N5: %s", err_text)
        return (
            N5ReadinessReport(
                status=SubsystemReadiness.BLOCKED,
                inspection_status=N5InspectionStatus.IO_ERROR,
                journal_dir=str(resolved_dir),
                blocking_reasons=(f"N5_INSPECTION_ERROR: {err_text}",),
            ),
            None,
            orchestrator,
        )

    # Caso A2: Directorio existente pero sin transacciones -> instalación limpia sin locks.
    if not tx_ids:
        return (
            N5ReadinessReport(
                status=SubsystemReadiness.READY_CLEAN,
                inspection_status=N5InspectionStatus.EMPTY_CLEAN,
                journal_dir=str(resolved_dir),
                transaction_count=0,
            ),
            None,
            orchestrator,
        )

    # Paso 3: Evaluación fail-closed previa a recuperación.
    # Detecta corrupción de journal, RECOVERY_FAILED persistido tras reinicios y pendientes.
    try:
        pre_assessment = probe_journal.assess_reconciliation_state()
    except JournalCorruptionError as exc:
        err_text = redact_secrets(str(exc))
        insp = (
            N5InspectionStatus.INACCESSIBLE
            if exc.code == "JOURNAL_DIR_INACCESSIBLE"
            else (
                N5InspectionStatus.IO_ERROR
                if exc.code == "JOURNAL_DIR_IO_ERROR"
                else N5InspectionStatus.CORRUPT_JOURNAL
            )
        )
        logger.error("Journal N5 corrupto o ilegible (%s): %s", exc.code, err_text)
        return (
            N5ReadinessReport(
                status=SubsystemReadiness.BLOCKED,
                inspection_status=insp,
                journal_dir=str(resolved_dir),
                transaction_count=len(tx_ids),
                blocking_reasons=(f"{exc.code}: {err_text}",),
            ),
            None,
            orchestrator,
        )
    except PermissionError as exc:
        err_text = _safe_error_text(exc)
        logger.error("Permiso denegado evaluando transacciones N5: %s", err_text)
        return (
            N5ReadinessReport(
                status=SubsystemReadiness.BLOCKED,
                inspection_status=N5InspectionStatus.INACCESSIBLE,
                journal_dir=str(resolved_dir),
                transaction_count=len(tx_ids),
                blocking_reasons=(f"N5_PERMISSION_ERROR: {err_text}",),
            ),
            None,
            orchestrator,
        )
    except OSError as exc:
        err_text = _safe_error_text(exc)
        logger.error("Error de E/S evaluando transacciones N5: %s", err_text)
        return (
            N5ReadinessReport(
                status=SubsystemReadiness.BLOCKED,
                inspection_status=N5InspectionStatus.IO_ERROR,
                journal_dir=str(resolved_dir),
                transaction_count=len(tx_ids),
                blocking_reasons=(f"N5_IO_ERROR: {err_text}",),
            ),
            None,
            orchestrator,
        )
    except Exception as exc:
        err_text = _safe_error_text(exc)
        logger.error("Error inesperado evaluando estado N5: %s", err_text)
        return (
            N5ReadinessReport(
                status=SubsystemReadiness.BLOCKED,
                inspection_status=N5InspectionStatus.AMBIGUOUS_STATE,
                journal_dir=str(resolved_dir),
                transaction_count=len(tx_ids),
                blocking_reasons=(f"N5_ASSESSMENT_ERROR: {err_text}",),
            ),
            None,
            orchestrator,
        )

    recoverable_entries = [
        entry
        for entry in pre_assessment.entries
        if entry.state in _RECOVERABLE_N5_STATES
    ]

    recovery_report_dicts: list[dict[str, Any]] = []
    recovery_blocking_reasons: list[str] = []
    active_orchestrator = orchestrator

    # Paso 4 (Caso B): Solo si existen transacciones pendientes recuperables ejecutamos recovery.
    if recoverable_entries:
        try:
            if active_orchestrator is not None and hasattr(active_orchestrator, "recover_pending_transactions"):
                reports = active_orchestrator.recover_pending_transactions()
                corrupt_issues = (
                    active_orchestrator.transaction_manager.has_corrupt_or_failed_recovery()
                    if getattr(active_orchestrator, "transaction_manager", None) is not None
                    else []
                )
            else:
                resolved_editor = file_editor
                if resolved_editor is None and skill_manager is not None and hasattr(skill_manager, "skills"):
                    candidate_editor = skill_manager.skills.get("file_editor")
                    eff_reg = resolve_effective_tool_registry(skill_manager)
                    check_reg = (
                        eff_reg
                        if isinstance(eff_reg, ToolRegistry)
                        else (_DEFAULT_TOOL_REGISTRY if eff_reg is None else None)
                    )
                    if (
                        candidate_editor is not None
                        and check_reg is not None
                        and check_reg.verify_instance_identity("file_editor", candidate_editor)
                    ):
                        resolved_editor = candidate_editor
                if resolved_editor is None:
                    from skills.file_editor_skill import FileEditorSkill

                    resolved_editor = FileEditorSkill()
                tm = TransactionManager(resolved_editor, journal_dir=resolved_dir)
                reports = tm.recover_pending_transactions()
                corrupt_issues = tm.has_corrupt_or_failed_recovery()

            for rep in reports or ():
                rep_dict = rep.to_dict() if hasattr(rep, "to_dict") else {"decision": str(rep)}
                recovery_report_dicts.append(rep_dict)
                if getattr(rep, "final_state", None) == TransactionState.RECOVERY_FAILED.value:
                    reasons_joined = "; ".join(getattr(rep, "blocked_reasons", ()) or ())
                    recovery_blocking_reasons.append(
                        f"{getattr(rep, 'transaction_id', 'unknown')} (RECOVERY_FAILED): "
                        f"{redact_secrets(reasons_joined) or getattr(rep, 'decision', 'BLOCKED_RECOVERY_FAILED')}"
                    )
            for issue in corrupt_issues or ():
                recovery_blocking_reasons.append(f"CORRUPT_JOURNAL: {redact_secrets(str(issue))}")
        except Exception as exc:
            err_text = _safe_error_text(exc)
            logger.error("Error durante recuperación automática N5 al arranque: %s", err_text)
            recovery_blocking_reasons.append(f"N5_RECOVERY_EXCEPTION: {err_text}")

        # Re-evaluación obligatoria del estado persistido tras recovery (fuente de verdad en disco).
        try:
            final_assessment = probe_journal.assess_reconciliation_state()
        except Exception as exc:
            err_text = _safe_error_text(exc)
            logger.error("Fallo al re-verificar estado N5 tras recuperación: %s", err_text)
            recovery_blocking_reasons.append(f"N5_POST_RECOVERY_ASSESSMENT_ERROR: {err_text}")
            return (
                N5ReadinessReport(
                    status=SubsystemReadiness.BLOCKED,
                    inspection_status=N5InspectionStatus.CORRUPT_JOURNAL,
                    journal_dir=str(resolved_dir),
                    transaction_count=len(tx_ids),
                    recovered_count=len(recovery_report_dicts),
                    recovery_reports=tuple(recovery_report_dicts),
                    blocking_reasons=tuple(dict.fromkeys(recovery_blocking_reasons)),
                ),
                None,
                active_orchestrator,
            )
    else:
        final_assessment = pre_assessment

    # Paso 5 (Casos C y D): Comprobación estricta de incertidumbre / RECOVERY_FAILED persistido.
    if final_assessment.has_blocking_uncertainty or recovery_blocking_reasons:
        ambiguous_ids: list[str] = []
        for entry in final_assessment.ambiguous_or_pending_transactions:
            ambiguous_ids.append(entry.transaction_id)
            reason_detail = redact_secrets(entry.blocking_reason or entry.classification.value)
            recovery_blocking_reasons.append(
                f"{entry.transaction_id} ({entry.state}:{entry.classification.value}): {reason_detail}"
            )
        dedup_reasons = tuple(dict.fromkeys(recovery_blocking_reasons))
        insp = (
            _classify_n5_blocking_status(final_assessment.ambiguous_or_pending_transactions)
            if final_assessment.ambiguous_or_pending_transactions
            else N5InspectionStatus.RECOVERY_FAILED
        )
        logger.warning(
            "Subsistema N5 bloqueado al arranque (%s): %s",
            insp.value,
            " | ".join(dedup_reasons),
        )
        return (
            N5ReadinessReport(
                status=SubsystemReadiness.BLOCKED,
                inspection_status=insp,
                journal_dir=str(resolved_dir),
                transaction_count=len(final_assessment.entries) or len(tx_ids),
                recovered_count=len(recovery_report_dicts),
                recovery_reports=tuple(recovery_report_dicts),
                blocking_reasons=dedup_reasons,
                confirmed_rollback_execution_ids=tuple(final_assessment.confirmed_rollback_execution_ids),
                ambiguous_transaction_ids=tuple(dict.fromkeys(ambiguous_ids)),
            ),
            final_assessment,
            active_orchestrator,
        )

    # Estado seguro confirmado: todas las transacciones son COMMITTED_CLEAN o ROLLBACK_CONFIRMED.
    insp_ok = N5InspectionStatus.RECOVERED if recoverable_entries else N5InspectionStatus.CLEAN_VERIFIED
    return (
        N5ReadinessReport(
            status=SubsystemReadiness.READY,
            inspection_status=insp_ok,
            journal_dir=str(resolved_dir),
            transaction_count=len(final_assessment.entries),
            recovered_count=len(recovery_report_dicts),
            recovery_reports=tuple(recovery_report_dicts),
            confirmed_rollback_execution_ids=tuple(final_assessment.confirmed_rollback_execution_ids),
        ),
        final_assessment,
        active_orchestrator,
    )


# ==============================================================================
# INSPECCIÓN DE SOLO LECTURA Y RECONCILIACIÓN N8
# ==============================================================================

def inspect_n8_db_file(db_path: Path) -> tuple[N8InspectionStatus, Optional[str]]:
    """
    Inspecciona `experiences.db` sin crear ni modificar archivos en disco:
    1. Usa `os.stat()` explícito para distinguir `FileNotFoundError` (ausente) de
       `PermissionError` (inaccesible) y otros `OSError`.
    2. Valida que sea un archivo regular con cabecera mágica SQLite 3 (`SQLite format 3\\x00`).
    3. Ejecuta una sonda SQLite en modo solo lectura (`?mode=ro`) verificando `PRAGMA quick_check`,
       `PRAGMA user_version >= 1` y la presencia de las tablas troncales N8.
    """
    try:
        st = os.stat(str(db_path))
    except FileNotFoundError:
        return N8InspectionStatus.ABSENT_CLEAN, None
    except PermissionError as exc:
        return N8InspectionStatus.INACCESSIBLE, f"Permiso denegado al inspeccionar DB N8: {_safe_error_text(exc)}"
    except OSError as exc:
        return N8InspectionStatus.IO_ERROR, f"Error de E/S al inspeccionar DB N8: {_safe_error_text(exc)}"

    if not stat.S_ISREG(st.st_mode):
        return (
            N8InspectionStatus.CORRUPT_DB,
            f"La ruta de memoria N8 '{db_path.name}' existe pero no es un archivo regular válido.",
        )

    # Verificación de lectura y cabecera SQLite 3 antes de abrir con sqlite3 (cero efectos secundarios).
    try:
        with open(db_path, "rb") as fh:
            header = fh.read(16)
    except PermissionError as exc:
        return N8InspectionStatus.INACCESSIBLE, f"Permiso denegado al leer DB N8: {_safe_error_text(exc)}"
    except OSError as exc:
        return N8InspectionStatus.IO_ERROR, f"Error de E/S al leer DB N8: {_safe_error_text(exc)}"

    if len(header) < 16 or header != _SQLITE_MAGIC_HEADER:
        return (
            N8InspectionStatus.CORRUPT_DB,
            f"El archivo '{db_path.name}' no posee cabecera SQLite 3 válida (vacío o corrupto).",
        )

    # Sonda estructural SQLite en modo estrictamente solo lectura (`mode=ro`).
    ro_uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(ro_uri, uri=True, timeout=2.0)
        qc_rows = conn.execute("PRAGMA quick_check").fetchall()
        qc_str = ", ".join(str(row[0]) for row in qc_rows) if qc_rows else "empty"
        if qc_str.strip().lower() != "ok":
            return (
                N8InspectionStatus.CORRUPT_DB,
                f"Integridad SQLite fallida en '{db_path.name}' (quick_check={redact_secrets(qc_str)}).",
            )

        uv_row = conn.execute("PRAGMA user_version").fetchone()
        schema_ver = int(uv_row[0]) if uv_row else 0
        if schema_ver < 1:
            return (
                N8InspectionStatus.CORRUPT_DB,
                f"Esquema N8 inválido en '{db_path.name}' (user_version={schema_ver}).",
            )

        present_tables = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        missing = [tbl for tbl in _N8_REQUIRED_TABLES if tbl not in present_tables]
        if missing:
            return (
                N8InspectionStatus.CORRUPT_DB,
                f"Faltan tablas obligatorias de N8 en '{db_path.name}': {', '.join(missing)}.",
            )
    except sqlite3.DatabaseError as exc:
        err_lower = str(exc).lower()
        if "unable to open" in err_lower or "permission" in err_lower or "readonly" in err_lower:
            return N8InspectionStatus.INACCESSIBLE, f"DB N8 inaccesible: {_safe_error_text(exc)}"
        return N8InspectionStatus.CORRUPT_DB, f"Corrupción detectada en DB N8: {_safe_error_text(exc)}"
    except PermissionError as exc:
        return N8InspectionStatus.INACCESSIBLE, f"Permiso denegado al abrir DB N8: {_safe_error_text(exc)}"
    except OSError as exc:
        return N8InspectionStatus.IO_ERROR, f"Error de E/S al abrir DB N8: {_safe_error_text(exc)}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    return N8InspectionStatus.READY_RECONCILED, None


def inspect_and_reconcile_n8(
    *,
    n5_report: N5ReadinessReport,
    n5_assessment: Optional[Any] = None,
    db_path: Optional[Path | str] = None,
    brain_manager: Optional[Any] = None,
    existing_memory_engine: Optional[Any] = None,
    n5_journal_dir: Optional[Path | str] = None,
    private_mode: bool = False,
    allow_history: bool = True,
    n8_enabled: Optional[bool] = None,
) -> tuple[N8ReadinessReport, Optional[Any]]:
    """
    Inspecciona N8 sin crear `experiences.db` si no existe, adjunta una única instancia de
    `MemoryEngine` cuando la DB existe y es válida, y ejecuta la reconciliación de seguridad
    N5 -> N8 (incluso si el modo privado está activo sobre una DB preexistente).
    """
    enabled = bool(settings.N8_ENABLED if n8_enabled is None else n8_enabled)
    if not enabled:
        return (
            N8ReadinessReport(
                status=SubsystemReadiness.DEGRADED,
                inspection_status=N8InspectionStatus.DISABLED,
                db_path=None,
                db_present=False,
                engine_attached=False,
                blocking_reasons=("N8 deshabilitado por configuración (N8_ENABLED=False).",),
            ),
            None,
        )

    reused_engine = existing_memory_engine or (
        getattr(brain_manager, "memory_engine", None) if brain_manager is not None else None
    )
    resolved_db = resolve_runtime_n8_db_path(db_path=db_path, memory_engine=reused_engine)
    if resolved_db is None:
        return (
            N8ReadinessReport(
                status=SubsystemReadiness.READY_CLEAN,
                inspection_status=N8InspectionStatus.ABSENT_CLEAN,
                db_path=None,
                db_present=False,
                engine_attached=False,
            ),
            None,
        )

    probe_status, probe_error = inspect_n8_db_file(resolved_db)

    # Caso 1: DB inexistente -> nunca crearla; no activar importación legacy.
    if probe_status == N8InspectionStatus.ABSENT_CLEAN:
        if reused_engine is None:
            return (
                N8ReadinessReport(
                    status=SubsystemReadiness.READY_CLEAN,
                    inspection_status=N8InspectionStatus.ABSENT_CLEAN,
                    db_path=str(resolved_db),
                    db_present=False,
                    engine_attached=False,
                ),
                None,
            )
        # Si ya existía una instancia explícitamente inyectada sin archivo aún, no la duplicamos.
        return (
            N8ReadinessReport(
                status=SubsystemReadiness.READY_CLEAN,
                inspection_status=N8InspectionStatus.ABSENT_CLEAN,
                db_path=str(resolved_db),
                db_present=False,
                engine_attached=True,
            ),
            reused_engine,
        )

    # Casos 3 y 4: DB inaccesible, error de E/S o corrupta -> bloquear N8 fail-closed sin tocar el archivo.
    if probe_status in {
        N8InspectionStatus.INACCESSIBLE,
        N8InspectionStatus.IO_ERROR,
        N8InspectionStatus.CORRUPT_DB,
    }:
        reason = probe_error or f"DB N8 no utilizable ({probe_status.value})."
        logger.error("Inspección N8 bloqueada (%s): %s", probe_status.value, reason)
        return (
            N8ReadinessReport(
                status=SubsystemReadiness.BLOCKED,
                inspection_status=probe_status,
                db_path=str(resolved_db),
                db_present=True,
                engine_attached=False,
                blocking_reasons=(reason,),
            ),
            None,
        )

    # Caso 2: DB existente y estructuralmente válida -> reutilizar o adjuntar una única instancia.
    engine = reused_engine
    if engine is None:
        try:
            from src.memory.engine import MemoryEngine
            from src.memory.store import ExperienceStore

            conv_mem = getattr(brain_manager, "memory", None) if brain_manager is not None else None
            store = ExperienceStore(db_path=resolved_db, auto_initialize=False)
            resolved_j_dir = resolve_runtime_n5_journal_dir(journal_dir=n5_journal_dir)
            engine = MemoryEngine(
                store=store,
                is_private_mode_fn=(
                    (lambda: getattr(conv_mem, "is_private_mode", False) is True)
                    if conv_mem is not None
                    else None
                ),
                allow_history_in_private_fn=(
                    (lambda: getattr(conv_mem, "private_allow_history", True) is not False)
                    if conv_mem is not None
                    else None
                ),
                n5_journal_dir=resolved_j_dir,
            )
            if private_mode:
                engine.set_private_mode(enabled=True, allow_history=allow_history)
        except Exception as exc:
            err_text = _safe_error_text(exc)
            logger.error("Error adjuntando MemoryEngine sobre DB existente '%s': %s", resolved_db, err_text)
            return (
                N8ReadinessReport(
                    status=SubsystemReadiness.BLOCKED,
                    inspection_status=N8InspectionStatus.CORRUPT_DB,
                    db_path=str(resolved_db),
                    db_present=True,
                    engine_attached=False,
                    blocking_reasons=(f"N8_ATTACH_ERROR: {err_text}",),
                ),
                None,
            )
    else:
        if private_mode and hasattr(engine, "set_private_mode"):
            engine.set_private_mode(enabled=True, allow_history=allow_history)
        if n5_journal_dir is not None and hasattr(engine, "register_n5_journal_dir"):
            try:
                engine.register_n5_journal_dir(
                    Path(n5_journal_dir).resolve(),
                    persist_metadata=not private_mode,
                )
            except Exception as reg_err:
                logger.warning("Aviso registrando directorio N5 en MemoryEngine existente: %s", _safe_error_text(reg_err))

    # Paso de reconciliación de seguridad N5 -> N8 (incluso con modo privado activo sobre DB previa).
    reconciled_ids: list[str] = []
    reconcile_errors: list[str] = []
    try:
        if n5_assessment is not None and hasattr(engine, "reconcile_n5_journal_assessment"):
            outcomes = engine.reconcile_n5_journal_assessment(n5_assessment)
            for key, outcome in sorted((outcomes or {}).items()):
                if str(outcome).startswith("pending:"):
                    reconcile_errors.append(f"{key}: {redact_secrets(str(outcome))}")
                else:
                    reconciled_ids.append(key)
        elif n5_report.status != SubsystemReadiness.BLOCKED and hasattr(
            engine, "_ensure_pending_invalidations_applied_for_read"
        ):
            engine._ensure_pending_invalidations_applied_for_read()
    except Exception as exc:
        err_text = _safe_error_text(exc)
        logger.error("Fallo durante reconciliación de seguridad N5 -> N8: %s", err_text)
        reconcile_errors.append(f"N8_RECONCILIATION_ERROR: {err_text}")

    # Si hubo error de reconciliación SQLite -> bloquear N8 fail-closed sin adjuntar el motor.
    if reconcile_errors:
        return (
            N8ReadinessReport(
                status=SubsystemReadiness.BLOCKED,
                inspection_status=N8InspectionStatus.RECONCILIATION_FAILED,
                db_path=str(resolved_db),
                db_present=True,
                engine_attached=False,
                reconciled_execution_ids=tuple(reconciled_ids),
                blocking_reasons=tuple(reconcile_errors),
            ),
            None,
        )

    # Si N5 quedó BLOCKED (journal corrupto, inaccesible, RECOVERY_FAILED o ambiguo),
    # N8 no puede garantizar que recuerdos EXECUTION_VERIFIED sigan vigentes -> fail-closed para N8.
    if n5_report.status == SubsystemReadiness.BLOCKED:
        n5_reason = (
            "; ".join(n5_report.blocking_reasons)
            if n5_report.blocking_reasons
            else n5_report.inspection_status.value
        )
        return (
            N8ReadinessReport(
                status=SubsystemReadiness.BLOCKED,
                inspection_status=N8InspectionStatus.BLOCKED_BY_N5_UNCERTAINTY,
                db_path=str(resolved_db),
                db_present=True,
                engine_attached=False,
                reconciled_execution_ids=tuple(reconciled_ids),
                blocking_reasons=(f"N5 en estado BLOCKED impide garantizar frescura N8: {n5_reason}",),
            ),
            None,
        )

    # DB existente, verificada y reconciliada: adjuntamos en `brain_manager` (instancia única).
    if brain_manager is not None and getattr(brain_manager, "memory_engine", None) is None:
        brain_manager.memory_engine = engine

    return (
        N8ReadinessReport(
            status=SubsystemReadiness.READY,
            inspection_status=N8InspectionStatus.READY_RECONCILED,
            db_path=str(resolved_db),
            db_present=True,
            engine_attached=True,
            reconciled_execution_ids=tuple(reconciled_ids),
        ),
        engine,
    )


# ==============================================================================
# CLASIFICACIÓN CANÓNICA DE SKILLS MUTABLES (SSOT VÍA TOOLREGISTRY) Y ARRANQUE
# ==============================================================================

def is_mutable_skill_call(
    skill_name: str,
    params: Optional[Mapping[str, Any]] = None,
    skill_instance: Optional[Any] = None,
    *,
    registry: Optional[ToolRegistry] = None,
) -> bool:
    """
    Determina de forma conservadora (fail-closed) si invocar `skill_name` con `params`
    constituye una operación mutable o de identidad no verificable que debe bloquearse
    cuando N5 no está listo (`RuntimeReadiness.allow_mutable_operations == False`).

    Delega la clasificación íntegramente en `ToolRegistry.is_mutable_call()` como única
    fuente de verdad (SSOT):
    - Normaliza identificadores, alias de parámetros y sub-acciones mediante `ToolRegistry`.
    - Verifica positivamente `skill_instance` cuando se proporciona y rechaza de forma
      conservadora wrappers, ciclos, skills falsas e instancias con atributos mutantes.
    - Ante un registro inválido o cualquier excepción inesperada durante la clasificación,
      retorna `True` (bloqueo preventivo fail-closed).
    """
    if registry is None:
        active_registry: Optional[ToolRegistry] = _DEFAULT_TOOL_REGISTRY
    elif isinstance(registry, ToolRegistry):
        active_registry = registry
    else:
        return True

    try:
        return bool(
            active_registry.is_mutable_call(
                skill_name,
                params,
                skill_instance=skill_instance,
            )
        )
    except Exception as exc:
        logger.warning(
            "Bloqueo preventivo (fail-closed) al clasificar mutabilidad de '%s': %s",
            redact_secrets(str(skill_name)),
            _safe_error_text(exc),
        )
        return True


def evaluate_runtime_startup(
    *,
    input_mode: str = "TEXT",
    brain_manager: Optional[Any] = None,
    orchestrator: Optional[Any] = None,
    memory_engine: Optional[Any] = None,
    journal_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    private_mode: Optional[bool] = None,
    allow_history: Optional[bool] = None,
    n8_enabled: Optional[bool] = None,
) -> StartupInspectionResult:
    """
    Punto único de inspección y recuperación de arranque compartido por los modos
    TEXT, TTS y VOICE.

    Orden determinista:
    1. Resolver estado de privacidad vigente (sin tocar disco).
    2. Inspeccionar y, si aplica, recuperar N5 (`inspect_and_recover_n5`).
    3. Inspeccionar y reconciliar N8 (`inspect_and_reconcile_n8`) sin crear DB nueva.
    4. Construir `RuntimeReadiness` inmutable y conectar las guardas efectivas en
       `brain_manager` y `skill_manager` cuando fueron proporcionados.
    """
    norm_mode = (input_mode or "TEXT").strip().upper()
    if norm_mode not in {"TEXT", "TTS", "VOICE"}:
        norm_mode = "TEXT"

    conv_mem = getattr(brain_manager, "memory", None) if brain_manager is not None else None
    existing_engine = memory_engine or (
        getattr(brain_manager, "memory_engine", None) if brain_manager is not None else None
    )

    eff_private = bool(
        private_mode
        if private_mode is not None
        else (
            (conv_mem is not None and getattr(conv_mem, "is_private_mode", False) is True)
            or (existing_engine is not None and getattr(existing_engine, "is_private_mode", False) is True)
        )
    )
    if not eff_private:
        eff_allow_history = True
    elif allow_history is not None:
        eff_allow_history = bool(allow_history)
    else:
        conv_allow = conv_mem is None or getattr(conv_mem, "private_allow_history", True) is not False
        eng_allow = existing_engine is None or getattr(existing_engine, "allow_history_reads", True) is not False
        eff_allow_history = bool(conv_allow and eng_allow)

    skill_mgr = getattr(brain_manager, "skill_manager", None) if brain_manager is not None else None

    # 1. N5: Inspección y recuperación fail-closed
    n5_report, n5_assessment, active_orch = inspect_and_recover_n5(
        journal_dir=journal_dir,
        orchestrator=orchestrator,
        brain_manager=brain_manager,
        skill_manager=skill_mgr,
    )

    # 2. N8: Inspección sin creación de DB y reconciliación N5 -> N8
    resolved_n5_dir = Path(n5_report.journal_dir) if n5_report.journal_dir else None
    n8_report, attached_engine = inspect_and_reconcile_n8(
        n5_report=n5_report,
        n5_assessment=n5_assessment,
        db_path=db_path,
        brain_manager=brain_manager,
        existing_memory_engine=existing_engine,
        n5_journal_dir=resolved_n5_dir,
        private_mode=eff_private,
        allow_history=eff_allow_history,
        n8_enabled=n8_enabled,
    )

    readiness = RuntimeReadiness(
        input_mode=norm_mode,
        n5=n5_report,
        n8=n8_report,
        private_mode=eff_private,
        allow_history=eff_allow_history,
    )

    # 3. Cableado efectivo de guardas sobre BrainManager y SkillManager
    bind_readiness_guards(brain_manager, readiness, skill_manager=skill_mgr)

    notice = readiness.format_startup_notice()
    if notice:
        logger.warning(notice)
    else:
        logger.info(
            "RuntimeReadiness [%s]: N5=%s (%s) | N8=%s (%s)",
            norm_mode,
            readiness.n5.status.value,
            readiness.n5.inspection_status.value,
            readiness.n8.status.value,
            readiness.n8.inspection_status.value,
        )

    return StartupInspectionResult(
        readiness=readiness,
        memory_engine=attached_engine,
        n5_assessment=n5_assessment,
        orchestrator=active_orch,
    )
