# Fase 2 — DataSentinel como Auditor de Contratos de Datos (LangGraph + LangChain)

> Estado: **diseño** (nada de esto está implementado todavía).
> Base: rama `fix/end-to-end-pipeline` (commit `7bad60b`), donde el flujo
> `parse → generate → pytest` funciona de punta a punta y los modelos generados validan
> payloads reales (alias, `datetime`, inferencia con varias muestras).

---

## 1. Objetivo y principio rector

Convertir DataSentinel en un auditor que, dado un **contrato** (el `APISchema` que ya
producen los parsers, más reglas de negocio) y un **lote de datos reales**:

1. valide el lote y perfile sus estadísticas;
2. detecte *schema drift*, cambios de distribución y violaciones de reglas;
3. clasifique la incidencia: `benign_drift`, `breaking_change` o `noisy_data`;
4. proponga un ajuste del contrato, de los validadores o de las reglas;
5. **verifique** la propuesta en un sandbox (`pytest` y revalidación) antes de aprobarla;
6. pida aprobación humana antes de publicar una nueva versión del contrato.

**Regla de oro:** todo lo que se pueda decidir con exactitud es determinista (Python,
Pydantic, DuckDB). El LLM solo **interpreta** un resumen compacto y **propone**
operaciones estructuradas. Nunca escribe código, nunca ve payloads completos y nunca
aplica cambios por su cuenta.

| Capa | Responsabilidad | Tecnología | ¿Determinista? |
|---|---|---|---|
| Contrato | Representación canónica | `schemas/` (`APISchema`, `ModelSchema`, `FieldSchema`) | Sí |
| Validación | Registro a registro contra el contrato | Pydantic V2 (modelos generados por `generators/`) | Sí |
| Perfilado | Estadísticas por campo y por lote | DuckDB (con pandas solo para cargar CSV/Parquet) | Sí |
| Drift | Diferencias contrato ↔ observado ↔ línea base | `parsers/json_inference_parser` + `auditor/drift.py` | Sí |
| Reglas | Reglas de negocio declarativas | `auditor/rules.py` (y SQL en DuckDB) | Sí |
| Diagnóstico | Clasificación, severidad y propuesta | LangChain `ChatAnthropic.with_structured_output` | **No** |
| Verificación | Aplicar el parche, regenerar, `pytest` y *replay* | `generators/` + subproceso `pytest` | Sí |
| Orquestación | Estado, reintentos y *human-in-the-loop* | LangGraph (`StateGraph`, `interrupt`) | Sí (el grafo) |

---

## 2. Qué se reutiliza del repo (sin duplicar lógica)

| Pieza existente | Uso en la Fase 2 |
|---|---|
| `schemas/api_schema.py` y `schemas/field_schema.py` | **Son el contrato.** Se versionan con `APISchema.model_dump_json()` y se cargan con `model_validate_json()`. Ya incluyen `alias` y `response_is_list`. |
| `parsers/openapi_parser.py`, `graphql_parser.py` | Crean el contrato inicial a partir de una especificación. |
| `parsers/json_inference_parser.py` → `_infer_model_from_samples` | Infiere el **esquema observado** del lote entrante. El drift estructural es un *diff* entre dos `ModelSchema`, así que no hace falta otro inferidor. |
| `generators/models_generator.py` | Renderiza `models.py` del contrato (o del contrato parcheado) en un directorio temporal. El auditor valida con **el mismo artefacto que se publica**, en vez de reconstruir modelos con otra lógica. |
| `generators/tests_generator.py` y el patrón de `tests/integration/test_end_to_end.py` | La verificación regenera la suite y la ejecuta en un subproceso con *timeout*, igual que hacen ya los tests de punta a punta. |
| `templates/runtime/retry_handler.py` | Se reutiliza tal cual si el lote se obtiene de una API (`fetch` del lote). |
| `core/exceptions.py` | Base para `AuditError`, `PatchError` y `VerificationError`. |

**No se reutiliza:**
- **`templates/validators.py.jinja2`:** su drift es solo de claves de primer nivel. El auditor lo sustituye por un drift tipado y anidado. El validador generado sigue existiendo para los servicios desplegados.
- **`parsers/schema_normalizer.py`:** el flujo no lo usa (hallazgo de la Fase 1).

---

## 3. Estructura de carpetas propuesta

