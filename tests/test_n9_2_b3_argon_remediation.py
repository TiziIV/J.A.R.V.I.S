"""Suite integral de remediación Argon para N9.2 / Bloque 3.

Cubre de forma 100% determinista y aislada (sin tocar `jarvis_system.log`, `data/`,
`.env` ni abrir aplicaciones o navegadores reales):
1. `TestArgonB3AppLauncher`: whitelist exacta normalizada, `shell=False` y rechazo de
   metacaracteres/entradas parciales o desconocidas.
2. `TestArgonB3LifecycleAndConcurrency`: `shutdown()` concurrente esperando hasta `STOPPED`,
   rollback de `initialize()` sin inversión de locks `Runtime._lock -> Dispatcher._lock`,
   reentrada en el mismo hilo y carrera `dispatch()` vs `shutdown()` coordinada con `Event`/`Barrier`.
3. `TestArgonB3AntireplayStateMachine`: estados explícitos `ProposalReplayState`, purga TTL
   exclusiva de terminales expirados, cero fugas en retornos tempranos/errores/excepciones,
   capacidad máxima fail-closed (>2048 intentos sin DoS permanente), rechazo de transiciones
   inválidas/duplicadas y carrera concurrente de dos hilos registrando la misma propuesta.
4. `TestArgonB3WebSearchGoverned`: política `SYSTEM_STATE` / `SENSITIVE_OPERATION` /
   `requires_approval_by_default=True`, flujo de consola y modo voz fail-closed, denegación,
   aprobación con mock de `webbrowser.open`, sesión cruzada, manipulación durante espera,
   invalidación de sesión y ausencia de rutas alternativas en `NaturalLanguageCoordinator`.
5. `TestArgonB3N5DiskFilesGuarantees`: rechazo temprano en `GovernedToolDispatcher` de
   `file_editor` (`modify`, `backup`, `rollback`, `update_key`) y `document_export` sin
   efectos persistentes, preservando canales `GOVERNED_N5_CHAIN` y `GOAL_SUPERVISOR`.
6. `TestArgonB3MidApprovalParameterIntegrity`: manipulación de parámetros (mutación in-place
   y reemplazo de referencia) durante la espera en `input_fn` y cruce de decisiones.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from pathlib import Path
import secrets
import shutil
import tempfile
import threading
from types import SimpleNamespace
from typing import Any, Callable, Optional
import unittest
from unittest.mock import patch
import uuid

from config import settings
from skills.base_skill import BaseSkill
from skills.document_export_skill import DocumentExportSkill
from skills.file_editor_skill import (
    AuditLogger,
    BackupManager,
    FileEditorSkill,
    compute_sha256_file,
)
from skills.system_skills import AppLauncherSkill, WebSearchSkill
from src.brain.brain_manager import BrainManager
from src.brain.memory import ConversationMemory
from src.runtime import (
    ApprovalChannel,
    ApprovalCoordinator,
    ApprovalDecision,
    ApprovalDecisionStatus,
    ApprovalRequest,
    ConsoleApprovalChannel,
    CoordinationStatus,
    GovernedDispatchStatus,
    GovernedToolDispatcher,
    JarvisRuntime,
    NaturalLanguageCoordinator,
    PreparedToolDispatch,
    RuntimeLifecycleError,
    RuntimeState,
    SubsystemReadiness,
    UnavailableApprovalChannel,
    VoiceApprovalChannel,
    compute_parameters_fingerprint,
    compute_proposal_digest,
    evaluate_runtime_startup,
)
from src.runtime.readiness import (
    N5InspectionStatus,
    N5ReadinessReport,
    N8InspectionStatus,
    N8ReadinessReport,
    RuntimeReadiness,
)
from src.runtime.tool_dispatcher import ProposalReplayState
from src.tools.skill_manager import SkillManager
from src.tools.tool_registry import (
    ExecutionChannel,
    MutabilityScope,
    ToolRegistry,
    ToolRiskLevel,
)
from tests.logger_isolation import IsolatedLoggingContext, snapshot_protected_paths


REPO_ROOT: Path = Path(settings.BASE_DIR).resolve()


class _ControlledClock:
    """Reloj monotónico inyectable para pruebas deterministas de TTL sin `time.sleep`."""

    def __init__(self, initial: float = 1000.0) -> None:
        self._lock = threading.Lock()
        self.current = float(initial)

    def __call__(self) -> float:
        with self._lock:
            return self.current

    def advance(self, seconds: float) -> float:
        with self._lock:
            self.current += float(seconds)
            return self.current


class _TrustedReadOnlyTimeSkill(BaseSkill):
    """Doble determinista de solo lectura para `system_time`."""

    def __init__(self, *, fail_exc: Optional[Exception] = None) -> None:
        super().__init__(
            name="system_time",
            description="Hora determinista aislada.",
            parameters={"type": "object", "properties": {}, "required": []},
        )
        self.calls: list[dict[str, Any]] = []
        self.fail_exc = fail_exc

    def execute(self, **kwargs: Any) -> str:
        self.calls.append(dict(kwargs))
        if self.fail_exc is not None:
            raise self.fail_exc
        return "Son las 12:00 en sandbox."


class _TrustedSensitiveAppSkill(BaseSkill):
    """Doble determinista de `app_launcher` sin lanzar procesos reales."""

    def __init__(self, *, fail_exc: Optional[Exception] = None) -> None:
        super().__init__(
            name="app_launcher",
            description="Lanzador aislado.",
            parameters={
                "type": "object",
                "properties": {"app_name": {"type": "string"}},
                "required": ["app_name"],
            },
        )
        self.calls: list[dict[str, Any]] = []
        self.fail_exc = fail_exc

    def execute(self, **kwargs: Any) -> str:
        self.calls.append(dict(kwargs))
        if self.fail_exc is not None:
            raise self.fail_exc
        return f"Abriendo {kwargs.get('app_name')}, señor."


class _UntrustedHomonymSkill(BaseSkill):
    """Clase homónima no vinculada en `ToolRegistry` para forzar `BLOCKED_IDENTITY`."""

    def __init__(self, name: str) -> None:
        super().__init__(
            name=name,
            description="Impostor no registrado.",
            parameters={"type": "object", "properties": {}, "required": []},
        )
        self.executed = False

    def execute(self, **_kwargs: Any) -> str:
        self.executed = True
        raise AssertionError("Jamás debe ejecutarse una skill con identidad inválida.")


def _make_startup_result(
    *,
    n5: SubsystemReadiness = SubsystemReadiness.READY,
    n8: SubsystemReadiness = SubsystemReadiness.READY,
    input_mode: str = "TEXT",
) -> SimpleNamespace:
    readiness = RuntimeReadiness(
        input_mode=input_mode,
        n5=N5ReadinessReport(
            status=n5,
            inspection_status=(
                N5InspectionStatus.EMPTY_CLEAN
                if n5 in {SubsystemReadiness.READY, SubsystemReadiness.READY_CLEAN}
                else N5InspectionStatus.RECOVERY_FAILED
            ),
            blocking_reasons=() if n5 in {SubsystemReadiness.READY, SubsystemReadiness.READY_CLEAN} else ("N5 bloqueado en prueba",),
        ),
        n8=N8ReadinessReport(
            status=n8,
            inspection_status=(
                N8InspectionStatus.READY_RECONCILED
                if n8 in {SubsystemReadiness.READY, SubsystemReadiness.READY_CLEAN}
                else N8InspectionStatus.CORRUPT_DB
            ),
            blocking_reasons=() if n8 in {SubsystemReadiness.READY, SubsystemReadiness.READY_CLEAN} else ("N8 bloqueado en prueba",),
        ),
    )
    return SimpleNamespace(readiness=readiness)


def _mint_signed_proposal(
    *,
    runtime: JarvisRuntime,
    tool_id: str,
    skill_class_name: str,
    parameters: dict[str, Any],
    execution_channel: ExecutionChannel = ExecutionChannel.DIRECT_SKILL,
    effective_risk: ToolRiskLevel = ToolRiskLevel.LOW_RISK_EXECUTION,
    effective_mutability: MutabilityScope = MutabilityScope.NONE,
    is_mutable: bool = False,
    requires_approval: bool = False,
    requires_chain_orchestrator: bool = False,
    created_at_monotonic: float = 1000.0,
    ttl_seconds: float = 60.0,
    coordinator: Optional[NaturalLanguageCoordinator] = None,
    proposal_id: Optional[str] = None,
) -> PreparedToolDispatch:
    """Construye una propuesta `PreparedToolDispatch` firmada con la sesión activa del runtime."""
    session_id, signing_key = runtime.require_active_session()
    pid = proposal_id or f"prop_{secrets.token_hex(12)}"
    params_copy = dict(parameters)
    fp = compute_parameters_fingerprint(params_copy)
    digest = compute_proposal_digest(
        proposal_id=pid,
        session_id=session_id,
        tool_id=tool_id,
        skill_class_name=skill_class_name,
        execution_channel=execution_channel,
        effective_risk=effective_risk,
        effective_mutability=effective_mutability,
        is_mutable=is_mutable,
        requires_approval=requires_approval,
        requires_chain_orchestrator=requires_chain_orchestrator,
        parameters_fingerprint=fp,
        created_at_monotonic=float(created_at_monotonic),
        ttl_seconds=float(ttl_seconds),
    )
    signature = hmac.new(signing_key, digest.encode("utf-8"), hashlib.sha256).hexdigest()
    if coordinator is not None:
        with coordinator._lock:
            coordinator._issued_proposals[pid] = session_id
    return PreparedToolDispatch(
        tool_id=tool_id,
        skill_class_name=skill_class_name,
        parameters=params_copy,
        execution_channel=execution_channel,
        effective_risk=effective_risk,
        effective_mutability=effective_mutability,
        is_mutable=is_mutable,
        requires_approval=requires_approval,
        requires_chain_orchestrator=requires_chain_orchestrator,
        authorized=False,
        executed=False,
        proposal_id=pid,
        session_id=session_id,
        created_at_monotonic=float(created_at_monotonic),
        ttl_seconds=float(ttl_seconds),
        parameters_fingerprint=fp,
        proposal_digest=digest,
        issuer_signature=signature,
    )


class _IsolatedArgonRemediationBase(unittest.TestCase):
    """Base común con aislamiento de logging y verificación SHA-256 de archivos protegidos."""

    def setUp(self) -> None:
        super().setUp()
        self._old_env = os.environ.get("JARVIS_ENV")
        os.environ["JARVIS_ENV"] = "test"
        self._protected_before = snapshot_protected_paths(base_dir=REPO_ROOT)
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis_argon_rem_")
        self.tmp_root = Path(self._tmp.name).resolve()
        self._log_ctx = IsolatedLoggingContext(self.tmp_root / "logs")
        self._log_ctx.__enter__()
        self.addCleanup(self._cleanup_base)

    def _cleanup_base(self) -> None:
        try:
            self._log_ctx.__exit__(None, None, None)
        finally:
            if self._old_env is None:
                os.environ.pop("JARVIS_ENV", None)
            else:
                os.environ["JARVIS_ENV"] = self._old_env
            self._tmp.cleanup()
            after = snapshot_protected_paths(base_dir=REPO_ROOT)
            self.assertEqual(
                after,
                self._protected_before,
                "Las pruebas de remediación Argon jamás deben alterar archivos protegidos.",
            )

    def _build_runtime_and_dispatcher(
        self,
        *,
        input_mode: str = "TEXT",
        input_fn: Callable[[str], str] = lambda _p: "no",
        approval_channel: Optional[ApprovalChannel] = None,
        clock: Optional[_ControlledClock] = None,
        n5_status: SubsystemReadiness = SubsystemReadiness.READY,
        time_fail_exc: Optional[Exception] = None,
        app_fail_exc: Optional[Exception] = None,
        use_real_web_search: bool = False,
        with_coordinator: bool = False,
    ) -> dict[str, Any]:
        eff_clock = clock or _ControlledClock(1000.0)
        workspace = self.tmp_root / f"ws_{uuid.uuid4().hex[:8]}"
        backups = self.tmp_root / f"bk_{uuid.uuid4().hex[:8]}"
        exports = self.tmp_root / f"ex_{uuid.uuid4().hex[:8]}"
        audit_file = self.tmp_root / f"audit_{uuid.uuid4().hex[:8]}.jsonl"
        for d in (workspace, backups, exports):
            d.mkdir(parents=True, exist_ok=True)

        audit = AuditLogger(log_file=audit_file)
        editor = FileEditorSkill(
            authorized_roots=[workspace, backups],
            backup_dir=backups,
            audit_logger=audit,
            backup_manager=BackupManager(audit_logger=audit),
            sleep_fn=lambda _s: None,
        )
        doc_skill = DocumentExportSkill(allowed_roots=[exports])
        time_double = _TrustedReadOnlyTimeSkill(fail_exc=time_fail_exc)
        app_double = _TrustedSensitiveAppSkill(fail_exc=app_fail_exc)
        web_skill = WebSearchSkill()

        bindings: dict[str, type[BaseSkill]] = {
            "system_time": _TrustedReadOnlyTimeSkill,
            "app_launcher": _TrustedSensitiveAppSkill,
        }
        registry = ToolRegistry.default_core_registry().with_trusted_test_bindings(bindings)
        sm = SkillManager(
            core_skill_overrides={
                "file_editor": editor,
                "document_export": doc_skill,
                "web_search": web_skill,
            }
        )
        sm.set_tool_registry(registry)
        sm.skills["system_time"] = time_double
        sm.skills["app_launcher"] = app_double
        if use_real_web_search:
            sm.skills["web_search"] = web_skill

        bm = BrainManager(
            initial_mode="OLLAMA",
            skill_manager=sm,
            memory=ConversationMemory(max_turns=4, storage_file=None, auto_save=False),
            allow_cloud_fallback=False,
            lazy_init=True,
        )

        eff_channel = approval_channel
        if eff_channel is None and input_mode != "VOICE":
            eff_channel = ConsoleApprovalChannel(
                input_fn=input_fn,
                output_fn=lambda _m: None,
                coordinator=ApprovalCoordinator(clock_fn=eff_clock),
            )

        rt = JarvisRuntime(
            bm,
            input_mode=input_mode,
            approval_channel=eff_channel,
            input_fn=input_fn,
            output_fn=lambda _m: None,
        )
        rt.initialize(lambda *_a, **_kw: _make_startup_result(n5=n5_status))
        self.addCleanup(rt.shutdown)

        coord: Optional[NaturalLanguageCoordinator] = None
        if with_coordinator:
            coord = NaturalLanguageCoordinator(
                runtime=rt,
                skill_manager=sm,
                clock_fn=eff_clock,
            )

        dispatcher = GovernedToolDispatcher(
            runtime=rt,
            skill_manager=sm,
            coordinator=coord,
            clock_fn=eff_clock,
        )
        return {
            "runtime": rt,
            "dispatcher": dispatcher,
            "coordinator": coord,
            "skill_manager": sm,
            "registry": registry,
            "clock": eff_clock,
            "time_skill": time_double,
            "app_skill": app_double,
            "web_skill": web_skill,
            "file_editor": editor,
            "doc_skill": doc_skill,
            "workspace": workspace,
            "backups": backups,
            "exports": exports,
            "audit_file": audit_file,
        }


class TestArgonB3AppLauncher(_IsolatedArgonRemediationBase):
    """Fase 4: seguridad estricta de AppLauncherSkill (whitelist exacta y `shell=False`)."""

    def setUp(self) -> None:
        super().setUp()
        self.skill = AppLauncherSkill()

    def test_exact_name_and_registered_alias_launch_without_shell(self) -> None:
        for alias in ("Bloc de notas", "NOTEPAD"):
            with self.subTest(alias=alias), patch("skills.system_skills.subprocess.Popen") as popen:
                result = self.skill.execute(app_name=alias)
                self.assertIn("Abriendo", result)
                popen.assert_called_once_with(["notepad.exe"], shell=False)

    def test_short_partial_unknown_and_ambiguous_names_are_rejected(self) -> None:
        for name in ("c", "cal", "notes", "unknown app", "code.exe"):
            with self.subTest(name=name), patch("skills.system_skills.subprocess.Popen") as popen:
                result = self.skill.execute(app_name=name)
                self.assertIn("no tengo registrada", result)
                popen.assert_not_called()

    def test_no_user_input_is_interpreted_as_a_command(self) -> None:
        with patch("skills.system_skills.subprocess.Popen") as popen:
            self.skill.execute(app_name="calc & whoami")
        popen.assert_not_called()

    def test_web_search_metadata_requires_approval_for_browser_effect(self) -> None:
        definition = ToolRegistry.default_core_registry().get("web_search")
        self.assertIsNotNone(definition)
        assert definition is not None
        classification = ToolRegistry.default_core_registry().classify_call(
            "web_search", {"query": "prueba"}
        )
        self.assertEqual(classification.mutability, MutabilityScope.SYSTEM_STATE)
        self.assertEqual(classification.risk_level, ToolRiskLevel.SENSITIVE_OPERATION)
        self.assertTrue(definition.requires_approval_by_default)

    def test_all_registered_aliases_use_exact_argv_and_shell_false(self) -> None:
        expected_map = {
            "  bloc de notas  ": ["notepad.exe"],
            "calculadora": ["calc.exe"],
            "CALC": ["calc.exe"],
            "visual studio code": ["code"],
            "vs code": ["code"],
            "code": ["code"],
            "navegador": ["msedge.exe"],
            "edge": ["msedge.exe"],
            "chrome": ["chrome.exe"],
            "explorador": ["explorer.exe"],
            "paint": ["mspaint.exe"],
        }
        for alias, argv in expected_map.items():
            with self.subTest(alias=alias), patch("skills.system_skills.subprocess.Popen") as popen:
                out = self.skill.execute(app_name=alias)
                self.assertIn("Abriendo", out)
                popen.assert_called_once_with(argv, shell=False)

    def test_metacharacters_paths_control_chars_and_invalid_types_are_rejected(self) -> None:
        hostile_inputs: list[Any] = [
            "notepad && whoami",
            "calc | dir",
            "code; calc",
            "$(calc)",
            "`calc`",
            "notepad.exe",
            r"C:\Windows\System32\notepad.exe",
            "notepad\x00",
            "bloc de notas extra",
            "",
            "   ",
            None,
            12345,
        ]
        for bad in hostile_inputs:
            with self.subTest(bad=bad), patch("skills.system_skills.subprocess.Popen") as popen:
                _ = self.skill.execute(app_name=bad)
                popen.assert_not_called()


class TestArgonB3LifecycleAndConcurrency(_IsolatedArgonRemediationBase):
    """Fase 2: lifecycle determinista de JarvisRuntime y eliminación del deadlock AB-BA."""

    def test_01_concurrent_shutdown_waits_until_stopped_and_runs_cleanup_once(self) -> None:
        """Prueba 1 obligatoria: segundo hilo en `shutdown()` espera hasta `STOPPED` real."""
        in_invalidate = threading.Event()
        release_invalidate = threading.Event()
        invalidate_calls = 0
        close_calls = 0
        state_seen_on_t2_exit: list[RuntimeState] = []
        errors: list[BaseException] = []

        class _BlockingDispatcher:
            def invalidate_session(self, *, reason: str = "") -> None:
                nonlocal invalidate_calls
                invalidate_calls += 1
                # La reentrada en el mismo hilo durante shutdown no debe autodeadlockear.
                runtime.shutdown()
                in_invalidate.set()
                assert release_invalidate.wait(timeout=5.0), "Timeout esperando liberación en prueba."

        runtime = JarvisRuntime(SimpleNamespace(), input_mode="TEXT", input_fn=lambda _: "no")
        runtime.tool_dispatcher = _BlockingDispatcher()
        runtime.initialize(lambda *_a, **_kw: _make_startup_result())
        owned_ch = runtime.require_approval_channel()
        self.assertIsInstance(owned_ch, ConsoleApprovalChannel)
        orig_close = owned_ch.close

        def _counted_close() -> None:
            nonlocal close_calls
            close_calls += 1
            orig_close()

        owned_ch.close = _counted_close  # type: ignore[method-assign]

        t1_done = threading.Event()
        t2_done = threading.Event()

        def _t1() -> None:
            try:
                runtime.shutdown()
            except BaseException as exc:
                errors.append(exc)
            finally:
                t1_done.set()

        def _t2() -> None:
            try:
                self.assertTrue(in_invalidate.wait(timeout=5.0))
                runtime.shutdown()
                state_seen_on_t2_exit.append(runtime.state)
            except BaseException as exc:
                errors.append(exc)
            finally:
                t2_done.set()

        th1 = threading.Thread(target=_t1)
        th2 = threading.Thread(target=_t2)
        th1.start()
        th2.start()

        self.assertTrue(in_invalidate.wait(timeout=5.0))
        self.assertEqual(runtime.state, RuntimeState.STOPPING)
        # Mientras `t1` siga dentro de `invalidate_session`, `t2` NO debe retornar prematuramente.
        self.assertFalse(t2_done.wait(timeout=0.05))
        self.assertTrue(th2.is_alive())

        release_invalidate.set()
        th1.join(timeout=5.0)
        th2.join(timeout=5.0)

        self.assertFalse(th1.is_alive())
        self.assertFalse(th2.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(runtime.state, RuntimeState.STOPPED)
        self.assertEqual(state_seen_on_t2_exit, [RuntimeState.STOPPED])
        self.assertEqual(invalidate_calls, 1)
        self.assertEqual(close_calls, 1)
        # Idempotencia posterior.
        runtime.shutdown()
        self.assertEqual(invalidate_calls, 1)
        self.assertEqual(close_calls, 1)

    def test_02_initialize_rollback_releases_runtime_lock_before_invalidation_no_abba_deadlock(
        self,
    ) -> None:
        """Prueba 2 obligatoria: rollback de `initialize()` sin inversión `Runtime._lock -> Dispatcher._lock`."""
        dispatcher_lock = threading.Lock()
        helper_finished = threading.Event()
        helper_observed: list[tuple[bool, Optional[str]]] = []
        invalidate_count = 0

        class _LockProbingDispatcher:
            def invalidate_session(self, *, reason: str = "") -> None:
                nonlocal invalidate_count
                with dispatcher_lock:
                    invalidate_count += 1
                    # Si `JarvisRuntime.initialize()` siguiera sosteniendo `self._lock`,
                    # este hilo auxiliar que adquiere `Runtime._lock` vía `is_operational`
                    # quedaría bloqueado indefinidamente (deadlock AB-BA).
                    def _probe_runtime_lock() -> None:
                        helper_observed.append((runtime.is_operational, runtime.session_id))
                        helper_finished.set()

                    probe = threading.Thread(target=_probe_runtime_lock)
                    probe.start()
                    probe.join(timeout=3.0)
                    assert helper_finished.is_set(), (
                        "Deadlock detectado: JarvisRuntime mantuvo self._lock durante rollback externo."
                    )

        class _FailingBrain:
            @property
            def approval_channel(self) -> Any:
                return None

            @approval_channel.setter
            def approval_channel(self, _value: Any) -> None:
                raise RuntimeError("Fallo controlado al adjuntar canal")

        created_channels: list[ConsoleApprovalChannel] = []

        class _TrackedRuntime(JarvisRuntime):
            def _create_channel(self) -> ApprovalChannel:
                ch = super()._create_channel()
                assert isinstance(ch, ConsoleApprovalChannel)
                created_channels.append(ch)
                return ch

        runtime = _TrackedRuntime(_FailingBrain(), input_mode="TEXT", input_fn=lambda _: "no")
        runtime.tool_dispatcher = _LockProbingDispatcher()

        with self.assertRaisesRegex(RuntimeError, "Fallo controlado al adjuntar canal"):
            runtime.initialize(lambda *_a, **_kw: _make_startup_result())

        self.assertTrue(helper_finished.is_set())
        self.assertEqual(helper_observed, [(False, None)])
        self.assertEqual(invalidate_count, 1)
        self.assertEqual(runtime.state, RuntimeState.FAILED)
        self.assertEqual(len(created_channels), 1)
        self.assertTrue(created_channels[0].is_closed)
        with self.assertRaises(RuntimeLifecycleError):
            runtime.require_active_session()
        with self.assertRaises(RuntimeLifecycleError):
            runtime.require_approval_channel()
        with self.assertRaises(RuntimeLifecycleError):
            _ = runtime.readiness
        runtime.shutdown()
        self.assertEqual(runtime.state, RuntimeState.STOPPED)

    def test_03_dispatch_vs_concurrent_shutdown_terminates_without_deadlock_or_late_execution(
        self,
    ) -> None:
        """Prueba 3 obligatoria: `dispatch()` frenado antes de confirmar frente a `shutdown()` concurrente."""
        entered_prompt = threading.Event()
        release_prompt = threading.Event()
        dispatch_results: list[Any] = []
        errors: list[BaseException] = []

        def _blocking_input(_prompt: str) -> str:
            entered_prompt.set()
            self.assertTrue(release_prompt.wait(timeout=5.0))
            return "si"

        env = self._build_runtime_and_dispatcher(input_fn=_blocking_input)
        rt: JarvisRuntime = env["runtime"]
        dispatcher: GovernedToolDispatcher = env["dispatcher"]
        app_skill: _TrustedSensitiveAppSkill = env["app_skill"]
        channel = rt.require_approval_channel()

        orig_cancel = channel.cancel_pending_request

        def _unblocking_cancel(request_id: str, *, reason: str = "") -> bool:
            cancelled = orig_cancel(request_id, reason=reason)
            release_prompt.set()
            return cancelled

        channel.cancel_pending_request = _unblocking_cancel  # type: ignore[method-assign]

        prop = _mint_signed_proposal(
            runtime=rt,
            tool_id="app_launcher",
            skill_class_name="AppLauncherSkill",
            parameters={"app_name": "bloc de notas"},
            effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            effective_mutability=MutabilityScope.SYSTEM_STATE,
            is_mutable=True,
            requires_approval=True,
        )

        def _run_dispatch() -> None:
            try:
                dispatch_results.append(dispatcher.dispatch(prop))
            except BaseException as exc:
                errors.append(exc)

        def _run_shutdown() -> None:
            try:
                self.assertTrue(entered_prompt.wait(timeout=5.0))
                rt.shutdown()
            except BaseException as exc:
                errors.append(exc)

        t_disp = threading.Thread(target=_run_dispatch)
        t_shut = threading.Thread(target=_run_shutdown)
        t_disp.start()
        t_shut.start()

        t_disp.join(timeout=5.0)
        t_shut.join(timeout=5.0)
        self.assertFalse(t_disp.is_alive(), "Deadlock en dispatch() durante shutdown().")
        self.assertFalse(t_shut.is_alive(), "Deadlock en shutdown() durante dispatch().")
        self.assertEqual(errors, [])
        self.assertEqual(len(dispatch_results), 1)

        res = dispatch_results[0]
        self.assertFalse(res.executed)
        self.assertFalse(res.approved)
        self.assertIn(
            res.status,
            {
                GovernedDispatchStatus.BLOCKED_RUNTIME,
                GovernedDispatchStatus.DENIED,
                GovernedDispatchStatus.BLOCKED_APPROVAL,
            },
        )
        self.assertEqual(app_skill.calls, [])
        self.assertEqual(rt.state, RuntimeState.STOPPED)
        self.assertEqual(dispatcher.get_proposal_state(prop.proposal_id), ProposalReplayState.CANCELLED)

        # Intentar reutilizar la propuesta tras el cierre también falla cerrado.
        res_after = dispatcher.dispatch(prop)
        self.assertFalse(res_after.executed)
        self.assertEqual(res_after.status, GovernedDispatchStatus.BLOCKED_RUNTIME)
        self.assertEqual(app_skill.calls, [])


class TestArgonB3AntireplayStateMachine(_IsolatedArgonRemediationBase):
    """Fase 3: ciclo de vida antireplay, purga por TTL y capacidad sin fuga permanente."""

    def test_01_early_rejections_transition_to_rejected_retain_ttl_and_purge_after_expiry(
        self,
    ) -> None:
        """Cubre: pre_check, readiness, registry, identidad, metadatos alterados y rechazo humano."""
        clock = _ControlledClock(1000.0)
        env = self._build_runtime_and_dispatcher(clock=clock, input_fn=lambda _p: "no")
        rt: JarvisRuntime = env["runtime"]
        dispatcher: GovernedToolDispatcher = env["dispatcher"]
        sm: SkillManager = env["skill_manager"]

        # 1) Rechazo en pre_check (parámetros inválidos en ToolRegistry).
        p_pre = _mint_signed_proposal(
            runtime=rt,
            tool_id="app_launcher",
            skill_class_name="AppLauncherSkill",
            parameters={"app_name": "bloc de notas", "unexpected_key": "x"},
            effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            effective_mutability=MutabilityScope.SYSTEM_STATE,
            is_mutable=True,
            requires_approval=True,
            created_at_monotonic=clock(),
            ttl_seconds=30.0,
        )
        r_pre = dispatcher.dispatch(p_pre)
        self.assertEqual(r_pre.status, GovernedDispatchStatus.BLOCKED_VALIDATION)
        self.assertEqual(dispatcher.get_proposal_state(p_pre.proposal_id), ProposalReplayState.REJECTED)
        # Replay antes de vencer TTL -> BLOCKED_REPLAY.
        self.assertEqual(dispatcher.dispatch(p_pre).status, GovernedDispatchStatus.BLOCKED_REPLAY)

        # 2) Bloqueo por ToolRegistry (herramienta no pública `document_export`).
        p_reg = _mint_signed_proposal(
            runtime=rt,
            tool_id="document_export",
            skill_class_name="DocumentExportSkill",
            parameters={"content": "texto"},
            effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            effective_mutability=MutabilityScope.DISK_FILES,
            is_mutable=True,
            requires_approval=True,
            created_at_monotonic=clock(),
            ttl_seconds=30.0,
        )
        r_reg = dispatcher.dispatch(p_reg)
        self.assertEqual(r_reg.status, GovernedDispatchStatus.BLOCKED_REGISTRY)
        self.assertEqual(dispatcher.get_proposal_state(p_reg.proposal_id), ProposalReplayState.REJECTED)

        # 3) Bloqueo por metadatos contradictorios con SSOT (`BLOCKED_TAMPERED` post-registro).
        p_tamp = _mint_signed_proposal(
            runtime=rt,
            tool_id="app_launcher",
            skill_class_name="AppLauncherSkill",
            parameters={"app_name": "bloc de notas"},
            effective_risk=ToolRiskLevel.LOW_RISK_EXECUTION,
            effective_mutability=MutabilityScope.NONE,
            is_mutable=False,
            requires_approval=False,
            created_at_monotonic=clock(),
            ttl_seconds=30.0,
        )
        r_tamp = dispatcher.dispatch(p_tamp)
        self.assertEqual(r_tamp.status, GovernedDispatchStatus.BLOCKED_TAMPERED)
        self.assertEqual(dispatcher.get_proposal_state(p_tamp.proposal_id), ProposalReplayState.REJECTED)

        # 4) Rechazo por el usuario (`DENIED`).
        p_den = _mint_signed_proposal(
            runtime=rt,
            tool_id="app_launcher",
            skill_class_name="AppLauncherSkill",
            parameters={"app_name": "bloc de notas"},
            effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            effective_mutability=MutabilityScope.SYSTEM_STATE,
            is_mutable=True,
            requires_approval=True,
            created_at_monotonic=clock(),
            ttl_seconds=30.0,
        )
        r_den = dispatcher.dispatch(p_den)
        self.assertEqual(r_den.status, GovernedDispatchStatus.DENIED)
        self.assertEqual(dispatcher.get_proposal_state(p_den.proposal_id), ProposalReplayState.REJECTED)

        # 5) Bloqueo por identidad de skill inválida (`BLOCKED_IDENTITY`).
        orig_time = sm.skills["system_time"]
        sm.skills["system_time"] = _UntrustedHomonymSkill("system_time")
        try:
            p_id = _mint_signed_proposal(
                runtime=rt,
                tool_id="system_time",
                skill_class_name="TimeSkill",
                parameters={},
                created_at_monotonic=clock(),
                ttl_seconds=30.0,
            )
            r_id = dispatcher.dispatch(p_id)
            self.assertEqual(r_id.status, GovernedDispatchStatus.BLOCKED_IDENTITY)
            self.assertEqual(dispatcher.get_proposal_state(p_id.proposal_id), ProposalReplayState.REJECTED)
        finally:
            sm.skills["system_time"] = orig_time

        # 6) Bloqueo por RuntimeReadiness N5 BLOCKED en entorno dedicado.
        env_blocked = self._build_runtime_and_dispatcher(
            clock=clock,
            n5_status=SubsystemReadiness.BLOCKED,
            input_fn=lambda _p: "si",
        )
        p_rd = _mint_signed_proposal(
            runtime=env_blocked["runtime"],
            tool_id="app_launcher",
            skill_class_name="AppLauncherSkill",
            parameters={"app_name": "bloc de notas"},
            effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            effective_mutability=MutabilityScope.SYSTEM_STATE,
            is_mutable=True,
            requires_approval=True,
            created_at_monotonic=clock(),
            ttl_seconds=30.0,
        )
        r_rd = env_blocked["dispatcher"].dispatch(p_rd)
        self.assertEqual(r_rd.status, GovernedDispatchStatus.BLOCKED_READINESS)
        self.assertEqual(
            env_blocked["dispatcher"].get_proposal_state(p_rd.proposal_id),
            ProposalReplayState.REJECTED,
        )

        # Al vencer TTL (t=1031), todas las 5 entradas rechazadas en `dispatcher` se purgan
        # automáticamente al registrar una nueva propuesta limpia.
        self.assertEqual(dispatcher.tracked_proposal_count(), 5)
        clock.advance(31.0)
        p_fresh = _mint_signed_proposal(
            runtime=rt,
            tool_id="system_time",
            skill_class_name="TimeSkill",
            parameters={},
            created_at_monotonic=clock(),
            ttl_seconds=30.0,
        )
        r_fresh = dispatcher.dispatch(p_fresh)
        self.assertEqual(r_fresh.status, GovernedDispatchStatus.EXECUTED)
        self.assertEqual(dispatcher.tracked_proposal_count(), 1)
        self.assertEqual(
            dispatcher.get_proposal_state(p_fresh.proposal_id),
            ProposalReplayState.COMPLETED,
        )
        # La propuesta finalizada conserva su protección TTL contra replay.
        self.assertEqual(dispatcher.dispatch(p_fresh).status, GovernedDispatchStatus.BLOCKED_REPLAY)

    def test_02_exceptions_during_approval_and_execution_never_leak_active_state(self) -> None:
        """Excepciones en canal de aprobación o en skill siempre sellan estado terminal purgable."""
        clock = _ControlledClock(2000.0)
        env = self._build_runtime_and_dispatcher(
            clock=clock,
            input_fn=lambda _p: "si",
            app_fail_exc=RuntimeError("Fallo simulado dentro de skill"),
        )
        rt: JarvisRuntime = env["runtime"]
        dispatcher: GovernedToolDispatcher = env["dispatcher"]
        channel = rt.require_approval_channel()

        # 1) Excepción en `channel.request_approval(...)`.
        p_app_exc = _mint_signed_proposal(
            runtime=rt,
            tool_id="app_launcher",
            skill_class_name="AppLauncherSkill",
            parameters={"app_name": "bloc de notas"},
            effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            effective_mutability=MutabilityScope.SYSTEM_STATE,
            is_mutable=True,
            requires_approval=True,
            created_at_monotonic=clock(),
            ttl_seconds=20.0,
        )
        with patch.object(channel, "request_approval", side_effect=RuntimeError("canal caído")):
            r_app_exc = dispatcher.dispatch(p_app_exc)
        self.assertEqual(r_app_exc.status, GovernedDispatchStatus.BLOCKED_APPROVAL)
        self.assertFalse(r_app_exc.executed)
        self.assertEqual(
            dispatcher.get_proposal_state(p_app_exc.proposal_id),
            ProposalReplayState.REJECTED,
        )
        self.assertEqual(dispatcher.dispatch(p_app_exc).status, GovernedDispatchStatus.BLOCKED_REPLAY)

        # 2) Excepción durante la ejecución real de la skill tras aprobación válida.
        p_exec_exc = _mint_signed_proposal(
            runtime=rt,
            tool_id="app_launcher",
            skill_class_name="AppLauncherSkill",
            parameters={"app_name": "calculadora"},
            effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            effective_mutability=MutabilityScope.SYSTEM_STATE,
            is_mutable=True,
            requires_approval=True,
            created_at_monotonic=clock(),
            ttl_seconds=20.0,
        )
        r_exec_exc = dispatcher.dispatch(p_exec_exc)
        self.assertEqual(r_exec_exc.status, GovernedDispatchStatus.EXECUTION_ERROR)
        self.assertTrue(r_exec_exc.executed)
        self.assertEqual(
            dispatcher.get_proposal_state(p_exec_exc.proposal_id),
            ProposalReplayState.COMPLETED,
        )
        self.assertEqual(dispatcher.dispatch(p_exec_exc).status, GovernedDispatchStatus.BLOCKED_REPLAY)

        # Tras vencer TTL, ambas entradas se purgan limpiamente.
        clock.advance(25.0)
        p_ok = _mint_signed_proposal(
            runtime=rt,
            tool_id="system_time",
            skill_class_name="TimeSkill",
            parameters={},
            created_at_monotonic=clock(),
            ttl_seconds=20.0,
        )
        self.assertEqual(dispatcher.dispatch(p_ok).status, GovernedDispatchStatus.EXECUTED)
        self.assertEqual(dispatcher.tracked_proposal_count(), 1)

    def test_03_pending_proposal_stays_protected_and_session_invalidation_cancels_without_replay(
        self,
    ) -> None:
        """Una propuesta en `PENDING_APPROVAL` nunca se purga en curso y `invalidate_session` la sella `CANCELLED`."""
        clock = _ControlledClock(3000.0)
        entered_prompt = threading.Event()
        release_prompt = threading.Event()
        observed_pending_state: list[Optional[ProposalReplayState]] = []
        replay_while_pending: list[GovernedDispatchStatus] = []

        def _wait_input(_p: str) -> str:
            entered_prompt.set()
            self.assertTrue(release_prompt.wait(timeout=5.0))
            return "si"

        env = self._build_runtime_and_dispatcher(clock=clock, input_fn=_wait_input)
        rt: JarvisRuntime = env["runtime"]
        dispatcher: GovernedToolDispatcher = env["dispatcher"]
        app_skill: _TrustedSensitiveAppSkill = env["app_skill"]

        p_pending = _mint_signed_proposal(
            runtime=rt,
            tool_id="app_launcher",
            skill_class_name="AppLauncherSkill",
            parameters={"app_name": "bloc de notas"},
            effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            effective_mutability=MutabilityScope.SYSTEM_STATE,
            is_mutable=True,
            requires_approval=True,
            created_at_monotonic=clock(),
            ttl_seconds=60.0,
        )
        out_res: list[Any] = []
        th = threading.Thread(target=lambda: out_res.append(dispatcher.dispatch(p_pending)))
        th.start()

        self.assertTrue(entered_prompt.wait(timeout=5.0))
        observed_pending_state.append(dispatcher.get_proposal_state(p_pending.proposal_id))
        # Replay concurrente mientras está pendiente -> BLOCKED_REPLAY.
        replay_while_pending.append(dispatcher.dispatch(p_pending).status)

        # Incluso avanzando el reloj para otra propuesta válida, la entrada PENDING no se expulsa.
        clock.advance(10.0)
        p_ro = _mint_signed_proposal(
            runtime=rt,
            tool_id="system_time",
            skill_class_name="TimeSkill",
            parameters={},
            created_at_monotonic=clock(),
            ttl_seconds=60.0,
        )
        self.assertEqual(dispatcher.dispatch(p_ro).status, GovernedDispatchStatus.EXECUTED)
        self.assertEqual(
            dispatcher.get_proposal_state(p_pending.proposal_id),
            ProposalReplayState.PENDING_APPROVAL,
        )

        # Invalidación explícita de sesión sella la propuesta como CANCELLED sin borrar antireplay.
        dispatcher.invalidate_session(reason="Invalidación de prueba")
        self.assertEqual(
            dispatcher.get_proposal_state(p_pending.proposal_id),
            ProposalReplayState.CANCELLED,
        )
        release_prompt.set()
        th.join(timeout=5.0)
        self.assertFalse(th.is_alive())
        self.assertEqual(observed_pending_state, [ProposalReplayState.PENDING_APPROVAL])
        self.assertEqual(replay_while_pending, [GovernedDispatchStatus.BLOCKED_REPLAY])
        self.assertFalse(out_res[0].executed)
        self.assertEqual(app_skill.calls, [])

        # Replay inmediatamente después de `invalidate_session` (antes de TTL) sigue bloqueado.
        self.assertEqual(dispatcher.dispatch(p_pending).status, GovernedDispatchStatus.BLOCKED_REPLAY)

        # Transiciones inválidas o duplicadas desde estado terminal se rechazan.
        self.assertFalse(
            dispatcher._transition_proposal_state(
                p_pending.proposal_id,
                ProposalReplayState.EXECUTING,
            )
        )
        self.assertFalse(
            dispatcher._transition_proposal_state(
                p_pending.proposal_id,
                ProposalReplayState.PROCESSING,
            )
        )

    def test_04_capacity_fail_closed_with_live_entries_and_over_2048_attempts_without_leak(
        self,
    ) -> None:
        """Llena 2048 entradas vigentes -> rechaza #2049 fail-closed; tras TTL procesa >2048 sin fuga."""
        clock = _ControlledClock(5000.0)
        env = self._build_runtime_and_dispatcher(clock=clock)
        rt: JarvisRuntime = env["runtime"]
        dispatcher: GovernedToolDispatcher = env["dispatcher"]
        cap = dispatcher._MAX_TRACKED_PROPOSALS

        # Generamos `cap` (2048) propuestas rechazadas en `pre_check` (TTL=30s) vigentes a la vez.
        live_ids: list[str] = []
        for idx in range(cap):
            prop = _mint_signed_proposal(
                runtime=rt,
                tool_id="document_export",
                skill_class_name="DocumentExportSkill",
                parameters={"content": f"doc_{idx}"},
                effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
                effective_mutability=MutabilityScope.DISK_FILES,
                is_mutable=True,
                requires_approval=True,
                created_at_monotonic=clock(),
                ttl_seconds=30.0,
            )
            res = dispatcher.dispatch(prop)
            self.assertEqual(res.status, GovernedDispatchStatus.BLOCKED_REGISTRY)
            live_ids.append(prop.proposal_id)

        self.assertEqual(dispatcher.tracked_proposal_count(), cap)

        # Intento #2049 mientras las 2048 siguen vigentes -> fail-closed sin expulsar ninguna.
        p_overflow = _mint_signed_proposal(
            runtime=rt,
            tool_id="system_time",
            skill_class_name="TimeSkill",
            parameters={},
            created_at_monotonic=clock(),
            ttl_seconds=30.0,
        )
        r_over = dispatcher.dispatch(p_overflow)
        self.assertEqual(r_over.status, GovernedDispatchStatus.BLOCKED_REPLAY)
        self.assertEqual(r_over.reason, "antireplay_capacity_exhausted")
        self.assertFalse(r_over.executed)
        self.assertEqual(dispatcher.tracked_proposal_count(), cap)
        self.assertEqual(dispatcher.get_proposal_state(live_ids[0]), ProposalReplayState.REJECTED)

        # Avanzamos reloj pasado el TTL (t=5031): las 2048 entradas rechazadas deben purgarse
        # y permitir continuar procesando más de 2048 intentos sin fuga permanente.
        clock.advance(31.0)
        for _ in range(10):
            p_after = _mint_signed_proposal(
                runtime=rt,
                tool_id="system_time",
                skill_class_name="TimeSkill",
                parameters={},
                created_at_monotonic=clock(),
                ttl_seconds=30.0,
            )
            r_after = dispatcher.dispatch(p_after)
            self.assertEqual(r_after.status, GovernedDispatchStatus.EXECUTED)
            self.assertTrue(r_after.executed)
        self.assertEqual(dispatcher.tracked_proposal_count(), 10)

    def test_05_concurrent_duplicate_registration_allows_single_execution_only(self) -> None:
        """Dos hilos intentando registrar simultáneamente la misma propuesta: 1 ejecuta, 1 BLOCKED_REPLAY."""
        clock = _ControlledClock(6000.0)
        env = self._build_runtime_and_dispatcher(clock=clock)
        rt: JarvisRuntime = env["runtime"]
        dispatcher: GovernedToolDispatcher = env["dispatcher"]
        time_skill: _TrustedReadOnlyTimeSkill = env["time_skill"]

        prop = _mint_signed_proposal(
            runtime=rt,
            tool_id="system_time",
            skill_class_name="TimeSkill",
            parameters={},
            created_at_monotonic=clock(),
            ttl_seconds=60.0,
        )
        barrier = threading.Barrier(2)
        results: list[Any] = []
        res_lock = threading.Lock()

        def _worker() -> None:
            barrier.wait(timeout=5.0)
            r = dispatcher.dispatch(prop)
            with res_lock:
                results.append(r)

        t1 = threading.Thread(target=_worker)
        t2 = threading.Thread(target=_worker)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        statuses = sorted(r.status.value for r in results)
        self.assertEqual(
            statuses,
            sorted([GovernedDispatchStatus.EXECUTED.value, GovernedDispatchStatus.BLOCKED_REPLAY.value]),
        )
        self.assertEqual(len(time_skill.calls), 1)
        self.assertEqual(dispatcher.get_proposal_state(prop.proposal_id), ProposalReplayState.COMPLETED)


