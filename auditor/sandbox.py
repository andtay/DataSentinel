"""
Deterministic verification of a contract patch.

A patch passes only if every check passes:

1. ``base_version``   the patch targets the latest contract version
2. ``policy``         its operations are allowed for the diagnosis classification
3. ``patch_applies``  every operation applies and rule paths exist in the contract
4. ``models_import``  the patched contract renders and imports as Pydantic models
5. ``current_batch``  benign/breaking: the batch now validates (error rate <= max)
                      noisy_data: the new rules flag the batch (quarantine works)
6. ``golden_batches`` every stored golden batch still validates and passes the new
                      rules (backward compatibility)
7. ``generated_tests`` the regenerated project's pytest suite passes (subprocess)

Checks 1-3 short-circuit: later checks are meaningless if they fail.
"""

import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from auditor.audit import check_rule_paths
from auditor.contracts import ContractStore
from auditor.models import Classification, ContractPatch, ValidationSummary, VerificationResult
from auditor.patching import apply_patch, check_policy
from auditor.rules import FreshnessRule, Rule, RowCountRule, evaluate_rules
from auditor.runtime_models import load_contract_models
from auditor.validation import validate_records
from core.exceptions import AuditError, PatchError
from generators.models_generator import ModelsGenerator
from generators.tests_generator import TestsGenerator
from generators.validators_generator import ValidatorsGenerator
from schemas import APISchema

DEFAULT_MAX_ERROR_RATE = 0.005
DEFAULT_TEST_TIMEOUT = 300  # seconds
RUNTIME_DIR = Path(__file__).resolve().parent.parent / "templates" / "runtime"
RUNTIME_FILES = ("exceptions.py", "retry_handler.py", "requirements.txt")


# ---------------------------------------------------------------- helpers


def _top_errors(summary: ValidationSummary, limit: int = 3) -> str:
    """'total float_parsing x12, status missing x3'."""
    return ", ".join(
        f"{g.path} {g.error_type} x{g.affected_records}" for g in summary.error_groups[:limit]
    )


def _replayable(rules: list[Rule]) -> list[Rule]:
    """
    Rules that make sense on historical batches.

    Freshness depends on "now" and row_count on the batch size, so neither can
    be replayed against stored golden batches.
    """
    return [r for r in rules if not isinstance(r, (FreshnessRule, RowCountRule))]


def render_project(api_schema: APISchema, out_dir: Path) -> Path:
    """Generate models, validators, tests and runtime files into out_dir."""
    out_dir.mkdir(parents=True, exist_ok=True)
    ModelsGenerator(api_schema, out_dir).generate()
    ValidatorsGenerator(api_schema, out_dir).generate()
    TestsGenerator(api_schema, out_dir).generate()
    for name in RUNTIME_FILES:
        shutil.copy(RUNTIME_DIR / name, out_dir / name)
    return out_dir


def run_generated_tests(api_schema: APISchema, timeout: int = DEFAULT_TEST_TIMEOUT) -> tuple[bool, str]:
    """
    Render the project in a temp dir and run its pytest suite in a subprocess.

    Returns:
        Tuple of (passed, last lines of the pytest output)
    """
    with tempfile.TemporaryDirectory(prefix="datasentinel_sandbox_") as tmp:
        project = render_project(api_schema, Path(tmp))
        try:
            result = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_api.py"],
                cwd=project, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return False, f"pytest timed out after {timeout}s"
    tail = "\n".join(result.stdout.strip().splitlines()[-8:])
    return result.returncode == 0, tail


# ------------------------------------------------------------ verification


