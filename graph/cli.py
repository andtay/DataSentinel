"""
Command-line interface of the DataSentinel data-contract auditor.

    python -m graph.cli init orders --from specs/orders.yaml --rules rules.yaml --golden day1.json
    python -m graph.cli report orders batch.json            # deterministic only, no LLM
    python -m graph.cli audit orders batch.json             # full workflow (Claude diagnoser)
    python -m graph.cli status <run-id>
    python -m graph.cli resume <run-id> --decision approve --comment "LGTM"
    python -m graph.cli runs | contracts | set-rules orders rules.yaml

Runs are checkpointed in SQLite (default: <contracts>/.audit_runs.sqlite), so
a run paused for review can be resumed later from another process.

Exit codes (useful in CI):
    0  clean, acknowledged or applied (report: no issues)
    1  error (bad arguments, missing files, API failures)
    2  awaiting human approval
    3  quarantined (report: issues found)
    4  rejected by the reviewer
    5  escalated (retries exhausted, unpatchable breaking change, conflict)
"""

import argparse
import asyncio
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from loguru import logger

from agent.context import render_context
from agent.diagnoser import Diagnoser
from agent.schemas import Diagnosis, DiagnosisRequest
from auditor.audit import audit_batch
from auditor.contracts import ContractStore
from auditor.loaders import load_records
from auditor.profiling import profile_records
from auditor.rules import load_rules_file
from core.exceptions import DataSentinelError

EXIT_OK, EXIT_ERROR, EXIT_REVIEW, EXIT_QUARANTINED, EXIT_REJECTED, EXIT_ESCALATED = 0, 1, 2, 3, 4, 5
STATUS_EXIT = {
    "clean": EXIT_OK, "acknowledged": EXIT_OK, "applied": EXIT_OK,
    "awaiting_approval": EXIT_REVIEW, "quarantined": EXIT_QUARANTINED,
    "rejected": EXIT_REJECTED, "escalated": EXIT_ESCALATED,
}
CHECKPOINT_FILE = ".audit_runs.sqlite"

DiagnoserFactory = Callable[[argparse.Namespace], Diagnoser]


class _NoDiagnoser:
    """Used by commands that must never call the LLM (status, resume)."""

    def diagnose(self, request: DiagnosisRequest) -> Diagnosis:
        raise RuntimeError("this command does not run diagnoses")


def _claude_diagnoser(args: argparse.Namespace) -> Diagnoser:
    from agent.anthropic_diagnoser import AnthropicDiagnoser  # lazy: optional dependency

    return AnthropicDiagnoser(model=args.model, effort=args.effort)


# ---------------------------------------------------------------- helpers


def _out(args: argparse.Namespace, text: str, data: Any) -> None:
    """Print human text, or JSON with --json."""
    if args.json:
        print(json.dumps(data, indent=2, default=str, ensure_ascii=False))
    else:
        print(text)


@contextmanager
def _graph(args: argparse.Namespace, diagnoser: Diagnoser) -> Iterator[Any]:
    """Compiled graph backed by the SQLite checkpointer."""
    from langgraph.checkpoint.sqlite import SqliteSaver

    from graph.build import build_graph
    from graph.nodes import AuditDeps

    store = ContractStore(args.contracts)
    checkpoints = Path(args.checkpoints or Path(args.contracts) / CHECKPOINT_FILE)
    checkpoints.parent.mkdir(parents=True, exist_ok=True)
    with SqliteSaver.from_conn_string(str(checkpoints)) as saver:
        deps = AuditDeps(
            store=store,
            diagnoser=diagnoser,
            run_generated_tests=not getattr(args, "no_generated_tests", False),
        )
        yield build_graph(deps, checkpointer=saver)


def _detect_format(source: str) -> str:
    """Same rules as the generator CLI (auto_sentinel.py)."""
    lower = source.lower()
    if lower.endswith((".yaml", ".yml")):
        return "openapi"
    if lower.endswith(".json"):
        from auto_sentinel import AutoSentinel

        return AutoSentinel._detect_json_file_format(Path(source))
    if "graphql" in lower:
        return "graphql"
    if "swagger" in lower or "openapi" in lower:
        return "openapi"
    return "json"


