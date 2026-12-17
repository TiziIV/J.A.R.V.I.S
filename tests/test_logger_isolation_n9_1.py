"""Pruebas obligatorias de aislamiento del logger productivo (N9.1 / Tarea 4).

Verifica los requisitos de las secciones 4.3 y 9.A:
1. Una ejecución representativa de las suites focalizadas bajo configuración aislada emite
   los logs esperados hacia el destino temporal sin alterar `jarvis_system.log` (ni su tamaño
   ni su SHA-256 reales previos a la prueba).
2. Protección integral del logger raíz, loggers con nombre, handlers heredados/propagación,
   handlers duplicados, handlers abiertos preexistentes y handlers temporales creados en prueba.
3. Cierre determinista de handlers temporales y restauración exacta de niveles, propagación,
   filtros y handlers originales incluso cuando ocurren excepciones en setup, cuerpo o teardown.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from config import settings
import main as jarvis_main
from src.brain.brain_manager import BrainManager
from src.brain.memory import ConversationMemory
from src.runtime.approval import ConsoleApprovalChannel, VoiceApprovalChannel
from src.runtime.jarvis_runtime import JarvisRuntime, RuntimeState
from src.runtime.readiness import SubsystemReadiness, evaluate_runtime_startup, is_mutable_skill_call
from src.tools.skill_manager import SkillManager
from src.tools.tool_registry import ToolRegistry
from src.utils.logger import LOG_FILE_PATH, setup_logger
from tests.logger_isolation import IsolatedLoggingContext, snapshot_protected_paths


REPO_ROOT: Path = Path(settings.BASE_DIR).resolve()


class TestLoggerIsolationN91(unittest.TestCase):
    """Certifica el aislamiento determinista del logger y la preservación de `jarvis_system.log`."""

    def setUp(self) -> None:
        self._baseline_protected = snapshot_protected_paths(base_dir=REPO_ROOT)

    def tearDown(self) -> None:
        after = snapshot_protected_paths(base_dir=REPO_ROOT)
        self.assertEqual(
            after,
            self._baseline_protected,
            "Los archivos protegidos (incluido `jarvis_system.log`) cambiaron durante la prueba.",
        )

    def test_01_representative_focal_execution_writes_to_temp_and_preserves_prod_log_hash(self) -> None:
        """4.3 + 9.A: Escenario representativo emite logs al destino temporal sin mutar `jarvis_system.log`."""
        before_snap = snapshot_protected_paths(base_dir=REPO_ROOT)
        prod_log_before = before_snap["jarvis_system.log"]

        with tempfile.TemporaryDirectory(prefix="jarvis_iso_cert_") as tmp:
            tmp_path = Path(tmp).resolve()
            corrupt_db = tmp_path / "corrupt_experiences.db"
            corrupt_db.write_bytes(b"NOT_A_VALID_SQLITE_HEADER")
            missing_tx_dir = tmp_path / "missing_transactions"

            with IsolatedLoggingContext(tmp_path / "logs") as iso_ctx:
                iso_handler = iso_ctx.isolated_file_handler
                self.assertIsNotNone(iso_handler)
                assert iso_handler is not None

                bm = BrainManager(
                    initial_mode="OLLAMA",
                    skill_manager=SkillManager(),
                    memory=ConversationMemory(max_turns=4, storage_file=None, auto_save=False),
                    allow_cloud_fallback=False,
                    lazy_init=True,
                )
                runtime = JarvisRuntime(
                    bm,
                    input_mode="TEXT",
                    input_fn=lambda _p: "salir",
                    output_fn=lambda _m: None,
                )
                startup_res = runtime.initialize(
                    lambda mgr, *, input_mode: evaluate_runtime_startup(
                        input_mode=input_mode,
                        brain_manager=mgr,
                        journal_dir=missing_tx_dir,
                        db_path=corrupt_db,
                    )
                )
                self.assertEqual(runtime.state, RuntimeState.DEGRADED)
                self.assertEqual(startup_res.readiness.n8_status, SubsystemReadiness.BLOCKED)

                # Simula emisión de logs de clasificación fail-closed (como en ToolRegistry B3 / Readiness).
                with patch.object(
                    ToolRegistry,
                    "is_mutable_call",
                    side_effect=RuntimeError("Fallo simulado de clasificación aislada"),
                ):
                    self.assertTrue(is_mutable_skill_call("system_time", {}))

                # Simula también emisión de sesión consola sobre el mismo runtime.
                cmds = iter(["salir"])
                jarvis_main.run_console_session(
                    bm,
                    enable_tts=False,
                    input_fn=lambda _p: next(cmds),
                    output_fn=lambda _m: None,
                    runtime_readiness=runtime.readiness,
                    approval_channel=runtime.require_approval_channel(),
                    journal_dir=missing_tx_dir,
                    db_path=corrupt_db,
                )
                runtime.shutdown()

            # Tras salir del contexto, el FileHandler temporal debe estar cerrado (`stream is None`).
            self.assertIsNone(iso_handler.stream)
            self.assertTrue(iso_ctx.log_file.exists())
            log_text = iso_ctx.log_file.read_text(encoding="utf-8")
            self.assertIn("Inspección N8 bloqueada (CORRUPT_DB)", log_text)
            self.assertIn("Memoria a largo plazo N8 no disponible", log_text)
            self.assertIn("Bloqueo preventivo (fail-closed) al clasificar mutabilidad", log_text)

        after_snap = snapshot_protected_paths(base_dir=REPO_ROOT)
        self.assertEqual(after_snap["jarvis_system.log"], prod_log_before)
        self.assertEqual(after_snap, before_snap)

    def test_02_subprocess_import_delay_and_explicit_log_config_preserve_real_log(self) -> None:
        """Verifica en subprocesos limpios: importación con `delay=True` y `setup_logger(log_file=...)`."""
        before_log = snapshot_protected_paths(base_dir=REPO_ROOT)["jarvis_system.log"]

        with tempfile.TemporaryDirectory(prefix="jarvis_iso_sub_") as tmp:
            tmp_path = Path(tmp).resolve()
            sub_log = tmp_path / "subprocess_isolated.log"

            # Subproceso A: importar main y runtime sin loguear no abre ni modifica `jarvis_system.log`.
            probe_import_only = (
                "import logging, json; "
                "import main; "
                "from src.runtime import JarvisRuntime; "
                "from src.utils.logger import logger; "
                "fhs = [h for h in logger.handlers if isinstance(h, logging.FileHandler)]; "
                "streams_open = [h.stream is not None for h in fhs]; "
                "print(json.dumps({'fh_count': len(fhs), 'streams_open': streams_open}))"
            )
            p_import = subprocess.run(
                [sys.executable, "-B", "-c", probe_import_only],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(p_import.returncode, 0, msg=p_import.stderr or p_import.stdout)
            payload_import = json.loads(p_import.stdout.strip().splitlines()[-1])
            self.assertEqual(payload_import["fh_count"], 1)
            self.assertEqual(payload_import["streams_open"], [False])

            # Subproceso B: configuración explícita con `setup_logger(..., log_file=sub_log, replace_handlers=True)`.
            probe_explicit = (
                "import logging; "
                "from pathlib import Path; "
                "from src.utils.logger import setup_logger, logger; "
                f"setup_logger('JARVIS', log_file={str(sub_log)!r}, stream=None, replace_handlers=True, delay=False); "
                "from src.brain.brain_manager import BrainManager; "
                "from src.brain.memory import ConversationMemory; "
                "from src.runtime import JarvisRuntime, evaluate_runtime_startup; "
                "from src.tools.skill_manager import SkillManager; "
                f"tx_dir = Path({str(tmp_path / 'tx')!r}); "
                f"db_file = Path({str(tmp_path / 'exp.db')!r}); "
                "bm = BrainManager(initial_mode='OLLAMA', skill_manager=SkillManager(), "
                "memory=ConversationMemory(max_turns=2, storage_file=None, auto_save=False), lazy_init=True); "
                "rt = JarvisRuntime(bm, input_mode='TEXT'); "
                "rt.initialize(lambda m, *, input_mode: evaluate_runtime_startup("
                "input_mode=input_mode, brain_manager=m, journal_dir=tx_dir, db_path=db_file)); "
                "logger.info('Subproceso aislado certificado'); "
                "rt.shutdown(); "
                "logging.shutdown()"
            )
            p_explicit = subprocess.run(
                [sys.executable, "-B", "-c", probe_explicit],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(p_explicit.returncode, 0, msg=p_explicit.stderr or p_explicit.stdout)
            self.assertTrue(sub_log.exists())
            sub_content = sub_log.read_text(encoding="utf-8")
            self.assertIn("RuntimeReadiness [TEXT]", sub_content)
            self.assertIn("Subproceso aislado certificado", sub_content)

        after_log = snapshot_protected_paths(base_dir=REPO_ROOT)["jarvis_system.log"]
        self.assertEqual(after_log, before_log)

    def test_03_restores_root_named_inherited_levels_propagation_and_preexisting_handlers(self) -> None:
        """9.A: Preserva handlers abiertos previos y restaura root, loggers con nombre, nivel y propagación."""
        root_logger = logging.getLogger()
        jarvis_logger = logging.getLogger("JARVIS")
        named_logger = logging.getLogger("jarvis.memory.capture")
        child_logger = logging.getLogger("JARVIS.subcomponent")

        saved_root = (
            list(root_logger.handlers),
            root_logger.level,
            root_logger.propagate,
            list(root_logger.filters),
        )
        saved_jarvis = (
            list(jarvis_logger.handlers),
            jarvis_logger.level,
            jarvis_logger.propagate,
            list(jarvis_logger.filters),
        )
        saved_named = (
            list(named_logger.handlers),
            named_logger.level,
            named_logger.propagate,
            list(named_logger.filters),
        )
        saved_child = (
            list(child_logger.handlers),
            child_logger.level,
            child_logger.propagate,
            list(child_logger.filters),
        )

        with tempfile.TemporaryDirectory(prefix="jarvis_iso_restore_") as tmp:
            tmp_path = Path(tmp).resolve()
            pre_root_file = tmp_path / "preexisting_root.log"
            pre_jarvis_file = tmp_path / "preexisting_jarvis.log"
            pre_root_fh = logging.FileHandler(pre_root_file, encoding="utf-8", delay=False)
            pre_jarvis_fh = logging.FileHandler(pre_jarvis_file, encoding="utf-8", delay=False)
            custom_filter = logging.Filter("JARVIS")
            try:
                root_logger.handlers = [pre_root_fh]
                root_logger.setLevel(logging.WARNING)
                root_logger.addFilter(custom_filter)

                jarvis_logger.handlers = [pre_jarvis_fh]
                jarvis_logger.setLevel(logging.INFO)
                jarvis_logger.propagate = False

                named_logger.handlers = []
                named_logger.setLevel(logging.DEBUG)
                named_logger.propagate = True

                child_logger.handlers = []
                child_logger.setLevel(logging.INFO)
                child_logger.propagate = True

                with IsolatedLoggingContext(tmp_path / "isolated_run") as ctx:
                    # Los handlers preexistentes externos se desacoplan SIN cerrarse.
                    self.assertIsNotNone(pre_root_fh.stream)
                    self.assertIsNotNone(pre_jarvis_fh.stream)
                    self.assertNotIn(pre_root_fh, root_logger.handlers)
                    self.assertNotIn(pre_jarvis_fh, jarvis_logger.handlers)

                    # Mutar niveles/propagación dentro del test no debe persistir al salir.
                    jarvis_logger.setLevel(logging.DEBUG)
                    named_logger.setLevel(logging.ERROR)
                    named_logger.propagate = False

                    jarvis_logger.info("mensaje_jarvis_aislado")
                    child_logger.info("mensaje_heredado_aislado")
                    named_logger.error("mensaje_named_aislado")
                    root_logger.warning("mensaje_root_aislado")

                # Al salir: handler temporal cerrado y estado exacto restaurado.
                assert ctx.isolated_file_handler is not None
                self.assertIsNone(ctx.isolated_file_handler.stream)
                self.assertIsNotNone(pre_root_fh.stream)
                self.assertIsNotNone(pre_jarvis_fh.stream)

                self.assertEqual(root_logger.handlers, [pre_root_fh])
                self.assertEqual(root_logger.level, logging.WARNING)
                self.assertIn(custom_filter, root_logger.filters)

                self.assertEqual(jarvis_logger.handlers, [pre_jarvis_fh])
                self.assertEqual(jarvis_logger.level, logging.INFO)
                self.assertFalse(jarvis_logger.propagate)

                self.assertEqual(named_logger.level, logging.DEBUG)
                self.assertTrue(named_logger.propagate)

                self.assertEqual(pre_root_file.read_text(encoding="utf-8"), "")
                self.assertEqual(pre_jarvis_file.read_text(encoding="utf-8"), "")
                iso_text = ctx.log_file.read_text(encoding="utf-8")
                self.assertIn("mensaje_jarvis_aislado", iso_text)
                self.assertIn("mensaje_heredado_aislado", iso_text)
            finally:
                root_logger.handlers, root_logger.level, root_logger.propagate, root_logger.filters = (
                    saved_root[0],
                    saved_root[1],
                    saved_root[2],
                    saved_root[3],
                )
                jarvis_logger.handlers, jarvis_logger.level, jarvis_logger.propagate, jarvis_logger.filters = (
                    saved_jarvis[0],
                    saved_jarvis[1],
                    saved_jarvis[2],
                    saved_jarvis[3],
                )
                named_logger.handlers, named_logger.level, named_logger.propagate, named_logger.filters = (
                    saved_named[0],
                    saved_named[1],
                    saved_named[2],
                    saved_named[3],
                )
                child_logger.handlers, child_logger.level, child_logger.propagate, child_logger.filters = (
                    saved_child[0],
                    saved_child[1],
                    saved_child[2],
                    saved_child[3],
                )
                pre_root_fh.close()
                pre_jarvis_fh.close()

    def test_04_no_duplicate_handlers_across_repeated_setup_and_nested_isolation(self) -> None:
        """9.A: Ni `setup_logger` repetido ni contextos anidados generan handlers duplicados."""
        jarvis_logger = logging.getLogger("JARVIS")
        orig_handlers = list(jarvis_logger.handlers)
        orig_ids = [id(h) for h in orig_handlers]
        self.assertEqual(len(orig_ids), len(set(orig_ids)))

        with tempfile.TemporaryDirectory(prefix="jarvis_iso_dedup_") as tmp:
            tmp_path = Path(tmp).resolve()
            with IsolatedLoggingContext(tmp_path / "outer") as outer_ctx:
                setup_logger("JARVIS")
                setup_logger("JARVIS")
                outer_ids = [id(h) for h in jarvis_logger.handlers]
                self.assertEqual(len(outer_ids), len(set(outer_ids)))
                self.assertIn(outer_ctx.isolated_file_handler, jarvis_logger.handlers)

                with IsolatedLoggingContext(tmp_path / "outer" / "inner") as inner_ctx:
                    setup_logger("JARVIS")
                    inner_ids = [id(h) for h in jarvis_logger.handlers]
                    self.assertEqual(len(inner_ids), len(set(inner_ids)))
                    self.assertIn(inner_ctx.isolated_file_handler, jarvis_logger.handlers)
                    jarvis_logger.info("log_anidado_interno")

                assert inner_ctx.isolated_file_handler is not None
                self.assertIsNone(inner_ctx.isolated_file_handler.stream)
                jarvis_logger.info("log_anidado_externo")

            assert outer_ctx.isolated_file_handler is not None
            self.assertIsNone(outer_ctx.isolated_file_handler.stream)

        self.assertEqual([id(h) for h in jarvis_logger.handlers], orig_ids)

    def test_05_exceptions_in_body_setup_and_teardown_never_contaminate_logger(self) -> None:
        """9.A: Excepciones durante ejecución, setup parcial o cierre no dejan contaminación."""
        jarvis_logger = logging.getLogger("JARVIS")
        root_logger = logging.getLogger()
        before_jarvis_ids = [id(h) for h in jarvis_logger.handlers]
        before_root_ids = [id(h) for h in root_logger.handlers]

        with tempfile.TemporaryDirectory(prefix="jarvis_iso_exc_") as tmp:
            tmp_path = Path(tmp).resolve()

            # (a) Excepción en el cuerpo del test + handler temporal creado dentro de la prueba.
            body_ctx = IsolatedLoggingContext(tmp_path / "body_exc")
            extra_temp_log = tmp_path / "body_exc" / "extra_created_inside.log"
            brand_new_logger = logging.getLogger("jarvis.test.ephemeral_exc")
            extra_handler = None
            with self.assertRaisesRegex(RuntimeError, "boom_in_body"):
                with body_ctx:
                    extra_handler = logging.FileHandler(extra_temp_log, encoding="utf-8", delay=False)
                    jarvis_logger.addHandler(extra_handler)
                    brand_new_logger.setLevel(logging.DEBUG)
                    brand_new_logger.info("ephemeral")
                    jarvis_logger.info("antes_del_error")
                    raise RuntimeError("boom_in_body")

            assert extra_handler is not None
            assert body_ctx.isolated_file_handler is not None
            self.assertIsNone(body_ctx.isolated_file_handler.stream)
            self.assertIsNone(extra_handler.stream)
            self.assertEqual([id(h) for h in jarvis_logger.handlers], before_jarvis_ids)
            self.assertEqual([id(h) for h in root_logger.handlers], before_root_ids)
            self.assertEqual(brand_new_logger.handlers, [])
            self.assertEqual(brand_new_logger.level, logging.NOTSET)

            # (b) Excepción simulada durante setup después de haber creado handler temporal.
            setup_ctx = IsolatedLoggingContext(tmp_path / "setup_exc")
            with patch(
                "tests.logger_isolation._deduplicate_handlers",
                side_effect=RuntimeError("boom_in_setup"),
            ):
                with self.assertRaisesRegex(RuntimeError, "boom_in_setup"):
                    setup_ctx.__enter__()
            if setup_ctx.isolated_file_handler is not None:
                self.assertIsNone(setup_ctx.isolated_file_handler.stream)
            self.assertEqual([id(h) for h in jarvis_logger.handlers], before_jarvis_ids)
            self.assertEqual([id(h) for h in root_logger.handlers], before_root_ids)

            # (c) Error cerrando un handler temporal durante teardown no impide restaurar el resto.
            td_ctx = IsolatedLoggingContext(tmp_path / "teardown_exc")
            td_ctx.__enter__()
            assert td_ctx.isolated_file_handler is not None
            orig_close = td_ctx.isolated_file_handler.close
            td_ctx.isolated_file_handler.close = MagicMock(side_effect=OSError("close_failed"))  # type: ignore[method-assign]
            try:
                with self.assertRaisesRegex(OSError, "close_failed"):
                    td_ctx.__exit__(None, None, None)
            finally:
                td_ctx.isolated_file_handler.close = orig_close  # type: ignore[method-assign]
                orig_close()
            self.assertEqual([id(h) for h in jarvis_logger.handlers], before_jarvis_ids)
            self.assertEqual([id(h) for h in root_logger.handlers], before_root_ids)

        # Verificación adicional de que LOG_FILE_PATH productivo no fue alterado.
        self.assertEqual(Path(LOG_FILE_PATH).resolve(), (REPO_ROOT / "jarvis_system.log").resolve())


if __name__ == "__main__":
    unittest.main()