def verify_patch(
    api_schema: APISchema,
    rules: list[Rule],
    patch: ContractPatch,
    current_records: list[Any],
    *,
    classification: Classification,
    contract_version: int,
    golden: dict[str, list[Any]] | None = None,
    max_error_rate: float = DEFAULT_MAX_ERROR_RATE,
    run_tests: bool = True,
    test_timeout: int = DEFAULT_TEST_TIMEOUT,
    now: datetime | None = None,
) -> VerificationResult:
    """
    Verify a patch against the current batch, golden batches and generated tests.

    Args:
        api_schema: Current contract
        rules: Current rules
        patch: Proposed patch
        current_records: Batch that triggered the diagnosis
        classification: Diagnosis classification (drives policy and checks)
        contract_version: Version the contract was loaded from
        golden: Golden batches {label: records}
        max_error_rate: Maximum invalid share tolerated in the current batch
        run_tests: Run the regenerated pytest suite
        test_timeout: Timeout for the pytest subprocess (seconds)
        now: Reference time for freshness rules on the current batch

    Returns:
        VerificationResult (passed only if every applicable check passed)
    """
    checks: dict[str, bool] = {}
    skipped: list[str] = []
    problems: list[str] = []

    def fail(check: str, message: str) -> None:
        checks[check] = False
        problems.append(f"{check}: {message}")

    def result(**extra: Any) -> VerificationResult:
        return VerificationResult(
            passed=bool(checks) and all(checks.values()),
            checks=checks, skipped=skipped,
            failure_summary="\n".join(problems) or None, **extra,
        )

    # 1-3: structural checks (short-circuit)
    if patch.base_version != contract_version:
        fail("base_version", f"patch targets v{patch.base_version}, latest is v{contract_version}")
    else:
        checks["base_version"] = True

    violations = check_policy(patch, classification)
    if violations:
        fail("policy", "; ".join(violations))
    else:
        checks["policy"] = True

    try:
        new_schema, new_rules = apply_patch(api_schema, rules, patch)
        check_rule_paths(new_rules, new_schema, patch.record_model)
        checks["patch_applies"] = True
    except (PatchError, AuditError) as e:
        fail("patch_applies", str(e))
    if not all(checks.values()):
        return result()

    # 4: generated models import
    try:
        model_cls = load_contract_models(new_schema).get(patch.record_model)
        checks["models_import"] = True
    except AuditError as e:
        fail("models_import", str(e))
        return result()

    added_rules = [r for r in new_rules if r.id not in {old.id for old in rules}]

    # 5: current batch
    current = validate_records(model_cls, current_records)
    if classification == "noisy_data":
        flagged = evaluate_rules(added_rules, current_records, now)
        if flagged:
            checks["current_batch"] = True
        else:
            fail("current_batch", "the new rules do not flag the problematic batch")
    elif current.error_rate > max_error_rate:
        fail("current_batch", (
            f"error rate {current.error_rate:.1%} > {max_error_rate:.1%}"
            f" (top: {_top_errors(current)})"
        ))
    else:
        new_rule_errors = [
            v for v in evaluate_rules(added_rules, current_records, now) if v.severity == "error"
        ]
        if new_rule_errors:
            fail("current_batch", "new rules fail on the batch: "
                 + ", ".join(f"{v.rule_id} ({v.message})" for v in new_rule_errors))
        else:
            checks["current_batch"] = True

    # 6: golden batches (backward compatibility)
    golden_failures: dict[str, int] = {}
    replay_rules = [r for r in _replayable(added_rules) if r.severity == "error"]
    if not golden:
        skipped.append("golden_batches")
    else:
        for label, records in golden.items():
            summary = validate_records(model_cls, records)
            rule_failures = evaluate_rules(replay_rules, records)
            failing = summary.invalid_records + sum(v.failing for v in rule_failures)
            if failing:
                golden_failures[label] = failing
                details = _top_errors(summary) or ", ".join(v.rule_id for v in rule_failures)
                problems.append(f"golden_batches: '{label}' has {failing} failures ({details})")
        checks["golden_batches"] = not golden_failures

    # 7: regenerated pytest suite
    if not run_tests:
        skipped.append("generated_tests")
    elif new_schema.protocol == "graphql":
        skipped.append("generated_tests")  # generated REST test suite does not apply
    else:
        ok, tail = run_generated_tests(new_schema, test_timeout)
        if ok:
            checks["generated_tests"] = True
        else:
            fail("generated_tests", tail)

    return result(current_error_rate=current.error_rate, golden_failures=golden_failures)


def verify_patch_in_store(
    store: ContractStore,
    contract_name: str,
    patch: ContractPatch,
    current_records: list[Any],
    *,
    classification: Classification,
    **options: Any,
) -> VerificationResult:
    """
    Verify a patch against the LATEST stored version, its rules and golden batches.

    Extra keyword options are passed to verify_patch.
    """
    latest = store.latest_version(contract_name)
    api_schema, _ = store.load(contract_name, latest)
    return verify_patch(
        api_schema,
        store.load_rules(contract_name, latest),
        patch,
        current_records,
        classification=classification,
        contract_version=latest,
        golden=store.list_golden(contract_name),
        **options,
    )