def _describe_run(state: dict[str, Any]) -> str:
    """Human summary of a run state."""
    lines = [
        f"Run {state.get('thread_id')}: {state.get('status')}"
        f" | contract {state.get('contract_name')} v{state.get('contract_version')}"
        f" | attempts {state.get('attempts', 0)}"
    ]
    report = state.get("drift_report") or {}
    if report:
        validation = report.get("validation", {})
        lines.append(
            f"Batch: {report.get('rows')} rows, {validation.get('invalid_records', 0)} invalid,"
            f" {len(report.get('field_drifts', []))} drift findings,"
            f" {len(report.get('rule_violations', []))} rule violations"
        )
    diagnosis = state.get("diagnosis")
    if diagnosis:
        lines.append(
            f"Diagnosis: {diagnosis['classification']} (severity {diagnosis['severity']},"
            f" confidence {diagnosis['confidence']:.2f})"
        )
        lines.append(f"  {diagnosis['rationale']}")
    review = state.get("pending_review")
    if review:
        lines.append("Review needed. Proposed operations:")
        for op in review["ops"]:
            target = op.get("path") or (op.get("rule") or {}).get("id", "")
            extra = f" ({op['field_type']})" if op.get("field_type") else ""
            lines.append(f"  - {op['op']} {target}{extra}: {op['reason']}")
        checks = ", ".join(f"{k}={'ok' if v else 'FAIL'}" for k, v in review["checks"].items())
        lines.append(f"Checks: {checks}")
        lines.append(
            f"Resume with: python -m graph.cli resume {state.get('thread_id')}"
            " --decision approve|reject [--comment ...]"
        )
    if state.get("new_contract_version"):
        lines.append(f"New contract version: v{state['new_contract_version']}")
    for error in state.get("errors") or []:
        lines.append(f"Error: {error}")
    return "\n".join(lines)


def _public_state(state: dict[str, Any]) -> dict[str, Any]:
    """State for --json output (the drift report is summarized, not dumped)."""
    keys = ("thread_id", "status", "contract_name", "contract_version", "attempts",
            "diagnosis", "proposal", "verification", "pending_review", "review",
            "new_contract_version", "errors")
    return {k: state.get(k) for k in keys}


def _snapshot_state(graph: Any, thread_id: str) -> dict[str, Any]:
    """Current state of a run, including any pending review payload."""
    snapshot = graph.get_state({"configurable": {"thread_id": thread_id}})
    if not snapshot.values:
        raise DataSentinelError(f"Unknown run '{thread_id}'")
    state = dict(snapshot.values)
    interrupts = list(getattr(snapshot, "interrupts", ()) or ())
    if not interrupts:
        interrupts = [i for task in snapshot.tasks for i in getattr(task, "interrupts", ())]
    state["thread_id"] = thread_id
    state["pending_review"] = interrupts[0].value if interrupts else None
    return state


# --------------------------------------------------------------- commands


def cmd_init(args: argparse.Namespace, _: DiagnoserFactory) -> int:
    """Create a contract (v1, or a new version) from a spec, sample or endpoint."""
    from parsers.graphql_parser import GraphQLParser
    from parsers.json_inference_parser import JSONInferenceParser
    from parsers.openapi_parser import OpenAPIParser

    fmt = args.format or _detect_format(args.source)
    parser_cls = {"openapi": OpenAPIParser, "json": JSONInferenceParser, "graphql": GraphQLParser}[fmt]
    api = asyncio.run(parser_cls(args.source).parse())
    rules = load_rules_file(args.rules) if args.rules else []

    store = ContractStore(args.contracts)
    version = store.save(args.name, api, note=f"init from {args.source} ({fmt})", rules=rules)
    golden = None
    if args.golden:
        records = load_records(args.golden, record_path=args.record_path)
        golden = store.add_golden(args.name, records, args.golden_label)
        store.save_baseline(args.name, profile_records(records), version)

    data = {"contract": args.name, "version": version, "format": fmt,
            "models": sorted(api.models), "rules": [r.id for r in rules],
            "golden": str(golden) if golden else None}
    _out(args, (
        f"Contract {args.name} v{version} created from {args.source} ({fmt})\n"
        f"Models: {', '.join(sorted(api.models))}\n"
        f"Rules: {', '.join(data['rules']) or '-'}\n"
        f"Golden batch + baseline: {golden or '-'}"
    ), data)
    return EXIT_OK


