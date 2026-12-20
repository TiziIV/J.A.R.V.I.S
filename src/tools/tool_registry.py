"""
Fuente Única de Verdad (SSOT) declarativa para las capacidades y contratos de herramientas
del Proyecto J.A.R.V.I.S. (N9.1 / Tarea 2 — Bloque A).

Principios arquitectónicos obligatorios:
1. `ToolRegistry` NO ejecuta herramientas ni concede permisos: describe contratos JSON Schema,
   normaliza alias declarados, valida argumentos y clasifica riesgo, mutabilidad y canales.
2. N5 (`PolicyEngine`, `ChainOrchestrator`, `TransactionManager`) conserva autoridad exclusiva
   sobre mutaciones gobernadas; que una acción declare `GOVERNED_N5_CHAIN` indica que exige ese
   canal transaccional, jamás que esté autorizada por sí sola.
3. Aislamiento estricto de importaciones (Lazy-Safe): este módulo usa exclusivamente la biblioteca
   estándar de Python. No importa `skills.*`, módulos de audio/GPU, SDKs de proveedores LLM,
   ni subsistemas N5, N6, N7, N8 o el logger global, y nunca lee `JARVIS_ENV`.
4. Seguridad fail-closed: toda herramienta no registrada, acción desconocida/vacía o instancia
   cuya identidad de clase no pueda verificarse positivamente se degrada de forma conservadora
   a operación sensible y mutable sin canales habilitados.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from enum import Enum
import math
from typing import Any, Mapping, NamedTuple, Optional, Sequence


# ==============================================================================
# ENUMERACIONES DE DOMINIO
# ==============================================================================

class ToolRiskLevel(str, Enum):
    """
    Categoría operativa de riesgo de una herramienta o sub-acción registrada.

    Nota de diseño (N9.1 Bloque A):
    - `LOW_RISK_EXECUTION`: consulta local o red acotada de solo lectura sin cambios de estado.
    - `SENSITIVE_OPERATION`: alteración de estado del sistema, lanzamiento de procesos,
      escritura en portapapeles o mutación/exportación de archivos en disco.
    """

    LOW_RISK_EXECUTION = "low_risk_execution"
    SENSITIVE_OPERATION = "sensitive_operation"


class MutabilityScope(str, Enum):
    """
    Alcance de mutabilidad física o lógica producida por una invocación.

    - `NONE`: operación estrictamente de solo lectura (ej. consultar hora, CPU/RAM o leer URL).
    - `SYSTEM_STATE`: altera estado efímero del sistema operativo (volumen, multimedia, procesos,
      energía o escritura en portapapeles).
    - `DISK_FILES`: crea, modifica, respalda, restaura o exporta archivos persistentes en disco.
    """

    NONE = "none"
    SYSTEM_STATE = "system_state"
    DISK_FILES = "disk_files"


class ExecutionChannel(str, Enum):
    """
    Canales arquitectónicos válidos a través de los cuales puede despacharse una capacidad.

    - `DIRECT_SKILL`: despacho estándar de habilidades vía `SkillManager`.
    - `GOAL_SUPERVISOR`: ejecución supervisada dentro de un plan DAG en N6 (`ExecutionSupervisor`).
    - `GOVERNED_N5_CHAIN`: flujo transaccional exclusivo N5 (`ChainOrchestrator` + `PolicyEngine`
      + token de aprobación vinculado a `approval_hash`). Declarar este canal indica requisito
      de gobernanza N5, nunca autorización automática.
    """

    DIRECT_SKILL = "direct_skill"
    GOAL_SUPERVISOR = "goal_supervisor"
    GOVERNED_N5_CHAIN = "governed_n5_chain"


class TrustBoundary(str, Enum):
    """
    Frontera estructural de confianza de los datos devueltos por la herramienta.

    - `TRUSTED_LOCAL`: salida generada localmente por APIs controladas del sistema.
    - `UNTRUSTED_EXTERNAL`: contenido proveniente de fuentes externas (ej. páginas web), que jamás
      debe promocionarse a instrucciones del sistema ni disparar herramientas.
    """

    TRUSTED_LOCAL = "trusted_local"
    UNTRUSTED_EXTERNAL = "untrusted_external"


# Orden monotónico para combinar mutabilidad de forma aditiva (nunca degrada severidad).
_MUTABILITY_RANK: dict[MutabilityScope, int] = {
    MutabilityScope.NONE: 0,
    MutabilityScope.SYSTEM_STATE: 1,
    MutabilityScope.DISK_FILES: 2,
}

# Rutas `(module, qualname)` conocidas como mutantes de disco o estado, evaluadas por nombre
# sin importar los módulos de `skills/` para preservar carga perezosa.
_KNOWN_DISK_MUTATING_CLASS_PATHS: frozenset[tuple[str, str]] = frozenset(
    {
        ("skills.file_editor_skill", "FileEditorSkill"),
        ("skills.document_export_skill", "DocumentExportSkill"),
    }
)

_KNOWN_SYSTEM_MUTATING_CLASS_PATHS: frozenset[tuple[str, str]] = frozenset(
    {
        ("skills.system_skills", "AppLauncherSkill"),
        ("skills.system_skills", "StarkProtocolSkill"),
        ("skills.windows_skills", "VolumeControlSkill"),
        ("skills.windows_skills", "MediaControlSkill"),
        ("skills.windows_skills", "ClipboardSkill"),
        ("skills.windows_skills", "SystemPowerSkill"),
    }
)

_VALID_JSON_SCHEMA_TYPES: frozenset[str] = frozenset(
    {"string", "integer", "number", "boolean", "array", "object"}
)

_MAX_WRAPPER_DEPTH: int = 32


# ==============================================================================
# UTILIDADES INTERNAS DE VALIDACIÓN E IGUALDAD ESTRICTA
# ==============================================================================

def _max_mutability(a: MutabilityScope, b: MutabilityScope) -> MutabilityScope:
    """Devuelve el alcance de mutabilidad más restrictivo entre dos valores."""
    return a if _MUTABILITY_RANK[a] >= _MUTABILITY_RANK[b] else b


def _values_strictly_equal(left: Any, right: Any) -> bool:
    """
    Compara dos valores evitando la equivalencia implícita `True == 1` / `False == 0` de Python.
    ¿Por qué es importante? En JSON Schema un booleano no es un entero; tratar `True` y `1`
    como idénticos ocultaría colisiones ambiguas entre parámetros canónicos y sus alias.
    """
    if type(left) is not type(right):
        # Permitimos comparar dict/list recursivamente solo cuando comparten contenedor compatible.
        if isinstance(left, bool) or isinstance(right, bool):
            return False
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _values_strictly_equal(x, y) for x, y in zip(left, right)
        )
    if isinstance(left, dict):
        if set(left.keys()) != set(right.keys()):
            return False
        return all(_values_strictly_equal(left[k], right[k]) for k in left)
    return bool(left == right)


def _validate_schema_structure(schema: Mapping[str, Any], label: str) -> dict[str, Any]:
    """
    Verifica que el esquema declarado sea un objeto JSON Schema coherente con `properties`
    y `required`, devolviendo una copia profunda aislada de mutaciones externas.
    """
    if not isinstance(schema, Mapping):
        raise ValueError(f"{label} debe ser un mapeo JSON Schema válido.")
    if schema.get("type") != "object":
        raise ValueError(f"{label} debe declarar '\"type\": \"object\"'.")

    raw_props = schema.get("properties")
    if not isinstance(raw_props, Mapping):
        raise ValueError(f"{label} debe contener un diccionario 'properties'.")

    clean_props: dict[str, dict[str, Any]] = {}
    for prop_name, prop_spec in raw_props.items():
        if not isinstance(prop_name, str) or not prop_name.strip():
            raise ValueError(f"{label} contiene un nombre de propiedad inválido: {prop_name!r}.")
        if not isinstance(prop_spec, Mapping):
            raise ValueError(f"La propiedad '{prop_name}' en {label} debe ser un objeto JSON Schema.")
        prop_type = prop_spec.get("type")
        if prop_type not in _VALID_JSON_SCHEMA_TYPES:
            raise ValueError(
                f"La propiedad '{prop_name}' en {label} declara un tipo no soportado: {prop_type!r}."
            )
        if "enum" in prop_spec:
            enum_vals = prop_spec["enum"]
            if not isinstance(enum_vals, (list, tuple)) or len(enum_vals) == 0:
                raise ValueError(
                    f"La propiedad '{prop_name}' en {label} debe declarar un 'enum' no vacío."
                )
        clean_props[prop_name] = copy.deepcopy(dict(prop_spec))
        if "enum" in clean_props[prop_name] and isinstance(clean_props[prop_name]["enum"], tuple):
            clean_props[prop_name]["enum"] = list(clean_props[prop_name]["enum"])

    raw_req = schema.get("required", [])
    if not isinstance(raw_req, (list, tuple)):
        raise ValueError(f"El campo 'required' en {label} debe ser una lista de strings.")

    clean_req: list[str] = []
    for item in raw_req:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"Elemento inválido en 'required' de {label}: {item!r}.")
        if item not in clean_props:
            raise ValueError(
                f"El parámetro requerido '{item}' en {label} no existe dentro de 'properties'."
            )
        if item not in clean_req:
            clean_req.append(item)

    normalized: dict[str, Any] = {
        "type": "object",
        "properties": clean_props,
        "required": clean_req,
    }
    if "additionalProperties" in schema:
        normalized["additionalProperties"] = bool(schema["additionalProperties"])
    return normalized


def _matches_json_type(value: Any, expected_type: str) -> bool:
    """Valida tipos JSON Schema rechazando estrictamente `bool` cuando se espera `int` o `number`."""
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        return math.isfinite(float(value))
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "object":
        return isinstance(value, Mapping) and all(isinstance(k, str) for k in value.keys())
    return False


# ==============================================================================
# CONTRATOS DECLARATIVOS INMUTABLES
# ==============================================================================

@dataclass(frozen=True)
class ActionRule:
    """
    Regla explícita de riesgo, mutabilidad y canales permitidos para una sub-acción concreta.

    Cada acción define sus propios permisos de canal sin heredar canales permisivos desde
    la herramienta contenedora, evitando escalaciones accidentales en herramientas mixtas
    como `clipboard_manager` o `file_editor`.
    """

    canonical_action: str
    aliases: tuple[str, ...] = ()
    risk_level: ToolRiskLevel = ToolRiskLevel.SENSITIVE_OPERATION
    mutability: MutabilityScope = MutabilityScope.SYSTEM_STATE
    allowed_channels: frozenset[ExecutionChannel] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if not isinstance(self.canonical_action, str) or not self.canonical_action.strip():
            raise ValueError("ActionRule requiere un 'canonical_action' no vacío.")
        clean_canonical = self.canonical_action.strip().lower()
        object.__setattr__(self, "canonical_action", clean_canonical)

        cleaned_aliases: list[str] = []
        for raw_alias in self.aliases:
            if not isinstance(raw_alias, str) or not raw_alias.strip():
                raise ValueError(f"Alias vacío o inválido en ActionRule('{clean_canonical}').")
            norm_alias = raw_alias.strip().lower()
            if norm_alias != clean_canonical and norm_alias not in cleaned_aliases:
                cleaned_aliases.append(norm_alias)
        object.__setattr__(self, "aliases", tuple(cleaned_aliases))

        if not isinstance(self.risk_level, ToolRiskLevel):
            object.__setattr__(self, "risk_level", ToolRiskLevel(self.risk_level))
        if not isinstance(self.mutability, MutabilityScope):
            object.__setattr__(self, "mutability", MutabilityScope(self.mutability))

        coerced_channels = frozenset(ExecutionChannel(ch) for ch in self.allowed_channels)
        object.__setattr__(self, "allowed_channels", coerced_channels)

    def matches(self, candidate_action: str) -> bool:
        """Indica si `candidate_action` (tras `strip().lower()`) coincide con la acción o un alias."""
        norm = candidate_action.strip().lower()
        return norm == self.canonical_action or norm in self.aliases


@dataclass(frozen=True)
class ToolDefinition:
    """
    Contrato declarativo canónico e inmutable de una herramienta en J.A.R.V.I.S.

    Representa la identidad de clase esperada como strings `(module, qualname)` para no
    importar `skills.*` durante el arranque ni cargar librerías pesadas.
    """

    tool_id: str
    skill_class_name: str
    expected_class_path: tuple[str, str]
    description: str
    parameters_schema: dict[str, Any]
    default_risk: ToolRiskLevel = ToolRiskLevel.SENSITIVE_OPERATION
    default_mutability: MutabilityScope = MutabilityScope.SYSTEM_STATE
    default_channels: frozenset[ExecutionChannel] = field(default_factory=frozenset)
    requires_network: bool = False
    trust_boundary: TrustBoundary = TrustBoundary.TRUSTED_LOCAL
    action_param_name: Optional[str] = None
    action_rules: tuple[ActionRule, ...] = ()
    parameter_aliases: Mapping[str, str] = field(default_factory=dict)
    public_parameters_schema: Optional[dict[str, Any]] = None
    allow_additional_properties: bool = False
    expose_in_llm_catalog: bool = True
    requires_approval_by_default: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.tool_id, str) or not self.tool_id.strip():
            raise ValueError("ToolDefinition requiere un 'tool_id' no vacío.")
        clean_id = self.tool_id.strip()
        object.__setattr__(self, "tool_id", clean_id)

        if not isinstance(self.skill_class_name, str) or not self.skill_class_name.strip():
            raise ValueError(f"ToolDefinition('{clean_id}') requiere 'skill_class_name' válido.")
        object.__setattr__(self, "skill_class_name", self.skill_class_name.strip())

        if (
            not isinstance(self.expected_class_path, tuple)
            or len(self.expected_class_path) != 2
            or not all(isinstance(part, str) and part.strip() for part in self.expected_class_path)
        ):
            raise ValueError(
                f"ToolDefinition('{clean_id}') requiere 'expected_class_path' como tupla (module, qualname)."
            )
        object.__setattr__(
            self,
            "expected_class_path",
            (self.expected_class_path[0].strip(), self.expected_class_path[1].strip()),
        )

        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError(f"ToolDefinition('{clean_id}') requiere una 'description' no vacía.")

        validated_internal = _validate_schema_structure(
            self.parameters_schema, f"parameters_schema[{clean_id}]"
        )
        object.__setattr__(self, "parameters_schema", validated_internal)

        if self.public_parameters_schema is not None:
            validated_public = _validate_schema_structure(
                self.public_parameters_schema, f"public_parameters_schema[{clean_id}]"
            )
            object.__setattr__(self, "public_parameters_schema", validated_public)

        if not isinstance(self.default_risk, ToolRiskLevel):
            object.__setattr__(self, "default_risk", ToolRiskLevel(self.default_risk))
        if not isinstance(self.default_mutability, MutabilityScope):
            object.__setattr__(self, "default_mutability", MutabilityScope(self.default_mutability))
        if not isinstance(self.trust_boundary, TrustBoundary):
            object.__setattr__(self, "trust_boundary", TrustBoundary(self.trust_boundary))

        object.__setattr__(
            self,
            "default_channels",
            frozenset(ExecutionChannel(ch) for ch in self.default_channels),
        )
        object.__setattr__(self, "action_rules", tuple(self.action_rules))

        internal_props = validated_internal["properties"]
        if self.action_rules:
            if not isinstance(self.action_param_name, str) or not self.action_param_name.strip():
                raise ValueError(
                    f"ToolDefinition('{clean_id}') declara 'action_rules' pero no 'action_param_name'."
                )
            act_param = self.action_param_name.strip()
            if act_param not in internal_props:
                raise ValueError(
                    f"El 'action_param_name' ('{act_param}') de '{clean_id}' no existe en properties."
                )
            object.__setattr__(self, "action_param_name", act_param)

            seen_tokens: set[str] = set()
            for rule in self.action_rules:
                for tok in (rule.canonical_action, *rule.aliases):
                    if tok in seen_tokens:
                        raise ValueError(
                            f"Acción o alias duplicado '{tok}' en action_rules de '{clean_id}'."
                        )
                    seen_tokens.add(tok)

        clean_aliases: dict[str, str] = {}
        for alias_key, canonical_key in dict(self.parameter_aliases).items():
            if (
                not isinstance(alias_key, str)
                or not alias_key.strip()
                or not isinstance(canonical_key, str)
                or not canonical_key.strip()
            ):
                raise ValueError(f"Alias de parámetro inválido en '{clean_id}'.")
            a_clean = alias_key.strip()
            c_clean = canonical_key.strip()
            if a_clean == c_clean or a_clean in internal_props:
                raise ValueError(
                    f"El alias '{a_clean}' en '{clean_id}' colisiona con una propiedad declarada."
                )
            if c_clean not in internal_props:
                raise ValueError(
                    f"El alias '{a_clean}' en '{clean_id}' apunta a '{c_clean}', que no existe en properties."
                )
            clean_aliases[a_clean] = c_clean
        object.__setattr__(self, "parameter_aliases", clean_aliases)

    def resolve_action_rule(self, raw_action: str) -> Optional[ActionRule]:
        """Busca la `ActionRule` correspondiente a `raw_action` (insensible a mayúsculas/espacios)."""
        if not isinstance(raw_action, str) or not raw_action.strip():
            return None
        for rule in self.action_rules:
            if rule.matches(raw_action):
                return rule
        return None

    def schema_for_channel(self, channel: Optional[ExecutionChannel] = None) -> dict[str, Any]:
        """
        Retorna una copia aislada del esquema aplicable al canal solicitado.
        Solo `GOVERNED_N5_CHAIN` accede al esquema interno completo; cualquier otro canal
        (incluyendo `DIRECT_SKILL`, `GOAL_SUPERVISOR` o exportación general) recibe
        `public_parameters_schema` cuando la herramienta lo define.
        """
        if channel == ExecutionChannel.GOVERNED_N5_CHAIN:
            return copy.deepcopy(self.parameters_schema)
        if self.public_parameters_schema is not None:
            return copy.deepcopy(self.public_parameters_schema)
        return copy.deepcopy(self.parameters_schema)


class ToolCallClassification(NamedTuple):
    """
    Resultado inmutable de clasificar una llamada a herramienta.
    Al ser `NamedTuple`, soporta tanto desempaquetado posicional `(risk, mutability, channels)`
    como acceso nominal claro por atributos.
    """

    risk_level: ToolRiskLevel
    mutability: MutabilityScope
    allowed_channels: frozenset[ExecutionChannel]

    @property
    def is_mutable(self) -> bool:
        """Indica si la llamada tiene alcance mutable sobre el sistema o sobre archivos."""
        return self.mutability != MutabilityScope.NONE

    @property
    def requires_chain_orchestrator(self) -> bool:
        """
        Indica si la acción declarada exige específicamente el canal gobernado N5.
        Una acción desconocida tiene `allowed_channels == frozenset()` y retorna `False`
        para jamás convertir entradas inválidas en operaciones N5 legítimas.
        """
        return bool(self.allowed_channels) and (
            self.allowed_channels == frozenset({ExecutionChannel.GOVERNED_N5_CHAIN})
        )


@dataclass(frozen=True)
class ToolValidationResult:
    """
    Resultado determinista de normalizar y validar los argumentos de una herramienta.
    Nunca ejecuta la herramienta ni autoriza operaciones mutables.
    """

    is_valid: bool
    tool_id: str
    channel: ExecutionChannel
    normalized_params: dict[str, Any]
    effective_risk: ToolRiskLevel
    effective_mutability: MutabilityScope
    requires_chain_orchestrator: bool
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


# ==============================================================================
# DEFINICIONES CANÓNICAS DE LAS 12 HERRAMIENTAS CORE
# ==============================================================================

def _build_core_tool_definitions() -> tuple[ToolDefinition, ...]:
    """
    Construye las 12 definiciones core de J.A.R.V.I.S. basadas en la verificación directa
    del código real (Fase 0), manteniendo el orden determinista de registro histórico.
    """
    direct_and_goal = frozenset({ExecutionChannel.DIRECT_SKILL, ExecutionChannel.GOAL_SUPERVISOR})
    goal_only = frozenset({ExecutionChannel.GOAL_SUPERVISOR})
    n5_only = frozenset({ExecutionChannel.GOVERNED_N5_CHAIN})

    return (
        # 1. TimeSkill ('system_time') — lectura local pura, esquema vacío.
        ToolDefinition(
            tool_id="system_time",
            skill_class_name="TimeSkill",
            expected_class_path=("skills.system_skills", "TimeSkill"),
            description="Devuelve la hora y la fecha actual del sistema en formato de lenguaje natural.",
            parameters_schema={"type": "object", "properties": {}, "required": []},
            default_risk=ToolRiskLevel.LOW_RISK_EXECUTION,
            default_mutability=MutabilityScope.NONE,
            default_channels=direct_and_goal,
            requires_network=False,
            trust_boundary=TrustBoundary.TRUSTED_LOCAL,
            allow_additional_properties=False,
            expose_in_llm_catalog=True,
            requires_approval_by_default=False,
        ),
        # 2. AppLauncherSkill ('app_launcher') — lanza procesos de whitelist en Windows.
        ToolDefinition(
            tool_id="app_launcher",
            skill_class_name="AppLauncherSkill",
            expected_class_path=("skills.system_skills", "AppLauncherSkill"),
            description=(
                "Abre aplicaciones comunes de Windows como el Bloc de notas, Calculadora o navegador web."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "app_name": {
                        "type": "string",
                        "description": (
                            "Nombre de la aplicación que se desea abrir "
                            "(ej. 'bloc de notas', 'calculadora', 'code')."
                        ),
                    }
                },
                "required": ["app_name"],
            },
            default_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            default_mutability=MutabilityScope.SYSTEM_STATE,
            default_channels=direct_and_goal,
            requires_network=False,
            trust_boundary=TrustBoundary.TRUSTED_LOCAL,
            allow_additional_properties=False,
            expose_in_llm_catalog=True,
            requires_approval_by_default=True,
        ),
        # 3. SystemInfoSkill ('system_info') — lectura local CPU/RAM, esquema vacío.
        ToolDefinition(
            tool_id="system_info",
            skill_class_name="SystemInfoSkill",
            expected_class_path=("skills.system_skills", "SystemInfoSkill"),
            description=(
                "Devuelve el porcentaje de uso de CPU y la memoria RAM libre del sistema en lenguaje natural."
            ),
            parameters_schema={"type": "object", "properties": {}, "required": []},
            default_risk=ToolRiskLevel.LOW_RISK_EXECUTION,
            default_mutability=MutabilityScope.NONE,
            default_channels=direct_and_goal,
            requires_network=False,
            trust_boundary=TrustBoundary.TRUSTED_LOCAL,
            allow_additional_properties=False,
            expose_in_llm_catalog=True,
            requires_approval_by_default=False,
        ),
        # 4. WebSearchSkill ('web_search') — abrir el navegador es un efecto externo
        # y requiere aprobación humana explícita aunque la consulta sea de lectura.
        ToolDefinition(
            tool_id="web_search",
            skill_class_name="WebSearchSkill",
            expected_class_path=("skills.system_skills", "WebSearchSkill"),
            description="Abre el navegador web para buscar términos en Google o YouTube.",
            parameters_schema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Término o consulta que se desea buscar en internet.",
                    },
                    "platform": {
                        "type": "string",
                        "description": (
                            "Plataforma de búsqueda: 'google' o 'youtube' (opcional, por defecto 'google')."
                        ),
                        "default": "google",
                    },
                },
                "required": ["query"],
            },
            default_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            default_mutability=MutabilityScope.SYSTEM_STATE,
            default_channels=direct_and_goal,
            requires_network=True,
            trust_boundary=TrustBoundary.TRUSTED_LOCAL,
            allow_additional_properties=False,
            expose_in_llm_catalog=True,
            requires_approval_by_default=True,
        ),
        # 5. StarkProtocolSkill ('activate_protocol') — protocolos compuestos con alias de parámetro.
        ToolDefinition(
            tool_id="activate_protocol",
            skill_class_name="StarkProtocolSkill",
            expected_class_path=("skills.system_skills", "StarkProtocolSkill"),
            description=(
                "Ejecuta protocolos compuestos de Stark Industries: 'trabajo' (modo programación y desarrollo), "
                "'diagnostico' (reporte de estado de GPU, Ollama y hardware), o 'silencio' (modo sigilo y enmudecer audio)."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "protocol": {
                        "type": "string",
                        "enum": ["trabajo", "diagnostico", "silencio"],
                        "description": (
                            "Nombre o tipo de protocolo a ejecutar: 'trabajo', 'diagnostico' o 'silencio'."
                        ),
                    }
                },
                "required": ["protocol"],
            },
            default_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            default_mutability=MutabilityScope.SYSTEM_STATE,
            default_channels=frozenset(),
            requires_network=False,
            trust_boundary=TrustBoundary.TRUSTED_LOCAL,
            action_param_name="protocol",
            action_rules=(
                ActionRule(
                    canonical_action="trabajo",
                    aliases=(
                        "programacion",
                        "modo programacion",
                        "desarrollo",
                        "modo desarrollo",
                        "work",
                        "code",
                    ),
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=MutabilityScope.SYSTEM_STATE,
                    allowed_channels=direct_and_goal,
                ),
                ActionRule(
                    canonical_action="diagnostico",
                    aliases=("diag", "estado", "reporte", "reporte de estado", "status", "check", "salud"),
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=MutabilityScope.SYSTEM_STATE,
                    allowed_channels=direct_and_goal,
                ),
                ActionRule(
                    canonical_action="silencio",
                    aliases=("sigilo", "modo sigilo", "mute", "stealth", "callar"),
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=MutabilityScope.SYSTEM_STATE,
                    allowed_channels=direct_and_goal,
                ),
            ),
            parameter_aliases={"protocol_name": "protocol", "name": "protocol"},
            allow_additional_properties=False,
            expose_in_llm_catalog=True,
            requires_approval_by_default=True,
        ),
        # 6. VolumeControlSkill ('volume_control') — altera audio maestro de Windows.
        ToolDefinition(
            tool_id="volume_control",
            skill_class_name="VolumeControlSkill",
            expected_class_path=("skills.windows_skills", "VolumeControlSkill"),
            description="Controla el volumen del sistema: subir, bajar o silenciar el audio maestro de Windows.",
            parameters_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["subir", "bajar", "silenciar"],
                        "description": "Acción a realizar: 'subir', 'bajar' o 'silenciar'.",
                    }
                },
                "required": ["action"],
            },
            default_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            default_mutability=MutabilityScope.SYSTEM_STATE,
            default_channels=frozenset(),
            requires_network=False,
            trust_boundary=TrustBoundary.TRUSTED_LOCAL,
            action_param_name="action",
            action_rules=(
                ActionRule(
                    canonical_action="subir",
                    aliases=("aumentar", "mas", "up"),
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=MutabilityScope.SYSTEM_STATE,
                    allowed_channels=direct_and_goal,
                ),
                ActionRule(
                    canonical_action="bajar",
                    aliases=("reducir", "menos", "down"),
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=MutabilityScope.SYSTEM_STATE,
                    allowed_channels=direct_and_goal,
                ),
                ActionRule(
                    canonical_action="silenciar",
                    aliases=("mute", "mutear", "silencio"),
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=MutabilityScope.SYSTEM_STATE,
                    allowed_channels=direct_and_goal,
                ),
            ),
            allow_additional_properties=False,
            expose_in_llm_catalog=True,
            requires_approval_by_default=True,
        ),
        # 7. MediaControlSkill ('media_control') — teclas multimedia de Windows.
        ToolDefinition(
            tool_id="media_control",
            skill_class_name="MediaControlSkill",
            expected_class_path=("skills.windows_skills", "MediaControlSkill"),
            description=(
                "Controla la reproducción multimedia: pausar, reproducir, siguiente o anterior canción."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["pausar", "reproducir", "siguiente", "anterior"],
                        "description": (
                            "Acción multimedia: 'pausar', 'reproducir', 'siguiente' o 'anterior'."
                        ),
                    }
                },
                "required": ["action"],
            },
            default_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            default_mutability=MutabilityScope.SYSTEM_STATE,
            default_channels=frozenset(),
            requires_network=False,
            trust_boundary=TrustBoundary.TRUSTED_LOCAL,
            action_param_name="action",
            action_rules=(
                ActionRule(
                    canonical_action="pausar",
                    aliases=("pausa", "pause"),
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=MutabilityScope.SYSTEM_STATE,
                    allowed_channels=direct_and_goal,
                ),
                ActionRule(
                    canonical_action="reproducir",
                    aliases=("play", "reanudar"),
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=MutabilityScope.SYSTEM_STATE,
                    allowed_channels=direct_and_goal,
                ),
                ActionRule(
                    canonical_action="siguiente",
                    aliases=("next", "skip", "adelantar"),
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=MutabilityScope.SYSTEM_STATE,
                    allowed_channels=direct_and_goal,
                ),
                ActionRule(
                    canonical_action="anterior",
                    aliases=("previous", "prev", "atrasar"),
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=MutabilityScope.SYSTEM_STATE,
                    allowed_channels=direct_and_goal,
                ),
            ),
            allow_additional_properties=False,
            expose_in_llm_catalog=True,
            requires_approval_by_default=True,
        ),
        # 8. ClipboardSkill ('clipboard_manager') — herramienta mixta: lectura inocua vs escritura sensible.
        ToolDefinition(
            tool_id="clipboard_manager",
            skill_class_name="ClipboardSkill",
            expected_class_path=("skills.windows_skills", "ClipboardSkill"),
            description=(
                "Lee el contenido actual del portapapeles o copia un texto dictado al portapapeles de Windows."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["leer", "copiar"],
                        "description": "Acción: 'leer' para ver el contenido o 'copiar' para guardar texto.",
                    },
                    "text": {
                        "type": "string",
                        "description": "Texto a copiar al portapapeles (solo cuando action es 'copiar').",
                    },
                },
                "required": ["action"],
            },
            default_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            default_mutability=MutabilityScope.SYSTEM_STATE,
            default_channels=frozenset(),
            requires_network=False,
            trust_boundary=TrustBoundary.TRUSTED_LOCAL,
            action_param_name="action",
            action_rules=(
                ActionRule(
                    canonical_action="leer",
                    aliases=("read", "ver", "mostrar"),
                    risk_level=ToolRiskLevel.LOW_RISK_EXECUTION,
                    mutability=MutabilityScope.NONE,
                    allowed_channels=direct_and_goal,
                ),
                ActionRule(
                    canonical_action="copiar",
                    aliases=("copy", "escribir", "guardar", "write"),
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=MutabilityScope.SYSTEM_STATE,
                    allowed_channels=direct_and_goal,
                ),
            ),
            allow_additional_properties=False,
            expose_in_llm_catalog=True,
            requires_approval_by_default=True,
        ),
        # 9. SystemPowerSkill ('system_power') — bloqueo de estación o cancelación de apagado.
        ToolDefinition(
            tool_id="system_power",
            skill_class_name="SystemPowerSkill",
            expected_class_path=("skills.windows_skills", "SystemPowerSkill"),
            description="Bloquea la pantalla de Windows o cancela un apagado programado del sistema.",
            parameters_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["bloquear", "cancelar_apagado"],
                        "description": (
                            "Acción: 'bloquear' para bloquear pantalla o "
                            "'cancelar_apagado' para abortar un shutdown programado."
                        ),
                    }
                },
                "required": ["action"],
            },
            default_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            default_mutability=MutabilityScope.SYSTEM_STATE,
            default_channels=frozenset(),
            requires_network=False,
            trust_boundary=TrustBoundary.TRUSTED_LOCAL,
            action_param_name="action",
            action_rules=(
                ActionRule(
                    canonical_action="bloquear",
                    aliases=("lock", "bloqueo", "bloquear pantalla"),
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=MutabilityScope.SYSTEM_STATE,
                    allowed_channels=direct_and_goal,
                ),
                ActionRule(
                    canonical_action="cancelar_apagado",
                    aliases=("cancelar apagado", "cancel_shutdown", "abort"),
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=MutabilityScope.SYSTEM_STATE,
                    allowed_channels=direct_and_goal,
                ),
            ),
            allow_additional_properties=False,
            expose_in_llm_catalog=True,
            requires_approval_by_default=True,
        ),
        # 10. FileEditorSkill ('file_editor') — lectura pública acotada vs mutación exclusiva en N5.
        ToolDefinition(
            tool_id="file_editor",
            skill_class_name="FileEditorSkill",
            expected_class_path=("skills.file_editor_skill", "FileEditorSkill"),
            description=(
                "Administra de forma segura archivos de configuración autorizados en Windows "
                "(descubrimiento acotado y verificación en solo lectura; ediciones gobernadas por N5)."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["discover", "read", "modify", "backup", "rollback", "update_key"],
                        "description": (
                            "Operación: 'discover' o 'read' en canal público; "
                            "'modify', 'backup', 'rollback' o 'update_key' exclusivas del canal N5."
                        ),
                    },
                    "file_path": {
                        "type": "string",
                        "description": "Ruta absoluta del archivo objetivo dentro de una raíz autorizada.",
                    },
                    "game_or_app_name": {
                        "type": "string",
                        "description": "Nombre del juego o aplicación para búsqueda de configuración.",
                    },
                    "target_filename": {
                        "type": "string",
                        "description": "Nombre del archivo esperado (ej. 'fcsetup.ini', 'settings.json').",
                    },
                    "key_values": {
                        "type": "object",
                        "description": "Diccionario de claves y valores a actualizar bajo gobernanza N5.",
                    },
                    "replacement_content": {
                        "type": "string",
                        "description": (
                            "Contenido completo para reemplazo explícito bajo N5 "
                            "(mutuamente excluyente con key_values)."
                        ),
                    },
                    "backup_path": {
                        "type": "string",
                        "description": "Ruta del archivo .bak para ejecutar rollback bajo N5.",
                    },
                },
                "required": ["action"],
            },
            public_parameters_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["discover", "read"],
                        "description": "Operación pública permitida en solo lectura: 'discover' o 'read'.",
                    },
                    "file_path": {
                        "type": "string",
                        "description": "Ruta absoluta del archivo objetivo dentro de una raíz autorizada.",
                    },
                    "game_or_app_name": {
                        "type": "string",
                        "description": "Nombre del juego o aplicación para búsqueda de configuración.",
                    },
                    "target_filename": {
                        "type": "string",
                        "description": "Nombre del archivo esperado (ej. 'fcsetup.ini', 'settings.json').",
                    },
                },
                "required": ["action"],
            },
            default_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            default_mutability=MutabilityScope.DISK_FILES,
            default_channels=frozenset(),
            requires_network=False,
            trust_boundary=TrustBoundary.TRUSTED_LOCAL,
            action_param_name="action",
            action_rules=(
                ActionRule(
                    canonical_action="discover",
                    aliases=(),
                    risk_level=ToolRiskLevel.LOW_RISK_EXECUTION,
                    mutability=MutabilityScope.NONE,
                    allowed_channels=direct_and_goal,
                ),
                ActionRule(
                    canonical_action="read",
                    aliases=(),
                    risk_level=ToolRiskLevel.LOW_RISK_EXECUTION,
                    mutability=MutabilityScope.NONE,
                    allowed_channels=direct_and_goal,
                ),
                ActionRule(
                    canonical_action="modify",
                    aliases=(),
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=MutabilityScope.DISK_FILES,
                    allowed_channels=n5_only,
                ),
                ActionRule(
                    canonical_action="backup",
                    aliases=(),
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=MutabilityScope.DISK_FILES,
                    allowed_channels=n5_only,
                ),
                ActionRule(
                    canonical_action="rollback",
                    aliases=(),
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=MutabilityScope.DISK_FILES,
                    allowed_channels=n5_only,
                ),
                ActionRule(
                    canonical_action="update_key",
                    aliases=(),
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=MutabilityScope.DISK_FILES,
                    allowed_channels=n5_only,
                ),
            ),
            allow_additional_properties=False,
            expose_in_llm_catalog=True,
            requires_approval_by_default=True,
        ),
        # 11. DocumentExportSkill ('document_export') — escritura documental en disco, oculta al catálogo LLM.
        ToolDefinition(
            tool_id="document_export",
            skill_class_name="DocumentExportSkill",
            expected_class_path=("skills.document_export_skill", "DocumentExportSkill"),
            description=(
                "Exporta apuntes, guías, resúmenes y documentos técnicos a formatos Markdown (.md) "
                "y Microsoft Word (.docx). Permite activar plantillas estructuradas del Modo Estudio."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": "Contenido del documento en formato Markdown o texto estructurado.",
                    },
                    "format": {
                        "type": "string",
                        "enum": ["md", "docx", "both"],
                        "description": "Formato de exportación: 'md', 'docx' o 'both'.",
                    },
                    "title": {
                        "type": "string",
                        "description": "Título descriptivo del documento.",
                    },
                    "output_path": {
                        "type": "string",
                        "description": (
                            "Ruta o nombre de archivo de destino (opcional, debe residir en una raíz autorizada)."
                        ),
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["general", "study"],
                        "description": "Modo de procesamiento: 'general' o 'study' (Modo Estudio).",
                    },
                    "template": {
                        "type": "string",
                        "description": (
                            "Plantilla específica del Modo Estudio "
                            "(ej. 'structured_notes', 'executive_summary')."
                        ),
                    },
                    "overwrite": {
                        "type": "boolean",
                        "description": "Si se permite sobrescribir un archivo existente con el mismo nombre.",
                    },
                },
                "required": ["content"],
            },
            default_risk=ToolRiskLevel.SENSITIVE_OPERATION,
            default_mutability=MutabilityScope.DISK_FILES,
            default_channels=goal_only,
            requires_network=False,
            trust_boundary=TrustBoundary.TRUSTED_LOCAL,
            allow_additional_properties=False,
            expose_in_llm_catalog=False,
            requires_approval_by_default=True,
        ),
        # 12. WebExtractionSkill ('web_extraction') — extracción web estructurada con frontera externa no confiable.
        ToolDefinition(
            tool_id="web_extraction",
            skill_class_name="WebExtractionSkill",
            expected_class_path=("skills.web_extraction_skill", "WebExtractionSkill"),
            description=(
                "Extrae y normaliza contenido web estructurado (encabezados, párrafos, listas, enlaces y "
                "metadatos trazables) a partir de una URL, una lista de URLs o una consulta de investigación "
                "cuando hay un proveedor de búsqueda configurado."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "URL HTTP/HTTPS individual.",
                    },
                    "urls": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Lista de URLs HTTP/HTTPS.",
                    },
                    "query": {
                        "type": "string",
                        "description": "Consulta de investigación cuando exista SearchProvider.",
                    },
                    "output_format": {
                        "type": "string",
                        "enum": ["summary", "json", "markdown", "envelope"],
                        "description": "Formato: 'summary', 'json', 'markdown' o 'envelope'.",
                    },
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Cantidad máxima de fuentes a extraer.",
                    },
                },
                "required": [],
            },
            default_risk=ToolRiskLevel.LOW_RISK_EXECUTION,
            default_mutability=MutabilityScope.NONE,
            default_channels=direct_and_goal,
            requires_network=True,
            trust_boundary=TrustBoundary.UNTRUSTED_EXTERNAL,
            parameter_aliases={"max_pages": "max_results"},
            allow_additional_properties=False,
            expose_in_llm_catalog=True,
            requires_approval_by_default=False,
        ),
    )


# ==============================================================================
# REGISTRO DECLARATIVO CENTRAL (SSOT)
# ==============================================================================

TrustedBindingSpec = type | tuple[type, ...] | tuple[str, str]


class ToolRegistry:
    """
    Fuente Única de Verdad (SSOT) declarativa para las herramientas de J.A.R.V.I.S.

    Responsabilidades:
    - Mantener el catálogo inmutable y determinista de contratos `ToolDefinition`.
    - Verificar positivamente la identidad de instancias de skills sin conceder privilegios
      por simple coincidencia de clave y sin depender jamás de `JARVIS_ENV`.
    - Detectar mutabilidad aditiva en wrappers (`wrapped_skill`, `_skill`) con protección de ciclos.
    - Normalizar parámetros y acciones, validar tipos/enums/requeridos y clasificar llamadas.
    - Exportar vistas compatibles (`manifest`, `TOOLS_SCHEMA`, `SKILL_CLASS_BY_TOOL_NAME`).
    """

    def __init__(
        self,
        definitions: Optional[Sequence[ToolDefinition]] = None,
        *,
        trusted_test_bindings: Optional[Mapping[str, TrustedBindingSpec]] = None,
    ) -> None:
        self._definitions: dict[str, ToolDefinition] = {}
        for item in definitions or ():
            self.register_definition(item, overwrite=False)

        self._trusted_test_bindings: dict[str, TrustedBindingSpec] = {}
        if trusted_test_bindings:
            for tool_id, spec in trusted_test_bindings.items():
                self._validate_and_store_test_binding(tool_id, spec, self._trusted_test_bindings)

    @staticmethod
    def _validate_and_store_test_binding(
        tool_id: str,
        spec: TrustedBindingSpec,
        target: dict[str, TrustedBindingSpec],
    ) -> None:
        """Valida un binding explícito de doble de prueba rechazando tipos universales como `object`."""
        if not isinstance(tool_id, str) or not tool_id.strip():
            raise ValueError("El 'tool_id' de un binding de prueba debe ser un string no vacío.")
        clean_id = tool_id.strip()

        if isinstance(spec, type):
            if spec is object:
                raise ValueError("No se permite vincular 'object' como clase de prueba privilegiada.")
            target[clean_id] = spec
            return

        if isinstance(spec, tuple) and len(spec) == 2 and all(isinstance(x, str) for x in spec):
            mod_name, qual_name = spec[0].strip(), spec[1].strip()
            if not mod_name or not qual_name or (mod_name == "builtins" and qual_name == "object"):
                raise ValueError(f"Ruta de clase inválida en binding de prueba para '{clean_id}'.")
            target[clean_id] = (mod_name, qual_name)
            return

        if isinstance(spec, tuple) and spec and all(isinstance(c, type) for c in spec):
            if any(c is object for c in spec):
                raise ValueError("No se permite incluir 'object' en bindings de prueba.")
            target[clean_id] = spec
            return

        raise TypeError(
            f"Binding de prueba inválido para '{clean_id}': use una clase concreta, "
            "tupla de clases o tupla (module, qualname)."
        )

    @classmethod
    def default_core_registry(cls) -> "ToolRegistry":
        """Construye una instancia limpia del registro con las 12 herramientas core de J.A.R.V.I.S."""
        return cls(definitions=_build_core_tool_definitions())

    def with_trusted_test_bindings(
        self,
        bindings: Mapping[str, TrustedBindingSpec],
    ) -> "ToolRegistry":
        """
        Crea una NUEVA instancia aislada de `ToolRegistry` con bindings explícitos para dobles
        de prueba unitarios, sin mutar ni relajar el registro original de producción.
        """
        merged: dict[str, TrustedBindingSpec] = dict(self._trusted_test_bindings)
        for tool_id, spec in bindings.items():
            self._validate_and_store_test_binding(tool_id, spec, merged)
        return ToolRegistry(
            definitions=tuple(self._definitions.values()),
            trusted_test_bindings=merged,
        )

    def register_definition(
        self,
        definition: ToolDefinition,
        *,
        overwrite: bool = False,
    ) -> None:
        """
        Registra una `ToolDefinition` en el catálogo.
        Si `overwrite=False`, rechaza con `ValueError` cualquier identificador duplicado.
        """
        if not isinstance(definition, ToolDefinition):
            raise TypeError(
                f"Se esperaba una instancia de ToolDefinition, se recibió {type(definition).__name__}."
            )
        if definition.tool_id in self._definitions and not overwrite:
            raise ValueError(
                f"La herramienta '{definition.tool_id}' ya está registrada en ToolRegistry."
            )
        self._definitions[definition.tool_id] = definition

    def get(self, tool_id: str) -> Optional[ToolDefinition]:
        """Devuelve la `ToolDefinition` asociada a `tool_id`, o `None` si no está registrada."""
        if not isinstance(tool_id, str):
            return None
        return self._definitions.get(tool_id.strip())

    def list_tools(
        self,
        *,
        channel: Optional[ExecutionChannel] = None,
        llm_only: bool = False,
    ) -> tuple[ToolDefinition, ...]:
        """
        Lista las definiciones registradas en orden determinista, filtrando opcionalmente
        por canal permitido (`channel`) y exposición en catálogo LLM (`llm_only`).
        """
        target_channel = ExecutionChannel(channel) if channel is not None else None
        out: list[ToolDefinition] = []
        for defn in self._definitions.values():
            if llm_only and not defn.expose_in_llm_catalog:
                continue
            if target_channel is not None and not self._definition_supports_channel(defn, target_channel):
                continue
            out.append(defn)
        return tuple(out)

    @staticmethod
    def _definition_supports_channel(defn: ToolDefinition, channel: ExecutionChannel) -> bool:
        """Indica si la herramienta o alguna de sus `ActionRule` admite el canal indicado."""
        if channel in defn.default_channels:
            return True
        return any(channel in rule.allowed_channels for rule in defn.action_rules)

    # --------------------------------------------------------------------------
    # Verificación de identidad de instancias y mutabilidad de wrappers
    # --------------------------------------------------------------------------

    def _resolve_wrapper_mutability_scope(self, skill_instance: Any) -> MutabilityScope:
        """
        Recorre de forma aditiva y recursiva `wrapped_skill` y `_skill` detectando ciclos,
        banderas `mutates_files`/`modifies_files` y clases/nombres mutables conocidos.
        """
        if skill_instance is None:
            return MutabilityScope.NONE

        scope = MutabilityScope.NONE
        visited: set[int] = set()
        stack: list[tuple[Any, int]] = [(skill_instance, 0)]

        while stack:
            current, depth = stack.pop()
            if current is None:
                continue
            obj_id = id(current)
            if obj_id in visited:
                # Ciclo detectado en wrapper: degradación conservadora sin bucle infinito.
                scope = _max_mutability(scope, MutabilityScope.DISK_FILES)
                continue
            visited.add(obj_id)

            if depth > _MAX_WRAPPER_DEPTH:
                scope = _max_mutability(scope, MutabilityScope.DISK_FILES)
                continue

            if bool(getattr(current, "mutates_files", False)) or bool(
                getattr(current, "modifies_files", False)
            ):
                scope = _max_mutability(scope, MutabilityScope.DISK_FILES)

            for mro_cls in type(current).__mro__:
                cls_path = (mro_cls.__module__, mro_cls.__qualname__)
                if cls_path in _KNOWN_DISK_MUTATING_CLASS_PATHS:
                    scope = _max_mutability(scope, MutabilityScope.DISK_FILES)
                elif cls_path in _KNOWN_SYSTEM_MUTATING_CLASS_PATHS:
                    scope = _max_mutability(scope, MutabilityScope.SYSTEM_STATE)

            inst_name = getattr(current, "name", None)
            if isinstance(inst_name, str):
                known_def = self._definitions.get(inst_name.strip())
                if known_def is not None:
                    scope = _max_mutability(scope, known_def.default_mutability)
                    for rule in known_def.action_rules:
                        if rule.mutability == MutabilityScope.DISK_FILES:
                            scope = _max_mutability(scope, MutabilityScope.DISK_FILES)

            for attr_name in ("wrapped_skill", "_skill"):
                inner = getattr(current, attr_name, None)
                if inner is not None:
                    stack.append((inner, depth + 1))

        return scope

    def inspect_wrapper_mutability(self, skill_instance: Any) -> bool:
        """
        Inspecciona recursivamente una instancia o cadena de wrappers (`wrapped_skill`, `_skill`)
        con protección contra ciclos infinitos.

        Returns:
            bool: `True` si la instancia o cualquier objeto envuelto declara o hereda mutabilidad
            sobre archivos o estado del sistema (o si presenta un ciclo sospechoso); `False` en
            caso contrario.
        """
        return self._resolve_wrapper_mutability_scope(skill_instance) != MutabilityScope.NONE

    def verify_instance_identity(
        self,
        tool_id: str,
        skill_instance: Any,
        *,
        trusted_test_bindings: Optional[Mapping[str, TrustedBindingSpec]] = None,
    ) -> bool:
        """
        Verifica positivamente que `skill_instance` corresponda a la clase contractual esperada
        para `tool_id` (o a un binding explícito de doble de prueba inyectado sin `JARVIS_ENV`).

        Reglas estrictas:
        - `skill_instance.name` debe coincidir exactamente con `tool_id`.
        - `skill_instance.execute` debe ser invocable (`callable`).
        - Ningún wrapper (`wrapped_skill` / `_skill`) supera verificación positiva de identidad.
        - Si la herramienta no es `DISK_FILES` pero la instancia activa `mutates_files` o
          `modifies_files`, la verificación falla para forzar escalación conservadora.
        """
        defn = self.get(tool_id)
        if defn is None or skill_instance is None:
            return False

        if getattr(skill_instance, "name", None) != defn.tool_id:
            return False

        if not callable(getattr(skill_instance, "execute", None)):
            return False

        if (
            getattr(skill_instance, "wrapped_skill", None) is not None
            or getattr(skill_instance, "_skill", None) is not None
        ):
            return False

        if defn.default_mutability != MutabilityScope.DISK_FILES and (
            bool(getattr(skill_instance, "mutates_files", False))
            or bool(getattr(skill_instance, "modifies_files", False))
        ):
            return False

        inst_cls = type(skill_instance)
        inst_path = (inst_cls.__module__, inst_cls.__qualname__)
        if inst_path == defn.expected_class_path:
            return True

        effective_bindings: dict[str, TrustedBindingSpec] = dict(self._trusted_test_bindings)
        if trusted_test_bindings:
            for b_id, b_spec in trusted_test_bindings.items():
                self._validate_and_store_test_binding(b_id, b_spec, effective_bindings)

        bound_spec = effective_bindings.get(defn.tool_id)
        if bound_spec is None:
            return False
        if isinstance(bound_spec, type):
            return inst_cls is bound_spec
        if isinstance(bound_spec, tuple) and len(bound_spec) == 2 and all(
            isinstance(x, str) for x in bound_spec
        ):
            return inst_path == bound_spec
        if isinstance(bound_spec, tuple):
            return any(inst_cls is candidate_cls for candidate_cls in bound_spec)
        return False

    # --------------------------------------------------------------------------
    # Pipeline determinista de normalización, clasificación y validación
    # --------------------------------------------------------------------------

    @staticmethod
    def _consolidate_and_normalize_inputs(
        defn: ToolDefinition,
        params: Optional[Mapping[str, Any]],
        extra_kwargs: Optional[Mapping[str, Any]],
        inline_kwargs: Mapping[str, Any],
    ) -> tuple[dict[str, Any], Optional[ActionRule], list[str], list[str]]:
        """
        Ejecuta los pasos 1 a 5 del pipeline sin mutar los argumentos de entrada:
        1. Verifica que `params` y `extra_kwargs` sean mappings con claves `str`.
        2. Consolida `params` y `kwargs`, rechazando colisiones ambiguas.
        3. Normaliza alias de parámetros declarados.
        4. Rechaza colisiones entre clave canónica y alias cuando sus valores difieren.
        5. Normaliza el parámetro de acción (`strip().lower()`) y resuelve su `ActionRule`.
        """
        errors: list[str] = []
        warnings: list[str] = []

        if params is not None and not isinstance(params, Mapping):
            errors.append(
                f"Los parámetros para '{defn.tool_id}' deben ser un diccionario/mapping válido "
                f"(se recibió {type(params).__name__})."
            )
            return {}, None, errors, warnings

        if extra_kwargs is not None and not isinstance(extra_kwargs, Mapping):
            errors.append(
                f"'extra_kwargs' para '{defn.tool_id}' debe ser un diccionario/mapping válido."
            )
            return {}, None, errors, warnings

        combined_kw: dict[str, Any] = {}
        for source_name, kw_map in (("extra_kwargs", extra_kwargs), ("kwargs", inline_kwargs)):
            if not kw_map:
                continue
            for k, v in kw_map.items():
                if not isinstance(k, str):
                    errors.append(
                        f"Todas las claves en {source_name} para '{defn.tool_id}' deben ser strings."
                    )
                    continue
                if k in combined_kw and not _values_strictly_equal(combined_kw[k], v):
                    errors.append(
                        f"Colisión ambigua en argumentos clave para el parámetro '{k}' en '{defn.tool_id}'."
                    )
                    continue
                combined_kw[k] = copy.deepcopy(v)

        raw_consolidated: dict[str, Any] = {}
        if params is not None:
            for k, v in params.items():
                if not isinstance(k, str):
                    errors.append(
                        f"Todas las claves de parámetros para '{defn.tool_id}' deben ser strings "
                        f"(clave inválida: {k!r})."
                    )
                    continue
                raw_consolidated[k] = copy.deepcopy(v)

        for k, v in combined_kw.items():
            if k in raw_consolidated:
                if not _values_strictly_equal(raw_consolidated[k], v):
                    errors.append(
                        f"Colisión ambigua entre 'params' y 'kwargs' para el parámetro '{k}' "
                        f"en '{defn.tool_id}'."
                    )
                    continue
            else:
                raw_consolidated[k] = v

        # Paso 3 y 4: resolución de alias de parámetros con detección de colisiones.
        normalized: dict[str, Any] = {}
        alias_sources_by_canonical: dict[str, tuple[str, Any]] = {}

        for key, value in raw_consolidated.items():
            if key not in defn.parameter_aliases:
                normalized[key] = value

        for key, value in raw_consolidated.items():
            if key not in defn.parameter_aliases:
                continue
            canonical_key = defn.parameter_aliases[key]

            if canonical_key in raw_consolidated:
                if not _values_strictly_equal(raw_consolidated[canonical_key], value):
                    errors.append(
                        f"Colisión entre el parámetro canónico '{canonical_key}' y su alias '{key}' "
                        f"con valores distintos en '{defn.tool_id}'."
                    )
                    continue
                warnings.append(
                    f"Se recibieron simultáneamente '{canonical_key}' y su alias '{key}' con el mismo valor."
                )
                continue

            if canonical_key in alias_sources_by_canonical:
                prev_alias, prev_val = alias_sources_by_canonical[canonical_key]
                if not _values_strictly_equal(prev_val, value):
                    errors.append(
                        f"Colisión entre los alias '{prev_alias}' y '{key}' para '{canonical_key}' "
                        f"con valores distintos en '{defn.tool_id}'."
                    )
                    continue

            alias_sources_by_canonical[canonical_key] = (key, value)
            normalized[canonical_key] = value

        # Paso 5: normalización de la acción (`strip().lower()`) y resolución de `ActionRule`.
        matched_rule: Optional[ActionRule] = None
        if defn.action_param_name is not None and defn.action_param_name in normalized:
            act_key = defn.action_param_name
            raw_act_val = normalized[act_key]
            if isinstance(raw_act_val, str):
                cleaned_act = raw_act_val.strip().lower()
                if not cleaned_act:
                    errors.append(
                        f"El parámetro de acción '{act_key}' en '{defn.tool_id}' no puede estar vacío."
                    )
                    normalized[act_key] = ""
                else:
                    matched_rule = defn.resolve_action_rule(cleaned_act)
                    if matched_rule is not None:
                        normalized[act_key] = matched_rule.canonical_action
                    else:
                        normalized[act_key] = cleaned_act
                        if defn.action_rules:
                            valid_actions = [r.canonical_action for r in defn.action_rules]
                            errors.append(
                                f"Acción '{cleaned_act}' no reconocida para '{defn.tool_id}'. "
                                f"Acciones canónicas declaradas: {valid_actions}."
                            )
            else:
                errors.append(
                    f"El parámetro de acción '{act_key}' en '{defn.tool_id}' debe ser de tipo 'string'."
                )

        return normalized, matched_rule, errors, warnings

    def classify_call(
        self,
        tool_id: str,
        params: Optional[Mapping[str, Any]] = None,
        skill_instance: Optional[Any] = None,
        *,
        trusted_test_bindings: Optional[Mapping[str, TrustedBindingSpec]] = None,
        extra_kwargs: Optional[Mapping[str, Any]] = None,
        **kwargs: Any,
    ) -> ToolCallClassification:
        """
        Clasifica de forma determinista y conservadora `(risk_level, mutability, allowed_channels)`
        para una llamada propuesta.

        Garantías fail-closed:
        - Herramienta desconocida -> `(SENSITIVE_OPERATION, DISK_FILES, frozenset())`.
        - `skill_instance` provista cuya identidad positiva falle -> degradación conservadora
          sin canales permitidos (jamás hereda privilegios `LOW_RISK` por nombre de clave).
        - Wrapper con `mutates_files=True` o que envuelva skill mutable -> mutabilidad aditiva.
        - Acción ausente, vacía, mal tipada, ambigua o desconocida en herramienta con `ActionRule`
          -> riesgo sensible, mutabilidad conservadora y `frozenset()` (jamás canal N5 válido).
        """
        defn = self.get(tool_id)
        wrapper_scope = self._resolve_wrapper_mutability_scope(skill_instance)

        if defn is None:
            return ToolCallClassification(
                risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                mutability=_max_mutability(MutabilityScope.DISK_FILES, wrapper_scope),
                allowed_channels=frozenset(),
            )

        if skill_instance is not None:
            identity_ok = self.verify_instance_identity(
                defn.tool_id,
                skill_instance,
                trusted_test_bindings=trusted_test_bindings,
            )
            if not identity_ok:
                conservative_scope = _max_mutability(
                    _max_mutability(defn.default_mutability, wrapper_scope),
                    MutabilityScope.DISK_FILES,
                )
                return ToolCallClassification(
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=conservative_scope,
                    allowed_channels=frozenset(),
                )
            # La instancia superó verificación positiva (sin wrappers ni escalación de mutabilidad):
            # la mutabilidad efectiva de la llamada se rige por su `ActionRule` o `default_mutability`.
            wrapper_scope = MutabilityScope.NONE

        normalized, matched_rule, prep_errors, _ = self._consolidate_and_normalize_inputs(
            defn, params, extra_kwargs, kwargs
        )

        if prep_errors:
            fallback_mut = _max_mutability(
                defn.default_mutability
                if defn.default_mutability != MutabilityScope.NONE
                else MutabilityScope.SYSTEM_STATE,
                wrapper_scope,
            )
            return ToolCallClassification(
                risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                mutability=fallback_mut,
                allowed_channels=frozenset(),
            )

        if defn.action_rules:
            if matched_rule is None:
                # Acción ausente o no declarada: nunca hereda canales ni se convierte en N5 válida.
                missing_mut = _max_mutability(
                    defn.default_mutability
                    if defn.default_mutability != MutabilityScope.NONE
                    else MutabilityScope.SYSTEM_STATE,
                    wrapper_scope,
                )
                return ToolCallClassification(
                    risk_level=ToolRiskLevel.SENSITIVE_OPERATION,
                    mutability=missing_mut,
                    allowed_channels=frozenset(),
                )
            eff_mut = _max_mutability(matched_rule.mutability, wrapper_scope)
            eff_risk = (
                ToolRiskLevel.SENSITIVE_OPERATION
                if eff_mut != MutabilityScope.NONE
                else matched_rule.risk_level
            )
            return ToolCallClassification(
                risk_level=eff_risk,
                mutability=eff_mut,
                allowed_channels=matched_rule.allowed_channels,
            )

        # Herramienta sin sub-acciones: aplica sus metadatos declarativos más cualquier mutabilidad de instancia.
        eff_mut = _max_mutability(defn.default_mutability, wrapper_scope)
        eff_risk = (
            ToolRiskLevel.SENSITIVE_OPERATION
            if eff_mut != MutabilityScope.NONE and defn.default_mutability == MutabilityScope.NONE
            else defn.default_risk
        )
        return ToolCallClassification(
            risk_level=eff_risk,
            mutability=eff_mut,
            allowed_channels=defn.default_channels,
        )

    def is_mutable_call(
        self,
        tool_id: str,
        params: Optional[Mapping[str, Any]] = None,
        skill_instance: Optional[Any] = None,
        *,
        trusted_test_bindings: Optional[Mapping[str, TrustedBindingSpec]] = None,
        extra_kwargs: Optional[Mapping[str, Any]] = None,
        **kwargs: Any,
    ) -> bool:
        """Determina de forma conservadora (default-deny) si la llamada es mutable."""
        classification = self.classify_call(
            tool_id,
            params,
            skill_instance=skill_instance,
            trusted_test_bindings=trusted_test_bindings,
            extra_kwargs=extra_kwargs,
            **kwargs,
        )
        return classification.is_mutable

    def validate_call(
        self,
        tool_id: str,
        params: Optional[Mapping[str, Any]] = None,
        *,
        channel: ExecutionChannel = ExecutionChannel.DIRECT_SKILL,
        strict_unknown_keys: bool = True,
        skill_instance: Optional[Any] = None,
        trusted_test_bindings: Optional[Mapping[str, TrustedBindingSpec]] = None,
        extra_kwargs: Optional[Mapping[str, Any]] = None,
        **kwargs: Any,
    ) -> ToolValidationResult:
        """
        Ejecuta el pipeline completo de 7 pasos de normalización, validación estricta de tipos,
        enums, propiedades requeridas, aislamiento de canal e identidad opcional de instancia,
        sin modificar ningún objeto de entrada.
        """
        try:
            eff_channel = ExecutionChannel(channel)
        except ValueError:
            return ToolValidationResult(
                is_valid=False,
                tool_id=str(tool_id or ""),
                channel=ExecutionChannel.DIRECT_SKILL,
                normalized_params={},
                effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
                effective_mutability=MutabilityScope.DISK_FILES,
                requires_chain_orchestrator=False,
                errors=(f"Canal de ejecución inválido: {channel!r}.",),
            )

        defn = self.get(tool_id)
        if defn is None:
            return ToolValidationResult(
                is_valid=False,
                tool_id=str(tool_id or "").strip(),
                channel=eff_channel,
                normalized_params={},
                effective_risk=ToolRiskLevel.SENSITIVE_OPERATION,
                effective_mutability=_max_mutability(
                    MutabilityScope.DISK_FILES,
                    self._resolve_wrapper_mutability_scope(skill_instance),
                ),
                requires_chain_orchestrator=False,
                errors=(f"La herramienta '{tool_id}' no está registrada en ToolRegistry.",),
            )

        errors: list[str] = []
        warnings: list[str] = []

        if skill_instance is not None and not self.verify_instance_identity(
            defn.tool_id,
            skill_instance,
            trusted_test_bindings=trusted_test_bindings,
        ):
            errors.append(
                f"La instancia proporcionada para '{defn.tool_id}' no superó la verificación "
                f"positiva de identidad esperada ({defn.expected_class_path[0]}.{defn.expected_class_path[1]})."
            )

        normalized, matched_rule, prep_errors, prep_warnings = self._consolidate_and_normalize_inputs(
            defn, params, extra_kwargs, kwargs
        )
        errors.extend(prep_errors)
        warnings.extend(prep_warnings)

        # Seleccionamos esquema según canal: en DIRECT_SKILL jamás exponemos ni aceptamos campos internos N5.
        active_schema = defn.schema_for_channel(eff_channel)
        properties: Mapping[str, Mapping[str, Any]] = active_schema["properties"]
        required_keys: Sequence[str] = active_schema["required"]

        # Paso 6.a: propiedades requeridas.
        for req_key in required_keys:
            if req_key not in normalized or normalized[req_key] is None:
                errors.append(
                    f"Falta el parámetro obligatorio '{req_key}' para '{defn.tool_id}'."
                )
                continue
            expected_t = properties[req_key].get("type")
            if expected_t == "string" and isinstance(normalized[req_key], str) and not normalized[req_key].strip():
                errors.append(
                    f"El parámetro obligatorio '{req_key}' en '{defn.tool_id}' no puede estar vacío."
                )

        # Paso 6.b: rechazo de claves desconocidas cuando el contrato no admite propiedades adicionales.
        if strict_unknown_keys and not defn.allow_additional_properties:
            for key in normalized:
                if key not in properties:
                    errors.append(
                        f"Parámetro no permitido o desconocido '{key}' para '{defn.tool_id}' "
                        f"en el canal '{eff_channel.value}'."
                    )

        # Paso 6.c: validación estricta de tipos, ítems de arrays, cotas numéricas y enums.
        for key, value in normalized.items():
            prop_spec = properties.get(key)
            if prop_spec is None:
                continue
            expected_type = str(prop_spec["type"])
            if not _matches_json_type(value, expected_type):
                errors.append(
                    f"Tipo inválido para '{key}' en '{defn.tool_id}': se esperaba '{expected_type}', "
                    f"se recibió '{type(value).__name__}'."
                )
                continue

            if expected_type == "array" and isinstance(prop_spec.get("items"), Mapping):
                item_type = str(prop_spec["items"].get("type", ""))
                if item_type:
                    for idx, elem in enumerate(value):
                        if not _matches_json_type(elem, item_type):
                            errors.append(
                                f"Elemento inválido en '{key}[{idx}]' de '{defn.tool_id}': "
                                f"se esperaba '{item_type}', se recibió '{type(elem).__name__}'."
                            )

            if expected_type in ("integer", "number") and "minimum" in prop_spec:
                minimum = prop_spec["minimum"]
                if value < minimum:
                    errors.append(
                        f"El valor de '{key}' ({value}) en '{defn.tool_id}' es menor al mínimo permitido ({minimum})."
                    )

            if "enum" in prop_spec:
                allowed_enum = prop_spec["enum"]
                if not any(_values_strictly_equal(value, candidate) for candidate in allowed_enum):
                    errors.append(
                        f"Valor '{value}' fuera del conjunto permitido para '{key}' en '{defn.tool_id}' "
                        f"(permitidos en '{eff_channel.value}': {list(allowed_enum)})."
                    )

        # Reglas semánticas específicas verificadas en los contratos reales de J.A.R.V.I.S.
        if defn.tool_id == "file_editor":
            has_kv = isinstance(normalized.get("key_values"), Mapping) and bool(normalized.get("key_values"))
            has_rep = normalized.get("replacement_content") is not None
            if has_kv and has_rep:
                errors.append(
                    "En 'file_editor', 'key_values' y 'replacement_content' son mutuamente excluyentes."
                )

        if defn.tool_id == "clipboard_manager" and normalized.get("action") == "copiar":
            txt_val = normalized.get("text")
            if not isinstance(txt_val, str) or not txt_val.strip():
                warnings.append("La acción 'copiar' de 'clipboard_manager' no incluye 'text' con contenido.")

        if defn.tool_id == "web_extraction":
            provided_modes = [k for k in ("url", "urls", "query") if normalized.get(k) is not None]
            if len(provided_modes) == 0:
                warnings.append("No se especificó 'url', 'urls' ni 'query' para 'web_extraction'.")
            elif len(provided_modes) > 1:
                errors.append(
                    "En 'web_extraction' indique únicamente un modo de entrada por llamada "
                    f"('url', 'urls' o 'query'; recibidos: {', '.join(provided_modes)})."
                )

        # Paso 7: clasificación efectiva y verificación del canal solicitado.
        classification = self.classify_call(
            defn.tool_id,
            params,
            skill_instance=skill_instance,
            trusted_test_bindings=trusted_test_bindings,
            extra_kwargs=extra_kwargs,
            **kwargs,
        )

        if eff_channel not in classification.allowed_channels:
            if classification.requires_chain_orchestrator:
                errors.append(
                    f"La acción '{normalized.get(defn.action_param_name or 'action')}' de '{defn.tool_id}' "
                    f"no puede ejecutarse en '{eff_channel.value}'; requiere gobernanza exclusiva "
                    f"'{ExecutionChannel.GOVERNED_N5_CHAIN.value}'."
                )
            else:
                errors.append(
                    f"La llamada a '{defn.tool_id}' no está permitida en el canal '{eff_channel.value}'."
                )

        return ToolValidationResult(
            is_valid=(len(errors) == 0),
            tool_id=defn.tool_id,
            channel=eff_channel,
            normalized_params=normalized,
            effective_risk=classification.risk_level,
            effective_mutability=classification.mutability,
            requires_chain_orchestrator=classification.requires_chain_orchestrator,
            errors=tuple(errors),
            warnings=tuple(warnings),
        )

    # --------------------------------------------------------------------------
    # Exportadores deterministas para consumidores reales identificados
    # --------------------------------------------------------------------------

    def export_manifest(
        self,
        *,
        channel: Optional[ExecutionChannel] = None,
        llm_only: bool = False,
    ) -> list[dict[str, Any]]:
        """
        Exporta la lista determinista de manifiestos `[{"name", "description", "parameters"}]`
        compatible con `SkillManager.get_skills_manifest()`, `IntentRouter` y `GoalSkillSelector`.

        Por seguridad, cuando `channel` es `None` o `DIRECT_SKILL` (o `llm_only=True`), utiliza
        el esquema público de cada herramienta para no anunciar parámetros mutantes internos N5.
        """
        eff_channel = ExecutionChannel(channel) if channel is not None else None
        tools = self.list_tools(channel=eff_channel, llm_only=llm_only)
        schema_channel = (
            ExecutionChannel.DIRECT_SKILL
            if (llm_only or eff_channel in (None, ExecutionChannel.DIRECT_SKILL))
            else eff_channel
        )
        return [
            {
                "name": defn.tool_id,
                "description": defn.description,
                "parameters": defn.schema_for_channel(schema_channel),
            }
            for defn in tools
        ]

    def export_tools_schema(self) -> list[dict[str, Any]]:
        """
        Exporta el catálogo público de herramientas para LLMs compatible con `TOOLS_SCHEMA`:
        incluye únicamente herramientas con `expose_in_llm_catalog=True` habilitadas en
        `DIRECT_SKILL` y usando su esquema público seguro (excluye `document_export` y
        las acciones mutantes N5 de `file_editor`).
        """
        return self.export_manifest(channel=ExecutionChannel.DIRECT_SKILL, llm_only=True)

    def export_skill_class_map(self) -> dict[str, str]:
        """
        Exporta el diccionario determinista `{tool_id: skill_class_name}` compatible con
        `SKILL_CLASS_BY_TOOL_NAME` para las 12 herramientas registradas.
        """
        return {defn.tool_id: defn.skill_class_name for defn in self._definitions.values()}


__all__ = [
    "ActionRule",
    "ExecutionChannel",
    "MutabilityScope",
    "ToolCallClassification",
    "ToolDefinition",
    "ToolRegistry",
    "ToolRiskLevel",
    "ToolValidationResult",
    "TrustBoundary",
]
