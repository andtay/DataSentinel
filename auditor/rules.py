"""
Declarative business rules, evaluated deterministically on a batch.

Rules are a CLOSED vocabulary of Pydantic models (no eval, no SQL), so they
can be validated, versioned with the contract and later proposed by the LLM
as structured ``add_rule`` patch operations.

Field paths use the payload syntax shared with validation and profiling:
"total", "customer.email", "lines[].qty".

Semantics shared by every field rule:
- null or missing values are skipped (presence/nullability are the
  contract's job, except for the ``not_null`` rule)
- a rule fails when failing / checked > ``max_failing_ratio`` (default 0)

Example rules.yaml::

    - id: total_positive
      type: range
      field: total
      min: 0
    - id: known_status
      type: allowed_values
      field: status
      values: [paid, pending, refunded]
      severity: warning
    - id: fresh_orders
      type: freshness
      field: createdAt
      max_age: 24h
"""

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Iterator, Literal, Union

import yaml
from pydantic import BaseModel, Field, TypeAdapter, ValidationError, field_validator, model_validator

from auditor.models import RuleViolation
from auditor.redaction import redact
from core.exceptions import AuditError

MAX_SAMPLES = 5
_DURATION = re.compile(r"^(\d+)\s*([smhdw])$")
_DURATION_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


# --------------------------------------------------------------------- models


