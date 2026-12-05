"""Fixtures for graph tests: a stored contract, batches and a scripted diagnoser."""

import asyncio
import json
import random
from pathlib import Path

import pytest

from agent.schemas import Diagnosis, DiagnosisRequest
from auditor.contracts import ContractStore
from auditor.runtime_models import clear_cache
from graph import AuditDeps, build_graph
from parsers.json_inference_parser import JSONInferenceParser


def make_orders(n, start=1, seed=1):
    """Deterministic orders: orderId, total, status, customer email."""
    rng = random.Random(seed)
    return [
        {
            "orderId": i,
            "total": round(rng.uniform(10, 50), 2),
            "status": rng.choice(["paid", "pending"]),
            "customer": {"email": f"user{i}@example.com"},
        }
        for i in range(start, start + n)
    ]


class FakeDiagnoser:
    """Returns scripted diagnoses (or raises scripted exceptions) in order."""

    def __init__(self, *script):
        self.script = list(script)
        self.requests: list[DiagnosisRequest] = []

    def diagnose(self, request: DiagnosisRequest) -> Diagnosis:
        self.requests.append(request)
        step = self.script[min(len(self.requests), len(self.script)) - 1]
        if isinstance(step, Exception):
            raise step
        return Diagnosis.model_validate(step)


def diagnosis(classification="benign_drift", ops=(), severity="medium", **extra):
    """Build a diagnosis dict with sensible defaults."""
    return {
        "classification": classification,
        "severity": severity,
        "rationale": "Upstream started sending null statuses and a coupon code.",
        "affected_paths": ["status", "couponCode"],
        "ops": [{"reason": "test reason", **op} for op in ops],
        "confidence": 0.8,
        **extra,
    }


FULL_FIX = (
    {"op": "make_nullable", "path": "status"},
    {"op": "add_field", "path": "couponCode", "field_type": "string"},
)
PARTIAL_FIX = ({"op": "add_field", "path": "couponCode", "field_type": "string"},)


@pytest.fixture(autouse=True)
def _fresh_model_cache():
    clear_cache()
    yield
    clear_cache()


@pytest.fixture
def store(tmp_path) -> ContractStore:
    """Contract 'orders' v1 inferred from 40 orders, with that batch as golden."""
    day1 = make_orders(40)
    sample = tmp_path / "day1.json"
    sample.write_text(json.dumps(day1), encoding="utf-8")
    api = asyncio.run(JSONInferenceParser(str(sample)).parse())
    store = ContractStore(tmp_path / "contracts")
    store.save("orders", api, note="initial")
    store.add_golden("orders", day1, "day1")
    return store


@pytest.fixture
def clean_batch(tmp_path) -> Path:
    path = tmp_path / "clean.json"
    path.write_text(json.dumps(make_orders(40, start=41, seed=2)), encoding="utf-8")
    return path


@pytest.fixture
def drifted_batch(tmp_path) -> Path:
    """status null in 10 records and a new couponCode key."""
    records = make_orders(40, start=81, seed=3)
    for r in records[:10]:
        r["status"] = None
        r["couponCode"] = "SAVE10"
    path = tmp_path / "drifted.json"
    path.write_text(json.dumps(records), encoding="utf-8")
    return path


@pytest.fixture
def make_graph(store):
    """Factory: graph bound to the store and a scripted diagnoser."""
    def factory(*script):
        diagnoser = FakeDiagnoser(*script)
        deps = AuditDeps(store=store, diagnoser=diagnoser, run_generated_tests=False)
        return build_graph(deps), diagnoser
    return factory
