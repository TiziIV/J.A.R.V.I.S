# PROYECTO J.A.R.V.I.S. — Roadmap Maestro Oficial (v1.0)

> **Estado del documento:** Vigente — formalizado sobre el cierre de **N8.3 (`v5.5.0`)**.
>
> **Repositorio:** `jarvis-core`
>
> **Horizonte:** **N9 – N15** (sobre el núcleo cerrado **N5 – N8**).
>
> **Próximo hito / fase activa:** **N9.1 — Startup Recovery & Runtime Foundation** *(en curso: Tarea 1 `RuntimeReadiness` y Startup Recovery N5 → N8 completada; Tareas 2–4 pendientes)*.

---

## 1. Propósito, Estado Base y Clasificación de Afirmaciones

Este documento establece la referencia oficial y estable de evolución de **PROYECTO J.A.R.V.I.S.** a partir del estado verificado en `v5.5.0`. Representa las decisiones funcionales aprobadas por el propietario del proyecto y define fronteras estrictas entre lo que ya existe en el repositorio y lo que pertenece a fases futuras.

### Estado base verificado al momento de formalización

- **Última versión formalizada (tag):** `v5.5.0` (sobre el commit aprobado `ed6f025f5e0c1ed215d42fff83b8b15554cdfe15`).
- **Última fase completada:** **N8.3 — Long-Term Memory & Experience**.
- **Último cierre documental previo:** commit `39c66a0` (`docs(n8.3): record formal closure and v5.5.0 release tag`).
- **Estado de las fases del núcleo existente:**
  - **N5** (gobernanza, autorización y ejecución segura — `v5.2.0`): **CERRADA**.
  - **N6** (objetivos, planificación y supervisión): **CERRADA**.
  - **N7** (contexto del sistema Windows — `v5.3.0`): **CERRADA**.
  - **N8.1, N8.2 y N8.3** (memoria de largo plazo y experiencias — `v5.5.0`): **CERRADAS**.
- **Política de estabilidad:** las fases **N5–N8** no se reabren ni se someten a nuevas auditorías repetitivas sin evidencia concreta de regresión. La próxima fase de desarrollo será **N9**.

### Distinción estricta de estado

| Categoría | Qué incluye en este documento | Estado real en `jarvis-core` |
| :--- | :--- | :--- |
| **Funcionalidad implementada** | Pipeline consola/Multi-Brain, habilidades locales base, gobernanza transaccional N5, motor de objetivos N6 (`/goal`, `/plan`), observación contextual N7 (`/contexto`), memoria SQLite v2 N8 (`/memoria`, `/privado`) y fallback TTS local `System.Speech`. | **Operativo en `v5.5.0`** (sujeto a sus límites documentados). |
| **Decisiones funcionales aprobadas** | Definiciones de visión, interfaz híbrida, autorizaciones duales, voz híbrida, motores híbridos, autonomía por objetivos y prioridad equilibrada. | **Aprobadas por el propietario** como marco obligatorio de N9–N15. |
| **Funcionalidad planificada** | Todas las capacidades, módulos, interfaces, integraciones y automatizaciones descritas en **N9–N15**. | **No implementadas**; prohibido adelantarlas fuera de fase. |
| **Riesgos y dependencias no validadas** | Ciclo físico completo de voz (micrófono, wake word, STT y conversación en vivo), medición de consumo simultáneo Whisper + Ollama en GTX 1660, y unificación de `BrainManager`/`IntentRouter`/`SkillManager` con N5–N8. | **Pendientes de validación y revisión técnica** (pruebas previas de `--voice` usaron mocks/dobles). |

---

## 2. Decisiones Funcionales Aprobadas (Definitivas v1.0)

Estas decisiones rigen el diseño y la priorización de todas las fases **N9–N15**:

### 2.1 Visión general
Construir un asistente personal avanzado, multimodal, integrado y autónomo, capaz de conversar, investigar, planificar, programar, gestionar archivos, controlar aplicaciones, automatizar tareas y aprender de experiencias.

### 2.2 Interfaz
Arquitectura híbrida:
- Widget compacto flotante para interacción rápida y presencia discreta.
- Expansión bajo demanda hacia un centro de control completo.
- Interacción multimodal por texto y voz.
- Supervisión transparente de objetivos, tareas, autorizaciones, memoria y estado del sistema.