```
DataSentinel/
├── auditor/                   # DETERMINISTIC core: no LangChain/LangGraph imports here
│   ├── __init__.py
│   ├── models.py              # Pydantic report models (DriftReport, ContractPatch, ...)
│   ├── contracts.py           # Versioned contract store (load/save APISchema + rules + golden batches)
│   ├── loaders.py             # Batch loading: JSON, JSONL, API response, CSV/Parquet
│   ├── runtime_models.py      # Render models.py with ModelsGenerator into a temp dir and import it
│   ├── validation.py          # Record-level Pydantic validation -> aggregated error summary
│   ├── profiling.py           # DuckDB per-field stats (null rate, distinct, quantiles, type mix)
│   ├── drift.py               # Contract vs observed schema vs baseline profile -> FieldDrift list
│   ├── rules.py               # Declarative business rules (range, enum, regex, unique, freshness, SQL)
│   ├── redaction.py           # PII masking + truncation of sample values before any LLM call
│   ├── patching.py            # Apply ContractPatch ops to APISchema (pure function)
│   └── sandbox.py             # Patch -> regenerate -> pytest -> replay batches (subprocess, timeout)
├── agent/                     # AGENTIC layer: the only place that talks to an LLM
│   ├── __init__.py
│   ├── schemas.py             # Diagnosis (structured output schema)
│   ├── prompts.py             # System prompt + rendering of the compact drift summary
│   └── diagnoser.py           # Diagnoser protocol + LangChain ChatAnthropic implementation
├── graph/                     # ORCHESTRATION
│   ├── __init__.py
│   ├── state.py               # SentinelAuditState (TypedDict)
│   ├── nodes.py               # Node functions (thin wrappers over auditor/ and agent/)
│   ├── routing.py             # Conditional edge functions (pure, unit-testable)
│   ├── build.py               # StateGraph wiring + checkpointer
│   └── cli.py                 # `python -m graph.cli audit|resume|status`
├── contracts/                 # DATA (git-tracked): one folder per contract
│   └── users_api/
│       ├── v1.json            # APISchema snapshot
│       ├── rules.yaml         # business rules
│       ├── baseline.json      # profile of the last accepted batch
│       └── golden/            # small accepted batches used for backward-compat replay
└── tests/
    ├── auditor/               # unit tests, no network, no LLM
    └── graph/                 # graph path tests with a FakeDiagnoser
```

**Dependencias** como *extra* opcional, para que el núcleo actual no cambie:

```toml
[project.optional-dependencies]
audit = [
    "langgraph>=1.0",
    "langgraph-checkpoint-sqlite>=2.0",
    "langchain-anthropic>=1.0",
    "duckdb>=1.1",
    "pandas>=2.2",
]
```

Hoy ninguno de estos paquetes está instalado en `venv/`. `agent/` y `graph/` importan sus dependencias de forma perezosa, así que `auto_sentinel.py` sigue funcionando sin el extra.

---

## 4. Modelos de datos del auditor (`auditor/models.py`)

Todo lo que circula entre nodos es Pydantic V2, validado y serializable por el
checkpointer. El lote crudo **nunca** entra en el estado: se referencia por ruta.

```python
"""Report and patch models shared by the deterministic auditor and the agent layer."""

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


class DriftKind(str, Enum):
    """Kinds of discrepancy the deterministic layer can detect."""

    MISSING_FIELD = "missing_field"          # contract field absent from the batch
    NEW_FIELD = "new_field"                  # key not in the contract
    TYPE_CHANGE = "type_change"              # e.g. integer -> string
    NULLABILITY_CHANGE = "nullability_change"  # required field now null
    FORMAT_CHANGE = "format_change"          # e.g. email/uuid/datetime pattern broken
    ENUM_NEW_VALUE = "enum_new_value"
    RANGE_VIOLATION = "range_violation"
    DISTRIBUTION_SHIFT = "distribution_shift"  # vs baseline profile (PSI / quantiles)
    VOLUME_CHANGE = "volume_change"          # row count vs baseline


class FieldDrift(BaseModel):
    """One discrepancy on one field path (e.g. 'users[].profile.website')."""

    path: str
    kind: DriftKind
    expected: str | None = None              # compact, human-readable
    observed: str | None = None
    affected_ratio: float = Field(ge=0, le=1)  # share of records affected
    sample_values: list[str] = Field(default_factory=list, max_length=5)  # redacted + truncated


class RuleViolation(BaseModel):
    """Result of one failing business rule."""

    rule_id: str
    description: str
    failing_ratio: float = Field(ge=0, le=1)
    sample_values: list[str] = Field(default_factory=list, max_length=5)


class ValidationSummary(BaseModel):
    """Aggregated Pydantic validation outcome for a batch (no raw payloads)."""

    total_records: int
    invalid_records: int
    # Top error groups: (loc pattern, error type) -> count
    error_groups: list[dict[str, Any]] = Field(default_factory=list, max_length=20)


class DriftReport(BaseModel):
    """Everything the LLM is allowed to see about a batch."""

    contract_name: str
    contract_version: int
    validation: ValidationSummary
    field_drifts: list[FieldDrift]
    rule_violations: list[RuleViolation]
    volume: dict[str, int]                   # {"rows": ..., "baseline_rows": ...}

    def is_clean(self) -> bool:
        """True when nothing needs diagnosis (fast path: no LLM call)."""
        return (
            self.validation.invalid_records == 0
            and not self.field_drifts
            and not self.rule_violations
        )


# --- Contract patches: a CLOSED vocabulary of operations, applied deterministically ---

class PatchOp(BaseModel):
    """
    One contract change. The LLM may only emit these ops; it never writes code.

    op semantics (applied by auditor/patching.py):
      make_optional     path                     -> required=False
      add_field         path, field_type         -> new optional field
      widen_type        path, field_type         -> e.g. integer -> float, X -> any
      add_enum_values   path, values
      relax_bounds      path, min_value/max_value/max_length
      drop_format       path                     -> e.g. email -> string
      add_rule          rule (dict, validated by auditor/rules.py)
    """

    op: Literal[
        "make_optional", "add_field", "widen_type", "add_enum_values",
        "relax_bounds", "drop_format", "add_rule",
    ]
    path: str | None = None
    field_type: str | None = None
    values: list[Any] | None = None
    min_value: float | None = None
    max_value: float | None = None
    max_length: int | None = None
    rule: dict[str, Any] | None = None
    reason: str                              # short justification, shown to the reviewer


class ContractPatch(BaseModel):
    """A proposed set of ops plus the target version."""

    base_version: int
    ops: list[PatchOp] = Field(min_length=1, max_length=20)


class VerificationResult(BaseModel):
    """Deterministic verdict on a patch."""

    passed: bool
    checks: dict[str, bool]                  # e.g. {"patch_applies": True, "pytest": True, ...}
    failure_summary: str | None = None       # compact text fed back to the LLM on retry
```

