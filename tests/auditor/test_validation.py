"""Tests for runtime model loading and batch validation."""

import json

import pytest

from auditor.contracts import ContractStore
from auditor.runtime_models import load_contract_models
from auditor.validation import (
    error_path,
    validate_against_contract,
    validate_batch,
    validate_records,
)
from core.exceptions import AuditError


@pytest.mark.parametrize(
    "loc, expected",
    [
        (("products", 3, "price"), "products[].price"),
        (("lines", 0), "lines[]"),
        ((), "<root>"),
        (("name",), "name"),
    ],
)
def test_error_path(loc, expected):
    assert error_path(loc) == expected


def test_runtime_models_are_generated_and_cached(orders_contract):
    models = load_contract_models(orders_contract)
    item = models.get("InferredModelItem")
    # Same generated code as models.py: aliases accept the API's camelCase keys
    assert item.model_fields["order_id"].alias == "orderId"
    # Cached by content: the same contract reuses the imported module
    assert load_contract_models(orders_contract).module_name == models.module_name
    with pytest.raises(AuditError, match="not part of the contract"):
        models.get("Ghost")


def test_clean_batch(orders_contract, orders_records):
    summary = validate_against_contract(orders_contract, orders_records)
    assert summary.model_name == "InferredModelItem"
    assert (summary.total_records, summary.invalid_records) == (2, 0)
    assert summary.is_valid and summary.error_rate == 0.0
    assert summary.error_groups == []


def test_drifted_batch_groups_errors(orders_contract, orders_records):
    records = orders_records + json.loads(json.dumps(orders_records))  # 4 records
    records[0]["total"] = "free"                 # type change
    records[1].pop("orderId")                    # missing required key
    records[2]["customer"]["email"] = "nope"     # format broken (nested)
    records[3]["lines"] = [{"sku": "B", "qty": "many"}]  # nested list item

    summary = validate_against_contract(orders_contract, records)
    assert summary.total_records == 4
    assert summary.invalid_records == 4
    assert summary.error_rate == 1.0

    groups = {(g.path, g.error_type): g for g in summary.error_groups}
    assert ("total", "float_parsing") in groups
    assert ("orderId", "missing") in groups               # alias path, not snake_case
    assert ("customer.email", "value_error") in groups
    assert ("lines[].qty", "int_parsing") in groups
    assert groups[("orderId", "missing")].example_records == [1]


def test_null_rules_follow_nullable(orders_contract, orders_records):
    # "note" is always present and sometimes null -> required + nullable
    orders_records[0]["note"] = None
    assert validate_against_contract(orders_contract, orders_records).is_valid

    orders_records[0].pop("note")  # absence is a violation
    summary = validate_against_contract(orders_contract, orders_records)
    assert [(g.path, g.error_type) for g in summary.error_groups] == [("note", "missing")]


def test_new_fields_are_not_validation_errors(orders_contract, orders_records):
    # Unknown keys are schema drift (reported by the drift step), not errors
    orders_records[0]["couponCode"] = "X"
    assert validate_against_contract(orders_contract, orders_records).is_valid


def test_strict_mode_disables_coercion(orders_contract, orders_records):
    orders_records[0]["orderId"] = "1"
    assert validate_against_contract(orders_contract, orders_records).is_valid
    strict = validate_against_contract(orders_contract, orders_records, strict=True)
    assert not strict.is_valid


def test_non_dict_records_and_truncation(orders_contract):
    models = load_contract_models(orders_contract)
    item = models.get("InferredModelItem")
    summary = validate_records(item, [42, "x", None], max_groups=1)
    assert summary.invalid_records == 3
    assert summary.error_groups[0].path == "<root>"
    assert len(summary.error_groups) == 1


def test_validate_batch_end_to_end(tmp_path, orders_contract, orders_records):
    store = ContractStore(tmp_path / "contracts")
    store.save("orders", orders_contract)

    batch = tmp_path / "batch.jsonl"
    orders_records[1]["status"] = None  # status was never null in the sample
    batch.write_text("\n".join(json.dumps(r) for r in orders_records), encoding="utf-8")

    summary = validate_batch(store, "orders", str(batch))
    assert summary.contract_name == "orders" and summary.contract_version == 1
    assert summary.invalid_records == 1
    assert summary.error_groups[0].path == "status"


def test_openapi_contract_with_explicit_model(openapi_contract):
    records = [
        {"id": 1, "name": "Ada", "email": "ada@example.com"},
        {"id": "x", "name": "", "email": "bad"},
    ]
    summary = validate_against_contract(openapi_contract, records, model_name="User")
    assert summary.invalid_records == 1
    paths = {g.path for g in summary.error_groups}
    assert {"id", "email", "name"} <= paths  # name has minLength=1 in the spec
