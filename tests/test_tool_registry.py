"""
Pruebas unitarias aisladas para `src.tools.tool_registry` (N9.1 / Tarea 2 — Bloque A).

Garantías de aislamiento de esta suite:
- No importa `skills.*`, `src.utils.logger`, clientes LLM ni subsistemas N5, N6, N7 o N8.
- No lee ni escribe en `data/`, `exports/`, `jarvis_system.log` ni archivos temporales.
- Verifica en subproceso limpio que importar `src.tools.tool_registry` y construir
  `ToolRegistry.default_core_registry()` mantiene 0 dependencias pesadas o prohibidas.
"""

from __future__ import annotations

import ast
import copy
import json
from pathlib import Path
import subprocess
import sys
import types
import unittest

from src.tools.tool_registry import (
    ActionRule,
    ExecutionChannel,
    MutabilityScope,
    ToolCallClassification,
    ToolDefinition,
    ToolRegistry,
    ToolRiskLevel,
    TrustBoundary,
)


EXPECTED_CORE_TOOL_IDS: tuple[str, ...] = (
    "system_time",
    "app_launcher",
    "system_info",
    "web_search",
    "activate_protocol",
    "volume_control",
    "media_control",
    "clipboard_manager",
    "system_power",
    "file_editor",
    "document_export",
    "web_extraction",
)


def _make_synthetic_skill_class(module_name: str, class_name: str) -> type:
    """
    Construye dinámicamente una clase ligera con `__module__` y `__qualname__` controlados
    para ejercitar verificación positiva de identidad sin importar `skills.*`.
    """

    def _init(self, name: str, *, mutates_files: bool = False, modifies_files: bool = False) -> None:
        self.name = name
        if mutates_files:
            self.mutates_files = True
        if modifies_files:
            self.modifies_files = True

    def _execute(self, **_kwargs: object) -> str:
        return "ok"

    cls = types.new_class(class_name, (), {}, lambda ns: ns.update({"__init__": _init, "execute": _execute}))
    cls.__module__ = module_name
    cls.__qualname__ = class_name
    return cls


class _RogueSkill:
    """Doble no autorizado que intenta usurpar el nombre de una herramienta de bajo riesgo."""

    def __init__(self, name: str) -> None:
        self.name = name

    def execute(self, **_kwargs: object) -> str:
        return "rogue"


class _AuthorizedTestDouble:
    """Doble explícito de prueba autorizado únicamente por inyección directa de binding."""

    def __init__(self, name: str, *, mutates_files: bool = False) -> None:
        self.name = name
        self.mutates_files = mutates_files

    def execute(self, **_kwargs: object) -> str:
        return "double_ok"


class _SkillWrapper:
    """Wrapper de prueba que soporta tanto `wrapped_skill` como `_skill`."""

    def __init__(
        self,
        name: str,
        *,
        wrapped_skill: object = None,
        inner_skill: object = None,
        mutates_files: bool = False,
        modifies_files: bool = False,
    ) -> None:
        self.name = name
        if wrapped_skill is not None:
            self.wrapped_skill = wrapped_skill
        if inner_skill is not None:
            self._skill = inner_skill
        if mutates_files:
            self.mutates_files = True
        if modifies_files:
            self.modifies_files = True

    def execute(self, **_kwargs: object) -> str:
        return "wrapped"