def cmd_set_rules(args: argparse.Namespace, _: DiagnoserFactory) -> int:
    """Publish a new contract version with the rules of a YAML/JSON file."""
    store = ContractStore(args.contracts)
    api, latest = store.load(args.name)
    rules = load_rules_file(args.rules)
    version = store.save(args.name, api, note=f"rules from {args.rules} (base v{latest})", rules=rules)
    _out(args, f"Contract {args.name} v{version}: {len(rules)} rules", {
        "contract": args.name, "version": version, "rules": [r.id for r in rules],
    })
    return EXIT_OK


def cmd_report(args: argparse.Namespace, _: DiagnoserFactory) -> int:
    """Deterministic audit only (no LLM, no state): validation, drift and rules."""
    store = ContractStore(args.contracts)
    report, _profile = audit_batch(
        store, args.name, args.batch, model_name=args.model_name, record_path=args.record_path,
    )
    api, _ = store.load(args.name, report.contract_version)
    text = render_context(report, api, store.load_rules(args.name, report.contract_version))
    text += f"\n\nResult: {'CLEAN' if report.is_clean() else 'ISSUES FOUND'}"
    _out(args, text, report.model_dump(mode="json"))
    return EXIT_OK if report.is_clean() else EXIT_QUARANTINED


def cmd_audit(args: argparse.Namespace, diagnoser_factory: DiagnoserFactory) -> int:
    """Full LangGraph workflow; pauses (exit 2) when a proposal needs review."""
    from graph.build import start_audit

    with _graph(args, diagnoser_factory(args)) as graph:
        state = start_audit(
            graph, args.name, args.batch,
            record_path=args.record_path, model_name=args.model_name,
            max_retries=args.max_retries, thread_id=args.run_id,
        )
    _out(args, _describe_run(state), _public_state(state))
    return STATUS_EXIT.get(state.get("status"), EXIT_ERROR)


def cmd_status(args: argparse.Namespace, _: DiagnoserFactory) -> int:
    """Show a run (pending review included)."""
    with _graph(args, _NoDiagnoser()) as graph:
        state = _snapshot_state(graph, args.run_id)
    _out(args, _describe_run(state), _public_state(state))
    return STATUS_EXIT.get(state.get("status"), EXIT_ERROR)


def cmd_resume(args: argparse.Namespace, _: DiagnoserFactory) -> int:
    """Approve or reject a paused run."""
    from graph.build import resume_audit

    with _graph(args, _NoDiagnoser()) as graph:
        current = _snapshot_state(graph, args.run_id)
        if not current["pending_review"]:
            raise DataSentinelError(
                f"Run '{args.run_id}' is not waiting for review (status: {current.get('status')})"
            )
        state = resume_audit(graph, args.run_id, args.decision, args.comment)
    _out(args, _describe_run(state), _public_state(state))
    return STATUS_EXIT.get(state.get("status"), EXIT_ERROR)


def cmd_runs(args: argparse.Namespace, _: DiagnoserFactory) -> int:
    """List checkpointed runs (newest checkpoint per run)."""
    from langgraph.checkpoint.sqlite import SqliteSaver

    checkpoints = Path(args.checkpoints or Path(args.contracts) / CHECKPOINT_FILE)
    runs: dict[str, dict[str, Any]] = {}
    if checkpoints.is_file():
        with SqliteSaver.from_conn_string(str(checkpoints)) as saver:
            for item in saver.list(None):
                thread = item.config["configurable"]["thread_id"]
                if thread not in runs:
                    values = item.checkpoint.get("channel_values", {})
                    runs[thread] = {
                        "run_id": thread,
                        "status": values.get("status"),
                        "contract": values.get("contract_name"),
                        "batch": values.get("batch_path"),
                        "updated": item.checkpoint.get("ts"),
                    }
    rows = sorted(runs.values(), key=lambda r: r["updated"] or "", reverse=True)
    text = "\n".join(
        f"{r['run_id']}  {r['status'] or '?':18} {r['contract']}  {r['batch']}  {r['updated']}"
        for r in rows
    ) or "No runs."
    _out(args, text, rows)
    return EXIT_OK


