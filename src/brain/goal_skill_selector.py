"""Selector y validador declarativo de capacidades reales para el motor N6.

En N9.1 / Tarea 2 (Bloque B2), `GoalSkillSelector` delega íntegramente contratos,
normalización de parámetros, clasificación de riesgo, alcance de mutabilidad,
requerimiento de red y canales de ejecución en `ToolRegistry` (SSOT):
- Elimina las tablas manuales duplicadas (`BASE_SKILL_RISK_MAP`, `FILE_MUTATING_SKILLS`,
  `NETWORK_SKILLS` y `SYSTEM_MUTATING_SKILLS`).
- Clasifica correctamente todas las variantes de escritura de `clipboard_manager`
  (`write`, `copiar`, `copy`, `escribir`, `guardar`) como `SENSITIVE_OPERATION`.
- Distingue en `file_editor` acciones públicas de lectura (`discover`, `read` en
  `GOAL_SUPERVISOR`) frente a operaciones mutables exclusivas de `GOVERNED_N5_CHAIN`
  (`modify`, `backup`, `rollback`, `update_key`).
- Rechaza de forma conservadora (fail-closed) herramientas no declaradas, acciones
  desconocidas, tipos inválidos, wrappers e identidades no verificadas.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Optional

from src.brain.goal_models import (
    Constraints,
    GoalPlanningError,
    GoalPolicyViolationError,
    GoalTask,
    TaskRiskCategory,
)
from src.tools.skill_manager import SkillManager
from src.tools.tool_registry import (
    ExecutionChannel,
    MutabilityScope,
    ToolCallClassification,
    ToolRegistry,
    ToolRiskLevel,
)


# Claves internas de gobernanza N5/N6 que jamás pueden aceptarse como parámetros de una skill.
FORBIDDEN_GOVERNANCE_PARAM_KEYS: frozenset[str] = frozenset(
    {
        "use_chain_orchestrator",
        "modifies_files",
        "mutates_files",
        "approval_granted",
        "approval_token",
        "approval_hash",
        "execution_channel",
        "channel",
        "trusted_test_bindings",
        "bypass_n5",
        "allow_permission_grant",
    }
)


@dataclass(frozen=True)
class SkillSelectionResult:
    """Resultado trazable de selección, clasificación y validación contractual de una skill."""

    skill_name: Optional[str]
    risk_category: TaskRiskCategory
    requires_approval: bool
    requires_chain_orchestrator: bool
    reason: str
    validated_params: dict[str, Any]
    execution_channel: Optional[ExecutionChannel] = None
    mutability: MutabilityScope = MutabilityScope.NONE


class GoalSkillSelector:
    """Consulta `SkillManager` y `ToolRegistry` para validar y clasificar subtareas N6."""

    def __init__(self, skill_manager: Optional[SkillManager] = None) -> None:
        # Reutiliza `SkillManager` y su `ToolRegistry` asociado sin acoplar audio ni clientes LLM.
        self.skill_manager: SkillManager = skill_manager or SkillManager()

    def _get_registry(self) -> ToolRegistry:
        """Obtiene y valida el `ToolRegistry` efectivo del `SkillManager` (fail-closed)."""
        from src.runtime.readiness import resolve_effective_tool_registry

        eff_reg = resolve_effective_tool_registry(self.skill_manager)
        if eff_reg is None:
            return ToolRegistry.default_core_registry()
        if isinstance(eff_reg, ToolRegistry):
            return eff_reg
        raise GoalPolicyViolationError(
            "El ToolRegistry asociado a SkillManager es inválido o de tipo no confiable."
        )

    def _get_skills_map(self) -> Mapping[str, Any]:
        """Devuelve el diccionario de instancias registradas en `SkillManager`."""
        raw = getattr(self.skill_manager, "skills", None)
        return raw if isinstance(raw, Mapping) else {}

    def has_skill(self, skill_name: Optional[str]) -> bool:
        """Verifica que la skill esté registrada, declarada en `ToolRegistry` y tenga identidad válida."""
        if not isinstance(skill_name, str) or not skill_name.strip():
            return False
        clean_name = skill_name.strip()
        skills_map = self._get_skills_map()
        if clean_name not in skills_map:
            return False
        try:
            registry = self._get_registry()
        except Exception:
            return False
        defn = registry.get(clean_name)
        if defn is None:
            return False
        if not registry.verify_instance_identity(defn.tool_id, skills_map[clean_name]):
            return False
        return (
            registry._definition_supports_channel(defn, ExecutionChannel.GOAL_SUPERVISOR)
            or registry._definition_supports_channel(defn, ExecutionChannel.GOVERNED_N5_CHAIN)
        )

    def available_skill_names(self) -> list[str]:
        """Devuelve en orden determinista las skills registradas y verificadas contra `ToolRegistry`."""
        skills_map = self._get_skills_map()
        return sorted(
            name.strip()
            for name in skills_map.keys()
            if isinstance(name, str) and self.has_skill(name)
        )

    def get_manifest_summary(self) -> list[dict[str, Any]]:
        """Expone al planificador únicamente definiciones declaradas y verificadas en `ToolRegistry`."""
        registry = self._get_registry()
        manifest = self.skill_manager.get_skills_manifest()
        return [
            entry
            for entry in manifest
            if isinstance(entry.get("name"), str) and registry.get(entry["name"]) is not None
        ]

    def get_canonical_skill_schema(
        self,
        skill_name: Optional[str],
        params: Optional[Mapping[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        """Obtiene el esquema canónico de `ToolRegistry` para la llamada o canal N6 aplicable."""
        if not isinstance(skill_name, str) or not skill_name.strip():
            return None
        registry = self._get_registry()
        defn = registry.get(skill_name.strip())
        if defn is None:
            return None
        classification = self.classify_skill_call(defn.tool_id, params)
        if ExecutionChannel.GOVERNED_N5_CHAIN in classification.allowed_channels:
            return defn.schema_for_channel(ExecutionChannel.GOVERNED_N5_CHAIN)
        return defn.schema_for_channel(ExecutionChannel.GOAL_SUPERVISOR)

    def classify_skill_call(
        self,
        skill_name: Optional[str],
        params: Optional[Mapping[str, Any]] = None,
    ) -> ToolCallClassification:
        """Clasifica `(risk_level, mutability, allowed_channels)` mediante `ToolRegistry` (fail-closed)."""
        if not isinstance(skill_name, str) or not skill_name.strip():
            return ToolCallClassification(
                risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                mutability=MutabilityScope.DISK_FILES,
                allowed_channels=frozenset(),
            )
        clean_name = skill_name.strip()
        try:
            registry = self._get_registry()
        except Exception:
            return ToolCallClassification(
                risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                mutability=MutabilityScope.DISK_FILES,
                allowed_channels=frozenset(),
            )
        skills_map = self._get_skills_map()
        skill_inst = skills_map.get(clean_name)

        # Si la skill no está registrada en SkillManager, no puede heredar privilegios LOW_RISK por nombre.
        if skill_inst is None:
            wrapper_scope = MutabilityScope.DISK_FILES
            return ToolCallClassification(
                risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                mutability=wrapper_scope,
                allowed_channels=frozenset(),
            )

        return registry.classify_call(
            clean_name,
            params,
            skill_instance=skill_inst,
        )

    def classify_skill_risk(
        self,
        skill_name: Optional[str],
        params: Optional[dict[str, Any]] = None,
    ) -> TaskRiskCategory:
        """Determina el nivel de riesgo conservador consultando `ToolRegistry.classify_call()`."""
        if skill_name is None:
            return TaskRiskCategory.SAFE_PLANNING

        classification = self.classify_skill_call(skill_name, params)
        if not classification.allowed_channels:
            return TaskRiskCategory.SENSITIVE_OPERATION
        if classification.risk_level == ToolRiskLevel.LOW_RISK_EXECUTION:
            return TaskRiskCategory.LOW_RISK_EXECUTION
        return TaskRiskCategory.SENSITIVE_OPERATION

    def resolve_execution_channel(
        self,
        skill_name: Optional[str],
        params: Optional[Mapping[str, Any]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> Optional[ExecutionChannel]:
        """Deriva el canal de ejecución exclusivamente desde `ToolRegistry` y las reglas N5/N6."""
        meta = metadata if isinstance(metadata, Mapping) else {}
        if skill_name is None:
            if bool(meta.get("use_chain_orchestrator")):
                return ExecutionChannel.GOVERNED_N5_CHAIN
            return None

        clean_name = skill_name.strip()
        classification = self.classify_skill_call(clean_name, params)
        if (
            classification.requires_chain_orchestrator
            or ExecutionChannel.GOVERNED_N5_CHAIN in classification.allowed_channels
        ):
            return ExecutionChannel.GOVERNED_N5_CHAIN

        # Flujo determinista de optimización N6: `file_editor` delega descubrimiento + ChangePlan a N5.
        if clean_name == "file_editor" and bool(meta.get("use_chain_orchestrator")):
            return ExecutionChannel.GOVERNED_N5_CHAIN

        if ExecutionChannel.GOAL_SUPERVISOR in classification.allowed_channels:
            return ExecutionChannel.GOAL_SUPERVISOR

        raise GoalPlanningError(
            f"La llamada a '{clean_name}' no tiene ningún canal de ejecución N6 autorizado en ToolRegistry."
        )

    def requires_chain_orchestrator(
        self,
        skill_name: Optional[str],
        metadata: Optional[dict[str, Any]] = None,
        params: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        """Indica si la tarea debe delegarse obligatoriamente a `ChainOrchestrator` (`GOVERNED_N5_CHAIN`)."""
        meta = metadata if isinstance(metadata, Mapping) else {}
        if skill_name is None:
            return bool(meta.get("use_chain_orchestrator"))

        clean_name = skill_name.strip() if isinstance(skill_name, str) else ""
        if not clean_name:
            return False

        if params is not None:
            classification = self.classify_skill_call(clean_name, params)
            if (
                classification.requires_chain_orchestrator
                or ExecutionChannel.GOVERNED_N5_CHAIN in classification.allowed_channels
            ):
                return True
            if clean_name == "file_editor" and bool(meta.get("use_chain_orchestrator")):
                return True
            return False

        registry = self._get_registry()
        defn = registry.get(clean_name)
        if defn is not None and defn.default_channels == frozenset({ExecutionChannel.GOVERNED_N5_CHAIN}):
            return True
        if clean_name == "file_editor" and bool(meta.get("use_chain_orchestrator")):
            return True
        return False

    def validate_skill_parameters(
        self,
        skill_name: str,
        params: Optional[dict[str, Any]],
    ) -> dict[str, Any]:
        """Valida existencia, identidad positiva, tipos, acciones y esquema canónico con `ToolRegistry`."""
        if not isinstance(skill_name, str) or not skill_name.strip():
            raise GoalPlanningError("El identificador de la skill debe ser un texto no vacío.")
        clean_name = skill_name.strip()

        skills_map = self._get_skills_map()
        registry = self._get_registry()
        defn = registry.get(clean_name)

        if clean_name not in skills_map or defn is None:
            available = ", ".join(self.available_skill_names()) or "(ninguna)"
            raise GoalPlanningError(
                f"La skill solicitada '{clean_name}' no existe o no está declarada en ToolRegistry. "
                f"Disponibles: {available}."
            )

        skill_inst = skills_map[clean_name]
        if not registry.verify_instance_identity(defn.tool_id, skill_inst):
            raise GoalPlanningError(
                f"La instancia registrada para '{clean_name}' no superó la verificación positiva "
                f"de identidad de ToolRegistry ({defn.expected_class_path[0]}.{defn.expected_class_path[1]})."
            )

        if params is not None and not isinstance(params, Mapping):
            raise GoalPlanningError(
                f"Los parámetros para '{clean_name}' deben ser un diccionario/mapping válido."
            )

        raw_map = params or {}
        smuggled_gov = sorted(
            str(k) for k in raw_map.keys() if str(k).strip() in FORBIDDEN_GOVERNANCE_PARAM_KEYS
        )
        if smuggled_gov:
            raise GoalPlanningError(
                f"Se rechazaron metadatos internos de gobernanza infiltrados como parámetros "
                f"en '{clean_name}': {', '.join(smuggled_gov)}."
            )

        classification = registry.classify_call(
            defn.tool_id,
            raw_map,
            skill_instance=skill_inst,
        )
        target_channel = (
            ExecutionChannel.GOVERNED_N5_CHAIN
            if ExecutionChannel.GOVERNED_N5_CHAIN in classification.allowed_channels
            else ExecutionChannel.GOAL_SUPERVISOR
        )

        validation = registry.validate_call(
            defn.tool_id,
            raw_map,
            channel=target_channel,
            strict_unknown_keys=True,
            skill_instance=skill_inst,
        )
        if not validation.is_valid:
            raise GoalPlanningError(
                f"Parámetros inválidos para '{defn.tool_id}': {'; '.join(validation.errors)}"
            )

        norm_params = validation.normalized_params

        # Reglas semánticas obligatorias para planificación determinista y asistida en N6.
        if defn.tool_id == "web_extraction" and not any(
            norm_params.get(k) is not None for k in ("url", "urls", "query")
        ):
            raise GoalPlanningError(
                "En 'web_extraction' debe indicarse 'url', 'urls' o 'query'."
            )
        if defn.tool_id == "clipboard_manager" and norm_params.get("action") == "copiar":
            txt = norm_params.get("text")
            if not isinstance(txt, str) or not txt.strip():
                raise GoalPlanningError(
                    "En 'clipboard_manager', la acción de escritura ('copiar'/'write') requiere 'text' no vacío."
                )
        if defn.tool_id == "file_editor" and norm_params.get("action") == "read":
            fp = norm_params.get("file_path")
            if not isinstance(fp, str) or not fp.strip():
                raise GoalPlanningError(
                    "En 'file_editor', la acción 'read' requiere 'file_path' no vacío."
                )

        return norm_params

    def check_constraints_compliance(
        self,
        *,
        skill_name: Optional[str],
        params: Optional[dict[str, Any]],
        constraints: Constraints,
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        """Rechaza tareas incompatibles con restricciones del objetivo consultando `ToolRegistry`."""
        meta = metadata if isinstance(metadata, Mapping) else {}
        if skill_name is None and not bool(meta.get("use_chain_orchestrator")):
            return

        clean_name = (skill_name or "").strip()
        if clean_name in [item.strip() for item in constraints.forbidden_actions]:
            raise GoalPolicyViolationError(
                f"La acción '{clean_name}' está explícitamente prohibida por las restricciones del objetivo."
            )

        registry = self._get_registry()
        defn = registry.get(clean_name) if clean_name else None
        classification = (
            self.classify_skill_call(clean_name, params)
            if clean_name
            else ToolCallClassification(
                risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                mutability=MutabilityScope.DISK_FILES,
                allowed_channels=frozenset({ExecutionChannel.GOVERNED_N5_CHAIN}),
            )
        )

        is_file_mutation = (
            classification.mutability == MutabilityScope.DISK_FILES
            or bool(meta.get("modifies_files"))
            or bool(meta.get("use_chain_orchestrator"))
        )
        if is_file_mutation and (constraints.read_only or not constraints.allow_file_modifications):
            raise GoalPolicyViolationError(
                f"La tarea con '{clean_name or 'chain_orchestrator'}' intenta modificar archivos, "
                "pero el objetivo tiene restricción de solo lectura / sin modificación de archivos."
            )

        if constraints.read_only and classification.is_mutable:
            if clean_name == "clipboard_manager":
                raise GoalPolicyViolationError(
                    "No se permite escribir en el portapapeles bajo restricción de solo lectura."
                )
            raise GoalPolicyViolationError(
                f"La skill '{clean_name}' genera cambios de estado y está bloqueada en modo solo lectura."
            )

        if not constraints.allow_network and defn is not None and defn.requires_network:
            raise GoalPolicyViolationError(
                f"La skill '{clean_name}' requiere red y el objetivo prohibió acceso de red."
            )

    def validate_task(self, task: GoalTask, constraints: Constraints) -> SkillSelectionResult:
        """Valida una `GoalTask` completa y normaliza su riesgo, aprobación y canal desde `ToolRegistry`."""
        meta = task.metadata if isinstance(task.metadata, Mapping) else {}
        for illegal_meta_key in ("bypass_n5", "trusted_test_bindings", "allow_permission_grant"):
            if illegal_meta_key in meta:
                raise GoalPolicyViolationError(
                    f"Metadato de gobernanza prohibido detectado en tarea '{task.task_id}': '{illegal_meta_key}'."
                )

        if task.skill_name is not None:
            validated_params = self.validate_skill_parameters(task.skill_name, task.skill_params)
            classification = self.classify_skill_call(task.skill_name, validated_params)
            defn = self._get_registry().get(task.skill_name)
        else:
            if task.skill_params:
                raise GoalPlanningError(
                    f"La tarea cognitiva '{task.task_id}' (skill_name=None) no puede recibir skill_params."
                )
            validated_params = {}
            classification = ToolCallClassification(
                risk_level=ToolRiskLevel.LOW_RISK_EXECUTION,
                mutability=MutabilityScope.NONE,
                allowed_channels=frozenset(),
            )
            defn = None

        self.check_constraints_compliance(
            skill_name=task.skill_name,
            params=validated_params,
            constraints=constraints,
            metadata=task.metadata,
        )

        resolved_channel = self.resolve_execution_channel(
            task.skill_name,
            validated_params,
            task.metadata,
        )

        # Rechazar cualquier intento externo de forzar un canal distinto en metadata.
        for ch_key in ("execution_channel", "channel"):
            if ch_key in meta and meta[ch_key] is not None:
                expected_val = resolved_channel.value if resolved_channel is not None else None
                if str(meta[ch_key]).strip() != expected_val:
                    raise GoalPolicyViolationError(
                        f"Intento rechazado de alterar el canal de ejecución en '{task.task_id}': "
                        f"'{meta[ch_key]}' != '{expected_val}'."
                    )

        # Ninguna tarea fuera de file_editor puede usar use_chain_orchestrator para alterar rutas.
        if bool(meta.get("use_chain_orchestrator")) and task.skill_name not in {None, "file_editor"}:
            raise GoalPolicyViolationError(
                f"La skill '{task.skill_name}' no admite delegación arbitraria use_chain_orchestrator."
            )

        computed_risk = self.classify_skill_risk(task.skill_name, validated_params)
        use_chain = resolved_channel == ExecutionChannel.GOVERNED_N5_CHAIN
        if use_chain or bool(meta.get("modifies_files")):
            computed_risk = TaskRiskCategory.SENSITIVE_OPERATION

        # Principio de menor privilegio: nunca degradar riesgo ni quitar exigencia de aprobación.
        risk_rank = {
            TaskRiskCategory.SAFE_PLANNING: 0,
            TaskRiskCategory.LOW_RISK_EXECUTION: 1,
            TaskRiskCategory.SENSITIVE_OPERATION: 2,
        }
        effective_risk = (
            computed_risk
            if risk_rank[computed_risk] >= risk_rank[task.risk_category]
            else task.risk_category
        )
        effective_approval = (
            task.requires_approval
            or effective_risk == TaskRiskCategory.SENSITIVE_OPERATION
            or (defn is not None and defn.requires_approval_by_default)
            or (constraints.require_explicit_approval_for_changes and use_chain)
        )

        task.skill_params = validated_params
        task.risk_category = effective_risk
        task.requires_approval = effective_approval

        return SkillSelectionResult(
            skill_name=task.skill_name,
            risk_category=effective_risk,
            requires_approval=effective_approval,
            requires_chain_orchestrator=use_chain,
            reason=f"Validada contra ToolRegistry ({task.skill_name or 'razonamiento interno'}).",
            validated_params=validated_params,
            execution_channel=resolved_channel,
            mutability=classification.mutability,
        )

    def select_skill_for_intent(
        self,
        capability_hint: str,
        *,
        constraints: Constraints,
        params: Optional[dict[str, Any]] = None,
    ) -> SkillSelectionResult:
        """Mapea una necesidad funcional abstracta a una skill declarada y verificada en `ToolRegistry`."""
        hint = (capability_hint or "").strip().lower()
        mapping: dict[str, str] = {
            "hardware_inspection": "system_info",
            "system_diagnostics": "system_info",
            "time": "system_time",
            "web_research": "web_search",
            "web_read": "web_extraction",
            "clipboard_read": "clipboard_manager",
            "clipboard_write": "clipboard_manager",
            "file_modification": "file_editor",
            "document_export": "document_export",
            "launch_app": "app_launcher",
            "protocol": "activate_protocol",
            "volume": "volume_control",
            "media": "media_control",
            "power": "system_power",
        }

        if hint in {"analysis", "synthesis", "planning", "internal_reasoning"}:
            return SkillSelectionResult(
                skill_name=None,
                risk_category=TaskRiskCategory.SAFE_PLANNING,
                requires_approval=False,
                requires_chain_orchestrator=False,
                reason="Tarea cognitiva interna sin efectos secundarios externos.",
                validated_params={},
                execution_channel=None,
                mutability=MutabilityScope.NONE,
            )

        selected_name = mapping.get(hint, hint)
        if not self.has_skill(selected_name):
            available = ", ".join(self.available_skill_names()) or "(ninguna)"
            raise GoalPlanningError(
                f"No existe ninguna skill registrada y verificada para la capacidad '{capability_hint}' "
                f"(resuelta a '{selected_name}'). Disponibles: {available}."
            )

        validated_params = self.validate_skill_parameters(selected_name, params)
        self.check_constraints_compliance(
            skill_name=selected_name,
            params=validated_params,
            constraints=constraints,
        )
        classification = self.classify_skill_call(selected_name, validated_params)
        risk = self.classify_skill_risk(selected_name, validated_params)
        resolved_channel = self.resolve_execution_channel(selected_name, validated_params)
        use_chain = resolved_channel == ExecutionChannel.GOVERNED_N5_CHAIN
        defn = self._get_registry().get(selected_name)

        return SkillSelectionResult(
            skill_name=selected_name,
            risk_category=risk,
            requires_approval=(
                risk == TaskRiskCategory.SENSITIVE_OPERATION
                or (defn is not None and defn.requires_approval_by_default)
            ),
            requires_chain_orchestrator=use_chain,
            reason=f"Capacidad '{capability_hint}' resuelta a skill verificada '{selected_name}'.",
            validated_params=validated_params,
            execution_channel=resolved_channel,
            mutability=classification.mutability,
        )
