"""
Structured output of the diagnosis step.

The LLM (step 6) must return exactly this shape (LangChain
``with_structured_output``). It proposes PatchOp operations only; the graph
fills in the target contract version and record model itself, so the model
cannot point a patch at the wrong contract.
"""

from typing import Literal

from pydantic import BaseModel, Field

from auditor.models import Classification, PatchOp

Severity = Literal["low", "medium", "high", "critical"]
SEVERITY_ORDER: tuple[str, ...] = ("low", "medium", "high", "critical")


class Diagnosis(BaseModel):
    """Classification of a batch incident plus an optional remediation."""

    model_config = {"extra": "forbid"}

    classification: Classification = Field(
        ...,
        description=(
            "benign_drift: legitimate evolution the contract should absorb; "
            "breaking_change: incompatible change that needs human attention; "
            "noisy_data: bad data that must be fixed or quarantined, not absorbed"
        ),
    )
    severity: Severity
    rationale: str = Field(..., min_length=10, max_length=1500)
    affected_paths: list[str] = Field(default_factory=list, max_length=20)
    ops: list[PatchOp] = Field(
        default_factory=list,
        max_length=20,
        description="Contract patch operations; empty when no contract change is proposed",
    )
    confidence: float = Field(..., ge=0, le=1)


class DiagnosisRequest(BaseModel):
    """What a diagnoser receives: compact, redacted context only."""

    context: str = Field(..., description="Rendered by agent.context.render_context")
    attempt: int = Field(..., ge=1)
    previous_failure: str | None = Field(
        None, description="Verification failure summary of the previous attempt"
    )
