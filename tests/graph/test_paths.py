"""End-to-end graph paths with a scripted diagnoser (no network, no LLM)."""

from graph import resume_audit, start_audit
from tests.graph.conftest import FULL_FIX, PARTIAL_FIX, diagnosis


def test_clean_batch_skips_the_llm(make_graph, store, clean_batch):
    graph, diagnoser = make_graph()
    state = start_audit(graph, "orders", clean_batch)
    assert state["status"] == "clean"
    assert state["pending_review"] is None
    assert diagnoser.requests == []                       # fast path: no LLM call
    assert store.load_baseline("orders").record_count == 40  # accepted as baseline
    assert store.versions("orders") == [1]


def test_benign_drift_approved_creates_new_version(make_graph, store, drifted_batch):
    graph, diagnoser = make_graph(diagnosis(ops=FULL_FIX))
    state = start_audit(graph, "orders", drifted_batch)

    # Paused before touching the contract
    assert state["status"] == "awaiting_approval"
    review = state["pending_review"]
    assert review["classification"] == "benign_drift"
    assert [op["op"] for op in review["ops"]] == ["make_nullable", "add_field"]
    assert review["checks"]["golden_batches"] is True
    assert store.versions("orders") == [1]

    final = resume_audit(graph, state["thread_id"], "approve", comment="LGTM")
    assert final["status"] == "applied" and final["new_contract_version"] == 2
    assert store.versions("orders") == [1, 2]
    assert "reviewer: LGTM" in (store.root / "orders" / "v2.json").read_text(encoding="utf-8")
    assert "v2" in store.list_golden("orders")            # accepted batch becomes golden
    assert store.load_baseline("orders").record_count == 40
    assert len(final["history"]) == 1 and len(diagnoser.requests) == 1

    # The new version accepts the drifted batch: a second audit is clean
    graph2, diagnoser2 = make_graph()
    assert start_audit(graph2, "orders", drifted_batch)["status"] == "clean"
    assert diagnoser2.requests == []


def test_rejection_changes_nothing(make_graph, store, drifted_batch):
    graph, _ = make_graph(diagnosis(ops=FULL_FIX))
    state = start_audit(graph, "orders", drifted_batch)
    final = resume_audit(graph, state["thread_id"], "reject", comment="needs upstream fix")
    assert final["status"] == "rejected"
    assert final["review"]["comment"] == "needs upstream fix"
    assert store.versions("orders") == [1]


def test_failed_verification_is_fed_back(make_graph, store, drifted_batch):
    graph, diagnoser = make_graph(diagnosis(ops=PARTIAL_FIX), diagnosis(ops=FULL_FIX))
    state = start_audit(graph, "orders", drifted_batch)
    assert state["status"] == "awaiting_approval"
    assert state["attempts"] == 2
    first, second = diagnoser.requests
    assert first.previous_failure is None
    assert "status string_type" in second.previous_failure   # verifier feedback reached the LLM
    assert [h["verification"]["passed"] for h in state["history"]] == [False, True]


def test_retries_exhausted_escalates(make_graph, store, drifted_batch):
    graph, diagnoser = make_graph(diagnosis(ops=PARTIAL_FIX))
    state = start_audit(graph, "orders", drifted_batch, max_retries=2)
    assert state["status"] == "escalated"
    assert state["attempts"] == 3 and len(diagnoser.requests) == 3
    assert state["pending_review"] is None
    assert store.versions("orders") == [1]


def test_llm_errors_consume_attempts(make_graph, drifted_batch):
    graph, diagnoser = make_graph(TimeoutError("model timed out"), diagnosis(ops=FULL_FIX))
    state = start_audit(graph, "orders", drifted_batch)
    assert state["status"] == "awaiting_approval"
    assert len(state["errors"]) == 1 and "TimeoutError" in state["errors"][0]
    assert "could not be used" in diagnoser.requests[1].previous_failure


def test_noisy_data_without_rule_is_quarantined(make_graph, store, drifted_batch):
    graph, _ = make_graph(diagnosis("noisy_data"))
    state = start_audit(graph, "orders", drifted_batch)
    assert state["status"] == "quarantined"
    assert store.versions("orders") == [1]


def test_noisy_data_rule_goes_through_review(make_graph, store, drifted_batch):
    rule = {"op": "add_rule", "rule": {"id": "status_present", "type": "not_null", "field": "status"}}
    graph, _ = make_graph(diagnosis("noisy_data", ops=[rule]))
    state = start_audit(graph, "orders", drifted_batch)
    assert state["status"] == "awaiting_approval"
    final = resume_audit(graph, state["thread_id"], "approve")
    assert final["status"] == "applied"
    assert [r.id for r in store.load_rules("orders")] == ["status_present"]
    assert "v2" not in store.list_golden("orders")  # bad data never becomes golden


def test_noisy_data_cannot_loosen_the_contract(make_graph, store, drifted_batch):
    graph, _ = make_graph(diagnosis("noisy_data", ops=FULL_FIX))
    state = start_audit(graph, "orders", drifted_batch, max_retries=0)
    assert state["status"] == "escalated"
    assert state["verification"]["checks"]["policy"] is False


def test_breaking_change_severity_is_at_least_high(make_graph, drifted_batch):
    graph, _ = make_graph(diagnosis("breaking_change", ops=FULL_FIX, severity="low"))
    state = start_audit(graph, "orders", drifted_batch)
    assert state["pending_review"]["severity"] == "high"


def test_context_is_redacted(make_graph, drifted_batch):
    graph, diagnoser = make_graph(diagnosis(ops=FULL_FIX))
    start_audit(graph, "orders", drifted_batch)
    context = diagnoser.requests[0].context
    assert "status" in context and "couponCode" in context
    assert "user81@example.com" not in context  # no raw values reach the LLM


def test_apply_conflict_escalates(make_graph, store, drifted_batch):
    graph, _ = make_graph(diagnosis(ops=FULL_FIX))
    state = start_audit(graph, "orders", drifted_batch)
    api, _ = store.load("orders")
    store.save("orders", api, note="concurrent change")  # someone else published v2
    final = resume_audit(graph, state["thread_id"], "approve")
    assert final["status"] == "escalated"
    assert "apply conflict" in final["errors"][-1]
    assert store.versions("orders") == [1, 2]  # nothing written on top


def test_benign_without_ops_on_valid_batch_is_acknowledged(make_graph, store, tmp_path):
    import json

    from auditor import profile_records
    from tests.graph.conftest import make_orders

    # Same shape, 3x volume: drift (volume_change) but nothing invalid
    batch = tmp_path / "big.json"
    batch.write_text(json.dumps(make_orders(120, start=41, seed=4)), encoding="utf-8")
    store.save_baseline("orders", profile_records(make_orders(40)), 1)

    graph, diagnoser = make_graph(diagnosis(ops=()))
    state = start_audit(graph, "orders", batch)
    assert state["status"] == "acknowledged"
    assert len(diagnoser.requests) == 1
    assert store.load_baseline("orders").record_count == 120  # new baseline
    assert store.versions("orders") == [1]


def test_breaking_change_without_ops_escalates_immediately(make_graph, store, drifted_batch):
    graph, diagnoser = make_graph(diagnosis("breaking_change", ops=()))
    state = start_audit(graph, "orders", drifted_batch)
    assert state["status"] == "escalated"
    assert len(diagnoser.requests) == 1  # no retries wasted
    assert store.versions("orders") == [1]
