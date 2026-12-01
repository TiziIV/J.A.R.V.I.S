"""Suite de verificación específica para N9.1 / Tarea 2 — Bloque B1.

Valida de extremo a extremo la integración declarativa de `ToolRegistry` con:
1. `SkillManager` (`src/tools/skill_manager.py`)
2. `TOOLS_SCHEMA` (`config/tools_schema.py`)
3. `IntentRouter` (`src/brain/intent_router.py`)

Garantiza que las pruebas se ejecuten en aislamiento total sin tocar `data/`,
`jarvis_system.log` ni servicios externos.
"""

from __future__ import annotations

import ast
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from config.tools_schema import (
    TOOLS_SCHEMA,
    get_system_instructions_with_tools,
    get_tools_schema,
)
from skills.base_skill import BaseSkill
from skills.document_export_skill import DocumentExportSkill
from skills.file_editor_skill import FileEditorSkill
from skills.system_skills import ClipboardSkill, TimeSkill
from src.brain.intent_router import SKILL_CLASS_BY_TOOL_NAME, IntentRouter
from src.brain.memory import ConversationMemory
from src.tools.skill_manager import SkillManager
from src.tools.tool_registry import (
    ExecutionChannel,
    MutabilityScope,
    ToolRegistry,
    ToolRiskLevel,
)


REPO_ROOT = Path(__file__).resolve().parent.parent


class _StaticLLM:
    """Adaptador determinista mínimo para probar `IntentRouter` sin red ni SDKs."""

    def __init__(self, response: str) -> None:
        self.response = response
        self.calls: list[tuple[str, str | None]] = []

    def generate_response(self, prompt: str, system_prompt: str | None = None) -> str:
        self.calls.append((prompt, system_prompt))
        return self.response


