"""Tests for the versioned contract store and record-model resolution."""

import json

import pytest

from auditor.contracts import ContractStore, resolve_record_model
from core.exceptions import AuditError


def test_save_and_load_roundtrip(tmp_path, orders_contract):
    store = ContractStore(tmp_path)
    assert store.save("orders", orders_contract, note="initial") == 1

    loaded, version = store.load("orders")
    assert version == 1
    assert loaded == orders_contract  # lossless JSON round-trip

    envelope = json.loads((tmp_path / "orders" / "v1.json").read_text(encoding="utf-8"))
    assert envelope["note"] == "initial" and envelope["format_version"] == 1


def test_versions_are_append_only(tmp_path, orders_contract):
    store = ContractStore(tmp_path)
    store.save("orders", orders_contract)
    changed = orders_contract.model_copy(update={"version": "2.0.0"})
    assert store.save("orders", changed) == 2

    assert store.versions("orders") == [1, 2]
    assert store.load("orders")[0].version == "2.0.0"  # latest by default
    assert store.load("orders", 1)[0].version == orders_contract.version
    assert store.list_contracts() == ["orders"]


def test_missing_contract_and_version(tmp_path, orders_contract):
    store = ContractStore(tmp_path)
    with pytest.raises(AuditError, match="does not exist"):
        store.load("nope")
    store.save("orders", orders_contract)
    with pytest.raises(AuditError, match="no version 7"):
        store.load("orders", 7)


@pytest.mark.parametrize("bad_name", ["../escape", "a/b", "", ".hidden", "x" * 101])
def test_rejects_unsafe_names(tmp_path, orders_contract, bad_name):
    with pytest.raises(AuditError, match="Invalid contract name"):
        ContractStore(tmp_path).save(bad_name, orders_contract)


def test_corrupt_file_is_reported(tmp_path):
    (tmp_path / "orders").mkdir()
    (tmp_path / "orders" / "v1.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(AuditError, match="Corrupt contract"):
        ContractStore(tmp_path).load("orders")


def test_resolve_record_model(orders_contract, openapi_contract):
    # Single endpoint -> its response model
    assert resolve_record_model(orders_contract) == "InferredModelItem"
    # Explicit model
    assert resolve_record_model(openapi_contract, "User") == "User"
    with pytest.raises(AuditError, match="not part of the contract"):
        resolve_record_model(openapi_contract, "Ghost")


def test_resolve_record_model_ambiguous():
    from schemas import APISchema, Endpoint, FieldSchema, FieldType, ModelSchema

    a = ModelSchema(name="A", fields=[FieldSchema(name="x", type=FieldType.STRING)])
    b = ModelSchema(name="B", fields=[FieldSchema(name="y", type=FieldType.STRING)])
    api = APISchema(
        title="t", version="1", base_url="http://x",
        endpoints=[
            Endpoint(path="/a", method="GET", response_model=a),
            Endpoint(path="/b", method="GET", response_model=b),
        ],
        models={"A": a, "B": b},
    )
    with pytest.raises(AuditError, match="pass model_name"):
        resolve_record_model(api)