**Decisión de diseño:** el LLM propone `PatchOp` de un vocabulario cerrado. Así la
propuesta se puede validar con el esquema, aplicar con una función pura, comparar en
un *diff* y revertir. Con código libre no se podría verificar igual de bien.

> **✅ Hecho (paso 0): `nullable` en `FieldSchema`.** Motivo original: hoy `required=False` mezcla dos casos,
> "puede faltar" y "puede ser null". Para que el drift distinga `MISSING_FIELD` de
> `NULLABILITY_CHANGE`, conviene añadir `nullable: bool = False` a `FieldSchema`. Los
> parsers lo rellenarían (OpenAPI `nullable`, GraphQL sin `NON_NULL`, inferencia: algún
> `null` observado).

---

## 5. Estado del grafo (`graph/state.py`)

Se usa un `TypedDict` para el estado, que es lo nativo de LangGraph, con modelos
Pydantic dentro. Las listas de trazabilidad usan un *reducer* acumulativo.

```python
"""LangGraph state for one audit run (one thread_id per batch)."""

import operator
from typing import Annotated, Any, Literal, TypedDict

from agent.schemas import Diagnosis
from auditor.models import ContractPatch, DriftReport, VerificationResult


class AttemptRecord(TypedDict):
    """Trace of one diagnose -> verify cycle."""

    attempt: int
    diagnosis: Diagnosis | None
    verification: VerificationResult | None
    error: str | None                      # LLM/parse/refusal error, if any


class SentinelAuditState(TypedDict, total=False):
    # --- Inputs (set once by the CLI) ---
    contract_name: str
    contract_version: int
    batch_uri: str                         # path/URL to the batch; the batch itself never enters state
    max_retries: int                       # e.g. 2 -> at most 3 diagnosis attempts

    # --- Deterministic results ---
    drift_report: DriftReport | None
    llm_context: str | None                # compact, redacted rendering of drift_report

    # --- Agentic results (latest attempt) ---
    diagnosis: Diagnosis | None
    proposal: ContractPatch | None
    verification: VerificationResult | None

    # --- Control ---
    attempts: int
    status: Literal[
        "running", "clean", "quarantined", "awaiting_approval",
        "approved", "rejected", "escalated", "applied",
    ]
    review: dict[str, Any] | None          # human decision payload from Command(resume=...)
    new_contract_version: int | None

    # --- Traceability (append-only via reducer) ---
    history: Annotated[list[AttemptRecord], operator.add]
    errors: Annotated[list[str], operator.add]
```

---

## 6. Topología del grafo

```mermaid
flowchart TD
    START([START]) --> PV[profile_and_validate<br/><i>deterministic</i>]
    PV -->|clean| END_CLEAN([END: clean])
    PV -->|issues| AD[analyze_drift<br/><i>deterministic: summarize + redact</i>]
    AD --> DP[diagnose_and_propose<br/><i>LLM: with_structured_output</i>]
    DP -->|noisy_data| Q[quarantine_report<br/><i>deterministic</i>]
    Q --> END_Q([END: quarantined])
    DP -->|proposal| VP[verify_proposal<br/><i>deterministic sandbox</i>]
    DP -->|LLM error, attempts left| DP
    VP --> R{retry_or_escalate}
    R -->|passed| HR[human_review<br/><i>interrupt</i>]
    R -->|failed, attempts < max| DP
    R -->|failed, exhausted| ESC[escalate<br/><i>interrupt / report</i>]
    HR -->|approve| AC[apply_contract<br/><i>write vN+1</i>]
    HR -->|reject| END_R([END: rejected])
    AC --> END_A([END: applied])
    ESC --> END_E([END: escalated])
```

### Nodos

