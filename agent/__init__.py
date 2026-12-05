"""
Agentic layer of the DataSentinel auditor: the only package that talks to
an LLM (anthropic_diagnoser.py). Modules here import LangChain lazily so the
deterministic core keeps working without the optional dependencies.
"""

from agent.context import render_context
from agent.diagnoser import Diagnoser
from agent.schemas import Diagnosis, DiagnosisRequest

__all__ = ["Diagnoser", "Diagnosis", "DiagnosisRequest", "render_context"]
