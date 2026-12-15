"""Adaptador de comandos interactivos de consola para el motor N6 (`/goal` y `/plan`).

Mantiene `main.py` limpio delegando el parsing de comandos y la interacción de
confirmación explícita sin inicializar módulos de voz ni alterar el flujo del resto
de comandos (`/modo`, `/voz`, `/optimizar`, `/rollback`, `/limpiar`, `salir`).
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from src.brain.goal_engine import GoalEngine
from src.brain.goal_models import GoalError
from src.runtime.approval import ApprovalChannel, ConsoleApprovalChannel


class GoalConsoleHandler:
    """Procesa los comandos `/goal` y `/plan` en la consola interactiva de J.A.R.V.I.S."""

    def __init__(
        self,
        *,
        goal_engine: Optional[GoalEngine] = None,
        skill_manager: Any = None,
        brain_manager: Any = None,
        context_engine: Any = None,
        ensure_orchestrator_fn: Optional[Callable[[], Any]] = None,
        memory_capture_service: Any = None,
        memory_capture_service_factory: Optional[Callable[[], Any]] = None,
        memory_engine: Any = None,
        approval_channel: Optional[Any] = None,
        is_private_mode_fn: Optional[Callable[[], bool]] = None,
        allow_history_in_private_fn: Optional[Callable[[], bool]] = None,
        mutable_allowed_fn: Optional[Callable[[], tuple[bool, Optional[str]]]] = None,
        input_fn: Callable[[str], str] = input,
        output_fn: Callable[[str], None] = print,
    ) -> None:
        self._goal_engine: Optional[GoalEngine] = goal_engine
        self._skill_manager = skill_manager
        self._brain_manager = brain_manager
        self._context_engine = context_engine
        self._ensure_orchestrator_fn = ensure_orchestrator_fn
        self._memory_capture_service = memory_capture_service
        self._memory_capture_service_factory = memory_capture_service_factory
        self._memory_engine = memory_engine
        self._approval_channel: Optional[Any] = approval_channel
        self._is_private_mode_fn = is_private_mode_fn
        self._allow_history_in_private_fn = allow_history_in_private_fn
        self._mutable_allowed_fn = mutable_allowed_fn
        self._input_fn = input_fn
        self._output_fn = output_fn
        if self._goal_engine is not None and self._ensure_orchestrator_fn is not None:
            if getattr(self._goal_engine, "_ensure_orchestrator_fn", None) is None:
                self._goal_engine._ensure_orchestrator_fn = self._ensure_orchestrator_fn

    def set_memory_engine(self, memory_engine: Any) -> None:
        """Conecta la instancia única de `MemoryEngine` sin duplicar SQLite."""
        self._memory_engine = memory_engine
        if self._goal_engine is not None:
            self._goal_engine.set_memory_engine(memory_engine)

    def sync_private_mode_exit(self) -> None:
        """Notifica salida de modo privado para descartar almacén efímero y sobres RAM N8."""
        if self._goal_engine is not None:
            self._goal_engine.on_private_mode_exited()

    @property
    def engine(self) -> GoalEngine:
        if self._goal_engine is None:
            self._goal_engine = GoalEngine(
                skill_manager=self._skill_manager,
                brain_manager=self._brain_manager,
                ensure_orchestrator_fn=self._ensure_orchestrator_fn,
                context_engine=self._context_engine,
                memory_capture_service=self._memory_capture_service,
                memory_engine=self._memory_engine,
                approval_channel=self._approval_channel,
                is_private_mode_fn=self._is_private_mode_fn,
                allow_history_in_private_fn=self._allow_history_in_private_fn,
                mutable_allowed_fn=self._mutable_allowed_fn,
                use_ai=False,
            )
        return self._goal_engine

    def _resolve_active_approval_channel(
        self,
        *,
        active_in: Callable[[str], str],
        active_out: Callable[[str], None],
    ) -> Any:
        """Selecciona el `ApprovalChannel` de sesión preservando timeout y aislamiento F01 (I01)."""
        if self._approval_channel is not None:
            if isinstance(self._approval_channel, ConsoleApprovalChannel):
                same_in = active_in is self._approval_channel.input_fn or bool(
                    active_in == self._approval_channel.input_fn
                )
                same_out = active_out is self._approval_channel.output_fn or bool(
                    active_out == self._approval_channel.output_fn
                )
                if not (same_in and same_out):
                    return self._approval_channel.clone(
                        input_fn=active_in,
                        output_fn=active_out,
                    )
            return self._approval_channel
        return ConsoleApprovalChannel(
            input_fn=active_in,
            output_fn=active_out,
        )

    @staticmethod
    def is_goal_command(text: str) -> bool:
        """Indica si la entrada del usuario corresponde a `/goal` o `/plan`."""
        stripped = (text or "").strip().lower()
        return (
            stripped == "/goal"
            or stripped.startswith("/goal ")
            or stripped == "/plan"
            or stripped.startswith("/plan ")
        )

    def handle_command(
        self,
        text: str,
        *,
        input_fn: Optional[Callable[[str], str]] = None,
        output_fn: Optional[Callable[[str], None]] = None,
    ) -> str:
        """Despacha `/goal` y `/plan` retornando la respuesta textual formateada."""
        active_in = input_fn or self._input_fn
        active_out = output_fn or self._output_fn
        stripped = (text or "").strip()
        lowered = stripped.lower()

        try:
            if lowered == "/goal" or lowered.startswith("/goal "):
                raw_goal = stripped[5:].strip()
                if not raw_goal:
                    msg = "Uso: /goal <objetivo en lenguaje natural> (ej: /goal quiero optimizar el rendimiento de mi PC para jugar)"
                    active_out(f"JARVIS: {msg}")
                    return msg

                submission = self.engine.submit_goal(raw_goal)
                if submission.needs_clarification:
                    questions = "\n".join(f"  - {q}" for q in submission.clarification_questions)
                    msg = (
                        "Necesito una breve aclaración antes de construir un plan seguro:\n"
                        f"{questions}\n"
                        "Responde con `/plan aclarar <detalle>` o reformula `/goal <objetivo completo>`."
                    )
                    active_out(f"JARVIS: {msg}")
                    return msg

                assert submission.plan is not None
                summary = self.engine.format_plan_summary(submission.plan)
                msg = (
                    f"{summary}\n"
                    "Plan creado sin ejecutar acciones sensibles. "
                    "Usa `/plan ejecutar` para iniciarlo o `/plan cancelar` para abortarlo."
                )
                active_out(f"JARVIS:\n{msg}")
                return msg

            if lowered == "/plan" or lowered.startswith("/plan "):
                rest = stripped[5:].strip()
                rest_lower = rest.lower()

                if not rest or rest_lower in {"ver", "mostrar"}:
                    active = self.engine.get_active_plan()
                    if active is None:
                        msg = self.engine.format_status_report(None)
                    else:
                        msg = self.engine.format_plan_summary(active)
                    active_out(f"JARVIS:\n{msg}")
                    return msg

                if rest_lower == "estado":
                    msg = self.engine.format_status_report()
                    active_out(f"JARVIS:\n{msg}")
                    return msg

                if rest_lower == "cancelar" or rest_lower.startswith("cancelar "):
                    reason = rest[8:].strip() or "Cancelado por el usuario desde consola."
                    cancelled = self.engine.cancel_active_goal(reason=reason)
                    if cancelled is None:
                        msg = "No había ningún plan activo ni objetivo pendiente para cancelar."
                    else:
                        msg = (
                            f"Plan '{cancelled.plan_id}' cancelado correctamente "
                            f"(estado: {cancelled.goal.status.value})."
                        )
                    active_out(f"JARVIS: {msg}")
                    return msg

                if rest_lower == "aclarar" or rest_lower.startswith("aclarar "):
                    detail = rest[7:].strip()
                    if not detail:
                        msg = "Uso: /plan aclarar <información adicional del objetivo>"
                        active_out(f"JARVIS: {msg}")
                        return msg
                    submission = self.engine.clarify_pending_goal(detail)
                    if submission.needs_clarification:
                        questions = "\n".join(f"  - {q}" for q in submission.clarification_questions)
                        msg = f"Todavía requiero mayor precisión:\n{questions}"
                    else:
                        assert submission.plan is not None
                        msg = (
                            f"{self.engine.format_plan_summary(submission.plan)}\n"
                            "Usa `/plan ejecutar` cuando desees iniciar la ejecución."
                        )
                    active_out(f"JARVIS:\n{msg}")
                    return msg

                if rest_lower in {"ejecutar", "reanudar"}:
                    active = self.engine.get_active_plan()
                    if active is None:
                        msg = "No hay ningún plan activo para ejecutar. Usa `/goal <objetivo>` primero."
                        active_out(f"JARVIS: {msg}")
                        return msg

                    if (
                        self._ensure_orchestrator_fn is not None
                        and getattr(self.engine, "_ensure_orchestrator_fn", None) is None
                    ):
                        self.engine._ensure_orchestrator_fn = self._ensure_orchestrator_fn

                    active_channel: ApprovalChannel | Any = self._resolve_active_approval_channel(
                        active_in=active_in,
                        active_out=active_out,
                    )

                    if rest_lower == "reanudar":
                        self._ensure_memory_capture_service()
                        result = self.engine.resume_plan(
                            active,
                            execute=True,
                            approval_channel=active_channel,
                            input_fn=active_in,
                            strict_approval=False,
                        )
                    else:
                        self._ensure_memory_capture_service()
                        result = self.engine.execute_plan(
                            active,
                            approval_channel=active_channel,
                            input_fn=active_in,
                            strict_approval=False,
                        )
                    if result.stopped_for_approval:
                        msg = (
                            f"Ejecución detenida sin aplicar cambios sensibles: "
                            f"pendientes de confirmación explícita ({', '.join(result.pending_approval_task_ids)})."
                        )
                    else:
                        msg = (
                            f"Ejecución finalizada [{result.final_status.value}]: {result.summary_text}"
                        )
                    active_out(f"JARVIS: {msg}")
                    return msg

                msg = (
                    "Subcomando desconocido para /plan. Opciones: "
                    "/plan | /plan ejecutar | /plan reanudar | /plan estado | /plan cancelar | /plan aclarar <texto>"
                )
                active_out(f"JARVIS: {msg}")
                return msg

        except GoalError as err:
            msg = f"No fue posible procesar el objetivo/plan: {err}"
            active_out(f"JARVIS: {msg}")
            return msg

        msg = "Comando N6 no reconocido."
        active_out(f"JARVIS: {msg}")
        return msg

    def _ensure_memory_capture_service(self) -> None:
        """Crea captura N8 solo al comenzar una ejecución N6 que puede generar evidencia."""
        if self.engine.memory_capture_service is None and self._memory_capture_service_factory is not None:
            service = self._memory_capture_service_factory()
            if service is not None:
                self._memory_capture_service = service
                self.engine.set_memory_capture_service(service)
