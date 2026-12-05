"""Tests for the batch profiler."""

from auditor.profiling import ROOT, json_type, profile_records


def test_json_type():
    assert [json_type(v) for v in (None, True, 1, 1.0, "s", [], {})] == [
        "null", "boolean", "integer", "float", "string", "array", "object",
    ]


def test_paths_containers_and_ratios(orders_records):
    profile = profile_records(orders_records + ["not an object"])
    assert profile.record_count == 3 and profile.non_object_records == 1

    # Top-level key: measured against records
    order_id = profile.fields["orderId"]
    assert order_id.parent == ROOT and order_id.container_count == 2
    assert order_id.presence_ratio == 1.0

    # Nested object key and list-item key use their own containers
    assert profile.fields["customer.email"].parent == "customer"
    sku = profile.fields["lines[].sku"]
    assert sku.parent == "lines[]" and sku.container_count == 1  # only one line item

    # Null accounting
    note = profile.fields["note"]
    assert (note.present_count, note.null_count, note.null_ratio) == (2, 1, 0.5)


def test_numeric_stats_and_formats(orders_records):
    profile = profile_records(orders_records)
    total = profile.fields["total"].numeric
    assert (total.min, total.max, total.count) == (5.0, 19.5, 2)
    assert profile.fields["createdAt"].format_counts == {"iso_datetime": 2}
    assert profile.fields["customer.email"].format_counts == {"email": 2}
    assert profile.fields["lines"].item_type_counts == {"object": 1}


def test_values_are_redacted(orders_records):
    profile = profile_records(orders_records)
    email = profile.fields["customer.email"]
    assert all("@example.com" in e and not e.startswith(("a@", "b@")) for e in email.examples)
    dumped = profile.model_dump_json()
    assert "a@example.com" not in dumped and "b@example.com" not in dumped


def test_categories_only_for_low_cardinality():
    records = [{"status": "paid" if i % 3 else "pending", "uid": f"u-{i}"} for i in range(100)]
    profile = profile_records(records)
    status = profile.fields["status"]
    assert [vc.value for vc in status.top_values] == ["paid", "pending"]
    assert profile.fields["uid"].top_values is None  # 100 distinct values


def test_coercible_strings_and_id_detection():
    records = [{"id": i, "qty": str(i), "price": i * 1.37} for i in range(1, 51)]
    profile = profile_records(records)
    assert profile.fields["qty"].coercible_counts["integer"] == 50
    assert profile.fields["id"].is_id_like            # dense unique integers
    assert not profile.fields["price"].is_id_like     # unique, but continuous


def test_offending_examples_are_tracked():
    profile = profile_records([{"v": 1}, {"v": "x"}, {"e": "a@b.co"}, {"e": "nope"}])
    assert profile.fields["v"].examples_by_type == {"integer": ["1"], "string": ["x"]}
    assert profile.fields["e"].unformatted_examples == ["nope"]
