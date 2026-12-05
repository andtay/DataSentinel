"""
Conditional edges: pure functions of the state (unit-testable without LangGraph).
"""

from typing import Literal

from auditor.models import DriftReport
from graph.state import SentinelAuditState


def _can_retry(state: SentinelAuditState) -> bool:
    """attempts counts diagnoses made so far; max_retries extra attempts allowed."""
    return state.get("attempts", 0) <= state.get("max_retries", 2)


def after_profile(state: SentinelAuditState) -> Literal["clean", "issues"]:
    """Skip the LLM entirely when the batch satisfies the contract."""
    report = DriftReport.model_validate(state["drift_report"])
    return "clean" if report.is_clean() else "issues"


def after_diagnosis(state: SentinelAuditState) -> Literal["quarantine", "verify", "retry", "escalate"]:
    """Route on the diagnosis; unusable diagnoses consume an attempt."""
    diagnosis = state.get("diagnosis")
    if diagnosis is None:  # LLM error / refusal / parse failure (see state["errors"])
        return "retry" if _can_retry(state) else "escalate"
    if state.get("proposal"):
        return "verify"
    if diagnosis["classification"] == "noisy_data":
        return "quarantine"  # report the bad data; no contract change
    # benign/breaking without a patch is incomplete
    return "retry" if _can_retry(state) else "escalate"


def retry_or_escalate(state: SentinelAuditState) -> Literal["approve_gate", "retry", "escalate"]:
    """Bounded retry loop around diagnose -> verify."""
    if state["verification"]["passed"]:
        return "approve_gate"
    return "retry" if _can_retry(state) else "escalate"


def after_review(state: SentinelAuditState) -> Literal["apply", "end"]:
    """Only an explicit human approval leads to a contract change."""
    return "apply" if state.get("status") == "approved" else "end"
