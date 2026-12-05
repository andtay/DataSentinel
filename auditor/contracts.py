"""
Versioned, immutable contract store.

A contract is an ``APISchema`` (the same structure every parser produces)
saved as ``<root>/<name>/v<N>.json``. Versions are append-only: saving never
overwrites an existing file, so every audit can be traced back to the exact
contract it used.
"""

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from auditor.rules import dump_rules, parse_rules
from core.exceptions import AuditError
from schemas import APISchema

if TYPE_CHECKING:
    from auditor.profiling import BatchProfile
    from auditor.rules import Rule

# Envelope format version, bumped if the on-disk layout ever changes
CONTRACT_FORMAT_VERSION = 1

_VERSION_FILE = re.compile(r"^v(\d+)\.json$")
# Golden batches are small on purpose: they are replayed on every verification
MAX_GOLDEN_RECORDS = 200

_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")


class ContractStore:
    """
    Read and write versioned contracts under a root directory.

    Layout::

        <root>/<name>/v1.json
        <root>/<name>/v2.json
    """

    def __init__(self, root: str | Path):
        """
        Args:
            root: Directory that holds one sub-directory per contract
        """
        self.root = Path(root)

    # ------------------------------------------------------------------ query

    def list_contracts(self) -> list[str]:
        """Return the names of all contracts that have at least one version."""
        if not self.root.is_dir():
            return []
        return sorted(p.name for p in self.root.iterdir() if p.is_dir() and self.versions(p.name))

    def versions(self, name: str) -> list[int]:
        """Return the existing versions of a contract, ascending (empty if none)."""
        directory = self._contract_dir(name)
        if not directory.is_dir():
            return []
        found = []
        for path in directory.iterdir():
            match = _VERSION_FILE.match(path.name)
            if match:
                found.append(int(match.group(1)))
        return sorted(found)

    def latest_version(self, name: str) -> int:
        """Return the newest version number, or raise AuditError if none exists."""
        versions = self.versions(name)
        if not versions:
            raise AuditError(f"Contract '{name}' does not exist", details={"root": str(self.root)})
        return versions[-1]

    # ------------------------------------------------------------- read/write

    def load(self, name: str, version: int | None = None) -> tuple[APISchema, int]:
        """
        Load a contract.

        Args:
            name: Contract name
            version: Version to load; the latest one when None

        Returns:
            Tuple of (APISchema, version actually loaded)

        Raises:
            AuditError: If the contract/version does not exist or is corrupt
        """
        resolved = self.latest_version(name) if version is None else version
        path = self._version_path(name, resolved)
        if not path.is_file():
            raise AuditError(
                f"Contract '{name}' has no version {resolved}",
                details={"available": self.versions(name)},
            )
        try:
            envelope = json.loads(path.read_text(encoding="utf-8"))
            return APISchema.model_validate(envelope["schema"]), resolved
        except (ValueError, KeyError) as e:
            raise AuditError(f"Corrupt contract file {path}: {e}")

    def save(
        self,
        name: str,
        api_schema: APISchema,
        note: str | None = None,
        rules: "list[Rule] | None" = None,
    ) -> int:
        """
        Save a new version of a contract (never overwrites).

        Business rules are stored in the same envelope, so a rule change is a
        new contract version with the same traceability as a schema change.

        Args:
            name: Contract name (letters, digits, '_', '-', '.')
            api_schema: Contract content
            note: Optional free-text reason stored in the envelope
            rules: Business rules for this version (see auditor/rules.py)

        Returns:
            The new version number (1 for a new contract)
        """
        existing = self.versions(name)
        version = (existing[-1] + 1) if existing else 1
        path = self._version_path(name, version)
        path.parent.mkdir(parents=True, exist_ok=True)

        envelope = {
            "format_version": CONTRACT_FORMAT_VERSION,
            "name": name,
            "version": version,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "note": note,
            "schema": api_schema.model_dump(mode="json"),
            "rules": dump_rules(rules or []),
        }
        # "x" mode: fail instead of overwriting if a concurrent writer won
        try:
            with path.open("x", encoding="utf-8") as fh:
                json.dump(envelope, fh, indent=2, ensure_ascii=False)
        except FileExistsError:
            raise AuditError(f"Contract '{name}' v{version} already exists")
        return version

    def load_rules(self, name: str, version: int | None = None) -> "list[Rule]":
        """
        Load the business rules stored with a contract version.

        Returns:
            Validated rules (empty list when the version has none)
        """
        resolved = self.latest_version(name) if version is None else version
        path = self._version_path(name, resolved)
        if not path.is_file():
            raise AuditError(f"Contract '{name}' has no version {resolved}")
        try:
            envelope = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as e:
            raise AuditError(f"Corrupt contract file {path}: {e}")
        return parse_rules(envelope.get("rules") or [])

    # -------------------------------------------------------------- baseline

    def save_baseline(self, name: str, profile: "BatchProfile", contract_version: int) -> Path:
        """
        Store the profile of the last ACCEPTED batch (overwrites the previous one).

        Unlike contract versions, the baseline is a moving reference. Profiles
        hold redacted values only (see auditor.redaction).
        """
        directory = self._contract_dir(name)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "baseline.json"
        envelope = {
            "contract_version": contract_version,
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "profile": profile.model_dump(mode="json"),
        }
        path.write_text(json.dumps(envelope, indent=2, ensure_ascii=False), encoding="utf-8")
        return path

    def load_baseline(self, name: str) -> "BatchProfile | None":
        """Return the baseline profile, or None when none has been saved."""
        from auditor.profiling import BatchProfile  # local import: avoid a cycle

        path = self._contract_dir(name) / "baseline.json"
        if not path.is_file():
            return None
        try:
            envelope = json.loads(path.read_text(encoding="utf-8"))
            return BatchProfile.model_validate(envelope["profile"])
        except (ValueError, KeyError) as e:
            raise AuditError(f"Corrupt baseline file {path}: {e}")

    # ---------------------------------------------------------------- golden

    def add_golden(self, name: str, records: list, label: str) -> Path:
        """
        Store a small accepted batch used for backward-compatibility replay.

        Golden batches hold RAW records (they must be replayable), so treat the
        golden/ directory as sensitive: prefer synthetic or approved samples.
        Batches larger than MAX_GOLDEN_RECORDS keep their first records only.

        Args:
            name: Contract name
            records: Accepted records
            label: Batch label (same character rules as contract names)

        Returns:
            Path of the stored batch
        """
        if not _SAFE_NAME.match(label):
            raise AuditError(f"Invalid golden batch label '{label}'")
        directory = self._contract_dir(name) / "golden"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{label}.json"
        if path.exists():
            raise AuditError(f"Golden batch '{label}' already exists for '{name}'")
        path.write_text(
            json.dumps(records[:MAX_GOLDEN_RECORDS], ensure_ascii=False), encoding="utf-8"
        )
        return path

    def list_golden(self, name: str) -> dict[str, list]:
        """Return every golden batch of a contract: {label: records}."""
        directory = self._contract_dir(name) / "golden"
        if not directory.is_dir():
            return {}
        batches = {}
        for path in sorted(directory.glob("*.json")):
            try:
                batches[path.stem] = json.loads(path.read_text(encoding="utf-8"))
            except ValueError as e:
                raise AuditError(f"Corrupt golden batch {path}: {e}")
        return batches

    # --------------------------------------------------------------- helpers

    def _contract_dir(self, name: str) -> Path:
        """Validate the name (no path traversal) and return its directory."""
        if not _SAFE_NAME.match(name):
            raise AuditError(
                f"Invalid contract name '{name}'",
                details={"allowed": "letters, digits, '_', '-', '.' (max 100)"},
            )
        return self.root / name

    def _version_path(self, name: str, version: int) -> Path:
        return self._contract_dir(name) / f"v{version}.json"


def resolve_record_model(api_schema: APISchema, model_name: str | None = None) -> str:
    """
    Decide which model each record of a batch must satisfy.

    Args:
        api_schema: Contract
        model_name: Explicit model name; required when the contract has
            several candidate response models

    Returns:
        Model name present in ``api_schema.models``

    Raises:
        AuditError: If the model is unknown or the choice is ambiguous
    """
    if model_name is not None:
        if model_name not in api_schema.models:
            raise AuditError(
                f"Model '{model_name}' is not part of the contract",
                details={"models": sorted(api_schema.models)},
            )
        return model_name

    # Default: the response model when the contract has a single endpoint
    candidates = {
        e.response_model.name
        for e in api_schema.endpoints
        if e.response_model.name in api_schema.models
    }
    if len(candidates) == 1:
        return candidates.pop()
    raise AuditError(
        "Cannot choose the record model automatically; pass model_name",
        details={"candidates": sorted(candidates) or sorted(api_schema.models)},
    )
