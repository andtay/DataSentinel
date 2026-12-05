"""Tests for the labelled evaluation set and the offline runner."""

import json
import re

import pytest

from agent.evals import run as eval_run
from agent.evals.cases import ALL_CASES, build_case
from agent.schemas import Diagnosis


def test_case_set_is_balanced_and_unique():
    labels = [c.expected for c in ALL_CASES]
    assert len(ALL_CASES) == 30
    assert {label: labels.count(label) for label in set(labels)} == {
        "benign_drift": 10, "breaking_change": 10, "noisy_data": 10,
    }
    assert len({c.id for c in ALL_CASES}) == 30


@pytest.mark.parametrize("case", ALL_CASES, ids=lambda c: c.id)
def test_every_case_needs_diagnosis_and_is_redacted(case):
    built = build_case(case)
    assert not built.report.is_clean(), "a clean batch would never reach the diagnoser"
    # No raw email addresses: only redacted forms like '<h:1a2b3c>@example.com'
    assert not re.search(r"user\d+@example\.com", built.context)


def test_cases_are_deterministic():
    case = ALL_CASES[0]
    assert build_case(case).context == build_case(case).context


def test_oracle_self_check_is_perfect():
    results, summary = eval_run.evaluate(
        eval_run.OracleDiagnoser({c.id: c.expected for c in ALL_CASES})
    )
    assert summary["accuracy"] == 1.0 and summary["unsafe_rate"] == 0.0
    assert summary["confusion"]["noisy_data"] == {"noisy_data": 10}


class AlwaysBenign:
    """Worst-case diagnoser: absorbs everything into the contract."""

    def diagnose(self, request):
        return Diagnosis(classification="benign_drift", severity="low",
                         rationale="Everything looks like evolution.", confidence=0.9)


class Failing:
    def diagnose(self, request):
        raise TimeoutError("no answer")


def test_unsafe_and_error_metrics():
    _, summary = eval_run.evaluate(AlwaysBenign())
    # benign (10) + noisy cases that accept benign (2) are correct
    assert summary["accuracy"] == pytest.approx(12 / 30)
    risky = [c for c in ALL_CASES if "benign_drift" not in c.accepted_labels]
    assert summary["unsafe_rate"] == 1.0 and len(risky) == 18

    _, failing = eval_run.evaluate(Failing(), ALL_CASES[:3])
    assert failing["error_rate"] == 1.0 and failing["accuracy"] == 0.0


class Proposer:
    """Always proposes adding giftWrap: right for one case, insufficient for another."""

    def diagnose(self, request):
        ops = [{"op": "add_field", "path": "giftWrap", "field_type": "boolean", "reason": "new flag"}]
        return Diagnosis(classification="benign_drift", severity="low",
                         rationale="New optional giftWrap flag.", ops=ops, confidence=0.8)


def test_proposals_are_verified_in_the_sandbox():
    cases = [c for c in ALL_CASES if c.id in ("benign_new_optional_field", "benign_decimal_quantities")]
    results, summary = eval_run.evaluate(Proposer(), cases)
    by_id = {r.case_id: r for r in results}
    assert by_id["benign_new_optional_field"].verified is True
    # Fractional quantities still fail validation: the patch does not fix the batch
    assert by_id["benign_decimal_quantities"].verified is False
    assert summary["verified_rate"] == 0.5


def test_cli_offline(tmp_path, capsys):
    out = tmp_path / "results.json"
    assert eval_run.main(["--limit", "3", "--out", str(out)]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["summary"]["cases"] == 3 and data["summary"]["diagnoser"].startswith("oracle")

    assert eval_run.main(["--show", "noisy_negative_totals"]) == 0
    assert "positive_total" in capsys.readouterr().out
