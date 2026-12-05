"""
Graph nodes: thin wrappers over the deterministic auditor and the diagnoser.

Only ``diagnose_and_propose`` calls the (possibly LLM-backed) diagnoser.
Only ``accept_batch``, ``acknowledge`` and ``apply_contract`` write to the store.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from langgraph.types import interrupt

from agent.context import render_context
from agent.diagnoser import Diagnoser
from agent.schemas import SEVERITY_ORDER, Diagnosis, DiagnosisRequest
from auditor.audit import audit_batch
from auditor.contracts import ContractStore
from auditor.loaders import load_records
from auditor.models import ContractPatch, DriftReport, DriftThresholds, VerificationResult
from auditor.patching import apply_patch
from auditor.profiling import profile_records
from auditor.sandbox import DEFAULT_MAX_ERROR_RATE, verify_patch_in_store
from graph.state import SentinelAuditState


@dataclass
class AuditDeps:
    """Dependencies injected into the nodes (not part of the checkpointed state)."""

    store: ContractStore
    diagnoser: Diagnoser
    max_error_rate: float = DEFAULT_MAX_ERROR_RATE
    run_generated_tests: bool = True
    thresholds: DriftThresholds | None = None
    now: Callable[[], datetime] | None = None   # reference time for freshness rules
    golden_on_apply: bool = True                # store accepted batches as golden


def _records(state: SentinelAuditState) -> list[Any]:
    """Re-read the batch (it is never kept in the state)."""
    return load_records(state["batch_path"], record_path=state.get("record_path"))


def _now(deps: AuditDeps) -> datetime | None:
    return deps.now() if deps.now else None


def make_nodes(deps: AuditDeps) -> dict[str, Callable[[SentinelAuditState], dict[str, Any]]]:
    """Build the node functions bound to their dependencies."""

    def profile_and_validate(state: SentinelAuditState) -> dict[str, Any]:
        """Deterministic audit: validation + profile + drift + rules."""
        report, _ = audit_batch(
            deps.store,
            state["contract_name"],
            state["batch_path"],
            model_name=state.get("model_name"),
            record_path=state.get("record_path"),
            thresholds=deps.thresholds,
            now=_now(deps),
        )
        return {
            "contract_version": report.contract_version,
            "drift_report": report.model_dump(mode="json"),
            "status": "clean" if report.is_clean() else "running",
            "attempts": state.get("attempts", 0),
        }

    def accept_batch(state: SentinelAuditState) -> dict[str, Any]:
        """Clean batch: it becomes the new baseline (no contract change)."""
        deps.store.save_baseline(
            state["contract_name"], profile_records(_records(state)), state["contract_version"]
        )
        return {"status": "clean"}

    def analyze_drift(state: SentinelAuditState) -> dict[str, Any]:
        """Deterministic, redacted, size-capped context for the diagnoser."""
        name, version = state["contract_name"], state["contract_version"]
        api_schema, _ = deps.store.load(name, version)
        report = DriftReport.model_validate(state["drift_report"])
        context = render_context(report, api_schema, deps.store.load_rules(name, version))
        return {"llm_context": context}

    def diagnose_and_propose(state: SentinelAuditState) -> dict[str, Any]:
        """The only agentic step: classify and propose patch operations."""
        attempt = state.get("attempts", 0) + 1
        previous = state.get("verification")
        if previous and not previous["passed"]:
            feedback = previous.get("failure_summary")
        elif state.get("errors"):
            feedback = f"Your previous answer could not be used: {state['errors'][-1]}"
        else:
            feedback = None

        try:
            diagnosis = deps.diagnoser.diagnose(DiagnosisRequest(
                context=state["llm_context"], attempt=attempt, previous_failure=feedback,
            ))
            diagnosis = Diagnosis.model_validate(diagnosis)  # also accepts dicts from fakes
        except Exception as e:  # noqa: BLE001 - any diagnoser failure costs one attempt
            message = f"attempt {attempt}: {type(e).__name__}: {e}"[:500]
            return {
                "attempts": attempt, "diagnosis": None, "proposal": None, "verification": None,
                "errors": [message], "history": [{"attempt": attempt, "error": message}],
            }

        # Policy: a breaking change is never less than high severity
        if (diagnosis.classification == "breaking_change"
                and SEVERITY_ORDER.index(diagnosis.severity) < SEVERITY_ORDER.index("high")):
            diagnosis = diagnosis.model_copy(update={"severity": "high"})

        proposal = None
        if diagnosis.ops:
            # The graph, not the LLM, decides which contract the patch targets
            proposal = ContractPatch(
                base_version=state["contract_version"],
                record_model=state["drift_report"]["record_model"],
                ops=diagnosis.ops,
            ).model_dump(mode="json")

        return {
            "attempts": attempt,
            "diagnosis": diagnosis.model_dump(mode="json"),
            "proposal": proposal,
            "verification": None,
        }

    def verify_proposal(state: SentinelAuditState) -> dict[str, Any]:
        """Deterministic sandbox verification of the proposal."""
        result: VerificationResult = verify_patch_in_store(
            deps.store,
            state["contract_name"],
            ContractPatch.model_validate(state["proposal"]),
            _records(state),
            classification=state["diagnosis"]["classification"],
            max_error_rate=deps.max_error_rate,
            run_tests=deps.run_generated_tests,
            now=_now(deps),
        )
        verification = result.model_dump(mode="json")
        return {
            "verification": verification,
            "status": "awaiting_approval" if result.passed else "running",
            "history": [{
                "attempt": state["attempts"],
                "diagnosis": state["diagnosis"],
                "verification": verification,
            }],
        }

    def human_review(state: SentinelAuditState) -> dict[str, Any]:
        """
        Pause before any contract change is published.

        LangGraph re-runs this node from the top when resumed, so nothing here
        may have side effects before interrupt(): it only builds the payload.
        """
        diagnosis, proposal = state["diagnosis"], state["proposal"]
        decision = interrupt({
            "contract": state["contract_name"],
            "base_version": proposal["base_version"],
            "classification": diagnosis["classification"],
            "severity": diagnosis["severity"],
            "confidence": diagnosis["confidence"],
            "rationale": diagnosis["rationale"],
            "ops": proposal["ops"],
            "checks": state["verification"]["checks"],
            "expected_resume": {"decision": "approve | reject", "comment": "optional"},
        })
        if not isinstance(decision, dict):
            decision = {"decision": str(decision)}
        approved = decision.get("decision") == "approve"  # anything else is a rejection
        return {"review": decision, "status": "approved" if approved else "rejected"}

    def apply_contract(state: SentinelAuditState) -> dict[str, Any]:
        """Write the approved patch as a new contract version (the only writer)."""
        name = state["contract_name"]
        patch = ContractPatch.model_validate(state["proposal"])
        latest = deps.store.latest_version(name)
        if latest != patch.base_version:
            message = f"apply conflict: patch targets v{patch.base_version}, latest is v{latest}"
            return {"status": "escalated", "errors": [message]}

        api_schema, _ = deps.store.load(name, latest)
        new_schema, new_rules = apply_patch(api_schema, deps.store.load_rules(name, latest), patch)
        diagnosis = state["diagnosis"]
        comment = (state.get("review") or {}).get("comment")
        note = f"{diagnosis['classification']}: {diagnosis['rationale'][:300]}"
        if comment:
            note += f" | reviewer: {comment[:200]}"
        new_version = deps.store.save(name, new_schema, note=note, rules=new_rules)

        records = _records(state)
        deps.store.save_baseline(name, profile_records(records), new_version)
        # Bad data must never become a backward-compatibility reference
        if deps.golden_on_apply and diagnosis["classification"] != "noisy_data":
            deps.store.add_golden(name, records, f"v{new_version}")
        return {"new_contract_version": new_version, "status": "applied"}

    def quarantine_report(state: SentinelAuditState) -> dict[str, Any]:
        """Noisy data without a proposed rule: report it, change nothing."""
        return {
            "status": "quarantined",
            "history": [{"attempt": state["attempts"], "diagnosis": state["diagnosis"]}],
        }

    def acknowledge(state: SentinelAuditState) -> dict[str, Any]:
        """Benign drift with a valid batch (e.g. volume/distribution): accept as baseline."""
        deps.store.save_baseline(
            state["contract_name"], profile_records(_records(state)), state["contract_version"]
        )
        return {
            "status": "acknowledged",
            "history": [{"attempt": state["attempts"], "diagnosis": state["diagnosis"]}],
        }

    def escalate(state: SentinelAuditState) -> dict[str, Any]:
        """Retries exhausted or unpatchable breaking change: alert a human, change nothing."""
        return {"status": "escalated"}

    return {
        "profile_and_validate": profile_and_validate,
        "accept_batch": accept_batch,
        "analyze_drift": analyze_drift,
        "diagnose_and_propose": diagnose_and_propose,
        "verify_proposal": verify_proposal,
        "human_review": human_review,
        "apply_contract": apply_contract,
        "quarantine_report": quarantine_report,
        "acknowledge": acknowledge,
        "escalate": escalate,
    }
