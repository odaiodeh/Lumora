from enum import Enum
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, HttpUrl

from lumora.elements.hints import (
    AuthHint,
    CardContext,
    CardHint,
    ConditionalHint,
    HiddenHint,
    PropagateHint,
    ReadOnlyHint,
    SecretHint,
    combine_hints,
)
from plugins.mcp.elements.mcp_server_client.identifiers import Identifier
from plugins.mcp.elements.mcp_server_client.transport.enums import McpTransportType


class McpAuthMethod(str, Enum):
    """How the user authenticates to the MCP server."""

    ACCESS_TOKEN = "access_token"
    SIGN_IN = "sign_in"


class McpProviderConfig(BaseModel):
    """
    Connects to a Model-Context-Protocol service via SSE or Streamable HTTP transport.

    Authentication uses a single ``credential_token`` hidden field as the
    credential mailbox.  Both auth paths (bearer token and sign-in) write
    to it, and ``mcp_url`` validation reads from it.  Switching auth
    method clears the mailbox so credentials don't leak between paths.
    """

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    type: Literal[Identifier.TYPE] = Identifier.TYPE
    transport_type: McpTransportType = Field(
        default=McpTransportType.STREAMABLE_HTTP,
        description="Transport protocol to use for MCP server communication (sse or streamable http)",
    )
    mcp_url: HttpUrl = Field(
        description="MCP server endpoint URL",
        title="MCP URL",
        json_schema_extra=CardHint(contexts=[CardContext.CUSTOM]).to_hints(),
    )
    auth_method: McpAuthMethod = Field(
        default=McpAuthMethod.ACCESS_TOKEN,
        description="Authentication method for this MCP server",
        json_schema_extra=PropagateHint(to="credential_token", value="").to_hints(),
    )
    server_identifier: str = Field(
        default="",
        description="Auth server issuer (set automatically by connection validation)",
        json_schema_extra=HiddenHint(
            reason="Set automatically by connection validation"
        ).to_hints(),
    )
    scheme_type: str = Field(
        default="",
        description="Auth scheme type (set automatically by connection validation)",
        json_schema_extra=HiddenHint(reason="Set automatically by auth detection").to_hints(),
    )
    credential_token: str = Field(
        default="",
        exclude=True,
        description="Resolved credential for connection validation",
        json_schema_extra=HiddenHint(reason="Populated by auth fields").to_hints(),
    )
    sign_in: Optional[str] = Field(
        default=None,
        exclude=True,
        description="Sign in to authenticate with this MCP server",
        json_schema_extra=combine_hints(
            ConditionalHint(visible_when={"auth_method": "sign_in"}),
            AuthHint(
                action_uid="auth.discovery",
                dependencies={
                    "mcp_url": "mcp_url",
                },
            ),
            ReadOnlyHint(read_only=False),
        ),
    )
    bearer_token: Optional[str] = Field(
        default=None,
        description="",
        # No ActionHint(VALIDATE) here — connection validation lives solely
        # on `mcp_url` (which already depends on `credential_token`, kept in
        # sync via PropagateHint below). A second, independent VALIDATE hint
        # on this field used to fire its own `mcp.validate_connection` call
        # in parallel with `mcp_url`'s — since this field is optional, an
        # empty value short-circuited to "valid" before any token was set,
        # and the two concurrent validations could race and disagree,
        # producing the flickering "Valid"/"Invalid" badge under this field.
        json_schema_extra=combine_hints(
            SecretHint(allow_reveal=True),
            ConditionalHint(visible_when={"auth_method": "access_token"}),
            PropagateHint(to="credential_token"),
            ReadOnlyHint(read_only=False),
        ),
    )
    additional_headers: Dict[str, Any] = Field(
        default_factory=dict,
        description="Additional HTTP headers to include in MCP server requests",
        # No auth_method gate — headers apply to both access_token and sign_in.
        json_schema_extra=ReadOnlyHint(read_only=False).to_hints(),
    )
    tool_names: Optional[List[str]] = Field(
        default_factory=list,
        description="List of specific tool names to use from the MCP server",
        title="Tool Names",
        json_schema_extra=combine_hints(
            ReadOnlyHint(read_only=False),
            CardHint(contexts=[CardContext.BUILTIN, CardContext.CUSTOM], empty_text="All tools"),
        ),
    )
