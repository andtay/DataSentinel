"""
Load the Pydantic models of a contract at runtime.

The models are rendered with the SAME generator that produces the shipped
``models.py`` (generators/models_generator.py) and then imported from a
temporary directory. The auditor therefore validates with exactly the code a
generated service would run, instead of re-implementing the type mapping.
"""

import hashlib
import importlib.util
import sys
import tempfile
from pathlib import Path
from types import ModuleType

from pydantic import BaseModel

from core.exceptions import AuditError
from generators.models_generator import ModelsGenerator
from schemas import APISchema

# Imported contract modules, keyed by a hash of the contract content
_MODULE_CACHE: dict[str, ModuleType] = {}
_MODULE_PREFIX = "datasentinel_contract_"


class ContractModels:
    """Access to the Pydantic classes generated for one contract."""

    def __init__(self, module: ModuleType, api_schema: APISchema):
        self._module = module
        self._api_schema = api_schema

    @property
    def module_name(self) -> str:
        """Name under which the generated module was imported."""
        return self._module.__name__

    def get(self, model_name: str) -> type[BaseModel]:
        """
        Return the generated class for a model of the contract.

        Raises:
            AuditError: If the model is not part of the contract
        """
        if model_name not in self._api_schema.models:
            raise AuditError(
                f"Model '{model_name}' is not part of the contract",
                details={"models": sorted(self._api_schema.models)},
            )
        cls = getattr(self._module, model_name, None)
        if not (isinstance(cls, type) and issubclass(cls, BaseModel)):
            raise AuditError(f"Generated module has no Pydantic class '{model_name}'")
        return cls


def load_contract_models(api_schema: APISchema) -> ContractModels:
    """
    Render and import the models of a contract (cached by content hash).

    Args:
        api_schema: Contract

    Returns:
        ContractModels giving access to the generated classes

    Raises:
        AuditError: If rendering or importing the generated code fails
    """
    digest = hashlib.sha256(api_schema.model_dump_json().encode("utf-8")).hexdigest()[:16]
    module = _MODULE_CACHE.get(digest)
    if module is None:
        module = _render_and_import(api_schema, f"{_MODULE_PREFIX}{digest}")
        _MODULE_CACHE[digest] = module
    return ContractModels(module, api_schema)


def clear_cache() -> None:
    """Forget every imported contract module (mainly for tests)."""
    for module in _MODULE_CACHE.values():
        sys.modules.pop(module.__name__, None)
    _MODULE_CACHE.clear()


def _render_and_import(api_schema: APISchema, module_name: str) -> ModuleType:
    """Generate models.py into a temp dir and import it under module_name."""
    with tempfile.TemporaryDirectory(prefix="datasentinel_models_") as tmp:
        try:
            models_file = ModelsGenerator(api_schema, Path(tmp)).generate()
        except Exception as e:
            raise AuditError(f"Cannot render contract models: {e}")

        spec = importlib.util.spec_from_file_location(module_name, models_file)
        if spec is None or spec.loader is None:
            raise AuditError(f"Cannot import generated models from {models_file}")
        module = importlib.util.module_from_spec(spec)
        # Register before executing: Pydantic resolves forward references
        # (from __future__ import annotations + model_rebuild()) through
        # sys.modules[cls.__module__].
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception as e:
            sys.modules.pop(module_name, None)
            raise AuditError(f"Generated models failed to import: {e}")
    return module
