"""Tests for drift detection and the audit facade."""

import json
import random

import pytest

from auditor.audit import audit_batch, audit_records
from auditor.contracts import ContractStore
from auditor.drift import contract_index
from auditor.models import DriftKind, DriftThresholds
from auditor.profiling import ROOT


def make_orders(n, seed=7, status=("paid", "pending"), total_range=(10, 50)):
    """Deterministic synthetic orders shaped like the conftest sample."""
    rng = random.Random(seed)
    return [
        {
            "orderId": i + 1,
            "createdAt": "2024-01-15T10:30:00Z",
            "total": round(rng.uniform(*total_range), 2),
            "status": rng.choice(status),
            "customer": {"email": f"user{i}@example.com", "vip": i % 5 == 0},
            "lines": [{"sku": f"S-{i}", "qty": 1}],
            "note": None if i % 2 else "gift",
        }
        for i in range(n)
    ]


def kinds(report):
    return {(d.kind, d.path) for d in report.field_drifts}


def test_contract_index_uses_aliases_and_containers(orders_contract):
    fields, containers = contract_index(orders_contract, "InferredModelItem")
    assert {"orderId", "createdAt", "customer.email", "lines[].sku"} <= set(fields)
    assert containers == {ROOT, "customer", "lines[]"}


def test_clean_batch_has_no_drift(orders_contract, orders_records):
    report, _ = audit_records(orders_contract, orders_records)
    assert report.is_clean()
    assert report.baseline_rows is None


def test_contract_drift_kinds(orders_contract, orders_records):
    records = orders_records
    records[0]["couponCode"] = "SAVE10"               # new key
    records[0]["customer"]["phone"] = "600123456"     # new nested key
    records[1]["customer"]["email"] = "unknown"       # broken format
    records[1]["orderId"] = "2x"                      # type change
    records[0]["status"] = None                       # null in non-nullable
    for r in records:
        r.pop("createdAt")                            # removed field

    report, _ = audit_records(orders_contract, records)
    found = kinds(report)
    assert (DriftKind.NEW_FIELD, "couponCode") in found
    assert (DriftKind.NEW_FIELD, "customer.phone") in found
    assert (DriftKind.FORMAT_CHANGE, "customer.email") in found
    assert (DriftKind.TYPE_CHANGE, "orderId") in found
    assert (DriftKind.NULLABILITY_CHANGE, "status") in found
    assert (DriftKind.MISSING_FIELD, "createdAt") in found

    by_path = {(d.kind, d.path): d for d in report.field_drifts}
    assert by_path[(DriftKind.TYPE_CHANGE, "orderId")].sample_values == ["2x"]
    assert by_path[(DriftKind.FORMAT_CHANGE, "customer.email")].sample_values == ["unknown"]
    assert by_path[(DriftKind.MISSING_FIELD, "createdAt")].affected_ratio == 1.0
    # Most impactful first
    ratios = [d.affected_ratio or 0 for d in report.field_drifts]
    assert ratios == sorted(ratios, reverse=True)


def test_children_of_new_objects_are_not_reported(orders_contract, orders_records):
    orders_records[0]["shipping"] = {"city": "Madrid", "zip": "28001"}
    report, _ = audit_records(orders_contract, orders_records)
    new_paths = {d.path for d in report.drifts_of(DriftKind.NEW_FIELD)}
    assert new_paths == {"shipping"}


def test_csv_like_strings_are_not_type_changes(orders_contract, orders_records):
    orders_records[0]["orderId"] = "1"  # lax mode coerces it
    report, _ = audit_records(orders_contract, orders_records)
    assert not report.drifts_of(DriftKind.TYPE_CHANGE)