| Nodo | Tipo | Entrada → salida |
|---|---|---|
| `profile_and_validate` | Determinista | `batch_uri` y el contrato → `drift_report`. Carga el lote, lo valida con Pydantic usando el `models.py` generado, lo perfila con DuckDB, infiere el esquema observado con `_infer_model_from_samples`, calcula el *diff* contra el contrato y la línea base, y evalúa las reglas. |
| `analyze_drift` | Determinista | `drift_report` → `llm_context`. Ordena por `affected_ratio`, se queda con los N primeros campos, enmascara PII, trunca cada muestra a 80 caracteres y limita el total de tokens. **Nunca** vuelca payloads. |
| `diagnose_and_propose` | **LLM** | `llm_context`, el contrato resumido y el `failure_summary` del intento anterior → `diagnosis`, `proposal` y `attempts + 1`. |
| `verify_proposal` | Determinista | `proposal` → `verification`. Aplica el parche (función pura), comprueba la política, regenera, ejecuta `pytest` y hace el *replay* del lote actual y de los lotes *golden*. |
| `retry_or_escalate` | Arista condicional | `verification` y `attempts` → siguiente nodo. |
| `human_review` | `interrupt()` | Pausa el grafo con el *diff* y las pruebas. Al reanudar, recibe `{"decision": "approve" \| "reject", "comment": ...}`. |
| `apply_contract` | Determinista | Escribe `contracts/<name>/v{N+1}.json`, actualiza `baseline.json` y añade el lote a `golden/`. **Único punto que escribe un contrato.** |
| `quarantine_report` / `escalate` | Determinista | Generan un informe de cierre. `escalate` también puede pausar con `interrupt()` para que una persona decida. |

### Aristas condicionales (`graph/routing.py`, funciones puras)

```python
"""Conditional edges: pure functions of the state, unit-tested without LangGraph."""

from typing import Literal

from graph.state import SentinelAuditState


def after_profile(state: SentinelAuditState) -> Literal["clean", "issues"]:
    """Skip the LLM entirely when the batch satisfies the contract."""
    return "clean" if state["drift_report"].is_clean() else "issues"


def after_diagnosis(state: SentinelAuditState) -> Literal["noisy", "verify", "retry", "escalate"]:
    """Route on the classification; LLM failures consume an attempt."""
    diagnosis = state.get("diagnosis")
    if diagnosis is None:  # parse error / refusal recorded in state["errors"]
        return "retry" if state["attempts"] <= state["max_retries"] else "escalate"
    if diagnosis.classification == "noisy_data":
        return "noisy"  # data problem: do NOT relax the contract
    if diagnosis.proposal is None:
        # benign/breaking without a patch is incomplete: retry with feedback or escalate
        return "retry" if state["attempts"] <= state["max_retries"] else "escalate"
    return "verify"


def retry_or_escalate(state: SentinelAuditState) -> Literal["approve_gate", "retry", "escalate"]:
    """Bounded retry loop around diagnose -> verify."""
    if state["verification"].passed:
        return "approve_gate"
    if state["attempts"] <= state["max_retries"]:
        return "retry"
    return "escalate"
```

### Cableado (`graph/build.py`)

```python
"""Build and compile the audit graph."""

from langgraph.graph import END, START, StateGraph

from graph import nodes, routing
from graph.state import SentinelAuditState


def build_graph(checkpointer, diagnoser):
    """
    Wire the audit graph.

    Args:
        checkpointer: Required for interrupt(); InMemorySaver in tests,
            a durable saver (e.g. SQLite) for the CLI.
        diagnoser: agent.diagnoser.Diagnoser implementation (real LLM or fake).
    """
    g = StateGraph(SentinelAuditState)

    g.add_node("profile_and_validate", nodes.profile_and_validate)
    g.add_node("analyze_drift", nodes.analyze_drift)
    g.add_node("diagnose_and_propose", nodes.make_diagnose_node(diagnoser))
    g.add_node("verify_proposal", nodes.verify_proposal)
    g.add_node("human_review", nodes.human_review)
    g.add_node("apply_contract", nodes.apply_contract)
    g.add_node("quarantine_report", nodes.quarantine_report)
    g.add_node("escalate", nodes.escalate)

    g.add_edge(START, "profile_and_validate")
    g.add_conditional_edges(
        "profile_and_validate", routing.after_profile,
        {"clean": END, "issues": "analyze_drift"},
    )
    g.add_edge("analyze_drift", "diagnose_and_propose")
    g.add_conditional_edges(
        "diagnose_and_propose", routing.after_diagnosis,
        {"noisy": "quarantine_report", "verify": "verify_proposal",
         "retry": "diagnose_and_propose", "escalate": "escalate"},
    )
    g.add_conditional_edges(
        "verify_proposal", routing.retry_or_escalate,
        {"approve_gate": "human_review", "retry": "diagnose_and_propose",
         "escalate": "escalate"},
    )
    g.add_conditional_edges(
        "human_review", lambda s: s["status"],
        {"approved": "apply_contract", "rejected": END},
    )
    g.add_edge("apply_contract", END)
    g.add_edge("quarantine_report", END)
    g.add_edge("escalate", END)

    return g.compile(checkpointer=checkpointer)
```

