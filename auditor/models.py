"""
Report models produced by the deterministic auditor.

These models are what later layers (drift analysis, the LangGraph state, the
LLM context) consume. They never contain raw payloads: only counts, field
paths, error types and record indexes.
"""

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


class ErrorGroup(BaseModel):
    """
    Validation errors that share a field path and an error type.

    Example: path="products[].price", error_type="float_parsing",
    occurrences=12, affected_records=4.
    """

    path: str = Field(..., description="Field path with list indexes collapsed to []")
    error_type: str = Field(..., description="Pydantic error type, e.g. 'missing'")
    message: str = Field(..., description="One representative Pydantic message")
    occurrences: int = Field(..., ge=1, description="Total errors in this group")
    affected_records: int = Field(..., ge=1, description="Records with >= 1 error here")
    example_records: list[int] = Field(
        default_factory=list,
        description="Indexes (0-based) of a few affected records; never their content",
    )


class ValidationSummary(BaseModel):
    """Aggregated outcome of validating a batch of records against one model."""

    contract_name: str | None = Field(None, description="Contract that was applied")
    contract_version: int | None = Field(None, description="Contract version applied")
    model_name: str = Field(..., description="Pydantic model each record was checked against")
    total_records: int = Field(..., ge=0)
    valid_records: int = Field(..., ge=0)
    invalid_records: int = Field(..., ge=0)
    error_groups: list[ErrorGroup] = Field(
        default_factory=list,
        description="Most frequent error groups first (truncated to a maximum)",
    )
    truncated_groups: int = Field(
        0, ge=0, description="Number of error groups left out by the maximum"
    )

    @property
    def error_rate(self) -> float:
        """Share of invalid records (0.0 for an empty batch)."""
        return self.invalid_records / self.total_records if self.total_records else 0.0

    @property
    def is_valid(self) -> bool:
        """True when every record satisfies the contract."""
        return self.invalid_records == 0


class DriftKind(str, Enum):
    """Kinds of discrepancy detected from the batch profile."""

    NEW_FIELD = "new_field"                    # key not in the contract
    MISSING_FIELD = "missing_field"            # contract key absent from the whole batch
    TYPE_CHANGE = "type_change"                # values of an incompatible JSON type
    NULLABILITY_CHANGE = "nullability_change"  # nulls in a non-nullable field
    FORMAT_CHANGE = "format_change"            # e.g. email/uuid/datetime format broken
    ENUM_NEW_VALUE = "enum_new_value"          # value outside the declared enum
    DISTRIBUTION_SHIFT = "distribution_shift"  # vs the baseline profile
    VOLUME_CHANGE = "volume_change"            # record count vs the baseline


class FieldDrift(BaseModel):
    """One discrepancy on one field path."""

    path: str
    kind: DriftKind
    metric: str | None = Field(None, description="For distribution shifts: which statistic")
    expected: str | None = Field(None, description="Compact description of the contract/baseline")
    observed: str | None = Field(None, description="Compact description of the batch")
    affected_ratio: float | None = Field(
        None, ge=0, le=1, description="Share of containers affected, when measurable"
    )
    magnitude: float | None = Field(
        None, ge=0, description="Size of a shift (metric-specific scale)"
    )
    sample_values: list[str] = Field(
        default_factory=list, max_length=5, description="Redacted examples"
    )


class DriftThresholds(BaseModel):
    """Tunable thresholds for drift detection against a baseline."""

    min_observations: int = Field(20, ge=1, description="Skip distribution tests below this")
    null_rate_delta: float = Field(0.10, ge=0, le=1)
    presence_delta: float = Field(0.30, ge=0, le=1)
    median_shift_iqr: float = Field(1.0, ge=0, description="Median shift in baseline IQRs")
    category_tvd: float = Field(0.20, ge=0, le=1, description="Total variation distance")
    volume_low: float = Field(0.5, gt=0, description="rows / baseline_rows lower bound")
    volume_high: float = Field(2.0, gt=0, description="rows / baseline_rows upper bound")


