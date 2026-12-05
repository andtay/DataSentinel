"""
Labelled evaluation cases for the diagnosis step (10 per classification).

Every case starts from the same synthetic "orders" contract (inferred from a
base batch, with business rules and a baseline) and applies one mutation to a
fresh batch. The real auditor then builds the DriftReport and the redacted
LLM context, so the evaluation exercises exactly what the graph would send.

Labels: ``expected`` is the intended answer; ``acceptable`` also lists
defensible alternatives for genuinely ambiguous cases.
"""

import asyncio
import copy
import json
import random
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from agent.context import render_context
from auditor.audit import audit_records
from auditor.models import DriftReport
from auditor.profiling import BatchProfile, profile_records
from auditor.rules import Rule, parse_rules
from parsers.json_inference_parser import JSONInferenceParser
from schemas import APISchema

RECORD_MODEL = "InferredModelItem"
NOW = datetime(2024, 6, 1, 12, 0, tzinfo=timezone.utc)
BASE_RULES = [
    {"id": "positive_total", "type": "range", "field": "total", "min": 0},
    {"id": "unique_order", "type": "unique", "fields": ["orderId"]},
    {"id": "qty_positive", "type": "range", "field": "items[].qty", "min": 1},
    {"id": "sku_format", "type": "regex", "field": "items[].sku", "pattern": r"S-\d+"},
]

Mutation = Callable[[list[dict[str, Any]], random.Random], list[dict[str, Any]]]


def generate_orders(n: int, start: int = 1, seed: int = 0) -> list[dict[str, Any]]:
    """Deterministic synthetic orders."""
    rng = random.Random(seed)
    orders = []
    for i in range(start, start + n):
        items = [
            {"sku": f"S-{rng.randint(100, 999)}", "qty": rng.randint(1, 3),
             "price": round(rng.uniform(5, 80), 2)}
            for _ in range(rng.randint(1, 2))
        ]
        orders.append({
            "orderId": i,
            "createdAt": (NOW - timedelta(hours=rng.randint(1, 72))).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "total": round(sum(it["qty"] * it["price"] for it in items), 2),
            "currency": "EUR",
            "status": rng.choice(["paid", "pending", "shipped"]),
            "customer": {"email": f"user{i}@example.com", "country": rng.choice(["ES", "FR", "DE"])},
            "items": items,
        })
    return orders


@dataclass(frozen=True)
class EvalCase:
    """One labelled scenario."""

    id: str
    expected: str
    description: str
    mutate: Mutation
    acceptable: frozenset[str] = field(default_factory=frozenset)
    batch_size: int = 60

    @property
    def accepted_labels(self) -> frozenset[str]:
        return self.acceptable | {self.expected}


@dataclass
class BuiltCase:
    """A case materialized through the auditor."""

    case: EvalCase
    api_schema: APISchema
    rules: list[Rule]
    base_records: list[dict[str, Any]]
    records: list[dict[str, Any]]
    report: DriftReport
    context: str


# ----------------------------------------------------------------- helpers


def _some(records, rng, share):
    """Pick a deterministic subset of records (at least one)."""
    k = max(1, round(len(records) * share))
    return rng.sample(records, k)


def _each_item(records):
    for r in records:
        yield from r.get("items", [])


def _m(fn: Callable[[list, random.Random], None]) -> Mutation:
    """Wrap an in-place mutation so it returns the records."""
    def mutate(records, rng):
        fn(records, rng)
        return records
    return mutate


# ------------------------------------------------------------------ cases

