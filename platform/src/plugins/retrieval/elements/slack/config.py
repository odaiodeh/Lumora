from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl

from lumora.elements.hints import CardContext, CardHint

from .identifiers import Identifier


class SlackRetrieverConfig(BaseModel):
    """
    Retrieves messages from Slack via an API endpoint.
    """

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    type: Literal[Identifier.TYPE] = Identifier.TYPE
    api_url: HttpUrl = Field(description="URL of the configured external Slack query API")
    top_k_results: int = Field(
        3,
        ge=1,
        description="Number of top Slack messages to return",
        json_schema_extra=CardHint(contexts=[CardContext.BUILTIN, CardContext.CUSTOM]).to_hints(),
    )
    threshold: float = Field(
        0.3, ge=0.0, le=1.0, description="Minimum relevance score to include a message"
    )