class TestArgonB3WebSearchGoverned(_IsolatedArgonRemediationBase):
    """Fase 4 (§8.3): gobierno completo de `web_search` en consola y voz sin navegador real."""

    def test_01_web_search_denied_and_without_channel_never_opens_browser(self) -> None:
        env_deny = self._build_runtime_and_dispatcher(
            input_fn=lambda _p: "no",
            use_real_web_search=True,
        )
        p1 = _mint_signed_proposal(
            runtime=env_deny["runtime"],
            tool_id="web_search",
            skill_class_name="WebSearchSkill",
            parameters={"query": "arquitectura segura", "platform": "google"},
            effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            effective_mutability=MutabilityScope.SYSTEM_STATE,
            is_mutable=True,
            requires_approval=True,
        )
        with patch("skills.system_skills.webbrowser.open") as wb:
            r_deny = env_deny["dispatcher"].dispatch(p1)
        self.assertEqual(r_deny.status, GovernedDispatchStatus.DENIED)
        self.assertFalse(r_deny.executed)
        wb.assert_not_called()

        # Canal no disponible (sin aprobación posible) -> BLOCKED_APPROVAL.
        env_unavail = self._build_runtime_and_dispatcher(
            approval_channel=UnavailableApprovalChannel(reason="Sin consola interactiva"),
            use_real_web_search=True,
        )
        p2 = _mint_signed_proposal(
            runtime=env_unavail["runtime"],
            tool_id="web_search",
            skill_class_name="WebSearchSkill",
            parameters={"query": "python"},
            effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            effective_mutability=MutabilityScope.SYSTEM_STATE,
            is_mutable=True,
            requires_approval=True,
        )
        with patch("skills.system_skills.webbrowser.open") as wb:
            r_unavail = env_unavail["dispatcher"].dispatch(p2)
        self.assertEqual(r_unavail.status, GovernedDispatchStatus.BLOCKED_APPROVAL)
        self.assertFalse(r_unavail.executed)
        wb.assert_not_called()

    def test_02_web_search_valid_console_approval_opens_mocked_browser_once(self) -> None:
        env = self._build_runtime_and_dispatcher(
            input_fn=lambda _p: "si",
            use_real_web_search=True,
        )
        prop = _mint_signed_proposal(
            runtime=env["runtime"],
            tool_id="web_search",
            skill_class_name="WebSearchSkill",
            parameters={"query": "python unittest", "platform": "google"},
            effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            effective_mutability=MutabilityScope.SYSTEM_STATE,
            is_mutable=True,
            requires_approval=True,
        )
        with patch("skills.system_skills.webbrowser.open", return_value=True) as wb:
            res = env["dispatcher"].dispatch(prop)
        self.assertEqual(res.status, GovernedDispatchStatus.EXECUTED)
        self.assertTrue(res.executed)
        self.assertTrue(res.approved)
        wb.assert_called_once()
        self.assertIn("google.com/search", wb.call_args.args[0])

    def test_03_web_search_voice_mode_cross_session_tamper_invalidation_and_no_bypass(self) -> None:
        # 1) Modo VOZ: fail-closed estructural (VoiceApprovalChannel).
        env_voice = self._build_runtime_and_dispatcher(
            input_mode="VOICE",
            use_real_web_search=True,
        )
        self.assertIsInstance(env_voice["runtime"].require_approval_channel(), VoiceApprovalChannel)
        p_voice = _mint_signed_proposal(
            runtime=env_voice["runtime"],
            tool_id="web_search",
            skill_class_name="WebSearchSkill",
            parameters={"query": "clima"},
            effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            effective_mutability=MutabilityScope.SYSTEM_STATE,
            is_mutable=True,
            requires_approval=True,
        )
        with patch("skills.system_skills.webbrowser.open") as wb:
            r_voice = env_voice["dispatcher"].dispatch(p_voice)
        self.assertEqual(r_voice.status, GovernedDispatchStatus.BLOCKED_APPROVAL)
        self.assertFalse(r_voice.executed)
        wb.assert_not_called()

        # 2) Propuesta emitida en sesión A no puede despacharse en sesión B.
        env_b = self._build_runtime_and_dispatcher(
            input_fn=lambda _p: "si",
            use_real_web_search=True,
        )
        with patch("skills.system_skills.webbrowser.open") as wb:
            r_cross = env_b["dispatcher"].dispatch(p_voice)
        self.assertEqual(r_cross.status, GovernedDispatchStatus.BLOCKED_TAMPERED)
        self.assertFalse(r_cross.executed)
        wb.assert_not_called()

        # 3) Parámetros alterados durante espera de aprobación -> rechazado sin abrir navegador.
        prop_holder: dict[str, PreparedToolDispatch] = {}

        def _tampering_input(_prompt: str) -> str:
            prop_holder["p"].parameters["query"] = "sitio malicioso inyectado"
            return "si"

        env_tamp = self._build_runtime_and_dispatcher(
            input_fn=_tampering_input,
            use_real_web_search=True,
        )
        p_tamp = _mint_signed_proposal(
            runtime=env_tamp["runtime"],
            tool_id="web_search",
            skill_class_name="WebSearchSkill",
            parameters={"query": "documentacion python"},
            effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            effective_mutability=MutabilityScope.SYSTEM_STATE,
            is_mutable=True,
            requires_approval=True,
        )
        prop_holder["p"] = p_tamp
        with patch("skills.system_skills.webbrowser.open") as wb:
            r_tamp = env_tamp["dispatcher"].dispatch(p_tamp)
        self.assertEqual(r_tamp.status, GovernedDispatchStatus.BLOCKED_TAMPERED)
        self.assertFalse(r_tamp.executed)
        wb.assert_not_called()

        # 4) Sesión invalidada durante espera -> no se abre navegador.
        def _invalidating_input(_prompt: str) -> str:
            env_inv["runtime"].shutdown()
            return "si"

        env_inv = self._build_runtime_and_dispatcher(
            input_fn=_invalidating_input,
            use_real_web_search=True,
        )
        p_inv = _mint_signed_proposal(
            runtime=env_inv["runtime"],
            tool_id="web_search",
            skill_class_name="WebSearchSkill",
            parameters={"query": "seguridad"},
            effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            effective_mutability=MutabilityScope.SYSTEM_STATE,
            is_mutable=True,
            requires_approval=True,
        )
        with patch("skills.system_skills.webbrowser.open") as wb:
            r_inv = env_inv["dispatcher"].dispatch(p_inv)
        self.assertFalse(r_inv.executed)
        self.assertIn(
            r_inv.status,
            {GovernedDispatchStatus.BLOCKED_RUNTIME, GovernedDispatchStatus.DENIED},
        )
        wb.assert_not_called()

        # 5) NaturalLanguageCoordinator jamás ejecuta `web_search` por ruta alternativa.
        env_nl = self._build_runtime_and_dispatcher(
            input_fn=lambda _p: "si",
            use_real_web_search=True,
            with_coordinator=True,
        )
        coord: NaturalLanguageCoordinator = env_nl["coordinator"]
        with patch("skills.system_skills.webbrowser.open") as wb:
            c_res = coord.coordinate("Buscá en google documentación de Python")
        wb.assert_not_called()
        self.assertFalse(c_res.authorized)
        self.assertFalse(c_res.action_executed)
        if c_res.prepared_dispatch is not None:
            self.assertEqual(c_res.status, CoordinationStatus.APPROVAL_PENDING)
            self.assertTrue(c_res.prepared_dispatch.requires_approval)
            self.assertEqual(
                c_res.prepared_dispatch.effective_mutability,
                MutabilityScope.SYSTEM_STATE,
            )