### 2.3 Autorizaciones
- Soportadas en **ambos canales: texto y voz**.
- La voz deberá disponer de confirmaciones inequívocas, vinculadas a la operación concreta y protegidas contra ambigüedad, ruido acústico, reutilización de confirmaciones previas y falsos reconocimientos.
- La **consola** será el canal de referencia inicial; la autorización hablada se habilitará únicamente después de validar sus garantías de seguridad.
- **N5 conserva autoridad exclusiva** de gobernanza y autorización sobre toda operación mutable o sensible.

### 2.4 Voz
Modalidad híbrida:
- Wake word manos libres.
- Activación manual.
- Conversación hablada continua.
- Entrada de texto siempre disponible como alternativa o respaldo inmediato.
- TTS configurable.
- Indicadores claros de escucha y procesamiento.

> [!NOTE]
> Hasta el cierre `v5.5.0` únicamente se verificó reproducción TTS mediante el fallback local `System.Speech`; el ciclo físico completo de micrófono, wake word, STT y conversación en vivo permanece **pendiente de validación física**.

### 2.5 Motores
Arquitectura híbrida:
- Motores locales para privacidad, disponibilidad sin red y tareas rápidas.
- Motores remotos para capacidades adicionales cuando el caso lo justifique.
- `BrainManager` (Multi-Brain) para selección de motor y fallback acotado.
- Protección y minimización de información antes de enviar contenido a proveedores externos.
- Control estricto de recursos y concurrencia compatible con hardware local.

### 2.6 Autonomía
Autónomo por objetivos:
- El usuario define el resultado deseado.
- J.A.R.V.I.S. interpreta, planifica, ejecuta tareas permitidas, verifica evidencias y comunica resultados.
- Las tareas seguras podrán ejecutarse autónomamente dentro de los límites configurados.
- Las operaciones sensibles requieren autorización explícita.
- El usuario debe poder consultar, pausar y cancelar trabajos en todo momento.

### 2.7 Prioridad de desarrollo
Equilibrada:
- Integración del runtime, interfaz de usuario y nuevas capacidades progresarán coordinadamente, respetando dependencias arquitectónicas reales.
- Queda prohibido implementar funcionalidades fuera de la fase correspondiente solo para acelerar el roadmap.

---

## 3. Principios Arquitectónicos Obligatorios

Toda fase futura (**N9–N15**) y toda revisión técnica deben preservar expresamente estos doce principios:

1. **N5 mantiene autoridad exclusiva sobre autorización y operaciones mutables.**
2. **N6 planifica y supervisa, pero no sustituye N5.**
3. **N7 observa el entorno y aporta contexto; no modifica el sistema.**
4. **N8 aporta recuerdos consultivos y no confiables.**
5. **N9 coordina los módulos, pero no puede eludir sus controles.**
6. **N10 es una interfaz y no una autoridad de ejecución.**
7. **N11 debe revalidar permisos antes de reanudar operaciones.**
8. **N12 y N13 deben integrarse mediante contratos gobernados.**
9. **N14 debe conservar las garantías de revocación y trazabilidad de N8.**
10. **El modo privado debe respetarse transversalmente.**
11. **Ningún modelo de IA puede concederse permisos a sí mismo.**
12. **Los resultados de herramientas externas y recuerdos son datos no confiables.**

---

## 4. Núcleo Existente: Fases N5–N8 (CERRADAS)

Las fases N5–N8 conforman el núcleo gobernado ya implementado y auditado del repositorio. Sus implementaciones y documentos históricos se preservan sin alteraciones ni reaperturas mientras no exista evidencia objetiva de regresión.

