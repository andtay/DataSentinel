"""Tests for batch loaders (json, jsonl, csv)."""

import json

import pytest

from auditor.loaders import load_records
from core.exceptions import AuditError


def test_json_list_object_and_record_path(tmp_path):
    lst = tmp_path / "list.json"
    lst.write_text(json.dumps([{"a": 1}, {"a": 2}]), encoding="utf-8")
    assert load_records(lst) == [{"a": 1}, {"a": 2}]

    obj = tmp_path / "obj.json"
    obj.write_text(json.dumps({"a": 1}), encoding="utf-8")
    assert load_records(obj) == [{"a": 1}]  # single object = batch of one

    nested = tmp_path / "nested.json"
    nested.write_text(json.dumps({"data": {"items": [{"a": 1}]}}), encoding="utf-8")
    assert load_records(nested, record_path="data.items") == [{"a": 1}]
    with pytest.raises(AuditError, match="record_path"):
        load_records(nested, record_path="data.missing")


def test_jsonl_skips_blank_lines(tmp_path):
    f = tmp_path / "batch.jsonl"
    f.write_text('{"a": 1}\n\n{"a": 2}\n', encoding="utf-8")
    assert load_records(f) == [{"a": 1}, {"a": 2}]


def test_csv_empty_cells_become_none(tmp_path):
    f = tmp_path / "batch.csv"
    f.write_text("id,name,note\n1,Ada,\n2,Linus,hi\n", encoding="utf-8")
    assert load_records(f) == [
        {"id": "1", "name": "Ada", "note": None},
        {"id": "2", "name": "Linus", "note": "hi"},
    ]


def test_errors(tmp_path):
    with pytest.raises(AuditError, match="not found"):
        load_records(tmp_path / "missing.json")

    bad = tmp_path / "bad.json"
    bad.write_text("{oops", encoding="utf-8")
    with pytest.raises(AuditError, match="Cannot read batch"):
        load_records(bad)

    scalar = tmp_path / "scalar.json"
    scalar.write_text("42", encoding="utf-8")
    with pytest.raises(AuditError, match="object or a list"):
        load_records(scalar)

    other = tmp_path / "data.xml"
    other.write_text("<x/>", encoding="utf-8")
    with pytest.raises(AuditError, match="Unsupported batch format"):
        load_records(other)
