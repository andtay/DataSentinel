"""Tests for contract patch application and policy."""

import pytest

from auditor.models import ContractPatch
from auditor.patching import apply_patch, check_policy
from auditor.rules import parse_rules
from core.exceptions import PatchError
from schemas import FieldType

MODEL = "InferredModelItem"


def patch(*ops, base_version=1, record_model=MODEL):
    """Build a ContractPatch from op dicts (reason added if missing)."""
    return ContractPatch(
        base_version=base_version,
        record_model=record_model,
        ops=[{"reason": "test reason", **op} for op in ops],
    )


def field(schema, path):
    """Find a field by payload path in the record model (one nesting level)."""
    model = schema.models[MODEL]
    if "." in path:
        parent, key = path.split(".")
        parent_field = next(f for f in model.fields if (f.alias or f.name) == parent.rstrip("[]"))
        model = schema.models[parent_field.nested_model]
        path = key
    return next(f for f in model.fields if (f.alias or f.name) == path)


def test_patch_is_pure(orders_contract):
    before = orders_contract.model_dump_json()
    new_schema, new_rules = apply_patch(orders_contract, [], patch({"op": "make_nullable", "path": "status"}))
    assert orders_contract.model_dump_json() == before  # input untouched
    assert field(new_schema, "status").nullable and not field(orders_contract, "status").nullable
    assert new_rules == []


def test_presence_and_nullability_ops(orders_contract):
    schema, _ = apply_patch(orders_contract, [], patch(
        {"op": "make_optional", "path": "orderId"},
        {"op": "make_nullable", "path": "customer.email"},
    ))
    assert field(schema, "orderId").required is False
    assert field(schema, "customer.email").nullable is True

    with pytest.raises(PatchError, match="already nullable"):
        apply_patch(orders_contract, [], patch({"op": "make_nullable", "path": "note"}))


def test_add_field_naming_and_nesting(orders_contract):
    schema, _ = apply_patch(orders_contract, [], patch(
        {"op": "add_field", "path": "couponCode", "field_type": "string"},
        {"op": "add_field", "path": "lines[].discountPct", "field_type": "float"},
        {"op": "add_field", "path": "class", "field_type": "string"},
    ))
    coupon = field(schema, "couponCode")
    assert (coupon.name, coupon.alias, coupon.required, coupon.nullable) == ("coupon_code", "couponCode", False, True)
    assert field(schema, "lines.discountPct").type == FieldType.FLOAT
    assert field(schema, "class").name == "class_"  # Python keyword handled like parsers

    with pytest.raises(PatchError, match="already exists"):
        apply_patch(orders_contract, [], patch({"op": "add_field", "path": "status", "field_type": "string"}))
    with pytest.raises(PatchError, match="not described"):
        apply_patch(orders_contract, [], patch({"op": "add_field", "path": "ghost.x", "field_type": "string"}))
    with pytest.raises(PatchError, match="unknown field_type"):
        apply_patch(orders_contract, [], patch({"op": "add_field", "path": "x", "field_type": "money"}))


def test_type_ops_only_widen(orders_contract):
    schema, _ = apply_patch(orders_contract, [], patch(
        {"op": "widen_type", "path": "orderId", "field_type": "float"},
        {"op": "drop_format", "path": "customer.email"},
    ))
    assert field(schema, "orderId").type == FieldType.FLOAT
    email = field(schema, "customer.email")
    assert email.type == FieldType.STRING and email.pattern is None

    with pytest.raises(PatchError, match="not a widening"):
        apply_patch(orders_contract, [], patch({"op": "widen_type", "path": "total", "field_type": "integer"}))
    with pytest.raises(PatchError, match="no format"):
        apply_patch(orders_contract, [], patch({"op": "drop_format", "path": "status"}))


def test_enum_and_bounds(openapi_contract):
    user = openapi_contract.models["User"]
    next(f for f in user.fields if f.name == "name").enum_values = ["a", "b"]
    p = lambda *ops: patch(*ops, record_model="User")  # noqa: E731

    schema, _ = apply_patch(openapi_contract, [], p(
        {"op": "add_enum_values", "path": "name", "values": ["b", "c"]},
        {"op": "relax_bounds", "path": "age", "max_value": 200},
    ))
    fields = {f.name: f for f in schema.models["User"].fields}
    assert fields["name"].enum_values == ["a", "b", "c"]
    assert fields["age"].max_value == 200

    with pytest.raises(PatchError, match="stricter"):
        apply_patch(openapi_contract, [], p({"op": "relax_bounds", "path": "age", "max_value": 100}))
    with pytest.raises(PatchError, match="would tighten"):
        apply_patch(openapi_contract, [], p({"op": "relax_bounds", "path": "id", "min_value": 0}))
    dropped, _ = apply_patch(openapi_contract, [], p({"op": "relax_bounds", "path": "age", "drop_bounds": True}))
    age = next(f for f in dropped.models["User"].fields if f.name == "age")
    assert age.min_value is None and age.max_value is None


def test_add_rule(orders_contract):
    existing = parse_rules([{"id": "r1", "type": "not_null", "field": "status"}])
    _, rules = apply_patch(orders_contract, existing, patch(
        {"op": "add_rule", "rule": {"id": "r2", "type": "range", "field": "total", "min": 0}}
    ))
    assert [r.id for r in rules] == ["r1", "r2"] and [r.id for r in existing] == ["r1"]

    with pytest.raises(PatchError, match="already exists"):
        apply_patch(orders_contract, existing, patch(
            {"op": "add_rule", "rule": {"id": "r1", "type": "not_null", "field": "total"}}))
    with pytest.raises(PatchError, match="invalid rule"):
        apply_patch(orders_contract, [], patch({"op": "add_rule", "rule": {"id": "x", "type": "nope"}}))


def test_errors_name_the_failing_op(orders_contract):
    with pytest.raises(PatchError, match=r"op #1 \(make_optional ghost\)"):
        apply_patch(orders_contract, [], patch(
            {"op": "make_nullable", "path": "status"},
            {"op": "make_optional", "path": "ghost"},
        ))
    with pytest.raises(PatchError, match="Unknown record model"):
        apply_patch(orders_contract, [], patch({"op": "make_nullable", "path": "status"}, record_model="Nope"))


def test_policy():
    loosen = patch({"op": "make_nullable", "path": "status"})
    rule = patch({"op": "add_rule", "rule": {"id": "r", "type": "not_null", "field": "status"}})
    assert check_policy(loosen, "benign_drift") == []
    assert check_policy(loosen, "breaking_change") == []
    assert check_policy(loosen, "noisy_data") == ["op 'make_nullable' is not allowed for noisy_data"]
    assert check_policy(rule, "noisy_data") == []


def test_patch_model_validation():
    with pytest.raises(Exception):
        ContractPatch(base_version=1, record_model=MODEL, ops=[])  # at least one op
    with pytest.raises(Exception):
        patch({"op": "make_nullable", "path": "status", "reason": "x"})  # reason too short
    with pytest.raises(Exception):
        patch({"op": "make_nullable", "path": "status", "code": "rm -rf"})  # extra key
