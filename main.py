"""
Módulo Principal de J.A.R.V.I.S.

Modos de inicio:
1. Consola primero (`python main.py`):
   - Inicia en modo texto interactivo sin activar el micrófono ni cargar modelos de voz
     (`faster-whisper`, `SpeechToText`, `AudioRecorder`, `WakeWordDetector`, CUDA STT).
2. Consola con voz de salida (`python main.py --tts`):
   - Permite escribir por consola y escuchar las respuestas mediante `TextToSpeech`,
     sin activar el micrófono ni cargar modelos de reconocimiento de voz.
3. Manos libres completo (`python main.py --voice`):
   - Activa el flujo de voz de dos niveles (Modo Reposo con `WakeWordDetector` + Sesión Activa
     Continua con `AudioRecorder`, `SpeechToText`, `TextToSpeech`, `SoundFX` y `JarvisTray`).
   - Si se pasan `--voice` y `--tts` simultáneamente, `--voice` tiene prioridad.
"""

from __future__ import annotations

import argparse
import inspect
import os
import stat
import time
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from config.prompts import JARVIS_SYSTEM_PROMPT
from config.settings import (
    BRAIN_MODES,
    DEFAULT_BRAIN_MODE,
    DEFAULT_INPUT_MODE,
    SESSION_IDLE_TIMEOUT,
    SESSION_POST_SPEECH_PAUSE,
    SESSION_SILENCE_DURATION,
    SFX_ENABLED,
)
from src.brain.brain_manager import ENGINE_SELECTOR_PROMPT, BrainManager
from src.brain.memory import ConversationMemory
from src.runtime.approval import (
    ApprovalChannel,
    ConsoleApprovalChannel,
    VoiceApprovalChannel,
)
from src.runtime.jarvis_runtime import JarvisRuntime
from src.runtime.readiness import (
    N8InspectionStatus,
    RuntimeReadiness,
    StartupInspectionResult,
    SubsystemReadiness,
    bind_readiness_guards,
    evaluate_runtime_startup,
    inspect_n8_db_file,
    is_mutable_skill_call,
    resolve_runtime_n5_journal_dir,
    resolve_runtime_n8_db_path,
)
from src.session import ActiveSession, SessionEnd, normalize_text
from src.tools.skill_manager import SkillManager
from src.utils.logger import logger

# Comandos directos para salir de la consola interactiva de forma limpia.
CONSOLE_EXIT_COMMANDS: tuple[str, ...] = ("salir", "exit", "chau", "/salir", "/exit")


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """
    Interpreta los argumentos de línea de comandos de J.A.R.V.I.S.

    Prioridad de modos de entrada:
    - Si se indica `--voice`, el modo efectivo es `'VOICE'` (tiene prioridad sobre `--tts`).
    - Si se indica `--tts` (sin `--voice`), el modo efectivo es `'TTS'`.
    - Sin flags, utiliza `DEFAULT_INPUT_MODE` (`'TEXT'` por defecto).
    """
    parser = argparse.ArgumentParser(
        prog="jarvis",
        description="Asistente J.A.R.V.I.S. con arquitectura Multi-Brain (consola primero y voz opcional).",
    )
    parser.add_argument(
        "--tts",
        action="store_true",
        help="Activa síntesis de voz (TTS) para leer las respuestas en modo consola sin usar micrófono.",
    )
    parser.add_argument(
        "--voice",
        action="store_true",
        help="Activa el modo manos libres completo (Wake Word, micrófono, Whisper STT y TTS).",
    )
    parser.add_argument(
        "--mode",
        type=str,
        default=None,
        help="Modo de inteligencia inicial (AUTO, OLLAMA, OLLAMA_UNCENSORED, GEMINI, CLAUDE, GPT, CODEX).",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.voice:
        args.input_mode = "VOICE"
    elif args.tts:
        args.input_mode = "TTS"
    else:
        args.input_mode = DEFAULT_INPUT_MODE if DEFAULT_INPUT_MODE in ("TEXT", "TTS", "VOICE") else "TEXT"

    args.brain_mode = (args.mode or DEFAULT_BRAIN_MODE).strip().upper()
    return args


def _speak_blocking(tts_instance: Any, text: str) -> None:
    """
    Reproduce un texto por TTS de manera bloqueante para evitar solapamientos o eco acústico.
    """
    if tts_instance is None or not text or not text.strip():
        return
    pending = tts_instance.speak(text)
    if pending is not None:
        pending.result()
    while getattr(tts_instance, "is_speaking", False):
        time.sleep(0.04)


def _resolve_existing_n8_db_path(
    *,
    db_path: Optional[Path | str] = None,
) -> Optional[Path]:
    """
    Resuelve la ruta efectiva de la base de datos N8 sin crearla en disco.
    Usa `os.stat()` explícito (nunca `Path.exists()`) para distinguir ausencia real
    (`FileNotFoundError`) de permisos denegados o errores de E/S (fail-closed).
    """
    from config import settings
    from src.memory.models import MemoryPersistenceError

    if not settings.N8_ENABLED:
        return None

    candidate = resolve_runtime_n8_db_path(db_path=db_path)
    if candidate is None:
        return None

    try:
        st = os.stat(str(candidate))
    except FileNotFoundError:
        return None
    except PermissionError as exc:
        raise MemoryPersistenceError(
            f"Permiso denegado al inspeccionar la base de datos N8 '{candidate.name}': {exc}"
        ) from exc
    except OSError as exc:
        raise MemoryPersistenceError(
            f"Error de E/S al inspeccionar la base de datos N8 '{candidate.name}': {exc}"
        ) from exc

    if not stat.S_ISREG(st.st_mode):
        raise MemoryPersistenceError(
            f"La ruta N8 '{candidate.name}' existe pero no es un archivo regular válido."
        )
    return candidate


def _bind_readiness_guards(brain_manager: BrainManager, readiness: RuntimeReadiness) -> None:
    """Conecta `RuntimeReadiness` y la guarda fail-closed conservando el `ToolRegistry` efectivo."""
    bind_readiness_guards(brain_manager, readiness)


def prepare_runtime_startup(
    brain_manager: BrainManager,
    *,
    input_mode: str = "TEXT",
    orchestrator: Optional[Any] = None,
    memory_engine: Optional[Any] = None,
    journal_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
) -> StartupInspectionResult:
    """
    Punto común de inspección y recuperación de arranque compartido por los modos
    TEXT, TTS y VOICE (N9.1 — Tarea 1).

    Garantías:
    - Inspecciona y recupera N5 sin crear directorios ni locks en instalaciones limpias.
    - Detecta `RECOVERY_FAILED` persistido, corrupción de journal, inaccesibilidad y estados ambiguos.
    - Inspecciona N8 sin crear `experiences.db` si no existe y reconcilia N5 -> N8 cuando aplica.
    - No importa módulos de audio, Whisper, CUDA, N6, N7 ni clientes LLM.
    """
    return evaluate_runtime_startup(
        input_mode=input_mode,
        brain_manager=brain_manager,
        orchestrator=orchestrator,
        memory_engine=memory_engine,
        journal_dir=journal_dir,
        db_path=db_path,
    )


def _n5_rollback_execution_provider(
    *,
    journal_dir: Optional[Path | str] = None,
) -> Callable[[], Any]:
    """
    Construye un lector fail-closed del journal N5 sin iniciar recuperación ni usar `Path.exists()`
    (remediación H-01/H-02 y propagación de `journal_dir` explícito N91T1-F01).
    """
    resolved_journal_dir = resolve_runtime_n5_journal_dir(journal_dir=journal_dir)

    def read_journal_assessment() -> Any:
        if resolved_journal_dir is None:
            return ()
        from src.brain.transaction_manager import (
            TransactionJournal,
            inspect_journal_directory_status,
        )

        status = inspect_journal_directory_status(resolved_journal_dir)
        if status == "absent":
            return ()
        return TransactionJournal(
            resolved_journal_dir, create_dirs=False
        ).assess_reconciliation_state()

    return read_journal_assessment


def _ensure_engine_n5_and_privacy_wired(
    engine: Any,
    brain_manager: BrainManager,
    *,
    journal_dir: Optional[Path | str] = None,
) -> Any:
    """Garantiza que cualquier `MemoryEngine` existente tenga proveedor N5, ruta N5 y privacidad vigente."""
    conv_mem = getattr(brain_manager, "memory", None)
    priv_now = bool(conv_mem is not None and getattr(conv_mem, "is_private_mode", False) is True)
    if conv_mem is not None and hasattr(engine, "set_private_mode"):
        if priv_now:
            allow_hist_now = getattr(conv_mem, "private_allow_history", True) is not False
            engine.set_private_mode(enabled=True, allow_history=allow_hist_now)

    resolved_jdir = (
        resolve_runtime_n5_journal_dir(journal_dir=journal_dir)
        if journal_dir is not None
        else None
    )
    if resolved_jdir is not None and hasattr(engine, "register_n5_journal_dir"):
        readiness = getattr(brain_manager, "runtime_readiness", None)
        can_persist_meta = (
            not priv_now
            and (readiness is None or bool(getattr(readiness, "allow_n8_writes", False)))
        )
        try:
            engine.register_n5_journal_dir(resolved_jdir, persist_metadata=can_persist_meta)
        except Exception as reg_err:
            logger.warning("Aviso registrando directorio N5 en MemoryEngine: %s", reg_err)

    if (
        hasattr(engine, "set_n5_rollback_execution_provider")
        and not getattr(engine, "has_n5_rollback_provider", True)
    ):
        engine.set_n5_rollback_execution_provider(
            _n5_rollback_execution_provider(journal_dir=resolved_jdir)
        )
    return engine


def attach_existing_memory_engine(
    brain_manager: BrainManager,
    *,
    memory_engine: Optional[Any] = None,
    db_path: Optional[Path | str] = None,
    journal_dir: Optional[Path | str] = None,
) -> Optional[Any]:
    """
    Conecta perezosamente una única instancia de `MemoryEngine` a `brain_manager` cuando
    `settings.N8_ENABLED` está activo y `experiences.db` ya existe en disco (remediación F-09/H-02).

    Garantías:
    - Respeta `RuntimeReadiness`: si N8 está `BLOCKED` (DB corrupta, inaccesible o incertidumbre N5),
      no intenta reabrir ni recrear la base de datos (fail-closed).
    - Reutiliza cualquier instancia ya existente en `memory_engine` o `brain_manager.memory_engine`.
    - Nunca crea `experiences.db` ni directorios de memoria solo por arrancar J.A.R.V.I.S.
    - Aplica el estado de privacidad actual de `brain_manager.memory` y verifica proveedor N5.
    - Propaga `db_path` y `journal_dir` explícitos sin caer a rutas predeterminadas.
    - No importa ningún módulo de audio, STT, TTS ni GPU.
    """
    readiness = getattr(brain_manager, "runtime_readiness", None)
    if readiness is not None and getattr(readiness, "n8_status", None) in {
        SubsystemReadiness.BLOCKED,
        SubsystemReadiness.DEGRADED,
    }:
        return None

    effective_jdir = journal_dir
    if effective_jdir is None and readiness is not None:
        effective_jdir = getattr(getattr(readiness, "n5", None), "journal_dir", None)
    effective_db = db_path
    if effective_db is None and readiness is not None:
        effective_db = getattr(getattr(readiness, "n8", None), "db_path", None)

    existing = memory_engine or getattr(brain_manager, "memory_engine", None)
    if existing is not None:
        _ensure_engine_n5_and_privacy_wired(existing, brain_manager, journal_dir=effective_jdir)
        if getattr(brain_manager, "memory_engine", None) is None:
            brain_manager.memory_engine = existing
        return existing

    try:
        resolved_existing_db = _resolve_existing_n8_db_path(db_path=effective_db)
    except Exception as probe_err:
        logger.error("Inspección de DB N8 bloqueada (fail-closed): %s", probe_err)
        return None
    if resolved_existing_db is None:
        return None

    from src.memory.engine import MemoryEngine
    from src.memory.store import ExperienceStore

    conv_mem = getattr(brain_manager, "memory", None)
    priv_now = bool(conv_mem is not None and getattr(conv_mem, "is_private_mode", False) is True)
    allow_hist_now = (
        True
        if not priv_now
        else (conv_mem is None or getattr(conv_mem, "private_allow_history", True) is not False)
    )

    resolved_jdir = resolve_runtime_n5_journal_dir(journal_dir=effective_jdir)
    store = ExperienceStore(db_path=resolved_existing_db, auto_initialize=False)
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
        n5_journal_dir=resolved_jdir,
    )
    engine.set_private_mode(enabled=priv_now, allow_history=allow_hist_now)
    _ensure_engine_n5_and_privacy_wired(engine, brain_manager, journal_dir=resolved_jdir)
    brain_manager.memory_engine = engine
    return engine