class TestArgonB3N5DiskFilesGuarantees(_IsolatedArgonRemediationBase):
    """Fase 6: bloqueo temprano de todas las operaciones mutantes `DISK_FILES` en el dispatcher."""

    def test_01_dispatcher_rejects_all_disk_files_mutations_with_zero_persistent_effects(
        self,
    ) -> None:
        env = self._build_runtime_and_dispatcher(input_fn=lambda _p: "si")
        rt: JarvisRuntime = env["runtime"]
        dispatcher: GovernedToolDispatcher = env["dispatcher"]
        workspace: Path = env["workspace"]
        backups: Path = env["backups"]
        exports: Path = env["exports"]
        audit_file: Path = env["audit_file"]
        editor: FileEditorSkill = env["file_editor"]
        doc_skill: DocumentExportSkill = env["doc_skill"]

        target_ini = workspace / "settings.ini"
        target_ini.write_text("[Graphics]\nResolution=1920x1080\n", encoding="utf-8")
        initial_sha = compute_sha256_file(target_ini)
        fake_backup = backups / "settings.ini.bak"
        fake_backup.write_text("[Graphics]\nResolution=1280x720\n", encoding="utf-8")
        export_target = exports / "bloqueado.md"

        disk_cases: list[tuple[str, str, dict[str, Any], bool]] = [
            (
                "file_editor",
                "FileEditorSkill",
                {
                    "action": "modify",
                    "file_path": str(target_ini),
                    "new_content": "[Graphics]\nResolution=800x600\n",
                },
                True,
            ),
            (
                "file_editor",
                "FileEditorSkill",
                {"action": "backup", "file_path": str(target_ini)},
                True,
            ),
            (
                "file_editor",
                "FileEditorSkill",
                {
                    "action": "rollback",
                    "file_path": str(target_ini),
                    "backup_path": str(fake_backup),
                },
                True,
            ),
            (
                "file_editor",
                "FileEditorSkill",
                {
                    "action": "update_key",
                    "file_path": str(target_ini),
                    "key": "Resolution",
                    "value": "800x600",
                },
                True,
            ),
            (
                "document_export",
                "DocumentExportSkill",
                {
                    "content": "# No debe escribirse",
                    "title": "Bloqueado",
                    "format": "md",
                    "output_path": str(export_target),
                },
                False,
            ),
        ]

        with patch.object(editor, "execute", side_effect=AssertionError("N5 bypassed")) as fe_spy, patch.object(
            doc_skill, "execute", side_effect=AssertionError("document_export bypassed")
        ) as de_spy:
            for tool_id, cls_name, params, req_chain in disk_cases:
                with self.subTest(tool_id=tool_id, action=params.get("action")):
                    # Incluso con firma HMAC válida e intentando colarlo por `DIRECT_SKILL`
                    # con `requires_chain_orchestrator=False`, el dispatcher debe rechazarlo.
                    prop = _mint_signed_proposal(
                        runtime=rt,
                        tool_id=tool_id,
                        skill_class_name=cls_name,
                        parameters=params,
                        execution_channel=ExecutionChannel.DIRECT_SKILL,
                        effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
                        effective_mutability=MutabilityScope.DISK_FILES,
                        is_mutable=True,
                        requires_approval=True,
                        requires_chain_orchestrator=False,
                    )
                    res = dispatcher.dispatch(prop)
                    self.assertFalse(res.executed)
                    self.assertFalse(res.approved)
                    self.assertIn(
                        res.status,
                        {
                            GovernedDispatchStatus.BLOCKED_VALIDATION,
                            GovernedDispatchStatus.BLOCKED_REGISTRY,
                            GovernedDispatchStatus.BLOCKED_TAMPERED,
                        },
                    )
                    # También confirmamos el contrato en ToolRegistry.
                    reg = ToolRegistry.default_core_registry()
                    cls_info = reg.classify_call(tool_id, params)
                    self.assertEqual(cls_info.mutability, MutabilityScope.DISK_FILES)
                    if req_chain:
                        self.assertEqual(
                            cls_info.allowed_channels,
                            frozenset({ExecutionChannel.GOVERNED_N5_CHAIN}),
                        )
                    else:
                        self.assertEqual(
                            cls_info.allowed_channels,
                            frozenset({ExecutionChannel.GOAL_SUPERVISOR}),
                        )

        fe_spy.assert_not_called()
        de_spy.assert_not_called()
        self.assertEqual(compute_sha256_file(target_ini), initial_sha)
        self.assertFalse(export_target.exists())
        self.assertFalse(audit_file.exists())


