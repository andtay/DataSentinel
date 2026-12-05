"""Tests for deterministic patch verification (sandbox)."""

import json

import pytest

from auditor.contracts import ContractStore, MAX_GOLDEN_RECORDS
from auditor.models import ContractPatch
from auditor.sandbox import verify_patch, verify_patch_in_store
from core.exceptions import AuditError

MODEL = "InferredModelItem"


def patch(*ops, base_version=1):
    return ContractPatch(
        base_version=base_version, record_model=MODEL,
        ops=[{"reason": "test reason", **op} for op in ops],
    )


@pytest.fixture
def drifted(orders_records):
    """Batch where status became null and a new key appeared."""
    records = json.loads(json.dumps(orders_records))
    records[0]["status"] = None
    records[0]["couponCode"] = "SAVE10"
    return records


def verify(contract, patch_, records, classification="benign_drift", golden=None, rules=None, **kw):
    return verify_patch(
        contract, rules or [], patch_, records,
        classification=classification, contract_version=1,
        golden=golden, run_tests=False, **kw,
    )


def test_good_patch_passes(orders_contract, orders_records, drifted):
    result = verify(orders_contract, patch(
        {"op": "make_nullable", "path": "status"},
        {"op": "add_field", "path": "couponCode", "field_type": "string"},
    ), drifted, golden={"day1": orders_records})
    assert result.passed, result.failure_summary
    assert result.current_error_rate == 0.0
    assert set(result.checks) == {
        "base_version", "policy", "patch_applies", "models_import", "current_batch", "golden_batches",
    }
    assert result.skipped == ["generated_tests"]


def test_incomplete_patch_fails_on_current_batch(orders_contract, drifted):
    result = verify(orders_contract, patch(
        {"op": "add_field", "path": "couponCode", "field_type": "string"}), drifted)
    assert not result.passed and result.checks["current_batch"] is False
    assert "status string_type" in result.failure_summary
    assert result.skipped == ["golden_batches", "generated_tests"]


def test_new_rule_breaking_golden_fails(orders_contract, orders_records, drifted):
    result = verify(orders_contract, patch(
        {"op": "make_nullable", "path": "status"},
        {"op": "add_rule", "rule": {"id": "small", "type": "range", "field": "total", "max": 10}},
    ), drifted, golden={"day1": orders_records})
    assert result.checks["golden_batches"] is False
    assert result.golden_failures == {"day1": 1}
    assert "small" in result.failure_summary


def test_freshness_rules_are_not_replayed_on_golden(orders_contract, orders_records, drifted):
    from datetime import datetime, timezone

    result = verify(orders_contract, patch(
        {"op": "make_nullable", "path": "status"},
        {"op": "add_rule", "rule": {"id": "fresh", "type": "freshness", "field": "createdAt", "max_age": "7d"}},
    ), drifted, golden={"old": orders_records}, now=datetime(2024, 1, 17, tzinfo=timezone.utc))
    assert result.passed, result.failure_summary  # golden data is old by definition


def test_structural_checks_short_circuit(orders_contract, drifted):
    stale = verify(orders_contract, patch({"op": "make_nullable", "path": "status"}, base_version=2), drifted)
    assert stale.checks["base_version"] is False and "models_import" not in stale.checks

    bad = verify(orders_contract, patch({"op": "make_optional", "path": "ghost"}), drifted)
    assert bad.checks["patch_applies"] is False and "ghost" in bad.failure_summary

    typo_rule = verify(orders_contract, patch(
        {"op": "add_rule", "rule": {"id": "t", "type": "not_null", "field": "totl"}}), drifted)
    assert typo_rule.checks["patch_applies"] is False


def test_noisy_data_policy_and_quarantine_check(orders_contract, drifted):
    loosen = verify(orders_contract, patch({"op": "make_nullable", "path": "status"}), drifted, "noisy_data")
    assert loosen.checks["policy"] is False

    quarantine = verify(orders_contract, patch(
        {"op": "add_rule", "rule": {"id": "status_set", "type": "not_null", "field": "status"}}),
        drifted, "noisy_data")
    assert quarantine.passed, quarantine.failure_summary

    useless = verify(orders_contract, patch(
        {"op": "add_rule", "rule": {"id": "pos", "type": "range", "field": "total", "min": 0}}),
        drifted, "noisy_data")
    assert useless.checks["current_batch"] is False
    assert "do not flag" in useless.failure_summary


def test_golden_store(tmp_path, orders_contract, orders_records):
    store = ContractStore(tmp_path)
    store.save("orders", orders_contract)
    store.add_golden("orders", orders_records * 300, "big")
    assert len(store.list_golden("orders")["big"]) == MAX_GOLDEN_RECORDS
    with pytest.raises(AuditError, match="already exists"):
        store.add_golden("orders", orders_records, "big")
    with pytest.raises(AuditError, match="Invalid golden"):
        store.add_golden("orders", orders_records, "../x")
    assert store.list_golden("other") == {}


@pytest.mark.integration
def test_verify_in_store_runs_generated_tests(tmp_path, orders_contract, orders_records, drifted):
    """Full verification against the store, including the regenerated pytest suite."""
    store = ContractStore(tmp_path)
    store.save("orders", orders_contract)
    store.add_golden("orders", orders_records, "day1")

    result = verify_patch_in_store(store, "orders", patch(
        {"op": "make_nullable", "path": "status"},
        {"op": "add_field", "path": "couponCode", "field_type": "string"},
    ), drifted, classification="breaking_change")
    assert result.passed, result.failure_summary
    assert result.checks["generated_tests"] is True and result.skipped == []
