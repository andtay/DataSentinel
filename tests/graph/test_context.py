"""Tests for the deterministic LLM context renderer."""

import json

from agent.context import render_context
from auditor.audit import audit_records
from auditor.rules import parse_rules
from tests.graph.conftest import make_orders


def _contract(store):
    api, _ = store.load("orders")
    return api


def test_context_sections_rules_and_enums(store):
    api = _contract(store)
    status = next(f for f in api.models["InferredModelItem"].fields if f.name == "status")
    status.enum_values = ["paid", "pending"]
    rules = parse_rules([
        {"id": "small_orders", "type": "range", "field": "total", "max": 20},
        {"id": "known_status", "type": "allowed_values", "field": "status",
         "values": ["paid"], "severity": "warning"},
    ])
    records = make_orders(30)
    records[0]["total"] = "lots"

    report, _ = audit_records(api, records, rules=rules)
    report = report.model_copy(update={"contract_name": "orders", "contract_version": 1})
    text = render_context(report, api, rules)

    assert text.startswith("# Contract orders v1 — record model InferredModelItem")
    assert "Batch: 30 rows (no baseline)" in text
    assert "- status: string (required, enum=['paid', 'pending'])" in text
    assert "## Validation: 1/30 records invalid" in text
    assert "[type_change] total" in text and "'lots'" in text
    assert "[error] small_orders (range on total)" in text
    assert "[warning] known_status" in text
    assert "## Existing rules" in text and "- small_orders: range" in text
    assert "user1@example.com" not in text


def test_context_is_capped(store):
    api = _contract(store)
    records = make_orders(5)
    for i, r in enumerate(records):
        r.update({f"extraField{j}": "x" * 50 for j in range(200)})  # hundreds of new keys
    report, _ = audit_records(api, records)
    text = render_context(report, api, max_chars=2_000)
    assert len(text) <= 2_000
    assert text.endswith("[context truncated]")
    assert json.dumps(records[0]["customer"]) not in text