### *Human-in-the-loop*

```python
from langgraph.types import interrupt


def human_review(state: SentinelAuditState) -> dict:
    """
    Pause before any contract change is published.

    LangGraph re-runs this node from the top on resume, so it must have no side
    effects before interrupt(): it only builds the review payload.
    """
    decision = interrupt({
        "contract": state["contract_name"],
        "base_version": state["contract_version"],
        "classification": state["diagnosis"].classification,
        "severity": state["diagnosis"].severity,
        "rationale": state["diagnosis"].rationale,
        "ops": [op.model_dump() for op in state["proposal"].ops],
        "checks": state["verification"].checks,
    })
    approved = decision.get("decision") == "approve"
    return {"review": decision, "status": "approved" if approved else "rejected"}
```

Para reanudar, el CLI llama a
`graph.invoke(Command(resume={"decision": "approve"}), {"configurable": {"thread_id": run_id}})`
con el mismo `thread_id` de la ejecución. El *payload* pendiente aparece en `result["__interrupt__"]`.

---

## 7. Nodo LLM (`agent/`)

### Esquema de salida (`agent/schemas.py`)

```python
"""Structured output the LLM must return. Validated by Pydantic before use."""

from typing import Literal

from pydantic import BaseModel, Field

from auditor.models import ContractPatch


class Diagnosis(BaseModel):
    classification: Literal["benign_drift", "breaking_change", "noisy_data"]
    severity: Literal["low", "medium", "high", "critical"]
    rationale: str = Field(max_length=1200)
    affected_paths: list[str] = Field(max_length=20)
    # None for noisy_data (fix the data, not the contract)
    proposal: ContractPatch | None = None
    confidence: float = Field(ge=0, le=1)
```

### Implementación (`agent/diagnoser.py`)

```python
"""LLM diagnoser behind a small protocol so the graph is testable without a model."""

from typing import Protocol

from agent.prompts import SYSTEM_PROMPT, render_user_prompt
from agent.schemas import Diagnosis


class Diagnoser(Protocol):
    def diagnose(self, llm_context: str, contract_summary: str,
                 previous_failure: str | None) -> Diagnosis: ...


class AnthropicDiagnoser:
    """LangChain ChatAnthropic + native structured output."""

    def __init__(self, model: str = "claude-opus-5-5"):
        from langchain_anthropic import ChatAnthropic  # lazy: optional 'audit' extra

        llm = ChatAnthropic(model=model, max_tokens=8000)
        # method="json_schema": uses Claude's dedicated structured-output feature.
        # The default "function_calling" relies on forced tool use, which
        # claude-opus-5-5 does not support (LangChain then cannot force the call
        # and may raise OutputParserException).
        self._chain = llm.with_structured_output(
            Diagnosis, method="json_schema", include_raw=True
        )

    def diagnose(self, llm_context, contract_summary, previous_failure=None) -> Diagnosis:
        result = self._chain.invoke([
            ("system", SYSTEM_PROMPT),
            ("user", render_user_prompt(llm_context, contract_summary, previous_failure)),
        ])
        if result.get("parsing_error") or result.get("parsed") is None:
            raise ValueError(f"Unusable diagnosis: {result.get('parsing_error')}")
        return result["parsed"]
```

**Puntos de configuración que conviene conocer:**
- **Modelo por defecto:** `claude-opus-5-5`. En este modelo el *thinking* siempre está activo y no se puede desactivar; la profundidad se controla con `effort`, que por defecto es `medium`.
  - `ChatAnthropic` expone campos `thinking` y `effort`, pero la referencia no detalla cómo se usan: hay que confirmarlo en la versión instalada.
  - Para clasificar drift, `medium` debería bastar. Subir el nivel solo si un conjunto de evaluación lo justifica.
- **Muestreo:** no fijar `temperature`. La API la rechaza en los modelos actuales.
- **Errores de la llamada:** el nodo captura cualquier excepción (rechazo, error de parseo, red), la añade a `state["errors"]`, deja `diagnosis=None` y consume un intento. La arista `after_diagnosis` decide si reintenta o escala.
- **Retroalimentación al reintentar:** `previous_failure` es el `failure_summary` compacto de la verificación anterior. Por ejemplo: "pytest OK; replay golden/2024-11: 3% registros fallan en users[].age (relax_bounds no cubre valores negativos)".

### Contexto para el LLM (`analyze_drift`)

Lo que se le pasa al modelo, en orden: contrato resumido (campos, tipos, requerido) →
tabla de drift (los N primeros por impacto) → violaciones de reglas → volumen → política de
operaciones permitidas → instrucciones de salida.

