"""
LLM-facing output schema (strict-structured-output compatible).

Claude's structured outputs require every object to declare all its
properties (``additionalProperties: false``) and drop constraints such as
minLength/minimum. ``Diagnosis.ops[].rule`` is a free-form dict, which the
SDK's schema transform turns into an EMPTY object, so the model could never
write a rule. This schema therefore:

- encodes rules as a JSON string (``rule_json``), parsed afterwards;
- carries no validation constraints; ``to_diagnosis`` validates the result
  against the real ``Diagnosis`` model (lengths, ranges, op vocabulary).
"""

import json
from typing import Literal

from pydantic import BaseModel, Field

from agent.schemas import Diagnosis, Severity
from auditor.models import Classification, PatchOpType

FieldTypeName = Literal[
    "string", "integer", "float", "boolean", "array", "object",
    "date", "datetime", "uuid", "email", "url", "any",
]


class PatchOpOutput(BaseModel):
    """One contract change, as written by the model."""

    op: PatchOpType
    path: str | None = Field(None, description="Payload path from the context, e.g. 'customer.phone'")
    field_type: FieldTypeName | None = Field(None, description="For add_field / widen_type")
    values: list[str | int | float | bool] | None = Field(None, description="For add_enum_values")
    min_value: float | None = None
    max_value: float | None = None
    min_length: int | None = None
    max_length: int | None = None
    drop_bounds: bool = False
    rule_json: str | None = Field(
        None, description='For add_rule: a JSON object, e.g. {"id": "x", "type": "not_null", "field": "status"}'
    )
    reason: str = Field(..., description="Why this change is needed (shown to the reviewer)")


class DiagnosisOutput(BaseModel):
    """Classification of a batch incident plus optional contract changes."""

    classification: Classification
    severity: Severity
    rationale: str = Field(..., description="2-6 sentences grounded in the context")
    affected_paths: list[str] = Field(default_factory=list)
    ops: list[PatchOpOutput] = Field(default_factory=list)
    confidence: float = Field(..., description="0.0-1.0, calibrated")


def to_diagnosis(output: DiagnosisOutput) -> Diagnosis:
    """
    Convert and fully validate the model's output.

    Raises:
        ValueError: If a rule_json is not a JSON object, or the result
            violates the Diagnosis constraints (the graph then retries with
            this message as feedback).
    """
    ops = []
    for op in output.ops:
        data = op.model_dump(exclude={"rule_json"}, exclude_none=True)
        if op.rule_json:
            try:
                rule = json.loads(op.rule_json)
            except json.JSONDecodeError as e:
                raise ValueError(f"rule_json is not valid JSON: {e}")
            if not isinstance(rule, dict):
                raise ValueError("rule_json must encode a JSON object")
            data["rule"] = rule
        ops.append(data)
    payload = output.model_dump(exclude={"ops"})
    payload["ops"] = ops
    return Diagnosis.model_validate(payload)