class RuleViolation(BaseModel):
    """A business rule that failed on the batch (see auditor/rules.py)."""

    rule_id: str
    rule_type: str
    fields: list[str] = Field(default_factory=list, description="Payload paths the rule reads")
    severity: str = Field(..., description="'error' or 'warning'")
    description: str | None = None
    checked: int = Field(..., ge=0, description="Values (or rows) the rule evaluated")
    failing: int = Field(..., ge=0)
    failing_ratio: float = Field(..., ge=0, le=1)
    message: str
    sample_values: list[str] = Field(
        default_factory=list, max_length=5, description="Redacted failing values"
    )


class DriftReport(BaseModel):
    """Everything later layers (graph, LLM context) need to know about a batch."""

    contract_name: str | None = None
    contract_version: int | None = None
    record_model: str
    validation: ValidationSummary
    field_drifts: list[FieldDrift] = Field(default_factory=list)
    rule_violations: list[RuleViolation] = Field(default_factory=list)
    rows: int = Field(..., ge=0)
    baseline_rows: int | None = Field(None, description="None when no baseline exists")

    def is_clean(self) -> bool:
        """True when nothing needs diagnosis (fast path: no LLM call)."""
        return self.validation.is_valid and not self.field_drifts and not self.rule_violations

    def drifts_of(self, kind: DriftKind) -> list[FieldDrift]:
        """Drifts of one kind, in report order."""
        return [d for d in self.field_drifts if d.kind == kind]


# ---------------------------------------------------------------------------
# Contract patches: a CLOSED vocabulary of operations, applied deterministically
# by auditor/patching.py. The LLM may only propose these; it never writes code.
# ---------------------------------------------------------------------------

PatchOpType = Literal[
    "make_optional",     # path: key may be missing
    "make_nullable",     # path: value may be null
    "add_field",         # path + field_type: new optional field
    "widen_type",        # path + field_type: only widening (e.g. integer -> float)
    "add_enum_values",   # path + values: extend a declared enum
    "relax_bounds",      # path + min/max/length values: only loosening
    "drop_format",       # path: email/url/uuid/date/datetime -> string
    "add_rule",          # rule: business rule definition (auditor/rules.py)
]

Classification = Literal["benign_drift", "breaking_change", "noisy_data"]


class PatchOp(BaseModel):
    """One contract change."""

    model_config = {"extra": "forbid"}

    op: PatchOpType
    path: str | None = Field(None, description="Payload path, e.g. 'customer.phone'")
    field_type: str | None = Field(None, description="FieldType value for add_field/widen_type")
    values: list[Any] | None = Field(None, description="Enum values for add_enum_values")
    min_value: float | None = None
    max_value: float | None = None
    min_length: int | None = Field(None, ge=0)
    max_length: int | None = Field(None, ge=0)
    drop_bounds: bool = Field(False, description="relax_bounds: remove all bounds")
    rule: dict[str, Any] | None = Field(None, description="Rule definition for add_rule")
    reason: str = Field(..., min_length=3, max_length=500, description="Shown to the reviewer")


class ContractPatch(BaseModel):
    """A proposed set of operations against one contract version."""

    model_config = {"extra": "forbid"}

    base_version: int = Field(..., ge=1)
    record_model: str
    ops: list[PatchOp] = Field(..., min_length=1, max_length=20)


class VerificationResult(BaseModel):
    """Deterministic verdict on a patch (auditor/sandbox.py)."""

    passed: bool
    checks: dict[str, bool] = Field(default_factory=dict, description="check name -> passed")
    skipped: list[str] = Field(default_factory=list, description="Checks not applicable")
    current_error_rate: float | None = Field(None, description="Invalid share of the batch")
    golden_failures: dict[str, int] = Field(
        default_factory=dict, description="golden batch label -> failing records"
    )
    failure_summary: str | None = Field(
        None, description="Compact explanation, fed back to the LLM on retry"
    )