Reglas que aplica el código, no el prompt:
- **Muestras:** como máximo 5 valores por campo, de 80 caracteres cada uno.
- **PII:** emails enmascarados (`j***@example.com`), y tokens o UUIDs sustituidos por un hash corto.
- **Tamaño:** límite de tamaño del contexto, porque el estado no debe crecer con el lote.
- **Lote crudo:** nunca se incluye. El modelo trabaja con estadísticas y muestras redactadas.

---

## 8. `verify_proposal`: qué significa "verificado"

Todos los pasos son deterministas y ocurren en un directorio temporal aislado.

1. **El parche se aplica:** `auditor/patching.apply(contract, patch)` es puro. Si una ruta no existe o un tipo no se puede ampliar, devuelve un `PatchError`.
2. **Política por clasificación:**
   - `benign_drift`: puede usar `make_optional`, `add_field`, `add_enum_values`, `widen_type` (solo para ampliar) y `relax_bounds`, con límites.
   - `breaking_change`: el parche **no** puede relajar un campo requerido de forma silenciosa. Siempre requiere revisión humana, aunque pase la verificación, y su `severity` mínima es `high`.
   - `noisy_data`: no admite parches de contrato, solo `add_rule` para la cuarentena.
3. **Regenerar:** `ModelsGenerator` y `TestsGenerator` sobre el contrato parcheado, y luego `pytest` en un subproceso con *timeout*. Es el mismo mecanismo que `tests/integration/test_end_to_end.py`.
4. ***Replay*:**
   - **Lote actual:** la tasa de registros inválidos baja por debajo de un umbral configurable, por ejemplo 0,5%.
   - **Compatibilidad hacia atrás:** **todos** los lotes de `golden/` siguen validando. Así se detecta un parche que "arregla" el lote nuevo pero rompe consumidores previos.
5. **Resultado:** un `VerificationResult(passed, checks, failure_summary)`.

---

## 9. Persistencia y versionado

- **Contratos inmutables:** `contracts/<name>/vN.json`. `apply_contract` escribe `vN+1` y nunca sobrescribe. El *diff* entre versiones sale del propio `ContractPatch`, que se guarda junto a la versión.
- **Checkpointer:**
  - `InMemorySaver` en los tests.
  - SQLite en el CLI, con el paquete `langgraph-checkpoint-sqlite`, para poder hacer `resume` días después.
  - Cada lote auditado tiene su propio `thread_id`.
- **Lotes *golden*:** son pequeños, de unos 200 registros como máximo cada uno. Se versionan en git y alimentan el *replay* de compatibilidad.

---

## 10. CLI

Para no romper los *flags* de `auto_sentinel.py`, el auditor tiene su propio punto de entrada:

```
python -m graph.cli audit  --contract users_api --batch data/users_2026-12-05.jsonl [--max-retries 2]
python -m graph.cli status --run <thread_id>
python -m graph.cli resume --run <thread_id> --decision approve|reject [--comment "..."]
python -m graph.cli init   --contract users_api --from-spec specs/users.yaml   # reuses parsers/
```

---

## 11. Estrategia de tests

| Nivel | Qué | Sin red / sin LLM |
|---|---|---|
| `tests/auditor/` | Perfilado, drift (cada `DriftKind`), reglas, parches (aplicación y política), redacción de PII, sandbox | Sí |
| `tests/graph/test_routing.py` | Las funciones de `routing.py` con estados construidos a mano | Sí |
| `tests/graph/test_paths.py` | El grafo completo con un `FakeDiagnoser` y `InMemorySaver`, con un test por camino: limpio, *noisy* → cuarentena, *benign* → verificación OK → `interrupt` → aprobación → `apply`, verificación fallida → reintento → OK, intentos agotados → escalado, y error del LLM → reintento | Sí |
| `tests/graph/test_live_llm.py` | Una llamada real con un `DriftReport` fijo, marcada `@pytest.mark.llm` y omitida si no hay credenciales | No |

Para que el LLM sea fiable no basta con tests unitarios. Hace falta un pequeño **conjunto de
evaluación** (unos 30 `DriftReport` etiquetados a mano con su clasificación esperada) para medir
la exactitud de la clasificación antes de cambiar de modelo, de `effort` o de prompt.

---

## 12. Plan de implementación por incrementos

Cada paso es un PR pequeño, que se puede probar por separado y que no rompe `auto_sentinel.py`.

0. ✅ **Hecho:** requisitos pendientes de la Fase 1:
   - **A4:** las cotas inferidas (`le=valor+1000`, `max_length`) deben dejar de formar parte del contrato. Basta con que pasen a la línea base de perfilado. Si no, el auditor detectará "drift" en datos válidos.
   - **`nullable` en `FieldSchema`** (sección 4).
   - **A3 (GraphQL):** las listas de objetos se generan como `List[str]`.
   - **M8:** los 8 tests desfasados.
