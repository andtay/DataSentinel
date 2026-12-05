"""
Apply contract patches (pure functions) and enforce the patch policy.

``apply_patch`` never mutates its inputs: it returns a new APISchema and a new
rule list. Every operation can only make the contract more permissive in a
controlled way (or add a rule); narrowing changes are rejected with
PatchError. Whether a permissive change is *acceptable* is decided later by
the sandbox (golden batches) and by a human reviewer.
"""

from auditor.models import Classification, ContractPatch, PatchOp
from auditor.rules import Rule, parse_rules
from core.exceptions import PatchError
from parsers.base_parser import BaseParser
from schemas import APISchema, FieldSchema, FieldType, ModelSchema

# Allowed type widenings: from -> {to}
WIDENINGS: dict[FieldType, set[FieldType]] = {
    FieldType.INTEGER: {FieldType.FLOAT, FieldType.ANY},
    FieldType.FLOAT: {FieldType.ANY},
    FieldType.BOOLEAN: {FieldType.ANY},
    FieldType.STRING: {FieldType.ANY},
    FieldType.DATE: {FieldType.DATETIME, FieldType.STRING, FieldType.ANY},
    FieldType.DATETIME: {FieldType.STRING, FieldType.ANY},
    FieldType.EMAIL: {FieldType.STRING, FieldType.ANY},
    FieldType.URL: {FieldType.STRING, FieldType.ANY},
    FieldType.UUID: {FieldType.STRING, FieldType.ANY},
    FieldType.ARRAY: {FieldType.ANY},
    FieldType.OBJECT: {FieldType.ANY},
}

FORMAT_TYPES = {FieldType.EMAIL, FieldType.URL, FieldType.UUID, FieldType.DATE, FieldType.DATETIME}

# Which operations each diagnosis classification may use
POLICY: dict[str, set[str]] = {
    "benign_drift": {
        "make_optional", "make_nullable", "add_field", "widen_type",
        "add_enum_values", "relax_bounds", "drop_format", "add_rule",
    },
    # Same vocabulary, but a breaking change always goes to human review and
    # the sandbox still requires every golden batch to keep passing.
    "breaking_change": {
        "make_optional", "make_nullable", "add_field", "widen_type",
        "add_enum_values", "relax_bounds", "drop_format", "add_rule",
    },
    # Bad data must be fixed upstream or quarantined, never absorbed by
    # loosening the contract: only new rules are allowed.
    "noisy_data": {"add_rule"},
}


def check_policy(patch: ContractPatch, classification: Classification) -> list[str]:
    """
    Return policy violations (empty list = allowed).

    Args:
        patch: Proposed patch
        classification: Diagnosis classification
    """
    allowed = POLICY[classification]
    return [
        f"op '{op.op}' is not allowed for {classification}"
        for op in patch.ops
        if op.op not in allowed
    ]


def apply_patch(
    api_schema: APISchema, rules: list[Rule], patch: ContractPatch
) -> tuple[APISchema, list[Rule]]:
    """
    Apply every operation of a patch to copies of the contract and its rules.

    Args:
        api_schema: Current contract (not modified)
        rules: Current rules (not modified)
        patch: Operations to apply, in order

    Returns:
        Tuple of (patched APISchema, patched rules)

    Raises:
        PatchError: If any operation cannot be applied; nothing is returned
    """
    if patch.record_model not in api_schema.models:
        raise PatchError(f"Unknown record model '{patch.record_model}'")

    schema = api_schema.model_copy(deep=True)
    new_rules = list(rules)
    for index, op in enumerate(patch.ops):
        try:
            if op.op == "add_rule":
                new_rules = _add_rule(new_rules, op)
            elif op.op == "add_field":
                _add_field(schema, patch.record_model, op)
            else:
                _modify_field(schema, patch.record_model, op)
        except PatchError as e:
            raise PatchError(f"op #{index} ({op.op} {op.path or ''}): {e.message}", details=e.details)
    return schema, new_rules


# ------------------------------------------------------------- resolution


def _resolve_container(schema: APISchema, record_model: str, container: str) -> ModelSchema:
    """Find the model describing a container path ('' = the record itself)."""
    model = schema.models[record_model]
    if not container:
        return model
    for part in container.split("."):
        is_list = part.endswith("[]")
        key = part[:-2] if is_list else part
        field = _find_field(model, key)
        if field is None or not field.nested_model or field.nested_model not in schema.models:
            raise PatchError(f"container '{container}' is not described by the contract")
        expected_type = FieldType.ARRAY if is_list else FieldType.OBJECT
        if field.type != expected_type:
            raise PatchError(f"'{key}' is {field.type.value}, not {expected_type.value}")
        model = schema.models[field.nested_model]
    return model


