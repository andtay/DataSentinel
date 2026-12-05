"""Tests for the LLM schema, prompts and AnthropicDiagnoser (no network)."""

import json
import os

import pytest

from agent.anthropic_diagnoser import AnthropicDiagnoser, DiagnosisUnavailable
from agent.llm_schema import DiagnosisOutput, PatchOpOutput, to_diagnosis
from agent.prompts import SYSTEM_PROMPT, render_user_prompt
from agent.schemas import DiagnosisRequest


def output(**overrides):
    data = {
        "classification": "benign_drift",
        "severity": "medium",
        "rationale": "A new optional field appeared in 30% of records.",
        "affected_paths": ["giftWrap"],
        "ops": [],
        "confidence": 0.7,
    }
    data.update(overrides)
    return DiagnosisOutput.model_validate(data)


# ------------------------------------------------------------- llm schema


def test_to_diagnosis_parses_rule_json():
    out = output(classification="noisy_data", ops=[PatchOpOutput(
        op="add_rule", rule_json='{"id": "pos", "type": "range", "field": "total", "min": 0}',
        reason="flag negative totals",
    )])
    diagnosis = to_diagnosis(out)
    assert diagnosis.ops[0].rule == {"id": "pos", "type": "range", "field": "total", "min": 0}


@pytest.mark.parametrize("bad, message", [
    ('{"id": ', "not valid JSON"),
    ('["not", "an", "object"]', "JSON object"),
])
def test_to_diagnosis_rejects_bad_rule_json(bad, message):
    out = output(ops=[PatchOpOutput(op="add_rule", rule_json=bad, reason="some reason")])
    with pytest.raises(ValueError, match=message):
        to_diagnosis(out)


def test_to_diagnosis_enforces_diagnosis_constraints():
    with pytest.raises(ValueError):
        to_diagnosis(output(rationale="short"))      # min_length=10 on Diagnosis
    with pytest.raises(ValueError):
        to_diagnosis(output(confidence=1.7))         # le=1 on Diagnosis


def test_llm_schema_is_strict_output_compatible():
    """Every object closed; the free-form rule dict is a string field instead."""
    from anthropic import transform_schema

    schema = transform_schema(DiagnosisOutput)

    def objects(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                yield node
            for value in node.values():
                yield from objects(value)
        elif isinstance(node, list):
            for value in node:
                yield from objects(value)

    assert all(o.get("additionalProperties") is False for o in objects(schema))
    op_props = schema["$defs"]["PatchOpOutput"]["properties"]
    assert "rule_json" in op_props and "rule" not in op_props


# ---------------------------------------------------------------- prompts


def test_prompts():
    assert "noisy_data may only use add_rule" in SYSTEM_PROMPT
    text = render_user_prompt(DiagnosisRequest(context="CTX", attempt=2, previous_failure="golden failed"))
    assert "Attempt 2." in text and "<feedback>\ngolden failed" in text
    assert "<audit_summary>\nCTX\n</audit_summary>" in text
    assert "<feedback>" not in render_user_prompt(DiagnosisRequest(context="CTX", attempt=1))


# ------------------------------------------------------------- diagnoser


class StubChain:
    """Mimics llm.with_structured_output(..., include_raw=True)."""

    def __init__(self, result):
        self.result = result
        self.messages = None

    def invoke(self, messages):
        self.messages = messages
        return self.result


class StubLLM:
    def __init__(self, result):
        self.chain = StubChain(result)
        self.calls = []

    def with_structured_output(self, schema, **kwargs):
        self.calls.append((schema, kwargs))
        return self.chain


class Raw:
    def __init__(self, stop_reason):
        self.response_metadata = {"stop_reason": stop_reason}


def test_diagnoser_uses_json_schema_and_returns_diagnosis():
    llm = StubLLM({"raw": Raw("end_turn"), "parsed": output(), "parsing_error": None})
    diagnoser = AnthropicDiagnoser(llm=llm)
    diagnosis = diagnoser.diagnose(DiagnosisRequest(context="CTX", attempt=1))

    schema, kwargs = llm.calls[0]
    assert schema is DiagnosisOutput
    assert kwargs == {"method": "json_schema", "include_raw": True}
    assert diagnosis.classification == "benign_drift"
    system, human = llm.chain.messages
    assert system == ("system", SYSTEM_PROMPT) and "CTX" in human[1]


def test_diagnoser_reports_refusals_and_parse_errors():
    refused = StubLLM({"raw": Raw("refusal"), "parsed": None, "parsing_error": RuntimeError("refused")})
    with pytest.raises(DiagnosisUnavailable, match="stop_reason=refusal"):
        AnthropicDiagnoser(llm=refused).diagnose(DiagnosisRequest(context="CTX", attempt=1))

    empty = StubLLM({"raw": Raw("max_tokens"), "parsed": None, "parsing_error": None})
    with pytest.raises(DiagnosisUnavailable, match="max_tokens"):
        AnthropicDiagnoser(llm=empty).diagnose(DiagnosisRequest(context="CTX", attempt=1))


def test_default_chat_model_configuration(monkeypatch):
    """Built offline: inspect the request payload LangChain would send."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "offline-test")
    from langchain_anthropic.chat_models import _convert_to_anthropic_output_config_format

    captured = {}

    import langchain_anthropic

    real = langchain_anthropic.ChatAnthropic

    def factory(**options):
        captured.update(options)
        return real(**options)

    monkeypatch.setattr(langchain_anthropic, "ChatAnthropic", factory)
    AnthropicDiagnoser()
    assert captured["model"] == "claude-opus-5-5"
    assert captured["effort"] == "medium"
    assert captured["betas"] == ["server-side-fallback-2026-07-01"]
    assert captured["model_kwargs"] == {"fallbacks": "default"}
    assert "temperature" not in captured

    llm = real(**captured)
    payload = llm._get_request_payload(
        [("human", "hi")],
        output_config={"format": _convert_to_anthropic_output_config_format(DiagnosisOutput)},
    )
    assert payload["output_config"]["effort"] == "medium"
    assert payload["output_config"]["format"]["type"] == "json_schema"
    assert payload["fallbacks"] == "default"
    assert "temperature" not in payload


# ------------------------------------------------------------------- live


@pytest.mark.llm
@pytest.mark.skipif(os.getenv("DATASENTINEL_LIVE_LLM") != "1",
                    reason="opt-in: set DATASENTINEL_LIVE_LLM=1 (calls the Claude API, costs money)")
def test_live_diagnosis_on_one_case():
    from agent.evals.cases import ALL_CASES, build_case

    case = next(c for c in ALL_CASES if c.id == "breaking_total_renamed")
    diagnosis = AnthropicDiagnoser().diagnose(DiagnosisRequest(context=build_case(case).context, attempt=1))
    assert diagnosis.classification in case.accepted_labels
    json.dumps(diagnosis.model_dump(mode="json"))  # serializable for the graph state
