"""
LLM diagnoser: LangChain ChatAnthropic + Claude structured outputs.

Requires the optional 'llm' dependencies (langchain-anthropic) and Anthropic
credentials (``ant auth login`` or ANTHROPIC_API_KEY). LangChain is imported
lazily so the rest of the project works without it.
"""

from typing import Any

from agent.llm_schema import DiagnosisOutput, to_diagnosis
from agent.prompts import SYSTEM_PROMPT, render_user_prompt
from agent.schemas import Diagnosis, DiagnosisRequest

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "medium"
# Server-side fallback: if the model declines, the API re-runs the same
# request on a fallback model chosen by refusal category, inside one call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class DiagnosisUnavailable(RuntimeError):
    """The model returned no usable diagnosis (refusal, truncation, invalid output)."""


class AnthropicDiagnoser:
    """
    Diagnoser backed by Claude through LangChain.

    Uses ``with_structured_output(..., method="json_schema")``: Claude's native
    structured outputs. The default "function_calling" method relies on forced
    tool use, which claude-opus-5-5 does not support.
    """

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        effort: str = DEFAULT_EFFORT,
        max_tokens: int = 16_000,
        timeout: float = 120.0,
        use_fallbacks: bool = True,
        llm: Any | None = None,
    ):
        """
        Args:
            model: Claude model id
            effort: Reasoning effort (low | medium | high | xhigh | max).
                Thinking is always on for claude-opus-5-5; effort is the control.
            max_tokens: Response cap (thinking included)
            timeout: Request timeout in seconds
            use_fallbacks: Enable server-side refusal fallbacks
            llm: Pre-built chat model (tests); built from the other args when None
        """
        if llm is None:
            from langchain_anthropic import ChatAnthropic  # lazy: optional dependency

            options: dict[str, Any] = {
                "model": model,
                "max_tokens": max_tokens,
                "effort": effort,
                "timeout": timeout,
                "max_retries": 2,
            }
            if use_fallbacks:
                options["betas"] = [FALLBACK_BETA]
                options["model_kwargs"] = {"fallbacks": "default"}
            llm = ChatAnthropic(**options)
        self.model = model
        self._chain = llm.with_structured_output(
            DiagnosisOutput, method="json_schema", include_raw=True
        )

    def diagnose(self, request: DiagnosisRequest) -> Diagnosis:
        """
        Ask Claude for a diagnosis.

        Raises:
            DiagnosisUnavailable: Refusal, truncated or unparseable output
            ValueError: Output that violates the Diagnosis constraints
        """
        result = self._chain.invoke([
            ("system", SYSTEM_PROMPT),
            ("human", render_user_prompt(request)),
        ])
        raw = result.get("raw")
        stop_reason = getattr(raw, "response_metadata", {}).get("stop_reason") if raw else None
        if result.get("parsing_error") is not None or result.get("parsed") is None:
            error = result.get("parsing_error")
            raise DiagnosisUnavailable(
                f"no usable diagnosis (stop_reason={stop_reason}): "
                f"{type(error).__name__ if error else 'empty'}: {str(error)[:300]}"
            )
        return to_diagnosis(result["parsed"])
