"""
Suite aislada de pruebas para N9.1 / Tarea 1 — RuntimeReadiness y Startup Recovery N5 -> N8
(`tests/test_runtime_readiness_n9_1.py`).

Cubre los 25+ escenarios obligatorios:
- N5 (01–10): instalación limpia sin creación de directorios/locks, recuperación de
  transacción pendiente, `RECOVERY_FAILED` antes y después de reinicio en un runtime nuevo,
  journal corrupto, directorio inaccesible (`PermissionError`), error de E/S (`OSError`),
  estado ambiguo y estado limpio confirmado.
- N8 (11–18): DB ausente sin creación, DB válida detectada y adjunta, DB inaccesible no
  tratada como ausente, DB corrupta (cabecera y páginas) bloqueando N8 sin recrear archivo
  mientras N5 sigue limpio, reconciliación N5 -> N8 revocando recuerdos revertidos, fallo
  de reconciliación fail-closed, instancia única de `MemoryEngine` y aislamiento total de
  `data/memory_store.json` y `data/file_editor_audit.jsonl`.
- Runtime e integración (19–26): arranque TEXT en subproceso sin carga anticipada de voz/LLM,
  modo TTS sin micrófono/STT, modo VOICE con mocks evaluando readiness y bloqueando skills
  mutables si N5 está BLOCKED, diagnóstico `/contexto` y chat de solo lectura permitidos con
  N5 BLOCKED, bloqueo efectivo de `/optimizar`, `/rollback`, `/plan ejecutar` mutable,
  `SkillManager` mutable y `Codex` `workspace-write`, y modo privado con y sin DB previa.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from typing import Any, Optional
import unittest
from unittest.mock import MagicMock, patch
import uuid

os.environ["JARVIS_ENV"] = "test"

from config import settings
from config.settings import BASE_DIR
import main as jarvis_main
from skills.file_editor_skill import AuditLogger, FileEditorSkill, compute_sha256_file
from src.brain.brain_manager import BrainManager
from src.brain.chain_orchestrator import ChainOrchestrator, ChangeOperation, ChangePlan
from src.brain.goal_models import (
    Goal,
    GoalContext,
    GoalPlan,
    GoalTask,
    TaskRiskCategory,
)
from src.brain.memory import ConversationMemory
from src.brain.transaction_manager import (
    JournalReconciliationAssessment,
    SimulatedTransactionInterrupt,
    TransactionJournal,
    TransactionManager,
    TransactionState,
)
from src.memory.engine import MemoryEngine
from src.memory.models import (
    ExecutionVerificationEvidence,
    MemoryCategory,
    MemoryCreateInput,
    MemoryProvenance,
    MemoryScopeType,
    MemorySource,
    MemoryStatus,
    utc_now_iso,
)
from src.memory.store import ExperienceStore
from src.runtime.readiness import (
    N5InspectionStatus,
    N8InspectionStatus,
    SubsystemReadiness,
    evaluate_runtime_startup,
)
from src.tools.skill_manager import SkillManager


PROTECTED_MEMORY_STORE: Path = (BASE_DIR / "data" / "memory_store.json").resolve()
PROTECTED_AUDIT_LOG: Path = (BASE_DIR / "data" / "file_editor_audit.jsonl").resolve()
REAL_DATA_DIR: Path = (BASE_DIR / "data").resolve()
ISOLATED_SANDBOX_ROOT: Path = (BASE_DIR / "temp" / "jarvis_test_isolated").resolve()


def _file_fingerprint(path: Path) -> tuple[bool, Optional[int], Optional[str]]:
    """Calcula existencia, tamaño y SHA-256 sin exponer contenido."""
    if not path.exists():
        return False, None, None
    raw = path.read_bytes()
    return True, len(raw), hashlib.sha256(raw).hexdigest().lower()


def _real_data_snapshot() -> dict[str, Any]:
    """Registra huella íntegra de archivos reales en `data/` y ausencia de artefactos nuevos."""
    return {
        "memory_store": _file_fingerprint(PROTECTED_MEMORY_STORE),
        "audit_log": _file_fingerprint(PROTECTED_AUDIT_LOG),
        "has_experiences_db": (REAL_DATA_DIR / "experiences.db").exists(),
        "has_goals_dir": (REAL_DATA_DIR / "goals").exists(),
        "has_transactions_dir": (REAL_DATA_DIR / "transactions").exists(),
    }


def _force_remove_tree(root: Path) -> None:
    """Elimina de forma segura un directorio temporal bajo `temp/jarvis_test_isolated`."""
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
            time.sleep(0.03)


class _DummyLLM:
    """Doble liviano de cliente LLM para pruebas de conversación sin red ni modelos locales."""

    def __init__(self, reply: str = "Respuesta de solo lectura confirmada, señor.") -> None:
        self.model_name = "dummy-local-model"
        self.last_used_model = "dummy-local-model"
        self.last_fallback_note = None
        self.last_error = None
        self.reply = reply
        self.calls: list[str] = []

    def generate_response(self, prompt: str, **_kwargs: Any) -> str:
        self.calls.append(prompt)
        return self.reply


class _DummyCodexBrain:
    """Doble liviano de Codex CLI que contabiliza llamadas sin lanzar subprocesos."""

    def __init__(self, reply: str = "Revisión de solo lectura en Codex completada.") -> None:
        self.model_name = "codex-cli"
        self.last_used_model = "codex-cli"
        self.last_fallback_note = None
        self.last_git_summary = None
        self.last_error = None
        self.reply = reply
        self.calls: list[str] = []

    def is_ready_for_auto(self) -> bool:
        return True

    def generate_response(self, prompt: str, **_kwargs: Any) -> str:
        self.calls.append(prompt)
        return self.reply


class TestRuntimeReadinessN91(unittest.TestCase):
    """Pruebas exhaustivas de RuntimeReadiness y Startup Recovery N5 -> N8 (N9.1 / Tarea 1)."""

    _baseline_data: dict[str, Any] = {}

    @classmethod
    def setUpClass(cls) -> None:
        os.environ["JARVIS_ENV"] = "test"
        cls._baseline_data = _real_data_snapshot()

    @classmethod
    def tearDownClass(cls) -> None:
        after = _real_data_snapshot()
        if cls._baseline_data != after:
            raise AssertionError(
                f"Violación de aislamiento en data/ real: antes={cls._baseline_data}, después={after}"
            )

    def setUp(self) -> None:
        os.environ["JARVIS_ENV"] = "test"
        self._data_before = _real_data_snapshot()
        ISOLATED_SANDBOX_ROOT.mkdir(parents=True, exist_ok=True)
        self.run_root: Path = (ISOLATED_SANDBOX_ROOT / f"n9_1_readiness_{uuid.uuid4().hex}").resolve()
        self.run_root.mkdir(parents=True, exist_ok=True)
        self.workspace_dir: Path = self.run_root / "workspace"
        self.backup_dir: Path = self.run_root / "backups"
        self.journal_dir: Path = self.run_root / "transactions"
        self.audit_log_path: Path = self.run_root / "logs" / "file_ops.jsonl"
        self.db_path: Path = self.run_root / "experiences.db"

    def tearDown(self) -> None:
        _force_remove_tree(self.run_root)
        after = _real_data_snapshot()
        self.assertEqual(
            self._data_before,
            after,
            "Los archivos reales de `data/` no deben crearse ni modificarse durante las pruebas N9.1.",
        )

    # ------------------------------------------------------------------
    # Helpers sintéticos aislados
    # ------------------------------------------------------------------

    def _build_editor_and_orchestrator(self) -> tuple[FileEditorSkill, TransactionManager, ChainOrchestrator]:
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.journal_dir.mkdir(parents=True, exist_ok=True)
        editor = FileEditorSkill(
            authorized_roots=[self.workspace_dir, self.backup_dir],
            backup_dir=self.backup_dir,
            audit_logger=AuditLogger(self.audit_log_path),
            sleep_fn=lambda _s: None,
        )
        tx_mgr = TransactionManager(editor, journal_dir=self.journal_dir, lock_timeout_sec=1.0)
        orch = ChainOrchestrator(file_editor=editor, transaction_manager=tx_mgr)
        return editor, tx_mgr, orch

    def _make_ini_op(
        self,
        op_id: str,
        file_path: Path,
        key: str,
        expected_current_value: str,
        proposed_value: str,
        *,
        depends_on: Optional[list[str]] = None,
    ) -> ChangeOperation:
        return ChangeOperation(
            id=op_id,
            file_path=str(file_path.resolve()),
            format="ini",
            operation_type="update_key",
            section="ScalabilityGroups",
            key=key,
            expected_current_value=expected_current_value,
            proposed_value=proposed_value,
            justification="Prueba controlada N9.1",
            risk_level="LOW",
            evidence="VERIFIED",
            verification_method="read_back_and_verify_ini_key_and_sha256",
            reversible=True,
            requires_approval=True,
            expected_file_hash=compute_sha256_file(file_path),
            depends_on=list(depends_on or []),
        )

    def _prepare_and_authorize(
        self,
        orch: ChainOrchestrator,
        execution_id: str,
        ops: list[ChangeOperation],
    ) -> tuple[ChangePlan, str, str]:
        orch.create_execution(execution_id)
        plan = ChangePlan(
            plan_id=f"plan_{execution_id}",
            execution_id=execution_id,
            user_goal="Optimizar gráficos en prueba aislada N9.1",
            application_name="CyberGame",
            application_version="1.0",
            hardware_context={"gpu_model": "NVIDIA GeForce GTX 1660", "vram_gb": 6},
            operations=ops,
            provider="local_test",
        )
        sim = orch.simulate_plan(plan)
        app_hash = str(sim["approval_hash"])
        token = orch.authorize_plan_interactively(
            plan,
            approval_hash=app_hash,
            input_fn=lambda _p: "sí",
        )
        return plan, app_hash, token

    def _create_interrupted_executing_tx(self, execution_id: str = "exec-n91-pending") -> tuple[Path, str, FileEditorSkill, TransactionManager, ChainOrchestrator]:
        editor, tx_mgr, orch = self._build_editor_and_orchestrator()
        cfg = self.workspace_dir / f"{execution_id}.ini"
        original_text = "[ScalabilityGroups]\nsg.ShadowQuality=3\nsg.TextureQuality=3\n"
        cfg.write_text(original_text, encoding="utf-8")
        h0 = compute_sha256_file(cfg)

        op1 = self._make_ini_op("op-1", cfg, "sg.ShadowQuality", "3", "1")
        op2 = self._make_ini_op("op-2", cfg, "sg.TextureQuality", "3", "1", depends_on=["op-1"])
        plan, app_hash, token = self._prepare_and_authorize(orch, execution_id, [op1, op2])

        def _crash_after_op1(hook: str, _tx_id: str, op_id: Optional[str]) -> None:
            if hook == "after_os_replace_before_applied" and op_id == "op-1":
                raise SimulatedTransactionInterrupt("Caída simulada tras aplicar op-1")

        tx_mgr.journal.fault_injector = _crash_after_op1
        with self.assertRaises(SimulatedTransactionInterrupt):
            orch.execute_approved_plan(plan, approval_hash=app_hash, authorization_token=token)
        tx_mgr.journal.fault_injector = None

        # Comprobar que op-1 efectivamente mutó el archivo antes del corte.
        self.assertNotEqual(compute_sha256_file(cfg), h0)
        return cfg, h0, editor, tx_mgr, orch

    def _create_persisted_recovery_failed_tx(self, execution_id: str = "exec-n91-recfail") -> tuple[Path, str, FileEditorSkill]:
        cfg, _h0, editor, tx_mgr, orch = self._create_interrupted_executing_tx(execution_id=execution_id)
        # Alterar el archivo externamente tras el corte impide rollback seguro -> RECOVERY_FAILED persistido.
        cfg.write_text("[ScalabilityGroups]\nsg.ShadowQuality=99\nsg.TextureQuality=99\n", encoding="utf-8")
        reports = orch.recover_pending_transactions()
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0].final_state, TransactionState.RECOVERY_FAILED.value)
        tx_after = tx_mgr.get_latest_transaction_for_execution(execution_id)
        self.assertIsNotNone(tx_after)
        assert tx_after is not None
        self.assertEqual(tx_after.state, TransactionState.RECOVERY_FAILED.value)
        return cfg, tx_after.transaction_id, editor

    def _seed_valid_n8_db(
        self,
        *,
        execution_id: Optional[str] = None,
        register_journal: Optional[Path] = None,
    ) -> tuple[Path, Optional[str]]:
        store = ExperienceStore(db_path=self.db_path)
        eng = MemoryEngine(store=store, n5_journal_dir=register_journal)
        if register_journal is not None:
            eng.register_n5_journal_dir(register_journal, persist_metadata=True)
        if execution_id is not None:
            now_iso = utc_now_iso()
            ev = ExecutionVerificationEvidence(
                source_layer="N5_CHAIN_ORCHESTRATOR",
                source_execution_id=execution_id,
                source_plan_id=f"plan_{execution_id}",
                source_goal_id=f"goal_{execution_id}",
                source_task_id="op-1",
                approval_hash="a" * 64,
                executor_component="ChainOrchestrator",
                operation_type="update_key",
                execution_outcome="verified",
                expected_outcome="sg.ShadowQuality=1",
                verifier_component="TransactionManager",
                verified_at=now_iso,
                verified_artifacts=(f"{execution_id}.ini",),
                scope_type=MemoryScopeType.APP_OR_GAME,
                scope_key="cybergame",
            )
            write_res = eng.create_memory(
                MemoryCreateInput(
                    category=MemoryCategory.EXPERIENCE,
                    source=MemorySource.EXECUTION_VERIFIED,
                    scope_type=MemoryScopeType.APP_OR_GAME,
                    scope_key="cybergame",
                    title="Optimización CyberGame validada por N5",
                    content="Reducción de sombras a nivel 1 mejoró estabilidad de FPS.",
                    summary="Sombras nivel 1 en CyberGame verificadas por N5.",
                    provenance=MemoryProvenance(
                        source=MemorySource.EXECUTION_VERIFIED,
                        source_execution_id=execution_id,
                        approval_hash="a" * 64,
                        verifier_component="TransactionManager",
                        verified_at=now_iso,
                        evidence_hash=ev.evidence_sha256,
                    ),
                    verification_evidence=ev,
                )
            )
            return self.db_path, write_res.record.memory_id
        write_res = eng.create_memory(
            MemoryCreateInput(
                category=MemoryCategory.PREFERENCE,
                source=MemorySource.USER_EXPLICIT,
                scope_type=MemoryScopeType.GLOBAL,
                scope_key="global",
                title="Preferencia técnica de respuesta",
                content="El usuario prefiere respuestas directas en español.",
                summary="Respuestas directas en español.",
            )
        )
        return self.db_path, write_res.record.memory_id

    def _make_brain_manager(
        self,
        *,
        ollama_reply: str = "Respuesta de solo lectura confirmada, señor.",
        codex_brain: Optional[Any] = None,
    ) -> BrainManager:
        conv_mem = ConversationMemory(max_turns=6, storage_file=None, auto_save=False)
        sm = SkillManager()
        bm = BrainManager(
            initial_mode="OLLAMA",
            ollama_brain=_DummyLLM(ollama_reply),  # type: ignore[arg-type]
            codex_brain=codex_brain or _DummyCodexBrain(),  # type: ignore[arg-type]
            skill_manager=sm,
            memory=conv_mem,
            allow_cloud_fallback=False,
            lazy_init=True,
        )
        return bm

    # ==================================================================
    # ESCENARIOS N5 (01–10)
    # ==================================================================

    def test_01_n5_clean_install_without_transactions_dir(self) -> None:
        """01: Instalación limpia sin `transactions/` -> N5 READY_CLEAN, mutables permitidas."""
        self.assertFalse(self.journal_dir.exists())
        self.assertFalse(self.db_path.exists())

        bm = self._make_brain_manager()
        res = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertEqual(res.readiness.n5.status, SubsystemReadiness.READY_CLEAN)
        self.assertEqual(res.readiness.n5.inspection_status, N5InspectionStatus.ABSENT_CLEAN)
        self.assertTrue(res.readiness.allow_mutable_operations)
        self.assertTrue(res.readiness.allow_readonly_conversation)
        self.assertIsNone(res.readiness.mutation_block_reason())

    def test_02_n5_clean_install_creates_no_dirs_locks_or_journals(self) -> None:
        """02: Instalación limpia no crea `transactions/`, `locks/`, ni `experiences.db`."""
        bm = self._make_brain_manager()
        res = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertEqual(res.readiness.n5.status, SubsystemReadiness.READY_CLEAN)
        self.assertFalse(self.journal_dir.exists())
        self.assertFalse((self.journal_dir / "locks").exists())
        self.assertFalse(self.db_path.exists())
        self.assertEqual(list(self.run_root.iterdir()), [])

        # Directorio vacío preexistente tampoco debe crear `locks/` ni archivos de journal.
        self.journal_dir.mkdir(parents=True, exist_ok=True)
        res_empty = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertEqual(res_empty.readiness.n5.status, SubsystemReadiness.READY_CLEAN)
        self.assertEqual(res_empty.readiness.n5.inspection_status, N5InspectionStatus.EMPTY_CLEAN)
        self.assertFalse((self.journal_dir / "locks").exists())
        self.assertEqual(list(self.journal_dir.iterdir()), [])

    def test_03_n5_pending_recoverable_transaction_recovers_and_restores_file(self) -> None:
        """03: Transacción pendiente recuperable (`EXECUTING`) se recupera en startup y restaura archivo."""
        cfg, h0, _editor, _tx_mgr, orch = self._create_interrupted_executing_tx("exec-n91-t03")
        bm = self._make_brain_manager()
        res = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            orchestrator=orch,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertEqual(res.readiness.n5.status, SubsystemReadiness.READY)
        self.assertEqual(res.readiness.n5.inspection_status, N5InspectionStatus.RECOVERED)
        self.assertEqual(res.readiness.n5.recovered_count, 1)
        self.assertTrue(res.readiness.allow_mutable_operations)
        self.assertIn("exec-n91-t03", res.readiness.n5.confirmed_rollback_execution_ids)
        self.assertEqual(compute_sha256_file(cfg), h0)

    def test_04_n5_persisted_recovery_failed_blocks_in_same_session(self) -> None:
        """04: Transacción que falla recovery y persiste `RECOVERY_FAILED` deja N5 BLOCKED."""
        cfg, _h0, _editor, _tx_mgr, orch = self._create_interrupted_executing_tx("exec-n91-t04")
        # Corromper archivo externamente para forzar RECOVERY_FAILED durante startup recovery.
        cfg.write_text("[ScalabilityGroups]\nsg.ShadowQuality=77\n", encoding="utf-8")

        bm = self._make_brain_manager()
        res = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            orchestrator=orch,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertEqual(res.readiness.n5.status, SubsystemReadiness.BLOCKED)
        self.assertEqual(res.readiness.n5.inspection_status, N5InspectionStatus.RECOVERY_FAILED)
        self.assertFalse(res.readiness.allow_mutable_operations)
        self.assertTrue(res.readiness.allow_readonly_conversation)
        self.assertTrue(res.readiness.n5.blocking_reasons)

    def test_05_n5_persisted_recovery_failed_detected_after_restart_new_runtime(self) -> None:
        """05: `RECOVERY_FAILED` ya persistido en disco es detectado tras reinicio en una instancia limpia."""
        _cfg, tx_id, _editor = self._create_persisted_recovery_failed_tx("exec-n91-t05")

        # Nuevo arranque sin compartir TransactionManager, ChainOrchestrator ni estado RAM.
        fresh_bm = self._make_brain_manager()
        res = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=fresh_bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertEqual(res.readiness.n5.status, SubsystemReadiness.BLOCKED)
        self.assertEqual(res.readiness.n5.inspection_status, N5InspectionStatus.RECOVERY_FAILED)
        self.assertFalse(res.readiness.allow_mutable_operations)
        self.assertIn(tx_id, res.readiness.n5.ambiguous_transaction_ids)
        self.assertIn("RECOVERY_FAILED", res.readiness.mutation_block_reason() or "")

    def test_06_n5_corrupt_journal_blocks_fail_closed(self) -> None:
        """06: Journal corrupto (JSON/WAL inválido) bloquea N5 en modo fail-closed."""
        self.journal_dir.mkdir(parents=True, exist_ok=True)
        (self.journal_dir / "tx-corrupt-001.tx.json").write_text("{corrupto-sin-cierre", encoding="utf-8")
        (self.journal_dir / "tx-corrupt-001.wal.jsonl").write_text("not-json\n", encoding="utf-8")

        bm = self._make_brain_manager()
        res = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertEqual(res.readiness.n5.status, SubsystemReadiness.BLOCKED)
        self.assertEqual(res.readiness.n5.inspection_status, N5InspectionStatus.CORRUPT_JOURNAL)
        self.assertFalse(res.readiness.allow_mutable_operations)
        self.assertTrue(res.readiness.allow_readonly_conversation)

    def test_07_n5_inaccessible_directory_permission_error_blocks_fail_closed(self) -> None:
        """07: Directorio N5 inaccesible (`PermissionError`) NO se trata como ausente -> BLOCKED."""
        self.journal_dir.mkdir(parents=True, exist_ok=True)
        bm = self._make_brain_manager()
        with patch(
            "src.brain.transaction_manager.inspect_journal_directory_status",
            side_effect=PermissionError("Acceso denegado a transactions/"),
        ):
            res = evaluate_runtime_startup(
                input_mode="TEXT",
                brain_manager=bm,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
        self.assertEqual(res.readiness.n5.status, SubsystemReadiness.BLOCKED)
        self.assertEqual(res.readiness.n5.inspection_status, N5InspectionStatus.INACCESSIBLE)
        self.assertFalse(res.readiness.allow_mutable_operations)

    def test_08_n5_io_error_inspecting_directory_blocks_fail_closed(self) -> None:
        """08: Error de E/S (`OSError`) inspeccionando directorio N5 -> BLOCKED (IO_ERROR)."""
        self.journal_dir.mkdir(parents=True, exist_ok=True)
        bm = self._make_brain_manager()
        with patch(
            "src.brain.transaction_manager.inspect_journal_directory_status",
            side_effect=OSError("Error de dispositivo de E/S"),
        ):
            res = evaluate_runtime_startup(
                input_mode="TEXT",
                brain_manager=bm,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
        self.assertEqual(res.readiness.n5.status, SubsystemReadiness.BLOCKED)
        self.assertEqual(res.readiness.n5.inspection_status, N5InspectionStatus.IO_ERROR)
        self.assertFalse(res.readiness.allow_mutable_operations)

    def test_09_n5_ambiguous_state_blocks_mutables(self) -> None:
        """09: Estado ambiguo persistido (ej. `ROLLING_BACK` sin recovery exitoso) bloquea mutables."""
        # Construimos una transacción cuyo snapshot indica estado ambiguo no recuperable (ROLLBACK_PARTIAL).
        self.journal_dir.mkdir(parents=True, exist_ok=True)
        tx_id = "tx-ambiguous-009"
        snap_payload = {
            "transaction_id": tx_id,
            "execution_id": "exec-n91-t09",
            "state": "COMMITTED",
            "approval_hash": "a" * 64,
            "created_at": "2026-11-30T00:00:00+00:00",
            "updated_at": "2026-11-30T00:00:01+00:00",
            "last_seq": 1,
            "last_event_sha256": "0" * 64,
            "operations": [
                {
                    "operation_id": "op-1",
                    "action": "set_ini_key",
                    "file_path": str((self.workspace_dir / "a.ini").resolve()),
                    "stage": "ROLLED_BACK",
                    "backup_path": None,
                    "before_sha256": None,
                    "after_sha256": None,
                },
                {
                    "operation_id": "op-2",
                    "action": "set_ini_key",
                    "file_path": str((self.workspace_dir / "b.ini").resolve()),
                    "stage": "APPLIED",
                    "backup_path": None,
                    "before_sha256": None,
                    "after_sha256": None,
                },
            ],
        }
        # El WAL tiene firma de evento inconsistente o faltante / estado mixto -> bloqueo seguro.
        (self.journal_dir / f"{tx_id}.tx.json").write_text(json.dumps(snap_payload), encoding="utf-8")

        bm = self._make_brain_manager()
        res = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertEqual(res.readiness.n5.status, SubsystemReadiness.BLOCKED)
        self.assertFalse(res.readiness.allow_mutable_operations)
        self.assertIn(
            res.readiness.n5.inspection_status,
            {N5InspectionStatus.AMBIGUOUS_STATE, N5InspectionStatus.CORRUPT_JOURNAL},
        )

    def test_10_n5_clean_confirmed_state_enables_mutables(self) -> None:
        """10: Estado limpio confirmado (`COMMITTED` íntegro en disco) -> N5 READY y mutables habilitadas."""
        _editor, _tx_mgr, orch = self._build_editor_and_orchestrator()
        cfg = self.workspace_dir / "t10.ini"
        cfg.write_text("[ScalabilityGroups]\nsg.ShadowQuality=3\n", encoding="utf-8")
        op1 = self._make_ini_op("op-1", cfg, "sg.ShadowQuality", "3", "1")
        plan, app_hash, token = self._prepare_and_authorize(orch, "exec-n91-t10", [op1])
        orch.execute_approved_plan(plan, approval_hash=app_hash, authorization_token=token)

        bm = self._make_brain_manager()
        res = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertEqual(res.readiness.n5.status, SubsystemReadiness.READY)
        self.assertEqual(res.readiness.n5.inspection_status, N5InspectionStatus.CLEAN_VERIFIED)
        self.assertTrue(res.readiness.allow_mutable_operations)
        self.assertEqual(res.readiness.n5.transaction_count, 1)

    # ==================================================================
    # ESCENARIOS N8 (11–18)
    # ==================================================================

    def test_11_n8_absent_db_not_created_at_startup(self) -> None:
        """11: DB N8 ausente no se crea durante el arranque; `bm.memory_engine` sigue en `None`."""
        bm = self._make_brain_manager()
        res = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertEqual(res.readiness.n8.status, SubsystemReadiness.READY_CLEAN)
        self.assertEqual(res.readiness.n8.inspection_status, N8InspectionStatus.ABSENT_CLEAN)
        self.assertFalse(res.readiness.n8.db_present)
        self.assertFalse(res.readiness.n8.engine_attached)
        self.assertFalse(self.db_path.exists())
        self.assertIsNone(res.memory_engine)
        self.assertIsNone(bm.memory_engine)

    def test_12_n8_existing_valid_db_detected_and_attached(self) -> None:
        """12: DB N8 existente y válida se detecta, valida en solo lectura y se adjunta."""
        self._seed_valid_n8_db()
        bm = self._make_brain_manager()
        res = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertEqual(res.readiness.n8.status, SubsystemReadiness.READY)
        self.assertEqual(res.readiness.n8.inspection_status, N8InspectionStatus.READY_RECONCILED)
        self.assertTrue(res.readiness.n8.db_present)
        self.assertTrue(res.readiness.n8.engine_attached)
        self.assertTrue(res.readiness.allow_n8_reads)
        self.assertTrue(res.readiness.allow_n8_writes)
        self.assertIsNotNone(res.memory_engine)
        self.assertIs(bm.memory_engine, res.memory_engine)

    def test_13_n8_inaccessible_db_permission_error_not_treated_as_absent(self) -> None:
        """13: DB N8 inaccesible (`PermissionError` en `os.stat`) -> N8 BLOCKED (nunca ausente)."""
        self._seed_valid_n8_db()
        bm = self._make_brain_manager()
        real_stat = os.stat
        target_str = os.path.normcase(os.path.abspath(str(self.db_path)))

        def _deny_db_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
            if os.path.normcase(os.path.abspath(os.fspath(path))) == target_str:
                raise PermissionError("Permiso denegado sobre experiences.db")
            return real_stat(path, *args, **kwargs)

        with patch("src.runtime.readiness.os.stat", side_effect=_deny_db_stat):
            res = evaluate_runtime_startup(
                input_mode="TEXT",
                brain_manager=bm,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
        self.assertEqual(res.readiness.n8.status, SubsystemReadiness.BLOCKED)
        self.assertEqual(res.readiness.n8.inspection_status, N8InspectionStatus.INACCESSIBLE)
        self.assertFalse(res.readiness.allow_n8_reads)
        self.assertFalse(res.readiness.allow_n8_writes)
        # N5 sano permanece utilizable.
        self.assertEqual(res.readiness.n5.status, SubsystemReadiness.READY_CLEAN)
        self.assertTrue(res.readiness.allow_mutable_operations)

    def test_14_n8_corrupt_db_blocks_n8_without_recreating_db_and_preserves_n5_ready(self) -> None:
        """14: DB N8 corrupta (cabecera inválida o páginas dañadas) bloquea N8 sin borrar ni recrear archivo."""
        # Caso A: cabecera corrupta
        corrupt_bytes = b"NOT_A_SQLITE_DB_CORRUPTED_HEADER_1234567890"
        self.db_path.write_bytes(corrupt_bytes)
        bm = self._make_brain_manager()
        res_hdr = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertEqual(res_hdr.readiness.n8.status, SubsystemReadiness.BLOCKED)
        self.assertEqual(res_hdr.readiness.n8.inspection_status, N8InspectionStatus.CORRUPT_DB)
        self.assertFalse(res_hdr.readiness.allow_n8_reads)
        self.assertFalse(res_hdr.readiness.allow_n8_writes)
        self.assertEqual(self.db_path.read_bytes(), corrupt_bytes)
        # N5 sigue intacto y disponible.
        self.assertEqual(res_hdr.readiness.n5.status, SubsystemReadiness.READY_CLEAN)
        self.assertTrue(res_hdr.readiness.allow_mutable_operations)

        # Caso B: cabecera SQLite válida pero esquema faltante / tabla corrupta
        bad_schema_db = self.run_root / "bad_schema.db"
        conn = sqlite3.connect(str(bad_schema_db))
        conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
        conn.close()
        before_bad = bad_schema_db.read_bytes()

        res_schema = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=self._make_brain_manager(),
            journal_dir=self.journal_dir,
            db_path=bad_schema_db,
        )
        self.assertEqual(res_schema.readiness.n8.status, SubsystemReadiness.BLOCKED)
        self.assertEqual(res_schema.readiness.n8.inspection_status, N8InspectionStatus.CORRUPT_DB)
        self.assertEqual(bad_schema_db.read_bytes(), before_bad)
        self.assertTrue(res_schema.readiness.allow_mutable_operations)

    def test_15_n8_successful_n5_to_n8_reconciliation_revokes_rolled_back_memory(self) -> None:
        """15: Reconciliación N5 -> N8 al arranque revoca recuerdos `EXECUTION_VERIFIED` de un rollback N5."""
        _editor, _tx_mgr, orch = self._build_editor_and_orchestrator()
        cfg = self.workspace_dir / "t15.ini"
        cfg.write_text("[ScalabilityGroups]\nsg.ShadowQuality=3\n", encoding="utf-8")
        op1 = self._make_ini_op("op-1", cfg, "sg.ShadowQuality", "3", "1")
        plan, app_hash, token = self._prepare_and_authorize(orch, "exec-n91-t15", [op1])
        orch.execute_approved_plan(plan, approval_hash=app_hash, authorization_token=token)

        # Sembrar experiencia EXECUTION_VERIFIED vinculada a `exec-n91-t15`, luego revertir N5.
        _, mem_id = self._seed_valid_n8_db(execution_id="exec-n91-t15", register_journal=self.journal_dir)
        assert mem_id is not None
        orch.rollback_execution("exec-n91-t15")

        # Nuevo arranque: startup recovery detecta ROLLED_BACK y reconcilia N8 antes del primer turno.
        bm = self._make_brain_manager()
        res = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertEqual(res.readiness.n5.status, SubsystemReadiness.READY)
        self.assertEqual(res.readiness.n8.status, SubsystemReadiness.READY)
        self.assertIn("exec-n91-t15", res.readiness.n8.reconciled_execution_ids)
        assert res.memory_engine is not None
        rec_after = res.memory_engine.store.get_memory(mem_id)
        assert rec_after is not None
        self.assertEqual(rec_after.status, MemoryStatus.REVOKED)

    def test_16_n8_failed_reconciliation_blocks_n8_fail_closed(self) -> None:
        """16: Fallo en reconciliación N5 -> N8 bloquea N8 (`RECONCILIATION_FAILED`) sin romper N5."""
        _editor, _tx_mgr, orch = self._build_editor_and_orchestrator()
        cfg = self.workspace_dir / "t16.ini"
        cfg.write_text("[ScalabilityGroups]\nsg.ShadowQuality=3\n", encoding="utf-8")
        op1 = self._make_ini_op("op-1", cfg, "sg.ShadowQuality", "3", "1")
        plan, app_hash, token = self._prepare_and_authorize(orch, "exec-n91-t16", [op1])
        orch.execute_approved_plan(plan, approval_hash=app_hash, authorization_token=token)
        self._seed_valid_n8_db(execution_id="exec-n91-t16", register_journal=self.journal_dir)
        orch.rollback_execution("exec-n91-t16")

        bm = self._make_brain_manager()
        with patch.object(
            MemoryEngine,
            "reconcile_n5_journal_assessment",
            return_value={"exec-n91-t16": "pending:MemoryLockTimeoutError:simulated_lock_failure"},
        ):
            res = evaluate_runtime_startup(
                input_mode="TEXT",
                brain_manager=bm,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
        self.assertEqual(res.readiness.n5.status, SubsystemReadiness.READY)
        self.assertTrue(res.readiness.allow_mutable_operations)
        self.assertEqual(res.readiness.n8.status, SubsystemReadiness.BLOCKED)
        self.assertEqual(res.readiness.n8.inspection_status, N8InspectionStatus.RECONCILIATION_FAILED)
        self.assertFalse(res.readiness.allow_n8_reads)
        self.assertFalse(res.readiness.allow_n8_writes)
        self.assertIsNone(res.memory_engine)

    def test_17_n8_no_duplicate_memory_engine_instances(self) -> None:
        """17: No se duplican instancias de `MemoryEngine` entre startup, consola y `attach_existing_memory_engine`."""
        self._seed_valid_n8_db()
        bm = self._make_brain_manager()
        with patch.dict(os.environ, {"JARVIS_ENV": "test", "JARVIS_TEST_TEMP_ROOT": str(self.run_root)}):
            with patch.object(settings, "EXPERIENCES_DB_PATH", self.db_path):
                first = jarvis_main.prepare_runtime_startup(
                    bm,
                    input_mode="TEXT",
                    journal_dir=self.journal_dir,
                    db_path=self.db_path,
                )
                self.assertIsNotNone(first.memory_engine)
                self.assertIs(bm.memory_engine, first.memory_engine)

                second = jarvis_main.prepare_runtime_startup(
                    bm,
                    input_mode="TEXT",
                    journal_dir=self.journal_dir,
                    db_path=self.db_path,
                )
                self.assertIs(second.memory_engine, first.memory_engine)

                attached = jarvis_main.attach_existing_memory_engine(bm)
                self.assertIs(attached, first.memory_engine)

    def test_18_n8_and_n5_leave_real_memory_store_and_audit_untouched(self) -> None:
        """18: Todo el ciclo de arranque N5 -> N8 con DB real de sandbox deja `data/memory_store.json` intacto."""
        before = _real_data_snapshot()
        self._seed_valid_n8_db()
        bm = self._make_brain_manager()
        evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        after = _real_data_snapshot()
        self.assertEqual(before, after)

    # ==================================================================
    # ESCENARIOS RUNTIME E INTEGRACIÓN (19–26)
    # ==================================================================

    def test_19_text_startup_subprocess_preserves_lazy_loading_no_voice_or_llm_imports(self) -> None:
        """19: Arranque real de consola TEXT en subproceso limpio NO carga voz, Whisper, CUDA, N6, N7 ni LLM."""
        probe_code = (
            "import os, sys, json; "
            "from unittest.mock import patch; "
            "import main; "
            "from src.brain.brain_manager import BrainManager; "
            "from src.brain.memory import ConversationMemory; "
            "from src.tools.skill_manager import SkillManager; "
            "bm = BrainManager(initial_mode='OLLAMA', skill_manager=SkillManager(), "
            "memory=ConversationMemory(max_turns=4, storage_file=None, auto_save=False), lazy_init=True); "
            "cmds = iter(['salir']); "
            "main.run_console_session(bm, enable_tts=False, input_fn=lambda _: next(cmds), output_fn=lambda _: None); "
            "heavy = ['faster_whisper', 'openwakeword', 'sounddevice', 'src.audio.stt', 'src.audio.recorder', "
            "'src.audio.wake_word', 'src.audio.tts', 'src.brain.goal_engine', 'src.brain.goal_persistence', "
            "'src.context.engine', 'src.brain.ollama_client', 'src.brain.gemini_client', 'src.brain.claude_client', "
            "'src.brain.openai_client', 'src.brain.codex_client']; "
            "loaded = [m for m in heavy if m in sys.modules]; "
            "print(json.dumps({'loaded': loaded, 'n5': bm.runtime_readiness.n5.status.value, "
            "'n8': bm.runtime_readiness.n8.status.value}))"
        )
        env = dict(os.environ)
        env["JARVIS_ENV"] = "test"
        env["JARVIS_TEST_TEMP_ROOT"] = str(self.run_root)
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe_code],
            cwd=str(BASE_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Subproceso falló: stderr={proc.stderr}")
        last_line = proc.stdout.strip().splitlines()[-1]
        payload = json.loads(last_line)
        self.assertEqual(payload["loaded"], [], f"Se cargaron módulos pesados indebidamente: {payload['loaded']}")
        self.assertEqual(payload["n5"], SubsystemReadiness.READY_CLEAN.value)
        self.assertEqual(payload["n8"], SubsystemReadiness.READY_CLEAN.value)
        self.assertFalse((self.run_root / "transactions").exists())
        self.assertFalse((self.run_root / "experiences.db").exists())

    def test_20_tts_mode_startup_preserves_behavior_without_stt_or_mic(self) -> None:
        """20: Modo TTS evalúa readiness común (`input_mode='TTS'`) y preserva salida hablada sin STT/mic."""
        fake_tts = MagicMock()
        fake_tts.is_speaking = False
        fake_tts.speak.return_value = None

        bm = self._make_brain_manager(ollama_reply="Hola señor, modo TTS operativo.")
        outputs: list[str] = []
        cmds = iter(["hola jarvis", "salir"])
        with patch.dict(os.environ, {"JARVIS_ENV": "test", "JARVIS_TEST_TEMP_ROOT": str(self.run_root)}):
            jarvis_main.run_console_session(
                bm,
                enable_tts=True,
                input_fn=lambda _: next(cmds),
                output_fn=outputs.append,
                tts_factory=lambda: fake_tts,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
        self.assertIsNotNone(bm.runtime_readiness)
        assert bm.runtime_readiness is not None
        self.assertEqual(bm.runtime_readiness.input_mode, "TTS")
        self.assertTrue(bm.runtime_readiness.allow_mutable_operations)
        self.assertGreaterEqual(fake_tts.speak.call_count, 1)
        self.assertTrue(any("Hola señor, modo TTS operativo." in line for line in outputs))

    def test_21_voice_mode_evaluates_readiness_and_blocks_mutable_skills_when_n5_blocked(self) -> None:
        """21: Modo VOICE (con mocks) evalúa readiness común, bloquea skills mutables con N5 BLOCKED y permite solo lectura."""
        self._create_persisted_recovery_failed_tx("exec-n91-t21")
        bm = self._make_brain_manager(ollama_reply="Conversación hablada de solo lectura operativa.")

        # Espiar skill mutable (`volume_control`) para garantizar que NUNCA se ejecuta.
        vol_skill = bm.skill_manager.skills["volume_control"]  # type: ignore[union-attr]
        vol_spy = MagicMock(return_value="NO DEBE EJECUTARSE")

        fake_wake = MagicMock()
        fake_wake.listen_for_wake_word.side_effect = [True]
        fake_rec = MagicMock()
        fake_rec.record_command.return_value = None
        fake_stt = MagicMock()
        fake_tts = MagicMock()
        fake_tts.is_speaking = False
        fake_tray = MagicMock()
        fake_tray.is_exit_requested = False

        voice_replies: list[str] = []

        def _fake_active_session_init(self_sess: Any, **kwargs: Any) -> None:
            self_sess._respond = kwargs["respond"]

        def _fake_active_session_run(self_sess: Any) -> Any:
            from src.session import SessionEnd

            # Turno 1: skill mutable por voz ("sube el volumen") -> debe bloquearse fail-closed.
            voice_replies.append(self_sess._respond("sube el volumen"))
            # Turno 2: skill estrictamente de solo lectura ("qué hora es") -> debe permitirse.
            voice_replies.append(self_sess._respond("que hora es"))
            # Turno 3: conversación de solo lectura -> debe permitirse.
            voice_replies.append(self_sess._respond("cuentame sobre python"))
            fake_tray.is_exit_requested = True
            return SessionEnd.EXIT

        with patch.object(vol_skill, "execute", vol_spy), patch(
            "src.audio.wake_word.WakeWordDetector", return_value=fake_wake
        ), patch("src.audio.recorder.AudioRecorder", return_value=fake_rec), patch(
            "src.audio.stt.SpeechToText", return_value=fake_stt
        ), patch("src.audio.tts.TextToSpeech", return_value=fake_tts), patch(
            "src.ui.tray.JarvisTray", return_value=fake_tray
        ), patch("main.ActiveSession.__init__", _fake_active_session_init), patch(
            "main.ActiveSession.run", _fake_active_session_run
        ):
            jarvis_main.run_voice_session(
                bm,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )

        self.assertIsNotNone(bm.runtime_readiness)
        assert bm.runtime_readiness is not None
        self.assertEqual(bm.runtime_readiness.input_mode, "VOICE")
        self.assertEqual(bm.runtime_readiness.n5.status, SubsystemReadiness.BLOCKED)
        self.assertFalse(bm.runtime_readiness.allow_mutable_operations)
        vol_spy.assert_not_called()
        self.assertEqual(len(voice_replies), 3)
        self.assertIn("bloqueadas", voice_replies[0].lower())
        self.assertNotIn("bloqueadas", voice_replies[1].lower())
        self.assertIn("Conversación hablada de solo lectura operativa.", voice_replies[2])

    def test_22_n5_blocked_allows_readonly_conversation_and_contexto_diagnosis(self) -> None:
        """22: Con N5 BLOCKED, conversación de solo lectura y `/contexto` siguen funcionando normalmente."""
        self._create_persisted_recovery_failed_tx("exec-n91-t22")
        bm = self._make_brain_manager(ollama_reply="Diagnóstico en modo solo lectura disponible.")
        outputs: list[str] = []
        cmds = iter(["/contexto", "explica que es python", "salir"])

        with patch.dict(os.environ, {"JARVIS_ENV": "test", "JARVIS_TEST_TEMP_ROOT": str(self.run_root)}):
            jarvis_main.run_console_session(
                bm,
                enable_tts=False,
                input_fn=lambda _: next(cmds),
                output_fn=outputs.append,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )

        joined = "\n".join(outputs)
        self.assertIn("[Readiness: N5 BLOCKED]", joined)
        self.assertIn("Diagnóstico en modo solo lectura disponible.", joined)
        # `/contexto` produjo reporte contextual sin error ni bloqueo.
        self.assertIn("Contexto", joined)

    def test_23_n5_blocked_effectively_blocks_optimizar_rollback_n6_mutable_skills_and_codex_write(self) -> None:
        """23: Con N5 BLOCKED, se bloquean efectivamente `/optimizar`, `/rollback`, N6 mutable, `SkillManager` mutable y Codex write."""
        self._create_persisted_recovery_failed_tx("exec-n91-t23")
        codex_double = _DummyCodexBrain(reply="Revisión read-only en Codex exitosa.")
        bm = self._make_brain_manager(codex_brain=codex_double)

        fake_orch = MagicMock()
        outputs: list[str] = []
        cmds = iter(
            [
                "/optimizar CyberGame",
                "/rollback exec-n91-t23",
                "salir",
            ]
        )
        with patch.dict(os.environ, {"JARVIS_ENV": "test", "JARVIS_TEST_TEMP_ROOT": str(self.run_root)}):
            jarvis_main.run_console_session(
                bm,
                enable_tts=False,
                input_fn=lambda _: next(cmds),
                output_fn=outputs.append,
                orchestrator=fake_orch,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )

        joined = "\n".join(outputs)
        self.assertIn("Operaciones mutables bloqueadas", joined)
        fake_orch.prepare_interactive_optimization.assert_not_called()
        fake_orch.rollback_execution.assert_not_called()

        # SkillManager directo: skill mutable bloqueada, skill solo lectura permitida.
        assert bm.skill_manager is not None
        vol_exec_spy = MagicMock(return_value="NO DEBE CORRER")
        with patch.object(bm.skill_manager.skills["volume_control"], "execute", vol_exec_spy):
            blocked_skill_res = bm.skill_manager.execute_skill("volume_control", action="subir")
        self.assertIn("Error:", blocked_skill_res)
        vol_exec_spy.assert_not_called()

        ro_skill_res = bm.skill_manager.execute_skill("system_time")
        self.assertNotIn("bloqueadas", ro_skill_res.lower())

        # Codex CLI: tarea de edición (`workspace-write`) bloqueada sin invocar `codex_brain`;
        # tarea de solo lectura (`revisa ...`) permitida.
        bm.global_mode = "CODEX"
        res_write = bm.process_turn("crea el archivo demo_bloqueado.py con una funcion de prueba")
        self.assertTrue(res_write.is_error)
        self.assertIn("bloqueadas", res_write.response.lower())
        self.assertEqual(codex_double.calls, [])

        res_readonly = bm.process_turn("revisa y explica como funciona main.py sin modificar nada")
        self.assertFalse(res_readonly.is_error)
        self.assertEqual(len(codex_double.calls), 1)
        self.assertIn("Revisión read-only en Codex exitosa.", res_readonly.response)

        # N6 `ExecutionSupervisor`: tarea mutable/ChainOrchestrator bloqueada con `GoalPolicyViolationError`
        # mientras tarea de solo lectura (`system_time`) sigue permitida.
        from src.brain.goal_engine import GoalEngine
        from src.brain.goal_persistence import EphemeralGoalStore

        goal_engine = GoalEngine(
            skill_manager=bm.skill_manager,
            brain_manager=bm,
            chain_orchestrator=fake_orch,
            goal_store=EphemeralGoalStore(),
            use_ai=False,
        )
        mut_goal = Goal(
            goal_id="goal-n91-mut",
            raw_input="Exportar informe en disco",
            interpreted_summary="Exportar archivo en disco",
            context=GoalContext(),
        )
        mut_task = GoalTask(
            task_id="t_mut",
            title="Exportar documento",
            description="Escribe archivo en disco",
            skill_name="document_export",
            skill_params={"title": "Test", "content": "Contenido"},
            risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
            requires_approval=True,
        )
        mut_plan = GoalPlan(plan_id="plan-n91-mut", goal=mut_goal, tasks=[mut_task])
        mut_plan.bind_approval()
        goal_engine.supervisor.authorize_sensitive_tasks(mut_plan, task_ids=["t_mut"])
        exec_res = goal_engine.supervisor.execute_plan(mut_plan, strict_approval=False)
        self.assertEqual(exec_res.final_status.value, "failed")
        self.assertTrue(any("bloqueadas" in e.lower() for e in exec_res.errors))
        fake_orch.prepare_interactive_optimization.assert_not_called()

        # También bloquea tareas N6 que delegan a `ChainOrchestrator` (`file_editor` / `modifies_files=True`)
        chain_goal = Goal(
            goal_id="goal-n91-chain",
            raw_input="Editar archivo de configuración",
            interpreted_summary="Modificar archivo INI del juego",
            context=GoalContext(target_app="CyberGame"),
        )
        chain_task = GoalTask(
            task_id="t_chain",
            title="Modificar INI",
            description="Edita archivo INI vía ChainOrchestrator",
            skill_name="file_editor",
            skill_params={"action": "update_key", "file_path": str(self.workspace_dir / "demo.ini")},
            risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
            requires_approval=True,
            metadata={"modifies_files": True, "target_app": "CyberGame"},
        )
        chain_plan = GoalPlan(plan_id="plan-n91-chain", goal=chain_goal, tasks=[chain_task])
        chain_plan.bind_approval()
        goal_engine.supervisor.authorize_sensitive_tasks(chain_plan, task_ids=["t_chain"])
        chain_res = goal_engine.supervisor.execute_plan(chain_plan, strict_approval=False)
        self.assertEqual(chain_res.final_status.value, "failed")
        self.assertTrue(any("bloqueadas" in e.lower() for e in chain_res.errors))
        fake_orch.prepare_interactive_optimization.assert_not_called()

    def test_24_private_mode_never_creates_absent_n8_db(self) -> None:
        """24: Modo privado (`/privado` y `--sin-historial`) nunca crea `experiences.db` cuando no existe."""
        bm = self._make_brain_manager()
        bm.memory.enter_private_mode(allow_history=False)  # type: ignore[union-attr]

        res = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertTrue(res.readiness.private_mode)
        self.assertFalse(res.readiness.allow_history)
        self.assertFalse(res.readiness.allow_n8_reads)
        self.assertFalse(res.readiness.allow_n8_writes)
        self.assertEqual(res.readiness.n8.status, SubsystemReadiness.READY_CLEAN)
        self.assertFalse(self.db_path.exists())
        self.assertIsNone(bm.memory_engine)

    def test_25_private_mode_on_preexisting_db_preserves_n5_to_n8_reconciliation(self) -> None:
        """25: Modo privado sobre una DB preexistente conserva la reconciliación de seguridad N5 -> N8."""
        _editor, _tx_mgr, orch = self._build_editor_and_orchestrator()
        cfg = self.workspace_dir / "t25.ini"
        cfg.write_text("[ScalabilityGroups]\nsg.ShadowQuality=3\n", encoding="utf-8")
        op1 = self._make_ini_op("op-1", cfg, "sg.ShadowQuality", "3", "1")
        plan, app_hash, token = self._prepare_and_authorize(orch, "exec-n91-t25", [op1])
        orch.execute_approved_plan(plan, approval_hash=app_hash, authorization_token=token)
        _, mem_id = self._seed_valid_n8_db(execution_id="exec-n91-t25", register_journal=self.journal_dir)
        assert mem_id is not None
        orch.rollback_execution("exec-n91-t25")

        bm = self._make_brain_manager()
        bm.memory.enter_private_mode(allow_history=True)  # type: ignore[union-attr]

        res = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertTrue(res.readiness.private_mode)
        self.assertTrue(res.readiness.allow_n8_reads)
        self.assertFalse(res.readiness.allow_n8_writes)
        self.assertEqual(res.readiness.n8.status, SubsystemReadiness.READY)
        self.assertIn("exec-n91-t25", res.readiness.n8.reconciled_execution_ids)

        # El recuerdo EXECUTION_VERIFIED fue revocado pese a estar en modo privado.
        assert res.memory_engine is not None
        rec_after = res.memory_engine.store.get_memory(mem_id)
        assert rec_after is not None
        self.assertEqual(rec_after.status, MemoryStatus.REVOKED)

    def test_26_n8_corrupt_blocks_memoria_commands_and_chat_n8_reads_while_chat_works(self) -> None:
        """26: En `run_console_session`, DB N8 corrupta bloquea `/memoria listar` sin destruir DB ni romper chat."""
        corrupt_payload = b"CORRUPT_DB_BYTES_FOR_CONSOLE_TEST_0001"
        self.db_path.write_bytes(corrupt_payload)

        bm = self._make_brain_manager(ollama_reply="El chat funciona aun con N8 bloqueado.")
        outputs: list[str] = []
        cmds = iter(["/memoria listar", "/memoria ayuda", "hola", "salir"])
        with patch.dict(os.environ, {"JARVIS_ENV": "test", "JARVIS_TEST_TEMP_ROOT": str(self.run_root)}):
            with patch.object(settings, "EXPERIENCES_DB_PATH", self.db_path):
                jarvis_main.run_console_session(
                    bm,
                    enable_tts=False,
                    input_fn=lambda _: next(cmds),
                    output_fn=outputs.append,
                    journal_dir=self.journal_dir,
                    db_path=self.db_path,
                )

        joined = "\n".join(outputs)
        self.assertIn("[Readiness: N8 BLOCKED]", joined)
        self.assertIn("Memoria a largo plazo N8 no disponible", joined)
        self.assertIn("El chat funciona aun con N8 bloqueado.", joined)
        self.assertEqual(self.db_path.read_bytes(), corrupt_payload)
        self.assertEqual(bm.last_n8_validation_reason, "n8_readiness_blocked")


if __name__ == "__main__":
    unittest.main()