class TestArgonB3MidApprovalParameterIntegrity(_IsolatedArgonRemediationBase):
    """Fase 7: integridad criptográfica y binding de parámetros durante la espera en `input_fn`."""

    def test_01_mutating_parameters_in_place_or_by_reference_during_input_fn_is_rejected(
        self,
    ) -> None:
        for mode in ("in_place_dict_mutation", "reference_replacement"):
            with self.subTest(mode=mode):
                holder: dict[str, PreparedToolDispatch] = {}

                def _tamper_in_input(_prompt: str) -> str:
                    p = holder["proposal"]
                    if mode == "in_place_dict_mutation":
                        p.parameters["app_name"] = "calculadora"
                    else:
                        object.__setattr__(p, "parameters", {"app_name": "calculadora"})
                    return "si"

                env = self._build_runtime_and_dispatcher(input_fn=_tamper_in_input)
                rt: JarvisRuntime = env["runtime"]
                dispatcher: GovernedToolDispatcher = env["dispatcher"]
                app_skill: _TrustedSensitiveAppSkill = env["app_skill"]

                prop = _mint_signed_proposal(
                    runtime=rt,
                    tool_id="app_launcher",
                    skill_class_name="AppLauncherSkill",
                    parameters={"app_name": "bloc de notas"},
                    effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
                    effective_mutability=MutabilityScope.SYSTEM_STATE,
                    is_mutable=True,
                    requires_approval=True,
                )
                holder["proposal"] = prop

                res = dispatcher.dispatch(prop)
                self.assertEqual(res.status, GovernedDispatchStatus.BLOCKED_TAMPERED)
                self.assertFalse(res.executed)
                self.assertFalse(res.approved)
                self.assertEqual(app_skill.calls, [])
                self.assertEqual(
                    dispatcher.get_proposal_state(prop.proposal_id),
                    ProposalReplayState.REJECTED,
                )

    def test_02_approval_decision_cannot_be_transplanted_to_another_proposal_or_parameters(
        self,
    ) -> None:
        """Una decisión aprobada para la propuesta A nunca autoriza la propuesta B."""
        env = self._build_runtime_and_dispatcher(input_fn=lambda _p: "si")
        rt: JarvisRuntime = env["runtime"]
        dispatcher: GovernedToolDispatcher = env["dispatcher"]
        app_skill: _TrustedSensitiveAppSkill = env["app_skill"]
        channel = rt.require_approval_channel()
        session_id, _ = rt.require_active_session()

        prop_a = _mint_signed_proposal(
            runtime=rt,
            tool_id="app_launcher",
            skill_class_name="AppLauncherSkill",
            parameters={"app_name": "bloc de notas"},
            effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            effective_mutability=MutabilityScope.SYSTEM_STATE,
            is_mutable=True,
            requires_approval=True,
        )
        prop_b = _mint_signed_proposal(
            runtime=rt,
            tool_id="app_launcher",
            skill_class_name="AppLauncherSkill",
            parameters={"app_name": "calculadora"},
            effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            effective_mutability=MutabilityScope.SYSTEM_STATE,
            is_mutable=True,
            requires_approval=True,
        )
        req_a = ApprovalRequest.for_runtime_tool(
            proposal_id=prop_a.proposal_id,
            session_id=session_id,
            tool_id="app_launcher",
            skill_class_name="AppLauncherSkill",
            target_hash=prop_a.proposal_digest,
            normalized_params={"app_name": "bloc de notas"},
            execution_channel=ExecutionChannel.DIRECT_SKILL.value,
            risk_level=ToolRiskLevel.SENSITIVE_OPERATION.value,
            mutability_scope=MutabilityScope.SYSTEM_STATE.value,
            ttl_seconds=60.0,
            clock_fn=channel.coordinator.clock_fn,
        )
        decision_a = channel.request_approval(req_a)
        self.assertTrue(decision_a.approved)

        # Intentamos reutilizar `decision_a` para autorizar `prop_b`.
        with patch.object(channel, "request_approval", return_value=decision_a):
            res_b = dispatcher.dispatch(prop_b)
        self.assertEqual(res_b.status, GovernedDispatchStatus.BLOCKED_APPROVAL)
        self.assertFalse(res_b.executed)
        self.assertFalse(res_b.approved)
        self.assertEqual(app_skill.calls, [])

    def test_03_readonly_proposal_expiring_before_skill_invocation_is_blocked(self) -> None:
        clock = _ControlledClock(1000.0)
        env = self._build_runtime_and_dispatcher(clock=clock)
        rt: JarvisRuntime = env["runtime"]
        dispatcher: GovernedToolDispatcher = env["dispatcher"]
        time_skill: _TrustedReadOnlyTimeSkill = env["time_skill"]
        sess_id, _ = rt.require_active_session()

        prop = _mint_signed_proposal(
            runtime=rt,
            tool_id="system_time",
            skill_class_name="TimeSkill",
            parameters={},
            effective_risk=ToolRiskLevel.LOW_RISK_EXECUTION,
            effective_mutability=MutabilityScope.NONE,
            is_mutable=False,
            requires_approval=False,
            created_at_monotonic=1000.0,
            ttl_seconds=10.0,
        )

        # Coordinamos determinísticamente la expiración TTL justo en el intervalo posterior al
        # chequeo inicial de `dispatch()` y previo a `SkillManager.execute_skill*`.
        orig_require_session = rt.require_active_session
        pre_exec_reached = threading.Event()
        release_pre_exec = threading.Event()
        call_counter = 0

        def timed_require_active_session() -> tuple[str, bytes]:
            nonlocal call_counter
            call_counter += 1
            res = orig_require_session()
            # 1.ª llamada: entrada `dispatch()` (L545); 2.ª: inicio de `_execute_verified_skill()` (L1622).
            if call_counter == 2:
                pre_exec_reached.set()
                self.assertTrue(release_pre_exec.wait(timeout=2.0))
            return res

        result_box: dict[str, Any] = {}

        def _worker() -> None:
            result_box["res"] = dispatcher.dispatch(prop)

        with patch.object(rt, "require_active_session", side_effect=timed_require_active_session):
            th = threading.Thread(target=_worker)
            th.start()
            self.assertTrue(pre_exec_reached.wait(timeout=2.0))
            clock.advance(11.0)
            release_pre_exec.set()
            th.join(timeout=3.0)
            self.assertFalse(th.is_alive())

        res = result_box["res"]
        self.assertEqual(res.status, GovernedDispatchStatus.BLOCKED_EXPIRED)
        self.assertFalse(res.executed)
        self.assertEqual(res.reason, "proposal_expired_before_execution")
        self.assertEqual(time_skill.calls, [])
        self.assertEqual(dispatcher.get_proposal_state(prop.proposal_id), ProposalReplayState.REJECTED)
        self.assertEqual(res.session_id, sess_id)

    def test_04_approved_proposal_expiring_before_consume_is_blocked_and_revoked(self) -> None:
        clock = _ControlledClock(1000.0)
        env = self._build_runtime_and_dispatcher(
            input_mode="TEXT",
            input_fn=lambda _p: "sí",
            clock=clock,
        )
        rt: JarvisRuntime = env["runtime"]
        dispatcher: GovernedToolDispatcher = env["dispatcher"]
        app_skill: _TrustedSensitiveAppSkill = env["app_skill"]
        channel = rt.require_approval_channel()

        prop = _mint_signed_proposal(
            runtime=rt,
            tool_id="app_launcher",
            skill_class_name="AppLauncherSkill",
            parameters={"app_name": "calculadora"},
            effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            effective_mutability=MutabilityScope.SYSTEM_STATE,
            is_mutable=True,
            requires_approval=True,
            created_at_monotonic=1000.0,
            ttl_seconds=10.0,
        )

        # La aprobación humana ocurre a tiempo (`t=1002`), pero el TTL vence durante la
        # revalidación posterior (`_validate_live_execution_controls`) antes de `consume_decision`.
        orig_validate = dispatcher._validate_live_execution_controls
        orig_revoke = channel.revoke_decision
        orig_request = channel.request_approval
        post_controls_reached = threading.Event()
        release_post_controls = threading.Event()
        val_counter = 0
        revoked_ids: list[str] = []
        captured_decisions: list[ApprovalDecision] = []

        def tracked_request(req: ApprovalRequest) -> ApprovalDecision:
            dec = orig_request(req)
            captured_decisions.append(dec)
            return dec

        def tracked_revoke(identifier: str, *, reason: str = "") -> bool:
            revoked_ids.append(identifier)
            return orig_revoke(identifier, reason=reason)

        def timed_validate(*args: Any, **kwargs: Any) -> Any:
            nonlocal val_counter
            val_counter += 1
            res = orig_validate(*args, **kwargs)
            # 1.ª: pre-aprobación en `dispatch()`; 2.ª: `post_check` post-aprobación (tras L1408).
            if val_counter == 2:
                post_controls_reached.set()
                self.assertTrue(release_post_controls.wait(timeout=2.0))
            return res

        result_box: dict[str, Any] = {}

        def _worker() -> None:
            result_box["res"] = dispatcher.dispatch(prop)

        with (
            patch.object(dispatcher, "_validate_live_execution_controls", side_effect=timed_validate),
            patch.object(channel, "request_approval", side_effect=tracked_request),
            patch.object(channel, "revoke_decision", side_effect=tracked_revoke),
        ):
            th = threading.Thread(target=_worker)
            th.start()
            self.assertTrue(post_controls_reached.wait(timeout=2.0))
            clock.advance(11.0)
            release_post_controls.set()
            th.join(timeout=3.0)
            self.assertFalse(th.is_alive())

        res = result_box["res"]
        self.assertEqual(res.status, GovernedDispatchStatus.BLOCKED_EXPIRED)
        self.assertFalse(res.executed)
        self.assertFalse(res.approved)
        self.assertEqual(res.reason, "proposal_expired_before_consume")
        self.assertEqual(app_skill.calls, [])
        self.assertEqual(dispatcher.get_proposal_state(prop.proposal_id), ProposalReplayState.REJECTED)
        self.assertIsNotNone(res.decision_id)
        self.assertIn(res.decision_id, revoked_ids)
        self.assertEqual(len(captured_decisions), 1)
        consumed_ok, _ = channel.consume_decision(
            captured_decisions[0],
            expected_binding=ApprovalRequest.build_runtime_tool_binding(
                proposal_id=prop.proposal_id,
                session_id=prop.session_id,
                tool_id="app_launcher",
                target_hash=prop.proposal_digest,
                normalized_params={"app_name": "calculadora"},
                execution_channel=ExecutionChannel.DIRECT_SKILL.value,
                risk_level=ToolRiskLevel.SENSITIVE_OPERATION.value,
            ),
        )
        self.assertFalse(consumed_ok)


if __name__ == "__main__":
    unittest.main()
