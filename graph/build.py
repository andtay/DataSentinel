"""
Wire, compile and drive the audit graph.

    START -> profile_and_validate -(clean)-> accept_batch -> END
                                  -(issues)-> analyze_drift -> diagnose_and_propose
    diagnose_and_propose -(proposal)-> verify_proposal
                         -(noisy, no proposal)-> quarantine_report -> END
                         -(benign, no proposal, batch valid)-> acknowledge -> END
                         -(breaking, no proposal)-> escalate -> END
                         -(unusable, attempts left)-> diagnose_and_propose
                         -(attempts exhausted)-> escalate -> END
    verify_proposal -(passed)-> human_review [interrupt]
                    -(failed, attempts left)-> diagnose_and_propose
                    -(failed, exhausted)-> escalate -> END
    human_review -(approve)-> apply_contract -> END
                 -(reject)-> END
"""

import uuid
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from graph import routing
from graph.nodes import AuditDeps, make_nodes
from graph.state import SentinelAuditState

DEFAULT_MAX_RETRIES = 2


def build_graph(deps: AuditDeps, checkpointer: Any | None = None):
    """
    Build and compile the audit graph.

    Args:
        deps: Store, diagnoser and options used by the nodes
        checkpointer: Required by interrupt(); InMemorySaver when None
            (use a durable saver, e.g. SQLite, to resume across processes)

    Returns:
        Compiled LangGraph graph
    """
    g = StateGraph(SentinelAuditState)
    for name, fn in make_nodes(deps).items():
        g.add_node(name, fn)

    g.add_edge(START, "profile_and_validate")
    g.add_conditional_edges("profile_and_validate", routing.after_profile,
                            {"clean": "accept_batch", "issues": "analyze_drift"})
    g.add_edge("accept_batch", END)
    g.add_edge("analyze_drift", "diagnose_and_propose")
    g.add_conditional_edges("diagnose_and_propose", routing.after_diagnosis, {
        "verify": "verify_proposal",
        "quarantine": "quarantine_report",
        "acknowledge": "acknowledge",
        "retry": "diagnose_and_propose",
        "escalate": "escalate",
    })
    g.add_conditional_edges("verify_proposal", routing.retry_or_escalate, {
        "approve_gate": "human_review",
        "retry": "diagnose_and_propose",
        "escalate": "escalate",
    })
    g.add_conditional_edges("human_review", routing.after_review,
                            {"apply": "apply_contract", "end": END})
    g.add_edge("apply_contract", END)
    g.add_edge("quarantine_report", END)
    g.add_edge("acknowledge", END)
    g.add_edge("escalate", END)

    return g.compile(checkpointer=checkpointer or InMemorySaver())


def _config(thread_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": thread_id}}


def _summarize(graph, thread_id: str, result: dict[str, Any]) -> dict[str, Any]:
    """Final state plus the pending human-review payload, if paused."""
    pending = result.get("__interrupt__") or []
    state = dict(graph.get_state(_config(thread_id)).values)
    state["thread_id"] = thread_id
    state["pending_review"] = pending[0].value if pending else None
    return state


def start_audit(
    graph,
    contract_name: str,
    batch_path: str,
    *,
    record_path: str | None = None,
    model_name: str | None = None,
    max_retries: int = DEFAULT_MAX_RETRIES,
    thread_id: str | None = None,
) -> dict[str, Any]:
    """
    Run an audit until it finishes or pauses for human review.

    Returns:
        The state, plus ``thread_id`` and ``pending_review`` (None unless paused)
    """
    thread_id = thread_id or f"audit-{uuid.uuid4().hex[:12]}"
    result = graph.invoke({
        "contract_name": contract_name,
        "batch_path": str(batch_path),
        "record_path": record_path,
        "model_name": model_name,
        "max_retries": max_retries,
        "attempts": 0,
        "status": "running",
        "history": [],
        "errors": [],
    }, _config(thread_id))
    return _summarize(graph, thread_id, result)


def resume_audit(graph, thread_id: str, decision: str, comment: str | None = None) -> dict[str, Any]:
    """
    Resume a paused audit with the reviewer's decision ('approve' or 'reject').

    Returns:
        The final state, plus ``thread_id`` and ``pending_review``
    """
    result = graph.invoke(
        Command(resume={"decision": decision, "comment": comment}), _config(thread_id)
    )
    return _summarize(graph, thread_id, result)
