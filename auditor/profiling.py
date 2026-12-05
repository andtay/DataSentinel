"""
Per-field statistical profile of a batch (pure Python, deterministic).

Field paths use the payload's original keys, matching validation error paths:
nested objects are joined with "." and list items with "[]" (e.g.
"products[].specifications.dpi").

Every path has a *container*: the object that may hold the key. Ratios are
computed against the number of containers seen, so a key inside list items
is measured per item, not per record.

Profiles never store raw values: examples and category values go through
``auditor.redaction.redact``.
"""

import re
from collections import Counter
from typing import Any

from pydantic import BaseModel, Field

from auditor.redaction import redact
from parsers.json_inference_parser import detect_string_pattern

ROOT = "<root>"

# Strings that Pydantic's lax mode coerces to other types (typical of CSV)
_INT_STRING = re.compile(r"^[+-]?\d+$")
_NUMBER_STRING = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")
_BOOL_STRINGS = {"true", "false", "1", "0", "yes", "no", "on", "off", "t", "f", "y", "n"}

# Limits that keep profiles small and free of high-cardinality data
DISTINCT_CAP = 1000          # stop counting distinct values beyond this
CATEGORY_MAX_DISTINCT = 50   # top_values only for low-cardinality fields
TOP_VALUES = 20
MAX_EXAMPLES = 5
MAX_EXAMPLES_PER_TYPE = 3
# A field whose non-null values are (almost) all distinct behaves like an ID
ID_LIKE_UNIQUENESS = 0.95
# ...and whose values are dense: (max - min + 1) <= ratio * count
ID_LIKE_MAX_SPAN_RATIO = 3
# A field is categorical when values repeat: distinct <= ratio * non-null values
CATEGORICAL_MAX_DISTINCT_RATIO = 0.5


def json_type(value: Any) -> str:
    """JSON type name of a Python value parsed from JSON/CSV."""
    if value is None:
        return "null"
    if isinstance(value, bool):  # before int: bool is a subclass of int
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "other"


class NumericStats(BaseModel):
    """Distribution summary of the numeric (int/float) values of a field."""

    count: int
    min: float
    max: float
    mean: float
    p05: float
    p25: float
    p50: float
    p75: float
    p95: float


class ValueCount(BaseModel):
    """One category value (redacted) and how often it occurred."""

    value: str
    count: int


class FieldProfile(BaseModel):
    """Statistics for one field path."""

    path: str
    parent: str = Field(..., description="Container path (ROOT for top-level keys)")
    container_count: int = Field(..., ge=0, description="Containers that could hold the key")
    present_count: int = Field(..., ge=0, description="Containers where the key exists")
    null_count: int = Field(0, ge=0)
    type_counts: dict[str, int] = Field(default_factory=dict, description="Non-null JSON types")
    format_counts: dict[str, int] = Field(default_factory=dict, description="String formats")
    coercible_counts: dict[str, int] = Field(
        default_factory=dict,
        description="Strings coercible to 'integer', 'number' or 'boolean' (lax mode)",
    )
    distinct_count: int = 0
    distinct_capped: bool = False
    top_values: list[ValueCount] | None = Field(
        None, description="Only for low-cardinality scalar fields"
    )
    numeric: NumericStats | None = None
    min_length: int | None = None
    max_length: int | None = None
    item_type_counts: dict[str, int] = Field(
        default_factory=dict, description="JSON types of list items (arrays only)"
    )
    examples: list[str] = Field(default_factory=list, description="Redacted, distinct")
    examples_by_type: dict[str, list[str]] = Field(
        default_factory=dict, description="A few redacted examples per JSON type"
    )
    unformatted_examples: list[str] = Field(
        default_factory=list, description="Redacted strings matching no known format"
    )

    @property
    def presence_ratio(self) -> float:
        """Share of containers that have the key."""
        return self.present_count / self.container_count if self.container_count else 0.0

    @property
    def null_ratio(self) -> float:
        """Share of present values that are null."""
        return self.null_count / self.present_count if self.present_count else 0.0

    @property
    def non_null_count(self) -> int:
        return self.present_count - self.null_count

    @property
    def is_categorical(self) -> bool:
        """
        True when values repeat enough to compare category mixes.

        Low cardinality alone is not enough: 37 distinct timestamps in 60
        records fit under CATEGORY_MAX_DISTINCT but are not categories, and
        comparing two such samples always looks like a huge shift.
        """
        return self.top_values is not None and self.non_null_count > 0 and (
            self.distinct_count <= CATEGORICAL_MAX_DISTINCT_RATIO * self.non_null_count
        )

    @property
    def is_id_like(self) -> bool:
        """
        True for sequential integer identifiers (auto-increment IDs).

        Requires integer-only values that are (almost) all distinct and form a
        dense range. Continuous measures (prices, amounts) are also mostly
        unique, so uniqueness alone would wrongly hide their shifts.
        """
        if not self.numeric or set(self.type_counts) != {"integer"}:
            return False
        unique = self.distinct_capped or (
            self.distinct_count / self.non_null_count >= ID_LIKE_UNIQUENESS
        )
        span = self.numeric.max - self.numeric.min + 1
        return unique and span <= ID_LIKE_MAX_SPAN_RATIO * self.numeric.count


class BatchProfile(BaseModel):
    """Profile of a whole batch."""

    record_count: int
    non_object_records: int = 0
    container_counts: dict[str, int] = Field(default_factory=dict)
    fields: dict[str, FieldProfile] = Field(default_factory=dict)


