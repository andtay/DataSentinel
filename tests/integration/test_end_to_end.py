"""
End-to-end regression tests: parse -> generate -> pytest on the generated code.

Each case runs the real CLI into a temporary directory and then runs the
generated test suite in a subprocess. This is the check that catches broken
templates (e.g. JSON literals in Python code), unresolved response models,
dangling nested models and misconfigured async fixtures.
"""

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = REPO_ROOT / "tests" / "fixtures"

NESTED_OPENAPI = """\
openapi: 3.0.0
info: {title: Nested, version: "1"}
servers: [{url: "https://api.example.test"}]
paths:
  /orders:
    get:
      operationId: listOrders
      responses:
        "200":
          description: ok
          content:
            application/json:
              schema: {type: array, items: {$ref: "#/components/schemas/Order"}}
  /orders/{id}:
    get:
      operationId: getOrder
      parameters: [{name: id, in: path, required: true, schema: {type: integer}}]
      responses:
        "200":
          description: ok
          content:
            application/json:
              schema: {$ref: "#/components/schemas/Order"}
components:
  schemas:
    Address:
      type: object
      properties: {city: {type: string}}
    Order:
      type: object
      required: [id]
      properties:
        id: {type: integer}
        shippingAddress: {$ref: "#/components/schemas/Address"}
        lines:
          type: array
          items: {type: object, properties: {sku: {type: string}}}
"""


def _run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess:
    """Run a command and capture its output as text."""
    return subprocess.run(
        cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300,
    )


def _generate(source: Path, output_dir: Path) -> None:
    """Run the DataSentinel CLI and fail with its log on error."""
    result = _run(
        [sys.executable, str(REPO_ROOT / "auto_sentinel.py"), "--api", str(source),
         "--output", str(output_dir)],
        cwd=REPO_ROOT,
    )
    assert result.returncode == 0, f"Generation failed:\n{result.stderr[-4000:]}"


def _run_generated_tests(output_dir: Path) -> None:
    """Run the generated pytest suite inside output_dir."""
    result = _run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_api.py"],
        cwd=output_dir,
    )
    assert result.returncode == 0, (
        f"Generated tests failed:\n{result.stdout[-4000:]}\n{result.stderr[-2000:]}"
    )


@pytest.mark.integration
def test_openapi_spec_end_to_end(tmp_path):
    """OpenAPI: $ref responses resolve to real models and generated tests pass."""
    out = tmp_path / "openapi"
    _generate(FIXTURES / "sample_openapi.yaml", out)

    validators = (out / "validators.py").read_text(encoding="utf-8")
    assert "No model defined" not in validators
    assert "TypeAdapter(List[User]).validate_python(data)" in validators
    assert "User.model_validate(data)" in validators

    _run_generated_tests(out)


@pytest.mark.integration
def test_openapi_nested_objects_end_to_end(tmp_path):
    """OpenAPI: nested $ref and inline objects become real nested models."""
    spec = tmp_path / "nested.yaml"
    spec.write_text(NESTED_OPENAPI, encoding="utf-8")
    out = tmp_path / "nested"
    _generate(spec, out)

    models = (out / "models.py").read_text(encoding="utf-8")
    assert "shipping_address: Optional[Address]" in models
    assert "lines: Optional[List[OrderLinesItem]]" in models

    _run_generated_tests(out)


CAMEL_CASE_SAMPLE = {
    "orderId": 7,
    "createdAt": "2024-01-15T10:30:00Z",
    "isPaid": True,
    "class": "express",
    "shippingAddress": {"zipCode": "28001", "city": "Madrid"},
    "lineItems": [{"skuCode": "A-1", "unitPrice": 9.5}],
}

# Validates the ORIGINAL payload (camelCase keys) with the generated models,
# run in a subprocess so the generated `models` module is imported cleanly.
VALIDATE_SAMPLE_SCRIPT = """
import json, sys
sys.path.insert(0, sys.argv[1])
import models
data = json.load(open(sys.argv[2], encoding="utf-8"))
obj = models.InferredModel.model_validate(data)
assert obj.order_id == 7 and obj.is_paid is True and obj.class_ == "express"
assert obj.created_at.year == 2024 and obj.created_at.hour == 10
assert obj.shipping_address.zip_code == "28001"
assert obj.line_items[0].sku_code == "A-1"
# Round-trip back to the API's original keys
assert obj.model_dump(mode="json", by_alias=True)["shippingAddress"]["zipCode"] == "28001"
print("OK")
"""


@pytest.mark.integration
def test_json_real_payload_validates(tmp_path):
    """Generated models accept the real payload: aliases, keywords, datetimes, nesting."""
    import json

    sample = tmp_path / "camel.json"
    sample.write_text(json.dumps(CAMEL_CASE_SAMPLE), encoding="utf-8")
    out = tmp_path / "camel"
    _generate(sample, out)

    models = (out / "models.py").read_text(encoding="utf-8")
    assert "alias='createdAt'" in models
    assert "created_at: datetime" in models
    assert "class_: str" in models  # Python keyword renamed, original kept as alias

    script = tmp_path / "validate_sample.py"
    script.write_text(VALIDATE_SAMPLE_SCRIPT, encoding="utf-8")
    result = _run([sys.executable, str(script), str(out), str(sample)], cwd=tmp_path)
    assert result.returncode == 0, f"{result.stdout[-2000:]}\n{result.stderr[-4000:]}"

    _run_generated_tests(out)


