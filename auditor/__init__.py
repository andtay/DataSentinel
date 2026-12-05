"""
Deterministic core of the DataSentinel data-contract auditor.

This package must not import LangChain or LangGraph: everything here is exact,
reproducible and testable without network or LLM access.
"""

from auditor.contracts import ContractStore, resolve_record_model
from auditor.loaders import load_records
from auditor.models import ErrorGroup, ValidationSummary
from auditor.runtime_models import ContractModels, load_contract_models
from auditor.validation import (
    error_path,
    validate_against_contract,
    validate_batch,
    validate_records,
)

__all__ = [
    "ContractModels",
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
