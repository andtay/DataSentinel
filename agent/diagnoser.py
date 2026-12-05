"""
Diagnoser interface.

The graph depends only on this protocol, so it can run with a scripted fake
in tests and with the LangChain/Anthropic implementation (step 6) in
production. Implementations may raise any exception: the graph records it
and counts the attempt.
"""

from typing import Protocol, runtime_checkable

from agent.schemas import Diagnosis, DiagnosisRequest


@runtime_checkable
class Diagnoser(Protocol):
    """Turns a compact drift context into a Diagnosis."""

    def diagnose(self, request: DiagnosisRequest) -> Diagnosis:
        """Classify the incident and optionally propose patch operations."""
        ...
