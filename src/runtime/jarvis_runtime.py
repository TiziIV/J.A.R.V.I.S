"""Coordinación explícita del ciclo de vida de una sesión J.A.R.V.I.S.

JarvisRuntime compone la evaluación de disponibilidad con el canal de aprobación
de la sesión. La autorización y ejecución de cambios siguen perteneciendo a N5.
"""

from __future__ import annotations

from enum import Enum
import secrets
import threading
from typing import Any, Callable, Optional

from src.runtime.approval import (
    ApprovalChannel,
    ConsoleApprovalChannel,
    UnavailableApprovalChannel,
    VoiceApprovalChannel,
    resolve_approval_channel,
)
from src.runtime.readiness import SubsystemReadiness


class RuntimeState(str, Enum):
    """Estados observables del arranque y cierre de una sesión runtime."""

    NEW = "NEW"
    INITIALIZING = "INITIALIZING"
    READY = "READY"
    DEGRADED = "DEGRADED"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    FAILED = "FAILED"


class RuntimeLifecycleError(RuntimeError):
    """La operación solicitada no es válida para el estado runtime actual."""


class JarvisRuntime:
    """Coordina readiness, canal compartido y una única sesión de consola/voz.

    El `brain_manager` y los servicios inyectados son externos: el runtime no los
    cierra. Sí cierra el canal que crea, que es el único recurso que posee.
    """

    def __init__(
        self,
        brain_manager: Any,
        *,
        input_mode: str = "TEXT",
        approval_channel: Optional[ApprovalChannel] = None,
        input_fn: Callable[[str], str] = input,
        output_fn: Callable[[str], None] = print,
    ) -> None:
        if input_mode is not None and not isinstance(input_mode, str):
            raise ValueError("input_mode debe ser TEXT, TTS o VOICE.")
        mode = (input_mode or "TEXT").strip().upper()
        if mode not in {"TEXT", "TTS", "VOICE"}:
            raise ValueError("input_mode debe ser TEXT, TTS o VOICE.")
        self.brain_manager = brain_manager
        self.input_mode = mode
        self._provided_channel = approval_channel
        self._input_fn = input_fn
        self._output_fn = output_fn
        self._owns_channel = approval_channel is None
        self.approval_channel: Optional[ApprovalChannel] = None
        self.startup_result: Optional[Any] = None
        self.state = RuntimeState.NEW
        self._lock = threading.RLock()
        # Eventos de coordinación para que hilos concurrentes en `initialize()` o `shutdown()`
        # esperen la finalización real sin mantener `self._lock` durante operaciones externas.
        self._init_done = threading.Event()
        self._init_done.set()
        self._init_owner_tid: Optional[int] = None
        self._shutdown_event = threading.Event()
        self._shutdown_owner_tid: Optional[int] = None
        self._session_id: Optional[str] = None
        self._proposal_secret: Optional[bytes] = None
        self.nl_coordinator: Optional[Any] = None
        self.tool_dispatcher: Optional[Any] = None
        if self.brain_manager is not None:
            attach_fn = getattr(self.brain_manager, "attach_runtime", None)
            if callable(attach_fn):
                attach_fn(self)

    @property
    def is_operational(self) -> bool:
        """Indica si la sesión del runtime se encuentra inicializada y operativa (`READY` o `DEGRADED`)."""
        with self._lock:
            return (
                self.state in {RuntimeState.READY, RuntimeState.DEGRADED}
                and self._session_id is not None
                and self._proposal_secret is not None
            )

    @property
    def session_id(self) -> Optional[str]:
        """Devuelve el identificador efímero de sesión activa o `None` si no está operativo."""
        with self._lock:
            if self.state not in {RuntimeState.READY, RuntimeState.DEGRADED}:
                return None
            return self._session_id

    def require_active_session(self) -> tuple[str, bytes]:
        """Exige una sesión runtime inicializada y activa; falla cerrado en cualquier otro estado."""
        with self._lock:
            if self.state in {RuntimeState.NEW, RuntimeState.INITIALIZING}:
                raise RuntimeLifecycleError("JarvisRuntime aún no está inicializado.")
            if self.state is RuntimeState.FAILED:
                raise RuntimeLifecycleError("JarvisRuntime falló durante la inicialización.")
            if self.state in {RuntimeState.STOPPING, RuntimeState.STOPPED}:
                raise RuntimeLifecycleError("JarvisRuntime se encuentra detenido.")
            if self._session_id is None or self._proposal_secret is None:
                raise RuntimeLifecycleError("La sesión activa de JarvisRuntime no está disponible.")
            return self._session_id, self._proposal_secret

    @property
    def readiness(self) -> Any:
        """Devuelve la instancia única producida por la inspección de arranque."""
        with self._lock:
            if (
                self.startup_result is None
                or self.state in {RuntimeState.NEW, RuntimeState.INITIALIZING, RuntimeState.FAILED}
            ):
                raise RuntimeLifecycleError("RuntimeReadiness aún no está disponible.")
            return self.startup_result.readiness

    def initialize(self, startup: Callable[..., Any]) -> Any:
        """Evalúa recuperación/readiness una vez y fija el canal para todos los consumidores.

        Tanto la invocación de `startup` como cualquier rollback externo (invalidación de
        componentes y cierre de canales propios) se ejecutan fuera de `self._lock` para
        eliminar estructuralmente toda inversión de locks `Runtime._lock -> Dispatcher._lock`.
        Los hilos concurrentes esperan en `self._init_done` hasta que el primer hilo concluya.
        """
        current_tid = threading.get_ident()
        while True:
            with self._lock:
                if self.state in {RuntimeState.READY, RuntimeState.DEGRADED}:
                    return self.startup_result
                if self.state is RuntimeState.INITIALIZING:
                    if self._init_owner_tid == current_tid:
                        raise RuntimeLifecycleError(
                            f"No se puede inicializar desde {self.state.value}."
                        )
                    wait_init = self._init_done
                elif self.state is RuntimeState.NEW:
                    self.state = RuntimeState.INITIALIZING
                    self._init_owner_tid = current_tid
                    self._init_done.clear()
                    wait_init = None
                else:
                    raise RuntimeLifecycleError(
                        f"No se puede inicializar desde {self.state.value}."
                    )
            if wait_init is not None:
                wait_init.wait()
                continue
            break

        created_channel: Optional[ApprovalChannel] = None
        assigned_brain_channel = False
        previous_brain_channel: Any = None
        has_previous_brain_channel = False
        try:
            result = startup(self.brain_manager, input_mode=self.input_mode)
            readiness = getattr(result, "readiness", None) if result is not None else None
            if readiness is None:
                raise RuntimeLifecycleError("El startup no produjo RuntimeReadiness válido.")
            statuses = (readiness.n5_status, readiness.n8_status)
            degraded = any(
                status in {SubsystemReadiness.BLOCKED, SubsystemReadiness.DEGRADED}
                for status in statuses
            )
            if self._provided_channel is not None:
                resolved_channel = resolve_approval_channel(self._provided_channel)
            else:
                created_channel = self._create_channel()
                resolved_channel = resolve_approval_channel(created_channel)

            with self._lock:
                if self.state is not RuntimeState.INITIALIZING:
                    raise RuntimeLifecycleError(
                        f"El estado runtime cambió inesperadamente durante initialize ({self.state.value})."
                    )
                if self.brain_manager is not None:
                    has_previous_brain_channel = hasattr(self.brain_manager, "approval_channel")
                    if has_previous_brain_channel:
                        previous_brain_channel = getattr(self.brain_manager, "approval_channel")
                    self.brain_manager.approval_channel = resolved_channel
                    assigned_brain_channel = True
                    attach_fn = getattr(self.brain_manager, "attach_runtime", None)
                    if callable(attach_fn):
                        attach_fn(self)
                # Publicamos identidad de sesión, readiness, canal y estado operativo atómicamente.
                self._session_id = f"rtsess_{secrets.token_hex(12)}"
                self._proposal_secret = secrets.token_bytes(32)
                self.startup_result = result
                self.approval_channel = resolved_channel
                self.state = RuntimeState.DEGRADED if degraded else RuntimeState.READY
                return result
        except BaseException:
            rollback_dispatcher: Optional[Any] = None
            rollback_coordinator: Optional[Any] = None
            rollback_channels: list[ApprovalChannel] = []
            with self._lock:
                self._session_id = None
                self._proposal_secret = None
                self.startup_result = None
                if created_channel is not None:
                    rollback_channels.append(created_channel)
                if self._owns_channel and self.approval_channel is not None:
                    rollback_channels.append(self.approval_channel)
                self.approval_channel = None
                if assigned_brain_channel and self.brain_manager is not None:
                    try:
                        if has_previous_brain_channel:
                            self.brain_manager.approval_channel = previous_brain_channel
                        else:
                            self.brain_manager.approval_channel = None
                    except Exception:
                        pass
                # Si `shutdown()` ya tomó el control (`STOPPING`/`STOPPED`), ese flujo realizará
                # la invalidación única de sesión; aquí cerramos únicamente los canales locales.
                shutdown_owns_invalidation = self.state in {
                    RuntimeState.STOPPING,
                    RuntimeState.STOPPED,
                }
                if not shutdown_owns_invalidation:
                    self.state = RuntimeState.FAILED
                    rollback_dispatcher = self.tool_dispatcher
                    rollback_coordinator = self.nl_coordinator

            # Ejecutamos limpieza e invalidación externa estrictamente fuera de `self._lock`.
            self._run_external_cleanup(
                dispatcher=rollback_dispatcher,
                coordinator=rollback_coordinator,
                channels=rollback_channels,
                reason="JarvisRuntime falló durante initialize(); rollback aplicado.",
            )
            raise
        finally:
            with self._lock:
                self._init_owner_tid = None
                self._init_done.set()

    def _create_channel(self) -> ApprovalChannel:
        if self.input_mode == "VOICE":
            return VoiceApprovalChannel(notify_fn=self._output_fn)
        return ConsoleApprovalChannel(input_fn=self._input_fn, output_fn=self._output_fn)

    def require_approval_channel(self) -> ApprovalChannel:
        """Exige un canal efectivo; jamás sustituye aprobación humana por fallback."""
        with self._lock:
            if self.state not in {RuntimeState.READY, RuntimeState.DEGRADED} or self.approval_channel is None:
                raise RuntimeLifecycleError("Canal de aprobación no disponible; operación sensible bloqueada.")
            return self.approval_channel

    @staticmethod
    def _run_external_cleanup(
        *,
        dispatcher: Optional[Any],
        coordinator: Optional[Any],
        channels: list[ApprovalChannel],
        reason: str,
    ) -> None:
        """Ejecuta invalidación de componentes y cierre de canales propios sin sostener `self._lock`."""
        if dispatcher is not None:
            inv_fn = getattr(dispatcher, "invalidate_session", None)
            if callable(inv_fn):
                try:
                    inv_fn(reason=reason)
                except Exception:
                    pass
        if coordinator is not None:
            clr_fn = getattr(coordinator, "clear_session_state", None)
            if callable(clr_fn):
                try:
                    clr_fn()
                except Exception:
                    pass
        seen_channel_ids: set[int] = set()
        for ch in channels:
            cid = id(ch)
            if cid in seen_channel_ids:
                continue
            seen_channel_ids.add(cid)
            close_fn = getattr(ch, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    # El cierre no debe ocultar una excepción primaria ni impedir la transición final.
                    pass

    def _invalidate_session_components(self) -> None:
        """Limpia estados temporales y revoca solicitudes en vuelo fuera de `self._lock`."""
        with self._lock:
            dispatcher = self.tool_dispatcher
            coordinator = self.nl_coordinator
        self._run_external_cleanup(
            dispatcher=dispatcher,
            coordinator=coordinator,
            channels=[],
            reason="JarvisRuntime cerrado o invalidado.",
        )

    def shutdown(self) -> None:
        """Cierra idempotentemente el canal propio e invalida la sesión activa.

        Los invocadores concurrentes mientras el cierre está en `STOPPING` esperan en
        `self._shutdown_event` hasta que la invalidación externa y el cierre de recursos
        hayan concluido y el estado publicado sea `STOPPED`.
        """
        current_tid = threading.get_ident()
        dispatcher: Optional[Any] = None
        coordinator: Optional[Any] = None
        channels_to_close: list[ApprovalChannel] = []
        wait_init_event: Optional[threading.Event] = None

        with self._lock:
            if self.state is RuntimeState.STOPPED:
                return
            if self.state is RuntimeState.STOPPING:
                if self._shutdown_owner_tid == current_tid:
                    # Reentrada desde un callback externo en el mismo hilo: evita autodeadlock.
                    return
                wait_shutdown = self._shutdown_event
            else:
                wait_shutdown = None
                if not self._init_done.is_set() and self._init_owner_tid not in (None, current_tid):
                    wait_init_event = self._init_done
                self.state = RuntimeState.STOPPING
                self._session_id = None
                self._proposal_secret = None
                self._shutdown_owner_tid = current_tid
                self._shutdown_event.clear()
                # El estado STOPPING y la sesión revocada se publican atómicamente. Las
                # llamadas externas quedan fuera del lock para evitar el ciclo Runtime→Dispatcher.
                dispatcher = self.tool_dispatcher
                coordinator = self.nl_coordinator
                if self._owns_channel and self.approval_channel is not None:
                    channels_to_close.append(self.approval_channel)
                    self.approval_channel = None

        if wait_shutdown is not None:
            wait_shutdown.wait()
            return

        try:
            if wait_init_event is not None:
                # Esperamos a que un `initialize()` concurrente aborte y cierre su canal local.
                wait_init_event.wait()
                with self._lock:
                    dispatcher = self.tool_dispatcher
                    coordinator = self.nl_coordinator
                    if self._owns_channel and self.approval_channel is not None:
                        channels_to_close.append(self.approval_channel)
                        self.approval_channel = None

            self._run_external_cleanup(
                dispatcher=dispatcher,
                coordinator=coordinator,
                channels=channels_to_close,
                reason="JarvisRuntime cerrado o invalidado.",
            )
        finally:
            with self._lock:
                self.state = RuntimeState.STOPPED
                self._shutdown_owner_tid = None
                self._shutdown_event.set()

    def _close_owned_channel(self) -> None:
        channel: Optional[ApprovalChannel] = None
        with self._lock:
            if self._owns_channel and self.approval_channel is not None:
                channel = self.approval_channel
                self.approval_channel = None
        if channel is not None:
            self._run_external_cleanup(
                dispatcher=None,
                coordinator=None,
                channels=[channel],
                reason="Cierre de canal propio de JarvisRuntime.",
            )

