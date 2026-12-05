"""
LangGraph state for one audit run (one thread_id per audited batch).

Pydantic payloads (DriftReport, Diagnosis, ContractPatch, VerificationResult)
are stored as JSON-compatible dicts and re-validated by the nodes that read
them. This keeps checkpoints human-readable and independent of how the
checkpointer serializes custom classes. The raw batch is never stored: nodes
re-read it from ``batch_path`` when needed.
"""

import operator
from typing import Annotated, Any, Literal, TypedDict

Status = Literal[
    "running",            # audit in progress
    "clean",              # batch satisfies the contract (no LLM call)
    "acknowledged",       # benign drift needing no contract change; new baseline
    "quarantined",        # noisy data without a contract change
    "awaiting_approval",  # verified proposal waiting for a human
    "approved",
    "rejected",
    "escalated",          # retries exhausted or apply conflict
    "applied",            # new contract version written
]


class AttemptRecord(TypedDict, total=False):
    """Trace of one diagnose (-> verify) cycle."""

    attempt: int
    diagnosis: dict[str, Any] | None
    verification: dict[str, Any] | None
    error: str | None


class SentinelAuditState(TypedDict, total=False):
    # --- Inputs (set once by the caller) ---
    contract_name: str
    batch_path: str
    record_path: str | None
    model_name: str | None
    max_retries: int              # e.g. 2 -> at most 3 diagnosis attempts

    # --- Deterministic results ---
    contract_version: int
    drift_report: dict[str, Any]  # auditor.models.DriftReport
    llm_context: str              # agent.context.render_context output

    # --- Agentic results (latest attempt) ---
    diagnosis: dict[str, Any] | None     # agent.schemas.Diagnosis
    proposal: dict[str, Any] | None      # auditor.models.ContractPatch
    verification: dict[str, Any] | None  # auditor.models.VerificationResult

    # --- Control ---
    attempts: int
    status: Status
    review: dict[str, Any] | None        # payload of Command(resume=...)
    new_contract_version: int | None

    # --- Traceability (append-only) ---
    history: Annotated[list[AttemptRecord], operator.add]
    errors: Annotated[list[str], operator.add]