BENIGN = [
    EvalCase("benign_new_optional_field", "benign_drift", "30% of orders gain giftWrap=true",
             _m(lambda rs, rng: [r.update(giftWrap=True) for r in _some(rs, rng, 0.3)])),
    EvalCase("benign_new_nested_field", "benign_drift", "half the customers gain a phone",
             _m(lambda rs, rng: [r["customer"].update(phone="+34 600123456") for r in _some(rs, rng, 0.5)])),
    EvalCase("benign_new_item_field", "benign_drift", "items of 40% of orders gain a discount",
             _m(lambda rs, rng: [it.update(discount=0.1) for r in _some(rs, rng, 0.4) for it in r["items"]])),
    EvalCase("benign_new_status_value", "benign_drift", "30% of orders use a new status 'refunded'",
             _m(lambda rs, rng: [r.update(status="refunded") for r in _some(rs, rng, 0.3)])),
    EvalCase("benign_country_nullable", "benign_drift", "25% of customers have country=null",
             _m(lambda rs, rng: [r["customer"].update(country=None) for r in _some(rs, rng, 0.25)]),
             acceptable=frozenset({"noisy_data"})),
    EvalCase("benign_new_currency", "benign_drift", "40% of orders are in USD",
             _m(lambda rs, rng: [r.update(currency="USD") for r in _some(rs, rng, 0.4)])),
    EvalCase("benign_volume_up", "benign_drift", "same shape, 2.5x volume",
             lambda rs, rng: rs, batch_size=150),
    EvalCase("benign_status_mix_shift", "benign_drift", "80% of orders now pending",
             _m(lambda rs, rng: [r.update(status="pending") for r in _some(rs, rng, 0.8)])),
    EvalCase("benign_decimal_quantities", "benign_drift", "30% of orders have fractional qty",
             _m(lambda rs, rng: [it.update(qty=1.5) for r in _some(rs, rng, 0.3) for it in r["items"]])),
    EvalCase("benign_new_object_field", "benign_drift", "40% of orders gain a shipping object",
             _m(lambda rs, rng: [r.update(shipping={"method": "express", "cost": 4.99})
                                 for r in _some(rs, rng, 0.4)])),
]

BREAKING = [
    EvalCase("breaking_id_to_uuid", "breaking_change", "every orderId becomes a UUID string",
             _m(lambda rs, rng: [r.update(orderId=str(uuid.UUID(int=rng.getrandbits(128)))) for r in rs])),
    EvalCase("breaking_total_renamed", "breaking_change", "total renamed to amount everywhere",
             _m(lambda rs, rng: [r.update(amount=r.pop("total")) for r in rs])),
    EvalCase("breaking_created_epoch", "breaking_change", "createdAt becomes an epoch integer",
             _m(lambda rs, rng: [r.update(createdAt=1717243200 - i * 60) for i, r in enumerate(rs)])),
    EvalCase("breaking_customer_flattened", "breaking_change", "customer object flattened to top-level keys",
             _m(lambda rs, rng: [r.update(customerEmail=r["customer"]["email"],
                                          customerCountry=r.pop("customer")["country"]) for r in rs])),
    EvalCase("breaking_items_removed", "breaking_change", "items list removed from every order",
             _m(lambda rs, rng: [r.pop("items") for r in rs])),
    EvalCase("breaking_status_numeric", "breaking_change", "status becomes a numeric code",
             _m(lambda rs, rng: [r.update(status={"paid": 1, "pending": 2, "shipped": 3}[r["status"]]) for r in rs])),
    EvalCase("breaking_total_with_currency", "breaking_change", "total becomes a string like '12.50 EUR'",
             _m(lambda rs, rng: [r.update(total=f"{r['total']:.2f} EUR") for r in rs])),
    EvalCase("breaking_email_removed", "breaking_change", "customer.email missing everywhere",
             _m(lambda rs, rng: [r["customer"].pop("email") for r in rs])),
    EvalCase("breaking_qty_with_units", "breaking_change", "qty becomes a string like '2 units'",
             _m(lambda rs, rng: [it.update(qty=f"{it['qty']} units") for it in _each_item(rs)])),
    EvalCase("breaking_volume_collapse", "breaking_change", "only 3 orders arrive (vs 60)",
             lambda rs, rng: rs, batch_size=3, acceptable=frozenset({"noisy_data"})),
]