def cmd_contracts(args: argparse.Namespace, _: DiagnoserFactory) -> int:
    """List contracts with their versions, rules, golden batches and baseline."""
    store = ContractStore(args.contracts)
    rows = []
    for name in store.list_contracts():
        latest = store.latest_version(name)
        baseline = store.load_baseline(name)
        rows.append({
            "contract": name, "versions": store.versions(name),
            "rules": [r.id for r in store.load_rules(name, latest)],
            "golden": sorted(store.list_golden(name)),
            "baseline_rows": baseline.record_count if baseline else None,
        })
    text = "\n".join(
        f"{r['contract']}: v{r['versions'][-1]} (versions {r['versions']}), rules {len(r['rules'])},"
        f" golden {r['golden'] or '-'}, baseline {r['baseline_rows'] or '-'} rows"
        for r in rows
    ) or "No contracts."
    _out(args, text, rows)
    return EXIT_OK


# ------------------------------------------------------------------ parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m graph.cli",
        description="DataSentinel data-contract auditor",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Exit codes" + __doc__.split("Exit codes", 1)[1],
    )
    parser.add_argument("--contracts", default="contracts", help="Contract store directory (default: contracts)")
    parser.add_argument("--checkpoints", help=f"SQLite file for runs (default: <contracts>/{CHECKPOINT_FILE})")
    parser.add_argument("--json", action="store_true", help="Machine-readable output")
    parser.add_argument("--verbose", "-v", action="store_true", help="Show library logs")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="Create a contract from a spec, sample or endpoint")
    p.add_argument("name")
    p.add_argument("--from", dest="source", required=True, help="OpenAPI file, JSON sample or URL")
    p.add_argument("--format", choices=["openapi", "json", "graphql"])
    p.add_argument("--rules", help="Business rules (YAML/JSON)")
    p.add_argument("--golden", help="Accepted batch: stored as golden and as baseline")
    p.add_argument("--golden-label", default="initial")
    p.add_argument("--record-path", help="Dotted path to the records inside the golden JSON")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("set-rules", help="New contract version with rules from a file")
    p.add_argument("name")
    p.add_argument("rules")
    p.set_defaults(func=cmd_set_rules)

    def batch_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("name", help="Contract name")
        p.add_argument("batch", help="Batch file (json, jsonl, csv)")
        p.add_argument("--record-path", help="Dotted path to the records inside a JSON document")
        p.add_argument("--model-name", help="Record model (auto-detected for single-endpoint contracts)")

    p = sub.add_parser("report", help="Deterministic audit only (no LLM)")
    batch_args(p)
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("audit", help="Full workflow with the Claude diagnoser")
    batch_args(p)
    p.add_argument("--max-retries", type=int, default=2)
    p.add_argument("--model", default="claude-opus-5-5")
    p.add_argument("--effort", default="medium", choices=["low", "medium", "high", "xhigh", "max"])
    p.add_argument("--no-generated-tests", action="store_true", help="Skip pytest in the sandbox")
    p.add_argument("--run-id", help="Custom run id (default: generated)")
    p.set_defaults(func=cmd_audit)

    p = sub.add_parser("status", help="Show a run")
    p.add_argument("run_id")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("resume", help="Approve or reject a paused run")
    p.add_argument("run_id")
    p.add_argument("--decision", required=True, choices=["approve", "reject"])
    p.add_argument("--comment")
    p.set_defaults(func=cmd_resume)

    sub.add_parser("runs", help="List runs").set_defaults(func=cmd_runs)
    sub.add_parser("contracts", help="List contracts").set_defaults(func=cmd_contracts)
    return parser


def main(argv: list[str] | None = None, diagnoser_factory: DiagnoserFactory | None = None) -> int:
    """
    Entry point.

    Args:
        argv: Arguments (sys.argv[1:] when None)
        diagnoser_factory: Builds the diagnoser for `audit` (Claude by default;
            injectable for tests and alternative backends)
    """
    args = build_parser().parse_args(argv)
    logger.remove()
    if args.verbose:
        logger.add(sys.stderr, level="DEBUG")
    try:
        return args.func(args, diagnoser_factory or _claude_diagnoser)
    except (DataSentinelError, FileNotFoundError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
