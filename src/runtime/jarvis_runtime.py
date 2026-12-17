"""Coordinación explícita del ciclo de vida de una sesión J.A.R.V.I.S.

JarvisRuntime compone la evaluación de disponibilidad con el canal de aprobación
de la sesión. La autorización y ejecución de cambios siguen perteneciendo a N5.
"""

from __future__ import annotations

from enum import Enum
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
        """Evalúa recuperación/readiness una vez y fija el canal para todos los consumidores."""
        with self._lock:
            if self.state in {RuntimeState.READY, RuntimeState.DEGRADED}:
                return self.startup_result
            if self.state is not RuntimeState.NEW:
                raise RuntimeLifecycleError(f"No se puede inicializar desde {self.state.value}.")
            self.state = RuntimeState.INITIALIZING
            created_channel: Optional[ApprovalChannel] = None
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

                if self.state is not RuntimeState.INITIALIZING:
                    raise RuntimeLifecycleError(
                        f"El estado runtime cambió inesperadamente durante initialize ({self.state.value})."
                    )

                self.startup_result = result
                self.approval_channel = resolved_channel
                if self.brain_manager is not None:
                    self.brain_manager.approval_channel = resolved_channel
                self.state = RuntimeState.DEGRADED if degraded else RuntimeState.READY
                return result
            except BaseException:
                self.startup_result = None
                if created_channel is not None:
                    close_fn = getattr(created_channel, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except Exception:
                            pass
                self._close_owned_channel()
                self.approval_channel = None
                if self.state not in {RuntimeState.STOPPING, RuntimeState.STOPPED}:
                    self.state = RuntimeState.FAILED
                raise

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

    def shutdown(self) -> None:
        """Cierra idempotentemente el canal propio, incluso tras un startup parcial."""
        with self._lock:
            if self.state is RuntimeState.STOPPED:
                return
            if self.state is RuntimeState.STOPPING:
                return
            self.state = RuntimeState.STOPPING
            try:
                self._close_owned_channel()
            finally:
                self.state = RuntimeState.STOPPED

    def _close_owned_channel(self) -> None:
        channel = self.approval_channel
        if self._owns_channel and channel is not None:
            self.approval_channel = None
            close_fn = getattr(channel, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    # El cierre no debe ocultar una excepción de inicialización o sesión.
                    pass

