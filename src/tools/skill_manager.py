"""Gestor centralizado de registro, validación contractual y ejecución de skills.

En N9.1 / Tarea 2 (Bloque B1), `SkillManager` consume `ToolRegistry` como fuente
única de verdad (SSOT) declarativa para las 12 herramientas core del asistente:
- Verifica positivamente la identidad real de cada instancia core antes de ejecutarla.
- Valida y normaliza argumentos contra el contrato declarativo sin propagar excepciones
  inesperadas al usuario (convirtiendo fallos de validación en mensajes `str` seguros).
- Impide que `register_skill()` sobrescriba definiciones core o acepte colisiones de
  nombres de forma silenciosa.
- Mantiene compatibilidad defensiva con instancias construidas vía `SkillManager.__new__`
  sin conceder privilegios por defecto ni depender de `JARVIS_ENV=test`.
"""

from __future__ import annotations

import copy
import traceback
from collections.abc import Mapping
from typing import Any, Callable, Optional

from skills.base_skill import BaseSkill
from skills.document_export_skill import DocumentExportSkill
from skills.file_editor_skill import FileEditorSkill
from skills.system_skills import (
    AppLauncherSkill,
    ClipboardSkill,
    MediaControlSkill,
    StarkProtocolSkill,
    SystemInfoSkill,
    SystemPowerSkill,
    TimeSkill,
    VolumeControlSkill,
    WebSearchSkill,
)
from skills.web_extraction_skill import WebExtractionSkill
from src.tools.tool_registry import (
    ExecutionChannel,
    MutabilityScope,
    ToolDefinition,
    ToolRegistry,
    ToolRiskLevel,
)


def _matches_dynamic_type(value: Any, expected_type: str) -> bool:
    """Comprueba tipos básicos para skills dinámicas de usuario (`bool` nunca pasa por `int`)."""
    clean_t = expected_type.strip().lower()
    if clean_t in ("str", "string"):
        return isinstance(value, str)
    if clean_t in ("int", "integer"):
        return isinstance(value, int) and not isinstance(value, bool)
    if clean_t in ("float", "number"):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if clean_t in ("bool", "boolean"):
        return isinstance(value, bool)
    if clean_t in ("list", "array"):
        return isinstance(value, list)
    if clean_t in ("dict", "object", "mapping"):
        return isinstance(value, Mapping)
    # Tipo descriptivo libre no reconocido: no relaja controles sobre claves no declaradas.
    return True


