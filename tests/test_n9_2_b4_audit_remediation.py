"""Suite de remediación post-auditoría Argon para N9.2 B4 (ARG-B4-01, ARG-B4-04, ARG-B4-05).

Todas las pruebas se ejecutan de forma determinista y aislada respecto de `jarvis_system.log`,
`.env`, `data/` y hardware físico de voz (componentes de audio debidamente identificados con mocks).
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Optional
import unittest
from unittest.mock import MagicMock, patch
import uuid

from config import settings
import main as jarvis_main
from src.brain.brain_manager import BrainManager
from src.brain.goal_engine import GoalEngine
from src.brain.goal_models import GoalStatus, GoalType
from src.brain.goal_persistence import GoalStore
from src.brain.intent_router import IntentRouter
from src.brain.memory import ConversationMemory
from src.runtime import (
    ConsoleApprovalChannel,
    CoordinationStatus,
    JarvisRuntime,
    NaturalLanguageCoordinator,
    RuntimeState,
    SubsystemReadiness,
    VoiceApprovalChannel,
)
from src.runtime.readiness import (
    N5InspectionStatus,
    N5ReadinessReport,
    N8InspectionStatus,
    N8ReadinessReport,
    RuntimeReadiness,
    StartupInspectionResult,
)
from src.tools.skill_manager import SkillManager
from src.tools.tool_registry import (
    ExecutionChannel,
    MutabilityScope,
    ToolRegistry,
    ToolRiskLevel,
)
from tests.logger_isolation import IsolatedLoggingContext, snapshot_protected_paths


REPO_ROOT: Path = Path(settings.BASE_DIR).resolve()


def _make_readiness(
    *,
    input_mode: str = "TEXT",
    n5: SubsystemReadiness = SubsystemReadiness.READY_CLEAN,
    n8: SubsystemReadiness = SubsystemReadiness.READY_CLEAN,
) -> RuntimeReadiness:
    return RuntimeReadiness(
        input_mode=input_mode,
        n5=N5ReadinessReport(
            status=n5,
            inspection_status=(
                N5InspectionStatus.EMPTY_CLEAN
                if n5 in {SubsystemReadiness.READY, SubsystemReadiness.READY_CLEAN}
                else N5InspectionStatus.RECOVERY_FAILED
            ),
            blocking_reasons=()
            if n5 in {SubsystemReadiness.READY, SubsystemReadiness.READY_CLEAN}
            else ("N5 bloqueado en prueba",),
        ),
        n8=N8ReadinessReport(
            status=n8,
            inspection_status=(
                N8InspectionStatus.ABSENT_CLEAN
                if n8 == SubsystemReadiness.READY_CLEAN
                else (
                    N8InspectionStatus.READY_RECONCILED
                    if n8 == SubsystemReadiness.READY
                    else N8InspectionStatus.CORRUPT_DB
                )
            ),
            blocking_reasons=()
            if n8 in {SubsystemReadiness.READY, SubsystemReadiness.READY_CLEAN}
            else ("N8 bloqueado en prueba",),
        ),
    )


class _SpyLLM:
    """Doble de cerebro local determinista para verificar 0 llamadas indebidas."""

    def __init__(self) -> None:
        self.model_name = "spy-local-model"
        self.calls: list[str] = []

    def generate_response(self, prompt: str, system_prompt: Optional[str] = None, **_kw: Any) -> str:
        self.calls.append(prompt)
        return f"Respuesta conversacional segura: {prompt}"


class _AuditIsolatedBase(unittest.TestCase):
    """Aislamiento obligatorio de entorno, logging y directorios temporales."""

    def setUp(self) -> None:
        self._orig_env = os.environ.get("JARVIS_ENV")
        os.environ["JARVIS_ENV"] = "test"
        self._protected_before = snapshot_protected_paths()
        self.isolated_dir = REPO_ROOT / "temp" / "jarvis_test_isolated" / f"audit_b4_{uuid.uuid4().hex[:10]}"
        self.isolated_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir = Path(tempfile.mkdtemp(prefix="jarvis_b4_audit_log_"))
        self._log_ctx = IsolatedLoggingContext(self.log_dir / "audit_remediation.log")
        self._log_ctx.__enter__()
        self.addCleanup(self._cleanup_isolation)

    def _cleanup_isolation(self) -> None:
        try:
            self._log_ctx.__exit__(None, None, None)
        finally:
            if self._orig_env is None:
                os.environ.pop("JARVIS_ENV", None)
            else:
                os.environ["JARVIS_ENV"] = self._orig_env
            shutil.rmtree(self.isolated_dir, ignore_errors=True)
            shutil.rmtree(self.log_dir, ignore_errors=True)
            self.assertEqual(snapshot_protected_paths(), self._protected_before)


class TestArgB401SessionInitAndCleanup(_AuditIsolatedBase):
    """ARG-B4-01: cobertura total try/finally e idempotencia de cleanup en voz y consola.

    Nota explícita: las pruebas de `run_voice_session` sustituyen hardware físico
    (`WakeWordDetector`, `AudioRecorder`, `SpeechToText`, `TextToSpeech`, `SoundFX`, `JarvisTray`)
    por dobles deterministas (`mocks`).
    """

    def _build_bm(self, *, approval_channel: Optional[Any] = None) -> BrainManager:
        return BrainManager(
            initial_mode="OLLAMA",
            skill_manager=SkillManager(),
            memory=ConversationMemory(max_turns=4, storage_file=None, auto_save=False),
            ollama_brain=_SpyLLM(),  # type: ignore[arg-type]
            allow_cloud_fallback=False,
            lazy_init=True,
            approval_channel=approval_channel,
        )

    def test_01_voice_exception_before_local_runtime_does_not_close_uninitialized_resources(self) -> None:
        bm = self._build_bm()
        called_cleanup_on_none: list[str] = []

        orig_safe_close = jarvis_main._safe_close_resource

        def _spy_safe_close(res: Any, method_name: str, *, label: str) -> None:
            if res is not None:
                called_cleanup_on_none.append(label)
            orig_safe_close(res, method_name, label=label)

        with (
            patch.object(jarvis_main, "_safe_close_resource", side_effect=_spy_safe_close),
            patch.object(jarvis_main, "prepare_runtime_startup", side_effect=RuntimeError("boom_pre_runtime")),
        ):
            with self.assertRaisesRegex(RuntimeError, "boom_pre_runtime"):
                jarvis_main.run_voice_session(bm)

        self.assertEqual(called_cleanup_on_none, [])
        self.assertIsNone(bm.runtime)

    def test_02_exception_during_runtime_creation_cleans_partially_attached_runtime(self) -> None:
        # Voz: una subclase de JarvisRuntime falla tras `attach_runtime()` en `__init__`.
        bm_voice = self._build_bm()
        created_voice_rts: list[JarvisRuntime] = []

        class _BoomInitVoiceRT(JarvisRuntime):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                created_voice_rts.append(self)
                raise RuntimeError("boom_during_voice_rt_init")

        with patch.object(jarvis_main, "JarvisRuntime", _BoomInitVoiceRT):
            with self.assertRaisesRegex(RuntimeError, "boom_during_voice_rt_init"):
                jarvis_main.run_voice_session(
                    bm_voice,
                    runtime_readiness=_make_readiness(input_mode="VOICE"),
                    approval_channel=VoiceApprovalChannel(),
                )

        self.assertEqual(len(created_voice_rts), 1)
        self.assertEqual(created_voice_rts[0].state, RuntimeState.STOPPED)
        self.assertIsNone(bm_voice.runtime)

        # Consola: mismo escenario durante creación de runtime local.
        bm_console = self._build_bm()
        created_console_rts: list[JarvisRuntime] = []

        class _BoomInitConsoleRT(JarvisRuntime):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                created_console_rts.append(self)
                raise RuntimeError("boom_during_console_rt_init")

        with patch.object(jarvis_main, "JarvisRuntime", _BoomInitConsoleRT):
            with self.assertRaisesRegex(RuntimeError, "boom_during_console_rt_init"):
                jarvis_main.run_console_session(
                    bm_console,
                    runtime_readiness=_make_readiness(input_mode="TEXT"),
                    input_fn=lambda _p: "salir",
                    output_fn=lambda _m: None,
                )

        self.assertEqual(len(created_console_rts), 1)
        self.assertEqual(created_console_rts[0].state, RuntimeState.STOPPED)
        self.assertIsNone(bm_console.runtime)

    def test_03_voice_exception_after_partial_voice_resources_cleans_only_acquired(self) -> None:
        bm = self._build_bm()
        events: list[str] = []

        class _PartialWake:
            def __init__(self, **_kw: Any) -> None:
                events.append("wake_init")

            def stop(self) -> None:
                events.append("wake_stop")

        class _PartialRecorder:
            def __init__(self, **_kw: Any) -> None:
                events.append("rec_init")

            def close(self) -> None:
                events.append("rec_close")

        with (
            patch("src.audio.wake_word.WakeWordDetector", _PartialWake),
            patch("src.audio.recorder.AudioRecorder", _PartialRecorder),
            patch("src.audio.stt.SpeechToText", side_effect=RuntimeError("boom_stt_partial")),
        ):
            with self.assertRaisesRegex(RuntimeError, "boom_stt_partial"):
                jarvis_main.run_voice_session(
                    bm,
                    runtime_readiness=_make_readiness(input_mode="VOICE"),
                    approval_channel=VoiceApprovalChannel(),
                )

        self.assertIn("wake_stop", events)
        self.assertIn("rec_close", events)
        self.assertIsNone(bm.runtime)
        self.assertIsNone(bm._context_engine_provider)

    def test_04_voice_exception_on_intent_router_post_tray_triggers_full_cleanup(self) -> None:
        class _BoomIntentRouterBM(BrainManager):
            @property
            def intent_router(self) -> Any:
                raise RuntimeError("boom_accessing_intent_router")

        prev_ch = VoiceApprovalChannel()
        bm = _BoomIntentRouterBM(
            initial_mode="OLLAMA",
            skill_manager=SkillManager(),
            memory=ConversationMemory(max_turns=4, storage_file=None, auto_save=False),
            allow_cloud_fallback=False,
            lazy_init=True,
            approval_channel=prev_ch,
        )
        wake_mock = MagicMock()
        tts_mock = MagicMock()
        tray_mock = MagicMock()
        created_rts: list[JarvisRuntime] = []

        class _TrackedRT(JarvisRuntime):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                created_rts.append(self)

        with (
            patch.object(jarvis_main, "JarvisRuntime", _TrackedRT),
            patch("src.audio.wake_word.WakeWordDetector", return_value=wake_mock),
            patch("src.audio.recorder.AudioRecorder", return_value=MagicMock()),
            patch("src.audio.stt.SpeechToText", return_value=MagicMock()),
            patch("src.audio.tts.TextToSpeech", return_value=tts_mock),
            patch("src.audio.sfx.SoundFX", return_value=MagicMock()),
            patch("src.ui.tray.JarvisTray", return_value=tray_mock),
        ):
            with self.assertRaisesRegex(RuntimeError, "boom_accessing_intent_router"):
                jarvis_main.run_voice_session(
                    bm,
                    runtime_readiness=_make_readiness(input_mode="VOICE"),
                )

        self.assertEqual(len(created_rts), 1)
        self.assertEqual(created_rts[0].state, RuntimeState.STOPPED)
        self.assertIsNone(bm.runtime)
        self.assertIs(bm.approval_channel, prev_ch)
        wake_mock.stop.assert_called_once()
        tts_mock.close.assert_called_once()
        tray_mock.stop.assert_called_once()

    def test_05_exceptions_in_nl_config_and_component_association_clean_both_modes(self) -> None:
        # A) Voz: falla durante configure_nl_subsystems.
        bm_v1 = self._build_bm()
        bm_v1.configure_nl_subsystems = MagicMock(side_effect=RuntimeError("boom_voice_nl_cfg"))  # type: ignore[method-assign]
        with self.assertRaisesRegex(RuntimeError, "boom_voice_nl_cfg"):
            jarvis_main.run_voice_session(bm_v1, runtime_readiness=_make_readiness(input_mode="VOICE"))
        self.assertIsNone(bm_v1.runtime)

        # B) Consola: falla durante configure_nl_subsystems previo al bucle.
        bm_c1 = self._build_bm()
        bm_c1.configure_nl_subsystems = MagicMock(side_effect=RuntimeError("boom_console_nl_cfg"))  # type: ignore[method-assign]
        with self.assertRaisesRegex(RuntimeError, "boom_console_nl_cfg"):
            jarvis_main.run_console_session(
                bm_c1,
                runtime_readiness=_make_readiness(input_mode="TEXT"),
                input_fn=lambda _p: "salir",
                output_fn=lambda _m: None,
            )
        self.assertIsNone(bm_c1.runtime)

        # C) Consola: falla durante asociación posterior (`resolve_runtime_n5_journal_dir`).
        bm_c2 = self._build_bm()
        with patch.object(
            jarvis_main,
            "resolve_runtime_n5_journal_dir",
            side_effect=RuntimeError("boom_console_assoc"),
        ):
            with self.assertRaisesRegex(RuntimeError, "boom_console_assoc"):
                jarvis_main.run_console_session(
                    bm_c2,
                    runtime_readiness=_make_readiness(input_mode="TEXT"),
                    input_fn=lambda _p: "salir",
                    output_fn=lambda _m: None,
                )
        self.assertIsNone(bm_c2.runtime)

        # D) Consola: falla en output_fn de cabecera previo al while.
        bm_c3 = self._build_bm()
        with self.assertRaisesRegex(RuntimeError, "boom_banner_output"):
            jarvis_main.run_console_session(
                bm_c3,
                runtime_readiness=_make_readiness(input_mode="TEXT"),
                input_fn=lambda _p: "salir",
                output_fn=lambda _m: (_ for _ in ()).throw(RuntimeError("boom_banner_output")),
            )
        self.assertIsNone(bm_c3.runtime)

    def test_06_cleanup_failure_never_masks_original_exception_and_second_cleanup_is_safe(self) -> None:
        # 1) Voz: la excepción original debe preservarse aunque `wake.stop()`, `clear_nl_subsystems()`
        # y `runtime.shutdown()` fallen dentro del cleanup; además verificamos segunda llamada idempotente.
        bm = self._build_bm()
        shutdown_calls = 0

        class _ExplodingCleanupRT(JarvisRuntime):
            def shutdown(self) -> None:
                nonlocal shutdown_calls
                shutdown_calls += 1
                raise RuntimeError(f"boom_in_shutdown_call_{shutdown_calls}")

        wake_mock = MagicMock()
        wake_mock.stop.side_effect = RuntimeError("boom_in_wake_stop")
        tts_mock = MagicMock()
        tray_mock = MagicMock()

        orig_clear_nl = bm.clear_nl_subsystems

        def _boom_clear_nl() -> None:
            orig_clear_nl()
            raise RuntimeError("boom_in_clear_nl")

        bm.clear_nl_subsystems = _boom_clear_nl  # type: ignore[method-assign]

        captured_rt_holder: list[_ExplodingCleanupRT] = []

        class _CaptureRT(_ExplodingCleanupRT):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                captured_rt_holder.append(self)

        with (
            patch.object(jarvis_main, "JarvisRuntime", _CaptureRT),
            patch("src.audio.wake_word.WakeWordDetector", return_value=wake_mock),
            patch("src.audio.recorder.AudioRecorder", return_value=MagicMock()),
            patch("src.audio.stt.SpeechToText", return_value=MagicMock()),
            patch("src.audio.tts.TextToSpeech", return_value=tts_mock),
            patch("src.audio.sfx.SoundFX", return_value=MagicMock()),
            patch("src.ui.tray.JarvisTray", side_effect=RuntimeError("ORIGIN_VOICE_INIT_ERROR")),
        ):
            with self.assertRaisesRegex(RuntimeError, "ORIGIN_VOICE_INIT_ERROR"):
                jarvis_main.run_voice_session(bm, runtime_readiness=_make_readiness(input_mode="VOICE"))

        self.assertEqual(shutdown_calls, 1)
        wake_mock.stop.assert_called_once()
        tts_mock.close.assert_called_once()
        self.assertIsNone(bm.runtime)

        # Segunda invocación de cierre explícito en el recurso individual no oculta ni re-rompe el estado.
        jarvis_main._safe_close_resource(wake_mock, "stop", label="WakeWordDetector segunda llamada")
        self.assertEqual(wake_mock.stop.call_count, 2)

        # Segunda llamada a JarvisRuntime.shutdown real tras un ciclo completo también es idempotente.
        rt_idemp = JarvisRuntime(self._build_bm(), input_mode="TEXT", output_fn=lambda _m: None)
        rt_idemp.initialize(lambda _m, *, input_mode: StartupInspectionResult(readiness=_make_readiness()))
        rt_idemp.shutdown()
        rt_idemp.shutdown()
        self.assertEqual(rt_idemp.state, RuntimeState.STOPPED)

        # 2) Consola: falla cleanup interno sin ocultar excepción original.
        bm_con = self._build_bm()
        bm_con.clear_nl_subsystems = MagicMock(side_effect=RuntimeError("boom_console_clear_nl"))  # type: ignore[method-assign]
        with self.assertRaisesRegex(RuntimeError, "ORIGIN_CONSOLE_INPUT_ERROR"):
            jarvis_main.run_console_session(
                bm_con,
                runtime_readiness=_make_readiness(input_mode="TEXT"),
                input_fn=lambda _p: (_ for _ in ()).throw(RuntimeError("ORIGIN_CONSOLE_INPUT_ERROR")),
                output_fn=lambda _m: None,
            )
        self.assertIsNone(bm_con.runtime)

    def test_07_successful_sessions_work_and_text_mode_stays_free_of_audio_imports(self) -> None:
        # Subproceso limpio verificando que modo texto no importa módulos pesados de voz/audio.
        probe_code = (
            "import json, os, sys; "
            "os.environ['JARVIS_ENV']='test'; "
            "import main; "
            "from src.brain.brain_manager import BrainManager; "
            "from src.brain.memory import ConversationMemory; "
            "from src.tools.skill_manager import SkillManager; "
            "from src.runtime.readiness import N5InspectionStatus, N5ReadinessReport, "
            "N8InspectionStatus, N8ReadinessReport, RuntimeReadiness, SubsystemReadiness; "
            "rd = RuntimeReadiness(input_mode='TEXT', "
            "n5=N5ReadinessReport(status=SubsystemReadiness.READY_CLEAN, inspection_status=N5InspectionStatus.EMPTY_CLEAN), "
            "n8=N8ReadinessReport(status=SubsystemReadiness.READY_CLEAN, inspection_status=N8InspectionStatus.ABSENT_CLEAN)); "
            "bm = BrainManager(initial_mode='OLLAMA', skill_manager=SkillManager(), "
            "memory=ConversationMemory(max_turns=4, storage_file=None, auto_save=False), allow_cloud_fallback=False, lazy_init=True); "
            "cmds = iter(['salir']); "
            "main.run_console_session(bm, enable_tts=False, runtime_readiness=rd, input_fn=lambda _p: next(cmds), output_fn=lambda _m: None); "
            "audio_mods = sorted(m for m in sys.modules if m.startswith(('src.audio', 'faster_whisper', 'openwakeword', 'sounddevice'))); "
            "print('AUDIO_MODS=' + json.dumps(audio_mods)); "
            "assert bm.runtime is None"
        )
        env = os.environ.copy()
        env["JARVIS_ENV"] = "test"
        env["JARVIS_LOG_FILE"] = str(self.log_dir / "text_lazy_subproc.log")
        proc = subprocess.run(
            [sys.executable, "-c", probe_code],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        self.assertIn("AUDIO_MODS=[]", proc.stdout)


class TestArgB404GoalClarifications(_AuditIsolatedBase):
    """ARG-B4-04: resolución limpia de aclaraciones N6 sin reactivar pronombres deícticos."""

    def _build_coordinator_and_bm(
        self,
        *,
        memory_engine: Optional[Any] = None,
    ) -> tuple[BrainManager, GoalEngine, NaturalLanguageCoordinator]:
        reg = ToolRegistry.default_core_registry()
        sm = SkillManager(registry=reg)
        spy_llm = _SpyLLM()
        bm = BrainManager(
            initial_mode="OLLAMA",
            skill_manager=sm,
            memory=ConversationMemory(max_turns=6, storage_file=None, auto_save=False),
            ollama_brain=spy_llm,  # type: ignore[arg-type]
            allow_cloud_fallback=False,
            lazy_init=True,
        )
        ge = GoalEngine(
            skill_manager=sm,
            brain_manager=bm,
            goal_store=GoalStore(store_dir=self.isolated_dir / f"goals_{uuid.uuid4().hex[:6]}"),
            memory_engine=memory_engine,
            use_ai=False,
        )
        bm.configure_nl_subsystems(goal_engine_provider=lambda: ge)
        return bm, ge, bm._get_or_create_nl_coordinator(voice_mode=False)

    def test_01_positive_clarifications_resolve_without_retriggering_original_deixis(self) -> None:
        # Caso positivo 1: "Analizá este objetivo y proponeme un plan" -> "Mejorar el rendimiento de mi PC"
        bm1, ge1, coord1 = self._build_coordinator_and_bm()
        t1 = bm1.process_turn("Analizá este objetivo y proponeme un plan")
        self.assertEqual(t1.selection_source, "NL_CLARIFICATION")
        self.assertTrue(coord1.has_pending_goal_clarification)
        self.assertIsNone(ge1._pending_clarification_goal)

        t2 = bm1.process_turn("Mejorar el rendimiento de mi PC")
        self.assertEqual(t2.selection_source, "NL_GOAL_PLAN_N6")
        assert t2.coordination_result is not None
        self.assertEqual(t2.coordination_result.status, CoordinationStatus.PLAN_READY)
        self.assertTrue(t2.coordination_result.plan_ready)
        self.assertFalse(t2.coordination_result.authorized)
        self.assertFalse(t2.coordination_result.action_executed)
        self.assertFalse(coord1.has_pending_goal_clarification)
        assert t2.coordination_result.plan is not None
        self.assertEqual(t2.coordination_result.plan.goal.goal_type, GoalType.OPTIMIZATION)
        self.assertFalse(ge1.understanding.use_ai)

        # Caso positivo 2: "Analizá este objetivo y proponeme un plan" -> "Es para Blender" con contexto pendiente
        bm2, _ge2, coord2 = self._build_coordinator_and_bm()
        t_amb2 = bm2.process_turn("Analizá este objetivo y proponeme un plan")
        self.assertTrue(t_amb2.coordination_result.needs_clarification)
        t_blender = bm2.process_turn("Es para Blender")
        self.assertEqual(t_blender.selection_source, "NL_GOAL_PLAN_N6")
        assert t_blender.coordination_result is not None and t_blender.coordination_result.plan is not None
        self.assertEqual(t_blender.coordination_result.plan.goal.context.target_app, "blender")
        self.assertFalse(t_blender.coordination_result.authorized)
        self.assertFalse(t_blender.coordination_result.action_executed)
        self.assertFalse(coord2.has_pending_goal_clarification)

        # Contraste esencial: "Es para Blender" SIN contexto pendiente no fabrica objetivo ni plan N6.
        bm_cold, _ge_cold, coord_cold = self._build_coordinator_and_bm()
        t_cold_chat = bm_cold.process_turn("Es para Blender")
        self.assertNotEqual(t_cold_chat.selection_source, "NL_GOAL_PLAN_N6")
        self.assertEqual(coord_cold.clarify_pending_goal("Es para Blender").status, CoordinationStatus.FAILED)

        # Caso positivo 3 y 4: ancla explícita de programa/archivo + meta general concreta.
        bm3, _ge3, _coord3 = self._build_coordinator_and_bm()
        self.assertTrue(bm3.process_turn("Quiero que analices este programa").coordination_result.needs_clarification)
        t_np = bm3.process_turn("El programa es DaVinci Resolve")
        self.assertEqual(t_np.coordination_result.status, CoordinationStatus.PLAN_READY)
        assert t_np.coordination_result.plan is not None
        self.assertEqual(t_np.coordination_result.plan.goal.context.target_app, "davinci resolve")

        bm4, _ge4, _coord4 = self._build_coordinator_and_bm()
        self.assertTrue(bm4.process_turn("Analizá esta meta y proponeme un plan").coordination_result.needs_clarification)
        t_gen = bm4.process_turn("Diagnosticar por qué Windows usa demasiada memoria RAM")
        self.assertEqual(t_gen.coordination_result.status, CoordinationStatus.PLAN_READY)

    def test_02_negative_clarifications_stay_needs_clarification_without_n8_or_execution(self) -> None:
        mock_n8 = MagicMock()
        mock_n8.allow_history_reads = True

        # "La meta anterior" y "Eso mismo" en frío -> NEEDS_CLARIFICATION y 0 consultas N8.
        _bm0, _ge0, coord0 = self._build_coordinator_and_bm(memory_engine=mock_n8)
        for amb_req in ("Analizá la meta anterior", "Completá la meta anterior", "La meta anterior", "Eso mismo"):
            with self.subTest(amb_req=amb_req):
                res = coord0.coordinate(amb_req)
                self.assertEqual(res.status, CoordinationStatus.NEEDS_CLARIFICATION)
                self.assertTrue(res.needs_clarification)
                self.assertIsNone(res.plan)
                self.assertFalse(res.action_executed)
                mock_n8.retrieve.assert_not_called()

        # Respuestas insuficientes, genéricas, vacías, contradictorias y aún deícticas tras pedido ambiguo.
        negative_replies = (
            "",
            "   ",
            "La meta anterior",
            "Eso mismo",
            "Lo mismo",
            "Ayuda",
            "Cualquiera",
            "Mejor",
            "No sé",
            "Un programa",
            "Ese juego",
            "No quiero optimizar nada",
            "Solo lectura pero editá config.ini",
            "Es para Blender pero no para Blender",
        )
        bm, ge, coord = self._build_coordinator_and_bm(memory_engine=mock_n8)
        for reply in negative_replies:
            with self.subTest(reply=reply):
                coord.clear_pending_clarification()
                res_init = coord.coordinate("Analizá este objetivo y proponeme un plan")
                self.assertEqual(res_init.status, CoordinationStatus.NEEDS_CLARIFICATION)

                res_reply = coord.clarify_pending_goal(reply)
                self.assertEqual(res_reply.status, CoordinationStatus.NEEDS_CLARIFICATION)
                self.assertTrue(res_reply.needs_clarification)
                self.assertIsNone(res_reply.plan)
                self.assertFalse(res_reply.action_executed)
                self.assertFalse(res_reply.authorized)
                self.assertIsNone(ge._active_plan)
                mock_n8.retrieve.assert_not_called()

        # Pedido sobre archivo concreto + respuesta de app sin ruta -> insuficiente, sigue pidiendo ruta.
        coord.clear_pending_clarification()
        _ = coord.coordinate("Editá el archivo anterior")
        res_file_app = coord.clarify_pending_goal("Es para Blender")
        self.assertEqual(res_file_app.status, CoordinationStatus.NEEDS_CLARIFICATION)
        self.assertIsNone(res_file_app.plan)

        # Camino directo en GoalUnderstandingEngine cuando existe `Goal` pendiente en GoalEngine.
        goal_obj = ge.understanding.interpret("Analizá este objetivo sin modificar archivos")
        self.assertTrue(goal_obj.needs_clarification)
        clar_bad = ge.understanding.apply_clarification(goal_obj, "La meta anterior", run_ai_enrichment=False)
        self.assertTrue(clar_bad.needs_clarification)
        self.assertEqual(clar_bad.status, GoalStatus.AWAITING_CLARIFICATION)
        clar_good = ge.understanding.apply_clarification(goal_obj, "Mejorar el rendimiento de mi PC", run_ai_enrichment=False)
        self.assertFalse(clar_good.needs_clarification)
        self.assertTrue(clar_good.constraints.read_only)
        self.assertFalse(clar_good.constraints.allow_file_modifications)


class TestArgB405ToolRegistryFailClosed(_AuditIsolatedBase):
    """ARG-B4-05: validación fail-closed del ToolRegistry en cold-start, skill_manager=None e incompletos."""

    @staticmethod
    def _incomplete_registry_without_defs() -> ToolRegistry:
        reg = ToolRegistry.__new__(ToolRegistry)
        reg._trusted_test_bindings = {}
        return reg

    def test_01_skill_manager_none_with_invalid_or_absent_registry_blocks_core_tools(self) -> None:
        empty_router = IntentRouter(llm=None, tools=[], registry=ToolRegistry.default_core_registry())  # type: ignore[arg-type]
        normal_reg = ToolRegistry.default_core_registry()
        normal_router = IntentRouter(llm=None, tools=normal_reg.export_tools_schema(), registry=normal_reg)  # type: ignore[arg-type]

        for label, bad_reg in (
            ("absent_none", None),
            ("corrupt_str", "corrupto"),
            ("incomplete_struct", self._incomplete_registry_without_defs()),
        ):
            for router in (empty_router, normal_router):
                coord = NaturalLanguageCoordinator(
                    intent_router=router,
                    tool_registry=bad_reg,
                    skill_manager=None,
                )
                for tool_prompt in ("¿Qué hora es?", "Abrí el Bloc de notas", "Abrí", "Buscá en Google"):
                    with self.subTest(label=label, prompt=tool_prompt):
                        res = coord.coordinate(tool_prompt)
                        self.assertEqual(res.status, CoordinationStatus.FAILED)
                        self.assertFalse(res.delegate_to_conversation)
                        self.assertTrue(str(res.reason or "").startswith("invalid_tool_registry"))
                        self.assertFalse(res.action_executed)

                # Conversación normal y frases incompletas SIN intención de herramienta no se bloquean.
                for safe_phrase in ("Hola JARVIS", "Quiero", "Estaba pensando en", "Explicame algo"):
                    with self.subTest(label=label, safe_phrase=safe_phrase):
                        res_chat = coord.coordinate(safe_phrase)
                        self.assertEqual(res_chat.status, CoordinationStatus.INTERPRETED)
                        self.assertTrue(res_chat.delegate_to_conversation)

    def test_02_empty_and_partial_registries_preserve_chat_and_block_unregistered_tools(self) -> None:
        # Contrato arquitectónico: ToolRegistry() vacío es estructuralmente válido (0 tools habilitadas),
        # admite conversación legítima pero jamás permite herramientas no registradas delegar al LLM.
        empty_reg = ToolRegistry()
        self.assertEqual(empty_reg.list_tools(), ())
        empty_router = IntentRouter(llm=None, tools=[], registry=empty_reg)  # type: ignore[arg-type]
        coord_empty = NaturalLanguageCoordinator(
            intent_router=empty_router,
            tool_registry=empty_reg,
            skill_manager=None,
        )

        self.assertTrue(coord_empty.coordinate("Hola JARVIS").delegate_to_conversation)
        self.assertTrue(coord_empty.coordinate("Quiero").delegate_to_conversation)
        for attempt in ("¿Qué hora es?", "Abrí el Bloc de notas", "Abrí", "Buscá en Google"):
            with self.subTest(attempt=attempt):
                res = coord_empty.coordinate(attempt)
                self.assertEqual(res.status, CoordinationStatus.REJECTED)
                self.assertTrue(res.rejected)
                self.assertFalse(res.delegate_to_conversation)
                self.assertIn("empty", str(res.reason or ""))

        # Registry válido parcial (solo `system_info`, sin `app_launcher` ni `web_search`).
        core_reg = ToolRegistry.default_core_registry()
        info_defn = core_reg.get("system_info")
        assert info_defn is not None
        partial_reg = ToolRegistry(definitions=(info_defn,))
        partial_router = IntentRouter(llm=None, tools=partial_reg.export_tools_schema(), registry=partial_reg)  # type: ignore[arg-type]
        coord_partial = NaturalLanguageCoordinator(
            intent_router=partial_router,
            tool_registry=partial_reg,
            skill_manager=None,
        )
        res_ok_info = coord_partial.coordinate("Decime el estado del sistema")
        self.assertEqual(res_ok_info.status, CoordinationStatus.INTERPRETED)
        self.assertFalse(res_ok_info.delegate_to_conversation)
        res_missing = coord_partial.coordinate("Abrí")
        self.assertEqual(res_missing.status, CoordinationStatus.REJECTED)
        self.assertFalse(res_missing.delegate_to_conversation)

    def test_03_cold_start_and_hot_corruption_in_brain_manager_never_reach_llm(self) -> None:
        # 1) Cold-start real: primera interacción sin turno previo con `sm._registry = "corrupto"`.
        for prompt in ("¿Qué hora es?", "Abrí", "Buscá en Google", "Abrí este programa"):
            with self.subTest(cold_prompt=prompt):
                sm = SkillManager()
                sm._registry = "corrupto"  # type: ignore[assignment]
                spy_llm = _SpyLLM()
                bm = BrainManager(
                    initial_mode="OLLAMA",
                    skill_manager=sm,
                    memory=ConversationMemory(max_turns=4, storage_file=None, auto_save=False),
                    ollama_brain=spy_llm,  # type: ignore[arg-type]
                    allow_cloud_fallback=False,
                    lazy_init=True,
                )
                turn = bm.process_turn(prompt)
                self.assertTrue(turn.is_error)
                self.assertEqual(turn.selection_source, "RUNTIME_READINESS_BLOCK")
                self.assertEqual(spy_llm.calls, [])

        # Conversación legítima sigue funcionando con catálogo válido sin falsos positivos.
        spy_ok = _SpyLLM()
        bm_ok = BrainManager(
            initial_mode="OLLAMA",
            skill_manager=SkillManager(),
            memory=ConversationMemory(max_turns=4, storage_file=None, auto_save=False),
            ollama_brain=spy_ok,  # type: ignore[arg-type]
            allow_cloud_fallback=False,
            lazy_init=True,
        )
        t_chat = bm_ok.process_turn("Hola JARVIS")
        self.assertFalse(t_chat.is_error)
        self.assertEqual(len(spy_ok.calls), 1)

        # 2) Corrupción en caliente tras turno válido.
        t_valid = bm_ok.process_turn("¿Qué hora es?")
        self.assertFalse(t_valid.is_error)
        self.assertEqual(t_valid.skill_name, "system_time")

        assert bm_ok.skill_manager is not None
        bm_ok.skill_manager._registry = "corrupto"  # type: ignore[assignment]
        for hot_prompt in ("¿Qué hora es?", "Abrí", "Buscá en Google"):
            with self.subTest(hot_prompt=hot_prompt):
                t_hot = bm_ok.process_turn(hot_prompt)
                self.assertTrue(t_hot.is_error)
                self.assertEqual(t_hot.selection_source, "RUNTIME_READINESS_BLOCK")
                self.assertEqual(len(spy_ok.calls), 1)

    def test_04_core_tool_registry_metadata_and_authorities_remain_unmodified(self) -> None:
        reg = ToolRegistry.default_core_registry()
        self.assertEqual(len(reg.list_tools()), 12)
        fe = reg.get("file_editor")
        ws = reg.get("web_search")
        ap = reg.get("app_launcher")
        de = reg.get("document_export")
        assert fe is not None and ws is not None and ap is not None and de is not None
        self.assertEqual(fe.default_channels, frozenset())
        modify_rule = fe.resolve_action_rule("modify")
        assert modify_rule is not None
        self.assertEqual(modify_rule.allowed_channels, frozenset({ExecutionChannel.GOVERNED_N5_CHAIN}))
        self.assertEqual(de.default_channels, frozenset({ExecutionChannel.GOAL_SUPERVISOR}))
        self.assertEqual(ws.default_risk, ToolRiskLevel.SENSITIVE_OPERATION)
        self.assertEqual(ws.default_mutability, MutabilityScope.SYSTEM_STATE)
        self.assertTrue(ws.requires_approval_by_default)
        self.assertTrue(ap.requires_approval_by_default)


if __name__ == "__main__":
    unittest.main(verbosity=2)
