"""
Batch loaders: turn a data file into a list of records.

Supported formats (standard library only):
- ``json``  : a list of records, a single object, or an object holding the
              list under ``record_path`` (e.g. "products" or "data.items")
- ``jsonl`` : one JSON value per line (blank lines ignored)
- ``csv``   : header row + rows; empty cells become None. Values stay strings
              and rely on Pydantic's lax coercion ("42" -> 42).
"""

import csv
import json
from pathlib import Path
from typing import Any

from core.exceptions import AuditError

SUPPORTED_FORMATS = ("json", "jsonl", "csv")


def load_records(
    path: str | Path,
    record_path: str | None = None,
    fmt: str | None = None,
) -> list[Any]:
    """
    Load a batch of records from a file.

    Args:
        path: Data file
        record_path: Dotted path to the record list inside a JSON document
        fmt: Force a format; inferred from the extension when None

    Returns:
        List of records (usually dicts)

    Raises:
        AuditError: If the file is missing, malformed or has an unexpected shape
    """
    path = Path(path)
    if not path.is_file():
        raise AuditError(f"Batch file not found: {path}")

    fmt = (fmt or path.suffix.lstrip(".")).lower()
    if fmt not in SUPPORTED_FORMATS:
        raise AuditError(f"Unsupported batch format '{fmt}'", details={"supported": SUPPORTED_FORMATS})

    try:
        if fmt == "json":
            document = json.loads(path.read_text(encoding="utf-8"))
        elif fmt == "jsonl":
            document = [
                json.loads(line)
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        else:
            document = _read_csv(path)
    except (ValueError, OSError, csv.Error) as e:
        raise AuditError(f"Cannot read batch {path}: {e}")

    if record_path:
        document = _follow_path(document, record_path)

    # A single object is a batch of one record
    if isinstance(document, dict):
        return [document]
    if isinstance(document, list):
        return document
    raise AuditError(
        "Batch must be a JSON object or a list of records",
        details={"found": type(document).__name__},
    )


def _read_csv(path: Path) -> list[dict[str, Any]]:
    """Read a CSV file into dicts, mapping empty cells to None."""
    with path.open(newline="", encoding="utf-8-sig") as fh:
        return [
            {key: (value if value != "" else None) for key, value in row.items()}
            for row in csv.DictReader(fh)
        ]


def _follow_path(document: Any, record_path: str) -> Any:
    """Descend into nested objects following a dotted path such as 'data.items'."""
    current = document
    for key in record_path.split("."):
        if not isinstance(current, dict) or key not in current:
            raise AuditError(
                f"record_path '{record_path}' not found in batch",
                details={"missing_key": key},
            )
        current = current[key]
    return current