def _find_field(model: ModelSchema, key: str) -> FieldSchema | None:
    """Field whose payload key (alias or name) is ``key``."""
    for field in model.fields:
        if (field.alias or field.name) == key:
            return field
    return None


def _split(path: str | None) -> tuple[str, str]:
    """'a.b[].c' -> ('a.b[]', 'c'); 'c' -> ('', 'c')."""
    if not path:
        raise PatchError("operation needs a path")
    if "." in path:
        container, key = path.rsplit(".", 1)
        return container, key
    return "", path


def _field_type(value: str | None) -> FieldType:
    try:
        return FieldType(value)
    except ValueError:
        raise PatchError(f"unknown field_type '{value}'", details={"allowed": [t.value for t in FieldType]})


# ------------------------------------------------------------- operations


def _add_rule(rules: list[Rule], op: PatchOp) -> list[Rule]:
    if not op.rule:
        raise PatchError("add_rule needs a rule definition")
    try:
        (rule,) = parse_rules([op.rule])
    except Exception as e:  # AuditError with validation details
        raise PatchError(f"invalid rule: {e}")
    if any(r.id == rule.id for r in rules):
        raise PatchError(f"rule id '{rule.id}' already exists")
    return rules + [rule]


def _add_field(schema: APISchema, record_model: str, op: PatchOp) -> None:
    container, key = _split(op.path)
    model = _resolve_container(schema, record_model, container)
    if _find_field(model, key) is not None:
        raise PatchError(f"field '{key}' already exists")

    name = BaseParser._normalize_field_name(key)
    if any(f.name == name for f in model.fields):
        raise PatchError(f"attribute name '{name}' collides with an existing field")
    field_type = _field_type(op.field_type or "any")
    model.fields.append(FieldSchema(
        name=name,
        alias=BaseParser._field_alias(key, name),
        type=field_type,
        # New fields start permissive: they may be missing or null
        required=False,
        nullable=True,
        description=f"Added by contract patch: {op.reason}",
        item_type=FieldType.ANY if field_type == FieldType.ARRAY else None,
    ))


def _modify_field(schema: APISchema, record_model: str, op: PatchOp) -> None:
    container, key = _split(op.path)
    model = _resolve_container(schema, record_model, container)
    field = _find_field(model, key)
    if field is None:
        raise PatchError(f"field '{op.path}' is not in the contract")

    if op.op == "make_optional":
        if not field.required:
            raise PatchError("field is already optional")
        field.required = False

    elif op.op == "make_nullable":
        if field.nullable:
            raise PatchError("field is already nullable")
        field.nullable = True

    elif op.op == "widen_type":
        target = _field_type(op.field_type)
        if target not in WIDENINGS.get(field.type, set()):
            raise PatchError(f"{field.type.value} -> {target.value} is not a widening")
        if field.type in FORMAT_TYPES and target in (FieldType.STRING, FieldType.ANY):
            field.pattern = None
        field.type = target

    elif op.op == "drop_format":
        if field.type not in FORMAT_TYPES:
            raise PatchError(f"{field.type.value} has no format to drop")
        field.type = FieldType.STRING
        field.pattern = None

    elif op.op == "add_enum_values":
        if not field.enum_values:
            raise PatchError("field has no enum to extend")
        if not op.values:
            raise PatchError("add_enum_values needs values")
        field.enum_values = field.enum_values + [v for v in op.values if v not in field.enum_values]

    elif op.op == "relax_bounds":
        _relax_bounds(field, op)

    else:  # pragma: no cover - guarded by the Literal type
        raise PatchError(f"unsupported op '{op.op}'")


def _relax_bounds(field: FieldSchema, op: PatchOp) -> None:
    """
    Loosen existing numeric/length bounds.

    A bound can only move outwards. Adding a bound where none existed would
    tighten the contract, so it is rejected like any other narrowing.
    """
    if op.drop_bounds:
        field.min_value = field.max_value = None
        field.min_length = field.max_length = None
        return

    # (attribute, proposed value, True if the bound is a lower bound)
    proposals = [
        ("min_value", op.min_value, True),
        ("max_value", op.max_value, False),
        ("min_length", op.min_length, True),
        ("max_length", op.max_length, False),
    ]
    changed = False
    for attr, proposed, is_lower in proposals:
        if proposed is None:
            continue
        current = getattr(field, attr)
        if current is None:
            raise PatchError(f"{attr} is not set; adding a bound would tighten the contract")
        if (is_lower and proposed > current) or (not is_lower and proposed < current):
            raise PatchError(f"new {attr} {proposed} is stricter than {current}")
        setattr(field, attr, proposed)
        changed = True
    if not changed:
        raise PatchError("relax_bounds needs new bounds or drop_bounds")
