"""
One-call deterministic audit of a batch: validate + profile + drift.

This is what the LangGraph `profile_and_validate` node calls. It loads the
batch once and returns both the DriftReport (input for diagnosis) and the
BatchProfile (to be saved as the new baseline if the batch is accepted).
"""

from typing import Any

from auditor.contracts import ContractStore, resolve_record_model
from auditor.drift import detect_drift
from auditor.loaders import load_records
from auditor.models import DriftReport, DriftThresholds
from auditor.profiling import BatchProfile, profile_records
from auditor.validation import validate_against_contract
from schemas import APISchema


def audit_records(
    api_schema: APISchema,
    records: list[Any],
    *,
    model_name: str | None = None,
    baseline: BatchProfile | None = None,
    thresholds: DriftThresholds | None = None,
    strict: bool = False,
) -> tuple[DriftReport, BatchProfile]:
    """
    Audit in-memory records against a contract.

    Args:
        api_schema: Contract
        records: Batch records
        model_name: Record model (auto-resolved when None)
        baseline: Profile of the last accepted batch, if any
        thresholds: Drift thresholds
        strict: Pydantic strict mode for validation

    Returns:
        Tuple of (DriftReport, BatchProfile of this batch)
    """
    target = resolve_record_model(api_schema, model_name)
    validation = validate_against_contract(api_schema, records, target, strict=strict)
    profile = profile_records(records)
    drifts = detect_drift(api_schema, target, profile, baseline, thresholds)
    report = DriftReport(
        record_model=target,
        validation=validation,
        field_drifts=drifts,
        rows=len(records),
        baseline_rows=baseline.record_count if baseline else None,
    )
    return report, profile


def audit_batch(
    store: ContractStore,
    contract_name: str,
    batch_path: str,
    *,
    version: int | None = None,
    model_name: str | None = None,
    record_path: str | None = None,
    fmt: str | None = None,
    thresholds: DriftThresholds | None = None,
    strict: bool = False,
) -> tuple[DriftReport, BatchProfile]:
    """
    Audit a batch file against a stored contract and its stored baseline.

    Args:
        store: Contract store
        contract_name: Contract to apply
        batch_path: Data file (json, jsonl or csv)
        version: Contract version (latest when None)
        model_name: Record model (auto-resolved when None)
        record_path: Dotted path to the record list inside a JSON document
        fmt: Force the batch format
        thresholds: Drift thresholds
        strict: Pydantic strict mode for validation

    Returns:
        Tuple of (DriftReport tagged with contract name/version, BatchProfile)
    """
    api_schema, used_version = store.load(contract_name, version)
    records = load_records(batch_path, record_path=record_path, fmt=fmt)
    report, profile = audit_records(
        api_schema,
        records,
        model_name=model_name,
        baseline=store.load_baseline(contract_name),
        thresholds=thresholds,
        strict=strict,
    )
    tagged_validation = report.validation.model_copy(
        update={"contract_name": contract_name, "contract_version": used_version}
    )
    report = report.model_copy(update={
        "contract_name": contract_name,
        "contract_version": used_version,
        "validation": tagged_validation,
    })
    return report, profile