class TestToolRegistryCore(unittest.TestCase):
    """Cobertura exhaustiva de los 16 contratos e invariantes obligatorios del Bloque A."""

    def setUp(self) -> None:
        self.registry = ToolRegistry.default_core_registry()

    # 1. Existencia, unicidad y fronteras arquitectónicas de las 12 definiciones core.
    def test_01_twelve_core_definitions_exist_with_unique_ids_and_clean_api(self) -> None:
        tools = self.registry.list_tools()
        tool_ids = tuple(t.tool_id for t in tools)
        self.assertEqual(len(tools), 12)
        self.assertEqual(len(set(tool_ids)), 12)
        self.assertEqual(tool_ids, EXPECTED_CORE_TOOL_IDS)

        # Decisiones explícitas de arquitectura: sin SAFE_PLANNING ni export_provider_tools.
        self.assertEqual(
            {lvl.name for lvl in ToolRiskLevel},
            {"LOW_RISK_EXECUTION", "SENSITIVE_OPERATION"},
        )
        self.assertFalse(hasattr(self.registry, "export_provider_tools"))

        # Frontera explícita de confianza externa en web_extraction y ocultamiento LLM de document_export.
        web_ext = self.registry.get("web_extraction")
        doc_exp = self.registry.get("document_export")
        assert web_ext is not None and doc_exp is not None
        self.assertEqual(web_ext.trust_boundary, TrustBoundary.UNTRUSTED_EXTERNAL)
        self.assertTrue(web_ext.requires_network)
        self.assertFalse(doc_exp.expose_in_llm_catalog)
        self.assertEqual(doc_exp.default_risk, ToolRiskLevel.SENSITIVE_OPERATION)
        self.assertEqual(doc_exp.default_mutability, MutabilityScope.DISK_FILES)
        self.assertTrue(doc_exp.requires_approval_by_default)
        self.assertNotIn(ExecutionChannel.DIRECT_SKILL, doc_exp.default_channels)
        self.assertEqual(doc_exp.default_channels, frozenset({ExecutionChannel.GOAL_SUPERVISOR}))

    # 2. Validez estructural de los 12 JSON Schemas (internos y públicos).
    def test_02_all_twelve_json_schemas_are_valid_and_coherent(self) -> None:
        for defn in self.registry.list_tools():
            for schema in (defn.parameters_schema, defn.public_parameters_schema):
                if schema is None:
                    continue
                self.assertEqual(schema.get("type"), "object", f"type inválido en {defn.tool_id}")
                props = schema.get("properties")
                req = schema.get("required")
                self.assertIsInstance(props, dict, f"properties inválido en {defn.tool_id}")
                self.assertIsInstance(req, list, f"required inválido en {defn.tool_id}")
                assert isinstance(props, dict) and isinstance(req, list)
                self.assertTrue(set(req).issubset(set(props.keys())))
                # Debe ser serializable directamente a JSON estándar.
                serialized = json.dumps(schema, ensure_ascii=False)
                self.assertTrue(serialized.startswith("{"))

        # Esquemas vacíos normalizados para system_time y system_info (sin info_type ni metric).
        for empty_tool in ("system_time", "system_info"):
            defn = self.registry.get(empty_tool)
            assert defn is not None
            self.assertEqual(
                defn.parameters_schema,
                {"type": "object", "properties": {}, "required": []},
            )

    # 3. Aislamiento de imports en subproceso limpio y análisis estático AST.
    def test_03_import_and_registry_construction_load_zero_heavy_or_forbidden_modules(self) -> None:
        module_file = (
            Path(__file__).resolve().parent.parent / "src" / "tools" / "tool_registry.py"
        )
        source = module_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(module_file))

        forbidden_prefixes = (
            "skills",
            "docx",
            "lxml",
            "faster_whisper",
            "torch",
            "sounddevice",
            "google",
            "openai",
            "anthropic",
            "ollama",
            "src.brain",
            "src.context",
            "src.memory",
            "src.runtime",
            "src.utils",
            "config",
        )
        imported_names: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_names.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_names.append(node.module)

        for mod in imported_names:
            for prefix in forbidden_prefixes:
                self.assertFalse(
                    mod == prefix or mod.startswith(prefix + "."),
                    f"Importación prohibida detectada en AST de tool_registry.py: '{mod}'",
                )
        # Verificar que ni siquiera consulta os.environ en código ejecutable.
        self.assertNotIn("environ", source)

        # Subproceso limpio verificando sys.modules tras importar y construir default_core_registry().
        probe_code = (
            "import json, sys\n"
            "from src.tools.tool_registry import ToolRegistry\n"
            "reg = ToolRegistry.default_core_registry()\n"
            "assert len(reg.list_tools()) == 12\n"
            "_ = reg.export_tools_schema()\n"
            "forbidden = (\n"
            "    'skills', 'docx', 'lxml', 'faster_whisper', 'torch', 'sounddevice',\n"
            "    'google', 'openai', 'anthropic', 'ollama',\n"
            "    'src.brain', 'src.context', 'src.memory', 'src.runtime', 'src.utils'\n"
            ")\n"
            "leaked = [\n"
            "    m for m in sys.modules\n"
            "    if any(m == p or m.startswith(p + '.') for p in forbidden)\n"
            "]\n"
            "print(json.dumps({'leaked': leaked, 'count': len(reg.list_tools())}))\n"
            "sys.exit(1 if leaked else 0)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe_code],
            cwd=str(module_file.parent.parent.parent),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Subproceso detectó imports prohibidos: {proc.stdout} {proc.stderr}")
        payload = json.loads(proc.stdout.strip())
        self.assertEqual(payload["leaked"], [])
        self.assertEqual(payload["count"], 12)

    # 4. Aislamiento estricto de canales en file_editor y rechazo de acciones desconocidas en N5.
    def test_04_file_editor_channel_isolation_and_unknown_action_rejection(self) -> None:
        # Acciones públicas discover/read válidas en DIRECT_SKILL y GOAL_SUPERVISOR, no en N5.
        for pub_action, extra in (
            ("discover", {"game_or_app_name": "Valorant", "target_filename": "settings.ini"}),
            ("read", {"file_path": "C:\\Games\\settings.ini"}),
        ):
            for allowed_ch in (ExecutionChannel.DIRECT_SKILL, ExecutionChannel.GOAL_SUPERVISOR):
                res = self.registry.validate_call(
                    "file_editor", {"action": pub_action, **extra}, channel=allowed_ch
                )
                self.assertTrue(res.is_valid, res.errors)
                self.assertEqual(res.effective_risk, ToolRiskLevel.LOW_RISK_EXECUTION)
                self.assertEqual(res.effective_mutability, MutabilityScope.NONE)
                self.assertFalse(res.requires_chain_orchestrator)

            res_n5_disallowed = self.registry.validate_call(
                "file_editor",
                {"action": pub_action, **extra},
                channel=ExecutionChannel.GOVERNED_N5_CHAIN,
            )
            self.assertFalse(res_n5_disallowed.is_valid)

        # Parámetros mutantes internos rechazados en DIRECT_SKILL incluso si action == 'read'.
        sneak_res = self.registry.validate_call(
            "file_editor",
            {"action": "read", "file_path": "C:\\cfg.ini", "key_values": {" Shadows": "0"}},
            channel=ExecutionChannel.DIRECT_SKILL,
        )
        self.assertFalse(sneak_res.is_valid)

        # Acciones mutantes reservadas exclusivamente a GOVERNED_N5_CHAIN.
        for n5_action in ("modify", "backup", "rollback", "update_key"):
            for blocked_ch in (ExecutionChannel.DIRECT_SKILL, ExecutionChannel.GOAL_SUPERVISOR):
                blocked = self.registry.validate_call(
                    "file_editor",
                    {"action": n5_action, "file_path": "C:\\Games\\settings.ini"},
                    channel=blocked_ch,
                )
                self.assertFalse(blocked.is_valid)
                self.assertEqual(blocked.effective_risk, ToolRiskLevel.SENSITIVE_OPERATION)
                self.assertEqual(blocked.effective_mutability, MutabilityScope.DISK_FILES)
                self.assertTrue(blocked.requires_chain_orchestrator)

            valid_n5 = self.registry.validate_call(
                "file_editor",
                {"action": n5_action, "file_path": "C:\\Games\\settings.ini"},
                channel=ExecutionChannel.GOVERNED_N5_CHAIN,
            )
            self.assertTrue(valid_n5.is_valid, valid_n5.errors)
            self.assertTrue(valid_n5.requires_chain_orchestrator)
            self.assertEqual(valid_n5.effective_mutability, MutabilityScope.DISK_FILES)

        # Exclusión mutua entre key_values y replacement_content en GOVERNED_N5_CHAIN.
        conflict_n5 = self.registry.validate_call(
            "file_editor",
            {
                "action": "modify",
                "file_path": "C:\\Games\\settings.ini",
                "key_values": {"FPS": 144},
                "replacement_content": "[General]\nFPS=144\n",
            },
            channel=ExecutionChannel.GOVERNED_N5_CHAIN,
        )
        self.assertFalse(conflict_n5.is_valid)

        # Acción desconocida NUNCA se convierte en operación N5 válida.
        for bad_params in ({"action": "format_drive"}, {"action": "   "}, {}):
            cls_bad = self.registry.classify_call("file_editor", bad_params)
            self.assertEqual(cls_bad.risk_level, ToolRiskLevel.SENSITIVE_OPERATION)
            self.assertEqual(cls_bad.mutability, MutabilityScope.DISK_FILES)
            self.assertEqual(cls_bad.allowed_channels, frozenset())
            self.assertFalse(cls_bad.requires_chain_orchestrator)

            val_bad = self.registry.validate_call(
                "file_editor", bad_params, channel=ExecutionChannel.GOVERNED_N5_CHAIN
            )
            self.assertFalse(val_bad.is_valid)
            self.assertFalse(val_bad.requires_chain_orchestrator)

    # 5. Clasificación de clipboard_manager en acciones de lectura, escritura y desconocidas.
    def test_05_clipboard_manager_classifies_read_write_and_unknown_actions(self) -> None:
        for read_act in ("leer", "read", "ver", "mostrar", "  READ  "):
            risk, mut, channels = self.registry.classify_call(
                "clipboard_manager", {"action": read_act}
            )
            self.assertEqual(risk, ToolRiskLevel.LOW_RISK_EXECUTION)
            self.assertEqual(mut, MutabilityScope.NONE)
            self.assertFalse(self.registry.is_mutable_call("clipboard_manager", {"action": read_act}))
            self.assertEqual(
                channels,
                frozenset({ExecutionChannel.DIRECT_SKILL, ExecutionChannel.GOAL_SUPERVISOR}),
            )
            res = self.registry.validate_call("clipboard_manager", {"action": read_act})
            self.assertTrue(res.is_valid, res.errors)
            self.assertEqual(res.normalized_params["action"], "leer")

        for write_act in ("copiar", "copy", "escribir", "guardar", "write"):
            risk, mut, channels = self.registry.classify_call(
                "clipboard_manager", {"action": write_act, "text": "Dato de prueba"}
            )
            self.assertEqual(risk, ToolRiskLevel.SENSITIVE_OPERATION)
            self.assertEqual(mut, MutabilityScope.SYSTEM_STATE)
            self.assertTrue(
                self.registry.is_mutable_call("clipboard_manager", {"action": write_act})
            )
            self.assertEqual(
                channels,
                frozenset({ExecutionChannel.DIRECT_SKILL, ExecutionChannel.GOAL_SUPERVISOR}),
            )

        # Acciones desconocidas, vacías o ausentes se clasifican conservadoramente y se rechazan.
        for unknown_params in ({"action": "imprimir"}, {"action": ""}, {}, {"action": 99}):
            cls_unk = self.registry.classify_call("clipboard_manager", unknown_params)
            self.assertEqual(cls_unk.risk_level, ToolRiskLevel.SENSITIVE_OPERATION)
            self.assertEqual(cls_unk.mutability, MutabilityScope.SYSTEM_STATE)
            self.assertEqual(cls_unk.allowed_channels, frozenset())
            self.assertTrue(self.registry.is_mutable_call("clipboard_manager", unknown_params))
            res_unk = self.registry.validate_call("clipboard_manager", unknown_params)
            self.assertFalse(res_unk.is_valid)

    # 6. Normalización retrocompatible explícita de "write" -> "copiar" sin mutar entrada.
    def test_06_clipboard_manager_normalizes_write_to_copiar(self) -> None:
        for raw_write in ("write", "  WRITE  "):
            original_input = {"action": raw_write, "text": "Portapapeles seguro"}
            snapshot = copy.deepcopy(original_input)

            res = self.registry.validate_call("clipboard_manager", original_input)
            self.assertTrue(res.is_valid, res.errors)
            self.assertEqual(res.normalized_params["action"], "copiar")
            self.assertEqual(res.normalized_params["text"], "Portapapeles seguro")
            self.assertEqual(res.effective_risk, ToolRiskLevel.SENSITIVE_OPERATION)
            self.assertEqual(res.effective_mutability, MutabilityScope.SYSTEM_STATE)
            self.assertEqual(original_input, snapshot)

    # 7. Normalización de alias de parámetros sin alterar valores no alias.
    def test_07_parameter_aliases_normalize_without_mutating_inputs(self) -> None:
        raw_web = {"url": "https://Example.ORG/Path?A=1", "max_pages": 4}
        raw_web_copy = copy.deepcopy(raw_web)
        res_web = self.registry.validate_call("web_extraction", raw_web)
        self.assertTrue(res_web.is_valid, res_web.errors)
        self.assertEqual(
            res_web.normalized_params,
            {"url": "https://Example.ORG/Path?A=1", "max_results": 4},
        )
        self.assertNotIn("max_pages", res_web.normalized_params)
        self.assertEqual(raw_web, raw_web_copy)

        for alias_key in ("protocol_name", "name"):
            raw_proto = {alias_key: "  MODO PROGRAMACION "}
            res_proto = self.registry.validate_call("activate_protocol", raw_proto)
            self.assertTrue(res_proto.is_valid, res_proto.errors)
            self.assertEqual(res_proto.normalized_params, {"protocol": "trabajo"})

        # Consolidación de params + kwargs sin colisión y preservación de mayúsculas en parámetros normales.
        res_search = self.registry.validate_call(
            "web_search", {"query": "Python AsyncIO"}, platform="youtube"
        )
        self.assertTrue(res_search.is_valid, res_search.errors)
        self.assertEqual(
            res_search.normalized_params,
            {"query": "Python AsyncIO", "platform": "youtube"},
        )

    # 8. Rechazo de colisiones ambiguas entre clave canónica, alias y kwargs.
    def test_08_ambiguous_alias_and_kwargs_collisions_are_rejected(self) -> None:
        # Canónica vs alias con valores distintos en web_extraction.
        col_web = self.registry.validate_call(
            "web_extraction",
            {"url": "https://example.org", "max_results": 5, "max_pages": 2},
        )
        self.assertFalse(col_web.is_valid)

        # Colisión sutil 1 vs True (evita equivalencia implícita bool == int de Python).
        col_bool_int = self.registry.validate_call(
            "web_extraction",
            {"url": "https://example.org", "max_results": 1, "max_pages": True},
        )
        self.assertFalse(col_bool_int.is_valid)

        # Dos alias distintos apuntando a 'protocol' con valores distintos.
        col_two_aliases = self.registry.validate_call(
            "activate_protocol",
            {"protocol_name": "trabajo", "name": "silencio"},
        )
        self.assertFalse(col_two_aliases.is_valid)

        # Colisión entre diccionario params y kwargs directos.
        col_params_kw = self.registry.validate_call(
            "app_launcher",
            {"app_name": "calculadora"},
            app_name="notepad",
        )
        self.assertFalse(col_params_kw.is_valid)

        # Estructura params inválida (no mapping o clave no string).
        self.assertFalse(self.registry.validate_call("system_time", ["no", "dict"]).is_valid)  # type: ignore[arg-type]
        self.assertFalse(self.registry.validate_call("system_time", {1: "bad"}).is_valid)  # type: ignore[dict-item]

    # 9. Rechazo estricto de bool cuando el esquema espera integer o number.
    def test_09_bool_rejected_for_integer_and_number_schemas(self) -> None:
        for flag in (True, False):
            res_int = self.registry.validate_call(
                "web_extraction",
                {"url": "https://example.org", "max_results": flag},
            )
            self.assertFalse(res_int.is_valid)
            self.assertTrue(any("integer" in err for err in res_int.errors))

        # Verificación adicional sobre propiedad 'number' en definición aislada.
        custom_reg = ToolRegistry()
        custom_reg.register_definition(
            ToolDefinition(
                tool_id="numeric_probe",
                skill_class_name="NumericProbeSkill",
                expected_class_path=("tests.synthetic", "NumericProbeSkill"),
                description="Herramienta sintética para validar tipo number.",
                parameters_schema={
                    "type": "object",
                    "properties": {"threshold": {"type": "number", "minimum": 0.0}},
                    "required": ["threshold"],
                },
                default_risk=ToolRiskLevel.LOW_RISK_EXECUTION,
                default_mutability=MutabilityScope.NONE,
                default_channels=frozenset({ExecutionChannel.DIRECT_SKILL}),
            )
        )
        self.assertFalse(custom_reg.validate_call("numeric_probe", {"threshold": True}).is_valid)
        self.assertFalse(custom_reg.validate_call("numeric_probe", {"threshold": False}).is_valid)
        self.assertFalse(custom_reg.validate_call("numeric_probe", {"threshold": float("nan")}).is_valid)
        self.assertTrue(custom_reg.validate_call("numeric_probe", {"threshold": 0.75}).is_valid)
        self.assertTrue(custom_reg.validate_call("numeric_probe", {"threshold": 2}).is_valid)

    # 10. Validación estricta de enums, campos requeridos, mínimos y claves desconocidas.
    def test_10_enums_required_fields_and_unknown_keys_validation(self) -> None:
        # document_export en GOAL_SUPERVISOR: rechaza format="markdown" y acepta "md"/"docx"/"both".
        bad_fmt = self.registry.validate_call(
            "document_export",
            {"content": "# Informe", "format": "markdown"},
            channel=ExecutionChannel.GOAL_SUPERVISOR,
        )
        self.assertFalse(bad_fmt.is_valid)

        for ok_fmt in ("md", "docx", "both"):
            good_fmt = self.registry.validate_call(
                "document_export",
                {"content": "# Informe", "format": ok_fmt, "mode": "study", "overwrite": False},
                channel=ExecutionChannel.GOAL_SUPERVISOR,
            )
            self.assertTrue(good_fmt.is_valid, good_fmt.errors)

        # Requeridos ausentes, nulos o en blanco.
        for bad_doc in ({}, {"content": None}, {"content": "   "}):
            self.assertFalse(
                self.registry.validate_call(
                    "document_export",
                    bad_doc,
                    channel=ExecutionChannel.GOAL_SUPERVISOR,
                ).is_valid
            )

        # Claves adicionales desconocidas rechazadas en system_time y system_info.
        self.assertFalse(self.registry.validate_call("system_time", {"argumento_invalido": 999}).is_valid)
        self.assertFalse(self.registry.validate_call("system_info", {"info_type": "general"}).is_valid)
        self.assertFalse(self.registry.validate_call("system_info", {"metric": "todo"}).is_valid)

        # Mínimo entero e ítems tipados en web_extraction.
        self.assertFalse(
            self.registry.validate_call(
                "web_extraction", {"url": "https://example.org", "max_results": 0}
            ).is_valid
        )
        self.assertFalse(
            self.registry.validate_call("web_extraction", {"urls": ["https://ok.org", 123]}).is_valid
        )

    # 11. Instancias falsas bajo system_time y system_info NO heredan privilegios.
    def test_11_fake_instances_under_low_risk_names_never_inherit_privileges(self) -> None:
        for core_readonly_id, expected_cls in (
            ("system_time", "TimeSkill"),
            ("system_info", "SystemInfoSkill"),
        ):
            rogue = _RogueSkill(core_readonly_id)
            self.assertFalse(self.registry.verify_instance_identity(core_readonly_id, rogue))

            cls_rogue = self.registry.classify_call(core_readonly_id, {}, skill_instance=rogue)
            self.assertIsInstance(cls_rogue, ToolCallClassification)
            self.assertEqual(cls_rogue.risk_level, ToolRiskLevel.SENSITIVE_OPERATION)
            self.assertEqual(cls_rogue.mutability, MutabilityScope.DISK_FILES)
            self.assertEqual(cls_rogue.allowed_channels, frozenset())
            self.assertTrue(self.registry.is_mutable_call(core_readonly_id, {}, skill_instance=rogue))

            val_rogue = self.registry.validate_call(core_readonly_id, {}, skill_instance=rogue)
            self.assertFalse(val_rogue.is_valid)

            # Clase sintética con ruta exacta legítima sí verifica, salvo que declare mutates_files.
            legit_cls = _make_synthetic_skill_class("skills.system_skills", expected_cls)
            legit_inst = legit_cls(core_readonly_id)
            self.assertTrue(self.registry.verify_instance_identity(core_readonly_id, legit_inst))
            self.assertFalse(self.registry.is_mutable_call(core_readonly_id, {}, skill_instance=legit_inst))

            tampered_inst = legit_cls(core_readonly_id, mutates_files=True)
            self.assertFalse(self.registry.verify_instance_identity(core_readonly_id, tampered_inst))
            self.assertTrue(
                self.registry.is_mutable_call(core_readonly_id, {}, skill_instance=tampered_inst)
            )

    # 12. Wrappers con mutates_files=True o envolviendo skills mutables se clasifican conservadoramente.
    def test_12_wrappers_with_mutates_files_or_mutable_inner_skill_classify_conservatively(self) -> None:
        clean_time_cls = _make_synthetic_skill_class("skills.system_skills", "TimeSkill")
        clean_time = clean_time_cls("system_time")
        self.assertFalse(self.registry.inspect_wrapper_mutability(clean_time))

        # Wrapper externo con mutates_files=True sobre instancia inocua.
        mut_wrapper = _SkillWrapper("system_time", wrapped_skill=clean_time, mutates_files=True)
        self.assertTrue(self.registry.inspect_wrapper_mutability(mut_wrapper))
        self.assertFalse(self.registry.verify_instance_identity("system_time", mut_wrapper))
        cls_w1 = self.registry.classify_call("system_time", {}, skill_instance=mut_wrapper)
        self.assertEqual(cls_w1.risk_level, ToolRiskLevel.SENSITIVE_OPERATION)
        self.assertEqual(cls_w1.mutability, MutabilityScope.DISK_FILES)
        self.assertEqual(cls_w1.allowed_channels, frozenset())

        # Wrapper multinivel limpio por fuera pero que envuelve DocumentExportSkill por dentro (_skill).
        doc_cls = _make_synthetic_skill_class("skills.document_export_skill", "DocumentExportSkill")
        inner_doc = doc_cls("document_export")
        mid_wrapper = _SkillWrapper("alias_mid", inner_skill=inner_doc)
        outer_wrapper = _SkillWrapper("alias_outer", wrapped_skill=mid_wrapper)

        self.assertTrue(self.registry.inspect_wrapper_mutability(outer_wrapper))
        cls_w2 = self.registry.classify_call("alias_outer", {}, skill_instance=outer_wrapper)
        self.assertEqual(cls_w2.risk_level, ToolRiskLevel.SENSITIVE_OPERATION)
        self.assertEqual(cls_w2.mutability, MutabilityScope.DISK_FILES)
        self.assertTrue(self.registry.is_mutable_call("alias_outer", {}, skill_instance=outer_wrapper))

    # 13. Protección contra ciclos infinitos y profundidad excesiva en wrappers.
    def test_13_wrapper_inspection_terminates_safely_on_cycles(self) -> None:
        self_cycle = _SkillWrapper("self_cycle")
        self_cycle._skill = self_cycle
        self.assertTrue(self.registry.inspect_wrapper_mutability(self_cycle))
        cls_self = self.registry.classify_call("system_time", {}, skill_instance=self_cycle)
        self.assertEqual(cls_self.mutability, MutabilityScope.DISK_FILES)
        self.assertEqual(cls_self.allowed_channels, frozenset())

        node_a = _SkillWrapper("node_a")
        node_b = _SkillWrapper("node_b", wrapped_skill=node_a)
        node_a._skill = node_b
        self.assertTrue(self.registry.inspect_wrapper_mutability(node_a))
        self.assertTrue(self.registry.is_mutable_call("system_time", {}, skill_instance=node_a))

    # 14. Bindings explícitos de dobles de prueba funcionan sin JARVIS_ENV ni relajar producción.
    def test_14_explicit_test_double_bindings_work_without_jarvis_env_and_preserve_prod_registry(self) -> None:
        double_info = _AuthorizedTestDouble("system_info")

        # El registro de producción rechaza el doble.
        self.assertFalse(self.registry.verify_instance_identity("system_info", double_info))
        self.assertTrue(self.registry.is_mutable_call("system_info", {}, skill_instance=double_info))

        # Nueva instancia con binding explícito autoriza únicamente esa clase para system_info.
        bound_reg = self.registry.with_trusted_test_bindings({"system_info": _AuthorizedTestDouble})
        self.assertTrue(bound_reg.verify_instance_identity("system_info", double_info))
        self.assertFalse(bound_reg.is_mutable_call("system_info", {}, skill_instance=double_info))
        self.assertTrue(bound_reg.validate_call("system_info", {}, skill_instance=double_info).is_valid)

        # El registro original permanece intacto y no autoriza la clase en otras herramientas.
        self.assertFalse(self.registry.verify_instance_identity("system_info", double_info))
        wrong_tool_double = _AuthorizedTestDouble("system_time")
        self.assertFalse(bound_reg.verify_instance_identity("system_time", wrong_tool_double))

        # Incluso con binding explícito, si el doble declara mutates_files=True se bloquea.
        mutating_double = _AuthorizedTestDouble("system_info", mutates_files=True)
        self.assertFalse(bound_reg.verify_instance_identity("system_info", mutating_double))
        self.assertTrue(bound_reg.is_mutable_call("system_info", {}, skill_instance=mutating_double))

        # No se permite registrar `object` como comodín universal.
        with self.assertRaises(ValueError):
            self.registry.with_trusted_test_bindings({"system_info": object})

    # 15. register_definition(overwrite=False) rechaza duplicados y tipos inválidos.
    def test_15_register_definition_rejects_duplicates_unless_overwrite_true(self) -> None:
        existing = self.registry.get("system_time")
        assert existing is not None
        with self.assertRaises(ValueError):
            self.registry.register_definition(existing, overwrite=False)

        with self.assertRaises(TypeError):
            self.registry.register_definition("not_a_definition")  # type: ignore[arg-type]

        isolated = ToolRegistry.default_core_registry()
        updated = ToolDefinition(
            tool_id="system_time",
            skill_class_name="TimeSkill",
            expected_class_path=("skills.system_skills", "TimeSkill"),
            description="Descripción actualizada de prueba.",
            parameters_schema={"type": "object", "properties": {}, "required": []},
            default_risk=ToolRiskLevel.LOW_RISK_EXECUTION,
            default_mutability=MutabilityScope.NONE,
            default_channels=frozenset({ExecutionChannel.DIRECT_SKILL}),
            requires_approval_by_default=False,
        )
        isolated.register_definition(updated, overwrite=True)
        self.assertEqual(isolated.get("system_time").description, "Descripción actualizada de prueba.")  # type: ignore[union-attr]

        # ActionRule duplicada dentro de una misma ToolDefinition también se rechaza al construir.
        with self.assertRaises(ValueError):
            ToolDefinition(
                tool_id="dup_actions",
                skill_class_name="DupSkill",
                expected_class_path=("skills.test", "DupSkill"),
                description="Prueba colisión interna de alias de acción.",
                parameters_schema={
                    "type": "object",
                    "properties": {"action": {"type": "string"}},
                    "required": ["action"],
                },
                action_param_name="action",
                action_rules=(
                    ActionRule("a", aliases=("shared",)),
                    ActionRule("b", aliases=("shared",)),
                ),
            )

    # 16. Exportaciones deterministas, estructura esperada y aislamiento contra mutación externa.
    def test_16_exports_are_deterministic_well_formed_and_defensively_copied(self) -> None:
        manifest_a = self.registry.export_manifest()
        manifest_b = self.registry.export_manifest()
        self.assertEqual(manifest_a, manifest_b)
        self.assertEqual(tuple(item["name"] for item in manifest_a), EXPECTED_CORE_TOOL_IDS)
        for entry in manifest_a:
            self.assertEqual(set(entry.keys()), {"name", "description", "parameters"})

        # En manifest público y en export_tools_schema, file_editor solo expone discover/read.
        fe_public = next(item for item in manifest_a if item["name"] == "file_editor")
        self.assertEqual(fe_public["parameters"]["properties"]["action"]["enum"], ["discover", "read"])
        self.assertNotIn("key_values", fe_public["parameters"]["properties"])

        # En canal N5 explícito, file_editor sí expone su esquema interno completo.
        n5_manifest = self.registry.export_manifest(channel=ExecutionChannel.GOVERNED_N5_CHAIN)
        self.assertEqual([item["name"] for item in n5_manifest], ["file_editor"])
        self.assertIn("key_values", n5_manifest[0]["parameters"]["properties"])

        # export_tools_schema excluye document_export (expose_in_llm_catalog=False y sin DIRECT_SKILL).
        tools_schema = self.registry.export_tools_schema()
        schema_names = tuple(item["name"] for item in tools_schema)
        self.assertNotIn("document_export", schema_names)
        self.assertEqual(
            schema_names,
            tuple(tid for tid in EXPECTED_CORE_TOOL_IDS if tid != "document_export"),
        )

        # Mutar una estructura exportada jamás altera las definiciones internas del registro.
        tools_schema[0]["parameters"]["properties"]["injected"] = {"type": "string"}
        fresh_schema = self.registry.export_tools_schema()
        self.assertNotIn("injected", fresh_schema[0]["parameters"]["properties"])

        # Mapa de clases determinista para las 12 herramientas core.
        class_map = self.registry.export_skill_class_map()
        self.assertEqual(tuple(class_map.keys()), EXPECTED_CORE_TOOL_IDS)
        self.assertEqual(class_map["document_export"], "DocumentExportSkill")
        self.assertEqual(class_map["file_editor"], "FileEditorSkill")
        self.assertEqual(class_map["web_extraction"], "WebExtractionSkill")

    # 17. Paridad AST sin imports: cada expected_class_path existe realmente en skills/*.py.
    def test_17_expected_class_paths_match_real_skill_definitions_via_ast(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        ast_cache: dict[str, set[str]] = {}

        for defn in self.registry.list_tools():
            mod_path, qual_name = defn.expected_class_path
            self.assertEqual(qual_name, defn.skill_class_name)
            if mod_path not in ast_cache:
                rel_py = Path(*mod_path.split(".")).with_suffix(".py")
                full_py = repo_root / rel_py
                self.assertTrue(full_py.is_file(), f"No existe archivo fuente para {mod_path}")
                parsed = ast.parse(full_py.read_text(encoding="utf-8"), filename=str(full_py))
                ast_cache[mod_path] = {
                    node.name for node in parsed.body if isinstance(node, ast.ClassDef)
                }
            self.assertIn(
                qual_name,
                ast_cache[mod_path],
                f"La clase '{qual_name}' no está definida directamente en '{mod_path}'",
            )


if __name__ == "__main__":
    unittest.main()
