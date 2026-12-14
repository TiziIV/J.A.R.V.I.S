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
import os
from pathlib import Path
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
    PolicyValidationError,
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
    resolve_approval_channel,
)
from src.tools.skill_manager import SkillManager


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

    def setUp(self) -> None:
        self._ext_tmp = tempfile.TemporaryDirectory(prefix="jarvis_n91_approval_")
        self.ext_root = Path(self._ext_tmp.name)
        self.workspace_dir = self.ext_root / "workspace"
        self.backup_dir = self.ext_root / "backups"
        self.journal_dir = self.ext_root / "transactions"
        self.export_dir = self.ext_root / "exports"
        self.db_path = self.ext_root / "memory" / "experiences.db"
        self.audit_file = self.ext_root / "file_editor_audit.jsonl"
        for d in (self.workspace_dir, self.backup_dir, self.export_dir):
            d.mkdir(parents=True, exist_ok=True)

        # Directorio aislado permitido por GoalStore cuando JARVIS_ENV=test requiere persistencia N6.
        self.repo_isolated_root = (
            settings.BASE_DIR
            / "temp"
            / "jarvis_test_isolated"
            / f"n91_t3_{uuid.uuid4().hex[:10]}"
        )
        self.repo_isolated_root.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.repo_isolated_root, ignore_errors=True)
        self._ext_tmp.cleanup()

    def _build_isolated_skill_manager_and_orchestrator(
        self,
    ) -> tuple[SkillManager, FileEditorSkill, ChainOrchestrator]:
        fe = FileEditorSkill(
            authorized_roots=[self.workspace_dir, self.backup_dir],
            backup_dir=self.backup_dir,
            audit_logger=AuditLogger(log_file=self.audit_file),
            backup_manager=BackupManager(),
        )
        doc_skill = DocumentExportSkill(allowed_roots=[self.export_dir])
        sm = SkillManager(
            core_skill_overrides={
                "file_editor": fe,
                "document_export": doc_skill,
                "system_time": TimeSkill(),
            }
        )
        orch = ChainOrchestrator(
            file_editor=fe,
            skill_manager=sm,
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
            memory=ConversationMemory(max_turns=4),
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
            memory=ConversationMemory(max_turns=4),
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
        with patch.dict(
            os.environ,
            {"JARVIS_ENV": "test", "JARVIS_TEST_TEMP_ROOT": str(self.repo_isolated_root)},
        ):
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

        export_double = _TrustedExportDouble()
        trusted_registry = ToolRegistry.default_core_registry().with_trusted_test_bindings(
            {"document_export": _TrustedExportDouble}
        )
        sm = SkillManager(
            registry=trusted_registry,
            core_skill_overrides={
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


if __name__ == "__main__":
    unittest.main()