1. ✅ **Hecho:** `auditor/models.py`, `contracts.py`, `runtime_models.py`, `loaders.py` y `validation.py`: validar un lote contra un contrato versionado.
   - `auditor/models.py` contiene por ahora solo `ValidationSummary` y `ErrorGroup`. Los modelos de drift, parches y verificación de la sección 4 llegarán con los pasos 2 y 4.
   - `loaders.py` usa solo la biblioteca estándar (JSON, JSONL y CSV). pandas y DuckDB se incorporan en el paso 2, para el perfilado.
   - Los nuevos campos (claves que no están en el contrato) no son errores de validación: los detectará el drift del paso 2.
2. ✅ **Hecho:** `profiling.py`, `drift.py`, `redaction.py` y `audit.py` (`audit_batch` / `audit_records`), más la línea base en `ContractStore` (`save_baseline` / `load_baseline`). Diferencias con el diseño original:
   - **Perfilado en Python puro, sin DuckDB ni pandas.** Los lotes ya están en memoria como JSON anidado, y DuckDB obligaría a aplanarlos primero. Puede añadirse más adelante para CSV o Parquet grandes, detrás de la misma interfaz `profile_records`.
   - **El drift se calcula sobre el perfil**, que ya contiene la estructura observada. De la inferencia JSON se reutiliza la detección de formatos (`detect_string_pattern`); `_infer_model_from_samples` queda para proponer el tipo de los campos nuevos en el paso 4.
   - **No hay `RANGE_VIOLATION` en el drift:** la validación ya da el recuento exacto (`greater_than_equal`, etc.).
   - **Dos medidas para reducir ruido:** los IDs secuenciales no generan "desplazamiento de mediana", y los strings coercibles (típicos de CSV) no cuentan como cambio de tipo.
   - **Los perfiles solo guardan valores redactados**, así que `baseline.json` se puede versionar sin datos personales.
3. ✅ **Hecho:** `rules.py`, con un vocabulario cerrado de reglas validadas con Pydantic: `not_null`, `range`, `allowed_values`, `regex`, `length`, `unique` (también compuesta), `compare` (entre campos hermanos), `freshness` y `row_count`. Diferencias con el diseño original:
   - **Sin SQL ni `eval`**, para que el LLM pueda proponer reglas (`add_rule`) que se validan antes de usarse.
   - **Las reglas se versionan con el contrato:** van en el mismo `vN.json` (`ContractStore.save(..., rules=...)` y `load_rules`), en vez de en un `rules.yaml` aparte que se pudiera cambiar sin dejar rastro. Ese YAML sigue siendo el formato para escribirlas (`load_rules_file`, leído con `safe_load`).
   - **Los valores nulos o ausentes no se evalúan** (la presencia es asunto del contrato), y `max_failing_ratio` permite tolerar un porcentaje de fallos.
   - **Una regla que apunta a un campo que no existe en el contrato hace fallar la auditoría de inmediato.** Así no hay reglas que no comprueban nada en silencio.
   - **`DriftReport.rule_violations`** cuenta para `is_clean()`, con los errores ordenados antes que los avisos.
4. ✅ **Hecho:** `patching.py`, `sandbox.py` (`verify_patch` / `verify_patch_in_store`), lotes *golden* en `ContractStore` (`add_golden` / `list_golden`) y los modelos `PatchOp`, `ContractPatch` y `VerificationResult`. Diferencias con el diseño original:
   - **Nueva operación `make_nullable`**, que separa "puede faltar" de "puede ser null" igual que en el paso 0. Los campos que añade `add_field` empiezan permisivos (opcionales y nullable).
   - **`relax_bounds` solo afloja cotas que ya existen.** Añadir una cota donde no la había endurecería el contrato, así que se rechaza.
   - **Verificación en 7 comprobaciones:** `base_version`, `policy` y `patch_applies` cortan la verificación si fallan; luego `models_import`, `current_batch`, `golden_batches` y `generated_tests`.
   - **`current_batch` en `noisy_data`:** comprueba lo contrario que en los demás casos. Exige que las reglas nuevas **detecten** el lote problemático; si no lo hacen, la cuarentena no serviría de nada.
   - **El *replay* de lotes *golden* excluye las reglas `freshness` y `row_count`**: dependen de la fecha actual y del tamaño del lote, así que fallarían siempre con datos antiguos.
   - **Los lotes *golden* guardan registros sin redactar**, porque tienen que poder reproducirse. Conviene tratar `golden/` como un directorio sensible, y usar muestras sintéticas o aprobadas.
   - **Los contratos GraphQL** omiten `generated_tests`: la suite de tests generada es para REST.
