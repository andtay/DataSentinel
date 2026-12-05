"""
Deterministic core of the DataSentinel data-contract auditor.

This package must not import LangChain or LangGraph: everything here is exact,
reproducible and testable without network or LLM access.
"""

from auditor.audit import audit_batch, audit_records
from auditor.contracts import ContractStore, resolve_record_model
from auditor.drift import detect_drift
from auditor.loaders import load_records
from auditor.models import (
    DriftKind,
    DriftReport,
    DriftThresholds,
    ErrorGroup,
    ContractPatch,
    FieldDrift,
    PatchOp,
    RuleViolation,
    ValidationSummary,
    VerificationResult,
)
from auditor.patching import apply_patch, check_policy
from auditor.profiling import BatchProfile, FieldProfile, profile_records
from auditor.redaction import redact
from auditor.rules import Rule, evaluate_rules, load_rules_file, parse_rules
from auditor.runtime_models import ContractModels, load_contract_models
from auditor.sandbox import verify_patch, verify_patch_in_store
from auditor.validation import (
    error_path,
    validate_against_contract,
    validate_batch,
    validate_records,
)

__all__ = [
    "BatchProfile",
    "ContractModels",
    "DriftKind",
    "DriftReport",
    "DriftThresholds",
    "FieldDrift",
    "FieldProfile",
    "audit_batch",
    "audit_records",
    "detect_drift",
    "profile_records",
    "redact",
    "ContractPatch",
    "PatchOp",
    "VerificationResult",
    "apply_patch",
    "check_policy",
    "verify_patch",
    "verify_patch_in_store",
    "Rule",
    "RuleViolation",
    "evaluate_rules",
    "load_rules_file",
    "parse_rules",
    "ContractStore",
    "ErrorGroup",
    "ValidationSummary",
    "error_path",
    "load_contract_models",
    "load_records",
    "resolve_record_model",
    "validate_against_contract",
    "validate_batch",
    "validate_records",
]
