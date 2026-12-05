"""
Schema and distribution drift: contract vs batch profile vs baseline profile.

Two families of checks:

1. Contract vs batch (always): new keys, keys missing from the whole batch,
   incompatible types, nulls in non-nullable fields, broken formats and
   values outside a declared enum. Unlike validation (which stops at the
   first problem per field and ignores unknown keys), these report the share
   of affected containers per field, which is what a diagnosis needs.
2. Baseline vs batch (when a baseline exists and samples are large enough):
   null-rate, presence, median and category shifts, and volume changes.
"""

from typing import Iterable

from auditor.models import DriftKind, DriftThresholds, FieldDrift
from auditor.profiling import ROOT, BatchProfile, FieldProfile
from schemas import APISchema, FieldSchema, FieldType

# JSON types that satisfy each contract type (before lax coercion)
_COMPATIBLE: dict[FieldType, set[str]] = {
    FieldType.STRING: {"string"},
    FieldType.INTEGER: {"integer"},
    FieldType.FLOAT: {"integer", "float"},
    FieldType.BOOLEAN: {"boolean"},
    FieldType.ARRAY: {"array"},
    FieldType.OBJECT: {"object"},
    FieldType.DATE: {"string"},
    FieldType.DATETIME: {"string"},
    FieldType.UUID: {"string"},
    FieldType.EMAIL: {"string"},
    FieldType.URL: {"string"},
}

# Strings that Pydantic lax mode coerces into the contract type
_COERCIBLE_KEY: dict[FieldType, str] = {
    FieldType.INTEGER: "integer",
    FieldType.FLOAT: "number",
    FieldType.BOOLEAN: "boolean",
}

# Contract format types -> profile format names (parsers.json_inference_parser)
_FORMAT_NAME: dict[FieldType, str] = {
    FieldType.EMAIL: "email",
    FieldType.URL: "url",
    FieldType.UUID: "uuid",
    FieldType.DATE: "iso_date",
    FieldType.DATETIME: "iso_datetime",
}


def contract_index(api_schema: APISchema, model_name: str) -> tuple[dict[str, FieldSchema], set[str]]:
    """
    Flatten a contract model into payload paths.

    Args:
        api_schema: Contract
        model_name: Record model

    Returns:
        Tuple of ({path: FieldSchema}, set of container paths the contract
        describes, including ROOT)
    """
    fields: dict[str, FieldSchema] = {}
    containers: set[str] = {ROOT}

    def walk(name: str, prefix: str, visited: frozenset[str]) -> None:
        model = api_schema.models.get(name)
        if model is None:
            return
        for field in model.fields:
            key = field.alias or field.name
            path = f"{prefix}.{key}" if prefix else key
            fields[path] = field
            nested = field.nested_model
            if not nested or nested not in api_schema.models or nested in visited:
                continue
            if field.type == FieldType.OBJECT:
                containers.add(path)
                walk(nested, path, visited | {nested})
            elif field.type == FieldType.ARRAY and field.item_type == FieldType.OBJECT:
                containers.add(f"{path}[]")
                walk(nested, f"{path}[]", visited | {nested})

    walk(model_name, "", frozenset({model_name}))
    return fields, containers


