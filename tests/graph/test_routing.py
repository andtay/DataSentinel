"""Unit tests for the conditional edges (no LangGraph needed)."""

from graph import routing


def report(is_clean=True):
    """Minimal DriftReport dict."""
    return {
        "record_model": "M",
        "rows": 1,
        "validation": {
            "model_name": "M", "total_records": 1,
            "valid_records": 1 if is_clean else 0, "invalid_records": 0 if is_clean else 1,
        },
    }


def test_after_profile():
    assert routing.after_profile({"drift_report": report(True)}) == "clean"
    assert routing.after_profile({"drift_report": report(False)}) == "issues"


def test_after_diagnosis():
    invalid = {"attempts": 1, "max_retries": 2, "drift_report": report(False)}
    valid = {**invalid, "drift_report": report(True)}
    noisy = {"classification": "noisy_data"}
    benign = {"classification": "benign_drift"}
    breaking = {"classification": "breaking_change"}

    # Unusable diagnosis: retry while attempts remain
    assert routing.after_diagnosis({**invalid, "diagnosis": None}) == "retry"
    assert routing.after_diagnosis({**invalid, "attempts": 3, "diagnosis": None}) == "escalate"
    # Any proposal is verified
    for diagnosis in (noisy, benign, breaking):
        assert routing.after_diagnosis({**invalid, "diagnosis": diagnosis, "proposal": {"ops": []}}) == "verify"
    # No proposal
    assert routing.after_diagnosis({**invalid, "diagnosis": noisy, "proposal": None}) == "quarantine"
    assert routing.after_diagnosis({**invalid, "diagnosis": breaking, "proposal": None}) == "escalate"
    assert routing.after_diagnosis({**valid, "diagnosis": benign, "proposal": None}) == "acknowledge"
    assert routing.after_diagnosis({**invalid, "diagnosis": benign, "proposal": None}) == "retry"
    assert routing.after_diagnosis({**invalid, "attempts": 3, "diagnosis": benign}) == "escalate"


def test_retry_or_escalate():
    assert routing.retry_or_escalate({"verification": {"passed": True}}) == "approve_gate"
    failed = {"verification": {"passed": False}, "max_retries": 2}
    assert routing.retry_or_escalate({**failed, "attempts": 2}) == "retry"
    assert routing.retry_or_escalate({**failed, "attempts": 3}) == "escalate"


def test_after_review():
    assert routing.after_review({"status": "approved"}) == "apply"
    assert routing.after_review({"status": "rejected"}) == "end"
