"""
Record-level validation of a batch against a contract model.

Each record is validated on its own so the summary can report how many
records are invalid (not just how many errors exist). Errors are grouped by
(field path, error type) with list indexes collapsed, e.g. "products[].price".
The summary never contains record content: only indexes and counts.
"""

from collections import defaultdict
from typing import Any, Iterable

from pydantic import BaseModel, ValidationError

from auditor.contracts import ContractStore, resolve_record_model
from auditor.loaders import load_records
from auditor.models import ErrorGroup, ValidationSummary
from auditor.runtime_models import load_contract_models
from schemas import APISchema

DEFAULT_MAX_GROUPS = 20
DEFAULT_MAX_EXAMPLES = 3


def error_path(loc: Iterable[Any]) -> str:
    """
    Turn a Pydantic error location into a stable field path.

    ("products", 3, "price") -> "products[].price"; () -> "<root>".
    """
    path = ""
    for part in loc:
        if isinstance(part, int):
            path += "[]"
        else:
            path += f".{part}" if path else str(part)
    return path or "<root>"


def validate_records(
    model_cls: type[BaseModel],
    records: list[Any],
    *,
    strict: bool = False,
    max_groups: int = DEFAULT_MAX_GROUPS,
    max_examples: int = DEFAULT_MAX_EXAMPLES,
) -> ValidationSummary:
    """
    Validate every record against a Pydantic model and aggregate the errors.

    Args:
        model_cls: Generated contract model
        records: Batch records
        strict: Use Pydantic strict mode (no "42" -> 42 coercion)
        max_groups: Maximum error groups kept in the summary
        max_examples: Maximum example record indexes per group

    Returns:
        ValidationSummary (most frequent error groups first)
    """
    occurrences: dict[tuple[str, str], int] = defaultdict(int)
    affected: dict[tuple[str, str], list[int]] = defaultdict(list)
    messages: dict[tuple[str, str], str] = {}
    invalid = 0

    for index, record in enumerate(records):
        try:
            model_cls.model_validate(record, strict=strict)
        except ValidationError as e:
            invalid += 1
            seen_in_record: set[tuple[str, str]] = set()
            for err in e.errors(include_url=False):
                key = (error_path(err["loc"]), err["type"])
                occurrences[key] += 1
                messages.setdefault(key, err["msg"])
                if key not in seen_in_record:
                    seen_in_record.add(key)
                    affected[key].append(index)

    groups = [
        ErrorGroup(
            path=path,
            error_type=error_type,
            message=messages[(path, error_type)],
            occurrences=occurrences[(path, error_type)],
            affected_records=len(affected[(path, error_type)]),
            example_records=affected[(path, error_type)][:max_examples],
        )
        for path, error_type in occurrences
    ]
    # Most impactful first; path as a deterministic tie-breaker
    groups.sort(key=lambda g: (-g.affected_records, -g.occurrences, g.path, g.error_type))

    return ValidationSummary(
        model_name=model_cls.__name__,
        total_records=len(records),
        valid_records=len(records) - invalid,
        invalid_records=invalid,
        error_groups=groups[:max_groups],
        truncated_groups=max(0, len(groups) - max_groups),
    )


def validate_against_contract(
    api_schema: APISchema,
    records: list[Any],
    model_name: str | None = None,
    *,
    strict: bool = False,
) -> ValidationSummary:
    """
    Validate records against a contract (model resolved automatically if possible).

    Args:
        api_schema: Contract
        records: Batch records
        model_name: Record model; see contracts.resolve_record_model
        strict: Use Pydantic strict mode

    Returns:
        ValidationSummary
    """
    target = resolve_record_model(api_schema, model_name)
    model_cls = load_contract_models(api_schema).get(target)
    return validate_records(model_cls, records, strict=strict)


def validate_batch(
    store: ContractStore,
    contract_name: str,
    batch_path: str,
    *,
    version: int | None = None,
    model_name: str | None = None,
    record_path: str | None = None,
    fmt: str | None = None,
    strict: bool = False,
) -> ValidationSummary:
    """
    End-to-end: load a contract version and a batch file, validate, summarize.

    This is the entry point the LangGraph `profile_and_validate` node will call.

    Args:
        store: Contract store
        contract_name: Contract to apply
        batch_path: Data file (json, jsonl or csv)
        version: Contract version (latest when None)
        model_name: Record model (auto-resolved when None)
        record_path: Dotted path to the record list inside a JSON document
        fmt: Force the batch format
        strict: Use Pydantic strict mode

    Returns:
        ValidationSummary tagged with the contract name and version used
    """
    api_schema, used_version = store.load(contract_name, version)
    records = load_records(batch_path, record_path=record_path, fmt=fmt)
    summary = validate_against_contract(api_schema, records, model_name, strict=strict)
    return summary.model_copy(
        update={"contract_name": contract_name, "contract_version": used_version}
    )