| Fase | Nombre | Responsabilidad central en `jarvis-core` | Estado y referencia |
| :---: | :--- | :--- | :--- |
| **N5** | Gobernanza y Ejecución Segura | `TransactionManager` WAL-First encadenado por SHA-256, `GlobalTransactionLock`, `PolicyEngine`, `ChainOrchestrator`, `FileEditorSkill`, backups verificados, rollback LIFO y tokens criptográficos de un solo uso ligados a `approval_hash`. | **CERRADA** (`v5.2.0`) · [Auditoría N5](./audits/INDEPENDENT_SECURITY_AUDIT_N5_FINAL.md) |
| **N6** | Objetivos y Planificación | `GoalUnderstandingEngine`, `GoalPlanningEngine` / `TaskDecomposer` (DAG validado por Kahn), `GoalSkillSelector` (3 niveles de riesgo), `ExecutionSupervisor`, `GoalStore` WAL y `EphemeralGoalStore` (`/goal`, `/plan`). | **CERRADA** · [Especificación N6](./N6_AUTONOMOUS_GOAL_ENGINE.md) |
| **N7** | Contexto de Windows | `ContextAwarenessEngine` estrictamente de solo lectura (`system`, `hardware`, `resources`, `storage`, `processes`, `applications`, `filesystem`), `ContextAccessPolicy` (`default-deny`), mitigación ADS/reparse/TOCTOU, redacción estructural y sobres `ContextUntrustedEnvelope` (`/contexto`). | **CERRADA** (`v5.3.0`) · [Especificación N7](./N7_CONTEXT_AWARENESS_ENGINE.md) |
| **N8** | Memoria y Experiencias (`N8.1` + `N8.2` + `N8.3`) | `ExperienceStore` SQLite v2 (`WAL` + `FTS5` + `store_version_token`), `MemoryRetriever`, `MemoryEngine`, `ExperienceCaptureService` (`EXECUTION_VERIFIED`), reconciliación fail-closed ante rollbacks N5, puente consultivo `GoalMemoryBridge`, `MemorySnapshotGuard` pre-dispatch y aislamiento `/privado` (`/memoria`, `/privado`). | **CERRADA** (`v5.5.0`) · [Especificación N8](./N8_LONG_TERM_MEMORY.md) |

---

## 5. Mapa de Dependencias (N5–N15)

Ninguna fase superior debe iniciar sin satisfacer sus prerequisitos arquitectónicos y criterios de cierre:

```mermaid
flowchart TD
    CORE["N5-N8 Núcleo Existente (Cerrado en v5.5.0)"] --> N9["N9 Runtime Integration & Autonomous Execution"]
    N9 --> N10["N10 Desktop Interface & Multimodal Experience"]
    N9 --> N11["N11 Persistent Autonomy & Background Automation"]
    N9 --> N12["N12 External Integrations, APIs & MCP"]
    N9 --> N13["N13 Advanced Windows & Application Automation"]
    N9 --> N14["N14 Semantic Memory & Cognitive Evolution"]
    N10 --> N11
    N10 --> N15["N15 Product Stabilization & Release"]
    N11 --> N15
    N12 --> N15
    N13 --> N15
    N14 --> N15
```

| Fase | Depende directamente de | Qué habilita para fases posteriores |
| :---: | :--- | :--- |
| **N9** | N5, N6, N7, N8 y `BrainManager` | Runtime unificado, contratos de ejecución, canales de autorización y bucle autónomo acotado. |
| **N10** | N9 (runtime desacoplado de la UI) | Shell de escritorio híbrida, experiencia conversacional/voz y centro de control para supervisión humana. |
| **N11** | N9 (ejecución y recuperación) y N10 (visibilidad/control) | Colas persistentes, programación temporal, observadores y reanudación gobernada. |
| **N12** | N9 (contratos y autorización N5) y aislamiento de datos externos | Conectores API/MCP bajo permisos mínimos y control de escrituras según riesgo. |
| **N13** | N9 (bucle observar-verificar) + N7 (observación) + N5 (gobernanza) | Automatización avanzada de ventanas, apps, código y hardware (incluyendo GTX 1660) con verificación real. |
| **N14** | N8 (almacén, revocación y procedencia) + N9 (captura/consulta en runtime) | Evolución semántica e híbrida (embeddings + FTS5) preservando íntegramente el modelo de confianza de N8. |
| **N15** | N9–N14 estabilizadas | Empaquetado, instalación, actualizaciones, resiliencia, seguridad integral y lanzamiento de producto. |

---

## 6. Roadmap Oficial Planificado (N9 – N15)

> [!IMPORTANT]
> La mayor parte de esta sección corresponde a **funcionalidad planificada**. Únicamente **N9.1 — Tarea 1** (`RuntimeReadiness` y Startup Recovery N5 → N8) fue implementada; **N9.1 sigue en curso** (Tareas 2–4 pendientes) y las subfases **N9.2–N15** no han sido iniciadas.

