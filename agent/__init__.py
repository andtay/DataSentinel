"""
Agentic layer of the DataSentinel auditor: the only package that will talk to
an LLM (step 6). Modules here must import LangChain lazily so the
deterministic core keeps working without the optional dependencies.
"""

from agent.context import render_context
from agent.diagnoser import Diagnoser
from agent.schemas import Diagnosis, DiagnosisRequest

__all__ = ["Diagnoser", "Diagnosis", "DiagnosisRequest", "render_context"]
