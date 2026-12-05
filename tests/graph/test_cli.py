"""Tests for the auditor CLI (SQLite checkpoints, resume across processes)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from graph import cli
from tests.graph.conftest import FULL_FIX, FakeDiagnoser, diagnosis, make_orders

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def workspace(tmp_path):
    """Sample, golden batch, drifted batch and rules on disk."""
    sample = tmp_path / "sample.json"
    sample.write_text(json.dumps(make_orders(40)), encoding="utf-8")
    drifted = make_orders(40, start=81, seed=3)
    for r in drifted[:10]:
        r["status"] = None
        r["couponCode"] = "SAVE10"
    (tmp_path / "drifted.json").write_text(json.dumps(drifted), encoding="utf-8")
    (tmp_path / "clean.json").write_text(json.dumps(make_orders(40, start=41, seed=2)), encoding="utf-8")
    (tmp_path / "rules.yaml").write_text(
        "- id: positive_total\n  type: range\n  field: total\n  min: 0\n", encoding="utf-8"
    )
    return tmp_path


def run(workspace, *args, script=None, capsys=None):
    """Invoke the CLI in-process; returns (exit code, parsed JSON output)."""
    factory = (lambda _args: FakeDiagnoser(*script)) if script else None
    argv = ["--contracts", str(workspace / "contracts"), "--json", *args]
    code = cli.main(argv, diagnoser_factory=factory)
    out = capsys.readouterr().out if capsys else ""
    return code, (json.loads(out) if out.strip() else None)


def init(workspace, capsys):
    return run(workspace, "init", "orders", "--from", str(workspace / "sample.json"),
               "--rules", str(workspace / "rules.yaml"), "--golden", str(workspace / "sample.json"),
               capsys=capsys)


def test_init_and_contracts(workspace, capsys):
    code, data = init(workspace, capsys)
    assert code == 0
    assert data["version"] == 1 and data["format"] == "json"
    assert data["rules"] == ["positive_total"] and data["golden"]

    code, rows = run(workspace, "contracts", capsys=capsys)
    assert rows == [{"contract": "orders", "versions": [1], "rules": ["positive_total"],
                     "golden": ["initial"], "baseline_rows": 40}]


def test_set_rules_creates_a_new_version(workspace, capsys):
    init(workspace, capsys)
    rules = workspace / "more_rules.yaml"
    rules.write_text("- id: unique_order\n  type: unique\n  fields: [orderId]\n", encoding="utf-8")
    code, data = run(workspace, "set-rules", "orders", str(rules), capsys=capsys)
    assert code == 0 and data == {"contract": "orders", "version": 2, "rules": ["unique_order"]}


def test_report_is_deterministic_gate(workspace, capsys):
    init(workspace, capsys)
    code, report = run(workspace, "report", "orders", str(workspace / "clean.json"), capsys=capsys)
    assert code == cli.EXIT_OK and report["validation"]["invalid_records"] == 0

    code, report = run(workspace, "report", "orders", str(workspace / "drifted.json"), capsys=capsys)
    assert code == cli.EXIT_QUARANTINED
    assert {d["path"] for d in report["field_drifts"]} >= {"couponCode", "status"}


def test_audit_pause_status_resume_across_connections(workspace, capsys):
    init(workspace, capsys)
    code, state = run(workspace, "audit", "orders", str(workspace / "drifted.json"),
                      "--no-generated-tests", "--run-id", "run-1",
                      script=[diagnosis(ops=FULL_FIX)], capsys=capsys)
    assert code == cli.EXIT_REVIEW
    assert state["status"] == "awaiting_approval" and state["pending_review"]["ops"]

    # New SQLite connection: state comes from the checkpoint file
    code, state = run(workspace, "status", "run-1", capsys=capsys)
    assert code == cli.EXIT_REVIEW and state["pending_review"]["classification"] == "benign_drift"

    code, runs = run(workspace, "runs", capsys=capsys)
    assert runs[0]["run_id"] == "run-1" and runs[0]["status"] == "awaiting_approval"

    code, state = run(workspace, "resume", "run-1", "--decision", "approve", "--comment", "ok", capsys=capsys)
    assert code == cli.EXIT_OK and state["status"] == "applied" and state["new_contract_version"] == 2

    # A finished run cannot be resumed again
    code, _ = run(workspace, "resume", "run-1", "--decision", "approve", capsys=capsys)
    assert code == cli.EXIT_ERROR

    # The new contract accepts the drifted batch
    code, _ = run(workspace, "report", "orders", str(workspace / "drifted.json"), capsys=capsys)
    assert code == cli.EXIT_OK


def test_status_from_another_process(workspace, capsys):
    """True cross-process check: a separate Python process reads the paused run."""
    init(workspace, capsys)
    run(workspace, "audit", "orders", str(workspace / "drifted.json"), "--no-generated-tests",
        "--run-id", "run-x", script=[diagnosis(ops=FULL_FIX)], capsys=capsys)

    result = subprocess.run(
        [sys.executable, "-m", "graph.cli", "--contracts", str(workspace / "contracts"),
         "--json", "status", "run-x"],
        cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    assert result.returncode == cli.EXIT_REVIEW, result.stderr
    assert json.loads(result.stdout)["pending_review"]["ops"][0]["op"] == "make_nullable"


def test_exit_codes_for_other_outcomes(workspace, capsys):
    init(workspace, capsys)
    code, _ = run(workspace, "audit", "orders", str(workspace / "clean.json"), "--no-generated-tests",
                  script=[diagnosis()], capsys=capsys)
    assert code == cli.EXIT_OK  # clean: diagnoser never called

    code, state = run(workspace, "audit", "orders", str(workspace / "drifted.json"),
                      "--no-generated-tests", script=[diagnosis("noisy_data")], capsys=capsys)
    assert code == cli.EXIT_QUARANTINED and state["status"] == "quarantined"

    code, _ = run(workspace, "audit", "orders", str(workspace / "drifted.json"), "--no-generated-tests",
                  "--max-retries", "0", script=[diagnosis("breaking_change")], capsys=capsys)
    assert code == cli.EXIT_ESCALATED

    code, _ = run(workspace, "audit", "orders", str(workspace / "drifted.json"), "--no-generated-tests",
                  "--run-id", "run-r", script=[diagnosis(ops=FULL_FIX)], capsys=capsys)
    code, state = run(workspace, "resume", "run-r", "--decision", "reject", capsys=capsys)
    assert code == cli.EXIT_REJECTED and state["status"] == "rejected"


def test_errors_and_human_output(workspace, capsys):
    code = cli.main(["--contracts", str(workspace / "contracts"), "report", "ghost", "x.json"])
    assert code == cli.EXIT_ERROR
    assert "does not exist" in capsys.readouterr().err

    code = cli.main(["--contracts", str(workspace / "contracts"), "status", "nope"])
    assert code == cli.EXIT_ERROR and "Unknown run" in capsys.readouterr().err

    # Human-readable output of a paused run tells the reviewer what to do next
    init(workspace, capsys)
    cli.main(["--contracts", str(workspace / "contracts"), "audit", "orders",
              str(workspace / "drifted.json"), "--no-generated-tests", "--run-id", "run-h"],
             diagnoser_factory=lambda _a: FakeDiagnoser(diagnosis(ops=FULL_FIX)))
    text = capsys.readouterr().out
    assert "Review needed" in text and "make_nullable status" in text
    assert "python -m graph.cli resume run-h" in text
