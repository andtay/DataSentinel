"""
Evaluate a diagnoser on the labelled cases.

Metrics:
- accuracy:      predicted classification in the case's accepted labels
- unsafe_rate:   noisy/breaking cases classified as benign_drift (the costly
                 mistake: it would loosen the contract over bad or broken data)
- error_rate:    diagnoser exceptions (refusals, invalid output, timeouts)
- verified_rate: among cases with proposed operations, share whose patch passes
                 the deterministic sandbox (current batch + base batch as golden)

Usage:
    python -m agent.evals.run                      # offline self-check (oracle)
    python -m agent.evals.run --show benign_volume_up   # print one case context
    python -m agent.evals.run --live --effort medium --out results.json
        # calls the Claude API once per case (costs money; needs credentials)
"""

import argparse
import json
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass
from typing import Any

from agent.evals.cases import ALL_CASES, RECORD_MODEL, BuiltCase, EvalCase, build_case
from agent.schemas import Diagnosis, DiagnosisRequest
from auditor.models import ContractPatch
from auditor.sandbox import verify_patch


@dataclass
class CaseResult:
    case_id: str
    expected: str
    accepted: list[str]
    predicted: str | None
    correct: bool
    unsafe: bool
    ops: int
    verified: bool | None
    confidence: float | None
    latency_s: float
    error: str | None = None


class OracleDiagnoser:
    """Answers with each case's expected label (self-check of the harness)."""

    def __init__(self, labels: dict[str, str]):
        self.labels = labels
        self.current: str | None = None

    def diagnose(self, request: DiagnosisRequest) -> Diagnosis:
        return Diagnosis(
            classification=self.labels[self.current], severity="medium",
            rationale="Oracle answer used to self-check the evaluation harness.",
            confidence=1.0,
        )


def _verify(built: BuiltCase, diagnosis: Diagnosis) -> bool:
    """Run the deterministic sandbox on the proposed operations (no pytest run)."""
    patch = ContractPatch(base_version=1, record_model=RECORD_MODEL, ops=diagnosis.ops)
    result = verify_patch(
        built.api_schema, built.rules, patch, built.records,
        classification=diagnosis.classification, contract_version=1,
        golden={"base": built.base_records}, run_tests=False,
    )
    return result.passed


def evaluate(diagnoser: Any, cases: list[EvalCase] | None = None) -> tuple[list[CaseResult], dict[str, Any]]:
    """
    Run a diagnoser over the cases.

    Returns:
        Tuple of (per-case results, summary metrics)
    """
    results: list[CaseResult] = []
    for case in cases or ALL_CASES:
        built = build_case(case)
        if isinstance(diagnoser, OracleDiagnoser):
            diagnoser.current = case.id
        started = time.perf_counter()
        try:
            diagnosis = Diagnosis.model_validate(diagnoser.diagnose(
                DiagnosisRequest(context=built.context, attempt=1)
            ))
        except Exception as e:  # noqa: BLE001 - every failure is a data point
            results.append(CaseResult(
                case.id, case.expected, sorted(case.accepted_labels), None, False, False, 0,
                None, None, time.perf_counter() - started, f"{type(e).__name__}: {e}"[:300],
            ))
            continue
        latency = time.perf_counter() - started
        predicted = diagnosis.classification
        results.append(CaseResult(
            case_id=case.id,
            expected=case.expected,
            accepted=sorted(case.accepted_labels),
            predicted=predicted,
            correct=predicted in case.accepted_labels,
            unsafe=predicted == "benign_drift" and "benign_drift" not in case.accepted_labels,
            ops=len(diagnosis.ops),
            verified=_verify(built, diagnosis) if diagnosis.ops else None,
            confidence=diagnosis.confidence,
            latency_s=latency,
        ))
    return results, summarize(results)


def summarize(results: list[CaseResult]) -> dict[str, Any]:
    """Aggregate metrics and a confusion matrix (expected -> predicted)."""
    n = len(results) or 1
    with_ops = [r for r in results if r.verified is not None]
    risky = [r for r in results if "benign_drift" not in r.accepted]
    return {
        "cases": len(results),
        "accuracy": sum(r.correct for r in results) / n,
        "unsafe_rate": sum(r.unsafe for r in risky) / (len(risky) or 1),
        "error_rate": sum(r.error is not None for r in results) / n,
        "proposals": len(with_ops),
        "verified_rate": (sum(bool(r.verified) for r in with_ops) / len(with_ops)) if with_ops else None,
        "mean_latency_s": sum(r.latency_s for r in results) / n,
        "confusion": {
            exp: dict(Counter(r.predicted or "error" for r in results if r.expected == exp))
            for exp in sorted({r.expected for r in results})
        },
    }


def _print(results: list[CaseResult], summary: dict[str, Any]) -> None:
    for r in results:
        mark = "OK " if r.correct else ("UNSAFE" if r.unsafe else "MISS")
        extra = f" ops={r.ops} verified={r.verified}" if r.ops else ""
        print(f"{mark:6} {r.case_id:30} expected={r.expected:16} predicted={r.predicted}{extra}"
              + (f" error={r.error}" if r.error else ""))
    print(json.dumps(summary, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--live", action="store_true", help="Call the Claude API (costs money)")
    parser.add_argument("--model", default="claude-opus-5-5")
    parser.add_argument("--effort", default="medium", choices=["low", "medium", "high", "xhigh", "max"])
    parser.add_argument("--limit", type=int, help="Only the first N cases")
    parser.add_argument("--case", action="append", help="Only these case ids (repeatable)")
    parser.add_argument("--show", help="Print the context of one case and exit")
    parser.add_argument("--out", help="Write results JSON to this file")
    args = parser.parse_args(argv)

    from loguru import logger
    logger.remove()  # keep the report readable

    by_id = {c.id: c for c in ALL_CASES}
    if args.show:
        print(build_case(by_id[args.show]).context)
        return 0

    cases = [by_id[c] for c in args.case] if args.case else ALL_CASES
    cases = cases[: args.limit] if args.limit else cases

    if args.live:
        from agent.anthropic_diagnoser import AnthropicDiagnoser
        diagnoser: Any = AnthropicDiagnoser(model=args.model, effort=args.effort)
    else:
        diagnoser = OracleDiagnoser({c.id: c.expected for c in cases})

    results, summary = evaluate(diagnoser, cases)
    summary["diagnoser"] = f"{args.model} effort={args.effort}" if args.live else "oracle (offline self-check)"
    _print(results, summary)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump({"summary": summary, "results": [asdict(r) for r in results]}, fh, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