def _safe_close_resource(resource: Any, method_name: str, *, label: str) -> None:
    """Invoca `resource.<method_name>()` solo si fue inicializado, sin enmascarar excepciones."""
    if resource is None:
        return
    fn = getattr(resource, method_name, None)
    if not callable(fn):
        return
    try:
        fn()
    except Exception as err:
        logger.debug(f"Aviso durante limpieza de {label}: {err}")


def run_console_session(
    brain_manager: BrainManager,
    *,
    enable_tts: bool = False,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    tts_factory: Optional[Callable[[], Any]] = None,
    orchestrator: Optional[Any] = None,
    memory_engine: Optional[Any] = None,
    memory_handler: Optional[Any] = None,
    memory_capture_service: Optional[Any] = None,
    runtime_readiness: Optional[RuntimeReadiness] = None,
    approval_channel: Optional[ApprovalChannel] = None,
    journal_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
) -> None:
    """
    Ejecuta el bucle interactivo por consola (modo texto o texto + TTS).

    Importante para el ahorro de recursos (GTX 1660 6 GB VRAM):
    Esta función jamás importa ni inicializa `SpeechToText`, `faster-whisper`,
    `AudioRecorder` ni `WakeWordDetector`. El motor `TextToSpeech` solo se carga
    si `enable_tts=True` o cuando el usuario ejecuta el comando `/voz`.
    """
    tts_active: bool = bool(enable_tts)
    tts_engine: Any = None
    goal_console_handler: Any = None
    context_engine_instance: Any = None
    memory_engine_instance: Any = None
    memory_console_handler: Any = memory_handler
    memory_capture_instance: Any = memory_capture_service
    scoped_runtime: Optional[JarvisRuntime] = None
    runtime_before_console: Any = getattr(brain_manager, "runtime", None)
    approval_before_console: Any = getattr(brain_manager, "approval_channel", None)
    approval_overwritten_console: bool = False
    console_setup_completed: bool = False
    active_approval_channel: Any = None
    console_cleaned_up: bool = False
    chain_orchestrator: Any = orchestrator
    context_console_handler: Any = None

    def _is_private_mode_active() -> bool:
        conv_priv = (
            brain_manager.memory is not None
            and getattr(brain_manager.memory, "is_private_mode", False) is True
        )
        eng_priv = (
            memory_engine_instance is not None
            and getattr(memory_engine_instance, "is_private_mode", False) is True
        )
        return conv_priv or eng_priv

    def _cleanup_console_session() -> None:
        """Cierre idempotente y seguro del runtime local, NL y TTS sin enmascarar excepciones."""
        nonlocal console_cleaned_up
        if console_cleaned_up:
            return
        console_cleaned_up = True

        if goal_console_handler is not None and _is_private_mode_active():
            try:
                goal_console_handler.sync_private_mode_exit()
            except Exception:
                pass
        # Remediación F-05: al cerrar sesión, si existían invalidaciones de rollback N5
        # encoladas durante modo privado, liberar modo privado y drenar solo los IDs N5
        # (sin escribir nunca datos de la conversación privada).
        if memory_engine_instance is not None and hasattr(
            memory_engine_instance, "has_pending_rollback_invalidations"
        ):
            try:
                if memory_engine_instance.has_pending_rollback_invalidations():
                    if brain_manager.memory is not None and getattr(
                        brain_manager.memory, "is_private_mode", False
                    ):
                        brain_manager.memory.exit_private_mode()
                    memory_engine_instance.set_private_mode(enabled=False, allow_history=True)
                    memory_engine_instance.flush_pending_rollback_invalidations()
            except Exception:
                pass
        _safe_close_resource(tts_engine, "close", label="TTS consola")
        clr_nl_fn = getattr(brain_manager, "clear_nl_subsystems", None)
        if callable(clr_nl_fn):
            try:
                clr_nl_fn()
            except Exception as err:
                logger.debug(f"Aviso limpiando subsistemas NL en consola: {err}")

        runtime_to_clean = scoped_runtime
        if runtime_to_clean is None:
            curr_rt = getattr(brain_manager, "runtime", None)
            if curr_rt is not None and curr_rt is not runtime_before_console:
                runtime_to_clean = curr_rt
        if runtime_to_clean is not None:
            try:
                shutdown_fn = getattr(runtime_to_clean, "shutdown", None)
                if callable(shutdown_fn):
                    shutdown_fn()
            except Exception as err:
                logger.debug(f"Aviso cerrando JarvisRuntime local de consola: {err}")
            try:
                det_rt_fn = getattr(brain_manager, "detach_runtime", None)
                if callable(det_rt_fn):
                    det_rt_fn(runtime_to_clean)
            except Exception as err:
                logger.debug(f"Aviso desvinculando JarvisRuntime local de consola: {err}")
            if approval_overwritten_console and not console_setup_completed:
                try:
                    if getattr(brain_manager, "approval_channel", None) is active_approval_channel:
                        brain_manager.approval_channel = approval_before_console
                except Exception:
                    pass

    try:
        if runtime_readiness is None:
            startup_res = prepare_runtime_startup(
                brain_manager,
                input_mode="TTS" if tts_active else "TEXT",
                orchestrator=orchestrator,
                memory_engine=memory_engine,
                journal_dir=journal_dir,
                db_path=db_path,
            )
            active_readiness: RuntimeReadiness = startup_res.readiness
            if orchestrator is None and startup_res.orchestrator is not None:
                orchestrator = startup_res.orchestrator
                chain_orchestrator = orchestrator
            if memory_engine is None and startup_res.memory_engine is not None:
                memory_engine = startup_res.memory_engine
        else:
            active_readiness = runtime_readiness
            _bind_readiness_guards(brain_manager, active_readiness)

        memory_engine_instance = (
            None
            if active_readiness.n8_status in {SubsystemReadiness.BLOCKED, SubsystemReadiness.DEGRADED}
            else (memory_engine or getattr(brain_manager, "memory_engine", None))
        )
        attached_rt = getattr(brain_manager, "runtime", None)
        if isinstance(attached_rt, JarvisRuntime) and attached_rt.is_operational:
            active_approval_channel = (
                approval_channel
                if approval_channel is not None
                else attached_rt.require_approval_channel()
            )
        else:
            scoped_runtime = JarvisRuntime(
                brain_manager,
                input_mode="TTS" if tts_active else "TEXT",
                approval_channel=approval_channel,
                input_fn=input_fn,
                output_fn=output_fn,
            )
            scoped_runtime.initialize(
                lambda _mgr, *, input_mode: StartupInspectionResult(
                    readiness=active_readiness,
                    orchestrator=chain_orchestrator,
                    memory_engine=memory_engine_instance,
                )
            )
            active_approval_channel = scoped_runtime.require_approval_channel()
        brain_manager.approval_channel = active_approval_channel
        approval_overwritten_console = True

        # Rutas efectivas de la sesión sincronizadas con RuntimeReadiness para evitar
        # cualquier divergencia entre la inspección de arranque y la creación perezosa.
        effective_journal_dir: Optional[Path] = resolve_runtime_n5_journal_dir(
            journal_dir=journal_dir or active_readiness.n5.journal_dir,
            orchestrator=chain_orchestrator,
        )
        effective_db_path: Optional[Path] = resolve_runtime_n8_db_path(
            db_path=db_path or active_readiness.n8.db_path,
            memory_engine=memory_engine_instance,
        )
    except BaseException:
        _cleanup_console_session()
        raise

    def _allow_history_in_private() -> bool:
        if not _is_private_mode_active():
            return True
        conv_allow = (
            brain_manager.memory is None
            or getattr(brain_manager.memory, "private_allow_history", True) is not False
        )
        eng_allow = (
            memory_engine_instance is None
            or getattr(memory_engine_instance, "allow_history_reads", True) is not False
        )
        return conv_allow and eng_allow

    def _ensure_memory_engine() -> Any:
        nonlocal memory_engine_instance
        if memory_engine_instance is None:
            existing_attached = getattr(brain_manager, "memory_engine", None)
            if existing_attached is not None:
                _ensure_engine_n5_and_privacy_wired(
                    existing_attached,
                    brain_manager,
                    journal_dir=effective_journal_dir,
                )
                memory_engine_instance = existing_attached
            else:
                from src.memory.engine import MemoryEngine
                from src.memory.models import MemoryPersistenceError, MemoryPrivateModeError
                from src.memory.store import ExperienceStore

                if active_readiness.n8_status in {
                    SubsystemReadiness.BLOCKED,
                    SubsystemReadiness.DEGRADED,
                }:
                    raise MemoryPersistenceError(
                        active_readiness.n8_block_reason()
                        or "Memoria a largo plazo N8 bloqueada por RuntimeReadiness."
                    )

                # Distinguimos explícitamente archivo ausente (`None`) de inaccesibilidad o error E/S
                # (`MemoryPersistenceError`, que nunca se oculta ni se convierte en ausencia).
                existing_db_on_disk = _resolve_existing_n8_db_path(db_path=effective_db_path)

                conv_mem = brain_manager.memory
                priv_now = bool(conv_mem is not None and getattr(conv_mem, "is_private_mode", False) is True)
                allow_hist_now = (
                    True
                    if not priv_now
                    else (conv_mem is None or getattr(conv_mem, "private_allow_history", True) is not False)
                )

                if existing_db_on_disk is not None:
                    # DB preexistente: validar estructura en solo lectura antes de adjuntar sin recrear.
                    probe_status, probe_error = inspect_n8_db_file(existing_db_on_disk)
                    if probe_status != N8InspectionStatus.VALID_DB:
                        raise MemoryPersistenceError(
                            probe_error
                            or f"Base de datos N8 no utilizable ({probe_status.value})."
                        )
                    store = ExperienceStore(db_path=existing_db_on_disk, auto_initialize=False)
                else:
                    # DB ausente: prohibido inicializar `ExperienceStore(auto_initialize=True)` si
                    # RuntimeReadiness o el modo privado no autorizan escrituras N8.
                    if (
                        not active_readiness.allow_mutable_operations
                        or not active_readiness.allow_n8_writes
                    ):
                        reason = (
                            active_readiness.mutation_block_reason()
                            or active_readiness.n8_block_reason()
                            or "Operaciones de escritura N8 bloqueadas por RuntimeReadiness (allow_n8_writes=False)."
                        )
                        raise MemoryPersistenceError(reason)
                    if priv_now or _is_private_mode_active():
                        raise MemoryPrivateModeError(
                            "Operación de escritura bloqueada en memoria N8 porque el modo privado está activo."
                        )
                    if effective_db_path is None:
                        raise MemoryPersistenceError(
                            "No se pudo resolver una ruta segura para inicializar la base de datos N8."
                        )
                    store = ExperienceStore(db_path=effective_db_path, auto_initialize=True)

                memory_engine_instance = MemoryEngine(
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
                    n5_journal_dir=effective_journal_dir,
                )
                memory_engine_instance.set_private_mode(enabled=priv_now, allow_history=allow_hist_now)
                _ensure_engine_n5_and_privacy_wired(
                    memory_engine_instance,
                    brain_manager,
                    journal_dir=effective_journal_dir,
                )
                brain_manager.memory_engine = memory_engine_instance
        elif getattr(brain_manager, "memory_engine", None) is None:
            brain_manager.memory_engine = memory_engine_instance
        if goal_console_handler is not None and hasattr(goal_console_handler, "set_memory_engine"):
            goal_console_handler.set_memory_engine(memory_engine_instance)
        return memory_engine_instance

    def _resolve_existing_memory_engine() -> Optional[Any]:
        nonlocal memory_engine_instance
        resolved = attach_existing_memory_engine(
            brain_manager,
            memory_engine=memory_engine_instance,
            db_path=effective_db_path,
            journal_dir=effective_journal_dir,
        )
        if resolved is not None:
            memory_engine_instance = resolved
            if goal_console_handler is not None and hasattr(goal_console_handler, "set_memory_engine"):
                goal_console_handler.set_memory_engine(memory_engine_instance)
        return memory_engine_instance

    def _on_private_mode_changed(enabled: bool, _allow_history: bool) -> None:
        if goal_console_handler is not None:
            if not enabled and hasattr(goal_console_handler, "sync_private_mode_exit"):
                goal_console_handler.sync_private_mode_exit()
            elif getattr(goal_console_handler, "_goal_engine", None) is not None:
                goal_console_handler._goal_engine._reconcile_private_state()
        if (
            not enabled
            and memory_engine_instance is not None
            and hasattr(memory_engine_instance, "flush_pending_rollback_invalidations")
        ):
            try:
                memory_engine_instance.flush_pending_rollback_invalidations()
            except Exception as flush_err:
                logger.warning(f"Aviso drenando invalidaciones N5 pendientes al salir de privado: {flush_err}")

    def _ensure_memory_capture_service() -> Optional[Any]:
        nonlocal memory_capture_instance
        if memory_capture_instance is not None:
            return memory_capture_instance
        if (
            active_readiness.n8_status in {SubsystemReadiness.BLOCKED, SubsystemReadiness.DEGRADED}
            or not active_readiness.allow_mutable_operations
        ):
            return None
        from config import settings

        # Remediación H-07: durante el modo privado, la captura automática está bloqueada por
        # política. Si aún no existe `experiences.db` ni una instancia viva de `MemoryEngine`,
        # no debemos crear la base SQLite en disco solo por ejecutar `/plan ejecutar` en privado.
        # En cambio, si `experiences.db` YA existe, la adjuntamos sin crear archivos nuevos para
        # que las invalidaciones obligatorias de seguridad N5/N8 sigan funcionando.
        try:
            existing_db_path = _resolve_existing_n8_db_path(db_path=effective_db_path)
        except Exception as probe_err:
            logger.error("No se puede adjuntar captura N8 por error de DB (fail-closed): %s", probe_err)
            return None
        if (
            (_is_private_mode_active() or not active_readiness.allow_n8_writes)
            and memory_engine_instance is None
            and existing_db_path is None
        ):
            return None

        should_attach = bool(
            memory_engine_instance is not None
            or existing_db_path is not None
            or (settings.N8_ENABLED and settings.N8_AUTO_CAPTURE_ENABLED)
        )
        if not should_attach:
            return None
        from src.memory.capture import ExperienceCaptureService

        target_engine = (
            _resolve_existing_memory_engine()
            if ((_is_private_mode_active() or not active_readiness.allow_n8_writes) and memory_engine_instance is None)
            else _ensure_memory_engine()
        )
        if target_engine is None:
            return None
        memory_capture_instance = ExperienceCaptureService(
            memory_engine=target_engine,
        )
        return memory_capture_instance

    def _ensure_memory_handler() -> Any:
        nonlocal memory_console_handler
        if memory_console_handler is None:
            from src.memory.console import MemoryConsoleHandler

            memory_console_handler = MemoryConsoleHandler(
                # El handler conserva privacidad en RAM y construye el motor solo al ejecutar
                # un comando que efectivamente consulta o modifica N8.
                memory_engine=_resolve_existing_memory_engine(),
                memory_engine_factory=_ensure_memory_engine,
                conversation_memory=brain_manager.memory,
                skill_manager=getattr(brain_manager, "skill_manager", None),
                db_path=effective_db_path,
                on_private_mode_changed=_on_private_mode_changed,
                input_fn=input_fn,
                output_fn=output_fn,
            )
        return memory_console_handler

    def _ensure_context_engine() -> Any:
        nonlocal context_engine_instance
        if context_engine_instance is None:
            from src.context.engine import ContextAwarenessEngine

            context_engine_instance = ContextAwarenessEngine()
        return context_engine_instance

    def _ensure_context_handler() -> Any:
        nonlocal context_console_handler
        if context_console_handler is None:
            from src.context.console import ContextConsoleHandler

            context_console_handler = ContextConsoleHandler(
                context_engine=_ensure_context_engine(),
                output_fn=output_fn,
            )
        return context_console_handler

    def _ensure_orchestrator() -> Any:
        nonlocal chain_orchestrator
        if chain_orchestrator is None:
            from src.brain.chain_orchestrator import ChainOrchestrator

            sm = brain_manager.skill_manager
            fe = sm.skills.get("file_editor") if (sm is not None and hasattr(sm, "skills")) else None
            chain_orchestrator = ChainOrchestrator(
                file_editor=fe,
                brain_manager=brain_manager,
                skill_manager=sm,
                journal_dir=effective_journal_dir,
                memory_capture_service=_ensure_memory_capture_service(),
            )
            if hasattr(chain_orchestrator, "recover_pending_transactions"):
                try:
                    chain_orchestrator.recover_pending_transactions()
                except Exception as rec_err:
                    logger.error(
                        "Fallo crítico al recuperar transacciones pendientes en ChainOrchestrator: %s",
                        rec_err,
                    )
                    raise RuntimeError(
                        "Recuperación transaccional N5 fallida (fail-closed); mutaciones bloqueadas."
                    ) from rec_err
        elif (
            getattr(chain_orchestrator, "memory_capture_service", None) is None
            and hasattr(chain_orchestrator, "set_memory_capture_service")
            and type(chain_orchestrator).__name__ == "ChainOrchestrator"
        ):
            cap_svc = _ensure_memory_capture_service()
            if cap_svc is not None:
                chain_orchestrator.set_memory_capture_service(cap_svc)
        return chain_orchestrator

    def _mutable_allowed_now() -> tuple[bool, Optional[str]]:
        return active_readiness.allow_mutable_operations, active_readiness.mutation_block_reason()

    def _ensure_goal_handler() -> Any:
        nonlocal goal_console_handler
        if goal_console_handler is None:
            from src.brain.goal_console import GoalConsoleHandler

            goal_console_handler = GoalConsoleHandler(
                skill_manager=getattr(brain_manager, "skill_manager", None),
                brain_manager=brain_manager,
                context_engine=_ensure_context_engine(),
                ensure_orchestrator_fn=_ensure_orchestrator,
                memory_capture_service=memory_capture_instance,
                memory_capture_service_factory=_ensure_memory_capture_service,
                memory_engine=(
                    None
                    if active_readiness.n8_status == SubsystemReadiness.BLOCKED
                    else _resolve_existing_memory_engine()
                ),
                approval_channel=active_approval_channel,
                is_private_mode_fn=_is_private_mode_active,
                allow_history_in_private_fn=_allow_history_in_private,
                mutable_allowed_fn=_mutable_allowed_now,
                input_fn=input_fn,
                output_fn=output_fn,
            )
        return goal_console_handler

    def _ensure_tts() -> Any:
        nonlocal tts_engine
        if tts_engine is None:
            if tts_factory is not None:
                tts_engine = tts_factory()
            else:
                from src.audio.tts import TextToSpeech

                tts_engine = TextToSpeech()
        return tts_engine

    try:
        cfg_nl_fn = getattr(brain_manager, "configure_nl_subsystems", None)
        if callable(cfg_nl_fn):
            cfg_nl_fn(
                context_engine_provider=_ensure_context_engine,
                goal_engine_provider=lambda: _ensure_goal_handler().engine,
                memory_engine_provider=(
                    (lambda: None)
                    if active_readiness.n8_status in {SubsystemReadiness.BLOCKED, SubsystemReadiness.DEGRADED}
                    else _resolve_existing_memory_engine
                ),
                is_private_mode_fn=_is_private_mode_active,
                allow_history_in_private_fn=_allow_history_in_private,
            )

        if tts_active:
            try:
                _ensure_tts()
            except Exception as tts_err:
                logger.warning(f"No se pudo inicializar TTS al arranque: {tts_err}")
                tts_active = False

        output_fn("=======================================================")
        output_fn(" J.A.R.V.I.S. — Consola Interactiva Multi-Brain")
        output_fn(" Comandos: /modo | /voz | /contexto | /memoria | /privado | /goal | /plan | /optimizar | /rollback | /limpiar | salir")
        output_fn("=======================================================")
        startup_notice = active_readiness.format_startup_notice()
        if startup_notice:
            output_fn(startup_notice)
        console_setup_completed = True

        while True:
            priv_badge = ""
            if _is_private_mode_active():
                allow_hist = (
                    brain_manager.memory is None
                    or getattr(brain_manager.memory, "private_allow_history", True) is not False
                )
                priv_badge = " | PRIVADO" if allow_hist else " | PRIVADO:sin-historial"
            prompt_label = f"Tu [Modo: {brain_manager.global_mode}{priv_badge}] > "
            try:
                user_raw = input_fn(prompt_label)
            except (EOFError, KeyboardInterrupt):
                output_fn("\n[i] Finalizando sesión de consola de J.A.R.V.I.S. Hasta pronto, señor.")
                break

            if user_raw is None:
                output_fn("\n[i] Entrada cerrada (EOF). Finalizando sesión de J.A.R.V.I.S.")
                break

            text = user_raw.strip()
            if not text:
                continue

            lowered = text.lower()

            # 1. Comandos de salida controlada
            if lowered in CONSOLE_EXIT_COMMANDS:
                farewell = "Entendido, señor. Cerrando sesión de consola."
                output_fn(f"JARVIS: {farewell}")
                if tts_active and tts_engine is not None:
                    try:
                        _speak_blocking(tts_engine, farewell)
                    except Exception:
                        pass
                break

            # 2. Comando /limpiar -> limpia la memoria conversacional
            if lowered in ("/limpiar", "/clear"):
                if brain_manager.memory is not None:
                    brain_manager.memory.clear()
                nl_coord = getattr(brain_manager, "_nl_coordinator", None)
                if nl_coord is not None and hasattr(nl_coord, "clear_pending_clarification"):
                    try:
                        nl_coord.clear_pending_clarification()
                    except Exception:
                        pass
                msg = "Contexto de conversación limpiado, señor."
                output_fn(f"JARVIS: {msg}")
                if tts_active and tts_engine is not None:
                    try:
                        _speak_blocking(tts_engine, msg)
                    except Exception:
                        pass
                continue

            # 3. Comando /voz -> activa o desactiva TTS de forma diferida
            if lowered in ("/voz", "/tts"):
                tts_active = not tts_active
                if tts_active:
                    try:
                        _ensure_tts()
                        msg = "Síntesis de voz (TTS) activada para la sesión, señor."
                    except Exception as err:
                        tts_active = False
                        msg = f"No fue posible inicializar el sintetizador de voz: {err}"
                else:
                    msg = "Síntesis de voz (TTS) desactivada. Continuamos solo por texto, señor."
                output_fn(f"JARVIS: {msg}")
                if tts_active and tts_engine is not None:
                    try:
                        _speak_blocking(tts_engine, msg)
                    except Exception:
                        pass
                continue

            # 4. Comando /modo [opción] -> consulta o selecciona el motor de inteligencia
            if lowered == "/modo" or lowered.startswith("/modo "):
                arg = text[5:].strip()
                if not arg:
                    brain_manager.awaiting_mode_choice = True
                    modes_str = ", ".join(BRAIN_MODES)
                    output_fn(f"[Modo actual: {brain_manager.global_mode} | Disponibles: {modes_str}]")
                    output_fn(f"JARVIS: {ENGINE_SELECTOR_PROMPT}")
                    if tts_active and tts_engine is not None:
                        try:
                            _speak_blocking(tts_engine, ENGINE_SELECTOR_PROMPT)
                        except Exception:
                            pass
                else:
                    _, _, reply = brain_manager.set_mode_by_choice(arg)
                    output_fn(f"JARVIS: {reply}")
                    if tts_active and tts_engine is not None:
                        try:
                            _speak_blocking(tts_engine, reply)
                        except Exception:
                            pass
                continue

            # 4b. Comando /optimizar <juego o ruta> -> ejecuta simulación y solicita aprobación explícita
            if lowered == "/optimizar" or lowered.startswith("/optimizar "):
                if not active_readiness.allow_mutable_operations:
                    output_fn(f"JARVIS: {active_readiness.mutation_block_reason()}")
                    continue
                if _is_private_mode_active():
                    output_fn(
                        "JARVIS: Operación '/optimizar' rechazada durante el modo privado porque "
                        "requiere registrar journals y respaldos persistentes en disco. Salga de `/privado` antes, señor."
                    )
                    continue
                target_arg = text[len("/optimizar") :].strip()
                if not target_arg:
                    msg = (
                        "Uso: /optimizar <nombre_del_juego_o_ruta_de_archivo>. "
                        "Ejemplo: /optimizar CyberGame"
                    )
                    output_fn(f"JARVIS: {msg}")
                    continue

                orch = _ensure_orchestrator()
                try:
                    prep = orch.prepare_interactive_optimization(target_arg)
                except Exception as opt_err:
                    output_fn(f"JARVIS: No fue posible preparar la optimización, señor: {opt_err}")
                    continue

                status = prep.get("status")
                if status != "awaiting_approval":
                    msg = str(prep.get("message") or "No se generaron cambios aplicables.")
                    output_fn(f"JARVIS: {msg}")
                    if status == "ambiguous" and prep.get("matches"):
                        for idx_m, m_path in enumerate(prep["matches"], start=1):
                            output_fn(f"  [{idx_m}] {m_path}")
                    continue

                output_fn(str(prep["formatted_preview"]))
                plan = prep["plan"]
                sim = prep["simulation"]
                approval_hash = str(sim["approval_hash"])

                try:
                    confirm_raw = input_fn(
                        "¿Desea aplicar estos cambios? [s/n o IDs ej. op-001]: "
                    )
                except (EOFError, KeyboardInterrupt):
                    orch.cancel_plan(plan.execution_id, reason="Cancelado por interrupción de entrada.")
                    output_fn("\nJARVIS: Operación cancelada sin modificar archivos, señor.")
                    continue

                choice = (confirm_raw or "").strip()
                choice_low = choice.lower()
                if choice_low in ("s", "si", "sí", "y", "yes", "aplicar", "autorizar"):
                    selected_ids = None
                elif choice_low.startswith("op-"):
                    selected_ids = [
                        tok.strip() for tok in choice.split(",") if tok.strip()
                    ]
                else:
                    orch.cancel_plan(plan.execution_id, reason="Rechazado por el usuario en consola.")
                    output_fn(
                        "JARVIS: Plan cancelado, señor. No se realizó ninguna modificación en disco."
                    )
                    continue

                try:
                    auth_kwargs: dict[str, Any] = {
                        "approval_hash": approval_hash,
                        "selected_operation_ids": selected_ids,
                        "input_fn": input_fn,
                    }
                    try:
                        auth_sig = inspect.signature(orch.authorize_plan_interactively)
                        if "approval_channel" in auth_sig.parameters or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD
                            for p in auth_sig.parameters.values()
                        ):
                            auth_kwargs["approval_channel"] = active_approval_channel
                    except (TypeError, ValueError):
                        auth_kwargs["approval_channel"] = active_approval_channel

                    auth_token = orch.authorize_plan_interactively(
                        plan,
                        **auth_kwargs,
                    )
                    exec_res = orch.execute_approved_plan(
                        plan,
                        approval_hash=approval_hash,
                        authorization_token=auth_token,
                        approved_operation_ids=selected_ids,
                    )
                    summary_msg = (
                        f"{exec_res['summary']} "
                        f"(ID de ejecución para rollback: {exec_res['execution_id']})"
                    )
                    output_fn(f"[ChainOrchestrator: {exec_res['state']}]")
                    output_fn(f"JARVIS: {summary_msg}")
                    if tts_active and tts_engine is not None:
                        try:
                            _speak_blocking(tts_engine, summary_msg)
                        except Exception:
                            pass
                except Exception as exec_err:
                    output_fn(
                        f"JARVIS: Se produjo un problema al ejecutar el plan y se protegió el archivo: {exec_err}"
                    )
                continue

            # 4c. Comando /rollback <execution_id> -> restaura los archivos desde sus backups verificados
            if lowered == "/rollback" or lowered.startswith("/rollback "):
                if not active_readiness.allow_mutable_operations:
                    output_fn(f"JARVIS: {active_readiness.mutation_block_reason()}")
                    continue
                if _is_private_mode_active():
                    output_fn(
                        "JARVIS: Operación '/rollback' rechazada durante el modo privado porque "
                        "modifica el estado persistente del journal transaccional. Salga de `/privado` antes, señor."
                    )
                    continue
                exec_id_arg = text[len("/rollback") :].strip()
                if not exec_id_arg:
                    output_fn(
                        "JARVIS: Por favor indique el ID de ejecución a revertir (ej. /rollback exec-123456), señor."
                    )
                    continue

                orch = _ensure_orchestrator()
                try:
                    rb_res = orch.rollback_execution(exec_id_arg)
                    count_rb = len(rb_res.get("restored_files") or [])
                    msg = (
                        f"Rollback completado con verificación SHA-256 para '{exec_id_arg}' "
                        f"({count_rb} archivo(s) restaurado(s) a su estado original), señor."
                    )
                    output_fn(f"[ChainOrchestrator: {rb_res['state']}]")
                    output_fn(f"JARVIS: {msg}")
                except Exception as rb_err:
                    output_fn(
                        f"JARVIS: No fue posible completar el rollback para '{exec_id_arg}', señor: {rb_err}"
                    )
                continue

            # 4.5 Comandos N6 (/goal y /plan) -> en modo privado opera sobre EphemeralGoalStore en RAM
            if lowered == "/goal" or lowered.startswith("/goal ") or lowered == "/plan" or lowered.startswith("/plan "):
                handler = _ensure_goal_handler()
                goal_reply = handler.handle_command(text, input_fn=input_fn, output_fn=output_fn)
                if tts_active and tts_engine is not None and goal_reply and not _is_private_mode_active():
                    try:
                        _speak_blocking(tts_engine, goal_reply)
                    except Exception:
                        pass
                continue

            # 4.6 Comandos N7 (/contexto y /context) -> observación contextual del entorno en solo lectura
            if (
                lowered == "/contexto"
                or lowered.startswith("/contexto ")
                or lowered == "/context"
                or lowered.startswith("/context ")
            ):
                try:
                    ctx_handler = _ensure_context_handler()
                    ctx_reply = ctx_handler.handle_command(text, output_fn=output_fn)
                except Exception as ctx_err:
                    ctx_reply = f"Consulta contextual rechazada o no disponible: {ctx_err}"
                    output_fn(f"JARVIS: {ctx_reply}")
                if tts_active and tts_engine is not None and ctx_reply:
                    try:
                        _speak_blocking(tts_engine, ctx_reply)
                    except Exception:
                        pass
                continue

            # 4.7 Comandos N8.2 (/memoria, /privado, /incognito) -> ciclo de vida de memoria y modo privado
            if (
                lowered == "/memoria"
                or lowered.startswith("/memoria ")
                or lowered == "/privado"
                or lowered.startswith("/privado ")
                or lowered == "/incognito"
                or lowered.startswith("/incognito ")
            ):
                if lowered == "/memoria" or lowered.startswith("/memoria "):
                    from src.memory.console import (
                        MEMORY_HELP_SUBCOMMANDS,
                        MEMORY_MUTATING_SUBCOMMANDS,
                        MEMORY_READ_SUBCOMMANDS,
                    )

                    mem_rest = text[len("/memoria") :].strip()
                    mem_sub = mem_rest.split(maxsplit=1)[0].lower() if mem_rest else ""
                    is_mem_help = (not mem_sub) or (mem_sub in MEMORY_HELP_SUBCOMMANDS)
                    if not is_mem_help:
                        # 1) Subcomandos mutantes: exigir explícitamente allow_mutable_operations
                        #    y allow_n8_writes antes de instanciar MemoryHandler/MemoryEngine/Store.
                        if mem_sub in MEMORY_MUTATING_SUBCOMMANDS:
                            if not active_readiness.allow_mutable_operations:
                                output_fn(f"JARVIS: {active_readiness.mutation_block_reason()}")
                                continue
                            if active_readiness.n8_status in {
                                SubsystemReadiness.BLOCKED,
                                SubsystemReadiness.DEGRADED,
                            }:
                                output_fn(f"JARVIS: {active_readiness.n8_block_reason()}")
                                continue
                            if not active_readiness.allow_n8_writes:
                                reason = (
                                    active_readiness.mutation_block_reason()
                                    or active_readiness.n8_block_reason()
                                    or "[Bloqueado - Modo Privado] Operación de escritura bloqueada en memoria N8 por RuntimeReadiness (allow_n8_writes=False)."
                                )
                                output_fn(f"JARVIS: {reason}")
                                continue
                        # 2) Subcomandos de lectura: respetar allow_n8_reads y nunca crear experiences.db.
                        elif mem_sub in MEMORY_READ_SUBCOMMANDS:
                            if active_readiness.n8_status in {
                                SubsystemReadiness.BLOCKED,
                                SubsystemReadiness.DEGRADED,
                            }:
                                output_fn(f"JARVIS: {active_readiness.n8_block_reason()}")
                                continue
                            if not active_readiness.allow_history or (
                                _is_private_mode_active() and not _allow_history_in_private()
                            ):
                                existing_priv_engine = _resolve_existing_memory_engine()
                                if existing_priv_engine is not None and hasattr(
                                    existing_priv_engine,
                                    "_ensure_pending_invalidations_applied_for_read",
                                ):
                                    try:
                                        existing_priv_engine._ensure_pending_invalidations_applied_for_read()
                                    except Exception as rec_err:
                                        output_fn(f"JARVIS: [Error] {rec_err}")
                                        continue
                                output_fn(
                                    "JARVIS: [Advertencia] Lectura histórica bloqueada porque `/privado --sin-historial` está activo."
                                )
                                continue
                            if not active_readiness.allow_n8_reads:
                                try:
                                    existing_for_read = _resolve_existing_n8_db_path(
                                        db_path=effective_db_path
                                    )
                                except Exception as probe_err:
                                    output_fn(f"JARVIS: [Error] {probe_err}")
                                    continue
                                if memory_engine_instance is None and existing_for_read is None:
                                    output_fn(
                                        "JARVIS: Memoria a largo plazo N8 sin base de datos inicializada "
                                        "(allow_n8_reads=False); no se creó `experiences.db`."
                                    )
                                    continue
                        # 3) Subcomandos desconocidos: rechazo conservador antes de crear motor o DB.
                        else:
                            if active_readiness.n8_status in {
                                SubsystemReadiness.BLOCKED,
                                SubsystemReadiness.DEGRADED,
                            }:
                                output_fn(f"JARVIS: {active_readiness.n8_block_reason()}")
                                continue
                            if (
                                not active_readiness.allow_mutable_operations
                                or not active_readiness.allow_n8_writes
                            ):
                                block_msg = (
                                    active_readiness.mutation_block_reason()
                                    or active_readiness.n8_block_reason()
                                    or "Operación sobre memoria N8 bloqueada por RuntimeReadiness."
                                )
                                output_fn(
                                    f"JARVIS: [Error] Subcomando '/memoria {mem_sub}' desconocido y rechazado de forma conservadora. {block_msg}"
                                )
                                continue
                            output_fn(
                                f"JARVIS: [Error] Subcomando '/memoria {mem_sub}' desconocido. Use `/memoria ayuda`."
                            )
                            continue
                mem_handler = _ensure_memory_handler()
                mem_reply = mem_handler.handle_command(text, input_fn=input_fn, output_fn=output_fn)
                if tts_active and tts_engine is not None and mem_reply and not _is_private_mode_active():
                    try:
                        _speak_blocking(tts_engine, mem_reply)
                    except Exception:
                        pass
                continue

            # 5. Procesamiento del turno mediante BrainManager (selector -> skills locales -> LLM)
            # Remediación F-09: conectar perezosamente MemoryEngine si `experiences.db` ya existe
            # en disco (sin crearla nunca si no existe y respetando el estado privado y RuntimeReadiness).
            if active_readiness.n8_status not in {SubsystemReadiness.BLOCKED, SubsystemReadiness.DEGRADED}:
                _resolve_existing_memory_engine()
            turn_result = brain_manager.process_turn(text, voice_mode=tts_active)

            if turn_result.selection_source == "ONE_SHOT":
                output_fn(
                    f"[One-Shot: {turn_result.effective_mode} | Modo global conservado: {brain_manager.global_mode}]"
                )
            if turn_result.fallback_info:
                output_fn(f"[Fallback] {turn_result.fallback_info}")
            if turn_result.diagnostic_line:
                output_fn(turn_result.diagnostic_line)

            output_fn(f"JARVIS: {turn_result.response}")

            if tts_active and tts_engine is not None:
                try:
                    _speak_blocking(tts_engine, turn_result.response)
                except Exception as speak_err:
                    logger.debug(f"Aviso en locución TTS de consola: {speak_err}")

    finally:
        _cleanup_console_session()