@pytest.mark.integration
def test_json_sample_end_to_end(tmp_path):
    """A raw .json data sample is auto-detected as JSON and its suite passes."""
    out = tmp_path / "json"
    _generate(REPO_ROOT / "examples" / "json" / "user_sample.json", out)

    models = (out / "models.py").read_text(encoding="utf-8")
    # Python literals, not JSON literals, in generated source
    assert "true" not in models.replace("True", "")
    assert "users: List[UsersItem]" in models

    _run_generated_tests(out)


# Validates a bundled sample (object or list root) with its generated models
VALIDATE_BUNDLED_SCRIPT = """
import json, sys
sys.path.insert(0, sys.argv[1])
import models
from pydantic import TypeAdapter
data = json.load(open(sys.argv[2], encoding="utf-8"))
if isinstance(data, list):
    TypeAdapter(list[models.InferredModelItem]).validate_python(data)
else:
    models.InferredModel.model_validate(data)
print("OK")
"""


@pytest.mark.integration
@pytest.mark.parametrize(
    "sample",
    [
        "examples/json/user_sample.json",
        "examples/json/product_sample.json",
        "examples/sample_api.json",
        "tests/fixtures/sample_response.json",
    ],
)
def test_bundled_samples_validate_against_their_models(tmp_path, sample):
    """Every item of every bundled sample must pass its own generated contract."""
    source = REPO_ROOT / sample
    out = tmp_path / "out"
    _generate(source, out)

    script = tmp_path / "validate_bundled.py"
    script.write_text(VALIDATE_BUNDLED_SCRIPT, encoding="utf-8")
    result = _run([sys.executable, str(script), str(out), str(source)], cwd=tmp_path)
    assert result.returncode == 0, f"{result.stdout[-2000:]}\n{result.stderr[-4000:]}"


# ---------------------------------------------------------------------------
# GraphQL (offline): introspection fixture -> generate -> run the validator
# against a mocked HTTP transport.
# ---------------------------------------------------------------------------

GRAPHQL_RUN_SCRIPT = r"""
import asyncio, json, sys
import httpx
sys.path.insert(0, sys.argv[1])
import models, validators

captured = {}

def handler(request):
    captured["query"] = json.loads(request.content)["query"]
    users = [
        {"id": "1", "name": "Ada", "email": "ada@example.com", "age": 36,
         "isActive": True, "createdAt": "2024-01-15T10:30:00Z"},
        {"id": "2", "name": "Linus", "email": "linus@example.com", "age": None,
         "isActive": False, "createdAt": "2024-02-20T14:45:00Z"},
    ]
    return httpx.Response(200, json={"data": {"users": users}})

async def main():
    async with validators.APIValidator(base_url="https://api.example.test") as v:
        await v._client.aclose()
        v._client = httpx.AsyncClient(
            base_url="https://api.example.test", transport=httpx.MockTransport(handler)
        )
        result = await v.validate_users()
    assert isinstance(result, list) and len(result) == 2, result
    assert all(isinstance(u, models.User) for u in result)
    assert result[0].is_active is True and result[1].age is None
    # Real (camelCase) field names are requested in the selection set
    assert "isActive" in captured["query"] and "is_active" not in captured["query"]
    print("OK")

asyncio.run(main())
"""


@pytest.mark.integration
def test_graphql_list_operation_end_to_end(tmp_path):
    """GraphQL list query: List[Model] validation, aliases in the selection set."""
    import asyncio
    import json
    import shutil
    from unittest.mock import AsyncMock, patch

    from generators.models_generator import ModelsGenerator
    from generators.validators_generator import ValidatorsGenerator
    from parsers.graphql_parser import GraphQLParser

    data = json.loads((FIXTURES / "mock_graphql_schema.json").read_text(encoding="utf-8"))
    parser = GraphQLParser("https://api.example.test/graphql")
    with patch.object(parser, "_execute_introspection",
                      new=AsyncMock(return_value=data["data"]["__schema"])):
        api = asyncio.run(parser.parse())

    users = next(e for e in api.endpoints if e.operation_id == "users")
    assert users.response_is_list and users.response_model.name == "User"

    out = tmp_path / "gql"
    ModelsGenerator(api, out).generate()
    ValidatorsGenerator(api, out).generate()
    for runtime_file in ("exceptions.py", "retry_handler.py"):
        shutil.copy(REPO_ROOT / "templates" / "runtime" / runtime_file, out / runtime_file)

    models_src = (out / "models.py").read_text(encoding="utf-8")
    assert "users: Optional[List[User]]" in models_src  # was List[str] before A3

    script = tmp_path / "run_gql.py"
    script.write_text(GRAPHQL_RUN_SCRIPT, encoding="utf-8")
    result = _run([sys.executable, str(script), str(out)], cwd=tmp_path)
    assert result.returncode == 0, f"{result.stdout[-2000:]}\n{result.stderr[-4000:]}"
