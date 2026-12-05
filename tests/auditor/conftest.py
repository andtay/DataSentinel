"""Shared fixtures for the auditor tests (no network, no LLM)."""

import asyncio
import json
from pathlib import Path

import pytest

from auditor.runtime_models import clear_cache
from parsers.json_inference_parser import JSONInferenceParser
from parsers.openapi_parser import OpenAPIParser

REPO_ROOT = Path(__file__).resolve().parents[2]

ORDERS_SAMPLE = [
    {
        "orderId": 1,
        "createdAt": "2024-01-15T10:30:00Z",
        "total": 19.5,
        "status": "paid",
        "customer": {"email": "a@example.com", "vip": True},
        "lines": [{"sku": "A-1", "qty": 2}],
        "note": None,
    },
    {
        "orderId": 2,
        "createdAt": "2024-01-16T08:00:00Z",
        "total": 5,
        "status": "pending",
        "customer": {"email": "b@example.com", "vip": False},
        "lines": [],
        "note": "gift",
    },
]


@pytest.fixture(autouse=True)
def _fresh_model_cache():
    """Isolate the runtime model cache between tests."""
    clear_cache()
    yield
    clear_cache()


@pytest.fixture
def orders_contract(tmp_path):
    """Contract inferred from ORDERS_SAMPLE (record model: InferredModelItem)."""
    sample = tmp_path / "orders_sample.json"
    sample.write_text(json.dumps(ORDERS_SAMPLE), encoding="utf-8")
    return asyncio.run(JSONInferenceParser(str(sample)).parse())


@pytest.fixture
def openapi_contract():
    """Contract parsed from the bundled OpenAPI fixture (several endpoints)."""
    return asyncio.run(OpenAPIParser(str(REPO_ROOT / "tests/fixtures/sample_openapi.yaml")).parse())


@pytest.fixture
def orders_records():
    """Fresh deep copy of the sample records (tests mutate them)."""
    return json.loads(json.dumps(ORDERS_SAMPLE))