def run_voice_session(
    brain_manager: BrainManager,
    *,
    runtime_readiness: Optional[RuntimeReadiness] = None,
    approval_channel: Optional[ApprovalChannel] = None,
    journal_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
) -> None:
    """
    Ejecuta el flujo de voz manos libres completo de dos niveles (`--voice`).
    Realiza importaciones diferidas para que los módulos de micrófono, Whisper y Wake Word
    solo se carguen cuando el usuario elige explícitamente el modo de voz.
    """
    from config.wake_config import WAKE_WORD_THRESHOLD
    from src.audio.recorder import AudioRecorder
    from src.audio.sfx import SoundFX
    from src.audio.stt import SpeechToText
    from src.audio.tts import TextToSpeech
    from src.audio.wake_word import WakeWordDetector
    from src.ui.tray import JarvisTray

    logger.info("=== Inicializando Modo Manos Libres (--voice) de J.A.R.V.I.S. ===")

    memory = brain_manager.memory or ConversationMemory(max_turns=8)
    skill_manager = brain_manager.skill_manager or SkillManager()
    brain_manager.memory = memory
    brain_manager.skill_manager = skill_manager

    # Variables de sesión inicializadas antes del try unificado para evitar cleanup sobre no inicializados.
    scoped_voice_runtime: Optional[JarvisRuntime] = None
    runtime_before_voice: Any = getattr(brain_manager, "runtime", None)
    approval_before_voice: Any = getattr(brain_manager, "approval_channel", None)
    approval_overwritten_voice: bool = False
    voice_setup_completed: bool = False
    active_voice_approval_channel: Any = None
    voice_context_engine: Any = None
    wake_detector: Any = None
    recorder: Any = None
    stt: Any = None
    tts: Any = None
    sfx: Any = None
    tray: Any = None
    voice_cleaned_up: bool = False

    def _cleanup_voice_session() -> None:
        """Garantiza cierre idempotente del runtime, subsistemas NL y recursos de audio sin ocultar errores."""
        nonlocal voice_cleaned_up
        if voice_cleaned_up:
            return
        voice_cleaned_up = True

        eng_voice = getattr(brain_manager, "memory_engine", None)
        if eng_voice is not None and hasattr(eng_voice, "has_pending_rollback_invalidations"):
            try:
                if eng_voice.has_pending_rollback_invalidations():
                    if getattr(memory, "is_private_mode", False):
                        memory.exit_private_mode()
                    eng_voice.set_private_mode(enabled=False, allow_history=True)
                    eng_voice.flush_pending_rollback_invalidations()
            except Exception as err:
                logger.debug(f"Aviso drenando invalidaciones N5 en cleanup de voz: {err}")

        _safe_close_resource(wake_detector, "stop", label="WakeWordDetector")
        _safe_close_resource(recorder, "close", label="AudioRecorder")
        _safe_close_resource(stt, "close", label="SpeechToText")
        _safe_close_resource(tts, "close", label="TextToSpeech")
        _safe_close_resource(sfx, "close", label="SoundFX")
        _safe_close_resource(tray, "stop", label="JarvisTray")
        _safe_close_resource(voice_context_engine, "close", label="ContextAwarenessEngine voz")

        clr_voice_nl_fn = getattr(brain_manager, "clear_nl_subsystems", None)
        if callable(clr_voice_nl_fn):
            try:
                clr_voice_nl_fn()
            except Exception as err:
                logger.debug(f"Aviso limpiando subsistemas NL en voz: {err}")

        runtime_to_clean = scoped_voice_runtime
        if runtime_to_clean is None:
            curr_voice_rt = getattr(brain_manager, "runtime", None)
            if curr_voice_rt is not None and curr_voice_rt is not runtime_before_voice:
                runtime_to_clean = curr_voice_rt
        if runtime_to_clean is not None:
            try:
                shutdown_fn = getattr(runtime_to_clean, "shutdown", None)
                if callable(shutdown_fn):
                    shutdown_fn()
            except Exception as err:
                logger.debug(f"Aviso cerrando JarvisRuntime local de voz: {err}")
            try:
                det_voice_rt_fn = getattr(brain_manager, "detach_runtime", None)
                if callable(det_voice_rt_fn):
                    det_voice_rt_fn(runtime_to_clean)
            except Exception as err:
                logger.debug(f"Aviso desvinculando JarvisRuntime local de voz: {err}")
            if approval_overwritten_voice and not voice_setup_completed:
                try:
                    if getattr(brain_manager, "approval_channel", None) is active_voice_approval_channel:
                        brain_manager.approval_channel = approval_before_voice
                except Exception:
                    pass

    def _ensure_voice_context_engine() -> Any:
        nonlocal voice_context_engine
        if voice_context_engine is None:
            from src.context.engine import ContextAwarenessEngine

            voice_context_engine = ContextAwarenessEngine()
        return voice_context_engine

    try:
        # Punto común de inspección y recuperación N5 -> N8 antes de habilitar el ciclo de voz.
        if runtime_readiness is None:
            startup_res = prepare_runtime_startup(
                brain_manager,
                input_mode="VOICE",
                journal_dir=journal_dir,
                db_path=db_path,
            )
            active_readiness: RuntimeReadiness = startup_res.readiness
        else:
            active_readiness = runtime_readiness
            _bind_readiness_guards(brain_manager, active_readiness)

        attached_voice_rt = getattr(brain_manager, "runtime", None)
        if isinstance(attached_voice_rt, JarvisRuntime) and attached_voice_rt.is_operational:
            active_voice_approval_channel = (
                approval_channel
                if approval_channel is not None
                else attached_voice_rt.require_approval_channel()
            )
        else:
            scoped_voice_runtime = JarvisRuntime(
                brain_manager,
                input_mode="VOICE",
                approval_channel=approval_channel,
                output_fn=print,
            )
            scoped_voice_runtime.initialize(
                lambda _mgr, *, input_mode: StartupInspectionResult(
                    readiness=active_readiness,
                )
            )
            active_voice_approval_channel = scoped_voice_runtime.require_approval_channel()
        brain_manager.approval_channel = active_voice_approval_channel
        approval_overwritten_voice = True

        cfg_voice_nl_fn = getattr(brain_manager, "configure_nl_subsystems", None)
        if callable(cfg_voice_nl_fn):
            cfg_voice_nl_fn(
                context_engine_provider=_ensure_voice_context_engine,
                memory_engine_provider=lambda: (
                    None
                    if active_readiness.n8_status in {SubsystemReadiness.BLOCKED, SubsystemReadiness.DEGRADED}
                    else getattr(brain_manager, "memory_engine", None)
                ),
            )

        startup_notice = active_readiness.format_startup_notice()
        if startup_notice:
            print(startup_notice)

        wake_detector = WakeWordDetector(threshold=WAKE_WORD_THRESHOLD)
        recorder = AudioRecorder(sample_rate=16000)
        stt = SpeechToText()
        tts = TextToSpeech()
        sfx = SoundFX(enabled=SFX_ENABLED)
        voice_effective_db = db_path or active_readiness.n8.db_path
        voice_effective_jdir = journal_dir or active_readiness.n5.journal_dir
        if active_readiness.n8_status not in {SubsystemReadiness.BLOCKED, SubsystemReadiness.DEGRADED}:
            attach_existing_memory_engine(
                brain_manager,
                db_path=voice_effective_db,
                journal_dir=voice_effective_jdir,
            )

        # System Tray reactivo con callback de limpieza de memoria
        def on_tray_clear_memory() -> None:
            memory.clear()
            nl_coord = getattr(brain_manager, "_nl_coordinator", None)
            if nl_coord is not None and hasattr(nl_coord, "clear_pending_clarification"):
                try:
                    nl_coord.clear_pending_clarification()
                except Exception:
                    pass
            logger.info("[Tray] Memoria conversacional reseteada por el usuario.")

        tray = JarvisTray(on_clear_memory=on_tray_clear_memory)
        try:
            tray.start()
        except Exception as tray_error:
            logger.warning(f"No se pudo iniciar el System Tray: {tray_error}")

        # Mantenemos compatibilidad con el IntentRouter clásico para las órdenes habladas ambiguas
        intent_router = brain_manager.intent_router

        logger.info("Sistema J.A.R.V.I.S. en línea y en espera pasiva.")
        logger.info("Diga 'Hey Jarvis' una sola vez para iniciar una conversación continua.")
        logger.info("Protocolos disponibles: 'Protocolo de trabajo', 'Protocolo diagnóstico', 'Protocolo silencio'.")
        voice_setup_completed = True

        def speak_blocking(text: str) -> None:
            _speak_blocking(tts, text)

        def listen_step() -> str | None:
            while tts.is_speaking:
                time.sleep(0.04)

            audio_path = recorder.record_command(
                initial_timeout=SESSION_IDLE_TIMEOUT,
                silence_duration=SESSION_SILENCE_DURATION,
            )
            if not audio_path or not os.path.isfile(audio_path):
                return None

            try:
                transcript = stt.transcribe(audio_path)
                return transcript
            finally:
                if os.path.exists(audio_path):
                    try:
                        os.remove(audio_path)
                    except Exception as err:
                        logger.debug(f"Aviso eliminando temporal: {err}")

        def respond_step(user_transcript: str) -> str:
            """
            Procesa una orden hablada dentro de la sesión activa usando BrainManager
            (selector de motor -> habilidades locales -> deliberación/motores con fallback).
            """
            if active_readiness.n8_status not in {SubsystemReadiness.BLOCKED, SubsystemReadiness.DEGRADED}:
                attach_existing_memory_engine(
                    brain_manager,
                    db_path=voice_effective_db,
                    journal_dir=voice_effective_jdir,
                )
            result = brain_manager.process_turn(user_transcript, voice_mode=True, sfx=sfx)
            if result.fallback_info:
                print(f"[Fallback] {result.fallback_info}")
            if result.diagnostic_line:
                print(result.diagnostic_line)
            return result.response or "A su disposición, señor."

        try:
            while True:
                if tray.is_exit_requested:
                    print("\n[+] Cierre ordenado solicitado desde la bandeja del sistema.")
                    tray.set_state("hablando")
                    speak_blocking("Entendido señor. Apagando sistemas desde la bandeja del sistema.")
                    break

                while tts.is_speaking:
                    time.sleep(0.05)
                time.sleep(0.35)

                tray.set_state("reposo")
                print("-" * 55)
                print("[Modo Reposo] En espera pasiva. Diga 'Hey Jarvis' para activar.")

                is_wake_detected = wake_detector.listen_for_wake_word()
                if not is_wake_detected:
                    continue

                logger.info("[+] Wake Word detectada. Activando sesión continua...")
                sfx.wake()
                tray.set_state("escuchando")
                print("[Sesión Activa] J.A.R.V.I.S. en línea y escuchando continuamente...")

                session = ActiveSession(
                    listen=listen_step,
                    respond=respond_step,
                    speak=speak_blocking,
                    sfx=sfx,
                    set_state=tray.set_state,
                    should_abort=lambda: tray.is_exit_requested,
                    post_speech_pause=SESSION_POST_SPEECH_PAUSE,
                )
                session_result = session.run()

                if session_result == SessionEnd.EXIT:
                    logger.info("[Sesión] Salida solicitada por voz.")
                    break
                elif session_result == SessionEnd.ABORT:
                    logger.info("[Sesión] Cierre abortado por la bandeja del sistema.")
                    break
                else:
                    logger.info(f"[Sesión] Fin de sesión continua ({session_result.value}). Volviendo a Modo Reposo.")

        except KeyboardInterrupt:
            print("\n\n[i] Interrupción de teclado detectada (Ctrl + C).")
            try:
                wake_detector.stop()
                tray.set_state("hablando")
                speak_blocking("Apagando sistemas por comando de usuario. Que tenga un buen día, señor.")
            except Exception:
                pass

    finally:
        _cleanup_voice_session()

    print("\n=== Sesión de J.A.R.V.I.S. finalizada correctamente ===")


