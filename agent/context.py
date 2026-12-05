"""
Render the compact, redacted context the LLM sees (deterministic).

Only contract structure, aggregated counts and already-redacted samples are
included: never raw batch records. The output is capped in size so a batch
with thousands of drifting fields cannot blow up the prompt.
"""

from auditor.drift import contract_index
from auditor.models import DriftReport
from auditor.rules import Rule
from schemas import APISchema

MAX_CONTEXT_CHARS = 12_000
MAX_CONTRACT_FIELDS = 80
MAX_ERROR_GROUPS = 10
MAX_DRIFTS = 20
MAX_RULE_VIOLATIONS = 10


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"


def _samples(values: list[str]) -> str:
    return ", ".join(repr(v) for v in values[:5]) if values else "-"


def render_context(
    report: DriftReport,
    api_schema: APISchema,
    rules: list[Rule] | None = None,
    max_chars: int = MAX_CONTEXT_CHARS,
) -> str:
    """
    Build the diagnosis context.

    Args:
        report: Deterministic audit report
        api_schema: Contract the batch was audited against
        rules: Business rules of that contract version
        max_chars: Hard cap on the output size

    Returns:
        Plain-text context (truncated with a marker if needed)
    """
    lines: list[str] = []
    add = lines.append

    add(f"# Contract {report.contract_name or '?'} v{report.contract_version or '?'}"
        f" - record model {report.record_model}")
    baseline = f"baseline {report.baseline_rows} rows" if report.baseline_rows is not None else "no baseline"
    add(f"Batch: {report.rows} rows ({baseline})")

    add("")
    add("## Contract fields (payload path: type, flags)")
    fields, _ = contract_index(api_schema, report.record_model)
    for path, field in list(fields.items())[:MAX_CONTRACT_FIELDS]:
        flags = ["required" if field.required else "optional"]
        if field.nullable:
            flags.append("nullable")
        if field.enum_values:
            flags.append(f"enum={field.enum_values[:10]}")
        add(f"- {path}: {field.type.value} ({', '.join(flags)})")
    if len(fields) > MAX_CONTRACT_FIELDS:
        add(f"- ... {len(fields) - MAX_CONTRACT_FIELDS} more fields")

    v = report.validation
    add("")
    add(f"## Validation: {v.invalid_records}/{v.total_records} records invalid ({_pct(v.error_rate)})")
    for g in v.error_groups[:MAX_ERROR_GROUPS]:
        add(f"- {g.path} [{g.error_type}] in {g.affected_records} records: {g.message}")

    add("")
    add(f"## Drift ({len(report.field_drifts)} findings, most impactful first)")
    for d in report.field_drifts[:MAX_DRIFTS]:
        metric = f"/{d.metric}" if d.metric else ""
        parts = [f"- [{d.kind.value}{metric}] {d.path}"]
        if d.expected:
            parts.append(f"expected: {d.expected}")
        if d.observed:
            parts.append(f"observed: {d.observed}")
        if d.affected_ratio is not None:
            parts.append(f"affected: {_pct(d.affected_ratio)}")
        if d.magnitude is not None:
            parts.append(f"magnitude: {d.magnitude:g}")
        parts.append(f"samples: {_samples(d.sample_values)}")
        add("; ".join(parts))

    add("")
    add(f"## Rule violations ({len(report.rule_violations)})")
    for r in report.rule_violations[:MAX_RULE_VIOLATIONS]:
        add(f"- [{r.severity}] {r.rule_id} ({r.rule_type} on {', '.join(r.fields) or 'batch'}): "
            f"{r.message}; samples: {_samples(r.sample_values)}")

    if rules:
        add("")
        add("## Existing rules")
        for rule in rules[:20]:
            add(f"- {rule.id}: {rule.type}")

    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[: max_chars - 40].rstrip() + "\n... [context truncated]"
    return text
