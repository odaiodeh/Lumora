from typing import Any, Dict, Literal, Optional

from pydantic import Field

from lumora.elements.hints import (
    CardContext,
    CardHint,
    PropagateHint,
    combine_hints,
)
from lumora.elements.models.base_config import BaseLLMConfig
from plugins.openai.elements.openai.identifiers import Identifier


class OpenAIConfig(BaseLLMConfig):
    """
    Configuration for the official OpenAI Responses API (GPT-5+, o-series).

    Temperature is omitted — reasoning models manage sampling internally.
    Use ``reasoning_effort`` to control the quality / latency trade-off.

    For older OpenAI models or any OpenAI-compatible server (vLLM, LocalAI, etc.),
    use the ``openai_compatible`` provider which retains temperature.
    """

    type: Literal[Identifier.TYPE] = Identifier.TYPE

    model_name: str = Field(
        description="The OpenAI model ID to use for completions",
        json_schema_extra=combine_hints(
            CardHint(contexts=[CardContext.BUILTIN, CardContext.CUSTOM]),
            # Clear reasoning_effort whenever the model changes so a stale
            # level from the previous model isn't silently submitted.
            PropagateHint(to="reasoning_effort", value=""),
        ),
    )

    max_tokens: int = Field(
        4096,
        ge=1,
        description="Maximum number of output tokens to generate",
        json_schema_extra=CardHint(contexts=[CardContext.BUILTIN, CardContext.CUSTOM]).to_hints(),
    )

    reasoning_effort: Optional[str] = Field(
        None,
        description=(
            "Reasoning effort level for the model. "
            "Leave empty to use the model's default."
        ),
        json_schema_extra=CardHint(contexts=[CardContext.BUILTIN, CardContext.CUSTOM]).to_hints(),
    )

    extra: Dict[str, Any] = Field(
        default_factory=dict, description="Provider-specific kwargs passed through as is"
    )
