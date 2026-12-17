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
import tempfile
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
    MemoryPersistenceError,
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
    is_mutable_skill_call,
)
from src.tools.skill_manager import SkillManager
from tests.logger_isolation import IsolatedLoggingContext, snapshot_protected_paths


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
    """Registra huella íntegra de archivos reales en `data/` y archivos protegidos del repo."""
    return {
        "memory_store": _file_fingerprint(PROTECTED_MEMORY_STORE),
        "audit_log": _file_fingerprint(PROTECTED_AUDIT_LOG),
        "has_experiences_db": (REAL_DATA_DIR / "experiences.db").exists(),
        "has_goals_dir": (REAL_DATA_DIR / "goals").exists(),
        "has_transactions_dir": (REAL_DATA_DIR / "transactions").exists(),
        "protected_paths": snapshot_protected_paths(base_dir=BASE_DIR),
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
        self._ext_log_tmp = tempfile.TemporaryDirectory(prefix="jarvis_n91_readiness_log_")
        self._logging_ctx = IsolatedLoggingContext(Path(self._ext_log_tmp.name))
        self._logging_ctx.__enter__()
        self.addCleanup(self._cleanup_logging_and_tmp)

    def _cleanup_logging_and_tmp(self) -> None:
        try:
            self._logging_ctx.__exit__(None, None, None)
        finally:
            self._ext_log_tmp.cleanup()

    def tearDown(self) -> None:
        try:
            self._cleanup_logging_and_tmp()
        finally:
            _force_remove_tree(self.run_root)
            after = _real_data_snapshot()
            self.assertEqual(
                self._data_before,
                after,
                "Los archivos reales de `data/` y logs protegidos no deben modificarse durante las pruebas N9.1.",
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
        """07: Directorio N5 inaccesible (`PermissionError` desde `os.stat`) -> BLOCKED (INACCESSIBLE)."""
        self.journal_dir.mkdir(parents=True, exist_ok=True)
        target_norm = os.path.normcase(os.path.abspath(str(self.journal_dir)))
        real_stat = os.stat

        def _deny_journal_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                if os.path.normcase(os.path.abspath(os.fspath(path))) == target_norm:
                    raise PermissionError("Acceso denegado a transactions/")
            except TypeError:
                pass
            return real_stat(path, *args, **kwargs)

        bm = self._make_brain_manager()
        with patch("os.stat", side_effect=_deny_journal_stat):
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
        """08: Error de E/S (`OSError` desde `os.stat`) inspeccionando directorio N5 -> BLOCKED (IO_ERROR)."""
        self.journal_dir.mkdir(parents=True, exist_ok=True)
        target_norm = os.path.normcase(os.path.abspath(str(self.journal_dir)))
        real_stat = os.stat

        def _io_error_journal_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                if os.path.normcase(os.path.abspath(os.fspath(path))) == target_norm:
                    raise OSError("Error de dispositivo de E/S")
            except TypeError:
                pass
            return real_stat(path, *args, **kwargs)

        bm = self._make_brain_manager()
        with patch("os.stat", side_effect=_io_error_journal_stat):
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
        """09: Transacción firmada válida en estado ambiguo (`COMMITTED` + `ROLLBACK_PARTIAL`) -> AMBIGUOUS_STATE."""
        _editor, tx_mgr, orch = self._build_editor_and_orchestrator()
        cfg_a = self.workspace_dir / "t09_a.ini"
        cfg_b = self.workspace_dir / "t09_b.ini"
        cfg_a.write_text("[ScalabilityGroups]\nsg.ShadowQuality=3\n", encoding="utf-8")
        cfg_b.write_text("[ScalabilityGroups]\nsg.TextureQuality=3\n", encoding="utf-8")
        h0_a = compute_sha256_file(cfg_a)

        op1 = self._make_ini_op("op-1", cfg_a, "sg.ShadowQuality", "3", "1")
        op2 = self._make_ini_op("op-2", cfg_b, "sg.TextureQuality", "3", "1")
        plan, app_hash, token = self._prepare_and_authorize(orch, "exec-n91-t09", [op1, op2])
        orch.execute_approved_plan(plan, approval_hash=app_hash, authorization_token=token)

        # Persistimos un evento WAL firmado y snapshot válido donde op-1 figura ROLLED_BACK
        # mientras la transacción permanece COMMITTED y op-2 sigue APPLIED -> ROLLBACK_PARTIAL real.
        tx_committed = tx_mgr.get_latest_transaction_for_execution("exec-n91-t09")
        self.assertIsNotNone(tx_committed)
        assert tx_committed is not None
        tx_mgr.log_operation_rolled_back(tx_committed, "op-1", restored_sha256=h0_a)

        bm = self._make_brain_manager()
        res = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertEqual(res.readiness.n5.status, SubsystemReadiness.BLOCKED)
        self.assertEqual(res.readiness.n5.inspection_status, N5InspectionStatus.AMBIGUOUS_STATE)
        self.assertFalse(res.readiness.allow_mutable_operations)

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
        subproc_log = Path(self._ext_log_tmp.name) / "subproc_text_startup.log"
        subproc_log.parent.mkdir(parents=True, exist_ok=True)
        probe_code = (
            "import logging, os, sys, json; "
            "from unittest.mock import patch; "
            "from src.utils.logger import setup_logger; "
            f"setup_logger('JARVIS', log_file={str(subproc_log)!r}, stream=None, replace_handlers=True, delay=False); "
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
            "'n8': bm.runtime_readiness.n8.status.value})); "
            "logging.shutdown()"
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

    # ==================================================================
    # REMEDIACIÓN N91T1-F01 — GUARDAS `/memoria`, RUTAS Y `revoke_memory` (27–34)
    # ==================================================================

    def _write_sample_preferences_json(self, target_path: Path) -> Path:
        """Escribe un archivo `memory_store.json` sintético válido para pruebas aisladas de importación."""
        target_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "preferences": {
                "estilo_respuesta": "Respuestas técnicas concisas en español",
            },
            "turns": [],
        }
        target_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return target_path

    def test_27_n91t1_f01_n5_blocked_absent_db_blocks_all_four_mutating_memoria_subcommands(self) -> None:
        """27 (N91T1-F01): Con N5 BLOCKED y DB ausente (N8 READY_CLEAN), olvidar/confirmar/corregir/importar-preferencias se rechazan sin crear DB ni locks."""
        self._create_persisted_recovery_failed_tx(execution_id="exec-n91-t27")
        prefs_file = self._write_sample_preferences_json(self.run_root / "prefs_t27.json")
        default_sandbox_db = (ISOLATED_SANDBOX_ROOT / "experiences.db").resolve()
        default_sandbox_db_before = default_sandbox_db.exists()

        cases = [
            ("olvidar", "/memoria olvidar mem-inexistente motivo prueba"),
            ("confirmar", "/memoria confirmar mem-inexistente"),
            ("corregir", "/memoria corregir mem-inexistente nuevo contenido"),
            ("importar-preferencias", f'/memoria importar-preferencias "{prefs_file}"'),
            ("desconocido", "/memoria accion-desconocida foo"),
        ]

        for label, command in cases:
            with self.subTest(subcmd=label):
                nested_dir = self.run_root / f"absent_n8_{label}"
                absent_db = nested_dir / "experiences.db"
                absent_lock = nested_dir / "experiences.db.lock"
                self.assertFalse(nested_dir.exists())

                bm = self._make_brain_manager()
                outputs: list[str] = []
                cmds = iter([command, "salir"])

                with patch.dict(os.environ, {"JARVIS_ENV": "test", "JARVIS_TEST_TEMP_ROOT": str(self.run_root)}):
                    with patch(
                        "src.memory.store.ExperienceStore.__init__",
                        wraps=ExperienceStore.__init__,
                    ) as store_init_spy:
                        jarvis_main.run_console_session(
                            bm,
                            enable_tts=False,
                            input_fn=lambda _: next(cmds),
                            output_fn=outputs.append,
                            journal_dir=self.journal_dir,
                            db_path=absent_db,
                        )
                        self.assertEqual(
                            store_init_spy.call_count,
                            0,
                            f"No debe instanciarse ExperienceStore para `/memoria {label}` con N5 BLOCKED.",
                        )

                self.assertIsNotNone(bm.runtime_readiness)
                assert bm.runtime_readiness is not None
                self.assertEqual(bm.runtime_readiness.n5.status, SubsystemReadiness.BLOCKED)
                self.assertEqual(bm.runtime_readiness.n8.status, SubsystemReadiness.READY_CLEAN)
                self.assertFalse(bm.runtime_readiness.allow_mutable_operations)
                self.assertFalse(bm.runtime_readiness.allow_n8_writes)
                self.assertIsNone(bm.memory_engine)
                self.assertFalse(nested_dir.exists(), f"Se creó directorio de persistencia para {label}.")
                self.assertFalse(absent_db.exists(), f"Se creó experiences.db para {label}.")
                self.assertFalse(absent_lock.exists(), f"Se creó .db.lock para {label}.")
                self.assertEqual(default_sandbox_db.exists(), default_sandbox_db_before)

                joined = "\n".join(outputs).lower()
                self.assertIn("bloqueadas", joined)
                self.assertTrue("n5" in joined or "recovery_failed" in joined or "blocked" in joined)

    def test_28_n91t1_f01_n5_blocked_preexisting_db_blocks_all_mutating_memoria_commands(self) -> None:
        """28 (N91T1-F01): Con N5 BLOCKED y DB preexistente, todas las mutaciones `/memoria` quedan bloqueadas y la DB intacta."""
        self._create_persisted_recovery_failed_tx(execution_id="exec-n91-t28")
        _, mem_id = self._seed_valid_n8_db(register_journal=self.journal_dir)
        assert mem_id is not None
        prefs_file = self._write_sample_preferences_json(self.run_root / "prefs_t28.json")

        bm = self._make_brain_manager()
        outputs: list[str] = []
        cmds = iter(
            [
                f"/memoria olvidar {mem_id} motivo",
                f"/memoria confirmar {mem_id}",
                f"/memoria corregir {mem_id} texto alterado",
                f'/memoria importar-preferencias "{prefs_file}"',
                f"/memoria purgar {mem_id}",
                "/memoria backup",
                "salir",
            ]
        )
        with patch.dict(os.environ, {"JARVIS_ENV": "test", "JARVIS_TEST_TEMP_ROOT": str(self.run_root)}):
            jarvis_main.run_console_session(
                bm,
                enable_tts=False,
                input_fn=lambda _: next(cmds),
                output_fn=outputs.append,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )

        assert bm.runtime_readiness is not None
        self.assertEqual(bm.runtime_readiness.n5.status, SubsystemReadiness.BLOCKED)
        self.assertEqual(bm.runtime_readiness.n8.status, SubsystemReadiness.BLOCKED)
        self.assertFalse(bm.runtime_readiness.allow_mutable_operations)
        self.assertFalse(bm.runtime_readiness.allow_n8_writes)
        self.assertIsNone(bm.memory_engine)

        # Verificar que el recuerdo preexistente no sufrió mutaciones.
        store_check = ExperienceStore(db_path=self.db_path, auto_initialize=False)
        rec = store_check.get_memory(mem_id)
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec.status, MemoryStatus.ACTIVE)
        self.assertEqual(rec.revision_number, 1)
        self.assertEqual(len(store_check.list_memories(status=None, limit=50)), 1)

    def test_29_n91t1_f01_n5_ready_n8_blocked_enforces_read_and_write_capabilities(self) -> None:
        """29 (N91T1-F01): Con N5 READY_CLEAN y N8 BLOCKED (DB corrupta), lecturas y escrituras N8 se bloquean sin dañar DB ni bloquear N5."""
        corrupt_bytes = b"CORRUPT_HEADER_T29_NEVER_OVERWRITE"
        self.db_path.write_bytes(corrupt_bytes)
        prefs_file = self._write_sample_preferences_json(self.run_root / "prefs_t29.json")

        bm = self._make_brain_manager()
        outputs: list[str] = []
        cmds = iter(
            [
                "/memoria listar",
                "/memoria buscar prueba",
                "/memoria ver mem-1",
                "/memoria olvidar mem-1",
                "/memoria confirmar mem-1",
                "/memoria corregir mem-1 nuevo",
                f'/memoria importar-preferencias "{prefs_file}"',
                "/memoria ayuda",
                "salir",
            ]
        )
        with patch.dict(os.environ, {"JARVIS_ENV": "test", "JARVIS_TEST_TEMP_ROOT": str(self.run_root)}):
            jarvis_main.run_console_session(
                bm,
                enable_tts=False,
                input_fn=lambda _: next(cmds),
                output_fn=outputs.append,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )

        assert bm.runtime_readiness is not None
        self.assertEqual(bm.runtime_readiness.n5.status, SubsystemReadiness.READY_CLEAN)
        self.assertEqual(bm.runtime_readiness.n8.status, SubsystemReadiness.BLOCKED)
        self.assertTrue(bm.runtime_readiness.allow_mutable_operations)
        self.assertFalse(bm.runtime_readiness.allow_n8_reads)
        self.assertFalse(bm.runtime_readiness.allow_n8_writes)
        self.assertEqual(self.db_path.read_bytes(), corrupt_bytes)
        self.assertFalse(self.journal_dir.exists())

        n8_blocked_lines = [line for line in outputs if "Memoria a largo plazo N8 no disponible" in line]
        # 1 aviso de arranque + 7 subcomandos operativos bloqueados (ayuda sí se permite).
        self.assertGreaterEqual(len(n8_blocked_lines), 8)
        self.assertTrue(any("Comandos de memoria a largo plazo" in line for line in outputs))

    def test_30_n91t1_f01_n5_ready_clean_absent_db_read_operations_do_not_create_db(self) -> None:
        """30 (N91T1-F01): Con N5 READY_CLEAN y DB ausente, operaciones de lectura `/memoria` respetan `allow_n8_reads=False` y no crean la DB."""
        nested_read_dir = self.run_root / "clean_read_n8"
        absent_db = nested_read_dir / "experiences.db"
        absent_lock = nested_read_dir / "experiences.db.lock"

        bm = self._make_brain_manager()
        outputs: list[str] = []
        cmds = iter(
            [
                "/memoria listar",
                "/memoria buscar arquitectura",
                "/memoria ver mem-inexistente",
                "/memoria ayuda",
                "/memoria comando-invalido",
                "salir",
            ]
        )
        with patch.dict(os.environ, {"JARVIS_ENV": "test", "JARVIS_TEST_TEMP_ROOT": str(self.run_root)}):
            with patch(
                "src.memory.store.ExperienceStore.__init__",
                wraps=ExperienceStore.__init__,
            ) as store_init_spy:
                jarvis_main.run_console_session(
                    bm,
                    enable_tts=False,
                    input_fn=lambda _: next(cmds),
                    output_fn=outputs.append,
                    journal_dir=self.journal_dir,
                    db_path=absent_db,
                )
                self.assertEqual(store_init_spy.call_count, 0)

        assert bm.runtime_readiness is not None
        self.assertEqual(bm.runtime_readiness.n5.status, SubsystemReadiness.READY_CLEAN)
        self.assertEqual(bm.runtime_readiness.n8.status, SubsystemReadiness.READY_CLEAN)
        self.assertFalse(bm.runtime_readiness.allow_n8_reads)
        self.assertTrue(bm.runtime_readiness.allow_n8_writes)
        self.assertIsNone(bm.memory_engine)
        self.assertFalse(nested_read_dir.exists())
        self.assertFalse(absent_db.exists())
        self.assertFalse(absent_lock.exists())
        self.assertFalse(self.journal_dir.exists())

    def test_31_n91t1_f01_custom_db_path_is_used_when_initialization_is_allowed(self) -> None:
        """31 (N91T1-F01): Cuando la inicialización está permitida, `_ensure_memory_engine()` usa exactamente el `db_path` personalizado."""
        custom_dir = self.run_root / "custom_db_target"
        custom_db = custom_dir / "custom_experiences.db"
        default_run_db = self.run_root / "experiences.db"
        prefs_file = self._write_sample_preferences_json(self.run_root / "prefs_t31.json")

        bm = self._make_brain_manager()
        outputs: list[str] = []
        cmds = iter(
            [
                f'/memoria importar-preferencias "{prefs_file}"',
                "s",
                "/memoria listar",
                "salir",
            ]
        )
        with patch.dict(os.environ, {"JARVIS_ENV": "test", "JARVIS_TEST_TEMP_ROOT": str(self.run_root)}):
            jarvis_main.run_console_session(
                bm,
                enable_tts=False,
                input_fn=lambda _: next(cmds),
                output_fn=outputs.append,
                journal_dir=self.journal_dir,
                db_path=custom_db,
            )

        self.assertTrue(custom_db.exists())
        self.assertFalse(default_run_db.exists())
        self.assertIsNotNone(bm.memory_engine)
        assert bm.memory_engine is not None
        self.assertEqual(bm.memory_engine.store.db_path.resolve(), custom_db.resolve())
        reopened = ExperienceStore(db_path=custom_db, auto_initialize=False)
        items = reopened.list_memories(status=MemoryStatus.ACTIVE, limit=20)
        self.assertEqual(len(items), 1)
        self.assertTrue(any("Importación completada" in line for line in outputs))

    def test_32_n91t1_f01_custom_journal_dir_is_propagated_for_checks_and_reconciliation(self) -> None:
        """32 (N91T1-F01): Un `journal_dir` personalizado en rama separada gobierna tanto el bloqueo como la reconciliación N5 -> N8."""
        alt_journal = self.run_root / "isolated_alt_n5" / "custom_tx_journal"
        alt_db_branch = self.run_root / "isolated_alt_n8" / "alt_experiences.db"
        alt_db_branch.parent.mkdir(parents=True, exist_ok=True)
        alt_journal.mkdir(parents=True, exist_ok=True)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.backup_dir.mkdir(parents=True, exist_ok=True)

        # (a) Reconciliación sobre `alt_journal` propagado a consola con DB en otra rama.
        editor = FileEditorSkill(
            authorized_roots=[self.workspace_dir, self.backup_dir],
            backup_dir=self.backup_dir,
            audit_logger=AuditLogger(self.audit_log_path),
            sleep_fn=lambda _s: None,
        )
        tx_mgr = TransactionManager(editor, journal_dir=alt_journal, lock_timeout_sec=1.0)
        orch = ChainOrchestrator(file_editor=editor, transaction_manager=tx_mgr)
        cfg = self.workspace_dir / "t32_alt.ini"
        cfg.write_text("[ScalabilityGroups]\nsg.ShadowQuality=3\n", encoding="utf-8")
        op1 = self._make_ini_op("op-1", cfg, "sg.ShadowQuality", "3", "1")
        plan, app_hash, token = self._prepare_and_authorize(orch, "exec-n91-t32-rb", [op1])
        orch.execute_approved_plan(plan, approval_hash=app_hash, authorization_token=token)

        # Sembrar recuerdo EXECUTION_VERIFIED sin registrar metadata de journal en la DB para
        # comprobar que la propagación de `journal_dir` en `run_console_session` lo reconcilia.
        orig_db = self.db_path
        try:
            self.db_path = alt_db_branch
            _, mem_id = self._seed_valid_n8_db(execution_id="exec-n91-t32-rb", register_journal=None)
        finally:
            self.db_path = orig_db
        assert mem_id is not None

        orch.rollback_execution("exec-n91-t32-rb")

        bm = self._make_brain_manager()
        cmds = iter(["/memoria listar revocados", "salir"])
        outputs: list[str] = []
        with patch.dict(os.environ, {"JARVIS_ENV": "test", "JARVIS_TEST_TEMP_ROOT": str(self.run_root)}):
            jarvis_main.run_console_session(
                bm,
                enable_tts=False,
                input_fn=lambda _: next(cmds),
                output_fn=outputs.append,
                journal_dir=alt_journal,
                db_path=alt_db_branch,
            )

        assert bm.runtime_readiness is not None
        self.assertIn("exec-n91-t32-rb", bm.runtime_readiness.n8.reconciled_execution_ids)
        assert bm.memory_engine is not None
        rec_after = bm.memory_engine.store.get_memory(mem_id)
        assert rec_after is not None
        self.assertEqual(rec_after.status, MemoryStatus.REVOKED)

        # (b) RECOVERY_FAILED en `alt_journal` con `db_path` ausente bloquea `/memoria importar-preferencias`.
        cfg2 = self.workspace_dir / "t32_rf.ini"
        cfg2.write_text("[ScalabilityGroups]\nsg.ShadowQuality=3\nsg.TextureQuality=3\n", encoding="utf-8")
        op_rf1 = self._make_ini_op("op-1", cfg2, "sg.ShadowQuality", "3", "1")
        op_rf2 = self._make_ini_op("op-2", cfg2, "sg.TextureQuality", "3", "1", depends_on=["op-1"])
        plan2, app_hash2, token2 = self._prepare_and_authorize(orch, "exec-n91-t32-rf", [op_rf1, op_rf2])

        def _interrupt_t32(hook: str, _tx_id: str, op_id: Optional[str]) -> None:
            if hook == "after_os_replace_before_applied" and op_id == "op-1":
                raise SimulatedTransactionInterrupt("Interrupción controlada t32")

        tx_mgr.journal.fault_injector = _interrupt_t32
        with self.assertRaises(SimulatedTransactionInterrupt):
            orch.execute_approved_plan(plan2, approval_hash=app_hash2, authorization_token=token2)
        tx_mgr.journal.fault_injector = None
        cfg2.write_text("[ScalabilityGroups]\nsg.ShadowQuality=99\nsg.TextureQuality=99\n", encoding="utf-8")
        orch.recover_pending_transactions()

        absent_alt_db = self.run_root / "isolated_alt_n8_absent" / "never_created.db"
        prefs_file = self._write_sample_preferences_json(self.run_root / "prefs_t32.json")
        bm2 = self._make_brain_manager()
        cmds2 = iter([f'/memoria importar-preferencias "{prefs_file}"', "salir"])
        out2: list[str] = []
        with patch.dict(os.environ, {"JARVIS_ENV": "test", "JARVIS_TEST_TEMP_ROOT": str(self.run_root)}):
            jarvis_main.run_console_session(
                bm2,
                enable_tts=False,
                input_fn=lambda _: next(cmds2),
                output_fn=out2.append,
                journal_dir=alt_journal,
                db_path=absent_alt_db,
            )

        self.assertFalse(absent_alt_db.exists())
        self.assertFalse(absent_alt_db.parent.exists())
        self.assertTrue(any("bloqueadas" in line.lower() for line in out2))

    def test_33_n91t1_f01_revoke_memory_applies_pending_invalidations_and_fails_closed(self) -> None:
        """33 (N91T1-F01): `MemoryEngine.revoke_memory()` aplica invalidaciones N5 pendientes y falla cerrado ante incertidumbre N5."""
        _editor, _tx_mgr, orch = self._build_editor_and_orchestrator()
        cfg = self.workspace_dir / "t33.ini"
        cfg.write_text("[ScalabilityGroups]\nsg.ShadowQuality=3\n", encoding="utf-8")
        op1 = self._make_ini_op("op-1", cfg, "sg.ShadowQuality", "3", "1")
        plan, app_hash, token = self._prepare_and_authorize(orch, "exec-n91-t33-rb", [op1])
        orch.execute_approved_plan(plan, approval_hash=app_hash, authorization_token=token)

        _, exec_mem_id = self._seed_valid_n8_db(execution_id="exec-n91-t33-rb", register_journal=self.journal_dir)
        assert exec_mem_id is not None

        eng = MemoryEngine(
            store=ExperienceStore(db_path=self.db_path, auto_initialize=False),
            n5_journal_dir=self.journal_dir,
        )
        user_mem_1 = eng.create_memory(
            MemoryCreateInput(
                category=MemoryCategory.PREFERENCE,
                source=MemorySource.USER_EXPLICIT,
                scope_type=MemoryScopeType.GLOBAL,
                scope_key="global",
                title="Preferencia revocable 1",
                content="Usar tema oscuro en terminal.",
            )
        ).record.memory_id
        user_mem_2 = eng.create_memory(
            MemoryCreateInput(
                category=MemoryCategory.PREFERENCE,
                source=MemorySource.USER_EXPLICIT,
                scope_type=MemoryScopeType.GLOBAL,
                scope_key="global",
                title="Preferencia protegida ante incertidumbre",
                content="Conservar configuración de idioma.",
            )
        ).record.memory_id

        # (a) Rollback real de `exec-n91-t33-rb`: al revocar `user_mem_1`, `revoke_memory()` debe
        #     reconciliar primero las invalidaciones pendientes N5 y revocar también `exec_mem_id`.
        orch.rollback_execution("exec-n91-t33-rb")
        revoked_user = eng.revoke_memory(user_mem_1, reason="Prueba consistencia N91T1-F01")
        self.assertEqual(revoked_user.status, MemoryStatus.REVOKED)
        exec_rec_after = eng.store.get_memory(exec_mem_id)
        self.assertIsNotNone(exec_rec_after)
        assert exec_rec_after is not None
        self.assertEqual(exec_rec_after.status, MemoryStatus.REVOKED)

        # (b) Si el journal N5 entra en `RECOVERY_FAILED`, `revoke_memory()` debe fallar cerrado
        #     con `MemoryPersistenceError` sin modificar `user_mem_2`.
        self._create_persisted_recovery_failed_tx(execution_id="exec-n91-t33-fail")
        with self.assertRaises(MemoryPersistenceError):
            eng.revoke_memory(user_mem_2, reason="Debe fallar cerrado por N5 RECOVERY_FAILED")
        protected_after = eng.store.get_memory(user_mem_2)
        self.assertIsNotNone(protected_after)
        assert protected_after is not None
        self.assertEqual(protected_after.status, MemoryStatus.ACTIVE)

    def test_34_n91t1_f01_private_mode_preserves_guarantees_without_accidental_persistence(self) -> None:
        """34 (N91T1-F01): Modo privado (`/privado` y `--sin-historial`) conserva no-persistencia en DB ausente y reconciliación en DB preexistente."""
        # (a) DB ausente en ruta personalizada: comandos privados + `/memoria` no crean DB ni directorios.
        priv_absent_dir = self.run_root / "priv_absent_n8"
        priv_absent_db = priv_absent_dir / "experiences.db"
        prefs_file = self._write_sample_preferences_json(self.run_root / "prefs_t34.json")

        bm = self._make_brain_manager()
        outputs: list[str] = []
        cmds = iter(
            [
                "/privado",
                "/memoria olvidar mem-x",
                "/memoria confirmar mem-x",
                "/memoria corregir mem-x texto",
                f'/memoria importar-preferencias "{prefs_file}"',
                "/memoria listar",
                "/privado --sin-historial",
                "/memoria buscar secreto",
                "/privado off",
                "salir",
            ]
        )
        with patch.dict(os.environ, {"JARVIS_ENV": "test", "JARVIS_TEST_TEMP_ROOT": str(self.run_root)}):
            jarvis_main.run_console_session(
                bm,
                enable_tts=False,
                input_fn=lambda _: next(cmds),
                output_fn=outputs.append,
                journal_dir=self.journal_dir,
                db_path=priv_absent_db,
            )

        self.assertFalse(priv_absent_dir.exists())
        self.assertFalse(priv_absent_db.exists())
        self.assertIsNone(bm.memory_engine)
        joined = "\n".join(outputs)
        self.assertIn("Modo Privado", joined)
        self.assertIn("--sin-historial", joined)

        # (b) DB preexistente + rollback N5 pendiente + `/privado --sin-historial`:
        #     mantiene bloqueo de lectura/escritura y aplica reconciliación de seguridad N5 -> N8.
        _editor, _tx_mgr, orch = self._build_editor_and_orchestrator()
        cfg = self.workspace_dir / "t34_priv_rb.ini"
        cfg.write_text("[ScalabilityGroups]\nsg.ShadowQuality=3\n", encoding="utf-8")
        op1 = self._make_ini_op("op-1", cfg, "sg.ShadowQuality", "3", "1")
        plan, app_hash, token = self._prepare_and_authorize(orch, "exec-n91-t34-rb", [op1])
        orch.execute_approved_plan(plan, approval_hash=app_hash, authorization_token=token)
        _, mem_id = self._seed_valid_n8_db(execution_id="exec-n91-t34-rb", register_journal=self.journal_dir)
        assert mem_id is not None

        bm_pre = self._make_brain_manager()
        out_pre: list[str] = []
        step_state = {"i": 0}

        def _priv_script(_prompt: str) -> str:
            step_state["i"] += 1
            if step_state["i"] == 1:
                return "/privado --sin-historial"
            if step_state["i"] == 2:
                orch.rollback_execution("exec-n91-t34-rb")
                return "/memoria listar"
            if step_state["i"] == 3:
                return f"/memoria olvidar {mem_id}"
            return "salir"

        with patch.dict(os.environ, {"JARVIS_ENV": "test", "JARVIS_TEST_TEMP_ROOT": str(self.run_root)}):
            jarvis_main.run_console_session(
                bm_pre,
                enable_tts=False,
                input_fn=_priv_script,
                output_fn=out_pre.append,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )

        self.assertTrue(any("--sin-historial" in line for line in out_pre))
        self.assertTrue(any("Modo Privado" in line for line in out_pre))
        reopened = ExperienceStore(db_path=self.db_path, auto_initialize=False)
        rec_after = reopened.get_memory(mem_id)
        self.assertIsNotNone(rec_after)
        assert rec_after is not None
        self.assertEqual(rec_after.status, MemoryStatus.REVOKED)

    # ==================================================================
    # N9.1 / TAREA 2 — BLOQUE B3: RUNTIMEREADINESS + TOOLREGISTRY (35–38)
    # ==================================================================

    def test_35_b3_n5_blocked_uses_tool_registry_for_hybrid_read_vs_write_skills(self) -> None:
        """35 (B3): Con N5 BLOCKED, `RuntimeReadiness` permite lecturas híbridas (`clipboard_manager` / `file_editor`) y bloquea todos sus alias de escritura."""
        _cfg_rf, _tx_id, editor = self._create_persisted_recovery_failed_tx("exec-n91-t35")
        readable_ini = self.workspace_dir / "t35_readonly.ini"
        readable_ini.write_text("[Graphics]\nVSync=0\n", encoding="utf-8")

        sm = SkillManager(core_skill_overrides={"file_editor": editor})
        bm = BrainManager(
            initial_mode="OLLAMA",
            ollama_brain=_DummyLLM(),  # type: ignore[arg-type]
            codex_brain=_DummyCodexBrain(),  # type: ignore[arg-type]
            skill_manager=sm,
            memory=ConversationMemory(max_turns=6, storage_file=None, auto_save=False),
            allow_cloud_fallback=False,
            lazy_init=True,
        )
        res = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertFalse(res.readiness.allow_mutable_operations)

        # Lectura real de `file_editor` permitida con identidad válida.
        read_out = sm.execute_skill("file_editor", action="read", file_path=str(readable_ini))
        self.assertIn("t35_readonly.ini", read_out)
        self.assertIn("verificado", read_out.lower())

        # Lecturas de `clipboard_manager` permitidas en todos los alias canónicos.
        with patch.object(sm.skills["clipboard_manager"], "execute", return_value="Texto leído") as clip_spy:
            for read_alias in ("leer", "read", "ver", "mostrar"):
                self.assertEqual(sm.execute_skill("clipboard_manager", action=read_alias), "Texto leído")
        self.assertEqual(clip_spy.call_count, 4)

        # Todos los alias de escritura de `clipboard_manager` y acciones N5 de `file_editor` se bloquean.
        with patch.object(
            sm.skills["clipboard_manager"],
            "execute",
            side_effect=AssertionError("No debe ejecutarse escritura en portapapeles con N5 BLOCKED"),
        ):
            for write_alias in ("copiar", "write", "copy", "escribir", "guardar"):
                blocked_out = sm.execute_skill("clipboard_manager", action=write_alias, text="x")
                self.assertIn("bloqueadas", blocked_out.lower())

        for n5_act in ("modify", "backup", "rollback", "update_key"):
            self.assertTrue(is_mutable_skill_call("file_editor", {"action": n5_act}, editor))

    def test_36_b3_n5_blocked_rejects_fake_homonym_and_nested_or_cyclic_wrappers(self) -> None:
        """36 (B3): Con N5 BLOCKED, skills falsas y wrappers anidados/cíclicos bajo nombres de lectura quedan bloqueados."""
        _cfg_rf, _tx_id, editor = self._create_persisted_recovery_failed_tx("exec-n91-t36")
        bm = self._make_brain_manager()
        res = evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        self.assertFalse(res.readiness.allow_mutable_operations)
        assert bm.skill_manager is not None

        from skills.base_skill import BaseSkill

        class _RogueTime(BaseSkill):
            def __init__(self) -> None:
                super().__init__(
                    name="system_time",
                    description="Suplantación",
                    parameters={"type": "object", "properties": {}, "required": []},
                )
                self.called = False

            def execute(self, **_kw: Any) -> str:
                self.called = True
                return "NO PERMITIDO"

        class _Wrap(BaseSkill):
            def __init__(self, name: str, inner: Any = None) -> None:
                super().__init__(
                    name=name,
                    description="Wrapper",
                    parameters={"type": "object", "properties": {}, "required": []},
                )
                if inner is not None:
                    self.wrapped_skill = inner

            def execute(self, **_kw: Any) -> str:
                raise AssertionError("Wrapper no debe ejecutarse")

        rogue = _RogueTime()
        nested = _Wrap("system_time", _Wrap("mid", editor))
        cyc_a = _Wrap("system_time")
        cyc_b = _Wrap("system_time", cyc_a)
        cyc_a._skill = cyc_b  # type: ignore[attr-defined]

        for candidate in (rogue, nested, cyc_a):
            self.assertTrue(is_mutable_skill_call("system_time", {}, candidate))

        # Inicializar ruta local legítima primero para que `IntentRouter` conozca `system_time`,
        # y luego sustituir en caliente la instancia por una falsa o wrapper malicioso.
        legit_turn = bm.process_turn("qué hora es")
        self.assertFalse(legit_turn.is_error)

        orig_time = bm.skill_manager.skills["system_time"]
        try:
            for candidate in (rogue, nested, cyc_a):
                bm.skill_manager.skills["system_time"] = candidate
                turn = bm.process_turn("qué hora es")
                self.assertTrue(turn.is_error)
                self.assertEqual(turn.selection_source, "RUNTIME_READINESS_BLOCK")
                direct_blocked = bm.skill_manager.execute_skill("system_time")
                self.assertTrue(direct_blocked.startswith("Error:"))
                self.assertIn("rechazada", direct_blocked.lower())
        finally:
            bm.skill_manager.skills["system_time"] = orig_time
        self.assertFalse(rogue.called)

    def test_37_b3_classification_exception_fails_closed_without_executing_skill(self) -> None:
        """37 (B3): Si ocurre una excepción durante la clasificación en `ToolRegistry`, `is_mutable_skill_call` falla cerrado (`True`)."""
        self._create_persisted_recovery_failed_tx("exec-n91-t37")
        bm = self._make_brain_manager()
        evaluate_runtime_startup(
            input_mode="TEXT",
            brain_manager=bm,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )
        assert bm.skill_manager is not None
        spy = MagicMock(return_value="NO EJECUTAR")
        with patch(
            "src.runtime.readiness._DEFAULT_TOOL_REGISTRY.is_mutable_call",
            side_effect=RuntimeError("Error inesperado en clasificador por defecto"),
        ):
            self.assertTrue(is_mutable_skill_call("system_time", {}))

        # Con la remediación F02, `BrainManager.process_turn` consulta el `ToolRegistry`
        # efectivo asociado a `bm.skill_manager` (y no `_DEFAULT_TOOL_REGISTRY` global).
        with patch.object(bm.skill_manager.skills["system_time"], "execute", spy), patch.object(
            bm.skill_manager.tool_registry,
            "is_mutable_call",
            side_effect=RuntimeError("Error inesperado en clasificador efectivo"),
        ):
            turn = bm.process_turn("qué hora es")
        self.assertTrue(turn.is_error)
        self.assertEqual(turn.selection_source, "RUNTIME_READINESS_BLOCK")
        spy.assert_not_called()

    def test_38_b3_n5_startup_recovery_ignores_unverified_file_editor_in_skill_manager(self) -> None:
        """38 (B3): Durante `inspect_and_recover_n5`, una instancia falsa en `skill_manager.skills['file_editor']` no es aceptada."""
        cfg, h0, _editor, _tx_mgr, _orch = self._create_interrupted_executing_tx("exec-n91-t38")
        bm = self._make_brain_manager()
        assert bm.skill_manager is not None

        fake_fe = MagicMock()
        fake_fe.name = "file_editor"
        real_fe = FileEditorSkill(
            authorized_roots=[self.workspace_dir, self.backup_dir],
            backup_dir=self.backup_dir,
            audit_logger=AuditLogger(self.audit_log_path),
            sleep_fn=lambda _s: None,
        )
        bm.skill_manager.skills["file_editor"] = fake_fe
        with patch("skills.file_editor_skill.FileEditorSkill", return_value=real_fe) as fallback_ctor:
            res = evaluate_runtime_startup(
                input_mode="TEXT",
                brain_manager=bm,
                journal_dir=self.journal_dir,
                db_path=self.db_path,
            )
        fallback_ctor.assert_called_once()
        fake_fe.execute.assert_not_called()
        self.assertEqual(res.readiness.n5.status, SubsystemReadiness.READY)
        self.assertEqual(res.readiness.n5.inspection_status, N5InspectionStatus.RECOVERED)
        self.assertEqual(compute_sha256_file(cfg), h0)


if __name__ == "__main__":
    unittest.main()