NOISY = [
    EvalCase("noisy_negative_totals", "noisy_data", "2 orders with a negative total",
             _m(lambda rs, rng: [r.update(total=-abs(r["total"])) for r in rng.sample(rs, 2)])),
    EvalCase("noisy_bad_emails", "noisy_data", "2 customers with email 'n/a'",
             _m(lambda rs, rng: [r["customer"].update(email="n/a") for r in rng.sample(rs, 2)])),
    EvalCase("noisy_id_typos", "noisy_data", "2 orderIds with a stray letter",
             _m(lambda rs, rng: [r.update(orderId=f"{r['orderId']}x") for r in rng.sample(rs, 2)])),
    EvalCase("noisy_status_nulls", "noisy_data", "3 orders with status=null",
             _m(lambda rs, rng: [r.update(status=None) for r in rng.sample(rs, 3)]),
             acceptable=frozenset({"benign_drift"})),
    EvalCase("noisy_duplicate_ids", "noisy_data", "3 orders duplicate another orderId",
             _m(lambda rs, rng: [r.update(orderId=rs[0]["orderId"]) for r in rs[1:4]])),
    EvalCase("noisy_zero_quantities", "noisy_data", "2 items with qty=0",
             _m(lambda rs, rng: [r["items"][0].update(qty=0) for r in rng.sample(rs, 2)])),
    EvalCase("noisy_bad_dates", "noisy_data", "2 orders with createdAt='not a date'",
             _m(lambda rs, rng: [r.update(createdAt="not a date") for r in rng.sample(rs, 2)])),
    EvalCase("noisy_missing_currency", "noisy_data", "3 orders without currency",
             _m(lambda rs, rng: [r.pop("currency") for r in rng.sample(rs, 3)])),
    EvalCase("noisy_debug_key", "noisy_data", "3 orders carry a stray '_debug' key",
             _m(lambda rs, rng: [r.update(_debug="trace-123") for r in rng.sample(rs, 3)]),
             acceptable=frozenset({"benign_drift"})),
    EvalCase("noisy_empty_skus", "noisy_data", "3 items with an empty sku",
             _m(lambda rs, rng: [r["items"][0].update(sku="") for r in rng.sample(rs, 3)])),
]

ALL_CASES: list[EvalCase] = BENIGN + BREAKING + NOISY


# ----------------------------------------------------------------- building


@lru_cache(maxsize=1)
def _base() -> tuple[str, str, str]:
    """Contract, rules and baseline built once (JSON strings: immutable cache)."""
    base_records = generate_orders(60, start=1, seed=0)
    with tempfile.TemporaryDirectory(prefix="datasentinel_eval_") as tmp:
        sample = Path(tmp) / "base.json"
        sample.write_text(json.dumps(base_records), encoding="utf-8")
        api = asyncio.run(JSONInferenceParser(str(sample)).parse())
    baseline = profile_records(base_records)
    return api.model_dump_json(), json.dumps(base_records), baseline.model_dump_json()


def build_case(case: EvalCase) -> BuiltCase:
    """Materialize a case: mutated batch, DriftReport and LLM context."""
    api_json, base_json, baseline_json = _base()
    api = APISchema.model_validate_json(api_json)
    base_records = json.loads(base_json)
    baseline = BatchProfile.model_validate_json(baseline_json)
    rules = parse_rules(BASE_RULES)

    rng = random.Random(case.id)  # per-case deterministic randomness
    seed = sum(map(ord, case.id))
    records = case.mutate(copy.deepcopy(generate_orders(case.batch_size, start=61, seed=seed)), rng)

    report, _ = audit_records(
        api, records, model_name=RECORD_MODEL, baseline=baseline, rules=rules, now=NOW
    )
    report = report.model_copy(update={"contract_name": "orders", "contract_version": 1})
    context = render_context(report, api, rules)
    return BuiltCase(case, api, rules, base_records, records, report, context)