def test_enum_new_value(openapi_contract):
    from schemas import FieldSchema, FieldType

    user = openapi_contract.models["User"]
    user.fields.append(FieldSchema(name="role", type=FieldType.STRING, required=False,
                                   enum_values=["admin", "member"]))
    records = [{"id": i, "name": "n", "email": "a@b.co", "role": "guest" if i < 3 else "member"}
               for i in range(10)]
    report, _ = audit_records(openapi_contract, records, model_name="User")
    enum = report.drifts_of(DriftKind.ENUM_NEW_VALUE)
    assert enum and enum[0].path == "role" and enum[0].sample_values == ["guest"]
    assert enum[0].affected_ratio == pytest.approx(0.3)


def test_baseline_shifts(orders_contract):
    _, baseline = audit_records(orders_contract, make_orders(60))
    drifted = make_orders(150, seed=8, status=("paid", "refunded"), total_range=(200, 400))
    report, _ = audit_records(orders_contract, drifted, baseline=baseline)

    shifts = {d.metric: d for d in report.drifts_of(DriftKind.DISTRIBUTION_SHIFT)}
    assert "median" in shifts and shifts["median"].path == "total"
    assert "categories" in shifts and shifts["categories"].sample_values == ["refunded"]
    volume = report.drifts_of(DriftKind.VOLUME_CHANGE)
    assert volume and volume[0].magnitude == pytest.approx(2.5)
    # Sequential IDs grow between batches: never reported as a median shift
    assert all(d.path != "orderId" for d in report.drifts_of(DriftKind.DISTRIBUTION_SHIFT))


def test_null_rate_and_presence_shifts(orders_contract):
    _, baseline = audit_records(orders_contract, make_orders(60))
    drifted = make_orders(60, seed=9)
    for r in drifted:
        r["note"] = None              # 50% -> 100% null
        r["customer"].pop("vip")      # vip key vanishes in every record
    report, _ = audit_records(orders_contract, drifted, baseline=baseline)
    metrics = {(d.metric, d.path) for d in report.drifts_of(DriftKind.DISTRIBUTION_SHIFT)}
    assert ("null_rate", "note") in metrics
    # A field absent from the whole batch is MISSING_FIELD, not also a presence shift
    assert (DriftKind.MISSING_FIELD, "customer.vip") in kinds(report)
    assert ("presence", "customer.vip") not in metrics


def test_small_batches_skip_distribution_tests(orders_contract, orders_records):
    _, baseline = audit_records(orders_contract, orders_records)
    shifted = json.loads(json.dumps(orders_records))
    for r in shifted:
        r["total"] = r["total"] * 100
    report, _ = audit_records(orders_contract, shifted, baseline=baseline)
    assert not report.drifts_of(DriftKind.DISTRIBUTION_SHIFT)  # 2 rows < min_observations

    loose = DriftThresholds(min_observations=1)
    report, _ = audit_records(orders_contract, shifted, baseline=baseline, thresholds=loose)
    assert report.drifts_of(DriftKind.DISTRIBUTION_SHIFT)


def test_audit_batch_uses_stored_baseline(tmp_path, orders_contract):
    store = ContractStore(tmp_path / "contracts")
    store.save("orders", orders_contract)

    first = tmp_path / "day1.json"
    first.write_text(json.dumps(make_orders(60)), encoding="utf-8")
    report, profile = audit_batch(store, "orders", str(first))
    assert report.is_clean() and report.baseline_rows is None
    assert report.contract_version == 1 and report.validation.contract_name == "orders"

    store.save_baseline("orders", profile, contract_version=1)
    loaded = store.load_baseline("orders")
    assert loaded.record_count == 60
    assert "user1@example.com" not in (tmp_path / "contracts/orders/baseline.json").read_text(encoding="utf-8")

    second = tmp_path / "day2.json"
    second.write_text(json.dumps(make_orders(150, seed=3, total_range=(200, 400))), encoding="utf-8")
    report, _ = audit_batch(store, "orders", str(second))
    assert report.baseline_rows == 60
    assert not report.is_clean()
    assert report.drifts_of(DriftKind.VOLUME_CHANGE)