class SkillManager:
    """Clase centralizadora para gestión, validación contractual y ejecución de skills."""

    def __init__(
        self,
        *,
        registry: Optional[ToolRegistry] = None,
        core_skill_overrides: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """Inicializa el gestor enlazado a `ToolRegistry` y registra las 12 skills core.

        Args:
            registry: Instancia opcional de `ToolRegistry` (ej. un registro aislado con
                `with_trusted_test_bindings()` para pruebas explícitas).
            core_skill_overrides: Instancias core configuradas explícitamente en tiempo
                de construcción (ej. `DocumentExportSkill(allowed_roots=[...])`). Cada
                instancia debe superar `ToolRegistry.verify_instance_identity()`.
        """
        if registry is not None and not isinstance(registry, ToolRegistry):
            raise TypeError(
                f"'registry' debe ser una instancia de ToolRegistry, se recibió {type(registry).__name__}."
            )
        self._registry: ToolRegistry = registry or ToolRegistry.default_core_registry()
        self.skills: dict[str, BaseSkill] = {}
        self._private_mode: bool = False
        # Guarda opcional de disponibilidad del runtime (N9.1): bloquea skills mutables si N5 está BLOCKED.
        self._mutation_guard: Optional[Callable[[str, dict, BaseSkill], tuple[bool, Optional[str]]]] = None

        self._register_default_skills(core_skill_overrides=core_skill_overrides)

        print(f"SkillManager inicializado con {len(self.skills)} habilidades registradas.")

    # ------------------------------------------------------------------
    # Helpers defensivos para compatibilidad segura con `SkillManager.__new__`
    # ------------------------------------------------------------------

    def _get_registry(self) -> ToolRegistry:
        """Obtiene el `ToolRegistry` activo incluso si no se ejecutó `__init__` (`__new__`).

        Nota de seguridad (F02): si `_registry` fue corrompido con un objeto que no es
        `ToolRegistry` (distinto de `None`), falla cerrado con `TypeError` en lugar de
        sustituirlo silenciosamente por el registro por defecto.
        """
        inst_dict = getattr(self, "__dict__", None)
        if isinstance(inst_dict, Mapping) and "_registry" in inst_dict:
            raw_reg = inst_dict["_registry"]
            if raw_reg is not None and not isinstance(raw_reg, ToolRegistry):
                raise TypeError(
                    f"ToolRegistry inválido en SkillManager: se encontró {type(raw_reg).__name__}."
                )
        reg = getattr(self, "_registry", None)
        if isinstance(reg, ToolRegistry):
            return reg
        default_reg = ToolRegistry.default_core_registry()
        self._registry = default_reg
        return default_reg

    @property
    def tool_registry(self) -> ToolRegistry:
        """Expone el `ToolRegistry` asociado al gestor."""
        return self._get_registry()

    def set_tool_registry(self, registry: ToolRegistry) -> None:
        """Asigna explícitamente un `ToolRegistry` (útil con `with_trusted_test_bindings()` en `__new__`)."""
        if not isinstance(registry, ToolRegistry):
            raise TypeError(
                f"Se esperaba una instancia de ToolRegistry, se recibió {type(registry).__name__}."
            )
        self._registry = registry

    @property
    def is_private_mode(self) -> bool:
        """Indica si el aislamiento de logs/trazas de modo privado está activo."""
        return bool(getattr(self, "_private_mode", False))

    def set_private_mode(self, enabled: bool) -> None:
        """Habilita o deshabilita el filtrado estricto de logs y trazas durante modo privado."""
        self._private_mode = bool(enabled)

    def set_mutation_guard(
        self,
        guard: Optional[Callable[[str, dict, BaseSkill], tuple[bool, Optional[str]]]],
    ) -> None:
        """Registra o limpia la guarda fail-closed previa a ejecutar skills mutables."""
        self._mutation_guard = guard

    def _evaluate_mutation_guard(
        self,
        skill_name: str,
        exec_args: dict[str, Any],
        skill_instance: Any,
    ) -> Optional[str]:
        """Evalúa la guarda de mutaciones del runtime; retorna mensaje de error si está bloqueada."""
        guard = getattr(self, "_mutation_guard", None)
        if guard is None:
            return None
        try:
            allowed, reason = guard(skill_name, exec_args, skill_instance)
        except Exception as exc:
            return (
                f"Error: Bloqueo preventivo (fail-closed) al verificar disponibilidad del runtime "
                f"para '{skill_name}': {type(exc).__name__}"
            )
        if not allowed:
            return (
                f"Error: {reason or f'La habilidad mutable {skill_name!r} está bloqueada por seguridad del runtime.'}"
            )
        return None

    # ------------------------------------------------------------------
    # Registro protegido de skills core y dinámicas
    # ------------------------------------------------------------------

    def _register_core_skill(self, skill: Any) -> None:
        """Registra una instancia core verificando positivamente su identidad contra `ToolRegistry`."""
        registry = self._get_registry()
        skill_name = getattr(skill, "name", None)
        if not isinstance(skill_name, str) or not skill_name.strip():
            raise ValueError("La instancia core debe declarar un atributo 'name' no vacío.")
        clean_name = skill_name.strip()
        defn = registry.get(clean_name)
        if defn is None:
            raise ValueError(f"'{clean_name}' no es una herramienta core declarada en ToolRegistry.")
        if not registry.verify_instance_identity(clean_name, skill):
            raise ValueError(
                f"Identidad inválida al inicializar la herramienta core '{clean_name}': "
                f"se esperaba {defn.expected_class_path[0]}.{defn.expected_class_path[1]}."
            )
        self.skills[clean_name] = skill
        print(f"Skill registrada: '{clean_name}'")

    def register_skill(self, skill: BaseSkill) -> None:
        """Registra una habilidad dinámica de usuario sin permitir colisiones ni sobrescritura core.

        Reglas de seguridad (Bloque B1):
        - Entradas que no heredan de `BaseSkill` se ignoran de forma conservadora sin crashear.
        - Si `skill.name` coincide con cualquier herramienta core de `ToolRegistry`, se rechaza
          explícitamente con `ValueError` (impidiendo suplantación o sobrescritura silenciosa).
        - Si `skill.name` ya existe en `self.skills`, se rechaza con `ValueError`.
        """
        if not isinstance(skill, BaseSkill):
            print("[!] Error: La skill proporcionada no hereda de BaseSkill.")
            return

        raw_name = getattr(skill, "name", None)
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError("No se puede registrar una skill con nombre vacío o inválido.")
        clean_name = raw_name.strip()

        registry = self._get_registry()
        if registry.get(clean_name) is not None:
            raise ValueError(
                f"Registro dinámico rechazado: '{clean_name}' es una herramienta core protegida "
                "por ToolRegistry y no puede sobrescribirse ni suplantarse mediante register_skill()."
            )

        skills_dict = getattr(self, "skills", None)
        if not isinstance(skills_dict, dict):
            skills_dict = {}
            self.skills = skills_dict

        if clean_name in skills_dict:
            raise ValueError(
                f"Colisión de nombres rechazada: la habilidad '{clean_name}' ya se encuentra registrada."
            )

        skills_dict[clean_name] = skill
        print(f"Skill registrada: '{clean_name}'")

    def _register_default_skills(
        self,
        *,
        core_skill_overrides: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """Instancia y registra las 12 habilidades core verificadas contra `ToolRegistry`."""
        overrides: dict[str, Any] = {}
        if core_skill_overrides is not None:
            if not isinstance(core_skill_overrides, Mapping):
                raise TypeError("'core_skill_overrides' debe ser un mapeo {tool_id: instancia}.")
            registry = self._get_registry()
            for raw_key, custom_inst in core_skill_overrides.items():
                if not isinstance(raw_key, str) or registry.get(raw_key.strip()) is None:
                    raise ValueError(
                        f"Override inválido '{raw_key}': solo se admiten herramientas core declaradas en ToolRegistry."
                    )
                clean_key = raw_key.strip()
                if getattr(custom_inst, "name", None) != clean_key:
                    raise ValueError(
                        f"El override para '{clean_key}' declara un nombre inconsistente "
                        f"({getattr(custom_inst, 'name', None)!r})."
                    )
                overrides[clean_key] = custom_inst

        default_factories: tuple[tuple[str, Callable[[], BaseSkill]], ...] = (
            ("system_time", TimeSkill),
            ("app_launcher", AppLauncherSkill),
            ("system_info", SystemInfoSkill),
            ("web_search", WebSearchSkill),
            ("activate_protocol", StarkProtocolSkill),
            ("volume_control", VolumeControlSkill),
            ("media_control", MediaControlSkill),
            ("clipboard_manager", ClipboardSkill),
            ("system_power", SystemPowerSkill),
            ("file_editor", FileEditorSkill),
            ("document_export", DocumentExportSkill),
            ("web_extraction", WebExtractionSkill),
        )

        for tool_id, factory in default_factories:
            instance = overrides[tool_id] if tool_id in overrides else factory()
            self._register_core_skill(instance)

    def get_skills_manifest(self) -> list[dict[str, Any]]:
        """Retorna el manifiesto descriptivo de skills activas derivando contratos core desde `ToolRegistry`.

        - Para cada herramienta core cuya instancia supere `verify_instance_identity`, expone
          el esquema canónico de `ToolRegistry` (en `file_editor`, únicamente `discover`/`read`).
        - Si una entrada con nombre core no supera verificación positiva de identidad (p. ej. un
          reemplazo no autorizado o un doble en `__new__` sin `with_trusted_test_bindings()`),
          se omite del manifiesto para no anunciarla como herramienta core verificada.
        - Para skills dinámicas legítimas (no core), devuelve una copia desacoplada de sus metadatos.
        """
        try:
            registry = self._get_registry()
        except Exception:
            return []
        skills_dict = getattr(self, "skills", None)
        if not isinstance(skills_dict, Mapping):
            return []

        manifest: list[dict[str, Any]] = []
        for key_name, skill in skills_dict.items():
            if not isinstance(key_name, str):
                continue
            clean_name = key_name.strip()
            defn = registry.get(clean_name)
            if defn is not None:
                if not registry.verify_instance_identity(clean_name, skill):
                    continue
                schema_channel = (
                    ExecutionChannel.DIRECT_SKILL
                    if ExecutionChannel.DIRECT_SKILL in defn.default_channels
                    or any(ExecutionChannel.DIRECT_SKILL in r.allowed_channels for r in defn.action_rules)
                    else ExecutionChannel.GOAL_SUPERVISOR
                )
                manifest.append(
                    {
                        "name": defn.tool_id,
                        "description": defn.description,
                        "parameters": defn.schema_for_channel(schema_channel),
                    }
                )
            elif isinstance(skill, BaseSkill) and getattr(skill, "name", None) == clean_name:
                raw_params = getattr(skill, "parameters", {})
                manifest.append(
                    {
                        "name": clean_name,
                        "description": str(getattr(skill, "description", "")),
                        "parameters": copy.deepcopy(raw_params) if isinstance(raw_params, dict) else {},
                    }
                )
        return manifest

    @staticmethod
    def _is_file_mutating_skill(
        skill_name: str,
        skill_instance: Any,
        registry: Optional[ToolRegistry] = None,
    ) -> bool:
        """Detecta skills que escriben o editan archivos en disco (incluyendo wrappers y ciclos)."""
        if registry is None:
            active_reg = ToolRegistry.default_core_registry()
        elif isinstance(registry, ToolRegistry):
            active_reg = registry
        else:
            return True
        defn = active_reg.get(skill_name)
        if defn is not None:
            if defn.default_mutability == MutabilityScope.DISK_FILES:
                return True
            if any(rule.mutability == MutabilityScope.DISK_FILES for rule in defn.action_rules):
                return True
        if active_reg._resolve_wrapper_mutability_scope(skill_instance) == MutabilityScope.DISK_FILES:
            return True
        return False

    # ------------------------------------------------------------------
    # Validación previa a la ejecución (core vía ToolRegistry + dinámicas)
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_execution_channel_for_core_tool(_defn: ToolDefinition) -> ExecutionChannel:
        """Determina el canal declarativo aplicable a llamadas directas en `SkillManager`.

        En N9.1 / Tarea 2 (Bloque B2), toda llamada por `execute_skill` o
        `execute_skill_with_envelope` se evalúa estrictamente bajo `DIRECT_SKILL`:
        - Acciones N5 de `file_editor` (`modify`/`backup`/`rollback`/`update_key`) quedan rechazadas.
        - `document_export` (restringida a `GOAL_SUPERVISOR` con aprobación explícita) queda
          rechazada en ejecución directa; debe invocarse mediante `execute_supervised_skill()`.
        """
        return ExecutionChannel.DIRECT_SKILL

    @staticmethod
    def _validate_dynamic_skill_args(
        skill_name: str,
        skill_instance: BaseSkill,
        params: Any,
        kwargs: Mapping[str, Any],
    ) -> tuple[bool, dict[str, Any], Optional[str]]:
        """Valida de forma conservadora argumentos de una skill dinámica no perteneciente a `ToolRegistry`."""
        if params is not None and not isinstance(params, Mapping):
            return (
                False,
                {},
                f"Error: Acción rechazada en '{skill_name}': los parámetros deben ser un diccionario válido.",
            )

        consolidated: dict[str, Any] = {}
        if isinstance(params, Mapping):
            for k, v in params.items():
                if not isinstance(k, str):
                    return (
                        False,
                        {},
                        f"Error: Acción rechazada en '{skill_name}': todas las claves de parámetros deben ser texto.",
                    )
                consolidated[k] = copy.deepcopy(v)

        for k, v in kwargs.items():
            if not isinstance(k, str):
                return (
                    False,
                    {},
                    f"Error: Acción rechazada en '{skill_name}': todas las claves de argumentos deben ser texto.",
                )
            if k in consolidated and (type(consolidated[k]) is not type(v) or consolidated[k] != v):
                return (
                    False,
                    {},
                    f"Error: Acción rechazada en '{skill_name}': colisión ambigua en el parámetro '{k}'.",
                )
            consolidated[k] = copy.deepcopy(v)

        schema = getattr(skill_instance, "parameters", {})
        if not isinstance(schema, Mapping):
            return (
                False,
                {},
                f"Error: Acción rechazada en '{skill_name}': esquema de parámetros inválido en la skill dinámica.",
            )

        # Caso 1: skill dinámica sin parámetros declarados (`{}`).
        if len(schema) == 0:
            if consolidated:
                unknown_list = ", ".join(sorted(consolidated.keys()))
                return (
                    False,
                    {},
                    f"Error: Acción rechazada en '{skill_name}': parámetros no permitidos ({unknown_list}).",
                )
            return True, {}, None

        # Caso 2: esquema estilo JSON Schema (`{"type": "object", "properties": {...}}`).
        if schema.get("type") == "object" or isinstance(schema.get("properties"), Mapping):
            props = schema.get("properties")
            if not isinstance(props, Mapping):
                props = {}
            required_keys = schema.get("required") or ()
            for req in required_keys:
                if req not in consolidated or consolidated[req] is None:
                    return (
                        False,
                        {},
                        f"Error: Acción rechazada en '{skill_name}': falta el parámetro obligatorio '{req}'.",
                    )
                prop_spec = props.get(req)
                if (
                    isinstance(prop_spec, Mapping)
                    and prop_spec.get("type") == "string"
                    and isinstance(consolidated[req], str)
                    and not consolidated[req].strip()
                ):
                    return (
                        False,
                        {},
                        f"Error: Acción rechazada en '{skill_name}': el parámetro obligatorio '{req}' está vacío.",
                    )

            allow_extra = schema.get("additionalProperties") is True
            if not allow_extra:
                for key in consolidated:
                    if key not in props:
                        return (
                            False,
                            {},
                            f"Error: Acción rechazada en '{skill_name}': parámetro desconocido '{key}'.",
                        )

            for key, value in consolidated.items():
                prop_spec = props.get(key)
                if not isinstance(prop_spec, Mapping):
                    continue
                expected_t = prop_spec.get("type")
                if isinstance(expected_t, str) and not _matches_dynamic_type(value, expected_t):
                    return (
                        False,
                        {},
                        f"Error: Acción rechazada en '{skill_name}': tipo inválido para '{key}' "
                        f"(se esperaba '{expected_t}', se recibió '{type(value).__name__}').",
                    )
                enum_vals = prop_spec.get("enum")
                if isinstance(enum_vals, (list, tuple)) and not any(
                    type(value) is type(c) and value == c for c in enum_vals
                ):
                    return (
                        False,
                        {},
                        f"Error: Acción rechazada en '{skill_name}': valor no permitido para '{key}'.",
                    )
            return True, consolidated, None

        # Caso 3: mapa simple `{param_name: type_hint_str}` usado en skills dinámicas livianas.
        for key, value in consolidated.items():
            if key not in schema:
                return (
                    False,
                    {},
                    f"Error: Acción rechazada en '{skill_name}': parámetro desconocido '{key}'.",
                )
            type_hint = schema[key]
            if isinstance(type_hint, str) and not _matches_dynamic_type(value, type_hint):
                return (
                    False,
                    {},
                    f"Error: Acción rechazada en '{skill_name}': tipo inválido para '{key}' "
                    f"(se esperaba '{type_hint}', se recibió '{type(value).__name__}').",
                )
        return True, consolidated, None

    def _prepare_validated_call(
        self,
        skill_name: str,
        params: Any,
        kwargs: Mapping[str, Any],
    ) -> tuple[Optional[Any], dict[str, Any], Optional[str]]:
        """Verifica registro, modo privado, identidad contractual, esquema y guarda de runtime."""
        skills_dict = getattr(self, "skills", None)
        if not isinstance(skill_name, str) or not isinstance(skills_dict, Mapping) or skill_name not in skills_dict:
            return (
                None,
                {},
                f"Lo siento señor, la habilidad '{skill_name}' no está registrada en mis sistemas.",
            )

        skill_instance = skills_dict[skill_name]
        try:
            registry = self._get_registry()
        except Exception as exc:
            return (
                None,
                {},
                f"Error: Acción rechazada en '{skill_name}': registro ToolRegistry inválido ({type(exc).__name__}).",
            )
        if not isinstance(registry, ToolRegistry):
            return (
                None,
                {},
                f"Error: Acción rechazada en '{skill_name}': registro ToolRegistry inválido.",
            )
        private_mode = self.is_private_mode

        if private_mode and self._is_file_mutating_skill(skill_name, skill_instance, registry=registry):
            return (
                None,
                {},
                (
                    f"Error: La habilidad de escritura en disco '{skill_name}' está bloqueada "
                    "durante el modo privado para impedir persistencia de datos de la sesión."
                ),
            )

        defn = registry.get(skill_name)
        if defn is not None:
            # 1. Verificación positiva de identidad (rechaza wrappers, mocks genéricos, clases homónimas
            #    e instancias inyectadas por __new__ sin with_trusted_test_bindings()).
            if not registry.verify_instance_identity(defn.tool_id, skill_instance):
                return (
                    None,
                    {},
                    (
                        f"Error: Acción rechazada en '{skill_name}': la instancia registrada no superó "
                        f"la verificación positiva de identidad contractual "
                        f"({defn.expected_class_path[0]}.{defn.expected_class_path[1]})."
                    ),
                )

            # 2. Validación y normalización centralizada mediante ToolRegistry.
            target_channel = self._resolve_execution_channel_for_core_tool(defn)
            validation = registry.validate_call(
                defn.tool_id,
                params,
                channel=target_channel,
                strict_unknown_keys=True,
                skill_instance=skill_instance,
                extra_kwargs=kwargs,
            )
            if not validation.is_valid:
                joined_errors = "; ".join(validation.errors)
                return (
                    None,
                    {},
                    f"Error: Acción rechazada en '{skill_name}': {joined_errors}",
                )

            exec_args = validation.normalized_params
        else:
            # Skill dinámica no declarada en ToolRegistry: jamás hereda privilegios core y debe
            # ser instancia genuina de BaseSkill con argumentos consistentes con su esquema.
            if not isinstance(skill_instance, BaseSkill) or not callable(getattr(skill_instance, "execute", None)):
                return (
                    None,
                    {},
                    f"Error: Acción rechazada en '{skill_name}': la instancia dinámica no es una BaseSkill válida.",
                )
            if (
                getattr(skill_instance, "wrapped_skill", None) is not None
                or getattr(skill_instance, "_skill", None) is not None
            ):
                return (
                    None,
                    {},
                    f"Error: Acción rechazada en '{skill_name}': no se permiten wrappers dinámicos no verificados.",
                )
            valid_dyn, exec_args, dyn_err = self._validate_dynamic_skill_args(
                skill_name, skill_instance, params, kwargs
            )
            if not valid_dyn:
                return None, {}, dyn_err

        # 3. Guarda de mutación del runtime (N9.1 RuntimeReadiness).
        guard_error = self._evaluate_mutation_guard(skill_name, exec_args, skill_instance)
        if guard_error is not None:
            return None, {}, guard_error

        return skill_instance, exec_args, None

    # ------------------------------------------------------------------
    # API pública de ejecución
    # ------------------------------------------------------------------

    def execute_skill(self, skill_name: str, params: dict | None = None, **kwargs: Any) -> str:
        """Valida contractualmente y ejecuta una skill registrada devolviendo siempre `str`."""
        skill_instance, exec_args, prep_error = self._prepare_validated_call(skill_name, params, kwargs)
        if prep_error is not None or skill_instance is None:
            return prep_error or f"Error: Acción rechazada en '{skill_name}'."

        private_mode = self.is_private_mode
        try:
            if private_mode:
                print(f"[SkillManager] Ejecutando skill: '{skill_name}' (argumentos omitidos por modo privado)")
            else:
                print(f"[SkillManager] Ejecutando skill: '{skill_name}' con argumentos: {exec_args}")
            result = skill_instance.execute(**exec_args)
            return result if isinstance(result, str) else str(result)
        except Exception as exc:
            if private_mode:
                print(f"[X] Error al ejecutar la skill '{skill_name}' (detalle omitido por modo privado).")
            else:
                print(f"[X] Error al ejecutar la skill '{skill_name}': {exc}")
                traceback.print_exc()
            return f"Lo siento señor, ocurrió un error interno al ejecutar la habilidad {skill_name}."

    def execute_skill_with_envelope(
        self,
        skill_name: str,
        params: dict | None = None,
        **kwargs: Any,
    ) -> tuple[str, dict | None]:
        """Valida contractualmente y ejecuta una skill devolviendo `(texto_respuesta, envelope_aislado)`."""
        skill_instance, exec_args, prep_error = self._prepare_validated_call(skill_name, params, kwargs)
        if prep_error is not None or skill_instance is None:
            return prep_error or f"Error: Acción rechazada en '{skill_name}'.", None

        private_mode = self.is_private_mode
        try:
            if private_mode:
                print(f"[SkillManager] Ejecutando skill: '{skill_name}' (argumentos omitidos por modo privado)")
            else:
                print(f"[SkillManager] Ejecutando skill: '{skill_name}' con argumentos: {exec_args}")
            if hasattr(skill_instance, "execute_with_envelope"):
                text_out, envelope, _report = skill_instance.execute_with_envelope(exec_args)
                return (text_out if isinstance(text_out, str) else str(text_out)), envelope
            result = skill_instance.execute(**exec_args)
            return (result if isinstance(result, str) else str(result)), None
        except Exception as exc:
            if private_mode:
                print(f"[X] Error al ejecutar la skill '{skill_name}' (detalle omitido por modo privado).")
            else:
                print(f"[X] Error al ejecutar la skill '{skill_name}': {exc}")
                traceback.print_exc()
            return (
                f"Lo siento señor, ocurrió un error interno al ejecutar la habilidad {skill_name}.",
                None,
            )

    def execute_supervised_skill(
        self,
        skill_name: str,
        params: Mapping[str, Any] | None = None,
        *,
        channel: ExecutionChannel = ExecutionChannel.GOAL_SUPERVISOR,
        approval_granted: bool = False,
        approval_hash: Optional[str] = None,
        suppress_log_details: bool = False,
    ) -> tuple[str, dict | None]:
        """Ejecuta una herramienta declarada a través del canal supervisado N6 (`GOAL_SUPERVISOR`).

        Garantías no negociables (N9.1 / Tarea 2 - Bloque B2):
        - Solo admite `ExecutionChannel.GOAL_SUPERVISOR`; cualquier operación `GOVERNED_N5_CHAIN`
          queda rechazada porque pertenece exclusivamente a `ChainOrchestrator`.
        - Exige que la herramienta esté declarada en `ToolRegistry` y supere verificación
          positiva de identidad (`verify_instance_identity`).
        - `GOAL_SUPERVISOR` no constituye autorización implícita: cuando la herramienta o acción
          es `SENSITIVE_OPERATION` o `requires_approval_by_default`, exige prueba explícita
          (`approval_granted=True` y `approval_hash` no vacío).
        - Respeta modo privado y guarda `RuntimeReadiness` (`_evaluate_mutation_guard`).
        """
        if channel != ExecutionChannel.GOAL_SUPERVISOR:
            return (
                f"Error: Acción rechazada en '{skill_name}': canal supervisado inválido ({channel!r}).",
                None,
            )

        skills_dict = getattr(self, "skills", None)
        if not isinstance(skill_name, str) or not isinstance(skills_dict, Mapping) or skill_name not in skills_dict:
            return (
                f"Error: Acción rechazada en '{skill_name}': la habilidad no está registrada en SkillManager.",
                None,
            )

        skill_instance = skills_dict[skill_name]
        try:
            registry = self._get_registry()
        except Exception as exc:
            return (
                f"Error: Acción rechazada en '{skill_name}': registro ToolRegistry inválido ({type(exc).__name__}).",
                None,
            )
        if not isinstance(registry, ToolRegistry):
            return (
                f"Error: Acción rechazada en '{skill_name}': registro ToolRegistry inválido.",
                None,
            )
        private_mode = self.is_private_mode

        if private_mode and self._is_file_mutating_skill(skill_name, skill_instance, registry=registry):
            return (
                (
                    f"Error: La habilidad de escritura en disco '{skill_name}' está bloqueada "
                    "durante el modo privado para impedir persistencia de datos de la sesión."
                ),
                None,
            )

        defn = registry.get(skill_name)
        if defn is None:
            return (
                f"Error: Acción rechazada en '{skill_name}': la herramienta no está declarada en ToolRegistry.",
                None,
            )

        if not registry.verify_instance_identity(defn.tool_id, skill_instance):
            return (
                (
                    f"Error: Acción rechazada en '{skill_name}': la instancia registrada no superó "
                    f"la verificación positiva de identidad contractual "
                    f"({defn.expected_class_path[0]}.{defn.expected_class_path[1]})."
                ),
                None,
            )

        validation = registry.validate_call(
            defn.tool_id,
            params,
            channel=ExecutionChannel.GOAL_SUPERVISOR,
            strict_unknown_keys=True,
            skill_instance=skill_instance,
        )
        if validation.requires_chain_orchestrator or not validation.is_valid:
            joined_errors = "; ".join(validation.errors) or "canal o parámetros no permitidos"
            return (
                f"Error: Acción rechazada en '{skill_name}': {joined_errors}",
                None,
            )

        needs_explicit_approval = (
            defn.requires_approval_by_default
            or validation.effective_risk == ToolRiskLevel.SENSITIVE_OPERATION
        )
        if needs_explicit_approval and (
            approval_granted is not True
            or not isinstance(approval_hash, str)
            or not approval_hash.strip()
        ):
            return (
                (
                    f"Error: Acción rechazada en '{skill_name}': la operación sensible en canal "
                    f"'{ExecutionChannel.GOAL_SUPERVISOR.value}' requiere aprobación explícita vinculada al plan."
                ),
                None,
            )

        exec_args = validation.normalized_params
        guard_error = self._evaluate_mutation_guard(skill_name, exec_args, skill_instance)
        if guard_error is not None:
            return guard_error, None

        omit_details = bool(private_mode or suppress_log_details)
        if omit_details:
            print(f"[SkillManager] Ejecutando skill supervisada: '{skill_name}' (argumentos omitidos)")
        else:
            print(f"[SkillManager] Ejecutando skill supervisada: '{skill_name}' con argumentos: {exec_args}")

        if hasattr(skill_instance, "execute_with_envelope"):
            text_out, envelope, _report = skill_instance.execute_with_envelope(exec_args)
            return (text_out if isinstance(text_out, str) else str(text_out)), envelope
        result = skill_instance.execute(**exec_args)
        return (result if isinstance(result, str) else str(result)), None