class _RuleBase(BaseModel):
    """Fields shared by every rule."""

    model_config = {"extra": "forbid"}

    id: str = Field(..., pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    description: str | None = None
    severity: Literal["error", "warning"] = "error"
    max_failing_ratio: float = Field(0.0, ge=0, le=1, description="Tolerated share of failures")


class _FieldRule(_RuleBase):
    field: str = Field(..., min_length=1, description="Payload path, e.g. 'lines[].qty'")


class NotNullRule(_FieldRule):
    """Values must not be null (missing keys are not checked: see contract)."""

    type: Literal["not_null"]


class RangeRule(_FieldRule):
    """Numeric values within [min, max] (strings like "42" are coerced)."""

    type: Literal["range"]
    min: float | None = None
    max: float | None = None

    @model_validator(mode="after")
    def _bounds(self) -> "RangeRule":
        if self.min is None and self.max is None:
            raise ValueError("range rule needs min and/or max")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("range rule has min > max")
        return self


class AllowedValuesRule(_FieldRule):
    """Values must belong to a fixed set (compared as strings)."""

    type: Literal["allowed_values"]
    values: list[Any] = Field(..., min_length=1)


class RegexRule(_FieldRule):
    """String values must fully match a regular expression."""

    type: Literal["regex"]
    pattern: str

    @field_validator("pattern")
    @classmethod
    def _compiles(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as e:
            raise ValueError(f"invalid regex: {e}")
        return value


class LengthRule(_FieldRule):
    """String (or list) length within [min_length, max_length]."""

    type: Literal["length"]
    min_length: int | None = Field(None, ge=0)
    max_length: int | None = Field(None, ge=0)

    @model_validator(mode="after")
    def _bounds(self) -> "LengthRule":
        if self.min_length is None and self.max_length is None:
            raise ValueError("length rule needs min_length and/or max_length")
        return self


class UniqueRule(_RuleBase):
    """Values (or combinations of sibling fields) must be unique in the batch."""

    type: Literal["unique"]
    fields: list[str] = Field(..., min_length=1)

    @model_validator(mode="after")
    def _same_container(self) -> "UniqueRule":
        parents = {_parent(f) for f in self.fields}
        if len(parents) != 1:
            raise ValueError("unique rule fields must share the same container")
        return self


class CompareRule(_RuleBase):
    """Cross-field comparison between two sibling fields, e.g. shipped >= created."""

    type: Literal["compare"]
    field: str
    op: Literal["lt", "le", "gt", "ge", "eq", "ne"]
    other_field: str

    @model_validator(mode="after")
    def _siblings(self) -> "CompareRule":
        if _parent(self.field) != _parent(self.other_field):
            raise ValueError("compare rule fields must share the same container")
        return self


class FreshnessRule(_FieldRule):
    """The newest timestamp of the batch must be at most ``max_age`` old."""

    type: Literal["freshness"]
    max_age: str = Field(..., description="e.g. '30m', '24h', '7d'")

    @field_validator("max_age")
    @classmethod
    def _duration(cls, value: str) -> str:
        parse_duration(value)
        return value


class RowCountRule(_RuleBase):
    """The batch size must be within [min, max] records."""

    type: Literal["row_count"]
    min: int | None = Field(None, ge=0)
    max: int | None = Field(None, ge=0)


Rule = Annotated[
    Union[
        NotNullRule, RangeRule, AllowedValuesRule, RegexRule, LengthRule,
        UniqueRule, CompareRule, FreshnessRule, RowCountRule,
    ],
    Field(discriminator="type"),
]
_RULES_ADAPTER = TypeAdapter(list[Rule])


# -------------------------------------------------------------------- loading


def parse_rules(data: Any) -> list[Rule]:
    """
    Validate raw rule definitions (e.g. parsed YAML/JSON).

    Raises:
        AuditError: On invalid rules or duplicate ids
    """
    if data is None:
        return []
    try:
        rules = _RULES_ADAPTER.validate_python(data)
    except ValidationError as e:
        raise AuditError(f"Invalid rules: {e.error_count()} errors", details={"errors": e.errors(include_url=False)})
    ids = [r.id for r in rules]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise AuditError("Duplicate rule ids", details={"ids": duplicates})
    return rules


def load_rules_file(path: str | Path) -> list[Rule]:
    """Load rules from a YAML or JSON file (YAML is read with safe_load)."""
    path = Path(path)
    if not path.is_file():
        raise AuditError(f"Rules file not found: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise AuditError(f"Cannot read rules file {path}: {e}")
    return parse_rules(data)


def dump_rules(rules: list[Rule]) -> list[dict[str, Any]]:
    """Serialize rules to plain dicts (for the contract envelope)."""
    return _RULES_ADAPTER.dump_python(rules, mode="json", exclude_none=True)


def rule_paths(rule: Rule) -> list[str]:
    """Payload paths a rule reads (empty for batch-level rules)."""
    if isinstance(rule, UniqueRule):
        return list(rule.fields)
    if isinstance(rule, CompareRule):
        return [rule.field, rule.other_field]
    return [rule.field] if isinstance(rule, _FieldRule) else []


def parse_duration(text: str) -> timedelta:
    """Parse '30m', '24h', '7d', '2w', '90s' into a timedelta."""
    match = _DURATION.match(text.strip())
    if not match:
        raise ValueError(f"invalid duration '{text}' (use e.g. 30m, 24h, 7d)")
    return timedelta(**{_DURATION_UNITS[match.group(2)]: int(match.group(1))})


# ----------------------------------------------------------------- traversal


def _parent(path: str) -> str:
    """Container path of a field path ('' for top-level keys)."""
    return path.rsplit(".", 1)[0] if "." in path else ""


def _key(path: str) -> str:
    """Last key of a field path."""
    return path.rsplit(".", 1)[-1]


def iter_containers(records: list[Any], container: str) -> Iterator[dict[str, Any]]:
    """
    Yield every object found at a container path.

    '' -> each record; 'customer' -> each record's customer object;
    'lines[]' -> each item of each record's lines list.
    """
    level: list[Any] = [r for r in records if isinstance(r, dict)]
    if container:
        for part in container.split("."):
            is_list = part.endswith("[]")
            key = part[:-2] if is_list else part
            next_level: list[Any] = []
            for obj in level:
                value = obj.get(key) if isinstance(obj, dict) else None
                if is_list and isinstance(value, list):
                    next_level.extend(v for v in value if isinstance(v, dict))
                elif not is_list and isinstance(value, dict):
                    next_level.append(value)
            level = next_level
    yield from level


def iter_values(records: list[Any], path: str) -> Iterator[Any]:
    """Yield the value of ``path`` in every container that has the key."""
    key = _key(path)
    for container in iter_containers(records, _parent(path)):
        if key in container:
            yield container[key]


# ----------------------------------------------------------------- evaluation


def _to_number(value: Any) -> float | None:
    """Numeric value, coercing numeric strings (CSV); None if not numeric."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _to_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


_OPS = {
    "lt": lambda a, b: a < b, "le": lambda a, b: a <= b,
    "gt": lambda a, b: a > b, "ge": lambda a, b: a >= b,
    "eq": lambda a, b: a == b, "ne": lambda a, b: a != b,
}


def _comparable(value: Any) -> Any:
    """Normalize values so numbers, numeric strings and ISO datetimes compare."""
    as_dt = _to_datetime(value)
    if as_dt is not None:
        return as_dt
    as_num = _to_number(value)
    return as_num if as_num is not None else value


def _check_field_values(rule: Rule, values: list[Any]) -> tuple[int, list[Any]]:
    """Return (checked, failing values) for single-field rules."""
    if isinstance(rule, NotNullRule):
        return len(values), [v for v in values if v is None]

    present = [v for v in values if v is not None]
    if isinstance(rule, RangeRule):
        numbers = [(v, _to_number(v)) for v in present]
        numeric = [(v, n) for v, n in numbers if n is not None]
        failing = [
            v for v, n in numeric
            if (rule.min is not None and n < rule.min) or (rule.max is not None and n > rule.max)
        ]
        return len(numeric), failing
    if isinstance(rule, AllowedValuesRule):
        allowed = {str(v) for v in rule.values}
        return len(present), [v for v in present if str(v) not in allowed]
    if isinstance(rule, RegexRule):
        compiled = re.compile(rule.pattern)
        strings = [v for v in present if isinstance(v, str)]
        return len(strings), [v for v in strings if not compiled.fullmatch(v)]
    if isinstance(rule, LengthRule):
        sized = [v for v in present if isinstance(v, (str, list))]
        failing = [
            v for v in sized
            if (rule.min_length is not None and len(v) < rule.min_length)
            or (rule.max_length is not None and len(v) > rule.max_length)
        ]
        return len(sized), failing
    raise AssertionError(f"unhandled rule type {rule.type}")  # pragma: no cover


def evaluate_rule(rule: Rule, records: list[Any], now: datetime | None = None) -> RuleViolation | None:
    """
    Evaluate one rule.

    Args:
        rule: Rule to evaluate
        records: Batch records
        now: Reference time for freshness rules (UTC now by default)

    Returns:
        RuleViolation when the rule fails, otherwise None
    """
    checked = 0
    failing: list[Any] = []
    message = ""

    if isinstance(rule, RowCountRule):
        checked = 1
        n = len(records)
        if (rule.min is not None and n < rule.min) or (rule.max is not None and n > rule.max):
            failing = [n]
            message = f"{n} rows, expected {rule.min if rule.min is not None else '-'}..{rule.max if rule.max is not None else '-'}"

    elif isinstance(rule, FreshnessRule):
        stamps = [d for d in (_to_datetime(v) for v in iter_values(records, rule.field)) if d]
        checked = len(stamps)
        if stamps:
            newest = max(stamps)
            age = (now or datetime.now(timezone.utc)) - newest
            if age > parse_duration(rule.max_age):
                failing = [newest.isoformat()]
                message = f"newest value is {age} old, max {rule.max_age}"

    elif isinstance(rule, UniqueRule):
        keys = [_key(f) for f in rule.fields]
        seen: dict[tuple, int] = {}
        for container in iter_containers(records, _parent(rule.fields[0])):
            combo = tuple(container.get(k) for k in keys)
            if all(v is None for v in combo):
                continue
            checked += 1
            seen[combo] = seen.get(combo, 0) + 1
        duplicated = [combo for combo, count in seen.items() if count > 1]
        failing = [combo[0] if len(combo) == 1 else list(combo)
                   for combo in duplicated for _ in range(seen[combo] - 1)]
        if duplicated:
            message = f"{len(duplicated)} duplicated value(s)"

    elif isinstance(rule, CompareRule):
        a_key, b_key = _key(rule.field), _key(rule.other_field)
        compare = _OPS[rule.op]
        for container in iter_containers(records, _parent(rule.field)):
            a, b = container.get(a_key), container.get(b_key)
            if a is None or b is None:
                continue
            left, right = _comparable(a), _comparable(b)
            try:
                ok = compare(left, right)
            except TypeError:
                ok = False  # incomparable types count as failures
            checked += 1
            if not ok:
                failing.append(a)
        if failing:
            message = f"{rule.field} {rule.op} {rule.other_field} failed {len(failing)} times"

    else:
        checked, failing = _check_field_values(rule, list(iter_values(records, rule.field)))

    ratio = len(failing) / checked if checked else 0.0
    if not failing or ratio <= rule.max_failing_ratio:
        return None

    return RuleViolation(
        rule_id=rule.id,
        rule_type=rule.type,
        fields=rule_paths(rule),
        severity=rule.severity,
        description=rule.description,
        checked=checked,
        failing=len(failing),
        failing_ratio=min(1.0, ratio),
        message=message or f"{len(failing)}/{checked} values fail",
        sample_values=list(dict.fromkeys(redact(v) for v in failing))[:MAX_SAMPLES],
    )


def evaluate_rules(rules: list[Rule], records: list[Any], now: datetime | None = None) -> list[RuleViolation]:
    """Evaluate every rule; errors first, then by failing share."""
    violations = [v for v in (evaluate_rule(r, records, now) for r in rules) if v]
    violations.sort(key=lambda v: (v.severity != "error", -v.failing_ratio, v.rule_id))
    return violations