def _type_summary(counts: dict[str, int]) -> str:
    """'string:3, integer:7' ordered by frequency."""
    return ", ".join(f"{t}:{n}" for t, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def _expected(field: FieldSchema) -> str:
    """Compact description of a contract field."""
    flags = ["required" if field.required else "optional"]
    if field.nullable:
        flags.append("nullable")
    return f"{field.type.value} ({', '.join(flags)})"


def _ratio(part: int, whole: int) -> float:
    return min(1.0, part / whole) if whole else 0.0


def detect_contract_drift(
    api_schema: APISchema, model_name: str, profile: BatchProfile
) -> list[FieldDrift]:
    """
    Compare the batch profile with the contract.

    Args:
        api_schema: Contract
        model_name: Record model
        profile: Batch profile

    Returns:
        Unsorted list of FieldDrift
    """
    expected_fields, known_containers = contract_index(api_schema, model_name)
    drifts: list[FieldDrift] = []

    # New keys: report only the top-most unknown path (its children are noise)
    for path, observed in profile.fields.items():
        if path in expected_fields or observed.parent not in known_containers:
            continue
        drifts.append(FieldDrift(
            path=path,
            kind=DriftKind.NEW_FIELD,
            observed=_type_summary(observed.type_counts) or "null only",
            affected_ratio=observed.presence_ratio,
            sample_values=observed.examples,
        ))

    for path, field in expected_fields.items():
        parent = path.rsplit(".", 1)[0] if "." in path else ROOT
        containers_seen = profile.container_counts.get(parent, 0)
        if containers_seen == 0:
            continue  # parent never observed: nothing to compare
        observed = profile.fields.get(path)

        if observed is None:
            drifts.append(FieldDrift(
                path=path, kind=DriftKind.MISSING_FIELD,
                expected=_expected(field), observed="absent from every record",
                affected_ratio=1.0,
            ))
            continue

        drifts.extend(_field_contract_checks(path, field, observed))

    return drifts


def _field_contract_checks(path: str, field: FieldSchema, observed: FieldProfile) -> Iterable[FieldDrift]:
    """Type, nullability, format and enum checks for one present field."""
    containers = observed.container_count

    if observed.null_count and not field.nullable:
        yield FieldDrift(
            path=path, kind=DriftKind.NULLABILITY_CHANGE,
            expected=_expected(field), observed=f"{observed.null_count} nulls",
            affected_ratio=_ratio(observed.null_count, containers),
        )

    compatible = _COMPATIBLE.get(field.type)
    if compatible is not None:
        incompatible = sum(n for t, n in observed.type_counts.items() if t not in compatible)
        coercible_key = _COERCIBLE_KEY.get(field.type)
        if coercible_key:
            # Strings like "42" validate in lax mode (e.g. CSV): not a type change
            incompatible -= min(observed.type_counts.get("string", 0),
                                observed.coercible_counts.get(coercible_key, 0))
        if incompatible > 0:
            # Show offending values, not valid ones
            offending = [
                ex for t, examples in observed.examples_by_type.items()
                if t not in compatible for ex in examples
            ]
            yield FieldDrift(
                path=path, kind=DriftKind.TYPE_CHANGE,
                expected=_expected(field), observed=_type_summary(observed.type_counts),
                affected_ratio=_ratio(incompatible, containers),
                sample_values=offending[:5],
            )

    format_name = _FORMAT_NAME.get(field.type)
    if format_name:
        strings = observed.type_counts.get("string", 0)
        broken = strings - observed.format_counts.get(format_name, 0)
        if broken > 0:
            yield FieldDrift(
                path=path, kind=DriftKind.FORMAT_CHANGE,
                expected=field.type.value,
                observed=f"{broken}/{strings} strings do not match {format_name}",
                affected_ratio=_ratio(broken, containers),
                sample_values=observed.unformatted_examples[:5],
            )

    if field.enum_values and observed.top_values is not None:
        allowed = {str(v) for v in field.enum_values}
        unexpected = [vc for vc in observed.top_values if vc.value not in allowed]
        if unexpected:
            yield FieldDrift(
                path=path, kind=DriftKind.ENUM_NEW_VALUE,
                expected=f"one of {sorted(allowed)}",
                observed=", ".join(f"{vc.value} x{vc.count}" for vc in unexpected),
                affected_ratio=_ratio(sum(vc.count for vc in unexpected), containers),
                sample_values=[vc.value for vc in unexpected[:5]],
            )


def detect_baseline_drift(
    profile: BatchProfile,
    baseline: BatchProfile,
    thresholds: DriftThresholds | None = None,
    skip_paths: set[str] | None = None,
) -> list[FieldDrift]:
    """
    Compare the batch profile with the profile of the last accepted batch.

    Args:
        profile: Current batch profile
        baseline: Baseline profile
        thresholds: Detection thresholds
        skip_paths: Paths already reported as missing (avoid double reporting)

    Returns:
        Unsorted list of FieldDrift
    """
    t = thresholds or DriftThresholds()
    skip = skip_paths or set()
    drifts: list[FieldDrift] = []

    if baseline.record_count:
        ratio = profile.record_count / baseline.record_count
        if ratio < t.volume_low or ratio > t.volume_high:
            drifts.append(FieldDrift(
                path=ROOT, kind=DriftKind.VOLUME_CHANGE, metric="rows",
                expected=f"{baseline.record_count} rows",
                observed=f"{profile.record_count} rows",
                magnitude=round(ratio, 4),
            ))

    for path, base in baseline.fields.items():
        cur = profile.fields.get(path)
        if cur is None or path in skip:
            continue
        drifts.extend(_shift_checks(path, cur, base, t))
    return drifts


def _shift_checks(path: str, cur: FieldProfile, base: FieldProfile, t: DriftThresholds) -> Iterable[FieldDrift]:
    """Distribution comparisons for one field present in both profiles."""
    enough_containers = min(cur.container_count, base.container_count) >= t.min_observations
    enough_values = min(cur.present_count, base.present_count) >= t.min_observations

    if enough_containers:
        delta = cur.presence_ratio - base.presence_ratio
        if abs(delta) >= t.presence_delta:
            yield FieldDrift(
                path=path, kind=DriftKind.DISTRIBUTION_SHIFT, metric="presence",
                expected=f"present in {base.presence_ratio:.0%}",
                observed=f"present in {cur.presence_ratio:.0%}",
                affected_ratio=min(1.0, abs(delta)), magnitude=round(abs(delta), 4),
            )

    if enough_values:
        delta = cur.null_ratio - base.null_ratio
        if abs(delta) >= t.null_rate_delta:
            yield FieldDrift(
                path=path, kind=DriftKind.DISTRIBUTION_SHIFT, metric="null_rate",
                expected=f"{base.null_ratio:.0%} null", observed=f"{cur.null_ratio:.0%} null",
                affected_ratio=min(1.0, abs(delta)), magnitude=round(abs(delta), 4),
            )

    # Skip identifier-like fields: growing IDs always "shift" without meaning
    if (cur.numeric and base.numeric and not (base.is_id_like or cur.is_id_like)
            and min(cur.numeric.count, base.numeric.count) >= t.min_observations):
        b = base.numeric
        scale = max(b.p75 - b.p25, abs(b.p50) * 0.01, 1e-9)
        shift = abs(cur.numeric.p50 - b.p50) / scale
        if shift >= t.median_shift_iqr:
            yield FieldDrift(
                path=path, kind=DriftKind.DISTRIBUTION_SHIFT, metric="median",
                expected=f"median {b.p50:g} (IQR {b.p25:g}..{b.p75:g})",
                observed=f"median {cur.numeric.p50:g} (IQR {cur.numeric.p25:g}..{cur.numeric.p75:g})",
                magnitude=round(shift, 4),
            )

    # Only genuinely categorical fields (repeated values) in both profiles
    if cur.is_categorical and base.is_categorical and enough_values:
        cur_total = sum(vc.count for vc in cur.top_values) or 1
        base_total = sum(vc.count for vc in base.top_values) or 1
        cur_p = {vc.value: vc.count / cur_total for vc in cur.top_values}
        base_p = {vc.value: vc.count / base_total for vc in base.top_values}
        tvd = 0.5 * sum(abs(cur_p.get(k, 0) - base_p.get(k, 0)) for k in cur_p.keys() | base_p.keys())
        if tvd >= t.category_tvd:
            new_values = sorted(set(cur_p) - set(base_p))
            yield FieldDrift(
                path=path, kind=DriftKind.DISTRIBUTION_SHIFT, metric="categories",
                expected=", ".join(f"{k} {v:.0%}" for k, v in sorted(base_p.items(), key=lambda kv: -kv[1])[:5]),
                observed=", ".join(f"{k} {v:.0%}" for k, v in sorted(cur_p.items(), key=lambda kv: -kv[1])[:5]),
                magnitude=round(tvd, 4),
                sample_values=new_values[:5],
            )


def detect_drift(
    api_schema: APISchema,
    model_name: str,
    profile: BatchProfile,
    baseline: BatchProfile | None = None,
    thresholds: DriftThresholds | None = None,
) -> list[FieldDrift]:
    """
    All drift checks, most impactful first.

    Args:
        api_schema: Contract
        model_name: Record model
        profile: Current batch profile
        baseline: Profile of the last accepted batch (optional)
        thresholds: Detection thresholds

    Returns:
        FieldDrift list sorted by affected share, then magnitude, then path
    """
    drifts = detect_contract_drift(api_schema, model_name, profile)
    if baseline is not None:
        missing = {d.path for d in drifts if d.kind == DriftKind.MISSING_FIELD}
        drifts += detect_baseline_drift(profile, baseline, thresholds, skip_paths=missing)
    drifts.sort(key=lambda d: (-(d.affected_ratio or 0), -(d.magnitude or 0), d.path, d.kind.value))
    return drifts