def main(argv: Optional[Sequence[str]] = None) -> None:
    """
    Punto de entrada principal de J.A.R.V.I.S.
    Inicia por defecto en consola de texto ligera; activa TTS con `--tts` o voz completa con `--voice`.
    """
    args = parse_args(argv)
    logger.info(f"=== Inicializando J.A.R.V.I.S. (Entrada: {args.input_mode} | Cerebro: {args.brain_mode}) ===")

    memory = ConversationMemory(max_turns=8)
    skill_manager = SkillManager()
    brain_manager = BrainManager(
        initial_mode=args.brain_mode,
        skill_manager=skill_manager,
        memory=memory,
        lazy_init=True,
    )

    runtime = JarvisRuntime(brain_manager, input_mode=args.input_mode)
    try:
        startup_result = runtime.initialize(prepare_runtime_startup)
        if args.input_mode == "VOICE":
            run_voice_session(
                brain_manager,
                runtime_readiness=runtime.readiness,
                approval_channel=runtime.require_approval_channel(),
            )
        else:
            run_console_session(
                brain_manager,
                enable_tts=(args.input_mode == "TTS"),
                orchestrator=startup_result.orchestrator,
                memory_engine=startup_result.memory_engine,
                runtime_readiness=runtime.readiness,
                approval_channel=runtime.require_approval_channel(),
            )
    except KeyboardInterrupt:
        logger.info("Interrupción solicitada; cerrando runtime de forma ordenada.")
    finally:
        runtime.shutdown()


if __name__ == "__main__":
    main()