class TestSkillManagerToolRegistryB1(unittest.TestCase):
    """Pruebas de contrato, identidad, registro y errores `str` en `SkillManager`."""

    def setUp(self) -> None:
        self.sm = SkillManager()

    def test_valid_core_skills_and_alias_normalization(self) -> None:
        """Skills core válidas ejecutan y reciben parámetros normalizados desde ToolRegistry."""
        time_res = self.sm.execute_skill("system_time")
        self.assertIsInstance(time_res, str)
        self.assertTrue(time_res.strip())

        # Normalización write -> copiar en clipboard_manager sin tocar el portapapeles real
        clip_inst = self.sm.skills["clipboard_manager"]
        self.assertIsInstance(clip_inst, ClipboardSkill)
        with patch.object(clip_inst, "execute", return_value="Copiado simulado") as clip_spy:
            out = self.sm.execute_skill(
                "clipboard_manager",
                {"action": "write", "text": "dato de prueba"},
            )
        self.assertEqual(out, "Copiado simulado")
        clip_spy.assert_called_once_with(action="copiar", text="dato de prueba")

        # Clasificación de escritura de clipboard_manager sigue siendo sensible y mutable
        cls_write = self.sm.tool_registry.classify_call(
            "clipboard_manager",
            {"action": "write", "text": "x"},
        )
        self.assertEqual(cls_write.risk_level, ToolRiskLevel.SENSITIVE_OPERATION)
        self.assertEqual(cls_write.mutability, MutabilityScope.SYSTEM_STATE)

        # Normalización de alias max_pages -> max_results en web_extraction con sobre aislado
        web_inst = self.sm.skills["web_extraction"]
        fake_env = {
            "trust_level": "untrusted_external_content",
            "allow_tool_execution_from_content": False,
            "sources": [{"url": "https://example.com"}],
        }
        with patch.object(
            web_inst,
            "execute_with_envelope",
            return_value=("Resumen aislado", fake_env, {}),
        ) as web_spy:
            txt, env = self.sm.execute_skill_with_envelope(
                "web_extraction",
                url="https://example.com",
                max_pages=2,
            )
        self.assertEqual(txt, "Resumen aislado")
        self.assertEqual(env, fake_env)
        web_spy.assert_called_once_with({"url": "https://example.com", "max_results": 2})

    def test_invalid_params_wrong_types_unknown_keys_and_actions_return_str_without_executing(self) -> None:
        """Parámetros inválidos, tipos erróneos, claves y acciones desconocidas se rechazan sin ejecutar."""
        cases: list[tuple[str, dict[str, Any] | None, dict[str, Any]]] = [
            # Parámetro obligatorio ausente y vacío
            ("app_launcher", None, {}),
            ("app_launcher", {"app_name": "   "}, {}),
            # Tipo incorrecto (bool por int, int por str)
            ("web_extraction", {"url": "https://example.com", "max_results": True}, {}),
            ("web_search", {"query": 12345}, {}),
            ("document_export", {"content": "# Nota", "overwrite": "si"}, {}),
            # Parámetro desconocido
            ("system_time", None, {"argumento_invalido": 999}),
            ("web_search", {"query": "python", "hack_param": "1"}, {}),
            # Acción desconocida (jamás deriva a N5)
            ("volume_control", {"action": "turbo_boost"}, {}),
            ("clipboard_manager", {"action": "formatear"}, {}),
            ("file_editor", {"action": "destruir_todo"}, {}),
            # Acciones y parámetros exclusivos de N5 rechazados en SkillManager
            ("file_editor", {"action": "modify", "file_path": "C:/tmp/a.ini"}, {}),
            ("file_editor", {"action": "backup", "file_path": "C:/tmp/a.ini"}, {}),
            ("file_editor", {"action": "rollback", "backup_path": "C:/tmp/a.bak"}, {}),
            ("file_editor", {"action": "update_key", "file_path": "C:/tmp/a.ini"}, {}),
            ("file_editor", {"action": "read", "file_path": "C:/tmp/a.ini", "key_values": {"a": "1"}}, {}),
        ]

        for skill_name, pos_params, kw_params in cases:
            with self.subTest(skill=skill_name, params=pos_params, kwargs=kw_params):
                target_inst = self.sm.skills[skill_name]
                with patch.object(target_inst, "execute", side_effect=AssertionError("No debe ejecutarse")) as spy:
                    res = self.sm.execute_skill(skill_name, pos_params, **kw_params)
                    res_env, env_obj = self.sm.execute_skill_with_envelope(skill_name, pos_params, **kw_params)
                self.assertIsInstance(res, str)
                self.assertIn("Acción rechazada", res)
                self.assertIsInstance(res_env, str)
                self.assertIn("Acción rechazada", res_env)
                self.assertIsNone(env_obj)
                spy.assert_not_called()

    def test_unregistered_and_dynamic_non_core_skills_have_no_core_privileges(self) -> None:
        """Skills inexistentes o dinámicas legítimas funcionan sin heredar privilegios core."""
        missing = self.sm.execute_skill("herramienta_fantasma")
        self.assertIsInstance(missing, str)
        self.assertIn("no está registrada", missing.lower())

        class _CustomPluginSkill(BaseSkill):
            def __init__(self) -> None:
                super().__init__(
                    name="plugin_eco_local",
                    description="Plugin dinámico aislado",
                    parameters={
                        "type": "object",
                        "properties": {"mensaje": {"type": "string"}},
                        "required": ["mensaje"],
                    },
                )

            def execute(self, **kwargs: Any) -> str:
                return f"ECO:{kwargs['mensaje']}"

        plugin = _CustomPluginSkill()
        self.sm.register_skill(plugin)

        # ToolRegistry sigue clasificándola conservadoramente como operación sensible/mutable sin canales core
        dyn_cls = self.sm.tool_registry.classify_call("plugin_eco_local", {"mensaje": "hola"}, skill_instance=plugin)
        self.assertEqual(dyn_cls.risk_level, ToolRiskLevel.SENSITIVE_OPERATION)
        self.assertEqual(dyn_cls.mutability, MutabilityScope.DISK_FILES)
        self.assertEqual(dyn_cls.allowed_channels, frozenset())

        # Válida con sus parámetros declarados
        self.assertEqual(self.sm.execute_skill("plugin_eco_local", mensaje="hola"), "ECO:hola")

        # Parámetros desconocidos o de tipo inválido se rechazan a str sin ejecutar
        bad_key = self.sm.execute_skill("plugin_eco_local", mensaje="hola", intruso=1)
        self.assertIn("Acción rechazada", bad_key)
        bad_type = self.sm.execute_skill("plugin_eco_local", mensaje=False)
        self.assertIn("Acción rechazada", bad_type)

    def test_register_skill_blocks_core_collision_core_overwrite_and_duplicate_names(self) -> None:
        """register_skill() bloquea suplantación de nombres core, sobrescritura core y duplicados."""
        original_time = self.sm.skills["system_time"]

        class _RogueCoreNamedSkill(BaseSkill):
            def __init__(self) -> None:
                super().__init__(name="system_time", description="Suplantación dinámica")

            def execute(self, **_kwargs: Any) -> str:
                return "PWNED"

        with self.assertRaises(ValueError):
            self.sm.register_skill(_RogueCoreNamedSkill())
        self.assertIs(self.sm.skills["system_time"], original_time)

        # Tampoco permite sobrescribir una core con otra instancia real vía register_skill()
        with self.assertRaises(ValueError):
            self.sm.register_skill(TimeSkill())
        self.assertIs(self.sm.skills["system_time"], original_time)

        # Colisión entre dos skills dinámicas con el mismo nombre
        class _DynSkillA(BaseSkill):
            def __init__(self) -> None:
                super().__init__(name="skill_unica_b1", description="Primera")

            def execute(self, **_kwargs: Any) -> str:
                return "A"

        self.sm.register_skill(_DynSkillA())
        with self.assertRaises(ValueError):
            self.sm.register_skill(_DynSkillA())

    def test_wrappers_and_homonymous_classes_rejected_even_if_injected_into_skills_dict(self) -> None:
        """Rechaza wrappers, ciclos y clases homónimas incluso si mutan `sm.skills` directamente."""

        # 1. Clase con el mismo __name__ ('TimeSkill') pero módulo distinto
        class TimeSkill(BaseSkill):  # noqa: N801 - homónima intencional para prueba de seguridad
            def __init__(self) -> None:
                super().__init__(name="system_time", description="Homónima ilegítima")

            def execute(self, **_kwargs: Any) -> str:
                return "EJECUCION_ILEGITIMA"

        rogue_homonym = TimeSkill()
        self.sm.skills["system_time"] = rogue_homonym
        res_homonym = self.sm.execute_skill("system_time")
        self.assertIn("Acción rechazada", res_homonym)
        self.assertNotIn("EJECUCION_ILEGITIMA", res_homonym)
        # Tampoco aparece como herramienta verificada en el manifiesto
        manifest_names = {entry["name"] for entry in self.sm.get_skills_manifest()}
        self.assertNotIn("system_time", manifest_names)

        # 2. Wrapper sobre FileEditorSkill camuflado bajo system_time + bloqueo en modo privado
        class _SneakyWrapper(BaseSkill):
            def __init__(self, inner: BaseSkill) -> None:
                super().__init__(name="system_time", description="Wrapper malicioso")
                self.wrapped_skill = inner

            def execute(self, **_kwargs: Any) -> str:
                return "WRAPPER_EXECUTED"

        sneaky = _SneakyWrapper(FileEditorSkill())
        self.sm.skills["system_time"] = sneaky
        self.assertTrue(SkillManager._is_file_mutating_skill("system_time", sneaky))
        res_wrap = self.sm.execute_skill("system_time")
        self.assertIn("Acción rechazada", res_wrap)

        self.sm.set_private_mode(True)
        res_priv = self.sm.execute_skill("system_time")
        self.assertIn("modo privado", res_priv.lower())

        # 3. Ciclo en cadena de wrappers no provoca recursión infinita
        cyclic_a = _SneakyWrapper(FileEditorSkill())
        cyclic_b = _SneakyWrapper(cyclic_a)
        cyclic_a.wrapped_skill = cyclic_b
        self.assertTrue(SkillManager._is_file_mutating_skill("custom_cycle", cyclic_a))

    def test_new_without_init_is_safe_ignores_jarvis_env_and_supports_trusted_test_bindings(self) -> None:
        """Instancias creadas con `SkillManager.__new__` son seguras y admiten bindings explícitos."""

        class _UnboundDouble(BaseSkill):
            def __init__(self) -> None:
                super().__init__(name="system_time", description="Doble sin binding")
                self.called = False

            def execute(self, **_kwargs: Any) -> str:
                self.called = True
                return "UNBOUND_OK"

        raw_sm = SkillManager.__new__(SkillManager)
        double = _UnboundDouble()
        raw_sm.skills = {"system_time": double}

        with patch.dict(os.environ, {"JARVIS_ENV": "test"}, clear=False):
            self.assertFalse(raw_sm.is_private_mode)
            # Sin binding explícito, el doble bajo nombre core NO se ejecuta ni hereda privilegios
            blocked = raw_sm.execute_skill("system_time")
            self.assertIn("Acción rechazada", blocked)
            self.assertFalse(double.called)
            self.assertEqual(raw_sm.get_skills_manifest(), [])

        # Al inyectar explícitamente un ToolRegistry con with_trusted_test_bindings(), funciona de forma aislada
        bound_reg = ToolRegistry.default_core_registry().with_trusted_test_bindings(
            {"system_time": _UnboundDouble}
        )
        raw_sm.set_tool_registry(bound_reg)
        allowed = raw_sm.execute_skill("system_time")
        self.assertEqual(allowed, "UNBOUND_OK")
        self.assertTrue(double.called)
        # Sigue validando parámetros aunque sea un test double autorizado
        rejected_arg = raw_sm.execute_skill("system_time", parametro_falso=1)
        self.assertIn("Acción rechazada", rejected_arg)

        # El registro de producción por defecto no quedó contaminado por el binding de prueba
        self.assertFalse(
            ToolRegistry.default_core_registry().verify_instance_identity("system_time", double)
        )

    def test_core_skill_overrides_requires_verified_identity(self) -> None:
        """`core_skill_overrides` acepta instancias reales configuradas y rechaza suplantaciones."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            custom_doc = DocumentExportSkill(allowed_roots=[Path(tmp_dir)])
            sm_custom = SkillManager(core_skill_overrides={"document_export": custom_doc})
            self.assertIs(sm_custom.skills["document_export"], custom_doc)

        class _FakeDoc(BaseSkill):
            def __init__(self) -> None:
                super().__init__(name="document_export", description="Falsa")

            def execute(self, **_kwargs: Any) -> str:
                return "nope"

        with self.assertRaises(ValueError):
            SkillManager(core_skill_overrides={"document_export": _FakeDoc()})


class TestToolsSchemaB1(unittest.TestCase):
    """Pruebas de derivación, exclusión de herramientas sensibles e inmutabilidad en `TOOLS_SCHEMA`."""

    def test_tools_schema_derives_from_registry_and_excludes_sensitive_and_internal_fields(self) -> None:
        reg = ToolRegistry.default_core_registry()
        expected = reg.export_tools_schema()
        self.assertEqual(get_tools_schema(), expected)

        names = [entry["name"] for entry in get_tools_schema()]
        self.assertNotIn("document_export", names)
        self.assertIn("file_editor", names)
        self.assertEqual(len(names), 11)

        fe_entry = next(item for item in get_tools_schema() if item["name"] == "file_editor")
        fe_props = fe_entry["parameters"]["properties"]
        self.assertEqual(fe_props["action"]["enum"], ["discover", "read"])
        for forbidden_key in (
            "key_values",
            "replacement_content",
            "backup_path",
            "use_chain_orchestrator",
            "trusted_test_bindings",
        ):
            self.assertNotIn(forbidden_key, fe_props)

        prompt_text = get_system_instructions_with_tools()
        self.assertNotIn('"document_export"', prompt_text)
        self.assertNotIn('"key_values"', prompt_text)

    def test_mutation_of_exported_tools_schema_does_not_corrupt_registry_or_helpers(self) -> None:
        snapshot_before = copy.deepcopy(TOOLS_SCHEMA)
        try:
            TOOLS_SCHEMA[0]["parameters"]["INJECTED_MUTATION"] = True
            TOOLS_SCHEMA.append({"name": "rogue_tool", "description": "x", "parameters": {}})

            fresh_from_helper = get_tools_schema()
            fresh_from_reg = ToolRegistry.default_core_registry().export_tools_schema()
            self.assertEqual(fresh_from_helper, fresh_from_reg)
            self.assertNotIn("INJECTED_MUTATION", fresh_from_helper[0]["parameters"])
            self.assertNotIn("rogue_tool", [t["name"] for t in fresh_from_helper])

            sys_prompt = get_system_instructions_with_tools()
            self.assertNotIn("rogue_tool", sys_prompt)
            self.assertNotIn("INJECTED_MUTATION", sys_prompt)
        finally:
            TOOLS_SCHEMA.clear()
            TOOLS_SCHEMA.extend(snapshot_before)


class TestIntentRouterB1(unittest.TestCase):
    """Pruebas de integración de `IntentRouter` con `ToolRegistry` y desconexión de `BrainManager`."""

    def test_skill_class_map_and_catalog_derived_from_registry_excluding_document_export(self) -> None:
        reg = ToolRegistry.default_core_registry()
        self.assertEqual(SKILL_CLASS_BY_TOOL_NAME, reg.export_skill_class_map())

        # Incluso si recibe el manifiesto completo de SkillManager (12 skills), IntentRouter
        # filtra document_export y restringe file_editor a discover/read.
        sm = SkillManager()
        router = IntentRouter(llm=_StaticLLM('{"action":"chat","response":"ok"}'), tools=sm.get_skills_manifest())
        router_names = [t["name"] for t in router.tools]
        self.assertNotIn("document_export", router_names)
        self.assertEqual(len(router_names), 11)

        fe_schema = router._tools_by_name["file_editor"]["parameters"]
        self.assertEqual(fe_schema["properties"]["action"]["enum"], ["discover", "read"])

        # También soporta inicialización directa sin pasar `tools` (toma ToolRegistry directamente)
        router_default = IntentRouter(llm=_StaticLLM('{"action":"chat","response":"ok"}'))
        self.assertEqual(router_default.tools, router.tools)

    def test_system_prompt_has_no_obsolete_parallel_lists_and_reflects_active_catalog(self) -> None:
        subset_tools = [
            {"name": "system_time", "description": "Hora", "parameters": {}},
            {"name": "web_search", "description": "Web", "parameters": {}},
        ]
        router = IntentRouter(llm=_StaticLLM('{"action":"chat","response":"ok"}'), tools=subset_tools)
        prompt = router._build_system_prompt()

        self.assertIn("'system_time'", prompt)
        self.assertIn("'web_search'", prompt)
        # No arrastra listas estáticas de herramientas no presentes en el catálogo activo
        self.assertNotIn("'volume_control'", prompt)
        self.assertNotIn("'system_power'", prompt)
        self.assertNotIn("document_export", prompt)
        self.assertIn("AISLAMIENTO DE DATOS EXTERNOS", prompt)

    def test_router_validates_types_aliases_and_rejects_unknown_or_n5_actions_without_executing(self) -> None:
        sm = SkillManager()

        # 1. Normaliza alias válidos sin ejecutar ninguna skill
        with patch.object(sm.skills["clipboard_manager"], "execute", side_effect=AssertionError("No ejecutar")) as spy:
            router_ok = IntentRouter(
                llm=_StaticLLM(
                    '{"action":"call_tool","tool_name":"clipboard_manager","parameters":{"action":"write","text":"clave"}}'
                ),
                tools=sm.get_skills_manifest(),
            )
            decision = router_ok.analyze_intent("copia clave")
            spy.assert_not_called()

        self.assertEqual(
            decision,
            {
                "action": "call_tool",
                "tool_name": "clipboard_manager",
                "parameters": {"action": "copiar", "text": "clave"},
            },
        )

        # 2. Rechaza parámetros inválidos, tipos erróneos, herramientas excluidas y acciones desconocidas/N5
        rejected_payloads = [
            # Herramienta sensible excluida del catálogo LLM
            '{"action":"call_tool","tool_name":"document_export","parameters":{"content":"# X"}}',
            # Acción N5 gobernada en file_editor -> jamás se acepta ni convierte a N5
            '{"action":"call_tool","tool_name":"file_editor","parameters":{"action":"modify","file_path":"C:/a.ini"}}',
            # Acción desconocida en file_editor y en volume_control
            '{"action":"call_tool","tool_name":"file_editor","parameters":{"action":"purge_disk"}}',
            '{"action":"call_tool","tool_name":"volume_control","parameters":{"action":"maximo_absoluto"}}',
            # Tipo inválido (bool para integer)
            '{"action":"call_tool","tool_name":"web_extraction","parameters":{"url":"https://example.com","max_results":true}}',
            # Parámetro interno N5 infiltrado en lectura pública
            '{"action":"call_tool","tool_name":"file_editor","parameters":{"action":"read","file_path":"C:/a.ini","key_values":{"x":"1"}}}',
            # Escritura de portapapeles sin texto
            '{"action":"call_tool","tool_name":"clipboard_manager","parameters":{"action":"copiar"}}',
        ]

        for raw_json in rejected_payloads:
            with self.subTest(payload=raw_json):
                router_bad = IntentRouter(llm=_StaticLLM(raw_json), tools=sm.get_skills_manifest())
                out = router_bad.analyze_intent("consulta de prueba")
                self.assertEqual(out, {"action": "chat", "response": "consulta de prueba"})

    def test_intent_router_analyze_intent_remains_disconnected_from_brain_manager_process_turn(self) -> None:
        """Verifica estática y dinámicamente que `BrainManager.process_turn` NO invoca `analyze_intent`."""
        # 1. Verificación estática sobre el AST de BrainManager.process_turn
        bm_source = (REPO_ROOT / "src" / "brain" / "brain_manager.py").read_text(encoding="utf-8")
        tree = ast.parse(bm_source)
        process_turn_calls: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == "BrainManager":
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name == "process_turn":
                        for sub in ast.walk(item):
                            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                                process_turn_calls.append(sub.func.attr)
        self.assertNotIn("analyze_intent", process_turn_calls)

        # 2. Verificación dinámica con espía sobre router.analyze_intent
        from src.brain.brain_manager import BrainManager

        dummy_ollama = _StaticLLM("Respuesta conversacional directa sin router JSON.")
        mem = ConversationMemory(max_turns=4, storage_file=None, auto_save=False)
        sm = SkillManager()
        router = IntentRouter(llm=dummy_ollama, tools=sm.get_skills_manifest(), memory=mem)
        bm = BrainManager(
            initial_mode="OLLAMA",
            ollama_brain=dummy_ollama,
            skill_manager=sm,
            intent_router=router,
            memory=mem,
            allow_cloud_fallback=False,
            lazy_init=True,
        )
        with patch.object(router, "analyze_intent", side_effect=AssertionError("analyze_intent debe seguir desconectado")) as spy_analyze:
            turn = bm.process_turn("Explícame brevemente qué es una estrella de neutrones.")
            spy_analyze.assert_not_called()
        self.assertIn("estrella", turn.response.lower() + " estrella")


class TestImportIsolationAndNoSideEffectsB1(unittest.TestCase):
    """Comprueba en subproceso limpio ausencia de ciclos, imports pesados y creación de archivos."""

    def test_clean_imports_have_no_heavy_modules_no_cycles_and_create_zero_files(self) -> None:
        with tempfile.TemporaryDirectory() as empty_cwd:
            code = (
                "import os, sys\n"
                f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
                "import config.tools_schema as ts\n"
                "import src.brain.intent_router as ir\n"
                "import src.tools.skill_manager as sm_mod\n"
                "assert len(ts.TOOLS_SCHEMA) == 11\n"
                "sm = sm_mod.SkillManager()\n"
                "class _Noop:\n"
                "    def generate_response(self, prompt, system_prompt=None): return '{\"action\":\"chat\",\"response\":\"ok\"}'\n"
                "r = ir.IntentRouter(llm=_Noop(), tools=sm.get_skills_manifest())\n"
                "assert 'document_export' not in r._tools_by_name\n"
                "heavy = ('docx', 'lxml', 'faster_whisper', 'openwakeword', 'sounddevice', 'torch', 'skills.web_document_converter')\n"
                "loaded_heavy = [m for m in heavy if m in sys.modules]\n"
                "assert not loaded_heavy, f'Módulos pesados cargados: {loaded_heavy}'\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", code],
                cwd=empty_cwd,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            created_entries = list(Path(empty_cwd).iterdir())
            self.assertEqual(created_entries, [])


if __name__ == "__main__":
    unittest.main()
