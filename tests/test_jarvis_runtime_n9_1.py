"""Pruebas aisladas del ciclo de vida, contratos e integración de JarvisRuntime (N9.1 / Tarea 4)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import uuid

from config import settings
import main as jarvis_main
from skills.base_skill import BaseSkill
from skills.document_export_skill import DocumentExportSkill
from skills.file_editor_skill import AuditLogger, BackupManager, FileEditorSkill, compute_sha256_file
from skills.system_skills import TimeSkill
from src.brain.brain_manager import BrainManager
from src.brain.chain_orchestrator import (
    ApprovalBindingError,
    ChainOrchestrator,
    ChangeOperation,
    ChangePlan,
)
from src.brain.goal_console import GoalConsoleHandler
from src.brain.goal_engine import GoalEngine
from src.brain.goal_models import (
    Goal,
    GoalContext,
    GoalPlan,
    GoalStatus,
    GoalTask,
    TaskRiskCategory,
    TaskStatus,
)
from src.brain.goal_persistence import EphemeralGoalStore, GoalStore
from src.brain.memory import ConversationMemory
from src.brain.transaction_manager import SimulatedTransactionInterrupt, TransactionManager
from src.runtime.approval import (
    ApprovalChannel,
    ApprovalCoordinator,
    ApprovalDecisionStatus,
    ApprovalRequest,
    ConsoleApprovalChannel,
    UnavailableApprovalChannel,
    VoiceApprovalChannel,
)
from src.runtime.jarvis_runtime import JarvisRuntime, RuntimeLifecycleError, RuntimeState
from src.runtime.readiness import (
    N5InspectionStatus,
    SubsystemReadiness,
    evaluate_runtime_startup,
)
from src.tools.skill_manager import SkillManager
from src.tools.tool_registry import ToolRegistry
from tests.logger_isolation import IsolatedLoggingContext, snapshot_protected_paths


REPO_ROOT: Path = Path(settings.BASE_DIR).resolve()
ISOLATED_SANDBOX_ROOT: Path = (REPO_ROOT / "temp" / "jarvis_test_isolated").resolve()


class FakeChannel(ApprovalChannel):
    def __init__(self) -> None:
        super().__init__(coordinator=ApprovalCoordinator())
        self.close_count = 0

    @property
    def channel_name(self) -> str:
        return "fake"

    @property
    def is_interactive(self) -> bool:
        return False

    def close(self) -> None:
        self.close_count += 1

    def _collect_human_response(self, request: ApprovalRequest, *, timeout_seconds: float):
        return ("CHANNEL_UNAVAILABLE", "unavailable", False)


def startup_result(n5=SubsystemReadiness.READY, n8=SubsystemReadiness.READY_CLEAN):
    readiness = SimpleNamespace(n5_status=n5, n8_status=n8)
    return SimpleNamespace(readiness=readiness, orchestrator=None, memory_engine=None)


class _DummyLLM:
    def __init__(self, reply: str = "Respuesta aislada de solo lectura.") -> None:
        self.model_name = "dummy-runtime-model"
        self.last_used_model = "dummy-runtime-model"
        self.last_fallback_note = None
        self.last_error = None
        self.reply = reply
        self.calls: list[str] = []

    def generate_response(self, prompt: str, **_kwargs) -> str:
        self.calls.append(prompt)
        return self.reply


class _ReadOnlyCounterSkill(BaseSkill):
    """Doble confiable de solo lectura que contabiliza cuántas veces fue invocado."""

    def __init__(self, name: str = "system_time") -> None:
        super().__init__(
            name=name,
            description="Consulta de hora determinista para pruebas.",
            parameters={"type": "object", "properties": {}, "required": []},
        )
        self.call_count = 0

    def execute(self, **_kwargs) -> str:
        self.call_count += 1
        return f"HORA_VERIFICADA_{self.call_count}"


class _IsolatedRuntimeTestCase(unittest.TestCase):
    """Base aislada con sandbox temporal, logger aislado y verificación de archivos protegidos."""

    def setUp(self) -> None:
        super().setUp()
        self._protected_before = snapshot_protected_paths(base_dir=REPO_ROOT)
        self._ext_tmp = tempfile.TemporaryDirectory(prefix="jarvis_n91_runtime_")
        self.ext_root = Path(self._ext_tmp.name).resolve()
        self.workspace_dir = self.ext_root / "workspace"
        self.backup_dir = self.ext_root / "backups"
        self.journal_dir = self.ext_root / "transactions"
        self.export_dir = self.ext_root / "exports"
        ISOLATED_SANDBOX_ROOT.mkdir(parents=True, exist_ok=True)
        self.repo_isolated_root = (
            ISOLATED_SANDBOX_ROOT / f"n91_rt_{uuid.uuid4().hex[:10]}"
        ).resolve()
        self.repo_isolated_root.mkdir(parents=True, exist_ok=True)
        self.goals_dir = self.repo_isolated_root / "goals"
        self.audit_file = self.ext_root / "file_editor_audit.jsonl"
        self.db_path = self.ext_root / "experiences.db"
        for d in (self.workspace_dir, self.backup_dir, self.export_dir, self.goals_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._logging_ctx = IsolatedLoggingContext(self.ext_root / "logs")
        self._logging_ctx.__enter__()
        self.addCleanup(self._cleanup_runtime_test)

    def _cleanup_runtime_test(self) -> None:
        try:
            self._logging_ctx.__exit__(None, None, None)
        finally:
            shutil.rmtree(self.repo_isolated_root, ignore_errors=True)
            self._ext_tmp.cleanup()
            after = snapshot_protected_paths(base_dir=REPO_ROOT)
            self.assertEqual(
                after,
                self._protected_before,
                "Las pruebas de JarvisRuntime no deben modificar archivos protegidos del repositorio.",
            )

    def _build_isolated_components(
        self,
        *,
        custom_registry: ToolRegistry | None = None,
    ) -> tuple[FileEditorSkill, TransactionManager, ChainOrchestrator, SkillManager, BrainManager]:
        audit = AuditLogger(log_file=self.audit_file)
        editor = FileEditorSkill(
            authorized_roots=[self.workspace_dir, self.backup_dir],
            backup_dir=self.backup_dir,
            audit_logger=audit,
            backup_manager=BackupManager(audit_logger=audit),
            sleep_fn=lambda _s: None,
        )
        doc_skill = DocumentExportSkill(allowed_roots=[self.export_dir])
        sm = SkillManager(core_skill_overrides={"file_editor": editor, "document_export": doc_skill})
        if custom_registry is not None:
            sm.set_tool_registry(custom_registry)
        tx_mgr = TransactionManager(editor, journal_dir=self.journal_dir, lock_timeout_sec=1.0)
        orch = ChainOrchestrator(file_editor=editor, transaction_manager=tx_mgr, skill_manager=sm)
        bm = BrainManager(
            initial_mode="OLLAMA",
            ollama_brain=_DummyLLM(),  # type: ignore[arg-type]
            skill_manager=sm,
            memory=ConversationMemory(max_turns=6, storage_file=None, auto_save=False),
            allow_cloud_fallback=False,
            lazy_init=True,
        )
        orch.brain_manager = bm
        return editor, tx_mgr, orch, sm, bm


class JarvisRuntimeTests(_IsolatedRuntimeTestCase):
    """Pruebas base del contrato JarvisRuntime (preservadas íntegramente)."""

    def setUp(self) -> None:
        super().setUp()
        self.brain = SimpleNamespace()

    def test_initialization_is_once_and_shutdown_is_idempotent(self) -> None:
        runtime = JarvisRuntime(self.brain, input_mode="TEXT", input_fn=lambda _: "no")
        calls = []

        def startup(brain, *, input_mode):
            calls.append(input_mode)
            return startup_result()

        first = runtime.initialize(startup)
        self.assertIs(first, runtime.initialize(startup))
        self.assertEqual(calls, ["TEXT"])
        self.assertIs(self.brain.approval_channel, runtime.require_approval_channel())
        self.assertEqual(runtime.state, RuntimeState.READY)
        runtime.shutdown()
        runtime.shutdown()
        self.assertEqual(runtime.state, RuntimeState.STOPPED)

    def test_degraded_readiness_does_not_become_ready(self) -> None:
        runtime = JarvisRuntime(self.brain, input_mode="TTS")
        runtime.initialize(lambda *_a, **_kw: startup_result(n5=SubsystemReadiness.BLOCKED))
        self.assertEqual(runtime.state, RuntimeState.DEGRADED)
        self.assertFalse(runtime.readiness.n5_status is SubsystemReadiness.READY)
        runtime.shutdown()

    def test_startup_failure_sets_failed_and_shutdown_remains_safe(self) -> None:
        runtime = JarvisRuntime(self.brain)
        with self.assertRaisesRegex(RuntimeError, "startup failed"):
            runtime.initialize(lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("startup failed")))
        self.assertEqual(runtime.state, RuntimeState.FAILED)
        runtime.shutdown()
        self.assertEqual(runtime.state, RuntimeState.STOPPED)

    def test_external_channel_is_shared_but_not_closed(self) -> None:
        channel = FakeChannel()
        runtime = JarvisRuntime(self.brain, approval_channel=channel)
        runtime.initialize(lambda *_a, **_kw: startup_result())
        self.assertIs(runtime.require_approval_channel(), channel)
        runtime.shutdown()
        self.assertEqual(channel.close_count, 0)

    def test_operations_fail_closed_before_initialization(self) -> None:
        runtime = JarvisRuntime(self.brain)
        with self.assertRaises(RuntimeLifecycleError):
            runtime.require_approval_channel()

    def test_invalid_mode_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            JarvisRuntime(self.brain, input_mode="AUDIO")


class JarvisRuntimeLifecycleAndContractsTests(_IsolatedRuntimeTestCase):
    """Pruebas obligatorias (9.B): ciclo de vida, concurrencia, ownership, readiness y canal."""

    def test_b1_startup_states_and_concurrent_initialize_executes_startup_once(self) -> None:
        brain = SimpleNamespace()
        runtime = JarvisRuntime(brain, input_mode="TEXT", input_fn=lambda _: "no", output_fn=lambda _: None)
        self.assertEqual(runtime.state, RuntimeState.NEW)

        entered_startup = threading.Event()
        release_startup = threading.Event()
        observed_states_inside: list[RuntimeState] = []
        startup_calls = 0

        def slow_startup(_bm, *, input_mode):
            nonlocal startup_calls
            startup_calls += 1
            observed_states_inside.append(runtime.state)
            # La reentrada en el mismo hilo durante INITIALIZING debe fallar cerrado.
            with self.assertRaises(RuntimeLifecycleError):
                runtime.initialize(lambda *_a, **_kw: startup_result())
            entered_startup.set()
            self.assertTrue(release_startup.wait(timeout=5.0))
            return startup_result()

        results: list[object] = []
        errors: list[BaseException] = []

        def worker_primary() -> None:
            try:
                results.append(runtime.initialize(slow_startup))
            except BaseException as exc:
                errors.append(exc)

        def worker_contender() -> None:
            try:
                self.assertTrue(entered_startup.wait(timeout=5.0))
                results.append(runtime.initialize(slow_startup))
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker_primary)
        contenders = [threading.Thread(target=worker_contender) for _ in range(4)]
        t1.start()
        for t in contenders:
            t.start()

        self.assertTrue(entered_startup.wait(timeout=5.0))
        self.assertEqual(runtime.state, RuntimeState.INITIALIZING)
        release_startup.set()

        t1.join(timeout=5.0)
        for t in contenders:
            t.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertEqual(startup_calls, 1)
        self.assertEqual(observed_states_inside, [RuntimeState.INITIALIZING])
        self.assertEqual(len(results), 5)
        self.assertTrue(all(item is results[0] for item in results))
        self.assertEqual(runtime.state, RuntimeState.READY)
        runtime.shutdown()

    def test_b2_concurrent_shutdown_is_idempotent_and_closes_owned_channel_once(self) -> None:
        brain = SimpleNamespace()
        runtime = JarvisRuntime(brain, input_mode="TEXT", input_fn=lambda _: "no", output_fn=lambda _: None)
        runtime.initialize(lambda *_a, **_kw: startup_result())
        owned_channel = runtime.require_approval_channel()
        self.assertIsInstance(owned_channel, ConsoleApprovalChannel)
        assert isinstance(owned_channel, ConsoleApprovalChannel)

        close_calls = 0
        close_lock = threading.Lock()
        orig_close = owned_channel.close

        def counted_close() -> None:
            nonlocal close_calls
            with close_lock:
                close_calls += 1
            orig_close()

        owned_channel.close = counted_close  # type: ignore[method-assign]

        barrier = threading.Barrier(6)
        errors: list[BaseException] = []

        def shut() -> None:
            try:
                barrier.wait(timeout=5.0)
                runtime.shutdown()
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=shut) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertEqual(close_calls, 1)
        self.assertTrue(owned_channel.is_closed)
        self.assertEqual(runtime.state, RuntimeState.STOPPED)
        with self.assertRaises(RuntimeLifecycleError):
            runtime.require_approval_channel()
        with self.assertRaises(RuntimeLifecycleError):
            runtime.initialize(lambda *_a, **_kw: startup_result())

    def test_b3_partial_startup_failure_rolls_back_readiness_and_closes_created_channel(self) -> None:
        class _RejectingBrain:
            @property
            def approval_channel(self):
                return None

            @approval_channel.setter
            def approval_channel(self, _value) -> None:
                raise RuntimeError("Fallo inyectado al fijar canal")

        created_channels: list[ConsoleApprovalChannel] = []

        class _TrackedRuntime(JarvisRuntime):
            def _create_channel(self) -> ApprovalChannel:
                ch = super()._create_channel()
                assert isinstance(ch, ConsoleApprovalChannel)
                created_channels.append(ch)
                return ch

        runtime = _TrackedRuntime(_RejectingBrain(), input_mode="TEXT", input_fn=lambda _: "no")
        with self.assertRaisesRegex(RuntimeError, "Fallo inyectado al fijar canal"):
            runtime.initialize(lambda *_a, **_kw: startup_result())

        self.assertEqual(runtime.state, RuntimeState.FAILED)
        self.assertEqual(len(created_channels), 1)
        self.assertTrue(created_channels[0].is_closed)
        with self.assertRaises(RuntimeLifecycleError):
            _ = runtime.readiness
        with self.assertRaises(RuntimeLifecycleError):
            runtime.require_approval_channel()

        # Shutdown tras startup fallido/parcial es seguro y no vuelve a fallar ni abrir canales.
        runtime.shutdown()
        self.assertEqual(runtime.state, RuntimeState.STOPPED)
        with self.assertRaises(RuntimeLifecycleError):
            runtime.initialize(lambda *_a, **_kw: startup_result())

        # Startup devolviendo None o resultado sin readiness también falla cerrado.
        rt_none = JarvisRuntime(SimpleNamespace())
        with self.assertRaises(RuntimeLifecycleError):
            rt_none.initialize(lambda *_a, **_kw: None)
        self.assertEqual(rt_none.state, RuntimeState.FAILED)

        # Shutdown directo desde NEW deja estado STOPPED e impide inicializar después.
        rt_new = JarvisRuntime(SimpleNamespace())
        rt_new.shutdown()
        self.assertEqual(rt_new.state, RuntimeState.STOPPED)
        with self.assertRaises(RuntimeLifecycleError):
            rt_new.initialize(lambda *_a, **_kw: startup_result())

    def test_b4_ownership_external_resources_unclosed_and_falsy_channel_fails_closed(self) -> None:
        # 1) Servicios externos (brain_manager, orchestrator, memory_engine, skill_manager, canal) no se cierran.
        external_channel = FakeChannel()
        close_spy_orch = SimpleNamespace(close=MagicMock())
        close_spy_mem = SimpleNamespace(close=MagicMock())
        close_spy_sm = SimpleNamespace(close=MagicMock())
        external_brain = SimpleNamespace(
            close=MagicMock(),
            skill_manager=close_spy_sm,
        )

        rt = JarvisRuntime(external_brain, input_mode="TEXT", approval_channel=external_channel)
        rt.initialize(
            lambda *_a, **_kw: SimpleNamespace(
                readiness=SimpleNamespace(
                    n5_status=SubsystemReadiness.READY,
                    n8_status=SubsystemReadiness.READY,
                ),
                orchestrator=close_spy_orch,
                memory_engine=close_spy_mem,
            )
        )
        self.assertIs(rt.require_approval_channel(), external_channel)
        self.assertIs(external_brain.approval_channel, external_channel)
        rt.shutdown()

        self.assertEqual(external_channel.close_count, 0)
        external_brain.close.assert_not_called()
        close_spy_orch.close.assert_not_called()
        close_spy_mem.close.assert_not_called()
        close_spy_sm.close.assert_not_called()

        # 2) Un canal inyectado falsy ("", []) o inválido NO cae a ConsoleApprovalChannel interactivo.
        for bad_channel in ("", [], {"forged": True}):
            bm_bad = SimpleNamespace()
            rt_bad = JarvisRuntime(bm_bad, input_mode="TEXT", approval_channel=bad_channel)  # type: ignore[arg-type]
            rt_bad.initialize(lambda *_a, **_kw: startup_result())
            resolved = rt_bad.require_approval_channel()
            self.assertIsInstance(resolved, UnavailableApprovalChannel)
            self.assertFalse(resolved.is_interactive)
            rt_bad.shutdown()

    def test_b5_shared_readiness_effective_tool_registry_and_blocked_mutations(self) -> None:
        # 1) N5 BLOCKED (RECOVERY_FAILED) + ToolRegistry custom válido propagado en un único readiness.
        editor_seed, tx_seed, orch_seed, _sm_seed, _bm_seed = self._build_isolated_components()
        cfg = self.workspace_dir / "blocked_game.ini"
        cfg.write_text("[ScalabilityGroups]\nsg.ShadowQuality=3\nsg.TextureQuality=3\n", encoding="utf-8")

        def _make_op(op_id: str, key: str, deps=None) -> ChangeOperation:
            return ChangeOperation(
                id=op_id,
                file_path=str(cfg),
                format="ini",
                operation_type="update_key",
                section="ScalabilityGroups",
                key=key,
                expected_current_value="3",
                proposed_value="1",
                justification="Test B5",
                risk_level="LOW",
                evidence="VERIFIED",
                verification_method="ini_key_match",
                expected_file_hash=compute_sha256_file(cfg),
                depends_on=list(deps or []),
            )

        orch_seed.create_execution("exec-rt-b5")
        cplan = ChangePlan(
            plan_id="plan-rt-b5",
            execution_id="exec-rt-b5",
            user_goal="Provocar RECOVERY_FAILED controlado",
            application_name="Game",
            application_version="1.0",
            hardware_context={"gpu": "GTX 1660"},
            operations=[
                _make_op("op-1", "sg.ShadowQuality"),
                _make_op("op-2", "sg.TextureQuality", deps=["op-1"]),
            ],
            provider="local",
        )
        sim = orch_seed.simulate_plan(cplan)
        tok = orch_seed.authorize_plan_interactively(cplan, approval_hash=sim["approval_hash"], input_fn=lambda _: "sí")

        def _crash(hook: str, _tx: str, op_id: str | None) -> None:
            if hook == "after_os_replace_before_applied" and op_id == "op-1":
                raise SimulatedTransactionInterrupt("Corte simulado")

        tx_seed.journal.fault_injector = _crash
        with self.assertRaises(SimulatedTransactionInterrupt):
            orch_seed.execute_approved_plan(cplan, approval_hash=sim["approval_hash"], authorization_token=tok)
        tx_seed.journal.fault_injector = None
        cfg.write_text("[ScalabilityGroups]\nsg.ShadowQuality=9\nsg.TextureQuality=9\n", encoding="utf-8")
        orch_seed.recover_pending_transactions()

        custom_reg = ToolRegistry.default_core_registry().with_trusted_test_bindings(
            {"system_time": _ReadOnlyCounterSkill}
        )
        _, _, _, sm, bm = self._build_isolated_components(custom_registry=custom_reg)
        time_double = _ReadOnlyCounterSkill()
        sm.skills["system_time"] = time_double

        outputs: list[str] = []
        runtime = JarvisRuntime(
            bm,
            input_mode="TEXT",
            input_fn=lambda _p: "sí",
            output_fn=outputs.append,
        )
        startup_res = runtime.initialize(
            lambda m, *, input_mode: evaluate_runtime_startup(
                input_mode=input_mode,
                brain_manager=m,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
        )
        try:
            self.assertEqual(runtime.state, RuntimeState.DEGRADED)
            self.assertIs(runtime.readiness, startup_res.readiness)
            self.assertIs(bm.runtime_readiness, runtime.readiness)
            self.assertIs(sm.tool_registry, custom_reg)
            self.assertEqual(runtime.readiness.n5.inspection_status, N5InspectionStatus.RECOVERY_FAILED)
            self.assertFalse(runtime.readiness.allow_mutable_operations)

            # Solo lectura permitida usando el ToolRegistry efectivo (doble vinculado); mutables bloqueadas.
            self.assertEqual(sm.execute_skill("system_time"), "HORA_VERIFICADA_1")
            with patch.object(
                sm.skills["volume_control"],
                "execute",
                side_effect=AssertionError("No debe ejecutar skill mutable con N5 BLOCKED"),
            ):
                blocked_msg = sm.execute_skill("volume_control", action="subir")
            self.assertIn("bloqueadas", blocked_msg.lower())

            # N6 bloquea mutables aunque la respuesta humana del canal diga "sí".
            ge = GoalEngine(
                skill_manager=sm,
                brain_manager=bm,
                goal_store=EphemeralGoalStore(),
                approval_channel=runtime.require_approval_channel(),
                use_ai=False,
            )
            mut_task = GoalTask(
                task_id="t_export_blk",
                title="Exportar bloqueado",
                description="Exportar archivo en disco",
                skill_name="document_export",
                skill_params={"title": "Blk", "content": "No escribir", "output_path": str(self.export_dir / "blk.md")},
                risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
                requires_approval=True,
            )
            plan = ge.create_goal_and_plan("Exportar bajo N5 bloqueado", custom_tasks=[mut_task])
            res_n6 = ge.execute_plan(plan, strict_approval=False, enable_replan=False)
            self.assertEqual(res_n6.final_status, GoalStatus.FAILED)
            self.assertFalse((self.export_dir / "blk.md").exists())

            # Consola con el mismo runtime bloquea /optimizar y /rollback con N5 BLOCKED.
            cmds = iter(["/optimizar CyberGame", "/rollback exec-rt-b5", "salir"])
            jarvis_main.run_console_session(
                bm,
                enable_tts=False,
                input_fn=lambda _p: next(cmds),
                output_fn=outputs.append,
                runtime_readiness=runtime.readiness,
                approval_channel=runtime.require_approval_channel(),
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
            joined = "\n".join(outputs)
            self.assertIn("Operaciones mutables bloqueadas", joined)

            # Registro corrupto falla cerrado sin fallback permisivo.
            _ = bm.intent_router
            orig_reg = sm._registry
            try:
                sm._registry = "corrupted_registry"  # type: ignore[assignment]
                self.assertIn("inválido", sm.execute_skill("system_time").lower())
                turn_bad = bm.process_turn("qué hora es")
                self.assertTrue(turn_bad.is_error)
                self.assertEqual(turn_bad.selection_source, "RUNTIME_READINESS_BLOCK")
                self.assertEqual(time_double.call_count, 1)
            finally:
                sm._registry = orig_reg
        finally:
            runtime.shutdown()

    def test_b6_shared_approval_channel_single_stream_engine_nonces_and_n5_authority(self) -> None:
        _, _, orch, sm, bm = self._build_isolated_components()
        game_dir = self.workspace_dir / "OrbitApp" / "Config"
        game_dir.mkdir(parents=True, exist_ok=True)
        cfg = game_dir / "GameUserSettings.ini"
        initial_ini = "[ScalabilityGroups]\nsg.ShadowQuality=3\n"
        cfg.write_text(initial_ini, encoding="utf-8")

        in_q: queue.Queue[str] = queue.Queue()
        prompts: list[str] = []
        outputs: list[str] = []

        def queued_input(prompt: str) -> str:
            prompts.append(prompt)
            return in_q.get(timeout=5.0)

        runtime = JarvisRuntime(
            bm,
            input_mode="TEXT",
            input_fn=queued_input,
            output_fn=outputs.append,
        )
        runtime.initialize(
            lambda m, *, input_mode: evaluate_runtime_startup(
                input_mode=input_mode,
                brain_manager=m,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
        )
        try:
            shared_ch = runtime.require_approval_channel()
            self.assertIsInstance(shared_ch, ConsoleApprovalChannel)
            assert isinstance(shared_ch, ConsoleApprovalChannel)
            self.assertIs(bm.approval_channel, shared_ch)

            # GoalConsoleHandler reusa el mismo _ConsoleStreamEngine y canal compartido.
            handler = GoalConsoleHandler(
                skill_manager=sm,
                brain_manager=bm,
                approval_channel=shared_ch,
                input_fn=queued_input,
                output_fn=outputs.append,
            )
            resolved_for_goal = handler._resolve_active_approval_channel(
                active_in=queued_input,
                active_out=outputs.append,
            )
            self.assertIs(resolved_for_goal, shared_ch)
            self.assertIs(resolved_for_goal._stream_engine, shared_ch._stream_engine)

            # 1) Timeout en primera solicitud activa correlación estricta por nonce y un único lector.
            ge = GoalEngine(
                skill_manager=sm,
                brain_manager=bm,
                chain_orchestrator=orch,
                goal_store=EphemeralGoalStore(),
                approval_channel=shared_ch,
                use_ai=False,
            )
            out_md = self.export_dir / "nonce_check.md"
            t_exp = GoalTask(
                task_id="t_exp",
                title="Exportar informe",
                description="Requiere confirmación humana",
                skill_name="document_export",
                skill_params={"title": "Nonce", "content": "Contenido", "output_path": str(out_md)},
                risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
                requires_approval=True,
            )
            plan = ge.create_goal_and_plan("Exportar informe con verificación nonce", custom_tasks=[t_exp])

            # Encolamos timeout real corto (prompt_timeout_seconds) sin liberar in_q hasta después.
            timed_out_req = ApprovalRequest.for_n6_tasks(plan, [t_exp], prompt_timeout_seconds=0.05)
            d_timeout = shared_ch.request_approval(timed_out_req)
            self.assertEqual(d_timeout.status, ApprovalDecisionStatus.TIMEOUT)
            self.assertFalse(d_timeout.approved)
            self.assertEqual(shared_ch.active_reader_count, 1)
            self.assertTrue(shared_ch.requires_nonce_confirmation)

            # Respuesta tardía simple ("sí") no aprueba la solicitud nueva ni reutiliza nonce expirado.
            in_q.put("sí")
            res_tardy = ge.execute_plan(plan, strict_approval=False, enable_replan=False)
            self.assertTrue(res_tardy.stopped_for_approval)
            self.assertFalse(out_md.exists())
            self.assertEqual(shared_ch.active_reader_count, 1)

            # Nonce expirado anterior tampoco aprueba una solicitud nueva.
            in_q.put(f"aprobar {timed_out_req.prompt_nonce}")
            res_old_nonce = ge.execute_plan(plan, strict_approval=False, enable_replan=False)
            self.assertTrue(res_old_nonce.stopped_for_approval)
            self.assertFalse(out_md.exists())

            # 2) Aprobación N6 válida NO sustituye autorización N5: si en N5 se responde "no", no edita el INI.
            t_n5 = GoalTask(
                task_id="t_n5",
                title="Modificar INI",
                description="Requiere N6 y luego N5",
                skill_name="file_editor",
                skill_params={"action": "modify", "file_path": str(cfg)},
                risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
                requires_approval=True,
                metadata={"use_chain_orchestrator": True, "modifies_files": True, "target_app": "OrbitApp", "file_path": str(cfg)},
            )
            n5_plan = ge.create_goal_and_plan("Optimizar OrbitApp", custom_tasks=[t_n5])
            ge.authorize_plan(n5_plan)  # N6 aprobado
            in_q.put("no")  # N5 rechaza explícitamente en el mismo canal compartido
            res_n5_denied = ge.execute_plan(n5_plan, strict_approval=True, enable_replan=False)
            self.assertNotEqual(res_n5_denied.final_status, GoalStatus.COMPLETED)
            self.assertEqual(cfg.read_text(encoding="utf-8"), initial_ini)
        finally:
            runtime.shutdown()


class JarvisRuntimeIntegrationTests(_IsolatedRuntimeTestCase):
    """Pruebas obligatorias de integración (9.C): modos lazy, voz fail-closed y recuperación."""

    def test_c1_console_text_main_subprocess_loads_no_audio_or_llm_and_closes_runtime(self) -> None:
        ISOLATED_SANDBOX_ROOT.mkdir(parents=True, exist_ok=True)
        sub_sandbox = (ISOLATED_SANDBOX_ROOT / f"rt_c1_{uuid.uuid4().hex[:10]}").resolve()
        sub_sandbox.mkdir(parents=True, exist_ok=True)
        sub_log = self.ext_root / "subproc_main_text.log"

        probe = (
            "import builtins, json, logging, os, sys; "
            "builtins.input = lambda _p='': 'salir'; "
            "from src.utils.logger import setup_logger; "
            f"setup_logger('JARVIS', log_file={str(sub_log)!r}, stream=None, replace_handlers=True, delay=False); "
            "import main; "
            "main.main([]); "
            "forbidden = ('faster_whisper', 'openwakeword', 'sounddevice', 'src.audio.stt', "
            "'src.audio.recorder', 'src.audio.wake_word', 'src.audio.tts', 'src.brain.ollama_client', "
            "'src.brain.gemini_client', 'src.brain.claude_client', 'src.brain.openai_client', 'src.brain.codex_client'); "
            "loaded = sorted(m for m in forbidden if m in sys.modules); "
            "print(json.dumps({'loaded': loaded})); "
            "logging.shutdown()"
        )
        env = dict(os.environ)
        env["JARVIS_ENV"] = "test"
        env["JARVIS_TEST_TEMP_ROOT"] = str(sub_sandbox)
        try:
            proc = subprocess.run(
                [sys.executable, "-B", "-c", probe],
                cwd=str(REPO_ROOT),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        finally:
            shutil.rmtree(sub_sandbox, ignore_errors=True)

        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(payload["loaded"], [])
        self.assertTrue(sub_log.exists())
        self.assertIn("=== Inicializando J.A.R.V.I.S.", sub_log.read_text(encoding="utf-8"))

    def test_c2_tts_is_lazy_in_text_mode_and_active_in_tts_mode_without_stt(self) -> None:
        _, _, _, _sm, bm = self._build_isolated_components()
        tts_instances: list[MagicMock] = []

        def fake_tts_factory() -> MagicMock:
            tts = MagicMock()
            tts.is_speaking = False
            tts.speak.return_value = None
            tts_instances.append(tts)
            return tts

        # 1) Modo TEXT: TTS no se crea en "hola", recién al pedir "/voz", y se cierra al salir.
        rt_text = JarvisRuntime(bm, input_mode="TEXT")
        startup_text = rt_text.initialize(
            lambda m, *, input_mode: evaluate_runtime_startup(
                input_mode=input_mode,
                brain_manager=m,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
        )
        try:
            cmds_text = iter(["hola", "/voz", "salir"])
            outputs_text: list[str] = []
            jarvis_main.run_console_session(
                bm,
                enable_tts=False,
                input_fn=lambda _p: next(cmds_text),
                output_fn=outputs_text.append,
                tts_factory=fake_tts_factory,
                orchestrator=startup_text.orchestrator,
                memory_engine=startup_text.memory_engine,
                runtime_readiness=rt_text.readiness,
                approval_channel=rt_text.require_approval_channel(),
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
            self.assertEqual(len(tts_instances), 1)
            tts_instances[0].close.assert_called_once()
        finally:
            rt_text.shutdown()

        # 2) Modo TTS: inicializa TTS para consola hablada sin cargar STT/micrófono.
        tts_instances.clear()
        rt_tts = JarvisRuntime(bm, input_mode="TTS")
        startup_tts = rt_tts.initialize(
            lambda m, *, input_mode: evaluate_runtime_startup(
                input_mode=input_mode,
                brain_manager=m,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
        )
        try:
            cmds_tts = iter(["buenos dias", "salir"])
            jarvis_main.run_console_session(
                bm,
                enable_tts=True,
                input_fn=lambda _p: next(cmds_tts),
                output_fn=lambda _m: None,
                tts_factory=fake_tts_factory,
                orchestrator=startup_tts.orchestrator,
                memory_engine=startup_tts.memory_engine,
                runtime_readiness=rt_tts.readiness,
                approval_channel=rt_tts.require_approval_channel(),
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
            self.assertEqual(len(tts_instances), 1)
            self.assertGreaterEqual(tts_instances[0].speak.call_count, 1)
            tts_instances[0].close.assert_called_once()
        finally:
            rt_tts.shutdown()

    def test_c3_voice_is_lazy_in_runtime_and_voice_approval_fails_closed(self) -> None:
        # 1) Subproceso limpio: inicializar JarvisRuntime(VOICE) no importa módulos de audio/Whisper.
        sub_log = self.ext_root / "subproc_voice_lazy.log"
        probe = (
            "import json, logging, sys; "
            "from pathlib import Path; "
            "from src.utils.logger import setup_logger; "
            f"setup_logger('JARVIS', log_file={str(sub_log)!r}, stream=None, replace_handlers=True, delay=False); "
            "from src.brain.brain_manager import BrainManager; "
            "from src.brain.memory import ConversationMemory; "
            "from src.runtime import JarvisRuntime, VoiceApprovalChannel, evaluate_runtime_startup; "
            "from src.tools.skill_manager import SkillManager; "
            f"tx_dir = Path({str(self.journal_dir)!r}); "
            f"db_file = Path({str(self.db_path)!r}); "
            "bm = BrainManager(initial_mode='OLLAMA', skill_manager=SkillManager(), "
            "memory=ConversationMemory(max_turns=4, storage_file=None, auto_save=False), lazy_init=True); "
            "rt = JarvisRuntime(bm, input_mode='VOICE'); "
            "rt.initialize(lambda m, *, input_mode: evaluate_runtime_startup("
            "input_mode=input_mode, brain_manager=m, journal_dir=tx_dir, db_path=db_file)); "
            "ch = rt.require_approval_channel(); "
            "assert isinstance(ch, VoiceApprovalChannel); "
            "assert not ch.is_interactive; "
            "forbidden = ('faster_whisper', 'openwakeword', 'sounddevice', 'src.audio', 'src.audio.stt', 'src.audio.recorder', 'src.audio.wake_word', 'src.audio.tts'); "
            "loaded = sorted(m for m in sys.modules if any(m == f or m.startswith(f + '.') for f in forbidden)); "
            "rt.shutdown(); "
            "print(json.dumps({'loaded': loaded, 'state': rt.state.value})); "
            "logging.shutdown()"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(payload["loaded"], [])
        self.assertEqual(payload["state"], "STOPPED")

        # 2) VoiceApprovalChannel (incluso con STT diciendo "sí") falla cerrado en N6 y N5.
        _, _, orch, sm, bm = self._build_isolated_components()
        voice_out: list[str] = []
        voice_ch = VoiceApprovalChannel(transcript_provider=lambda: "sí", notify_fn=voice_out.append)
        ge = GoalEngine(
            skill_manager=sm,
            brain_manager=bm,
            chain_orchestrator=orch,
            goal_store=EphemeralGoalStore(),
            approval_channel=voice_ch,
            use_ai=False,
        )
        out_voice_md = self.export_dir / "voice_blocked.md"
        t_voice = GoalTask(
            task_id="t_voice_sens",
            title="Exportar sensible",
            description="No debe aprobarse por voz",
            skill_name="document_export",
            skill_params={"title": "Voz", "content": "Bloqueado", "output_path": str(out_voice_md)},
            risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
            requires_approval=True,
        )
        v_plan = ge.create_goal_and_plan("Exportar por voz", custom_tasks=[t_voice])
        v_res = ge.execute_plan(v_plan, strict_approval=False, enable_replan=False)
        self.assertTrue(v_res.stopped_for_approval)
        self.assertEqual(v_res.final_status, GoalStatus.AWAITING_APPROVAL)
        self.assertFalse(out_voice_md.exists())

        cfg = self.workspace_dir / "voice_n5.ini"
        cfg.write_text("[ScalabilityGroups]\nsg.ShadowQuality=3\n", encoding="utf-8")
        op = ChangeOperation(
            id="op-v1",
            file_path=str(cfg),
            format="ini",
            operation_type="update_key",
            section="ScalabilityGroups",
            key="sg.ShadowQuality",
            expected_current_value="3",
            proposed_value="1",
            justification="Test voz fail-closed",
            risk_level="LOW",
            evidence="VERIFIED",
            verification_method="ini_key_match",
            expected_file_hash=compute_sha256_file(cfg),
        )
        orch.create_execution("exec-voice-n5")
        cplan = ChangePlan(
            plan_id="plan-voice-n5",
            execution_id="exec-voice-n5",
            user_goal="Test voz fail-closed",
            application_name="VoiceGame",
            application_version="1.0",
            hardware_context={"gpu": "GTX 1660"},
            operations=[op],
            provider="local",
        )
        sim = orch.simulate_plan(cplan)
        with self.assertRaises(ApprovalBindingError):
            orch.authorize_plan_interactively(
                cplan,
                approval_hash=sim["approval_hash"],
                approval_channel=voice_ch,
            )

        # 3) main(["--voice"]) delega a run_voice_session con VoiceApprovalChannel y cierra runtime.
        with patch.object(jarvis_main, "ConversationMemory", return_value=bm.memory), patch.object(
            jarvis_main, "SkillManager", return_value=sm
        ), patch.object(jarvis_main, "BrainManager", return_value=bm), patch.object(
            jarvis_main,
            "prepare_runtime_startup",
            side_effect=lambda mgr, *, input_mode: evaluate_runtime_startup(
                input_mode=input_mode,
                brain_manager=mgr,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            ),
        ), patch.object(jarvis_main, "run_voice_session") as voice_session_mock:
            jarvis_main.main(["--voice"])

        voice_session_mock.assert_called_once()
        kwargs = voice_session_mock.call_args.kwargs
        self.assertIsInstance(kwargs["approval_channel"], VoiceApprovalChannel)
        self.assertEqual(kwargs["runtime_readiness"].input_mode, "VOICE")

    def test_c4_recovery_does_not_repeat_completed_operations_or_reuse_session_approvals(self) -> None:
        # Parte A: Recuperación N5 vía JarvisRuntime no repite operaciones ya recuperadas/completadas.
        editor, tx_mgr, orch, sm, bm = self._build_isolated_components()
        cfg = self.workspace_dir / "recovery_once.ini"
        initial_txt = "[ScalabilityGroups]\nsg.ShadowQuality=3\nsg.TextureQuality=3\n"
        cfg.write_text(initial_txt, encoding="utf-8")
        h0 = compute_sha256_file(cfg)

        def _make_op(op_id: str, key: str, deps=None) -> ChangeOperation:
            return ChangeOperation(
                id=op_id,
                file_path=str(cfg),
                format="ini",
                operation_type="update_key",
                section="ScalabilityGroups",
                key=key,
                expected_current_value="3",
                proposed_value="1",
                justification="Test recuperación C4",
                risk_level="LOW",
                evidence="VERIFIED",
                verification_method="ini_key_match",
                expected_file_hash=h0,
                depends_on=list(deps or []),
            )

        # 1) Ejecución COMMITTED previa no se revierte ni re-ejecuta al arrancar JarvisRuntime.
        orch.create_execution("exec-committed-c4")
        plan_done = ChangePlan(
            plan_id="plan-committed-c4",
            execution_id="exec-committed-c4",
            user_goal="Transacción ya completada",
            application_name="Game",
            application_version="1.0",
            hardware_context={"gpu": "GTX 1660"},
            operations=[_make_op("op-c1", "sg.ShadowQuality")],
            provider="local",
        )
        sim_done = orch.simulate_plan(plan_done)
        tok_done = orch.authorize_plan_interactively(
            plan_done, approval_hash=sim_done["approval_hash"], input_fn=lambda _: "sí"
        )
        orch.execute_approved_plan(plan_done, approval_hash=sim_done["approval_hash"], authorization_token=tok_done)
        committed_hash = compute_sha256_file(cfg)
        self.assertNotEqual(committed_hash, h0)

        rt_check_committed = JarvisRuntime(bm, input_mode="TEXT")
        res_committed = rt_check_committed.initialize(
            lambda m, *, input_mode: evaluate_runtime_startup(
                input_mode=input_mode,
                brain_manager=m,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
        )
        self.assertEqual(res_committed.readiness.n5.inspection_status, N5InspectionStatus.CLEAN_VERIFIED)
        self.assertEqual(res_committed.readiness.n5.recovered_count, 0)
        self.assertEqual(compute_sha256_file(cfg), committed_hash)
        rt_check_committed.shutdown()

        # 2) Transacción interrumpida en segundo archivo se recupera exactamente 1 vez.
        cfg_pending = self.workspace_dir / "pending_once.ini"
        cfg_pending.write_text(initial_txt, encoding="utf-8")
        hp0 = compute_sha256_file(cfg_pending)
        op_p1 = ChangeOperation(
            id="op-p1",
            file_path=str(cfg_pending),
            format="ini",
            operation_type="update_key",
            section="ScalabilityGroups",
            key="sg.ShadowQuality",
            expected_current_value="3",
            proposed_value="1",
            justification="Pendiente 1",
            risk_level="LOW",
            evidence="VERIFIED",
            verification_method="ini_key_match",
            expected_file_hash=hp0,
        )
        op_p2 = ChangeOperation(
            id="op-p2",
            file_path=str(cfg_pending),
            format="ini",
            operation_type="update_key",
            section="ScalabilityGroups",
            key="sg.TextureQuality",
            expected_current_value="3",
            proposed_value="1",
            justification="Pendiente 2",
            risk_level="LOW",
            evidence="VERIFIED",
            verification_method="ini_key_match",
            expected_file_hash=hp0,
            depends_on=["op-p1"],
        )
        orch.create_execution("exec-pending-c4")
        plan_pending = ChangePlan(
            plan_id="plan-pending-c4",
            execution_id="exec-pending-c4",
            user_goal="Transacción interrumpida",
            application_name="Game",
            application_version="1.0",
            hardware_context={"gpu": "GTX 1660"},
            operations=[op_p1, op_p2],
            provider="local",
        )
        sim_p = orch.simulate_plan(plan_pending)
        tok_p = orch.authorize_plan_interactively(
            plan_pending, approval_hash=sim_p["approval_hash"], input_fn=lambda _: "sí"
        )

        def _interrupt(hook: str, _tx: str, op_id: str | None) -> None:
            if hook == "after_os_replace_before_applied" and op_id == "op-p1":
                raise SimulatedTransactionInterrupt("Interrupción controlada")

        tx_mgr.journal.fault_injector = _interrupt
        with self.assertRaises(SimulatedTransactionInterrupt):
            orch.execute_approved_plan(plan_pending, approval_hash=sim_p["approval_hash"], authorization_token=tok_p)
        tx_mgr.journal.fault_injector = None

        rt_rec_1 = JarvisRuntime(bm, input_mode="TEXT")
        res_rec_1 = rt_rec_1.initialize(
            lambda m, *, input_mode: evaluate_runtime_startup(
                input_mode=input_mode,
                brain_manager=m,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
        )
        self.assertEqual(res_rec_1.readiness.n5.inspection_status, N5InspectionStatus.RECOVERED)
        self.assertEqual(res_rec_1.readiness.n5.recovered_count, 1)
        self.assertEqual(compute_sha256_file(cfg_pending), hp0)
        rt_rec_1.shutdown()

        rt_rec_2 = JarvisRuntime(bm, input_mode="TEXT")
        res_rec_2 = rt_rec_2.initialize(
            lambda m, *, input_mode: evaluate_runtime_startup(
                input_mode=input_mode,
                brain_manager=m,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
        )
        self.assertEqual(res_rec_2.readiness.n5.inspection_status, N5InspectionStatus.CLEAN_VERIFIED)
        self.assertEqual(res_rec_2.readiness.n5.recovered_count, 0)
        rt_rec_2.shutdown()

        # Parte B: Recuperación N6 tras reinicio no repite tareas COMPLETED ni reutiliza aprobaciones previas.
        time_counter = _ReadOnlyCounterSkill()
        reg_c4 = ToolRegistry.default_core_registry().with_trusted_test_bindings(
            {"system_time": _ReadOnlyCounterSkill}
        )
        sm.set_tool_registry(reg_c4)
        sm.skills["system_time"] = time_counter
        store = GoalStore(store_dir=self.goals_dir)
        out_c4 = self.export_dir / "session_isolation_c4.md"

        t_done = GoalTask(
            task_id="t1_ro_done",
            title="Consultar hora",
            description="Solo lectura completada en sesión 1",
            skill_name="system_time",
            skill_params={},
            risk_category=TaskRiskCategory.LOW_RISK_EXECUTION,
            requires_approval=False,
        )
        t_sens = GoalTask(
            task_id="t2_sens_export",
            title="Exportar informe",
            description="Sensible aprobada en sesión 1 pero pausada",
            skill_name="document_export",
            skill_params={"title": "C4", "content": "No reusar", "output_path": str(out_c4)},
            risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
            requires_approval=True,
            depends_on=["t1_ro_done"],
        )

        # Sesión 1: ejecuta t1_ro_done y aprueba t2_sens_export bajo session_1, luego pausa sin ejecutar t2.
        ch_s1 = ConsoleApprovalChannel(input_fn=lambda _p: "sí", output_fn=lambda _m: None)
        ge_s1 = GoalEngine(
            skill_manager=sm,
            brain_manager=bm,
            goal_store=store,
            approval_channel=ch_s1,
            approval_session_id="runtime_session_c4_001",
            use_ai=False,
        )
        g_plan = ge_s1.create_goal_and_plan("Plan con tarea completada y aprobación de sesión 1", custom_tasks=[t_done, t_sens])
        ge_s1.supervisor.execute_single_task(g_plan, g_plan.get_task("t1_ro_done"))  # type: ignore[arg-type]
        self.assertEqual(time_counter.call_count, 1)
        ge_s1.supervisor.authorize_sensitive_tasks(g_plan, task_ids=["t2_sens_export"])
        self.assertEqual(g_plan.get_task("t2_sens_export").status, TaskStatus.APPROVED)  # type: ignore[union-attr]
        g_plan.status = GoalStatus.PAUSED
        store.save_plan(g_plan, set_active=True)
        ch_s1.close()

        # Sesión 2 (nuevo JarvisRuntime + approval_session_id distinto):
        # primero sin canal válido -> t1 NO se repite y t2 revoca aprobación previa (no escribe archivo).
        rt_s2 = JarvisRuntime(bm, input_mode="TEXT", approval_channel=UnavailableApprovalChannel())
        rt_s2.initialize(
            lambda m, *, input_mode: evaluate_runtime_startup(
                input_mode=input_mode,
                brain_manager=m,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
        )
        try:
            ge_s2_blocked = GoalEngine(
                skill_manager=sm,
                brain_manager=bm,
                goal_store=store,
                approval_channel=rt_s2.require_approval_channel(),
                approval_session_id="runtime_session_c4_002",
                use_ai=False,
            )
            res_s2_blk = ge_s2_blocked.resume_plan(execute=True, enable_replan=False)
            self.assertEqual(time_counter.call_count, 1)
            self.assertTrue(res_s2_blk.stopped_for_approval)
            self.assertEqual(res_s2_blk.final_status, GoalStatus.AWAITING_APPROVAL)
            self.assertFalse(out_c4.exists())
        finally:
            rt_s2.shutdown()

        # Confirmación explícita en sesión 2 completa t2 sin repetir t1.
        rt_s2_ok = JarvisRuntime(bm, input_mode="TEXT", input_fn=lambda _p: "aprobar", output_fn=lambda _m: None)
        rt_s2_ok.initialize(
            lambda m, *, input_mode: evaluate_runtime_startup(
                input_mode=input_mode,
                brain_manager=m,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
        )
        try:
            ge_s2_ok = GoalEngine(
                skill_manager=sm,
                brain_manager=bm,
                goal_store=store,
                approval_channel=rt_s2_ok.require_approval_channel(),
                approval_session_id="runtime_session_c4_002",
                use_ai=False,
            )
            res_s2_ok = ge_s2_ok.resume_plan(execute=True, enable_replan=False)
            self.assertEqual(res_s2_ok.final_status, GoalStatus.COMPLETED)
            self.assertEqual(time_counter.call_count, 1)
            self.assertTrue(out_c4.exists())
        finally:
            rt_s2_ok.shutdown()


if __name__ == "__main__":
    unittest.main()
