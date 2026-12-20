"""Suite adversarial de regresión para N9.1 / Tarea 2 — Remediación F01 + F02 (Auditoría Argon).

Verifica con efectos observables en directorios temporales aislados (sin tocar `data/` ni
`jarvis_system.log`):
- F01 (vínculo criptográfico obligatorio de aprobaciones N6):
  1. Tarea aprobada con `approval_bound_hash=None`.
  2. Tarea aprobada con `approval_bound_hash=""` o espacios en blanco.
  3. `approval_hash` falso o ausente.
  4. `approval_bound_hash` distinto del `plan_hash` vigente.
  5. Exploit exacto reproducido por Argon (`to_dict()` / `from_dict()` con `document_export`,
     `TaskStatus.APPROVED`, `approval_granted=True`, `approval_bound_hash=None` -> bloqueado,
     cero creación de `forged_approved.md`, cero invocación de la skill y bloqueo de lavado
     mediante `bind_approval()`).
  6. Plan modificado después de aprobar e invalidación automática de aprobaciones pendientes
     en replanificación legítima (`_attempt_replan`).
  7. Plan multitarea donde una aprobación inválida bloquea esa tarea (incluso inyectada en
     caliente con `strict_approval=False`).
  8. Llamadas directas a `execute_single_task()` y `_execute_registered_skill()`.
  9. Ruta gobernada `_execute_via_chain_orchestrator()` preservando autoridad exclusiva de N5.
  10. Flujos legítimos de aprobación (completos, incrementales y `GoalTask.grant_approval()`).
- F02 (propagación consistente y fail-closed del `ToolRegistry` efectivo):
  1. `SkillManager` con `ToolRegistry` custom válido propagado en `RuntimeReadiness`,
     `SkillManager`, `BrainManager`, `GoalSkillSelector` y `GoalSupervisor`.
  2. `main._bind_readiness_guards` preserva el `ToolRegistry` efectivo bajo N5 `BLOCKED`.
  3. `BrainManager` utiliza el mismo registro efectivo en `intent_router` y `process_turn`.
  4. Registros inválidos, corruptos o de tipo incorrecto fallan de forma cerrada en todos los
     consumidores runtime.
  5. Compatibilidad con `ToolRegistry.default_core_registry()` preservada.
  6. Idempotencia de `bind_readiness_guards` ante el mismo `RuntimeReadiness` sin perder la
     asociación con el registro efectivo.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import stat
import time
from types import SimpleNamespace
from typing import Any, Optional
import unittest
from unittest.mock import MagicMock, patch
import uuid

os.environ["JARVIS_ENV"] = "test"

from config.settings import BASE_DIR
import main as jarvis_main
from skills.base_skill import BaseSkill
from skills.document_export_skill import DocumentExportSkill
from skills.file_editor_skill import AuditLogger, FileEditorSkill, compute_sha256_file
from skills.system_skills import TimeSkill
from src.brain.brain_manager import BrainManager
from src.brain.chain_orchestrator import ChainOrchestrator, ChangeOperation, ChangePlan
from src.brain.goal_engine import GoalEngine
from src.brain.goal_models import (
    Goal,
    GoalAuthorizationError,
    GoalContext,
    GoalPersistenceError,
    GoalPlan,
    GoalPolicyViolationError,
    GoalStatus,
    GoalTask,
    TaskRiskCategory,
    TaskStatus,
)
from src.brain.goal_persistence import EphemeralGoalStore, GoalStore
from src.brain.goal_skill_selector import GoalSkillSelector
from src.brain.memory import ConversationMemory
from src.brain.transaction_manager import (
    SimulatedTransactionInterrupt,
    TransactionManager,
    TransactionState,
)
from src.runtime.readiness import (
    N5InspectionStatus,
    SubsystemReadiness,
    bind_readiness_guards,
    evaluate_runtime_startup,
    is_mutable_skill_call,
    resolve_effective_tool_registry,
)
from src.tools.skill_manager import SkillManager
from src.tools.tool_registry import (
    ExecutionChannel,
    MutabilityScope,
    ToolDefinition,
    ToolRegistry,
    ToolRiskLevel,
    TrustBoundary,
)
from tests.logger_isolation import IsolatedLoggingContext, snapshot_protected_paths


REPO_ROOT: Path = Path(BASE_DIR).resolve()
PROTECTED_MEMORY_STORE: Path = REPO_ROOT / "data" / "memory_store.json"
PROTECTED_AUDIT_LOG: Path = REPO_ROOT / "data" / "file_editor_audit.jsonl"
ISOLATED_SANDBOX_ROOT: Path = (REPO_ROOT / "temp" / "jarvis_test_isolated").resolve()


def _fingerprint(path: Path) -> tuple[bool, Optional[int], Optional[str]]:
    if not path.exists():
        return False, None, None
    raw = path.read_bytes()
    return True, len(raw), hashlib.sha256(raw).hexdigest().lower()


def _data_snapshot() -> dict[str, Any]:
    return {
        "memory_store": _fingerprint(PROTECTED_MEMORY_STORE),
        "audit_log": _fingerprint(PROTECTED_AUDIT_LOG),
        "experiences_db": (REPO_ROOT / "data" / "experiences.db").exists(),
        "goals_dir": (REPO_ROOT / "data" / "goals").exists(),
        "transactions_dir": (REPO_ROOT / "data" / "transactions").exists(),
        "protected_paths": snapshot_protected_paths(base_dir=REPO_ROOT),
    }


def _cleanup_dir(root: Path) -> None:
    if not root.exists():
        return

    def _on_err(func: Any, p: str, _exc: Any) -> None:
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            func(p)
        except OSError:
            pass

    for _ in range(4):
        try:
            shutil.rmtree(root, onerror=_on_err)
            if not root.exists():
                return
        except OSError:
            time.sleep(0.02)


class _DummyLLM:
    def __init__(self, reply: str = "Respuesta simulada en memoria.") -> None:
        self.reply = reply

    def generate_response(self, prompt: str, **_kwargs: Any) -> str:
        return self.reply


class _TrustedReadonlyTimeDouble(BaseSkill):
    """Doble de solo lectura confiable vinculado explícitamente en tests de F02."""

    def __init__(self) -> None:
        super().__init__(
            name="system_time",
            description="Consulta la hora actual del sistema.",
            parameters={"type": "object", "properties": {}, "required": []},
        )
        self.call_count = 0

    def execute(self, **_kwargs: Any) -> str:
        self.call_count += 1
        return "HORA_DOBLE_CONFIABLE_OK"


class _CustomReadonlyDiagSkill(BaseSkill):
    """Herramienta custom declarada en un ToolRegistry aislado de prueba."""

    def __init__(self) -> None:
        super().__init__(
            name="custom_diag_probe",
            description="Sonda diagnóstica custom de solo lectura.",
            parameters={"type": "object", "properties": {}, "required": []},
        )
        self.call_count = 0

    def execute(self, **_kwargs: Any) -> str:
        self.call_count += 1
        return "DIAG_CUSTOM_OK"


class _BaseArgonRemediationTestCase(unittest.TestCase):
    _suite_baseline: dict[str, Any] = {}

    @classmethod
    def setUpClass(cls) -> None:
        os.environ["JARVIS_ENV"] = "test"
        cls._suite_baseline = _data_snapshot()

    @classmethod
    def tearDownClass(cls) -> None:
        after = _data_snapshot()
        if after != cls._suite_baseline:
            raise AssertionError(
                f"Violación de integridad en data/: antes={cls._suite_baseline}, después={after}"
            )

    def setUp(self) -> None:
        os.environ["JARVIS_ENV"] = "test"
        self._before = _data_snapshot()
        ISOLATED_SANDBOX_ROOT.mkdir(parents=True, exist_ok=True)
        self.run_root = (ISOLATED_SANDBOX_ROOT / f"f01f02_{uuid.uuid4().hex}").resolve()
        self.workspace_dir = self.run_root / "workspace"
        self.backup_dir = self.run_root / "backups"
        self.export_dir = self.run_root / "exports"
        self.journal_dir = self.run_root / "transactions"
        self.goals_dir = self.run_root / "goals"
        self.audit_path = self.run_root / "file_editor_audit.jsonl"
        self.db_path = self.run_root / "experiences.db"
        for folder in (self.workspace_dir, self.backup_dir, self.export_dir, self.goals_dir):
            folder.mkdir(parents=True, exist_ok=True)
        self._logging_ctx = IsolatedLoggingContext(self.run_root / "logs")
        self._logging_ctx.__enter__()
        self.addCleanup(self._logging_ctx.__exit__, None, None, None)

    def tearDown(self) -> None:
        try:
            self._logging_ctx.__exit__(None, None, None)
        finally:
            _cleanup_dir(self.run_root)
            self.assertEqual(self._before, _data_snapshot())

    def _build_env(
        self,
        *,
        editor: Optional[FileEditorSkill] = None,
        chain_orchestrator: Optional[Any] = None,
        goal_store: Optional[Any] = None,
    ) -> tuple[FileEditorSkill, DocumentExportSkill, SkillManager, BrainManager, GoalEngine]:
        fe = editor or FileEditorSkill(
            authorized_roots=[self.workspace_dir, self.backup_dir],
            backup_dir=self.backup_dir,
            audit_logger=AuditLogger(self.audit_path),
            sleep_fn=lambda _s: None,
        )
        de = DocumentExportSkill(allowed_roots=[self.export_dir])
        sm = SkillManager(core_skill_overrides={"file_editor": fe, "document_export": de})
        bm = BrainManager(
            initial_mode="OLLAMA",
            ollama_brain=_DummyLLM(),  # type: ignore[arg-type]
            skill_manager=sm,
            memory=ConversationMemory(max_turns=6, storage_file=None, auto_save=False),
            allow_cloud_fallback=False,
            lazy_init=True,
        )
        ge = GoalEngine(
            skill_manager=sm,
            brain_manager=bm,
            chain_orchestrator=chain_orchestrator,
            goal_store=goal_store or EphemeralGoalStore(),
            use_ai=False,
        )
        return fe, de, sm, bm, ge

    def _create_persisted_recovery_failed(self, execution_id: str = "exec-argon-rf") -> FileEditorSkill:
        self.journal_dir.mkdir(parents=True, exist_ok=True)
        editor = FileEditorSkill(
            authorized_roots=[self.workspace_dir, self.backup_dir],
            backup_dir=self.backup_dir,
            audit_logger=AuditLogger(self.audit_path),
            sleep_fn=lambda _s: None,
        )
        tx_mgr = TransactionManager(editor, journal_dir=self.journal_dir, lock_timeout_sec=1.0)
        orch = ChainOrchestrator(file_editor=editor, transaction_manager=tx_mgr)

        cfg = self.workspace_dir / f"{execution_id}.ini"
        cfg.write_text("[ScalabilityGroups]\nsg.ShadowQuality=3\nsg.TextureQuality=3\n", encoding="utf-8")
        h0 = compute_sha256_file(cfg)
        ops = [
            ChangeOperation(
                id="op-1",
                file_path=str(cfg.resolve()),
                format="ini",
                operation_type="update_key",
                section="ScalabilityGroups",
                key="sg.ShadowQuality",
                expected_current_value="3",
                proposed_value="1",
                justification="Remediación Argon F02",
                risk_level="LOW",
                evidence="VERIFIED",
                verification_method="read_back_and_verify_ini_key_and_sha256",
                reversible=True,
                requires_approval=True,
                expected_file_hash=h0,
            ),
            ChangeOperation(
                id="op-2",
                file_path=str(cfg.resolve()),
                format="ini",
                operation_type="update_key",
                section="ScalabilityGroups",
                key="sg.TextureQuality",
                expected_current_value="3",
                proposed_value="1",
                justification="Remediación Argon F02",
                risk_level="LOW",
                evidence="VERIFIED",
                verification_method="read_back_and_verify_ini_key_and_sha256",
                reversible=True,
                requires_approval=True,
                expected_file_hash=h0,
                depends_on=["op-1"],
            ),
        ]
        orch.create_execution(execution_id)
        plan = ChangePlan(
            plan_id=f"plan_{execution_id}",
            execution_id=execution_id,
            user_goal="Fallo controlado F02",
            application_name="CyberGame",
            application_version="1.0",
            hardware_context={"gpu_model": "NVIDIA GeForce GTX 1660", "vram_gb": 6},
            operations=ops,
            provider="local_test",
        )
        sim = orch.simulate_plan(plan)
        app_hash = str(sim["approval_hash"])
        token = orch.authorize_plan_interactively(plan, approval_hash=app_hash, input_fn=lambda _p: "sí")

        def _interrupt(hook: str, _tx_id: str, op_id: Optional[str]) -> None:
            if hook == "after_os_replace_before_applied" and op_id == "op-1":
                raise SimulatedTransactionInterrupt("Interrupción controlada F02")

        tx_mgr.journal.fault_injector = _interrupt
        with self.assertRaises(SimulatedTransactionInterrupt):
            orch.execute_approved_plan(plan, approval_hash=app_hash, authorization_token=token)
        tx_mgr.journal.fault_injector = None

        cfg.write_text("[ScalabilityGroups]\nsg.ShadowQuality=88\nsg.TextureQuality=88\n", encoding="utf-8")
        reports = orch.recover_pending_transactions()
        self.assertEqual(reports[0].final_state, TransactionState.RECOVERY_FAILED.value)
        return editor


class TestF01MandatoryApprovalBinding(_BaseArgonRemediationTestCase):
    """Pruebas adversariales obligatorias (1–10) para F01."""

    def _make_export_task(
        self,
        out_name: str,
        *,
        status: TaskStatus = TaskStatus.APPROVED,
        approval_granted: bool = True,
        approval_token: Optional[str] = "FORGED_TOK",
        approval_hash: Optional[str] = "forged_hash_no_plan_bind",
    ) -> tuple[Goal, GoalTask, Path]:
        out_file = self.export_dir / out_name
        goal = Goal(
            goal_id=f"g-{uuid.uuid4().hex[:8]}",
            raw_input="Exportar informe técnico en markdown",
            interpreted_summary="Exportar documento",
            context=GoalContext(),
            status=GoalStatus.APPROVED,
        )
        task = GoalTask(
            task_id="t_export",
            title="Exportar documento",
            description="Intenta exportar archivo sensible",
            skill_name="document_export",
            skill_params={
                "content": "# Contenido forjado",
                "title": "Forjado",
                "format": "md",
                "output_path": str(out_file),
            },
            risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
            requires_approval=True,
            status=status,
            approval_granted=approval_granted,
            approval_token=approval_token,
            approval_hash=approval_hash,
        )
        return goal, task, out_file

    def test_f01_01_approved_task_with_approval_bound_hash_none_rejected(self) -> None:
        """1. Tarea aprobada con `approval_bound_hash=None` es rechazada (con y sin strict_approval)."""
        _fe, de, _sm, _bm, ge = self._build_env()
        goal, task, out_file = self._make_export_task("case01_none.md")
        ge.supervisor.skill_selector.validate_task(task, goal.constraints)
        plan = GoalPlan(plan_id="p-f01-01", goal=goal, tasks=[task], approval_bound_hash=None)

        self.assertFalse(plan.verify_integrity())
        with patch.object(de, "execute", side_effect=AssertionError("No debe ejecutarse")) as spy:
            for strict in (True, False):
                with self.assertRaises(GoalAuthorizationError):
                    ge.supervisor.execute_plan(plan, strict_approval=strict, enable_replan=False)
        spy.assert_not_called()
        self.assertFalse(out_file.exists())

    def test_f01_02_approved_task_with_empty_or_whitespace_approval_bound_hash_rejected(self) -> None:
        """2. Tarea aprobada con `approval_bound_hash=''` o espacios en blanco es rechazada."""
        _fe, de, _sm, _bm, ge = self._build_env()
        for idx, bad_bound in enumerate(("", "   ", "\t\n")):
            goal, task, out_file = self._make_export_task(
                f"case02_empty_{idx}.md",
                approval_hash=bad_bound,
            )
            ge.supervisor.skill_selector.validate_task(task, goal.constraints)
            plan = GoalPlan(plan_id=f"p-f01-02-{idx}", goal=goal, tasks=[task], approval_bound_hash=bad_bound)

            self.assertFalse(plan.verify_integrity())
            with patch.object(de, "execute", side_effect=AssertionError("No debe ejecutarse")) as spy:
                for strict in (True, False):
                    with self.assertRaises(GoalAuthorizationError):
                        ge.supervisor.execute_plan(plan, strict_approval=strict, enable_replan=False)
            spy.assert_not_called()
            self.assertFalse(out_file.exists())

    def test_f01_03_forged_or_missing_task_approval_hash_rejected(self) -> None:
        """3. `approval_hash` falso, vacío o ausente cuando el plan sí fue vinculado es rechazado."""
        _fe, de, _sm, _bm, ge = self._build_env()
        for idx, bad_task_hash in enumerate(("fake_hash_999", "", "   ", None)):
            out_file = self.export_dir / f"case03_{idx}.md"
            t_exp = GoalTask(
                task_id="t_exp",
                title="Exportar",
                description="Exportar documento",
                skill_name="document_export",
                skill_params={"content": "Texto", "title": "T", "format": "md", "output_path": str(out_file)},
                risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
                requires_approval=True,
            )
            plan = ge.create_goal_and_plan(
                "Exportar resumen verificado del sistema",
                custom_tasks=[t_exp],
            )
            ge.authorize_plan(plan)
            t_exp.approval_hash = bad_task_hash

            self.assertFalse(plan.verify_integrity())
            with patch.object(de, "execute", side_effect=AssertionError("No debe ejecutarse")) as spy:
                with self.assertRaises(GoalAuthorizationError):
                    ge.supervisor.execute_plan(plan, strict_approval=False, enable_replan=False)
            spy.assert_not_called()
            self.assertFalse(out_file.exists())

    def test_f01_04_approval_bound_hash_different_from_current_plan_hash_rejected(self) -> None:
        """4. `approval_bound_hash` distinto del hash estructural vigente del plan es rechazado."""
        _fe, de, _sm, _bm, ge = self._build_env()
        stale_hash = "b" * 64
        goal, task, out_file = self._make_export_task("case04_stale.md", approval_hash=stale_hash)
        ge.supervisor.skill_selector.validate_task(task, goal.constraints)
        plan = GoalPlan(plan_id="p-f01-04", goal=goal, tasks=[task], approval_bound_hash=stale_hash)

        self.assertNotEqual(plan.plan_hash, stale_hash)
        self.assertFalse(plan.verify_integrity())
        with self.assertRaises(GoalPersistenceError):
            GoalPlan.from_dict(plan.to_dict())
        with patch.object(de, "execute", side_effect=AssertionError("No debe ejecutarse")) as spy:
            with self.assertRaises(GoalAuthorizationError):
                ge.supervisor.execute_plan(plan, strict_approval=True, enable_replan=False)
        spy.assert_not_called()
        self.assertFalse(out_file.exists())

    def test_f01_05_argon_exploit_serialized_and_restored_plan_rejected_without_side_effects(self) -> None:
        """5. Reproducción exacta del exploit de Argon (`forged_approved.md`): rechazo total sin efectos laterales."""
        _fe, de, _sm, bm, ge = self._build_env()
        evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        forged_out = self.export_dir / "forged_approved.md"
        goal, task, _ = self._make_export_task(
            "forged_approved.md",
            status=TaskStatus.APPROVED,
            approval_granted=True,
            approval_token="FAKE",
            approval_hash="forged_hash_no_plan_bind",
        )
        ge.supervisor.skill_selector.validate_task(task, goal.constraints)
        forged_plan = GoalPlan(
            plan_id="p-argon-exploit",
            goal=goal,
            tasks=[task],
            approval_bound_hash=None,
        )
        serialized = forged_plan.to_dict()

        with patch.object(de, "execute", side_effect=AssertionError("Jamás debe ejecutarse")) as spy:
            # a) Restauración vía `GoalPlan.from_dict()` rechazada como dato persistido no confiable.
            with self.assertRaises(GoalPersistenceError):
                GoalPlan.from_dict(serialized)

            # b) Intento de lavar la aprobación preforjada llamando `bind_approval()` rechazado.
            with self.assertRaises(GoalAuthorizationError):
                forged_plan.bind_approval()

            # c) Ejecución directa del objeto en memoria rechazada tanto con strict_approval=True como False.
            for strict in (True, False):
                with self.assertRaises(GoalAuthorizationError):
                    ge.supervisor.execute_plan(forged_plan, strict_approval=strict, enable_replan=False)

        spy.assert_not_called()
        self.assertFalse(forged_out.exists())
        self.assertEqual(list(self.export_dir.iterdir()), [])

    def test_f01_06_plan_modified_after_approval_and_replan_invalidates_pending_approvals(self) -> None:
        """6. Modificar el plan tras aprobar lo bloquea; una replanificación legítima invalida aprobaciones pendientes."""
        _fe, de, sm, _bm, ge = self._build_env()
        out_tampered = self.export_dir / "tampered_after_approval.md"
        t_doc = GoalTask(
            task_id="t_doc",
            title="Exportar",
            description="Exportación aprobada y luego alterada",
            skill_name="document_export",
            skill_params={"content": "Original", "title": "Original", "format": "md", "output_path": str(out_tampered)},
            risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
            requires_approval=True,
        )
        plan = ge.create_goal_and_plan("Exportar informe original del sistema", custom_tasks=[t_doc])
        ge.authorize_plan(plan)
        self.assertTrue(plan.verify_integrity())

        # Alteración post-aprobación (incluso si el atacante recalcula `plan.refresh_hash()`).
        t_doc.skill_params["content"] = "# Contenido inyectado tras aprobar"
        self.assertFalse(plan.verify_integrity())
        plan.refresh_hash()
        self.assertFalse(plan.verify_integrity())

        with patch.object(de, "execute", side_effect=AssertionError("No debe ejecutarse")) as spy:
            with self.assertRaises(GoalAuthorizationError):
                ge.supervisor.execute_plan(plan, strict_approval=False, enable_replan=False)
        spy.assert_not_called()
        self.assertFalse(out_tampered.exists())

        # Replanificación legítima tras fallo de una tarea previa de bajo riesgo (`web_extraction`,
        # solo lectura real): la tarea sensible pendiente debe perder su aprobación anterior y exigir re-aprobación.
        out_replan = self.export_dir / "after_replan.md"
        t_extract = GoalTask(
            task_id="t1_search",
            title="Extraer datos",
            description="Falla para disparar replan",
            skill_name="web_extraction",
            skill_params={"url": "https://example.org"},
            max_retries=0,
        )
        t_export2 = GoalTask(
            task_id="t2_export",
            title="Exportar independiente",
            description="Aprobada sobre v1 antes del replan",
            skill_name="document_export",
            skill_params={"content": "Reporte v1", "title": "R", "format": "md", "output_path": str(out_replan)},
            risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
            requires_approval=True,
        )
        plan_rpl = ge.create_goal_and_plan(
            "Investigar estado y exportar documento",
            custom_tasks=[t_extract, t_export2],
        )
        ge.authorize_plan(plan_rpl)
        self.assertTrue(t_export2.approval_granted)

        # Forzamos que `t1_search` falle primero sin tráfico de red real para que `_attempt_replan`
        # modifique el plan antes de `t2_export` (WebExtractionSkill expone `execute_with_envelope`).
        with patch.object(
            sm.skills["web_extraction"],
            "execute_with_envelope",
            return_value=("Error: fallo de red simulado", None, None),
        ):
            res_rpl = ge.supervisor.execute_plan(plan_rpl, strict_approval=False, enable_replan=True)

        self.assertTrue(res_rpl.stopped_for_approval)
        self.assertEqual(res_rpl.final_status, GoalStatus.AWAITING_APPROVAL)
        self.assertIsNone(plan_rpl.approval_bound_hash)
        self.assertFalse(t_export2.approval_granted)
        self.assertIsNone(t_export2.approval_hash)
        self.assertEqual(t_export2.status, TaskStatus.REQUIRES_APPROVAL)
        self.assertTrue(plan_rpl.verify_integrity())
        self.assertFalse(out_replan.exists())

    def test_f01_07_multi_task_plan_blocks_invalid_approval_including_mid_execution_tampering(self) -> None:
        """7. En un plan con varias tareas, una aprobación inválida jamás permite ejecutar esa tarea."""
        _fe, de, sm, _bm, ge = self._build_env()
        out_multi = self.export_dir / "multi_forged.md"

        t1 = GoalTask(
            task_id="t1_time",
            title="Consultar hora",
            description="Tarea inicial de bajo riesgo",
            skill_name="system_time",
            skill_params={},
        )
        t2 = GoalTask(
            task_id="t2_export",
            title="Exportar sensible",
            description="Depende de t1_time",
            skill_name="document_export",
            skill_params={"content": "Multi", "title": "M", "format": "md", "output_path": str(out_multi)},
            risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
            requires_approval=True,
            depends_on=["t1_time"],
        )
        plan = ge.create_goal_and_plan("Consultar hora del sistema y exportar nota", custom_tasks=[t1, t2])

        # Inyección TOCTOU en caliente mientras se ejecuta `t1_time`, con `strict_approval=False`.
        real_time_exec = sm.skills["system_time"].execute

        def _tamper_during_t1(**kw: Any) -> str:
            t2.approval_granted = True
            t2.approval_token = "MID_FLIGHT_FAKE"
            t2.approval_hash = "forged_mid_flight_hash"
            return real_time_exec(**kw)

        with patch.object(sm.skills["system_time"], "execute", side_effect=_tamper_during_t1), patch.object(
            de, "execute", side_effect=AssertionError("t2_export no debe ejecutarse")
        ) as export_spy:
            with self.assertRaises(GoalAuthorizationError):
                ge.supervisor.execute_plan(plan, strict_approval=False, enable_replan=False)

        export_spy.assert_not_called()
        self.assertFalse(out_multi.exists())

    def test_f01_08_direct_execute_single_task_and_execute_registered_skill_enforce_binding(self) -> None:
        """8. `execute_single_task()` y `_execute_registered_skill()` rechazan tareas sin vínculo válido."""
        _fe, de, _sm, _bm, ge = self._build_env()
        goal, task, out_file = self._make_export_task("case08_direct.md")
        ge.supervisor.skill_selector.validate_task(task, goal.constraints)
        plan = GoalPlan(plan_id="p-f01-08", goal=goal, tasks=[task], approval_bound_hash=None)

        with patch.object(de, "execute", side_effect=AssertionError("No debe ejecutarse")) as spy:
            with self.assertRaises(GoalAuthorizationError):
                ge.supervisor.execute_single_task(plan, task)
            with self.assertRaises(GoalAuthorizationError):
                ge.supervisor._execute_registered_skill(plan, task, {})

        # Caso adicional: `status=APPROVED` pero `approval_granted=False`.
        goal2, task2, out_file2 = self._make_export_task(
            "case08_inconsistent.md",
            status=TaskStatus.APPROVED,
            approval_granted=False,
            approval_token=None,
            approval_hash=None,
        )
        ge.supervisor.skill_selector.validate_task(task2, goal2.constraints)
        plan2 = GoalPlan(plan_id="p-f01-08b", goal=goal2, tasks=[task2], approval_bound_hash=None)
        self.assertFalse(plan2.verify_integrity())
        with self.assertRaises(GoalAuthorizationError):
            ge.supervisor.execute_single_task(plan2, task2)

        spy.assert_not_called()
        self.assertFalse(out_file.exists())
        self.assertFalse(out_file2.exists())

    def test_f01_09_chain_orchestrator_route_enforces_plan_binding_and_preserves_n5_authority(self) -> None:
        """9. `_execute_via_chain_orchestrator()` exige vínculo N6 válido y nunca reemplaza la aprobación N5."""
        self.journal_dir.mkdir(parents=True, exist_ok=True)
        cfg = self.workspace_dir / "valorant_settings.ini"
        initial_ini = "[General]\nFPSLimit=144\n"
        cfg.write_text(initial_ini, encoding="utf-8")

        fe = FileEditorSkill(
            authorized_roots=[self.workspace_dir, self.backup_dir],
            backup_dir=self.backup_dir,
            audit_logger=AuditLogger(self.audit_path),
            sleep_fn=lambda _s: None,
        )
        tx_mgr = TransactionManager(fe, journal_dir=self.journal_dir, lock_timeout_sec=1.0)
        real_orch = ChainOrchestrator(file_editor=fe, transaction_manager=tx_mgr)
        _fe, _de, _sm, _bm, ge = self._build_env(editor=fe, chain_orchestrator=real_orch)

        # a) Con `approval_bound_hash=None` o falso, no llega siquiera a invocar `ChainOrchestrator`.
        forged_goal = Goal(
            goal_id="g-chain-forged",
            raw_input="Optimizar FPSLimit a 60 en INI",
            interpreted_summary="Modificar INI",
            context=GoalContext(target_app="Valorant"),
            status=GoalStatus.APPROVED,
        )
        forged_chain_task = GoalTask(
            task_id="t_chain_forged",
            title="Modificar INI",
            description="Intenta entrar a ChainOrchestrator con aprobación forjada",
            skill_name="file_editor",
            skill_params={"action": "modify", "file_path": str(cfg)},
            risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
            requires_approval=True,
            status=TaskStatus.APPROVED,
            approval_granted=True,
            approval_token="FAKE",
            approval_hash="forged_chain_hash",
            metadata={"use_chain_orchestrator": True, "modifies_files": True, "target_app": "Valorant"},
        )
        ge.supervisor.skill_selector.validate_task(forged_chain_task, forged_goal.constraints)
        forged_chain_plan = GoalPlan(
            plan_id="p-chain-forged",
            goal=forged_goal,
            tasks=[forged_chain_task],
            approval_bound_hash=None,
        )

        with patch.object(
            real_orch,
            "prepare_interactive_optimization",
            side_effect=AssertionError("ChainOrchestrator no debe invocarse sin vínculo N6 válido"),
        ) as prep_spy:
            with self.assertRaises(GoalAuthorizationError):
                ge.supervisor._execute_via_chain_orchestrator(
                    plan=forged_chain_plan,
                    task=forged_chain_task,
                    input_fn=lambda _p: "sí",
                )
            with self.assertRaises(GoalAuthorizationError):
                ge.supervisor.execute_single_task(
                    forged_chain_plan,
                    forged_chain_task,
                    input_fn=lambda _p: "sí",
                )
        prep_spy.assert_not_called()
        self.assertEqual(cfg.read_text(encoding="utf-8"), initial_ini)

        # b) Con aprobación N6 válida, N6 NO sustituye a N5: si el usuario rechaza en N5 ("no"), no escribe.
        legit_task = GoalTask(
            task_id="t_chain_legit",
            title="Optimizar INI gobernado",
            description="Pasa por N6 y luego exige N5",
            skill_name="file_editor",
            skill_params={"action": "modify", "file_path": str(cfg)},
            risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
            requires_approval=True,
            metadata={
                "use_chain_orchestrator": True,
                "modifies_files": True,
                "target_app": "Valorant",
                "file_path": str(cfg),
            },
        )
        legit_plan = ge.create_goal_and_plan(
            "Reducir FPSLimit en valorant_settings.ini para estabilidad térmica",
            custom_tasks=[legit_task],
        )
        ge.authorize_plan(legit_plan)
        denied_n5 = ge.execute_plan(legit_plan, input_fn=lambda _p: "no", enable_replan=False)
        self.assertNotEqual(denied_n5.final_status, GoalStatus.COMPLETED)
        self.assertEqual(cfg.read_text(encoding="utf-8"), initial_ini)

    def test_f01_10_legitimate_approval_flows_persistence_and_task_grant_approval_succeed(self) -> None:
        """10. Los flujos legítimos (completos, persistidos, incrementales y `GoalTask.grant_approval`) funcionan."""
        store = GoalStore(store_dir=self.goals_dir)
        _fe, _de, _sm, _bm, ge = self._build_env(goal_store=store)
        out_a = self.export_dir / "legit_a.md"
        out_b = self.export_dir / "legit_b.md"

        ta = GoalTask(
            task_id="t_doc_a",
            title="Exportar A",
            description="Primera exportación aprobada",
            skill_name="document_export",
            skill_params={"content": "# Informe A", "title": "A", "format": "md", "output_path": str(out_a)},
            risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
            requires_approval=True,
        )
        tb = GoalTask(
            task_id="t_doc_b",
            title="Exportar B",
            description="Segunda exportación aprobada incrementalmente",
            skill_name="document_export",
            skill_params={"content": "# Informe B", "title": "B", "format": "md", "output_path": str(out_b)},
            risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
            requires_approval=True,
            depends_on=["t_doc_a"],
        )
        plan = ge.create_goal_and_plan(
            "Exportar dos informes verificados de arquitectura",
            custom_tasks=[ta, tb],
        )
        # Aprobación incremental: primero `t_doc_a`, luego `t_doc_b` sobre el mismo plan intacto.
        ge.supervisor.authorize_sensitive_tasks(plan, task_ids=["t_doc_a"])
        self.assertTrue(plan.verify_integrity())
        ge.supervisor.authorize_sensitive_tasks(plan, task_ids=["t_doc_b"])
        self.assertTrue(plan.verify_integrity())

        # Ida y vuelta por persistencia (`GoalStore` / `GoalPlan.from_dict`) conserva integridad válida.
        store.save_plan(plan, set_active=True)
        loaded_plan = store.load_plan(plan.plan_id)
        self.assertIsNotNone(loaded_plan)
        assert loaded_plan is not None
        self.assertTrue(loaded_plan.verify_integrity())

        res = ge.execute_plan(loaded_plan, strict_approval=True, enable_replan=False)
        self.assertEqual(res.final_status, GoalStatus.COMPLETED)
        self.assertTrue(out_a.exists())
        self.assertTrue(out_b.exists())
        self.assertTrue(loaded_plan.verify_integrity())

        # Compatibilidad unitaria directa de `GoalTask.grant_approval()` sin supervisor.
        standalone_task = GoalTask(
            task_id="t_unit",
            title="Unit",
            description="Transición unitaria",
            risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
            requires_approval=True,
        )
        standalone_task.grant_approval(approval_token="tok-unit", approval_hash="h-unit")
        self.assertEqual(standalone_task.status, TaskStatus.APPROVED)
        self.assertTrue(standalone_task.approval_granted)


class TestF02EffectiveToolRegistryPropagation(_BaseArgonRemediationTestCase):
    """Pruebas obligatorias (1–6) para F02."""

    def _build_custom_registry_and_manager(
        self,
        editor: FileEditorSkill,
    ) -> tuple[ToolRegistry, SkillManager, _TrustedReadonlyTimeDouble, _CustomReadonlyDiagSkill]:
        double_time = _TrustedReadonlyTimeDouble()
        custom_diag = _CustomReadonlyDiagSkill()
        de = DocumentExportSkill(allowed_roots=[self.export_dir])

        custom_reg = ToolRegistry.default_core_registry().with_trusted_test_bindings(
            {"system_time": _TrustedReadonlyTimeDouble}
        )
        custom_reg.register_definition(
            ToolDefinition(
                tool_id="custom_diag_probe",
                skill_class_name="_CustomReadonlyDiagSkill",
                expected_class_path=(
                    _CustomReadonlyDiagSkill.__module__,
                    _CustomReadonlyDiagSkill.__qualname__,
                ),
                description="Sonda diagnóstica custom de solo lectura.",
                parameters_schema={"type": "object", "properties": {}, "required": []},
                default_risk=ToolRiskLevel.LOW_RISK_EXECUTION,
                default_mutability=MutabilityScope.NONE,
                default_channels=frozenset(
                    {ExecutionChannel.DIRECT_SKILL, ExecutionChannel.GOAL_SUPERVISOR}
                ),
                requires_network=False,
                trust_boundary=TrustBoundary.TRUSTED_LOCAL,
                requires_approval_by_default=False,
            )
        )

        sm = SkillManager(core_skill_overrides={"file_editor": editor, "document_export": de})
        sm.set_tool_registry(custom_reg)
        sm.skills["system_time"] = double_time
        sm.skills["custom_diag_probe"] = custom_diag
        return custom_reg, sm, double_time, custom_diag

    def test_f02_01_custom_valid_registry_used_across_all_runtime_consumers(self) -> None:
        """1. Un `SkillManager` con `ToolRegistry` custom válido lo propaga a todos los consumidores."""
        editor = self._create_persisted_recovery_failed("exec-f02-01")
        custom_reg, sm, double_time, custom_diag = self._build_custom_registry_and_manager(editor)

        bm = BrainManager(
            initial_mode="OLLAMA",
            ollama_brain=_DummyLLM(),  # type: ignore[arg-type]
            skill_manager=sm,
            memory=ConversationMemory(max_turns=6, storage_file=None, auto_save=False),
            allow_cloud_fallback=False,
            lazy_init=True,
        )
        startup = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertFalse(startup.readiness.allow_mutable_operations)
        self.assertIs(resolve_effective_tool_registry(sm), custom_reg)

        # 1) SkillManager + guarda RuntimeReadiness
        self.assertEqual(sm.execute_skill("system_time"), "HORA_DOBLE_CONFIABLE_OK")
        self.assertEqual(sm.execute_skill("custom_diag_probe"), "DIAG_CUSTOM_OK")
        with patch.object(
            sm.skills["volume_control"],
            "execute",
            side_effect=AssertionError("Escritura debe seguir bloqueada bajo N5 BLOCKED"),
        ):
            vol_blocked = sm.execute_skill("volume_control", action="subir")
        self.assertIn("bloqueadas", vol_blocked.lower())

        # 2) GoalSkillSelector + GoalSupervisor
        selector = GoalSkillSelector(sm)
        self.assertTrue(selector.has_skill("custom_diag_probe"))
        self.assertFalse(selector.classify_skill_call("system_time", {}).is_mutable)
        self.assertFalse(selector.classify_skill_call("custom_diag_probe", {}).is_mutable)

        ge = GoalEngine(
            skill_manager=sm,
            brain_manager=bm,
            goal_store=EphemeralGoalStore(),
            use_ai=False,
        )
        t_custom = GoalTask(
            task_id="t_diag",
            title="Sonda custom",
            description="Ejecución de solo lectura con registro custom bajo N5 BLOCKED",
            skill_name="custom_diag_probe",
            skill_params={},
        )
        plan = ge.create_goal_and_plan(
            "Ejecutar sonda diagnóstica custom del sistema",
            custom_tasks=[t_custom],
        )
        res = ge.execute_plan(plan, strict_approval=False, enable_replan=False)
        self.assertEqual(res.final_status, GoalStatus.COMPLETED)
        self.assertEqual(double_time.call_count, 1)
        self.assertEqual(custom_diag.call_count, 2)

    def test_f02_02_main_bind_readiness_guards_preserves_effective_registry(self) -> None:
        """2. `main._bind_readiness_guards` conserva el `ToolRegistry` efectivo y sigue bloqueando mutables."""
        editor = self._create_persisted_recovery_failed("exec-f02-02")
        custom_reg, sm, double_time, _custom_diag = self._build_custom_registry_and_manager(editor)

        # Caso A: llamado sin `evaluate_runtime_startup` previo sobre `sm` (enlazado directo desde `main`).
        bm_direct = BrainManager(
            initial_mode="OLLAMA",
            ollama_brain=_DummyLLM(),  # type: ignore[arg-type]
            skill_manager=SkillManager(core_skill_overrides={"file_editor": editor}),
            memory=ConversationMemory(max_turns=4, storage_file=None, auto_save=False),
            allow_cloud_fallback=False,
            lazy_init=True,
        )
        startup = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm_direct,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertFalse(startup.readiness.allow_mutable_operations)

        bm_session = BrainManager(
            initial_mode="OLLAMA",
            ollama_brain=_DummyLLM(),  # type: ignore[arg-type]
            skill_manager=sm,
            memory=ConversationMemory(max_turns=4, storage_file=None, auto_save=False),
            allow_cloud_fallback=False,
            lazy_init=True,
        )
        jarvis_main._bind_readiness_guards(bm_session, startup.readiness)
        self.assertIs(sm.tool_registry, custom_reg)
        self.assertEqual(sm.execute_skill("system_time"), "HORA_DOBLE_CONFIABLE_OK")
        self.assertEqual(double_time.call_count, 1)

        with patch.object(
            sm.skills["clipboard_manager"],
            "execute",
            side_effect=AssertionError("No debe escribir en portapapeles bajo N5 BLOCKED"),
        ):
            clip_blocked = sm.execute_skill("clipboard_manager", action="write", text="dato")
        self.assertIn("bloqueadas", clip_blocked.lower())

    def test_f02_03_brain_manager_uses_effective_registry_in_intent_router_and_process_turn(self) -> None:
        """3. `BrainManager` utiliza el registro efectivo tanto en `intent_router` como en `process_turn`."""
        editor = self._create_persisted_recovery_failed("exec-f02-03")
        custom_reg, sm, double_time, _custom_diag = self._build_custom_registry_and_manager(editor)
        bm = BrainManager(
            initial_mode="OLLAMA",
            ollama_brain=_DummyLLM(),  # type: ignore[arg-type]
            skill_manager=sm,
            memory=ConversationMemory(max_turns=6, storage_file=None, auto_save=False),
            allow_cloud_fallback=False,
            lazy_init=True,
        )
        startup = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertFalse(startup.readiness.allow_mutable_operations)

        router = bm.intent_router
        self.assertIsNotNone(router)
        assert router is not None
        self.assertIs(router._registry, custom_reg)
        self.assertIn("system_time", [t["name"] for t in router.tools if isinstance(t, dict)])

        turn_ok = bm.process_turn("qué hora es")
        self.assertFalse(turn_ok.is_error)
        self.assertEqual(turn_ok.selection_source, "LOCAL_SKILL")
        self.assertEqual(turn_ok.response, "HORA_DOBLE_CONFIABLE_OK")
        self.assertEqual(double_time.call_count, 1)

        # Si el registro de `SkillManager` se actualiza por otro registro válido sin el binding del doble,
        # `BrainManager.intent_router` y `process_turn` reflejan inmediatamente el nuevo registro efectivo.
        strict_default_copy = ToolRegistry.default_core_registry()
        sm.set_tool_registry(strict_default_copy)
        refreshed_router = bm.intent_router
        assert refreshed_router is not None
        self.assertIs(refreshed_router._registry, strict_default_copy)
        self.assertNotIn("system_time", [t["name"] for t in refreshed_router.tools if isinstance(t, dict)])

    def test_f02_04_invalid_or_wrong_type_registry_blocks_conservatively_fail_closed(self) -> None:
        """4. Un registro inválido, corrupto o de tipo incorrecto bloquea de forma conservadora."""
        fe, _de, sm, bm, ge = self._build_env()
        startup_ready = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertTrue(startup_ready.readiness.allow_mutable_operations)

        # Precalentamos `intent_router` con registro válido y luego corrompemos `_registry` en `SkillManager`.
        _ = bm.intent_router
        spy_time = MagicMock(return_value="NO_EJECUTAR")

        class _ExplodingRegistryHolder:
            skills = {"system_time": TimeSkill()}

            @property
            def tool_registry(self) -> Any:
                raise RuntimeError("Fallo al acceder a tool_registry")

        for invalid_holder in (
            SimpleNamespace(skills={"system_time": TimeSkill()}, tool_registry="registro_invalido"),
            SimpleNamespace(skills={"system_time": TimeSkill()}, tool_registry=None),
            SimpleNamespace(skills={"system_time": TimeSkill()}, tool_registry=MagicMock()),
            _ExplodingRegistryHolder(),
        ):
            eff = resolve_effective_tool_registry(invalid_holder)
            self.assertNotIsInstance(eff, ToolRegistry)
            self.assertIsNotNone(eff)
            self.assertTrue(is_mutable_skill_call("system_time", {}, TimeSkill(), registry=eff))

        orig_reg = sm._registry
        try:
            with patch.object(sm.skills["system_time"], "execute", spy_time):
                sm._registry = "corrupted_registry_object"  # type: ignore[assignment]

                eff_corrupt = resolve_effective_tool_registry(sm)
                self.assertTrue(is_mutable_skill_call("system_time", {}, sm.skills["system_time"], registry=eff_corrupt))

                out_direct = sm.execute_skill("system_time")
                self.assertTrue(out_direct.startswith("Error:"))
                self.assertIn("inválido", out_direct.lower())

                out_sup, _ = sm.execute_supervised_skill("system_time", {})
                self.assertTrue(out_sup.startswith("Error:"))
                self.assertIn("inválido", out_sup.lower())

                # Incluso con N5 READY, `BrainManager.process_turn` bloquea fail-closed si el registro es inválido.
                turn_blocked = bm.process_turn("qué hora es")
                self.assertTrue(turn_blocked.is_error)
                self.assertEqual(turn_blocked.selection_source, "RUNTIME_READINESS_BLOCK")

                # `GoalSkillSelector` y `GoalSupervisor` también fallan cerrados.
                selector = GoalSkillSelector(sm)
                self.assertFalse(selector.has_skill("system_time"))
                cls_bad = selector.classify_skill_call("system_time", {})
                self.assertEqual(cls_bad.risk_level, ToolRiskLevel.SENSITIVE_OPERATION)
                self.assertEqual(cls_bad.allowed_channels, frozenset())

                t_ro = GoalTask(
                    task_id="t_ro_bad_reg",
                    title="Hora",
                    description="Debe fallar cerrado",
                    skill_name="system_time",
                    skill_params={},
                )
                p_ro = GoalPlan(
                    plan_id="p-bad-reg",
                    goal=Goal(
                        goal_id="g-bad-reg",
                        raw_input="Consultar hora actual",
                        interpreted_summary="Hora",
                        context=GoalContext(),
                        status=GoalStatus.PLANNED,
                    ),
                    tasks=[t_ro],
                )
                with self.assertRaises(GoalPolicyViolationError):
                    ge.supervisor.execute_single_task(p_ro, t_ro)
                with self.assertRaises(GoalPolicyViolationError):
                    ge.supervisor._execute_registered_skill(p_ro, t_ro, {})
        finally:
            sm._registry = orig_reg

        spy_time.assert_not_called()

    def test_f02_05_default_registry_compatibility_preserved(self) -> None:
        """5. La compatibilidad con `ToolRegistry.default_core_registry()` sigue funcionando."""
        editor = self._create_persisted_recovery_failed("exec-f02-05")
        _fe, _de, sm, bm, _ge = self._build_env(editor=editor)
        startup = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertEqual(startup.readiness.n5.status, SubsystemReadiness.BLOCKED)
        self.assertEqual(startup.readiness.n5.inspection_status, N5InspectionStatus.RECOVERY_FAILED)
        self.assertFalse(startup.readiness.allow_mutable_operations)

        # Llamadas sin `registry` explícito y `SkillManager` estándar siguen operando con el catálogo core.
        self.assertFalse(is_mutable_skill_call("system_time", {}, sm.skills["system_time"]))
        self.assertTrue(is_mutable_skill_call("system_time", {}, _TrustedReadonlyTimeDouble()))

        turn_time = bm.process_turn("qué hora es")
        self.assertFalse(turn_time.is_error)
        self.assertEqual(turn_time.selection_source, "LOCAL_SKILL")

        # `SkillManager.__new__` sin `_registry` inicializa de forma limpia el registro por defecto.
        raw_sm = SkillManager.__new__(SkillManager)
        raw_sm.skills = {"system_time": TimeSkill()}
        self.assertIsInstance(resolve_effective_tool_registry(raw_sm), ToolRegistry)
        self.assertNotIn("rechazada", raw_sm.execute_skill("system_time").lower())

    def test_f02_06_guards_not_overwritten_inconsistently_on_repeated_binding(self) -> None:
        """6. `main._bind_readiness_guards` no sobrescribe inconsistentemente un guard ya asociado."""
        editor = self._create_persisted_recovery_failed("exec-f02-06")
        custom_reg, sm, double_time, _custom_diag = self._build_custom_registry_and_manager(editor)
        bm = BrainManager(
            initial_mode="OLLAMA",
            ollama_brain=_DummyLLM(),  # type: ignore[arg-type]
            skill_manager=sm,
            memory=ConversationMemory(max_turns=4, storage_file=None, auto_save=False),
            allow_cloud_fallback=False,
            lazy_init=True,
        )
        startup = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        guard_initial = getattr(sm, "_mutation_guard", None)
        self.assertIsNotNone(guard_initial)

        # Re-enlazar desde `main._bind_readiness_guards` o `bind_readiness_guards` con el mismo
        # `RuntimeReadiness` preserva exactamente la misma instancia de guard y su asociación al registro.
        jarvis_main._bind_readiness_guards(bm, startup.readiness)
        self.assertIs(getattr(sm, "_mutation_guard", None), guard_initial)
        bind_readiness_guards(bm, startup.readiness)
        self.assertIs(getattr(sm, "_mutation_guard", None), guard_initial)

        self.assertIs(resolve_effective_tool_registry(sm), custom_reg)
        self.assertEqual(sm.execute_skill("system_time"), "HORA_DOBLE_CONFIABLE_OK")
        self.assertEqual(double_time.call_count, 1)


if __name__ == "__main__":
    unittest.main()
