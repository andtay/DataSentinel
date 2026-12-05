"""
JSON type inference parser.

This module implements a type inference engine that analyzes JSON data
and automatically infers Pydantic model schemas with validation rules.
"""

import re
from pathlib import Path
from typing import Any

from loguru import logger

from core.exceptions import ParserError
from core.utils import is_url
from parsers.base_parser import BaseParser
from schemas import (
    APISchema,
    Endpoint,
    FieldSchema,
    FieldType,
    ModelSchema,
    PYTHON_TYPE_MAP,
)


class JSONInferenceParser(BaseParser):
    """
    Type inference engine for raw JSON data.
    
    This parser analyzes JSON structure and automatically infers:
    - Field types from values
    - Validation patterns (email, URL, UUID, dates)
    - Nested object structures
    - Array item types
    - Optional vs required fields (with multiple samples)
    """
    
    def __init__(self, source: str | Path, auth_handler=None):
        """
        Initialize JSON inference parser.

        Args:
            source: Path to JSON file or REST endpoint URL
            auth_handler: Optional AuthHandler (forwarded to BaseParser).
        """
        super().__init__(source, auth_handler=auth_handler)
        self.infer_patterns = True  # Detect patterns in strings
        # Nested models discovered during inference (name -> model)
        self._nested_models: dict[str, ModelSchema] = {}
    
    async def parse(self) -> APISchema:
        """
        Parse JSON and infer schema.
        
        Returns:
            APISchema with inferred models and endpoint
            
        Raises:
            ParserError: If JSON cannot be parsed or inferred
        """
        logger.info(f"Inferring schema from JSON source: {self.source}")
        
        # Validate source
        if not self.validate_source():
            raise ParserError(f"Invalid source: {self.source}")
        
        # Load JSON data
        json_data = await self._load_json_data()
        
        # Determine base URL
        if is_url(self.source):
            from core.utils import extract_base_url
            base_url = extract_base_url(self.source)
        else:
            base_url = "http://localhost"
        
        # Infer model from JSON structure (fresh nested-model registry)
        self._nested_models = {}
        inferred_model = self._infer_model_from_json(json_data, "InferredModel")
        
        # Collect all models (including nested ones)
        all_models = self._collect_all_models(inferred_model, json_data)
        
        # Create endpoint
        endpoint = Endpoint(
            path="/data",
            method="GET",
            summary="Inferred endpoint",
            description="Auto-generated from JSON sample",
            operation_id="get_data",
            request_model=None,
            response_model=inferred_model,  # Keep as ModelSchema object
            # A top-level JSON array means the endpoint returns a list of items
            response_is_list=isinstance(json_data, list),
            auth_required=False,
            deprecated=False
        )
        
        # Create API schema
        api_schema = APISchema(
            title="Inferred API",
            version="1.0.0",
            base_url=base_url,
            description="Auto-generated schema from JSON inference",
            endpoints=[endpoint],
            models=all_models,
            auth_config=None
        )
        
        # Validate
        self._validate_parsed_schema(api_schema)
        
        logger.info(
            f"Successfully inferred schema: "
            f"{len(api_schema.models)} models, "
            f"{len(api_schema.endpoints)} endpoints"
        )
        
        return api_schema
    
    async def _load_json_data(self) -> Any:
        """
        Load JSON data from source.
        
        Returns:
            Parsed JSON data
            
        Raises:
            ParserError: If JSON cannot be loaded
        """
        if is_url(self.source):
            # Fetch from URL
            return await self._fetch_url(self.source)
        else:
            # Load from file
            path = Path(self.source)
            return self._load_file(path)
    
    def _infer_model_from_json(
        self,
        data: Any,
        model_name: str = "InferredModel"
    ) -> ModelSchema:
        """
        Infer a Pydantic model from a JSON value.

        Objects are analyzed as a single sample; arrays are analyzed using
        ALL their object items (multi-sample inference), producing a model
        named ``<model_name>Item``.

        Args:
            data: JSON data to analyze
            model_name: Name for the model

        Returns:
            ModelSchema with inferred fields (nested models are registered
            in self._nested_models)

        Raises:
            ParserError: If data contains no JSON object to infer from
        """
        if isinstance(data, dict):
            return self._infer_model_from_samples([data], model_name)

        if isinstance(data, list) and any(isinstance(item, dict) for item in data):
            return self._infer_model_from_samples(data, f"{model_name}Item")

        raise ParserError(
            "Cannot infer model from non-dict, non-list data",
            details={"data_type": type(data).__name__}
        )

    def _infer_model_from_samples(
        self, samples: list[Any], model_name: str
    ) -> ModelSchema:
        """
        Infer one model from several JSON objects describing the same entity.

        Rules (applied per key, across all samples):
        - The field set is the union of keys, in first-seen order.
        - A field is required only if it is present in every sample and is
          never null; otherwise it becomes Optional[...] = None.
        - The type comes from all non-null values (int + float -> float,
          incompatible types -> Any).
        - Nested objects / arrays of objects are inferred from all their
          values, so keys seen only in some items become optional fields.

        Args:
            samples: JSON values; non-dict entries are ignored
            model_name: Name for the model

        Returns:
            ModelSchema for the samples

        Raises:
            ParserError: If no sample is a JSON object
        """
        dict_samples = [s for s in samples if isinstance(s, dict)]
        if not dict_samples:
            raise ParserError(
                "Cannot infer model: no JSON objects among samples",
                details={"model": model_name, "samples": len(samples)},
            )

        # Collect the values of every key across samples
        values_by_key: dict[str, list[Any]] = {}
        for sample in dict_samples:
            for key, value in sample.items():
                values_by_key.setdefault(key, []).append(value)

        fields: list[FieldSchema] = []
        for key, values in values_by_key.items():
            field = self._infer_field_from_values(key, values)
            present_in_all = len(values) == len(dict_samples)
            never_null = all(v is not None for v in values)
            field.required = present_in_all and never_null
            fields.append(field)

        count = len(dict_samples)
        return ModelSchema(
            name=self._normalize_model_name(model_name),
            fields=fields,
            description=f"Inferred from {count} JSON sample{'s' if count != 1 else ''}",
            example=dict_samples[0],
        )

    def _infer_field_from_value(self, name: str, value: Any) -> FieldSchema:
        """
        Infer field schema from a single value (single-sample convenience).

        Args:
            name: Field name
            value: Field value

        Returns:
            FieldSchema with inferred type and constraints
        """
        return self._infer_field_from_values(name, [value])

    def _infer_field_from_values(self, name: str, values: list[Any]) -> FieldSchema:
        """
        Infer a field schema from every value observed for one key.

        Args:
            name: Original key name
            values: All observed values (may include None)

        Returns:
            FieldSchema (``required`` is decided by the caller)
        """
        field_name = self._normalize_field_name(name)
        non_null = [v for v in values if v is not None]
        field_type = self._merge_types(non_null)

        field = FieldSchema(
            name=field_name,
            alias=self._field_alias(name, field_name),
            type=field_type,
            required=True,
            description="Inferred from sample data",
            example=non_null[0] if non_null else None,
        )

        if field_type == FieldType.STRING:
            self._apply_string_inference(field, non_null)

        elif field_type == FieldType.INTEGER:
            # Bounds derived from ALL observed values (still heuristic)
            field.min_value = 0 if min(non_null) >= 0 else min(non_null) - 1000
            field.max_value = max(non_null) + 1000

        elif field_type == FieldType.FLOAT:
            numbers = [float(v) for v in non_null]
            field.min_value = 0.0 if min(numbers) >= 0 else min(numbers) - 1000.0
            field.max_value = max(numbers) + 1000.0

        elif field_type == FieldType.ARRAY:
            items = [item for lst in non_null for item in lst]
            non_null_items = [i for i in items if i is not None]
            if non_null_items:
                field.item_type = self._merge_types(non_null_items)
            if field.item_type == FieldType.OBJECT:
                # One item model inferred from the items of every sample
                field.nested_model = self._register_nested_model(
                    f"{field_name}_item", non_null_items
                )
            longest = max((len(lst) for lst in non_null), default=0)
            field.min_items = 0
            field.max_items = max(longest * 2, 100)

        elif field_type == FieldType.OBJECT:
            field.nested_model = self._register_nested_model(
                field_name.title().replace("_", ""), non_null
            )

        return field

    def _apply_string_inference(self, field: FieldSchema, values: list[str]) -> None:
        """
        Detect a format shared by ALL string values and set length bounds.

        A format type (email, url, uuid, date, datetime) is only assigned when
        every observed value matches the same pattern; otherwise the field
        stays a plain string.
        """
        if self.infer_patterns and values:
            detected = {self._detect_string_pattern(v) for v in values}
            if len(detected) == 1 and None not in detected:
                pattern_name, pattern_regex = next(iter(detected))
                field.pattern = pattern_regex
                field.type = {
                    "email": FieldType.EMAIL,
                    "url": FieldType.URL,
                    "uuid": FieldType.UUID,
                    "iso_date": FieldType.DATE,
                    # Must be DATETIME: Pydantic rejects "2024-01-15T10:30:00Z"
                    # as a `date` (date_from_datetime_inexact).
                    "iso_datetime": FieldType.DATETIME,
                }[pattern_name]

        if values:
            if all(values):
                field.min_length = 1
            field.max_length = max(max(len(v) for v in values) * 2, 255)

    def _merge_types(self, values: list[Any]) -> FieldType:
        """
        Merge the types of several non-null values into one FieldType.

        Returns ANY for no values or incompatible types, FLOAT for a mix of
        integers and floats.
        """
        types = {self._infer_field_type(v) for v in values}
        if not types:
            return FieldType.ANY
        if len(types) == 1:
            return types.pop()
        if types == {FieldType.INTEGER, FieldType.FLOAT}:
            return FieldType.FLOAT
        logger.debug(f"Incompatible types {sorted(t.value for t in types)}, using ANY")
        return FieldType.ANY

    def _register_nested_model(self, base_name: str, samples: list[Any]) -> str:
        """
        Infer and register a nested model from all its samples.

        Args:
            base_name: Preferred model name (normalized to PascalCase)
            samples: All observed objects for this nested position

        Returns:
            Registered model name (suffixed if the name is already taken)
        """
        name = self._normalize_model_name(base_name) or "NestedModel"
        candidate, counter = name, 2
        while candidate in self._nested_models:
            candidate = f"{name}{counter}"
            counter += 1

        # Reserve the name before recursing so deeper levels don't take it
        self._nested_models[candidate] = None  # type: ignore[assignment]
        dict_samples = [s for s in samples if isinstance(s, dict)]
        if dict_samples:
            model = self._infer_model_from_samples(dict_samples, candidate)
        else:
            model = ModelSchema(name=candidate, fields=[], description="Empty object")
        self._nested_models[candidate] = model
        return candidate

    def _collect_all_models(self, root_model: ModelSchema, json_data: Any) -> dict[str, ModelSchema]:
        """
        Collect the root model plus every nested model registered during inference.

        Args:
            root_model: The root model
            json_data: Original JSON data (kept for API compatibility)

        Returns:
            Dictionary of all models, root first
        """
        models = {root_model.name: root_model}
        for name, model in self._nested_models.items():
            if model is not None and name not in models:
                models[name] = model
        return models

    def _infer_field_type(self, value: Any) -> FieldType:
        """
        Infer field type from value.
        
        Args:
            value: Value to analyze
            
        Returns:
            Inferred FieldType
        """
        # Handle None
        if value is None:
            return FieldType.ANY
        
        # Get Python type
        python_type = type(value)
        
        # Map to FieldType
        if python_type in PYTHON_TYPE_MAP:
            return PYTHON_TYPE_MAP[python_type]
        
        # Default to ANY for unknown types
        logger.warning(f"Unknown type {python_type}, defaulting to ANY")
        return FieldType.ANY
    
    def _detect_string_pattern(self, value: str) -> tuple[str, str] | None:
        """
        Detect common patterns in string values.
        
        Args:
            value: String value to analyze
            
        Returns:
            Tuple of (pattern_name, regex_pattern) if detected, None otherwise
        """
        patterns = {
            'email': r'^[\w\.-]+@[\w\.-]+\.\w+$',
            'url': r'^https?://[^\s]+$',
            'uuid': r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$',
            'iso_date': r'^\d{4}-\d{2}-\d{2}$',
            'iso_datetime': r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}',
        }
        
        for pattern_name, pattern in patterns.items():
            if re.match(pattern, value, re.IGNORECASE):
                logger.debug(f"Detected {pattern_name} pattern in value: {value[:50]}")
                return (pattern_name, pattern)
        
        return None
    
    def extract_endpoints(self, spec: Any) -> list[Endpoint]:
        """
        Extract endpoints from JSON data.
        
        For JSON inference, we create a single GET endpoint.
        
        Args:
            spec: JSON data (not used, endpoint is synthetic)
            
        Returns:
            List with single endpoint
        """
        # This is handled in parse() method
        return []
    
    def extract_models(self, spec: Any) -> dict[str, ModelSchema]:
        """
        Extract models from JSON data.
        
        Args:
            spec: JSON data
            
        Returns:
            Dictionary of inferred models
        """
        # This is handled in parse() method
        return {}
    
    def analyze_multiple_samples(self, samples: list[dict[str, Any]]) -> ModelSchema:
        """
        Analyze multiple JSON samples to detect optional fields.

        Fields missing from some samples (or null in any) become optional.
        Nested models are registered in self._nested_models.

        Args:
            samples: List of JSON objects to analyze

        Returns:
            ModelSchema with accurate required/optional field detection
        """
        if not samples:
            raise ParserError("No samples provided for analysis")
        return self._infer_model_from_samples(samples, "InferredModel")

# Made with Bob
