"""
Suite integral de pruebas unitarias, de integración N5/N6 y adversariales para
`ApprovalChannel` (N9.1 — Tarea 3).

Cubre de forma determinista y aislada (sin tocar `data/` real ni `jarvis_system.log`):
1. Contrato del canal: canal válido, canal inexistente (`None`), canal inválido, respuesta
   válida, respuesta inválida, invariantes de `ApprovalDecision` y error interno fail-closed.
2. Consola interactiva: aprobación explícita, código nonce, redacción de secretos, rechazo
   explícito, cancelación explícita, respuestas ambiguas, entrada vacía, `EOFError`,
   `KeyboardInterrupt`, timeout real / monotónico y descarte de respuesta tardía.
3. Canal de voz: indisponibilidad sin canal autenticado, rechazo de transcripciones STT
   crudas (incluso `"sí"` o `"aprobar"`), entrada vacía y timeout sin cargar audio/Whisper.
4. Seguridad adversarial (20 escenarios obligatorios):
   #1 respuesta afirmativa sin solicitud activa; #2 otro plan; #3 otra tarea/operación;
   #4 parámetros modificados; #5 reutilización tras consumo (replay); #6 decisión expirada;
   #7 decisión revocada; #8 respuesta ambigua; #9 entrada vacía; #10 EOF/interrupción;
   #11 timeout; #12 voz no fiable; #13 solicitudes simultáneas; #14 respuesta duplicada;
   #15 respuesta tardía; #16 alteración TOCTOU del plan tras presentar solicitud;
   #17 manipulación de identificadores; #18 manipulación de hashes; #19 manipulación de
   metadatos/firma; #20 error interno del canal.
5. Integración con N5 (`ChainOrchestrator` + `PolicyEngine`), N6 (`GoalEngine` +
   `ExecutionSupervisor` + `GoalConsoleHandler`), `RuntimeReadiness`, `ToolRegistry`,
   modo privado y verificación de arranque liviano en subproceso limpio.
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import logging
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

from config import settings
import main as jarvis_main
from skills.document_export_skill import DocumentExportSkill
from skills.file_editor_skill import AuditLogger, BackupManager, FileEditorSkill
from skills.system_skills import TimeSkill
from src.brain.brain_manager import BrainManager
from src.brain.chain_orchestrator import (
    ApprovalBindingError,
    ChainOrchestrator,
    ChangeOperation,
    ChangePlan,
    PolicyValidationError,
    TransactionManager,
)
from src.brain.goal_engine import GoalEngine
from src.brain.goal_models import (
    Goal,
    GoalAuthorizationError,
    GoalContext,
    GoalPersistenceError,
    GoalPlan,
    GoalStatus,
    GoalTask,
    TaskRiskCategory,
    TaskStatus,
)
from src.brain.goal_persistence import EphemeralGoalStore, GoalStore
from src.brain.memory import ConversationMemory
from src.runtime import (
    PROCESS_APPROVAL_SESSION_ID,
    ApprovalChannel,
    ApprovalCoordinator,
    ApprovalDecision,
    ApprovalDecisionStatus,
    ApprovalItemPreview,
    ApprovalRequest,
    ApprovalRequestLifecycleState,
    ApprovalTargetBinding,
    ApprovalTargetKind,
    ConsoleApprovalChannel,
    SubsystemReadiness,
    UnavailableApprovalChannel,
    VoiceApprovalChannel,
    compute_parameters_fingerprint,
    evaluate_runtime_startup,
    get_process_approval_session_id,
    resolve_approval_channel,
)
from src.tools.skill_manager import SkillManager


_PROTECTED_REPO_RELATIVE_PATHS: tuple[str, ...] = (
    ".env",
    "data/memory_store.json",
    "data/file_editor_audit.jsonl",
    "data/experiences.db",
    "data/goals",
    "data/transactions",
    "jarvis_system.log",
    "prompts_history.txt",
)


def _snapshot_protected_paths() -> dict[str, tuple[bool, int, str]]:
    """Calcula `(exists, size_bytes, sha256_upper)` determinista sobre archivos/directorios reales protegidos."""
    base_dir = Path(settings.BASE_DIR).resolve()
    snap: dict[str, tuple[bool, int, str]] = {}
    for rel in _PROTECTED_REPO_RELATIVE_PATHS:
        target = (base_dir / rel).resolve()
        if not target.exists():
            snap[rel] = (False, 0, "")
            continue
        if target.is_file():
            raw = target.read_bytes()
            snap[rel] = (True, len(raw), hashlib.sha256(raw).hexdigest().upper())
            continue
        entries = sorted(p for p in target.rglob("*") if p.is_file())
        agg = hashlib.sha256()
        total_bytes = 0
        for item in entries:
            item_bytes = item.read_bytes()
            total_bytes += len(item_bytes)
            rel_item = item.relative_to(target).as_posix()
            item_digest = hashlib.sha256(item_bytes).hexdigest().upper()
            agg.update(f"{rel_item}:{len(item_bytes)}:{item_digest}\n".encode("utf-8"))
        snap[rel] = (True, total_bytes, agg.hexdigest().upper())
    return snap


class _FakeClock:
    """Reloj monotónico determinista controlable por los tests."""

    def __init__(self, initial: float = 1000.0) -> None:
        self._now = float(initial)
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> float:
        with self._lock:
            self._now += float(seconds)
            return self._now


class _CustomDeterministicChannel(ApprovalChannel):
    """Canal válido de prueba para ejercitar el contrato abstracto de `ApprovalChannel`."""

    def __init__(
        self,
        *,
        scripted_result: tuple[ApprovalDecisionStatus, str, bool] = (
            ApprovalDecisionStatus.APPROVED,
            "Aprobado en canal determinista.",
            False,
        ),
        raise_exc: BaseException | None = None,
        coordinator: ApprovalCoordinator | None = None,
        clock_fn=_FakeClock,
    ) -> None:
        clock_callable = clock_fn() if isinstance(clock_fn, type) else clock_fn
        super().__init__(coordinator=coordinator, clock_fn=clock_callable)
        self.scripted_result = scripted_result
        self.raise_exc = raise_exc
        self.received_requests: list[ApprovalRequest] = []

    @property
    def channel_name(self) -> str:
        return "custom_test"

    @property
    def is_interactive(self) -> bool:
        return True

    def _collect_human_response(
        self,
        request: ApprovalRequest,
        *,
        timeout_seconds: float,
    ) -> tuple[ApprovalDecisionStatus, str, bool]:
        self.received_requests.append(request)
        if self.raise_exc is not None:
            raise self.raise_exc
        if timeout_seconds <= 0.0:
            return ApprovalDecisionStatus.TIMEOUT, "Expirado.", False
        return self.scripted_result


def _make_sample_binding(
    *,
    plan_id: str = "plan-alpha",
    goal_id: str | None = "goal-alpha",
    target_hash: str = "a" * 64,
    task_ids: tuple[str, ...] = ("t1_export",),
    params: dict | None = None,
) -> ApprovalTargetBinding:
    fp = compute_parameters_fingerprint(params if params is not None else {"title": "Demo", "format": "md"})
    return ApprovalTargetBinding(
        target_kind=ApprovalTargetKind.N6_GOAL_TASKS,
        plan_id=plan_id,
        goal_id=goal_id,
        target_hash=target_hash,
        parameters_fingerprint=fp,
        task_ids=task_ids,
        execution_channel="n6_goal_supervisor",
        risk_level="sensitive_operation",
    )


def _make_sample_request(
    *,
    request_id: str = "req_sample_0001",
    prompt_nonce: str = "a1b2c3d4",
    binding: ApprovalTargetBinding | None = None,
    summary: str = "Exportar informe técnico",
    params: dict | None = None,
    created_at: float = 1000.0,
    ttl_seconds: float = 300.0,
    prompt_timeout_seconds: float | None = None,
) -> ApprovalRequest:
    eff_binding = binding or _make_sample_binding(params=params)
    preview = ApprovalItemPreview(
        item_id=(eff_binding.task_ids[0] if eff_binding.task_ids else "op-001"),
        title="Generar documento en disco",
        operation_name="document_export",
        risk_level="sensitive_operation",
        scope_detail=f"plan={eff_binding.plan_id}",
        redacted_params=str(params or {"title": "Demo"}),
    )
    return ApprovalRequest(
        request_id=request_id,
        prompt_nonce=prompt_nonce,
        binding=eff_binding,
        summary=summary,
        items=(preview,),
        created_at_monotonic=created_at,
        ttl_seconds=ttl_seconds,
        prompt_timeout_seconds=prompt_timeout_seconds,
    )


class ApprovalChannelN91TestCase(unittest.TestCase):
    """Valida `ApprovalChannel`, consola, voz, garantías criptográficas/ciclo de vida e integración N5/N6."""

    _class_baseline_snapshot: dict[str, tuple[bool, int, str]] = {}
    _temp_dir_existed_before: bool = False
    _temp_isolated_existed_before: bool = False

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        base_dir = Path(settings.BASE_DIR).resolve()
        cls._temp_dir_existed_before = (base_dir / "temp").exists()
        cls._temp_isolated_existed_before = (base_dir / "temp" / "jarvis_test_isolated").exists()
        cls._class_baseline_snapshot = _snapshot_protected_paths()

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            base_dir = Path(settings.BASE_DIR).resolve()
            temp_isolated = base_dir / "temp" / "jarvis_test_isolated"
            temp_root = base_dir / "temp"
            if not cls._temp_isolated_existed_before and temp_isolated.exists():
                try:
                    if not any(temp_isolated.iterdir()):
                        temp_isolated.rmdir()
                except OSError:
                    pass
            if not cls._temp_dir_existed_before and temp_root.exists():
                try:
                    if not any(temp_root.iterdir()):
                        temp_root.rmdir()
                except OSError:
                    pass
            final_snapshot = _snapshot_protected_paths()
            if final_snapshot != cls._class_baseline_snapshot:
                raise AssertionError(
                    "F05 violado: archivos protegidos alterados durante la ejecución de la suite.\n"
                    f"Antes: {cls._class_baseline_snapshot}\nDespués: {final_snapshot}"
                )
        finally:
            super().tearDownClass()

    def setUp(self) -> None:
        self._test_baseline_snapshot = _snapshot_protected_paths()
        self._ext_tmp = tempfile.TemporaryDirectory(prefix="jarvis_n91_approval_")
        self.ext_root = Path(self._ext_tmp.name).resolve()
        self.workspace_dir = self.ext_root / "workspace"
        self.backup_dir = self.ext_root / "backups"
        self.journal_dir = self.ext_root / "transactions"
        self.export_dir = self.ext_root / "exports"
        self.db_path = self.ext_root / "memory" / "experiences.db"
        self.audit_file = self.ext_root / "file_editor_audit.jsonl"
        self.isolated_log_file = self.ext_root / "isolated_jarvis_system.log"
        for d in (self.workspace_dir, self.backup_dir, self.export_dir):
            d.mkdir(parents=True, exist_ok=True)

        # Redirigimos temporalmente cualquier FileHandler de `JARVIS` que apunte fuera de `self.ext_root`
        # para garantizar 0 escrituras en `jarvis_system.log` incluso sin `JARVIS_ENV=test` ni `sitecustomize.py`.
        self._jarvis_logger = logging.getLogger("JARVIS")
        self._saved_logger_handlers = list(self._jarvis_logger.handlers)
        self._isolated_file_handler = logging.FileHandler(
            self.isolated_log_file, encoding="utf-8"
        )
        safe_handlers: list[logging.Handler] = []
        for h in self._saved_logger_handlers:
            if isinstance(h, logging.FileHandler):
                try:
                    Path(h.baseFilename).resolve().relative_to(self.ext_root)
                    safe_handlers.append(h)
                except ValueError:
                    continue
            else:
                safe_handlers.append(h)
        safe_handlers.append(self._isolated_file_handler)
        self._jarvis_logger.handlers = safe_handlers

        # Directorio aislado compatible tanto con ejecución standalone limpia como con `JARVIS_ENV=test`
        # (respetando `JARVIS_TEST_TEMP_ROOT` si un runner externo lo fijó).
        base_authorized = (Path(settings.BASE_DIR) / "temp" / "jarvis_test_isolated").resolve()
        configured_env_root = os.environ.get("JARVIS_TEST_TEMP_ROOT", "").strip()
        parent_isolated = base_authorized
        if configured_env_root:
            candidate_root = Path(configured_env_root).resolve()
            try:
                candidate_root.relative_to(base_authorized)
                parent_isolated = candidate_root
            except ValueError:
                parent_isolated = base_authorized

        self.repo_isolated_root = parent_isolated / f"n91_t3_{uuid.uuid4().hex[:10]}"
        self.repo_isolated_root.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        try:
            self._jarvis_logger.handlers = self._saved_logger_handlers
            try:
                self._isolated_file_handler.close()
            except Exception:
                pass
            shutil.rmtree(self.repo_isolated_root, ignore_errors=True)
            self._ext_tmp.cleanup()
        finally:
            after_snapshot = _snapshot_protected_paths()
            self.assertEqual(
                after_snapshot,
                self._test_baseline_snapshot,
                msg="F05: el test modificó archivos reales protegidos del repositorio.",
            )

    def _make_isolated_conversation_memory(
        self,
        name: str = "conv_memory.json",
        *,
        max_turns: int = 4,
    ) -> ConversationMemory:
        """Construye `ConversationMemory` con `storage_file` temporal explícito (seguro sin `JARVIS_ENV=test`)."""
        mem_dir = self.repo_isolated_root / "conversation_memory"
        mem_dir.mkdir(parents=True, exist_ok=True)
        return ConversationMemory(
            max_turns=max_turns,
            storage_file=str(mem_dir / name),
        )

    def _build_isolated_skill_manager_and_orchestrator(
        self,
    ) -> tuple[SkillManager, FileEditorSkill, ChainOrchestrator]:
        isolated_audit = AuditLogger(log_file=self.audit_file)
        isolated_backup = BackupManager(audit_logger=isolated_audit)
        fe = FileEditorSkill(
            authorized_roots=[self.workspace_dir, self.backup_dir],
            backup_dir=self.backup_dir,
            audit_logger=isolated_audit,
            backup_manager=isolated_backup,
        )
        doc_skill = DocumentExportSkill(allowed_roots=[self.export_dir])
        sm = SkillManager(
            core_skill_overrides={
                "file_editor": fe,
                "document_export": doc_skill,
                "system_time": TimeSkill(),
            }
        )
        tx_mgr = TransactionManager(fe, journal_dir=self.journal_dir)
        orch = ChainOrchestrator(
            file_editor=fe,
            skill_manager=sm,
            transaction_manager=tx_mgr,
            journal_dir=self.journal_dir,
        )
        return sm, fe, orch

    # ==================================================================
    # GRUPO A — CONTRATO DEL CANAL
    # ==================================================================

    def test_01_valid_channel_contract_and_invalid_response_type(self) -> None:
        clock = _FakeClock(500.0)
        coord = ApprovalCoordinator(clock_fn=clock)
        ch = _CustomDeterministicChannel(coordinator=coord, clock_fn=clock)
        self.assertEqual(ch.channel_name, "custom_test")
        self.assertTrue(ch.is_interactive)

        req = _make_sample_request(created_at=500.0, ttl_seconds=120.0)
        dec = ch.request_approval(req)
        self.assertTrue(dec.approved)
        self.assertEqual(dec.status, ApprovalDecisionStatus.APPROVED)
        self.assertEqual(dec.request_id, req.request_id)
        ok, _ = ch.consume_decision(dec, expected_binding=req.binding)
        self.assertTrue(ok)

        # Respuesta cruda con tipo no string en consola -> INVALID_REQUEST (approved=False).
        bad_console = ConsoleApprovalChannel(
            input_fn=lambda _p: 12345,  # type: ignore[return-value]
            output_fn=lambda _m: None,
            clock_fn=clock,
        )
        req_bad = _make_sample_request(request_id="req_bad_type_01", created_at=500.0)
        dec_bad = bad_console.request_approval(req_bad)
        self.assertFalse(dec_bad.approved)
        self.assertEqual(dec_bad.status, ApprovalDecisionStatus.INVALID_REQUEST)

    def test_02_missing_and_invalid_channels_fail_closed(self) -> None:
        now = time.monotonic()
        missing_ch = resolve_approval_channel(None)
        self.assertIsInstance(missing_ch, UnavailableApprovalChannel)
        self.assertFalse(missing_ch.is_interactive)
        req1 = _make_sample_request(request_id="req_missing_01", created_at=now)
        dec1 = missing_ch.request_approval(req1)
        self.assertFalse(dec1.approved)
        self.assertEqual(dec1.status, ApprovalDecisionStatus.CHANNEL_UNAVAILABLE)

        invalid_ch = resolve_approval_channel({"forged": True})
        self.assertIsInstance(invalid_ch, UnavailableApprovalChannel)
        req2 = _make_sample_request(request_id="req_invalid_ch_02", created_at=now)
        dec2 = invalid_ch.request_approval(req2)
        self.assertFalse(dec2.approved)
        self.assertEqual(dec2.status, ApprovalDecisionStatus.CHANNEL_UNAVAILABLE)

    def test_03_adv20_internal_channel_error_fails_closed_and_redacts_secrets(self) -> None:
        """Escenario #20: Error interno en el canal nunca aprueba ni filtra secretos."""
        clock = _FakeClock(1000.0)
        fake_ant_tok = "sk-ant-" + "syntheticTestToken123456"
        broken_custom = _CustomDeterministicChannel(
            raise_exc=RuntimeError(f"Fallo E/S con token {fake_ant_tok}"),
            clock_fn=clock,
        )
        req_a = _make_sample_request(request_id="req_err_custom_01", created_at=1000.0)
        dec_a = broken_custom.request_approval(req_a)
        self.assertFalse(dec_a.approved)
        self.assertEqual(dec_a.status, ApprovalDecisionStatus.CHANNEL_ERROR)
        self.assertNotIn(fake_ant_tok, dec_a.reason)
        self.assertIn("[REDACTED]", dec_a.reason)

        fake_kv_val = "SyntheticTestVal999"

        def _exploding_input(_prompt: str) -> str:
            raise OSError(f"Pipe roto leyendo stdin {'api' + '_key'}={fake_kv_val}")

        broken_console = ConsoleApprovalChannel(
            input_fn=_exploding_input,
            output_fn=lambda _m: None,
            clock_fn=clock,
        )
        req_b = _make_sample_request(request_id="req_err_console_02", created_at=1000.0)
        dec_b = broken_console.request_approval(req_b)
        self.assertFalse(dec_b.approved)
        self.assertEqual(dec_b.status, ApprovalDecisionStatus.CHANNEL_ERROR)
        self.assertNotIn(fake_kv_val, dec_b.reason)

    def test_04_decision_constructor_invariants_reject_inconsistent_flags(self) -> None:
        binding = _make_sample_binding()
        with self.assertRaises(ValueError):
            ApprovalDecision(
                decision_id="dec_forged_1",
                request_id="req_forged_1",
                status=ApprovalDecisionStatus.DENIED,
                approved=True,
                binding=binding,
                channel_name="console",
                decided_at_monotonic=10.0,
                expires_at_monotonic=20.0,
                verification_tag="f" * 64,
            )
        with self.assertRaises(ValueError):
            ApprovalDecision(
                decision_id="dec_forged_2",
                request_id="req_forged_2",
                status=ApprovalDecisionStatus.APPROVED,
                approved=False,
                binding=binding,
                channel_name="console",
                decided_at_monotonic=10.0,
                expires_at_monotonic=20.0,
                verification_tag="f" * 64,
            )
        with self.assertRaises(ValueError):
            ApprovalDecision(
                decision_id="dec_forged_3",
                request_id="req_forged_3",
                status=ApprovalDecisionStatus.APPROVED,
                approved=True,
                binding=binding,
                channel_name="console",
                decided_at_monotonic=10.0,
                expires_at_monotonic=20.0,
                verification_tag="",
            )

    # ==================================================================
    # GRUPO B — CONSOLA INTERACTIVA
    # ==================================================================

    def test_05_console_explicit_approval_nonce_check_and_secret_redaction(self) -> None:
        clock = _FakeClock(2000.0)
        printed: list[str] = []
        answers = iter(["aprobar 99aa88bb", "aprobar wrong999", "sí"])
        ch = ConsoleApprovalChannel(
            input_fn=lambda _p: next(answers),
            output_fn=printed.append,
            clock_fn=clock,
        )

        # Solicitud cuyos parámetros incluyen credenciales sintéticas que NO deben imprimirse en consola.
        fake_url_tok = "SyntheticQueryTok123"
        fake_bearer = "SyntheticBearer987654321"
        fake_proj_key = "sk-proj-" + "1234567890abcdefghijklmnop"
        goal = Goal(
            goal_id="goal-sec-01",
            raw_input=f"Exportar diagnóstico con {'tok' + 'en'}={fake_url_tok}",
            interpreted_summary=f"Exportar diagnóstico {'authori' + 'zation'}: Bearer {fake_bearer}",
            context=GoalContext(),
        )
        task = GoalTask(
            task_id="t_exp_sec",
            title="Exportar reporte",
            description="Escribe reporte",
            skill_name="document_export",
            skill_params={
                "title": "Reporte",
                "content": f"Clave {fake_proj_key}",
            },
            risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
            requires_approval=True,
        )
        plan = GoalPlan(plan_id="plan-sec-01", goal=goal, tasks=[task])
        req_n6 = ApprovalRequest.for_n6_tasks(plan, [task], clock_fn=clock)
        req_fixed_nonce = replace(req_n6, prompt_nonce="99aa88bb")

        dec_ok = ch.request_approval(req_fixed_nonce)
        self.assertTrue(dec_ok.approved)
        self.assertEqual(dec_ok.status, ApprovalDecisionStatus.APPROVED)
        rendered = "\n".join(printed)
        self.assertIn("plan-sec-01", rendered)
        self.assertIn("t_exp_sec", rendered)
        self.assertNotIn(fake_url_tok, rendered)
        self.assertNotIn(fake_bearer, rendered)
        self.assertNotIn(fake_proj_key, rendered)
        self.assertIn("[REDACTED]", rendered)

        # Código nonce perteneciente a otra solicitud -> rechazado como ambiguo/inválido.
        req_wrong_nonce = replace(
            ApprovalRequest.for_n6_tasks(plan, [task], clock_fn=clock),
            prompt_nonce="11223344",
        )
        dec_wrong_nonce = ch.request_approval(req_wrong_nonce)
        self.assertFalse(dec_wrong_nonce.approved)
        self.assertEqual(dec_wrong_nonce.status, ApprovalDecisionStatus.DENIED)
        self.assertTrue(dec_wrong_nonce.ambiguous_input)

        # Confirmación estándar 'sí'.
        req_std = ApprovalRequest.for_n6_tasks(plan, [task], clock_fn=clock)
        dec_std = ch.request_approval(req_std)
        self.assertTrue(dec_std.approved)

    def test_06_console_explicit_denial_and_cancellation(self) -> None:
        clock = _FakeClock(3000.0)
        answers = iter(["no", "rechazar", "cancelar", "abortar"])
        ch = ConsoleApprovalChannel(
            input_fn=lambda _p: next(answers),
            output_fn=lambda _m: None,
            clock_fn=clock,
        )
        for idx, expected_status in enumerate(
            (
                ApprovalDecisionStatus.DENIED,
                ApprovalDecisionStatus.DENIED,
                ApprovalDecisionStatus.CANCELLED,
                ApprovalDecisionStatus.CANCELLED,
            ),
            start=1,
        ):
            req = _make_sample_request(request_id=f"req_neg_{idx:03d}", created_at=3000.0)
            dec = ch.request_approval(req)
            self.assertFalse(dec.approved)
            self.assertEqual(dec.status, expected_status)

    def test_07_adv08_console_ambiguous_responses_denied(self) -> None:
        """Escenario #8: Respuestas ambiguas o condicionadas jamás aprueban."""
        clock = _FakeClock(4000.0)
        ambiguous_inputs = [
            "tal vez",
            "quizás",
            "ok",
            "dale",
            "1",
            "true",
            "sí pero solo la primera parte",
            "si?",
            "creo que sí",
            "por supuesto hazlo",
        ]
        it = iter(ambiguous_inputs)
        ch = ConsoleApprovalChannel(
            input_fn=lambda _p: next(it),
            output_fn=lambda _m: None,
            clock_fn=clock,
        )
        for idx, _sample in enumerate(ambiguous_inputs, start=1):
            req = _make_sample_request(request_id=f"req_ambig_{idx:03d}", created_at=4000.0)
            dec = ch.request_approval(req)
            self.assertFalse(dec.approved)
            self.assertEqual(dec.status, ApprovalDecisionStatus.DENIED)
            self.assertTrue(dec.ambiguous_input)

    def test_08_adv09_console_empty_or_null_input_never_approves(self) -> None:
        """Escenario #9: Entrada vacía, solo espacios o None nunca aprueba."""
        clock = _FakeClock(4500.0)
        empty_inputs = ["", "   ", "\t\n  ", None]
        it = iter(empty_inputs)
        ch = ConsoleApprovalChannel(
            input_fn=lambda _p: next(it),  # type: ignore[arg-type,return-value]
            output_fn=lambda _m: None,
            clock_fn=clock,
        )
        for idx in range(len(empty_inputs)):
            req = _make_sample_request(request_id=f"req_empty_{idx:03d}", created_at=4500.0)
            dec = ch.request_approval(req)
            self.assertFalse(dec.approved)
            self.assertEqual(dec.status, ApprovalDecisionStatus.NO_RESPONSE)

    def test_09_adv10_console_eof_and_keyboard_interrupt_fail_closed(self) -> None:
        """Escenario #10: EOFError y KeyboardInterrupt cancelan sin aprobar."""
        clock = _FakeClock(5000.0)
        for idx, exc_cls in enumerate((EOFError, KeyboardInterrupt), start=1):

            def _raising_in(_p: str, _cls=exc_cls) -> str:
                raise _cls()

            ch = ConsoleApprovalChannel(
                input_fn=_raising_in,
                output_fn=lambda _m: None,
                clock_fn=clock,
            )
            req = _make_sample_request(request_id=f"req_intr_{idx:03d}", created_at=5000.0)
            dec = ch.request_approval(req)
            self.assertFalse(dec.approved)
            self.assertEqual(dec.status, ApprovalDecisionStatus.CANCELLED)

    def test_10_adv11_15_console_timeout_and_late_response_discarded(self) -> None:
        """Escenarios #11 y #15: Timeout efectivo y descarte total de respuestas tardías."""
        release_blocker = threading.Event()
        call_counter = {"n": 0}

        def _slow_then_deny(_prompt: str) -> str:
            call_counter["n"] += 1
            if call_counter["n"] == 1:
                release_blocker.wait(timeout=2.0)
                return "sí"  # Respuesta tardía emitida después del timeout
            return "no"

        ch = ConsoleApprovalChannel(
            input_fn=_slow_then_deny,
            output_fn=lambda _m: None,
        )
        req_timeout = _make_sample_request(
            request_id="req_real_timeout_01",
            created_at=ch.coordinator.clock_fn(),
            ttl_seconds=30.0,
            prompt_timeout_seconds=0.05,
        )
        dec_timeout = ch.request_approval(req_timeout)
        self.assertFalse(dec_timeout.approved)
        self.assertEqual(dec_timeout.status, ApprovalDecisionStatus.TIMEOUT)

        # Liberamos el lector rezagado que devuelve "sí": ni aprueba req_timeout ni contamina la siguiente solicitud.
        release_blocker.set()
        late_attempt = ch.coordinator.resolve_request(
            req_timeout.request_id,
            status=ApprovalDecisionStatus.APPROVED,
            channel_name="console",
            reason="Intento tardío",
        )
        self.assertFalse(late_attempt.approved)
        self.assertEqual(late_attempt.status, ApprovalDecisionStatus.TIMEOUT)

        req_next = _make_sample_request(
            request_id="req_after_timeout_02",
            created_at=ch.coordinator.clock_fn(),
            ttl_seconds=30.0,
        )
        dec_next = ch.request_approval(req_next)
        self.assertFalse(dec_next.approved)
        self.assertEqual(dec_next.status, ApprovalDecisionStatus.DENIED)

        # También validamos timeout determinista mediante avance de reloj monotónico durante input_fn.
        clock = _FakeClock(6000.0)

        def _clock_advancing_input(_p: str) -> str:
            clock.advance(15.0)
            return "sí"

        ch_clock = ConsoleApprovalChannel(
            input_fn=_clock_advancing_input,
            output_fn=lambda _m: None,
            default_timeout_seconds=5.0,
            clock_fn=clock,
        )
        req_clock = _make_sample_request(
            request_id="req_clock_timeout_03",
            created_at=6000.0,
            ttl_seconds=60.0,
        )
        dec_clock = ch_clock.request_approval(req_clock)
        self.assertFalse(dec_clock.approved)
        self.assertEqual(dec_clock.status, ApprovalDecisionStatus.TIMEOUT)

    # ==================================================================
    # GRUPO C — CANAL DE VOZ
    # ==================================================================

    def test_11_adv12_voice_channel_never_approves_unauthenticated_stt(self) -> None:
        """Escenario #12: Canal de voz rechaza ausencia de canal fiable, STT 'sí', ambigüedad y timeout."""
        clock = _FakeClock(7000.0)
        notices: list[str] = []

        # 1. Sin transcript_provider -> CHANNEL_UNAVAILABLE.
        v_unavail = VoiceApprovalChannel(notify_fn=notices.append, clock_fn=clock)
        self.assertFalse(v_unavail.is_interactive)
        dec_u = v_unavail.request_approval(
            _make_sample_request(request_id="req_voice_u1", created_at=7000.0)
        )
        self.assertFalse(dec_u.approved)
        self.assertEqual(dec_u.status, ApprovalDecisionStatus.CHANNEL_UNAVAILABLE)
        self.assertEqual(len(notices), 1)

        # 2. Con transcripción STT que literalmente dice "sí" o "aprobar" -> DENIED (no autenticado).
        for idx, phrase in enumerate(("sí", "aprobar", "sí, adelante jarvis"), start=1):
            v_stt = VoiceApprovalChannel(
                transcript_provider=lambda _txt=phrase: _txt,
                clock_fn=clock,
            )
            dec_stt = v_stt.request_approval(
                _make_sample_request(request_id=f"req_voice_stt_{idx}", created_at=7000.0)
            )
            self.assertFalse(dec_stt.approved)
            self.assertEqual(dec_stt.status, ApprovalDecisionStatus.DENIED)
            self.assertTrue(dec_stt.ambiguous_input)

        # 3. Silencio en STT -> NO_RESPONSE.
        v_silence = VoiceApprovalChannel(transcript_provider=lambda: "  ", clock_fn=clock)
        dec_sil = v_silence.request_approval(
            _make_sample_request(request_id="req_voice_sil", created_at=7000.0)
        )
        self.assertFalse(dec_sil.approved)
        self.assertEqual(dec_sil.status, ApprovalDecisionStatus.NO_RESPONSE)

        # 4. Timeout durante captura STT -> TIMEOUT.
        def _slow_stt() -> str:
            clock.advance(25.0)
            return "sí"

        v_slow = VoiceApprovalChannel(transcript_provider=_slow_stt, clock_fn=clock)
        dec_slow = v_slow.request_approval(
            _make_sample_request(
                request_id="req_voice_to",
                created_at=7000.0,
                ttl_seconds=60.0,
                prompt_timeout_seconds=5.0,
            )
        )
        self.assertFalse(dec_slow.approved)
        self.assertEqual(dec_slow.status, ApprovalDecisionStatus.TIMEOUT)

    # ==================================================================
    # GRUPO D — SEGURIDAD ADVERSARIAL (VINCULACIÓN, TTL, REPLAY, TOCTOU)
    # ==================================================================

    def test_12_adv01_affirmative_response_without_active_request(self) -> None:
        """Escenario #1: Respuesta afirmativa sin solicitud activa falla cerrado."""
        clock = _FakeClock(8000.0)
        coord = ApprovalCoordinator(clock_fn=clock)
        orphan_dec = coord.resolve_request(
            "req_never_registered_999",
            status=ApprovalDecisionStatus.APPROVED,
            channel_name="console",
            reason="Respuesta inyectada sin prompt",
        )
        self.assertFalse(orphan_dec.approved)
        self.assertEqual(orphan_dec.status, ApprovalDecisionStatus.INVALID_REQUEST)
        ok, _ = coord.validate_and_consume(orphan_dec, expected_binding=_make_sample_binding())
        self.assertFalse(ok)

    def test_13_adv02_03_04_binding_rejects_other_plan_other_task_and_modified_params(self) -> None:
        """Escenarios #2, #3 y #4: Una aprobación no sirve para otro plan, otra tarea ni otros parámetros."""
        clock = _FakeClock(9000.0)
        ch = ConsoleApprovalChannel(
            input_fn=lambda _p: "sí",
            output_fn=lambda _m: None,
            clock_fn=clock,
        )

        # #2: Otro plan
        req_p = _make_sample_request(
            request_id="req_bind_plan_01",
            binding=_make_sample_binding(plan_id="plan-A"),
            created_at=9000.0,
        )
        dec_p = ch.request_approval(req_p)
        self.assertTrue(dec_p.approved)
        ok_other_plan, reason_p = ch.consume_decision(
            dec_p,
            expected_binding=_make_sample_binding(plan_id="plan-B"),
        )
        self.assertFalse(ok_other_plan)
        self.assertIn("otro plan", reason_p.lower())
        # Incluso si después intentan usarla en el plan original, quedó revocada tras el intento inválido.
        ok_retry_p, _ = ch.consume_decision(dec_p, expected_binding=req_p.binding)
        self.assertFalse(ok_retry_p)

        # #3: Otra tarea
        req_t = _make_sample_request(
            request_id="req_bind_task_02",
            binding=_make_sample_binding(task_ids=("task-1",)),
            created_at=9000.0,
        )
        dec_t = ch.request_approval(req_t)
        ok_other_task, reason_t = ch.consume_decision(
            dec_t,
            expected_binding=_make_sample_binding(task_ids=("task-2",)),
        )
        self.assertFalse(ok_other_task)
        self.assertIn("task_ids", reason_t)

        # #4: Parámetros modificados
        req_m = _make_sample_request(
            request_id="req_bind_param_03",
            binding=_make_sample_binding(params={"title": "Seguro", "format": "md"}),
            created_at=9000.0,
        )
        dec_m = ch.request_approval(req_m)
        ok_mod_params, reason_m = ch.consume_decision(
            dec_m,
            expected_binding=_make_sample_binding(params={"title": "Alterado", "format": "docx"}),
        )
        self.assertFalse(ok_mod_params)
        self.assertIn("parámetros", reason_m.lower())

    def test_14_adv05_06_07_single_use_replay_ttl_expiration_and_revocation(self) -> None:
        """Escenarios #5, #6 y #7: Consumo único atómico, expiración TTL sin prórroga y revocación."""
        clock = _FakeClock(10000.0)
        with patch.object(settings, "CHAIN_APPROVAL_TTL_SECONDS", 120):
            ch = ConsoleApprovalChannel(
                input_fn=lambda _p: "aprobar",
                output_fn=lambda _m: None,
                clock_fn=clock,
            )

            # #5: Consumo único atómico bajo contienda multihilo (8 hilos simultáneos -> exacto 1 True).
            req_single = ApprovalRequest(
                request_id="req_single_use_01",
                prompt_nonce="aa11bb22",
                binding=_make_sample_binding(plan_id="plan-single"),
                summary="Prueba concurrencia consumo único",
                created_at_monotonic=clock(),
            )
            self.assertEqual(req_single.ttl_seconds, 120.0)
            dec_single = ch.request_approval(req_single)
            self.assertTrue(dec_single.approved)

            barrier = threading.Barrier(8)
            outcomes: list[bool] = []
            out_lock = threading.Lock()

            def _try_consume() -> None:
                barrier.wait(timeout=5.0)
                ok, _ = ch.consume_decision(dec_single, expected_binding=req_single.binding)
                with out_lock:
                    outcomes.append(ok)

            workers = [threading.Thread(target=_try_consume) for _ in range(8)]
            for w in workers:
                w.start()
            for w in workers:
                w.join(timeout=5.0)
            self.assertEqual(outcomes.count(True), 1)
            self.assertEqual(outcomes.count(False), 7)

            # #6: Expiración estricta del TTL sin extensión automática por reintentos.
            req_ttl = ApprovalRequest(
                request_id="req_ttl_exp_02",
                prompt_nonce="cc33dd44",
                binding=_make_sample_binding(plan_id="plan-ttl"),
                summary="Prueba expiración TTL",
                created_at_monotonic=clock(),
            )
            dec_ttl = ch.request_approval(req_ttl)
            self.assertTrue(dec_ttl.approved)
            clock.advance(120.5)
            ok_exp_1, reason_exp_1 = ch.consume_decision(dec_ttl, expected_binding=req_ttl.binding)
            self.assertFalse(ok_exp_1)
            self.assertIn("expiró", reason_exp_1.lower())
            # Segundo reintento tampoco extiende ni revive el TTL.
            ok_exp_2, _ = ch.consume_decision(dec_ttl, expected_binding=req_ttl.binding)
            self.assertFalse(ok_exp_2)

            # #7: Revocación individual y revocación por plan.
            req_rev = ApprovalRequest(
                request_id="req_revoke_03",
                prompt_nonce="ee55ff66",
                binding=_make_sample_binding(plan_id="plan-revoke"),
                summary="Prueba revocación",
                created_at_monotonic=clock(),
            )
            dec_rev = ch.request_approval(req_rev)
            self.assertTrue(dec_rev.approved)
            self.assertTrue(ch.revoke_decision(dec_rev.decision_id, reason="Revocada por usuario."))
            ok_rev, reason_rev = ch.consume_decision(dec_rev, expected_binding=req_rev.binding)
            self.assertFalse(ok_rev)
            self.assertIn("revocada", reason_rev.lower())

            req_plan_rev = ApprovalRequest(
                request_id="req_plan_revoke_04",
                prompt_nonce="77889900",
                binding=_make_sample_binding(plan_id="plan-batch-rev"),
                summary="Prueba revocación por plan",
                created_at_monotonic=clock(),
            )
            dec_plan_rev = ch.request_approval(req_plan_rev)
            self.assertEqual(ch.revoke_plan_decisions("plan-batch-rev"), 1)
            ok_plan_rev, _ = ch.consume_decision(
                dec_plan_rev, expected_binding=req_plan_rev.binding
            )
            self.assertFalse(ok_plan_rev)

    def test_15_adv13_14_concurrent_requests_isolation_and_duplicate_responses(self) -> None:
        """Escenarios #13 y #14: Aislamiento de solicitudes simultáneas y rechazo de respuestas duplicadas."""
        clock = _FakeClock(15000.0)
        coord = ApprovalCoordinator(clock_fn=clock)

        req_a = _make_sample_request(
            request_id="req_conc_A01",
            binding=_make_sample_binding(plan_id="plan-conc-A"),
            created_at=15000.0,
        )
        req_b = _make_sample_request(
            request_id="req_conc_B02",
            binding=_make_sample_binding(plan_id="plan-conc-B"),
            created_at=15000.0,
        )
        req_c = _make_sample_request(
            request_id="req_conc_C03",
            binding=_make_sample_binding(plan_id="plan-conc-C"),
            created_at=15000.0,
        )

        self.assertTrue(coord.open_request(req_a, channel_name="console")[0])
        self.assertTrue(coord.open_request(req_b, channel_name="console")[0])
        self.assertTrue(coord.open_request(req_c, channel_name="console")[0])

        # Cancelar A NO afecta a B ni a C.
        self.assertTrue(coord.cancel_request(req_a.request_id))
        self.assertEqual(
            coord.get_request_state(req_a.request_id), ApprovalRequestLifecycleState.CANCELLED
        )
        self.assertEqual(
            coord.get_request_state(req_b.request_id), ApprovalRequestLifecycleState.PENDING
        )

        dec_a_after_cancel = coord.resolve_request(
            req_a.request_id,
            status=ApprovalDecisionStatus.APPROVED,
            channel_name="console",
        )
        self.assertFalse(dec_a_after_cancel.approved)
        self.assertEqual(dec_a_after_cancel.status, ApprovalDecisionStatus.CANCELLED)

        dec_b = coord.resolve_request(
            req_b.request_id,
            status=ApprovalDecisionStatus.APPROVED,
            channel_name="console",
        )
        self.assertTrue(dec_b.approved)

        # #14: Respuesta duplicada sobre req_b ya decidida -> INVALID_REQUEST (approved=False).
        dup_b = coord.resolve_request(
            req_b.request_id,
            status=ApprovalDecisionStatus.APPROVED,
            channel_name="console",
        )
        self.assertFalse(dup_b.approved)
        self.assertEqual(dup_b.status, ApprovalDecisionStatus.INVALID_REQUEST)

        # La decisión de B NO puede satisfacer el consumo de C.
        cross_ok, _ = coord.validate_and_consume(dec_b, expected_binding=req_c.binding)
        self.assertFalse(cross_ok)

        # C sigue pendiente e independiente y puede aprobarse y consumirse por su cuenta.
        dec_c = coord.resolve_request(
            req_c.request_id,
            status=ApprovalDecisionStatus.APPROVED,
            channel_name="console",
        )
        self.assertTrue(dec_c.approved)
        ok_c, _ = coord.validate_and_consume(dec_c, expected_binding=req_c.binding)
        self.assertTrue(ok_c)

    def test_16_adv17_18_19_tampered_identifiers_hashes_and_metadata_rejected(self) -> None:
        """Escenarios #17, #18 y #19: Manipulación de IDs, hashes o metadatos de aprobación falla cerrado."""
        clock = _FakeClock(20000.0)
        ch = ConsoleApprovalChannel(
            input_fn=lambda _p: "sí",
            output_fn=lambda _m: None,
            clock_fn=clock,
        )

        # #17: Solicitudes con IDs malformados o con espacios/control chars se rechazan antes de preguntar.
        bad_id_req = _make_sample_request(request_id="req bad\nid", created_at=20000.0)
        bad_id_dec = ch.request_approval(bad_id_req)
        self.assertFalse(bad_id_dec.approved)
        self.assertEqual(bad_id_dec.status, ApprovalDecisionStatus.INVALID_REQUEST)

        # #18: Solicitudes con target_hash o parameters_fingerprint corruptos se rechazan.
        bad_hash_bind = ApprovalTargetBinding(
            target_kind=ApprovalTargetKind.N6_GOAL_TASKS,
            plan_id="plan-h",
            target_hash="short_hash",
            parameters_fingerprint="not_sha256",
            task_ids=("t1",),
        )
        bad_hash_req = _make_sample_request(
            request_id="req_bad_hash_01",
            binding=bad_hash_bind,
            created_at=20000.0,
        )
        bad_hash_dec = ch.request_approval(bad_hash_req)
        self.assertFalse(bad_hash_dec.approved)
        self.assertEqual(bad_hash_dec.status, ApprovalDecisionStatus.INVALID_REQUEST)

        # #19: Manipulación post-emisión de metadatos de una decisión legítima (TTL extendido, tag, canal o coordinador distinto).
        legit_req = _make_sample_request(request_id="req_tamper_meta_01", created_at=20000.0)
        legit_dec = ch.request_approval(legit_req)
        self.assertTrue(legit_dec.approved)

        # Intento de usar la decisión válida en OTRO coordinador distinto -> rechazado.
        foreign_coord = ApprovalCoordinator(clock_fn=clock)
        ok_foreign, _ = foreign_coord.validate_and_consume(
            legit_dec, expected_binding=legit_req.binding
        )
        self.assertFalse(ok_foreign)

        # Intento de extender artificialmente expires_at_monotonic sobre copia de la decisión -> revoca el registro.
        tampered_ttl_dec = replace(
            legit_dec, expires_at_monotonic=legit_dec.expires_at_monotonic + 9999.0
        )
        ok_tampered, reason_tampered = ch.consume_decision(
            tampered_ttl_dec, expected_binding=legit_req.binding
        )
        self.assertFalse(ok_tampered)
        self.assertIn("manipulados", reason_tampered.lower())
        # El intento de manipulación revocó permanentemente también la decisión original.
        ok_orig_after_tamper, _ = ch.consume_decision(legit_dec, expected_binding=legit_req.binding)
        self.assertFalse(ok_orig_after_tamper)

        # Intento de reemplazar el binding manteniendo el resto de campos -> falla firma HMAC interna.
        req2 = _make_sample_request(request_id="req_tamper_hmac_02", created_at=20000.0)
        dec2 = ch.request_approval(req2)
        other_bind = _make_sample_binding(plan_id="plan-hijack", target_hash="b" * 64)
        forged_bind_dec = replace(dec2, binding=other_bind)
        ok_hmac, reason_hmac = ch.consume_decision(forged_bind_dec, expected_binding=other_bind)
        self.assertFalse(ok_hmac)
        self.assertIn("firma interna", reason_hmac.lower())

    # ==================================================================
    # GRUPO E — INTEGRACIÓN N5, N6, READINESS, PRIVACIDAD Y TOCTOU (#16)
    # ==================================================================

    def test_17_n6_and_n5_governed_flow_requires_both_gates_and_applies_change(self) -> None:
        sm, _fe, orch = self._build_isolated_skill_manager_and_orchestrator()
        game_cfg_dir = self.workspace_dir / "NovaGame" / "Config"
        game_cfg_dir.mkdir(parents=True, exist_ok=True)
        ini_file = game_cfg_dir / "GameUserSettings.ini"
        ini_file.write_text(
            "[ScalabilityGroups]\nsg.ShadowQuality=3\nsg.EffectsQuality=3\n",
            encoding="utf-8",
        )

        prompts_seen: list[str] = []

        def _approve_both(prompt: str) -> str:
            prompts_seen.append(prompt)
            return "sí"

        console_out: list[str] = []
        channel = ConsoleApprovalChannel(input_fn=_approve_both, output_fn=console_out.append)
        ge = GoalEngine(
            skill_manager=sm,
            chain_orchestrator=orch,
            goal_store=EphemeralGoalStore(),
            approval_channel=channel,
            use_ai=False,
        )
        goal = Goal(
            goal_id="goal-n5n6-ok",
            raw_input="Optimizar configuración gráfica de NovaGame",
            interpreted_summary="Reducir sombras en NovaGame",
            context=GoalContext(target_app="NovaGame"),
            status=GoalStatus.PLANNED,
        )
        task = GoalTask(
            task_id="t_edit_ini",
            title="Aplicar optimización en GameUserSettings.ini",
            description="Edita INI mediante ChainOrchestrator N5",
            skill_name="file_editor",
            skill_params={"action": "update_key", "file_path": str(ini_file)},
            risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
            requires_approval=True,
            metadata={"modifies_files": True, "target_app": "NovaGame", "file_path": str(ini_file)},
        )
        plan = GoalPlan(plan_id="plan-n5n6-ok", goal=goal, tasks=[task])

        res = ge.execute_plan(plan, enable_replan=False)
        self.assertEqual(res.final_status, GoalStatus.COMPLETED)
        # Se recogieron 2 decisiones explícitas independientes: compuerta N6 + compuerta gobernada N5.
        self.assertEqual(len(prompts_seen), 2)
        self.assertIn("sg.ShadowQuality=1", ini_file.read_text(encoding="utf-8"))

    def test_18_positive_channel_decision_never_bypasses_n5_policy_readiness_or_private_mode(self) -> None:
        sm, _fe, orch = self._build_isolated_skill_manager_and_orchestrator()
        game_cfg_dir = self.workspace_dir / "ShieldGame" / "Config"
        game_cfg_dir.mkdir(parents=True, exist_ok=True)
        ini_file = game_cfg_dir / "GameUserSettings.ini"
        original_content = "[ScalabilityGroups]\nsg.ShadowQuality=3\n"
        ini_file.write_text(original_content, encoding="utf-8")

        # 18.A: N6 recibe 'sí', pero el usuario responde 'no' en la compuerta final de N5 -> rechazado.
        step_answers = iter(["sí", "no"])
        ch_n5_deny = ConsoleApprovalChannel(
            input_fn=lambda _p: next(step_answers),
            output_fn=lambda _m: None,
        )
        ge_a = GoalEngine(
            skill_manager=sm,
            chain_orchestrator=orch,
            goal_store=EphemeralGoalStore(),
            approval_channel=ch_n5_deny,
            use_ai=False,
        )
        plan_a = GoalPlan(
            plan_id="plan-n5-deny",
            goal=Goal(
                goal_id="g-n5-deny",
                raw_input="Optimizar ShieldGame",
                interpreted_summary="Optimizar ShieldGame",
                context=GoalContext(target_app="ShieldGame"),
                status=GoalStatus.PLANNED,
            ),
            tasks=[
                GoalTask(
                    task_id="t_chain_a",
                    title="Editar INI",
                    description="Edita INI",
                    skill_name="file_editor",
                    skill_params={"action": "update_key", "file_path": str(ini_file)},
                    risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
                    requires_approval=True,
                    metadata={"modifies_files": True, "target_app": "ShieldGame", "file_path": str(ini_file)},
                )
            ],
        )
        res_a = ge_a.execute_plan(plan_a, enable_replan=False)
        self.assertEqual(res_a.final_status, GoalStatus.FAILED)
        self.assertEqual(ini_file.read_text(encoding="utf-8"), original_content)

        # 18.B: Archivo fuera de raíces autorizadas y rechazo explícito de PolicyEngine fallan aunque el canal apruebe todo.
        outside_file = self.ext_root / "untrusted_outside.ini"
        outside_file.write_text(original_content, encoding="utf-8")
        ch_always_yes = ConsoleApprovalChannel(
            input_fn=lambda _p: "sí",
            output_fn=lambda _m: None,
        )
        ge_b = GoalEngine(
            skill_manager=sm,
            chain_orchestrator=orch,
            goal_store=EphemeralGoalStore(),
            approval_channel=ch_always_yes,
            use_ai=False,
        )
        plan_b = GoalPlan(
            plan_id="plan-policy-reject",
            goal=Goal(
                goal_id="g-pol-rej",
                raw_input="Editar archivo externo",
                interpreted_summary="Editar fuera de sandbox",
                context=GoalContext(target_app="OutsideApp"),
                status=GoalStatus.PLANNED,
            ),
            tasks=[
                GoalTask(
                    task_id="t_outside",
                    title="Editar fuera de raíz",
                    description="Intenta tocar fuera de workspace",
                    skill_name="file_editor",
                    skill_params={"action": "update_key", "file_path": str(outside_file)},
                    risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
                    requires_approval=True,
                    metadata={"modifies_files": True, "target_app": "OutsideApp", "file_path": str(outside_file)},
                )
            ],
        )
        res_b = ge_b.execute_plan(plan_b, enable_replan=False)
        self.assertEqual(res_b.final_status, GoalStatus.FAILED)
        self.assertEqual(outside_file.read_text(encoding="utf-8"), original_content)

        # Rechazo directo de PolicyEngine sobre un juego existente aunque el usuario diga "sí".
        ini_file.write_text(original_content, encoding="utf-8")
        plan_b2 = GoalPlan(
            plan_id="plan-policy-engine-veto",
            goal=Goal(
                goal_id="g-pol-veto",
                raw_input="Optimizar ShieldGame con veto de política",
                interpreted_summary="Optimizar ShieldGame",
                context=GoalContext(target_app="ShieldGame"),
                status=GoalStatus.PLANNED,
            ),
            tasks=[
                GoalTask(
                    task_id="t_veto",
                    title="Editar bajo veto PolicyEngine",
                    description="PolicyEngine rechaza el ChangePlan",
                    skill_name="file_editor",
                    skill_params={"action": "update_key", "file_path": str(ini_file)},
                    risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
                    requires_approval=True,
                    metadata={"modifies_files": True, "target_app": "ShieldGame", "file_path": str(ini_file)},
                )
            ],
        )
        with patch.object(
            orch.policy_engine,
            "validate_plan",
            side_effect=PolicyValidationError("Clave bloqueada por PolicyEngine N5"),
        ):
            res_b2 = ge_b.execute_plan(plan_b2, enable_replan=False)
        self.assertEqual(res_b2.final_status, GoalStatus.FAILED)
        self.assertEqual(ini_file.read_text(encoding="utf-8"), original_content)

        # 18.C: N5 BLOCKED en RuntimeReadiness -> aunque ApprovalChannel devuelva APPROVED, no se ejecuta mutación.
        blocked_journal = self.ext_root / "blocked_journal"
        blocked_journal.mkdir(parents=True, exist_ok=True)
        (blocked_journal / "tx_corrupt_n91_t3.wal.jsonl").write_text(
            "{corrupt_json_journal_entry\n", encoding="utf-8"
        )
        bm_blocked = BrainManager(
            initial_mode="AUTO",
            skill_manager=sm,
            memory=self._make_isolated_conversation_memory("conv_mem_18_blocked.json"),
            lazy_init=True,
        )
        startup_blk = evaluate_runtime_startup(
            input_mode="TEXT",
            journal_dir=blocked_journal,
            db_path=self.db_path,
            brain_manager=bm_blocked,
        )
        self.assertEqual(startup_blk.readiness.n5_status, SubsystemReadiness.BLOCKED)
        self.assertFalse(startup_blk.readiness.allow_mutable_operations)

        ge_blk = GoalEngine(
            skill_manager=sm,
            brain_manager=bm_blocked,
            chain_orchestrator=orch,
            goal_store=EphemeralGoalStore(),
            approval_channel=ch_always_yes,
            mutable_allowed_fn=lambda: (
                startup_blk.readiness.allow_mutable_operations,
                startup_blk.readiness.mutation_block_reason(),
            ),
            use_ai=False,
        )
        plan_blk = GoalPlan(
            plan_id="plan-readiness-blk",
            goal=Goal(
                goal_id="g-blk",
                raw_input="Exportar documento con N5 BLOCKED",
                interpreted_summary="Exportar documento",
                context=GoalContext(),
                status=GoalStatus.PLANNED,
            ),
            tasks=[
                GoalTask(
                    task_id="t_doc_blk",
                    title="Exportar",
                    description="Exporta markdown",
                    skill_name="document_export",
                    skill_params={
                        "title": "Bloqueado",
                        "content": "No debe escribirse",
                        "output_path": str(self.export_dir / "bloqueado.md"),
                    },
                    risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
                    requires_approval=True,
                )
            ],
        )
        res_blk = ge_blk.execute_plan(plan_blk, enable_replan=False)
        self.assertEqual(res_blk.final_status, GoalStatus.FAILED)
        self.assertEqual(list(self.export_dir.glob("*")), [])

        # 18.D: Modo privado activo bloquea escrituras persistentes en disco incluso con ApprovalChannel afirmativo.
        ge_priv = GoalEngine(
            skill_manager=sm,
            chain_orchestrator=orch,
            goal_store=EphemeralGoalStore(),
            approval_channel=ch_always_yes,
            use_ai=False,
        )
        ge_priv.set_private_mode(enabled=True, allow_history=False)
        sm.set_private_mode(True)
        try:
            plan_priv = GoalPlan(
                plan_id="plan-priv-block",
                goal=Goal(
                    goal_id="g-priv",
                    raw_input="Editar INI en privado",
                    interpreted_summary="Editar INI",
                    context=GoalContext(target_app="ShieldGame"),
                    status=GoalStatus.PLANNED,
                ),
                tasks=[
                    GoalTask(
                        task_id="t_chain_priv",
                        title="Editar INI privado",
                        description="No debe tocar disco",
                        skill_name="file_editor",
                        skill_params={"action": "update_key", "file_path": str(ini_file)},
                        risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
                        requires_approval=True,
                        metadata={"modifies_files": True, "target_app": "ShieldGame", "file_path": str(ini_file)},
                    )
                ],
            )
            res_priv = ge_priv.execute_plan(plan_priv, enable_replan=False)
            self.assertEqual(res_priv.final_status, GoalStatus.FAILED)
            self.assertEqual(ini_file.read_text(encoding="utf-8"), original_content)
        finally:
            sm.set_private_mode(False)

    def test_19_adv16_post_prompt_plan_tampering_and_invalid_plans_fail_closed(self) -> None:
        """Escenario #16 + planes/aprobaciones inválidos: alteración TOCTOU tras mostrar el prompt aborta."""
        sm, _fe, orch = self._build_isolated_skill_manager_and_orchestrator()

        # 19.A: TOCTOU en N6 — el plan se modifica mientras el usuario responde "sí" en consola.
        target_plan_holder: dict[str, GoalPlan] = {}

        def _tamper_n6_during_prompt(_prompt: str) -> str:
            pl = target_plan_holder["plan"]
            pl.tasks[0].skill_params["content"] = "CONTENIDO INYECTADO POST-PROMPT"
            return "sí"

        ch_toctou_n6 = ConsoleApprovalChannel(
            input_fn=_tamper_n6_during_prompt,
            output_fn=lambda _m: None,
        )
        ge = GoalEngine(
            skill_manager=sm,
            chain_orchestrator=orch,
            goal_store=EphemeralGoalStore(),
            approval_channel=ch_toctou_n6,
            use_ai=False,
        )
        plan_n6 = GoalPlan(
            plan_id="plan-toctou-n6",
            goal=Goal(
                goal_id="g-toctou-n6",
                raw_input="Exportar resumen",
                interpreted_summary="Exportar resumen",
                context=GoalContext(),
                status=GoalStatus.PLANNED,
            ),
            tasks=[
                GoalTask(
                    task_id="t_doc_toctou",
                    title="Exportar resumen",
                    description="Exporta archivo",
                    skill_name="document_export",
                    skill_params={
                        "title": "Original",
                        "content": "Texto original",
                        "output_path": str(self.export_dir / "toctou.md"),
                    },
                    risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
                    requires_approval=True,
                )
            ],
        )
        target_plan_holder["plan"] = plan_n6
        with self.assertRaises(GoalAuthorizationError):
            ge.execute_plan(plan_n6, enable_replan=False)
        self.assertEqual(list(self.export_dir.glob("*")), [])

        # 19.B: TOCTOU en N5 — ChangePlan alterado durante el prompt de authorize_plan_interactively.
        toctou_dir = self.workspace_dir / "ToctouGame" / "Config"
        toctou_dir.mkdir(parents=True, exist_ok=True)
        cfg_file = toctou_dir / "GameUserSettings.ini"
        cfg_file.write_text("[ScalabilityGroups]\nsg.ShadowQuality=3\n", encoding="utf-8")
        prep_n5 = orch.prepare_interactive_optimization("ToctouGame", file_path=str(cfg_file))
        cplan = prep_n5["plan"]
        sim = prep_n5["simulation"]

        def _tamper_n5_during_prompt(_prompt: str) -> str:
            cplan.operations[0].proposed_value = "0"
            return "sí"

        ch_toctou_n5 = ConsoleApprovalChannel(
            input_fn=_tamper_n5_during_prompt,
            output_fn=lambda _m: None,
        )
        with self.assertRaises(ApprovalBindingError):
            orch.authorize_plan_interactively(
                cplan,
                approval_hash=sim["approval_hash"],
                approval_channel=ch_toctou_n5,
            )
        self.assertEqual(
            cfg_file.read_text(encoding="utf-8"),
            "[ScalabilityGroups]\nsg.ShadowQuality=3\n",
        )

        # 19.C: Plan N6 restaurado con aprobación forjada sin vínculo válido (preservación F01).
        raw_forged = plan_n6.to_dict()
        raw_forged["tasks"][0]["skill_params"] = {"title": "Original", "content": "Texto original"}
        clean_plan = GoalPlan(
            plan_id="plan-forged-check",
            goal=plan_n6.goal,
            tasks=[
                GoalTask(
                    task_id="t_forged",
                    title="Exportar",
                    description="Exportar",
                    skill_name="document_export",
                    skill_params={
                        "title": "Forjado",
                        "content": "No debe crearse",
                        "output_path": str(self.export_dir / "forged.md"),
                    },
                    risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
                    requires_approval=True,
                )
            ],
        )
        d_forged = clean_plan.to_dict()
        d_forged["approval_bound_hash"] = None
        d_forged["tasks"][0]["status"] = TaskStatus.APPROVED.value
        d_forged["tasks"][0]["approval_granted"] = True
        d_forged["tasks"][0]["approval_hash"] = "forged_hash_value_1234567890"
        with self.assertRaises(GoalPersistenceError):
            GoalPlan.from_dict(d_forged)
        # Si alguien muta los atributos en memoria para simular corrupción, execute_plan lanza GoalAuthorizationError.
        clean_plan.tasks[0].approval_granted = True
        clean_plan.tasks[0].approval_hash = "forged_hash_value_1234567890"
        with self.assertRaises(GoalAuthorizationError):
            ge.execute_plan(clean_plan, strict_approval=False, enable_replan=False)
        self.assertEqual(list(self.export_dir.glob("*")), [])

    def test_20_console_session_e2e_voice_denial_and_clean_subprocess_lazy_imports(self) -> None:
        sm, _fe, orch = self._build_isolated_skill_manager_and_orchestrator()
        game_dir = self.workspace_dir / "OrbitGame" / "Config"
        game_dir.mkdir(parents=True, exist_ok=True)
        cfg = game_dir / "GameUserSettings.ini"
        cfg.write_text("[ScalabilityGroups]\nsg.ShadowQuality=3\n", encoding="utf-8")

        bm = BrainManager(
            initial_mode="AUTO",
            skill_manager=sm,
            memory=self._make_isolated_conversation_memory("conv_mem_20_console.json"),
            lazy_init=True,
        )
        outputs: list[str] = []
        # En /optimizar: 's' selecciona todas las operaciones y 'tal vez' (respuesta ambigua en ApprovalChannel) es rechazada!
        # Luego en un segundo /optimizar: 's' + 'aprobar' aplica el cambio gobernado por N5.
        script = iter(
            [
                "/optimizar OrbitGame",
                "s",
                "tal vez",
                "/optimizar OrbitGame",
                "s",
                "aprobar",
                "salir",
            ]
        )
        jarvis_main.run_console_session(
            bm,
            enable_tts=False,
            input_fn=lambda _p: next(script),
            output_fn=outputs.append,
            orchestrator=orch,
            journal_dir=self.journal_dir,
            db_path=self.db_path,
        )

        joined = "\n".join(outputs)
        self.assertIsInstance(bm.approval_channel, ConsoleApprovalChannel)
        # Primer intento ambiguo ("tal vez") fue bloqueado por ConsoleApprovalChannel + N5.
        self.assertIn("protegió el archivo", joined)
        # Segundo intento con confirmación explícita ("aprobar") completó N5.
        self.assertIn("[ChainOrchestrator: COMPLETED]", joined)
        self.assertIn("sg.ShadowQuality=1", cfg.read_text(encoding="utf-8"))

        # Verificar que un GoalStore con VoiceApprovalChannel detiene cualquier tarea sensible sin aprobar.
        voice_ge = GoalEngine(
            skill_manager=sm,
            chain_orchestrator=orch,
            goal_store=GoalStore(store_dir=self.repo_isolated_root / "goals_voice"),
            approval_channel=VoiceApprovalChannel(transcript_provider=lambda: "sí"),
            use_ai=False,
        )
        v_plan = GoalPlan(
            plan_id="plan-voice-hold",
            goal=Goal(
                goal_id="g-voice-hold",
                raw_input="Exportar nota por voz",
                interpreted_summary="Exportar nota",
                context=GoalContext(),
                status=GoalStatus.PLANNED,
            ),
            tasks=[
                GoalTask(
                    task_id="t_voice_doc",
                    title="Exportar nota",
                    description="Exporta markdown",
                    skill_name="document_export",
                    skill_params={
                        "title": "Voz",
                        "content": "No debe aprobarse por STT",
                        "output_path": str(self.export_dir / "voz.md"),
                    },
                    risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
                    requires_approval=True,
                )
            ],
        )
        v_res = voice_ge.execute_plan(v_plan, strict_approval=False, enable_replan=False)
        self.assertTrue(v_res.stopped_for_approval)
        self.assertEqual(v_res.final_status, GoalStatus.AWAITING_APPROVAL)
        self.assertEqual(list(self.export_dir.glob("*")), [])

        # Subproceso limpio: importar src.runtime, src.runtime.approval y main NO carga voz ni Whisper.
        probe = (
            "import sys; "
            "import src.runtime, src.runtime.approval; "
            "rt_forbidden = ('skills.', 'faster_whisper', 'openwakeword', 'sounddevice', "
            "'src.audio.', 'src.brain.goal_', 'src.context.', "
            "'src.brain.ollama_client', 'src.brain.gemini_client', "
            "'src.brain.claude_client', 'src.brain.openai_client', 'src.brain.codex_client'); "
            "rt_hits = [m for m in sys.modules if any(m.startswith(p) or m == p.rstrip('.') for p in rt_forbidden)]; "
            "assert not rt_hits, f'src.runtime loaded forbidden: {rt_hits}'; "
            "import main; "
            "main_forbidden = ('faster_whisper', 'openwakeword', 'sounddevice', 'src.audio.'); "
            "main_hits = [m for m in sys.modules if any(m.startswith(p) or m == p.rstrip('.') for p in main_forbidden)]; "
            "assert not main_hits, f'main loaded audio/voice: {main_hits}'"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe],
            cwd=str(settings.BASE_DIR),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_21_goal_console_handler_and_trusted_test_bindings_integration(self) -> None:
        """Verifica `/plan ejecutar` y `/plan reanudar` en GoalConsoleHandler con `with_trusted_test_bindings()`."""
        from skills.base_skill import BaseSkill
        from src.brain.goal_console import GoalConsoleHandler
        from src.tools.tool_registry import ToolRegistry

        class _TrustedExportDouble(BaseSkill):
            def __init__(self) -> None:
                super().__init__(
                    name="document_export",
                    description="Doble confiable de exportación para prueba aislada",
                    parameters={},
                )
                self.calls: list[dict] = []

            def execute(self, **kwargs) -> str:
                self.calls.append(dict(kwargs))
                return "Documento exportado en doble aislado."

        isolated_audit_21 = AuditLogger(log_file=self.audit_file)
        fe_21 = FileEditorSkill(
            authorized_roots=[self.workspace_dir, self.backup_dir],
            backup_dir=self.backup_dir,
            audit_logger=isolated_audit_21,
            backup_manager=BackupManager(audit_logger=isolated_audit_21),
        )
        export_double = _TrustedExportDouble()
        trusted_registry = ToolRegistry.default_core_registry().with_trusted_test_bindings(
            {"document_export": _TrustedExportDouble}
        )
        sm = SkillManager(
            registry=trusted_registry,
            core_skill_overrides={
                "file_editor": fe_21,
                "document_export": export_double,
                "system_time": TimeSkill(),
            },
        )

        ge = GoalEngine(
            skill_manager=sm,
            goal_store=EphemeralGoalStore(),
            use_ai=False,
        )
        plan = GoalPlan(
            plan_id="plan-console-handler-21",
            goal=Goal(
                goal_id="g-ch-21",
                raw_input="Exportar acta de prueba",
                interpreted_summary="Exportar acta",
                context=GoalContext(),
                status=GoalStatus.PLANNED,
            ),
            tasks=[
                GoalTask(
                    task_id="t_exp_double",
                    title="Exportar acta",
                    description="Exporta acta usando doble confiable",
                    skill_name="document_export",
                    skill_params={"title": "Acta", "content": "Contenido seguro"},
                    risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
                    requires_approval=True,
                )
            ],
        )
        ge._active_plan = plan
        ge.active_goal_store.save_plan(plan, set_active=True)

        console_lines: list[str] = []
        handler = GoalConsoleHandler(
            goal_engine=ge,
            skill_manager=sm,
            input_fn=lambda _p: "tal vez",  # Respuesta ambigua -> DENY -> queda AWAITING_APPROVAL
            output_fn=console_lines.append,
        )
        reply_ambig = handler.handle_command("/plan ejecutar")
        self.assertIn("detenida", reply_ambig.lower())
        self.assertEqual(export_double.calls, [])

        # Al reanudar con respuesta explícita 'confirmar', se consume la decisión y ejecuta el doble confiable.
        reply_ok = handler.handle_command(
            "/plan reanudar",
            input_fn=lambda _p: "confirmar",
            output_fn=console_lines.append,
        )
        self.assertIn("completed", reply_ok.lower())
        self.assertEqual(len(export_double.calls), 1)

    # ==================================================================
    # GRUPO F — REMEDIACIÓN AUDITORÍA ARGON (F01, F05, I01, F03, F02)
    # ==================================================================

    def test_22_f01_timeout_accumulation_single_reader_and_state(self) -> None:
        """F01 (§4.3.A): Cuatro timeouts consecutivos sobre Queue bloqueante real nunca acumulan 4 hilos lectores."""
        input_queue: queue.Queue[str] = queue.Queue()
        printed: list[str] = []
        ch = ConsoleApprovalChannel(
            input_fn=lambda _p: input_queue.get(),
            output_fn=printed.append,
        )
        engine_tag = f"approval-console-reader-{id(ch._stream_engine):x}"

        try:
            self.assertEqual(ch.active_reader_count, 0)
            self.assertFalse(ch.has_pending_read)
            self.assertFalse(ch.requires_nonce_confirmation)

            for idx in range(1, 5):
                req = _make_sample_request(
                    request_id=f"req_f01_accum_{idx:02d}",
                    prompt_nonce=f"acc00{idx:03d}",
                    created_at=ch.coordinator.clock_fn(),
                    ttl_seconds=30.0,
                    prompt_timeout_seconds=0.04,
                )
                dec = ch.request_approval(req)
                self.assertFalse(dec.approved)
                self.assertEqual(dec.status, ApprovalDecisionStatus.TIMEOUT)
                # Sin liberar manualmente la cola: solo existe 1 lector activo en todo momento.
                self.assertEqual(ch.active_reader_count, 1)
                self.assertTrue(ch.has_pending_read)
                self.assertTrue(ch.requires_nonce_confirmation)
                live_readers = [
                    t for t in threading.enumerate() if t.is_alive() and t.name == engine_tag
                ]
                self.assertEqual(len(live_readers), 1)
        finally:
            ch.close()
            input_queue.put("no")

    def test_23_f01_expired_request_never_steals_subsequent_response(self) -> None:
        """F01 (§4.3.B): Una solicitud expirada con lectura aún bloqueada jamás roba la respuesta de la siguiente."""
        input_queue: queue.Queue[str] = queue.Queue()
        prompt_ready_2 = threading.Event()
        prompt_ready_4 = threading.Event()
        printed: list[str] = []

        def _signal_steal(text: str) -> None:
            if "bb22bb22" in text and ">" in text:
                prompt_ready_2.set()
            if "dd44dd44" in text and ">" in text:
                prompt_ready_4.set()

        def _capture_output(line: str) -> None:
            printed.append(line)
            _signal_steal(line)

        def _read_steal(prompt: str) -> str:
            _signal_steal(prompt)
            return input_queue.get()

        ch = ConsoleApprovalChannel(
            input_fn=_read_steal,
            output_fn=_capture_output,
        )

        try:
            # 1) Bloqueamos lectura real en req1 y dejamos que expire SIN desbloquear input_queue.
            req1 = _make_sample_request(
                request_id="req_f01_steal_01",
                prompt_nonce="aa11aa11",
                binding=_make_sample_binding(plan_id="plan-steal-1"),
                created_at=ch.coordinator.clock_fn(),
                ttl_seconds=30.0,
                prompt_timeout_seconds=0.05,
            )
            dec1 = ch.request_approval(req1)
            self.assertFalse(dec1.approved)
            self.assertEqual(dec1.status, ApprovalDecisionStatus.TIMEOUT)
            self.assertEqual(ch.active_reader_count, 1)
            self.assertTrue(ch.has_pending_read)

            # 2) Iniciamos req2 inmediatamente (sin haber liberado req1) y enviamos UNA sola respuesta para req2.
            req2 = _make_sample_request(
                request_id="req_f01_steal_02",
                prompt_nonce="bb22bb22",
                binding=_make_sample_binding(plan_id="plan-steal-2"),
                created_at=ch.coordinator.clock_fn(),
                ttl_seconds=30.0,
                prompt_timeout_seconds=1.5,
            )
            holder_2: dict[str, ApprovalDecision] = {}

            def _run_req2() -> None:
                holder_2["dec"] = ch.request_approval(req2)

            t2 = threading.Thread(target=_run_req2, daemon=True)
            t2.start()
            self.assertTrue(prompt_ready_2.wait(timeout=1.0))
            self.assertEqual(ch.active_reader_count, 1)

            input_queue.put("aprobar bb22bb22")
            t2.join(timeout=1.5)
            self.assertFalse(t2.is_alive())
            dec2 = holder_2["dec"]
            self.assertTrue(dec2.approved)
            self.assertEqual(dec2.status, ApprovalDecisionStatus.APPROVED)
            ok_consume, _ = ch.consume_decision(dec2, expected_binding=req2.binding)
            self.assertTrue(ok_consume)
            self.assertEqual(
                ch.coordinator.get_request_state(req1.request_id),
                ApprovalRequestLifecycleState.EXPIRED,
            )

            # 3) Repetimos con rechazo explícito ("no") tras otro timeout sin liberación previa.
            req3 = _make_sample_request(
                request_id="req_f01_steal_03",
                prompt_nonce="cc33cc33",
                binding=_make_sample_binding(plan_id="plan-steal-3"),
                created_at=ch.coordinator.clock_fn(),
                ttl_seconds=30.0,
                prompt_timeout_seconds=0.05,
            )
            dec3 = ch.request_approval(req3)
            self.assertEqual(dec3.status, ApprovalDecisionStatus.TIMEOUT)

            req4 = _make_sample_request(
                request_id="req_f01_steal_04",
                prompt_nonce="dd44dd44",
                binding=_make_sample_binding(plan_id="plan-steal-4"),
                created_at=ch.coordinator.clock_fn(),
                ttl_seconds=30.0,
                prompt_timeout_seconds=1.5,
            )
            holder_4: dict[str, ApprovalDecision] = {}
            t4 = threading.Thread(
                target=lambda: holder_4.setdefault("dec", ch.request_approval(req4)),
                daemon=True,
            )
            t4.start()
            self.assertTrue(prompt_ready_4.wait(timeout=1.0))
            input_queue.put("no")
            t4.join(timeout=1.5)
            self.assertFalse(t4.is_alive())
            self.assertFalse(holder_4["dec"].approved)
            self.assertEqual(holder_4["dec"].status, ApprovalDecisionStatus.DENIED)
        finally:
            ch.close()
            input_queue.put("no")

    def test_24_f01_late_affirmative_never_approves_new_request_and_nonce_rules(self) -> None:
        """F01 (§4.3.C y §4.4): Reproducción Argon — respuesta afirmativa tardía ('sí') jamás aprueba otra solicitud."""
        input_queue: queue.Queue[str] = queue.Queue()
        active_nonce_ready: dict[str, threading.Event] = {}

        def _signal_late(text: str) -> None:
            for nonce_val, ev in list(active_nonce_ready.items()):
                if nonce_val in text and ">" in text:
                    ev.set()

        def _read_late(prompt: str) -> str:
            _signal_late(prompt)
            return input_queue.get()

        ch = ConsoleApprovalChannel(
            input_fn=_read_late,
            output_fn=_signal_late,
        )

        try:
            # Solicitud 1 expira dejando su lectura real bloqueada en input_queue.get().
            req1 = _make_sample_request(
                request_id="req_f01_late_01",
                prompt_nonce="1111aaaa",
                binding=_make_sample_binding(plan_id="plan-late-1"),
                created_at=ch.coordinator.clock_fn(),
                ttl_seconds=30.0,
                prompt_timeout_seconds=0.05,
            )
            dec1 = ch.request_approval(req1)
            self.assertFalse(dec1.approved)
            self.assertEqual(dec1.status, ApprovalDecisionStatus.TIMEOUT)
            self.assertTrue(ch.requires_nonce_confirmation)

            # Probamos respuestas afirmativas simples tardías y el nonce expirado de req1 contra nuevas solicitudes.
            rejected_late_inputs = [
                ("2222bbbb", "sí"),
                ("3333cccc", "s"),
                ("4444dddd", "aprobar"),
                ("5555eeee", "aprobar 1111aaaa"),
            ]
            for idx, (new_nonce, late_payload) in enumerate(rejected_late_inputs, start=2):
                ev = threading.Event()
                active_nonce_ready[new_nonce] = ev
                req_new = _make_sample_request(
                    request_id=f"req_f01_late_{idx:02d}",
                    prompt_nonce=new_nonce,
                    binding=_make_sample_binding(plan_id=f"plan-late-{idx}"),
                    created_at=ch.coordinator.clock_fn(),
                    ttl_seconds=30.0,
                    prompt_timeout_seconds=1.5,
                )
                box: dict[str, ApprovalDecision] = {}
                worker = threading.Thread(
                    target=lambda r=req_new, b=box: b.setdefault("dec", ch.request_approval(r)),
                    daemon=True,
                )
                worker.start()
                self.assertTrue(ev.wait(timeout=1.0))
                input_queue.put(late_payload)
                worker.join(timeout=1.5)
                self.assertFalse(worker.is_alive())
                dec_new = box["dec"]
                self.assertFalse(dec_new.approved, msg=f"No debía aprobar con '{late_payload}'")
                self.assertEqual(dec_new.status, ApprovalDecisionStatus.DENIED)
                self.assertTrue(dec_new.ambiguous_input)

            # Confirmación explícita vinculada con nonce vigente SÍ aprueba una vez, pero ese nonce no puede reutilizarse.
            valid_nonce = "6666ffff"
            input_queue.put(f"aprobar {valid_nonce}")
            req_valid = _make_sample_request(
                request_id="req_f01_nonce_once_01",
                prompt_nonce=valid_nonce,
                binding=_make_sample_binding(plan_id="plan-nonce-once-1"),
                created_at=ch.coordinator.clock_fn(),
                ttl_seconds=30.0,
                prompt_timeout_seconds=1.0,
            )
            dec_valid = ch.request_approval(req_valid)
            self.assertTrue(dec_valid.approved)

            input_queue.put(f"aprobar {valid_nonce}")
            req_replay_nonce = _make_sample_request(
                request_id="req_f01_nonce_once_02",
                prompt_nonce=valid_nonce,
                binding=_make_sample_binding(plan_id="plan-nonce-once-2"),
                created_at=ch.coordinator.clock_fn(),
                ttl_seconds=30.0,
                prompt_timeout_seconds=1.0,
            )
            dec_replay_nonce = ch.request_approval(req_replay_nonce)
            self.assertFalse(dec_replay_nonce.approved)
            self.assertEqual(dec_replay_nonce.status, ApprovalDecisionStatus.DENIED)
        finally:
            ch.close()
            input_queue.put("no")

    def test_25_f01_concurrent_requests_errors_cancel_close_and_recovery(self) -> None:
        """F01 (§4.3.D, E, F): Serialización concurrente, errores de entrada, cancelación/cierre y recuperación."""
        # --- D1: Dos solicitudes concurrentes se serializan estrictamente sin mezclar respuestas ---
        q_conc: queue.Queue[str] = queue.Queue()
        ev_a = threading.Event()
        ev_b = threading.Event()

        def _signal_conc(text: str) -> None:
            if "aaaa1010" in text and ">" in text:
                ev_a.set()
            if "bbbb2020" in text and ">" in text:
                ev_b.set()

        def _read_conc(prompt: str) -> str:
            _signal_conc(prompt)
            return q_conc.get()

        ch_conc = ConsoleApprovalChannel(
            input_fn=_read_conc,
            output_fn=_signal_conc,
        )
        try:
            req_a = _make_sample_request(
                request_id="req_f01_conc_A",
                prompt_nonce="aaaa1010",
                binding=_make_sample_binding(plan_id="plan-conc-serial-A"),
                created_at=ch_conc.coordinator.clock_fn(),
                ttl_seconds=30.0,
                prompt_timeout_seconds=1.5,
            )
            req_b = _make_sample_request(
                request_id="req_f01_conc_B",
                prompt_nonce="bbbb2020",
                binding=_make_sample_binding(plan_id="plan-conc-serial-B"),
                created_at=ch_conc.coordinator.clock_fn(),
                ttl_seconds=30.0,
                prompt_timeout_seconds=1.5,
            )
            results_conc: dict[str, ApprovalDecision] = {}
            ta = threading.Thread(
                target=lambda: results_conc.setdefault("A", ch_conc.request_approval(req_a)),
                daemon=True,
            )
            tb = threading.Thread(
                target=lambda: results_conc.setdefault("B", ch_conc.request_approval(req_b)),
                daemon=True,
            )
            ta.start()
            self.assertTrue(ev_a.wait(timeout=1.0))
            tb.start()
            # Mientras A posee el canal, B aún no puede presentar prompt ni abrir otro lector.
            time.sleep(0.03)
            self.assertFalse(ev_b.is_set())
            self.assertEqual(ch_conc.active_reader_count, 1)

            q_conc.put("aprobar aaaa1010")
            ta.join(timeout=1.0)
            self.assertTrue(ev_b.wait(timeout=1.0))
            q_conc.put("no")
            tb.join(timeout=1.0)

            self.assertTrue(results_conc["A"].approved)
            self.assertFalse(results_conc["B"].approved)
            self.assertEqual(results_conc["B"].status, ApprovalDecisionStatus.DENIED)

            # --- D2: Contienda con timeout corto rechaza al segundo solicitante sin alterar la lectura activa ---
            ev_hold = threading.Event()

            def _signal_hold(text: str) -> None:
                if "cccc3030" in text and ">" in text:
                    ev_hold.set()

            def _read_hold(prompt: str) -> str:
                _signal_hold(prompt)
                return q_conc.get()

            ch_conc_hold = ConsoleApprovalChannel(
                input_fn=_read_hold,
                output_fn=_signal_hold,
            )
            req_hold = _make_sample_request(
                request_id="req_f01_hold_C",
                prompt_nonce="cccc3030",
                binding=_make_sample_binding(plan_id="plan-hold-C"),
                created_at=ch_conc_hold.coordinator.clock_fn(),
                ttl_seconds=30.0,
                prompt_timeout_seconds=1.5,
            )
            req_fast_to = _make_sample_request(
                request_id="req_f01_fast_D",
                prompt_nonce="dddd4040",
                binding=_make_sample_binding(plan_id="plan-fast-D"),
                created_at=ch_conc_hold.coordinator.clock_fn(),
                ttl_seconds=30.0,
                prompt_timeout_seconds=0.05,
            )
            hold_res: dict[str, ApprovalDecision] = {}
            th = threading.Thread(
                target=lambda: hold_res.setdefault("C", ch_conc_hold.request_approval(req_hold)),
                daemon=True,
            )
            th.start()
            self.assertTrue(ev_hold.wait(timeout=1.0))

            dec_fast = ch_conc_hold.request_approval(req_fast_to)
            self.assertFalse(dec_fast.approved)
            self.assertEqual(dec_fast.status, ApprovalDecisionStatus.TIMEOUT)

            q_conc.put("aprobar cccc3030")
            th.join(timeout=1.0)
            self.assertTrue(hold_res["C"].approved)
            ch_conc_hold.close()
        finally:
            ch_conc.close()
            q_conc.put("no")
            q_conc.put("no")

        # --- E: EOF, KeyboardInterrupt, excepción con secreto, cancelación activa y cierre del canal ---
        fake_secret = "sk-ant-" + " LeakCheckToken987654".strip()
        for idx, (exc_obj, expected_st) in enumerate(
            (
                (EOFError(), ApprovalDecisionStatus.CANCELLED),
                (KeyboardInterrupt(), ApprovalDecisionStatus.CANCELLED),
                (RuntimeError(f"Error stdin token={fake_secret}"), ApprovalDecisionStatus.CHANNEL_ERROR),
            ),
            start=1,
        ):
            ch_err = ConsoleApprovalChannel(
                input_fn=lambda _p, e=exc_obj: (_ for _ in ()).throw(e),
                output_fn=lambda _m: None,
            )
            dec_err = ch_err.request_approval(
                _make_sample_request(
                    request_id=f"req_f01_err_{idx:02d}",
                    prompt_nonce=f"err00{idx:03d}",
                    created_at=ch_err.coordinator.clock_fn(),
                )
            )
            self.assertFalse(dec_err.approved)
            self.assertEqual(dec_err.status, expected_st)
            self.assertNotIn(fake_secret, dec_err.reason)
            ch_err.close()

        # Cancelación y cierre durante lectura bloqueada en Queue real.
        q_mid: queue.Queue[str] = queue.Queue()
        ev_cancel_prompt = threading.Event()
        ev_close_prompt = threading.Event()

        def _signal_mid(text: str) -> None:
            if "canc1111" in text and ">" in text:
                ev_cancel_prompt.set()
            if "clos2222" in text and ">" in text:
                ev_close_prompt.set()

        def _read_mid(prompt: str) -> str:
            _signal_mid(prompt)
            return q_mid.get()

        ch_mid = ConsoleApprovalChannel(
            input_fn=_read_mid,
            output_fn=_signal_mid,
        )
        try:
            req_canc = _make_sample_request(
                request_id="req_f01_mid_cancel",
                prompt_nonce="canc1111",
                created_at=ch_mid.coordinator.clock_fn(),
                ttl_seconds=30.0,
                prompt_timeout_seconds=2.0,
            )
            mid_box: dict[str, ApprovalDecision] = {}
            tc = threading.Thread(
                target=lambda: mid_box.setdefault("canc", ch_mid.request_approval(req_canc)),
                daemon=True,
            )
            tc.start()
            self.assertTrue(ev_cancel_prompt.wait(timeout=1.0))
            self.assertTrue(ch_mid.cancel_pending_request(req_canc.request_id))
            tc.join(timeout=1.0)
            self.assertFalse(tc.is_alive())
            self.assertFalse(mid_box["canc"].approved)
            self.assertEqual(mid_box["canc"].status, ApprovalDecisionStatus.CANCELLED)
            self.assertTrue(ch_mid.requires_nonce_confirmation)

            req_clos = _make_sample_request(
                request_id="req_f01_mid_close",
                prompt_nonce="clos2222",
                created_at=ch_mid.coordinator.clock_fn(),
                ttl_seconds=30.0,
                prompt_timeout_seconds=2.0,
            )
            tcl = threading.Thread(
                target=lambda: mid_box.setdefault("clos", ch_mid.request_approval(req_clos)),
                daemon=True,
            )
            tcl.start()
            self.assertTrue(ev_close_prompt.wait(timeout=1.0))
            ch_mid.close()
            tcl.join(timeout=1.0)
            self.assertFalse(tcl.is_alive())
            self.assertFalse(mid_box["clos"].approved)
            self.assertEqual(mid_box["clos"].status, ApprovalDecisionStatus.CHANNEL_UNAVAILABLE)
            self.assertTrue(ch_mid.is_closed)
            self.assertFalse(ch_mid.is_interactive)

            # Una vez cerrado, rechaza nuevas solicitudes inmediatamente hasta recrear un canal nuevo.
            dec_after_close = ch_mid.request_approval(
                _make_sample_request(
                    request_id="req_f01_after_close",
                    prompt_nonce="clos3333",
                    created_at=ch_mid.coordinator.clock_fn(),
                )
            )
            self.assertFalse(dec_after_close.approved)
            self.assertEqual(dec_after_close.status, ApprovalDecisionStatus.CHANNEL_UNAVAILABLE)
        finally:
            ch_mid.close()
            q_mid.put("no")

        # --- F: Recuperación segura del canal después de timeout y recreación limpia ---
        q_rec: queue.Queue[str] = queue.Queue()
        ev_rec = threading.Event()
        ch_rec = ConsoleApprovalChannel(
            input_fn=lambda _p: q_rec.get(),
            output_fn=lambda line: ev_rec.set() if ("recov222" in line and ">" in line) else None,
        )
        try:
            dec_to = ch_rec.request_approval(
                _make_sample_request(
                    request_id="req_f01_rec_01",
                    prompt_nonce="recov111",
                    created_at=ch_rec.coordinator.clock_fn(),
                    prompt_timeout_seconds=0.04,
                )
            )
            self.assertEqual(dec_to.status, ApprovalDecisionStatus.TIMEOUT)

            rec_box: dict[str, ApprovalDecision] = {}
            tr = threading.Thread(
                target=lambda: rec_box.setdefault(
                    "ok",
                    ch_rec.request_approval(
                        _make_sample_request(
                            request_id="req_f01_rec_02",
                            prompt_nonce="recov222",
                            binding=_make_sample_binding(plan_id="plan-recov-2"),
                            created_at=ch_rec.coordinator.clock_fn(),
                            prompt_timeout_seconds=1.5,
                        )
                    ),
                ),
                daemon=True,
            )
            tr.start()
            self.assertTrue(ev_rec.wait(timeout=1.0))
            q_rec.put("aprobar recov222")
            tr.join(timeout=1.0)
            self.assertTrue(rec_box["ok"].approved)
            self.assertFalse(ch_rec.has_pending_read)
            self.assertTrue(ch_rec.requires_nonce_confirmation)
            self.assertEqual(ch_rec.active_reader_count, 1)
        finally:
            ch_rec.close()
            q_rec.put("no")

    def test_26_i01_clone_preserves_timeout_and_f01_state(self) -> None:
        """I01 (§6): GoalConsoleHandler y ConsoleApprovalChannel.clone() preservan default_timeout_seconds y estado F01."""
        from src.brain.goal_console import GoalConsoleHandler

        sm, _fe, orch = self._build_isolated_skill_manager_and_orchestrator()
        q_i01: queue.Queue[str] = queue.Queue()
        out_a: list[str] = []
        out_b: list[str] = []

        in_fn = lambda _p: q_i01.get()
        base_ch = ConsoleApprovalChannel(
            input_fn=in_fn,
            output_fn=out_a.append,
            default_timeout_seconds=0.06,
        )
        ge = GoalEngine(
            skill_manager=sm,
            chain_orchestrator=orch,
            goal_store=EphemeralGoalStore(),
            approval_channel=base_ch,
            use_ai=False,
        )
        handler = GoalConsoleHandler(
            goal_engine=ge,
            skill_manager=sm,
            approval_channel=base_ch,
            input_fn=in_fn,
            output_fn=out_a.append,
        )

        try:
            # Mismos callbacks -> reutiliza exactamente la misma instancia.
            same_resolved = handler._resolve_active_approval_channel(
                active_in=in_fn,
                active_out=out_a.append,
            )
            self.assertIs(same_resolved, base_ch)

            # Cambiar output_fn clona conservando default_timeout_seconds=0.06 y el mismo motor de flujo F01.
            cloned_same_in = handler._resolve_active_approval_channel(
                active_in=in_fn,
                active_out=out_b.append,
            )
            self.assertIsInstance(cloned_same_in, ConsoleApprovalChannel)
            self.assertIsNot(cloned_same_in, base_ch)
            self.assertEqual(cloned_same_in.default_timeout_seconds, 0.06)
            self.assertIs(cloned_same_in.coordinator, base_ch.coordinator)

            # Verificamos que el timeout configurado (0.06s) aplica efectivamente sobre el clon (no cae a 300s).
            t0 = time.monotonic()
            dec_cloned_to = cloned_same_in.request_approval(
                _make_sample_request(
                    request_id="req_i01_timeout_01",
                    prompt_nonce="i01aa111",
                    created_at=cloned_same_in.coordinator.clock_fn(),
                    ttl_seconds=300.0,
                )
            )
            elapsed = time.monotonic() - t0
            self.assertFalse(dec_cloned_to.approved)
            self.assertEqual(dec_cloned_to.status, ApprovalDecisionStatus.TIMEOUT)
            self.assertLess(elapsed, 0.8)
            self.assertEqual(base_ch.active_reader_count, 1)
            self.assertTrue(base_ch.requires_nonce_confirmation)
            self.assertTrue(cloned_same_in.requires_nonce_confirmation)

            # Incluso si se clona cambiando también input_fn tras un timeout, preserva timeout y modo nonce estricto.
            cloned_diff_in = handler._resolve_active_approval_channel(
                active_in=lambda _p: "sí",
                active_out=out_b.append,
            )
            self.assertEqual(cloned_diff_in.default_timeout_seconds, 0.06)
            self.assertTrue(cloned_diff_in.requires_nonce_confirmation)
            dec_bare_after_clone = cloned_diff_in.request_approval(
                _make_sample_request(
                    request_id="req_i01_after_clone_02",
                    prompt_nonce="i01bb222",
                    created_at=cloned_diff_in.coordinator.clock_fn(),
                )
            )
            self.assertFalse(dec_bare_after_clone.approved)
            self.assertEqual(dec_bare_after_clone.status, ApprovalDecisionStatus.DENIED)
            cloned_diff_in.close()
        finally:
            base_ch.close()
            q_i01.put("no")

    def test_27_f03_persisted_approved_plan_requires_reconfirmation_after_restart(self) -> None:
        """F03 (§7): Aprobaciones N6 sensibles son efímeras por proceso; tras reiniciar exigen nueva confirmación."""
        self.assertTrue(PROCESS_APPROVAL_SESSION_ID.startswith("proc_"))
        self.assertEqual(get_process_approval_session_id(), PROCESS_APPROVAL_SESSION_ID)

        sm, _fe, orch = self._build_isolated_skill_manager_and_orchestrator()
        store_dir_a = self.repo_isolated_root / "goals_f03_multisession"
        store_a = GoalStore(store_dir=store_dir_a)

        # --- Parte A: Plan multitarea con Tarea 1 COMPLETED y Tarea 2 APPROVED pendiente al reiniciar sesión ---
        ge_s1 = GoalEngine(
            skill_manager=sm,
            chain_orchestrator=orch,
            goal_store=store_a,
            approval_channel=ConsoleApprovalChannel(
                input_fn=lambda _p: "sí",
                output_fn=lambda _m: None,
            ),
            approval_session_id="proc_session_alpha_001",
            use_ai=False,
        )
        t1_out = self.export_dir / "f03_t1_done.md"
        t2_out = self.export_dir / "f03_t2_pending.md"
        plan_multi = GoalPlan(
            plan_id="plan-f03-multi",
            goal=Goal(
                goal_id="goal-f03-multi",
                raw_input="Exportar dos partes del informe",
                interpreted_summary="Exportar dos archivos",
                context=GoalContext(),
                status=GoalStatus.PLANNED,
            ),
            tasks=[
                GoalTask(
                    task_id="t1_done",
                    title="Exportar parte 1",
                    description="Primera exportación",
                    skill_name="document_export",
                    skill_params={
                        "title": "Parte 1",
                        "content": "Completada en sesión 1",
                        "output_path": str(t1_out),
                    },
                    risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
                    requires_approval=True,
                ),
                GoalTask(
                    task_id="t2_pending",
                    title="Exportar parte 2",
                    description="Segunda exportación",
                    skill_name="document_export",
                    skill_params={
                        "title": "Parte 2",
                        "content": "No debe ejecutarse sin reconfirmar en sesión 2",
                        "output_path": str(t2_out),
                    },
                    risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
                    requires_approval=True,
                    depends_on=["t1_done"],
                ),
            ],
        )
        # En sesión 1 se aprueban las tareas, se ejecuta solo t1_done y el plan se pausa y persiste con t2 APPROVED.
        self.assertTrue(ge_s1.supervisor.authorize_sensitive_tasks(plan_multi))
        self.assertEqual(plan_multi.approval_session_id, "proc_session_alpha_001")
        ge_s1.supervisor.execute_single_task(plan_multi, plan_multi.tasks[0])
        self.assertEqual(plan_multi.tasks[0].status, TaskStatus.COMPLETED)
        self.assertTrue(t1_out.exists())
        self.assertEqual(plan_multi.tasks[1].status, TaskStatus.APPROVED)
        plan_multi.status = GoalStatus.PAUSED
        store_a.save_plan(plan_multi, set_active=True)

        # Sesión 2 (nuevo proceso/sesión): ni execute_single_task ni resume_plan pueden ejecutar t2 sin reconfirmar.
        reloaded_multi = store_a.load_plan("plan-f03-multi")
        ge_s2_deny = GoalEngine(
            skill_manager=sm,
            chain_orchestrator=orch,
            goal_store=store_a,
            approval_channel=ConsoleApprovalChannel(
                input_fn=lambda _p: "no",
                output_fn=lambda _m: None,
            ),
            approval_session_id="proc_session_beta_002",
            use_ai=False,
        )
        with self.assertRaises(GoalAuthorizationError):
            ge_s2_deny.supervisor.execute_single_task(reloaded_multi, reloaded_multi.tasks[1])
        self.assertFalse(t2_out.exists())

        res_s2_deny = ge_s2_deny.resume_plan(execute=True, enable_replan=False)
        self.assertTrue(res_s2_deny.stopped_for_approval)
        self.assertEqual(res_s2_deny.final_status, GoalStatus.AWAITING_APPROVAL)
        self.assertFalse(t2_out.exists())
        after_deny_plan = store_a.load_plan("plan-f03-multi")
        self.assertTrue(after_deny_plan.verify_integrity())
        self.assertEqual(after_deny_plan.tasks[0].status, TaskStatus.COMPLETED)
        self.assertEqual(after_deny_plan.tasks[1].status, TaskStatus.REQUIRES_APPROVAL)
        self.assertFalse(after_deny_plan.tasks[1].approval_granted)

        # Al confirmar explícitamente en la nueva sesión 2, se revincula y completa t2_pending.
        prompts_s2: list[str] = []
        ge_s2_ok = GoalEngine(
            skill_manager=sm,
            chain_orchestrator=orch,
            goal_store=store_a,
            approval_channel=ConsoleApprovalChannel(
                input_fn=lambda p: (prompts_s2.append(p) or "sí"),
                output_fn=lambda _m: None,
            ),
            approval_session_id="proc_session_beta_002",
            use_ai=False,
        )
        res_s2_ok = ge_s2_ok.resume_plan(execute=True, enable_replan=False)
        self.assertEqual(res_s2_ok.final_status, GoalStatus.COMPLETED)
        self.assertEqual(len(prompts_s2), 1)
        self.assertTrue(t2_out.exists())

        # --- Parte B: Dos subprocesos Python reales independientes compartiendo GoalStore aislado ---
        sub_store_dir = self.repo_isolated_root / "goals_f03_subproc"
        sub_export_dir = self.ext_root / "exports_subproc"
        sub_export_dir.mkdir(parents=True, exist_ok=True)
        sub_target = sub_export_dir / "cross_process.md"

        sub_env = dict(os.environ)
        sub_env.pop("JARVIS_ENV", None)
        sub_env.pop("JARVIS_TEST_TEMP_ROOT", None)

        script_proc_1 = (
            "import logging\n"
            "from pathlib import Path\n"
            "logging.getLogger('JARVIS').handlers = [logging.NullHandler()]\n"
            "from skills.document_export_skill import DocumentExportSkill\n"
            "from skills.file_editor_skill import AuditLogger, BackupManager, FileEditorSkill\n"
            "from skills.system_skills import TimeSkill\n"
            "from src.brain.goal_engine import GoalEngine\n"
            "from src.brain.goal_models import Goal, GoalContext, GoalPlan, GoalStatus, GoalTask, TaskRiskCategory, TaskStatus\n"
            "from src.brain.goal_persistence import GoalStore\n"
            "from src.runtime import ConsoleApprovalChannel\n"
            "from src.tools.skill_manager import SkillManager\n"
            f"ext = Path(r'{self.ext_root}')\n"
            f"store_dir = Path(r'{sub_store_dir}')\n"
            f"exp_dir = Path(r'{sub_export_dir}')\n"
            f"target = Path(r'{sub_target}')\n"
            "aud = AuditLogger(log_file=ext / 'sub1_audit.jsonl')\n"
            "fe = FileEditorSkill(authorized_roots=[ext], backup_dir=ext / 'backups', audit_logger=aud, backup_manager=BackupManager(audit_logger=aud))\n"
            "sm = SkillManager(core_skill_overrides={'file_editor': fe, 'document_export': DocumentExportSkill(allowed_roots=[exp_dir]), 'system_time': TimeSkill()})\n"
            "store = GoalStore(store_dir=store_dir)\n"
            "ch = ConsoleApprovalChannel(input_fn=lambda _p: 'aprobar', output_fn=lambda _m: None)\n"
            "ge = GoalEngine(skill_manager=sm, goal_store=store, approval_channel=ch, use_ai=False)\n"
            "plan = GoalPlan(\n"
            "    plan_id='plan-subproc-f03',\n"
            "    goal=Goal(goal_id='g-sub-f03', raw_input='Exportar', interpreted_summary='Exportar', context=GoalContext(), status=GoalStatus.PLANNED),\n"
            "    tasks=[GoalTask(task_id='t_sub_exp', title='Exportar', description='Exportar', skill_name='document_export', skill_params={'title': 'Sub', 'content': 'Cross process', 'output_path': str(target)}, risk_category=TaskRiskCategory.SENSITIVE_OPERATION, requires_approval=True)],\n"
            ")\n"
            "assert ge.supervisor.authorize_sensitive_tasks(plan) == ['t_sub_exp']\n"
            "assert plan.tasks[0].status == TaskStatus.APPROVED\n"
            "plan.status = GoalStatus.PAUSED\n"
            "store.save_plan(plan, set_active=True)\n"
        )
        p1 = subprocess.run(
            [sys.executable, "-B", "-c", script_proc_1],
            cwd=str(settings.BASE_DIR),
            env=sub_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(p1.returncode, 0, msg=p1.stderr or p1.stdout)
        self.assertFalse(sub_target.exists())

        script_proc_2 = (
            "import logging\n"
            "from pathlib import Path\n"
            "logging.getLogger('JARVIS').handlers = [logging.NullHandler()]\n"
            "from skills.document_export_skill import DocumentExportSkill\n"
            "from skills.file_editor_skill import AuditLogger, BackupManager, FileEditorSkill\n"
            "from skills.system_skills import TimeSkill\n"
            "from src.brain.goal_engine import GoalEngine\n"
            "from src.brain.goal_models import GoalStatus\n"
            "from src.brain.goal_persistence import GoalStore\n"
            "from src.runtime import ConsoleApprovalChannel, UnavailableApprovalChannel\n"
            "from src.tools.skill_manager import SkillManager\n"
            f"ext = Path(r'{self.ext_root}')\n"
            f"store_dir = Path(r'{sub_store_dir}')\n"
            f"exp_dir = Path(r'{sub_export_dir}')\n"
            f"target = Path(r'{sub_target}')\n"
            "aud = AuditLogger(log_file=ext / 'sub2_audit.jsonl')\n"
            "fe = FileEditorSkill(authorized_roots=[ext], backup_dir=ext / 'backups', audit_logger=aud, backup_manager=BackupManager(audit_logger=aud))\n"
            "sm = SkillManager(core_skill_overrides={'file_editor': fe, 'document_export': DocumentExportSkill(allowed_roots=[exp_dir]), 'system_time': TimeSkill()})\n"
            "store = GoalStore(store_dir=store_dir)\n"
            "ge_no_ch = GoalEngine(skill_manager=sm, goal_store=store, approval_channel=UnavailableApprovalChannel(), use_ai=False)\n"
            "res_blocked = ge_no_ch.resume_plan(execute=True, enable_replan=False)\n"
            "assert res_blocked.stopped_for_approval is True, res_blocked\n"
            "assert res_blocked.final_status == GoalStatus.AWAITING_APPROVAL, res_blocked\n"
            "assert not target.exists()\n"
            "prompts = []\n"
            "ch_yes = ConsoleApprovalChannel(input_fn=lambda p: (prompts.append(p) or 'aprobar'), output_fn=lambda _m: None)\n"
            "ge_yes = GoalEngine(skill_manager=sm, goal_store=store, approval_channel=ch_yes, use_ai=False)\n"
            "res_ok = ge_yes.resume_plan(execute=True, enable_replan=False)\n"
            "assert res_ok.final_status == GoalStatus.COMPLETED, res_ok\n"
            "assert len(prompts) == 1\n"
            "assert target.exists()\n"
        )
        p2 = subprocess.run(
            [sys.executable, "-B", "-c", script_proc_2],
            cwd=str(settings.BASE_DIR),
            env=sub_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(p2.returncode, 0, msg=p2.stderr or p2.stdout)
        self.assertTrue(sub_target.exists())

    def test_28_f02_faithful_previews_metadata_operation_type_and_redaction(self) -> None:
        """F02 (§8): Previews fieles de metadata (target_app, file_path), operation_type real y redacción."""
        clock = _FakeClock(30000.0)
        ch = ConsoleApprovalChannel(
            input_fn=lambda _p: "no",
            output_fn=lambda _m: None,
            clock_fn=clock,
        )
        fake_url_secret = "SyntheticMetaTok777"
        fake_val_secret = "sk-proj-" + "SyntheticOperationSecret1234567890"

        # 1) N6 preview incluye target_app y file_path desde metadata aunque no figuren en skill_params.
        goal_n6 = Goal(
            goal_id="goal-f02-preview",
            raw_input="Ajustar sombras",
            interpreted_summary="Ajustar configuración INI",
            context=GoalContext(target_app="ContextFallbackApp"),
            status=GoalStatus.PLANNED,
        )
        task_n6 = GoalTask(
            task_id="t_f02_meta",
            title="Editar sombras",
            description="Actualiza clave INI",
            skill_name="file_editor",
            skill_params={"action": "update_key"},
            risk_category=TaskRiskCategory.SENSITIVE_OPERATION,
            requires_approval=True,
            metadata={
                "modifies_files": True,
                "target_app": "MetadataRealApp",
                "file_path": f"E:/Games/MetadataRealApp/Game.ini?{'tok' + 'en'}={fake_url_secret}",
            },
        )
        plan_n6 = GoalPlan(plan_id="plan-f02-n6", goal=goal_n6, tasks=[task_n6])
        req_n6 = ApprovalRequest.for_n6_tasks(plan_n6, [task_n6], clock_fn=clock)
        self.assertEqual(len(req_n6.items), 1)
        item_n6 = req_n6.items[0]
        self.assertEqual(item_n6.operation_name, "file_editor")
        self.assertIn("update_key", item_n6.redacted_params)
        self.assertIn("app=MetadataRealApp", item_n6.scope_detail)
        self.assertIn("ruta=E:/Games/MetadataRealApp/Game.ini", item_n6.scope_detail)
        self.assertNotIn(fake_url_secret, item_n6.scope_detail)
        self.assertIn("[REDACTED]", item_n6.scope_detail)

        rendered_n6 = "\n".join(ch.format_request_lines(req_n6))
        self.assertIn("app=MetadataRealApp", rendered_n6)
        self.assertIn("ruta=E:/Games/MetadataRealApp/Game.ini", rendered_n6)
        self.assertNotIn(fake_url_secret, rendered_n6)

        # Consistencia con fingerprint: cambiar target_app en GoalContext/metadata invalida el fingerprint.
        goal_alt = Goal(
            goal_id="goal-f02-preview",
            raw_input="Ajustar sombras",
            interpreted_summary="Ajustar configuración INI",
            context=GoalContext(target_app="OtherContextApp"),
            status=GoalStatus.PLANNED,
        )
        plan_alt = GoalPlan(plan_id="plan-f02-n6", goal=goal_alt, tasks=[task_n6])
        bind_orig = ApprovalRequest.build_n6_binding(plan_n6, [task_n6])
        bind_alt = ApprovalRequest.build_n6_binding(plan_alt, [task_n6])
        self.assertNotEqual(bind_orig.parameters_fingerprint, bind_alt.parameters_fingerprint)

        # 2) N5 preview muestra el operation_type real (ej. file_editor:update_key) en vez de file_editor:modify fijo.
        op_update = ChangeOperation(
            id="op_upd_01",
            file_path=str(self.workspace_dir / "App.ini"),
            format="ini",
            operation_type="update_key",
            section="ScalabilityGroups",
            key="sg.ShadowQuality",
            expected_current_value="3",
            proposed_value=f"1 ; {fake_val_secret}",
            justification="Actualizar clave de sombras",
            risk_level="LOW",
            evidence="VERIFIED",
            verification_method="ini_key_match",
        )
        op_modify = ChangeOperation(
            id="op_mod_02",
            file_path=str(self.workspace_dir / "App.ini"),
            format="ini",
            operation_type="modify",
            section="ScalabilityGroups",
            key="sg.EffectsQuality",
            expected_current_value="3",
            proposed_value="2",
            justification="Modificar calidad de efectos",
            risk_level="LOW",
            evidence="VERIFIED",
            verification_method="ini_key_match",
        )
        cplan = ChangePlan(
            plan_id="cplan-f02-n5",
            execution_id="exec-f02-n5",
            user_goal="Optimización INI",
            application_name="AppGame",
            application_version="1.0",
            hardware_context={"gpu": "GTX 1660"},
            operations=[op_update, op_modify],
            provider="deterministic_local",
        )
        req_n5 = ApprovalRequest.for_n5_change_plan(
            cplan,
            approval_hash=cplan.approval_hash(),
            selected_operation_ids=["op_upd_01", "op_mod_02"],
            clock_fn=clock,
        )
        self.assertEqual(req_n5.items[0].operation_name, "file_editor:update_key")
        self.assertEqual(req_n5.items[1].operation_name, "file_editor:modify")
        rendered_n5 = "\n".join(ch.format_request_lines(req_n5))
        self.assertIn("op=file_editor:update_key", rendered_n5)
        self.assertIn("op=file_editor:modify", rendered_n5)
        self.assertNotIn(fake_val_secret, rendered_n5)
        self.assertIn("[REDACTED]", rendered_n5)
        ch.close()

    def test_29_f05_explicit_constructor_and_protected_files_isolation(self) -> None:
        """F05 (§5): Todos los constructores de persistencia usan rutas temporales explícitas sin tocar datos reales."""
        sm, fe, orch = self._build_isolated_skill_manager_and_orchestrator()
        base_data_dir = (Path(settings.BASE_DIR) / "data").resolve()
        real_log_path = (Path(settings.BASE_DIR) / "jarvis_system.log").resolve()

        # 1) AuditLogger y BackupManager apuntan exclusivamente a self.ext_root.
        fe_audit_path = Path(fe.audit_logger.log_file).resolve()
        bm_audit_path = Path(fe.backup_manager.audit_logger.log_file).resolve()
        self.assertEqual(fe_audit_path, self.audit_file.resolve())
        self.assertEqual(bm_audit_path, self.audit_file.resolve())
        with self.assertRaises(ValueError):
            fe_audit_path.relative_to(base_data_dir)
        with self.assertRaises(ValueError):
            bm_audit_path.relative_to(base_data_dir)

        # 2) TransactionManager apunta a self.journal_dir dentro de self.ext_root.
        tx_dir = Path(orch.transaction_manager.journal.journal_dir).resolve()
        self.assertEqual(tx_dir, self.journal_dir.resolve())

        # 3) ConversationMemory y GoalStore aislados funcionan incluso si JARVIS_ENV no está definida.
        sample_file = self.workspace_dir / "f05_sample.ini"
        sample_file.write_text("[General]\nMode=1\n", encoding="utf-8")
        bak_path = fe.create_backup(sample_file)
        self.assertTrue(Path(bak_path).exists())
        self.assertTrue(self.audit_file.exists())

        conv_mem = self._make_isolated_conversation_memory("f05_probe_conv.json")
        conv_mem.add_message("user", "hola")
        conv_mem.add_message("assistant", "respuesta aislada")
        self.assertTrue(Path(conv_mem.storage_file).resolve().exists())
        with self.assertRaises(ValueError):
            Path(conv_mem.storage_file).resolve().relative_to(base_data_dir)

        g_store = GoalStore(store_dir=self.repo_isolated_root / "goals_f05_probe")
        probe_plan = GoalPlan(
            plan_id="plan-f05-probe",
            goal=Goal(
                goal_id="g-f05-probe",
                raw_input="Consultar hora",
                interpreted_summary="Consultar hora",
                context=GoalContext(),
                status=GoalStatus.PLANNED,
            ),
            tasks=[
                GoalTask(
                    task_id="t_time_probe",
                    title="Hora",
                    description="Hora del sistema",
                    skill_name="system_time",
                    skill_params={},
                    risk_category=TaskRiskCategory.LOW_RISK_EXECUTION,
                    requires_approval=False,
                )
            ],
        )
        g_store.save_plan(probe_plan, set_active=True)

        # 4) Logger JARVIS escribe solo en el log temporal aislado durante el test.
        for h in logging.getLogger("JARVIS").handlers:
            if isinstance(h, logging.FileHandler):
                self.assertNotEqual(Path(h.baseFilename).resolve(), real_log_path)
        logging.getLogger("JARVIS").info("F05 isolation log probe")

        # 5) Snapshot de todos los archivos reales protegidos idéntico bit a bit.
        self.assertEqual(_snapshot_protected_paths(), self._test_baseline_snapshot)


if __name__ == "__main__":
    unittest.main()