### N9 — Runtime Integration & Autonomous Execution *(En curso — N9.1 Tarea 1 completada; N9.1 aún incompleta)*

- **Objetivo:** integrar `BrainManager`, **N5**, **N6**, **N7** y **N8** en un runtime unificado capaz de operar de extremo a extremo desde lenguaje natural sin eludir las fronteras de seguridad de cada capa.
- **Dependencias:** N5, N6, N7 y N8 cerradas (`v5.5.0`) + auditoría técnica previa completada antes de iniciar **N9.1**.
- **Subfases:**
  1. **N9.1 — Startup Recovery & Runtime Foundation** *(En curso: Tarea 1 completada; Tareas 2–4 pendientes)*
     - **Tarea 1 (completada):** capa `src/runtime/readiness.py` (`RuntimeReadiness`), inspección y recuperación **N5** al arranque (incluyendo `RECOVERY_FAILED` persistido tras reinicios), inspección de solo lectura y reconciliación **N5 → N8** sin crear `experiences.db` ni directorios en instalaciones limpias, integración común en TEXT/TTS/VOICE preservando carga perezosa y bloqueo fail-closed de mutaciones cuando N5 está `BLOCKED`.
     - **Pendiente en N9.1 (Tareas 2–4):** sincronización unificada entre `IntentRouter`, `SkillManager` y `TOOLS_SCHEMA`; contratos unificados de ejecución; abstracción `ApprovalChannel` (texto como canal inicial); fachada `JarvisRuntime` y validación integral de cierre de N9.1.
  2. **N9.2 — Natural Language Integration**
     - Clasificación de intenciones unificada entre respuesta conversacional, skill determinista y objetivo complejo.
     - Integración del flujo en lenguaje natural con **N6** (interpretación y planificación) y **N7** (contexto de solo lectura bajo demanda).
     - Recuperación consultiva y acotada desde **N8** respetando `MemorySnapshotGuard` y límites de modelo.
     - Soporte coherente para entrada por consola y voz.
     - Gestión explícita de ambigüedad antes de planificar o ejecutar.
  3. **N9.3 — Autonomous Execution Loop**
     - Implementación del ciclo completo gobernado:
       **`Observe → Understand → Plan → Authorize → Act → Verify → Reevaluate → Capture`**
     - Ejecución autónoma acotada para tareas seguras y de bajo riesgo dentro de presupuesto.
     - Autorización explícita vinculante en **N5** para toda operación sensible.
     - Reobservación con **N7** y replanificación controlada con **N6** ante cambios de entorno o fallos parciales.
     - Límites estrictos de tiempo, iteraciones y reintentos.
     - Captura de experiencias verificadas (`EXECUTION_VERIFIED`) hacia **N8** únicamente cuando exista evidencia verificable y no haya rollback ni modo privado.
  4. **N9.4 — End-to-End Runtime Validation**
     - Pruebas integrales de extremo a extremo del runtime unificado.
     - Validación de canales de autorización por texto y por voz simulada (sin habilitar autorización hablada en producción sin cumplir las garantías de seguridad definidas).
     - Pruebas de recuperación ante caídas y verificación de privacidad transversal.
     - Pruebas de integración y regresión sobre **N5–N8**.
     - Medición de rendimiento/latencia y actualización documental completa.
- **Criterio de cierre de N9:** una petición en lenguaje natural puede recorrer el flujo completo de interpretación, contexto, planificación, autorización, ejecución y verificación sin romper los controles de N5–N8.

---

### N10 — Desktop Interface & Multimodal Experience *(Planificada)*