class _FieldAccumulator:
    """Mutable collector turned into a FieldProfile at the end."""

    def __init__(self, parent: str):
        self.parent = parent
        self.present = 0
        self.nulls = 0
        self.types: Counter[str] = Counter()
        self.formats: Counter[str] = Counter()
        self.coercible: Counter[str] = Counter()
        self.distinct: set[str] = set()
        self.distinct_capped = False
        self.categories: Counter[str] = Counter()
        self.numbers: list[float] = []
        self.lengths: list[int] = []
        self.item_types: Counter[str] = Counter()
        self.examples: list[str] = []
        self.examples_by_type: dict[str, list[str]] = {}
        self.unformatted: list[str] = []

    def observe(self, value: Any) -> None:
        self.present += 1
        kind = json_type(value)
        self.formats_matched_last = False
        if kind == "null":
            self.nulls += 1
            return
        self.types[kind] += 1

        if kind in ("integer", "float"):
            self.numbers.append(float(value))
        elif kind == "string":
            self.lengths.append(len(value))
            detected = detect_string_pattern(value)
            if detected:
                self.formats[detected[0]] += 1
                self.formats_matched_last = True
            stripped = value.strip()
            if _INT_STRING.match(stripped):
                self.coercible["integer"] += 1
            if _NUMBER_STRING.match(stripped):
                self.coercible["number"] += 1
            if stripped.lower() in _BOOL_STRINGS:
                self.coercible["boolean"] += 1
        elif kind == "array":
            self.item_types.update(json_type(item) for item in value)
            return  # list content is profiled under "<path>[]"
        elif kind == "object":
            return  # object content is profiled under "<path>.<key>"

        shown = redact(value)
        typed = self.examples_by_type.setdefault(kind, [])
        if shown not in typed and len(typed) < MAX_EXAMPLES_PER_TYPE:
            typed.append(shown)
        if kind == "string" and not self.formats_matched_last and len(self.unformatted) < MAX_EXAMPLES:
            if shown not in self.unformatted:
                self.unformatted.append(shown)
        if not self.distinct_capped:
            self.distinct.add(shown)
            if len(self.distinct) > DISTINCT_CAP:
                self.distinct_capped = True
        self.categories[shown] += 1
        if shown not in self.examples and len(self.examples) < MAX_EXAMPLES:
            self.examples.append(shown)

    def build(self, path: str, container_count: int) -> FieldProfile:
        distinct_count = len(self.distinct)
        top = None
        if self.categories and not self.distinct_capped and distinct_count <= CATEGORY_MAX_DISTINCT:
            top = [
                ValueCount(value=v, count=c)
                for v, c in sorted(self.categories.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_VALUES]
            ]
        return FieldProfile(
            path=path,
            parent=self.parent,
            container_count=container_count,
            present_count=self.present,
            null_count=self.nulls,
            type_counts=dict(self.types),
            format_counts=dict(self.formats),
            coercible_counts=dict(self.coercible),
            distinct_count=distinct_count,
            distinct_capped=self.distinct_capped,
            top_values=top,
            numeric=_numeric_stats(self.numbers),
            min_length=min(self.lengths) if self.lengths else None,
            max_length=max(self.lengths) if self.lengths else None,
            item_type_counts=dict(self.item_types),
            examples=self.examples,
            examples_by_type=self.examples_by_type,
            unformatted_examples=self.unformatted,
        )


def _quantile(sorted_values: list[float], q: float) -> float:
    """Linear-interpolated quantile of an already sorted, non-empty list."""
    position = q * (len(sorted_values) - 1)
    low = int(position)
    high = min(low + 1, len(sorted_values) - 1)
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (position - low)


def _numeric_stats(numbers: list[float]) -> NumericStats | None:
    if not numbers:
        return None
    ordered = sorted(numbers)
    return NumericStats(
        count=len(ordered),
        min=ordered[0],
        max=ordered[-1],
        mean=sum(ordered) / len(ordered),
        p05=_quantile(ordered, 0.05),
        p25=_quantile(ordered, 0.25),
        p50=_quantile(ordered, 0.50),
        p75=_quantile(ordered, 0.75),
        p95=_quantile(ordered, 0.95),
    )


def profile_records(records: list[Any]) -> BatchProfile:
    """
    Profile a batch of records.

    Args:
        records: Batch records (non-dict records are only counted)

    Returns:
        BatchProfile with one FieldProfile per observed path
    """
    containers: Counter[str] = Counter()
    accumulators: dict[str, _FieldAccumulator] = {}
    non_objects = 0

    def visit(obj: dict[str, Any], prefix: str) -> None:
        container = prefix or ROOT
        containers[container] += 1
        for key, value in obj.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            acc = accumulators.get(path)
            if acc is None:
                acc = accumulators[path] = _FieldAccumulator(container)
            acc.observe(value)
            if isinstance(value, dict):
                visit(value, path)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        visit(item, f"{path}[]")

    for record in records:
        if isinstance(record, dict):
            visit(record, "")
        else:
            non_objects += 1

    return BatchProfile(
        record_count=len(records),
        non_object_records=non_objects,
        container_counts=dict(containers),
        fields={
            path: acc.build(path, containers[acc.parent])
            for path, acc in sorted(accumulators.items())
        },
    )
