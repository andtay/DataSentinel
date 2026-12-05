"""Tests for declarative business rules."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from auditor.audit import audit_batch, audit_records
from auditor.contracts import ContractStore
from auditor.rules import (
    evaluate_rule,
    evaluate_rules,
    iter_values,
    load_rules_file,
    parse_duration,
    parse_rules,
)
from core.exceptions import AuditError

NOW = datetime(2024, 1, 16, 12, 0, tzinfo=timezone.utc)


def one(rule_dict, records, now=NOW):
    """Evaluate a single rule given as a dict."""
    return evaluate_rule(parse_rules([rule_dict])[0], records, now)


# ------------------------------------------------------------------ parsing


def test_parse_and_reject_invalid_rules():
    rules = parse_rules([
        {"id": "r1", "type": "range", "field": "total", "min": 0},
        {"id": "r2", "type": "allowed_values", "field": "status", "values": ["paid"]},
    ])
    assert [r.type for r in rules] == ["range", "allowed_values"]
    assert parse_rules(None) == []

    bad = [
        [{"id": "x", "type": "range", "field": "total"}],                     # no bounds
        [{"id": "x", "type": "range", "field": "t", "min": 5, "max": 1}],     # min > max
        [{"id": "x", "type": "regex", "field": "t", "pattern": "("}],         # bad regex
        [{"id": "x", "type": "freshness", "field": "t", "max_age": "soon"}],  # bad duration
        [{"id": "x", "type": "teleport", "field": "t"}],                      # unknown type
        [{"id": "x", "type": "not_null", "field": "t", "sql": "DROP"}],       # extra key
        [{"id": "x", "type": "compare", "field": "a.b", "op": "lt", "other_field": "c"}],
        [{"id": "x", "type": "unique", "fields": ["a", "b.c"]}],
    ]
    for case in bad:
        with pytest.raises(AuditError, match="Invalid rules"):
            parse_rules(case)

    with pytest.raises(AuditError, match="Duplicate rule ids"):
        parse_rules([{"id": "d", "type": "not_null", "field": "a"}] * 2)


def test_load_rules_file_yaml(tmp_path):
    f = tmp_path / "rules.yaml"
    f.write_text(
        "- id: total_positive\n  type: range\n  field: total\n  min: 0\n"
        "- id: known_status\n  type: allowed_values\n  field: status\n"
        "  values: [paid, pending]\n  severity: warning\n",
        encoding="utf-8",
    )
    rules = load_rules_file(f)
    assert [r.id for r in rules] == ["total_positive", "known_status"]
    assert rules[1].severity == "warning"
    with pytest.raises(AuditError, match="not found"):
        load_rules_file(tmp_path / "nope.yaml")


def test_parse_duration():
    assert parse_duration("90s") == timedelta(seconds=90)
    assert parse_duration("24h") == timedelta(hours=24)
    assert parse_duration("2w") == timedelta(weeks=2)


def test_iter_values_paths(orders_records):
    assert list(iter_values(orders_records, "total")) == [19.5, 5]
    assert list(iter_values(orders_records, "customer.vip")) == [True, False]
    assert list(iter_values(orders_records, "lines[].qty")) == [2]


# --------------------------------------------------------------- evaluation


def test_field_rules(orders_records):
    orders_records[1]["total"] = -3
    v = one({"id": "pos", "type": "range", "field": "total", "min": 0}, orders_records)
    assert (v.checked, v.failing, v.sample_values) == (2, 1, ["-3"])

    v = one({"id": "st", "type": "allowed_values", "field": "status", "values": ["paid"]}, orders_records)
    assert v.sample_values == ["pending"] and v.failing_ratio == 0.5

    v = one({"id": "sku", "type": "regex", "field": "lines[].sku", "pattern": r"[A-Z]-\d+"}, orders_records)
    assert v is None

    v = one({"id": "len", "type": "length", "field": "status", "max_length": 4}, orders_records)
    assert v.sample_values == ["pending"]

    v = one({"id": "nn", "type": "not_null", "field": "note"}, orders_records)
    assert (v.checked, v.failing) == (2, 1)


def test_null_and_missing_are_skipped_by_field_rules(orders_records):
    orders_records[0]["total"] = None
    orders_records[1].pop("total")
    assert one({"id": "pos", "type": "range", "field": "total", "min": 100}, orders_records) is None


def test_tolerance_and_severity(orders_records):
    rule = {"id": "st", "type": "allowed_values", "field": "status", "values": ["paid"],
            "max_failing_ratio": 0.5, "severity": "warning"}
    assert one(rule, orders_records) is None  # 50% failing is tolerated
    rule["max_failing_ratio"] = 0.4
    assert one(rule, orders_records).severity == "warning"


def test_unique_and_compare(orders_records):
    orders_records[1]["orderId"] = 1
    v = one({"id": "u", "type": "unique", "fields": ["orderId"]}, orders_records)
    assert v.failing == 1 and v.sample_values == ["1"]
    composite = one({"id": "u2", "type": "unique", "fields": ["orderId", "status"]}, orders_records)
    assert composite is None  # (1, paid) and (1, pending) differ

    for r in orders_records:
        r["paidAt"] = "2024-01-15T09:00:00Z"   # before createdAt in record 0
    v = one({"id": "c", "type": "compare", "field": "paidAt", "op": "ge",
             "other_field": "createdAt"}, orders_records)
    assert (v.checked, v.failing) == (2, 2)


def test_freshness_and_row_count(orders_records):
    fresh = {"id": "f", "type": "freshness", "field": "createdAt", "max_age": "24h"}
    assert one(fresh, orders_records) is None                     # newest is 4h old
    stale = one(fresh, orders_records, now=NOW + timedelta(days=3))
    assert stale is not None and "old" in stale.message

    v = one({"id": "rc", "type": "row_count", "min": 10}, orders_records)
    assert v.sample_values == ["2"]


def test_evaluate_rules_orders_errors_first(orders_records):
    rules = parse_rules([
        {"id": "w", "type": "allowed_values", "field": "status", "values": ["paid"], "severity": "warning"},
        {"id": "e", "type": "range", "field": "total", "max": 10},
    ])
    assert [v.rule_id for v in evaluate_rules(rules, orders_records, NOW)] == ["e", "w"]


def test_samples_are_redacted():
    records = [{"email": "jane@example.com"}]
    v = one({"id": "x", "type": "allowed_values", "field": "email", "values": ["a"]}, records)
    assert v.sample_values[0].endswith("@example.com") and "jane" not in v.sample_values[0]


# ------------------------------------------------------- audit integration


def test_rules_in_audit_records(orders_contract, orders_records):
    rules = parse_rules([{"id": "big", "type": "range", "field": "total", "min": 10}])
    report, _ = audit_records(orders_contract, orders_records, rules=rules, now=NOW)
    assert not report.is_clean()
    assert [v.rule_id for v in report.rule_violations] == ["big"]

    typo = parse_rules([{"id": "t", "type": "not_null", "field": "totl"}])
    with pytest.raises(AuditError, match="not in the contract"):
        audit_records(orders_contract, orders_records, rules=typo)


def test_rules_are_versioned_with_the_contract(tmp_path, orders_contract, orders_records):
    store = ContractStore(tmp_path)
    store.save("orders", orders_contract)  # v1: no rules
    rules = parse_rules([{"id": "big", "type": "range", "field": "total", "min": 10}])
    store.save("orders", orders_contract, note="add rule", rules=rules)  # v2

    assert store.load_rules("orders", 1) == []
    assert [r.id for r in store.load_rules("orders")] == ["big"]

    batch = tmp_path / "batch.json"
    batch.write_text(json.dumps(orders_records), encoding="utf-8")
    report_v1, _ = audit_batch(store, "orders", str(batch), version=1)
    report_v2, _ = audit_batch(store, "orders", str(batch))
    assert report_v1.is_clean()
    assert report_v2.contract_version == 2 and report_v2.rule_violations[0].rule_id == "big"