- **Objetivo:** construir la interfaz gráfica híbrida de escritorio, completamente desacoplada de la autoridad de ejecución del runtime.
- **Dependencias:** **N9** cerrada (contratos de runtime, autorizaciones y eventos disponibles sin acoplamiento a consola).
- **Subfases:**
  1. **N10.1 — Hybrid Desktop Shell:** ventana compacta flotante (widget) con expansión limpia a centro de control completo, persistencia de preferencias visuales no sensibles y arquitectura desacoplada del ciclo de ejecución.
  2. **N10.2 — Conversational Interface:** vista de chat multimodal, soporte de entrada de texto siempre disponible, historial de sesión y visualización segura de resultados y respuestas de motores.
  3. **N10.3 — Voice Experience:** integración visual y operativa de modalidad híbrida de voz (wake word, activación manual, conversación hablada, TTS configurable e indicadores claros de escucha, procesamiento y locución).
  4. **N10.4 — Command Center:** paneles de supervisión para objetivos/planes N6, solicitudes de autorización N5, consulta/control de memoria N8 y modo privado, estado de motores Multi-Brain, métricas de recursos N7 (CPU/RAM/VRAM), registro de actividad y notificaciones.
  5. **N10.5 — Desktop Integration Validation:** pruebas de integración UI ↔ runtime, aislamiento de responsabilidades (Principio 6), manejo de errores sin congelar la interfaz, consumo de recursos en segundo plano y verificación multimodal (diferenciando mocks de hardware físico).
- **Criterio de cierre de N10:** uso cotidiano desde una interfaz de escritorio completa (widget compacto + centro de control), manteniendo la consola como herramienta técnica y de recuperación.

---

### N11 — Persistent Autonomy & Background Automation *(Planificada)*

- **Objetivo:** habilitar ejecución persistente en segundo plano, programación de tareas y supervisión de múltiples trabajos con reanudación segura.
- **Dependencias:** **N9** cerrada; **N10** cerrada para supervisión, alertas y control de trabajos por el usuario.
- **Subfases:**
  1. **N11.1 — Job Management:** colas persistentes de trabajos, soporte de múltiples objetivos, consulta de estado, pausa y cancelación ordenada por el usuario, y protección estricta contra ejecuciones duplicadas.
  2. **N11.2 — Scheduler:** tareas programadas y recurrentes con ventanas de validez, control de concurrencia y respeto del modo privado.
  3. **N11.3 — Background Observers:** observadores en segundo plano de solo lectura (apoyados en **N7**) y sistema de notificaciones accionables sin mutaciones silenciosas.
  4. **N11.4 — Recovery & Long-Running Tasks:** recuperación tras reinicio y reanudación segura de trabajos largos, aplicando **revalidación obligatoria de permisos N5** antes de retomar cualquier operación sensible o mutable (Principio 7).
- **Criterio de cierre de N11:** trabajos persistentes, programados y multi-objetivo pueden consultarse, pausarse, cancelarse y reanudarse tras reinicios sin duplicaciones ni ejecución sin permisos vigentes.

---

### N12 — External Integrations, APIs & MCP *(Planificada)*

