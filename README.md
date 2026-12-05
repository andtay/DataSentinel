# 🛡️ DataSentinel

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Tests](https://img.shields.io/badge/tests-590%20passed-brightgreen.svg)](#-testing)
[![Coverage](https://img.shields.io/badge/coverage-90%25-brightgreen.svg)](#-testing)

**DataSentinel turns API specifications and data samples into executable data contracts, then audits
real data batches against them.**

It has two parts:

1. **Generator** (stable, CLI): from an OpenAPI/Swagger spec, a GraphQL endpoint or a JSON sample,
   it generates Pydantic V2 models, an async validation client, a pytest suite, a FastAPI service,
   a data dictionary and a Dockerfile.
2. **Data-contract auditor** (CLI + Python API): it validates real batches (JSON, JSONL, CSV)
   against versioned contracts, detects schema drift and distribution changes, checks business rules,
   and runs a LangGraph workflow that diagnoses incidents, verifies proposed contract changes in a
   sandbox and asks a human before publishing anything.

---

## 🎯 Why

Data teams spend a lot of time on "data plumbing": reading API docs, hand-writing models, and finding
out (usually in production) that an upstream API changed. DataSentinel aims to:

- **remove the boilerplate**: contracts, validators and tests are generated, not hand-written;
- **catch drift early**: every batch is compared with its contract and with the last accepted batch;
- **keep changes safe**: contract updates are small, structured operations that are verified against
  past data and approved by a person.

The design rule is strict: **everything that can be decided exactly is deterministic** (Python,
Pydantic). An LLM is only used to *interpret* a compact, redacted summary and *propose* changes,
never to apply them.

---

## ✅ Current status

| Area | Status |
|---|---|
| OpenAPI 3.x / Swagger 2.0 parsing (`$ref`, nested/inline objects, list responses, `nullable`) | ✅ Works |
| JSON sample inference (multi-sample, aliases, formats, required vs nullable) | ✅ Works |
| GraphQL introspection (lists of objects, aliases in selection sets) | ✅ Works (generated REST test suite not applicable) |
| Generated code: models, validators, tests, FastAPI app, docs, Dockerfile | ✅ Generated suites pass end to end |
| Auth for fetching specs: `api-key`, `bearer` | ✅ Works · `oauth2`/`basic` not wired yet |
| Auditor: versioned contracts, batch validation, profiling, drift, redaction | ✅ Works (Python API) |
| Auditor: business rules, contract patches, sandbox verification | ✅ Works (Python API) |
| Auditor: LangGraph workflow with human-in-the-loop | ✅ Works |
| Auditor: LLM diagnoser (LangChain + Claude) + 30-case evaluation set | ✅ Implemented · live evaluation pending |
| Auditor: CLI and durable (SQLite) checkpoints, resumable across processes | ✅ Works |

---

## 📦 Installation

```bash
git clone <repository-url>
cd DataSentinel

python -m venv venv
source venv/bin/activate            # Windows: venv\Scripts\activate

pip install -r requirements.txt     # generator, auditor, LangGraph and dev/test tools
```

The auditor core (`auditor/`) needs no extra dependencies; only the workflow in `graph/` needs
`langgraph` (declared as the optional `audit` extra in `pyproject.toml`).

```bash
python auto_sentinel.py --version   # DataSentinel 1.0.0
```

---

## 🚀 Part 1 — Generator (CLI)

```bash
# OpenAPI / Swagger (.yaml, .yml, .json)
python auto_sentinel.py --api ./specs/openapi.yaml --output ./my-validator

# JSON sample: a local file or a REST endpoint returning JSON
python auto_sentinel.py --api ./examples/json/user_sample.json --output ./users-validator
python auto_sentinel.py --api https://jsonplaceholder.typicode.com/users --output ./users-validator

# GraphQL (introspection)
python auto_sentinel.py --api https://rickandmortyapi.com/graphql --format graphql --output ./gql-validator
```

**Format auto-detection:** `.yaml`/`.yml` → OpenAPI; `.json` → OpenAPI only if the document has an
`openapi`/`swagger` key, otherwise a JSON sample; URLs containing `graphql` → GraphQL; URLs containing
`swagger`/`openapi` → OpenAPI; anything else → JSON sample. Use `--format` to force it.

### Generated project

| File | Content |
|---|---|
| `models.py` | Pydantic V2 models with aliases for the API's original keys (`createdAt` ↔ `created_at`), nested models, `Optional` for missing/nullable fields |
| `validators.py` | Async `APIValidator` (httpx): fetches each endpoint, validates (including list responses), logs key-level drift, retries 5xx/408/429 only |
| `test_api.py`, `pytest.ini`, `requirements-test.txt` | pytest suite with polyfactory factories and pytest-httpx mocks |
| `app.py` | FastAPI service exposing validation endpoints |
| `data_dict.md` | Data dictionary |
| `Dockerfile`, `.dockerignore`, `requirements.txt`, `exceptions.py`, `retry_handler.py` | Self-contained runtime |

```bash
cd my-validator
pip install -r requirements-test.txt
pytest                         # generated suite
uvicorn app:app --reload       # http://localhost:8000/docs
```

### CLI options

| Option | Description |
|---|---|
| `--api` | Spec file, sample file or URL (required) |
| `--output`, `-o` | Output directory (default `./generated`) |
| `--format`, `-f` | `openapi`, `json` or `graphql` |
| `--auth-type` | `none` (default), `api-key`, `bearer` (`oauth2`/`basic` are rejected for now) |
| `--auth-token`, `--auth-header` | Token/API key and custom header (default `X-API-Key`) |
| `--skip-models`, `--skip-validators`, `--skip-tests`, `--skip-app`, `--skip-docs`, `--skip-docker` | Skip artifacts |
| `--dry-run` | Show what would be generated |
| `--verbose`, `--log-file` | Logging (set `LOG_FORMAT=text` for human-readable console logs) |

---

## 🔎 Part 2 — Data-contract auditor

### CLI

```bash
# Create a contract from a spec, sample or endpoint (+ rules, + a golden batch / baseline)
python -m graph.cli init orders --from specs/orders.yaml --rules rules.yaml --golden day1.json

# Deterministic gate, no LLM: exit 0 if clean, 3 if issues
python -m graph.cli report orders batch.json

# Full workflow with the Claude diagnoser (needs `ant auth login` or ANTHROPIC_API_KEY)
python -m graph.cli audit orders batch.json          # exit 2 = waiting for review
python -m graph.cli status <run-id>                  # what was found and what is proposed
python -m graph.cli resume <run-id> --decision approve --comment "LGTM"

python -m graph.cli runs        # checkpointed runs
python -m graph.cli contracts   # versions, rules, golden batches, baseline
python -m graph.cli set-rules orders rules.yaml     # new contract version with these rules
```

- **Run state:** each run is checkpointed in SQLite (`contracts/.audit_runs.sqlite`, git-ignored), so a
  run paused for review can be resumed later from another process.
- **Output:** add `--json` for machine-readable output.
- **Exit codes:** `0` OK (clean, acknowledged or applied), `1` error, `2` awaiting approval,
  `3` quarantined (or `report` found issues), `4` rejected, `5` escalated.

### Python API

### Concepts

- **Contract**: the `APISchema` produced by the parsers, stored as immutable versions in
  `contracts/<name>/vN.json`. **Business rules** are stored in the same version, so changing a rule is
  a new version too.
- **Baseline**: redacted statistical profile of the last accepted batch, used to detect distribution
  changes.
- **Golden batches**: small accepted batches (raw, max 200 records) replayed to guarantee backward
  compatibility. Treat `golden/` as sensitive data.

### Audit a batch

```python
import asyncio

from auditor import ContractStore, audit_batch, parse_rules
from parsers.json_inference_parser import JSONInferenceParser

# 1. Create a contract from a sample (or from an OpenAPI spec with OpenAPIParser)
api = asyncio.run(JSONInferenceParser("examples/json/product_sample.json").parse())

store = ContractStore("contracts")
rules = parse_rules([
    {"id": "positive_price", "type": "range", "field": "price", "min": 0},
    {"id": "unique_sku", "type": "unique", "fields": ["sku"]},
])
version = store.save("products", api, note="inferred from sample", rules=rules)

# 2. Audit a batch: validation + profile + drift + rules
report, profile = audit_batch(
    store, "products", "examples/json/product_sample.json",
    record_path="products", model_name="ProductsItem",
)
print(report.is_clean())                      # True
store.save_baseline("products", profile, version)  # accept it as the baseline
for drift in report.field_drifts:
    print(drift.kind.value, drift.path, drift.affected_ratio, drift.sample_values)
```

A `DriftReport` contains:

- **Validation summary**: invalid records and error groups by payload path, e.g. `lines[].qty int_parsing`.
- **Field drifts**:
  - **contract vs batch**: `new_field`, `missing_field`, `type_change`, `nullability_change`,
    `format_change`, `enum_new_value`;
  - **baseline vs batch**: `distribution_shift` (presence, null rate, median, category mix) and
    `volume_change`.
- **Rule violations**: `not_null`, `range`, `allowed_values`, `regex`, `length`, `unique`, `compare`,
  `freshness`, `row_count`. Rules are written in YAML and loaded with `load_rules_file`.

Sample values are always **redacted**: emails keep only the domain, and UUIDs, tokens and long digit
runs are replaced by hashes.

### Propose and verify a contract change

Contract changes are a closed set of operations (`make_optional`, `make_nullable`, `add_field`,
`widen_type`, `add_enum_values`, `relax_bounds`, `drop_format`, `add_rule`). Narrowing is rejected.
`verify_patch_in_store` runs these checks:

1. **base version**: the patch targets the latest contract version;
2. **policy**: the operations are allowed for the diagnosis (e.g. `noisy_data` may only add rules);
3. **the patch applies**: every operation applies cleanly to the contract;
4. **models import**: the patched contract's Pydantic models generate and import;
5. **current batch**: the batch that triggered the incident now validates;
6. **golden batches**: every past accepted batch still validates (backward compatibility);
7. **generated tests**: the regenerated pytest suite passes, in a subprocess.

### Run the LangGraph workflow

```mermaid
flowchart LR
    A[profile_and_validate] -->|clean| B[accept_batch]
    A -->|issues| C[analyze_drift] --> D[diagnose_and_propose]
    D -->|proposal| E[verify_proposal]
    D -->|noisy, no proposal| Q[quarantine]
    E -->|passed| H[human_review<br/>interrupt]
    E -->|failed| D
    D -->|retries exhausted| X[escalate]
    H -->|approve| P[apply_contract → vN+1]
```

```python
from agent import Diagnosis, DiagnosisRequest
from auditor import ContractStore
from graph import AuditDeps, build_graph, resume_audit, start_audit


class MyDiagnoser:
    """Any object with diagnose(request) -> Diagnosis (or use AnthropicDiagnoser below)."""

    def diagnose(self, request: DiagnosisRequest) -> Diagnosis:
        # request.context is a compact, redacted summary of the drift report
        return Diagnosis(
            classification="benign_drift",
            severity="medium",
            rationale="Upstream added an optional field.",
            ops=[{"op": "add_field", "path": "warranty", "field_type": "string",
                  "reason": "new optional attribute"}],
            confidence=0.8,
        )


graph = build_graph(AuditDeps(store=ContractStore("contracts"), diagnoser=MyDiagnoser()))
state = start_audit(graph, "products", "batch.json",
                    record_path="products", model_name="ProductsItem")

print(state["status"])          # "clean", "quarantined", "escalated" or "awaiting_approval"
if state["pending_review"]:     # verified proposal waiting for a human
    print(state["pending_review"]["ops"], state["pending_review"]["checks"])
    final = resume_audit(graph, state["thread_id"], "approve", comment="OK")
    print(final["status"], final["new_contract_version"])   # applied 2
```

To let Claude diagnose instead (needs `ant auth login` or `ANTHROPIC_API_KEY`):

```python
from agent.anthropic_diagnoser import AnthropicDiagnoser

graph = build_graph(AuditDeps(store=ContractStore("contracts"),
                              diagnoser=AnthropicDiagnoser()))  # claude-opus-5-5, effort=medium
```

Measure the diagnoser on the labelled cases before relying on it:

```bash
python -m agent.evals.run                      # offline self-check of the harness (free)
python -m agent.evals.run --show benign_volume_up   # inspect what the model sees
python -m agent.evals.run --live --effort medium --out results.json   # 30 API calls (costs money)
```

How the workflow behaves:

- **Retries:** bounded by `max_retries`. Each new attempt receives the reason the previous one failed
  verification.
- **No proposal:** benign drift on a valid batch (e.g. only volume changed) is *acknowledged*: the batch
  becomes the new baseline. A breaking change without a proposal escalates straight to a human.
- **Few writers:** only `accept_batch`, `acknowledge` and `apply_contract` write to the store.
- **Conflicts:** applying re-checks the contract version, so a change published by someone else in
  the meantime is never overwritten.

The full design is in [docs/phase2_auditor_design.md](docs/phase2_auditor_design.md).

---

## 🏗️ Project structure

```
DataSentinel/
├── auto_sentinel.py      # Generator CLI
├── config/               # Settings (pydantic-settings) and Loguru logging
├── core/                 # Exceptions, retry handler, auth, HTTP provider
├── parsers/              # OpenAPI, GraphQL and JSON-inference parsers -> APISchema
├── schemas/              # APISchema / ModelSchema / FieldSchema (the contract model)
├── generators/           # Jinja2-based generators (models, validators, tests, app, docs, Docker)
├── templates/            # Jinja2 templates + runtime files copied into generated projects
├── auditor/              # Deterministic auditor: contracts, loaders, validation, profiling,
│                         #   drift, redaction, rules, patching, sandbox (no LLM imports)
├── agent/                # Diagnosis schema, LLM context, Claude diagnoser, evaluation set
├── graph/                # LangGraph state, routing, nodes and builder
├── tests/                # Unit, integration, end-to-end, auditor and graph tests
├── examples/             # Sample specs and JSON payloads
└── docs/                 # Guides and the Phase 2 design document
```

---

## 🧪 Testing

```bash
pytest                                   # 590 passed, 12 skipped; coverage gate 90%
pytest tests/integration/test_end_to_end.py   # parse -> generate -> run generated suites
pytest tests/auditor tests/graph tests/agent   # auditor, workflow and diagnoser (no network)
DATASENTINEL_LIVE_LLM=1 pytest -m llm    # opt-in: one real Claude call
```

The end-to-end tests run the generated test suites and validate every bundled sample against the
models generated from it.

Of the 12 skipped tests, 11 are legacy GraphQL integration tests: they mock an HTTP client the parser
no longer uses, and GraphQL is covered instead by an offline end-to-end test. The 12th is the opt-in
live LLM test.

---

## ⚠️ Known limitations

- **GraphQL:** the generated REST test suite (`test_api.py`) does not apply.
- **GraphQL nullability:** output fields are optional in the models, because presence depends on the
  query's selection set. Non-nullability is kept as contract metadata only.
- **Auth:** `--auth-type oauth2` and `basic` are not wired to the CLI yet.
- **`generated/` folder:** the Rick & Morty output committed there predates the current generator.
  Regenerate it before using it.
- **Profiling at scale:** profiling runs in pure Python on in-memory batches; very large CSV/Parquet
  files are not optimized yet.
- **Older guides:** the guides in `docs/` (other than the Phase 2 design) were written before the
  Phase 1 fixes and may be partly outdated.

---

## 🗺️ Future improvements

**Next (auditor roadmap):**

1. **Live evaluation of the LLM diagnoser.**
   - Run `python -m agent.evals.run --live` and record accuracy and unsafe rate as the baseline.
   - Tune the prompt or the effort only against that measurement.
2. **Notifications.** Post the review payload of paused runs to Slack, e-mail or a ticket, with
   approve and reject links that call `resume`.

**Later:**

- Rewrite the skipped GraphQL integration tests, and add a GraphQL-aware generated test suite.
- Wire `oauth2` and `basic` auth into the CLI.
- Optional DuckDB backend behind `profile_records` for large CSV/Parquet batches.
- Low-confidence diagnoses escalate automatically; more distribution tests (e.g. PSI).
- Contract changelogs rendered from the stored patches; data dictionary per contract version.
- CI pipeline (tests, coverage, lint) and a refreshed `generated/` example.
- Refresh the guides in `docs/` to match the current behavior.

---

## 📄 License

MIT — see [LICENSE](LICENSE).

## 👥 Team

- **Andrew Robert Taylor**: Lead Data Architect & AI Automation.
- **Vicente García Sánchez**: Reliability & Integration Engineer.

## 🙏 Acknowledgments

The project was first scaffolded with IBM Bob. It is built on Pydantic, FastAPI, HTTPX, Jinja2,
prance, pytest, polyfactory, Loguru and LangGraph.
