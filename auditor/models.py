"""
Report models produced by the deterministic auditor.

These models are what later layers (drift analysis, the LangGraph state, the
LLM context) consume. They never contain raw payloads: only counts, field
paths, error types and record indexes.
"""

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