- **Objetivo:** conectar J.A.R.V.I.S. con servicios externos, investigación web estructurada y servidores MCP mediante contratos gobernados y seguros.
- **Dependencias:** **N9** cerrada (contratos, aislamiento de datos externos y gobernanza N5); coordinación con **N10**/**N11** para notificaciones o tareas conectadas cuando aplique.
- **Subfases:**
  1. **N12.1 — Integration Foundation:** contratos unificados de conectores externos, principio de permisos mínimos, gestión segura de credenciales y tokens sin exposición en prompts/logs/memoria, y tratamiento estricto de toda salida externa como dato no confiable (Principios 8 y 12).
  2. **N12.2 — Structured Web Research:** investigación web estructurada multi-fuente con trazabilidad de procedencia y contención anti-prompt-injection (evolución gobernada sobre `WebExtractionSkill`).
  3. **N12.3 — MCP Bridge:** puente controlado para servidores Model Context Protocol (descubrimiento acotado, validación de esquemas, aislamiento de resultados y bloqueo de auto-escalación de permisos).
  4. **N12.4 — Productivity Integrations:** conectores gobernados hacia integraciones potenciales como **Gmail**, **Google Calendar**, **Google Drive**, **GitHub**, **Discord**, **Slack** y APIs adicionales, exigiendo autorización N5 según riesgo en toda operación de escritura o efecto externo.
- **Criterio de cierre de N12:** las integraciones externas operan bajo contratos gobernados, credenciales protegidas, resultados marcados como no confiables y autorización obligatoria según riesgo para cualquier escritura.

---

### N13 — Advanced Windows & Application Automation *(Planificada)*

- **Objetivo:** ampliar de forma segura y verificable las capacidades de automatización sobre Windows, aplicaciones, flujos de desarrollo y optimización de hardware.
- **Dependencias:** **N9** cerrada + **N7** (observación previa) + **N5** (gobernanza y autorización transaccional).
- **Subfases:**
  1. **N13.1 — Windows Automation Foundation:** contratos gobernados para acciones sobre ventanas, procesos permitidos y entorno Windows, manteniendo prohibición de auto-elevación y exigiendo observación previa y verificación posterior de estado.
  2. **N13.2 — File & Application Workflows:** flujos coordinados entre archivos y aplicaciones de usuario dentro de raíces y políticas autorizadas, con respaldos y rollback cuando corresponda.
  3. **N13.3 — Programming Assistant:** flujos estructurados de asistencia de programación (inspección de repositorio, diagnóstico, edición controlada, pruebas y coordinación segura con `CodexBrain` / herramientas locales sin bypass de sandbox ni Git).
  4. **N13.4 — Gaming & Hardware Optimization:** automatización permitida de juegos y optimización controlada de hardware (incluida la plataforma de referencia **NVIDIA GTX 1660 de 6 GB VRAM**), con simulación, límites explícitos, reversibilidad y verificación post-cambio.
  5. **N13.5 — Advanced Automation Validation:** validación integral de contratos, verificación de resultados reales en cada operación, pruebas adversariales de seguridad y regresión sobre N5–N12.
- **Criterio de cierre de N13:** cada acción de automatización sobre Windows, aplicaciones, programación o hardware opera por contrato gobernado, requiere autorización acorde al riesgo y verifica objetivamente su resultado.

---

### N14 — Semantic Memory & Cognitive Evolution *(Planificada)*

- **Objetivo:** incorporar recuperación semántica e inteligencia relacional sobre la memoria de largo plazo **ampliando N8 sin reemplazarla** ni debilitar sus garantías.
- **Dependencias:** **N8** cerrada (`v5.5.0`) + **N9** cerrada (flujo de captura y consulta integrado).
- **Subfases:**
  1. **N14.1 — Semantic Retrieval:** generación acotada de embeddings (respetando presupuestos de hardware local) y recuperación híbrida combinada con el índice **FTS5** existente en N8.
  2. **N14.2 — Experience Relationships:** modelado trazable de relaciones entre experiencias, proyectos, fallos resueltos y contexto, manteniendo límites de ámbito (`GLOBAL`, `PROJECT`, `APP_OR_GAME`).
  3. **N14.3 — Verified Consolidation:** consolidación controlada de experiencias verificadas preservando procedencia, inmutabilidad de revisiones, exclusión de inferencias no verificadas y respeto absoluto del modo privado.
  4. **N14.4 — Memory Quality:** evaluación cuantitativa de precisión de recuperación, detección de deriva/obsolescencia y garantía estricta de que toda revocación o purga en **N8** invalida y elimina de inmediato vectores, relaciones y resúmenes derivados (Principio 9).
- **Criterio de cierre de N14:** recuperación híbrida semántica + FTS5 validada con métricas de calidad y cumplimiento comprobado de revocación, trazabilidad, modo privado y carácter consultivo no confiable de N8.

---

### N15 — Product Stabilization & Release *(Planificada)*

- **Objetivo:** consolidar J.A.R.V.I.S. como producto instalable, mantenible, resiliente, seguro y documentado para uso cotidiano en la plataforma de referencia.
- **Dependencias:** **N9–N14** cerradas.
- **Subfases:**
  1. **N15.1 — Installation & Distribution:** instalador reproducible para Windows, asistente inicial de configuración, validación de requisitos (Python 3.12, GPU/CPU, Ollama opcional) y empaquetado estable.
  2. **N15.2 — Updates & Maintenance:** mecanismo controlado de actualizaciones, migraciones seguras de esquemas/datos, política unificada de backups y herramientas de recuperación/diagnóstico.
  3. **N15.3 — Performance & Reliability:** perfilado integral de CPU, RAM, VRAM y tiempos de arranque, pruebas de estabilidad prolongada y endurecimiento de recuperación ante fallos.
  4. **N15.4 — Security & Product Validation:** auditoría de seguridad transversal sobre el producto integrado, validación física completa en hardware objetivo (incluido ciclo de voz completo si aplica al alcance final), documentación de usuario/operación y cierre de lanzamiento.
- **Criterio de cierre de N15:** paquete instalable y actualizable validado integralmente en rendimiento, seguridad, recuperación, documentación y operación cotidiana en Windows.

---

## 7. Restricciones de Hardware y Plataforma de Referencia

### Plataforma de referencia actual
- **GPU:** NVIDIA GeForce GTX 1660, **6 GB VRAM**.
- **Memoria RAM:** **24 GB RAM**.
- **Sistema operativo:** **Windows**.
- **Runtime:** **Python 3.12** (entorno virtual `venv/`, verificado `3.12.8`).

### Criterios técnicos obligatorios de diseño
- **Inicio liviano en modo texto:** arrancar en consola/texto sin cargar modelos ni dependencias de voz/CUDA en memoria.
- **Carga diferida de voz:** inicializar captura de micrófono, wake word, Whisper STT y TTS solo cuando el usuario o la configuración activa el modo correspondiente.
- **Medición de consumo simultáneo Whisper / Ollama:** medir empíricamente la huella combinada de VRAM y latencia antes de habilitar concurrencia sostenida de voz + LLM local en 6 GB de VRAM.
- **Gestión de concurrencia:** evitar cargar múltiples modelos pesados simultáneamente en GPU; coordinar colas y turnos entre STT, Ollama, TTS y futuros embeddings (N14).
- **Modelos locales pequeños cuando sean suficientes:** priorizar modelos compactos (clase ~3B o equivalentes eficientes) para tareas rápidas, privacidad y disponibilidad offline.
- **Motores remotos como complemento:** usar proveedores cloud (`Gemini`, `Claude`, `GPT`, `Codex`) únicamente como respaldo o para tareas complejas que excedan el motor local, aplicando siempre minimización y redacción de secretos previa.
- **Presupuestos de CPU, RAM y VRAM:** fijar cotas explícitas por componente (runtime, UI N10, background N11, automatización N13, embeddings N14).
- **Independencia de la interfaz respecto del ciclo de ejecución:** la interfaz gráfica (N10) no debe bloquear ni poseer la lógica transaccional ni el ciclo del runtime (N9).

### Estado honesto de capacidades físicas de voz
> [!WARNING]
> **No afirmar que las capacidades físicas de voz estén completamente validadas.**
>
> Hasta el momento se verificó reproducción TTS mediante el fallback local `System.Speech`, pero **no** el ciclo físico completo de micrófono, wake word, transcripción STT en GPU y conversación continua en vivo. Las pruebas automatizadas existentes sobre `--voice` utilizaron mocks/dobles de prueba.

---

## 8. Criterios Generales de Cierre de Fases

Ninguna fase o subfase mayor del roadmap (**N9–N15**) podrá declararse cerrada sin cumplir todos los criterios aplicables:

1. **Implementación dentro del alcance aprobado:** sin adelantar funcionalidades de fases posteriores.
2. **Contratos documentados:** entradas, salidas, invariantes, límites de confianza y errores tipados documentados.
3. **Pruebas unitarias e integración:** cobertura específica de la fase nueva y sus interfaces.
4. **Regresión de fases anteriores:** ejecución completa sin regresiones sobre los módulos cerrados previos (`JARVIS_ENV=test` para aislamiento).
5. **Validaciones de seguridad y privacidad:** verificación de fronteras no confiables, autorización N5, redacción de secretos y cumplimiento transversal de `/privado`.
6. **Manejo de errores y recuperación:** comportamiento degradado controlado y recuperación segura ante fallos o cortes abruptos.
7. **Rendimiento cuando corresponda:** medición de tiempo de arranque, consumo de CPU/RAM/VRAM y latencia bajo carga real o controlada.
8. **Documentación actualizada:** actualización de `CONTEXT.md`, especificación técnica de la fase y referencias en `README.md` si corresponde.
9. **Auditoría independiente en áreas de riesgo alto:** revisión adversarial independiente en cambios de seguridad, gobernanza, persistencia, ejecución autónoma o acceso externo.
10. **Commit y push validados:** auditoría con `GitSafetyGuard`, staging explícito por archivo (`git add -- <archivos>`) y publicación segura en `origin/main` (sin `git add .` ni `--force`).
11. **Tag cuando corresponda:** creación de tag anotado semántico según las reglas vigentes de versionado del proyecto (sin crear tags de software por cambios exclusivamente documentales).
12. **Git limpio y sincronizado:** árbol de trabajo limpio y rama `main` sincronizada con `origin/main`.

### Regla obligatoria de reporte en informes de cierre
Todo informe de validación o cierre **debe diferenciar explícitamente**:
- **Pruebas unitarias** (lógica aislada).
- **Pruebas con mocks / dobles** (p. ej. audio o APIs simuladas).
- **Integración real** (componentes reales conectados, p. ej. SQLite/WAL/subprocesos/API real).
- **Validación física** (hardware real: micrófono, altavoces, GPU bajo carga simultánea o escritorio interactivo).

---

## 9. Estrategia de Agentes

Distribución aprobada de responsabilidades para el desarrollo y aseguramiento del proyecto:

| Agente | Rol asignado | Criterio de uso |
| :--- | :--- | :--- |
| **Gemini Chatbot** | Deliberación y asesoramiento arquitectónico | Diseño conceptual, evaluación de alternativas, revisión de decisiones y planificación estratégica. |
| **Gemini Hydrogen** | Investigación, diseño, implementación, pruebas y documentación | Desarrollo ordinario por fases dentro del alcance aprobado, pruebas unitarias/integración y bitácoras. |
| **Antigravity Argon** | Auditorías independientes puntuales | Revisiones adversariales en cierre de hitos o áreas de riesgo alto; **evitar auditorías repetitivas sin evidencia concreta de regresión**. |
| **Codex CLI** | Intervenciones quirúrgicas complejas | Refactorizaciones delicadas o depuración puntual de alta complejidad bajo sandbox gobernado (`read-only` / `workspace-write`). |

---

## 10. Estado Actual de N9.1 y Brechas Pendientes

- **Subfase activa:** **N9.1 — Startup Recovery & Runtime Foundation** *(en curso; aún no cerrada)*.
- **Avance verificado:** **Tarea 1 implementada con remediación `N91T1-F01` aplicada (pendiente de reauditoría independiente)** (`src/runtime/readiness.py`, integración común TEXT/TTS/VOICE y guardas `/memoria` alineadas en `main.py`/`src/memory/console.py`, consistencia fail-closed en `MemoryEngine.revoke_memory()`, guardas de mutación en `SkillManager`, `BrainManager` y `ExecutionSupervisor`, y 34 pruebas aisladas en `tests/test_runtime_readiness_n9_1.py`).
- **Pendiente para cerrar N9.1:** Tareas 2–4 (unificación de catálogos/esquemas `SkillManager`–`IntentRouter`–`TOOLS_SCHEMA`, `ApprovalChannel`, fachada `JarvisRuntime` y cobertura transversal completa).

### Puntos reales identificados para la revisión técnica previa a N9.1
Durante la inspección documental previa a este roadmap se observaron desalineaciones reales en el estado `v5.5.0` que refuerzan la necesidad de esa revisión técnica antes de codificar N9.1:
1. **Desalineación parcial de registros de herramientas:** `SkillManager` registra actualmente 12 habilidades, mientras `SKILL_CLASS_BY_TOOL_NAME` en `src/brain/intent_router.py` mapea 11 (falta `document_export`) y `TOOLS_SCHEMA` en `config/tools_schema.py` define 10 (faltan `file_editor` y `document_export`).
2. **Integración fragmentada en `main.py`:** actualmente N5 (`/optimizar`, `/rollback`), N6 (`/goal`, `/plan`), N7 (`/contexto`) y N8 (`/memoria`, `/privado`) se invocan mediante comandos `/` en `run_console_session`, mientras `BrainManager.process_turn()` y `run_voice_session()` aún no coordinan de forma unificada N5/N6/N7 ni ejecutan recuperación transaccional N5 al inicio del runtime.
3. **Documentación técnica histórica previa a `v5.5.0`:** documentos tempranos como `ARCHITECTURE.md` (época `v3.0.0`) y los primeros apartados de `CONTEXT.md` describen únicamente el pipeline de voz inicial (con discrepancias menores como `950 Hz` vs `900 Hz` en el tono de activación y mención de capacidades de voz como validadas antes de la distinción formal entre mocks y validación física).

> [!TIP]
> Estas observaciones no reabren N5–N8: sirven exclusivamente como lista de verificación de entrada para la **revisión técnica previa a N9.1**.