5. ✅ **Hecho:** `graph/` (`state`, `routing`, `nodes`, `build` con `start_audit` / `resume_audit`) y `agent/` sin LLM (`Diagnosis`, `DiagnosisRequest`, el protocolo `Diagnoser` y `render_context`). Probado con un `FakeDiagnoser` en todos los caminos. Usa LangGraph 1.2 (extra `audit`). El código de las secciones 5 y 6 es el boceto inicial; el comportamiento real difiere así:
   - **El estado guarda diccionarios JSON**, no objetos Pydantic, y cada nodo los vuelve a validar. El checkpoint se puede leer a mano y no depende de cómo serialice LangGraph los tipos propios.
   - **El LLM devuelve `Diagnosis.ops`**, no un `ContractPatch`: es el grafo quien fija `base_version` y `record_model`, para que el modelo no pueda dirigir un parche a otro contrato.
   - **Nodo `accept_batch` en el camino limpio:** un lote limpio pasa a ser la nueva línea base sin llamar al LLM.
   - **`noisy_data` con una regla `add_rule`** pasa por verificación y revisión humana. Sin propuesta, va a `quarantine_report`. Un lote `noisy_data` nunca se guarda como lote *golden*.
   - **`escalate` termina con `status=escalated`**, sin `interrupt`.
   - **`apply_contract` vuelve a comprobar `base_version`:** si otra persona publicó una versión mientras el lote esperaba revisión, escala en lugar de escribir encima.
   - **El reintento recibe como contexto** el `failure_summary` de la verificación o el error del intento anterior.
   - **Un `breaking_change` sube como mínimo a severidad `high`.**
   - **Solo dos nodos escriben en el almacén:** `accept_batch` y `apply_contract`.
6. ✅ **Hecho (falta la evaluación en vivo):** `agent/anthropic_diagnoser.py` (`claude-opus-5-5`, `effort=medium`, *fallbacks* del servidor), `agent/prompts.py`, `agent/llm_schema.py` y `agent/evals/` (30 casos etiquetados más el ejecutor). Diferencias con el diseño original:
   - **Esquema específico para el LLM (`DiagnosisOutput`):** las salidas estructuradas de Claude exigen objetos cerrados, y el `transform_schema` del SDK convierte `rule: dict[str, Any]` en un objeto **vacío**. Por eso la regla viaja como `rule_json` (texto) y `to_diagnosis` la valida contra `Diagnosis`.
   - **Petición verificada sin red:** `effort` en `output_config`, *thinking* adaptativo, `fallbacks: "default"` con la beta `server-side-fallback-2026-07-01` y sin `temperature`.
   - **Cambio de enrutado:** un `benign_drift` sin operaciones sobre un lote válido va al nodo nuevo `acknowledge`, que guarda la línea base sin cambiar el contrato. Un `breaking_change` sin operaciones escala directamente, sin gastar reintentos.
   - **Corrección del drift del paso 2:** solo se comparan mezclas de categorías en campos realmente categóricos, con valores repetidos (distintos ≤ 50% de las observaciones). Las marcas de tiempo daban falsos positivos en todos los lotes.
   - **Evaluación** (`python -m agent.evals.run`): sin `--live` hace una autocomprobación sin coste. Métricas: `accuracy`, `unsafe_rate` (clasificar como benigno un caso ruidoso o rompedor), `error_rate` y `verified_rate`. El sandbox comprueba que un parche sea **seguro**, no que sea **relevante**; la relevancia la juzga el revisor.
   - **La evaluación con `--live` todavía no se ha ejecutado:** necesita credenciales y tiene coste.
7. ✅ **Hecho:** `graph/cli.py` (`init`, `set-rules`, `report`, `audit`, `status`, `resume`, `runs` y `contracts`), con checkpoints SQLite en `<contracts>/.audit_runs.sqlite` (ignorado por git) y el comando instalable `datasentinel-audit`. Diferencias con el diseño original:
   - **Nuevo comando `report`:** es una puerta determinista sin LLM ni estado, pensada para CI. Devuelve 0 si el lote está limpio y 3 si hay incidencias.
   - **Códigos de salida por estado:** 0 OK, 1 error, 2 esperando revisión, 3 en cuarentena, 4 rechazado, 5 escalado.
   - **Comprobado entre procesos:** un proceso aparte lee una ejecución pausada y la reanuda.
   - **`status` y `resume` nunca llaman al LLM:** usan un diagnosticador que falla si alguien lo invoca.
   - **El diagnosticador se puede inyectar** (`main(argv, diagnoser_factory=...)`), para tests o para usar otros proveedores.

---

## 13. Riesgos y decisiones abiertas

| Riesgo | Mitigación |
|---|---|
| El LLM relaja el contrato para que el lote pase y oculta un problema real | Política por clasificación, *replay* de lotes *golden*, revisión humana obligatoria y vocabulario cerrado de `PatchOp`. |
| Fuga de datos sensibles al LLM | Redacción en código, muestras limitadas y nunca el lote crudo. |
| El estado del checkpoint crece con lotes grandes | El lote se referencia por URI y solo resúmenes acotados entran en el estado. |
| Coste y latencia del LLM | El camino rápido `clean` no llama al LLM y los reintentos están acotados por `max_retries`. |
| No determinismo de la clasificación | Conjunto de evaluación y puntuación de `confidence`. Con confianza baja, se escala directamente. |
| Contratos de OpenAPI frente a contratos inferidos | Las cotas de la inferencia son pistas de perfilado, no restricciones (requisito A4). |
